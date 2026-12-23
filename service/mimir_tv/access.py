"""What macOS may block without an error: the media folder (for mimir-tv and for Jellyfin, which hold separate
permissions), the backup drive and the home network. An update of Python or Jellyfin can drop a permission; macOS then
holds the first open of a file until somebody clicks Allow on this Mac's screen, so a plain check would hang as well.

Each check looks in a thread of its own, one look at a time: a look that doesn't come back is the finding, and it comes
back by itself once access is allowed. Asking for the result never waits on the folder or the network."""

import errno
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from mimir_tv.jellyfin import Jellyfin, JellyfinError

STUCK_AFTER = 30  # seconds without an answer: blocked (a sleeping drive needs about ten to start)
AGAIN = 60  # seconds until a failed look is repeated; the second failure in a row is a problem
PROBE = ".mimir-tv-check"
# mimir-tv's name in macOS's privacy lists: its own app's when that started it (mac/launcher.c), else Python's.
IN_APP = bool(os.environ.get("MIMIR_TV_APP"))
LISTED_AS = "mimir-tv" if IN_APP else f"python{sys.version_info.major}.{sys.version_info.minor}"
PRIVACY = "On the server Mac: click Allow if macOS asks, or open System Settings → Privacy & Security → "


@dataclass
class Check:
    id: str
    look: Callable[[], str]  # what is wrong, "" for nothing; OSError counts as wrong; may never return
    title: str
    stuck: str  # what to do when it doesn't return
    every: float = 300
    # the state, changed only by Access.tick
    thread: threading.Thread | None = None
    started: float = 0
    found: list[str] = field(default_factory=list)
    due: float = 0
    failures: int = 0
    problem: str = ""
    since: str = ""


