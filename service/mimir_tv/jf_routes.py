"""Your own videos (Jellyfin) in mimir-tv: browse and search. Jellyfin plays them first (its web app on the
phone, its TV app on the TV); playing here and Kodi on the TV are the other options.

The browser never talks to Jellyfin: videos, HLS playlists and images come through /jf/..., which adds the API
key on the Air. Files Safari plays as they are (MP4/MOV with H.264/HEVC) stream unchanged; anything else goes
through Jellyfin's HLS, which converts on the Air's hardware."""

import re
import time
import unicodedata
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Annotated, Literal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from mimir_tv.jellyfin import Jellyfin, JellyfinError
from mimir_tv.kodi import Kodi, KodiError
from mimir_tv.mylist import LIVE_LIST, ListDates
from mimir_tv.profiles import bearer, current, friend, who
from mimir_tv.streaming import APPS
from mimir_tv.subtitles import Finder
from mimir_tv.tv import TvError, Tvs, aimed, tv_address
from mimir_tv.tvlink import TvLink, account

FOLDERS = {"CollectionFolder", "Folder", "Series", "Season", "BoxSet", "UserView", "PhotoAlbum"}
PLAYABLE = {"Movie", "Episode", "Video", "MusicVideo"}
DIRECT_CONTAINERS = {"mp4", "m4v", "mov"}
DIRECT_VIDEO = {"h264", "hevc"}
DIRECT_AUDIO = {"aac", "mp3", "ac3", "eac3", "alac", "flac", None}
# As Jellyfin's own players: under 5% watched keeps no position, from 90% on it counts as played.
MIN_RESUME, MAX_RESUME = 0.05, 0.9
ID = r"^[0-9a-f]{32}$"
# What /jf/ passes to Jellyfin: one video's stream, playlists and HLS segments, or one item's image. Every part is a
# plain name (never "." or ".."): the path arrives decoded, and the client would resolve dots to any other API.
PART = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"
PASSABLE = re.compile(rf"Videos/[0-9a-f]{{32}}(/{PART})+|Items/[0-9a-f]{{32}}/Images/{PART}(/[0-9]+)?")
SUBTITLE_PIECE = re.compile(r"Videos/[0-9a-f]{32}/[0-9a-f]{32}/Subtitles/[0-9]+/stream\.vtt")
VTT_MAP = re.compile(r"X-TIMESTAMP-MAP=MPEGTS:[0-9]+,")
SIGNED = re.compile(r"[?&]mt=")
PASS_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "cache-control", "last-modified")
# A Chromecast plays what /cast/ serves for a few hours after the phone starts it (the receiver is a page from Google,
# so it needs CORS); it plays MP4 with H.264 and AAC/MP3 as it is, anything else through Jellyfin's HLS in .ts.
CAST_HOURS = 6
OPEN_WAIT = 35  # seconds the mimir tv app has to start listening after it is opened over ADB (a Fire TV stick: ~25)
ACK_WAIT = 5  # seconds a listening mimir tv app has to acknowledge a play before its link counts as dead
CAST_AUDIO = {"aac", "mp3"}
CAST_CORS = {
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET, HEAD, OPTIONS",
    "access-control-allow-headers": "range, content-type",
    "access-control-expose-headers": "content-length, content-range, accept-ranges",
}


class Play(BaseModel):
    id: str = Field(pattern=ID)
    tv: str = Field("", max_length=100)  # which TV (its name in Settings); the first one when empty


class Watched(BaseModel):
    id: str = Field(pattern=ID)
    on: bool


def which_tv(tvs: Tvs | None, name: str) -> str:
    """The address of the TV a request names ("" for the default TV); 404 when Settings has no such TV."""
    try:
        return tv_address(tvs, name)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


class Watching(BaseModel):
    """What Play here is playing: sent at the start, about every 10 s and on pause, and when it stops."""

    id: str = Field(pattern=ID)
    session: str = Field(pattern=r"^[0-9a-f]{32}$")
    event: Literal["start", "progress", "stopped"]
    position: float = Field(ge=0)  # seconds
    duration: float = Field(default=0, ge=0)  # seconds, for an item Jellyfin knows no length of
    paused: bool = False


def words(text: str) -> list[str]:
    """Lowercase words without accents or punctuation: "M.S. Dhoni: Café" -> ["m", "s", "dhoni", "cafe"]."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return re.findall(r"[^\W_]+", plain.lower())


SHORT = 3  # a search word this short only matches the start of a word, or initials ("nba" is not in "Nanbagal")
TYPO = 5  # a search word this long also matches a word one letter off ("telgu", "Telugu"), as Jellyfin forgives


def slip(a: str, b: str) -> bool:
    """a and b differ by one letter at most: one left out, added or changed."""
    if abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return a[i + 1 :] == b[i + 1 :] or a[i:] == b[i + 1 :] or a[i + 1 :] == b[i:]


def closeness(name: str, q: str) -> int:
    """Wholphin's order within a row (SearchRelevance): the exact name, then a name starting with the search, then
    one with a word starting with it, then one containing it, then the rest; lower is closer."""
    name, q = name.lower(), q.lower().strip()
    if name == q:
        return 0
    if name.startswith(q):
        return 100
    if f" {q}" in name:
        return 200
    return 300 if q in name else 400


KIND_ORDER = {"Movie": 0, "Video": 0, "Series": 1}  # search: movies (a home video is one), then shows


def named(q: str, i: dict) -> bool:
    """Every word of the search (of two letters or more) is in the item's name, its original name or its show's name,
    in any order; a short word (SHORT letters or fewer) only as the start of a word or as initials. Jellyfin's own
    search is loose: "M.S. Dhoni: The Untold Story" also finds M*A*S*H and McCloud."""
    found = words(" ".join(filter(None, (i.get("Name"), i.get("OriginalTitle"), i.get("SeriesName")))))
    hay = " ".join(found)
    initials, run = set(), ""  # runs of one-letter words: "M.S. Dhoni" has "ms"
    for w in [*found, ""]:
        if len(w) == 1:
            run += w
        elif run:
            initials.add(run)
            run = ""

    def has(w: str) -> bool:
        if len(w) > SHORT:
            return w in hay or w in hay.replace(" ", "") or (len(w) >= TYPO and any(slip(w, x) for x in found))
        return any(x.startswith(w) for x in found) or any(w in run for run in initials)

    return all(has(w) for w in words(q) if len(w) > 1)


# Picture sizes Jellyfin scales to (and caches): sharp on a 3x iPhone and on a TV, where a poster is drawn larger
# than a phone's. A channel's logo stays smaller.
POSTER = "maxHeight=720&quality=90"
WIDE = "maxWidth=1280&quality=90"
BACKDROP = "maxWidth=1920&quality=90"
FACE = "maxHeight=320&quality=90"


def wide(i: dict) -> str:
    """A landscape picture for Wholphin-style wide rows (Continue watching): a movie's or show's backdrop, an
    episode's, a video's or a channel's own picture (a still); "" when there is only a poster."""
    if i.get("BackdropImageTags"):
        return f"/jf/Items/{i['Id']}/Images/Backdrop?{WIDE}"
    if i.get("Type") in ("Episode", "Video", "TvChannel") and (i.get("ImageTags") or {}).get("Primary"):
        return f"/jf/Items/{i['Id']}/Images/Primary?{WIDE}"
    if i.get("ParentBackdropItemId") and i.get("ParentBackdropImageTags"):
        return f"/jf/Items/{i['ParentBackdropItemId']}/Images/Backdrop?{WIDE}"
    return ""


# A guide's filler for a slot it knows nothing about: not a programme to show.
FILLER = re.compile(r"^\s*(schedule not available|no information|to be announced|tba|no programme)\b", re.I)


