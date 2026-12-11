"""Setting up Jellyfin and keeping secrets, for the Setup and Settings pages (wizard.py): Jellyfin's own first run
(creating the admin user), mimir-tv's API key, how Jellyfin makes video again (the Mac's video chip or its
processor), and owner-only secret files. Logins are kept in the vault (vault.py). Passwords are used, never written down here.
"""

import subprocess
from collections.abc import Callable

import httpx

FFMPEG = "/Applications/Jellyfin.app/Contents/MacOS/ffmpeg"  # Jellyfin's own
CLIENT = 'MediaBrowser Client="mimir-tv-setup", Device="setup", DeviceId="mimir-tv-setup", Version="1"'


def jellyfin_first_run(url: str, name: str, password: str, transport: httpx.BaseTransport | None = None) -> None:
    """Jellyfin's startup wizard, through its API: language, the admin user, remote access on, done."""
    with httpx.Client(base_url=url, timeout=30, transport=transport) as c:
        c.post(
            "/Startup/Configuration",
            json={"UICulture": "en-US", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"},
        ).raise_for_status()
        c.get("/Startup/User").raise_for_status()
        c.post("/Startup/User", json={"Name": name, "Password": password}).raise_for_status()
        c.post("/Startup/RemoteAccess", json={"EnableRemoteAccess": True}).raise_for_status()
        c.post("/Startup/Complete").raise_for_status()


class SignInRefused(Exception):
    pass


def chip_encodes(ffmpeg: str = FFMPEG, run: Callable = subprocess.run) -> bool:
    """Whether the Mac's video chip makes H.264 (VideoToolbox): a 1 s test picture through Jellyfin's own ffmpeg."""
    args = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30", "-t", "1"]
    try:
        done = run(
            [*args, "-c:v", "h264_videotoolbox", "-b:v", "8M", "-f", "null", "-"], capture_output=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def encoding(c: httpx.Client, chip: bool) -> None:
    """Jellyfin reads video with the Mac's chip (VideoToolbox) and makes it again with the chip or the processor.
    The chip: the iPhone's picture is made again every play (jf_routes.play_source) without heating the Mac, and a
    live channel played with it (2026-12-10). The processor takes any request: once, VideoToolbox refused a live
    channel Jellyfin asked for at its own low level and an unknown, so maximum, bitrate."""
    now = c.get("/System/Configuration/encoding").json()
    want = {"HardwareAccelerationType": "videotoolbox", "EnableHardwareEncoding": chip}
    if any(now.get(k) != v for k, v in want.items()):
        c.post("/System/Configuration/encoding", json=now | want).raise_for_status()


def jellyfin_key(
    url: str, name: str, password: str, transport: httpx.BaseTransport | None = None, chip: bool = False
) -> str:
    """Signs in as the admin once, creates the key "mimir-tv" and returns it; sets how video is made again."""
    with httpx.Client(base_url=url, timeout=30, headers={"Authorization": CLIENT}, transport=transport) as c:
        r = c.post("/Users/AuthenticateByName", json={"Username": name, "Pw": password})
        if r.status_code != 200:
            raise SignInRefused("Jellyfin refused that user name and password")
        c.headers["Authorization"] = f'{CLIENT}, Token="{r.json()["AccessToken"]}"'
        c.post("/Auth/Keys", params={"app": "mimir-tv"}).raise_for_status()
        keys = [k for k in c.get("/Auth/Keys").json()["Items"] if k.get("AppName") == "mimir-tv"]
        encoding(c, chip)
        return keys[-1]["AccessToken"]


def save_secret(path, value: str) -> None:
    """A secret in its own file, readable by this user only from the moment it exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(value + "\n")
