import io
import json
import random
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mimir_tv import subtitles as S
from mimir_tv.jellyfin import Jellyfin
from mimir_tv.jf_routes import router

FILM, SHOW_EP, PLAIN, SERIES = "a" * 32, "b" * 32, "c" * 32, "d" * 32
FRAME = S.FRAME


def row(lang, rating, page):
    return (
        f'<tr data-id="1"><td class="rating-cell"><span class="label">{rating}</span></td>'
        f'<td class="flag-cell"><span class="sub-lang">{lang}</span></td>'
        f'<td><a href="{page}"><span class="text-muted">subtitle</span> Release.1080p</a></td></tr>'
    )


LISTING = (
    "<table><thead><tr><th>rating</th><th>language</th></tr></thead><tbody>"
    + row("Arabic", 30, "/subtitles/a-film-arabic-yify-1")
    + row("English", 2, "/subtitles/a-film-english-yify-2")
    + row("English", 11, "/subtitles/a-film-english-yify-3")
    + "</tbody></table>"
)


def zipped(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "x")
        z.writestr(name, data)
    return buf.getvalue()


def ts(x: float) -> str:
    h, r = divmod(x, 3600)
    m, s = divmod(r, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", ",")


def srt(cues) -> str:
    return "".join(f"{n}\n{ts(a)} --> {ts(b)}\nLine {n}\n\n" for n, (a, b) in enumerate(cues, 1))


# A film's speech, as webrtcvad gives it: minute-long talking scenes (speech 60% of the time besides its lines, voices
# and noise) between minute-long music scenes (25%); its 120 lines (1-3 s each) are in the talking scenes. Another
# film's lines, synced by ffsubsync, land in talking scenes too (where the most speech is): they fit there, though not
# sharply (the real case, 2026-12-07: another film's subtitles fit 0.068 before the sync).
rng = random.Random(7)
SCENES = [(n * 120.0, n * 120.0 + 60) for n in range(10)]  # talking; music fills each next minute
LINES = []
for a, b in SCENES:
    t = a + 2
    while t < b - 4:
        d = rng.uniform(1, 3)
        LINES.append((t, t + d))
        t += d + rng.uniform(1, 3)
SPEECH = [
    rng.random() < (0.6 if any(a <= i * FRAME < b for a, b in SCENES) else 0.25) for i in range(int(1200 / FRAME))
]
for a, b in LINES:
    for i in range(int(a / FRAME), int(b / FRAME)):
        SPEECH[i] = True
OTHER = []
for a, b in SCENES:
    t = a + rng.uniform(0, 3)
    while t < b - 4:
        d = rng.uniform(1, 3)
        OTHER.append((t, t + d))
        t += d + rng.uniform(1, 3)


def test_the_listing_gives_english_subtitles_best_rated_first():
    assert S.english(LISTING) == ["/subtitles/a-film-english-yify-3", "/subtitles/a-film-english-yify-2"]
    # Newer films' pages name languages in lower case (2026-12-07: six favorites found nothing).
    assert S.english(row("english", 4, "/subtitles/b-film-english-yify-9")) == ["/subtitles/b-film-english-yify-9"]


def test_a_downloaded_zips_subtitles_are_read_in_either_encoding():
    assert S.srt_of(zipped("Film.srt", "1\n00:00:01,000 --> 00:00:02,000\nCafé\n".encode("utf-8-sig"))).endswith(
        "Café\n"
    )
    assert S.srt_of(zipped("Film.srt", "Café".encode("cp1252"))) == "Café"
    with pytest.raises(S.SubtitleError):
        S.srt_of(b"<html>not a zip</html>")


def test_subtitles_are_downloaded_as_asked_for_with_their_page_as_referer():
    asked = []

    def site(r: httpx.Request) -> httpx.Response:
        asked.append(r.url.path)
        if r.url.path == "/movie-imdb/tt0063350":
            return httpx.Response(200, text=LISTING)
        if r.url.path.startswith("/subtitles/"):
            name = r.url.path.split("/")[-1]
            return httpx.Response(200, text=f'<a class="btn" href="/subtitle/{name}.zip">Download</a>')
        if r.url.path.endswith(".zip"):
            page = r.url.path.removeprefix("/subtitle/").removesuffix(".zip")
            if r.headers.get("referer") != f"{S.YIFY}/subtitles/{page}":
                return httpx.Response(403)  # the site's own rule
            return httpx.Response(200, content=zipped("a.srt", page.encode()))
        return httpx.Response(404)

    found = S.Yify(httpx.MockTransport(site)).candidates("tt0063350")
    assert next(found) == "a-film-english-yify-3"
    assert asked == ["/movie-imdb/tt0063350", "/subtitles/a-film-english-yify-3", "/subtitle/a-film-english-yify-3.zip"]
    assert list(found) == ["a-film-english-yify-2"]
    assert list(S.Yify(httpx.MockTransport(lambda r: httpx.Response(404))).candidates("tt0000001")) == []


def test_a_films_own_lines_score_above_the_bar_and_another_films_below():
    assert S.fit(OTHER, SPEECH) > S.FIT  # in the talking scenes: as near as plain overlap tells
    assert S.score(LINES, SPEECH) > S.FIT
    assert S.score(OTHER, SPEECH) < S.FIT
    assert S.score([(a + 3, b + 3) for a, b in LINES], SPEECH) < S.FIT  # its own lines, unsynced
    assert S.cue_times(srt([(1.5, 2.25), (3661, 3662.5)])) == [(1.5, 2.25), (3661.0, 3662.5)]


def test_a_stream_titles_sound_is_its_providers_link_and_a_files_is_the_file():
    strm = {"Path": "/media/stream-movies/A Film.strm", "MediaSources": [{"Path": "https://lan.example/play?p=1"}]}
    assert S.sound_of(strm, lambda link: link.replace("lan.example", "cdn.example")) == "https://cdn.example/play?p=1"
    assert S.sound_of(strm, lambda link: None) is None
    local = {"Path": "/media/Movies/A Film.mp4", "MediaSources": [{"Protocol": "File"}]}
    assert S.sound_of(local, lambda link: None) == "/media/Movies/A Film.mp4"


def result(file_id, **attrs):
    return {"attributes": {"language": "en", "download_count": 10, "files": [{"file_id": file_id}]} | attrs}


EPISODE = {"parent_imdb_id": "47708", "season_number": "2", "episode_number": "5"}  # as the Finder asks


def test_opensubtitles_downloads_peoples_own_english_files_best_first_as_asked_for():
    asked = []

    def site(r: httpx.Request) -> httpx.Response:
        asked.append((r.method, r.url.host, r.url.path))
        assert r.headers["api-key"] == "k"
        if r.url.path == "/api/v1/subtitles":
            if list(r.url.params) != sorted(r.url.params):  # the API's own rule
                return httpx.Response(301, headers={"location": "/api/v1/subtitles?moved=1"})
            assert dict(r.url.params) == EPISODE | {"languages": "en"}
            found = [
                result(1, download_count=900, machine_translated=True),
                result(2, download_count=50),
                result(3, download_count=5, from_trusted=True),
                result(4, download_count=999, language="fr"),
                result(5, download_count=800, ai_translated=True),
            ]
            return httpx.Response(200, json={"data": found})
        if r.url.path == "/api/v1/download":
            file_id = json.loads(r.content)["file_id"]
            return httpx.Response(200, json={"link": f"https://dl.example/{file_id}.srt", "remaining": 4})
        if r.url.host == "dl.example":
            return httpx.Response(200, content=f"file {r.url.path}".encode("utf-8-sig"))
        return httpx.Response(404)

    found = S.OpenSubtitles("k", httpx.MockTransport(site)).candidates(EPISODE)
    assert next(found) == "file /3.srt"  # trusted first, then the most downloaded; machine, AI and French left out
    assert [a for a in asked if a[2] == "/api/v1/download"] == [("POST", "api.opensubtitles.com", "/api/v1/download")]
    assert list(found) == ["file /2.srt"]


def test_opensubtitles_used_up_for_the_day_says_when_it_comes_back(tmp_path):
    back = datetime.now(UTC) + timedelta(hours=3)

    def site(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/api/v1/subtitles":
            return httpx.Response(200, json={"data": [result(1)]})
        reset = back.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return httpx.Response(
            406, json={"message": "You have downloaded your allowed 5 subtitles", "reset_time_utc": reset}
        )

    episodes = S.OpenSubtitles("k", httpx.MockTransport(site))
    f, jf, tools, _ = finder(tmp_path, [], episodes)
    answer = f.start(SHOW_EP)
    local = (back.replace(microsecond=0) + timedelta(seconds=1)).astimezone()
    assert answer["state"] == "limit" and answer["message"].startswith(
        f"Today's subtitle downloads are used up. Find CC works again at {local.strftime('%I:%M %p').lstrip('0')}"
    )
    assert tools.sounds == [] and jf.refreshed == []
    assert S.back_at({}) == "tomorrow"


class Jf:
    """Jellyfin over HTTP: a stream film, an episode of a series, and a film with no IMDb id; a refresh finds a new
    .en.srt."""

    def __init__(self, folder: Path):
        self.folder, self.refreshed = folder, []

    def item(self, id_):
        kinds = {
            FILM: ("Movie", {"Imdb": "tt0063350"}),
            SHOW_EP: ("Episode", {}),
            PLAIN: ("Movie", {}),
            SERIES: ("Series", {"Imdb": "tt0047708"}),
        }
        kind, ids = kinds[id_]
        place = {"SeriesId": SERIES, "ParentIndexNumber": 2, "IndexNumber": 5} if kind == "Episode" else {}
        streams = [{"Type": "Audio", "Codec": "aac"}]
        if id_ in self.refreshed and (self.folder / "A Film.en.srt").exists():
            streams.append({"Type": "Subtitle", "IsExternal": True, "Language": "eng", "IsTextSubtitleStream": True})
        return place | {
            "Id": id_,
            "Type": kind,
            "ProviderIds": ids,
            "Path": str(self.folder / "A Film.strm"),
            "MediaSources": [{"Id": id_, "Path": "https://lan.example/play?p=1", "MediaStreams": streams}],
        }

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if r.url.path == "/Users":
            return httpx.Response(200, json=[{"Id": "u1", "Policy": {"IsAdministrator": True}}])
        if r.url.path == "/Items":
            return httpx.Response(200, json={"Items": [self.item(r.url.params["Ids"])]})
        if r.url.path.endswith("/Refresh"):
            self.refreshed.append(r.url.path.split("/")[2])
            return httpx.Response(204)
        return httpx.Response(404)


class Search:
    """YIFY or OpenSubtitles: what each is asked for, and how many files were taken (each download counts)."""

    def __init__(self, found: list[str]):
        self.found, self.asked, self.taken = found, [], 0

    def candidates(self, query):
        self.asked.append(query)
        for srt_text in self.found:
            self.taken += 1
            yield srt_text


class Tools:
    """The processes: the sound is SPEECH; ffsubsync gives back what it gets (these are already in time)."""

    def __init__(self):
        self.sounds = []

    def sound(self, source, wav):
        self.sounds.append(source)

    def speech(self, wav):
        return SPEECH

    def sync(self, wav, srt_text, work):
        return srt_text


def finder(tmp_path, found, episodes=None):
    jf = Jf(tmp_path)
    tools, search = Tools(), Search(found)
    f = S.Finder(
        Jellyfin("http://jf", "k", transport=httpx.MockTransport(jf)),
        search,
        tools,
        lambda film: S.sound_of(film, lambda link: "https://cdn.example/f.mp4"),
        start=lambda run: run(),
        wait=0,
        opensubtitles=episodes,
    )
    return f, jf, tools, search


def test_find_keeps_the_candidate_that_fits_beside_the_film_and_jellyfin_picks_it_up(tmp_path):
    f, jf, tools, search = finder(tmp_path, [srt(OTHER), srt(LINES)])
    assert f.start(FILM)["state"] == "done"
    assert f.status(FILM) == {"id": FILM, "state": "done", "message": "English subtitles added.", "label": "English"}
    assert (tmp_path / "A Film.en.srt").read_text() == srt(LINES)  # the second: the first is another film's
    assert search.asked == ["tt0063350"] and tools.sounds == ["https://cdn.example/f.mp4"] and jf.refreshed == [FILM]


def test_find_writes_nothing_when_no_candidate_fits_or_none_is_found(tmp_path):
    f, jf, _, _ = finder(tmp_path, [srt(OTHER), srt([(a + 3, b + 3) for a, b in LINES])])
    assert f.start(FILM) | {"id": ""} == {
        "id": "",
        "state": "none",
        "message": "No English subtitles could be found and synced for this film.",
        "label": "",
    }
    assert not (tmp_path / "A Film.en.srt").exists() and jf.refreshed == []
    f, _, tools, _ = finder(tmp_path, [])
    assert f.start(FILM)["message"] == "No English subtitles could be found for this film."
    assert tools.sounds == []  # no sound pulled for nothing


def test_find_stops_at_the_first_that_fits_so_no_more_are_downloaded(tmp_path):
    f, _, _, search = finder(tmp_path, [srt(LINES), srt(OTHER), srt(OTHER)])
    assert f.start(FILM)["state"] == "done" and search.taken == 1


def test_a_film_yify_lacks_is_looked_for_on_opensubtitles(tmp_path):
    episodes = Search([srt(LINES)])
    f, _, _, yify = finder(tmp_path, [], episodes)
    assert f.start(FILM)["state"] == "done"
    assert yify.asked == ["tt0063350"] and episodes.asked == [{"imdb_id": "63350"}]
    f, _, _, yify = finder(tmp_path, [srt(LINES)], episodes)
    assert f.start(FILM)["state"] == "done" and len(episodes.asked) == 1  # YIFY's fit: OpenSubtitles not asked


def test_an_episode_is_found_by_its_series_imdb_id_season_and_number(tmp_path):
    episodes = Search([srt(OTHER), srt(LINES)])
    f, jf, _, yify = finder(tmp_path, [srt(LINES)], episodes)
    assert f.start(SHOW_EP) | {"id": ""} == {
        "id": "",
        "state": "done",
        "message": "English subtitles added.",
        "label": "English",
    }
    assert episodes.asked == [EPISODE]
    assert yify.asked == [] and jf.refreshed == [SHOW_EP]


def test_find_says_why_a_title_cant_be_searched(tmp_path):
    f, _, _, search = finder(tmp_path, [srt(LINES)])
    assert f.start(SHOW_EP)["message"] == S.NO_KEY  # episodes need the OpenSubtitles key
    assert f.start(PLAIN)["message"].startswith("This film has no IMDb id")
    assert search.asked == []


def test_cc_find_routes_start_a_search_and_say_where_it_is(tmp_path):
    f, _, _, _ = finder(tmp_path, [srt(LINES)])
    app = FastAPI()
    jf = Jellyfin("http://jf", "k", transport=httpx.MockTransport(Jf(tmp_path)))
    app.include_router(router(jf, None, "https://lan.example", finder=f))
    c = TestClient(app)
    assert c.get(f"/api/jf/subtitles/{FILM}/find").json()["state"] == "idle"
    assert c.post(f"/api/jf/subtitles/{FILM}/find").json()["state"] == "done"
    assert c.get(f"/api/jf/subtitles/{FILM}/find").json()["label"] == "English"
