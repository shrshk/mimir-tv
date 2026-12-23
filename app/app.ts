// mimir tv's data: mimir-tv's own API (service/mimir_tv/jf_routes.py), the same routes its web page uses.
// The server is a setting (app.json `env`): the Mac running mimir-tv on the home network, or the mock for tests.
import type { Answer, Draw, Overlay, Result, Sources } from './app.contract.d.ts';

const API = import.meta.env.MIMIR_TV_URL ?? 'http://127.0.0.1:8790';
// Where the owner manages friends when this build's address can't (a Wi-Fi address mimir-tv refuses changes from):
// the same app at the Tailscale name. "": here.
const ADMIN = import.meta.env.MIMIR_TV_ADMIN_URL ?? '';

// mimir-tv over https (its own name, as Caddy serves it over Tailscale; Settings may name another), the Mac on the
// home network (plain http, which iOS allows there only), and a mock on this machine for tests.
export const grants =
  'net.fetch https:\nnet.fetch loopback\nnet.fetch local-network\nnet.dns-sd _googlecast._tcp\ndevice.local-network lanPurpose\nfs.read app:/tmp\nsecret.keep mimir.token';

// A friend's mimir-tv session (profiles.py): kept in the Keychain, read before each answer, sent on every request.
// Home devices have none: the home door needs no sign-in.
const TOKEN = 'mimir.token';
let signedSession = '';
const signed = (init: RequestInit = {}): RequestInit =>
  signedSession ? { ...init, headers: { ...(init.headers as Record<string, string>), Authorization: `Bearer ${signedSession}` } } : init;
// The player can't send a header: its link carries the session instead (profiles.bearer reads ?mt=).
const withSession = (url: string) =>
  signedSession ? `${url}${url.includes('?') ? '&' : '?'}mt=${encodeURIComponent(signedSession)}` : url;

type Card = Result<'loadList'>[number];
type Raw = {
  id: string; title: string; sub?: string; thumb?: string; type?: string; progress?: number; live?: boolean;
  played?: boolean; show?: string; desc?: string; minutes?: number; wide?: string; poster?: string;
};
type RawEpisode = Raw & { season: number; n: number; cc?: boolean };
// A CC search's state (subtitles.Finder.status); progress 0 to 100 (an older server sends none).
type RawFind = { id: string; state: string; message: string; label: string; progress?: number };
const withProgress = (f: RawFind) => ({ ...f, progress: f.progress ?? 0 });
// A stream source's item (catalog_routes.item): a folder (a section, a show, a season) or a video.
type RawSource = { p: string; title: string; sub?: string; thumb?: string; kind: string; node?: string; url?: string; jf_id?: string };
type Programme = { title: string; start: string; end: string; on_now: boolean; progress: number };
type RawChannel = { id: string; name: string; thumb: string; fav: boolean; group: string; programmes: Programme[]; match: Programme | null };
type RawStream = { title: string; year?: number | string; thumb?: string; backdrop?: string; desc?: string; why?: string;
  tmdb?: string; apps?: { app: string; name: string }[] };
type StreamCard = Result<'loadStreamTitle'>;
// Titles on the house's streaming apps (Home's extra rows), by key, for their page: they have no id of their own.
const onApps = new Map<string, StreamCard>();
type SourceCard = Result<'browseSource'>['items'][number];

// A path segment the router keeps: an empty value would leave the segment out.
const NONE = '-';
const given = (v: string) => (v === NONE ? '' : v);

const at = (base: string, path: string) => (path.startsWith('http') || path === '' ? path : `${base}${path}`);
// A title's Google page (its panel: cast, ratings, reviews, where to watch), as the web page links it; a show's says
// "TV series", and an episode's is its show's.
const google = (title: string, show: boolean) =>
  `https://www.google.com/search?q=${encodeURIComponent(title.replace(/\s*·\s*[^·]+$/, '') + (show ? ' TV series' : ''))}`;
const hm = (t: string) => new Date(t).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
// A channel as Live TV lists it: what is on now (or the programme a search found), how far in, and what is next.
const channelOf = (base: string) => (ch: RawChannel) => {
  const now = ch.match ?? ch.programmes.find((x) => x.on_now);
  const next = ch.programmes.find((x) => !x.on_now && x !== now);
  return {
    id: ch.id,
    name: ch.name,
    thumb: at(base, ch.thumb),
    fav: ch.fav,
    group: tidy(ch.group.split(' · ').slice(-1)[0] ?? ''),
    now: now?.title ?? '',
    progress: now?.on_now ? now.progress : 0,
    next: next ? `${hm(next.start)} ${next.title}` : '',
  };
};

async function get<T>(base: string, path: string): Promise<T> {
  const r = await fetch(`${base}${path}`, signed());
  if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
  return (await r.json()) as T;
}

async function send(base: string, method: string, path: string, body?: unknown) {
  const r = await fetch(`${base}${path}`, signed({
    method,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  }));
  return { ok: r.ok };
}

