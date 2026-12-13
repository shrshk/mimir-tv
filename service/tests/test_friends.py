import json
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mimir_tv.app import create_app
from mimir_tv.friends import Invites, Tailscale
from mimir_tv.friends import router as friends_router
from mimir_tv.friends import settings_router as tailscale_settings_router
from mimir_tv.jellyfin import Jellyfin
from mimir_tv.profiles import Sessions, TailnetLinks
from mimir_tv.tailnet import Caller
from mimir_tv.tvlink import TvLink
from mimir_tv.vault import Vault
from mimir_tv.wizard import allowed

ADMIN_KEY = "secret-key"
OWNER, KID = "0" * 32, "1" * 32
FOLDERS = {"Movies": "m" * 32, "Stream": "s" * 32, "Family": "w" * 32, "Collections": "x" * 32}
KINDS = {"Collections": "boxsets"}  # the library Jellyfin adds once any collection exists; else "movies"
SHOW, EP1, EP2, FILM = "a" * 32, "b" * 32, "c" * 32, "d" * 32
ADDRESS = "https://tv.home.example.com:8920"
JELLYFIN = "https://jellyfin.home.example.com:8920"  # what a friend types in a Jellyfin app
FRIEND_DOOR = {"X-Mimir-Door": "friend"}


class FakeJellyfin:
    """Just enough Jellyfin, with state: accounts, passwords, policies, tags, sign-ins and Quick Connect codes."""

    def __init__(self):
        self.users = {
            OWNER: {"Id": OWNER, "Name": "boss", "Policy": {"IsAdministrator": True, "IsHidden": True}},
            KID: {"Id": KID, "Name": "Kid", "Policy": {}},
        }
        self.passwords = {OWNER: "pw", KID: ""}
        self.tokens = {ADMIN_KEY: OWNER}
        self.items = {
            SHOW: {"Id": SHOW, "Name": "A Show", "Type": "Series", "Tags": []},
            EP1: {"Id": EP1, "Name": "Pilot", "Type": "Episode", "SeriesId": SHOW, "Tags": []},
            EP2: {"Id": EP2, "Name": "Two", "Type": "Episode", "SeriesId": SHOW, "Tags": []},
            FILM: {"Id": FILM, "Name": "A Film", "Type": "Movie", "Tags": []},
        }
        self.codes = {"123456": None}  # Quick Connect code → the user who authorized it
        self.signed_out: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        p, q = request.url.path, dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        if p == "/Users/AuthenticateByName":
            uid = next((i for i, u in self.users.items() if u["Name"].lower() == body["Username"].lower()), None)
            if not uid or self.passwords.get(uid) != body["Pw"] or self.users[uid]["Policy"].get("IsDisabled"):
                return httpx.Response(401)
            token = f"tok-{secrets.token_hex(4)}"
            self.tokens[token] = uid
            return httpx.Response(200, json={"AccessToken": token, "User": self.users[uid]})
        auth = request.headers.get("authorization", "")
        me = next((uid for t, uid in self.tokens.items() if f'Token="{t}"' in auth), None)
        if me is None:
            return httpx.Response(401)
        if p == "/Sessions/Logout":
            self.signed_out.append(me)
            return httpx.Response(204)
        if p == "/QuickConnect/Authorize":
            if q.get("code") not in self.codes or q.get("userId") != me:
                return httpx.Response(404)
            self.codes[q["code"]] = me
            return httpx.Response(204)
        if me != OWNER:
            return httpx.Response(403)  # the rest is admin work
        if p == "/Users" and request.method == "GET":
            return httpx.Response(200, json=list(self.users.values()))
        if p == "/Users/New":
            uid = secrets.token_hex(16)
            self.users[uid] = {"Id": uid, "Name": body["Name"], "Policy": {"EnableAllFolders": True}}
            self.passwords[uid] = body["Password"]
            return httpx.Response(200, json=self.users[uid])
        if p.startswith("/Users/") and p.endswith("/Policy"):
            self.users[p.split("/")[2]]["Policy"] = body
            return httpx.Response(204)
        if p == "/Users/Password":
            self.passwords[q["userId"]] = body["NewPw"]
            return httpx.Response(204)
        if p.startswith("/Users/") and request.method == "DELETE":
            del self.users[p.split("/")[2]]
            return httpx.Response(204)
        if p == "/Library/VirtualFolders":
            folders = [{"Name": n, "ItemId": i, "CollectionType": KINDS.get(n, "movies")} for n, i in FOLDERS.items()]
            return httpx.Response(200, json=folders)
        if p == "/Items" and "ParentId" in q:
            kids = [i for i in self.items.values() if i.get("SeriesId") == q["ParentId"]]
            return httpx.Response(200, json={"Items": kids})
        if p == "/Items" and "Ids" in q:
            return httpx.Response(200, json={"Items": [self.items[q["Ids"]]]})
        if p.startswith("/Items/") and request.method == "GET":
            return httpx.Response(200, json=dict(self.items[p.split("/")[2]]))
        if p.startswith("/Items/") and request.method == "POST":
            self.items[p.split("/")[2]] = body
            return httpx.Response(204)
        return httpx.Response(404)


