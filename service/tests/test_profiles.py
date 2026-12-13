import json
import sqlite3
import threading
import time

import httpx
import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from mimir_tv import jf_routes
from mimir_tv.app import create_app
from mimir_tv.jellyfin import Jellyfin
from mimir_tv.jf_routes import router
from mimir_tv.mylist import ListDates
from mimir_tv.profiles import Profile, Sessions, TailnetLinks, current
from mimir_tv.tailnet import Caller
from mimir_tv.tv import Tvs
from mimir_tv.tvlink import TvLink

ADMIN_KEY, FRIEND_TOKEN, KID_TOKEN = "secret-key", "friend-jf-token", "kid-jf-token"
OWNER, FRIEND, KID = "u1", "f1", "k1"  # KID: another profile of the house (not hidden, no password)
FILM, FAMILY, STREAM_FILM, SHOW, EP1 = "a" * 32, "b" * 32, "c" * 32, "d" * 32, "e" * 32
CHANNEL = "7" * 32  # a Live TV channel: in no library
LIVE_SOURCE = "6" * 32  # the channel's open stream: its MediaSourceId, which no item has
PROVIDER_LINK = "https://cdn.provider.example/film.mp4?sig=fresh"


def film(id_, name, **kw):
    return {
        "Id": id_,
        "Name": name,
        "Type": "Movie",
        "ImageTags": {"Primary": "x"},
        "MediaSources": [{"Id": id_, "Container": "mp4", "MediaStreams": [
            {"Type": "Video", "Codec": "h264"}, {"Type": "Audio", "Codec": "aac"}]}],
        **kw,
    }  # fmt: skip


ITEMS = {
    FILM: film(FILM, "A Film", Path="/media/Movies/A Film.mp4"),
    FAMILY: film(FAMILY, "Family Film"),
    STREAM_FILM: film(
        STREAM_FILM,
        "Stream Film",
        Path="/media/stream-movies/Stream Film.strm",
        MediaSources=[{"Id": STREAM_FILM, "Path": "https://lan.example/play?p=p1&path=https%3A%2F%2Fsrc.example%2Ff"}],
    ),
    EP1: film(EP1, "Pilot", Type="Episode", SeriesId=SHOW, SeriesName="A Show"),
    CHANNEL: {"Id": CHANNEL, "Name": "News 24", "Type": "TvChannel", "ImageTags": {"Primary": "x"}},
}
LIBRARY = {FILM: "movies", FAMILY: "family", STREAM_FILM: "stream", EP1: "stream"}  # each item's library
VIEWS = {
    FRIEND: ["movies", "stream"],
    OWNER: ["movies", "stream", "family"],
    KID: ["movies"],
}  # the libraries each account has
POLICY = {FRIEND: {"BlockedTags": ["mimir-hidden"], "AllowedTags": []}, OWNER: {"IsAdministrator": True}}
SEEN_BY = {u: {i for i, lib in LIBRARY.items() if lib in v} for u, v in VIEWS.items()}
RESUME = {OWNER: [FAMILY], FRIEND: [EP1], KID: [FILM]}
USERS = [  # Jellyfin's /Users: jf-friend.py's accounts block the mimir-hidden tag; any account may be hidden
    {"Id": FRIEND, "Name": "amy", "HasPassword": True, "Policy": {"IsHidden": True, "BlockedTags": ["mimir-hidden"]}},
    {"Id": "x1", "Name": "Old", "HasPassword": False, "Policy": {"IsDisabled": True}},
    {"Id": KID, "Name": "Kid", "HasPassword": False, "Policy": {}},
    {"Id": OWNER, "Name": "boss", "HasPassword": True, "Policy": {"IsAdministrator": True, "IsHidden": True}},
]
CALLS: list[tuple[str, str]] = []  # (whose token, path) for every call Jellyfin got
# The Jellyfin TV apps open now: the owner's at home and the friend's at their home.
TV_SESSIONS = [
    {
        "Id": "s-home",
        "UserId": OWNER,
        "DeviceName": "Living room TV",
        "Client": "Android TV",
        "RemoteEndPoint": "192.0.2.10",
    },
    {"Id": "s-amy", "UserId": FRIEND, "DeviceName": "Amy's TV", "Client": "Android TV"},
]
PLAY_COMMANDS: list[tuple[str, str, str]] = []  # (whose token, session, item) for every PlayNow
SIGNED_OUT: list[str] = []
NEW_PASSWORDS: dict[str, str] = {}  # passwords the admin set (a TV's or an invite's sign-in)