// A change the server may refuse with a reason (friends.py): { ok, error } with its words, not a thrown error.
async function act(base: string, method: string, path: string, body?: unknown) {
  const r = await fetch(`${base}${path}`, signed({
    method,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  }));
  if (r.ok) return { ok: true, error: '' };
  const why = ((await r.json().catch(() => ({}))) as { detail?: unknown }).detail;
  const said = typeof why === 'string' ? why : `mimir-tv answered ${r.status}`;
  return { ok: false, error: /[.!?]$/.test(said) ? said : `${said}.` };
}

type RawFriend = {
  id: string; name: string; libraries: string[]; enabled: boolean; mbps: number;
  last_seen: string; invited: boolean;
};

const card = (base: string) => (c: Raw): Card => ({
  id: c.id,
  title: c.title,
  sub: c.sub ?? '',
  thumb: at(base, c.thumb ?? ''),
  type: c.type ?? '',
  progress: c.progress ?? 0,
  live: c.live ?? false,
  played: c.played ?? false,
  show: (c.show ?? '').replace(/^jf:/, ''),
  // A tall, sharp poster for Home's big card (an episode's show poster); the small one when there is none.
  poster: at(base, c.poster || c.thumb || ''),
});

const facts = (t: { year?: number | string; minutes?: number; score?: number | string }) =>
  [t.year, t.minutes ? `${t.minutes} min` : '', t.score ? `★ ${t.score}` : '']
    .filter((x) => x !== '' && x !== undefined && x !== 0)
    .join(' · ');

const sourceCard = (base: string) => (i: RawSource): SourceCard => ({
  p: i.p,
  title: i.title,
  sub: i.sub ?? '',
  thumb: at(base, i.thumb ?? ''),
  kind: i.kind,
  node: i.node ?? '',
  url: i.url ?? NONE,
  jf_id: i.jf_id ?? '',
});

// A source's show is episodic as the web page judges it (index.html episodicShow).
const episodic = (items: RawSource[]) =>
  items.some((i) => i.kind === 'video' && /episode|\bep\s*\d/i.test(i.title)) ||
  items.some((i) => i.kind === 'folder' && /^season|^part/i.test(i.title));

// Play a source's video: Jellyfin's id for it (written as a .strm file on first play, as the web page's "+ Jellyfin"
// does), an episode through its show so it lands in the shows library.
async function addSource(base: string, p: string, url: string, title: string, page: string, show: string, showTitle: string) {
  const path = show ? `/api/p/${encodeURIComponent(p)}/jellyfin` : `/api/p/${encodeURIComponent(p)}/jellyfin/video`;
  const body = show ? { node: show, title: showTitle, episode: url } : { url, title, page };
  const r = await fetch(`${base}${path}`, signed({
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }));
  if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
  return ((await r.json()) as { id: string }).id;
}

// What plays: its link, where it was left, and what the lock screen and Control Center show (Now Playing).
async function stream(base: string, id: string) {
  const [r, t] = await Promise.all([
    get<{ start: number }>(base, `/api/jf/resume/${encodeURIComponent(id)}`),
    get<Raw & { show_title?: string }>(base, `/api/jf/title?id=${encodeURIComponent(id)}`).catch(() => null),
  ]);
  return {
    id,
    url: withSession(`${base}/api/jf/play/${encodeURIComponent(id)}`),
    start: r.start,
    title: t?.title ?? '',
    sub: t?.show_title || t?.sub || '',
    art: at(base, t?.thumb ?? ''),
    // A live channel has no subtitle file to find, so the player shows no Find CC.
    live: t?.type === 'TvChannel',
  };
}

// A play's session for Jellyfin: 32 hex digits from the title and the play's number (no randomness in a source).
function session(id: string, n: number): string {
  let out = '';
  for (let round = 0; out.length < 32; round++) {
    let h = 0x811c9dc5 ^ round;
    for (const ch of `${id}:${n}:${round}`) h = Math.imul(h ^ ch.charCodeAt(0), 0x01000193) >>> 0;
    out += h.toString(16).padStart(8, '0');
  }
  return out.slice(0, 32);
}

// Live TV's groups are "<kind> · <category>" from the tuner's playlist ("Hindi · News", "English · Local | Usa").
let liveGroups: { name: string; count: number }[] = [];
const kindOf = (g: string) => (g.includes(' · ') ? g.split(' · ')[0] : 'Other');
const SHORT = new Set(['USA', 'UK', 'EPL', 'UEFA', 'OTT', 'NBA', 'NFL', 'NHL', 'MLB', 'UFC', 'WWE', 'PPV', 'TV', '4K', 'HD', 'UHD']);
const NAMES: Record<string, string> = { Newzeland: 'New Zealand' };
// The playlist's names as a person writes them: "24x7 PREMIUM MOVIES & SERIES" → "24x7 Premium Movies & Series", "Local | Usa" → "Local USA".
const tidy = (s: string) =>
  s.replace(/\s*\|\s*/g, ' ').split(/\s+/).filter(Boolean).map((w) =>
    SHORT.has(w.toUpperCase()) ? w.toUpperCase() : NAMES[w] ?? (/^[A-Z&]{2,}$/.test(w) ? w[0] + w.slice(1).toLowerCase() : w)).join(' ');