class Access:
    def __init__(self, checks: list[Check], notify: Callable[[str, str], None] | None = None):
        """notify(title, text): once when something is blocked and once when it works again; never a path or a name
        (a notice leaves the house)."""
        self.checks, self.notify = checks, notify

    def start(self) -> None:
        def go():
            while True:
                self.tick()
                time.sleep(2)

        threading.Thread(target=go, daemon=True, name="access").start()

    def tick(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for c in self.checks:
            if c.thread is None:
                if now >= c.due:
                    self._look(c, now)
            elif c.thread.is_alive():
                if now - c.started >= STUCK_AFTER:
                    self._set(c, c.stuck)
            else:
                wrong, c.thread = c.found[0], None
                c.failures = c.failures + 1 if wrong else 0
                c.due = now + (AGAIN if wrong and c.failures < 2 else c.every)
                if not wrong or c.failures >= 2:
                    self._set(c, wrong)

    def _look(self, c: Check, now: float) -> None:
        c.found = found = ["The check itself failed: see mimir-tv's log."]  # stays when look raises something else

        def go():
            try:
                found[0] = c.look()
            except OSError as e:
                found[0] = e.strerror or type(e).__name__

        c.started = now
        c.thread = threading.Thread(target=go, daemon=True, name=f"access-{c.id}")
        c.thread.start()

    def _set(self, c: Check, problem: str) -> None:
        before, c.problem = c.problem, problem
        if bool(before) == bool(problem):
            return
        c.since = datetime.now(UTC).isoformat(timespec="seconds") if problem else ""
        if self.notify:
            if problem:
                self.notify(f"mimir-tv: {c.title}", "What to do: the app's Alerts.")
            else:
                self.notify("mimir-tv: access works again", f"Fixed: {c.title}.")

    def ready(self, check_id: str, wait: float = 2) -> bool:
        """Whether a request may use what this check looks at: False while it is blocked or doesn't answer in `wait`
        seconds, so a request leaves it out instead of hanging."""
        c = next(c for c in self.checks if c.id == check_id)
        if c.problem:
            return False
        looking = c.thread
        if looking is not None:
            looking.join(max(0.0, wait - (time.monotonic() - c.started)))
            return not looking.is_alive()
        return True

    def alerts(self) -> list[dict]:
        return [
            {"id": c.id, "kind": "setup", "title": c.title, "detail": c.problem, "since": c.since}
            for c in self.checks
            if c.problem
        ]


def ask(checks: list[Check], wait: float = 6 * 3600) -> int:
    """`mimir-tv access`: looks at everything once, so macOS asks now, and prints what works; 1 when something doesn't
    within `wait` seconds."""
    for c in checks:
        c.thread = threading.Thread(target=lambda c=c: c.found.append(c.look()), daemon=True)
        c.thread.start()
    until = time.monotonic() + wait
    for c in checks:
        c.thread.join(max(0.0, until - time.monotonic()))
        print(f"{c.id}: {(c.found[0] or 'ok') if c.found else c.stuck}", flush=True)
    return int(any(c.found != [""] for c in checks))


def media(root: Path) -> Check:
    """mimir-tv can list the media folder, and write and read back a small file. The list matters: macOS lets an app
    use a file it made itself in a folder it blocks."""
    allow = f"{PRIVACY}Files & Folders → {LISTED_AS} → Documents Folder."

    def look() -> str:
        probe = root / PROBE
        try:
            os.listdir(root)
            probe.write_text("ok")
            probe.read_text()
            probe.unlink()
        except PermissionError as e:
            return f"macOS is blocking it. {allow}" if e.errno == errno.EPERM else "The folder's permissions refuse it."
        return ""

    return Check("media", look, "mimir-tv can't use the media folder", f"macOS is probably blocking it. {allow}")


def jellyfin_media(jf: Jellyfin, root: Path) -> Check:
    """Jellyfin can list the media folder. The request stays open while macOS holds Jellyfin, so a blocked Jellyfin has
    one request waiting, not one more each round."""
    allow = f"{PRIVACY}Files & Folders → Jellyfin → Documents Folder."

    def look() -> str:
        try:
            seen = jf.folders(str(root), timeout=3600)
        except JellyfinError:
            return f"Jellyfin isn't running, or it can't read the folder. {allow}"
        if not seen and any(p.is_dir() for p in root.iterdir()):  # refused: Jellyfin leaves out what it may not read
            return f"macOS is blocking it. {allow}"
        return ""

    return Check(
        "jellyfin-media", look, "Jellyfin can't use the media folder", f"macOS is probably blocking it. {allow}"
    )


def backup_drive(folder: Callable[[], str]) -> Check:
    """The backup folder can be listed. Every six hours only: a look wakes the drive."""
    allow = f"{PRIVACY}Files & Folders → {LISTED_AS} → Removable Volumes."

    def look() -> str:
        where = folder()
        if not where:
            return ""
        try:
            os.listdir(where)
        except FileNotFoundError:
            return "The drive isn't connected, or the backup folder is gone."
        except PermissionError:
            return f"macOS is blocking it. {allow}"
        return ""

    stuck = f"macOS is probably blocking it. {allow}"
    return Check("backup-drive", look, "mimir-tv can't use the backup drive", stuck, every=6 * 3600)


def gateway() -> str:
    """The home router's address, "" without a network."""
    out = subprocess.run(["/sbin/route", "-n", "get", "default"], capture_output=True, text=True, timeout=10).stdout
    found = re.search(r"gateway: ([\d.]+)\s", out)
    return found.group(1) if found else ""


def home_network(router: Callable[[], str] = gateway, connect: Callable[[str], int] | None = None) -> Check:
    """mimir-tv can reach the home network, asked of the router: a TV may be off. macOS answers a blocked app "no route
    to host"; a router that answers, even by refusing, was reached. No answer at all says nothing either way."""

    def knock(host: str) -> int:
        with socket.socket() as s:
            s.settimeout(5)
            return s.connect_ex((host, 80))

    def look() -> str:
        host = router()
        if host and (connect or knock)(host) == errno.EHOSTUNREACH:
            return f"macOS is probably blocking it, so the TVs can't be reached. {PRIVACY}Local Network → {LISTED_AS}."
        return ""

    return Check("home-network", look, "mimir-tv can't reach the home network", "The network check doesn't answer.")
