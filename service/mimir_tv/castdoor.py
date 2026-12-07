"""The cast door: a friend's plain Chromecast (no Tailscale) plays a provider's title through one public link.

A Chromecast can't sign in or send headers; it only fetches a URL. So the friend's phone, signed in at the friend door
(profiles.py), asks POST /api/jf/cast and mimir-tv mints a link: a random 256-bit token, kept hashed, bound to that
friend, one item and an expiry (the title's length + 2 hours). Its access check happens then: Jellyfin, asked as the
friend, must show them the item (their libraries, the mimir-hidden and mimir-share-* tags).

The door is this module's own small app, in its own process on 127.0.0.1 (python -m mimir_tv.castdoor), published by
Tailscale Funnel on a node of its own with a random name, under /c only. It answers just:

    GET/HEAD /c/<token>/video   302 to the provider's freshly signed link: the video never passes through here
    GET/HEAD /c/<token>/art     the title's poster

and 404 to everything else: no listing, no titles, no API. The first address that opens a link owns it; any other
address gets 404. A link ends at its expiry, when the friend casts something else or signs out, and when their
account is removed or disabled in Jellyfin. Wrong tokens are limited per address. Each answer is logged with the
friend's name and nothing about the title or the token.

Only provider titles cast here (a .strm file with an https link): anything else would need the home upload to relay
its bytes. Those cast to a friend's TV that runs Tailscale and the Jellyfin app instead.
"""

import hashlib
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

TOKEN = re.compile(r"/c/([A-Za-z0-9_-]{43})/(video|art)")
EXTRA_SECONDS = 2 * 3600  # a link outlives its title by this much (pauses, a late start)
LINK_CACHE = 600  # a provider's signed link is asked for again after this many seconds
MISSES, MISS_WINDOW = 20, 600  # wrong tokens an address may try in the window before every answer is 404 unasked
CORS = {"access-control-allow-origin": "*", "cache-control": "no-store"}


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Link:
    user_id: str
    name: str
    item_id: str
    src: str  # the .strm file's resolver link (the provider's link is asked for from it at each open)


class CastLinks:
    """The links minted for friends, in mimir-tv's database (mimir-tv writes them, the door reads and locks them)."""

    def __init__(self, db: Path):
        self.db = sqlite3.connect(db, check_same_thread=False, timeout=10)
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS cast_links (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL,"
                " item_id TEXT NOT NULL, src TEXT NOT NULL, until REAL NOT NULL, ip TEXT NOT NULL DEFAULT '')"
            )

    def mint(self, user_id: str, name: str, item_id: str, src: str, seconds: float) -> str:
        """A new link for this friend and item; their earlier links end (one cast at a time)."""
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock, self.db:
            self.db.execute("DELETE FROM cast_links WHERE user_id = ? OR until < ?", (user_id, now))
            self.db.execute(
                "INSERT INTO cast_links VALUES (?, ?, ?, ?, ?, ?, '')",
                (digest(token), user_id, name, item_id, src, now + seconds),
            )
        return token

    def end(self, user_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM cast_links WHERE user_id = ?", (user_id,))

    def open(self, token: str, ip: str) -> Link | None:
        """The link, for the address that first opened it; None when unknown, ended or another address's."""
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT user_id, name, item_id, src, until, ip FROM cast_links WHERE hash = ?", (digest(token),)
            ).fetchone()
            if not row:
                return None
            if row[4] < time.time():
                self.db.execute("DELETE FROM cast_links WHERE hash = ?", (digest(token),))
                return None
            if not row[5]:
                self.db.execute("UPDATE cast_links SET ip = ? WHERE hash = ?", (ip, digest(token)))
            elif row[5] != ip:
                return None
        return Link(*row[:4])


