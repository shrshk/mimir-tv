"""The play check: each day, the titles most likely to be played next are played for a few seconds with Apple's own
player on this Mac (avcheck.swift), by the link and the address the iPhone uses. A title that doesn't play fails the
run, so the app's alerts say so before anyone presses Play.

Why: 2026-12-08 an episode played on the Mac but not on the iPhone, and every check made with curl passed; the cause
(a playlist that declared 256 kbit/s for a 3.7 Mbit/s copy) showed only with Apple's player.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path

from mimir_tv.jellyfin import Jellyfin

PLAY_CHECK = "play-check"
TITLES = 3
SECONDS = 15
SOURCE = Path(__file__).with_name("avcheck.swift")


class PlayCheckFailed(Exception):
    """One or more titles didn't play: the run is recorded as failed (the app alerts after two)."""


class Player:
    """avcheck, built once from its source on this Mac (Xcode's swiftc) and again when the source changes."""

    def __init__(self, data: Path, run: Callable = subprocess.run):
        self.binary, self.run = data / "avcheck", run

    def built(self) -> Path:
        if not self.binary.exists() or self.binary.stat().st_mtime < SOURCE.stat().st_mtime:
            cmd = ["/usr/bin/xcrun", "swiftc", "-O", str(SOURCE), "-o", str(self.binary)]
            self.run(cmd, check=True, capture_output=True, timeout=600)
        return self.binary

    def play(self, url: str, seconds: int = SECONDS) -> tuple[bool, str]:
        """Whether the link played, and Apple's reason when it didn't."""
        try:
            out = self.run([str(self.built()), url, str(seconds)], capture_output=True, text=True, timeout=seconds + 60)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            return False, f"the check couldn't run ({type(e).__name__})"
        last = (out.stdout.strip().splitlines() or [""])[-1]
        if last.startswith("result ok"):
            return True, ""
        return False, last.removeprefix("result failed ").strip() or f"exit {out.returncode}"


def picks(jf: Jellyfin, titles: int = TITLES) -> list[str]:
    """Next up first, then what was being watched: the titles someone is most likely to press Play on."""
    found: list[str] = []
    for item in [*jf.next_up(titles), *jf.resume(titles)]:
        if item.get("Type") in ("Episode", "Movie") and item["Id"] not in found:
            found.append(item["Id"])
    return found[:titles]


def check(ids: list[str], base: str, player: Player, seconds: int = SECONDS) -> str:
    """Plays each by the iPhone's link (subs=1) at base, the address the phone uses. Raises PlayCheckFailed, its
    message the run's summary, when any didn't play."""
    if not ids:
        return "nothing to check: nothing is on Next up or Continue watching"
    failed = []
    for item_id in ids:
        ok, why = player.play(f"{base.rstrip('/')}/api/jf/play/{item_id}?subs=1", seconds)
        if not ok:
            failed.append(f"{item_id[:8]}: {why}")
    if failed:
        raise PlayCheckFailed(f"{len(failed)} of {len(ids)} didn't play on Apple's player: " + "; ".join(failed))
    return f"{len(ids)} of {len(ids)} played on Apple's player"