TOKEN = "tskey-api-k123-secretpart"


class FakeTailscale:
    def __init__(self):
        self.made, self.revoked = 0, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"] != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"message": "API token invalid"})
        if request.method == "GET" and request.url.path == "/api/v2/device/dev1":
            return httpx.Response(200, json={"id": "dev1"})
        if request.method == "GET" and request.url.path == "/api/v2/tailnet/-/keys/k123":
            return httpx.Response(200, json={"id": "k123", "expires": "2027-03-11T10:00:00Z"})
        if request.method == "POST" and request.url.path == "/api/v2/device/dev1/device-invites":
            assert json.loads(request.content) == [{"multiUse": False, "allowExitNode": False}]
            self.made += 1
            return httpx.Response(
                200, json=[{"id": str(self.made), "inviteUrl": f"https://login.example/inv{self.made}"}]
            )
        if request.method == "DELETE":
            self.revoked.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200)
        return httpx.Response(404)


APP = {"link": "https://testflight.example/join/x"}  # Settings: app_link


@pytest.fixture
def setup(tmp_path):
    fake, ts = FakeJellyfin(), FakeTailscale()
    jf = Jellyfin("http://jf", ADMIN_KEY, transport=httpx.MockTransport(fake))
    db = tmp_path / "m.db"
    sessions, links = Sessions(db), TailnetLinks(db)
    vault = Vault(db, lambda: b"k" * 32)
    tailscale = Tailscale(vault, lambda: "dev1", transport=httpx.MockTransport(ts))
    vault.put("tailscale", {"token": TOKEN})
    api = friends_router(
        jf,
        sessions,
        Invites(db),
        lambda: {"Family"},
        address=lambda: ADDRESS,
        app_link=lambda: APP["link"],
        jellyfin_address=lambda: JELLYFIN,
        tailscale=tailscale,
        links=links,
        who=TAILNET.get,
    )
    app = create_app(
        jf,
        tmp_path / "picks",
        api,
        tailscale_settings_router(tailscale, lambda: None),
        sessions=sessions,
        private=lambda: {"Family"},
        tv_apps=TvLink(),
        links=links,
        who=TAILNET.get,
        friends_jellyfin=lambda: JELLYFIN,
    )
    return TestClient(app), fake, ts


def add(c, name="amy", libraries=("Movies", "Stream"), **kw):
    r = c.post("/api/friends", json={"name": name, "libraries": list(libraries), **kw})
    assert r.status_code == 200, r.text
    return r.json()


