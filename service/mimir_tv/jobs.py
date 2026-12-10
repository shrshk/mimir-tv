"""mimir-tv's scheduled jobs, each run recorded with jobkit in mimir-tv's own database; the jobs page reads
GET /api/jobs."""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from jobkit import Jobs
from pydantic import BaseModel

from mimir_tv import grouping, mirror, onapps, recs, settings, wholphin
from mimir_tv.catalog import CatalogError, Catalogs, Job
from mimir_tv.catalog_routes import libraries, roots
from mimir_tv.jellyfin import Jellyfin, JellyfinError
from mimir_tv.strm import refresh_shows, show_posters
from mimir_tv.wizard import allowed

JOBS_PAGE = Path(__file__).parent / "static" / "jobs.html"
NEW_EPISODES = "new-episodes"
WHOLE_CATALOGUE = "whole-catalogue"
TRASH = Path.home() / ".Trash"  # where titles outside the whole catalogue's limit go (mirror.prune)
ON_MY_APPS = "on-my-apps"

# Jellyfin's search index (the Meilisearch plugin) re-reads the library on its own only after a full scan (nightly),
# so a job that wrote titles has it re-read a few minutes later: Jellyfin's scan of one library gives no sign when it
# is through, and is done well within this. One wait at a time; a re-read takes seconds.
REINDEX_AFTER = 300  # seconds
FAVOURITE_POSTERS = 20  # favourites without a picture looked up online a run
IDENTIFY = 10  # shows Jellyfin never matched, looked up online a run (per provider)
IDENTIFY_AGAIN = 30 * 86400  # a show that found no unique match is looked up again after this long
TRIED = ".identify-tried.json"  # in a provider's shows folder: show id -> when it was last looked up
REINDEX: dict = {"timer": None}


def identify_shows(jf: Jellyfin, library_id: str, root: Path, batch: int = IDENTIFY, now: float | None = None) -> int:
    """A few of a library's shows Jellyfin never matched to an online id, matched by a unique exact name
    (Jellyfin.identify); each is looked up at most once every IDENTIFY_AGAIN. Returns how many were matched."""
    now = time.time() if now is None else now
    f = root / TRIED
    tried = json.loads(f.read_text()) if f.exists() else {}
    try:
        shows = jf.unmatched_shows(library_id)
    except JellyfinError as e:  # never fails the run: new episodes are what it is for
        print("unmatched shows not read:", e)
        return 0
    due = [s for s in shows if s["Id"] not in tried or now - tried[s["Id"]] > IDENTIFY_AGAIN]
    due = sorted(due, key=lambda s: tried.get(s["Id"], 0))[:batch]  # never looked up first, then the longest ago
    matched = 0
    for show in due:
        tried[show["Id"]] = now
        try:
            matched += jf.identify(show)
        except JellyfinError as e:
            print("identify failed:", e)
    if due:
        f.write_text(json.dumps(tried))
    return matched


def reindex_soon(jf: Jellyfin) -> None:
    pending = REINDEX["timer"]
    if pending is not None and pending.is_alive():
        return

    def go():
        try:
            jf.reindex_search()
        except JellyfinError as e:
            print("search reindex failed:", e)

    REINDEX["timer"] = threading.Timer(REINDEX_AFTER, go)
    REINDEX["timer"].daemon = True
    REINDEX["timer"].start()


def define(jobs: Jobs) -> None:
    jobs.define(NEW_EPISODES, "New episodes: added shows into Jellyfin", "hourly")
    jobs.define(ON_MY_APPS, "On my apps: what is popular on the house's streaming apps, into Jellyfin", "daily")
    jobs.define(
        WHOLE_CATALOGUE, "Whole catalogue: every movie and show into Jellyfin, a batch of shows a run", "hourly"
    )


