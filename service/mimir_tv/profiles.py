"""Profiles: each Jellyfin user is a mimir tv profile, and friends sign in through their own door.

Doors: Caddy's friends' port (reached only by people the Air is shared with over Tailscale) sets X-Mimir-Door:
friend on every request and drops any copy the client sent. Without that header a request came in the home door and
is the owner's, as before.

At the friend door:
- only FRIEND_ROUTES answer (everything else is 404: settings, libraries, TVs, doodles, alerts, casting, providers,
  the assistant's endpoint, the web page);
- every route but sign-in needs a session: POST /api/login with a Jellyfin name and password gives a token, sent as
  "Authorization: Bearer <token>" or, for players and images that can't send headers, ?mt=<token>;
- an administrator can't sign in (the owner uses the home door);
- the request runs as that Jellyfin user (current): Jellyfin itself then decides what they may see (their
  libraries) and keeps their own Continue watching, Next up and My list.

At the home door (the owner's devices), no session is the owner, as before. Another profile of the house (a Jellyfin
user that isn't a friend's: jf-friend.py gives every friend's account the mimir-hidden blocked tag) signs in there the
same way and keeps every home feature; picking the
owner again just signs out. GET /api/profiles lists them for the app's picker.

Sessions are kept hashed in mimir-tv's database, with the Jellyfin token they stand for (never sent back out), and
each one works only at the door it was made at.
"""

import hashlib
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from mimir_tv.hls import caller_ip, from_tailnet

DOOR = "x-mimir-door"
SESSION_DAYS = 90
ID = r"[0-9a-f]{32}"

# (method, path) the friend door answers; anything else is 404 there.
FRIEND_ROUTES = [
    (m, re.compile(p))
    for m, p in [
        ("POST", r"/api/login"),
        ("POST", r"/api/join"),
        ("POST", r"/api/tailnet-sign-in"),
        ("POST", r"/api/tv-code"),
        ("GET", r"/api/tv/listen"),
        ("POST", r"/api/tv/ack"),
        ("POST", r"/api/tv/pair(/check)?"),
        ("POST", r"/api/logout"),
        ("GET", r"/api/me"),
        ("GET", r"/api/connectors"),
        ("GET", r"/api/jf/home"),
        ("GET", r"/api/jf/search"),
        ("GET", r"/api/jf/browse"),
        ("GET", r"/api/jf/title"),
        ("GET", r"/api/jf/people"),
        ("GET", r"/api/jf/(channels|live|programmes)"),  # Live TV: Jellyfin refuses a friend without it
        ("GET", rf"/api/jf/(show|next|person|play)/{ID}"),
        ("GET", rf"/api/jf/subtitles/{ID}(/[0-9]{{1,3}})?"),
        ("GET", rf"/api/jf/resume/{ID}"),
        ("DELETE", rf"/api/jf/resume/{ID}"),
        ("POST", r"/api/jf/(watched|playing|tv|cast)"),
        ("GET", r"/api/jf/list"),
        ("POST", r"/api/jf/list"),
        ("DELETE", r"/api/jf/list"),
        ("GET", r"/jf/(Videos|Items)/.*"),
        ("OPTIONS", r"/jf/(Videos|Items)/.*"),
    ]
]
OPEN = {
    ("POST", "/api/login"),
    ("POST", "/api/join"),
    ("POST", "/api/tailnet-sign-in"),
    ("POST", "/api/tv/pair"),
    ("POST", "/api/tv/pair/check"),
}
ITEM_ID = re.compile(ID)
IMAGE = re.compile(rf"/jf/Items/{ID}/Images/\w+(/\d+)?")  # Jellyfin serves images to anyone; no session needed


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    token: str  # the Jellyfin token this session stands for
    device: str  # the Jellyfin device id it signed in as
    friend: bool = True  # signed in at the friend door; False: another profile of the house, at the home door


current: ContextVar[Profile | None] = ContextVar("profile", default=None)


def who() -> str:
    """The profile a request runs as: a Jellyfin user id, or "" for the owner (the home door)."""
    p = current.get()
    return p.id if p else ""


def friend() -> bool:
    """Whether this request is a signed-in friend's (at their door), not the owner's or a house profile's."""
    p = current.get()
    return bool(p and p.friend)