def programme(p: dict) -> dict:
    """A guide programme as a card that plays its channel: the programme's name, the channel's name and logo, its
    times, and how far in it is when on now."""
    start, end = p.get("StartDate") or "", p.get("EndDate") or ""
    now = datetime.now(UTC)
    on_now = start[:19] <= now.isoformat()[:19] < end[:19]
    progress = 0
    if on_now:
        t0, t1 = (datetime.fromisoformat(x[:19]).replace(tzinfo=UTC) for x in (start, end))
        progress = round(100 * (now - t0) / (t1 - t0)) if t1 > t0 else 0
    return {
        "id": p["ChannelId"],
        "node": f"jf:{p['ChannelId']}",
        "kind": "video",
        "type": "TvChannel",
        "title": p.get("Name", ""),
        "channel": p.get("ChannelName") or "",
        "desc": p.get("Overview") or "",
        "start": start,
        "end": end,
        "on_now": on_now,
        "progress": progress,
        "thumb": f"/jf/Items/{p['ChannelId']}/Images/Primary?maxHeight=480&quality=85",
    }


def card(i: dict) -> dict:
    kind = "folder" if i.get("Type") in FOLDERS or i.get("IsFolder") else "video"
    sub = " · ".join(str(x) for x in (i.get("SeriesName"), i.get("ProductionYear")) if x)
    if i.get("Type") == "Episode" and i.get("IndexNumber"):
        sub = " · ".join(
            filter(None, [i.get("SeriesName"), f"S{i.get('ParentIndexNumber') or 0:02d}E{i['IndexNumber']:02d}"])
        )
    if i.get("RunTimeTicks") and kind == "video":
        sub = " · ".join(filter(None, [sub, f"{round(i['RunTimeTicks'] / 6e8)} min"]))
    if i.get("Type") == "TvChannel":  # a live channel (IPTV): no length, no year
        sub = "Live TV"
    pos = (i.get("UserData") or {}).get("PlaybackPositionTicks") or 0
    return {
        "title": i.get("Name", ""),
        "node": f"jf:{i['Id']}",
        "id": i["Id"],
        "kind": kind,
        "type": i.get("Type"),
        "sub": sub,
        "desc": i.get("Overview") or "",
        "thumb": f"/jf/Items/{i['Id']}/Images/Primary?{POSTER}"
        if i.get("ImageTags", {}).get("Primary")
        else f"/jf/Items/{i['SeriesId']}/Images/Primary?{POSTER}"  # an episode without its own
        if i.get("SeriesId") and i.get("SeriesPrimaryImageTag")
        else "",
        "progress": round(100 * pos / i["RunTimeTicks"]) if pos and i.get("RunTimeTicks") else 0,
        "minutes": round(i["RunTimeTicks"] / 6e8) if i.get("RunTimeTicks") else 0,
        "played": bool((i.get("UserData") or {}).get("Played")),
        "wide": wide(i),
        # A tall, sharp picture for Home's big card: the show's poster for an episode (its own is a wide still).
        "poster": f"/jf/Items/{i['SeriesId']}/Images/Primary?maxHeight=1200&quality=90"
        if i.get("SeriesId") and i.get("SeriesPrimaryImageTag")
        else f"/jf/Items/{i['Id']}/Images/Primary?maxHeight=1200&quality=90"
        if i.get("ImageTags", {}).get("Primary")
        else "",
        # An episode's show, for its sheet's "Go to show" (Next up, Continue watching, search)
        "show": f"jf:{i['SeriesId']}" if i.get("SeriesId") else "",
        "show_title": i.get("SeriesName") or "",
    }


def since(date: str | None) -> float:
    """A Jellyfin date (UTC, up to 7 decimals) in seconds; 0 when there is none."""
    try:
        return datetime.fromisoformat(date[:19]).replace(tzinfo=UTC).timestamp() if date else 0.0
    except ValueError:
        return 0.0


# CC: a subtitle track's language as a person reads it (Jellyfin gives ISO 639-2 codes); others as Jellyfin titles them.
LANGUAGES = {
    "eng": "English", "hin": "Hindi", "tel": "Telugu", "tam": "Tamil", "kan": "Kannada", "mal": "Malayalam",
    "mar": "Marathi", "ben": "Bengali", "guj": "Gujarati", "pan": "Punjabi", "urd": "Urdu", "spa": "Spanish",
    "fra": "French", "fre": "French", "deu": "German", "ger": "German", "ita": "Italian", "por": "Portuguese",
    "jpn": "Japanese", "kor": "Korean", "zho": "Chinese", "chi": "Chinese", "ara": "Arabic", "rus": "Russian",
}  # fmt: skip
CUE_MARKUP = re.compile(r"<[^>]*>|\{\\[^}]*\}")  # <i>, <font …> and SSA's {\an8}: the lines are drawn plain


def subtitle_tracks(item: dict) -> list[dict]:
    """The subtitles CC offers: the text ones Jellyfin reads at once, a subtitle file beside the video or one inside
    a file on this Mac; English first. Picture subtitles (DVD, Blu-ray) can't be drawn as text, and one inside a
    stream source's video would have Jellyfin fetch the whole film first (minutes: 2026-12-07)."""
    src = (item.get("MediaSources") or [{}])[0]
    local = src.get("Protocol") == "File"
    found = [
        s
        for s in src.get("MediaStreams") or []
        if s.get("Type") == "Subtitle" and s.get("IsTextSubtitleStream") and (s.get("IsExternal") or local)
    ]
    found.sort(key=lambda s: s.get("Language") != "eng")
    tracks, seen = [], set()
    for s in found:
        code = s.get("Language") or ""
        label = LANGUAGES.get(code) or (s.get("DisplayTitle") or "").split(" - ")[0] or code or "Unknown"
        label += " (Forced)" if s.get("IsForced") else " (SDH)" if s.get("IsHearingImpaired") else ""
        n, base = 2, label
        while label in seen:  # two tracks of one language: each its own name, as CC cycles by name
            label, n = f"{base} {n}", n + 1
        seen.add(label)
        tracks.append({"index": s["Index"], "label": label})
    return tracks


def cue_text(text: str) -> str:
    return "\n".join(line.strip() for line in CUE_MARKUP.sub("", text).replace("\\N", "\n").split("\n")).strip()


class PlayerResponse(StreamingResponse):
    """Jellyfin's answer passed on, its stream closed when the response ends, however it ends. Starlette leaves a
    stream the player walked away from to the garbage collector, whose close then ran inside another request holding
    the connection pool's lock, waited for that same lock, and every request to Jellyfin hung behind it (2026-12-11:
    the TV app spun on a title)."""

    def __init__(self, body: Iterator[bytes], **kw) -> None:
        super().__init__(body, **kw)
        self.stream = body

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self.stream.close)


STREAM_RECENT = 90  # seconds after its last request that a title still counts as playing (an HLS player asks often)


def passed_on(r) -> Iterator[bytes]:
    """Jellyfin's answer, chunk by chunk, closed however the player's request ends: read to its end, or walked away
    from (an HLS player cancels requests all the time). A close left to a background task ran only for a finished
    answer, so a walked-away stream kept its connection to Jellyfin."""
    try:
        yield from r.iter_bytes(1 << 16)
    finally:
        r.close()


# The iPhone's picture, made again: its rate when Jellyfin doesn't know the source's (a stream it read only in part),
# and the most a phone needs.
PHONE_RATE = 8_000_000
PHONE_MAX_RATE = 12_000_000


