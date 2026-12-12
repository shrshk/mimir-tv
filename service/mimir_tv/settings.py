"""Everything mimir-tv needs to know about this machine, in one file: ~/.config/mimir-tv/settings.json
(MIMIR_TV_CONFIG moves the folder; the Jellyfin API key and the TV's ADB key live there too).

Every setting is optional; MIMIR_TV_<NAME> in the environment overrides the file. See settings.example.json and
the README. The Setup and Settings pages write this file and show what works.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Setting:
    """One setting: its name in settings.json, its default, where it belongs, who sets it, and what it does.
    tier: "house" (the Settings page) or "advanced" (Settings > Advanced; tuning a house rarely needs)."""

    key: str
    default: object
    group: str
    tier: str
    text: str


SERVER, LANGUAGES, INTO, STREAMING, SUBTITLES, RECS, FRIENDS, DEVICES, PROVIDERS, BACKUPS, CHECKS = (
    "This Mac",
    "Languages",
    "What's in Jellyfin",
    "Streaming apps",
    "Subtitles",
    "Recommendations",
    "Friends",
    "TVs and phones",
    "Providers",
    "Backups",
    "Checks",
)
GROUPS = [LANGUAGES, INTO, STREAMING, SUBTITLES, RECS, DEVICES, PROVIDERS, FRIENDS, BACKUPS, CHECKS, SERVER]

# Every setting, in one place: a new one can't be added without its default, its group and its words. The Settings
# page and docs/settings.md are made from this list (markdown below).
SETTINGS = [
    # This Mac
    Setting(
        "host",
        "127.0.0.1",
        SERVER,
        "advanced",
        "0.0.0.0 to reach mimir-tv from other devices without an https front door.",
    ),
    Setting("port", 8723, SERVER, "advanced", "mimir-tv's port on this Mac."),
    Setting(
        "tailnet_port",
        8726,
        SERVER,
        "advanced",
        "Phones reach mimir-tv at https://<this Mac's Tailscale name>:<this port> (tailscale serve, tailnet only); a port of its own, as other apps may serve theirs on the same name.",
    ),
    Setting("jellyfin_url", "http://127.0.0.1:8096", SERVER, "house", "Where Jellyfin answers."),
    Setting(
        "media_root",
        "~/Documents/media",
        SERVER,
        "advanced",
        "The providers' .strm files: <id>/, <id>-movies/, <id>-live/.",
    ),
    Setting(
        "hosts",
        [],
        SERVER,
        "advanced",
        "Names this app is reached by besides addresses, .local and tailnet names, e.g. the one Caddy serves it under; the resolver's name counts too. Any other name is refused (DNS rebinding).",
    ),
    Setting(
        "resolver",
        "",
        SERVER,
        "advanced",
        "Where players reach the resolver (Jellyfin's .strm files): the address the phones and TVs use; http://127.0.0.1:<resolver_port> if empty.",
    ),
    Setting("resolver_port", 8724, SERVER, "advanced", "The resolver's port on this Mac."),
    # Friends
    Setting(
        "private_libraries",
        ["Stream Live", "On my apps"],
        FRIENDS,
        "house",
        "Libraries no friend ever gets: the gate on the friends' port hides even their posters. Add the house's own private ones.",
    ),
    Setting(
        "friends_address",
        "",
        FRIENDS,
        "house",
        "The friends' address (e.g. https://tv.home.example.com:8920) their invites point at.",
    ),
    Setting(
        "friends_jellyfin_address",
        "",
        FRIENDS,
        "house",
        "What friends type as the server in a Jellyfin app (e.g. https://jellyfin.home.example.com:8920): in their invite and on Sign in a TV. Empty: not shown.",
    ),
    Setting("app_link", "", FRIENDS, "house", "Where friends install the app (the TestFlight link)."),
    Setting("invite_days", 7, FRIENDS, "house", "How long a friend's invite works."),
    Setting("session_days", 90, FRIENDS, "house", "How long a friend stays signed in without opening mimir tv."),
    Setting(
        "tailscale_device",
        "",
        FRIENDS,
        "advanced",
        "This Mac's Tailscale device id, for share invites (with the Tailscale API token set in Settings > Friends; without it the owner shares the Mac by hand).",
    ),
    Setting(
        "house_tailscale_logins",
        [],
        FRIENDS,
        "house",
        "Tailscale logins of the house's other people, let in at the home door like the owner (the account this Mac is signed in with); any other Tailscale account there is refused.",
    ),
    # TVs and phones
    Setting("cast_hours", 6, DEVICES, "advanced", "Hours a cast's link stays open on the home network."),
    Setting(
        "tvs",
        [],
        DEVICES,
        "house",
        "The TVs: [{name, host, kind: android | fire}], the first is the default; pair each once on the Settings page.",
    ),
    Setting(
        "phone_app",
        "swiftfin",
        DEVICES,
        "house",
        "The Jellyfin app on the house's iPhones: swiftfin or streamyfin (▶ Jellyfin opens it).",
    ),
    Setting("tv_host", "", DEVICES, "advanced", "The older one-TV form of tvs, read as the first TV."),
    Setting(
        "kodi_url",
        "",
        DEVICES,
        "house",
        "Kodi on the TV, e.g. http://192.168.1.20:8080, with its password in kodi_password_file.",
    ),
    Setting(
        "kodi_password_file", "", DEVICES, "advanced", "vault:kodi (Settings saves it there) or an owner-only file."
    ),
    # Streaming apps (TMDB, its token in tmdb-token beside the Jellyfin key)
    Setting(
        "streaming_apps",
        "",
        STREAMING,
        "house",
        "The apps the house pays for, e.g. netflix,prime,peacock (keys in streaming.APPS); empty: every app.",
    ),
    Setting("streaming_region", "US", STREAMING, "house", "The country whose catalogues count."),
    Setting(
        "streaming_free_and_ads",
        True,
        STREAMING,
        "house",
        "Count an app's free and ad-supported titles, not only those in its subscription (renting and buying never count).",
    ),
    Setting(
        "trending_titles",
        20,
        STREAMING,
        "advanced",
        "Home's trending row: the week's top N, of which those on the house's apps show.",
    ),
    # Subtitles
    Setting(
        "cc_sources",
        ["yify", "opensubtitles"],
        SUBTITLES,
        "house",
        "Where Find CC looks for English subtitles (the one language it finds for now): yify (films, no account) and opensubtitles (films and episodes, with the key in Settings); none: Find CC off.",
    ),
    Setting(
        "cc_sound_pieces",
        6,
        SUBTITLES,
        "advanced",
        "Pieces of a film's sound pulled side by side for Find CC (a stream source sends each connection at its own pace).",
    ),
    # Languages
    Setting(
        "library_languages",
        [],
        LANGUAGES,
        "house",
        "The house's languages as the catalogue names them, in order (e.g. Telugu, Hindi, English; empty: every language). One list for everything: it keeps a provider's catalogue and the whole catalogue in Jellyfin to them, keeps On my apps and recommendations to titles first made in them, orders Wholphin's home rows, and picks Live TV's channel groups. Set in setup or Settings; a change runs the jobs that read it at once.",
    ),
    # What's in Jellyfin
    Setting(
        "mirror_per_category",
        0,
        INTO,
        "house",
        "The whole catalogue: the newest N titles of each category (0: all). Titles outside go to the Trash unless added by hand, watched or favourited.",
    ),
    Setting(
        "mirror_movies_per_category",
        None,
        INTO,
        "house",
        "Movies' own limit (0: all; empty: as mirror_per_category). Movies are cheap (one file each); shows take an hourly batch and episodes each.",
    ),
    Setting("mirror_episodes", 10, INTO, "house", "Each show's latest episodes kept."),
    Setting(
        "mirror_shows_per_run",
        100,
        INTO,
        "advanced",
        "Shows read from a provider each hourly run (page reads stay polite: the first pass over ~2,000 shows takes a day).",
    ),
    Setting("mirror_rewrite_days", 7, INTO, "advanced", "Days before a show's episode links are written again."),
    Setting(
        "mirror_posters_per_run",
        1200,
        INTO,
        "advanced",
        "Posters downloaded each run, about 20 a minute (the first pass over ~30,000 titles takes a day).",
    ),
    Setting(
        "live_groups",
        ["Sports"],
        LANGUAGES,
        "house",
        "Live TV's channel groups beyond the languages (a provider's groups by genre, such as sports, name no language).",
    ),
    Setting("onapps", True, INTO, "house", "On my apps: each streaming app's most popular titles in Jellyfin."),
    Setting("onapps_per_app", 3000, INTO, "house", "On my apps: titles per app."),
    Setting(
        "onapps_keep_days",
        14,
        INTO,
        "house",
        "On my apps: how long a title stays after it leaves an app's popular list.",
    ),
    Setting(
        "wholphin_rows",
        True,
        INTO,
        "house",
        "Wholphin's home rows, written to the user's Jellyfin profile when library_languages is set.",
    ),
    Setting("wholphin_channels", [], INTO, "house", "A Wholphin home row per TV channel named here (studios)."),
    # Providers
    Setting(
        "providers",
        [],
        PROVIDERS,
        "house",
        "The providers (Settings adds them): IPTV (m3u, xtream) or an installed plugin's kind. Their logins are in the vault, never here.",
    ),
    # Backups
    Setting(
        "backup_dir",
        "",
        BACKUPS,
        "house",
        "Nightly backup (3:30) of mimir-tv's and Jellyfin's settings, lists and watch history, into this folder (empty: off).",
    ),
    Setting("backup_keep", 7, BACKUPS, "house", "How many nightly backups are kept (the oldest go first)."),
    # Checks
    Setting("alert_after_failures", 2, CHECKS, "house", "Failed runs in a row before a job shows an alert."),
    Setting(
        "play_check_titles",
        3,
        CHECKS,
        "advanced",
        "Titles the daily play check plays (Next up first, then Continue watching).",
    ),
    Setting("play_check_seconds", 15, CHECKS, "advanced", "Seconds each of them plays in Apple's player."),
    Setting(
        "jellyfin_data",
        "~/Library/Application Support/jellyfin",
        BACKUPS,
        "advanced",
        "Where this Mac's Jellyfin keeps its data.",
    ),
    Setting(
        "offsite",
        "",
        BACKUPS,
        "house",
        "After each clean backup, the folder off-site with rclone: a remote path, e.g. backup:mimir-tv (a crypt remote; empty: off).",
    ),
    Setting("rclone_config", "", BACKUPS, "advanced", "rclone's config file (empty: rclone's own)."),
    Setting("rclone", "rclone", BACKUPS, "advanced", "The rclone command (a full path when launchd's PATH lacks it)."),
    # Recommendations
    Setting(
        "recs_avoid_genres",
        [],
        RECS,
        "house",
        "Recommendations everywhere (the page and an assistant) leave out these genres.",
    ),
]
DEFAULTS = {s.key: s.default for s in SETTINGS}


# Settings read where they are used, so a change applies with no restart: Settings > More settings edits these.
LIVE = {
    "invite_days", "session_days", "house_tailscale_logins", "onapps_keep_days", "streaming_free_and_ads",
    "trending_titles", "cc_sources", "cc_sound_pieces", "backup_keep", "mirror_shows_per_run",
    "mirror_rewrite_days", "mirror_posters_per_run", "cast_hours", "alert_after_failures", "play_check_titles",
    "play_check_seconds",
}  # fmt: skip
# The values a list setting may hold (None: any short text).
CHOICES = {"cc_sources": ["yify", "opensubtitles"], "house_tailscale_logins": None}
MOST = 100_000


def checked(changes: dict) -> dict:
    """changes to LIVE settings, each made the type of its default and within reason. ValueError (a setting or value
    out of reason) or TypeError (a value of the wrong kind) says what's wrong."""
    out = {}
    for key, value in changes.items():
        if key not in LIVE:
            raise ValueError(f"{key} isn't changed here")
        default = DEFAULTS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise TypeError(f"{key}: on or off")
            out[key] = value
        elif isinstance(default, (int, float)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= MOST:
                raise ValueError(f"{key}: a number from 1 to {MOST}")
            out[key] = type(default)(value)
        elif isinstance(default, list):
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value) or len(value) > 50:
                raise TypeError(f"{key}: a list of names")
            items = [x.strip() for x in value if x.strip()]
            allowed = CHOICES.get(key)
            if allowed is not None and any(x not in allowed for x in items):
                raise ValueError(f"{key}: only {', '.join(allowed)}")
            if any(len(x) > 200 for x in items):
                raise ValueError(f"{key}: a name is too long")
            out[key] = list(dict.fromkeys(items))
        else:  # a LIVE setting of a kind this form has no field for
            raise TypeError(f"{key} isn't changed here")
    return out


