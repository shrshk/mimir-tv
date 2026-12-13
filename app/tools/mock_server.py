"""A stand-in for mimir-tv's API while the app is built: the same routes and answer shapes as service/mimir_tv's
(jf_routes.card, home, list, search, title, play, resume), with public-domain and open films instead of a library.
Posters are drawn here (one colour a title) and the video is a test pattern made by ffmpeg once, so nothing personal
and nothing downloaded is ever on screen.

    python3 tools/mock_server.py [--port 8790] [--ffmpeg /path/to/ffmpeg]   (or PORT=8790, as Exact's tests start it)
"""

import argparse
import json
import os
import shutil
import struct
import subprocess
import tempfile
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

FILMS = [  # id, title, year, minutes, genres, director, overview
    ("m1", "Night of the Living Dead", 1968, 96, ["Horror"], "George A. Romero", "Strangers hold out in a farmhouse."),
    ("m2", "Nosferatu", 1922, 94, ["Horror", "Silent"], "F. W. Murnau", "An estate agent visits a count."),
    ("m3", "The General", 1926, 78, ["Comedy", "Silent"], "Buster Keaton", "An engineer chases his stolen train."),
    ("m4", "His Girl Friday", 1940, 92, ["Comedy"], "Howard Hawks", "An editor wants his best reporter back."),
    ("m5", "Charade", 1963, 113, ["Mystery", "Romance"], "Stanley Donen", "A widow is chased for a fortune."),
    ("m6", "Big Buck Bunny", 2008, 10, ["Animation"], "Sacha Goedegebure", "A giant rabbit gets even."),
    ("m7", "Sintel", 2010, 15, ["Animation", "Fantasy"], "Colin Levy", "A girl searches for her dragon."),
    ("m8", "Tears of Steel", 2012, 12, ["Science Fiction"], "Ian Hubert", "Scientists replay a breakup to save Earth."),
    ("m9", "Detour", 1945, 68, ["Crime"], "Edgar G. Ulmer", "A pianist hitchhikes into trouble."),
    ("m10", "The Kid", 1921, 68, ["Comedy", "Drama", "Silent"], "Charlie Chaplin", "A tramp raises a foundling."),
]
SHOW = ("s1", "Open Movie Shorts")
EPISODES = [("e1", 1, 1, "Elephants Dream", 11), ("e2", 1, 2, "Cosmos Laundromat", 12), ("e3", 1, 3, "Spring", 8)]
# A stream source (catalog_routes' shapes): a Home row of films and a show, the show's two seasons of episodes.
SRC = "demo"
SRC_FILMS = [("Metropolis", "1927"), ("The Cabinet of Dr. Caligari", "1920"), ("Safety Last!", "1923")]
SRC_SHOW = "Flash Gordon"
CHANNEL = ("c1", "Public Domain Channel")


def node(path: str) -> str:
    return f"{SRC}~https://demo.example/{path}"


def src_video(title: str, sub: str = "", jf_id: str = "") -> dict:
    slug = title.lower().replace(" ", "-").replace(".", "").replace("!", "")
    return {"p": SRC, "title": title, "desc": "", "kind": "video", "thumb": thumb(slug), "sub": sub,
            "jf_id": jf_id, "url": f"https://demo.example/v/{slug}.mp4", "here": False}  # fmt: skip


def src_folder(title: str, path: str) -> dict:
    return {"p": SRC, "title": title, "desc": "", "kind": "folder", "thumb": thumb(path), "sub": "", "jf_id": "",
            "node": node(path)}  # fmt: skip


def browse(n: str) -> dict | None:
    path = n.split("~", 1)[1].removeprefix("https://demo.example/") if "~" in n else ""
    if path == "show":
        return {"title": SRC_SHOW, "trail": [SRC_SHOW], "items": [src_folder("Season 1", "show/s1"), src_folder("Season 2", "show/s2")], "jf_id": ""}
    if path in ("show/s1", "show/s2"):
        s = path[-1]
        return {"title": f"Season {s}", "trail": [SRC_SHOW, f"Season {s}"], "jf_id": "",
                "items": [src_video(f"Episode {k}", f"S0{s}E0{k}") for k in (1, 2)]}  # fmt: skip
    if path == "tracy":  # a show from the source that is in Jellyfin too (its show is m7 there)
        return {"title": "Dick Tracy", "trail": ["Dick Tracy"], "jf_id": "m7", "items": [src_video("Chapter 1", "S01E01")]}
    if path == "film/general":  # a film as the source files it: a folder of one video, which Jellyfin has (m3)
        return {"title": "The General (1926)", "trail": ["The General (1926)"], "jf_id": "",
                "items": [src_video("The General (1926)", "", "m3")]}  # fmt: skip
    if path == "films":
        return {"title": "Silent films", "trail": ["Silent films"], "jf_id": "", "items": [src_video(t, y) for t, y in SRC_FILMS]}
    return None