const sources: Sources = {
  loadConfig: () => ({ base: API, admin: ADMIN }),
  // Who this device is to mimir-tv: the owner (home door), a friend (signed in), or "signin" (the friends' door with
  // no session, or one that ended).
  loadMe: async ([base]) => {
    const r = await fetch(`${base}/api/me`, signed());
    if (r.status === 401) return { role: 'signin', name: '', jellyfin: '', live: false };
    if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
    const me = (await r.json()) as { role: string; name: string; jellyfin?: string; live?: boolean };
    return { role: me.role, name: me.name ?? '', jellyfin: me.jellyfin ?? '', live: me.live ?? me.role !== 'friend' };
  },
  signIn: async ([base, name, password], store) => {
    const r = await fetch(`${base}/api/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, password }),
    });
    if (r.status === 401) return { ok: false, error: 'Wrong name or password.' };
    if (r.status === 403) {
      const why = ((await r.json().catch(() => ({}))) as { detail?: string }).detail;
      return { ok: false, error: why ? `${why}.` : 'This account signs in at home, not here.' };
    }
    if (r.status === 404) return { ok: false, error: "This address doesn't take sign-ins. Check it in Settings." };
    if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
    // Another profile picked at home: the one before it ends on the server too.
    if (signedSession) await fetch(`${base}/api/logout`, signed({ method: 'POST' })).catch(() => null);
    await store.set(TOKEN, ((await r.json()) as { token: string }).token);
    return { ok: true, error: '' };
  },
  // Whether the TV can draw yet: its overlay app is there (the mimir tv app itself can't draw over other apps).
  loadOverlay: async ([base]) => {
    const r = await get<{ ready: boolean | null }>(base, '/api/tv/overlay');
    return { ready: r.ready === true ? 'yes' : r.ready === false ? 'no' : 'unknown' };
  },
  // Your library: the account's Jellyfin libraries (id ""), then a library's or a folder's titles.
  loadLibrary: async ([base, id]) => {
    const r = await get<{ title: string; items: Raw[] }>(base, `/api/jf/browse?id=${encodeURIComponent(id)}`);
    return { id, title: r.title, cards: r.items.map(card(base)) };
  },
  // The owner's admin for friends (friends.py): their accounts, what each sees, invites.
  loadFriends: async ([base]) => {
    // Refused (403): a device on the Wi-Fi, not the tailnet. The page says why instead of "didn't answer".
    const res = await fetch(`${base}/api/friends`, signed());
    if (res.status === 403) {
      const why = ((await res.json().catch(() => ({}))) as { detail?: unknown }).detail;
      const refused = typeof why === 'string' ? why : 'mimir-tv refused this device';
      return { libraries: [], friends: [], tailscale: false, appLink: '', refused: /[.!?]$/.test(refused) ? refused : `${refused}.` };
    }
    if (!res.ok) throw new Error(`mimir-tv answered ${res.status}`);
    const r = (await res.json()) as { libraries: string[]; friends: RawFriend[]; tailscale: boolean; app_link: string };
    return {
      refused: '',
      libraries: r.libraries,
      friends: r.friends.map((f) => ({
        id: f.id, name: f.name, libraries: f.libraries, enabled: f.enabled, mbps: f.mbps,
        lastSeen: f.last_seen, invited: f.invited,
      })),
      tailscale: r.tailscale,
      appLink: r.app_link,
    };
  },
  addFriend: async ([base, name, libraries]) => act(base, 'POST', '/api/friends', { name, libraries }),
  setFriendLibraries: async ([base, id, libraries]) =>
    act(base, 'PATCH', `/api/friends/${encodeURIComponent(id)}`, { libraries }),
  // field: "enabled".
  setFriendFlag: async ([base, id, field, on]) =>
    act(base, 'PATCH', `/api/friends/${encodeURIComponent(id)}`, { [field]: on }),
  removeFriend: async ([base, id]) => act(base, 'DELETE', `/api/friends/${encodeURIComponent(id)}`),
  inviteFriend: async ([base, id]) => {
    const r = await fetch(`${base}/api/friends/${encodeURIComponent(id)}/invite`, signed({ method: 'POST' }));
    if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
    const i = (await r.json()) as { text: string; link: string };
    return { text: i.text, link: i.link };
  },
  newFriendPassword: async ([base, id]) => {
    const r = await fetch(`${base}/api/friends/${encodeURIComponent(id)}/password`, signed({ method: 'POST' }));
    if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
    return { password: ((await r.json()) as { password: string }).password };
  },
  // A friend joins with their invite: the link (mimirtv://join?server=…&code=…) or the whole message pasted. The
  // server address comes from the invite; https only (plain http only on this device, for the test server).
  joinWith: async ([text], store) => {
    const code = /code=([A-Za-z0-9_-]{10,100})/.exec(text)?.[1];
    // The app link names the server; the browser link (https://<friends' address>/join?code=…) is at it.
    const raw = /server=([^&\s]+)/.exec(text)?.[1] ?? /(https?:\/\/[^\s?#]+?)\/join\?code=/.exec(text)?.[1];
    const server = raw ? decodeURIComponent(raw).replace(/\/+$/, '') : '';
    const safe = /^https:\/\/[^/\s]+/.test(server) || /^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?(\/|$)/.test(server);
    if (!code || !safe) return { ok: false, error: "That isn't an invite. Paste the whole message you got.", server: '' };
    const r = await fetch(`${server}/api/join`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }),
    }).catch(() => null);
    if (!r) return { ok: false, error: `No answer from ${server}. Turn on Tailscale and accept its invite first.`, server: '' };
    if (r.status === 404) return { ok: false, error: 'This invite was used or has ended. Ask for a new one.', server: '' };
    if (r.status === 429) return { ok: false, error: 'Too many tries. Wait a few minutes.', server: '' };
    if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
    await store.set(TOKEN, ((await r.json()) as { token: string }).token);
    return { ok: true, error: '', server };
  },
  // A friend's device on Tailscale: the profile linked to its Tailscale account signs in with no password
  // (profiles.py /api/tailnet-sign-in). Not linked (404) or not on Tailscale: the sign-in screen stays.
  tailnetSignIn: async ([base], store) => {
    const r = await fetch(`${base}/api/tailnet-sign-in`, { method: 'POST' });
    if (!r.ok) return { ok: false, error: '' };
    await store.set(TOKEN, ((await r.json()) as { token: string }).token);
    return { ok: true, error: '' };
  },
  // A friend signs in their TV's Jellyfin app: the code its Quick Connect shows.
  signInTv: async ([base, code]) => act(base, 'POST', '/api/tv-code', { code }),
  // The house's profiles, for the picker in Settings at home (profiles.py /api/profiles).
  loadProfiles: async ([base]) =>
    get<{ id: string; name: string; owner: boolean; password: boolean }[]>(base, '/api/profiles'),
  signOut: async ([base], store) => {
    if (signedSession) await fetch(`${base}/api/logout`, signed({ method: 'POST' })).catch(() => null);
    await store.forget(TOKEN);
    return { ok: true, error: '' };
  },
  loadHome: async ([base]) => {
    const h = await get<{ resume: Raw[]; next_up: Raw[]; new: Raw[] }>(base, '/api/jf/home');
    return { resume: h.resume.map(card(base)), next_up: h.next_up.map(card(base)), new: h.new.map(card(base)) };
  },
  loadList: async ([base]) => (await get<Raw[]>(base, '/api/jf/list')).map(card(base)),
  searchTitles: async ([base, q]) =>
    (await get<Raw[]>(base, `/api/jf/search?q=${encodeURIComponent(q)}`)).map(card(base)),
  loadTitle: async ([base, id]) => {
    const t = await get<Raw & { desc?: string; year?: number | string; minutes?: number; score?: number | string;
      genres?: string[]; more?: Raw[]; show_title?: string; people?: { id: string; name: string; role: string; as: string; thumb: string }[];
      apps?: { name: string; url: string }[]; cc?: boolean }>(
      base, `/api/jf/title?id=${encodeURIComponent(id)}`);
    return {
      id: t.id,
      title: t.title,
      sub: t.sub ?? '',
      desc: t.desc ?? '',
      // The sharp poster (the TV's title page draws it large); the small one when there is none.
      thumb: at(base, t.poster || t.thumb || ''),
      facts: facts(t),
      genres: (t.genres ?? []).join(', '),
      more: (t.more ?? []).map(card(base)),
      played: t.played ?? false,
      progress: t.progress ?? 0,
      show: (t.show ?? '').replace(/^jf:/, ''),
      showTitle: t.show_title ?? '',
      google: google(t.show_title || t.title, !!t.show_title),
      // Cast first, then directors (jf_routes.details_of); one with no id has no page of their own.
      people: (t.people ?? []).map((p) => ({ id: p.id, name: p.name, small: p.as || p.role, thumb: at(base, p.thumb) })),
      // An On my apps title opens in its streaming app (jf_routes.on_apps): the phone's link there.
      apps: (t.apps ?? []).map((a) => ({ name: a.name, url: at(base, a.url) })),
      cc: t.cc ?? false,
    };
  },
  // Suggestions as you type, as the web page's: matching recent searches, each source's own index, then titles from
  // your streaming apps (TMDB). Failures are quiet: suggestions are a nicety.
  suggest: async ([base, q, recent]) => {
    const low = q.toLowerCase();
    const c = await get<{ providers?: { id: string }[] }>(base, '/api/connectors').catch(() => ({ providers: [] }));
    const [titles, ...fromSources] = await Promise.all([
      get<string[]>(base, `/api/streaming/suggest?q=${encodeURIComponent(q)}`).catch(() => []),
      ...(c.providers ?? []).map((p) =>
        get<string[]>(base, `/api/p/${encodeURIComponent(p.id)}/suggest?q=${encodeURIComponent(q)}`).catch(() => []),
      ),
    ]);
    const seen = new Set([low]);
    const out: string[] = [];
    for (const t of [...recent.filter((r) => r.toLowerCase().includes(low)), ...fromSources.flat(), ...titles]) {
      if (!seen.has(t.toLowerCase())) {
        seen.add(t.toLowerCase());
        out.push(t);
      }
    }
    return out.slice(0, 8);
  },
  // Cast and crew whose name matches, with how many of their titles Jellyfin has.
  searchPeople: async ([base, q]) =>
    (await get<{ id: string; name: string; thumb: string; count: number }[]>(base, `/api/jf/people?q=${encodeURIComponent(q)}`))
      .map((p) => ({ id: p.id, name: p.name, small: `${p.count} ${p.count === 1 ? 'title' : 'titles'}`, thumb: at(base, p.thumb) })),
  // Each stream source's own search, its groups as rows.
  searchSources: async ([base, q]) => {
    const c = await get<{ providers?: { id: string; name: string }[] }>(base, '/api/connectors');
    const each = await Promise.all(
      (c.providers ?? []).map(async (p) =>
        (
          await get<{ section: string; items: RawSource[] }[]>(
            base,
            `/api/p/${encodeURIComponent(p.id)}/search?q=${encodeURIComponent(q)}`,
          ).catch(() => [])
        ).map((r, n) => ({ key: `${p.id}-${n}`, section: r.section, source: p.name, node: '', items: r.items.map(sourceCard(base)) })),
      ),
    );
    return each.flat();
  },
  // Live TV (jf_routes.channels): favourites first, then by number; a category, the favourites, or a search.
  // picked: the categories picked (any of them), as the web page's Categories sheet picks them.
  // Live TV's Continue watching: the channels watched lately, the last first. Asked again on coming back to Live TV.
  loadRecentChannels: async ([base]) =>
    (await get<{ channels: RawChannel[] }>(base, '/api/jf/channels?recent=true&limit=12&hours=3')).channels.map(
      channelOf(base)),
  loadChannels: async ([base, picked, fav, q, limit]) => {
    const params = new URLSearchParams({ limit: String(limit), hours: '3' });
    for (const g of picked) params.append('group', g);
    if (fav) params.set('fav', 'true');
    if (q.trim()) params.set('q', q.trim());
    const r = await get<{ total: number; groups: { name: string; count: number }[]; channels: RawChannel[] }>(
      base, `/api/jf/channels?${params}`);
    if (!picked.length && !q.trim() && !fav) liveGroups = r.groups.map((g) => ({ name: g.name, count: g.count }));
    const group = (g: { name: string; count: number }) =>
      ({ name: g.name, kind: kindOf(g.name), label: tidy(g.name.split(' · ').slice(1).join(' · ') || g.name), count: g.count });
    return {
      total: r.total,
      kinds: [...new Set(liveGroups.map((g) => kindOf(g.name)))],
      groups: liveGroups.map(group),
      picked: liveGroups.filter((g) => picked.includes(g.name)).map(group),
      channels: r.channels.map(channelOf(base)),
    };
  },
  // Home's rows from the house's streaming apps (TMDB): worth the hype, trending, popular on each app.
  loadExtras: async ([base]) => {
    const [recs, trending, rows] = await Promise.all([
      get<{ label?: string; items: RawStream[] }>(base, '/api/recs?category=worth_the_hype&limit=15').catch(() => ({ label: '', items: [] })),
      get<RawStream[]>(base, '/api/streaming/trending').catch(() => []),
      get<{ name: string; items: RawStream[] }[]>(base, '/api/streaming/rows').catch(() => []),
    ]);
    const row = (key: string, name: string, items: RawStream[]) => ({
      key,
      name,
      items: items.map((i, n) => {
        const title = i.title.replace(/\s*\(\d{4}\)\s*$/, '');
        const c: StreamCard = {
          key: `${key}-${n}`,
          title,
          year: String(i.year ?? ''),
          thumb: i.thumb ?? '',
          backdrop: i.backdrop ?? '',
          desc: i.desc ?? '',
          why: i.why ?? '',
          // The Air finds the title's own link in the app (it opens the app), else the app's search.
          apps: (i.apps ?? []).map((a) => ({
            name: a.name,
            url: `${base}/api/streaming/go?${new URLSearchParams({ app: a.app, title, tmdb: i.tmdb ?? '' })}`,
          })),
        };
        onApps.set(c.key, c);
        return c;
      }),
    });
    return [
      row('hype', recs.label || 'Worth the hype on your apps', recs.items),
      row('trending', 'Trending on your apps', trending),
      ...rows.map((r, n) => row(`app${n}`, `Popular on ${r.name}`, r.items)),
    ].filter((r) => r.items.length);
  },
  loadStreamTitle: ([key]) => {
    const c = onApps.get(key);
    if (!c) throw new Error('not on Home any more');
    return c;
  },
  // The TVs mimir-tv starts Jellyfin on (Settings' names), and starting one there.
  // What needs a person on the server (alerts.py): failing jobs, the media folder, shows that no longer play.
  dismissAlerts: async ([base, ids]) => send(base, 'POST', '/api/alerts/dismiss', { ids }),
  actOnAlert: async ([base, id]) => send(base, 'POST', '/api/alerts/act', { id }),
  whyNot: async ([base, id]) => get<{ message: string }>(base, `/api/jf/why/${encodeURIComponent(id)}`),
  loadAlerts: async ([base]) =>
    (await get<{ alerts: { id: string; kind: string; title: string; detail: string; since: string; action?: string }[] }>(base, '/api/alerts')).alerts.map(
      (a) => ({ ...a, action: a.action ?? '' }),
    ),
  loadTvs: async ([base]) => (await get<{ tvs?: string[] }>(base, '/api/connectors')).tvs ?? [],
  playOnTv: async ([base, id, tv]) => send(base, 'POST', '/api/jf/tv', { id, tv }),
  // Chromecast (modules/apple/Cast.swift): whether a cast session is on, and casting a title from where it was left.
  castState: async (_args, _store, _storage, native) => {
    if (!native?.available) return { connected: false, device: '' };
    native.watch('cast');
    return native.call({ op: 'state' }) as { connected: boolean; device: string };
  },
  // start: seconds to start at, or -1 for where Jellyfin has it (a title page's Cast).
  castTitle: async ([base, id, start], _store, _storage, native) => {
    if (!native?.available) throw new Error('No Chromecast here');
    const [link, r] = await Promise.all([
      (async () => {
        const res = await fetch(`${base}/api/jf/cast`, signed({
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id }),
        }));
        if (!res.ok) throw new Error(`cast: ${res.status}`);
        return res.json() as Promise<{ url: string; type: string; title: string; sub: string; art: string }>;
      })(),
      start >= 0 ? { start } : get<{ start: number }>(base, `/api/jf/resume/${encodeURIComponent(id)}`),
    ]);
    await native.later({ op: 'load', ...link, start: r.start });
    return { ok: true };
  },
  // Off Continue watching, in every Jellyfin app (Jellyfin forgets where it was left; watched stays).
  forgetResume: async ([base, id]) => send(base, 'DELETE', `/api/jf/resume/${encodeURIComponent(id)}`),
  // Draw on the TV (mimir-tv's tv/message.py, as the web page's /send does): a piece of a stroke, or clear.
  sendStroke: async ([base, id, color, width, points, aspect, hold]) =>
    send(base, 'POST', '/api/tv/send', {
      message: {
        kind: 'stroke', id, color, width, points: points.map((p) => [p.x, p.y, p.p]),
        aspect: Math.round(aspect * 10000) / 10000, hold,
      },
    }),
  clearTv: async ([base]) => send(base, 'POST', '/api/tv/send', { message: { kind: 'clear' } }),
  // The picked photo as it is (the server makes it a JPEG the TV's size); streamed from the file, never read here.
  sendPhoto: async ([base, path, type]) => {
    const r = await fetch(`${base}/api/tv/photo`, signed({
      method: 'POST',
      headers: { 'Content-Type': type || 'image/jpeg' },
      exactBodyFrom: path,
    } as RequestInit));
    return { ok: r.ok };
  },
  loadPerson: async ([base, id]) => {
    const p = await get<{ name: string; thumb: string; items: Raw[] }>(base, `/api/jf/person/${encodeURIComponent(id)}`);
    return { id, name: p.name, thumb: at(base, p.thumb), items: p.items.map(card(base)) };
  },
  // ✓: Jellyfin's played mark. ♥: My list (Jellyfin's favourites; a channel's own list on the server).
  setWatched: async ([base, id, on]) => send(base, 'POST', '/api/jf/watched', { id, on }),
  // My list for any stream source's title: the Jellyfin title it already is, or added to Jellyfin first (a show
  // through its show folder, a video by its link), then put on My list.
  listSource: async ([base, p, kind, node, url, title, jfId, on]) => {
    let id = jfId;
    if (!id) {
      if (!on) return { ok: true, error: '' };
      const show = kind === 'folder';
      const r = await fetch(`${base}/api/p/${encodeURIComponent(p)}/jellyfin${show ? '' : '/video'}`, signed({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(show ? { node, title } : { url, title, page: '' }),
      }));
      if (!r.ok) return { ok: false, error: `Couldn't add ${title} to the library.` };
      id = ((await r.json()) as { id: string }).id;
    }
    const r = on
      ? await send(base, 'POST', '/api/jf/list', { id })
      : await send(base, 'DELETE', `/api/jf/list?id=${encodeURIComponent(id)}`);
    return r.ok ? { ok: true, error: '' } : { ok: false, error: "Couldn't change My list. Try again." };
  },
  setListed: async ([base, id, on, _title, _thumb, _type]) =>
    on
      ? send(base, 'POST', '/api/jf/list', { id })
      : send(base, 'DELETE', `/api/jf/list?id=${encodeURIComponent(id)}`),
  loadStream: async ([base, id]) => stream(base, id),
  // CC (jf_routes.subtitle_tracks): the title's subtitle choices, and one choice's lines with their times.
  loadSubtitles: async ([base, id]) =>
    (await get<{ tracks: { index: number; label: string }[] }>(base, `/api/jf/subtitles/${encodeURIComponent(id)}`)).tracks,
  // CC's Find (subtitles.py): start a search, and ask where it is.
  findSubtitles: async ([base, id]) => {
    const r = await fetch(`${base}/api/jf/subtitles/${encodeURIComponent(id)}/find`, signed({ method: 'POST' }));
    if (!r.ok) throw new Error(`mimir-tv answered ${r.status}`);
    return withProgress((await r.json()) as RawFind);
  },
  // Every search since mimir-tv started (a title's and a show's page show each one's state); tick: ask again.
  loadFinds: async ([base, tick]) =>
    (await get<RawFind[]>(base, `/api/jf/subtitles/finds?t=${tick}`)).map(withProgress),
  checkSubtitles: async ([base, id]) =>
    withProgress(await get<RawFind>(base, `/api/jf/subtitles/${encodeURIComponent(id)}/find`)),
  loadCues: async ([base, id, index]) =>
    (await get<{ cues: { start: number; end: number; text: string }[] }>(
      base, `/api/jf/subtitles/${encodeURIComponent(id)}/${encodeURIComponent(index)}`)).cues,
  // The episode that follows (jf_routes.next_episode; {} after the last one, and for a film or a channel).
  loadNext: async ([base, id]) => {
    const n = await get<Raw | Record<string, never>>(base, `/api/jf/next/${encodeURIComponent(id)}`);
    return 'id' in n ? { id: n.id, title: n.title, sub: n.sub ?? '' } : { id: '', title: '', sub: '' };
  },
  // A show's page (jf_routes.show_page): the next episode to watch, its seasons, every episode with its state.
  loadShow: async ([base, id]) => {
    const m = await get<Raw & { year?: number | string; score?: number | string; genres?: string[];
      seasons: { n: number; name: string }[]; next: Raw | null; episodes: RawEpisode[] }>(base, `/api/jf/show/${encodeURIComponent(id)}`);
    const episodes = m.episodes.map((e) => ({
      id: e.id,
      title: e.title.replace(/^.* S\d+E\d+( - )?/, '') || e.title,
      season: e.season,
      n: e.n,
      minutes: e.minutes ?? 0,
      progress: e.progress ?? 0,
      played: e.played ?? false,
      desc: e.desc ?? '',
      still: at(base, e.wide ?? ''),
      cc: e.cc ?? false,
    }));
    const next = m.next ? episodes.find((e) => e.id === m.next!.id) : undefined;
    const numbers = [...new Set(episodes.map((e) => e.season))].sort((a, b) => a - b);
    return {
      id: m.id,
      title: m.title,
      desc: m.desc ?? '',
      thumb: at(base, m.thumb ?? ''),
      facts: facts(m),
      genres: (m.genres ?? []).join(', '),
      nextId: next?.id ?? '',
      nextLabel: next ? `${next.progress ? 'Resume' : 'Play'} S${next.season} E${next.n}` : '',
      nextSeason: next?.season ?? numbers[0] ?? 0,
      google: google(m.title, true),
      seasons: numbers.map((n) => ({ n, name: m.seasons.find((x) => x.n === n)?.name || (n ? `Season ${n}` : 'Specials') })),
      episodes,
    };
  },
  loadSourceStream: async ([base, p, url, title, page, show, showTitle]) =>
    stream(base, await addSource(base, p, url, title, given(page), given(show), given(showTitle))),
  // Each stream source's Home rows, in Settings' order; a source that fails is left out, as on the web page.
  loadSources: async ([base]) => {
    const c = await get<{ providers?: { id: string; name: string }[] }>(base, '/api/connectors');
    const each = await Promise.all(
      (c.providers ?? []).map(async (p) => {
        const rows = await get<{ section: string; node: string; items: RawSource[] }[]>(
          base,
          `/api/p/${encodeURIComponent(p.id)}/home`,
        ).catch(() => []);
        return rows.map((r, n) => ({
          key: `${p.id}-${n}`,
          section: r.section,
          source: p.name,
          node: r.node,
          items: r.items.map(sourceCard(base)),
        }));
      }),
    );
    return each.flat();
  },
  // A source's folder; for a show (or a season of one), the show it belongs to, which an episode is added through.
  browseSource: async ([base, node, show]) => {
    const p = node.split('~')[0];
    const look = (n: string) =>
      get<{ title: string; items: RawSource[] }>(base, `/api/p/${encodeURIComponent(p)}/browse?node=${encodeURIComponent(n)}`);
    const showNode = given(show) || node;
    // The folder and its show at once (two of the site's pages, each can be slow), not one after the other.
    const [d, showTitle] = await Promise.all([
      look(node),
      showNode === node ? Promise.resolve('') : look(showNode).then((x) => x.title),
    ]);
    // jfId: the folder's own title in Jellyfin (a show already added), so My list can take it.
    return {
      node, title: d.title, items: d.items.map(sourceCard(base)), episodic: episodic(d.items), show: showNode,
      showTitle: showNode === node ? d.title : showTitle,
      jfId: (d as { jf_id?: string }).jf_id ?? '',
      p,
    };
  },
  report: async ([base, id, n, event, position, duration, paused]) => {
    const body = { id, session: session(id, n), event, position, duration, paused };
    const r = await fetch(`${base}/api/jf/playing`, signed({
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }));
    return { ok: r.ok };
  },
};
// The doodle pad: each stroke as the TV draws it (tvoverlay), a smooth curve through the midpoints, wider where
// the pen pressed harder, so the pad and the TV look alike.
type Pt = { x: number; y: number; p: number };
type Stroke = { color: string; width: number; points: Pt[] };
export const surfaces = { pad: 2 };
export const draw: Draw = (surface, args, ctx, frame) => {
  const w = frame.width, h = frame.height;
  ctx.clearRect(0, 0, w, h);
  if (surface !== 'pad') return false;
  const [done, live] = args as [Stroke[], Stroke];
  for (const s of [...done, live]) {
    const p = s.points;
    ctx.strokeStyle = s.color;
    ctx.fillStyle = s.color;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    if (p.length === 1) {
      ctx.beginPath();
      ctx.arc(p[0].x * w, p[0].y * h, (s.width * w * (0.5 + p[0].p)) / 2, 0, Math.PI * 2);
      ctx.fill();
    }
    for (let i = 1; i < p.length; i++) {
      const a = p[i - 1], b = p[i], c = p[i + 1] ?? b;
      ctx.lineWidth = s.width * w * (0.5 + b.p);
      ctx.beginPath();
      ctx.moveTo(((a.x + b.x) / 2) * w, ((a.y + b.y) / 2) * h);
      ctx.quadraticCurveTo(b.x * w, b.y * h, ((b.x + c.x) / 2) * w, ((b.y + c.y) / 2) * h);
      ctx.stroke();
    }
  }
  return false;
};

