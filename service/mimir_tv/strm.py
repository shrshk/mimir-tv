"""A provider's shows as Jellyfin TV shows: one .strm file per episode, pointing at the resolver (which signs the
link when Jellyfin plays it). Laid out the way Jellyfin names shows: <Show>/Season NN/<Show> SNNENN - <title>.strm.

A .strm line is <resolver>/play?p=<provider id>&path=<link>; lines written before providers had ids have no p= and
are left as they are (the resolver reads them as the first provider's)."""

import json
import logging
import re
import shutil
from pathlib import Path
from urllib.parse import quote

import httpx

from mimir_tv import badges, episodes
from mimir_tv.catalog import Catalog, CatalogError

FOLLOWED = ".followed.json"  # shows added to Jellyfin (title: the show's page), checked for new episodes
MIRRORED = ".mirrored.json"  # what the whole catalogue wrote (mirror.py): {link: {"name": its folder, "at"}}
ADDED = ".added.json"  # movies added to Jellyfin by hand (folder names): the mirror's limit never removes them
REMOVED = ".removed.json"  # links the mirror never writes again (a wrong copy, taken out of Jellyfin)
LIST_FOR = 6 * 3600  # how old a show's listing may be when it is written
POSTER = "poster.jpg"  # a title's picture, next to its files: Jellyfin reads it on its next scan
POSTER_MAX = 3_000_000
log = logging.getLogger(__name__)


def play_line(resolver: str, pid: str, url: str, page: str = "") -> str:
    extra = f"&page={quote(page, safe='')}" if page else ""
    return f"{resolver}/play?p={quote(pid, safe='')}&path={quote(url, safe='')}{extra}\n"


def keep(target: Path, line: str, pid: str) -> bool:
    """The file already says this (or said it before providers had ids): left alone, since Jellyfin forgets what
    it knows about a changed file, and a TV play landing then finds nothing to play."""
    if not target.exists():
        return False
    return target.read_text() in (line, line.replace(f"p={quote(pid, safe='')}&", "", 1))


def safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', " ", name).strip().rstrip(".") or "Untitled"


def write_show(
    cat: Catalog, pid: str, show_url: str, title: str, root: Path, resolver: str, ttl: int = LIST_FOR
) -> dict[str, Path]:
    """Writes (or refreshes) a show's .strm files; returns each episode's file by its link. title is the show's
    folder; its episodes are named after the show without the folder's number ("Dark (2)": "Dark S01E01").

    - An episode already written under another name keeps its file: a renamed file is a new item to Jellyfin.
    - A file never takes another listed episode's place: when the source numbers two episodes the same, the later
      one gets the next free number in its season.
    - An episode whose link moved takes the file of the same number whose old link the source no longer lists, so
      Jellyfin keeps it as the same item (watched, resume point).
    Each episode's key goes into the folder's episode index (episodes.py), for a link that moves later."""
    show_dir = root / safe(title)
    show_name = re.sub(r" \(\d+\)$", "", safe(title))
    listed = episodes.listing(cat, show_url, ttl=ttl)
    files, renumbered = {}, 0
    for season in dict.fromkeys(e["season"] for e in listed):
        eps = [e for e in listed if e["season"] == season]
        folder = show_dir / f"Season {season:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        links = {quote(e["url"], safe="") for e in eps}
        there: dict[str, Path] = {}  # a listed episode's link (as its file has it) -> the file
        stale: dict[int, Path] = {}  # an episode number -> a file whose link is no longer listed
        for f in sorted(folder.glob("*.strm")):
            m = re.search(r"[?&]path=([^&\s]*)", f.read_text())
            if m and m.group(1) in links:
                there[m.group(1)] = f
            elif (at := episodes.file_number(f)) and at[0] == season:
                stale.setdefault(at[1], f)
        taken = {at[1] for f in there.values() if (at := episodes.file_number(f))}
        chosen: dict[str, int] = {}  # numbers for episodes without a file: the source's first, then repeats
        for e in eps:
            if quote(e["url"], safe="") not in there and e["number"] not in taken:
                chosen[e["url"]] = e["number"]
                taken.add(e["number"])
        for e in eps:
            if quote(e["url"], safe="") not in there and e["url"] not in chosen:
                n = e["number"] + 1
                while n in taken:
                    n += 1
                chosen[e["url"]], renumbered = n, renumbered + 1
                taken.add(n)
        for e in eps:
            target = there.get(quote(e["url"], safe=""))
            if target is None:
                n, label = chosen[e["url"]], episodes.label(e["title"])
                name = f"{show_name} S{season:02d}E{n:02d}" + (f" - {safe(label)}" if label else "")
                target = stale.pop(n, None) or folder / f"{name}.strm"
            line = play_line(resolver, pid, e["url"])
            if not keep(target, line, pid):
                target.write_text(line)
            files[e["url"]] = target
    episodes.Index(root).record(show_url, listed)
    if renumbered:
        log.info("%d episode(s) the source numbered twice took the next free number", renumbered)
    return files


def has_poster(folder: Path) -> bool:
    return (folder / POSTER).exists() or (folder / badges.ORIGINAL).exists()