# Live TV: three public-domain channels in two of the tuner's groups; c1 a favourite. Programmes: one on now, one next.
# Groups as the tuner names them: "<kind> · <category>", in its own spelling.
CHANNELS = [("c1", "Public Domain Channel", "English · News"), ("c2", "Classic Cartoons", "Kids · 24x7 PREMIUM MOVIES & SERIES"), ("c3", "Silent Cinema", "English · Local | Usa")]  # fmt: skip
FAVS = {"c1"}
WATCHED: list[str] = []  # channels played, the last first (Live TV's Continue watching)
NOW_ON = {"c1": "Newsreel 1945", "c2": "Gertie the Dinosaur", "c3": "The Lost World"}


def channels(q: dict, groups: list[str]) -> dict:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    iso = lambda t: t.isoformat().replace("+00:00", "Z")  # noqa: E731
    wanted = [c for c in CHANNELS if (not groups or c[2] in groups) and (q.get("fav") != "true" or c[0] in FAVS)]
    if q.get("recent") == "true":
        wanted = [next(c for c in CHANNELS if c[0] == i) for i in WATCHED]
    if q.get("q"):
        wanted = [c for c in wanted if q["q"].lower() in c[1].lower() or q["q"].lower() in NOW_ON[c[0]].lower()]
    return {
        "groups": [{"name": c[2], "count": 1} for c in CHANNELS], "total": len(wanted), "found": None,
        "channels": [{"id": c[0], "name": c[1], "number": str(n + 1), "thumb": thumb(c[0]), "fav": c[0] in FAVS,
                      "group": c[2], "match": None,
                      "programmes": [{"title": NOW_ON[c[0]], "start": iso(now - timedelta(minutes=30)), "end": iso(now + timedelta(minutes=30)), "on_now": True, "progress": 50},
                                     {"title": "Shorts", "start": iso(now + timedelta(minutes=30)), "end": iso(now + timedelta(minutes=60)), "on_now": False, "progress": 0}]}
                     for n, c in enumerate(wanted)],
    }  # fmt: skip


# The house's streaming apps (TMDB titles; posters drawn here): what /api/recs and /api/streaming/* answer.
APPS = [{"app": "demo", "name": "Demo app", "package": "", "web": "https://demo.example/app"}]


def on_apps(title: str, year: int, why: str = "") -> dict:
    return {"title": title, "year": year, "kind": "movie", "thumb": "", "backdrop": "", "language": "en",
            "desc": f"{title}, on the demo app.", "tmdb": str(year), "apps": APPS} | ({"why": why} if why else {})  # fmt: skip


FORGOTTEN: set[str] = set()  # off Continue watching
DISMISSED: set[str] = set()  # alerts cleared on the Alerts page
GONE: set[str] = set()  # titles whose video the source no longer has (a test marks them: POST /api/test/gone/<id>)
SUBBED = {"m5", "e1"}  # titles with English subtitles (CC)
FINDING: set[str] = set()  # titles CC's Find is looking for
LIMITED = {"m3"}  # a title Find CC can't search today: the day's downloads are used up
FIND_ORDER: list[str] = []  # the order searches were asked for (the server runs them one at a time)
DONE: list[str] = []  # found during this test
POLLED = ["0"]  # the last poll seen (the app's findsTick): a search finishes only on a new one
LIMIT_NOTE = "Today's subtitle downloads are used up. Find CC works again at 6:00 PM."
SUGGEST = ["Charade (1963)", "Charlie Chaplin shorts", "Metropolis (1927)"]  # TMDB's titles, as /api/streaming/suggest

# What the mock's POSTs to the source were (a test reads it back through /mock/added).
ADDED: list[dict] = []
COLOURS = [(0x7A, 0x28, 0xFE), (0x2E, 0x86, 0xAB), (0xC0, 0x39, 0x2B), (0x27, 0xAE, 0x60), (0xE6, 0x7E, 0x22)]


def thumb(i: str) -> str:
    return f"/jf/Items/{i}/Images/Primary?maxHeight=720&quality=90"


def film(f: tuple, progress: int = 0) -> dict:
    i, title, year, minutes, *_ = f
    return {
        "title": title, "node": f"jf:{i}", "id": i, "kind": "video", "type": "Movie",
        "sub": f"{year} · {minutes} min", "desc": f[6], "thumb": thumb(i), "progress": progress,
        "minutes": minutes, "played": False, "wide": False, "show": "", "show_title": "",
    }  # fmt: skip


