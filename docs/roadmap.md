# Roadmap

**Status (2026-12-12): building is paused.** Only minor fixes, and publishing the iPhone app. Everything under
"Later" waits until building starts again.

## Next: the iPhone app on the App Store

1. Apple Developer enrollment (paid) is under review.
2. Then: the app in App Store Connect, the paid team in Xcode, and a TestFlight build for friends.
3. The TestFlight link goes into Settings (`app_link`), so every invite carries it.
4. Then App Store review, and the public link replaces TestFlight's.

## Built

**Stream shows that keep playing** (2026-12-10). A show whose source moved its files once failed in every app.
Now:
- The resolver checks a link before handing it out. When the source has moved an episode, it finds the same episode
  in the show's listing, plays the new link, and the hourly job writes it back (watched state and resume point kept).
- Two episodes with one number never overwrite each other.
- A daily check plays a few episodes of each followed show and raises an alert (and one push, without names) when
  shows stop playing, and again when they recover. A job that fails twice sends one push, and one when it recovers.
- A show with a dead old copy beside a working one gets an alert with Remove Old Copy.
- The player says why a video failed ("The source no longer has this episode…") instead of a bare 500.

**Subtitles (CC)** (2026-12-07 to 12-09).
- A CC button in the player (phone, TV, Mac) for every text subtitle track Jellyfin has.
- Find CC (the owner's): searches YIFY Subtitles for films and OpenSubtitles for episodes, syncs the best match to
  the title's own sound (ffsubsync), keeps it only if it fits, and writes it beside the title for every app.
- The OpenSubtitles key and login are set in Settings and kept in the vault. Every state is said plainly: no key,
  key refused, the day's downloads used up (with when they come back), service down.
- The iPhone plays HLS with subtitles inside, so they show in full screen too.

**Friends** (2026-12-09 to 12-12).
- The owner adds a friend, picks whole libraries for them (never a private one, never Jellyfin's Collections),
  turns them off, and sends an invite. Live TV is picked the same way, per friend, and plays in mimir tv and in
  Jellyfin's apps.
- The invite has three parts: a Tailscale share of the server (made through the Tailscale API, token in the vault),
  the app link, and a one-time join link for the app or a browser.
- Friends watch in the app or in the friends' web app on their own port. They are signed in by their Tailscale
  login, so a TV with Tailscale needs no password.
- The tailnet policy lets shared users reach only the friends' port. mimir-tv knows the owner by Tailscale login,
  not by address.

**Access** (2026-12-12). Two names for one server:
- The Wi-Fi name: the TVs, guests and the house's phones at home. Anyone on the Wi-Fi can watch; nobody there can
  change settings or friends. Its Friends button opens the tailnet name.
- The tailnet name: the owner's devices with Tailscale on, at home or away. Settings and Friends work there.
- Why two: a phone that reaches the Wi-Fi name over Tailscale's subnet route looks like any Wi-Fi device to the
  server, so the server can't tell it is the owner's.

**Removed.** The cast door for Chromecasts without Tailscale (2026-12-09). The per-language Jellyfin collections
(2026-12-12): they listed the stream titles a second time, and Wholphin's Home rows already group by language.

## Later

**Stream.**
- Move the media folder out of `~/Documents`, so a background service never needs a macOS privacy grant. Jellyfin
  knows items by their path, so the move must carry watched state and favourites across; try it on a copy first.
- When a show is added under a name already followed, offer the one there instead of making a second copy.

**Subtitles.**
- A notification when Find CC finishes (Apple's push service for the app, or the house's ntfy).
- Languages other than English.

**Friends.**
- Stream libraries on a friend's device: their `.strm` files point at the resolver's Wi-Fi name, which a friend
  can't reach. Either Jellyfin fetches the stream and passes it on, or the resolver gets a name the friends' port
  answers on. Test both with a friend's profile before choosing.
- How many remote 1080p streams the server's upload carries; maybe a lower default bitrate for friends.
- Whether to keep Jellyfin's log of what friends play, and for how long.

**Stream: pick the provider.** Today the stream add-on knows one kind of provider (a catalogue site whose shows and
films become `.strm` files), and live channels are set up separately. Plan:
1. Settings › Sources (the owner's): add a provider by type: a catalogue site, or an IPTV service (an M3U link, or
   an Xtream-style login). Each type is a small module with the same jobs: sign in, list sections, search, give a
   playable link.
2. The owner names each provider; left blank: "Stream", "Stream B", "Stream C". Its libraries take its name
   ("<name>", "<name> Movies", "<name> Live"); its id stays fixed, so a rename renames its libraries too.
3. Logins only in the vault, checked by a test sign-in before they are kept. The page shows which fields are set,
   never their values. The API never returns a secret.
4. On-demand titles become `.strm` files in that provider's libraries; live channels go to Live TV with their guide.
5. A new provider's libraries stay private until the owner shares them.
6. One title from two providers is one card (matched by TMDB id, else title and year); its page plays the better
   link first and lists the other.
7. Test with a real IPTV login before it ships: channels, guide, on-demand, catch-up, and playback on the phone, the
   TV and a Chromecast.

Open: whether an IPTV service's films join the Stream libraries or keep their own; limits on streams at once.

**Access, one name.** Revisit once mimir tv runs in other homes: one name for everything, with an owner sign-in
(a password set at setup, kept hashed, a session per device, failed tries limited) instead of "the network decides".
The friends' door would use the same sign-in model.
