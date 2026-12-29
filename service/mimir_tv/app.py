"""mimir-tv web app: Home, search and My list across the home library (Jellyfin), the streaming apps and any
provider plugins (catalog_routes.py), and the Library page: what Jellyfin shows, managed from one place.

- Libraries: create, rename, delete. Folders in a library: add, remove; everything under a folder is included.
- Exclude a subfolder: writes an empty `.ignore` file there, which Jellyfin skips (include it again to remove it).
- Single videos: linked into the library's own "picks" folder, so one file can be added without its folder.
- Scan now, with live status: the running scan's percent and each library's item count.
Settings: settings.py (one settings.json); listens on 127.0.0.1 unless it says otherwise."""

import faulthandler
import hashlib
import ipaddress
import os
import re
import secrets
import signal
import sqlite3
import sys
import tarfile
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from jobkit import Jobs, post_notice
from pydantic import BaseModel, Field

from mimir_tv import backup, playcheck, profiles, settings
from mimir_tv import jobs as app_jobs
from mimir_tv import access as macos
from mimir_tv.alerts import SHOW_CHECK, ShowHealth, check_shows
from mimir_tv.alerts import router as alerts_router
from mimir_tv.catalog import CatalogError, Catalogs
from mimir_tv.catalog_routes import hidden_libraries, listing, plugin_paths, roots
from mimir_tv.catalog_routes import libraries as catalog_libraries
from mimir_tv.catalog_routes import router as catalog_router
from mimir_tv.friends import Invites, Tailscale
from mimir_tv.friends import router as friends_router
from mimir_tv.friends import settings_router as tailscale_settings_router
from mimir_tv.into import router as into_router
from mimir_tv.jellyfin import Jellyfin, JellyfinError
from mimir_tv.jf_routes import router as jf_router
from mimir_tv.kodi import Kodi
from mimir_tv.mcp_server import router as mcp_router
from mimir_tv.mylist import ListDates
from mimir_tv.prereqs import router as prereqs_router
from mimir_tv.providers import Providers
from mimir_tv.providers import router as providers_router
from mimir_tv.recs import Recs
from mimir_tv.recs import router as recs_router
from mimir_tv.resolver import start_resolver
from mimir_tv.streaming import Streaming, StreamingError, pick
from mimir_tv.streaming import router as streaming_router
from mimir_tv.strm import remove_show
from mimir_tv.subtitle_account import Account
from mimir_tv.subtitle_account import router as subtitles_settings_router
from mimir_tv.subtitles import FFMPEG, Finder, Tools, Yify, sound_of
from mimir_tv.tailnet import Identity
from mimir_tv.taste import Taste
from mimir_tv.taste import router as taste_router
from mimir_tv.tv import TvError, Tvs
from mimir_tv.tv.codes import router as tvlink_router
from mimir_tv.tv.message import Overlay
from mimir_tv.tv.message import router as tvmessage_router
from mimir_tv.vault import Vault
from mimir_tv.wizard import allowed
from mimir_tv.wizard import router as wizard_router

STATIC = Path(__file__).parent / "static"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".3gp", ".insv", ".strm"}
KINDS = Literal["movies", "tvshows", "homevideos", "music", "mixed"]


class NewLibrary(BaseModel):
    name: str = Field(min_length=1)
    kind: KINDS = "homevideos"
    folders: list[str] = []


class Rename(BaseModel):
    name: str = Field(min_length=1)


class PathBody(BaseModel):
    path: str = Field(min_length=1)


def known_host(host: str, names: list[str]) -> bool:
    """A Host header this app answers to: an address, localhost, a .local or tailnet name, or one of `names`. Any
    other name is a web page that pointed its own name at this Mac (DNS rebinding)."""
    try:
        name = urlsplit("//" + host).hostname or ""  # without the port; [::1] as ::1
    except ValueError:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name == "localhost" or name.endswith((".local", ".ts.net")) or name in {n.lower() for n in names}


