from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from jobkit import Jobs

from mimir_tv import jobs as app_jobs
from mimir_tv.app import create_app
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
