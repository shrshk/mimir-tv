"""Jellyfin's library API, the parts the Library page needs. Uses an API key in the standard Authorization header
(Jellyfin 10.11+ rejects the old X-Emby-Authorization header)."""

import re
import secrets
import time

import httpx

from mimir_tv.profiles import current

CLIENT = 'MediaBrowser Client="mimir-tv", Device="mimir-tv", Version="0.1"'


def on_tv(session: dict, host: str) -> bool:
    """A session from the TV at that address (any TV when no host is given): Jellyfin names where each one connects
    from."""
    return not host or (session.get("RemoteEndPoint") or "").split(":")[0] == host.split(":")[0]


class JellyfinError(Exception):
    pass


class JellyfinMissing(JellyfinError):
    """Jellyfin has no such item (it was removed)."""


class Jellyfin:
    def __init__(self, url: str, api_key: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(
            base_url=url,
            headers={
                "Authorization": f'MediaBrowser Client="mimir-tv", Device="mimir-tv", DeviceId="mimir-tv-air", '
                f'Version="0.1", Token="{api_key}"'
            },
            timeout=30,
            transport=transport,
        )
        # Video bytes, HLS playlists and images (raw) have their own connections: a player that walks away from a
        # stream can never leave the API calls waiting for one (2026-12-08: every request hung behind the iPhone's
        # HLS). A connection that is not free in 10 s is an error, not a wait.
        self.streams = httpx.Client(
            base_url=url,
            headers=self.http.headers,
            timeout=httpx.Timeout(30, pool=10),
            transport=transport,
        )
        self._user = ""
        self._views: dict[str, tuple[float, set[str], bool]] = {}  # a friend's libraries and Live TV, a few minutes
        self._seen: dict[tuple[str, str], tuple[float, bool]] = {}  # (friend, item) → may they, for a few minutes
        self._tokens: dict[str, tuple[float, dict | None]] = {}  # a client's token → its user, for a few minutes

    def _as(self) -> dict:
        """A signed-in friend's own token (profiles.py), so Jellyfin applies that user's access; else the API key."""
        p = current.get()
        return {"Authorization": f'{CLIENT}, DeviceId="{p.device}", Token="{p.token}"'} if p else {}

    def _named(self, params: dict | None) -> dict | None:
        """A friend's request always names them: Jellyfin applies a user's library limits and tags only when the
        request names the user (with only their token, /Items and search return every library)."""
        p = current.get()
        if not p or any(k.lower() == "userid" for k in (params or {})):
            return params
        return (params or {}) | {"userId": p.id}

    def _call(
        self, method: str, path: str, params: dict | None = None, body: dict | None = None, timeout: float | None = None
    ):
        extra = {"timeout": httpx.Timeout(timeout, pool=10)} if timeout else {}
        try:
            r = self.http.request(method, path, params=self._named(params), json=body, headers=self._as(), **extra)
        except httpx.HTTPError as e:
            raise JellyfinError(f"Jellyfin not reachable: {e}") from e
        if r.status_code >= 400:
            raise JellyfinError(f"Jellyfin said {r.status_code}: {r.text[:200]}")
        return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else None

    def libraries(self) -> list[dict]:
        return self._call("GET", "/Library/VirtualFolders")

    def folders(self, path: str, timeout: float) -> list[dict]:
        """The folders in a folder of this Mac, as Jellyfin itself sees them."""
        query = {"path": path, "includeDirectories": "true", "includeFiles": "false"}
        return self._call("GET", "/Environment/DirectoryContents", query, timeout=timeout) or []

    def create_library(self, name: str, kind: str, paths: list[str]) -> None:
        options = {"PathInfos": [{"Path": p} for p in paths]}
        params = {"name": name, "collectionType": kind, "refreshLibrary": "true"}
        self._call("POST", "/Library/VirtualFolders", params, {"LibraryOptions": options})

    def delete_library(self, name: str) -> None:
        self._call("DELETE", "/Library/VirtualFolders", {"name": name, "refreshLibrary": "true"})

    def rename_library(self, name: str, new_name: str) -> None:
        self._call(
            "POST", "/Library/VirtualFolders/Name", {"name": name, "newName": new_name, "refreshLibrary": "true"}
        )

    def add_path(self, library: str, path: str) -> None:
        body = {"Name": library, "PathInfo": {"Path": path}}
        self._call("POST", "/Library/VirtualFolders/Paths", {"refreshLibrary": "true"}, body)

    def remove_path(self, library: str, path: str) -> None:
        self._call("DELETE", "/Library/VirtualFolders/Paths", {"name": library, "path": path, "refreshLibrary": "true"})

    def scan(self, item_id: str | None = None) -> None:
        if item_id:
            params = {"Recursive": "true", "MetadataRefreshMode": "Default", "ImageRefreshMode": "Default"}
            self._call("POST", f"/Items/{item_id}/Refresh", params)
        else:
            self._call("POST", "/Library/Refresh")

    def reindex_search(self) -> None:
        """Jellyfin's search index (the Meilisearch plugin, when it is there) re-reads the library now. On its own it
        does so only after a full library scan, so a title added to one library is not found by search till then."""
        for t in self._call("GET", "/ScheduledTasks") or []:
            if str(t.get("Key", "")).startswith("task-meilisearch-reindex"):
                if t.get("State") != "Running":
                    self._call("POST", f"/ScheduledTasks/Running/{t['Id']}")
                return

    def scan_task(self) -> dict | None:
        """The library scan, when one is running: its progress in percent."""
        for t in self._call("GET", "/ScheduledTasks") or []:
            if t.get("Key") == "RefreshLibrary" or t.get("Name") == "Scan Media Library":
                if t.get("State") == "Running":
                    return {"progress": round(t.get("CurrentProgressPercentage") or 0, 1)}
        return None

    # Browsing, and the fallback player (the page never calls Jellyfin's API itself).
    FIELDS = "Overview,ProductionYear,RunTimeTicks,MediaSources,UserData,ChildCount,Path"

    def views(self) -> list[dict]:
        """The libraries this account has (a friend's only theirs; /Library/MediaFolders would list every one)."""
        return (self._call("GET", "/UserViews", {"userId": self.user()}) or {}).get("Items", [])

    def children(self, parent_id: str) -> list[dict]:
        params = {
            "ParentId": parent_id,
            "SortBy": "IsFolder,SortName",
            "SortOrder": "Descending,Ascending",
            "Fields": self.FIELDS,
            "Limit": "500",
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    # What search looks for, in the order its results show: movies and shows only (user, 2026-12-06: not a show's
    # episodes, collections or playlists; live channels have Live TV's own search). A Video is a film of a home
    # library (a family video), so it counts as a movie. Not folders: each live channel's .strm sits in one, a twin.
    SEARCHED = ("Movie", "Series", "Video")

    def search(self, q: str, limit: int = 200) -> list[dict]:
        """Items of every kind searched (SEARCHED) whose name Jellyfin matches: one Jellyfin search, which mimir-tv
        then sorts into Wholphin's rows. (A search a kind, as Wholphin does, was eight at once: with a slow search
        index they piled up until Jellyfin stopped answering.)"""
        params = {
            "SearchTerm": q,
            "Recursive": "true",
            "Limit": str(limit),
            "Fields": self.FIELDS,
            "IncludeItemTypes": ",".join(self.SEARCHED),
            "userId": self.user(),  # without a user Jellyfin leaves out Live TV's channels
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    def programmes(self, q: str, hours: int = 24, limit: int = 200) -> list[dict]:
        """The TV guide's programmes matching the search (loosely) that are on now or start within `hours`."""
        stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        params = {
            "userId": self.user(),
            "SearchTerm": q,
            "IncludeItemTypes": "LiveTvProgram",
            "Recursive": "true",
            "MinEndDate": stamp(time.time()),
            "MaxStartDate": stamp(time.time() + hours * 3600),
            "SortBy": "StartDate",
            "Limit": str(limit),
            "Fields": "ChannelInfo,Overview",
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    def all_channels(self) -> list[dict]:
        """Every Live TV channel, favourites first (as Jellyfin's apps list them), then by number."""
        params = {
            "userId": self.user(),
            "enableFavoriteSorting": "true",
            "limit": "20000",
            "enableImageTypes": "Primary",
        }
        return (self._call("GET", "/LiveTv/Channels", params) or {}).get("Items", [])

    def guide(self, channel_ids: list[str], start: float, end: float) -> list[dict]:
        """The guide's programmes on these channels between start and end (seconds), by start."""
        stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        params = {
            "userId": self.user(),
            "channelIds": ",".join(channel_ids),
            "minEndDate": stamp(start),
            "maxStartDate": stamp(end),
            "SortBy": "StartDate",
            "limit": "3000",
        }
        return (self._call("GET", "/LiveTv/Programs", params) or {}).get("Items", [])

    def tuner_urls(self) -> list[str]:
        """The M3U playlists Live TV's tuners read."""
        found = (self._call("GET", "/System/Configuration/livetv") or {}).get("TunerHosts", [])
        return [t["Url"] for t in found if t.get("Type") == "m3u" and t.get("Url")]

    def airing(self, kind: str = "", limit: int = 40) -> list[dict]:
        """The guide's programmes on now; kind: isSports, isNews, isKids or isMovie, or "" for all. (Not Jellyfin's
        Recommended: five times slower for the same programmes.)"""
        params = {"userId": self.user(), "isAiring": "true", "limit": str(limit), "Fields": "ChannelInfo,Overview"}
        if kind:
            params[kind] = "true"
        return (self._call("GET", "/LiveTv/Programs", params) or {}).get("Items", [])

    def people(self, q: str, limit: int = 20) -> list[dict]:
        """People (cast and crew) whose name matches the search, as Jellyfin's search matches: loosely."""
        params = {"searchTerm": q, "limit": str(limit), "userId": self.user()}
        return (self._call("GET", "/Persons", params) or {}).get("Items", [])

    TITLES = "Movie,Series"

    def titles_with(self, person_id: str, limit: int = 200) -> list[dict]:
        """The movies and shows a person is in, newest first."""
        params = {
            "PersonIds": person_id,
            "Recursive": "true",
            "IncludeItemTypes": self.TITLES,
            "SortBy": "ProductionYear,SortName",
            "SortOrder": "Descending,Ascending",
            "Limit": str(limit),
            "Fields": self.FIELDS,
            "userId": self.user(),
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    def count_with(self, person_id: str) -> int:
        params = {"PersonIds": person_id, "Recursive": "true", "IncludeItemTypes": self.TITLES, "Limit": "0"}
        return (self._call("GET", "/Items", params | {"userId": self.user()}) or {}).get("TotalRecordCount", 0)

    # A live channel's stream as HLS with H.264/AAC in .ts: what Safari, the iPhone app and a Chromecast all play.
    PROBE_WAIT = 5  # seconds play waits for Jellyfin to read a stream film's details

    LIVE_PROFILE = {
        "MaxStreamingBitrate": 8000000,
        "DirectPlayProfiles": [],
        "TranscodingProfiles": [
            {
                "Container": "ts",
                "Type": "Video",
                "VideoCodec": "h264",
                "AudioCodec": "aac",
                "Protocol": "hls",
                "Context": "Streaming",
                "MaxAudioChannels": "2",
                "BreakOnNonKeyFrames": True,
            }
        ],
    }

    def live_stream(self, item_id: str) -> str:
        """A live channel's HLS link (Jellyfin's path and query, its API key in it): Jellyfin opens the tuner's
        stream for it, and closes it when nobody plays it."""
        params = {"userId": self.user(), "AutoOpenLiveStream": "true", "MaxStreamingBitrate": "8000000"}
        body = {"DeviceProfile": self.LIVE_PROFILE, "EnableDirectPlay": False, "EnableDirectStream": False}
        found = self._call("POST", f"/Items/{item_id}/PlaybackInfo", params, body) or {}
        url = ((found.get("MediaSources") or [{}])[0]).get("TranscodingUrl")
        if not url:
            raise JellyfinError("Jellyfin opened no stream for the channel")
        return url

    def probe(self, item_id: str) -> None:
        """Has Jellyfin read a video's streams and length, which it keeps. It never reads a .strm's link by itself, and
        without a length its HLS is a live (EVENT) playlist that players cannot seek. Jellyfin sometimes never answers
        (2026-12-20), and the phone's player gives up on a link after about 30 s, so this waits PROBE_WAIT at most."""
        self._call("POST", f"/Items/{item_id}/PlaybackInfo", {"userId": self.user()}, {}, timeout=self.PROBE_WAIT)

    def libraries_of(self, item_id: str) -> list[tuple[str, str]]:
        """An item's libraries (id, name), read as the owner: Jellyfin names an item's library among its ancestors
        only when asked for a user who has it. [] for an item in no library (a person). Raises JellyfinError."""
        t = current.set(None)
        try:
            ancestors = self._call("GET", f"/Items/{item_id}/Ancestors", {"userId": self.user()}) or []
        finally:
            current.reset(t)
        return [(a["Id"], a.get("Name") or "") for a in ancestors if a.get("Type") == "CollectionFolder"]

    def _owner(self, method: str, path: str, params: dict | None = None):
        """A call as the owner (the API key), even inside a friend's request."""
        t = current.set(None)
        try:
            return self._call(method, path, params) or {}
        finally:
            current.reset(t)

    def visible(self, item_id: str) -> bool:
        """Whether the signed-in friend may reach this item (the owner may reach everything). Jellyfin applies a
        user's libraries to lists and search but not to a lookup or a stream by id, so this checks the item's own
        libraries against the friend's. Anything that can't be checked counts as no."""
        p = current.get()
        if not p or not p.friend:  # the owner, or a house profile at the home door
            return True
        now = time.monotonic()
        hit = self._seen.get((p.id, item_id))
        if hit and hit[0] > now:
            return hit[1]
        try:
            rules = self._views.get(p.id)
            if not rules or rules[0] < now:
                found = (self._call("GET", "/UserViews", {"userId": p.id}) or {}).get("Items", [])
                live = bool(((self._call("GET", f"/Users/{p.id}") or {}).get("Policy") or {}).get("EnableLiveTvAccess"))
                rules = self._views[p.id] = (now + 300, {v["Id"] for v in found}, live)
            try:
                libs = self.libraries_of(item_id)
            except JellyfinError as e:
                # No item has this id: an open live stream's own (its MediaSourceId), which only Live TV opens.
                ok = rules[2] and "said 404" in str(e)
            else:
                # A live channel or programme is in no library: Live TV's own switch (the owner's pick) decides.
                ok = all(lib in rules[1] for lib, _ in libs) and (bool(libs) or rules[2] or not self._live(item_id))
        except JellyfinError:
            ok = False
        self._seen[(p.id, item_id)] = (now + 300, ok)
        return ok

    def _live(self, item_id: str) -> bool:
        """Whether an item is Live TV's (a channel, or a programme in its guide), read as the owner."""
        t = current.set(None)
        try:
            items = (self._call("GET", "/Items", {"Ids": item_id, "userId": self.user()}) or {}).get("Items", [])
        finally:
            current.reset(t)
        return any(i.get("Type") in ("TvChannel", "LiveTvProgram", "Program") for i in items)

    def who_is(self, token: str) -> dict | None:
        """The Jellyfin user a client's token belongs to (None: no token, or not a valid one)."""
        if not token:
            return None
        now = time.monotonic()
        hit = self._tokens.get(token)
        if hit and hit[0] > now:
            return hit[1]
        try:
            r = self.http.get(
                "/Users/Me", headers={"Authorization": f'{CLIENT}, DeviceId="mimir-tv-gate", Token="{token}"'}
            )
            user = r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None  # not remembered: asked again next time
        self._tokens[token] = (now + 300, user)
        return user

    def in_library(self, item_id: str, names: set[str]) -> bool:
        """Whether an item is in one of these libraries (by name). Anything that can't be checked counts as yes."""
        if not names:
            return False
        try:
            return any(name in names for _, name in self.libraries_of(item_id))
        except JellyfinError:
            return True

    def item(self, item_id: str) -> dict:
        if not self.visible(item_id):
            raise JellyfinMissing("no such item")
        items = (self._call("GET", "/Items", {"Ids": item_id, "Fields": self.FIELDS}) or {}).get("Items", [])
        if not items:
            raise JellyfinMissing("no such item")
        return items[0]

    DETAIL_FIELDS = FIELDS + ",Genres,People,OfficialRating,CommunityRating,ProviderIds"

    def details(self, item_id: str) -> dict:
        """One title with what its page shows: genres, cast and crew, ratings, and where it was left."""
        params = {"Ids": item_id, "Fields": self.DETAIL_FIELDS, "userId": self.user()}
        items = (self._call("GET", "/Items", params) or {}).get("Items", [])
        if not items:
            raise JellyfinMissing("no such item")
        return items[0]

    def similar(self, item_id: str, limit: int = 12) -> list[dict]:
        """The library's titles like this one, by Jellyfin's own measure (genres, people, tags)."""
        params = {"userId": self.user(), "Limit": str(limit), "Fields": self.FIELDS}
        return (self._call("GET", f"/Items/{item_id}/Similar", params) or {}).get("Items", [])

    def raw(self, path: str, params: dict, headers: dict) -> httpx.Response:
        """A streamed passthrough (video bytes, HLS playlists, images); the caller closes it."""
        try:
            req = self.streams.build_request("GET", path, params=params, headers=headers | self._as())
            return self.streams.send(req, stream=True)
        except httpx.HTTPError as e:
            raise JellyfinError(f"Jellyfin not reachable: {e}") from e

    def subtitle_events(self, item_id: str, source_id: str, index: int) -> list[dict]:
        """A subtitle track's lines with their times (Jellyfin's Stream.js): read as the signed-in friend, if any."""
        path = f"/Videos/{item_id}/{source_id}/Subtitles/{index}/0/Stream.js"
        try:
            r = self.http.get(path, headers=self._as(), timeout=20)
        except httpx.HTTPError as e:
            raise JellyfinError(f"Jellyfin not reachable: {e}") from e
        if r.status_code >= 400:
            raise JellyfinError(f"Jellyfin said {r.status_code}: {r.text[:200]}")
        return r.json().get("TrackEvents") or []

    # Jellyfin plays everything: on the TV through its TV app (which keeps track of what was watched).
    def authenticate(self, name: str, password: str) -> tuple[dict, str, str] | None:
        """Signs a Jellyfin user in (a friend's own name and password): (the user, their token, the device id the
        token belongs to), or None when the name or password is wrong. Each sign-in is its own device, so signing
        in again elsewhere doesn't end the first."""
        device = "mimir-tv-" + secrets.token_hex(8)
        try:
            r = self.http.post(
                "/Users/AuthenticateByName",
                json={"Username": name, "Pw": password},
                headers={"Authorization": f'{CLIENT}, DeviceId="{device}"'},
            )
        except httpx.HTTPError as e:
            raise JellyfinError(f"Jellyfin not reachable: {e}") from e
        if r.status_code in (400, 401, 403):
            return None
        if r.status_code >= 400:
            raise JellyfinError(f"Jellyfin said {r.status_code}: {r.text[:200]}")
        d = r.json()
        return d["User"], d["AccessToken"], device

    def sign_out(self, token: str, device: str) -> None:
        """Ends a sign-in's Jellyfin token (best effort: the session is gone here either way)."""
        try:
            self.http.post(
                "/Sessions/Logout", headers={"Authorization": f'{CLIENT}, DeviceId="{device}", Token="{token}"'}
            )
        except httpx.HTTPError:
            pass

    def sign_in_as(self, user_id: str, name: str) -> tuple[dict, str, str] | None:
        """A new sign-in for a friend's account with no password typed: a fresh random one goes on the account (nobody
        sees it; sessions already signed in stay signed in), then it signs in with it."""
        password = secrets.token_urlsafe(24)
        t = current.set(None)
        try:
            self._call("POST", "/Users/Password", {"userId": user_id}, {"NewPw": password})
        finally:
            current.reset(t)
        return self.authenticate(name, password)

    def user_as_owner(self) -> str:
        """The owner's account (the first administrator), whoever the request runs as."""
        t = current.set(None)
        try:
            return self.user()
        finally:
            current.reset(t)

    def accounts(self) -> list[dict]:
        """Every Jellyfin user (names, policies, whether each has a password), read as the owner."""
        return self._owner("GET", "/Users") or []

    def user(self) -> str:
        """The account a request runs as: a signed-in friend (profiles.py), else the first administrator, the owner
        (the account the TV app signs in with)."""
        p = current.get()
        if p:
            return p.id
        if not self._user:
            users = self._call("GET", "/Users") or []
            admin = next((u for u in users if (u.get("Policy") or {}).get("IsAdministrator")), None)
            if not admin:
                raise JellyfinError("Jellyfin has no administrator")
            self._user = admin["Id"]
        return self._user

    def resume(self, limit: int = 20) -> list[dict]:
        """Started and not finished (Continue watching), most recent first."""
        params = {"userId": self.user(), "Limit": str(limit), "Fields": self.FIELDS, "MediaTypes": "Video"}
        return (self._call("GET", "/UserItems/Resume", params) or {}).get("Items", [])

    def seasons(self, series_id: str) -> list[dict]:
        params = {"userId": self.user()}
        return (self._call("GET", f"/Shows/{series_id}/Seasons", params) or {}).get("Items", [])

    def episodes(self, series_id: str) -> list[dict]:
        """Every episode of a show in order, each with the user's watch state."""
        params = {"userId": self.user(), "Fields": self.FIELDS + ",DateCreated"}
        return (self._call("GET", f"/Shows/{series_id}/Episodes", params) or {}).get("Items", [])

    def next_of(self, series_id: str) -> dict | None:
        """The show's next episode to watch (Jellyfin's Next up for this show), or None."""
        params = {"userId": self.user(), "seriesId": series_id, "limit": "1", "Fields": self.FIELDS}
        found = (self._call("GET", "/Shows/NextUp", params) or {}).get("Items", [])
        return found[0] if found else None

    def next_up(self, limit: int = 20) -> list[dict]:
        """The next episode of each show being watched."""
        params = {"userId": self.user(), "Limit": str(limit), "Fields": self.FIELDS}
        return (self._call("GET", "/Shows/NextUp", params) or {}).get("Items", [])

    def watched_titles(self) -> set[str]:
        """Movies played, and shows with a played episode, by lower-case title (recommendations leave them out)."""
        params = {
            "userId": self.user(),
            "Recursive": "true",
            "Filters": "IsPlayed",
            "IncludeItemTypes": "Movie,Episode",
            "Fields": "SeriesName",
            "Limit": "2000",
        }
        items = (self._call("GET", "/Items", params) or {}).get("Items", [])
        return {(i.get("SeriesName") or i.get("Name") or "").lower() for i in items} - {""}

    # Live TV (IPTV providers, M2): Jellyfin reads mimir-tv's local playlist and guide.
    def add_tuner(self, url: str, name: str) -> str:
        body = {"Type": "m3u", "Url": url, "FriendlyName": name, "AllowHWTranscoding": True, "TunerCount": 0}
        return (self._call("POST", "/LiveTv/TunerHosts", body=body) or {}).get("Id", "")

    def remove_tuner(self, tuner_id: str) -> None:
        self._call("DELETE", "/LiveTv/TunerHosts", {"id": tuner_id})

    def add_listings(self, url: str) -> str:
        body = {"Type": "xmltv", "Path": url, "EnableAllTuners": True}
        return (self._call("POST", "/LiveTv/ListingProviders", body=body) or {}).get("Id", "")

    def remove_listings(self, listings_id: str) -> None:
        self._call("DELETE", "/LiveTv/ListingProviders", {"id": listings_id})

    def refresh_guide(self) -> None:
        """Runs Jellyfin's guide refresh now (it also finds new channels)."""
        for t in self._call("GET", "/ScheduledTasks") or []:
            if t.get("Key") == "RefreshGuide":
                self._call("POST", f"/ScheduledTasks/Running/{t['Id']}")
                return

    TASTE_FIELDS = "Genres,People,ProviderIds,ProductionYear,UserData,SeriesName"

    def played(self, limit: int = 200) -> list[dict]:
        """Movies and shows watched, most recent first: movies played, and shows with an episode played (with how
        many). Movie and show libraries only: home videos are Video items, never asked for. Each with its genres,
        people, TMDB id, last played date and whether it is a favourite."""
        base = {"userId": self.user(), "Recursive": "true", "Fields": self.TASTE_FIELDS}
        movies = (
            self._call(
                "GET",
                "/Items",
                base
                | {
                    "Filters": "IsPlayed",
                    "IncludeItemTypes": "Movie",
                    "SortBy": "DatePlayed",
                    "SortOrder": "Descending",
                    "Limit": str(limit),
                },
            )
            or {}
        ).get("Items", [])
        episodes = (
            self._call(
                "GET",
                "/Items",
                base
                | {
                    "Filters": "IsPlayed",
                    "IncludeItemTypes": "Episode",
                    "SortBy": "DatePlayed",
                    "SortOrder": "Descending",
                    "Limit": "2000",
                    "Fields": "SeriesId,UserData",
                },
            )
            or {}
        ).get("Items", [])
        shows: dict[str, dict] = {}
        for e in episodes:
            sid = e.get("SeriesId")
            if sid:
                last = (e.get("UserData") or {}).get("LastPlayedDate") or ""
                seen = shows.setdefault(sid, {"episodes": 0, "last": last})
                seen["episodes"] += 1
                seen["last"] = max(seen["last"], last)
        series = []
        for at in range(0, len(shows), 100):
            ids = ",".join(list(shows)[at : at + 100])
            series += (self._call("GET", "/Items", base | {"Ids": ids}) or {}).get("Items", [])
        favourites = (
            self._call("GET", "/Items", base | {"Filters": "IsFavorite", "IncludeItemTypes": "Movie,Series"}) or {}
        ).get("Items", [])

        def one(i: dict, kind: str, episodes: int = 0, last: str = "") -> dict:
            people = i.get("People") or []
            tmdb = (i.get("ProviderIds") or {}).get("Tmdb") or ""
            return {
                "title": i.get("Name") or "",
                "kind": kind,
                "year": i.get("ProductionYear") or 0,
                "tmdb": f"{'movie' if kind == 'movie' else 'tv'}/{tmdb}" if tmdb else "",
                "genres": i.get("Genres") or [],
                "directors": [p["Name"] for p in people if p.get("Type") == "Director"][:2],
                "cast": [p["Name"] for p in people if p.get("Type") == "Actor"][:5],
                "favourite": bool((i.get("UserData") or {}).get("IsFavorite")),
                "episodes": episodes,
                "last_played": (last or (i.get("UserData") or {}).get("LastPlayedDate") or "")[:10],
            }

        out = [one(m, "movie") for m in movies]
        out += [one(s, "show", shows[s["Id"]]["episodes"], shows[s["Id"]]["last"]) for s in series if s["Id"] in shows]
        known = {(o["title"], o["kind"]) for o in out}
        for f in favourites:  # a favourite not played yet still says what is liked
            kind = "movie" if f.get("Type") == "Movie" else "show"
            if (f.get("Name"), kind) not in known:
                out.append(one(f, kind))
        return sorted(out, key=lambda o: o["last_played"], reverse=True)

    # What Play here watched (P1). Jellyfin's session reports show it as playing, but an API key has no user, so
    # they save nothing: the position and played state are written to the user's data as well.
    def report(self, event: str, body: dict) -> None:
        """event: "" (started), "Progress" or "Stopped"."""
        self._call("POST", "/Sessions/Playing" + (f"/{event}" if event else ""), body=body)

    def user_data(self, item_id: str) -> dict:
        return self._call("GET", f"/UserItems/{item_id}/UserData", {"userId": self.user()}) or {}

    def save_position(self, item_id: str, ticks: int) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        body = {"PlaybackPositionTicks": ticks, "LastPlayedDate": now}
        self._call("POST", f"/UserItems/{item_id}/UserData", {"userId": self.user()}, body)

    def clear_position(self, item_id: str) -> None:
        """Where it was left forgotten: off Continue watching (Resume lists items with a position)."""
        self._call("POST", f"/UserItems/{item_id}/UserData", {"userId": self.user()}, {"PlaybackPositionTicks": 0})

    def set_played(self, item_id: str, on: bool) -> None:
        self._call("POST" if on else "DELETE", f"/UserPlayedItems/{item_id}", {"userId": self.user()})

    def mark_played(self, item_id: str) -> None:
        """Played, its play count up and its position back to the start (as Jellyfin does at the end)."""
        self._call("POST", f"/UserPlayedItems/{item_id}", {"userId": self.user()})

    def next_episode(self, item: dict) -> dict | None:
        """The episode after this one in its show, or None (the last one, or not an episode)."""
        if item.get("Type") != "Episode" or not item.get("SeriesId"):
            return None
        params = {"userId": self.user(), "startItemId": item["Id"], "limit": "2", "fields": self.FIELDS}
        after = (self._call("GET", f"/Shows/{item['SeriesId']}/Episodes", params) or {}).get("Items", [])
        return next((e for e in after if e.get("Id") != item["Id"]), None)

    # My list's titles in the home library are the user's Jellyfin favourites (P3).
    LISTED = "Movie,Series,Season,Episode,Video,MusicVideo,Folder,BoxSet,TvChannel"

    def favourites(self) -> list[dict]:
        params = {
            "userId": self.user(),
            "Recursive": "true",
            "Filters": "IsFavorite",
            "IncludeItemTypes": self.LISTED,
            "Fields": self.FIELDS + ",DateCreated",
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    def posterless_favourites(self) -> list[str]:
        """The favourite movies and shows that have no picture."""
        params = {
            "userId": self.user(),
            "Recursive": "true",
            "Filters": "IsFavorite",
            "IncludeItemTypes": "Movie,Series",
        }
        items = (self._call("GET", "/Items", params) or {}).get("Items", [])
        return [i["Id"] for i in items if "Primary" not in (i.get("ImageTags") or {})]

    def fill_poster(self, item_id: str) -> bool:
        """A movie or show with no picture gets one from Jellyfin's online sources (TMDB): the stream libraries
        download none themselves, as they hold ~17,000 titles. One with no online id is looked up by its name, and
        the picture taken only when exactly one result has that name. An episode fills its show. Returns whether a
        picture was saved."""
        found = (self._call("GET", "/Items", {"Ids": item_id, "userId": self.user()}) or {}).get("Items", [])
        item = found[0] if found else {}
        if item.get("Type") == "Episode" and item.get("SeriesId"):
            return self.fill_poster(item["SeriesId"])
        if item.get("Type") not in ("Movie", "Series") or "Primary" in (item.get("ImageTags") or {}):
            return False
        images = self._call("GET", f"/Items/{item_id}/RemoteImages", {"type": "Primary", "limit": "1"}) or {}
        url = next((i["Url"] for i in images.get("Images", []) if i.get("Url")), "")
        if not url:
            name = re.sub(r"\s*\([^)]*\)$", "", item.get("Name", ""))  # "Bigg Boss (Telugu)": its section
            info = {"Name": name} | ({"Year": item["ProductionYear"]} if item.get("ProductionYear") else {})
            hits = self._call(
                "POST", f"/Items/RemoteSearch/{item['Type']}", body={"SearchInfo": info, "ItemId": item_id}
            )
            same = [
                h["ImageUrl"] for h in hits or [] if h.get("Name", "").lower() == name.lower() and h.get("ImageUrl")
            ]
            url = same[0] if len(same) == 1 else ""
        if not url:
            return False
        self._call("POST", f"/Items/{item_id}/RemoteImages/Download", {"type": "Primary", "imageUrl": url})
        return True

    def unmatched_shows(self, library_id: str) -> list[dict]:
        """A library's shows Jellyfin knows no online id for (no IMDb, TMDB or TVDB id): Find CC, pictures and
        details have nothing to go by for them."""
        params = {
            "ParentId": library_id,
            "IncludeItemTypes": "Series",
            "Recursive": "true",
            "Fields": "ProviderIds,ProductionYear",
            "userId": self.user(),
        }
        items = (self._call("GET", "/Items", params) or {}).get("Items", [])
        known = ("Imdb", "Tmdb", "Tvdb")
        return [i for i in items if not any((i.get("ProviderIds") or {}).get(k) for k in known)]

    def identify(self, show: dict) -> bool:
        """Matches a show to its online entry (Jellyfin's Identify), by its name without the section mimir-tv
        added ("Dark (English TV shows)" -> "Dark"), only when exactly one result has that name; its pictures are
        kept. The folder isn't renamed, so the show stays the same item (watched, resume points)."""
        name = re.sub(r"\s*\([^)]*\)$", "", show.get("Name", "")).strip()
        if not name:
            return False
        info = {"Name": name} | ({"Year": show["ProductionYear"]} if show.get("ProductionYear") else {})
        hits = self._call("POST", "/Items/RemoteSearch/Series", body={"SearchInfo": info, "ItemId": show["Id"]})
        same = [h for h in hits or [] if h.get("Name", "").lower() == name.lower()]
        if len(same) != 1:
            return False
        self._call("POST", f"/Items/RemoteSearch/Apply/{show['Id']}", {"replaceAllImages": "false"}, body=same[0])
        return True

    def favourite_show_paths(self) -> list[str]:
        """Where each favourited show's folder is (mirror.py follows the mirrored ones)."""
        params = {
            "userId": self.user(),
            "Recursive": "true",
            "Filters": "IsFavorite",
            "IncludeItemTypes": "Series",
            "Fields": "Path",
        }
        return [i["Path"] for i in (self._call("GET", "/Items", params) or {}).get("Items", []) if i.get("Path")]

    def kept_paths(self) -> list[str]:
        """Where the user's favourited, watched and part-watched movies, shows and episodes are (the mirror's limit
        keeps their titles)."""
        out = []
        for f in ("IsFavorite", "IsPlayed", "IsResumable"):
            params = {
                "userId": self.user(),
                "Recursive": "true",
                "Filters": f,
                "IncludeItemTypes": "Movie,Series,Episode",
                "Fields": "Path",
            }
            out += [i["Path"] for i in (self._call("GET", "/Items", params) or {}).get("Items", []) if i.get("Path")]
        return out

    def playlist(self, name: str) -> str:
        """The user's playlist with this name: its id, or "" when there is none."""
        params = {"IncludeItemTypes": "Playlist", "Recursive": "true", "userId": self.user()}
        found = (self._call("GET", "/Items", params) or {}).get("Items", [])
        return next((p["Id"] for p in found if p.get("Name") == name), "")

    def playlist_items(self, playlist_id: str) -> list[dict]:
        """In the playlist's order, each with its PlaylistItemId (what removing it takes)."""
        params = {"userId": self.user(), "Fields": self.FIELDS + ",DateCreated"}
        return (self._call("GET", f"/Playlists/{playlist_id}/Items", params) or {}).get("Items", [])

    def add_to_playlist(self, name: str, item_id: str) -> None:
        """At the end of the user's playlist with this name, made when missing."""
        pid = self.playlist(name)
        if pid:
            self._call("POST", f"/Playlists/{pid}/Items", {"Ids": item_id, "UserId": self.user()})
        else:
            body = {"Name": name, "Ids": [item_id], "UserId": self.user(), "MediaType": "Video"}
            self._call("POST", "/Playlists", None, body)

    def channels_named(self, name: str) -> list[dict]:
        """Live TV channels Jellyfin's search finds for this name (loosely: the caller checks the name)."""
        params = {
            "userId": self.user(),
            "SearchTerm": name,
            "IncludeItemTypes": "TvChannel",
            "Recursive": "true",
            "Limit": "20",
            "Fields": self.FIELDS,
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    def delete_item(self, item_id: str) -> None:
        self._call("DELETE", f"/Items/{item_id}")

    def remove_from_playlist(self, playlist_id: str, entry_ids: list[str]) -> None:
        self._call("DELETE", f"/Playlists/{playlist_id}/Items", {"EntryIds": ",".join(entry_ids)})

    def set_favourite(self, item_id: str, on: bool) -> None:
        self._call("POST" if on else "DELETE", f"/UserFavoriteItems/{item_id}", {"userId": self.user()})

    def app_ids(self) -> dict:
        """What a Swiftfin link needs: swiftfin://<server>/<user>/item/<id> (the iPhone app opens that item)."""
        info = self._call("GET", "/System/Info/Public") or {}
        return {"server": info.get("Id", ""), "user": self.user()}

    def tv_sessions(self) -> list[dict]:
        """The Jellyfin TV apps (Wholphin or Jellyfin's own) open now that can take a play command from this user: a
        friend's are only their own (no shared-device or other-user control on their account)."""
        params = {"ControllableByUserId": self.user(), "ActiveWithinSeconds": "960"}
        return [
            x
            for x in self._call("GET", "/Sessions", params) or []
            if ("TV" in (x.get("Client") or "") or x.get("Client") == "Wholphin")
            and x.get("SupportsRemoteControl")
            and "Video" in (x.get("PlayableMediaTypes") or [])
        ]

    def tv_names(self) -> list[str]:
        """The names of those TVs, as Jellyfin's apps call their devices (a friend's Cast list)."""
        return sorted({x.get("DeviceName") or "TV" for x in self.tv_sessions()})

    def tv_session(self, host: str = "", device: str = "") -> dict | None:
        """The Jellyfin TV app when it is open and can take a play command; with a host, only the one on the TV at that
        address; with a device, only the one of that name."""
        tvs = [x for x in self.tv_sessions() if on_tv(x, host) and (not device or x.get("DeviceName") == device)]
        return max(tvs, key=lambda x: x.get("LastActivityDate") or "", default=None)

    def playing(self) -> list[dict]:
        """Every Jellyfin session playing now, on any device and any app (a phone reporting its plays, a TV app)."""
        return [
            x for x in self._call("GET", "/Sessions", {"ActiveWithinSeconds": "120"}) or [] if x.get("NowPlayingItem")
        ]

    def tv_playing(self, host: str = "") -> dict | None:
        """The Jellyfin TV app's session while it plays something (with a host, on the TV at that address). Reading
        what plays needs no remote control: Wholphin reports none while playing, so this asks for the user's sessions,
        not the ones it could command."""
        me = self.user()
        tvs = [
            x
            for x in self._call("GET", "/Sessions", {"ActiveWithinSeconds": "960"}) or []
            if x.get("UserId") == me
            and ("TV" in (x.get("Client") or "") or x.get("Client") == "Wholphin")
            and x.get("NowPlayingItem")
            and on_tv(x, host)
        ]
        return max(tvs, key=lambda x: x.get("LastActivityDate") or "", default=None)

    def phone_session(self, since: str) -> dict | None:
        """Swiftfin (Jellyfin's iPhone app) active since `since` (UTC, ISO): the phone that just opened it. Swiftfin
        1.6+ takes play commands over its socket (supportsMediaControl, PlayNow)."""
        params = {"ControllableByUserId": self.user(), "ActiveWithinSeconds": "120"}
        apps = [
            x
            for x in self._call("GET", "/Sessions", params) or []
            if "Swiftfin" in (x.get("Client") or "")
            and x.get("SupportsRemoteControl")
            and (x.get("LastActivityDate") or "") >= since
        ]
        return max(apps, key=lambda x: x.get("LastActivityDate") or "", default=None)

    def play_on_phone(self, item_id: str, wait: float = 0.5, tries: int = 30) -> None:
        """Starts it in Swiftfin, which the page opens at the item at the same moment (Swiftfin's own links only
        open an item's page): waits for the app to come up, then sends it PlayNow, as for the TV app."""
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 2))
        for _ in range(tries):
            if phone := self.phone_session(since):
                self._call("POST", f"/Sessions/{phone['Id']}/Playing", {"playCommand": "PlayNow", "itemIds": item_id})
                return
            time.sleep(wait)
        raise JellyfinError("Swiftfin did not open")

    def play_on_tv(
        self,
        item_id: str,
        open_app=None,
        wait: float = 1,
        tries: int = 30,
        settle: float = 3,
        play_app=None,
        host: str = "",
        device: str = "",
    ) -> None:
        """Starts it in the Jellyfin TV app. play_app (if given) plays it in Wholphin by intent and returns True, or
        False when Wholphin is not there. Otherwise open_app (if given) brings the app to the front unless it already is
        (it returns False then): an app left in the background still has a session but cannot come forward for a
        play command. After opening, this waits for the app to connect, then `settle` seconds more: the app connects
        before its home screen has loaded, and a play command then shows "no playable items" first. With a host, the
        Jellyfin app on the TV at that address is the one told to play; with a device, the one of that name."""
        if play_app:  # Wholphin: started by its own intent, from where it was left
            ticks = (self.user_data(item_id) or {}).get("PlaybackPositionTicks") or 0
            if play_app(item_id, ticks // 10_000):
                return
        tv = self.tv_session(host, device)
        if open_app and open_app() is not False:  # it was closed or behind another app: opened now
            for _ in range(tries):
                time.sleep(wait)
                if tv := self.tv_session(host, device):
                    time.sleep(settle)
                    break
        if not tv:
            raise JellyfinError("Open Jellyfin on the TV first")
        if tv.get("NowPlayingItem"):  # the TV app takes "play" during playback as "stop": stop it first
            self._call("POST", f"/Sessions/{tv['Id']}/Playing/Stop")
            for _ in range(tries):
                time.sleep(wait)
                if not (tv := self.tv_session(host, device) or tv).get("NowPlayingItem"):
                    break
        params = {"playCommand": "PlayNow", "itemIds": item_id}
        self._call("POST", f"/Sessions/{tv['Id']}/Playing", params)

    def library_items(self, library: str) -> list[dict]:
        """A library's movies, shows, episodes and videos with their paths ([] when there is no such library). Asked as
        the user: without one, Jellyfin 12 lists only some of a library (10 of 210 movies here)."""
        lib = next((x for x in self.libraries() or [] if x["Name"] == library), None)
        if not (lib and lib.get("ItemId")):
            return []
        params = {
            "userId": self.user(),
            "ParentId": lib["ItemId"],
            "Recursive": "true",
            "Fields": "Path",
            "IncludeItemTypes": "Movie,Series,Episode,Video",
        }
        return (self._call("GET", "/Items", params) or {}).get("Items", [])

    def recent_episodes(self, days: int = 7, limit: int = 60) -> list[dict]:
        """Episodes added in the last `days` to the shows on My list (the user's favourites), newest first. Other
        shows are left out: the whole catalogue (mirror.py) adds hundreds nobody here watches, and a show taken off My
        list stops here (Next up still has a show being watched)."""
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
        items = []
        for show in sorted({i["Id"] for i in self.favourites() if i.get("Type") == "Series"}):
            params = {
                "ParentId": show,
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "SortBy": "DateCreated",
                "SortOrder": "Descending",
                "Limit": "20",
                "Fields": "DateCreated",
            }
            got = (self._call("GET", "/Items", params) or {}).get("Items", [])
            items += [i for i in got if (i.get("DateCreated") or "")[:19] >= since]
        items.sort(key=lambda i: i.get("DateCreated") or "", reverse=True)
        return items[:limit]

    def find(self, library: str, path: str, wait: float = 2, tries: int = 30) -> str:
        """The id Jellyfin gives a file or folder once its scan reaches it."""
        for _ in range(tries):
            for i in self.library_items(library):
                if i.get("Path") == path:
                    return i["Id"]
            time.sleep(wait)
        raise JellyfinError("Jellyfin is still adding it; try again in a minute")

    def count(self, library_id: str) -> int:
        params = {"ParentId": library_id, "Recursive": "true", "Limit": "0", "MediaTypes": "Video,Photo,Audio"}
        return (self._call("GET", "/Items", params) or {}).get("TotalRecordCount", 0)
