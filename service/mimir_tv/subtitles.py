"""Finding English subtitles for a film or episode that has none: CC's "Find CC" (docs/roadmap.md, Subtitles).

1. Search: for a film, YIFY Subtitles by its IMDb id (no account), then OpenSubtitles; for an episode, OpenSubtitles
   by its series' IMDb id with the season and episode numbers (the house's API key, and optionally its login, kept in
   the vault: Settings › Subtitles, subtitle_account.py).
   The ids and numbers are all that leave the network.
2. The best English files, up to CANDIDATES from each site, are downloaded one by one, only as they are needed.
3. Each is lined up with this film's own speech: ffsubsync (an offset and a frame-rate change) against the film's
   sound, which ffmpeg pulls once (mono, 16 kHz).
4. Each is scored (score): how much better its lines meet the speech where ffsubsync put them than a few seconds off.
   Subtitles that belong to this film fit sharply at one time and worse either side; another film's fit about as
   well anywhere. ffsubsync reports success for another film's subtitles too (2026-12-07), so this decides.
5. The first that fits is written beside the film as <name>.en.srt and Jellyfin re-reads the film, so CC and every
   Jellyfin app have it. None fits: nothing is written, and CC says so plainly.

One search runs at a time; others wait in line (queued: a show's episodes tapped one after another). Each title's
state is kept until mimir-tv restarts.
"""

import io
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
import zipfile
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path

import httpx
import webrtcvad

from mimir_tv.jellyfin import Jellyfin, JellyfinError
from mimir_tv.recs import codes

FFMPEG = "/Applications/Jellyfin.app/Contents/MacOS/ffmpeg"  # Jellyfin's own
YIFY = "https://yifysubtitles.ch"
OPENSUBTITLES = "https://api.opensubtitles.com/api/v1"
OPENSUBTITLES_AGENT = "mimir-tv v0.1"  # the API wants an app name; nothing of the house's is in it
CANDIDATES = 3
FIT = 0.03  # the least score a synced file must have. Its own subtitles: a 173-minute film 0.14 (2026-12-07), a
# 59-minute drama episode 0.063 (music and noise under the talk: 0.06 threw that away); other titles' subtitles
# synced to it: 0.001 to 0.010 (2026-12-08, four films against that episode). 0.03: three times the worst wrong one.
NEAR = (-6, -3, 3, 6)  # seconds either side that a file that fits fits worse at
MAX_OFFSET = 600  # how far off ffsubsync looks (its default, 60 s, missed a 90 s shift: a stream with another intro)
FRAME = 0.03  # seconds in a speech frame (webrtcvad takes 10, 20 or 30 ms)
RATE = 16000
PIECES = 6  # the sound's pieces pulled side by side (Tools.sound)
AUDIO_TIMEOUT = 3 * 3600  # a film's sound from a stream source comes at the source's pace
SYNC_TIMEOUT = 15 * 60
HEADERS = {"User-Agent": "Mozilla/5.0"}  # the site answers a browser; nothing of the house's is in it

ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL)
LANG = re.compile(r"sub-lang[^>]*>\s*([^<]+?)\s*<")
RATING = re.compile(r"rating-cell[^>]*>\s*(?:<[^>]*>\s*)*(-?\d+)")
PAGE = re.compile(r'href="(/subtitles/[a-z0-9-]+)"')
ZIP = re.compile(r'href="(/subtitle/[a-z0-9-]+\.zip)"')
TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")

ENGLISH_ONLY = "Find CC is for English-language titles for now."
NONE_FOUND = "No English subtitles could be found for this {}."
NONE_FIT = "No English subtitles could be found and synced for this {}."
NO_KEY = "Subtitles for episodes need an OpenSubtitles API key. Add one in Settings."
BAD_KEY = "OpenSubtitles didn't accept the API key. Check it in Settings."
BAD_LOGIN = (
    "OpenSubtitles didn't accept the username or password. Use your opensubtitles.com username, not your email "
    "(the website takes either; its API only the username)."
)
DOWN = "OpenSubtitles didn't answer. Try again later."
RECENT = 8  # finished searches Settings lists
QUOTA = "Today's subtitle downloads are used up. Find CC works again {}."


class SubtitleError(Exception):
    """A step failed: the site, the download, the film's sound or the sync."""


class Plain(SubtitleError):
    """A failure whose message is for the person as it is (the key, the login, the site down): no detail added."""