def new_episodes(jobs: Jobs, catalogs: Catalogs, jf: Jellyfin, media_root: Path, resolver: str) -> int:
    """New episodes of every provider's followed shows into their folders, then a scan so Jellyfin lists them."""
    with jobs.run(NEW_EPISODES) as run:
        found = pictures = identified = 0
        for entry, cat in catalogs.all():
            root = roots(media_root, entry["id"])["shows"]
            new = refresh_shows(cat, entry["id"], root, resolver)
            posters = show_posters(cat, root)  # a show added by hand without a picture: its listing's
            if new or posters:
                lib = next((x for x in jf.libraries() if x["Name"] == libraries(entry)["shows"]), None)
                if lib:
                    jf.scan(lib.get("ItemId"))
                    reindex_soon(jf)
            found += new
            pictures += posters
            lib = next((x for x in jf.libraries() if x["Name"] == libraries(entry)["shows"]), None)
            if lib and lib.get("ItemId"):
                identified += identify_shows(jf, lib["ItemId"], root)
        for item_id in jf.posterless_favourites()[:FAVOURITE_POSTERS]:  # then Jellyfin's online sources
            try:
                pictures += jf.fill_poster(item_id)
            except JellyfinError as e:
                print("poster failed:", e)
        run.summary = (
            f"{found} new episode{'s' if found != 1 else ''}"
            + (f", {pictures} posters" if pictures else "")
            + (f", {identified} shows matched" if identified else "")
        )
        return found


def whole_catalogue(
    jobs: Jobs, catalogs: Catalogs, jf: Jellyfin, media_root: Path, resolver: str, trash: Path = TRASH
) -> str:
    """Every provider that turned it on ("mirror": true in its settings entry): its whole catalogue into its
    Jellyfin libraries, a batch of shows a run (mirror.py), then a scan of the libraries that changed (made when
    missing)."""
    with jobs.run(WHOLE_CATALOGUE) as run:
        notes = []
        cfg = settings.load(catalogs.config)
        for entry, cat in catalogs.all():
            if not entry.get("mirror"):
                continue
            where, names = roots(media_root, entry["id"]), libraries(entry)
            mirror.follow_favourites(where["shows"], jf.favourite_show_paths())  # all their episodes from now
            langs, cap, movie_cap = (
                cfg["library_languages"],
                cfg["mirror_per_category"],
                cfg["mirror_movies_per_category"],
            )
            done = mirror.mirror(
                cat,
                entry["id"],
                where["shows"],
                where["movies"],
                resolver,
                languages=langs,
                per_category=cap,
                episodes=cfg["mirror_episodes"],
                movies_per_category=movie_cap,
                per_run=cfg["mirror_shows_per_run"],
                rewrite_days=cfg["mirror_rewrite_days"],
                posters=cfg["mirror_posters_per_run"],
            )
            removed = {"shows": 0, "movies": 0}
            if langs or cap or movie_cap:
                keep = {x["url"] for x in mirror.wanted(cat.everything(), langs, cap, movie_cap)}
                kept = jf.kept_paths()
                for kind in removed:
                    removed[kind] = mirror.prune(where[kind], keep, mirror.names_in(where[kind], kept), trash)
            have = {x["Name"]: x for x in jf.libraries()}
            touched = done["details"] or done["posters"]  # a changed .nfo or a new poster: Jellyfin reads them again
            for kind, jf_kind, wrote in (
                ("shows", "tvshows", done["shows"] or removed["shows"] or touched),
                ("movies", "movies", done["movies"] or removed["movies"] or touched),
            ):
                if not wrote:
                    continue
                if names[kind] in have:
                    jf.scan(have[names[kind]].get("ItemId"))
                else:
                    jf.create_library(names[kind], jf_kind, [str(where[kind])])
            waiting = mirror.left(cat, where["shows"], langs, cap)
            notes.append(
                f"{entry['name']}: {done['movies']} movies, {done['shows']} shows ({done['episodes']} episodes)"
                + (f", {done['failed']} failed" if done["failed"] else "")
                + (
                    f", {done['details']} details and {done['posters']} posters"
                    if done["details"] or done["posters"]
                    else ""
                )
                + (
                    f", {removed['movies']} movies and {removed['shows']} shows to the Trash"
                    if any(removed.values())
                    else ""
                )
                + (f", {waiting} shows waiting" if waiting else "")
            )
            if langs:  # the house's languages: Wholphin's rows and the collections follow them
                try:
                    if cfg["wholphin_rows"]:
                        notes.append("Wholphin home: " + wholphin.home(jf, names["shows"], names["movies"], cfg))
                    have = {x["Name"]: x.get("ItemId") for x in jf.libraries()}
                    if have.get(names["shows"]) and have.get(names["movies"]):
                        notes.append(
                            "Collections: " + grouping.group(jf, have[names["shows"]], have[names["movies"]], langs)
                        )
                except JellyfinError as e:  # the titles are in; the layout is tried again next run
                    notes.append(f"Wholphin home and collections not updated: {e}")
        if notes:  # every run: also catches what an earlier scan was still reading
            reindex_soon(jf)
        run.summary = "; ".join(notes) or "no provider has the whole catalogue turned on"
        return run.summary