def save_poster(folder: Path, url: str, http: httpx.Client) -> bool:
    """The picture at url as the title's poster (http or https, an image, at most POSTER_MAX bytes); whether it was
    saved. A folder that has one keeps it."""
    if not url.startswith(("http://", "https://")) or not folder.is_dir() or has_poster(folder):
        return False
    try:
        r = http.get(url)
    except httpx.HTTPError:
        return False  # tried again next time
    if (
        r.status_code != 200
        or not r.headers.get("content-type", "").startswith("image/")
        or len(r.content) > POSTER_MAX
    ):
        return False
    (folder / POSTER).write_bytes(r.content)
    return True


def show_poster(cat: Catalog, show_url: str, folder: Path, http: httpx.Client) -> bool:
    """A show added by hand gets its listing's picture when it has none (the whole catalogue's posters reach only
    the shows it lists); whether one was saved."""
    if has_poster(folder):
        return False
    try:
        items = cat.page(show_url, ttl=LIST_FOR)
    except CatalogError:
        return False
    thumb = next((i["thumb"] for i in items if i.get("thumb")), "")
    return save_poster(folder, thumb, http)


def followed(root: Path) -> dict[str, str]:
    """The shows followed in this folder. OSError when macOS blocks the folder: read, not exists(), which from
    Python 3.14 answers False there."""
    try:
        return json.loads((root / FOLLOWED).read_text())
    except FileNotFoundError:
        return {}


def show_folder(root: Path, title: str, show_url: str, cat: Catalog) -> str:
    """The show's folder, which is also its name in Jellyfin: the title, unless another show already uses that
    name, added by hand (the same show from another section) or written by the whole catalogue (the same title in
    another language); then the title with its section. Adding again, or adding a show the whole catalogue wrote,
    reuses its folder."""
    shows = followed(root)
    mirrored = json.loads((root / MIRRORED).read_text()) if (root / MIRRORED).exists() else {}
    key = cat.page_key(show_url)
    for name, url in [*shows.items(), *((r["name"], u) for u, r in mirrored.items())]:
        if cat.page_key(url) == key:
            return name
    name = safe(title)
    taken = {n.lower() for n in shows} | {r["name"].lower() for r in mirrored.values()}  # macOS: case is ignored
    if name.lower() not in taken:
        return name
    label = cat.section_of(show_url)
    other = safe(f"{title} ({label})") if label else ""
    n = 2
    while not other or other.lower() in taken:  # no label, or that one is taken too
        other, n = safe(f"{title} ({n})"), n + 1
    return other


def added(root: Path) -> list[str]:
    f = root / ADDED
    return json.loads(f.read_text()) if f.exists() else []


def removed(root: Path) -> set[str]:
    f = root / REMOVED
    return set(json.loads(f.read_text())) if f.exists() else set()


def remove_show(root: Path, title: str, trash: Path) -> None:
    """A followed show's copy taken out: its folder to trash (as "<title>", or "<title> 2"…), no longer followed,
    and its page never written again by the whole catalogue (REMOVED)."""
    shows = followed(root)
    url = shows.pop(title, None)
    if url is None:
        raise KeyError(title)
    src = root / safe(title)
    if src.exists():
        trash.mkdir(parents=True, exist_ok=True)
        dest, n = trash / safe(title), 2
        while dest.exists():
            dest, n = trash / f"{safe(title)} {n}", n + 1
        shutil.move(src, dest)
    (root / FOLLOWED).write_text(json.dumps(shows, indent=1, sort_keys=True))
    (root / REMOVED).write_text(json.dumps(sorted(removed(root) | {url}), indent=1))


def add(root: Path, name: str) -> None:
    names = sorted(set(added(root)) | {name})
    root.mkdir(parents=True, exist_ok=True)
    (root / ADDED).write_text(json.dumps(names, indent=1))


def follow(root: Path, title: str, show_url: str) -> None:
    shows = followed(root) | {title: show_url}
    root.mkdir(parents=True, exist_ok=True)
    (root / FOLLOWED).write_text(json.dumps(shows, indent=1, sort_keys=True))


def refresh_shows(cat: Catalog, pid: str, root: Path, resolver: str, ttl: int = 3000) -> int:
    """Writes episodes that appeared since a show was added; returns how many are new. A show the provider fails to
    list is skipped until the next round."""
    new = 0
    for title, url in followed(root).items():
        before = set((root / safe(title)).rglob("*.strm"))
        try:
            files = write_show(cat, pid, url, title, root, resolver, ttl)  # listings at most ttl seconds old
        except CatalogError:
            continue
        new += len(set(files.values()) - before)
    return new


def show_posters(cat: Catalog, root: Path, http: httpx.Client | None = None) -> int:
    """A poster for each show added by hand that has none (show_poster); how many were saved."""
    client = http or httpx.Client(timeout=20, follow_redirects=True)
    try:
        return sum(show_poster(cat, url, root / safe(title), client) for title, url in followed(root).items())
    finally:
        if http is None:
            client.close()


def write_movie(pid: str, url: str, title: str, root: Path, resolver: str, page: str = "") -> Path:
    """<root>/<Title (Year)>/<Title (Year)>.strm, the layout Jellyfin expects for a movie. page: the list it came
    from (a live channel's link expires; the resolver finds the fresh one there)."""
    folder = root / safe(title)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{safe(title)}.strm"
    line = play_line(resolver, pid, url, page)
    if not keep(target, line, pid):
        target.write_text(line)
    return target
