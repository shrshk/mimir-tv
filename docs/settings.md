# Settings

Made from settings.py (`python -m mimir_tv.settings > docs/settings.md`). Each is optional;
MIMIR_TV_<NAME> in the environment overrides the file.

## Languages

| Setting | Default | Who | What it does |
|---|---|---|---|
| `library_languages` | `[]` | house | The house's languages as the catalogue names them, in order (e.g. Telugu, Hindi, English; empty: every language). They keep the whole catalogue to those languages, order Wholphin's home rows and the collections, pick Live TV's channel groups, and (with onapps_languages) keep On my apps to titles first made in them. |
| `live_groups` | `["Sports"]` | house | Live TV's channel groups beyond the languages (a provider's groups by genre, such as sports, name no language). |

## What's in Jellyfin

| Setting | Default | Who | What it does |
|---|---|---|---|
| `mirror_per_category` | `0` | house | The whole catalogue: the newest N titles of each category (0: all). Titles outside go to the Trash unless added by hand, watched or favourited. |
| `mirror_movies_per_category` | `null` | house | Movies' own limit (0: all; empty: as mirror_per_category). Movies are cheap (one file each); shows take an hourly batch and episodes each. |
| `mirror_episodes` | `10` | house | Each show's latest episodes kept. |
| `onapps` | `true` | house | On my apps: each streaming app's most popular titles in Jellyfin. |
| `onapps_per_app` | `3000` | house | On my apps: titles per app. |
| `onapps_languages` | `true` | house | On my apps: only titles first made in the house's languages. |
| `onapps_keep_days` | `14` | house | On my apps: how long a title stays after it leaves an app's popular list. |
| `wholphin_rows` | `true` | house | Wholphin's home rows, written to the user's Jellyfin profile when library_languages is set. |
| `wholphin_channels` | `[]` | house | A Wholphin home row per TV channel named here (studios). |

## Streaming apps

| Setting | Default | Who | What it does |
|---|---|---|---|
| `streaming_apps` | `""` | house | The apps the house pays for, e.g. netflix,prime,peacock (keys in streaming.APPS); empty: every app. |
| `streaming_region` | `"US"` | house | The country whose catalogues count. |
| `streaming_free_and_ads` | `true` | house | Count an app's free and ad-supported titles, not only those in its subscription (renting and buying never count). |

## Subtitles

| Setting | Default | Who | What it does |
|---|---|---|---|
| `cc_languages` | `["en"]` | house | The languages Find CC looks for, in order. English only for now; empty: Find CC off. |
| `cc_sources` | `["yify", "opensubtitles"]` | house | Where Find CC looks: yify (films, no account) and opensubtitles (films and episodes, with the key in Settings). |

## Recommendations

| Setting | Default | Who | What it does |
|---|---|---|---|
| `recs_avoid_genres` | `[]` | house | Recommendations everywhere (the page and an assistant) leave out these genres. |
| `recs_languages` | `[]` | house | Recommendations keep only these original languages (codes like te, hi, en; empty: every language). |

## TVs and phones

| Setting | Default | Who | What it does |
|---|---|---|---|
| `tvs` | `[]` | house | The TVs: [{name, host, kind: android | fire}], the first is the default; pair each once on the Settings page. |
| `phone_app` | `"swiftfin"` | house | The Jellyfin app on the house's iPhones: swiftfin or streamyfin (▶ Jellyfin opens it). |
| `tv_host` | `""` | advanced | The older one-TV form of tvs, read as the first TV. |
| `kodi_url` | `""` | house | Kodi on the TV, e.g. http://192.168.1.20:8080, with its password in kodi_password_file. |
| `kodi_password_file` | `""` | advanced | vault:kodi (Settings saves it there) or an owner-only file. |

## Providers

| Setting | Default | Who | What it does |
|---|---|---|---|
| `providers` | `[]` | house | The providers (Settings adds them): IPTV (m3u, xtream) or an installed plugin's kind. Their logins are in the vault, never here. |

## Friends

| Setting | Default | Who | What it does |
|---|---|---|---|
| `private_libraries` | `["Stream Live", "On my apps"]` | house | Libraries no friend ever gets: the gate on the friends' port hides even their posters. Add the house's own private ones. |
| `cast_door` | `""` | advanced | The cast door's public address (Tailscale Funnel on its own randomly named node); empty: friends cast only to TVs with Tailscale. |
| `cast_door_port` | `8731` | advanced | The cast door's local port. |
| `friends_address` | `""` | house | The friends' address (e.g. https://tv.home.example.com:8920) their invites point at. |
| `app_link` | `""` | house | Where friends install the app (the TestFlight link). |
| `invite_days` | `7` | house | How long a friend's invite works. |
| `session_days` | `90` | house | How long a friend stays signed in without opening mimir tv. |
| `tailscale_device` | `""` | advanced | This Mac's Tailscale device id, for share invites (with the API token in tailscale-api-token beside the Jellyfin key; without it the owner shares the Mac by hand). |

## Backups

| Setting | Default | Who | What it does |
|---|---|---|---|
| `backup_dir` | `""` | house | Nightly backup (3:30) of mimir-tv's and Jellyfin's settings, lists and watch history, into this folder (empty: off). |
| `backup_keep` | `7` | house | How many nightly backups are kept (the oldest go first). |
| `jellyfin_data` | `"~/Library/Application Support/jellyfin"` | advanced | Where this Mac's Jellyfin keeps its data. |
| `offsite` | `""` | house | After each clean backup, the folder off-site with rclone: a remote path, e.g. backup:mimir-tv (a crypt remote; empty: off). |
| `rclone_config` | `""` | advanced | rclone's config file (empty: rclone's own). |
| `rclone` | `"rclone"` | advanced | The rclone command (a full path when launchd's PATH lacks it). |

## This Mac

| Setting | Default | Who | What it does |
|---|---|---|---|
| `host` | `"127.0.0.1"` | advanced | 0.0.0.0 to reach mimir-tv from other devices without an https front door. |
| `port` | `8723` | advanced | mimir-tv's port on this Mac. |
| `tailnet_port` | `8726` | advanced | Phones reach mimir-tv at https://<this Mac's Tailscale name>:<this port> (tailscale serve, tailnet only); a port of its own, as other apps may serve theirs on the same name. |
| `jellyfin_url` | `"http://127.0.0.1:8096"` | house | Where Jellyfin answers. |
| `media_root` | `"~/Documents/media"` | advanced | The providers' .strm files: <id>/, <id>-movies/, <id>-live/. |
| `hosts` | `[]` | advanced | Names this app is reached by besides addresses, .local and tailnet names, e.g. the one Caddy serves it under; the resolver's name counts too. Any other name is refused (DNS rebinding). |
| `resolver` | `""` | advanced | Where players reach the resolver (Jellyfin's .strm files): the address the phones and TVs use; http://127.0.0.1:<resolver_port> if empty. |
| `resolver_port` | `8724` | advanced | The resolver's port on this Mac. |

