"""Finding English subtitles for a film or episode that has none: CC's "Find CC" (docs/roadmap.md, Subtitles).

1. Search: for a film, YIFY Subtitles by its IMDb id (no account), then OpenSubtitles; for an episode, OpenSubtitles
   by its series' IMDb id with the season and episode numbers (an API key, opensubtitles-key in the config folder).
   The ids and numbers are all that leave the network.
2. The best English files, up to CANDIDATES from each site, are downloaded one by one, only as they are needed.
3. Each is lined up with this film's own speech: ffsubsync (an offset and a frame-rate change) against the film's
   sound, which ffmpeg pulls once (mono, 16 kHz).
4. Each is scored (score): how much better its lines meet the speech where ffsubsync put them than a few seconds off.
   Subtitles that belong to this film fit sharply at one time and worse either side; another film's fit about as
   well anywhere. ffsubsync reports success for another film's subtitles too (2026-12-07), so this decides.
5. The first that fits is written beside the film as <name>.en.srt and Jellyfin re-reads the film, so CC and every
   Jellyfin app have it. None fits: nothing is written, and CC says so plainly.

One search runs at a time; each title's state is kept until mimir-tv restarts.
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
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path

import httpx
import webrtcvad

from mimir_tv.jellyfin import Jellyfin, JellyfinError

FFMPEG = "/Applications/Jellyfin.app/Contents/MacOS/ffmpeg"  # Jellyfin's own
YIFY = "https://yifysubtitles.ch"
OPENSUBTITLES = "https://api.opensubtitles.com/api/v1"
OPENSUBTITLES_AGENT = "mimir-tv v0.1"  # the API wants an app name; nothing of the house's is in it
CANDIDATES = 3
FIT = 0.06  # the least score a synced file must have. 2026-12-07, a 173-minute film whose speech is on 59% of the
# time: its own subtitles 0.15 synced from 2 s or 20 s off; another film's 0.01 or less (see test_subtitles)
NEAR = (-6, -3, 3, 6)  # seconds either side that a file that fits fits worse at
MAX_OFFSET = 600  # how far off ffsubsync looks (its default, 60 s, missed a 90 s shift: a stream with another intro)
FRAME = 0.03  # seconds in a speech frame (webrtcvad takes 10, 20 or 30 ms)
RATE = 16000
AUDIO_TIMEOUT = 3 * 3600  # a film's sound from a stream source comes at the source's pace
SYNC_TIMEOUT = 15 * 60
HEADERS = {"User-Agent": "Mozilla/5.0"}  # the site answers a browser; nothing of the house's is in it

ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL)
LANG = re.compile(r"sub-lang[^>]*>\s*([^<]+?)\s*<")
RATING = re.compile(r"rating-cell[^>]*>\s*(?:<[^>]*>\s*)*(-?\d+)")
PAGE = re.compile(r'href="(/subtitles/[a-z0-9-]+)"')
ZIP = re.compile(r'href="(/subtitle/[a-z0-9-]+\.zip)"')
TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")

NONE_FOUND = "No English subtitles could be found for this {}."
NONE_FIT = "No English subtitles could be found and synced for this {}."
NO_KEY = "Finding subtitles for episodes needs an OpenSubtitles API key on the home server."
QUOTA = "Today's subtitle downloads are used up. Find CC works again {}."


class SubtitleError(Exception):
    """A step failed: the site, the download, the film's sound or the sync."""


class QuotaError(SubtitleError):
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


def ranked(found: list[dict]) -> list[int]:
    """OpenSubtitles' search results → the English files worth trying: people's own (not machine or AI translated,
    not only the foreign parts), trusted uploaders first, then the most downloaded."""
    keep = []
    for f in found:
        a = f.get("attributes") or {}
        bad = a.get("machine_translated") or a.get("ai_translated") or a.get("foreign_parts_only")
        if a.get("language") == "en" and not bad and a.get("files"):
            keep.append((not a.get("from_trusted"), -(a.get("download_count") or 0), a["files"][0]["file_id"]))
    return [file_id for *_, file_id in sorted(keep)]


class OpenSubtitles:
    """opensubtitles.com's API, with the house's API key. Without a user login a key gets a few downloads a day."""

    def __init__(self, key: str, transport: httpx.BaseTransport | None = None):
        headers = {"Api-Key": key, "User-Agent": OPENSUBTITLES_AGENT, "Accept": "application/json"}
        self.http = httpx.Client(
            base_url=OPENSUBTITLES, headers=headers, timeout=30, transport=transport, follow_redirects=True
        )

    def candidates(self, query: dict[str, str]) -> Iterator[str]:
        """English subtitles for query (imdb_id, or parent_imdb_id with season_number and episode_number), best
        first, downloaded only as they are asked for: each download counts against the day's limit."""
        try:
            # The API answers a redirect unless the query's names are in order.
            r = self.http.get("/subtitles", params=sorted({**query, "languages": "en"}.items()))
            r.raise_for_status()
            for file_id in ranked(r.json().get("data") or [])[:CANDIDATES]:
                d = self.http.post("/download", json={"file_id": file_id})
                if d.status_code in (406, 429):
                    try:
                        answer = d.json()
                    except ValueError:
                        answer = {}
                    raise QuotaError(QUOTA.format(back_at(answer)))
                d.raise_for_status()
                f = self.http.get(d.json()["link"])
                f.raise_for_status()
                yield text_of(f.content)
        except httpx.HTTPError as e:
            raise SubtitleError(f"OpenSubtitles didn't answer ({type(e).__name__})") from e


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