def markdown() -> str:
    """docs/settings.md: every setting by group, its default and what it does (python -m mimir_tv.settings)."""
    out = [
        "# Settings",
        "",
        "Made from settings.py (`python -m mimir_tv.settings > docs/settings.md`). Each is optional;",
        "MIMIR_TV_<NAME> in the environment overrides the file.",
        "",
    ]
    for group in GROUPS:
        rows = [s for s in SETTINGS if s.group == group]
        out += [f"## {group}", "", "| Setting | Default | Who | What it does |", "|---|---|---|---|"]
        out += [f"| `{s.key}` | `{json.dumps(s.default)}` | {s.tier} | {s.text} |" for s in rows] + [""]
    return "\n".join(out)


def config_dir() -> Path:
    return Path(os.environ.get("MIMIR_TV_CONFIG", Path.home() / ".config/mimir-tv"))


def tv_apk_path() -> Path:
    """Where the TV app's APK is kept for /tv/app.apk (android/ in this repo: its build is copied there)."""
    data = Path(os.environ.get("MIMIR_TV_DATA", Path.home() / "Library/Application Support/mimir-tv"))
    return data / "tv" / "mimir-tv.apk"


# Settings that no longer do anything, dropped on load so a house's older settings.json still starts: cast_door and
# cast_door_port (the friends' cast door for Chromecasts without Tailscale, removed 2026-12-09).
# onapps_languages and recs_languages: library_languages now; cc_languages: Find CC finds English only for now.
RETIRED = {"cast_door", "cast_door_port", "onapps_languages", "recs_languages", "cc_languages"}