def joined(c, friend_id) -> dict:
    """The friend taps their invite: their phone gets a session at the friend door."""
    link = c.post(f"/api/friends/{friend_id}/invite").json()["link"]
    code = parse_qs(urlsplit(link).query)["code"][0]
    r = c.post("/api/join", json={"code": code}, headers=FRIEND_DOOR)
    assert r.status_code == 200, r.text
    return FRIEND_DOOR | {"Authorization": f"Bearer {r.json()['token']}"}


def test_the_owner_adds_a_friend_with_the_libraries_picked_and_never_a_private_one(setup):
    c, fake, _ = setup
    amy = add(c)
    assert amy | {"id": ""} == {
        "id": "", "name": "amy", "libraries": ["Movies", "Stream"], "enabled": True, "mbps": 8,
        "last_seen": "", "invited": False,
    }  # fmt: skip
    policy = fake.users[amy["id"]]["Policy"]
    assert policy["EnabledFolders"] == [FOLDERS["Movies"], FOLDERS["Stream"]] and not policy["EnableAllFolders"]
    assert policy["BlockedTags"] == ["mimir-hidden"] and policy["IsHidden"] and not policy["IsAdministrator"]
    assert policy["AllowedTags"] == []  # whole libraries, never single titles
    assert not policy["EnableContentDownloading"] and policy["MaxActiveSessions"] == 2
    listing = c.get("/api/friends").json()
    assert listing["libraries"] == ["Movies", "Stream", "Live TV"]  # never Family, nor Jellyfin's Collections
    assert [f["name"] for f in listing["friends"]] == ["amy"]  # not the owner or a house profile
    assert c.post("/api/friends", json={"name": "bo", "libraries": ["Family"]}).status_code == 400
    assert c.post("/api/friends", json={"name": "bo", "libraries": ["Nope"]}).status_code == 400
    assert c.post("/api/friends", json={"name": "bo", "libraries": ["Collections"]}).status_code == 400
    assert c.post("/api/friends", json={"name": "AMY", "libraries": []}).status_code == 409
    assert c.post("/api/friends", json={"name": "../x", "libraries": []}).status_code == 422
    r = c.patch(f"/api/friends/{amy['id']}", json={"libraries": ["Family"]})
    assert r.status_code == 400 and FOLDERS["Family"] not in fake.users[amy["id"]]["Policy"]["EnabledFolders"]


def test_only_the_owner_at_home_manages_friends(setup):
    c, _, _ = setup
    amy = add(c)
    kid = c.post("/api/login", json={"name": "Kid", "password": ""}).json()["token"]
    assert c.get("/api/friends", headers={"Authorization": f"Bearer {kid}"}).status_code == 403
    friend = joined(c, amy["id"])
    for method, path in [("GET", "/api/friends"), ("POST", f"/api/friends/{amy['id']}/invite"),
                         ("DELETE", f"/api/friends/{amy['id']}"), ("POST", "/api/friends/title")]:  # fmt: skip
        assert c.request(method, path, headers=friend, json={}).status_code == 404, path


def test_the_admin_never_touches_an_account_that_isnt_a_friends(setup):
    c, fake, _ = setup
    for uid in (OWNER, KID):
        assert c.patch(f"/api/friends/{uid}", json={"enabled": False}).status_code == 404
        assert c.delete(f"/api/friends/{uid}").status_code == 404
        assert c.post(f"/api/friends/{uid}/password").status_code == 404
    assert OWNER in fake.users and not fake.users[KID]["Policy"].get("IsDisabled")