def play_source(item: dict, subtitle: int | None = None, hls: bool = False) -> str:
    """The player's link. hls (the iPhone): always Jellyfin's HLS (the iPhone's player refused some MP4s played
    directly that it played as HLS, 2026-12-08), the picture made again as H.264 on the Air's video chip.
    A copied picture can only be cut where the source has a whole frame; for a stream Jellyfin can't see those ahead,
    so its playlist said 518 pieces of 6 s where the copy made 718 of about 4.3 s, and the phone's clock ran up to
    20 minutes off the picture (2026-12-10). Made again, the picture gets a whole frame every 6 s.
    subtitle: a text subtitle track carried inside that stream as WebVTT (the iPhone's player shows a stream's own
    subtitles, in full screen and in its menu, never a file beside it)."""
    src = (item.get("MediaSources") or [{}])[0]
    streams = src.get("MediaStreams") or []
    video = next((s.get("Codec") for s in streams if s.get("Type") == "Video"), None)
    audio = next((s.get("Codec") for s in streams if s.get("Type") == "Audio"), None)
    containers = set((src.get("Container") or "").split(","))
    sid = src.get("Id", item["Id"])
    direct = bool(containers & DIRECT_CONTAINERS) and video in DIRECT_VIDEO and audio in DIRECT_AUDIO
    if subtitle is not None or hls:
        carried = f"&SubtitleMethod=Hls&SubtitleStreamIndex={subtitle}" if subtitle is not None else ""
        # The real rates, so the playlist says them: without them Jellyfin declared 256 kbit/s for a 3.7 Mbit/s
        # episode, and the iPhone's player, timing each part by that, gave up on the first part again and again
        # (2026-12-08).
        vb = next((s.get("BitRate") for s in streams if s.get("Type") == "Video"), None) or src.get("Bitrate")
        ab = next((s.get("BitRate") for s in streams if s.get("Type") == "Audio"), None)
        # Surround sound mixed to stereo: the iPhone's player read the playlists of a 5.1 AAC episode copied as it
        # was and never asked for a part (2026-12-09).
        channels = next((s.get("Channels") for s in streams if s.get("Type") == "Audio"), None) or 2
        sound = (
            f"&AudioCodec={audio}&AllowAudioStreamCopy=true" + (f"&AudioBitrate={int(ab)}" if ab else "")
            if channels <= 2 and audio in DIRECT_AUDIO and audio
            else "&AudioCodec=aac&TranscodingMaxAudioChannels=2&AudioBitrate=192000"
        )
        return (
            f"/jf/Videos/{item['Id']}/master.m3u8?MediaSourceId={sid}&VideoCodec=h264&AllowVideoStreamCopy=false"
            f"{sound}&SegmentContainer=mp4&MinSegments=1"
            f"&VideoBitrate={min(int(vb), PHONE_MAX_RATE) if vb else PHONE_RATE}{carried}"
        )
    if direct:
        return f"/jf/Videos/{item['Id']}/stream?static=true&MediaSourceId={sid}"
    return (
        f"/jf/Videos/{item['Id']}/master.m3u8?MediaSourceId={sid}&VideoCodec=h264&AudioCodec=aac"
        "&TranscodingMaxAudioChannels=2&SegmentContainer=mp4&MinSegments=1&BreakOnNonKeyFrames=True"
        "&VideoBitrate=8000000&AudioBitrate=192000"
    )


def unprobed(item: dict) -> bool:
    streams = ((item.get("MediaSources") or [{}])[0]).get("MediaStreams") or []
    return not any(s.get("Type") in ("Video", "Audio") for s in streams)


def cast_source(item: dict) -> tuple[str, str]:
    """What a Chromecast plays (the path under /jf/) and its type."""
    src = (item.get("MediaSources") or [{}])[0]
    streams = src.get("MediaStreams") or []
    video = next((s.get("Codec") for s in streams if s.get("Type") == "Video"), None)
    audio = next((s.get("Codec") for s in streams if s.get("Type") == "Audio"), None)
    sid = src.get("Id", item["Id"])
    if set((src.get("Container") or "").split(",")) & DIRECT_CONTAINERS and video == "h264" and audio in CAST_AUDIO:
        return f"Videos/{item['Id']}/stream?static=true&MediaSourceId={sid}", "video/mp4"
    return (
        f"Videos/{item['Id']}/master.m3u8?MediaSourceId={sid}&VideoCodec=h264&AudioCodec=aac"
        "&TranscodingMaxAudioChannels=2&SegmentContainer=ts&MinSegments=1&BreakOnNonKeyFrames=True"
        "&VideoBitrate=8000000&AudioBitrate=192000",
        "application/x-mpegURL",
    )


def on_apps(item: dict) -> list[dict]:
    """An On my apps title (onapps.py: its .strm is mimir-tv's /api/streaming/launch link, which opens the streaming
    app on the TV and plays a black clip anywhere else): the app it opens in, and the phone's link to it there
    (/api/streaming/go). [] for any other title."""
    src = ((item.get("MediaSources") or [{}])[0]).get("Path") or ""
    parts = urlsplit(src)
    if not (item.get("Path") or "").endswith(".strm") or not parts.path.endswith("/api/streaming/launch"):
        return []
    q = dict(parse_qsl(parts.query))
    app = next((a for a in APPS if a.key == q.get("app")), None)
    if not app:
        return []
    go = urlencode({"app": app.key, "tmdb": q.get("tmdb", ""), "title": q.get("title", "")})
    return [{"name": app.name, "url": f"/api/streaming/go?{go}"}]