def upgrade(found: dict) -> dict:
    """Older settings in today's names: mirror_languages and wholphin_home's languages became library_languages,
    wholphin_home's channels wholphin_channels (an empty wholphin_home: Wholphin's rows off)."""
    found = {k: v for k, v in found.items() if k not in RETIRED}
    langs = found.pop("mirror_languages", None)
    home = found.pop("wholphin_home", None)
    if home is not None:
        found.setdefault("wholphin_rows", bool(home))
        found.setdefault("wholphin_channels", home.get("channels", []))
    if "library_languages" not in found and (langs or (home or {}).get("languages")):
        found["library_languages"] = langs or home["languages"]
    return found


def load(config: Path | None = None) -> dict:
    config = config or config_dir()
    path = config / "settings.json"
    found = upgrade(json.loads(path.read_text()) if path.exists() else {})
    unknown = set(found) - set(DEFAULTS)
    if unknown:
        raise SystemExit(f"{path}: unknown settings {sorted(unknown)} (see settings.example.json)")
    out = DEFAULTS | found
    for name, default in DEFAULTS.items():
        env = os.environ.get(f"MIMIR_TV_{name.upper()}")
        if env is not None and isinstance(default, bool):
            out[name] = env.strip().lower() in ("1", "true", "yes", "on")
        elif env is not None and not isinstance(default, (list, dict)):
            out[name] = type(default)(env)
    if not out["tvs"] and out["tv_host"]:
        out["tvs"] = [{"name": "TV", "host": out["tv_host"], "kind": "android"}]
    for name in ("media_root", "kodi_password_file", "backup_dir", "jellyfin_data", "rclone_config"):
        out[name] = str(Path(out[name]).expanduser()) if out[name] and not out[name].startswith("vault:") else out[name]
    return out


