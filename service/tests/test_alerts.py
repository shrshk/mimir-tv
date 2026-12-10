import json
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mimir_tv.alerts import ShowHealth, check_shows, router
from mimir_tv.strm import FOLLOWED, remove_show
from mimir_tv.strm import removed as removed_links

DEAD = "https://lan.example/play?p=p1&path=https%3A%2F%2Fsrc.example%2Fgone.mp4"
LIVE = "https://lan.example/play?p=p1&path=https%3A%2F%2Fsrc.example%2Fhere.mp4"


def job(name, description, failures, error="", paused=False, last_ok="2026-12-02T10:00:00+00:00"):
    return {
        "name": name,
        "description": description,
        "paused": paused,
        "failures_in_a_row": failures,
        "last": {"status": "failed" if failures else "ok", "error": error},
        "last_ok": last_ok,
    }


def show(root, title, links):
    season = root / title / "Season 01"
    season.mkdir(parents=True)
    for n, link in enumerate(links, 1):
        (season / f"{title} S01E{n:02d}.strm").write_text(link + "\n")
    shows = json.loads((root / FOLLOWED).read_text()) if (root / FOLLOWED).exists() else {}
    (root / FOLLOWED).write_text(json.dumps(shows | {title: f"https://src.example/{title}"}))


def client(tmp_path, report, media=None, after=2):
    health = ShowHealth(tmp_path / "m.db")
    media = media or tmp_path / "media"
    media.mkdir(exist_ok=True)
    app = FastAPI()
    app.include_router(router(lambda: report, media, health, failing_after=lambda: after))
    return TestClient(app), health


def test_a_job_failing_twice_in_a_row_is_an_alert_with_what_to_do(tmp_path):
    report = [
        job("new-episodes", "New episodes: added shows into Jellyfin", 51,
            "[Errno 1] Operation not permitted: '/Users/me/Documents/media/stream/.followed.json'"),
        job("backup", "Backup: settings", 1, "disk full"),  # once is not yet an alert
        job("whole-catalogue", "Whole catalogue: every movie", 3, "boom", paused=True),  # paused: not an alert
        job("p1-guide", "Guide: listings", 2, "fetch https://src.example/x?token=s3cret failed"),
    ]  # fmt: skip
    c, _ = client(tmp_path, report)
    alerts = c.get("/api/alerts").json()["alerts"]
    assert [a["id"] for a in alerts] == ["job:new-episodes", "job:p1-guide"]
    assert alerts[0]["title"] == "New episodes has failed 51 times in a row"
    assert "Files and Folders" in alerts[0]["detail"] and alerts[0]["since"].startswith("2026-12-02")
    assert "s3cret" not in alerts[1]["detail"] and "<link>" in alerts[1]["detail"]  # signed links never shown


