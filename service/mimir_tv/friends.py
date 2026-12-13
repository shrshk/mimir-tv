"""Friends: the owner's admin for friends' Jellyfin accounts (the app's Settings > Friends, at home), their invites,
and a friend signing in their TV with a code.

A friend's account is a Jellyfin user that isn't an administrator and blocks the mimir-hidden tag (the mark that
tells a friend's account from a house profile): what jf-friend.py makes and what this makes, with the same policy
(hidden from the login screen, no downloads, deletes or management, a bitrate cap, 4 devices at once). What a friend
sees is whole libraries, picked per friend: never single titles. To share part of one, make it a library of its own
in Jellyfin. Nothing here reads or changes any other account, and the private libraries (Settings:
private_libraries) are never offered or given.

Admin routes answer only at the home door and only to the owner (a house profile gets 403); the friend door doesn't
list them, so friends get 404. Turning a friend off or removing them ends their sessions, cast links and invites at
once.

Invites: the owner sends one message (the app's share sheet) with the Tailscale invite, the app's install link and a
one-time join link, twice: mimirtv://join?server=…&code=… for the app, and the same at the friends' address
(https://tv.home.<domain>:8920/join?…) for the web app Caddy serves there, in any browser. The code is random, kept hashed, works once and ends after 7 days
or when a new one is made. POST /api/join at the friend door takes it: a fresh random password goes on the account
(nobody ever sees it) and the friend's phone gets a session. A friend's TV signs in with a code typed on that phone
(tvlink.py).
"""

import hashlib
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from mimir_tv import profiles
from mimir_tv.jellyfin import JellyfinError

HIDDEN = "mimir-hidden"
LIVE = "Live TV"  # picked like a library: Jellyfin's Live TV (its channels and guide), not a folder
# Set on every friend, and on an older friend at any change. A provider's .strm link names the resolver at the Wi-Fi
# name, which a friend's Jellyfin app can't reach: Jellyfin fetches remote links and passes them on instead.
PLAYBACK = {"ForceRemoteSourceTranscoding": True, "MaxActiveSessions": 4}
NAME = r"^[A-Za-z0-9][A-Za-z0-9 ._@-]{0,39}$"
INVITE_DAYS = 7
JOINS, JOIN_WINDOW = 10, 600  # join tries an address may make in the window
TAILSCALE_API = "https://api.tailscale.com/api/v2"


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class Invites:
    """Join codes, kept hashed in mimir-tv's database, with the Tailscale invite made beside each (to revoke it)."""

    def __init__(self, db: Path, days: Callable[[], int] = lambda: INVITE_DAYS):
        self.days = days  # how long an invite works (Settings: invite_days), read at each invite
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
                (digest(code), user_id, time.time() + self.days() * 86400, tailscale),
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


TAILSCALE_VAULT = "tailscale"


class TailscaleError(Exception):
    """Why Settings couldn't keep a token, said for the person."""


class Tailscale:
    """Share invites for this Mac, made with the owner's Tailscale API access token. The token is set in Settings >
    Friends and kept in the vault (vault.py: encrypted in mimir-tv's database, its key in the Keychain), as the
    providers' logins are: never in settings.json, a plain file or an answer. Tailscale makes it expire after at most
    90 days; Settings shows when. Without it, the owner shares the Mac by hand."""

    def __init__(self, vault, device: Callable[[], str], transport: httpx.BaseTransport | None = None):
        self.vault, self.device = vault, device
        self.http = httpx.Client(base_url=TAILSCALE_API, timeout=20, transport=transport)

    def _saved(self) -> dict:
        return self.vault.get(TAILSCALE_VAULT) or {}

    def ready(self) -> bool:
        return bool(self._saved().get("token")) and bool(self.device())

    def _auth(self, token: str = "") -> dict:
        return {"Authorization": f"Bearer {token or self._saved().get('token', '')}"}

    def status(self) -> dict:
        """What Settings shows: whether a token is saved (never it), this Mac's device id is known, and when it ends."""
        s = self._saved()
        return {"token": bool(s.get("token")), "device": bool(self.device()), "expires": s.get("expires", "")}

    def save(self, token: str) -> None:
        """Tried before it is kept: it must see this Mac. When it ends comes from Tailscale's own record of it."""
        token = token.strip()
        if not token:
            raise TailscaleError("Paste the API access token from Tailscale's admin page (Settings > Keys).")
        if not self.device():
            raise TailscaleError("This Mac's Tailscale device id isn't known yet: set up Tailscale on this Mac first.")
        try:
            r = self.http.get(f"/device/{self.device()}", headers=self._auth(token))
        except httpx.HTTPError as e:
            raise TailscaleError("Tailscale didn't answer. Try again.") from e
        if r.status_code in (401, 403):
            raise TailscaleError("Tailscale refused this token. Make a new API access token and paste it.")
        if r.status_code != 200:
            raise TailscaleError(f"Tailscale couldn't find this Mac with this token (it answered {r.status_code}).")
        expires = ""
        parts = token.split("-")
        if token.startswith("tskey-api-") and len(parts) > 3:
            try:
                k = self.http.get(f"/tailnet/-/keys/{parts[2]}", headers=self._auth(token))
                expires = str(k.json().get("expires", "")) if k.status_code == 200 else ""
            except (httpx.HTTPError, ValueError):
                expires = ""
        self.vault.put(TAILSCALE_VAULT, {"token": token, "expires": expires})

    def remove(self) -> None:
        self.vault.delete(TAILSCALE_VAULT)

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
        if not self._saved().get("token"):
            return
        try:
            self.http.delete(f"/device-invites/{invite_id}", headers=self._auth())
        except httpx.HTTPError:
            pass