def recs_rules(config: Path | None = None) -> dict:
    """The house's recommendation rules, read fresh (a change in Settings applies at once)."""
    cfg = load(config)
    return {"avoid_genres": cfg["recs_avoid_genres"], "languages": cfg["library_languages"]}


def default_tv(cfg: dict) -> str:
    """The default TV's address (the first one), or "" when there is none."""
    return cfg["tvs"][0]["host"] if cfg["tvs"] else ""


def save(changes: dict, config: Path | None = None) -> Path:
    """Merges changes into settings.json (only keys that differ from the defaults are kept)."""
    config = config or config_dir()
    config.mkdir(parents=True, exist_ok=True)
    path = config / "settings.json"
    current = upgrade(json.loads(path.read_text()) if path.exists() else {})
    merged = {k: v for k, v in (current | changes).items() if DEFAULTS.get(k) != v}
    path.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n")
    return path


def kodi_password(spec: str, vault=None) -> str:
    """Kodi's web password: from the vault ("vault:kodi") or an owner-only file; "" when there is none."""
    if spec.startswith("vault:"):
        found = vault.get(spec.removeprefix("vault:")) if vault else None
        return (found or {}).get("password", "")
    path = Path(spec) if spec else None
    return path.read_text().strip() if path and path.exists() else ""


if __name__ == "__main__":
    print(markdown())
