"""The link to the mimir tv app on a TV: "Play on TV" plays inside mimir tv, not in a Jellyfin client.

The TV app (the Exact app, app/, on Android TV) keeps GET /api/tv/listen?name=<this TV's name> open: an event stream
that carries {"kind": "play", "id": <item>} when a phone plays something on that TV, and a keep-alive comment every
15 seconds. mimir-tv keeps, per account, the TVs listening now: the owner's (and a house profile's) at the home door,
a friend's own at the friend door, so a friend's phone lists and reaches only their own TVs.

The app acknowledges each play at once (POST /api/tv/ack): a TV that went away without closing its stream (asleep, its
app closed by an install) can leave a link that takes messages and shows nothing, so "Play on TV" waits a few seconds
for the acknowledgement, and without one drops that link and opens the app again (jf_routes.on_tv).

A friend's TV signs in the way Jellyfin's Quick Connect does: at the friend door with no session the app asks
POST /api/tv/pair (open, limited) for a 6-digit code it shows and a secret it keeps; the friend types the code on their
signed-in phone (POST /api/tv-code, friends.py); the TV's next POST /api/tv/pair/check with the secret gets its own
session for that friend, once. Codes end after 5 minutes.
"""

import asyncio
import json
import secrets
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from mimir_tv import profiles
from mimir_tv.jellyfin import JellyfinError

KEEP_ALIVE = 15.0
PAIR_SECONDS = 300
PAIRS, PAIR_WINDOW = 10, 600  # pairing codes an address may ask for in the window


@dataclass
class Listener:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue
    since: float = field(default_factory=time.time)


@dataclass
class Pairing:
    code: str
    until: float
    approved: profiles.Profile | None = None  # the friend who typed the code


def account() -> str:
    """Whose TVs a request reaches: a friend's own, or the house's ("") for anyone at the home door."""
    return profiles.who() if profiles.friend() else ""


class TvLink:
    """The mimir tv apps listening now, per account ("" is the owner) and TV name; and TV pairing codes."""

    def __init__(self):
        self.lock = threading.Condition()
        self.tvs: dict[str, dict[str, Listener]] = {}
        self.acked: dict[tuple[str, str], float] = {}  # (account, item) → when a TV app said it got that play
        self.pairs: dict[str, Pairing] = {}  # secret → its code and who approved it

    def names(self, account: str) -> list[str]:
        with self.lock:
            return sorted(self.tvs.get(account, {}))

    def _find(self, account: str, name: str) -> Listener | None:
        found = self.tvs.get(account, {})
        if not name:
            return next(iter(found.values()), None) if len(found) == 1 else None
        return next((v for k, v in found.items() if k.casefold() == name.strip().casefold()), None)

    def send(self, account: str, name: str, message: dict) -> str | None:
        """Down that TV's stream: the name it listens under, or None when no mimir tv app by that name is listening on
        this account. An empty name means the only TV listening, if there is just one."""
        with self.lock:
            tv = self._find(account, name)
            key = next((k for k, v in self.tvs.get(account, {}).items() if v is tv), None)
        if not tv:
            return None
        tv.loop.call_soon_threadsafe(tv.queue.put_nowait, message)
        return key

    def ack(self, account: str, item: str) -> None:
        """A TV app on this account got the play of this item."""
        with self.lock:
            self.acked[(account, item)] = time.monotonic()
            self.lock.notify_all()

    def wait_ack(self, account: str, item: str, since: float, seconds: float) -> bool:
        """Until a TV app acknowledges this play (sent at `since`, time.monotonic)."""
        end = time.monotonic() + seconds
        with self.lock:
            while self.acked.get((account, item), 0) < since:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.lock.wait(left)
        return True

    def drop(self, account: str, name: str) -> None:
        """A link that took a play and never acknowledged it: gone, so the TV counts as not listening."""
        with self.lock:
            old = self.tvs.get(account, {}).pop(name, None)
        if old:
            old.loop.call_soon_threadsafe(old.queue.put_nowait, None)

    def wait(self, account: str, name: str, seconds: float) -> bool:
        """Until a TV by that name listens on this account (after the app was opened over ADB)."""
        end = time.monotonic() + seconds
        with self.lock:
            while not self._find(account, name):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.lock.wait(left)
        return True

    async def listen(self, account: str, name: str, request: Request) -> AsyncIterator[str]:
        me = Listener(asyncio.get_running_loop(), asyncio.Queue())
        with self.lock:
            old = self.tvs.setdefault(account, {}).pop(name, None)
            self.tvs[account][name] = me
            self.lock.notify_all()
        if old:  # the same TV again (it reconnected): the old stream ends
            old.loop.call_soon_threadsafe(old.queue.put_nowait, None)
        try:
            yield ": linked\n\n"
            while True:
                try:
                    message = await asyncio.wait_for(me.queue.get(), KEEP_ALIVE)
                except TimeoutError:
                    if await request.is_disconnected():
                        return
                    yield ": keep-alive\n\n"
                    continue
                if message is None:
                    return
                yield f"data: {json.dumps(message)}\n\n"
        finally:
            with self.lock:
                if self.tvs.get(account, {}).get(name) is me:
                    del self.tvs[account][name]

    def pair(self) -> tuple[str, str]:
        """A new code for a TV to show, and the secret it checks with."""
        now = time.time()
        with self.lock:
            self.pairs = {s: p for s, p in self.pairs.items() if p.until > now}
            taken = {p.code for p in self.pairs.values()}
            code = next(c for c in (f"{secrets.randbelow(10**6):06d}" for _ in range(100)) if c not in taken)
            secret = secrets.token_urlsafe(24)
            self.pairs[secret] = Pairing(code, now + PAIR_SECONDS)
        return code, secret

    def approve(self, code: str, friend: profiles.Profile) -> bool:
        """A friend's phone typed this code: True when a TV is showing it."""
        with self.lock:
            p = next((p for p in self.pairs.values() if p.code == code and p.until > time.time()), None)
            if p:
                p.approved = friend
        return p is not None

    def take(self, secret: str) -> profiles.Profile | None:
        """The friend who approved this TV, once; None while waiting (or when the code ended)."""
        with self.lock:
            p = self.pairs.get(secret)
            if not p or not p.approved:
                return None
            del self.pairs[secret]
        return p.approved


