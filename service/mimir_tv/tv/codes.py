"""A friend signs in their TV on their phone: POST /api/tv-code with the code Wholphin (or another Jellyfin app) shows
for Quick Connect, authorized as the friend. The mimir tv app's own TV screens and their sign-in are gone
(2026-12-20): Wholphin plays everything on the TV."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from mimir_tv import profiles
from mimir_tv.jellyfin import JellyfinError


class TvCode(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


def router(jf) -> APIRouter:
    api = APIRouter()

    @api.post("/api/tv-code")
    def tv_code(body: TvCode):
        """A friend signs in their TV's Jellyfin app on their phone: the code its Quick Connect shows."""
        if not profiles.friend():
            raise HTTPException(404)
        try:
            jf._call("POST", "/QuickConnect/Authorize", {"code": body.code})
        except JellyfinError as e:
            raise HTTPException(404, "No TV is showing that code. Check it, or start again on the TV.") from e
        return {"ok": True}

    return api