def create_app(
    jf: Jellyfin,
    picks_root: Path,
    *routers,
    connectors: dict | None = None,
    other_paths: Callable | None = None,
    hosts: list[str] | None = None,
    sessions: profiles.Sessions | None = None,
    private: Callable[[], set[str]] = set,
    of_house: Callable[[str], bool] | None = None,
    links: profiles.TailnetLinks | None = None,
    who: Callable | None = None,
    friends_jellyfin: Callable[[], str] = lambda: "",
) -> FastAPI:
    """other_paths(path, request): answers a GET for a path nothing here uses (the provider plugins' own paths), or
    None for a 404. hosts: the names it is reached by besides addresses, .local and tailnet names (None: any).
    sessions: friends' sign-ins (profiles.py); without it the friend door answers nothing. of_house(tailnet address):
    whether that Tailscale device is one of the house's (tailnet.py); at the home door any other is refused (None:
    every tailnet address is let in, as before). links, who: friends' Tailscale accounts (profiles.TailnetLinks) and
    who a tailnet address is (tailnet.Identity.caller)."""
    app = FastAPI(title="mimir-tv")
    if of_house is not None:
        app.middleware("http")(profiles.home_door(of_house))
    app.middleware("http")(profiles.door(sessions, jf.visible, links, who))
    app.middleware("http")(play_log)  # outermost: sees what the door and the routes answered

    @app.middleware("http")
    async def same_site(request: Request, call_next):
        host = request.headers.get("host", "")
        if hosts is not None and not known_host(host, hosts):
            return PlainTextResponse("Unknown host name: add it to hosts in settings.json", 421)
        # A browser names the page a request comes from; one from another site may not change anything here.
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None and urlsplit(origin).netloc != host:
            return PlainTextResponse("Refused: a request from another site", 403)
        response = await call_next(request)
        # Never inside another site's frame: a click on Play, Pause or Run now made under a decoy page.
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        return response

    for r in routers:
        app.include_router(r)
    if sessions is not None:
        app.include_router(profiles.router(jf, sessions, private, links, who, friends_jellyfin))
    if sessions is not None:
        app.include_router(tvlink_router(jf))

    @app.get("/api/connectors")
    def which():
        """What is set up here (providers, Kodi, the TV): the page leaves out what is not. A callable value is read
        on each call (providers added on the Settings page show at once). A friend has none of them, only the Jellyfin
        apps open on their own TVs that Jellyfin can tell to play (their TV list)."""
        if profiles.friend():
            try:
                return {"tvs": sorted(jf.tv_names())}
            except JellyfinError:
                return {"tvs": []}
        return {k: v() if callable(v) else v for k, v in (connectors or {}).items()}

    def call(fn, *args):
        try:
            return fn(*args)
        except JellyfinError as e:
            raise HTTPException(502, str(e)) from e

    def library(name: str) -> dict:
        lib = next((x for x in call(jf.libraries) if x["Name"] == name), None)
        if not lib:
            raise HTTPException(404, "no such library")
        return lib

    # Finding .ignore files walks the whole folder tree (thousands of files on a drive), so it is remembered for
    # 10 minutes and forgotten whenever an exclusion changes here.
    excluded_cache: dict[Path, tuple[float, list[str]]] = {}

    def exclusions(root: Path) -> list[str]:
        hit = excluded_cache.get(root)
        if hit and hit[0] > time.time():
            return hit[1]
        found = sorted(str(i.parent) for i in root.rglob(".ignore")) if root.is_dir() else []
        excluded_cache[root] = (time.time() + 600, found)
        return found

    def picks_dir(name: str) -> Path:
        return picks_root / name

    def covering(lib: dict, path: Path) -> bool:
        return any(path == Path(p) or Path(p) in path.parents for p in lib["Locations"])

    # /classic: the same page, for a house whose Caddy serves the app's web build at / (the Library is here).
    @app.get("/")
    @app.get("/classic")
    def index():
        # Always checked again (a 304 when unchanged): the iPhone's Home Screen app otherwise keeps an old page.
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/version")
    def version():
        """The page's version: the Home Screen app reloads when it comes back and this has changed."""
        return {"page": hashlib.sha256((STATIC / "index.html").read_bytes()).hexdigest()[:12]}

    @app.get("/tv/app.apk")
    def tv_app():
        """The TV app (android/), for the TV's Downloader app: put its built APK in the data folder's tv/."""
        apk = settings.tv_apk_path()
        if not apk.exists():
            raise HTTPException(
                404, "No TV app here yet: build android/ (android/build.sh) and copy out/mimir-tv.apk to " + str(apk)
            )
        return FileResponse(apk, media_type="application/vnd.android.package-archive", filename="mimir-tv.apk")

    @app.get("/manifest.webmanifest")
    def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/icon-{size}.png")
    def icon(size: Literal["32", "180", "192", "512"]):
        return FileResponse(STATIC / f"icon-{size}.png", media_type="image/png")

    @app.get("/fonts/{name}")
    def font(name: Literal["caveat.woff2", "patrick-hand-400.woff2"]):
        """The Doodle theme's hand-drawn fonts, served from here so no page asks Google for them."""
        return FileResponse(
            STATIC / "fonts" / name, media_type="font/woff2", headers={"Cache-Control": "max-age=2592000"}
        )

    @app.get("/api/libraries")
    def libraries():
        out = []
        for lib in call(jf.libraries):
            picks = picks_dir(lib["Name"])
            folders = []
            for p in lib["Locations"]:
                if Path(p) == picks:
                    continue
                root = Path(p)
                excluded = exclusions(root)
                folders.append({"path": p, "available": root.is_dir(), "excluded": excluded})
            videos = [
                {"name": f.name, "target": os.readlink(f), "available": f.exists()}
                for f in sorted(picks.iterdir() if picks.is_dir() else [])
                if f.is_symlink()
            ]
            out.append(
                {
                    "name": lib["Name"],
                    "kind": lib.get("CollectionType") or "mixed",
                    "id": lib.get("ItemId"),
                    "folders": folders,
                    "videos": videos,
                    "items": call(jf.count, lib["ItemId"]) if lib.get("ItemId") else 0,
                    "refresh": lib.get("RefreshStatus"),
                    "progress": lib.get("RefreshProgress"),
                }
            )
        return out

    @app.get("/api/status")
    def status():
        return {"scan": call(jf.scan_task)}

    @app.post("/api/libraries", status_code=201, dependencies=[Depends(allowed)])
    def create(body: NewLibrary):
        if any(x["Name"] == body.name for x in call(jf.libraries)):
            raise HTTPException(409, "a library with that name exists")
        for f in body.folders:
            if not Path(f).is_dir():
                raise HTTPException(422, f"not a folder: {f}")
        call(jf.create_library, body.name, body.kind, body.folders)
        return {"name": body.name}

    @app.put("/api/libraries/{name}", dependencies=[Depends(allowed)])
    def rename(name: str, body: Rename):
        library(name)
        call(jf.rename_library, name, body.name)
        old, new = picks_dir(name), picks_dir(body.name)
        if old.is_dir() and not new.exists():
            old.rename(new)
            call(jf.remove_path, body.name, str(old))
            call(jf.add_path, body.name, str(new))
        return {"name": body.name}

    @app.delete("/api/libraries/{name}", status_code=204, dependencies=[Depends(allowed)])
    def delete(name: str):
        """Removes the library from Jellyfin. The files themselves are never touched."""
        library(name)
        call(jf.delete_library, name)
        picks = picks_dir(name)
        if picks.is_dir():
            for f in picks.iterdir():
                if f.is_symlink():
                    f.unlink()
            picks.rmdir()

    @app.post("/api/libraries/{name}/folders", status_code=201, dependencies=[Depends(allowed)])
    def add_folder(name: str, body: PathBody):
        lib = library(name)
        path = Path(body.path)
        if not path.is_dir():
            raise HTTPException(422, "not a folder")
        if covering(lib, path):
            raise HTTPException(409, "already included (it or a parent folder is in this library)")
        # A folder that holds folders already in the library replaces them.
        for p in lib["Locations"]:
            if path in Path(p).parents and Path(p) != picks_dir(name):
                call(jf.remove_path, name, p)
        call(jf.add_path, name, str(path))
        return {"path": str(path)}

    @app.delete("/api/libraries/{name}/folders", status_code=204, dependencies=[Depends(allowed)])
    def remove_folder(name: str, path: str):
        lib = library(name)
        if path not in lib["Locations"]:
            raise HTTPException(404, "not a folder of this library")
        call(jf.remove_path, name, path)

    @app.post("/api/libraries/{name}/exclude", status_code=201, dependencies=[Depends(allowed)])
    def exclude(name: str, body: PathBody):
        """Leaves a subfolder out of the library (an empty .ignore file there)."""
        lib = library(name)
        path = Path(body.path)
        if not path.is_dir() or not covering(lib, path) or str(path) in lib["Locations"]:
            raise HTTPException(422, "pick a subfolder inside one of this library's folders")
        (path / ".ignore").touch()
        excluded_cache.clear()
        return {"path": str(path)}

    @app.delete("/api/libraries/{name}/exclude", status_code=204, dependencies=[Depends(allowed)])
    def include_again(name: str, path: str):
        lib = library(name)
        marker = Path(path) / ".ignore"
        if not covering(lib, Path(path)) or not marker.is_file() or marker.stat().st_size:
            raise HTTPException(404, "no exclusion there")
        marker.unlink()
        excluded_cache.clear()

    @app.post("/api/libraries/{name}/videos", status_code=201, dependencies=[Depends(allowed)])
    def add_video(name: str, body: PathBody):
        lib = library(name)
        video = Path(body.path)
        if not video.is_file() or video.suffix.lower() not in VIDEO_EXTS:
            raise HTTPException(422, "not a video file")
        picks = picks_dir(name)
        picks.mkdir(parents=True, exist_ok=True)
        link = picks / video.name
        if link.is_symlink() or link.exists():
            if link.is_symlink() and os.readlink(link) == str(video):
                raise HTTPException(409, "already in this library")
            tag = hashlib.sha256(str(video).encode()).hexdigest()[:6]
            link = picks / f"{video.stem} ({tag}){video.suffix}"
        link.symlink_to(video)
        if str(picks) not in lib["Locations"]:
            call(jf.add_path, name, str(picks))
        else:
            call(jf.scan, lib.get("ItemId"))
        return {"name": link.name}

    @app.delete("/api/libraries/{name}/videos/{file}", status_code=204, dependencies=[Depends(allowed)])
    def remove_video(name: str, file: str):
        lib = library(name)
        link = picks_dir(name) / file
        if not link.is_symlink() or link.parent != picks_dir(name):
            raise HTTPException(404, "not a picked video of this library")
        link.unlink()
        call(jf.scan, lib.get("ItemId"))

    @app.post("/api/libraries/{name}/scan", status_code=202, dependencies=[Depends(allowed)])
    def scan(name: str):
        call(jf.scan, library(name).get("ItemId"))
        return {}

    @app.post("/api/scan", status_code=202, dependencies=[Depends(allowed)])
    def scan_all():
        call(jf.scan)
        return {}

    @app.get("/api/browse", dependencies=[Depends(allowed)])
    def browse(path: str = "/Volumes"):
        """Folders and video files under path, for picking what goes into a library."""
        p = Path(path).expanduser()
        if not p.is_dir():
            raise HTTPException(404, "not a folder")
        try:
            entries = sorted(p.iterdir(), key=lambda c: c.name.lower())
        except PermissionError as e:
            raise HTTPException(403, "no access") from e
        dirs = [c.name for c in entries if c.is_dir() and not c.name.startswith(".")]
        videos = [
            {"name": c.name, "bytes": c.stat().st_size}
            for c in entries
            if c.is_file() and c.suffix.lower() in VIDEO_EXTS and not c.name.startswith("._")
        ]
        return {"path": str(p), "parent": str(p.parent), "dirs": dirs, "videos": videos}

    if other_paths:  # last, so it never hides a route of mimir-tv itself

        @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
        def other(path: str, request: Request):
            found = other_paths(path, request)
            if found is None:
                raise HTTPException(404)
            return found

    return app


