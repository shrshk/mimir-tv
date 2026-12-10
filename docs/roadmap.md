# Roadmap

Ideas we mean to build, roughly in order. Each says what it is for, how it could work, and what is still open.

## Stream shows that keep playing

**Why.** On 2026-12-04 a followed show's season failed to play in every app (Jellyfin 500). Five things lined up, and
any one of them caught early would have stopped it:

1. The source moved the season's files. A `.strm` file keeps the link from the day it was written, so the move
   broke all 8 episodes at once.
2. The hourly job that rewrites links had failed for two days (macOS stopped mimir-tv reading `~/Documents`, where
   the media lives), and nothing said so.
3. The library had two copies of the show: an old one (only that season, now dead) and the source's main copy as
   "(2)". The apps played the old one.
4. The source numbers two episodes the same; one file overwrote the other, so 2 of 165 episodes are missing.
5. The player said only "500": nobody could tell a moved file from a broken server.

**1. Resolve at play time (the main fix).** A `.strm` line names the episode, not only its link: the show's page and
the episode's key (season, number, title) beside the link. The resolver plays the link; on a 4xx it reads the show's
listing again (cached), finds the same episode by its key, plays that, and records the new link for the next write.
Links still come only from the source's own listing, so the resolver still cannot be pointed anywhere else. A moved
season then heals on its first play, without waiting for a job.

**2. One copy of each show, matched by Jellyfin.** Adding a show that is already followed under the same name (or the same source page)
offers the one there instead of making "(2)". A check finds existing pairs; it keeps the copy whose links play and
moves the other to the Trash (after asking, the first time). A show folder carries Jellyfin's id tag (`<show> [imdbid-tt…]`, or
`[tmdbid-…]`), looked up from TMDB when it is written, so Jellyfin matches it whatever the folder's name: 403 of 1138
shows had no IMDb id on 2026-12-08, and a show in two libraries got a folder name Jellyfin could not match.

**3. Episode keys that never collide.** `write_show` never writes over a file holding a different episode. When the
source repeats a number, the later one takes the next free number in that season, and the run notes it.

**4. Say when something breaks (no personal data in the message).** A job that fails twice in a row sends one
notification through the house's ntfy, then one when it recovers. A nightly check plays a few episodes of each
followed show through the resolver and reports shows whose links fail. The Jobs page shows both.

**5. No folder macOS guards.** Move the media root out of `~/Documents` (for example to
`~/Library/Application Support/mimir-tv/media`), so a launchd service never needs a privacy grant. Jellyfin knows
items by their path, so the move must carry watched state and favourites across (Jellyfin's path substitution, or a
migration that re-links by provider id), and is tried on a copy first. Until then, setup checks that it can read and
write the media root, and the Jobs page says so when it cannot.

**6. Errors a person can act on.** When a stream fails, mimir-tv's player and the TV say why in plain words
("the source no longer has this episode; trying again in an hour") instead of a bare 500.

**Order.** 4 first (a day; it would have caught this on the first failed hour), then 1 and 3 (the real fix, with
tests for a moved link, a repeated number and a dead copy), then 2, 5 and 6.

**Built 2026-12-10 (4, 1, 3).**
- 4: a job that failed twice already sent one push (jobkit); now also one when it works again (jobkit 1b5ccf3). The
  daily show check (alerts.py, three episodes of each followed show through the resolver) pushes "N followed shows
  stopped playing" and later "… play again", without their names; which ones stays in the app's Alerts.
- 1: write_show records each episode's key (show page, season, number and title as listed) in
  `<shows folder>/.episodes.db` (episodes.py). Before handing out an episode's link the resolver checks the file
  (a 1-byte request; 0.3–2.4 s measured on the site's host, remembered for 10 minutes as a player asks several
  times); on 404/410 it reads the show again, plays the same episode's new link and keeps the old link as an alias.
  The hourly job writes the new link into the same file (the same Jellyfin item: watched, resume point). An episode
  the source dropped: "the source no longer has this episode". The daily show check goes through the resolver, so it
  heals what it finds too.
- 3: a file never takes another listed episode's place: the later of two episodes with one number gets the next free
  number in its season; a file already holding an episode keeps it.

