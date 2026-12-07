"""Friends: the owner's admin for friends' Jellyfin accounts (the app's Settings > Friends, at home), their invites,
and a friend signing in their TV with a code.

A friend's account is a Jellyfin user that isn't an administrator and blocks the mimir-hidden tag: what
jf-friend.py makes and what this makes, with the same policy (hidden from the login screen, only the libraries named,
no downloads, deletes or management, a bitrate cap, 2 streams at once). Nothing here reads or changes any other
account, and the private libraries (Settings: private_libraries) are never offered or given.

Admin routes answer only at the home door and only to the owner (a house profile gets 403); the friend door doesn't
list them, so friends get 404. Turning a friend off or removing them ends their sessions, cast links and invites at
once.

Invites: the owner sends one message (the app's share sheet) with the Tailscale invite, the app's install link and a
one-time join link (mimirtv://join?server=…&code=…). The code is random, kept hashed, works once and ends after 7 days
or when a new one is made. POST /api/join at the friend door takes it: a fresh random password goes on the account
(nobody ever sees it) and the friend's phone gets a session. A friend's TV signs in with a code typed on that phone
(tvlink.py).
"""

import hashlib
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from mimir_tv import profiles
from mimir_tv.castdoor import CastLinks
from mimir_tv.jellyfin import JellyfinError

HIDDEN = "mimir-hidden"
NAME = r"^[A-Za-z0-9][A-Za-z0-9 ._@-]{0,39}$"
ID = r"^[0-9a-f]{32}$"
INVITE_DAYS = 7
JOINS, JOIN_WINDOW = 10, 600  # join tries an address may make in the window
TAILSCALE_API = "https://api.tailscale.com/api/v2"


def share_tag(name: str) -> str:
    return f"mimir-share-{name.lower()}"


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class Invites:
    """Join codes, kept hashed in mimir-tv's database, with the Tailscale invite made beside each (to revoke it)."""

    def __init__(self, db: Path):
        self.db = sqlite3.connect(db, check_same_thread=False, timeout=10)
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS invites (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, until REAL NOT NULL,"
                " tailscale TEXT NOT NULL DEFAULT '')"
            )

    def mint(self, user_id: str, tailscale: str = "") -> tuple[str, list[str]]:
        """A new code for this friend; their older one ends. (code, the Tailscale invites of the codes it ended)."""
        code = secrets.token_urlsafe(16)
        with self.lock, self.db:
            old = [r[0] for r in self.db.execute("SELECT tailscale FROM invites WHERE user_id = ?", (user_id,)) if r[0]]
            self.db.execute("DELETE FROM invites WHERE user_id = ? OR until < ?", (user_id, time.time()))
            self.db.execute(
                "INSERT INTO invites VALUES (?, ?, ?, ?)",
                (digest(code), user_id, time.time() + INVITE_DAYS * 86400, tailscale),
            )
        return code, old

    def take(self, code: str) -> str | None:
        """The friend a code is for, used up; None when unknown or ended."""
        with self.lock, self.db:
            row = self.db.execute("SELECT user_id, until FROM invites WHERE hash = ?", (digest(code),)).fetchone()
            self.db.execute("DELETE FROM invites WHERE hash = ?", (digest(code),))
        return row[0] if row and row[1] > time.time() else None

    def end(self, user_id: str) -> list[str]:
        """Ends a friend's code; the Tailscale invite made with it, to revoke."""
        with self.lock, self.db:
            old = [r[0] for r in self.db.execute("SELECT tailscale FROM invites WHERE user_id = ?", (user_id,)) if r[0]]
            self.db.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
        return old

    def pending(self) -> dict[str, float]:
        """Friends with an unused code, and when it ends."""
        with self.lock, self.db:
            return dict(
                self.db.execute("SELECT user_id, until FROM invites WHERE until > ?", (time.time(),)).fetchall()
            )