class TailscaleToken(BaseModel):
    token: str = Field(..., max_length=500)


def settings_router(tailscale: Tailscale, allowed: Callable) -> APIRouter:
    """Settings > Friends: the Tailscale token, for those who may change settings only (a friend never reaches it)."""
    change = APIRouter(dependencies=[Depends(allowed)])

    @change.get("/api/settings/friends")
    def shown():
        return tailscale.status()

    @change.put("/api/settings/friends")
    def saved(body: TailscaleToken):
        try:
            tailscale.save(body.token)
        except TailscaleError as e:
            raise HTTPException(400, str(e)) from e
        return tailscale.status()

    @change.delete("/api/settings/friends", status_code=204)
    def removed():
        tailscale.remove()

    return change


class NewFriend(BaseModel):
    name: str = Field(pattern=NAME)
    libraries: list[str] = Field(max_length=50)
    mbps: int = Field(8, ge=1, le=100)


class Change(BaseModel):
    libraries: list[str] | None = Field(None, max_length=50)
    enabled: bool | None = None
    mbps: int | None = Field(None, ge=1, le=100)


class Join(BaseModel):
    code: str = Field(min_length=10, max_length=100)


INVITE_TEXT = """Hi {name}! Here's how to watch with mimir tv.

1. Install Tailscale on your phone and accept this invite: {tailscale}
2. Install mimir tv: {app}
   No app, or not on an iPhone? Use mimir tv in your browser instead.
3. Turn Tailscale on, then open one of these links:
   In the mimir tv app (or tap "Join with an invite" there and paste this whole message): {join}
   In a browser (phone, tablet or computer): {web}

The link works once and ends in {days} days. To sign in your TV's Jellyfin app, choose Quick Connect there and type
its code in mimir tv (Settings > Sign in a TV).{jellyfin}"""
JELLYFIN_LINE = "\nIn any Jellyfin app (phone, TV or computer), with Tailscale on, the server is {address}"


