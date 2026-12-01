# Per-user egress proxy: required, user-supplied

Every account's automation browser reaches LinkedIn only through that account's **own static
residential proxy**, in the city or state where its owner lives. The user buys it and enters it in
Settings. **No own proxy means no LinkedIn browser session**, and the gate fails CLOSED. There is
no shared, regional or direct fallback for a user session.

## Why

LinkedIn challenges a login when its **IP geolocates far from the user's usual location**, and
again when the IP keeps changing. Browser-fingerprint stealth (`navigator.webdriver`, UA, timezone,
locale, geolocation overrides) makes the session look non-automated but **cannot change the IP**,
which is the dominant signal. Direct egress is the VPS's datacenter IP, the configuration behind the
sustained `/feed` 429s. A shared or regional IP does not place the account at its owner's home
either, so only the user's own proxy counts.

## The gate (`utilities/proxy.py`)

`proxy_readiness(user_id)` is the ONE answer to "may this account have a browser session?" as far
as egress goes. It reads `users.proxy_url` through `read_user_proxy`:

| State | Meaning | Browser session |
|---|---|---|
| `ready` | a proxy is saved, decrypts, and was not last located far from home | allowed |
| `missing` | nothing saved (or no such account) | refused |
| `unreadable` | a database fault, or a saved proxy that will not decrypt | refused |
| `away` | the proxy works, but the last check located its exit far from the Login Location | refused |

Two layers use it, the same shape as the suggest-only gate in `utilities/engagement_mode.py`:

- **Lanes.** Every Selenium lane asks `skip_browser_lane` first, and the dispatcher drops the
  same accounts through `_browser_lane_users`, so a proxy-less account is never queued. The first
  skip per account per UTC day logs INFO, the rest DEBUG: a blocked account is the gate working,
  never a warning. The skip returns `PROXY_REQUIRED_SKIP_MESSAGE`, never the suggest-only one.
  The two send lanes that already hold a finished draft (`comment_on_post`, `send_private_dm`)
  keep it as an engagement suggestion the user can post by hand, and return
  `PROXY_SUGGESTION_SAVED_MESSAGE` (owner ruling, 2026-11-30).
