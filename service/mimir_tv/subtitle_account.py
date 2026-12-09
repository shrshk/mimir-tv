"""The house's OpenSubtitles account for CC's Find (subtitles.py): Settings › Subtitles.

The API key, and optionally the account's username and password (they lift the day's downloads from 5 to 20), are
kept in the vault (vault.py: encrypted in mimir-tv's database, its key in the Keychain), as the providers' logins are:
never in settings.json, a plain file, a backup or an answer. Settings learns only whether each is saved.
A change works at once: Find CC asks for the account at each search.
"""

import shutil
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from mimir_tv.subtitles import Finder, OpenSubtitles, Plain
from mimir_tv.vault import Vault

VAULT_NAME = "opensubtitles"


class SubtitleSettings(BaseModel):
    api_key: str = Field("", max_length=200)  # empty: keep the saved one
    username: str = Field("", max_length=200)  # empty: keep the saved login
    password: str = Field("", max_length=200)
    forget_login: bool = False  # back to the key alone


class Account:
    def __init__(self, vault: Vault, transport: httpx.BaseTransport | None = None):
        self.vault, self.transport = vault, transport
        self._client: tuple[tuple, OpenSubtitles] | None = None

    def saved(self) -> dict:
        return self.vault.get(VAULT_NAME) or {}

    def client(self) -> OpenSubtitles | None:
        """The account as saved now; the same client while it is unchanged, so its login is made once."""
        s = self.saved()
        if not s.get("api_key"):
            return None
        held = (s["api_key"], s.get("username", ""), s.get("password", ""))
        if not self._client or self._client[0] != held:
            self._client = (held, OpenSubtitles(*held, transport=self.transport))
        return self._client[1]

    def status(self) -> dict:
        """What Settings shows: whether a key and a login are saved (never them), and today's downloads left."""
        s, held = self.saved(), self._client
        now = (s.get("api_key", ""), s.get("username", ""), s.get("password", ""))
        return {
            "key": bool(s.get("api_key")),
            "login": bool(s.get("username")),
            # what the last download said, while the key and login are the ones it was made with
            "remaining": held[1].remaining if held and held[0] == now else None,
        }

    def save(self, body: SubtitleSettings) -> None:
        """Tried before it is kept: the key with a search (no download used), the login by signing in."""
        s = self.saved()
        key = body.api_key.strip() or s.get("api_key", "")
        if not key:
            raise Plain("Paste the API key from opensubtitles.com.")
        user, password = s.get("username", ""), s.get("password", "")
        if body.forget_login:
            user, password = "", ""
        if body.username.strip():
            user, password = body.username.strip(), body.password or (password if user == body.username.strip() else "")
            if not password:
                raise Plain("Type the account's password too.")
        OpenSubtitles(key, user, password, transport=self.transport).check()
        self.vault.put(VAULT_NAME, {"api_key": key} | ({"username": user, "password": password} if user else {}))

    def remove(self) -> None:
        self.vault.delete(VAULT_NAME)
        self._client = None

    def take_in(self, old: Path, trash: Path) -> bool:
        """A key kept by hand in a file (before Settings had this) goes into the vault once, and the file to the
        Trash. A key already in the vault stays; the file still goes."""
        if not old.is_file():
            return False
        key = old.read_text().strip()
        if key and not self.saved().get("api_key"):
            self.vault.put(VAULT_NAME, {"api_key": key})
        trash.mkdir(parents=True, exist_ok=True)
        to = trash / old.name
        if to.exists():
            to = trash / f"{old.name} {time.strftime('%Y-%m-%d %H.%M.%S')}"
        shutil.move(str(old), str(to))
        return True


def router(account: Account, finder: Finder, allowed: Callable) -> APIRouter:
    """Settings › Subtitles, for those who may change settings only (a friend never reaches it)."""
    change = APIRouter(dependencies=[Depends(allowed)])

    @change.get("/api/settings/subtitles")
    def shown():
        return account.status() | {"recent": finder.recent()}

    @change.put("/api/settings/subtitles")
    def saved(body: SubtitleSettings):
        try:
            account.save(body)
        except Plain as e:
            raise HTTPException(400, str(e)) from e
        return account.status()

    @change.delete("/api/settings/subtitles", status_code=204)
    def removed():
        account.remove()

    return change