def on_my_apps(jobs: Jobs, streaming, jf: Jellyfin, media_root: Path, base: str, cfg: dict | None = None) -> str:
    """The streaming apps' popular titles into the On my apps library (onapps.py), made when missing; how many and
    which languages come from Settings (Into Jellyfin)."""
    cfg = cfg or settings.DEFAULTS
    with jobs.run(ON_MY_APPS) as run:
        if not cfg["onapps"]:
            run.summary = "off (Settings, Into Jellyfin): titles already there go after two weeks"
            return run.summary
        if not streaming.ready:
            run.summary = "no TMDB token (Settings)"
            return run.summary
        root = media_root / "apps"
        langs = recs.codes(cfg["library_languages"])
        done = onapps.fill(
            streaming,
            root,
            base,
            per_app=cfg["onapps_per_app"],
            languages=langs or None,
            keep_days=cfg["onapps_keep_days"],
        )
        lib = next((x for x in jf.libraries() if x["Name"] == onapps.LIBRARY), None)
        if lib is None:
            jf.create_library(onapps.LIBRARY, "movies", [str(root)])
        elif done["new"] or done["removed"] or done["posters"]:
            jf.scan(lib.get("ItemId"))
            reindex_soon(jf)
        lists = onapps.playlists(streaming, jf, root)
        run.summary = (
            f"{done['titles']} titles ({done['new']} new, {done['removed']} removed), {lists} app lists updated"
        )
        return run.summary


def job_name(pid: str, job: Job) -> str:
    return f"{pid}-{job.key}"


def provider_jobs(jobs: Jobs, catalogs: Catalogs) -> list[tuple[str, Job]]:
    """Every provider's own jobs, defined and registered with jobkit (Run now on the jobs page runs them either way);
    a provider added since the last call gets its jobs here."""
    out = []
    for entry, cat in catalogs.all():
        for job in cat.jobs():
            name = job_name(entry["id"], job)
            jobs.define(name, f"{entry['name']}: {job.description}", job.schedule)
            jobs.register(name, lambda name=name, job=job: run_job(jobs, name, job))
            out.append((name, job))
    return out


class LanguageReruns:
    """When the house's languages change, the jobs that read them run again at once, one after another, in a
    thread: each provider's own that read them (Job.languages: its catalogue, say), then the whole catalogue into
    Jellyfin, then On my apps (it keeps to them too). A change while they run makes them run once more."""

    def __init__(self, jobs: Jobs, catalogs: Catalogs):
        self.jobs, self.catalogs = jobs, catalogs
        self.lock = threading.Lock()
        self.running, self.again = False, False

    def planned(self) -> list[tuple[str, Callable[[], None]]]:
        cfg = settings.load(self.catalogs.config)
        own = [
            (name, lambda name=name, job=job: run_job(self.jobs, name, job))
            for name, job in provider_jobs(self.jobs, self.catalogs)
            if job.languages
        ]
        core = [WHOLE_CATALOGUE] + ([ON_MY_APPS] if cfg["onapps"] else [])
        out = own + [(n, self.jobs.actions[n]) for n in core if n in self.jobs.actions]
        return [(n, run) for n, run in out if not self.jobs.paused(n)]

    def start(self) -> list[str]:
        """Starts them in the background; returns their names."""
        names = [n for n, _ in self.planned()]
        with self.lock:
            if self.running:
                self.again = True
                return names
            self.running = True
        threading.Thread(target=self.chain, daemon=True).start()
        return names

    def chain(self) -> None:
        while True:
            for _, run in self.planned():
                run()
            with self.lock:
                if not self.again:
                    self.running = False
                    return
                self.again = False