PLAYS = re.compile(r"/api/jf/play/|/jf/")


def player_of(agent: str) -> str:
    """The kind of player, not the device: enough to tell Apple's player from a browser or a TV."""
    for mark, name in (("AppleCoreMedia", "apple-player"), ("Android", "android"), ("Safari", "safari")):
        if mark in agent:
            return name
    return "other"


async def play_log(request: Request, call_next):
    """One line for each play and video request (the log, never the query: it can carry a session): when, how it was
    asked, what was answered and how long it took. What a player was told is then read, not guessed (2026-12-08)."""
    path = request.url.path
    if not PLAYS.match(path):
        return await call_next(request)
    t = time.monotonic()
    response = await call_next(request)
    door = request.headers.get("x-mimir-door") or "home"
    shown = re.sub(r"[0-9a-f]{32}", lambda m: m.group(0)[:8], path)
    print(
        f"play {time.strftime('%H:%M:%S')} {request.method} {shown} -> {response.status_code} "
        f"{(time.monotonic() - t) * 1000:.0f}ms {player_of(request.headers.get('user-agent', ''))} door={door}",
        file=sys.stderr,
        flush=True,
    )
    return response


def main() -> None:
    # `kill -USR1 <pid>` writes every thread's Python stack to the log: a hang can be read without root (py-spy
    # needs root on macOS).
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    config = settings.config_dir()
    cfg = settings.load(config)
    if sys.argv[1:] == ["access"]:  # macOS asks for each permission now, not at the first backup or play
        raise SystemExit(
            macos.ask(
                [
                    macos.media(Path(cfg["media_root"])),
                    macos.backup_drive(lambda: cfg["backup_dir"]),
                    macos.home_network(),
                ]
            )
        )
    data = Path(os.environ.get("MIMIR_TV_DATA", Path.home() / "Library/Application Support/mimir-tv"))
    data.mkdir(parents=True, exist_ok=True)
    key_file = config / "jellyfin-api-key"
    jf = Jellyfin(cfg["jellyfin_url"], key_file.read_text().strip() if key_file.exists() else "")
    picks = data / "picks"

    # Every login taken in (providers, Kodi) is kept encrypted in the app's database; the key is in the Keychain.
    vault = Vault.for_mac(data / "mimir-tv.db", config)
    kodi_pw = settings.kodi_password(cfg["kodi_password_file"], vault) if cfg["kodi_url"] else ""
    kodi = Kodi(cfg["kodi_url"], kodi_pw) if kodi_pw else None
    # Where Jellyfin's .strm files point: an address every player can reach, ideally https (Safari will not play
    # an http link inside the https Jellyfin page). The resolver itself listens on a port of this machine.
    port = cfg["resolver_port"]
    resolver = cfg["resolver"] or f"http://127.0.0.1:{port}"
    media_root = Path(cfg["media_root"])
    # 📺 TV opens the Jellyfin TV app when it is closed (the TV trusts this machine's ADB key: Pair on the Settings page).
    # The TVs are read from Settings at each use, so a play can name any of them (the phone page's TV menu); tv= is
    # that TV's address, the first TV without one.
    tvs = Tvs(lambda: settings.load(config)["tvs"], config / "adbkey")
    tv = tvs.get() if settings.default_tv(cfg) else None
    open_app = (lambda tv="": tv_answer(lambda: tvs.get(tv).open_jellyfin())) if tv else None
    play_app = (lambda item_id, ms, tv="": tv_answer(lambda: tvs.get(tv).play_in_wholphin(item_id, ms))) if tv else None
    # Provider plugins (catalog.py): the ones in Settings whose plugin is installed.
    catalogs = Catalogs(config, vault, data)
    # Who calls over Tailscale (tailnet.py), and each friend profile's own Tailscale account.
    identity = Identity(lambda: settings.load(config)["house_tailscale_logins"])
    links = profiles.TailnetLinks(data / "mimir-tv.db")
    # Friends' sign-ins (profiles.py) and the owner's admin for their accounts and invites (friends.py).
    sessions = profiles.Sessions(data / "mimir-tv.db", days=lambda: settings.load(config)["session_days"])
    private = lambda: set(settings.load(config)["private_libraries"])
    # CC's Find for episodes (and films YIFY lacks): the house's OpenSubtitles account, in the vault (Settings ›
    # Subtitles). A key once kept by hand in a file goes into the vault, and the file to the Trash.
    subs_account = Account(vault)
    subs_account.take_in(config / "opensubtitles-key", app_jobs.TRASH)
    finder = Finder(
        jf,
        Yify(),
        Tools(FFMPEG, pieces=lambda: settings.load(config)["cc_sound_pieces"]),
        lambda item: sound_of(item, lambda link: provider_link(link, port)),
        opensubtitles=subs_account.client,
        choices=lambda: settings.load(config),
    )
    # My list: the Jellyfin favourites, newest first (when each went on it is kept here).
    routers = [
        jf_router(
            jf,
            kodi,
            resolver,
            open_app,
            ListDates(data / "mimir-tv.db"),
            hidden=lambda: hidden_libraries(catalogs),
            play_app=play_app,
            phone_app=lambda: settings.load(config)["phone_app"],
            tvs=tvs,
            live_roots=lambda: [str(roots(media_root, entry["id"])["live"]) for entry, _ in catalogs.all()],
            runtime=lambda tmdb_id: streaming.runtime(tmdb_id),  # made below; asked only when a page opens
            direct=lambda link: provider_link(link, port),
            why=lambda link: why_not_playing(link, port),
            friend_base=lambda: settings.load(config)["friends_address"],
            cast_hours=lambda: settings.load(config)["cast_hours"],
            finder=finder,
        )
    ]
    # Where titles stream, filtered to the house's apps: TMDB, with its API Read Access Token (from your password manager) in
    # this file. Without it, search shows only Jellyfin (and the providers).
    token_file = config / "tmdb-token"
    streaming = Streaming(
        token_file.read_text().strip() if token_file.exists() else "",
        data / "mimir-tv.db",
        pick(cfg["streaming_apps"]),
        cfg["streaming_region"],
        free_and_ads=lambda: settings.load(config)["streaming_free_and_ads"],
        trending_size=lambda: settings.load(config)["trending_titles"],
    )

    def from_tv(request) -> str:
        """The TV that asked (its address), or "": Caddy on this machine passes on who did (X-Forwarded-For); nobody
        else may say."""
        caller = request.client.host if request.client else ""
        if caller in ("127.0.0.1", "::1"):
            caller = (request.headers.get("x-forwarded-for") or caller).split(",")[-1].strip()
        return next((t["host"] for t in settings.load(config)["tvs"] if caller == t["host"].split(":")[0]), "")

    def open_streaming_app(packages: str, title: str = "", url: str = "", tv: str = "") -> None:
        tvs.get(tv).open_app(packages, title, url)

    routers.append(streaming_router(streaming, open_streaming_app if tv else None, from_tv, tvs))

    def watched() -> set[str]:
        try:
            return jf.watched_titles()
        except JellyfinError:
            return set()  # Jellyfin not answering: recommend without leaving anything out

    # Recommendations (E2): categories from TMDB, filtered by the person's apps, language, genre and more, under the
    # house's rules (Settings) and without what was watched or given 👎. The taste and the pool are there for an
    # assistant that recommends (E2-2: an OpenClaw skill), which shows its picks in its own chat.
    recs = Recs(streaming, watched, rules=lambda: settings.recs_rules(config), disliked=lambda: taste.disliked())
    taste = Taste(data / "mimir-tv.db", recs, jf if key_file.exists() else None)
    routers += [recs_router(recs), taste_router(taste)]
    # Messages to the TV (a doodle or a photo): memory only; the TV app's overlay starts over ADB when one comes.
    overlay_seen: dict[str, tuple[float, bool]] = {}  # the default TV's answer, for 5 minutes

    def overlay_ready() -> bool | None:
        """Whether the default TV has the overlay app; None when there's no TV or it didn't answer (not kept)."""
        if not tv:
            return None
        hit = overlay_seen.get("tv")
        if hit and hit[0] > time.monotonic():
            return hit[1]
        try:
            found = tvs.get().has_overlay()
        except TvError:
            return None
        overlay_seen["tv"] = (time.monotonic() + 300, found)
        return found

    routers.append(tvmessage_router(Overlay(wake=tv_try(tv.open_overlay) if tv else None), overlay_ready))
    # Each run is recorded in mimir-tv's own database (jobkit); the jobs page reads GET /api/jobs.
    jobs = Jobs(data / "mimir-tv.db", "mimir-tv")
    routers.append(app_jobs.router(jobs, finder.active, finder.recent))
    start_backups(jobs, data, config)
    # What macOS may keep from mimir-tv or Jellyfin, looked at in the background.
    checks = [macos.media(media_root), macos.backup_drive(lambda: settings.load(config)["backup_dir"])]
    if key_file.exists():
        checks.append(macos.jellyfin_media(jf, media_root))
    if tv:
        checks.append(macos.home_network())
    access = macos.Access(checks, notify=post_notice)
    access.start()
    # What needs a person (the app's Alerts): failing jobs, what macOS blocks, shows that no longer play.
    health = ShowHealth(data / "mimir-tv.db")

    def remove_copy(pid: str, show: str) -> None:
        """A show's old copy (an alert's action): its folder to the Trash, then a scan so Jellyfin drops it."""
        found = catalogs.get(pid)
        if found is None:
            raise KeyError(pid)
        remove_show(roots(media_root, pid)["shows"], show, app_jobs.TRASH)
        name = catalog_libraries(found[0])["shows"]
        try:
            lib = next((x for x in jf.libraries() if x["Name"] == name), None)
            if lib:
                jf.scan(lib.get("ItemId"))
        except JellyfinError as e:  # the copy is gone; Jellyfin's nightly scan drops it then
            print("scan after removing a copy failed:", e)

    routers.append(
        alerts_router(
            jobs.report,
            access,
            health,
            failing_after=lambda: settings.load(config)["alert_after_failures"],
            remove_copy=remove_copy,
        )
    )
    # The owner's admin for friends (the app's Settings > Friends): accounts, libraries, titles, invites. Invites
    # share this Mac on Tailscale with the token set in Settings > Friends (kept in the vault).
    tailscale = Tailscale(vault, lambda: settings.load(config)["tailscale_device"])
    routers.append(tailscale_settings_router(tailscale, allowed))
    routers.append(
        friends_router(
            jf,
            sessions,
            Invites(data / "mimir-tv.db", days=lambda: settings.load(config)["invite_days"]),
            private,
            address=lambda: settings.load(config)["friends_address"],
            app_link=lambda: settings.load(config)["app_link"],
            jellyfin_address=lambda: settings.load(config)["friends_jellyfin_address"],
            tailscale=tailscale,
            links=links,
            who=identity.caller,
            allowed=allowed,
        )
    )
    # The MCP endpoint for an assistant (OpenClaw), behind its own token (D8).
    routers.append(
        mcp_router(mcp_token(config / "mcp-token"), (lambda name="": tvs.get(tvs.host(name)).now()) if tv else None)
    )
    # What this Mac needs (D9): the Setup page checks each part and installs one only when asked on the Mac itself.
    routers.append(prereqs_router(cfg["jellyfin_url"]))
    # Then setup itself on the same page, one step at a time; it locks once every step is done or skipped.
    # A change to the house's languages (setup, or Into Jellyfin) runs the jobs that read them again at once.
    reruns = app_jobs.LanguageReruns(jobs, catalogs)
    routers.append(
        wizard_router(config, data / "mimir-tv.db", vault, catalogs=catalogs, languages_changed=reruns.start)
    )
    routers.append(subtitles_settings_router(subs_account, finder, allowed))
    routers.append(into_router(config, catalogs, jf, media_root, streaming, languages_changed=reruns.start))
    # Providers (M2, O1): IPTV played by Jellyfin's Live TV from mimir-tv's local playlist, and plugin providers;
    # logins stay in the vault.
    iptv = Providers(
        config, vault, lambda: jf if key_file.exists() else None, cfg["port"], catalogs=catalogs, base=resolver
    )
    routers.append(providers_router(iptv, allowed))
    # A provider plugin's pages, the resolver its .strm files point at, and the hourly jobs.
    start_resolver(catalogs, port, jf=jf, shows_root=lambda pid: roots(media_root, pid)["shows"])
    catalogue = catalog_router(
        catalogs,
        jf,
        kodi,
        media_root,
        resolver,
        data / "thumbs",
        open_app,
        play_app=play_app,
        tvs=tvs,
        media_ready=lambda: access.ready("media"),
    )
    routers.append(catalogue)
    threading.Thread(target=catalogue.warm, daemon=True).start()  # so the first search doesn't wait for it
    start_provider_jobs(jobs, catalogs, jf, media_root, resolver, streaming, health)
    connectors = {
        "providers": lambda: listing(catalogs),
        "kodi": kodi is not None,
        "tv": tv is not None,
        "tvs": tvs.names,
    }
    names = [*cfg["hosts"], urlsplit(resolver).hostname or ""]  # the TV reaches this app by the resolver's name
    app = create_app(
        jf,
        picks,
        *routers,
        connectors=connectors,
        other_paths=plugin_paths(catalogs, resolver),
        hosts=names,
        sessions=sessions,
        private=private,
        # The home door over Tailscale: only the house's own accounts (the owner's, as this Mac's, and Settings').
        of_house=identity.of_house,
        links=links,
        who=identity.caller,
        friends_jellyfin=lambda: settings.load(config)["friends_jellyfin_address"],
    )
    # No access log: query strings carry signed links and, for a plugin's own API, its login.
    uvicorn.run(app, host=cfg["host"], port=cfg["port"], access_log=False)


