"""What needs a person's attention, for the app's Alerts page (GET /api/alerts). Worked out when asked, so an alert
goes away by itself once the cause is fixed:

- a job that failed FAILING_AFTER times in a row (jobkit counts them), unless it is paused;
- the media folder mimir-tv cannot read and write (macOS privacy settings, a drive gone);
- a followed show whose sampled episodes all fail to play (the source moved or dropped them): the daily show check.

Signed links never appear in an alert (the same rule as the log).

The owner can dismiss alerts they have seen (POST /api/alerts/dismiss). A dismissed alert stays hidden while the same
problem lasts (same id, same start); once the problem is gone its dismissal is forgotten, so the next breakage shows."""

import re
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from mimir_tv.strm import followed
from mimir_tv.wizard import allowed

FAILING_AFTER = 2
SAMPLE = 3  # episodes played a show, from its first, middle and last files
SHOW_CHECK = "show-check"
LINK = re.compile(r"\S+://\S+")
PROBE = ".mimir-tv-check"


def plain(error: str) -> str:
    """A job's error as a person can act on it."""
    if "Operation not permitted" in error and "/Documents/" in error:
        return (
            "macOS is blocking mimir-tv from the media folder in Documents. On the server Mac: System Settings → "
            "Privacy & Security → Files and Folders → python3.12 → turn on Documents Folder."
        )
    if "Operation not permitted" in error and "/Volumes/" in error:
        return "macOS is blocking mimir-tv from the external drive (Privacy & Security → Files and Folders)."
    return LINK.sub("<link>", error)[:200]


def job_alerts(report: Iterable[dict], after: int = FAILING_AFTER) -> list[dict]:
    out = []
    for j in report:
        if j.get("paused") or (j.get("failures_in_a_row") or 0) < max(1, after):
            continue
        last = j.get("last") or {}
        out.append(
            {
                "id": f"job:{j['name']}",
                "kind": "job",
                "title": f"{j['description'].split(':')[0]} has failed {j['failures_in_a_row']} times in a row",
                "detail": plain(last.get("error") or ""),
                "since": j.get("last_ok") or "",
            }
        )
    return out


def media_alert(media_root: Path) -> dict | None:
    """None when mimir-tv can write and read back a small file in the media folder."""
    probe = media_root / PROBE
    try:
        probe.write_text("ok")
        probe.read_text()
        probe.unlink()
        return None
    except OSError as e:
        return {
            "id": "media",
            "kind": "setup",
            "title": "mimir-tv can't use the media folder",
            "detail": plain(f"{e.strerror}: {media_root}/"),
            "since": "",
        }


class ShowHealth:
    """The daily show check's last result for each followed show, in mimir-tv's database."""

    def __init__(self, db: Path):
        self.db = db
        with sqlite3.connect(db) as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS show_health (provider TEXT, show TEXT, checked INTEGER, failed INTEGER, "
                "at TEXT, failing_since TEXT, PRIMARY KEY (provider, show))"
            )

    def record(self, provider: str, show: str, checked: int, failed: int) -> str:
        """Keeps the result; returns "stopped" when the show stopped playing with this check, "back" when it plays
        again, else ""."""
        now = datetime.now(UTC).isoformat(timespec="seconds")
        dead = checked > 0 and failed == checked
        with sqlite3.connect(self.db) as c:
            row = c.execute(
                "SELECT failing_since FROM show_health WHERE provider = ? AND show = ?", (provider, show)
            ).fetchone()
            was = bool(row and row[0])
            since = (row[0] or now) if dead and row else (now if dead else "")
            c.execute(
                "INSERT OR REPLACE INTO show_health VALUES (?, ?, ?, ?, ?, ?)",
                (provider, show, checked, failed, now, since),
            )
        return "stopped" if dead and not was else "back" if was and not dead else ""

    def keep_only(self, provider: str, shows: set[str]) -> None:
        """Forgets shows no longer followed."""
        with sqlite3.connect(self.db) as c:
            for (show,) in c.execute("SELECT show FROM show_health WHERE provider = ?", (provider,)).fetchall():
                if show not in shows:
                    c.execute("DELETE FROM show_health WHERE provider = ? AND show = ?", (provider, show))

    def alerts(self) -> list[dict]:
        """A show that doesn't play; or, when another copy of it does (the same name, another section or "(2)"),
        the old copy, with an action that removes it (remove_copy)."""
        with sqlite3.connect(self.db) as c:
            rows = c.execute(
                "SELECT provider, show, checked, failed, failing_since FROM show_health ORDER BY show"
            ).fetchall()
        playing = {
            (p, base_name(s).lower()): s for p, s, checked, failed, since in rows if not since and failed < checked
        }
        out = []
        for provider, show, checked, _, since in rows:
            if not since:
                continue
            other = playing.get((provider, base_name(show).lower()))
            if other:
                out.append(
                    {
                        "id": f"copy:{provider}:{show}",
                        "kind": "copy",
                        "title": f"{base_name(show)} has two copies",
                        "detail": f"“{show}” no longer plays; “{other}” does. Remove the old copy to keep one.",
                        "since": since,
                        "action": "Remove Old Copy",
                    }
                )
                continue
            out.append(
                {
                    "id": f"show:{provider}:{show}",
                    "kind": "show",
                    "title": f"{show} doesn't play",
                    "detail": f"None of the {checked} episodes checked played: the source has moved or removed them.",
                    "since": since,
                }
            )
        return out

    def forget(self, provider: str, show: str) -> None:
        with sqlite3.connect(self.db) as c:
            c.execute("DELETE FROM show_health WHERE provider = ? AND show = ?", (provider, show))


