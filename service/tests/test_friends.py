import json
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from mimir_tv.app import create_app
from mimir_tv.castdoor import CastLinks
from mimir_tv.friends import Invites, Tailscale
from mimir_tv.friends import router as friends_router
from mimir_tv.jellyfin import Jellyfin
from mimir_tv.profiles import Sessions
from mimir_tv.tvlink import TvLink

ADMIN_KEY = "secret-key"
OWNER, KID = "0" * 32, "1" * 32
FOLDERS = {"Movies": "m" * 32, "Stream": "s" * 32, "Family": "w" * 32}
SHOW, EP1, EP2, FILM = "a" * 32, "b" * 32, "c" * 32, "d" * 32
ADDRESS = "https://tv.home.example.com:8920"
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
            return httpx.Response(200, json=[{"Name": n, "ItemId": i} for n, i in FOLDERS.items()])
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


class FakeTailscale:
    def __init__(self):
        self.made, self.revoked = 0, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer ts-token"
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


@pytest.fixture
def setup(tmp_path):
    fake, ts = FakeJellyfin(), FakeTailscale()
    jf = Jellyfin("http://jf", ADMIN_KEY, transport=httpx.MockTransport(fake))
    db = tmp_path / "m.db"
    sessions, links = Sessions(db), CastLinks(db)
    (tmp_path / "ts").write_text("ts-token")
    api = friends_router(
        jf,
        sessions,
        links,
        Invites(db),
        lambda: {"Family"},
        address=lambda: ADDRESS,
        app_link=lambda: "https://testflight.example/join/x",
        tailscale=Tailscale(tmp_path / "ts", lambda: "dev1", transport=httpx.MockTransport(ts)),
    )
    app = create_app(jf, tmp_path / "picks", api, sessions=sessions, private=lambda: {"Family"}, tv_apps=TvLink())
    return TestClient(app), fake, ts, links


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
    c, fake, _, _ = setup
    amy = add(c)
    assert amy | {"id": ""} == {
        "id": "", "name": "amy", "libraries": ["Movies", "Stream"], "only_shared": False, "enabled": True, "mbps": 8,
        "last_seen": "", "invited": False,
    }  # fmt: skip
    policy = fake.users[amy["id"]]["Policy"]
    assert policy["EnabledFolders"] == [FOLDERS["Movies"], FOLDERS["Stream"]] and not policy["EnableAllFolders"]
    assert policy["BlockedTags"] == ["mimir-hidden"] and policy["IsHidden"] and not policy["IsAdministrator"]
    assert not policy["EnableContentDownloading"] and policy["MaxActiveSessions"] == 2
    listing = c.get("/api/friends").json()
    assert listing["libraries"] == ["Movies", "Stream"]  # Family is never offered
    assert [f["name"] for f in listing["friends"]] == ["amy"]  # not the owner or a house profile
    assert c.post("/api/friends", json={"name": "bo", "libraries": ["Family"]}).status_code == 400
    assert c.post("/api/friends", json={"name": "bo", "libraries": ["Nope"]}).status_code == 400
    assert c.post("/api/friends", json={"name": "AMY", "libraries": []}).status_code == 409
    assert c.post("/api/friends", json={"name": "../x", "libraries": []}).status_code == 422
    r = c.patch(f"/api/friends/{amy['id']}", json={"libraries": ["Family"]})
    assert r.status_code == 400 and FOLDERS["Family"] not in fake.users[amy["id"]]["Policy"]["EnabledFolders"]


def test_only_the_owner_at_home_manages_friends(setup):
    c, _, _, _ = setup
    amy = add(c)
    kid = c.post("/api/login", json={"name": "Kid", "password": ""}).json()["token"]
    assert c.get("/api/friends", headers={"Authorization": f"Bearer {kid}"}).status_code == 403
    friend = joined(c, amy["id"])
    for method, path in [("GET", "/api/friends"), ("POST", f"/api/friends/{amy['id']}/invite"),
                         ("DELETE", f"/api/friends/{amy['id']}"), ("POST", "/api/friends/title")]:  # fmt: skip
        assert c.request(method, path, headers=friend, json={}).status_code == 404, path


def test_the_admin_never_touches_an_account_that_isnt_a_friends(setup):
    c, fake, _, _ = setup
    for uid in (OWNER, KID):
        assert c.patch(f"/api/friends/{uid}", json={"enabled": False}).status_code == 404
        assert c.delete(f"/api/friends/{uid}").status_code == 404
        assert c.post(f"/api/friends/{uid}/password").status_code == 404
    assert OWNER in fake.users and not fake.users[KID]["Policy"].get("IsDisabled")