def test_an_invite_signs_the_friend_in_once_with_no_password_anyone_sees(setup):
    c, _, ts = setup
    amy = add(c)
    r = c.post(f"/api/friends/{amy['id']}/invite").json()
    assert r["tailscale"] == "https://login.example/inv1" and r["tailscale"] in r["text"]
    assert "https://testflight.example/join/x" in r["text"] and r["link"] in r["text"]
    # A TV in a few steps, the code typed at one link (the page with the code box), no hunting through Settings.
    assert f"In Jellyfin, type the server {JELLYFIN}, then choose Quick Connect." in r["text"]
    assert f"On your phone, open {ADDRESS}/tv and type the code the TV shows." in r["text"]
    assert r["link"].startswith("mimirtv://join?server=https%3A%2F%2Ftv.home.example.com%3A8920&code=")
    assert c.get("/api/friends").json()["friends"][0]["invited"] is True
    code = parse_qs(urlsplit(r["link"]).query)["code"][0]
    # The same invite opens in any browser: the web app at the friends' address, on its join page.
    assert r["web"] == f"https://tv.home.example.com:8920/join?code={code}"
    assert r["web"] in r["text"]
    assert c.post("/api/join", json={"code": code}).status_code == 404  # only at the friend door
    j = c.post("/api/join", json={"code": code}, headers=FRIEND_DOOR)
    assert j.status_code == 200 and "password" not in j.text
    friend = FRIEND_DOOR | {"Authorization": f"Bearer {j.json()['token']}"}
    assert c.get("/api/me", headers=friend).json() == {
        "role": "friend",
        "name": "amy",
        "jellyfin": JELLYFIN,
        "live": False,
    }
    assert c.post("/api/join", json={"code": code}, headers=FRIEND_DOOR).status_code == 404  # used up
    # A new invite ends the one before it, and its Tailscale invite.
    first = parse_qs(urlsplit(c.post(f"/api/friends/{amy['id']}/invite").json()["link"]).query)["code"][0]
    c.post(f"/api/friends/{amy['id']}/invite")
    assert c.post("/api/join", json={"code": first}, headers=FRIEND_DOOR).status_code == 404
    assert ts.revoked == ["2"]


def test_an_invite_without_the_app_has_one_link_to_open(setup, monkeypatch):
    c, _, _ = setup
    monkeypatch.setitem(APP, "link", "")  # no TestFlight link yet: only the browser link, no "sent separately"
    r = c.post(f"/api/friends/{add(c)['id']}/invite").json()
    steps = r["text"].split("On a TV")[0]
    assert f"3. Open this link: {r['web']}" in steps
    assert "mimirtv://" not in r["text"] and "separately" not in r["text"] and steps.count("https://") == 2


def test_wrong_codes_are_limited_per_address(setup):
    c, _, _ = setup
    for _ in range(10):
        assert c.post("/api/join", json={"code": "x" * 22}, headers=FRIEND_DOOR).status_code == 404
    assert c.post("/api/join", json={"code": "x" * 22}, headers=FRIEND_DOOR).status_code == 429