- **Seam.** `get_docker_driver` calls `require_user_proxy` before the session pool is touched and
  raises `ProxyRequired` (a `BaseException`, so a lane's `except Exception` cannot swallow it). The
  Celery task base ends that run as `no_op`: no retry, no failure, no `$exception`.
- **No fail-open leaks.** `apply_proxy` raises `ProxyRequired` on a saved URL with no host or an
  unreadable port and lets any other fault propagate. It never drops to direct egress.
- **Not a feature flag.** A safety control: nothing reads PostHog or an environment fallback. The
  retired `REGION_PROXIES`, `PROXY_URL` and `REGION_PROXY_COST` variables are no longer read.
- A session opened with **no `user_id`** (internal tooling that never signs in to LinkedIn, the
  tutorial-video capture) has no proxy to apply and egresses direct.

**What keeps running without a proxy:** everything that does not open a browser. REST-API posting,
the API seed comment, AI content generation, and PIN submission are unaffected by egress IP.
**What stops:** every LinkedIn browser lane, including feed commenting, replies, DMs, invites,
groups, newsletter publish, stats scraping, profile refresh, outreach scans, and occasion posts.
Profile refresh checks the proxy BEFORE it claims the user's one daily refresh, and answers
`queued: false, reason: proxy_required`. Content generation keeps using the cached profile.

## Storage and the user's side

- `users.proxy_url` holds `scheme://user:pass@host:port`, **sealed at rest** under
  `SECRET_FIELD_PROXY_URL = "users.proxy_url"` (AES-256-GCM, `docs/secrets-at-rest.md`; the field
  name is AAD and is never renamed). The nightly backfill seals a legacy plaintext value in place.
  `proxy_verified_at` and `proxy_last_check` record the last test.
- `GET /user/proxy` reports `{configured, host, port, protocol, verified_at, last_check,
  geo_state, exit_city, exit_km, geo_checked_at}` and never the username or password. `PUT /user/proxy` takes `{protocol, host, port, username,
  password}` (fields, because providers hand out `host:port:user:pass`) and assembles the URL.
  `DELETE /user/proxy` removes it. All writes are step-up gated, and `PUT` is refused for a
  suggest-only account. A `socks5` proxy is accepted only without credentials: Chrome cannot
  authenticate to SOCKS and the forwarder carries HTTP(S) only.
- `POST /user/proxy/test` runs `egress_probe.probe_proxy` (reachable, credentials accepted), then
  one request through the proxy to `PROXY_GEO_LOOKUP_URL` to read the exit IP's city, and compares
  it to the user's Login Location. The answer is stored by `record_proxy_location`, the same writer
  as the daily watchdog below: a far exit pauses the account (`away`), a near one resumes it, and an
  unknown one changes nothing. Rate-limited per user (`claim_proxy_test`).
- The provider the SPA links to is env-configurable and read per request: `PROXY_SIGNUP_URL`
  (default `https://bestproxy.com/`) and `PROXY_PROVIDER_NAME` (default `BestProxy`), served on
  `GET /app-info`, so a change needs a restart, never an SPA rebuild.
- `GET /user/account-readiness` carries a `proxy` item, required when browser automation applies.
  It surfaces in the Account checklist, the readiness banner and MCP `lem_get_setup_checklist`.
  `proxy` and `proxy_url` are in the MCP `NEVER_FIELDS` and `NEVER_RETURNED_KEYS`.

**What to buy:** a **static residential** proxy (not rotating, not datacenter) whose location
matches the user's Login Location. A stable home-area IP plus cookie reuse
(`docs/LINKEDIN_COOKIE.md`) removes the "new location" challenge.

### The weekly nudge

`auto_notify_missing_proxy` (beat `notify-missing-proxy`, daily 09:05 UTC) emails each active
`automate` account whose `proxy_readiness` is not `ready`. `notify_proxy_required` sends at most once
per `PROXY_REQUIRED_EMAIL_THROTTLE_DAYS` (default 7) per user, through a Redis claim taken BEFORE the
send and released on a failed one. A Redis outage fails open, to at most one email a day. A
suggest-only account is never emailed, because the API refuses to store a proxy for it. The body
links the provider (`PROXY_SIGNUP_URL` / `PROXY_PROVIDER_NAME`) and Settings, Setup section. It never
carries a host, port or credential: the notifier does not read the stored URL. An `unreadable` proxy
gets "save it again" wording instead of "buy one".

### The daily location watchdog

Owner ruling, 2026-12-01: a provider re-homed a user's "static" Orlando IP to Boston without notice,
and no vendor promises in writing not to. So a far exit is no longer only a warning.

`auto_check_proxy_location` (beat `check-proxy-location`, daily 08:40 UTC, before the engagement day)
runs the "Test connection" check (`proxy_settings.run_proxy_test`: no browser, no sign-in) for every
active account with a readable proxy and a Login Location, and stores the answer in
`users.proxy_geo_state` / `proxy_exit_city` / `proxy_exit_km` / `proxy_geo_checked_at`:

- **far** (farther than `PROXY_NEAR_HOME_KM`, default 150 km): `proxy_readiness` answers `away`, so
  every browser lane skips the account. A newly far exit must read far on a second lookup in the same
  run first, so one bad geolocation answer pauses no one. The owner gets ONE email
  (`notify_proxy_away`) naming the exit city and distance; the stored state is the claim, so there is
  no throttle. The weekly "add a proxy" nudge skips `away` accounts.
- **near**: resumes a paused account (logged, not emailed). The user's own "Test connection" does the
  same, so testing a replacement proxy resumes automation at once.
- **unknown** (no Login Location, unreachable proxy, unlocatable exit): writes nothing; the last
  answer stands.

Saving a new proxy clears all four columns, so a new proxy is never paused for where the old one
exited. The Settings card, the readiness item and its MCP mirror all say the account is paused and
where the proxy now exits.

### Not supported

- **BYO home exit node (Tailscale / `cloudflared`)** works only if the user exposes it as an
  http(s) proxy they enter like any other. LEM installs nothing on the user's side.
- **Tor**: LinkedIn blocks exit nodes, and exit geography cannot be pinned.
- **Buying proxies on the user's behalf** or any provider API integration.

## Browser identity — how credentials actually reach the proxy

Chrome's `--proxy-server` **cannot carry inline `user:pass`**, and never will. An IP-allowlisted
proxy sidesteps that by authenticating on *source IP*. A credentialed commercial proxy (one whose
sticky-session and geo target live in the *username*, as DataImpulse's do) cannot.

### The proxy forwarder (#2620) — the live path

**`utilities/proxy_forwarder.py` is the ONE place credentials are attached**, and Chrome never sees
them. It runs as the `proxy-forwarder` compose service and is switched on by
`PROXY_FORWARDER_HOST=proxy-forwarder` in `.env`.

- **One listener per user, and the port is the identity.** User N's Chrome is started with
  `--proxy-server=http://proxy-forwarder:<PROXY_FORWARDER_BASE_PORT + N>` (base 20000). A
  connection on that port is forwarded only to user N's own upstream: the proxy user N saved in
  `users.proxy_url`, and nothing else. A user with no proxy, or one that will not decrypt, gets no
  listener, so a session for them fails closed here too. One user's session can never leave
  through another user's proxy.
- **The forwarder adds `Proxy-Authorization` upstream** and drops any the client sent. Chrome
  connects with no credentials, so nothing depends on an extension or an IP allowlist.
- **Fails closed.** It never connects to a destination itself. No route for a port, an unreachable
  upstream or a refused tunnel is an error to Chrome (502, 504, or the upstream's own status, a 407
  included, minus its `Proxy-Authenticate`). A database it cannot read keeps the last routes.
- **Internal only.** The service publishes no port; only containers on the compose network reach
  it. It logs host:port and user ids, never credentials. The base port answers
  `GET /healthz` with counts only, and returns 502 to any proxy request.
- **Routes refresh every `PROXY_FORWARDER_REFRESH_SECONDS` (30).** An edit to `users.proxy_url` is
  live within one refresh, with no restart. A brand-new user waits up to one refresh for a listener
  and fails closed until then.
- **HTTP and HTTPS upstreams only.** A SOCKS proxy keeps the direct `--proxy-server` path (Chrome
  cannot authenticate to SOCKS at all).
- **Same host only.** Chrome resolves `proxy-forwarder` through compose DNS, so a Grid node on a
  second box (`docker-compose.grid-node.yml`) cannot reach it. Do not enable the forwarder with
  second-box nodes registered until that is solved.
- `/health/deep`'s egress probe takes the same route (`egress_probe.chrome_path_target`): through
  the forwarder, with no credentials of its own.

### The auth extension (rollback path only)

Chrome 158 ignores `--load-extension`, and the encoded extension below never appeared in a node's
`chrome://extensions` (2026-11-23). It is kept, unchanged, for `PROXY_FORWARDER_HOST` empty, which
is the rollback. On that path a credentialed proxy works only if it also allowlists the host's IP,
and the egress probe now says so: it sends no credentials, because Chrome sends none.

`_build_proxy_auth_extension_b64` in `utilities/selenium_util.py`:

- It builds an **MV3 Chrome extension in memory** whose service worker answers
  `chrome.webRequest.onAuthRequired` with the username/password.
- **MV3, not MV2, is load-bearing.** MV2 background pages are disabled in current Chrome (149+),
  so the historical MV2-background-page recipe silently stops answering the auth challenge — the
  session then looks like a proxy failure, not an extension failure. The MV3 service worker needs
  the `webRequestAuthProvider` permission, which is what re-enables a *blocking*
  `onAuthRequired` listener for a normal extension.
- The credentials are `json.dumps`-escaped into the background script, so the `;` and `.`
  separators inside a sticky-session username survive intact.
- The result is a **base64 zip handed to `options.add_encoded_extension`** — never written to disk,
  so there is no temp file to leak or clean up.

**Never URL-embed proxy credentials.** A `http://user:pass@host:port` proxy URL is not carried by
Chrome, and putting one in a log line or an env dump is how the credential escapes.

## Bandwidth on metered proxies (issue #1728)

Several of the recommended residential providers (IPRoyal, Decodo…) bill **per GB**, not just per
IP — "unlimited traffic" only applies to some tiers. LinkedIn's feed/profile pages are image-heavy,
and none of LEM's selectors read pixels, only text/DOM, so every image byte a proxied session
fetched was pure waste against that cap.

`get_docker_driver` now blocks image loads (`--blink-settings=imagesEnabled=false`, applied in
`getBaseOptions`) whenever the session is **actually proxied** — `bandwidth_saver = bool(effective_proxy)
and PROXY_BANDWIDTH_SAVER_ENABLED` (default on). Direct/unproxied egress (dev, the tutorial-video
capture session) is never touched — that traffic isn't metered. Disable with
`PROXY_BANDWIDTH_SAVER_ENABLED=false` only to debug a session visually through the proxy.

**What the proxy carries.** Only Selenium browser sessions — `get_docker_driver` is the one place a
proxy is applied. LinkedIn REST/OAuth API calls, LiteLLM, PostHog, MySQL and Redis all egress direct.
A 2026-11 census of prod logs found ~36 sessions/day, every one proxied, and about two thirds with
images ON: the `needs_images` fastboot lanes (messaging, groups, posting, newsletter) are exempt from
the image block (#1774).

**The image block alone was not enough.** It stops `<img>` loads only. Every proxied session —
the `needs_images` lanes included, since fastboot needs image load events, not video — now also:

- blocks video via CDP `Network.setBlockedURLs` (`_PROXY_BLOCKED_MEDIA_URLS`:
  `dms.licdn.com/playlist/` and any HLS manifest). Not a bare `*.mp4*`, which could catch the
  upload of our own video post. Fails open with a warning.
- passes `_LEAN_NETWORK_ARGS`, which turn off Chrome's own background traffic (component and
  safe-browsing updates, domain-reliability reports, sync, pings) and stop autoplay without a
  gesture. A page cannot see any of these, so none of them is a fingerprint.

Same flag, same rollback: `PROXY_BANDWIDTH_SAVER_ENABLED=false` turns off all three. The session log
line reports `images=` and `video=`. Still on the wire: LinkedIn's JS/CSS bundles, which each session
downloads again because every Grid session starts with an empty cache. A persistent per-user disk
cache is the next lever if IPRoyal usage stays high.

## Status

- Storage, API, gate, forwarder routing and the weekly nudge: **done**. The Settings card
  (`ProxyCard.tsx` in Settings, Setup section) is the user-facing half of `PUT /user/proxy`.