class Tailscale:
    """Share invites for this Mac, made with the owner's Tailscale API access token (a file only the owner reads;
    Tailscale makes them expire after at most 90 days). Without the file, the owner shares the Mac by hand."""

    def __init__(self, token_file: Path, device: Callable[[], str], transport: httpx.BaseTransport | None = None):
        self.token_file, self.device = token_file, device
        self.http = httpx.Client(base_url=TAILSCALE_API, timeout=20, transport=transport)

    def ready(self) -> bool:
        return self.token_file.exists() and bool(self.device())

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token_file.read_text().strip()}"}

    def invite(self) -> tuple[str, str] | None:
        """(its id, its link), or None when Tailscale didn't make one."""
        if not self.ready():
            return None
        try:
            r = self.http.post(
                f"/device/{self.device()}/device-invites",
                json=[{"multiUse": False, "allowExitNode": False}],
                headers=self._auth(),
            )
            made = r.json()[0] if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError, IndexError):
            return None
        return (str(made["id"]), made["inviteUrl"]) if made.get("inviteUrl") else None

    def revoke(self, invite_id: str) -> None:
        """Best effort: an accepted invite stays accepted (the owner removes a share in Tailscale's admin page)."""
        if not self.token_file.exists():
            return
        try:
            self.http.delete(f"/device-invites/{invite_id}", headers=self._auth())
        except httpx.HTTPError:
            pass


class NewFriend(BaseModel):
    name: str = Field(pattern=NAME)
    libraries: list[str] = Field(max_length=50)
    only_shared: bool = False
    mbps: int = Field(8, ge=1, le=100)


class Change(BaseModel):
    libraries: list[str] | None = Field(None, max_length=50)
    enabled: bool | None = None
    only_shared: bool | None = None
    mbps: int | None = Field(None, ge=1, le=100)


class TitleChange(BaseModel):
    id: str = Field(pattern=ID)
    hidden: bool | None = None  # from every friend
    friend: str | None = Field(None, max_length=64)  # share with (or stop sharing with) this only-shared friend
    shared: bool | None = None


class Join(BaseModel):
    code: str = Field(min_length=10, max_length=100)


INVITE_TEXT = """Hi {name}! Here's how to watch with mimir tv.

1. Install Tailscale on your phone and accept this invite: {tailscale}
2. Install mimir tv: {app}
3. Turn Tailscale on, then open this link on your phone (or open mimir tv, tap "Join with an invite" and paste
this whole message):
{join}

The link works once and ends in {days} days. To sign in your TV's Jellyfin app, choose Quick Connect there and type
its code in mimir tv (Settings > Sign in a TV)."""