def live_source(item_id: str, url: str) -> str:
    """Jellyfin's link for a live channel's stream, as a path under /jf/ (which adds the key): its own key taken out,
    the channel's id in the plain form /jf/ passes."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() not in ("apikey", "api_key")]
    return f"Videos/{item_id}/{parts.path.rsplit('/', 1)[-1]}?{urlencode(query)}"


def router(
    jf: Jellyfin,
    kodi: Kodi | None,
    tv_base: str,
    open_app=None,
    dates: ListDates | None = None,
    hidden: Callable[[], set[str]] = set,
    play_app=None,
    phone_app: Callable[[], str] = lambda: "swiftfin",
    tvs: Tvs | None = None,
    live_roots: Callable[[], list[str]] = list,
    fetch: Callable[[str], str] | None = None,
    runtime: Callable[[str], int] = lambda tmdb_id: 0,
    direct: Callable[[str], str | None] = lambda link: None,
    why: Callable[[str], str] = lambda link: "",
    tv_apps: TvLink | None = None,
    open_mimir: Callable[[str], bool] | None = None,
    friend_base: Callable[[], str] = lambda: "",
    finder: Finder | None = None,
    cast_hours: Callable[[], float] = lambda: CAST_HOURS,
) -> APIRouter:
    """hidden: the providers' own libraries, shown in each provider's section instead of Your library. tvs: the TVs
    in Settings, so a play can name one (open_app and play_app then take its address as tv=). live_roots: the
    folders of the providers' live channels (their .strm files), whose channels go on My list's own playlist.
    runtime: a movie's minutes by its TMDB id, for a page Jellyfin has none for (a .strm title it has not played).
    direct: a .strm file's resolver link → the provider's freshly signed link (None when it has none), so a friend's
    player streams a provider's title from the provider itself, not through the home upload. tv_apps: the
    mimir tv apps listening on TVs (tvlink.py), where Play on TV goes first; open_mimir(TV address): opens the app on
    a TV in Settings over ADB (False: not installed there). friend_base: the friends' address, where a friend's
    Chromecast on Tailscale fetches what they cast. finder: CC's "Find English
    subtitles" (subtitles.py), at the home door only. why: a .strm file's resolver link → why it doesn't play now,
    in words a person can act on ("" when it plays)."""
    api = APIRouter()

    def mine(item_id: str) -> None:
        """A body's item, for a signed-in friend: one outside their libraries is 404 (the door checks paths and
        queries; Jellyfin itself doesn't check ids)."""
        if not jf.visible(item_id):
            raise HTTPException(404)

    def guard(fn, *args):
        try:
            return fn(*args)
        except (JellyfinError, TvError) as e:
            raise HTTPException(502, str(e)) from e

    @api.get("/api/jf/browse")
    def browse(id: str = ""):
        if not id:
            # The owner browses a provider's libraries on its own pages; a friend can't open those, so they list here.
            skip = set() if friend() else hidden()
            views = [
                v
                for v in guard(jf.views)
                if v.get("Name") not in skip and v.get("CollectionType") not in ("playlists", "livetv")
            ]
            return {"title": "Your library", "items": [card(v) | {"kind": "folder"} for v in views]}
        parent = guard(jf.item, id)
        return {
            "title": parent.get("Name", ""),
            "desc": parent.get("Overview") or "",
            "items": [card(i) for i in guard(jf.children, id)],
        }

    @api.get("/api/jf/search")
    def search(q: str):
        """Movies and shows whose name has every word of the search (never a show's episodes)."""
        hits = [i for i in guard(jf.search, q) if i.get("Type") in KIND_ORDER and named(q, i)]
        hits.sort(
            key=lambda i: (KIND_ORDER[i["Type"]], closeness(i.get("Name") or "", q))
        )  # stable: Jellyfin's order next
        return [card(i) for i in hits]

    @api.get("/api/jf/programmes")
    def programmes(q: str = Query(max_length=200)):
        """What is on TV now or later today with every word of the search in its name (the guide: Jellyfin's Live
        TV), on now first, then by start. Each card is its channel's, which plays it."""
        if not any(len(w) > 1 for w in words(q)):
            return []
        out = [programme(p) for p in guard(jf.programmes, q) if p.get("ChannelId") and named(q, p)]
        return sorted(out, key=lambda x: (not x["on_now"], x["start"]))

    fetch = fetch or (lambda url: httpx.get(url, timeout=30, follow_redirects=True).text)
    chans: dict = {"lists": {}, "groups_at": 0.0, "groups": {}}  # Live TV's channels by profile; the tuners' groups

    def channel_list() -> list[dict]:
        """Jellyfin's channels, kept two minutes (5,000 and more: asked for once, not on every page), for each profile
        apart: each has its own favourites and watched channels."""
        at, found = chans["lists"].get(who(), (0.0, []))
        if time.time() - at > 120:
            found = guard(jf.all_channels)
            chans["lists"][who()] = (time.time(), found)
        return found

    def tuner_groups() -> dict[str, str]:
        """A channel's group (group-title) by its name, read from the playlists Live TV's tuners read (Jellyfin keeps
        no groups), in the playlists' order; kept an hour."""
        if time.time() - chans["groups_at"] > 3600:
            groups: dict[str, str] = {}
            t = current.set(None)  # the tuners' settings are the owner's to read, whoever asks
            try:
                for url in jf.tuner_urls():
                    for m in re.finditer(r'#EXTINF[^\n]*?group-title="([^"]*)"[^\n]*,([^\n]*)', fetch(url)):
                        groups.setdefault(m.group(2).strip(), m.group(1).strip())
            except (JellyfinError, httpx.HTTPError):
                pass  # no groups this time
            finally:
                current.reset(t)
            chans["groups"], chans["groups_at"] = groups, time.time()
        return chans["groups"]

    @api.get("/api/jf/channels")
    def channels(
        group: Annotated[list[str] | None, Query()] = None,
        fav: bool = False,
        offset: int = Query(0, ge=0),
        limit: int = Query(40, ge=1, le=200),
        hours: int = Query(3, ge=1, le=12),
        q: str = Query("", max_length=100),
        only: str = Query("", max_length=200),
        recent: bool = False,
    ):
        """Live TV as Jellyfin's apps list it (favourites first, then by number), in its tuner's groups, a page at a
        time; each channel with its guide for the next hours (the Channels and the Guide views). group: the picked
        groups (any of them); fav: the favourites only.

        q searches what those leave, as the main search does (every word, a short one as a word's start, a long one
        one letter off): a channel by its name or group ("star sports", "telugu news"), then one with a programme
        of that name on now or later today ("arsenal"), its match said. found: the hits' counts for the filter line,
        by group and "On TV" (those found by a programme); only: one of them. recent: the channels watched lately,
        the last first (Live TV's Continue watching)."""
        groups = tuner_groups()
        listed = channel_list()
        counts: dict[str, int] = {}
        for c in listed:
            g = groups.get(c.get("Name", "").strip())
            if g:
                counts[g] = counts.get(g, 0) + 1
        order = list(dict.fromkeys(groups.values()))
        picked = set(filter(None, group or []))

        def group_of(c: dict) -> str:
            return groups.get(c.get("Name", "").strip(), "")

        scope = [
            c
            for c in listed
            if (not picked or group_of(c) in picked) and (not fav or (c.get("UserData") or {}).get("IsFavorite"))
        ]
        if recent:
            by_id = {c["Id"]: c for c in scope}
            watched = [i["Id"] for i in guard(jf.resume, 100) if i.get("Type") == "TvChannel"]
            scope = [by_id[i] for i in watched if i in by_id]
        matches: dict[str, dict] = {}  # channel id -> the programme the search found on it
        found = None
        if any(len(w) > 1 for w in words(q)):
            by_name = [c for c in scope if named(q, {"Name": c.get("Name", ""), "OriginalTitle": group_of(c)})]
            by_name.sort(key=lambda c: closeness(c.get("Name", ""), q))  # stable: favourites, then by number
            in_scope = {c["Id"]: c for c in scope}
            named_ids = {c["Id"] for c in by_name}
            airing = []
            try:
                shows_found = [x for x in jf.programmes(q, hours=12) if x.get("ChannelId") and named(q, x)]
            except JellyfinError:
                shows_found = []
            for x in sorted((programme(x) for x in shows_found), key=lambda x: (not x["on_now"], x["start"])):
                cid = x["id"]
                if cid in in_scope and cid not in matches:
                    matches[cid] = x
                    if cid not in named_ids:
                        airing.append(in_scope[cid])
            hits = by_name + airing
            by_group: dict[str, int] = {}
            for c in hits:
                if group_of(c):
                    by_group[group_of(c)] = by_group.get(group_of(c), 0) + 1
            found = {
                "all": len(hits),
                "tv": sum(1 for c in hits if c["Id"] in matches),
                "groups": [{"name": g, "count": by_group[g]} for g in order if by_group.get(g)],
            }
            if only == "On TV":
                hits = [c for c in hits if c["Id"] in matches]
            elif only:
                hits = [c for c in hits if group_of(c) == only]
            wanted = hits
        else:
            wanted = scope
        page = wanted[offset : offset + limit]
        now = time.time()
        shows: dict[str, list[dict]] = {}
        if page:
            for p in guard(jf.guide, [c["Id"] for c in page], now, now + hours * 3600):
                if p.get("ChannelId") and not FILLER.match(p.get("Name") or ""):
                    shows.setdefault(p["ChannelId"], []).append(programme(p))
        keep = ("title", "start", "end", "on_now", "progress")
        return {
            "groups": [{"name": g, "count": counts[g]} for g in order if counts.get(g)],
            "total": len(wanted),
            "found": found,
            "channels": [
                {
                    "id": c["Id"],
                    "name": c.get("Name", ""),
                    "number": c.get("ChannelNumber") or "",
                    "thumb": card(c)["thumb"],
                    "fav": bool((c.get("UserData") or {}).get("IsFavorite")),
                    "group": group_of(c),
                    "programmes": [{k: p[k] for k in keep} for p in shows.get(c["Id"], [])],
                    "match": {k: matches[c["Id"]][k] for k in keep} if c["Id"] in matches else None,
                }
                for c in page
            ],
        }

    @api.get("/api/jf/live")
    def live_tv():
        """The Live TV tab: what the guide has on now, all and by kind (Jellyfin's Live TV sections, as Wholphin
        shows them); a kind with nothing on is left out."""
        kinds = (("On now", ""), ("Sports", "isSports"), ("News", "isNews"), ("Kids", "isKids"), ("Movies", "isMovie"))

        def row(kind: str) -> list[dict]:
            try:
                return [
                    programme(p)
                    for p in jf.airing(kind)
                    if p.get("ChannelId") and not FILLER.match(p.get("Name") or "")
                ]
            except JellyfinError:
                return []

        with ThreadPoolExecutor(max_workers=len(kinds)) as pool:  # each a Jellyfin call of a second or two
            found = list(pool.map(row, [k for _, k in kinds]))
        return {"rows": [{"name": name, "items": items} for (name, _), items in zip(kinds, found) if items]}

    @api.post("/api/jf/watched")
    def watched(body: Watched):
        """Watched, or not: Jellyfin's played mark (every Jellyfin app shows it)."""
        mine(body.id)
        guard(jf.set_played, body.id, body.on)
        return {"played": body.on}

    @api.get("/api/jf/people")
    def people(q: str = Query(max_length=200)):
        """Cast and crew whose name has every word of the search (as Wholphin's search finds them), with how many of
        their titles the library has; people with none are left out, most titles first."""
        if not any(len(w) > 1 for w in words(q)):
            return []
        found = [p for p in guard(jf.people, q) if named(q, p)][:8]
        out = [
            {"id": p["Id"], "name": p["Name"], "thumb": card(p)["thumb"], "count": guard(jf.count_with, p["Id"])}
            for p in found
        ]
        return sorted((p for p in out if p["count"]), key=lambda p: -p["count"])

    @api.get("/api/jf/person/{id}")
    def person(id: str = Path(pattern=ID)):
        """A person's page: their movies and shows in the library, newest first."""
        p = guard(jf.item, id)
        return {
            "id": id,
            "name": p.get("Name", ""),
            "thumb": card(p)["thumb"],
            "items": [card(i) for i in guard(jf.titles_with, id)],
        }

    @api.get("/api/jf/title")
    def title_page(id: str = Query(pattern=ID)):
        """A movie's page: its details, and the library's titles like it (empty when Jellyfin cannot say)."""
        i = guard(jf.details, id)
        try:
            more = [card(x) for x in jf.similar(id) if x.get("Type") in PLAYABLE | {"Series"}]
        except JellyfinError:
            more = []
        return details_of(i) | {"more": more, "apps": on_apps(i), "cc": bool(subtitle_tracks(i))}

    @api.get("/api/jf/show/{id}")
    def show_page(id: str = Path(pattern=ID)):
        """A show's page, as Wholphin's: its details, seasons, the next episode to watch (its main button), and every
        episode with its watch state."""
        i = guard(jf.details, id)
        try:
            nxt = jf.next_of(id)
        except JellyfinError:
            nxt = None
        raw = guard(jf.episodes, id)
        if not nxt and raw:
            # Next Up lists only shows already started: a new one (or one watched through) starts at its first
            # unwatched episode outside the specials, else its first.
            nxt = next(
                (
                    e
                    for e in raw
                    if (e.get("ParentIndexNumber") or 0) > 0 and not (e.get("UserData") or {}).get("Played")
                ),
                raw[0],
            )
        episodes = [
            card(e)
            | {
                "season": e.get("ParentIndexNumber") or 0,
                "n": e.get("IndexNumber") or 0,
                "added": e.get("DateCreated") or "",
                "cc": bool(subtitle_tracks(e)),  # CC can show it already; else Find CC beside it
            }
            for e in raw
        ]
        seasons = [
            {"id": x["Id"], "name": x.get("Name", ""), "n": x.get("IndexNumber") or 0} for x in guard(jf.seasons, id)
        ]
        return details_of(i) | {"seasons": seasons, "next": card(nxt) if nxt else None, "episodes": episodes}

    def details_of(i: dict) -> dict:
        """A title's details for its page: facts, genres, cast and crew (each opening their page), its backdrop."""
        id = i["Id"]
        people = i.get("People") or []
        return card(i) | {
            "year": i.get("ProductionYear") or "",
            "minutes": round(i["RunTimeTicks"] / 6e8)
            if i.get("RunTimeTicks")
            else runtime((i.get("ProviderIds") or {}).get("Tmdb") or "")
            if i.get("Type") == "Movie"
            else 0,
            "rating": i.get("OfficialRating") or "",
            "score": round(i["CommunityRating"], 1) if i.get("CommunityRating") else "",
            "genres": i.get("Genres") or [],
            "cast": [p["Name"] for p in people if p.get("Type") == "Actor"][:8],
            "directors": [p["Name"] for p in people if p.get("Type") == "Director"],
            # Each opens its own page (/api/jf/person/<id>): the cast first, then the directors.
            "people": [
                {
                    "id": p.get("Id") or "",
                    "name": p["Name"],
                    "role": p["Type"],
                    "as": p.get("Role") or "",
                    "thumb": f"/jf/Items/{p['Id']}/Images/Primary?{FACE}"
                    if p.get("Id") and p.get("PrimaryImageTag")
                    else "",
                }
                for p in [x for x in people if x.get("Type") == "Actor"][:8]
                + [x for x in people if x.get("Type") == "Director"]
            ],
            "backdrop": f"/jf/Items/{id}/Images/Backdrop?{BACKDROP}" if i.get("BackdropImageTags") else "",
        }

    @api.get("/api/jf/home")
    def home_rows():
        """Home's own rows from Jellyfin: Continue watching, Next up, New episodes (a row that fails is empty)."""

        def rows(fn, *args):
            try:
                return [card(i) for i in fn(*args)]
            except JellyfinError:
                return []

        def resume():  # a channel watched is Live TV's own row (recent=true on /api/jf/channels), not here
            return [i for i in jf.resume(40) if i.get("Type") != "TvChannel"][:20]

        def next_up():
            """Only the shows being watched (user, 2026-12-05): one in Continue watching or on My list. Jellyfin's
            Next up has every show with an episode ever played. Less those taken off Continue watching."""
            listed = {i["Id"] for i in jf.favourites() if i.get("Type") == "Series"}
            following = {i.get("SeriesId") for i in jf.resume(40)} | listed
            gone = dates.dismissed_shows() if dates else set()
            found = [i for i in jf.next_up() if i.get("SeriesId") in following - gone]
            # A show on My list not started yet: Jellyfin's Next up leaves it out; its first unwatched episode.
            for show in sorted(listed - gone - {i.get("SeriesId") for i in found}):
                try:
                    eps = jf.episodes(show)
                except JellyfinError:
                    continue  # that show only; the row keeps the rest
                left = [
                    e
                    for e in eps
                    if (e.get("ParentIndexNumber") or 0) > 0 and not (e.get("UserData") or {}).get("Played")
                ]
                found += left[:1]
            return found

        return {"resume": rows(resume), "next_up": rows(next_up), "new": new_by_show()}

    def new_by_show() -> list[dict]:
        """New episodes, one card a show (a show adding a season at once would fill the row): its first unwatched
        new episode, which plays them in order, with how many there are; the show with the newest first. A show
        whose new episodes are all watched is left out."""
        try:
            found = jf.recent_episodes(7)
        except JellyfinError:
            return []
        shows: dict[str, list[dict]] = {}  # newest first, as found
        for e in found:
            shows.setdefault(e.get("SeriesId") or e["Id"], []).append(e)
        out = []
        for eps in shows.values():
            left = [e for e in eps if not (e.get("UserData") or {}).get("Played")]
            if not left:
                continue
            first = min(left, key=lambda e: (e.get("ParentIndexNumber") or 0, e.get("IndexNumber") or 0))
            out.append(card(first) | ({"new": len(left)} if len(left) > 1 else {}))
        return out

    @api.get("/api/jf/now")
    def now_playing(tv: str = Query("", max_length=100)):
        """What the Jellyfin TV app is playing on a TV (the first one when none is named): {} when nothing, or the app
        is closed."""
        host = which_tv(tvs, tv) or (tvs.host() if tvs else "")
        session = guard(jf.tv_playing, host)
        item = (session or {}).get("NowPlayingItem")
        if not item:
            return {}
        state = session.get("PlayState") or {}
        ep = (
            f"S{item.get('ParentIndexNumber') or 0:02d}E{item.get('IndexNumber') or 0:02d}"
            if item.get("IndexNumber")
            else ""
        )
        return {
            "title": item.get("Name", ""),
            "show": item.get("SeriesName", ""),
            "episode": ep,
            "paused": bool(state.get("IsPaused")),
            "minute": round((state.get("PositionTicks") or 0) / 6e8),
            "of_minutes": round((item.get("RunTimeTicks") or 0) / 6e8),
            "jellyfin_id": item.get("Id", ""),
        }

    @api.get("/api/jf/new")
    def new_episodes(days: int = 7):
        """Episodes Jellyfin added in the last few days, newest first."""
        return [
            {
                "id": i["Id"],
                "show": i.get("SeriesName", ""),
                "episode": f"S{i.get('ParentIndexNumber') or 0:02d}E{i.get('IndexNumber') or 0:02d}",
                "title": i.get("Name", ""),
                "added": (i.get("DateCreated") or "")[:10],
            }
            for i in guard(jf.recent_episodes, max(1, min(days, 30)))
        ]

    def probed(item: dict) -> dict:
        """The item with its streams and length: a stream source's film or episode is probed on its first play."""
        if not unprobed(item):
            return item
        try:
            jf.probe(item["Id"])
            return jf.item(item["Id"])
        except JellyfinError:
            return item  # plays as before, through HLS (no seeking ahead)

    def carried(item: dict, subs: bool) -> int | None:
        """The subtitle track the iPhone's player carries in the stream (subs=1): the title's first CC choice."""
        tracks = subtitle_tracks(item) if subs else []
        return tracks[0]["index"] if tracks else None

    # GET and HEAD: Apple's player (the iPhone, the Mac) asks for a link's headers first with HEAD; a GET-only route
    # answered it 404 and the player showed a struck-out play icon (2026-12-08).
    @api.api_route("/api/jf/play/{id}", methods=["GET", "HEAD"])
    def play(id: str, request: Request, subs: bool = False):
        """Play here's video source: a link the page sets at once, inside the tap (iOS starts a video only from a
        tap, so the page cannot wait for an answer first); this sends it on to the file or to Jellyfin's HLS.
        subs=1 (the iPhone): always Jellyfin's HLS, with the title's subtitles inside when it has any."""
        item = guard(jf.item, id)
        if friend():
            return friend_play(item, request)
        if item.get("Type") == "TvChannel":
            return RedirectResponse("/jf/" + live_source(id, guard(jf.live_stream, id)), 302)
        if item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        if dates and item.get("SeriesId"):  # a show watched again is back on Next up
            dates.dismiss_show(item["SeriesId"], False)
        item = probed(item)
        return RedirectResponse(play_source(item, carried(item, subs), hls=subs), 302)

    def friend_play(item: dict, request: Request) -> RedirectResponse:
        """A friend's play (profiles.py; Jellyfin already refused what their account can't see): a provider's title
        straight from the provider, anything else through Jellyfin as them (their session token rides along, since
        a player sends no headers). A live channel only when the owner gave them Live TV (else Jellyfin refuses)."""
        if item.get("Type") == "TvChannel":
            return RedirectResponse(
                "/jf/" + live_source(item["Id"], guard(jf.live_stream, item["Id"])) + "&mt=" + bearer(request), 302
            )
        if item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        if dates and item.get("SeriesId"):
            dates.dismiss_show(item["SeriesId"], False)
        src = ((item.get("MediaSources") or [{}])[0]).get("Path") or ""
        link = direct(src) if (item.get("Path") or "").endswith(".strm") and src.startswith("https://") else None
        if link:
            return RedirectResponse(link, 302)
        return RedirectResponse(play_source(probed(item)) + "&mt=" + bearer(request), 302)

    @api.get("/api/jf/why/{id}")
    def why_not(id: str = Path(pattern=ID)):
        """Why a title didn't play, for the player to say: a provider's title asks its source again now; "" for
        anything else (the player's own message then)."""
        item = guard(jf.item, id)
        src = ((item.get("MediaSources") or [{}])[0]).get("Path") or ""
        if not (item.get("Path") or "").endswith(".strm") or not src.startswith(("http://", "https://")):
            return {"message": ""}
        return {"message": why(src)}

    @api.get("/api/jf/app")
    def app_ids():
        """What the iPhone's Jellyfin app needs to open an item: the app (Settings: phone_app), and Swiftfin's ids."""
        return guard(jf.app_ids) | {"app": phone_app()}

    @api.get("/api/jf/subtitles/finds")
    def finds():
        """Every title's search since mimir-tv started (a title and a show's page show each episode's): the owner's."""
        if not finder:
            raise HTTPException(404)
        return finder.every()

    @api.get("/api/jf/subtitles/{id}")
    def subtitles(id: str = Path(pattern=ID)):
        """The title's CC choices (subtitle_tracks)."""
        mine(id)
        return {"tracks": subtitle_tracks(guard(jf.item, id))}

    @api.post("/api/jf/subtitles/{id}/find")
    def find_subtitles(id: str = Path(pattern=ID)):
        """CC's "Find English subtitles": starts the search (subtitles.py) and answers where it is."""
        if not finder:
            raise HTTPException(404)
        return finder.start(id)

    @api.get("/api/jf/subtitles/{id}/find")
    def finding_subtitles(id: str = Path(pattern=ID)):
        """Where a search is: searching, syncing, done (label: the new track's CC name) or none (message: why)."""
        if not finder:
            raise HTTPException(404)
        return finder.status(id)

    @api.get("/api/jf/subtitles/{id}/{index}")
    def subtitle(id: str = Path(pattern=ID), index: int = Path(ge=0, le=999)):
        """One CC track as timed lines of plain text (seconds): the player draws the line for where it is, the same
        way on the phone, the TV and the Mac (Exact's video takes no caption track)."""
        mine(id)
        item = guard(jf.item, id)
        if not any(t["index"] == index for t in subtitle_tracks(item)):
            raise HTTPException(404, "No such subtitles")
        source = item["MediaSources"][0]["Id"]
        cues = [
            {"start": e["StartPositionTicks"] / 1e7, "end": e["EndPositionTicks"] / 1e7, "text": cue_text(e["Text"])}
            for e in guard(jf.subtitle_events, id, source, index)
        ]
        return {"cues": [c for c in cues if c["text"]]}

    @api.get("/api/jf/resume/{id}")
    def resume_at(id: str = Path(pattern=ID)):
        """Where Play here starts: where it was left, on any player (seconds)."""
        return {"start": (guard(jf.user_data, id).get("PlaybackPositionTicks") or 0) / 1e7}

    @api.delete("/api/jf/resume/{id}", status_code=204)
    def forget_resume(id: str = Path(pattern=ID)):
        """Off Continue watching, in every Jellyfin app: Jellyfin forgets where it was left (watched stays as it is).
        An episode takes its show off Next up as well, until the show plays again."""
        guard(jf.clear_position, id)
        series = guard(jf.item, id).get("SeriesId")
        if dates and series:
            dates.dismiss_show(series, True)

    @api.post("/api/jf/playing", status_code=204)
    def watching(w: Watching):
        """Play here's progress, into Jellyfin: Continue watching and played follow it everywhere, the TV too."""
        mine(w.id)
        ticks = int(w.position * 1e7)
        event = {"start": "", "progress": "Progress", "stopped": "Stopped"}[w.event]
        body = {"ItemId": w.id, "PlaySessionId": w.session, "PositionTicks": ticks, "IsPaused": w.paused}
        try:
            jf.report(event, body | {"CanSeek": True} if w.event == "start" else body)
        except JellyfinError:
            pass  # only the "now playing" line in Jellyfin's dashboard; the user's data below is what counts
        if w.event == "start":
            return
        length = guard(jf.item, w.id).get("RunTimeTicks") or int(w.duration * 1e7)
        done = ticks / length if length else 0
        if w.event == "stopped" and done >= MAX_RESUME:
            guard(jf.mark_played, w.id)
        elif done >= MIN_RESUME or (not length and ticks):
            guard(jf.save_position, w.id, ticks)

    @api.get("/api/jf/next/{id}")
    def next_episode(id: str):
        """The episode Play here goes on to at the end ({} after the last one)."""
        n = guard(jf.next_episode, guard(jf.item, id))
        return card(n) if n else {}

    # My list is the user's Jellyfin favourites: one list for every Jellyfin app (mylist.py).
    def live(i: dict) -> bool:
        """A provider's live channel (Jellyfin's own Live TV channels stay favourites: its guide reads them)."""
        path = i.get("Path") or ""
        return any(path.startswith(root.rstrip("/") + "/") for root in live_roots())

    def live_list() -> tuple[str, list[dict]]:
        pid = guard(jf.playlist, LIVE_LIST)
        return pid, guard(jf.playlist_items, pid) if pid else []

    twins: dict[str, tuple[float, dict | None]] = {}  # a provider live video -> (when looked, its Live TV channel)

    def twin(i: dict) -> dict | None:
        """The Live TV channel (Jellyfin's tuner, with the guide) of a provider's live video: the same name. Looked up
        again after a day, so a channel the tuner adds later is found."""
        seen = twins.get(i["Id"])
        if seen and time.time() - seen[0] < 86400:
            return seen[1]
        key = re.sub(r"[^a-z0-9]", "", (i.get("Name") or "").lower())
        try:
            found = next(
                (c for c in jf.channels_named(i["Name"]) if re.sub(r"[^a-z0-9]", "", c["Name"].lower()) == key), None
            )
        except JellyfinError:
            return None  # asked again next time
        twins[i["Id"]] = (time.time(), found)
        return found

    def tidy(pid: str, left: list[dict]) -> None:
        """The Live channels list, empty: gone (no empty row in Wholphin)."""
        if pid and not left:
            guard(jf.delete_item, pid)

    @api.get("/api/jf/list")
    def listed():
        """Newest on My list first (added: when, in seconds; live: a live channel). A provider's live channel is its
        Live TV channel, a favourite there (apps show favourite channels first in Live TV and its guide): one put
        on the Live channels list earlier, or made a favourite in an app as a video, moves there here; one with no
        Live TV channel stays on (or goes to) the list."""
        found = {i["Id"]: i for i in guard(jf.favourites)}
        pid, channels = live_list()
        for i in [x for x in found.values() if live(x)]:  # a video favourited in an app
            guard(jf.set_favourite, i["Id"], False)
            del found[i["Id"]]
            t = twin(i)
            if t:
                guard(jf.set_favourite, t["Id"], True)
                found[t["Id"]] = t
            elif i["Id"] not in {c["Id"] for c in channels}:
                guard(jf.add_to_playlist, LIVE_LIST, i["Id"])
                pid, channels = live_list()
        moved = [(c, t) for c in channels if (t := twin(c))]
        if moved:
            guard(jf.remove_from_playlist, pid, [c["PlaylistItemId"] for c, _ in moved])
            for _, t in moved:
                guard(jf.set_favourite, t["Id"], True)
                found[t["Id"]] = t
            channels = [c for c in channels if c["Id"] not in {m["Id"] for m, _ in moved}]
            tidy(pid, channels)
        everything = {i["Id"]: (i, i.get("Type") == "TvChannel") for i in found.values()} | {
            c["Id"]: (c, True) for c in channels
        }
        library = {i: since(x.get("DateCreated")) for i, (x, _) in everything.items()}
        added = dates.added(library) if dates else library
        cards = (card(x) | {"added": added[i], "live": on} for i, (x, on) in everything.items())
        return sorted(cards, key=lambda c: -c["added"])

    @api.post("/api/jf/list", status_code=201)
    def add_to_list(body: Play):
        chans["at"] = 0.0  # a channel's ♥: Live TV's order changes
        item = guard(jf.item, body.id)
        found = card(item)
        t = twin(item) if live(item) else None
        if t:  # its Live TV channel, a favourite
            if guard(jf.user_data, t["Id"]).get("IsFavorite"):
                return {"added": [], "already": [found["title"]]}
            guard(jf.set_favourite, t["Id"], True)
        elif live(item):
            if any(c["Id"] == body.id for c in live_list()[1]):
                return {"added": [], "already": [found["title"]]}
            guard(jf.add_to_playlist, LIVE_LIST, body.id)
        elif guard(jf.user_data, body.id).get("IsFavorite"):
            return {"added": [], "already": [found["title"]]}
        else:
            guard(jf.set_favourite, body.id, True)
        if dates:
            dates.favourite(body.id, True)
        return {"added": [found["title"]], "already": []}

    @api.delete("/api/jf/list", status_code=204)
    def remove_from_list(id: str = Query(pattern=ID)):
        chans["at"] = 0.0
        pid, channels = live_list()
        entries = [c["PlaylistItemId"] for c in channels if c["Id"] == id]
        if entries:
            guard(jf.remove_from_playlist, pid, entries)
            tidy(pid, [c for c in channels if c["Id"] != id])
        elif guard(jf.user_data, id).get("IsFavorite"):
            guard(jf.set_favourite, id, False)
        else:
            raise HTTPException(404, "not on My list")
        if dates:
            dates.favourite(id, False)

    @api.post("/api/jf/tv")
    def on_tv(p: Play):
        """Starts it in the Jellyfin TV app."""
        mine(p.id)
        item = guard(jf.item, p.id)
        if item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        play = {"kind": "play", "id": p.id}
        if tv_apps:  # the mimir tv app on that TV
            sent = time.monotonic()
            if name := tv_apps.send(account(), p.tv, play):
                if tv_apps.wait_ack(account(), p.id, sent, ACK_WAIT):
                    return {"playing": item.get("Name")}
                tv_apps.drop(account(), name)  # a link the TV left behind (asleep, or its app closed): open it again
        if friend():  # a friend: the Jellyfin app on their own TV, by its name; never a home TV, never over ADB
            guard(lambda: jf.play_on_tv(p.id, device=p.tv))
            return {"playing": item.get("Name")}
        host = which_tv(tvs, p.tv)
        target = host or (tvs.host() if tvs else "")  # "" names the first TV in Settings
        if tv_apps and open_mimir and target:
            # A TV in Settings whose mimir tv app isn't open: open it, wait for it to listen, then play there.
            name = p.tv or (tvs.names()[0] if tvs and tvs.names() else "")
            try:
                opened = open_mimir(target)
            except TvError:
                opened = False
            sent = time.monotonic()
            if (
                opened
                and tv_apps.wait("", name, OPEN_WAIT)
                and tv_apps.send("", name, play)
                and tv_apps.wait_ack("", p.id, sent, ACK_WAIT)
            ):
                return {"playing": item.get("Name")}
        guard(lambda: jf.play_on_tv(p.id, aimed(open_app, host), play_app=aimed(play_app, host), host=host))
        return {"playing": item.get("Name")}

    @api.post("/api/jf/phone")
    def on_phone(p: Play):
        """▶ Jellyfin on the iPhone: the page opens Swiftfin at the item, and this starts it playing there."""
        item = guard(jf.item, p.id)
        if item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        guard(jf.play_on_phone, p.id)
        return {"playing": item.get("Name")}

    @api.post("/api/jf/kodi")
    def on_kodi(p: Play):
        """Kodi on the TV, which fetches the file through the LAN resolver (the API key stays on the Air)."""
        if not kodi:
            raise HTTPException(501, "Kodi is not set up")
        item = guard(jf.item, p.id)
        if item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        try:
            kodi.rpc("Player.Open", {"item": {"file": f"{tv_base}/jf/{p.id}"}})
        except KodiError as e:
            raise HTTPException(502, str(e)) from e
        return {"playing": item.get("Name")}

    # What streams through here now, by title: a cast or a phone's play Jellyfin may not list as playing (a cast's
    # video goes through /cast/ with mimir-tv's key; 2026-12-10 a restart cut one nothing reported).
    streams: dict[str, dict] = {}

    def streamed(path: str, via: str) -> str:
        id_ = path.split("/")[1] if path.startswith("Videos/") and path.count("/") >= 2 else ""
        if id_:
            s = streams.setdefault(id_, {"via": via, "open": 0, "last": 0.0})
            s["via"], s["last"] = via, time.monotonic()
        return id_

    def counted(body: Iterator[bytes], id_: str) -> Iterator[bytes]:
        """A long answer (a cast's whole film) is playing while it is open, however long ago it began."""
        if not id_:
            yield from body
            return
        streams[id_]["open"] += 1
        try:
            yield from body
        finally:
            streams[id_]["open"] -= 1
            streams[id_]["last"] = time.monotonic()

    def relay(path: str, request: Request, extra: dict | None = None, via: str = "app") -> Response:
        if not PASSABLE.fullmatch(path):
            raise HTTPException(404)
        if request.method == "HEAD":
            return headers_of(path, request, extra)
        id_ = streamed(path, via)
        headers = {k: v for k, v in request.headers.items() if k.lower() in ("range", "if-range")}
        r = guard(jf.raw, "/" + path, dict(request.query_params), headers)
        out = {k: v for k, v in r.headers.items() if k.lower() in PASS_HEADERS} | (extra or {})
        return PlayerResponse(counted(passed_on(r), id_), status_code=r.status_code, headers=out)

    @api.get("/api/jf/playing-now")
    def playing_now():
        """Everything playing now, for an assistant and before a restart: Jellyfin's sessions on every device, and
        what streams through mimir-tv (casts, phones) whether or not Jellyfin lists it. idle: nothing at all."""
        sessions = [
            {
                "device": x.get("DeviceName", ""),
                "app": x.get("Client", ""),
                "title": x["NowPlayingItem"].get("Name", ""),
                "show": x["NowPlayingItem"].get("SeriesName", ""),
                "paused": bool((x.get("PlayState") or {}).get("IsPaused")),
                "minute": round(((x.get("PlayState") or {}).get("PositionTicks") or 0) / 6e8),
                "jellyfin_id": x["NowPlayingItem"].get("Id", ""),
            }
            for x in guard(jf.playing)
        ]
        now = time.monotonic()
        live = []
        for id_, st in list(streams.items()):
            ago = now - st["last"]
            if not st["open"] and ago > STREAM_RECENT:
                if ago > 3600:
                    del streams[id_]
                continue
            try:
                title = jf.item(id_).get("Name", "")
            except JellyfinError:
                title = ""
            live.append(
                {
                    "jellyfin_id": id_,
                    "title": title,
                    "via": st["via"],
                    "open": st["open"] > 0,
                    "seconds_ago": 0 if st["open"] else round(ago),
                }
            )
        return {"idle": not sessions and not live, "jellyfin": sessions, "streams": live}

    def headers_of(path: str, request: Request, extra: dict | None) -> Response:
        """A HEAD: what a GET would answer, without its body. Jellyfin is asked for the first byte and let go at once,
        so no video is sent and no connection is kept."""
        asked = request.headers.get("range")
        r = guard(jf.raw, "/" + path, dict(request.query_params), {"range": asked or "bytes=0-0"})
        try:
            out = {k: v for k, v in r.headers.items() if k.lower() in PASS_HEADERS} | (extra or {})
            whole = (r.headers.get("content-range") or "").rpartition("/")[2]
            if not asked and r.status_code == 206 and whole.isdigit():  # the whole file's answer, as a GET's
                out.pop("content-range", None)
                out["content-length"] = whole
                return Response(status_code=200, headers=out)
            return Response(status_code=r.status_code, headers=out)
        finally:
            r.close()

    @api.api_route("/jf/{path:path}", methods=["GET", "HEAD"])
    def passthrough(path: str, request: Request):
        """Video bytes, HLS playlists and segments, and images, with the API key added here. A friend's video only
        when their account may see it: Jellyfin streams any item to any signed-in user."""
        if friend() and path.startswith("Videos/"):
            try:
                jf.item(path.split("/")[1])
            except JellyfinError as e:
                raise HTTPException(404) from e
        if SUBTITLE_PIECE.fullmatch(path) and request.method == "GET":
            streamed(path, "app")
            return subtitle_piece(path, request)
        if friend() and path.endswith(".m3u8") and request.method == "GET" and PASSABLE.fullmatch(path):
            streamed(path, "app")
            return friend_playlist(path, request)
        return relay(path, request, CAST_CORS if friend() else None)  # a friend's Chromecast reads HLS cross-site

    def friend_playlist(path: str, request: Request) -> Response:
        """A friend's HLS playlist, each address in it carrying their session: a live channel's playlist names its
        pieces without the query it was asked with (a film's keeps it), so the player asked for them signed out."""
        r = guard(jf.raw, "/" + path, dict(request.query_params), {})
        try:
            text = r.read().decode("utf-8", errors="replace")
            out = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "cache-control")}
            status = r.status_code
        finally:
            r.close()
        mt = "mt=" + quote(bearer(request), safe="")

        def signed(uri: str) -> str:
            return uri if SIGNED.search(uri) else uri + ("&" if "?" in uri else "?") + mt

        lines = [x if not x.strip() or x.startswith("#") else signed(x) for x in text.split("\n")]
        text = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{signed(m.group(1))}"', "\n".join(lines))
        return Response(text, status_code=status, headers=out | CAST_CORS)

    def subtitle_piece(path: str, request: Request) -> Response:
        """One piece of HLS's subtitles, timed to the video's clock. Jellyfin says the lines' 0 is the video's 10 s
        (MPEGTS:900000), but the copied video it serves the iPhone starts at 0 (-copyts -start_at_zero): each line
        came 10 s after its words (2026-12-09). The lines' own times are the film's, so 0 is 0."""
        r = guard(jf.raw, "/" + path, dict(request.query_params), {})
        try:
            text = VTT_MAP.sub("X-TIMESTAMP-MAP=MPEGTS:0,", r.read().decode("utf-8", errors="replace"), count=1)
            out = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "cache-control")}
            return Response(text, status_code=r.status_code, headers=out | (CAST_CORS if friend() else {}))
        finally:
            r.close()

    @api.options("/jf/{path:path}")
    def passthrough_preflight(path: str):
        """A friend's Chromecast asks before reading a playlist or a segment (the receiver is a page from Google)."""
        if not PASSABLE.fullmatch(path):
            raise HTTPException(404)
        return Response(status_code=204, headers=CAST_CORS)

    cast_until: dict[str, float] = {}  # item id → when /cast/ closes for it

    @api.post("/api/jf/cast")
    def cast(p: Play, request: Request):
        """The phone casts: a link on the LAN name (the Chromecast is not on the tailnet), open for cast_hours. A
        friend's phone gets a link on the friends' address, for a Chromecast that runs Tailscale."""
        if friend():
            return tailnet_cast(p, request)
        item = guard(jf.item, p.id)
        live = item.get("Type") == "TvChannel"
        if not live and item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        now = time.monotonic()
        for k in [k for k, t in cast_until.items() if t < now]:
            del cast_until[k]
        cast_until[p.id] = now + cast_hours() * 3600
        path, kind = (
            (live_source(p.id, guard(jf.live_stream, p.id)), "application/x-mpegURL")
            if live
            else cast_source(probed(item))
        )
        sub = item.get("SeriesName") or ""
        return {
            "url": f"{tv_base}/cast/{path}",
            "type": kind,
            "title": item.get("Name", ""),
            "sub": sub,
            "art": f"{tv_base}/cast/Items/{p.id}/Images/Primary",
        }

    def tailnet_cast(p: Play, request: Request) -> dict:
        """A friend casts to a Chromecast at their home that runs Tailscale (a Google TV signed in to Tailscale with
        the friend's account, to which the Air is shared): it fetches from the friends' address like their phone,
        their session riding in the link (a Chromecast sends no headers). A provider's title goes straight to the
        provider; anything else through Jellyfin as them, at their bitrate cap."""
        mine(p.id)
        item = guard(jf.item, p.id)
        if item.get("Type") not in PLAYABLE:
            raise HTTPException(400, "not a video")
        base = friend_base().rstrip("/")
        if not base:
            raise HTTPException(501, "Casting isn't set up on this server")
        token = quote(bearer(request), safe="")
        src = ((item.get("MediaSources") or [{}])[0]).get("Path") or ""
        if (item.get("Path") or "").endswith(".strm") and src.startswith("https://"):
            url, kind = f"{base}/api/jf/play/{p.id}?mt={token}", "video/mp4"
        else:
            path, kind = cast_source(probed(item))
            url = f"{base}/jf/{path}&mt={token}"
        return {
            "url": url,
            "type": kind,
            "title": item.get("Name", ""),
            "sub": item.get("SeriesName") or "",
            "art": f"{base}/jf/Items/{p.id}/Images/Primary",
        }

    def casting(path: str) -> None:
        m = re.match(r"(?:Videos|Items)/([0-9a-f]{32})/", path)
        if not m or cast_until.get(m[1], 0) < time.monotonic():
            raise HTTPException(404)

    @api.options("/cast/{path:path}")
    def cast_preflight(path: str):
        casting(path)
        return Response(status_code=204, headers=CAST_CORS)

    @api.get("/cast/{path:path}")
    def cast_relay(path: str, request: Request):
        """/jf/ for a Chromecast: only what was cast, with CORS."""
        casting(path)
        return relay(path, request, CAST_CORS, via="cast")

    return api