class QuotaError(Plain):
    """OpenSubtitles' downloads for the day are used up: the player says so plainly, with when they come back."""


def back_at(answer: dict) -> str:
    """When OpenSubtitles' downloads come back (its reset_time_utc), in this Mac's time: "at 6:00 PM"."""
    try:
        when = datetime.fromisoformat(answer["reset_time_utc"]) + timedelta(seconds=1)
    except (KeyError, TypeError, AttributeError, ValueError):
        return "tomorrow"
    local = when.astimezone()
    day = "" if local.date() == datetime.now(local.tzinfo).date() else " tomorrow"
    return f"at {local.strftime('%I:%M %p').lstrip('0')}{day}"


def english(listing: str) -> list[str]:
    """A film's YIFY page → its English subtitles' pages, best rated first."""
    found = []
    for row in ROW.findall(listing):
        lang, rating, page = LANG.search(row), RATING.search(row), PAGE.search(row)
        if lang and page and lang.group(1).lower() == "english":  # newer pages: "english"
            found.append((-int(rating.group(1)) if rating else 0, page.group(1)))
    return [p for _, p in sorted(found)]


def srt_of(data: bytes) -> str:
    """The subtitle file in a downloaded zip (the largest .srt), as text."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".srt")]
            if not names:
                raise SubtitleError("no .srt in the download")
            raw = z.read(max(names, key=lambda n: z.getinfo(n).file_size))
    except zipfile.BadZipFile as e:
        raise SubtitleError("the download is not a zip") from e
    return text_of(raw)


def text_of(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")  # older files: Windows' Western encoding


class Yify:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(base_url=YIFY, headers=HEADERS, timeout=30, transport=transport)

    def candidates(self, imdb: str) -> Iterator[str]:
        """The film's English subtitles as text, best rated first, downloaded only as they are asked for."""
        try:
            r = self.http.get(f"/movie-imdb/{imdb}")
            if r.status_code == 404:
                return
            r.raise_for_status()
            for page in english(r.text)[:CANDIDATES]:
                p = self.http.get(page)
                p.raise_for_status()
                link = ZIP.search(p.text)
                if not link:
                    continue
                z = self.http.get(link.group(1), headers={"Referer": YIFY + page})  # the site wants its own page
                z.raise_for_status()
                yield srt_of(z.content)
        except httpx.HTTPError as e:
            raise SubtitleError(f"the subtitle site didn't answer ({type(e).__name__})") from e


NAMED = re.compile(r"\s*(\([^)]*\)|·.*)\s*$")  # a library's ending on a name: " (English TV shows)", " · Telugu"


def plain_name(name: str) -> str:
    """A title as it is known elsewhere: without the library's ending."""
    return NAMED.sub("", name or "").strip()


def same_name(a: str, b: str) -> bool:
    letters = lambda x: re.sub(r"[^0-9a-z]+", "", (x or "").lower())
    return bool(letters(a)) and letters(a) == letters(b)


def ranked(found: list[dict], name: str = "") -> list[int]:
    """OpenSubtitles' search results → the English files worth trying: people's own (not machine or AI translated,
    not only the foreign parts), trusted uploaders first, then the most downloaded. name (a search by name): only
    results for a title of that name (the show's, for an episode), so no download goes on a look-alike."""
    keep = []
    for f in found:
        a = f.get("attributes") or {}
        bad = a.get("machine_translated") or a.get("ai_translated") or a.get("foreign_parts_only")
        about = a.get("feature_details") or {}
        if name and not same_name(about.get("parent_title") or about.get("title") or "", name):
            continue
        if a.get("language") == "en" and not bad and a.get("files"):
            keep.append((not a.get("from_trusted"), -(a.get("download_count") or 0), a["files"][0]["file_id"]))
    return [file_id for *_, file_id in sorted(keep)]


