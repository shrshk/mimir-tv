import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mimir_tv import subtitles as S
from mimir_tv.subtitle_account import Account, SubtitleSettings, router
from mimir_tv.vault import Vault
from mimir_tv.wizard import allowed


class Site:
    """opensubtitles.com: "good" is the only key it takes, house/pw the only login."""

    def __init__(self):
        self.asked = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        self.asked.append(r.url.path)
        if r.headers.get("api-key") != "good":
            return httpx.Response(401, json={"message": "Invalid API key"})
        if r.url.path == "/api/v1/login":
            ok = json.loads(r.content) == {"username": "house", "password": "pw"}
            return httpx.Response(200, json={"token": "t"}) if ok else httpx.Response(401)
        return httpx.Response(200, json={"data": []})


@pytest.fixture
def account(tmp_path):
    site = Site()
    return Account(Vault(tmp_path / "m.db", lambda: b"k" * 32), httpx.MockTransport(site)), site


def test_a_key_is_kept_only_once_opensubtitles_takes_it(account):
    acc, site = account
    with pytest.raises(S.Plain, match="didn't accept the API key"):
        acc.save(SubtitleSettings(api_key="bad"))
    assert acc.client() is None and acc.status() == {"key": False, "login": False, "remaining": None}
    acc.save(SubtitleSettings(api_key=" good "))
    assert acc.client() is acc.client() and acc.status()["key"] is True
    assert "/api/v1/download" not in site.asked  # the check costs no download
    acc.save(SubtitleSettings())  # empty keeps it
    assert acc.saved() == {"api_key": "good"}


def test_a_login_is_checked_kept_with_the_key_and_can_be_forgotten(account):
    acc, _ = account
    acc.save(SubtitleSettings(api_key="good"))
    with pytest.raises(S.Plain, match="username or password"):
        acc.save(SubtitleSettings(username="house", password="nope"))
    with pytest.raises(S.Plain, match="password too"):
        acc.save(SubtitleSettings(username="house"))
    acc.save(SubtitleSettings(username="house", password="pw"))
    assert acc.saved() == {"api_key": "good", "username": "house", "password": "pw"} and acc.status()["login"]
    assert acc.client().username == "house"
    acc.save(SubtitleSettings(forget_login=True))
    assert acc.saved() == {"api_key": "good"} and acc.client().username == ""


def test_a_key_kept_by_hand_in_a_file_moves_into_the_vault_and_the_file_to_the_trash(account, tmp_path):
    acc, _ = account
    old, trash = tmp_path / "opensubtitles-key", tmp_path / "Trash"
    old.write_text("good\n")
    assert acc.take_in(old, trash)
    assert acc.saved() == {"api_key": "good"} and not old.exists() and (trash / "opensubtitles-key").exists()
    old.write_text("other")  # again later: the vault's key stays, the file still goes, beside the first
    assert acc.take_in(old, trash) and acc.saved() == {"api_key": "good"} and len(list(trash.iterdir())) == 2
    assert not acc.take_in(old, trash)


def test_settings_show_whether_it_is_saved_never_the_key_and_say_why_a_save_failed(account):
    acc, _ = account
    finder = S.Finder(None, None, None, lambda item: None)
    app = FastAPI()
    app.include_router(router(acc, finder, allowed))
    c = TestClient(app, client=("127.0.0.1", 50000))
    bad = c.put("/api/settings/subtitles", json={"api_key": "bad"})
    assert bad.status_code == 400 and bad.json()["detail"] == S.BAD_KEY
    assert c.put("/api/settings/subtitles", json={"api_key": "good"}).json() == {
        "key": True,
        "login": False,
        "remaining": None,
    }
    shown = c.get("/api/settings/subtitles")
    assert shown.json() == {"key": True, "login": False, "remaining": None, "recent": []}
    assert "good" not in shown.text
    assert c.delete("/api/settings/subtitles").status_code == 204 and acc.client() is None


def test_downloads_left_are_forgotten_when_the_login_changes(account):
    acc, _ = account
    acc.save(SubtitleSettings(api_key="good"))
    acc.client().remaining = 0  # the key alone used up its day
    assert acc.status()["remaining"] == 0
    acc.save(SubtitleSettings(username="house", password="pw"))
    assert acc.status()["remaining"] is None  # the account's own limit: unknown until its first download