def provider_link(link: str, port: int) -> str | None:
    """A .strm file's resolver link → where the resolver sends a player at home: the provider's freshly signed link
    (its links play from any network; checked 2026-12-06). None when it doesn't redirect."""
    parts = urlsplit(link)
    if parts.path != "/play":
        return None
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/play?{parts.query}", timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        return None
    where = r.headers.get("location", "")
    return where if r.status_code in (301, 302, 303, 307, 308) and where.startswith("https://") else None


PLAIN_REASONS = (  # what the resolver said -> what a person can do about it
    ("no longer has this episode", "The source no longer has this episode. If it comes back, it plays again."),
    ("down for maintenance", "The source is down for maintenance. Try again later."),
    ("expired", "This channel's link has expired, and its list doesn't have it any more."),
    ("no longer listed", "This channel is no longer listed by its source."),
)


def why_not_playing(link: str, port: int) -> str:
    """Why a .strm file's resolver link doesn't play now, in plain words; "" when it does (the problem is then the
    player's or Jellyfin's). Asks the resolver the way Jellyfin does."""
    parts = urlsplit(link)
    if parts.path != "/play":
        return ""
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/play?{parts.query}", timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        return "mimir-tv's player link didn't answer. Try again in a minute."
    if r.status_code in (301, 302, 303, 307, 308):
        return ""
    said = r.reason_phrase.lower()
    plain = next((words for key, words in PLAIN_REASONS if key in said), "")
    return plain or "The source didn't give a playable link just now. Try again in a few minutes."