def router(
    jf,
    sessions: profiles.Sessions,
    invites: Invites,
    private: Callable[[], set[str]],
    address: Callable[[], str],
    app_link: Callable[[], str] = lambda: "",
    jellyfin_address: Callable[[], str] = lambda: "",
    tailscale: Tailscale | None = None,
    links: profiles.TailnetLinks | None = None,
    who=None,
    allowed: Callable[[Request], None] = lambda request: None,
) -> APIRouter:
    """address: the friends' address (https://tv.home.<domain>:8920). app_link: where friends install mimir tv (the
    TestFlight link; "" until there is one). links, who: each friend's Tailscale account (profiles.TailnetLinks,
    tailnet.Identity.caller), linked when they join from Tailscale. allowed: who may manage friends at the home door,
    as for Settings (wizard.allowed): an invite shares this Mac on Tailscale, so a guest on the Wi-Fi must not make one."""
    api = APIRouter()
    tries: dict[str, list[float]] = {}

    def owner(request: Request) -> None:
        if profiles.friend_door(request):
            raise HTTPException(404)
        if profiles.current.get():
            raise HTTPException(403, "Only the owner manages friends")
        allowed(request)  # as Settings: this Mac or the tailnet, never any device on the Wi-Fi

    def admin(method: str, path: str, params: dict | None = None, body: dict | None = None):
        t = profiles.current.set(None)
        try:
            return jf._call(method, path, params, body)
        except JellyfinError as e:
            raise HTTPException(502, "Jellyfin didn't answer") from e
        finally:
            profiles.current.reset(t)

    def folders() -> dict[str, str]:
        """The libraries a friend may get, by name → id: never a private one, nor Jellyfin's Collections (boxsets:
        the same titles again, grouped)."""
        shut = {n.lower() for n in private()}
        return {
            f["Name"]: f["ItemId"]
            for f in admin("GET", "/Library/VirtualFolders") or []
            if f["Name"].lower() not in shut and f.get("CollectionType") != "boxsets"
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
            "libraries": sorted(by_id[i] for i in p.get("EnabledFolders") or [] if i in by_id)
            + ([LIVE] if p.get("EnableLiveTvAccess") else []),
            "enabled": not p.get("IsDisabled"),
            "mbps": round((p.get("RemoteClientBitrateLimit") or 0) / 1e6),
            "last_seen": (u.get("LastActivityDate") or "")[:10],
            "invited": u["Id"] in pending,
        }

    def cut_off(user_id: str) -> None:
        """Everything a friend holds ends now: sessions (and their Jellyfin tokens), invites."""
        for p in sessions.end_user(user_id):
            jf.sign_out(p.token, p.device)
        if links is not None:
            links.unlink(user_id)
        for old in invites.end(user_id):
            if tailscale:
                tailscale.revoke(old)

    def listing() -> dict:
        known = folders()
        by_id = {v: k for k, v in known.items()}
        pending = invites.pending()
        return {
            "libraries": [*sorted(known), LIVE],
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
        wanted = checked(body.libraries, known | {LIVE: ""})
        user = admin("POST", "/Users/New", body={"Name": body.name, "Password": secrets.token_urlsafe(24)})
        policy = (user.get("Policy") or {}) | {
            "IsAdministrator": False,
            "IsHidden": True,
            "IsDisabled": False,
            "EnableAllFolders": False,
            "EnabledFolders": [known[n] for n in wanted if n != LIVE],
            "BlockedTags": [HIDDEN],
            "AllowedTags": [],
            "EnableAllChannels": False,
            "EnabledChannels": [],
            "EnableLiveTvAccess": LIVE in wanted,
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
            "LoginAttemptsBeforeLockout": 5,
            **PLAYBACK,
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
            wanted = checked(body.libraries, known | {LIVE: ""})
            policy["EnabledFolders"] = [known[n] for n in wanted if n != LIVE]
            policy["EnableLiveTvAccess"] = LIVE in wanted
        if body.mbps is not None:
            policy["RemoteClientBitrateLimit"] = body.mbps * 1_000_000
        if body.enabled is not None:
            policy["IsDisabled"] = not body.enabled
        policy |= PLAYBACK | {
            "IsAdministrator": False,
            "AllowedTags": [],
            "BlockedTags": sorted({*(policy.get("BlockedTags") or []), HIDDEN}),
        }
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
        server = quote(address(), safe="")
        join = f"mimirtv://join?server={server}&code={code}"
        web = f"{address()}/join?code={code}"  # the web app at the friends' address: its page knows the server
        text = INVITE_TEXT.format(
            name=u["Name"],
            tailscale=made[1] if made else "I'll send it separately.",
            app=app_link() or "I'll send it separately.",
            join=join,
            web=web,
            days=invites.days(),
            jellyfin=JELLYFIN_LINE.format(address=jellyfin_address()) if jellyfin_address() else "",
        )
        return {"text": text, "link": join, "web": web, "tailscale": made[1] if made else ""}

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
        if links is not None:
            _, account = profiles.tailnet_account(request, who)
            if account:
                links.link(user["Id"], account)  # joined from Tailscale: this account is theirs
        p = profiles.Profile(user["Id"], user.get("Name") or "", token, device, friend=True)
        return {"token": sessions.start(p), "name": p.name}

    @api.post("/api/tailnet-sign-in")
    def tailnet_sign_in(request: Request):
        """A friend's device on Tailscale signs in as the profile linked to its Tailscale account, with no password
        (their TV just opens signed in). 404: no profile is linked to this account (sign in or join first)."""
        if not profiles.friend_door(request) or links is None:
            raise HTTPException(404)
        _, account = profiles.tailnet_account(request, who)
        user_id = links.user_of(account) if account else ""
        u = next((x for x in jf.accounts() if x["Id"] == user_id), None) if user_id else None
        if not u or not profiles.friends_account(u) or (u.get("Policy") or {}).get("IsDisabled"):
            raise HTTPException(404, "No profile is linked to this Tailscale account")
        try:
            signed = jf.sign_in_as(u["Id"], u["Name"])  # a fresh random password nobody sees, as an invite does
        except JellyfinError as e:
            raise HTTPException(502, "Jellyfin didn't answer") from e
        if not signed:
            raise HTTPException(502, "Jellyfin didn't sign them in")
        user, token, device = signed
        p = profiles.Profile(user["Id"], user.get("Name") or "", token, device, friend=True)
        return {"token": sessions.start(p), "name": p.name}

    return api