class OpenSubtitles:
    """opensubtitles.com's API, with the house's API key. A key alone gets 5 downloads a day; with the account's
    username and password (a login, made once and kept for the day) it gets the account's own (20 when free)."""

    def __init__(self, key: str, username: str = "", password: str = "", transport: httpx.BaseTransport | None = None):
        headers = {"Api-Key": key, "User-Agent": OPENSUBTITLES_AGENT, "Accept": "application/json"}
        self.http = httpx.Client(
            base_url=OPENSUBTITLES, headers=headers, timeout=30, transport=transport, follow_redirects=True
        )
        self.username, self.password, self.token = username, password, ""
        self.remaining: int | None = None  # downloads left today, as the last download said

    def _get(self, path: str, params: list) -> httpx.Response:
        r = self.http.get(path, params=params)
        if r.status_code in (401, 403):
            raise Plain(BAD_KEY)
        r.raise_for_status()
        return r

    def login(self) -> None:
        """The account's token, once: downloads then count against the account's own limit."""
        if self.token or not self.username:
            return
        login = {"username": self.username, "password": self.password}
        r = self.http.post("/login", json=login)
        if r.status_code == 429:  # one login a second for each address: wait it out once
            time.sleep(1.1)
            r = self.http.post("/login", json=login)
        if r.status_code in (400, 401):
            raise Plain(BAD_LOGIN)
        if r.status_code == 403:
            raise Plain(BAD_KEY)
        r.raise_for_status()
        self.token = r.json().get("token") or ""

    def check(self) -> None:
        """For Settings: the key answers a search (no download is used), and the login signs in."""
        try:
            self._get("/subtitles", [("imdb_id", "63350"), ("languages", "en")])
            self.login()
        except httpx.HTTPError as e:
            raise Plain(DOWN) from e

    def candidates(self, query: dict[str, str], name: str = "") -> Iterator[str]:
        """English subtitles for query (an IMDb or TMDB id, the show's with season_number and episode_number, or a
        name), best first, downloaded only as they are asked for: each download counts against the day's limit.
        name: a search by name keeps only results for that title (ranked)."""
        try:
            # The API answers a redirect unless the query's names are in order.
            r = self._get("/subtitles", sorted({**query, "languages": "en"}.items()))
            for file_id in ranked(r.json().get("data") or [], name)[:CANDIDATES]:
                self.login()
                auth = {"Authorization": f"Bearer {self.token}"} if self.token else {}
                d = self.http.post("/download", json={"file_id": file_id}, headers=auth)
                if d.status_code in (406, 429):
                    try:
                        answer = d.json()
                    except ValueError:
                        answer = {}
                    self.remaining = 0
                    raise QuotaError(QUOTA.format(back_at(answer)))
                if d.status_code in (401, 403):
                    raise Plain(BAD_LOGIN if self.token else BAD_KEY)
                d.raise_for_status()
                answer = d.json()
                if isinstance(answer.get("remaining"), int):
                    self.remaining = answer["remaining"]
                f = self.http.get(answer["link"])
                f.raise_for_status()
                yield text_of(f.content)
        except httpx.HTTPError as e:
            raise Plain(DOWN) from e


def imdb_number(imdb: str) -> str:
    return str(int(imdb.removeprefix("tt")))


def cue_times(srt: str) -> list[tuple[float, float]]:
    """Each line's start and end, in seconds."""
    out = []
    for m in TIME.finditer(srt):
        h1, m1, s1, f1, h2, m2, s2, f2 = m.groups()
        out.append(
            (
                int(h1) * 3600 + int(m1) * 60 + int(s1) + int(f1.ljust(3, "0")) / 1000,
                int(h2) * 3600 + int(m2) * 60 + int(s2) + int(f2.ljust(3, "0")) / 1000,
            )
        )
    return out


def fit(cues: list[tuple[float, float]], speech: list[bool]) -> float:
    """How well subtitles fit the speech: the share of on-screen time that has speech, less the share of the whole
    sound that has speech (what lines at random times would get). Near 0: not this cut, or not this film."""
    if not speech or not cues:
        return 0.0
    on = [False] * len(speech)
    for start, end in cues:
        for i in range(max(0, int(start / FRAME)), min(len(speech), int(end / FRAME) + 1)):
            on[i] = True
    shown = sum(on)
    if not shown:
        return 0.0
    return sum(1 for o, s in zip(on, speech, strict=True) if o and s) / shown - sum(speech) / len(speech)


def score(cues: list[tuple[float, float]], speech: list[bool]) -> float:
    """fit where the lines are, less their best fit a few seconds either way: how sharply they belong there."""
    here = fit(cues, speech)
    return here - max(fit([(a + d, b + d) for a, b in cues], speech) for d in NEAR)


def pieces(seconds: float, n: int = PIECES) -> list[tuple[float, float | None]]:
    """Where each piece of the sound starts and how long it is (the last: to the end)."""
    size = seconds / n
    return [(i * size, size if i < n - 1 else None) for i in range(n)]