def run_job(jobs: Jobs, name: str, job: Job) -> None:
    """One run, recorded; a failure is recorded as failed by jobkit and tried again next round."""
    try:
        with jobs.run(name) as run:
            run.summary = job.run()
    except (CatalogError, httpx.HTTPError, sqlite3.Error, OSError) as e:
        print(f"{name} failed:", e)


class Pause(BaseModel):
    paused: bool = True


EVERY = re.compile(r"every (\d+) (hour|day)s?")
NIGHTLY = re.compile(r"(?:nightly|daily) at (\d{1,2}):(\d{2})")


def stamp(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def next_run(job: dict, now: datetime) -> str:
    """When a job should run next, from its schedule's words and its last start (ISO, this Mac's time zone), or ""
    when it has no clock of its own (paused, or after another job). An estimate: a job "checked hourly" starts at
    the first hourly check after it is due."""
    words = (job.get("schedule") or "").lower()
    if job.get("paused") or not words or "after" in words:
        return ""
    local = now.astimezone()
    if m := NIGHTLY.search(words):
        at = local.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        return (at if at > local else at + timedelta(days=1)).isoformat()
    m = EVERY.search(words)
    gap = (
        timedelta(**{f"{m[2]}s": int(m[1])})
        if m
        else timedelta(hours=1)
        if words.startswith("hourly")
        else timedelta(days=1)
        if words.startswith(("daily", "nightly"))
        else None
    )
    if gap is None:
        return ""
    last = stamp((job.get("last") or {}).get("started"))
    due = (last + gap).astimezone() if last else local
    return max(due, local).isoformat()


def described(job: dict, now: datetime) -> dict:
    """A job as the Jobs page shows it: jobkit's report, plus the last run's length and the next run."""
    last = job.get("last") or {}
    began, ended = stamp(last.get("started")), stamp(last.get("finished"))
    took = round((ended - began).total_seconds()) if began and ended and ended >= began else None
    return job | {"took_seconds": took, "next_run": next_run(job, now)}


def router(jobs: Jobs, on_demand: Callable[[], list[dict]] = list, done: Callable[[], list[dict]] = list) -> APIRouter:
    """on_demand, done: Find CC's searches running or waiting now, and the last ones that finished."""
    api = APIRouter()

    @api.get("/api/jobs")
    def all_jobs():
        now = datetime.now().astimezone()
        return {
            "app": "mimir-tv",
            "jobs": [described(j, now) for j in jobs.report()],
            "on_demand": {"name": "Find CC", "running": on_demand(), "finished": done()[:5]},
        }

    @api.post("/api/jobs/{name}/run", status_code=202, dependencies=[Depends(allowed)])
    def run_now(name: str):
        try:
            jobs.run_now(name)
        except LookupError as e:
            raise HTTPException(404, "no such job, or nothing to start") from e

    @api.post("/api/jobs/{name}/pause", status_code=204, dependencies=[Depends(allowed)])
    def pause(name: str, body: Pause):
        try:
            jobs.pause(name, body.paused)
        except LookupError as e:
            raise HTTPException(404, "no such job") from e

    @api.get("/jobs")
    def jobs_page():
        """mimir-tv's own Jobs page: jobkit's, with each run's length, the next run and Find CC's queue."""
        return FileResponse(JOBS_PAGE, headers={"Cache-Control": "no-cache"})

    return api