def mcp_token(path: Path) -> str:
    """The assistant's token: made on first start, owner-only; the assistant's config reads it from this file."""
    if not path.exists():
        old = os.umask(0o077)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)  # a new Mac has no settings folder yet
            path.write_text(secrets.token_urlsafe(32))
        finally:
            os.umask(old)
    return path.read_text().strip()


def tv_answer(fn):
    """A TV call whose answer helps but is not needed: None when the TV is not answering (a play command still
    goes to the Jellyfin TV app if it is connected)."""
    try:
        return fn()
    except TvError as e:
        print("tv:", e)
        return None


def tv_try(fn):
    """A TV call from a background thread: a TV that is off or not answering is reported, never raised."""

    def run():
        try:
            fn()
        except TvError as e:
            print("tv:", e)

    return run


def start_provider_jobs(
    jobs: Jobs,
    catalogs: Catalogs,
    jf,
    media_root: Path,
    resolver: str,
    streaming=None,
    health: ShowHealth | None = None,
) -> None:
    """Hourly: new episodes of followed shows (from the second hour), and each provider's own jobs when
    they are due (from the start), unless a job is paused on the jobs page."""
    app_jobs.define(jobs)

    def new_episodes():
        try:
            app_jobs.new_episodes(jobs, catalogs, jf, media_root, resolver)
        except (JellyfinError, CatalogError, OSError) as e:  # recorded as failed; tried again next round
            print("new episodes failed:", e)

    jobs.register(app_jobs.NEW_EPISODES, new_episodes)

    def whole_catalogue():
        try:
            app_jobs.whole_catalogue(jobs, catalogs, jf, media_root, resolver)
        except (JellyfinError, CatalogError, OSError) as e:  # recorded as failed; tried again next round
            print("whole catalogue failed:", e)

    jobs.register(app_jobs.WHOLE_CATALOGUE, whole_catalogue)

    def on_my_apps():
        try:
            app_jobs.on_my_apps(jobs, streaming, jf, media_root, resolver, settings.load(catalogs.config))
        except (JellyfinError, StreamingError, OSError) as e:  # recorded as failed; tried again tomorrow
            print("on my apps failed:", e)

    if streaming is not None:
        jobs.register(app_jobs.ON_MY_APPS, on_my_apps)
    last_apps = [0.0]

    def show_check():
        if health is None:
            return
        try:
            with jobs.run(SHOW_CHECK) as run:
                shows = [(entry["id"], roots(media_root, entry["id"])["shows"]) for entry, _ in catalogs.all()]
                dead = check_shows(shows, health, notify=post_notice)
                run.summary = f"{dead} show{'s' if dead != 1 else ''} not playing"
        except OSError as e:  # recorded as failed (an alert after two days); tried again tomorrow
            print("show check failed:", e)

    jobs.define(SHOW_CHECK, "Show check: plays a few episodes of each followed show", "daily")
    jobs.register(SHOW_CHECK, show_check)
    last_check = [0.0]

    player = playcheck.Player(Path(catalogs.data))

    def play_check():
        try:
            with jobs.run(playcheck.PLAY_CHECK) as run:
                cfg = settings.load(catalogs.config)
                run.summary = playcheck.check(
                    playcheck.picks(jf, cfg["play_check_titles"]), resolver, player, cfg["play_check_seconds"]
                )
        except playcheck.PlayCheckFailed as e:  # recorded as failed, its reason the summary (an alert after two)
            print("play check:", e)
        except JellyfinError as e:
            print("play check failed:", e)

    jobs.define(
        playcheck.PLAY_CHECK,
        "Play check: Next up and Continue watching played with Apple's player, as the iPhone",
        "daily",
    )
    jobs.register(playcheck.PLAY_CHECK, play_check)
    last_play = [0.0]

    def hourly():
        first = True
        while True:
            for name, job in app_jobs.provider_jobs(jobs, catalogs):
                if not jobs.paused(name) and job.due():
                    app_jobs.run_job(jobs, name, job)
            if not first and not jobs.paused(app_jobs.NEW_EPISODES):
                new_episodes()
            if not first and not jobs.paused(app_jobs.WHOLE_CATALOGUE):
                whole_catalogue()
            if (
                streaming is not None
                and time.time() - last_apps[0] > 23 * 3600
                and not jobs.paused(app_jobs.ON_MY_APPS)
            ):
                last_apps[0] = time.time()
                on_my_apps()
            if not first and time.time() - last_check[0] > 23 * 3600 and not jobs.paused(SHOW_CHECK):
                last_check[0] = time.time()
                show_check()
            if not first and time.time() - last_play[0] > 23 * 3600 and not jobs.paused(playcheck.PLAY_CHECK):
                last_play[0] = time.time()
                play_check()
            first = False
            time.sleep(3600)

    threading.Thread(target=hourly, daemon=True).start()


