# Settings

Made from settings.py (`python -m mimir_tv.settings > docs/settings.md`). Each is optional;
MIMIR_TV_<NAME> in the environment overrides the file.

## Languages

| Setting | Default | Who | What it does |
|---|---|---|---|
| `library_languages` | `[]` | house | The house's languages as the catalogue names them, in order (e.g. Telugu, Hindi, English; empty: every language). One list for everything: it keeps a provider's catalogue and the whole catalogue in Jellyfin to them, keeps On my apps and recommendations to titles first made in them, orders Wholphin's home rows, and picks Live TV's channel groups. Set in setup or Settings; a change runs the jobs that read it at once. |
| `live_groups` | `["Sports"]` | house | Live TV's channel groups beyond the languages (a provider's groups by genre, such as sports, name no language). |

## What's in Jellyfin

| Setting | Default | Who | What it does |
|---|---|---|---|
| `mirror_per_category` | `0` | house | The whole catalogue: the newest N titles of each category (0: all). Titles outside go to the Trash unless added by hand, watched or favourited. |
| `mirror_movies_per_category` | `null` | house | Movies' own limit (0: all; empty: as mirror_per_category). Movies are cheap (one file each); shows take an hourly batch and episodes each. |
| `mirror_episodes` | `10` | house | Each show's latest episodes kept. |
| `mirror_shows_per_run` | `100` | advanced | Shows read from a provider each hourly run (page reads stay polite: the first pass over ~2,000 shows takes a day). |
| `mirror_rewrite_days` | `7` | advanced | Days before a show's episode links are written again. |
| `mirror_posters_per_run` | `1200` | advanced | Posters downloaded each run, about 20 a minute (the first pass over ~30,000 titles takes a day). |
| `onapps` | `true` | house | On my apps: each streaming app's most popular titles in Jellyfin. |
| `onapps_per_app` | `3000` | house | On my apps: titles per app. |
| `onapps_keep_days` | `14` | house | On my apps: how long a title stays after it leaves an app's popular list. |
| `wholphin_rows` | `true` | house | Wholphin's home rows, written to the user's Jellyfin profile when library_languages is set. |
| `wholphin_channels` | `[]` | house | A Wholphin home row per TV channel named here (studios). |

## Streaming apps

| Setting | Default | Who | What it does |
|---|---|---|---|
| `streaming_apps` | `""` | house | The apps the house pays for, e.g. netflix,prime,peacock (keys in streaming.APPS); empty: every app. |
| `streaming_region` | `"US"` | house | The country whose catalogues count. |
| `streaming_free_and_ads` | `true` | house | Count an app's free and ad-supported titles, not only those in its subscription (renting and buying never count). |
| `trending_titles` | `20` | advanced | Home's trending row: the week's top N, of which those on the house's apps show. |

## Subtitles

| Setting | Default | Who | What it does |
|---|---|---|---|
| `cc_sources` | `["yify", "opensubtitles"]` | house | Where Find CC looks for English subtitles (the one language it finds for now): yify (films, no account) and opensubtitles (films and episodes, with the key in Settings); none: Find CC off. |
| `cc_sound_pieces` | `6` | advanced | Pieces of a film's sound pulled side by side for Find CC (a stream source sends each connection at its own pace). |

## Recommendations

| Setting | Default | Who | What it does |
|---|---|---|---|
| `recs_avoid_genres` | `[]` | house | Recommendations everywhere (the page and an assistant) leave out these genres. |

## TVs and phones

| Setting | Default | Who | What it does |
|---|---|---|---|
| `cast_hours` | `6` | advanced | Hours a cast's link stays open on the home network. |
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
| `friends_address` | `""` | house | The friends' address (e.g. https://tv.home.example.com:8920) their invites point at. |
| `friends_jellyfin_address` | `""` | house | What friends type as the server in a Jellyfin app (e.g. https://jellyfin.home.example.com:8920): in their invite and on Sign in a TV. Empty: not shown. |
| `app_link` | `""` | house | Where friends install the app (the TestFlight link). |
| `invite_days` | `7` | house | How long a friend's invite works. |
| `session_days` | `90` | house | How long a friend stays signed in without opening mimir tv. |
| `tailscale_device` | `""` | advanced | This Mac's Tailscale device id, for share invites (with the Tailscale API token set in Settings > Friends; without it the owner shares the Mac by hand). |
| `house_tailscale_logins` | `[]` | house | Tailscale logins of the house's other people, let in at the home door like the owner (the account this Mac is signed in with); any other Tailscale account there is refused. |

## Backups

| Setting | Default | Who | What it does |
|---|---|---|---|
| `backup_dir` | `""` | house | Nightly backup (3:30) of mimir-tv's and Jellyfin's settings, lists and watch history, into this folder (empty: off). |
| `backup_keep` | `7` | house | How many nightly backups are kept (the oldest go first). |
| `jellyfin_data` | `"~/Library/Application Support/jellyfin"` | advanced | Where this Mac's Jellyfin keeps its data. |
| `offsite` | `""` | house | After each clean backup, the folder off-site with rclone: a remote path, e.g. backup:mimir-tv (a crypt remote; empty: off). |
| `rclone_config` | `""` | advanced | rclone's config file (empty: rclone's own). |
| `rclone` | `"rclone"` | advanced | The rclone command (a full path when launchd's PATH lacks it). |

## Checks

| Setting | Default | Who | What it does |
|---|---|---|---|
| `alert_after_failures` | `2` | house | Failed runs in a row before a job shows an alert. |
| `play_check_titles` | `3` | advanced | Titles the daily play check plays (Next up first, then Continue watching). |
| `play_check_seconds` | `15` | advanced | Seconds each of them plays in Apple's player. |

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

