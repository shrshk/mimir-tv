"""The catalogue's language collections, gone (2026-12-12). mimir-tv made one Jellyfin collection per language
("Telugu") holding one per kind ("Telugu TV serials", "Telugu movies"); Jellyfin then listed them as a library of
their own ("Collections") holding the same titles again, and offered it to friends. Wholphin's Home rows already
group the catalogue by language. Each run removes the collections mimir-tv made, by their names, for the house's
languages; a collection anyone else made stays."""

from mimir_tv.jellyfin import Jellyfin

KINDS = ["TV serials", "web series", "shows", "other shows", "movies"]  # "<language> <kind>", as they were named


def names(languages: list[str]) -> set[str]:
    return {n for lang in languages for n in [lang, *(f"{lang} {k}" for k in KINDS)]}


def ungroup(jf: Jellyfin, languages: list[str]) -> int:
    """Removes the language collections still there; how many. The titles stay: a collection only lists them."""
    found = jf._call("GET", "/Items", {"Recursive": "true", "IncludeItemTypes": "BoxSet", "userId": jf.user()})
    ours = names(languages)
    gone = [i["Id"] for i in (found or {}).get("Items", []) if i["Name"] in ours]
    for cid in gone:
        jf._call("DELETE", f"/Items/{cid}")
    return len(gone)
