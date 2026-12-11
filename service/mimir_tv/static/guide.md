# How mimir-tv works

A guide for the house: what each part does, how a title gets to the screen, what runs on its own, and what to do
when something doesn't work. Setting up a new Mac is in [docs/setup.md](https://github.com/shrshk/mimir-tv/blob/main/docs/setup.md);
every setting is in [docs/settings.md](https://github.com/shrshk/mimir-tv/blob/main/docs/settings.md).

## In one minute

mimir-tv sets up Jellyfin for streaming and keeps it full. **Jellyfin plays everything**; mimir-tv decides what is
in it, finds what is missing and helps when something breaks.

- **On the Mac**, mimir-tv fills Jellyfin: your own videos, a provider's catalogue, the popular titles on your
  streaming apps, in your languages. It draws badges on posters and lays out Wholphin's home rows. Every Jellyfin app
  then shows all of it.
- **On the phone**, mimir-tv finds and adds. One search covers Jellyfin, your providers and your streaming apps. Add
  a missing title, put it on My list, play it on the phone or start it on a TV.
- **On the TV**, you watch in Wholphin (a Jellyfin app). Streaming titles open in their own app (Netflix, Prime Video
  and so on).

## The parts

| Part | Where | What it does |
|---|---|---|
| Jellyfin | The Mac (a normal Mac app) | The library: plays every video, keeps what was watched, My list (favourites), Continue watching |
| mimir-tv | The Mac (starts at login) | Fills Jellyfin, searches everything, runs the jobs, plays a provider's links (the resolver), Settings |
| Wholphin | Each TV | Watching on the TV: home rows by app and language, collections, Live TV |
| mimir tv app | iPhone | Search, add, My list, play on the phone, 📺 start on a TV, cast, Alerts |
| mimir tv TV app | Each TV (optional) | Shows a doodle or photo sent from the phone over whatever is on screen |
| Kodi | The TV (optional) | Another way to play, and a provider's live channels as TV |
| An assistant | Optional (for example OpenClaw) | Talks to mimir-tv through MCP: find, play, recommend, and look into problems |

mimir-tv and Jellyfin run natively on the Mac, not in Docker: on a Mac, Jellyfin in Docker can't use the video chip.

## How a title gets into Jellyfin

| Source | How it arrives | Kept up to date by |
|---|---|---|
| Your own videos | Folders you pick on the Library page; each becomes a Jellyfin library | Jellyfin's own scan |
| A provider's title you add | ＋ Jellyfin writes small `.strm` files (one per episode or film). Each holds a link to mimir-tv's resolver, not the video | New episodes, hourly |
| A provider's whole catalogue | The Whole catalogue job adds a batch of shows each hour, in your languages | Whole catalogue, hourly |
| Popular on your apps | On my apps adds each app's popular titles in your languages. Playing one opens its app | On my apps, daily |
| Live channels | A provider's channels go into Jellyfin's Live TV, with a guide where there is one | The provider's own jobs |

- **＋ My list** adds a title and makes it a Jellyfin favourite, so every Jellyfin app shows the same list.
- **Your languages** (Setup or Settings → Into Jellyfin) is one ordered list that decides what goes in, how Wholphin's
  rows are laid out, and which Live TV groups show. A change runs the jobs that read it at once.
- Titles the catalogue no longer wants go to the Trash, unless they were added by hand, watched or favourited.

## How playing works

Every player asks Jellyfin. What happens next depends on where the video is.

**Your own files** play straight from Jellyfin.

**A provider's title** is a `.strm` file. Jellyfin opens its link, which is mimir-tv's **resolver**. The resolver
asks the provider for a fresh, signed link at that moment and sends the player there. Nothing signed is stored. If a
provider moved an episode to a new address, the resolver finds it by its episode number and fixes the file.

### On each device

| Device | How it plays | Good to know |
|---|---|---|
| TV, in Wholphin | Wholphin plays from Jellyfin; a provider's title goes through the resolver | Works at home on the home network |
| iPhone, mimir tv app | Jellyfin sends the video in pieces (HLS). The Mac re-encodes the picture for the phone (on the video chip when Setup picked it) and cuts it every 3 seconds, so the phone's timeline, sound and subtitles stay in step | Continue watching and watched marks are shared with the TV |
| iPhone → TV (📺) | The Mac tells the TV's Jellyfin app to play it, waking the TV and opening the app if needed | Needs the TV paired once (Settings → TVs) |
| iPhone → Chromecast (cast) | The phone hands the Chromecast a link on the home network. mimir-tv passes the video through for as long as the cast is open (6 hours by default) | A restart of mimir-tv cuts a cast in progress |
| Kodi | mimir-tv sends Kodi the link, or a provider's Kodi add-on link | Optional |
| A streaming app's title | Opens in its app, at the title where the app allows it | mimir-tv never plays these itself |

### Subtitles

- **CC** shows the subtitles a title already has: a file beside the video or one inside a file on the Mac.
- **Find CC** gets English subtitles when a title has none. It downloads candidates, lines each one up with the
  title's own speech, scores how well it fits, and keeps the best one only if it fits well. It takes a few minutes.
- On the iPhone the subtitles travel inside the video stream, so the player's own subtitles menu shows them, in full
  screen too. If they vanish, pick English again in that menu.

## Live TV

- A provider's channels are Jellyfin Live TV channels, grouped by language and by groups such as Sports.
- The guide shows what is on now and next. Search finds a channel by name, and a programme on now or later today
  ("cricket").
- An assistant's `live_now` finds a stream showing a match right now ("Arsenal") and can start it on the TV.

## What runs on its own

Jobs run on a schedule. The **Jobs page** (`/jobs`) shows each run, with Pause and Run now.

| Job | When | What it does |
|---|---|---|
| New episodes | Hourly | New episodes of added and followed shows into Jellyfin; tries to match unmatched shows to their online details |
| Whole catalogue | Hourly | A provider's whole catalogue into Jellyfin, a batch of shows each run |
| On my apps | Daily | The popular titles on your streaming apps, in your languages |
| Play check | Daily | Plays a few Next up and Continue watching titles with Apple's player, as the iPhone would |
| Show check | Daily | Plays a few episodes of each followed show to see that it still plays |
| A provider's jobs | Varies | Its lists, its guide and its show names for search |
| Backup | Nightly, 3:30 | mimir-tv's and Jellyfin's settings, lists and watch history (not the videos) |
| Off-site | After each backup | The backup folder, encrypted, to your own cloud storage (optional) |

### Alerts and notices

- **Alerts** (in the app): a job that failed several times in a row, a followed show that stopped playing, two
  copies of one show (with **Remove Old Copy**, which moves the old one to the Trash), or a media folder mimir-tv can't
  use. Each says what to do. Dismiss one and it stays away until it is fixed and breaks again.
- **Notices** (a push to your phone): when a job starts failing and when it works again, and when followed shows stop
  or start playing. A notice never names a title; the names stay in the app.

## Home and away

- **At home**, the TV and phones use the Mac's home address. The TV has no Tailscale, so it always uses this.
- **Away**, phones reach mimir-tv over Tailscale at `https://<the Mac's Tailscale name>:8726`: your tailnet only,
  never public. Settings → Phones and the TV shows the link and a QR code.
- A domain of your own (with Caddy) is optional. Without one, a provider's titles in Jellyfin's apps play at home;
  away, play them in the mimir tv app.
- **Friends** can get their own invite to a limited set of libraries. Private libraries never show to them.

## Setup and Settings

- **Setup** (`/setup`) runs once, one step at a time: Jellyfin, Video for phones, your media, your streaming apps,
  your languages, the TV, phones, backups. Only Jellyfin is required. Setup locks when you press Finish.
- **Video for phones** picks how the Mac re-encodes the iPhone's picture. Setup tests the Mac's video chip and picks
  it when the test passes; otherwise the processor (warmer, but any Mac can).
- **Settings** (`/settings`) shows every part with ✓ or ✗ and the fix, and changes anything at any time: Jellyfin,
  your media, streaming apps, subtitles, Into Jellyfin, recommendations, providers, the TV app, backups, TVs, phones
  and More settings.
- Settings change only from the Mac itself or a device on your tailnet, never from a guest on the Wi-Fi.
- Some changes need a restart of mimir-tv; Settings says so and has a button. Restart when nothing is playing.

## The assistant (MCP)

An assistant such as OpenClaw can use mimir-tv's tools at `POST /mcp`, with the bearer token in
`~/.config/mimir-tv/mcp-token`. Only the Mac itself and your tailnet get in.

| For | Tools |
|---|---|
| Finding and playing | `search`, `play_on_tv`, `whats_on_tv`, `live_now`, `whats_new`, `trending`, `add_to_jellyfin` |
| My list | `my_list`, `add_to_my_list`, `remove_from_my_list` |
| Recommending | `recommend`, `taste`, `history`, `candidates`, `find_titles`, `similar_to`, `title_details`, `feedback` |
| Helping when something goes wrong (read only) | `now_playing`, `why_not_playing`, `alerts`, `health`, `jobs`, `subtitles` |

- mimir-tv has no model of its own. The assistant does the thinking and changes things only when you ask.
- `now_playing` lists everything playing in the house, casts included. An assistant checks it before suggesting
  anything that would interrupt someone watching.

## Privacy

- Your library, watch history and settings stay on the Mac. mimir-tv sends nothing to anyone but the services you set
  up (Jellyfin's online details, TMDB, your providers, your off-site storage).
- Passwords are never written to settings. Provider and Kodi logins are encrypted in mimir-tv's database, with the
  key in the Mac's Keychain. The Jellyfin key, TMDB token and assistant token are files only you can read.
- Signed links never show in the app, alerts or notices.

## When something doesn't work

Start with the app's **Alerts**, then **Settings** (✓/✗ with the fix), then the **Jobs page**. An assistant can do the
same with `alerts`, `health` and `jobs`.

| What you see | Likely cause | What to do |
|---|---|---|
| A provider's title won't play | The source dropped or moved it | The app says why when it fails (`why_not_playing` for an assistant). Moved episodes fix themselves on the next play; a dropped one comes back when the source adds it again |
| A followed show stopped playing | The source no longer has it, or there are two copies | See Alerts. For two copies, Remove Old Copy |
| On the iPhone: sound off, the timeline wrong, Up Next missing | The phone's video pieces don't match its playlist | The Mac re-encodes the phone's picture to prevent this. If it comes back, check Settings for ✗ on Jellyfin, then reopen the title |
| Subtitles vanished on the iPhone | The player dropped the choice | Pick English again in the player's subtitles menu |
| Subtitles early or late | The downloaded file doesn't match this video | Find CC again; it lines up a new file with the speech |
| A cast stopped by itself | mimir-tv restarted | Cast again. Restart only when `now_playing` says idle |
| A job keeps failing | Its error is on the Jobs page | Often a folder macOS blocks (System Settings → Privacy → Files and Folders) or a provider's login (Settings → Providers) |
| Nothing new arrives | Jobs paused, or the provider's login changed | Jobs page, then Settings → Providers |
| The TV doesn't respond to 📺 | Not paired, or its Jellyfin app is closed | Settings → TVs → Pair, accept on the TV |

### Where things are on the Mac

| What | Where |
|---|---|
| Settings | `~/.config/mimir-tv/settings.json` |
| Keys and tokens (owner-only) | `~/.config/mimir-tv/` |
| mimir-tv's database | `~/Library/Application Support/mimir-tv/mimir-tv.db` |
| A provider's `.strm` files | `media_root` (Settings → More settings) |
| The log | `~/Library/Logs/mimir-tv.log` |

### Updating safely

1. Check nothing is playing: `scripts/idle.sh`, or an assistant's `now_playing`.
2. `git pull && scripts/install-mac.sh`. It restarts mimir-tv.
3. Settings shows ✓ for each part when it is back.