def start_backups(jobs: Jobs, data: Path, config: Path) -> None:
    """The nightly backup (D9 step 6), at 3:30 into the folder Settings names; nothing while no folder is set."""
    jobs.define(backup.JOB, "Backup: mimir-tv and Jellyfin settings, lists and watch history", "nightly at 3:30")
    jobs.define(backup.OFFSITE, "Off-site: the backup folder to the rclone remote in settings", "after each backup")

    def nightly():
        cfg = settings.load(config)
        if not cfg["backup_dir"]:
            return
        try:
            with jobs.run(backup.JOB) as run:
                out = backup.back_up(
                    data, config, Path(cfg["jellyfin_data"]), Path(cfg["backup_dir"]), keep=cfg["backup_keep"]
                )
                run.summary = f"{out.name} ({out.stat().st_size // 1024} KB)"
        except (backup.BackupError, OSError, sqlite3.Error, tarfile.TarError) as e:  # recorded as failed by jobkit
            print("backup failed:", e)
            return  # a failed snapshot is never synced off-site
        if not jobs.paused(backup.OFFSITE):
            offsite()

    def offsite():
        cfg = settings.load(config)
        if not cfg["offsite"] or not cfg["backup_dir"]:
            return
        try:
            with jobs.run(backup.OFFSITE) as run:
                where = Path(cfg["backup_dir"])
                run.summary = backup.off_site(where, cfg["offsite"], cfg["rclone_config"], cfg["rclone"])
        except (backup.BackupError, OSError) as e:  # recorded as failed by jobkit
            print("off-site backup failed:", e)

    jobs.register(backup.JOB, nightly)
    jobs.register(backup.OFFSITE, offsite)

    def daily():
        while True:
            now = datetime.now()
            at = now.replace(hour=3, minute=30, second=0, microsecond=0)
            time.sleep(((at if at > now else at + timedelta(days=1)) - now).total_seconds())
            if not jobs.paused(backup.JOB):
                nightly()

    threading.Thread(target=daily, daemon=True).start()