def base_name(show: str) -> str:
    """A show's name without what tells two copies apart: "Dark (2)", "Dark (English TV shows)" -> "Dark"."""
    return re.sub(r"\s*\([^)]*\)$", "", show).strip()


class Dismissed:
    """Alerts the owner has seen and cleared, by id and the start of the problem, in mimir-tv's database."""

    def __init__(self, db: Path):
        self.db = db
        with sqlite3.connect(db) as c:
            c.execute("CREATE TABLE IF NOT EXISTS dismissed_alerts (id TEXT PRIMARY KEY, since TEXT)")

    def dismiss(self, alerts: list[dict], ids: set[str]) -> None:
        with sqlite3.connect(self.db) as c:
            c.executemany(
                "INSERT OR REPLACE INTO dismissed_alerts VALUES (?, ?)",
                [(a["id"], a["since"]) for a in alerts if a["id"] in ids],
            )

    def shown(self, alerts: list[dict]) -> list[dict]:
        """The alerts not dismissed; forgets dismissals whose problem is gone or has started again."""
        with sqlite3.connect(self.db) as c:
            seen = dict(c.execute("SELECT id, since FROM dismissed_alerts").fetchall())
            now = {a["id"]: a["since"] for a in alerts}
            stale = [i for i, since in seen.items() if now.get(i) != since]
            c.executemany("DELETE FROM dismissed_alerts WHERE id = ?", [(i,) for i in stale])
        return [a for a in alerts if a["id"] not in seen or a["id"] in stale]


class Dismiss(BaseModel):
    ids: list[str] = Field(max_length=200)


def sample(files: list[Path], n: int = SAMPLE) -> list[Path]:
    if len(files) <= n:
        return files
    return [files[0], files[len(files) // 2], files[-1]][:n]


def plays(url: str, http: httpx.Client) -> bool:
    """Whether a .strm line's link gives video: through the resolver, the first KB of the file or the playlist."""
    try:
        r = http.get(url, headers={"Range": "bytes=0-1023"})
        return r.status_code in (200, 206)
    except httpx.HTTPError:
        return False


def check_shows(
    providers: Iterable[tuple[str, Path]],
    health: ShowHealth,
    probe: Callable[[str], bool] | None = None,
    notify: Callable[[str, str], None] | None = None,
) -> int:
    """Plays a sample of each followed show's episodes; returns how many shows fail. providers: (id, shows folder).
    Reading the folders raises OSError when macOS blocks them (the job then fails, which is an alert too).
    notify(title, text): once when shows stop playing and once when they play again; never their names (a notice
    leaves the house: the push relay, a notice service)."""
    http = None
    if probe is None:
        http = httpx.Client(timeout=20, follow_redirects=True)
        probe = lambda url: plays(url, http)
    dead, changes = 0, {"stopped": 0, "back": 0, "": 0}
    try:
        for pid, root in providers:
            shows = followed(root)
            for show in shows:
                files = sorted((root / show).rglob("*.strm"))
                picked = sample(files)
                failed = sum(1 for f in picked if not probe(f.read_text().strip()))
                changes[health.record(pid, show, len(picked), failed)] += 1
                dead += bool(picked) and failed == len(picked)
            health.keep_only(pid, set(shows))
    finally:
        if http:
            http.close()
    if notify:
        shows = lambda n: f"{n} followed show{'s' if n != 1 else ''}"  # noqa: E731
        if changes["stopped"]:
            verb = "stopped" if changes["stopped"] != 1 else "has stopped"
            notify(f"mimir-tv: {shows(changes['stopped'])} {verb} playing", "Which ones: the app's Alerts.")
        if changes["back"]:
            verb = "play" if changes["back"] != 1 else "plays"
            notify(f"mimir-tv: {shows(changes['back'])} {verb} again", "Nothing to do.")
    return dead


class Act(BaseModel):
    id: str = Field(max_length=500)


def router(
    report: Callable[[], list[dict]],
    media_root: Path,
    health: ShowHealth,
    failing_after: Callable[[], int] = lambda: FAILING_AFTER,
    remove_copy: Callable[[str, str], None] | None = None,
) -> APIRouter:
    """failing_after: failed runs in a row before a job's alert (Settings: alert_after_failures). remove_copy(provider,
    show): takes a show's old copy out (its folder to the Trash; Jellyfin rescans), for a "copy" alert's action."""
    api = APIRouter()
    dismissed = Dismissed(health.db)

    def current() -> list[dict]:
        media = media_alert(media_root)
        return ([media] if media else []) + job_alerts(report(), failing_after()) + health.alerts()

    @api.get("/api/alerts")
    def alerts():
        return {"alerts": dismissed.shown(current())}

    @api.post("/api/alerts/dismiss", status_code=204)
    def dismiss(body: Dismiss):
        """Hides alerts the owner has seen, until their problem is fixed and comes back."""
        dismissed.dismiss(current(), set(body.ids))

    @api.post("/api/alerts/act", status_code=204, dependencies=[Depends(allowed)])
    def act(body: Act):
        """Does what an alert offers (its "action"): only for an alert that is there now, never for a made-up id."""
        alert = next((a for a in current() if a["id"] == body.id and a.get("action")), None)
        if alert is None or remove_copy is None:
            raise HTTPException(404, "That alert is gone or has nothing to do")
        _, provider, show = alert["id"].split(":", 2)
        try:
            remove_copy(provider, show)
        except (KeyError, OSError) as e:
            raise HTTPException(409, "The copy couldn't be removed") from e
        health.forget(provider, show)

    return api