def test_a_dismissed_alert_stays_away_until_it_is_fixed_and_breaks_again(tmp_path):
    report = [job("guide", "Guide: listings", 2, "boom"), job("backup", "Backup: settings", 3, "disk full")]
    c, _ = client(tmp_path, report)
    assert c.post("/api/alerts/dismiss", json={"ids": ["job:guide"]}).status_code == 204
    assert [a["id"] for a in c.get("/api/alerts").json()["alerts"]] == ["job:backup"]  # seen: gone
    assert [a["id"] for a in c.get("/api/alerts").json()["alerts"]] == ["job:backup"]  # still failing: still gone
    report[0] = job("guide", "Guide: listings", 0)  # fixed
    assert [a["id"] for a in c.get("/api/alerts").json()["alerts"]] == ["job:backup"]
    report[0] = job("guide", "Guide: listings", 2, "boom", last_ok="2026-12-07T10:00:00+00:00")  # broke again
    assert [a["id"] for a in c.get("/api/alerts").json()["alerts"]] == ["job:guide", "job:backup"]
    assert c.post("/api/alerts/dismiss", json={"ids": ["job:guide", "job:backup"]}).status_code == 204
    assert c.get("/api/alerts").json()["alerts"] == []  # clear all


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_a_media_folder_mimir_tv_cannot_write_is_an_alert(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    c, _ = client(tmp_path, [], media)
    assert c.get("/api/alerts").json()["alerts"] == []
    media.chmod(0o500)
    try:
        alerts = c.get("/api/alerts").json()["alerts"]
    finally:
        media.chmod(0o700)
    assert [(a["id"], a["title"]) for a in alerts] == [("media", "mimir-tv can't use the media folder")]
    assert not any(media.iterdir())  # the check leaves nothing behind


def test_a_followed_show_whose_episodes_all_fail_is_an_alert_until_one_plays(tmp_path):
    root = tmp_path / "shows"
    root.mkdir()
    show(root, "Gone Show", [DEAD] * 8)
    show(root, "Half Show", [DEAD, LIVE, DEAD])  # some play: the source still has it
    c, health = client(tmp_path, [])
    asked = []

    def probe(url):
        asked.append(url)
        return url == LIVE

    assert check_shows([("p1", root)], health, probe) == 1
    assert len(asked) == 6  # three of each show: first, middle, last
    alerts = c.get("/api/alerts").json()["alerts"]
    assert [(a["id"], a["title"]) for a in alerts] == [("show:p1:Gone Show", "Gone Show doesn't play")]
    first = alerts[0]["since"]
    check_shows([("p1", root)], health, probe)
    assert c.get("/api/alerts").json()["alerts"][0]["since"] == first  # still failing: since the first time
    # Fixed at the source (or the show is unfollowed): the alert goes.
    check_shows([("p1", root)], health, lambda url: True)
    assert c.get("/api/alerts").json()["alerts"] == []
    check_shows([("p1", root)], health, probe)
    (root / FOLLOWED).write_text(json.dumps({"Half Show": "https://src.example/Half Show"}))
    check_shows([("p1", root)], health, probe)
    assert c.get("/api/alerts").json()["alerts"] == []


def test_a_show_that_stops_playing_sends_one_notice_without_its_name_and_one_when_it_plays_again(tmp_path):
    root = tmp_path / "shows"
    root.mkdir()
    show(root, "Gone Show", [DEAD] * 3)
    show(root, "Other Gone", [DEAD] * 3)
    health, sent = ShowHealth(tmp_path / "m.db"), []
    notify = lambda title, text: sent.append((title, text))  # noqa: E731
    dead = lambda url: url == LIVE  # noqa: E731
    check_shows([("p1", root)], health, dead, notify)
    check_shows([("p1", root)], health, dead, notify)  # still failing: not again
    check_shows([("p1", root)], health, lambda url: True, notify)
    assert sent == [
        ("mimir-tv: 2 followed shows stopped playing", "Which ones: the app's Alerts."),
        ("mimir-tv: 2 followed shows play again", "Nothing to do."),
    ]
    assert not any("Gone" in t + x for t, x in sent)  # titles stay on the house's devices


def test_an_old_copy_of_a_show_that_no_longer_plays_can_be_removed_from_its_alert(tmp_path):
    # 2026-12-04: the library had two copies of a show; the apps played the old one, which no longer played.
    root = tmp_path / "shows"
    root.mkdir()
    show(root, "Dark", [DEAD] * 3)
    show(root, "Dark (2)", [LIVE] * 3)
    show(root, "Gone", [DEAD] * 3)  # no other copy: an ordinary alert, nothing to remove
    removed = []
    health = ShowHealth(tmp_path / "m.db")
    (tmp_path / "media").mkdir()
    app = FastAPI()
    app.include_router(router(lambda: [], tmp_path / "media", health, remove_copy=lambda p, s: removed.append((p, s))))
    c = TestClient(app, client=("127.0.0.1", 5000))  # this Mac
    check_shows([("p1", root)], health, lambda url: url == LIVE)
    alerts = {a["id"]: a for a in c.get("/api/alerts").json()["alerts"]}
    assert set(alerts) == {"copy:p1:Dark", "show:p1:Gone"}
    assert alerts["copy:p1:Dark"]["title"] == "Dark has two copies"
    assert alerts["copy:p1:Dark"]["action"] == "Remove Old Copy" and "action" not in alerts["show:p1:Gone"]
    # Only an alert that is there and offers it; never from a device on the Wi-Fi.
    assert c.post("/api/alerts/act", json={"id": "show:p1:Gone"}).status_code == 404
    assert c.post("/api/alerts/act", json={"id": "copy:p1:Dark (2)"}).status_code == 404
    wifi = TestClient(app, client=("192.168.1.20", 5000))
    assert wifi.post("/api/alerts/act", json={"id": "copy:p1:Dark"}).status_code == 403
    assert c.post("/api/alerts/act", json={"id": "copy:p1:Dark"}).status_code == 204
    assert removed == [("p1", "Dark")]
    assert set(a["id"] for a in c.get("/api/alerts").json()["alerts"]) == {"show:p1:Gone"}


def test_removing_a_copy_moves_its_folder_to_the_trash_and_the_catalogue_never_writes_it_again(tmp_path):
    root, trash = tmp_path / "shows", tmp_path / "Trash"
    root.mkdir()
    show(root, "Dark", [DEAD])
    (trash / "Dark").mkdir(parents=True)  # something of that name is in the Trash already
    remove_show(root, "Dark", trash)
    assert not (root / "Dark").exists() and (trash / "Dark 2" / "Season 01").is_dir()
    assert "Dark" not in json.loads((root / FOLLOWED).read_text())
    assert removed_links(root) == {"https://src.example/Dark"}
    with pytest.raises(KeyError):
        remove_show(root, "Dark", trash)


def test_a_shows_folder_macos_blocks_fails_the_check(tmp_path):
    root = tmp_path / "shows"
    root.mkdir()
    (root / FOLLOWED).write_text("{}")
    root.chmod(0o000)
    try:
        with pytest.raises(OSError):
            check_shows([("p1", root)], ShowHealth(tmp_path / "m.db"), lambda url: True)
    finally:
        root.chmod(0o700)


def test_the_house_sets_how_many_failed_runs_make_an_alert(tmp_path):
    report = [job("backup", "Backup: settings", 2, "disk full"), job("p1-guide", "Guide: listings", 3, "boom")]
    c, _ = client(tmp_path, report, after=3)
    assert [a["id"] for a in c.get("/api/alerts").json()["alerts"]] == ["job:p1-guide"]
