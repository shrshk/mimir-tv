"""My list is the user's Jellyfin favourites: one list for every Jellyfin app (jf_routes.py). Jellyfin keeps no date
for a favourite, so mimir-tv notes when it first saw each one, to show the newest first. That is all it keeps.

Picks from an assistant that are not in the library stay with the assistant (mimir-claw keeps its own list). A
provider's live channel on My list is its Live TV channel, a favourite (jf_routes.py); one with no Live TV channel is
in a Jellyfin playlist of its own (LIVE_LIST)."""

import sqlite3
import threading
import time
from pathlib import Path

from mimir_tv.profiles import who

LIVE_LIST = "Live channels"  # the providers' live channels on My list: a Jellyfin playlist, apart from the favourites
# Each profile's own rows (profiles.py; user '' is the owner, as before profiles).
FAVOURITES = (  # '' marks a look
    "CREATE TABLE IF NOT EXISTS favourites "
    "(user TEXT NOT NULL DEFAULT '', id TEXT NOT NULL, added REAL NOT NULL, PRIMARY KEY (user, id))"
)
# Shows taken off Continue watching: off Next up too (Jellyfin has no way to hide one) until an episode plays again.
DISMISSED = (
    "CREATE TABLE IF NOT EXISTS dismissed_shows "
    "(user TEXT NOT NULL DEFAULT '', id TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (user, id))"
)


def by_profile(db: sqlite3.Connection, table: str, schema: str) -> None:
    """A table from before profiles (no user column) becomes the owner's rows of the per-profile one."""
    cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
    if cols and "user" not in cols:
        db.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
        db.execute(schema)
        db.execute(f"INSERT INTO {table} SELECT '', * FROM {table}_old")
        db.execute(f"DROP TABLE {table}_old")
    else:
        db.execute(schema)


class ListDates:
    def __init__(self, db: Path):
        self.db = sqlite3.connect(db, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock, self.db:
            by_profile(self.db, "favourites", FAVOURITES)
            by_profile(self.db, "dismissed_shows", DISMISSED)
            self.db.execute("DROP TABLE IF EXISTS watchlist")  # My list's own titles, before it was favourites only

    def added(self, ids: dict[str, float]) -> dict[str, float]:
        """When each favourite went on My list. One made a favourite here is noted then (favourite()); one made in a
        Jellyfin app, when the list first sees it. ids: each favourite and the date to use if the list has never
        looked before (when it reached the library: the best guess for favourites made before this). Favourites
        since removed are forgotten (made again later, they count from then)."""
        me = who()
        with self.lock, self.db:
            known = dict(self.db.execute("SELECT id, added FROM favourites WHERE user = ?", (me,)).fetchall())
            first, now = "" not in known, time.time()
            out = {i: known.get(i, ids[i] if first else now) for i in ids}
            self.db.execute("DELETE FROM favourites WHERE user = ?", (me,))
            self.db.executemany(
                "INSERT INTO favourites VALUES (?, ?, ?)", [(me, i, t) for i, t in [("", 0), *out.items()]]
            )
        return out

    def dismiss_show(self, series_id: str, on: bool) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM dismissed_shows WHERE user = ? AND id = ?", (who(), series_id))
            if on:
                self.db.execute("INSERT INTO dismissed_shows VALUES (?, ?, ?)", (who(), series_id, time.time()))

    def dismissed_shows(self) -> set[str]:
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT id FROM dismissed_shows WHERE user = ?", (who(),))}

    def favourite(self, item_id: str, on: bool) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM favourites WHERE user = ? AND id = ?", (who(), item_id))
            if on:
                self.db.execute("INSERT INTO favourites VALUES (?, ?, ?)", (who(), item_id, time.time()))