class Cached:
    """A callable's answers kept for a while, per argument."""

    def __init__(self, fn: Callable, seconds: float):
        self.fn, self.seconds, self.kept = fn, seconds, {}

    def __call__(self, key, *args):
        hit = self.kept.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        value = self.fn(*args) if args else self.fn(key)
        self.kept = {k: v for k, v in self.kept.items() if v[0] > time.monotonic()}
        if value is not None:  # no answer: asked again next time
            self.kept[key] = (time.monotonic() + self.seconds, value)
        return value


def door_app(
    links: CastLinks,
    account: Callable[[str], bool],
    provider: Callable[[str], str | None],
    poster: Callable[[str], tuple[bytes, str] | None],
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True),
) -> Starlette:
    """account(user id): whether the friend's Jellyfin account is still there and enabled. provider(src): the
    provider's freshly signed link for a .strm's resolver link (None: none). poster(item id): its image and type."""
    allowed = Cached(account, 60)
    signed = Cached(lambda src: provider(src), LINK_CACHE)
    misses: dict[str, list[float]] = {}

    def missed(ip: str) -> Response:
        now = time.monotonic()
        misses[ip] = [t for t in misses.get(ip, []) if t > now - MISS_WINDOW] + [now]
        return PlainTextResponse("Not Found", 404)

    async def answer(request: Request) -> Response:
        ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[-1]
        ip = ip.strip()
        m = TOKEN.fullmatch(request.url.path)
        if request.method not in ("GET", "HEAD") or not m:
            return PlainTextResponse("Not Found", 404)
        now = time.monotonic()
        if len([t for t in misses.get(ip, []) if t > now - MISS_WINDOW]) >= MISSES:
            return PlainTextResponse("Not Found", 404)
        token, kind = m.groups()
        link = links.open(token, ip)
        if not link or not allowed(link.user_id):
            return missed(ip)
        if kind == "art":
            found = poster(link.item_id)
            log(f"cast door: {link.name} art {'200' if found else '404'}")
            if not found:
                return PlainTextResponse("Not Found", 404)
            return Response(found[0], media_type=found[1], headers=CORS)
        where = signed(token, link.src)
        log(f"cast door: {link.name} video {'302' if where else '502'}")
        if not where:
            return PlainTextResponse("The provider didn't answer", 502, headers=CORS)
        return RedirectResponse(where, 302, headers=CORS)

    methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    return Starlette(routes=[Route("/{path:path}", answer, methods=methods)])


def main() -> None:
    """The door's own process (its LaunchAgent): 127.0.0.1:<cast_door_port>, which Funnel publishes under /c."""
    import httpx
    import uvicorn

    from mimir_tv import settings
    from mimir_tv.app import provider_link

    config = settings.config_dir()
    cfg = settings.load(config)
    data = Path(os.environ.get("MIMIR_TV_DATA", Path.home() / "Library/Application Support/mimir-tv"))
    key = (config / "jellyfin-api-key").read_text().strip()
    jf = httpx.Client(
        base_url=cfg["jellyfin_url"], headers={"Authorization": f'MediaBrowser Token="{key}"'}, timeout=30
    )

    def account(user_id: str) -> bool:
        try:
            r = jf.get(f"/Users/{user_id}")
        except httpx.HTTPError:
            return False
        return r.status_code == 200 and not (r.json().get("Policy") or {}).get("IsDisabled")

    def poster(item_id: str) -> tuple[bytes, str] | None:
        try:
            r = jf.get(f"/Items/{item_id}/Images/Primary", params={"maxWidth": 600, "quality": 85})
        except httpx.HTTPError:
            return None
        return (r.content, r.headers.get("content-type", "image/jpeg")) if r.status_code == 200 else None

    app = door_app(
        CastLinks(data / "mimir-tv.db"),
        account,
        lambda src: provider_link(src, cfg["resolver_port"]),
        poster,
    )
    # No access log: every path holds a token.
    uvicorn.run(app, host="127.0.0.1", port=cfg["cast_door_port"], access_log=False)


if __name__ == "__main__":
    main()