class Tools:
    """The process edges: ffmpeg for the film's sound, webrtcvad for its speech, ffsubsync for the timing."""

    def __init__(self, ffmpeg: str):
        self.ffmpeg = ffmpeg

    def sound(self, source: str, wav: Path) -> None:
        cmd = [self.ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", source]
        cmd += ["-vn", "-ac", "1", "-ar", str(RATE), "-sample_fmt", "s16", str(wav)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=AUDIO_TIMEOUT)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            raise SubtitleError(f"the film's sound couldn't be read ({type(e).__name__})") from e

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


class Finder:
    """CC's search, one title at a time, in the background. source(item) is where its sound is read from: the file
    on this Mac, or a stream source's freshly signed link (None: nowhere). opensubtitles: None without a key (films
    then use YIFY alone, and episodes can't be searched)."""

    def __init__(
        self,
        jf: Jellyfin,
        yify: Yify,
        tools: Tools,
        source: Callable[[dict], str | None],
        start: Callable[[Callable[[], None]], None] = lambda run: threading.Thread(target=run, daemon=True).start(),
        wait: float = 20,
        opensubtitles: OpenSubtitles | None = None,
    ):
        self.jf, self.yify, self.tools, self.source, self.begin, self.wait = jf, yify, tools, source, start, wait
        self.opensubtitles = opensubtitles
        self.lock = threading.Lock()
        self.states: dict[str, dict] = {}
        self.busy = ""

    def status(self, item_id: str) -> dict:
        return {"id": item_id, "state": "idle", "message": "", "label": ""} | self.states.get(item_id, {})

    def set(self, item_id: str, state: str, message: str, label: str = "") -> None:
        self.states[item_id] = {"state": state, "message": message, "label": label}

    def start(self, item_id: str) -> dict:
        with self.lock:
            if self.status(item_id)["state"] in ("searching", "syncing"):
                return self.status(item_id)
            if self.busy:
                self.set(item_id, "none", "Another title's subtitles are being found. Try again in a few minutes.")
                return self.status(item_id)
            self.busy = item_id
            self.set(item_id, "searching", "Looking for English subtitles…")
        self.begin(lambda: self.run(item_id))
        return self.status(item_id)

    def run(self, item_id: str) -> None:
        try:
            self.find(item_id)
        except QuotaError as e:
            self.set(item_id, "limit", str(e))
        except (SubtitleError, JellyfinError, OSError) as e:
            self.set(item_id, "none", f"Finding subtitles failed: {e}")
        finally:
            self.busy = ""

    def find(self, item_id: str) -> None:
        item = self.jf.details(item_id)
        noun = "episode" if item.get("Type") == "Episode" else "film"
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
            self.set(item_id, "syncing", f"Getting the {noun}'s sound (a few minutes)…")
            self.tools.sound(source, work / "sound.wav")
            speech = self.tools.speech(work / "sound.wav")
            # Best first: the first that fits is kept, and no more are downloaded.
            for n, srt in enumerate(chain([first], found), 1):
                self.set(item_id, "syncing", f"Lining up subtitles ({n}) with the speech…")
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
        self.set(item_id, "syncing", f"Adding them to the {noun}…")
        if not self.appeared(item_id):
            return self.set(item_id, "none", "The subtitles are saved, but Jellyfin hasn't picked them up yet.")
        self.set(item_id, "done", "English subtitles added.", "English")

    def search(self, item: dict) -> Iterator[str] | str:
        """The title's candidate subtitles, best first, or why it can't be searched."""
        kind, ids = item.get("Type"), item.get("ProviderIds") or {}
        if kind == "Movie":
            imdb = ids.get("Imdb") or ""
            if not imdb:
                return "This film has no IMDb id in Jellyfin, so its subtitles can't be found."
            later = self.opensubtitles.candidates({"imdb_id": imdb_number(imdb)}) if self.opensubtitles else iter(())
            return chain(self.yify.candidates(imdb), later)  # OpenSubtitles is asked only if YIFY has none that fit
        if kind != "Episode":
            return "Subtitles can be found for films and episodes only."
        if not self.opensubtitles:
            return NO_KEY
        series = self.jf.details(item["SeriesId"]) if item.get("SeriesId") else {}
        show = (series.get("ProviderIds") or {}).get("Imdb") or ""
        season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
        if show and season is not None and episode is not None:
            query = {"parent_imdb_id": imdb_number(show), "season_number": str(season), "episode_number": str(episode)}
        elif ids.get("Imdb"):
            query = {"imdb_id": imdb_number(ids["Imdb"])}
        else:
            return "This episode has no IMDb ids in Jellyfin, so its subtitles can't be found."
        return self.opensubtitles.candidates(query)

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