def episode(e: tuple, progress: int = 0) -> dict:
    i, season, n, title, minutes = e
    return {
        "title": title, "node": f"jf:{i}", "id": i, "kind": "video", "type": "Episode",
        "sub": f"{SHOW[1]} · S{season:02d}E{n:02d} · {minutes} min", "desc": "", "thumb": thumb(SHOW[0]),
        "progress": progress, "minutes": minutes, "played": False, "wide": False,
        "show": f"jf:{SHOW[0]}", "show_title": SHOW[1],
    }  # fmt: skip


def series_card() -> dict:
    return {"title": SHOW[1], "node": f"jf:{SHOW[0]}", "id": SHOW[0], "kind": "folder", "type": "Series",
            "sub": "2008", "desc": "Short films from the Blender Foundation.", "thumb": thumb(SHOW[0]), "progress": 0,
            "minutes": 0, "played": False, "wide": "", "show": "", "show_title": ""}  # fmt: skip


def show_page() -> dict:
    """jf_routes.show_page: e1 watched, e2 half watched (the next), e3 unwatched; a second season of one episode."""
    eps = [episode(EPISODES[0]) | {"played": True}, episode(EPISODES[1], 50), episode(EPISODES[2])]
    eps = [e | {"season": 1, "n": n, "added": "", "title": f"{SHOW[1]} S01E0{n} - {e['title']}",
                "wide": f"/jf/Items/{e['id']}/Images/Thumb"} for n, e in enumerate(eps, 1)]  # fmt: skip
    eps.append(episode(("e4", 2, 1, "Sprite Fright", 10)) | {"season": 2, "n": 1, "added": "", "wide": ""})
    eps = [e | {"cc": e["id"] in SUBBED} for e in eps]  # e1 has English subtitles (CC)
    return series_card() | {"year": 2008, "score": 8.1, "genres": ["Animation"], "people": [], "backdrop": "",
                            "seasons": [{"id": "x1", "name": "Season 1", "n": 1}, {"id": "x2", "name": "Season 2", "n": 2}],
                            "next": eps[1], "episodes": eps}  # fmt: skip


# Watched marks and My list, changed by the app's POSTs (each test starts a new mock).
PLAYED: set[str] = set()
LISTED: list[str] = [f[0] for f in FILMS[:5]]
PEOPLE = {"p1": "Cary Grant", "p2": "Audrey Hepburn"}  # Charade's cast; p1 is also in His Girl Friday


def details(f: tuple) -> dict:
    cast = [{"id": "p1", "name": PEOPLE["p1"], "role": "Actor", "as": "Peter Joshua", "thumb": thumb("p1")},
            {"id": "p2", "name": PEOPLE["p2"], "role": "Actor", "as": "Regina Lampert", "thumb": thumb("p2")}] if f[0] == "m5" else []  # fmt: skip
    return film(f, 35 if f[0] == "m5" and "m5" not in FORGOTTEN else 0) | {"played": f[0] in PLAYED} | {
        "year": f[2], "rating": "", "score": 7.5, "genres": f[4], "cast": [], "directors": [f[5]],
        "people": cast + [{"id": "", "name": f[5], "role": "Director", "as": "", "thumb": ""}], "backdrop": "",
        "more": [film(x) for x in FILMS if x is not f and set(x[4]) & set(f[4])][:6],
        # m9 stands for an On my apps title: it opens in a streaming app, not here
        "apps": [{"name": "Prime Video", "url": "/api/streaming/go?app=prime&title=Test"}] if f[0] == "m9" else [],
        "cc": f[0] in SUBBED,
    }  # fmt: skip