def whose(request: httpx.Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if f'Token="{ADMIN_KEY}"' in auth:
        return OWNER
    if f'Token="{FRIEND_TOKEN}"' in auth:
        return FRIEND
    if f'Token="{KID_TOKEN}"' in auth:
        return KID
    return None


def fake(request: httpx.Request) -> httpx.Response:
    p, q = request.url.path, request.url.params
    if p == "/Users/AuthenticateByName":
        body = json.loads(request.content)
        accounts = {"amy": ("pw", FRIEND, ADMIN_KEY), "boss": ("pw", OWNER, ADMIN_KEY), "kid": ("", KID, KID_TOKEN)}
        pw, uid, token = accounts.get(body["Username"].lower(), (None, None, None))
        pw = NEW_PASSWORDS.get(uid, pw)
        if pw is None or body["Pw"] != pw:
            return httpx.Response(401)
        token = FRIEND_TOKEN if uid == FRIEND else token
        user = next(u for u in USERS if u["Id"] == uid)
        return httpx.Response(200, json={"AccessToken": token, "User": user})
    if p == "/Sessions/Logout":
        SIGNED_OUT.append(whose(request))
        return httpx.Response(204)
    me = whose(request)
    if me is None:
        return httpx.Response(401)
    CALLS.append((me, p))
    if p == "/Users":
        return httpx.Response(200, json=USERS if me == OWNER else [])
    if p == "/Users/Password" and me == OWNER:
        NEW_PASSWORDS[q["userId"]] = json.loads(request.content)["NewPw"]
        return httpx.Response(204)
    if "userId" in q and q["userId"] != me and me != OWNER:
        return httpx.Response(403)  # a user's token can't read another user's data
    live = me == OWNER or bool(POLICY.get(me, {}).get("EnableLiveTvAccess"))
    if p == "/LiveTv/Channels" or p == f"/Items/{CHANNEL}/PlaybackInfo":
        if not live:
            return httpx.Response(403)  # like the real one: Live TV needs the account's Live TV switch
        if p == "/LiveTv/Channels":  # each account's own favourites
            return httpx.Response(200, json={"Items": [ITEMS[CHANNEL] | {"UserData": {"IsFavorite": me == OWNER}}]})
        url = f"/videos/{CHANNEL}/master.m3u8?MediaSourceId={LIVE_SOURCE}&LiveStreamId=ls1&api_key=whoever"
        return httpx.Response(200, json={"MediaSources": [{"TranscodingUrl": url}]})
    if p == "/System/Configuration/livetv":  # the tuners: the owner's settings
        if me != OWNER:
            return httpx.Response(403)
        return httpx.Response(200, json={"TunerHosts": [{"Type": "m3u", "Url": "http://tuner.example/list.m3u"}]})
    if p == "/LiveTv/Programs":
        return httpx.Response(200, json={"Items": []})
    if p == "/UserItems/Resume":
        return httpx.Response(200, json={"Items": [ITEMS[i] for i in RESUME[q["userId"]]]})
    if (
        p in ("/Shows/NextUp", "/Items")
        and q.get("Filters") != "IsFavorite"
        and "Ids" not in q
        and "SearchTerm" not in q
    ):
        return httpx.Response(200, json={"Items": []})
    if p == "/Items" and q.get("Filters") == "IsFavorite":
        return httpx.Response(200, json={"Items": []})
    if p == "/Items" and "Ids" in q:  # like the real Jellyfin: a lookup by id ignores the user's library limits
        found = ITEMS.get(q["Ids"]) or ({"Id": SHOW, "Name": "A Show", "Type": "Series"} if q["Ids"] == SHOW else None)
        return httpx.Response(200, json={"Items": [found] if found else []})
    if p.startswith("/Users/") and p.split("/")[2] in POLICY and len(p.split("/")) == 3:
        return httpx.Response(200, json={"Id": p.split("/")[2], "Policy": POLICY[p.split("/")[2]]})
    if p == "/UserViews":
        return httpx.Response(200, json={"Items": [{"Id": v, "Name": v.title(), "Type": "CollectionFolder"}
                                                   for v in VIEWS[q["userId"]]]})  # fmt: skip
    if p.startswith("/Items/") and p.endswith("/Ancestors"):
        if p.split("/")[2] not in ITEMS and p.split("/")[2] != SHOW:
            return httpx.Response(404)  # like the real one: no item has that id (an open live stream's own id)
        # Like the real one: the library is among the ancestors only when asked for a user who has it.
        lib = LIBRARY.get(p.split("/")[2])
        lib = lib if lib in VIEWS.get(q.get("userId"), []) else None
        return httpx.Response(200, json=[{"Id": lib, "Name": lib.title(), "Type": "CollectionFolder"},
                                         {"Id": "root", "Type": "UserRootFolder"}] if lib else [])  # fmt: skip
    if p == "/Users/Me":
        return httpx.Response(200, json={"Id": me, "Name": "amy" if me == FRIEND else "boss",
                                         "Policy": POLICY.get(me, {}) | {"IsAdministrator": me == OWNER}})  # fmt: skip
    if p == "/Items" and "SearchTerm" in q:
        seen = SEEN_BY[q["userId"]] if "userId" in q else set(ITEMS)
        words = q["SearchTerm"].lower().split()
        return httpx.Response(200, json={"Items": [ITEMS[i] for i in sorted(seen) if any(
            w in ITEMS[i]["Name"].lower() for w in words)]})  # fmt: skip
    if p == f"/Videos/{CHANNEL}/main.m3u8":  # like the real one: a live playlist's pieces drop the query asked with
        text = '#EXTM3U\n#EXT-X-MAP:URI="hls1/main/-1.mp4"\nhls1/main/0.mp4?runtimeTicks=0\nhls1/main/1.mp4\n'
        return httpx.Response(200, text=text, headers={"Content-Type": "application/vnd.apple.mpegurl"})
    if p.startswith("/Videos/") and p.split("/")[2] in ITEMS:  # like the real one: any signed-in token streams any item
        return httpx.Response(200, content=b"video", headers={"Content-Type": "video/mp4"})
    if p.endswith("/Images/Primary"):
        return httpx.Response(200, content=b"jpg", headers={"Content-Type": "image/jpeg"})
    if p == "/Sessions":  # like the real one for an account without shared-device control: only its own sessions
        who = q.get("ControllableByUserId")
        if me != OWNER and who != me:
            return httpx.Response(403)
        return httpx.Response(200, json=[x | {"SupportsRemoteControl": True, "PlayableMediaTypes": ["Video"]}
                                         for x in TV_SESSIONS if x["UserId"] == who])  # fmt: skip
    if p.startswith("/Sessions/") and p.endswith("/Playing") and q.get("playCommand") == "PlayNow":
        PLAY_COMMANDS.append((me, p.split("/")[2], q["itemIds"]))
        return httpx.Response(204)
    return httpx.Response(404)


@pytest.fixture
def app(tmp_path):
    POLICY[FRIEND] = {"BlockedTags": ["mimir-hidden"], "AllowedTags": []}
    CALLS.clear()
    SIGNED_OUT.clear()
    PLAY_COMMANDS.clear()
    jf = Jellyfin("http://jf", ADMIN_KEY, transport=httpx.MockTransport(fake))
    dates = ListDates(tmp_path / "m.db")
    TV_APPS[0] = TvLink()
    NEW_PASSWORDS.clear()
    OPENED.clear()
    OPEN_MIMIR[0] = lambda host: False
    routes = router(
        jf,
        None,
        "https://lan.example",
        dates=dates,
        direct=lambda link: PROVIDER_LINK,
        friend_base=lambda: FRIENDS_ADDRESS,
        tvs=Tvs(lambda: [{"name": "Living room TV", "host": "192.0.2.10", "kind": "android"}], tmp_path / "adbkey"),
        tv_apps=TV_APPS[0],
        open_mimir=lambda host: OPENED.append(host) or OPEN_MIMIR[0](host),
        hidden=lambda: {"Stream"},  # a provider's library: the owner browses it on the provider's own pages
        fetch=lambda url: '#EXTINF:-1 group-title="English · News",News 24\nhttp://tuner.example/1\n',
    )
    owner = APIRouter()  # stand-ins for the owner's routes from other modules: each answers 200 at home
    for method, path in [("GET", "/api/alerts"), ("POST", "/api/tv/send"), ("GET", "/api/settings/providers"),
                         ("POST", "/mcp"), ("GET", "/iptv/p1/playlist.m3u")]:  # fmt: skip
        owner.add_api_route(path, lambda: {"ok": True}, methods=[method])
    built = create_app(
        jf,
        tmp_path / "picks",
        routes,
        owner,
        connectors={"tv": True},
        sessions=Sessions(tmp_path / "m.db"),
        private=lambda: {"Family"},
        tv_apps=TV_APPS[0],
        of_house=lambda ip: ip == OWNER_TS,
        links=TailnetLinks(tmp_path / "m.db"),
        who={FRIEND_TS: Caller("ts-amy", "amy@example.org", False), OTHER_TS: Caller("ts-bob", "b@x.net", False)}.get,
    )
    return TestClient(built), dates


FRIEND_DOOR = {"X-Mimir-Door": "friend"}
OWNER_TS, FRIEND_TS, OTHER_TS = "100.64.0.1", "100.101.0.7", "100.102.0.9"  # the owner's phone, a friend's, another's
FRIENDS_ADDRESS = "https://tv.home.example.com:8920"
TV_APPS: list = [None]  # the mimir tv apps listening on TVs (tvlink.py)
OPENED: list[str] = []  # TVs mimir-tv opened the mimir tv app on over ADB
OPEN_MIMIR: list = [None]  # what opening it does in a test


def signed_in(c) -> dict:
    r = c.post("/api/login", json={"name": "amy", "password": "pw"}, headers=FRIEND_DOOR)
    assert r.status_code == 200, r.text
    return FRIEND_DOOR | {"Authorization": f"Bearer {r.json()['token']}"}


def test_the_friend_door_needs_a_sign_in_and_takes_no_admin_or_wrong_password(app):
    c, _ = app
    assert c.get("/api/jf/home", headers=FRIEND_DOOR).status_code == 401
    assert c.post("/api/login", json={"name": "amy", "password": "nope"}, headers=FRIEND_DOOR).status_code == 401
    r = c.post("/api/login", json={"name": "boss", "password": "pw"}, headers=FRIEND_DOOR)
    assert r.status_code == 403 and SIGNED_OUT == [OWNER]  # the owner's Jellyfin sign-in is ended again
    assert c.post("/api/login", json={"name": "amy", "password": "pw"}).status_code == 403  # not at the home door
    friend = signed_in(c)
    assert c.get("/api/me", headers=friend).json() == {"role": "friend", "name": "amy", "jellyfin": "", "live": False}
    assert c.get("/api/me").json() == {"role": "owner", "name": ""}


def test_a_friend_reaches_only_the_friend_routes(app):
    c, _ = app
    friend = signed_in(c)
    for method, path in [
        ("GET", "/api/alerts"),
        ("POST", "/api/tv/send"),
        ("GET", "/api/libraries"),
        ("GET", "/api/settings/providers"),
        ("POST", "/mcp"),
        ("GET", "/"),
        ("GET", "/iptv/p1/playlist.m3u"),
        ("GET", "/jf/Auth/Keys"),
    ]:
        assert c.request(method, path, headers=friend).status_code == 404, path
    assert c.get("/api/alerts").status_code == 200 and c.post("/api/tv/send").status_code == 200  # at home they answer
    assert c.get("/api/connectors", headers=friend).json() == {"tvs": ["Amy's TV"]}  # their own TV only
    assert c.get("/api/connectors").json() == {"tv": True}


def test_a_friend_sees_their_own_rows_as_their_own_jellyfin_user(app):
    c, _ = app
    friend = signed_in(c)
    rows = c.get("/api/jf/home", headers=friend).json()
    assert [x["id"] for x in rows["resume"]] == [EP1]
    assert {who for who, _ in CALLS} == {FRIEND}  # every Jellyfin call with the friend's own token
    CALLS.clear()
    assert [x["id"] for x in c.get("/api/jf/home").json()["resume"]] == [FAMILY]  # the owner, as before
    assert {who for who, _ in CALLS} == {OWNER}


def test_a_title_the_friends_account_cant_see_doesnt_play_for_them(app):
    c, _ = app
    friend = signed_in(c)
    assert c.get(f"/api/jf/play/{FAMILY}", headers=friend, follow_redirects=False).status_code == 404
    token = friend["Authorization"].split()[1]
    # Jellyfin streams any item to any signed-in user, so mimir-tv checks the friend may see it first.
    assert c.get(f"/jf/Videos/{FAMILY}/stream?static=true&mt={token}", headers=FRIEND_DOOR).status_code == 404
    assert c.get("/api/jf/search?q=film", headers=friend).json() and not any(
        x["id"] == FAMILY for x in c.get("/api/jf/search?q=film", headers=friend).json()
    )


def test_nothing_reaches_a_title_outside_the_friends_libraries_by_its_id(app):
    c, _ = app
    friend = signed_in(c)
    for method, path, body in [
        ("GET", f"/api/jf/title?id={FAMILY}", None),
        ("GET", f"/api/jf/resume/{FAMILY}", None),
        ("DELETE", f"/api/jf/resume/{FAMILY}", None),
        ("DELETE", f"/api/jf/list?id={FAMILY}", None),
        ("POST", "/api/jf/list", {"id": FAMILY}),
        ("POST", "/api/jf/watched", {"id": FAMILY, "on": True}),
        ("POST", "/api/jf/playing", {"id": FAMILY, "event": "start", "position": 0, "session": "0" * 32}),
    ]:
        CALLS.clear()
        r = c.request(method, path, headers=friend, json=body)
        assert r.status_code in (404, 502), (path, r.status_code)
        touched = [x for x in CALLS if FAMILY in x[1] and not x[1].endswith("/Ancestors")]
        assert touched == [], (path, touched)  # Jellyfin never asked to do anything with it


def test_a_friend_plays_a_stream_title_from_the_provider_and_a_film_through_jellyfin_as_them(app):
    c, _ = app
    token = signed_in(c)["Authorization"].split()[1]
    r = c.get(f"/api/jf/play/{STREAM_FILM}?mt={token}", headers=FRIEND_DOOR, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == PROVIDER_LINK  # not through the home upload
    r = c.get(f"/api/jf/play/{FILM}?mt={token}", headers=FRIEND_DOOR, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(f"/jf/Videos/{FILM}/stream")
    CALLS.clear()
    played = c.get(r.headers["location"], headers=FRIEND_DOOR)  # the player sends no headers but the door's
    assert played.status_code == 200 and played.content == b"video" and (FRIEND, f"/Videos/{FILM}/stream") in CALLS
    assert c.get(f"/api/jf/play/{STREAM_FILM}", headers=FRIEND_DOOR).status_code == 401  # no token, no play


def test_a_friends_remuxed_piece_passes_though_its_address_names_jellyfins_playlist_id(app):
    # Jellyfin names a remuxed stream's pieces /Videos/<item>/hls/<playlist id>/<playlist id><n>.mp4; the playlist id
    # is no item's, and a friend without Live TV was refused every piece (a Stream Live title plays this way).
    c, _ = app
    token = signed_in(c)["Authorization"].split()[1]
    playlist = "5" * 32
    piece = f"/Videos/{FILM}/hls/{playlist}/{playlist}0.mp4"
    assert c.get(f"/jf{piece}?mt={token}", headers=FRIEND_DOOR).status_code == 200
    assert gate(c, piece, FRIEND_TOKEN) == 200  # a Jellyfin app on the friends' port
    other = f"/Videos/{FAMILY}/hls/{playlist}/{playlist}0.mp4"  # not in their libraries
    assert c.get(f"/jf{other}?mt={token}", headers=FRIEND_DOOR).status_code == 404
    assert gate(c, other, FRIEND_TOKEN) == 403


def test_posters_need_no_sign_in_but_nothing_else_under_jf_does(app):
    c, _ = app
    assert c.get(f"/jf/Items/{FILM}/Images/Primary", headers=FRIEND_DOOR).status_code == 200
    assert c.get(f"/jf/Videos/{FILM}/stream", headers=FRIEND_DOOR).status_code == 401


def test_signing_out_ends_the_session_and_the_jellyfin_token(app):
    c, _ = app
    friend = signed_in(c)
    assert c.post("/api/logout", headers=friend).status_code == 204
    assert SIGNED_OUT == [FRIEND]
    assert c.get("/api/jf/home", headers=friend).status_code == 401


def test_removed_shows_are_each_profiles_own(app):
    _, dates = app
    dates.dismiss_show(SHOW, True)  # the owner takes a show off
    assert dates.dismissed_shows() == {SHOW}
    t = current.set(Profile(FRIEND, "amy", FRIEND_TOKEN, "d"))
    try:
        assert dates.dismissed_shows() == set()  # not off the friend's Next up
        dates.dismiss_show(SHOW, True)
        dates.dismiss_show(SHOW, False)  # the friend takes it off and watches it again
    finally:
        current.reset(t)
    assert dates.dismissed_shows() == {SHOW}


def test_old_rows_from_before_profiles_become_the_owners(tmp_path):
    db = sqlite3.connect(tmp_path / "m.db")
    db.execute("CREATE TABLE dismissed_shows (id TEXT PRIMARY KEY, at REAL NOT NULL)")
    db.execute("CREATE TABLE favourites (id TEXT PRIMARY KEY, added REAL NOT NULL)")
    db.execute("INSERT INTO dismissed_shows VALUES (?, 1)", (SHOW,))
    db.execute("INSERT INTO favourites VALUES (?, 5)", (FILM,))
    db.commit()
    db.close()
    dates = ListDates(tmp_path / "m.db")
    assert dates.dismissed_shows() == {SHOW}
    assert dates.added({FILM: 9.0}) == {FILM: 5.0}


def gate(c, uri, token=None, how="header"):
    """Caddy's question before Jellyfin answers a request on the friends' port: may this go through?"""
    headers = {"X-Forwarded-Uri": uri, "X-Forwarded-Method": "GET"}
    if token and how == "header":
        headers["Authorization"] = f'MediaBrowser Client="Jellyfin iOS", Device="x", DeviceId="y", Token="{token}"'
    elif token:
        headers["X-Forwarded-Uri"] = uri + ("&" if "?" in uri else "?") + f"api_key={token}"
    return c.get("/api/gate", headers=headers).status_code


def test_jellyfin_on_the_friends_port_refuses_their_token_anything_outside_their_libraries(app):
    c, _ = app
    assert gate(c, f"/Videos/{FAMILY}/stream?static=true", FRIEND_TOKEN) == 403
    assert gate(c, f"/Items?Ids={FAMILY}&userId={FRIEND}", FRIEND_TOKEN) == 403
    assert gate(c, f"/Videos/{FAMILY}/stream?static=true", FRIEND_TOKEN, how="query") == 403
    dashed = f"{FAMILY[:8]}-{FAMILY[8:12]}-{FAMILY[12:16]}-{FAMILY[16:20]}-{FAMILY[20:]}"
    assert gate(c, f"/Items/{dashed}/PlaybackInfo", FRIEND_TOKEN) == 403
    # What they have goes through, whatever random ids ride along (a play session, an image tag, their own id).
    play = f"/Videos/{FILM}/hls1/main/0.mp4?PlaySessionId={'9' * 32}&MediaSourceId={FILM}"
    assert gate(c, play, FRIEND_TOKEN) == 200
    assert gate(c, f"/Users/{FRIEND}/Items/{FILM}", FRIEND_TOKEN) == 200
    assert gate(c, "/Users/Me", FRIEND_TOKEN) == 200
    assert gate(c, f"/Videos/{FAMILY}/stream", ADMIN_KEY) == 200  # the owner


def test_jellyfin_on_the_friends_port_shows_no_poster_of_a_private_library_to_anyone(app):
    c, _ = app
    assert gate(c, f"/Items/{FAMILY}/Images/Primary?tag={'f' * 32}") == 403
    assert gate(c, f"/Items/{FILM}/Images/Primary?tag={'f' * 32}") == 200
    assert gate(c, "/System/Info/Public") == 200
    assert gate(c, f"/Videos/{FAMILY}/stream", "not-a-token") == 403


def test_the_gate_is_not_on_the_friend_door(app):
    c, _ = app
    friend = signed_in(c)
    assert c.get("/api/gate", headers=friend | {"X-Forwarded-Uri": "/System/Info/Public"}).status_code == 404


def test_a_friend_gets_cc_choices_only_for_titles_in_their_libraries(app):
    c, _ = app
    friend = signed_in(c)
    assert c.get(f"/api/jf/subtitles/{FILM}", headers=friend).json() == {"tracks": []}
    assert c.get(f"/api/jf/subtitles/{FAMILY}", headers=friend).status_code == 404
    assert c.get(f"/api/jf/subtitles/{FAMILY}/2", headers=friend).status_code == 404
    assert c.post(f"/api/jf/subtitles/{FILM}/find", headers=friend).status_code == 404  # finding is the owner's
    assert c.get("/api/jf/subtitles/finds", headers=friend).status_code == 404


def test_a_friend_casts_only_to_the_jellyfin_app_on_their_own_tv(app):
    c, _ = app
    friend = signed_in(c)
    assert c.get("/api/connectors", headers=friend).json() == {"tvs": ["Amy's TV"]}  # not the home TV
    r = c.post("/api/jf/tv", json={"id": FILM, "tv": "Amy's TV"}, headers=friend)
    assert r.status_code == 200, r.text
    assert PLAY_COMMANDS == [(FRIEND, "s-amy", FILM)]  # with the friend's own token
    # The home TV by name: not theirs, so not found among their TVs; nothing is sent to it.
    r = c.post("/api/jf/tv", json={"id": FILM, "tv": "Living room TV"}, headers=friend)
    assert r.status_code == 502 and "Open Jellyfin on the TV" in r.text
    # A Family video on their own TV: not theirs to see.
    assert c.post("/api/jf/tv", json={"id": FAMILY, "tv": "Amy's TV"}, headers=friend).status_code == 404
    assert PLAY_COMMANDS == [(FRIEND, "s-amy", FILM)]


HOME_PROFILES = [
    {"id": OWNER, "name": "boss", "owner": True, "password": True},
    {"id": KID, "name": "Kid", "owner": False, "password": False},
]


def test_home_lists_the_houses_profiles_owner_first_and_no_friends_accounts(app):
    c, _ = app
    assert c.get("/api/profiles").json() == HOME_PROFILES  # not amy (a friend's account), not a disabled one
    assert c.get("/api/profiles", headers=signed_in(c)).status_code == 404  # never at the friend door


def test_a_house_profile_signs_in_at_home_with_its_own_rows_and_every_home_feature(app):
    c, _ = app
    r = c.post("/api/login", json={"name": "kid", "password": ""})
    assert r.status_code == 200, r.text
    kid = {"Authorization": f"Bearer {r.json()['token']}"}
    assert c.get("/api/me", headers=kid).json() == {"role": "profile", "name": "Kid"}
    CALLS.clear()
    assert [x["id"] for x in c.get("/api/jf/home", headers=kid).json()["resume"]] == [FILM]
    assert {who for who, _ in CALLS} == {KID}  # Jellyfin answers as the kid's own account
    assert c.get("/api/connectors", headers=kid).json() == {"tv": True}  # the home's TVs, not a friend's list
    assert c.get("/api/alerts", headers=kid).status_code == 200
    assert c.post("/api/logout", headers=kid).status_code == 204  # back to the owner
    assert c.get("/api/me", headers=kid).json() == {"role": "owner", "name": ""}


def test_a_friends_account_never_gets_the_home_door_and_sessions_stay_at_their_own_door(app):
    c, _ = app
    r = c.post("/api/login", json={"name": "amy", "password": "pw"})
    assert r.status_code == 403 and "friends' address" in r.text and SIGNED_OUT == [FRIEND]
    kid = c.post("/api/login", json={"name": "kid", "password": ""}).json()["token"]
    assert c.get("/api/jf/home", headers=FRIEND_DOOR | {"Authorization": f"Bearer {kid}"}).status_code == 401
    friend = signed_in(c)
    CALLS.clear()
    c.get("/api/jf/home", headers={"Authorization": friend["Authorization"]})  # a friend's token at the home door
    assert {who for who, _ in CALLS} == {OWNER}  # counts for nothing there: no friend rules, no friend token


def test_the_owner_casts_on_the_lan_as_before(app):
    c, _ = app
    r = c.post("/api/jf/cast", json={"id": FILM})
    assert r.status_code == 200 and r.json()["url"].startswith("https://lan.example/cast/")


class TvApp:
    """A mimir tv app on a TV: keeps /api/tv/listen open in its own thread and records what comes down it."""

    def __init__(self, c, name, headers=None, acks=True):
        self.got: list[dict] = []
        self.linked = threading.Event()
        self.acks = acks  # False: a link the TV left behind, which takes a play and shows nothing
        self.thread = threading.Thread(target=self.run, args=(c, name, headers or {}), daemon=True)
        self.thread.start()
        assert self.linked.wait(5), "the TV app never linked"

    def run(self, c, name, headers):
        with c.stream("GET", "/api/tv/listen", params={"name": name}, headers=headers) as r:
            for line in r.iter_lines():
                if line == ": linked":
                    self.linked.set()
                elif line.startswith("data: "):
                    self.got.append(json.loads(line[6:]))
                    if self.acks:  # as the app does the moment a play comes
                        c.post("/api/tv/ack", json={"id": self.got[-1]["id"]}, headers=headers)
                    return

    def wait(self) -> list[dict]:
        self.thread.join(5)
        return self.got


def test_play_on_tv_plays_in_the_mimir_tv_app_listening_on_that_tv(app):
    c, _ = app
    tv = TvApp(c, "Living room TV")
    assert "Living room TV" in c.get("/api/connectors").json()["tvs"]
    r = c.post("/api/jf/tv", json={"id": FILM, "tv": "Living room TV"})
    assert r.status_code == 200, r.text
    assert tv.wait() == [{"kind": "play", "id": FILM}]
    assert PLAY_COMMANDS == [] and OPENED == []  # no Jellyfin client, no ADB


def test_a_tv_whose_app_isnt_open_gets_it_opened_then_the_play(app):
    c, _ = app
    started: list[TvApp] = []
    OPEN_MIMIR[0] = lambda host: started.append(TvApp(c, "Living room TV")) or True  # the app opens and links
    r = c.post("/api/jf/tv", json={"id": FILM})  # no name: the first TV in Settings
    assert r.status_code == 200, r.text
    assert OPENED == ["192.0.2.10"] and started[0].wait() == [{"kind": "play", "id": FILM}]
    assert PLAY_COMMANDS == []


def test_a_link_the_tv_left_behind_is_dropped_and_the_app_opened_again(app, monkeypatch):
    c, _ = app
    monkeypatch.setattr(jf_routes, "ACK_WAIT", 0.5)
    TvApp(c, "Living room TV", acks=False)  # asleep, or its app closed by an install: the link still takes plays
    started: list[TvApp] = []
    OPEN_MIMIR[0] = lambda host: started.append(TvApp(c, "Living room TV")) or True
    r = c.post("/api/jf/tv", json={"id": FILM, "tv": "Living room TV"})
    assert r.status_code == 200, r.text
    assert OPENED == ["192.0.2.10"] and started[0].wait() == [{"kind": "play", "id": FILM}]
    assert PLAY_COMMANDS == []


def test_without_the_mimir_tv_app_on_the_tv_the_jellyfin_app_still_plays(app):
    c, _ = app
    c.post("/api/jf/tv", json={"id": FILM, "tv": "Living room TV"})
    assert OPENED == ["192.0.2.10"]  # tried first; not installed there
    assert [cmd[2] for cmd in PLAY_COMMANDS] == [FILM]  # then the Jellyfin TV app, as before


def test_a_friends_tv_signs_in_with_a_code_typed_on_their_phone_and_only_they_reach_it(app):
    c, _ = app
    friend = signed_in(c)
    assert c.post("/api/tv/pair").status_code == 404  # only at the friend door
    pairing = c.post("/api/tv/pair", headers=FRIEND_DOOR).json()
    assert len(pairing["code"]) == 6
    check = {"secret": pairing["secret"]}
    assert c.post("/api/tv/pair/check", json=check, headers=FRIEND_DOOR).json() == {"token": ""}  # not yet typed
    assert c.post("/api/tv-code", json={"code": pairing["code"]}, headers=friend).status_code == 200
    r = c.post("/api/tv/pair/check", json=check, headers=FRIEND_DOOR).json()
    assert r["token"] and r["name"] == "amy"
    assert c.post("/api/tv/pair/check", json=check, headers=FRIEND_DOOR).json() == {"token": ""}  # once
    tv_session = FRIEND_DOOR | {"Authorization": f"Bearer {r['token']}"}
    assert c.get("/api/me", headers=tv_session).json() == {
        "role": "friend",
        "name": "amy",
        "jellyfin": "",
        "live": False,
    }
    tv = TvApp(c, "Amy's living room", tv_session)
    assert "Amy's living room" in c.get("/api/connectors", headers=friend).json()["tvs"]
    assert "Amy's living room" not in c.get("/api/connectors").json().get("tvs", [])  # never the owner's
    TvApp(c, "Living room TV")  # the owner's TV app
    r = c.post("/api/jf/tv", json={"id": FILM, "tv": "Living room TV"}, headers=friend)
    assert r.status_code == 502  # not theirs: not found among their TVs
    assert c.post("/api/jf/tv", json={"id": STREAM_FILM, "tv": "Amy's living room"}, headers=friend).status_code == 200
    assert tv.wait() == [{"kind": "play", "id": STREAM_FILM}]
    assert c.post("/api/jf/tv", json={"id": FAMILY, "tv": "Amy's living room"}, headers=friend).status_code == 404


def test_your_library_lists_each_accounts_own_libraries(app):
    c, _ = app
    # The owner browses a provider's library on the provider's pages; a friend can't open those, so theirs lists it.
    assert [x["title"] for x in c.get("/api/jf/browse").json()["items"]] == ["Movies", "Family"]
    friend = signed_in(c)
    assert [x["title"] for x in c.get("/api/jf/browse", headers=friend).json()["items"]] == ["Movies", "Stream"]


def test_a_friend_casts_to_a_chromecast_on_tailscale(app):
    c, _ = app
    friend = signed_in(c)
    token = friend["Authorization"].split()[1]
    r = c.post("/api/jf/cast", json={"id": STREAM_FILM}, headers=friend).json()
    assert r["url"] == f"{FRIENDS_ADDRESS}/api/jf/play/{STREAM_FILM}?mt={token}" and r["type"] == "video/mp4"
    r = c.post("/api/jf/cast", json={"id": FILM}, headers=friend).json()
    assert r["url"].startswith(f"{FRIENDS_ADDRESS}/jf/Videos/{FILM}/stream") and r["url"].endswith(f"&mt={token}")
    path = r["url"].removeprefix(FRIENDS_ADDRESS)
    played = c.get(path, headers=FRIEND_DOOR)  # the Chromecast: no headers but the door's
    assert played.status_code == 200 and played.headers["access-control-allow-origin"] == "*"
    assert c.options(path, headers=FRIEND_DOOR).status_code == 204
    assert c.post("/api/jf/cast", json={"id": FAMILY}, headers=friend).status_code == 404
    assert c.post("/api/jf/cast", json={"id": STREAM_FILM}, headers=FRIEND_DOOR).status_code == 401  # not signed in
    assert "lan." not in r["url"]


def test_an_on_my_apps_title_names_the_app_it_opens_in(app):
    c, _ = app
    launch = "https://lan.example/api/streaming/launch?app=prime&tmdb=tv%2F123&title=Sintel"
    ITEMS["f" * 32] = film("f" * 32, "On Apps Show", Path="/media/apps/On Apps Show/On Apps Show.strm",
                           MediaSources=[{"Id": "f" * 32, "Path": launch}])  # fmt: skip
    try:
        r = c.get(f"/api/jf/title?id={'f' * 32}").json()
        assert r["apps"] == [{"name": "Prime Video", "url": "/api/streaming/go?app=prime&tmdb=tv%2F123&title=Sintel"}]
        assert c.get(f"/api/jf/title?id={FILM}").json()["apps"] == []  # a film of the library opens in no app
        assert c.get(f"/api/jf/title?id={STREAM_FILM}").json()["apps"] == []  # a provider's .strm neither
    finally:
        del ITEMS["f" * 32]


def test_a_friend_stays_signed_in_unused_for_as_many_days_as_the_house_chose(tmp_path, monkeypatch):
    from mimir_tv import profiles

    sessions = profiles.Sessions(tmp_path / "m.db", days=lambda: 3)
    token = sessions.start(profiles.Profile("u1", "Ana", "jf-token", "phone"))
    now = time.time()
    monkeypatch.setattr(profiles.time, "time", lambda: now + 2 * 86400)
    assert sessions.find(token).id == "u1"  # used now: the 3 days start again
    monkeypatch.setattr(profiles.time, "time", lambda: now + 6 * 86400)
    assert sessions.find(token) is None


def test_over_tailscale_the_home_door_lets_in_only_the_houses_own_accounts(app):
    c, _ = app
    caddy = TestClient(c.app, client=("127.0.0.1", 50000))  # Caddy passes the caller's address in X-Forwarded-For
    owner, stranger = {"X-Forwarded-For": OWNER_TS}, {"X-Forwarded-For": FRIEND_TS}
    for method, path in [("GET", "/api/settings/providers"), ("POST", "/mcp"), ("POST", "/api/tv/send")]:
        assert caddy.request(method, path, headers=owner).status_code == 200, path
        r = caddy.request(method, path, headers=stranger)
        assert r.status_code == 403 and "friends' address" in r.json()["detail"], path
    assert caddy.get("/api/settings/providers", headers={"X-Forwarded-For": "192.168.1.30"}).status_code == 200  # home
    assert (
        TestClient(c.app, client=(FRIEND_TS, 5000)).get("/api/settings/providers").status_code == 403
    )  # not via Caddy
    friend = signed_in(c)  # the same person at their own door: its rules, not this gate
    assert caddy.get("/api/me", headers=friend | stranger).json()["role"] == "friend"
    # Caddy's Jellyfin check on the friends' port arrives with the friend's tailnet address: it answers them too
    # (it only says whether a request may reach an item), else a friend's Jellyfin app can't even find the server.
    jellyfin = stranger | {"X-Forwarded-Uri": "/System/Info/Public", "X-Forwarded-Method": "GET"}
    assert caddy.get("/api/gate", headers=jellyfin).status_code == 200
    assert (
        caddy.get("/api/gate", headers=jellyfin | {"X-Forwarded-Uri": f"/Items/{FAMILY}/Images/Primary"}).status_code
        == 403
    )


def test_a_friend_signed_in_from_tailscale_is_theirs_only_from_that_account(app):
    c, _ = app
    caddy = TestClient(c.app, client=("127.0.0.1", 50000))
    login = {"name": "amy", "password": "pw"}
    r = caddy.post("/api/login", json=login, headers=FRIEND_DOOR | {"X-Forwarded-For": FRIEND_TS})
    assert r.status_code == 200  # the first sign-in from Tailscale links her account
    session = FRIEND_DOOR | {"Authorization": f"Bearer {r.json()['token']}"}
    assert caddy.get("/api/me", headers=session | {"X-Forwarded-For": FRIEND_TS}).json()["role"] == "friend"
    copied = caddy.get("/api/me", headers=session | {"X-Forwarded-For": OTHER_TS})  # her token on another account
    assert copied.status_code == 401 and "own Tailscale account" in copied.json()["detail"]
    r = caddy.post("/api/login", json=login, headers=FRIEND_DOOR | {"X-Forwarded-For": OTHER_TS})
    assert r.status_code == 403 and "own Tailscale account" in r.json()["detail"]
    assert caddy.get("/api/me", headers=session | {"X-Forwarded-For": "192.168.1.30"}).status_code == 200  # at home


@pytest.mark.parametrize("given", [False, True])
def test_a_friend_has_live_tv_only_when_the_owner_gave_it(app, given):
    c, _ = app
    POLICY[FRIEND]["EnableLiveTvAccess"] = given
    h = signed_in(c)
    assert c.get("/api/me", headers=h).json()["live"] is given
    channels = c.get("/api/jf/channels", headers=h)
    play = c.get(f"/api/jf/play/{CHANNEL}", headers=h, follow_redirects=False)
    stream = c.get(f"/jf/Videos/{CHANNEL}/master.m3u8?MediaSourceId={LIVE_SOURCE}&LiveStreamId=ls1", headers=h)
    if given:
        assert [x["name"] for x in channels.json()["channels"]] == ["News 24"]
        assert play.status_code == 302
        token = h["Authorization"][7:]
        live = f"/jf/Videos/{CHANNEL}/master.m3u8?MediaSourceId={LIVE_SOURCE}&LiveStreamId=ls1&mt={token}"
        assert play.headers["location"] == live
        assert stream.status_code == 200
    else:
        assert channels.status_code != 200
        assert play.status_code != 302
        assert stream.status_code == 404


def test_live_tvs_favourites_are_each_profiles_own_and_its_groups_read_as_the_owner(app):
    c, _ = app
    POLICY[FRIEND]["EnableLiveTvAccess"] = True
    friend = c.get("/api/jf/channels", headers=signed_in(c)).json()  # the friend asks first
    owner = c.get("/api/jf/channels").json()
    assert [(x["fav"], x["group"]) for x in friend["channels"]] == [(False, "English · News")]
    assert [(x["fav"], x["group"]) for x in owner["channels"]] == [(True, "English · News")]


@pytest.mark.parametrize("given", [False, True])
def test_jellyfin_on_the_friends_port_lets_a_friend_play_live_tv_only_when_given_it(app, given):
    c, _ = app
    POLICY[FRIEND]["EnableLiveTvAccess"] = given
    assert gate(c, f"/Items/{CHANNEL}/PlaybackInfo", FRIEND_TOKEN) == (200 if given else 403)
    stream = f"/Videos/{CHANNEL}/master.m3u8?MediaSourceId={LIVE_SOURCE}&LiveStreamId=ls1"
    assert gate(c, stream, FRIEND_TOKEN) == (200 if given else 403)


def test_a_friends_live_playlist_signs_each_piece_so_the_player_can_fetch_it(app):
    c, _ = app
    POLICY[FRIEND]["EnableLiveTvAccess"] = True
    token = signed_in(c)["Authorization"][7:]
    r = c.get(f"/jf/Videos/{CHANNEL}/main.m3u8?LiveStreamId=ls1&mt={token}", headers=FRIEND_DOOR)
    assert r.text.splitlines() == [
        "#EXTM3U",
        f'#EXT-X-MAP:URI="hls1/main/-1.mp4?mt={token}"',
        f"hls1/main/0.mp4?runtimeTicks=0&mt={token}",
        f"hls1/main/1.mp4?mt={token}",
    ]
    piece = c.get(f"/jf/Videos/{CHANNEL}/hls1/main/1.mp4?mt={token}", headers=FRIEND_DOOR)
    assert piece.status_code == 200
    assert c.get(f"/jf/Videos/{CHANNEL}/hls1/main/1.mp4", headers=FRIEND_DOOR).status_code == 401