def test_turning_a_friend_off_ends_their_sessions_and_invite_at_once(setup):
    c, fake, ts = setup
    amy = add(c)
    friend = joined(c, amy["id"])
    pending = parse_qs(urlsplit(c.post(f"/api/friends/{amy['id']}/invite").json()["link"]).query)["code"][0]
    r = c.patch(f"/api/friends/{amy['id']}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert c.get("/api/me", headers=friend).status_code == 401
    assert fake.signed_out == [amy["id"]]
    assert c.post("/api/join", json={"code": pending}, headers=FRIEND_DOOR).status_code == 404
    assert "2" in ts.revoked
    assert c.post(f"/api/friends/{amy['id']}/invite").status_code == 409  # turn them on first
    assert c.patch(f"/api/friends/{amy['id']}", json={"enabled": True}).json()["enabled"] is True


def test_removing_a_friend_deletes_their_account_and_ends_everything(setup):
    c, fake, _ = setup
    amy = add(c)
    friend = joined(c, amy["id"])
    assert c.delete(f"/api/friends/{amy['id']}").status_code == 204
    assert amy["id"] not in fake.users
    assert c.get("/api/me", headers=friend).status_code == 401
    assert c.get("/api/friends").json()["friends"] == []


def test_libraries_and_speed_change_and_an_old_titles_only_setting_is_cleared(setup):
    c, fake, _ = setup
    amy = add(c)
    fake.users[amy["id"]]["Policy"]["AllowedTags"] = ["mimir-share-amy"]  # set by the old "only titles I share"
    r = c.patch(f"/api/friends/{amy['id']}", json={"libraries": ["Stream"], "mbps": 4})
    assert r.json()["libraries"] == ["Stream"] and r.json()["mbps"] == 4
    policy = fake.users[amy["id"]]["Policy"]
    assert policy["AllowedTags"] == [] and policy["BlockedTags"] == ["mimir-hidden"]


def test_live_tv_is_picked_like_a_library_and_turns_on_jellyfins_live_tv_for_that_friend(setup):
    c, fake, _ = setup
    amy = add(c)
    assert not fake.users[amy["id"]]["Policy"]["EnableLiveTvAccess"]
    r = c.patch(f"/api/friends/{amy['id']}", json={"libraries": ["Movies", "Live TV"]})
    assert r.json()["libraries"] == ["Movies", "Live TV"]
    policy = fake.users[amy["id"]]["Policy"]
    assert policy["EnableLiveTvAccess"] and policy["EnabledFolders"] == [FOLDERS["Movies"]]
    assert not policy["EnableLiveTvManagement"]
    c.patch(f"/api/friends/{amy['id']}", json={"libraries": ["Movies"]})
    assert not fake.users[amy["id"]]["Policy"]["EnableLiveTvAccess"]
    bo = c.post("/api/friends", json={"name": "bo", "libraries": ["Live TV"]}).json()
    assert bo["libraries"] == ["Live TV"] and fake.users[bo["id"]]["Policy"]["EnableLiveTvAccess"]


def test_a_friend_signs_in_their_tv_with_its_quick_connect_code_as_themselves(setup):
    c, fake, _ = setup
    amy = add(c)
    friend = joined(c, amy["id"])
    assert c.post("/api/tv-code", json={"code": "999999"}, headers=friend).status_code == 404
    assert c.post("/api/tv-code", json={"code": "123456"}, headers=friend).status_code == 200
    assert fake.codes["123456"] == amy["id"]  # authorized as the friend, not the owner
    assert c.post("/api/tv-code", json={"code": "123456"}).status_code == 404  # not at the home door


def test_a_new_password_is_shown_once_and_signs_in(setup):
    c, fake, _ = setup
    amy = add(c)
    pw = c.post(f"/api/friends/{amy['id']}/password").json()["password"]
    assert fake.passwords[amy["id"]] == pw and len(pw) >= 12


def test_an_invite_works_for_as_many_days_as_the_house_chose(tmp_path, monkeypatch):
    from mimir_tv import friends

    invites = friends.Invites(tmp_path / "m.db", days=lambda: 2)
    code, _ = invites.mint("u1")
    now = time.time()
    monkeypatch.setattr(friends.time, "time", lambda: now + 1.5 * 86400)
    assert invites.take(code) == "u1"
    code, _ = invites.mint("u1")
    monkeypatch.setattr(friends.time, "time", lambda: now + 4 * 86400)  # minted at 1.5 days: ended at 3.5
    assert invites.take(code) is None


# Friends' devices on Tailscale: the address Caddy passes on, and the Tailscale account behind it.
AMY_TS, BOB_TS = "100.101.0.7", "100.102.0.9"
TAILNET = {AMY_TS: Caller("ts-amy", "amy@example.org", False), BOB_TS: Caller("ts-bob", "bob@example.net", False)}


def test_a_friend_who_joined_from_tailscale_signs_in_from_it_with_no_password_and_from_nothing_else(setup):
    c, _, _ = setup
    caddy = TestClient(c.app, client=("127.0.0.1", 50000))
    amy = add(c)
    link = c.post(f"/api/friends/{amy['id']}/invite").json()["link"]
    code = parse_qs(urlsplit(link).query)["code"][0]
    assert (
        caddy.post("/api/join", json={"code": code}, headers=FRIEND_DOOR | {"X-Forwarded-For": AMY_TS}).status_code
        == 200
    )
    r = caddy.post("/api/tailnet-sign-in", headers=FRIEND_DOOR | {"X-Forwarded-For": AMY_TS})  # her TV, say
    assert r.status_code == 200 and r.json()["name"] == "amy"
    tv = FRIEND_DOOR | {"Authorization": f"Bearer {r.json()['token']}", "X-Forwarded-For": AMY_TS}
    assert caddy.get("/api/me", headers=tv).json()["role"] == "friend"
    assert caddy.post("/api/tailnet-sign-in", headers=FRIEND_DOOR | {"X-Forwarded-For": BOB_TS}).status_code == 404
    assert caddy.post("/api/tailnet-sign-in", headers=FRIEND_DOOR).status_code == 404  # not over Tailscale
    assert c.post("/api/tailnet-sign-in", headers={"X-Forwarded-For": AMY_TS}).status_code == 404  # the home door
    assert c.patch(f"/api/friends/{amy['id']}", json={"enabled": False}).json()["enabled"] is False
    assert caddy.post("/api/tailnet-sign-in", headers=FRIEND_DOOR | {"X-Forwarded-For": AMY_TS}).status_code == 404


def test_the_tailscale_token_is_set_in_settings_checked_first_and_kept_encrypted(setup, tmp_path):
    c, _, _ = setup
    c.delete("/api/settings/friends")
    assert c.get("/api/settings/friends").json() == {"token": False, "device": True, "expires": ""}
    amy = add(c)
    assert c.post(f"/api/friends/{amy['id']}/invite").json()["tailscale"] == ""  # no token: shared by hand
    # Tailscale refuses it: nothing is kept.
    r = c.put("/api/settings/friends", json={"token": "tskey-api-k999-wrong"})
    assert r.status_code == 400 and "Tailscale" in r.json()["detail"]
    assert c.get("/api/settings/friends").json()["token"] is False
    # Tailscale takes it: kept, with when it ends; the token itself never comes back, nor sits readable on disk.
    r = c.put("/api/settings/friends", json={"token": f"  {TOKEN} "})
    assert r.status_code == 200 and r.json() == {"token": True, "device": True, "expires": "2027-03-11T10:00:00Z"}
    assert TOKEN not in c.get("/api/settings/friends").text
    assert TOKEN.encode() not in (tmp_path / "m.db").read_bytes()
    assert c.post(f"/api/friends/{amy['id']}/invite").json()["tailscale"].startswith("https://login.example/inv")


def test_only_this_mac_and_the_tailnet_manage_friends_not_a_guest_on_the_wifi(tmp_path):
    db = tmp_path / "m.db"
    jf = Jellyfin("http://jf", ADMIN_KEY, transport=httpx.MockTransport(FakeJellyfin()))
    app = FastAPI()
    app.include_router(
        friends_router(jf, Sessions(db), Invites(db), lambda: {"Family"}, address=lambda: ADDRESS, allowed=allowed)
    )
    c = TestClient(app, client=("127.0.0.1", 50000))  # every request comes through Caddy, on this Mac
    wifi, tailnet = {"X-Forwarded-For": "192.168.1.50"}, {"X-Forwarded-For": "100.101.1.2"}
    assert c.get("/api/friends", headers=wifi).status_code == 403
    assert c.post("/api/friends", json={"name": "eve", "libraries": ["Movies"]}, headers=wifi).status_code == 403
    assert c.post("/api/friends/u1/invite", headers=wifi).status_code == 403
    assert c.get("/api/friends", headers=tailnet).status_code == 200
    assert c.get("/api/friends").status_code == 200  # this Mac itself