def png(rgb: tuple[int, int, int], w: int = 320, h: int = 480) -> bytes:
    """A poster of one colour, darker to the foot (a gradient makes scrolling visible)."""
    rows = b"".join(b"\x00" + bytes(int(c * (1 - 0.6 * y / h)) for c in rgb) * w for y in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def make_video(ffmpeg: str, out: Path) -> Path:
    """Test patterns with a tone, as HLS (what Jellyfin's master.m3u8 hands the player): a 60-second one, and a
    3-second one (SHORT plays it) so a test can watch a video end."""
    out.mkdir(parents=True, exist_ok=True)
    for name, seconds in (("sample", 60), ("short", 3)):
        playlist = out / f"{name}.m3u8"
        if not playlist.exists():
            subprocess.run(
                [ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-f", "lavfi",
                 "-i", "sine=frequency=440", "-t", str(seconds), "-c:v", "h264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-hls_time", "6", "-hls_playlist_type", "vod", "-hls_segment_filename", str(out / f"{name}%d.ts"),
                 str(playlist)],
                check=True, timeout=300,
            )  # fmt: skip
    return out


SHORT = {"e2"}  # plays the 3-second clip
NEXT = {"e2": "e3", "e1": "e2"}  # jf_routes.next_episode


# The friends' door (profiles.py), at /friend on the mock: every /api route but sign-in needs a session (Bearer or
# ?mt=), the owner's parts answer 404. One friend, "ana" with password "pw" (test values).
FRIEND = "/friend"
LINKED = "/friend-ts"  # the same door, from a device whose Tailscale account is linked to Ana's profile
LIVE_DOOR = "/friend-live"  # the same door, with Ana given Live TV (friends.py LIVE)
SESSIONS: set[str] = set()
# The house's profiles at the home door: the owner (no session), "Kid" (no password) and "Gran" (password "pw2").
PROFILES = [
    {"id": "u1", "name": "Owner", "owner": True, "password": True},
    {"id": "g1", "name": "Gran", "owner": False, "password": True},
    {"id": "k1", "name": "Kid", "owner": False, "password": False},
]
HOME_SESSIONS: dict[str, str] = {}  # token → profile name
# The owner's friends (friends.py) and their invites: code "good-code-123" joins as Ana; TV code 123456 is showing.
LIBRARIES = ["Movies", "Stream", "Live TV"]  # Live TV: picked like a library (friends.py LIVE)
FRIENDS: dict[str, dict] = {"f1": {"id": "f1", "name": "Ana", "libraries": ["Movies"],
                                   "enabled": True, "mbps": 8, "last_seen": "", "invited": False}}
INVITES = {"good-code-123": "f1"}
# A TV's sign-in code (tvlink.py): the second check finds it typed on the phone.
PAIR_CHECKS = [0]
OWNER_ONLY = ("/api/alerts", "/api/tv/", "/api/iptv", "/api/live", "/api/recs", "/api/streaming")


class Handler(BaseHTTPRequestHandler):
    media: Path = Path()

    def door(self, method: str) -> bool:
        """At /friend: strip it and answer what the friends' door answers itself (True: answered)."""
        self.no_overlay = self.path.startswith("/nooverlay/")  # the home door, with a TV that lacks the overlay app
        if self.no_overlay:
            self.path = self.path[len("/nooverlay"):]
        if self.path.startswith("/wifi/"):  # the home door from a device on the Wi-Fi, not the tailnet (wizard.allowed)
            self.path = self.path[len("/wifi"):]
            if self.path.startswith("/api/friends"):
                self.send(403, b'{"detail":"Change settings from this Mac or a device on your tailnet"}',
                          "application/json")
                return True
        self.live_door = self.path.startswith(LIVE_DOOR + "/")
        if self.live_door:
            self.path = FRIEND + self.path[len(LIVE_DOOR):]
        linked = self.path.startswith(LINKED + "/")
        if linked:
            self.path = FRIEND + self.path[len(LINKED):]
        if not self.path.startswith(FRIEND + "/"):
            return self.home_door(method, urlsplit(self.path).path)
        self.path = self.path[len(FRIEND):]
        u = urlsplit(self.path)
        if method == "POST" and u.path == "/api/tailnet-sign-in":
            if not linked:
                self.send(404, b'{"detail":"No profile is linked to this Tailscale account"}', "application/json")
                return True
            token = f"t-{len(SESSIONS) + 1}"
            SESSIONS.add(token)
            self.json({"token": token, "name": "Ana"})
            return True
        if method == "POST" and u.path == "/api/tv/pair":
            PAIR_CHECKS[0] = 0
            self.json({"code": "246810", "secret": "pair-secret-1"})
            return True
        if method == "POST" and u.path == "/api/tv/pair/check":
            PAIR_CHECKS[0] += 1
            if PAIR_CHECKS[0] < 2:
                self.json({"token": ""})
                return True
            token = f"t-{len(SESSIONS) + 1}"
            SESSIONS.add(token)
            self.json({"token": token, "name": "Ana"})
            return True
        if method == "POST" and u.path == "/api/join":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            who = INVITES.pop(body.get("code", ""), None)
            if not who:
                self.send(404, b'{"detail":"This invite was used or has ended"}', "application/json")
                return True
            token = f"t-{len(SESSIONS) + 1}"
            SESSIONS.add(token)
            self.json({"token": token, "name": FRIENDS[who]["name"]})
            return True
        if method == "POST" and u.path == "/api/login":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if (body.get("name"), body.get("password")) != ("ana", "pw"):
                self.send(401, b'{"detail":"Wrong name or password"}', "application/json")
                return True
            token = f"t-{len(SESSIONS) + 1}"
            SESSIONS.add(token)
            self.json({"token": token, "name": "Ana"})
            return True
        if not u.path.startswith(("/api/", "/jf/Videos/")):
            return False  # posters need no session
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else parse_qs(u.query).get("mt", [""])[0]
        if token not in SESSIONS:
            self.send(401, b'{"detail":"Sign in first"}', "application/json")
        elif u.path.startswith(OWNER_ONLY):
            self.send(404, b"not found", "text/plain")
        elif u.path == "/api/me":
            self.json({"role": "friend", "name": "Ana", "jellyfin": "https://jellyfin.home.example.com:8920",
                       "live": self.live_door})
        elif method == "POST" and u.path == "/api/jf/cast":  # the mock's titles are local files: not castable here
            self.send(409, b'{"detail":"This title casts only to a TV that runs Tailscale and the Jellyfin app"}', "application/json")
        elif method == "POST" and u.path == "/api/tv-code":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if body.get("code") == "123456":
                self.json({"ok": True})
            else:
                self.send(404, b'{"detail":"No TV is showing that code"}', "application/json")
        elif u.path == "/api/connectors":  # a friend's: only the Jellyfin app on their own TV
            self.json({"tvs": ["Ana's TV"]})
        elif method == "POST" and u.path == "/api/logout":
            SESSIONS.discard(token)
            self.send(204, b"", "text/plain")
        else:
            return False
        return True

    def home_door(self, method: str, path: str) -> bool:
        """The home door's own answers: who this is, the house's profiles, and a house profile's sign-in and out."""
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if method == "GET" and path == "/api/me":
            name = HOME_SESSIONS.get(token)
            self.json({"role": "profile", "name": name} if name else {"role": "owner", "name": ""})
        elif method == "GET" and path == "/api/profiles":
            self.json(PROFILES)
        elif path.startswith("/api/friends") and token:
            self.send(403, b'{"detail":"Only the owner manages friends"}', "application/json")
        elif method == "GET" and path == "/api/friends":
            self.json({"libraries": LIBRARIES, "friends": sorted(FRIENDS.values(), key=lambda f: f["name"]),
                       "tailscale": False, "app_link": ""})
        elif method == "POST" and path == "/api/friends":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if any(f["name"].lower() == body["name"].lower() for f in FRIENDS.values()):
                self.send(409, f'{{"detail":"{body["name"]} already has an account"}}'.encode(), "application/json")
                return True
            new = f"f{len(FRIENDS) + 1}"
            FRIENDS[new] = {"id": new, "name": body["name"], "libraries": sorted(body["libraries"]),
                            "enabled": True, "mbps": 8, "last_seen": "", "invited": False}
            self.json(FRIENDS[new])
        elif path.startswith("/api/friends/"):
            parts = path.split("/")
            f = FRIENDS.get(parts[3])
            if not f:
                self.send(404, b'{"detail":"No such friend"}', "application/json")
            elif method == "PATCH":
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                f.update({k: (sorted(v) if k == "libraries" else v) for k, v in body.items()})
                self.json(f)
            elif method == "DELETE":
                del FRIENDS[parts[3]]
                self.send(204, b"", "text/plain")
            elif parts[-1] == "invite":
                f["invited"] = True
                INVITES["fresh-code-456"] = f["id"]
                link = "mimirtv://join?server=http%3A%2F%2F127.0.0.1%3A8790%2Ffriend&code=fresh-code-456"
                self.json({"text": f"Hi {f['name']}! Open this link: {link}", "link": link, "tailscale": ""})
            elif parts[-1] == "password":
                self.json({"password": "new-pw-789"})
            else:
                return False
        elif method == "POST" and path == "/api/login":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            pair = (body.get("name"), body.get("password"))
            if pair == ("ana", "pw"):
                self.send(403, b'{"detail":"This is a friend\'s account: it signs in at the friends\' address"}', "application/json")
            elif pair not in (("Kid", ""), ("Gran", "pw2")):
                self.send(401, b'{"detail":"Wrong name or password"}', "application/json")
            else:
                new = f"h-{len(HOME_SESSIONS) + 1}"
                HOME_SESSIONS[new] = body["name"]
                self.json({"token": new, "name": body["name"]})
        elif method == "POST" and path == "/api/logout":
            HOME_SESSIONS.pop(token, None)
            self.send(204, b"", "text/plain")
        else:
            return False
        return True

    def listen(self, name: str) -> None:
        """A TV app waiting for Play on TV (tvlink.py): a TV named "Test TV" gets a play of m1 at once."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(b": linked\n\n")
            if name == "Test TV":
                self.wfile.write(b'data: {"kind": "play", "id": "m1"}\n\n')
            self.wfile.flush()
            for _ in range(120):
                time.sleep(1)
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send(self, code: int, body: bytes, kind: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        # The web host runs the app from another origin (its dev or test server); a phone needs none of this.
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, data) -> None:
        self.send(200, json.dumps(data).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        if self.door("GET"):
            return
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        by_id = {f[0]: f for f in FILMS}
        p = u.path
        if p == "/api/tv/overlay":  # the TV has the overlay app, unless the address names /nooverlay
            return self.json({"ready": not self.no_overlay})
        if p == "/api/tv/listen":
            return self.listen(q.get("name", ""))
        if p == "/api/jf/home":
            return self.json({
                "resume": [x for x in [film(FILMS[4], 35), episode(EPISODES[1], 60)] if x["id"] not in FORGOTTEN],
                "next_up": [episode(EPISODES[2])],
                "new": [episode(EPISODES[0]) | {"new": 3}],
            })  # fmt: skip
        if p == "/api/jf/browse":  # Your library: the libraries, then one's titles
            if not q.get("id"):
                return self.json({"title": "Your library", "items": [
                    {"id": "lib1", "title": "Movies", "type": "CollectionFolder", "kind": "folder", "sub": "",
                     "thumb": thumb("lib1"), "progress": 0}]})  # fmt: skip
            return self.json({"title": "Movies", "items": [film(f) for f in FILMS[:3]]})
        if p == "/api/jf/list":
            channel = {"title": CHANNEL[1], "node": f"jf:{CHANNEL[0]}", "id": CHANNEL[0], "kind": "video", "type": "Movie",
                       "sub": "Live", "thumb": thumb(CHANNEL[0]), "progress": 0, "live": True, "added": 1}  # fmt: skip
            by = {f[0]: f for f in FILMS}
            mine = [film(by[i]) | {"added": 1_700_000_000 - n, "live": False} for n, i in enumerate(LISTED) if i in by]
            return self.json(mine + [series_card() | {"added": 2, "live": False}, channel])
        if p.startswith("/api/jf/person/"):
            pid = p.rsplit("/", 1)[1]
            works = {"p1": ["m5", "m4"], "p2": ["m5"]}.get(pid)
            if not works:
                return self.send(404, b"{}", "application/json")
            return self.json({"id": pid, "name": PEOPLE[pid], "thumb": thumb(pid), "items": [film(by_id[w]) for w in works]})
        if p == "/api/jf/channels":
            return self.json(channels(q, parse_qs(u.query).get("group", [])))
        if p == "/api/jf/people":
            words = (q.get("q") or "").lower()
            return self.json([{"id": i, "name": n, "thumb": thumb(i), "count": 2 if i == "p1" else 1}
                              for i, n in PEOPLE.items() if words and words in n.lower()])  # fmt: skip
        if p == "/api/streaming/suggest":
            low = (q.get("q") or "").lower()
            return self.json([t for t in SUGGEST if low in t.lower()])
        if p == f"/api/p/{SRC}/suggest":
            low = (q.get("q") or "").lower()
            return self.json([t for t, _ in SRC_FILMS if low in t.lower()][:5])
        if p == f"/api/p/{SRC}/search":
            low = (q.get("q") or "").lower()
            hits = [src_video(t, y) for t, y in SRC_FILMS if low and low in t.lower()]
            if low and low in "the general (1926)":
                hits.append(src_folder("The General (1926)", "film/general"))
            return self.json([{"section": "Films", "items": hits}] if hits else [])
        if p == "/api/recs":
            return self.json({"category": "worth_the_hype", "label": "Worth the hype on your apps",
                              "items": [on_apps("The Gold Rush", 1925, "8.1 on 90,000 votes")]})  # fmt: skip
        if p == "/api/streaming/trending":
            return self.json([on_apps("Sherlock Jr.", 1924)])
        if p == "/api/streaming/rows":
            return self.json([{"app": "demo", "name": "Demo app", "items": [on_apps("The Navigator", 1924)]}])
        if p == "/api/alerts":  # alerts.py's shape: a failing job and a show that no longer plays
            return self.json({"alerts": [a for a in [
                {"id": "job:new-episodes", "kind": "job", "title": "New episodes has failed 3 times in a row",
                 "detail": "macOS is blocking mimir-tv from the media folder in Documents.", "since": "2026-12-02T10:00:00+00:00"},
                {"id": f"show:demo:{SRC_SHOW}", "kind": "show", "title": f"{SRC_SHOW} doesn't play",
                 "detail": "None of the 3 episodes checked played.", "since": "2026-12-03T04:00:00+00:00"},
                {"id": "copy:demo:The Phantom (Serials)", "kind": "copy", "title": "The Phantom has two copies",
                 "detail": "“The Phantom (Serials)” no longer plays; “The Phantom” does. Remove the old copy to keep one.",
                 "since": "2026-12-03T04:00:00+00:00", "action": "Remove Old Copy"},
            ] if a["id"] not in DISMISSED]})  # fmt: skip
        if p == "/api/connectors":
            return self.json({"providers": [{"id": SRC, "name": "Demo source"}], "tvs": ["Living room", "Bedroom"]})
        if p == f"/api/p/{SRC}/home":
            films = [src_video(t, y) for t, y in SRC_FILMS]
            films[0]["jf_id"] = "m6"  # one Jellyfin has already: it opens its title page
            return self.json([
                {"section": "Silent films", "node": node("films"), "items": films},
                {"section": "Serials", "node": node("serials"), "items": [src_folder(SRC_SHOW, "show")]},
            ])  # fmt: skip
        if p == f"/api/p/{SRC}/browse":
            found = browse(q.get("node", ""))
            return self.json(found) if found else self.send(404, b"{}", "application/json")
        if p == "/mock/added":
            return self.json(ADDED)
        if p == "/api/jf/search":
            words = (q.get("q") or "").lower().split()
            return self.json([film(f) for f in FILMS if words and all(w in f[1].lower() for w in words)])
        if p == "/api/jf/title":
            if q.get("id") == "m2":  # a page that takes a moment, as the real server's do
                time.sleep(1.0)
            if q.get("id") == "m4":  # a page mimir-tv fails to answer
                return self.send(502, b"{}", "application/json")
            f = by_id.get(q.get("id", ""))
            e = next((e for e in EPISODES if e[0] == q.get("id")), None)
            if e:  # an episode's page: its show, and no cast or genres here
                return self.json(episode(e) | {"year": "", "score": "", "genres": [], "people": [], "more": []})
            return self.json(details(f)) if f else self.send(404, b"{}", "application/json")
        if p == f"/api/jf/show/{SHOW[0]}":
            return self.json(show_page())
        if p == "/api/jf/subtitles/finds":  # each new poll (t) finishes the oldest search; the next runs, the rest wait
            t = parse_qs(urlsplit(self.path).query).get("t", ["0"])[0]
            line = [i for i in FIND_ORDER if i in FINDING]
            if line and t != POLLED[0]:
                FINDING.discard(line[0])
                SUBBED.add(line[0])
                DONE.append(line[0])
                line = line[1:]
            POLLED[0] = t
            state = lambda n: "searching" if n == 0 else "queued"  # noqa: E731
            return self.json([{"id": i, "state": "done", "message": "English subtitles added.", "label": "English", "progress": 100} for i in DONE]
                             + [{"id": i, "state": state(n), "message": "", "label": "", "progress": 40 if n == 0 else 0} for n, i in enumerate(line)])  # fmt: skip
        if p.startswith("/api/jf/subtitles/") and p.endswith("/find"):  # CC's Find: done at the first check
            item = p.split("/")[4]
            if item in FINDING:
                FINDING.discard(item)
                SUBBED.add(item)
                return self.json({"id": item, "state": "done", "message": "English subtitles added.", "label": "English"})
            return self.json({"id": item, "state": "idle", "message": "", "label": ""})
        if p.startswith("/api/jf/subtitles/") and p.count("/") == 4:  # CC: m5 (and what Find found) has English
            item = p.split("/")[4]
            return self.json({"tracks": [{"index": 2, "label": "English"}] if item in SUBBED else []})
        if p.startswith("/api/jf/subtitles/") and p.endswith("/2"):  # one line for the whole video: on wherever it is
            return self.json({"cues": [{"start": 0, "end": 100000, "text": "Hello there"}]})
        if p.startswith("/api/jf/resume/"):
            return self.json({"start": 20.0 if p.endswith("/m5") else 0.0})
        if p.startswith("/api/jf/why/"):  # why a title didn't play (jf_routes.why_not)
            gone = p.rsplit("/", 1)[1] in GONE
            return self.json({"message": "The source no longer has this episode. If it comes back, it plays again." if gone else ""})
        if p.startswith("/api/jf/play/") and p.rsplit("/", 1)[1] in GONE:
            return self.send(404, b"", "text/plain")
        if p.startswith("/api/jf/play/"):
            if (cid := p.rsplit("/", 1)[1]) in dict((c[0], 1) for c in CHANNELS):
                WATCHED[:] = [cid] + [w for w in WATCHED if w != cid]
            clip = "short" if p.rsplit("/", 1)[1] in SHORT else "sample"
            return self.send(302, b"", "text/plain", {"Location": f"/media/{clip}.m3u8"})
        if p.startswith("/api/jf/next/"):
            n = NEXT.get(p.rsplit("/", 1)[1])
            return self.json(episode(next(e for e in EPISODES if e[0] == n)) if n else {})
        if p.startswith("/jf/Items/") and "/Images/" in p:
            key = p.split("/")[3]
            rgb = COLOURS[sum(map(ord, key)) % len(COLOURS)]
            return self.send(200, png(rgb), "image/png", {"Cache-Control": "max-age=86400"})
        if p.startswith("/media/"):
            f = (self.media / p.removeprefix("/media/")).resolve()
            if f.parent == self.media.resolve() and f.is_file():
                kind = "application/vnd.apple.mpegurl" if f.suffix == ".m3u8" else "video/mp2t"
                return self.send(200, f.read_bytes(), kind)
        self.send(404, b"not found", "text/plain")

    def do_PATCH(self) -> None:  # noqa: N802
        if not self.door("PATCH"):
            self.send(404, b"not found", "text/plain")

    def do_DELETE(self) -> None:  # noqa: N802
        if self.door("DELETE"):
            return
        u = urlsplit(self.path)
        if u.path.startswith("/api/jf/resume/"):
            FORGOTTEN.add(u.path.rsplit("/", 1)[1])
            WATCHED[:] = [w for w in WATCHED if w != u.path.rsplit("/", 1)[1]]
            return self.send(204, b"", "text/plain")
        if u.path == "/api/jf/list":
            i = parse_qs(u.query).get("id", [""])[0]
            FAVS.discard(i)
            if i in LISTED:
                LISTED.remove(i)
            return self.send(204, b"", "text/plain")
        self.send(404, b"not found", "text/plain")

    def do_OPTIONS(self) -> None:  # noqa: N802 (a browser asks before a JSON POST)
        self.send(204, b"", "text/plain", {"Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE", "Access-Control-Allow-Headers": "Content-Type, Authorization"})

    def do_POST(self) -> None:  # noqa: N802
        if self.door("POST"):
            return
        if self.path.startswith("/api/jf/subtitles/") and self.path.endswith("/find"):
            item = self.path.split("/")[4]
            if item in LIMITED:
                return self.json({"id": item, "state": "limit", "message": LIMIT_NOTE, "label": ""})
            FINDING.add(item)
            FIND_ORDER.append(item)
            if len(FINDING) > 1:
                return self.json({"id": item, "state": "queued", "message": "Waiting for another title's subtitles…", "label": ""})
            return self.json({"id": item, "state": "searching", "message": "Looking for English subtitles…", "label": "", "progress": 40})
        if self.path.startswith("/api/test/gone/"):  # a test: this title's video is gone from its source ("-": none)
            GONE.clear() if self.path.endswith("/-") else GONE.add(self.path.rsplit("/", 1)[1])
            return self.send(204, b"", "application/json")
        if self.path == "/api/alerts/act":  # the old copy removed: its alert is gone
            DISMISSED.add(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")["id"])
            return self.send(204, b"", "application/json")
        if self.path == "/api/alerts/dismiss":
            DISMISSED.update(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")["ids"])
            return self.send(204, b"", "application/json")
        if self.path == "/api/tv/ack":  # the TV app got a play: only a well-formed one counts
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            return self.json({}) if body.get("id") else self.send(422, b"{}", "application/json")
        if self.path in (f"/api/p/{SRC}/jellyfin/video", f"/api/p/{SRC}/jellyfin"):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            ADDED.append({"path": self.path.rsplit("/", 1)[1]} | body)
            return self.json({"id": "e2" if "episode" in body else "m8"} | ({"episodes": 2} if "episode" in body else {}))
        if self.path == "/api/jf/tv":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            ADDED.append({"path": "tv"} | body)
            return self.json({"playing": body["id"]})
        if self.path in ("/api/jf/watched", "/api/jf/list"):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/api/jf/watched":
                (PLAYED.add if body["on"] else PLAYED.discard)(body["id"])
                return self.json({"played": body["on"]})
            if body["id"] in dict((c[0], 1) for c in CHANNELS):
                FAVS.add(body["id"])
            elif body["id"] not in LISTED:
                LISTED.insert(0, body["id"])
            return self.json({"added": [body["id"]], "already": []})
        if self.path == "/api/tv/send":  # checked as mimir-tv's tvmessage.Stroke checks it
            m = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}").get("message", {})
            pts = m.get("points", [])
            good = m.get("kind") == "clear" or (
                m.get("kind") == "stroke" and 1 <= len(pts) <= 200 and m.get("hold") in (0, 3, 6, 15, 30, 60, 300)
                and all(len(p) == 3 and all(0 <= v <= 1 for v in p) for p in pts) and 0 < m.get("aspect", 0) < 4
            )
            return self.send(202 if good else 422, b"null", "application/json")
        if self.path == "/api/tv/photo":
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return self.send(202 if data and self.headers.get("Content-Type", "").startswith("image/") else 415, b"null", "application/json")
        if self.path in ("/api/jf/playing",):  # progress reports, My list: accepted, not kept
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return self.send(204, b"", "text/plain")
        self.send(404, b"not found", "text/plain")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8790")))  # PORT: Exact's test runner
    ap.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "/Applications/Jellyfin.app/Contents/MacOS/ffmpeg")
    a = ap.parse_args()
    Handler.media = make_video(a.ffmpeg, Path(tempfile.gettempdir()) / "mimir-tv-app-mock")
    print(f"mock mimir-tv on http://127.0.0.1:{a.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