def friends_account(user: dict) -> bool:
    """A Jellyfin account jf-friend.py made: it blocks the mimir-hidden tag (an administrator never is one)."""
    policy = user.get("Policy") or {}
    return not policy.get("IsAdministrator") and "mimir-hidden" in (policy.get("BlockedTags") or [])


def friend_door(request: Request) -> bool:
    return request.headers.get(DOOR) == "friend"


def allowed(method: str, path: str) -> bool:
    return any(method == m and p.fullmatch(path) for m, p in FRIEND_ROUTES)


def bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else request.query_params.get("mt", "")


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Sessions:
    def __init__(self, db: Path, days: Callable[[], int] = lambda: SESSION_DAYS):
        self.days = days  # how long a friend stays signed in unused (Settings: session_days), read at each check
        self.db = sqlite3.connect(db, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL,"
                " jf_token TEXT NOT NULL, device TEXT NOT NULL, made REAL NOT NULL, used REAL NOT NULL)"
            )
            if "door" not in [c[1] for c in self.db.execute("PRAGMA table_info(sessions)")]:
                self.db.execute("ALTER TABLE sessions ADD COLUMN door TEXT NOT NULL DEFAULT 'friend'")

    def start(self, p: Profile) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (digest(token), p.id, p.name, p.token, p.device, now, now, "friend" if p.friend else "home"),
            )
        return token

    def find(self, token: str) -> Profile | None:
        if not token:
            return None
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT user_id, name, jf_token, device, used, door FROM sessions WHERE hash = ?", (digest(token),)
            ).fetchone()
            if not row:
                return None
            if row[4] < time.time() - self.days() * 86400:
                self.db.execute("DELETE FROM sessions WHERE hash = ?", (digest(token),))
                return None
            self.db.execute("UPDATE sessions SET used = ? WHERE hash = ?", (time.time(), digest(token)))
        return Profile(*row[:4], friend=row[5] == "friend")

    def end_user(self, user_id: str) -> list[Profile]:
        """Ends every session of one account (a friend turned off or removed); the ones it ended."""
        with self.lock, self.db:
            rows = self.db.execute(
                "SELECT user_id, name, jf_token, device, door FROM sessions WHERE user_id = ?", (user_id,)
            ).fetchall()
            self.db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return [Profile(*r[:4], friend=r[4] == "friend") for r in rows]

    def end(self, token: str) -> Profile | None:
        p = self.find(token)
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE hash = ?", (digest(token),))
        return p