export const answer: Answer = async (source, args, store, storage, native) => {
  try {
    signedSession = (await store.get(TOKEN)) ?? '';
  } catch {
    signedSession = '';  // the Keychain before the phone's first unlock: asked again on the next answer
  }
  return sources[source](args, store, storage, native);
};

// A heart turns on the tap: the change is laid over My list, Live TV and a source's folder until their next answer has
// it. One that fails, or that the server refuses, shows the answer again.
type Hearted = { id: string; on: boolean; title: string; thumb: string; type: string };
export const overlay: Overlay = (source, args, answer, writes) => {
  const hearts: Hearted[] = [];
  let folder = answer as Result<'browseSource'>;
  for (const w of writes) {
    if ((w.reply as { ok: boolean } | undefined)?.ok === false) continue;
    if (w.source === 'setListed') {
      const [, id, on, title, thumb, type] = w.args as [string, string, boolean, string, string, string];
      hearts.push({ id, on, title, thumb, type });
    } else if (w.source === 'listSource') {
      const [, , kind, node, , title, id, on] = w.args as [string, string, string, string, string, string, string, boolean];
      if (id) hearts.push({ id, on, title, thumb: '', type: kind === 'folder' ? 'Series' : 'Movie' });
      // Not in Jellyfin yet: it has no id until it is added.
      else if (source === 'browseSource' && kind === 'folder' && on && node === folder.show && !folder.jfId)
        folder = { ...folder, jfId: 'new' };
    }
  }
  if (source === 'browseSource') return folder as never;
  if (source === 'loadList') {
    let shown = [...(answer as Card[])];
    for (const h of hearts) {
      const there = shown.some((c) => c.id === h.id);
      if (!h.on) shown = shown.filter((c) => c.id !== h.id);
      else if (!there)
        shown.unshift({ id: h.id, title: h.title, sub: '', thumb: h.thumb, type: h.type, progress: 0,
          live: h.type === 'TvChannel', played: false, show: '', poster: h.thumb });
    }
    return shown as never;
  }
  if (source === 'loadChannels') {
    const page = answer as Result<'loadChannels'>;
    const on = new Map(hearts.map((h) => [h.id, h.on]));
    const all = page.channels.map((c) => ({ ...c, fav: on.get(c.id) ?? c.fav }));
    const channels = args[2] ? all.filter((c) => c.fav) : all; // the favourites only
    return { ...page, channels, total: page.total - (all.length - channels.length) } as never;
  }
  return undefined;
};