def test_an_invite_signs_the_friend_in_once_with_no_password_anyone_sees(setup):
    c, _, ts, _ = setup
    amy = add(c)
    r = c.post(f"/api/friends/{amy['id']}/invite").json()
    assert r["tailscale"] == "https://login.example/inv1" and r["tailscale"] in r["text"]
    assert "https://testflight.example/join/x" in r["text"] and r["link"] in r["text"]
    assert r["link"].startswith("mimirtv://join?server=https%3A%2F%2Ftv.home.example.com%3A8920&code=")
    assert c.get("/api/friends").json()["friends"][0]["invited"] is True
    code = parse_qs(urlsplit(r["link"]).query)["code"][0]
    assert c.post("/api/join", json={"code": code}).status_code == 404  # only at the friend door
    j = c.post("/api/join", json={"code": code}, headers=FRIEND_DOOR)
    assert j.status_code == 200 and "password" not in j.text
    friend = FRIEND_DOOR | {"Authorization": f"Bearer {j.json()['token']}"}
    assert c.get("/api/me", headers=friend).json() == {"role": "friend", "name": "amy"}
    assert c.post("/api/join", json={"code": code}, headers=FRIEND_DOOR).status_code == 404  # used up
    # A new invite ends the one before it, and its Tailscale invite.
    first = parse_qs(urlsplit(c.post(f"/api/friends/{amy['id']}/invite").json()["link"]).query)["code"][0]
    c.post(f"/api/friends/{amy['id']}/invite")
    assert c.post("/api/join", json={"code": first}, headers=FRIEND_DOOR).status_code == 404
    assert ts.revoked == ["2"]


def test_wrong_codes_are_limited_per_address(setup):
    c, _, _, _ = setup
    for _ in range(10):
        assert c.post("/api/join", json={"code": "x" * 22}, headers=FRIEND_DOOR).status_code == 404
    assert c.post("/api/join", json={"code": "x" * 22}, headers=FRIEND_DOOR).status_code == 429


def test_turning_a_friend_off_ends_their_sessions_cast_links_and_invite_at_once(setup):
    c, fake, ts, links = setup
    amy = add(c)
    friend = joined(c, amy["id"])
    cast = links.mint(amy["id"], "amy", FILM, "https://lan.example/play?x", 3600)
    pending = parse_qs(urlsplit(c.post(f"/api/friends/{amy['id']}/invite").json()["link"]).query)["code"][0]
    r = c.patch(f"/api/friends/{amy['id']}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert c.get("/api/me", headers=friend).status_code == 401
    assert links.open(cast, "1.2.3.4") is None and fake.signed_out == [amy["id"]]
    assert c.post("/api/join", json={"code": pending}, headers=FRIEND_DOOR).status_code == 404
    assert "2" in ts.revoked
    assert c.post(f"/api/friends/{amy['id']}/invite").status_code == 409  # turn them on first
    assert c.patch(f"/api/friends/{amy['id']}", json={"enabled": True}).json()["enabled"] is True


def test_removing_a_friend_deletes_their_account_and_ends_everything(setup):
    c, fake, _, _ = setup
    amy = add(c)
    friend = joined(c, amy["id"])
    assert c.delete(f"/api/friends/{amy['id']}").status_code == 204
    assert amy["id"] not in fake.users
    assert c.get("/api/me", headers=friend).status_code == 401
    assert c.get("/api/friends").json()["friends"] == []


def test_libraries_speed_and_only_shared_change(setup):
    c, fake, _, _ = setup
    amy = add(c)
    r = c.patch(f"/api/friends/{amy['id']}", json={"libraries": ["Stream"], "mbps": 4, "only_shared": True})
    assert r.json()["libraries"] == ["Stream"] and r.json()["mbps"] == 4 and r.json()["only_shared"] is True
    policy = fake.users[amy["id"]]["Policy"]
    assert policy["AllowedTags"] == ["mimir-share-amy"] and policy["BlockedTags"] == ["mimir-hidden"]


def test_a_title_hidden_from_friends_takes_its_episodes_with_it_and_unhides_again(setup):
    c, fake, _, _ = setup
    r = c.post("/api/friends/title", json={"id": SHOW, "hidden": True})
    assert r.json()["hidden"] is True
    assert all("mimir-hidden" in fake.items[i]["Tags"] for i in (SHOW, EP1, EP2))
    assert fake.items[FILM]["Tags"] == []
    c.post("/api/friends/title", json={"id": SHOW, "hidden": False})
    assert all("mimir-hidden" not in fake.items[i]["Tags"] for i in (SHOW, EP1, EP2))


def test_a_title_is_shared_with_an_only_shared_friend(setup):
    c, fake, _, _ = setup
    add(c, "bo")  # sees everything in their libraries: not listed for sharing
    amy = add(c, only_shared=True)
    state = c.get(f"/api/friends/title/{FILM}").json()
    assert state == {"hidden": False, "friends": [{"id": amy["id"], "name": "amy", "shared": False}], "kind": "Movie"}
    r = c.post("/api/friends/title", json={"id": FILM, "friend": amy["id"], "shared": True})
    assert r.json()["friends"][0]["shared"] is True and fake.items[FILM]["Tags"] == ["mimir-share-amy"]
    assert c.post("/api/friends/title", json={"id": FILM, "friend": OWNER, "shared": True}).status_code == 404


def test_a_friend_signs_in_their_tv_with_its_quick_connect_code_as_themselves(setup):
    c, fake, _, _ = setup
    amy = add(c)
    friend = joined(c, amy["id"])
    assert c.post("/api/tv-code", json={"code": "999999"}, headers=friend).status_code == 404
    assert c.post("/api/tv-code", json={"code": "123456"}, headers=friend).status_code == 200
    assert fake.codes["123456"] == amy["id"]  # authorized as the friend, not the owner
    assert c.post("/api/tv-code", json={"code": "123456"}).status_code == 404  # not at the home door


def test_a_new_password_is_shown_once_and_signs_in(setup):
    c, fake, _, _ = setup
    amy = add(c)
    pw = c.post(f"/api/friends/{amy['id']}/password").json()["password"]
    assert fake.passwords[amy["id"]] == pw and len(pw) >= 12