class TailnetLinks:
    """Each friend profile's Tailscale account (its user id from `tailscale whois`), linked when they join or first
    sign in from Tailscale. A linked profile signs in from that account with no password (POST
    /api/tailnet-sign-in) and from no other: a password or a session token used from another Tailscale account is
    refused. One account links one profile (the newest)."""

    def __init__(self, db: Path):
        self.db = sqlite3.connect(db, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS tailnet_links (user_id TEXT PRIMARY KEY, ts_user TEXT NOT NULL UNIQUE)"
            )

    def link(self, user_id: str, ts_user: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM tailnet_links WHERE ts_user = ? OR user_id = ?", (ts_user, user_id))
            self.db.execute("INSERT INTO tailnet_links VALUES (?, ?)", (user_id, ts_user))

    def ts_of(self, user_id: str) -> str:
        with self.lock:
            row = self.db.execute("SELECT ts_user FROM tailnet_links WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else ""

    def user_of(self, ts_user: str) -> str:
        with self.lock:
            row = self.db.execute("SELECT user_id FROM tailnet_links WHERE ts_user = ?", (ts_user,)).fetchone()
        return row[0] if row else ""

    def unlink(self, user_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM tailnet_links WHERE user_id = ?", (user_id,))


def tailnet_account(request: Request, who) -> tuple[bool, str]:
    """(whether the caller came over Tailscale, its person's Tailscale user id: "" when unknown or a tagged device).
    who(address): tailnet.Identity.caller."""
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for")
    if who is None or not from_tailnet(peer, forwarded):
        return False, ""
    c = who(caller_ip(peer, forwarded))
    return True, (c.user_id if c and not c.tagged else "")


OTHER_ACCOUNT = "This profile signs in only from its own Tailscale account"


class Login(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(max_length=200)


def router(
    jf,
    sessions: Sessions,
    private: Callable[[], set[str]] = set,
    links: TailnetLinks | None = None,
    who=None,
    jellyfin: Callable[[], str] = lambda: "",
) -> APIRouter:
    """private: the libraries no friend ever gets (their posters stay hidden from anyone without a token too).
    jellyfin: what a friend types as the server in a Jellyfin app (friends_jellyfin_address), shown to friends."""
    api = APIRouter()

    @api.get("/api/gate")
    def jellyfin_gate(request: Request):
        """Caddy asks before Jellyfin answers on the friends' port (forward_auth): Jellyfin hands any item to any
        signed-in user by id, so a friend's token may name only items in their own libraries. A request without a
        token may name no item of a private library (posters are open to anyone). 200 lets it through."""
        uri = urlsplit(request.headers.get("x-forwarded-uri", "/"))
        query = parse_qsl(uri.query, keep_blank_values=True)
        items = named_items(uri.path, query)
        if not items:
            return {"ok": True}
        user = jf.who_is(jellyfin_token(request, query))
        if user and (user.get("Policy") or {}).get("IsAdministrator"):
            return {"ok": True}
        if user:
            t = current.set(Profile(user["Id"], user.get("Name") or "", jellyfin_token(request, query), ""))
            try:
                ok = all(jf.visible(i) for i in items - {user["Id"]})
            finally:
                current.reset(t)
        else:
            ok = not any(jf.in_library(i, private()) for i in items)
        if not ok:
            raise HTTPException(403)
        return {"ok": True}

    @api.post("/api/login")
    def login(body: Login, request: Request):
        """Sign in with a Jellyfin name and password: a friend at the friend door, another profile of the house at
        the home door (a friend's account never gets the home door's rights)."""
        at_friend_door = friend_door(request)
        signed = jf.authenticate(body.name, body.password)  # None: wrong name or password
        if not signed:
            raise HTTPException(401, "Wrong name or password")
        user, token, device = signed
        policy = user.get("Policy") or {}
        refused = (
            "This account signs in at home, not here"
            if at_friend_door and policy.get("IsAdministrator")
            else "This is a friend's account: it signs in at the friends' address"
            if not at_friend_door and friends_account(user)
            else ""
        )
        if at_friend_door and links is not None and not refused:
            over, account = tailnet_account(request, who)
            bound = links.ts_of(user["Id"])
            if over and bound and account != bound:
                refused = OTHER_ACCOUNT
            elif over and account and not bound:
                links.link(user["Id"], account)  # first sign-in from Tailscale: this account is theirs
        if refused:
            jf.sign_out(token, device)
            raise HTTPException(403, refused)
        p = Profile(user["Id"], user.get("Name") or "", token, device, friend=at_friend_door)
        return {"token": sessions.start(p), "name": p.name}

    @api.post("/api/logout", status_code=204)
    def logout(request: Request):
        p = sessions.end(bearer(request))
        if p:
            jf.sign_out(p.token, p.device)

    @api.get("/api/me")
    def me(request: Request):
        """Who this is: the owner at home, another profile of the house, or the signed-in friend (the app hides what
        friends can't use)."""
        p = current.get()
        if not p:
            return {"role": "owner", "name": ""}
        if p.friend:
            user = jf.who_is(p.token) or {}
            live = bool((user.get("Policy") or {}).get("EnableLiveTvAccess"))  # the owner picked Live TV for them
            return {"role": "friend", "name": p.name, "jellyfin": jellyfin(), "live": live}
        return {"role": "profile", "name": p.name}

    @api.get("/api/profiles")
    def profiles():
        """The house's profiles for the home picker: the owner first, then every Jellyfin user that isn't a friend's
        or disabled. password: whether picking it asks for one. Home door only."""
        owner = jf.user_as_owner()
        found = []
        for u in jf.accounts():
            if friends_account(u) or (u.get("Policy") or {}).get("IsDisabled"):
                continue
            found.append(
                {
                    "id": u["Id"],
                    "name": u.get("Name") or "",
                    "owner": u["Id"] == owner,
                    "password": bool(u.get("HasPassword")),
                }
            )
        return sorted(found, key=lambda x: (not x["owner"], x["name"].lower()))

    return api


GUID = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")
# Query keys that name items. Others carry random ids that are no item (a play session, an image tag, a device).
ITEM_KEYS = {"id", "ids", "parentid", "itemid", "itemids", "mediasourceid", "startitemid", "seriesid", "seasonid"}
# A path segment after these is a user, session... id; after "hls", a remuxed stream's playlist id (its item is before).
NOT_ITEMS = {"users", "sessions", "devices", "auth", "hls"}


def named_items(path: str, query: list[tuple[str, str]]) -> set[str]:
    """The item ids a request names: in its path (not a user's or session's id) or in the query keys that name
    items, as Jellyfin's 32-hex form. A body's id is checked by its route."""
    found, parts = set(), path.split("/")
    for before, part in zip(["", *parts], parts):
        if before.lower() not in NOT_ITEMS and GUID.fullmatch(part):
            found.add(part.replace("-", "").lower())
    for k, v in query:
        if k.lower() in ITEM_KEYS:
            found |= {x.replace("-", "").lower() for x in GUID.findall(v)}
    return found


TOKEN = re.compile(r'Token="([^"]+)"')


def jellyfin_token(request: Request, query: list[tuple[str, str]]) -> str:
    """The Jellyfin token a client sent, wherever its app puts it."""
    for h in ("authorization", "x-emby-authorization"):
        m = TOKEN.search(request.headers.get(h, ""))
        if m:
            return m.group(1)
    for h in ("x-emby-token", "x-mediabrowser-token"):
        if request.headers.get(h):
            return request.headers[h]
    return next((v for k, v in query if k.lower() in ("api_key", "apikey")), "")


NOT_THE_HOUSE = (
    "This Tailscale account isn't one of this house's. Friends use the friends' address from their invite; "
    "someone in the house is added in Settings (house_tailscale_logins)."
)


def home_door(of_house: Callable[[str], bool]):
    """At the home door (the owner's side), a caller over Tailscale must be one of the house's own accounts
    (tailnet.py): a friend the server is shared with has a tailnet address too. Callers on the home network and on
    this Mac are let in as before; the friend door has its own rules (door, below)."""

    async def middleware(request: Request, call_next):
        # Caddy's Jellyfin check (forward_auth on the friends' port) carries the friend's address and answers
        # everyone: it only says whether a request may reach an item (jellyfin_gate).
        if not friend_door(request) and request.url.path != "/api/gate":
            peer = request.client.host if request.client else ""
            forwarded = request.headers.get("x-forwarded-for")
            if from_tailnet(peer, forwarded) and not await run_in_threadpool(of_house, caller_ip(peer, forwarded)):
                return JSONResponse({"detail": NOT_THE_HOUSE}, 403)
        return await call_next(request)

    return middleware


def door(
    sessions: Sessions | None,
    visible: Callable[[str], bool] = lambda item_id: True,
    links: TailnetLinks | None = None,
    who=None,
):
    """The friend door, as an app middleware: refuses what friends can't use and runs the rest as the friend.
    visible(item id): whether the friend may reach it (asked as the friend); a request naming any other is 404."""

    async def middleware(request: Request, call_next):
        if not friend_door(request):
            # Home: the owner, or the house profile this device picked (a friend's session counts for nothing here).
            p = sessions.find(bearer(request)) if sessions is not None and bearer(request) else None
            if not p or p.friend:
                return await call_next(request)
            token = current.set(p)
            try:
                return await call_next(request)
            finally:
                current.reset(token)
        method, path = request.method, request.url.path
        if sessions is None or not (allowed(method, path) or (method == "HEAD" and allowed("GET", path))):
            return JSONResponse({"detail": "Not Found"}, 404)
        if (method, path) in OPEN or IMAGE.fullmatch(path):
            return await call_next(request)
        p = sessions.find(bearer(request))
        if not p or not p.friend:
            return JSONResponse({"detail": "Sign in first"}, 401)
        if links is not None and (bound := links.ts_of(p.id)):
            # A linked profile's session works only from its own Tailscale account (a copied token is no use).
            over, account = await run_in_threadpool(tailnet_account, request, who)
            if over and account != bound:
                return JSONResponse({"detail": OTHER_ACCOUNT}, 401)
        token = current.set(p)
        try:
            for item_id in named_items(path, request.query_params.multi_items()):
                if not await run_in_threadpool(visible, item_id):
                    return JSONResponse({"detail": "Not Found"}, 404)
            return await call_next(request)
        finally:
            current.reset(token)

    return middleware