**Built 2026-12-10 (2, 6).**
- 2: the daily show check spots a followed show with two copies (the same name, one with "(2)" or its section) where
  one no longer plays and the other does: its alert says so and offers Remove Old Copy (owner, from this Mac or the
  tailnet), which moves that folder to the Trash, unfollows it, keeps the whole catalogue from writing it again and
  rescans Jellyfin. No folder is renamed: Jellyfin is asked to identify a show it never matched (Identify, by the
  name without its section, only on a unique exact match, pictures kept), 10 a run per provider, each at most once
  in 30 days (`.identify-tried.json`). Not done: offering the existing show when one of the same name is added.
- 6: when a title's video fails, the player asks mimir-tv why (`GET /api/jf/why/{id}`: the resolver asked again now)
  and says it over the video: "The source no longer has this episode…", "The source is down for maintenance…",
  "The source didn't give a playable link just now…".

## Subtitles for stream films

**Why.** A film on disk usually comes with its subtitles. A film from a stream source has none, so English films on
My list play without them.

**Fetch.** When a film is added to My list, ask Jellyfin to find English subtitles for it and download the best match
(`GET /Items/{id}/RemoteSearch/Subtitles/eng`, then `POST /Items/{id}/RemoteSearch/Subtitles/{subtitleId}`). This
needs a subtitle provider plugin in Jellyfin (OpenSubtitles, or Subbuzz for several sites) and the library's
"Download subtitles: English" option. Jellyfin's daily "Download missing subtitles" task retries what found nothing.
Jellyfin keeps the `.en.srt` beside the item, so every app shows it.

**Sync.** A file on disk is matched by its hash, so its subtitles fit. A stream is matched only by IMDb id and title,
and its cut or frame rate can differ (23.976 against 25 fps, a missing intro), so the timing drifts. Fix it on the
Mac before anyone watches:

1. Pull the stream's audio with ffmpeg (Jellyfin's own), mono 16 kHz. A few minutes from the start, middle and end
   may be enough; the whole film is surest.
2. Align the subtitles to the speech in that audio. [ffsubsync](https://github.com/smacke/ffsubsync) (voice activity
   against subtitle timing; offset only) or [alass](https://github.com/kaegi/alass) (also splits, so it handles a
   cut and a frame-rate change). Both run locally.
3. Accept the result only if it is confident (ffsubsync's score, alass's fit); else keep the next candidate from the
   search and try again, then fall back to the unsynced file.
4. Write the synced `.en.srt` beside the item and refresh it in Jellyfin.

**In the player: CC** (user, 2026-12-07). Built 2026-12-07 (subtitles.py, jf_routes' /api/jf/subtitles):
1. A CC button in mimir tv's player (phone, TV web shell, Mac): Off, then each text subtitle track Jellyfin reads at
   once (a file beside the title, or one inside a file on this Mac), English first; the choice is kept by name. Exact's
   video takes no caption track, so the player draws the line for where it is. Not offered: picture subtitles (DVD,
   Blu-ray), and one inside a stream source's video (Jellyfin fetches the whole film to read it: minutes).
2. No subtitles: "Find CC" (the owner, films only). mimir-tv searches YIFY Subtitles by the film's IMDb id (no
   account; the IMDb id is all that leaves the network), lines the best rated English files (up to 3) up with the
   film's own sound (ffsubsync, offset and frame rate, up to 10 minutes off), keeps the one that fits, writes it beside
   the film as `<name>.en.srt` and refreshes it in Jellyfin (it shows in 2 seconds), and CC turns it on.
3. Fit: how much better the lines meet the speech where ffsubsync put them than 3 or 6 seconds off. Measured on a
   173-minute film: its own subtitles 0.14, synced from 2 s to 5 minutes off; another film's 0.004 or less (ffsubsync
   reports "success" for those too). The bar is 0.06. None fits: nothing is written, and the player says "No English
   subtitles could be found and synced for this film."

4. Episodes (2026-12-08): OpenSubtitles (opensubtitles.com's API, with the house's API key) by the series' IMDb id,
   season and episode number; films try it when YIFY has none that fit. People's own files first (not machine or AI
   translated), trusted uploaders, then the most downloaded. The first that fits is kept and no more are downloaded:
   a key without a user login gets 5 downloads a day. When they are used up, the player says so calmly beside CC,
   with when they come back ("Find CC works again at 6:00 PM"), not as a failure.