class PairCheck(BaseModel):
    secret: str = Field(min_length=10, max_length=100)


class Ack(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")


class TvCode(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


def router(link: TvLink, sessions: profiles.Sessions | None, jf) -> APIRouter:
    api = APIRouter()
    asked: dict[str, list[float]] = {}

    @api.get("/api/tv/listen")
    async def listen(request: Request, name: str = Query(min_length=1, max_length=60)):
        """A mimir tv app on a TV, waiting for "Play on TV" (an event stream)."""
        return StreamingResponse(
            link.listen(account(), name.strip(), request),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @api.post("/api/tv/ack", status_code=204)
    def ack(body: Ack):
        """The mimir tv app on a TV got a play (from its stream)."""
        link.ack(account(), body.id)

    @api.post("/api/tv/pair")
    def pair(request: Request):
        """A friend's TV with no session asks for a code to show (friend door only)."""
        if not profiles.friend_door(request):
            raise HTTPException(404)
        ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[-1]
        now = time.monotonic()
        asked[ip] = [t for t in asked.get(ip, []) if t > now - PAIR_WINDOW] + [now]
        if len(asked[ip]) > PAIRS:
            raise HTTPException(429, "Too many tries. Wait a few minutes.")
        code, secret = link.pair()
        return {"code": code, "secret": secret, "seconds": PAIR_SECONDS}

    @api.post("/api/tv/pair/check")
    def pair_check(body: PairCheck, request: Request):
        """The TV asks whether its code was typed on the friend's phone: then its own session, once."""
        if not profiles.friend_door(request) or sessions is None:
            raise HTTPException(404)
        friend = link.take(body.secret)
        if not friend:
            return {"token": ""}
        # The TV gets its own Jellyfin sign-in under the friend's account (a new device): a fresh random password
        # nobody sees, as an invite does, so signing either one out leaves the other signed in.
        signed = jf.sign_in_as(friend.id, friend.name)
        if not signed:
            raise HTTPException(502, "Jellyfin didn't sign the TV in")
        user, token, device = signed
        p = profiles.Profile(user["Id"], user.get("Name") or "", token, device, friend=True)
        return {"token": sessions.start(p), "name": p.name}

    @api.post("/api/tv-code")
    def tv_code(body: TvCode):
        """A friend signs in their TV on their phone: the code the mimir tv app on it shows, or the one a Jellyfin app
        shows (Quick Connect), authorized as the friend."""
        if not profiles.friend():
            raise HTTPException(404)
        if link.approve(body.code, profiles.current.get()):
            return {"ok": True}
        try:
            jf._call("POST", "/QuickConnect/Authorize", {"code": body.code})
        except JellyfinError as e:
            raise HTTPException(404, "No TV is showing that code. Check it, or start again on the TV.") from e
        return {"ok": True}

    return api
