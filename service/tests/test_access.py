import errno
import os
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mimir_tv import access
from mimir_tv.access import AGAIN, STUCK_AFTER, Access, Check
from mimir_tv.alerts import ShowHealth, router
from mimir_tv.jellyfin import Jellyfin


def settle(a, now):
    """One look, start to finish."""
    a.tick(now)
    for c in a.checks:
        if c.thread:
            c.thread.join(5)
    a.tick(now)


def twice(check):
    """The check's alerts after two looks (a single failure is not yet a problem)."""
    a = Access([check])
    settle(a, 0)
    assert a.alerts() == []
    settle(a, AGAIN)
    return a.alerts()


def test_a_folder_that_never_answers_is_an_alert_until_somebody_clicks_allow(tmp_path):
    allowed, looks, notices = threading.Event(), [], []

    def look():  # as macOS holds open(): no error, no answer
        looks.append(1)
        allowed.wait(20)
        return ""

    a = Access([Check("media", look, "can't use the media folder", "click Allow")], lambda *n: notices.append(n))
    app = FastAPI()
    app.include_router(router(lambda: [], a, ShowHealth(tmp_path / "m.db")))
    c = TestClient(app)
    try:
        a.tick(0)
        assert c.get("/api/alerts").json()["alerts"] == []
        a.tick(STUCK_AFTER)
        a.tick(STUCK_AFTER + 1000)
        asked = time.monotonic()
        alerts = c.get("/api/alerts").json()["alerts"]
        assert not a.ready("media")
        assert time.monotonic() - asked < 2  # neither waits for the folder
        assert [(x["id"], x["detail"]) for x in alerts] == [("media", "click Allow")] and alerts[0]["since"]
        assert len(looks) == 1 and len(notices) == 1  # one waiting look, one notice, however long it lasts
    finally:
        allowed.set()
    a.checks[0].thread.join(5)
    a.tick(STUCK_AFTER + 1001)
    assert c.get("/api/alerts").json()["alerts"] == [] and a.ready("media")
    assert len(notices) == 2


def test_a_request_right_after_the_start_does_not_hang_on_a_blocked_folder():
    allowed = threading.Event()
    a = Access([Check("media", lambda: allowed.wait(20) and "", "", "")])
    a.tick()
    asked = time.monotonic()
    try:
        assert not a.ready("media", wait=0.2)
        assert time.monotonic() - asked < 2
    finally:
        allowed.set()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_a_media_folder_mimir_tv_cannot_write_is_an_alert(tmp_path):
    a = Access([access.media(tmp_path)])
    settle(a, 0)
    settle(a, 1000)
    assert a.alerts() == [] and not any(tmp_path.iterdir())  # the check leaves nothing behind
    tmp_path.chmod(0o500)
    try:
        assert [x["id"] for x in twice(access.media(tmp_path))] == ["media"]
    finally:
        tmp_path.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads anywhere")
def test_a_media_folder_that_takes_new_files_but_cannot_be_listed_is_an_alert(tmp_path):
    tmp_path.chmod(0o300)  # what macOS does: the app's own new file works, everything else is held
    try:
        assert [x["id"] for x in twice(access.media(tmp_path))] == ["media"]
    finally:
        tmp_path.chmod(0o700)


@pytest.mark.parametrize(
    ("answer", "alerts"),
    [
        (httpx.Response(200, json=[{"Name": "p1"}]), []),
        (httpx.Response(200, json=[]), ["jellyfin-media"]),  # a refused folder looks empty to Jellyfin
        (httpx.Response(404, text="Error processing request."), ["jellyfin-media"]),
    ],
)
def test_jellyfin_kept_from_the_media_folder_is_an_alert(tmp_path, answer, alerts):
    (tmp_path / "p1").mkdir()
    jf = Jellyfin("http://jf", "k", transport=httpx.MockTransport(lambda r: answer))
    a = Access([access.jellyfin_media(jf, tmp_path)])
    settle(a, 0)
    settle(a, AGAIN)
    assert [x["id"] for x in a.alerts()] == alerts


def test_a_backup_drive_that_is_gone_is_an_alert_and_no_backup_folder_is_not(tmp_path):
    assert "isn't connected" in twice(access.backup_drive(lambda: str(tmp_path / "gone")))[0]["detail"]
    a = Access([access.backup_drive(lambda: "")])
    settle(a, 0)
    settle(a, 7 * 3600)
    assert a.alerts() == []


@pytest.mark.parametrize(
    ("router_address", "result", "alerts"),
    [
        ("192.0.2.1", errno.EHOSTUNREACH, ["home-network"]),
        ("192.0.2.1", errno.ECONNREFUSED, []),  # it answered
        ("", errno.EHOSTUNREACH, []),  # no network at all
    ],
)
def test_a_blocked_home_network_is_an_alert(router_address, result, alerts):
    a = Access([access.home_network(lambda: router_address, lambda host: result)])
    settle(a, 0)
    settle(a, AGAIN)
    assert [x["id"] for x in a.alerts()] == alerts