5. Where CC sits (user, 2026-12-08): at the timeline's right end, not the top of the player. The phone's sits just above
   the player's own controls (Exact's iOS video takes no button in AVKit's bar); the TV's beside remote.js's time bar,
   shown with it and on Up.

6. iPhone full screen (2026-12-08): a direct video never carries a file beside it into the iPhone's player, so
   subtitles showed only over the small player. The phone now asks for its play link with subs=1: a title with
   subtitles comes as Jellyfin's HLS with them inside as WebVTT (picture and sound copied, not re-encoded), and the
   iPhone's own player shows them in full screen and in its subtitles menu. Find CC mid-play restarts the stream
   with them at the same moment. Since 2026-12-08 the iPhone always plays HLS (copied, its playlist stating the
   source's real bitrate, or 20 Mbit/s when unknown): it refused an MP4 played directly that the Mac played, and gave
   up on a copy whose playlist said 256 kbit/s. A daily play check (playcheck.py, avcheck.swift) plays Next up and
   Continue watching with Apple's player by the iPhone's link, and a title that doesn't play raises an alert; every
   play and video request leaves one line in the log (no titles, no tokens).
7. Find CC beside each episode on a show's page and on a title's page (user, 2026-12-08), the owner's: "CC" when it
   has subtitles, else Find CC. Searches wait in line on the server, so several episodes can be asked for at once;
   the page asks every 3 seconds how each goes (one call for all). A finished note in the player goes by itself.
8. Measured (2026-12-08, one 105-minute stream film): pulling the sound 239 s, speech 1 s, sync 8 s, score under
   0.1 s. Now pulled in 6 pieces side by side (Tools.sound; one pull again when a piece fails or the length is
   unknown): 140 s, the same fit (0.069). 12 pieces: also 140 s, so the source's total speed is the limit.
9. Icons, not words (user, 2026-12-08): the CC badge when a title has subtitles; the badge with a down arrow to get
   them (a plain arrow would read as downloading the video); then finding, waiting in line, try again, or today's
   limit. On the TV too: on a title's page, and under each episode's card (Down from it).

10. Titles Jellyfin never matched (user, 2026-12-08: 403 of 1138 shows had no IMDb id; one show in two libraries
   had a folder named "<show> (English TV shows)"): Find CC asks by the IMDb id, else the TMDB id, else the name
   (without a library's ending such as " (…)" or " · Telugu") with the season and episode, keeping only results of
   that name, so no download goes on a look-alike; the fit check still decides.

**Set up in Settings** (user, 2026-12-08; built the same day, subtitle_account.py). Before, the key was a file the
owner copied onto the Mac (`opensubtitles-key` in the config folder: taken into the vault once, the file to the Trash):
1. Settings (the admin page) gets a Subtitles card: a field for the OpenSubtitles API key, with steps to make one
   (sign in on opensubtitles.com, not .org; the account's API consumers page; New consumer; copy the key; the
   "not a VIP package" notice is for people buying downloads in Bazarr or Jellyfin, not for this), and an optional
   username and password, which lift the day's downloads from 5 to 20. Save, Test (a search, no download), Remove.
2. The key and login are kept in the vault (`vault.py`: AES-GCM in mimir-tv's database, its key in the Keychain), as
   the stream providers' and IPTV logins are; never in settings.json, a plain file or a backup. The old file is taken
   in once and moved to the Trash.
3. Every state handled plainly, in the player and Settings alike:
   - No key: Find CC still works for films (YIFY); an episode's says "Subtitles for episodes need an OpenSubtitles API
     key. Add one in Settings." (Settings for the owner; a friend never sees Find CC.)
   - The key refused (401/403): "OpenSubtitles didn't accept the API key. Check it in Settings.", and Settings shows it.
   - The day's downloads used up: the calm note with when they come back (built), and Settings shows how many are left.
   - OpenSubtitles down or slow: "OpenSubtitles didn't answer. Try again later.", not a stack of detail.
4. Settings shows what CC has done: the last 8 searches and how each ended (kept until mimir-tv restarts).
5. Built as above, with two changes: Test is part of Save (nothing is kept until OpenSubtitles takes it), and the
   downloads left are what the last download said (OpenSubtitles tells a key-only account nothing until then).

**Later: a notification when Find CC is done** (user, 2026-12-08). A search runs on the server, but a closed or locked
iPhone app can't hear about it: its ring stays where it was until the app opens again (the page then reads every
search fresh). A notification ("Subtitles ready: <title>") needs Apple's push service (APNs) for the app, or a local
alternative (the house's ntfy) for the owner's devices. Titles only to the owner's own devices.

**Open.**
- A stream's sound comes at the source's pace: a whole film may take minutes, and the link must stay valid that long.
- Not done, by choice (user, 2026-12-08): finding subtitles on adding to My list. The button is enough.

**Languages** (user, 2026-12-09). Find CC finds English subtitles only, for now: the cc_languages setting is
retired (no sources chosen turns Find CC off). Later: other subtitle languages.

## Profiles for friends, over Tailscale

**Why.** Let a friend watch part of the library from their own home, with their own profile, without seeing the rest.

**Profiles (Jellyfin users).** One Jellyfin user per friend, made by a script so it is the same every time:

- Library access by list, never "all libraries": `Policy.EnableAllFolders = false` and `EnabledFolders` set to the
  shared ones (for example Movies). Personal libraries (home videos, photos) are never on the list.
- Not an admin; no deleting, no remote control of other sessions, no downloads unless chosen.
- A cap on streams at once (`MaxActiveSessions`) and on bitrate for remote play (`RemoteClientBitrateLimit`), so the
  Air's upload and CPU still serve the house first. Prefer direct play; the Air transcodes slowly.
- A content rating limit where needed (`MaxParentalRating`).
- Each friend's watched state, resume points and favourites are their own, as in every Jellyfin profile.
- The password is set once by the friend, or made and kept in 1Password; it is never in git or a chat.

**Network (Tailscale node sharing).** Share the Air, not the tailnet: Tailscale's "Share" on the Air's machine sends
an invite; the friend accepts it in their own tailnet and sees only that one machine. Then narrow it with the
tailnet's access rules: `autogroup:shared` may reach the Air on Jellyfin's port (8096) and nothing else (no SSH, no
mimir-tv, no Immich). Optional: `tailscale serve` (inside the tailnet only, not Funnel) puts Jellyfin behind HTTPS
on the Air's tailnet name, which iOS apps prefer. No port opened to the internet; no Funnel; no Cloudflare Tunnel.

**What the friend uses.** Jellyfin's own apps (Jellyfin, Infuse, Swiftfin, Streamyfin) with the Air's tailnet name
and their login. mimir-tv stays ours: it signs in with the house's API key, so it is not shared. Profiles inside
mimir-tv (and the new app) can come later, by signing in as a Jellyfin user instead of the key.

**Steps.**
1. A script, `scripts/add-friend.sh <name> <library>…`: creates the user, sets the policy above, prints the
   steps to share the machine. Idempotent; a second run fixes drift. `--remove` deletes the user.
2. The tailnet access rules for `autogroup:shared`: see "Tailscale identity, before any friend joins" (step 1)
   under Access.
3. A test profile end to end: sign in from a device on another tailnet, check it lists only the shared libraries,
   plays a film, and cannot reach SSH, mimir-tv or Immich.
4. setup.md: a short "Share with a friend" section.

**A friend's TV** (user, 2026-12-09). One supported path: a TV that runs Tailscale itself (every Chromecast sold
since 2024 is a Google TV and installs it from the Play Store; Apple TV from the App Store), with mimir tv or Jellyfin
on it, and the phone app if they want it. No casting needed. Setup page for a friend: install Tailscale on the TV,
sign in with the code on the phone, accept the share, turn on Android's Always-on VPN for Tailscale (or the TV loses
access after a restart), install mimir tv. A friend with an older Chromecast (no remote) or a smart TV without
Tailscale buys a current Chromecast.

**Cast door: removed** (2026-12-09). Parked since 2026-12-06; it existed only for Chromecasts that can't run
Tailscale. castdoor.py and its tests are gone; `cast_door` and `cast_door_port` are retired (an older settings.json
still loads). A friend casts only to a Chromecast on Tailscale. Left for the owner: remove the door's separate node
in the Tailscale admin.

**Open.**
- Stream libraries can be shared. Their `.strm` files point at the resolver by its home-network name, which a
  friend's device cannot reach; a client that opens a `.strm` URL itself would fail. Either have Jellyfin fetch the
  stream and pass it on (remux for friends' profiles), or give the resolver a name the shared machine answers on and
  let `autogroup:shared` reach its port too. Test both with a friend's profile before choosing.
- The Air's upload speed: how many remote 1080p streams it carries; maybe a lower default bitrate for friends.
- Who can add to a shared library (only us, for now).
- Activity: Jellyfin's dashboard shows what friends play; decide whether to keep that log and for how long.

## Stream: pick the provider

**Why.** The stream add-on is built around one kind of provider: a catalogue site whose shows and films become
`.strm` files. Live channels from an IPTV service sit in a separate part (Live TV's own playlist), set up another way.
A house should be able to choose what feeds Stream, and use more than one at once.

**Plan.**
1. A provider type picked in Settings when adding a source: a catalogue site (as today), an IPTV service (an M3U
   playlist link, or an Xtream-style login with its server, name and password), and room for more types later.
   Each type is a small module with the same jobs: sign in, list sections, search, and give a playable link.
2. Names: the owner names each provider when adding it. Left blank, the first is "Stream", the next "Stream B",
   then "Stream C". The name is what Search and Home rows show and what its Jellyfin libraries are called ("<name>",
   "<name> Movies", "<name> Live"); its id stays fixed, so renaming later renames its libraries (and their place in
   friends' accounts and the private list) without re-adding anything.
3. Logins stay in the vault (`vault.py`: AES-GCM in mimir-tv's own database, the key in the Mac's Keychain, so a
   copy of the database alone holds nothing readable); nothing is printed or logged.
   **Admin: what the house watches with** (user, 2026-12-07). One owner-only page in the app (Settings › Sources,
   home door only) lists two kinds, each added, changed and removed there:
   - **Subscriptions** (the streaming apps on the TV: Netflix, Prime Video and the like). No login is kept: mimir tv
     only opens the app on the TV or phone. The page picks which ones the house has (today the `streaming_apps`
     setting, edited by hand), which drives "On my apps", the app links on title pages and what search offers.
   - **Stream providers** (a catalogue site, an IPTV service): their logins are kept, in the vault only, as below.

   **Provider logins.** For a catalogue site or an IPTV service alike:
   - Add: type, name, then the fields that type needs (server, user name, password, or a playlist link); saved
     straight into the vault, checked by a test sign-in before it is kept.
   - Change: the page shows which fields are set (never their values, not even the password's length); a field left
     blank keeps what is saved, a field typed over replaces it.
   - Remove: deletes the vault entry and stops that provider; its libraries go only when the owner asks.
   - The API never returns a secret. A house profile and a friend get 403/404, as the friends' admin does.
4. What each type gives lands where it fits: on-demand films and series as `.strm` files in the Stream libraries
   (resolved fresh at play time, as today), live channels in Live TV with their guide. Search and Home rows show each
   provider's results under its own name.
5. Private by default: a new provider's libraries stay out of friends' accounts until the owner shares them
   (`jf-friend.py` and the Friends page), and the private-library list covers its live channels.
6. The same title from two providers is one card (decided 2026-12-06): matched by its TMDB id when both know it,
   else by title and year. Its page plays the better link first (one that plays here without transcoding, then the
   higher quality, then the provider that has answered fastest lately) and lists the other providers as alternatives.
7. Test with a real IPTV login before it ships (the owner is getting one): channels, guide, on-demand, catch-up if the
   service has it, and playback on the phone, the TV app and a Chromecast.

**Open.** Whether an IPTV service's on-demand films should join the Stream libraries or keep their own; limits a
service puts on streams at once.

## Home server: one place for its automation

**Why.** The server Mac runs about 20 launchd agents and a dozen helper scripts, added one service at a time, with
three naming schemes (`com.shrshk.*`, `dev.mimir-*`, `dev.mimir.*`), leftovers (`.bak`, `.disabled`, Homebrew's own
Colima agent beside ours) and no shared view of what runs, when, or whether it worked.

**Plan.**
1. Inventory: each agent's job, schedule, log and owner service; drop the dead ones.
2. One naming scheme, one folder for the scripts (kept in a repo, no secrets: they read 1Password at run time), one
   log folder, and one status page (mimir-tv's Jobs view already shows some of them).
3. Start order: what needs the external drive (photos, the Movies library, the containers) waits for it.

**Drive watcher (first job to add).** The external drive is exFAT, read by macOS's FSKit driver, which sometimes lets
it go while it stays plugged in (twice on 2026-12-04, nothing in the system log). When it does, the containers' share
of it goes stale ("Bad file descriptor") until Colima restarts, and a Jellyfin scan meanwhile could drop the Movies
library's items. Every minute: if the drive is plugged in and not mounted, mount it; if the photo server then cannot
read it, restart Colima (decide whether that restart runs unattended or asks first). Drafted as
`drive-watch.sh` + `dev.mimir.drive-watch.plist`, not installed. Also: find why it drops (sleep? the driver?);
reformatting to APFS would end it, at the cost of Windows access.

## Access: convenient, without giving up security (as is for now)

**Why** (user, 2026-12-09). The house uses two names for the same mimir-tv: a Wi-Fi name (the TV, the phone app, and
the video links Jellyfin plays) and a tailnet name, needed only because Settings accept only a device on the tailnet or
the server Mac itself. So a phone on plain Wi-Fi gets 403 from the app's Admin settings button, and the house's proxy
now sends that button on to the tailnet name. Not decided yet: the user is thinking it through. The goal is
convenience without giving up security, for both setups together:

- **The house (server setup).** The owner and the house's own devices: the TV (no Tailscale), phones and laptops at
  home and away. Who may watch, and who may change settings, back up, or hold the subtitle login and provider keys.
- **Sharing with friends.** Friends at their own homes: their sign-in, what they see (only what was shared), how they
  reach the server (today Tailscale node sharing; the redirect-only cast door for Chromecasts is parked since 2026-12-06), and that nothing of the house's shows.

**Options so far.** (a) Keep it as is: network decides (Wi-Fi watches, tailnet changes settings), two names.
(b) One name; settings ask who you are: an owner sign-in (password set at setup, kept hashed, a session per device,
the server Mac with no sign-in, failed tries limited, a way back in from the server Mac). (c) One name with split DNS
(the tailnet address on the owner's devices). The friend door should use the same sign-in model as the owner's, so
there is one way to sign in, not two.

**Decided for now** (user, 2026-12-09): (a), keep it as is. Revisit after mimir-tv is set up in other homes and shared with friends, when what's convenient and what's safe is clearer from real use.

**Tailscale identity, before any friend joins** (user, 2026-12-09). Found the same day: the server's Tailscale
rules were Tailscale's default (every port from any tailnet address), and mimir-tv treats any tailnet address as the
owner (Settings, the home door). A friend who accepts a share has a tailnet address too, so without step 1 they would
reach the owner's side, Jellyfin's own port and every other app on the server. Nobody was shared in yet.

1. **Friends reach only the friends' port.** The tailnet policy (Tailscale admin page > Access controls) allows the
   owner's own devices everything and people the server is shared with only TCP 8920:
   ```json
   "acls": [
     {"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]},
     {"action": "accept", "src": ["autogroup:shared"], "dst": ["*:8920"]}
   ]
   ```
   Shared users only ever see the devices shared with them, so `*:8920` means the server's friends' port. Check: the
   server's packet filter lists the shared rule with 8920 only; a test friend reaches 8920 and nothing else (not 443,
   not Jellyfin's own port, not SSH).
2. **The owner is a Tailscale account, not a tailnet address.** mimir-tv asks the server's Tailscale who is calling
   (whois on the caller's address, through Tailscale's local API on the server) and allows Settings and the home door
   only for the owner's own login (set once at setup). A shared friend's address is refused there even if step 1's
   rule ever slips.
3. **Friends sign in by their Tailscale login.** Each friend profile is linked to one Tailscale login when they join.
   A request at the friends' door from that login is that friend, with no password (their TV just works once
   Tailscale is on); a password, where still used, works only from the linked login. Turning a friend off still ends
   everything at once.

**Built 2026-12-09.** Step 2 (tailnet.py, profiles.home_door): live the same day; the owner's devices and this Mac
checked as the house before the restart. Step 3 (profiles.TailnetLinks, POST /api/tailnet-sign-in, a friend's session
bound to their account; the app tries it before showing the sign-in screen): a friend is linked when they join or
first sign in from Tailscale. Step 1 waits on the owner (the tailnet policy in Tailscale's admin page).
