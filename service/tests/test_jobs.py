import time
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from jobkit import Jobs

from mimir_tv import jobs as app_jobs
from mimir_tv import settings
from mimir_tv.app import create_app
from mimir_tv.catalog import Job
from mimir_tv.jellyfin import Jellyfin

NOW = datetime(2026, 12, 9, 10, 15).astimezone()


def job(schedule: str, started: str | None = None, finished: str | None = None, paused: bool = False) -> dict:
    last = {"started": started, "finished": finished, "status": "ok"} if started else None
    return {"name": "x", "schedule": schedule, "paused": paused, "last": last}


def at(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).isoformat()


def test_the_next_run_follows_the_schedules_words_and_the_last_start():
    nxt = lambda j: app_jobs.next_run(j, NOW)
    assert nxt(job("hourly", at(-0.5))) == at(0.5)
    assert nxt(job("every 4 hours", at(-1))) == at(3)
    assert nxt(job("every 7 days (checked hourly)", at(-24))) == at(6 * 24)
    assert nxt(job("daily (checked hourly)", at(-30))) == NOW.isoformat()  # overdue: at the next check
    assert nxt(job("daily")) == NOW.isoformat()  # never run: due now
    tomorrow = (NOW + timedelta(days=1)).replace(hour=3, minute=30, second=0, microsecond=0)
    assert nxt(job("nightly at 3:30", at(-7))) == tomorrow.isoformat()  # 10:15 now: tomorrow's
    assert nxt(job("after each backup", at(-7))) == ""  # no clock of its own
    assert nxt(job("hourly", at(-0.5), paused=True)) == ""


def test_the_jobs_page_shows_each_runs_length_and_find_ccs_queue(tmp_path):
    jobs = Jobs(tmp_path / "mimir-tv.db", "mimir-tv")
    app_jobs.define(jobs)
    running = [{"id": "a" * 32, "title": "A Film", "state": "syncing", "message": "Fitting", "progress": 90}]
    finished = [{"id": "b" * 32, "title": f"T{i}", "state": "done", "message": "", "at": 1.0} for i in range(8)]
    api = app_jobs.router(jobs, lambda: running, lambda: finished)
    c = TestClient(create_app(Jellyfin("http://jf", "k"), tmp_path / "picks", api), client=("127.0.0.1", 5000))
    body = c.get("/api/jobs").json()
    assert body["on_demand"] == {"name": "Find CC", "running": running, "finished": finished[:5]}
    assert all("next_run" in j and "took_seconds" in j for j in body["jobs"])
    took = app_jobs.described(job("hourly", at(-1), at(-1 + 38 / 3600)), NOW)["took_seconds"]
    assert took == 38
    page = c.get("/jobs")
    assert page.status_code == 200 and "On demand" in page.text and "next about" in page.text


def test_a_change_of_languages_runs_the_jobs_that_read_them_one_after_another(tmp_path):
    ran = []

    class Cat:
        def jobs(self):
            return [
                Job("index", "names", "weekly", lambda: ran.append("index") or "ok", languages=True),
                Job("iptv", "lists", "every 4 hours", lambda: ran.append("iptv") or "ok", languages=True),
                Job("guide", "guide", "daily", lambda: ran.append("guide") or "ok"),  # reads no language
            ]

    class Cats:
        config = tmp_path

        def all(self):
            return [({"id": "tv1", "name": "TV"}, Cat())]

    jobs = Jobs(tmp_path / "mimir-tv.db", "mimir-tv")
    app_jobs.define(jobs)
    jobs.register(app_jobs.WHOLE_CATALOGUE, lambda: ran.append("whole"))
    jobs.register(app_jobs.ON_MY_APPS, lambda: ran.append("apps"))
    reruns = app_jobs.LanguageReruns(jobs, Cats())

    def done(n: int) -> list[str]:
        for _ in range(200):
            if len(ran) >= n and not reruns.running:
                break
            time.sleep(0.01)
        return ran

    assert reruns.start() == ["tv1-index", "tv1-iptv", "whole-catalogue", "on-my-apps"]
    assert done(4) == ["index", "iptv", "whole", "apps"]  # the provider's first: the catalogue reads them
    assert "on-my-apps" in [j["name"] for j in jobs.report()]
    ran.clear()
    settings.save({"onapps": False}, tmp_path)  # On my apps off
    jobs.pause(app_jobs.WHOLE_CATALOGUE, True)  # paused stays paused
    assert reruns.start() == ["tv1-index", "tv1-iptv"] and done(2) == ["index", "iptv"]


def test_shows_jellyfin_never_matched_are_looked_up_a_few_a_run_and_not_again_for_a_month(tmp_path):
    class Fake:
        def __init__(self):
            self.asked = []

        def unmatched_shows(self, library_id):
            return [{"Id": f"s{n}", "Name": f"Show {n}"} for n in range(5)]

        def identify(self, show):
            self.asked.append(show["Id"])
            return show["Id"] == "s1"

    jf = Fake()
    assert app_jobs.identify_shows(jf, "lib", tmp_path, batch=2, now=1000.0) == 1  # s1 matched
    assert app_jobs.identify_shows(jf, "lib", tmp_path, batch=2, now=2000.0) == 0  # the next two
    assert jf.asked == ["s0", "s1", "s2", "s3"]
    later = 1000.0 + app_jobs.IDENTIFY_AGAIN + 1
    app_jobs.identify_shows(jf, "lib", tmp_path, batch=2, now=later)
    assert jf.asked[4:] == ["s4", "s0"]  # the ones not looked up yet, then those due again