def router(
    jf,
    sessions: profiles.Sessions,
    links: CastLinks,
    invites: Invites,
    private: Callable[[], set[str]],
    address: Callable[[], str],
    app_link: Callable[[], str] = lambda: "",
    tailscale: Tailscale | None = None,
) -> APIRouter:
    """address: the friends' address (https://tv.home.<domain>:8920). app_link: where friends install mimir tv (the
    TestFlight link; "" until there is one)."""
    api = APIRouter()
    tries: dict[str, list[float]] = {}

    def owner(request: Request) -> None:
        if profiles.friend_door(request):
            raise HTTPException(404)
        if profiles.current.get():
            raise HTTPException(403, "Only the owner manages friends")

    def admin(method: str, path: str, params: dict | None = None, body: dict | None = None):
        t = profiles.current.set(None)
        try:
            return jf._call(method, path, params, body)
        except JellyfinError as e:
            raise HTTPException(502, "Jellyfin didn't answer") from e
        finally:
            profiles.current.reset(t)

    def folders() -> dict[str, str]:
        """The libraries a friend may get, by name → id (never a private one)."""
        shut = {n.lower() for n in private()}
        return {
            f["Name"]: f["ItemId"]
            for f in admin("GET", "/Library/VirtualFolders") or []
            if f["Name"].lower() not in shut
        }

    def friends() -> list[dict]:
        return [u for u in admin("GET", "/Users") or [] if profiles.friends_account(u)]

    def friend(user_id: str) -> dict:
        found = next((u for u in friends() if u["Id"] == user_id), None)
        if not found:
            raise HTTPException(404, "No such friend")
        return found

    def checked(names: list[str], known: dict[str, str]) -> list[str]:
        missing = [n for n in names if n not in known]
        if missing:
            raise HTTPException(400, f"Not a library a friend can get: {', '.join(missing)}")
        return list(dict.fromkeys(names))

    def view(u: dict, by_id: dict[str, str], pending: dict[str, float]) -> dict:
        p = u.get("Policy") or {}
        return {
            "id": u["Id"],
            "name": u.get("Name") or "",
            "libraries": sorted(by_id[i] for i in p.get("EnabledFolders") or [] if i in by_id),
            "only_shared": bool(p.get("AllowedTags")),
            "enabled": not p.get("IsDisabled"),
            "mbps": round((p.get("RemoteClientBitrateLimit") or 0) / 1e6),
            "last_seen": (u.get("LastActivityDate") or "")[:10],
            "invited": u["Id"] in pending,
        }

    def cut_off(user_id: str) -> None:
        """Everything a friend holds ends now: sessions (and their Jellyfin tokens), cast links, invites."""
        for p in sessions.end_user(user_id):
            jf.sign_out(p.token, p.device)
        links.end(user_id)
        for old in invites.end(user_id):
            if tailscale:
                tailscale.revoke(old)

    def listing() -> dict:
        known = folders()
        by_id = {v: k for k, v in known.items()}
        pending = invites.pending()
        return {
            "libraries": sorted(known),
            "friends": sorted((view(u, by_id, pending) for u in friends()), key=lambda f: f["name"].lower()),
            "tailscale": bool(tailscale and tailscale.ready()),
            "app_link": app_link(),
        }

    @api.get("/api/friends")
    def list_friends(request: Request):
        owner(request)
        return listing()

    @api.post("/api/friends")
    def add_friend(body: NewFriend, request: Request):
        owner(request)
        if any((u.get("Name") or "").lower() == body.name.lower() for u in admin("GET", "/Users") or []):
            raise HTTPException(409, f"{body.name} already has an account")
        known = folders()
        wanted = checked(body.libraries, known)
        user = admin("POST", "/Users/New", body={"Name": body.name, "Password": secrets.token_urlsafe(24)})
        policy = (user.get("Policy") or {}) | {
            "IsAdministrator": False,
            "IsHidden": True,
            "IsDisabled": False,
            "EnableAllFolders": False,
            "EnabledFolders": [known[n] for n in wanted],
            "BlockedTags": [HIDDEN],
            "AllowedTags": [share_tag(body.name)] if body.only_shared else [],
            "EnableAllChannels": False,
            "EnabledChannels": [],
            "EnableLiveTvAccess": False,
            "EnableLiveTvManagement": False,
            "EnableContentDeletion": False,
            "EnableContentDeletionFromFolders": [],
            "EnableContentDownloading": False,
            "EnableCollectionManagement": False,
            "EnableSubtitleManagement": False,
            "EnableLyricManagement": False,
            "EnableMediaConversion": False,
            "EnablePublicSharing": False,
            "EnableRemoteControlOfOtherUsers": False,
            "EnableSharedDeviceControl": False,
            "EnableRemoteAccess": True,
            "RemoteClientBitrateLimit": body.mbps * 1_000_000,
            "MaxActiveSessions": 2,
            "LoginAttemptsBeforeLockout": 5,
        }
        admin("POST", f"/Users/{user['Id']}/Policy", body=policy)
        return next(f for f in listing()["friends"] if f["id"] == user["Id"])

    @api.patch("/api/friends/{user_id}")
    def change_friend(user_id: str, body: Change, request: Request):
        owner(request)
        u = friend(user_id)
        policy = dict(u.get("Policy") or {})
        if body.libraries is not None:
            known = folders()
            policy["EnabledFolders"] = [known[n] for n in checked(body.libraries, known)]
        if body.only_shared is not None:
            policy["AllowedTags"] = [share_tag(u["Name"])] if body.only_shared else []
        if body.mbps is not None:
            policy["RemoteClientBitrateLimit"] = body.mbps * 1_000_000
        if body.enabled is not None:
            policy["IsDisabled"] = not body.enabled
        policy |= {"IsAdministrator": False, "BlockedTags": sorted({*(policy.get("BlockedTags") or []), HIDDEN})}
        admin("POST", f"/Users/{user_id}/Policy", body=policy)
        if body.enabled is False:
            cut_off(user_id)
        return next(f for f in listing()["friends"] if f["id"] == user_id)

    @api.delete("/api/friends/{user_id}", status_code=204)
    def remove_friend(user_id: str, request: Request):
        owner(request)
        friend(user_id)
        cut_off(user_id)
        admin("DELETE", f"/Users/{user_id}")

    @api.post("/api/friends/{user_id}/password")
    def new_password(user_id: str, request: Request):
        """A new random password, shown once: for a Jellyfin app that can't sign in with a code."""
        owner(request)
        friend(user_id)
        password = secrets.token_urlsafe(12)
        admin("POST", "/Users/Password", {"userId": user_id}, {"NewPw": password})
        return {"password": password}

    @api.post("/api/friends/{user_id}/invite")
    def invite(user_id: str, request: Request):
        """The message to send a friend: Tailscale, the app, and a one-time join link."""
        owner(request)
        u = friend(user_id)
        if (u.get("Policy") or {}).get("IsDisabled"):
            raise HTTPException(409, "Turn this friend on first")
        made = tailscale.invite() if tailscale else None
        code, old = invites.mint(user_id, made[0] if made else "")
        for o in old:
            if tailscale:
                tailscale.revoke(o)
        join = f"mimirtv://join?server={quote(address(), safe='')}&code={code}"
        text = INVITE_TEXT.format(
            name=u["Name"],
            tailscale=made[1] if made else "I'll send it separately.",
            app=app_link() or "I'll send it separately.",
            join=join,
            days=INVITE_DAYS,
        )
        return {"text": text, "link": join, "tailscale": made[1] if made else ""}

    @api.get("/api/friends/title/{item_id}")
    def title_state(item_id: str, request: Request):
        """Whether a title is hidden from every friend, and the only-shared friends it is shared with."""
        owner(request)
        if not re.fullmatch(ID, item_id):
            raise HTTPException(404)
        t = profiles.current.set(None)
        try:
            kind, tags = jf.tags_of(item_id)
        except JellyfinError as e:
            raise HTTPException(502, "Jellyfin didn't answer") from e
        finally:
            profiles.current.reset(t)
        only = [u for u in friends() if (u.get("Policy") or {}).get("AllowedTags")]
        return {
            "hidden": HIDDEN in tags,
            "friends": [
                {"id": u["Id"], "name": u["Name"], "shared": share_tag(u["Name"]) in tags}
                for u in sorted(only, key=lambda u: u["Name"].lower())
            ],
            "kind": kind,
        }

    def retag(item_id: str, add: set[str], remove: set[str]) -> None:
        """The title and, for a show or a collection, everything in it (Jellyfin's lists show an only-shared friend
        only tagged items)."""
        me = jf.user_as_owner()
        ids = [item_id] + [
            c["Id"]
            for c in (admin("GET", "/Items", {"ParentId": item_id, "Recursive": "true", "userId": me}) or {}).get(
                "Items"
            )
            or []
        ]
        for i in ids:
            full = admin("GET", f"/Items/{i}", {"userId": me})
            tags = [x for x in full.get("Tags") or [] if x not in remove]
            tags += [x for x in sorted(add) if x not in tags]
            if tags != (full.get("Tags") or []):
                admin("POST", f"/Items/{i}", body=full | {"Tags": tags})

    @api.post("/api/friends/title")
    def change_title(body: TitleChange, request: Request):
        owner(request)
        if body.hidden is not None:
            retag(body.id, {HIDDEN} if body.hidden else set(), set() if body.hidden else {HIDDEN})
        if body.friend and body.shared is not None:
            tag = share_tag(friend(body.friend)["Name"])
            retag(body.id, {tag} if body.shared else set(), set() if body.shared else {tag})
        return title_state(body.id, request)

    # The friend door's own: an invite becomes a session.

    @api.post("/api/join")
    def join(body: Join, request: Request):
        if not profiles.friend_door(request):
            raise HTTPException(404)
        ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[-1]
        now = time.monotonic()
        tries[ip] = [t for t in tries.get(ip, []) if t > now - JOIN_WINDOW] + [now]
        if len(tries[ip]) > JOINS:
            raise HTTPException(429, "Too many tries. Wait a few minutes.")
        user_id = invites.take(body.code)
        u = next((x for x in friends() if x["Id"] == user_id), None) if user_id else None
        if not u or (u.get("Policy") or {}).get("IsDisabled"):
            raise HTTPException(404, "This invite was used or has ended. Ask for a new one.")
        try:
            signed = jf.sign_in_as(u["Id"], u["Name"])  # a fresh random password nobody sees
        except JellyfinError as e:
            raise HTTPException(502, "Jellyfin didn't answer") from e
        if not signed:
            raise HTTPException(502, "Jellyfin didn't sign them in")
        user, token, device = signed
        p = profiles.Profile(user["Id"], user.get("Name") or "", token, device, friend=True)
        return {"token": sessions.start(p), "name": p.name}

    return api
