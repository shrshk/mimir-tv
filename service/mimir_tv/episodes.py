"""What each episode file is, so a moved episode can be found again (roadmap: stream shows that keep playing).

A source can move a season's files: a .strm keeps the link from the day it was written, so every episode of it stops
playing at once. write_show records each episode's key here (the show's page, the season, the number and title as
the source lists them), in <shows folder>/.episodes.db. When a link no longer plays, heal() reads the show's listing
again, finds the episode with the same key and returns its new link; the old link is kept as an alias of it, so the
next play goes straight there, until the hourly job writes the new link into the file.

The new link still comes from the source's own listing, so the resolver can't be pointed anywhere else."""

import re
import sqlite3
import threading
from pathlib import Path

from mimir_tv.catalog import Catalog, CatalogError

DB = ".episodes.db"
NAME = re.compile(r" S(\d+)E(\d+)(?: - |\.strm$)")
_locks: dict[Path, threading.Lock] = {}


def number(text: str) -> int | None:
    """The season or episode number in a title ("Season 9", "Episode 2. …", "Ep 3")."""
    m = re.search(r"(?:episode|ep|season|s)\s*\.?\s*(\d+)", text, re.IGNORECASE) or re.search(r"(\d+)", text)
    return int(m.group(1)) if m else None


def label(title: str) -> str:
    """An episode's title without its number ("Episode 2. Lies" -> "Lies")."""
    return re.sub(r"^(episode|ep)\s*\.?\s*\d+\s*[.:-]?\s*", "", title, flags=re.IGNORECASE)


def listing(cat: Catalog, show_url: str, ttl: int | None = None, fresh: bool = False) -> list[dict]:
    """A show's episodes as the source lists them, oldest first in each season: [{"season", "number", "title",
    "url"}]. "number" is the source's (its title's, else its place in the season), and may repeat."""
    items = cat.page(show_url, fresh=fresh, ttl=ttl)
    seasons = [i for i in items if i["kind"] == "folder"]
    groups = [
        (number(s["title"]) or n, cat.page(s["url"], fresh=fresh, ttl=ttl)) for n, s in enumerate(reversed(seasons), 1)
    ]
    loose = [i for i in items if i["kind"] == "video"]
    if loose:
        groups.append((1 if not seasons else 0, loose))
    out = []
    for season, episodes in groups:
        # Listings are newest first; without a number in the title, the oldest is episode 1.
        for pos, ep in enumerate(reversed([e for e in episodes if e["kind"] == "video"]), 1):
            out.append({"season": season, "number": number(ep["title"]) or pos, "title": ep["title"], "url": ep["url"]})
    return out


def file_number(path: Path) -> tuple[int, int] | None:
    """(season, episode) from a file write_show named ("Dark S01E02 - Lies.strm")."""
    m = NAME.search(path.name)
    return (int(m.group(1)), int(m.group(2))) if m else None


class Index:
    """The episode keys of one provider's shows folder."""

    def __init__(self, root: Path):
        self.path = root / DB
        self.lock = _locks.setdefault(self.path, threading.Lock())
        root.mkdir(parents=True, exist_ok=True)
        with self.lock, self.connect() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS episodes (url TEXT PRIMARY KEY, show TEXT, season INTEGER, "
                "number INTEGER, title TEXT)"
            )
            c.execute("CREATE TABLE IF NOT EXISTS moved (old TEXT PRIMARY KEY, new TEXT)")

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def record(self, show: str, episodes: list[dict]) -> None:
        with self.lock, self.connect() as c:
            c.executemany(
                "INSERT OR REPLACE INTO episodes VALUES (?, ?, ?, ?, ?)",
                [(e["url"], show, e["season"], e["number"], e["title"]) for e in episodes],
            )

    def key(self, url: str) -> dict | None:
        with self.lock, self.connect() as c:
            row = c.execute("SELECT show, season, number, title FROM episodes WHERE url = ?", (url,)).fetchone()
        return dict(zip(("show", "season", "number", "title"), row)) if row else None

    def moved_to(self, url: str) -> str | None:
        with self.lock, self.connect() as c:
            row = c.execute("SELECT new FROM moved WHERE old = ?", (url,)).fetchone()
        return row[0] if row else None

    def move(self, old: str, new: str) -> None:
        with self.lock, self.connect() as c:
            c.execute("INSERT OR REPLACE INTO moved VALUES (?, ?)", (old, new))
            c.execute("UPDATE moved SET new = ? WHERE new = ?", (new, old))  # moved again: one hop


def same(listed: list[dict], key: dict) -> str | None:
    """The link of the episode with key in a fresh listing: the same season and number, and the same title when the
    number repeats (or the same title alone, when the source renumbered it)."""
    by_number = [e for e in listed if e["season"] == key["season"] and e["number"] == key["number"]]
    if len(by_number) == 1:
        return by_number[0]["url"]
    titled = [e for e in (by_number or listed) if label(e["title"]).lower() == label(key["title"]).lower() != ""]
    return titled[0]["url"] if len(titled) == 1 else None


def heal(cat: Catalog, root: Path, url: str) -> str | None:
    """The episode's link now, when it moved: its show read again, the same episode found by its key. None when
    nothing is known of it, the show can't be read, or the episode is gone."""
    index = Index(root)
    key = index.key(url)
    if key is None:
        return None
    try:
        listed = listing(cat, key["show"], fresh=True)
    except CatalogError:
        return None
    index.record(key["show"], listed)
    new = same(listed, key)
    if new is None or new == url:
        return None
    index.move(url, new)
    return new