def join(parts: list[Path], lengths: list[float | None], wav: Path) -> None:
    """The pieces' sound end to end, each exactly as long as it should be (cut or padded with silence), so every
    moment stays where it is in the film."""
    with wave.open(str(wav), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        for part, length in zip(parts, lengths, strict=True):
            with wave.open(str(part)) as w:
                pcm = w.readframes(w.getnframes())
            if length is not None:
                want = round(length * RATE) * 2
                pcm = pcm[:want] + b"\0" * max(0, want - len(pcm))
            out.writeframes(pcm)


def pulled(files: list[Path], seconds: float) -> float:
    """How much of the sound is here (0 to 1): each piece's ffmpeg -progress file says how far it got (out_time_us,
    its newest line last). 0 when the film's length is unknown."""
    if seconds <= 0:
        return 0.0
    got = 0.0
    for f in files:
        try:
            found = re.findall(r"^out_time_us=(\d+)", f.read_text(), re.MULTILINE)
        except OSError:
            continue
        got += int(found[-1]) / 1e6 if found else 0
    return min(1.0, got / seconds)


@contextmanager
def watching(files: list[Path], seconds: float, progress: Callable[[float], None]):
    """Calls progress(pulled) each second while the pull runs, and once at the end."""
    stop = threading.Event()

    def watch():
        while not stop.wait(1):
            progress(pulled(files, seconds))

    threading.Thread(target=watch, daemon=True).start()
    try:
        yield
    finally:
        stop.set()
        progress(pulled(files, seconds))


class Tools:
    """The process edges: ffmpeg for the film's sound, webrtcvad for its speech, ffsubsync for the timing.

    The sound comes in PIECES pulled side by side (a stream source sends each connection at its own pace: one pull of
    a whole film took 239 s on 2026-12-08), then joined; when its length can't be read or a piece fails, in one."""

    def __init__(self, ffmpeg: str, run: Callable = subprocess.run, pieces: Callable[[], int] = lambda: PIECES):
        self.ffmpeg, self.run = ffmpeg, run
        self.pieces = pieces  # Settings: cc_sound_pieces, read at each film
        self.ffprobe = str(Path(ffmpeg).with_name("ffprobe"))

    def _pull(self, source: str, wav: Path, start: float = 0, length: float | None = None) -> None:
        cmd = [self.ffmpeg, "-nostdin", "-loglevel", "error", "-y"]
        cmd += ["-ss", f"{start:.3f}"] if start else []
        cmd += ["-i", source] + (["-t", f"{length:.3f}"] if length else [])
        cmd += ["-progress", str(wav.with_suffix(".progress"))]  # how far it is, for CC's ring (pulled)
        cmd += ["-vn", "-ac", "1", "-ar", str(RATE), "-sample_fmt", "s16", str(wav)]
        self.run(cmd, check=True, capture_output=True, timeout=AUDIO_TIMEOUT)

    def length(self, source: str) -> float:
        """The film's length in seconds, from the start of its file (0: unknown)."""
        cmd = [self.ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", source]
        try:
            out = self.run(cmd, check=True, capture_output=True, text=True, timeout=60).stdout.strip()
            return float(out)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
            return 0.0

    def sound(self, source: str, wav: Path, progress: Callable[[float], None] = lambda done: None) -> None:
        """The film's sound into wav. progress(done) says how much of it is here (0 to 1), about each second."""
        seconds = self.length(source)
        if seconds > max(1, self.pieces()) * 60:
            plan = pieces(seconds, max(1, self.pieces()))
            parts = [wav.with_name(f"{wav.stem}.{i}.wav") for i in range(len(plan))]
            try:
                reports = [x.with_suffix(".progress") for x in parts]
                with watching(reports, seconds, progress), ThreadPoolExecutor(len(plan)) as pool:
                    list(pool.map(lambda x: self._pull(source, x[0], *x[1]), zip(parts, plan, strict=True)))
                join(parts, [length for _, length in plan], wav)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, wave.Error):
                pass  # the provider may refuse several connections at once: one pull, as before
            finally:
                for part in parts:
                    part.unlink(missing_ok=True)
                    part.with_suffix(".progress").unlink(missing_ok=True)
        try:
            with watching([wav.with_suffix(".progress")], seconds, progress):
                self._pull(source, wav)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            raise SubtitleError(f"the film's sound couldn't be read ({type(e).__name__})") from e
        finally:
            wav.with_suffix(".progress").unlink(missing_ok=True)

    def speech(self, wav: Path) -> list[bool]:
        vad, step = webrtcvad.Vad(2), int(RATE * FRAME) * 2
        with wave.open(str(wav)) as w:
            pcm = w.readframes(w.getnframes())
        return [vad.is_speech(pcm[i : i + step], RATE) for i in range(0, len(pcm) - step + 1, step)]

    def sync(self, wav: Path, srt: str, work: Path) -> str:
        src, out = work / "in.srt", work / "out.srt"
        src.write_text(srt, encoding="utf-8")
        cmd = [sys.executable, "-m", "ffsubsync.ffsubsync", str(wav), "-i", str(src), "-o", str(out)]
        cmd += ["--ffmpegpath", str(Path(self.ffmpeg).parent), "--max-offset-seconds", str(MAX_OFFSET)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=SYNC_TIMEOUT)
            return out.read_text(encoding="utf-8", errors="replace")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            raise SubtitleError(f"the subtitles couldn't be lined up ({type(e).__name__})") from e


def sound_of(film: dict, direct: Callable[[str], str | None]) -> str | None:
    """Where a film's sound is read from: its file on this Mac, or for a stream source's title (.strm) the
    provider's freshly signed link (direct: the resolver link → that link). None: nowhere."""
    path = film.get("Path") or ""
    source = (film.get("MediaSources") or [{}])[0]
    if path.endswith(".strm"):
        return direct(source["Path"]) if source.get("Path") else None
    return path if path and source.get("Protocol") == "File" else None


def name_of(item: dict) -> str:
    """A title as Settings lists it: a film's name, or an episode's series, season and number."""
    if item.get("Type") == "Episode":
        show = item.get("SeriesName") or "Episode"
        return f"{show} S{item.get('ParentIndexNumber') or 0}E{item.get('IndexNumber') or 0}"
    return item.get("Name") or ""


def title_language(show: dict, tmdb: Callable[[str, str], str]) -> str:
    """What a film or show is spoken in, as a TMDB code ("" when unknown): the language mimir-tv's catalogue wrote
    for it (as a genre; a dub as "Hindi dubbed": the dub's language), else TMDB's original language."""
    for name in show.get("Genres") or []:
        found = codes([name.removesuffix(" dubbed")])
        if found:
            return found[0]
    tmdb_id = (show.get("ProviderIds") or {}).get("Tmdb") or ""
    return tmdb("tv" if show.get("Type") == "Series" else "movie", tmdb_id) if tmdb_id else ""


class Finder:
    """CC's search, one title at a time, in the background. source(item) is where its sound is read from: the file
    on this Mac, or a stream source's freshly signed link (None: nowhere). opensubtitles() is the
    house's OpenSubtitles account as Settings has it now, or None without a key (films then use YIFY alone, and
    episodes can't be searched)."""

    def __init__(
        self,
        jf: Jellyfin,
        yify: Yify,
        tools: Tools,
        source: Callable[[dict], str | None],
        start: Callable[[Callable[[], None]], None] = lambda run: threading.Thread(target=run, daemon=True).start(),
        wait: float = 20,
        opensubtitles: Callable[[], OpenSubtitles | None] = lambda: None,
        choices: Callable[[], dict] = lambda: {"cc_sources": ["yify", "opensubtitles"]},
        tmdb_language: Callable[[str, str], str] = lambda kind, tmdb_id: "",
    ):
        self.jf, self.yify, self.tools, self.source, self.begin, self.wait = jf, yify, tools, source, start, wait
        self.opensubtitles = opensubtitles
        self.choices = choices  # Settings: cc_sources, read at each search (English is the one language for now)
        self.tmdb_language = (
            tmdb_language  # Streaming.original_language: a title's language when the catalogue's is unknown
        )
        self.languages: dict[str, str] = {}  # each film's or show's, as asked
        self.names: dict[str, str] = {}  # each title's name, for Settings' list of recent searches
        self.history: deque[dict] = deque(maxlen=RECENT)
        self.waiting: deque[str] = deque()
        self.lock = threading.Lock()
        self.states: dict[str, dict] = {}
        self.busy = ""

    def language(self, item: dict) -> str:
        """The film's, or an episode's show's, language (TMDB code; "" unknown), kept once asked."""
        show_id = item.get("SeriesId") if item.get("Type") in ("Episode", "Season") else item.get("Id")
        show_id = show_id or item.get("Id") or ""
        if show_id not in self.languages:
            show = item if show_id == item.get("Id") else self.jf.details(show_id)
            self.languages[show_id] = title_language(show, self.tmdb_language)
        return self.languages[show_id]

    def offered(self, item_id: str) -> bool:
        """Whether Find CC is for this title: English subtitles, for English-language titles only (for now). Unknown
        languages are offered."""
        try:
            return self.language(self.jf.details(item_id)) in ("", "en")
        except JellyfinError:
            return True

    def status(self, item_id: str) -> dict:
        return {"id": item_id, "state": "idle", "message": "", "label": "", "progress": 0} | self.states.get(
            item_id, {}
        )

    def set(self, item_id: str, state: str, message: str, label: str = "", progress: int = 0) -> None:
        """progress: how far a search is, 0 to 100 (CC's ring): the sound is most of it (5 to 85), then each
        candidate's sync, then Jellyfin picking it up."""
        progress = 100 if state == "done" else progress
        self.states[item_id] = {"state": state, "message": message, "label": label, "progress": progress}
        if state in ("done", "none", "limit"):
            name = self.names.get(item_id, "")
            self.history.appendleft(
                {"id": item_id, "title": name, "state": state, "message": message, "at": time.time()}
            )

    def active(self) -> list[dict]:
        """The searches running or waiting now, the running one first: the Jobs page's On demand part."""
        live = [
            {"id": i, "title": self.names.get(i, "")} | s
            for i, s in self.states.items()
            if s["state"] in ("searching", "syncing", "queued")
        ]
        return sorted(live, key=lambda x: x["state"] == "queued")

    def recent(self) -> list[dict]:
        """The last few searches that finished, newest first: what CC has done (Settings › Subtitles)."""
        return list(self.history)

    def start(self, item_id: str) -> dict:
        with self.lock:
            if self.status(item_id)["state"] in ("searching", "syncing", "queued"):
                return self.status(item_id)
            if self.busy:
                self.waiting.append(item_id)
                self.set(item_id, "queued", "Waiting for another title's subtitles…")
                return self.status(item_id)
            self.busy = item_id
            self.set(item_id, "searching", "Looking for English subtitles…", progress=1)
        self.begin(lambda: self.drain(item_id))
        return self.status(item_id)

    def drain(self, item_id: str) -> None:
        """This search, then each one waiting, in the order they were asked for."""
        while item_id:
            self.run(item_id)
            with self.lock:
                item_id = self.waiting.popleft() if self.waiting else ""
                self.busy = item_id
                if item_id:
                    self.set(item_id, "searching", "Looking for English subtitles…", progress=1)

    def every(self) -> list[dict]:
        """Every title searched since mimir-tv started, with where its search is (a show's page shows each)."""
        return [{"id": i} | s for i, s in self.states.items()]

    def run(self, item_id: str) -> None:
        try:
            self.find(item_id)
        except Plain as e:
            self.set(item_id, "limit" if isinstance(e, QuotaError) else "none", str(e))
        except (SubtitleError, JellyfinError, OSError) as e:
            self.set(item_id, "none", f"Finding subtitles failed: {e}")

    def find(self, item_id: str) -> None:
        item = self.jf.details(item_id)
        noun = "episode" if item.get("Type") == "Episode" else "film"
        self.names[item_id] = name_of(item)
        if self.language(item) not in ("", "en"):
            return self.set(item_id, "none", ENGLISH_ONLY)
        found = self.search(item)
        if isinstance(found, str):
            return self.set(item_id, "none", found)
        target = Path(item.get("Path") or "")
        if not target.name:
            return self.set(item_id, "none", f"Jellyfin doesn't say where this {noun} is kept.")
        target = target.with_suffix(".en.srt")
        first = next(found, None)
        if first is None:
            return self.set(item_id, "none", NONE_FOUND.format(noun))
        source = self.source(item)
        if not source:
            return self.set(item_id, "none", f"mimir-tv can't reach this {noun}'s sound to line subtitles up with it.")
        best = ""
        with tempfile.TemporaryDirectory(prefix="mimir-subs-") as tmp:
            work = Path(tmp)
            getting = f"Getting the {noun}'s sound (a few minutes)…"
            self.set(item_id, "syncing", getting, progress=5)
            self.tools.sound(
                source,
                work / "sound.wav",
                lambda done: self.set(item_id, "syncing", getting, progress=5 + int(80 * done)),
            )
            speech = self.tools.speech(work / "sound.wav")
            # Best first: the first that fits is kept, and no more are downloaded.
            for n, srt in enumerate(chain([first], found), 1):
                self.set(
                    item_id, "syncing", f"Lining up subtitles ({n}) with the speech…", progress=min(95, 82 + 4 * n)
                )
                synced = self.tools.sync(work / "sound.wav", srt, work)
                if score(cue_times(synced), speech) >= FIT:
                    best = synced
                    break
        if not best:
            return self.set(item_id, "none", NONE_FIT.format(noun))
        try:
            target.write_text(best, encoding="utf-8")
        except OSError:
            return self.set(item_id, "none", f"mimir-tv can't save subtitles beside this {noun}.")
        self.jf.scan(item_id)
        self.set(item_id, "syncing", f"Adding them to the {noun}…", progress=97)
        if not self.appeared(item_id):
            return self.set(item_id, "none", "The subtitles are saved, but Jellyfin hasn't picked them up yet.")
        self.set(item_id, "done", "English subtitles added.", "English")

    def search(self, item: dict) -> Iterator[str] | str:
        """The title's candidate subtitles, best first, or why it can't be searched. By its IMDb id; else (no key,
        or Jellyfin never matched it: a show in two libraries whose folder name has an ending) by its TMDB id; else
        by name, kept to results of that name (2026-12-08: 403 of 1138 shows had no IMDb id). The fit check still
        decides."""
        kind, ids = item.get("Type"), item.get("ProviderIds") or {}
        chosen = self.choices()
        sources = chosen["cc_sources"]
        if not sources:
            return "Find CC is off: no subtitle source is chosen in Settings."
        account = self.opensubtitles() if "opensubtitles" in sources else None
        yify = self.yify.candidates if "yify" in sources else (lambda imdb: iter(()))
        if kind == "Movie":
            imdb = ids.get("Imdb") or ""
            if imdb:
                later = account.candidates({"imdb_id": imdb_number(imdb)}) if account else iter(())
                return chain(yify(imdb), later)  # OpenSubtitles only if YIFY has none that fit
            if not account:
                return "This film has no IMDb id in Jellyfin; finding it by name needs an OpenSubtitles API key."
            if ids.get("Tmdb"):
                return account.candidates({"tmdb_id": str(ids["Tmdb"])})
            name = plain_name(item.get("Name") or "")
            if not name:
                return "This film has no name or ids in Jellyfin, so its subtitles can't be found."
            year = {"year": str(item["ProductionYear"])} if item.get("ProductionYear") else {}
            return account.candidates({"query": name, "type": "movie"} | year, name)
        if kind != "Episode":
            return "Subtitles can be found for films and episodes only."
        if not account:
            return NO_KEY
        series = self.jf.details(item["SeriesId"]) if item.get("SeriesId") else {}
        shows = series.get("ProviderIds") or {}
        season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
        numbered = season is not None and episode is not None
        at = {"season_number": str(season), "episode_number": str(episode)} if numbered else {}
        if shows.get("Imdb") and numbered:
            return account.candidates({"parent_imdb_id": imdb_number(shows["Imdb"])} | at)
        if ids.get("Imdb"):
            return account.candidates({"imdb_id": imdb_number(ids["Imdb"])})
        if shows.get("Tmdb") and numbered:
            return account.candidates({"parent_tmdb_id": str(shows["Tmdb"])} | at)
        name = plain_name(series.get("Name") or item.get("SeriesName") or "")
        if name and numbered:
            return account.candidates({"query": name, "type": "episode"} | at, name)
        return "This episode has no ids, name or number in Jellyfin, so its subtitles can't be found."

    def appeared(self, item_id: str) -> bool:
        """Jellyfin reads the new file a moment after the refresh: wait for its track, so CC can show it."""
        until = time.monotonic() + self.wait
        while True:
            streams = ((self.jf.item(item_id).get("MediaSources") or [{}])[0]).get("MediaStreams") or []
            if any(s.get("Type") == "Subtitle" and s.get("IsExternal") and s.get("Language") == "eng" for s in streams):
                return True
            if time.monotonic() >= until:
                return False
            time.sleep(1)
