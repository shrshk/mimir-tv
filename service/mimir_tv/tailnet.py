"""Who is calling over Tailscale: the Tailscale account behind a tailnet address, asked of this Mac's own Tailscale
(`tailscale whois`), so the house is a set of accounts, not "any tailnet address".

Why (2026-12-09): mimir-tv let any tailnet address in at the home door, the owner's side (Settings, the TV, the
assistant). A friend the server is shared with has a tailnet address too, so only the tailnet's access rules kept
them out. Now the home door asks who it is: the account this Mac is signed in to Tailscale with (the owner), or one
listed in Settings (house_tailscale_logins); anyone else at the home door over Tailscale is refused, whatever the
access rules say. Friends come in at their own door.

Answers are kept a few minutes per address (an address keeps its device; a device keeps its account). When
Tailscale can't be asked the answer is "not the house": refusing is the safe side, and a caller over Tailscale
means Tailscale is running.
"""

import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MAC_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
KEEP = 300  # seconds an answer is kept
KEEP_UNKNOWN = 30  # a failed or empty answer, shorter: a device just signed in is let in soon


@dataclass(frozen=True)
class Caller:
    user_id: str
    login: str
    tagged: bool


def cli() -> str:
    """This Mac's Tailscale command: the app's own binary, else `tailscale` on PATH (Homebrew, Linux)."""
    return MAC_APP if Path(MAC_APP).exists() else (shutil.which("tailscale") or "tailscale")


class Identity:
    def __init__(
        self,
        logins: Callable[[], list[str]] = list,
        run: Callable = subprocess.run,
        command: Callable[[], str] = cli,
        clock: Callable[[], float] = time.monotonic,
    ):
        """logins: the house's other Tailscale logins (Settings: house_tailscale_logins), besides the owner's."""
        self.logins, self.run, self.command, self.clock = logins, run, command, clock
        self.seen: dict[str, tuple[float, Caller | None]] = {}
        self.me: tuple[float, str] | None = None
        self.lock = threading.Lock()

    def ask(self, verb: str, *args: str) -> dict | None:
        """`tailscale <verb> --json <args>`: the flag goes before the arguments (Go's flags stop at the first one).
        TAILSCALE_BE_CLI: the Mac app's binary, run without a terminal (as from launchd), otherwise tries to open
        its window and prints no JSON."""
        try:
            out = self.run(
                [self.command(), verb, "--json", *args],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                env=os.environ | {"TAILSCALE_BE_CLI": "1"},
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        try:
            found = json.loads(out.stdout)
        except ValueError:
            return None
        return found if isinstance(found, dict) else None

    def owner(self) -> str:
        """The Tailscale account this Mac is signed in with ("" when Tailscale can't say)."""
        now = self.clock()
        with self.lock:
            if self.me and self.me[0] > now:
                return self.me[1]
        status = self.ask("status") or {}
        user = str((status.get("Self") or {}).get("UserID") or "")
        with self.lock:
            self.me = (now + (KEEP if user else KEEP_UNKNOWN), user)
        return user

    def caller(self, ip: str) -> Caller | None:
        now = self.clock()
        with self.lock:
            kept = self.seen.get(ip)
            if kept and kept[0] > now:
                return kept[1]
        found = self.ask("whois", ip) or {}
        profile, node = found.get("UserProfile") or {}, found.get("Node") or {}
        who = (
            Caller(str(profile["ID"]), str(profile.get("LoginName") or ""), bool(node.get("Tags")))
            if profile.get("ID")
            else None
        )
        with self.lock:
            if len(self.seen) > 1000:
                self.seen.clear()
            self.seen[ip] = (now + (KEEP if who else KEEP_UNKNOWN), who)
        return who

    def of_house(self, ip: str) -> bool:
        """Whether the tailnet address ip is one of the house's own devices: the owner's account (as this Mac's), or a
        login listed in Settings. A tagged device belongs to no person, so it isn't the house's."""
        who = self.caller(ip)
        if who is None or who.tagged:
            return False
        owner = self.owner()
        if owner and who.user_id == owner:
            return True
        listed = {x.strip().lower() for x in self.logins() if x.strip()}
        return bool(who.login) and who.login.lower() in listed
