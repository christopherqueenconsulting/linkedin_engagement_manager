# Identity & sessions — hardening (issue #745, PR 2b)

**In the SPA a 401 is evidence about the ENDPOINT, not about the session** (#1358): only
`/auth/session` ends a session, and only after the answer has been corroborated. Any other route
answering 401 is a statement about that route — an edge check with no database, a stale chunk, a
route that never authenticated — and signing the user out over it turns a live session into a
lockout.

The published schema is PUBLIC, which is why every operation answers with `ResponseModel[T]` (#1219).
FastAPI serializes THROUGH `T`, so `T` is always a CONTAINER type and no operation may `$ref` the
bare envelope — a bare envelope would publish a response shape that says nothing about the payload.

One detail that looks like an oversight and is not: `sessions.session_token` stores an **UNKEYED**
`SHA-256(token)`. It is deliberately not an HMAC keyed on `LEM_SECRET_KEY`, because rotating that key
would then invalidate every stored session hash and log every user out at once. The hash exists to
stop a database read yielding usable session tokens; it is not a secret-bearing construction.

The design, threat model and the rest of the Phase-2 plan live in
[`AUTH_SECURITY_DESIGN.md`](AUTH_SECURITY_DESIGN.md); [`secrets-at-rest.md`](secrets-at-rest.md) is
2a (encryption of the LinkedIn secrets). This file is the **operator + reviewer** half of 2b: what
changed about who a user is, how a session is proven, and what stops a PIN being guessed.

## What changed

| Before | After (2b) |
|---|---|
| `sessions.session_token` stored the token in plaintext | stores `SHA-256(token)` — a DB dump yields no live session |
| the token lived in `localStorage`, readable by any script on the page | lives in an **httpOnly** cookie the browser attaches itself |
| one session row per login, no way to see or end them | per-device rows (label, pseudonymised IP, last seen) with revocation |
| the email address WAS the identity | `users.public_uid` is the identity; email is an attribute that can move |
| `/auth/email/init` + `/verify` unlimited against a 6-digit PIN | per-email + per-IP limiter, plus a durable PIN lockout |
| no record of logins, failures, or session changes | every one of them appended to `auth_audit_log` |

## Session tokens

`create_session()` mints `secrets.token_hex(32)` and returns it to the caller **only**; the row gets
`crypto.hash_session_token(token)`. Lookup (`get_session_user_id`) hashes the presented token before
it touches SQL, so the plaintext never reaches the database in any query.

The hash is deliberately **unkeyed** SHA-256, not an HMAC under `LEM_SECRET_KEY`: the token is 256
bits of randomness, so there is nothing to brute-force, and keying it would mean a lost or rotated
master key logs every user out. The IP hash IS keyed when a master key exists — an IP is a ~2^32
space that a plain digest does not protect.

The migration rewrites existing rows in place (`UPDATE sessions SET session_token =
LOWER(SHA2(session_token, 256))`), so **nobody is signed out by the deploy**: the browser still holds
the same plaintext token and the server hashes it on the way in. The UPDATE is unconditional on
purpose — a token is 64 hex characters and so is its hash, so length cannot tell them apart, and
Flyway runs a migration exactly once.

## The cookie, and why the SPA sends `"cookie"`

Login sets `lem_session` (`SESSION_COOKIE_NAME`) — `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`,
`Max-Age` = the **absolute** session cap (`SESSION_ABSOLUTE_MAX_DAYS`). The idle window still slides
server-side; a cookie that expired mid-idle-window would sign an active user out.

Roughly 150 SPA call sites pass `session_token` in a body or query string. Rather than rewrite all of
them, `AuthContext` now holds the non-secret sentinel `COOKIE_SESSION = 'cookie'`, and
`api/main.get_session_user_id()` resolves each request in this order:

1. an explicit token that is not the sentinel **and resolves** — non-browser callers, the LinkedIn
   OAuth `state` round trip, the tutorial capture harness;
2. otherwise the request's `lem_session` cookie (read off a `ContextVar` set by
   `session_cookie_middleware`, so handlers that never took a `Request` still get cookie auth).

That `ContextVar` is **module state**, which makes the module's IDENTITY part of the auth path.
`api/main.py` may only ever be imported as `cqc_lem.api.main`. Both `/app` and `/app/src` are
importable in the container, so `src.cqc_lem.api.main` loads the same file a SECOND time as a
distinct module object with its own ContextVars — and serving the app from that copy (`uvicorn
src.cqc_lem.api.main:app`, which is what the start script said until #1354) means
`session_cookie_middleware` publishes the cookie where no `api/routers/*.py` handler can read it.
Cookie auth then returns `None` for every router-served route while the handful of routes still
defined in `main.py` keep working, so **sign-in succeeds and everything after it 401s** — which the
SPA's 401 interceptor turned into "cannot get past the login screen" (the amplification #1358 then
removed: see *A 401 is about the endpoint* below). Nothing raises. The guards are
`_guard_canonical_module()` (CRITICAL on an aliased import) and
`tests/unit/api/test_canonical_module_identity.py`, which pins the uvicorn target in
`compose/local/fastapi/start*`.

A stale explicit token falls **through** to the cookie rather than 401ing: a browser holding a token
from before the cutover is still the signed-in person on that cookie. `current_session_token()`
follows the SAME order — an explicit token only wins there if it resolves — so the two can never
name different sessions for one request. They must not: logout would delete a row that is already
gone and leave the live session signed in, and "sign out all other devices" would fail to match the
caller's own session as the one to keep and revoke it.

`login()` in `AuthContext` verifies the cookie stuck by reading the session back; if that fails (an
`http://` origin with `Secure` cookies, or a browser blocking them) it falls back to holding the
real token, so a valid login is never turned into a lockout. Set `SESSION_COOKIE_SECURE=false` for a
plain-http local origin.

## The parameter is a target, never the actor (issue #914)

`get_session_user_id` only means something on the routes that call it, and until #914 a set of them
did not. `PUT /user/`, `GET|DELETE /posts/`, `POST /posts/bulk_update/`, `POST /update_post/`,
`GET /post_url/`, `GET /dashboard/stats/`, `GET /dashboard/planned-tasks/`, `GET /activity/`,
`GET /user_id/`, `POST /schedule_post/`, `POST /create_weekly_content/`,
`POST /invite_to_li_company_page/`, `POST /automate_reply_commenting` and
`POST /aws_test_get_my_profile/` read the acting account out of an `email` / `user_id` / `post_id`
**request parameter**. The only thing in front of them was the shared bearer token
(`API_ACCESS_TOKENS`), which the SPA shipped in its build (`VITE_API_TOKEN`) — so it was held by
everyone who had ever loaded the page. (**#950 retired that**; see the next section.) `PUT /user/`
was the worst of them: it MOVED the account email given only the current one, which is the whole
account for one query parameter.

Every one of them now resolves the caller through **`require_session_user_id()`** — the 401 wrapper
around the same resolver — and treats what the request named as a target to authorise:

| Helper | Rule |
|---|---|
| `require_session_user_id(token)` | the acting user, or **401**. Nothing below runs without it. |
| `_reject_foreign_email(user_id, email)` | an `email` parameter must be the caller's own → **403** |
| `_reject_foreign_user_id(user_id, target)` | same, by id |
| `_require_own_posts(user_id, post_ids)` | **403** unless `db.user_owns_posts` proves EVERY id |

Three deliberate choices in there:

- **The parameter is checked, not ignored.** Answering a mismatch with the caller's own data would
  be a silent substitution, and a legacy client naming its own address keeps working either way.
- **`user_owns_posts` fails closed.** An empty list and a missing row both answer False — "we could
  not prove ownership" must never be spelled the same way as "they own it". A batch is rejected
  whole: a list is only as scoped as its worst entry.
- **403, not 404-per-id.** Which post ids exist is the enumeration these endpoints used to hand out.
- **An outage is not a permission error.** A database fault raises `db.OwnershipUnprovable` and
  `_require_own_posts` answers **503**. The action is refused either way — that is the fail-closed
  half and it does not move — but "you may not touch these posts" and "we could not find out" are
  different facts. Collapsing them tells a user they lack permission to their own drafts, sends
  on-call hunting an authorisation bug, and files a security-shaped defect through `_deny`'s
  recurrence escalation every time the database blips.

A denied TARGET is logged (`log_warning`, so the recurrence escalation files it) AND audited
(`auth_audit_log`, `AuthAuditEvent.FOREIGN_TARGET_DENIED`) because a caller who resolved a session
and then named another account is a broken client or somebody working this hole. The log line is
greppable; the audit row is queryable per account, which is the shape of the question you actually
ask ("has THIS user been naming other people's accounts?"). Only the KIND of identifier and the path
go into it — never the caller-supplied value, which is somebody else's address. A **401 is neither**,
and deliberately: sessions expire in the ordinary course of things and the SPA polls, so warning on
one would file a defect for working behaviour (`utilities/CLAUDE.md`).

The post-mutating writes carry the same rule twice. `bulk_update_posts`, `soft_delete_posts`,
`update_db_post` and `update_db_post_rejection_reason` take an optional `user_id=` that scopes their
`WHERE` clause, and the API passes it. The check in front is the gate; the scope is what closes the
window between the check and the write, and what makes a future caller that forgets the check
harmless rather than cross-account — which is only true if EVERY write on the table carries it.

`get_post_by_email` is gone rather than deprecated. It turned an ADDRESS into somebody's posts,
which is the exact shape `GET /posts/` used to authenticate on; its one caller resolves the session
now and calls `get_posts(user_id, …)`, so leaving the wrapper behind would keep an address-keyed
reader one import away from the next endpoint.

**The cache in the browser is the other half.** Since 2b the SPA's `sessionToken` is the same
non-secret `'cookie'` sentinel for every account, so a React Query key carrying it carries no
identity at all — sign out, sign in as somebody else in the same tab, and the previous account's
dashboard renders out of the cache. User-scoped keys carry the user id, and `logout()` calls
`queryClient.clear()`, which is the structural half.

`new_email` no longer moves the account from `PUT /user/`: the address moves through
`POST /user/email/change/init|verify`, which PINs the NEW address, is step-up gated, and revokes
every other session. The field stays **declared** on the request model and answers **400** with a
pointer — dropping it would let Pydantic discard it and answer 200, and a silent success on an
email change is how somebody believes their address moved when it did not.

`POST /generate-carousel` was importing `db.get_session_user_id` directly, so it never saw the
cookie sentinel (and no session scope reached it). It goes through the module resolver like
everything else now — **there is one resolver, and a route that imports around it is a bug.**
`tests/unit/api/test_param_auth_scoping.py` is the standing proof: one 401 case and one 403 case per
converted route, each asserting the db call behind it was never reached.

### The one carve-out: `/api/mcp` authenticates itself (epic #2682)

`POST /api/mcp`, the end-user MCP endpoint (`docs/agent-mcp-plan.md`), is the ONE public `/api`
route that authenticates its own caller, and it does NOT go through `get_session_user_id()`. It is
public at the edge by exact match only (`_PUBLIC_API_EXACT` in `api/main.py`, never a prefix, so
`/api/mcp/x` stays gated), and its gate (`api/mcp/gate.py`) is the credential check:

- **Bearer only.** It reads `Authorization: Bearer` and nothing else. A `lem_session` cookie is
  ignored, and a cookie with no bearer is 401 `cookie_only`. A token in the query string is 400.
- **`mcp` scopes only.** The gate resolves the bearer as an ordinary `sessions` row and accepts
  only `mcp` / `mcp_outreach`. Any other scope, `full` included, is the same 401 as an unknown token.

The tools still call the real routes, so every other route keeps resolving through
`get_session_user_id()`. The carve-out is the gate and nothing behind it. The scopes, the
per-worker dispatch secret that makes an `mcp` token useless against raw `/api`, and the test that
pins the carve-out (`test_mcp_identity_carveout.py`; `test_api_route_identity.py` skips public
paths, so it cannot) are in [§ The `mcp` scopes](#the-mcp-scopes--the-users-own-coding-agent-behind-one-gate-epic-2682).

### The MCP OAuth endpoints: a named carve-out (#2692)

Four more exact public paths, for the same reason: `/api/oauth/authorize`, `/api/oauth/token`,
`/api/oauth/register` and `/api/oauth/revoke`. Each authenticates its own caller (a public client
id, a code with its PKCE verifier, a refresh token) and none resolves a session; with `mcp-oauth`
off each is a JSON 404. `test_mcp_identity_carveout.py` pins the exact set.

Consent is NOT a carve-out: `GET`/`POST /api/oauth/consent` resolve through `get_session_user_id()`
and then require the resolved scope to be `full` (a recovery, enroll, machine or MCP session is
403 `session_scope_forbidden`), plus the `lem_oauth_txn` cookie of the browser that started the
flow. `/api/user/mcp-oauth/*` (connected apps) is `full`-only too. All three are in
`FORBIDDEN_ROLE_ROUTES`.

## The `/api` bearer token is a non-browser credential (issue #950)

#914 made the session the identity everywhere, which left `API_ACCESS_TOKENS` **still checked and
no longer sufficient for anything**. It was also still being handed to every visitor: the SPA read
it from `VITE_API_TOKEN`, and Vite inlines a `VITE_*` at build time, so it was a constant in a
public bundle. A secret everyone holds is not a secret — and carrying it as one meant it read as a
layer in threat models it was not one in, and could not be rotated without rebuilding and
redeploying the SPA.

So the SPA ships none, and the token's contract is now written down rather than assumed:

- **The browser never holds it.** `ui/src/api/client.ts` sends no `Authorization` header, the
  Dockerfile has no `VITE_API_TOKEN` ARG, and `.github/workflows/ui-build.yml` enforces both ends:
  it greps `src/` for a `VITE_API_TOKEN` / `VITE_ADMIN_SECRET` read (the diff that reintroduces
  one), then builds with CANARY values for those names and greps `dist/` (the bundle that already
  did). The bundle grep carries a **positive control** — a fixed fake `VITE_POSTHOG_KEY` that must
  be present in `dist/` — because a negative grep only proves something if it could have found
  anything; without it, a change to Vite's inlining would turn the canary into a silent pass.
  (`VITE_POSTHOG_KEY` is deliberately not canaried — a write-only third-party ingest key is *meant*
  to be public, which is exactly what qualifies it as the control.)
- **The middleware asks only "did this caller bring A credential"** — a valid bearer, or the
  `lem_session` cookie. Presence, not validity: the middleware runs before routing and has no
  database, and the route's own `require_session_user_id()` already fails closed. It is an edge
  filter that keeps credential-less traffic off the handlers — and only the naive kind, since one
  arbitrary cookie byte clears it. **It is not authorisation** — a forged cookie clears it and is
  then refused by the route, which is the same 401 from one step further in.
- **Nothing in the check may be a credential no resolver reads (#1357).** An `X-Session-Token`
  header counted here until then, and it was the one entry that could never become a user:
  `get_session_user_id` resolves an explicit token from the `session_token` **field** and has never
  read a header. So a caller following the documentation cleared this gate and was then 401'd by the
  route — the same failure shape as #1354, an error pointing at the wrong thing. The header is gone
  from the check, from `ui/src/api/client.ts`, and from this document; `API_ACCESS_TOKENS` (#950) is
  the non-browser credential and there is no second one.
- **The cookie-less fallback carries the cookie too (#1611).** `AuthContext.login()` falls back to
  holding the real token when the browser refused the httpOnly one — a plain-http origin dropping a
  `Secure` cookie — so that a valid login is never turned into a lockout. Holding it in
  `localStorage` alone was not enough: the token authenticates at the ROUTE (the `session_token`
  field) but this edge check runs before routing, has no database and must not consume a POST body,
  so it saw no credential and 401'd every non-`/api/auth/` request from a session that was perfectly
  live. That reads as a broken app rather than a broken session, and #1358 correctly declines to
  sign anyone out over it. The fallback now also writes `lem_session=<token>` with `document.cookie`
  (`ui/src/utils/sessionCookie.ts`) — on login AND on every boot from a stored real token, since the
  browser that refused the server's cookie may equally drop ours. That is the one credential this
  check and the resolver both already read, and it adds no server surface. It is
  `Path=/; SameSite=Lax`, and necessarily not httpOnly, which `document.cookie` cannot set.
  `Secure` tracks the PAGE: absent on a plain-http origin (a refused `Secure` cookie is the failure
  this exists for, and a browser drops one written from http anyway), present on https — where
  omitting it WOULD widen exposure, because `localStorage` is scoped by scheme and a cookie is not,
  so the live token would ride the first `http://` request to that host in cleartext. Otherwise
  exposure is unchanged: the fallback already held that same raw token in `localStorage`, equally
  readable by a script on the page. CSRF is unchanged too — a cookie-authenticated write still needs
  `X-LEM-Client`, and the fallback's own writes take the explicit-token branch, which no forger
  reaches without the token. The cookie NAME is the server's `SESSION_COOKIE_NAME`, so a deployment
  that overrides that env var must override the SPA constant with it. It is cleared at every moment
  this browser stops holding the session — `clearLocalSession()` (sign-out and session-ended), the
  boot that abandons a stored session, and the start of the next `login()`. The last two are not
  tidiness: a script-written cookie is NOT replaced by the next login's `Set-Cookie` in the very
  browser that refuses that cookie, so a stale one left behind would answer the sentinel probe as
  its own owner and sign the next person in as somebody else. Proven in
  `tests/unit/api/test_cookieless_fallback_session.py` (a read and a write complete with
  `API_ACCESS_TOKENS` set) and `ui/src/utils/sessionCookie.test.ts` (the attributes, `Secure` on
  both sides of the scheme).
- **That safety argument is a TEST, not a paragraph.** Loosening a global edge control is only safe
  while every gated route really does resolve its caller, so
  `tests/unit/api/test_api_route_identity.py` walks the live route table and asserts it: every
  `/api` path outside `_PUBLIC_API_PREFIXES` reaches either the session resolver or the admin
  secret. The two sets are derived by closing over the call graph from `get_session_user_id` /
  `_require_admin`, so a new wrapper counts automatically and a route that leans on the bearer alone
  fails the build. `_NO_IDENTITY_BY_DESIGN` is the one escape hatch and each entry has to argue the
  route reads nothing user-scoped.
- **`API_ACCESS_TOKENS` stays set in production**, rotatable in the server `.env` alone now that no
  build artifact has to match it.
- **`/api/admin/*` is NOT uniformly a two-credential surface, and #950 is why — say so plainly.**
  Eighteen admin routes run on three different gates, and the middleware used to add the bearer on
  top of all of them. All three live in `api/routers/admin.py` alongside the routes since #1154 —
  unlike every other router slice, which reaches the auth kernel as `_main.<name>` at request time,
  these could not: six handlers take `_require_api_and_admin` as a `Depends()` default argument,
  which binds at import time. Nothing outside `/api/admin/*` reads any of them.

  | Gate | Routes | Credentials after #950 |
  |---|---|---|
  | `_require_api_and_admin` | the five `/admin/test/*` runs + `/admin/consolidate-duplicate-comments` + `/admin/task-status/{id}` (6) | bearer **and** `X-Admin-Secret` — it re-checks the bearer itself, so this pair is unchanged |
  | `_require_admin` | `/admin/automation-{pause,resume,status}`, `/admin/fix-video-urls`, `/admin/user/location`, `/admin/regenerate-{carousel,video}`, `/admin/generate-media-variants`, `/admin/youtube-token` (9) | `X-Admin-Secret` **alone** — the bearer was the middleware's, and the middleware no longer demands it |
  | `_require_user_admin` | `/admin/feedback`, `/admin/feedback/{id}/review`, `/admin/youtube-status` (3) | an **admin session** — these are SPA pages, so they never could hold a bearer |

  For the twelve non-`_require_api_and_admin` routes this is a layer removed. It costs nothing
  *today* — every bearer value is public, so a caller who has `ADMIN_SECRET` has one too — but it
  stops being free the moment **#965** rotates them, and that is exactly the kind of book-keeping
  this section exists to keep honest. It stopped being free on 2026-08-07, when #965 rotated them.
  `X-Admin-Secret` is a custom header, so none of the three
  gates is reachable by a cross-site form. `tests/unit/api/test_api_route_identity.py` pins the
  invariant that survives: every `/api/admin/*` route reaches one of the three.

**Rollout, and the part that is not free.** The change is breakage-free in both directions — an old
SPA bundle cached across the release still sends the bearer (still valid), a new one sends the
cookie — but *"still valid"* is doing real work in that sentence. **Every token value that was ever
shipped in a bundle is a known-public credential**, and this PR retires the shipping mechanism, not
the leaked secret: post-merge those values still clear the edge filter, and still pair with
`X-Admin-Secret` on `/api/admin/*`. They keep working only so the cached-bundle window (a browser
tab open across the release — hours, not days; see `docs/spa-deploy-freshness.md`) does not 401. So
the rotation is the second half of the fix, not a nice-to-have: rotate `API_ACCESS_TOKENS` in
`/opt/lem/.env` once that window has passed, and delete the now-unread `UI_API_TOKEN` repo secret.

**Done 2026-08-07 (#965, closed).** `API_ACCESS_TOKENS` was rotated in `/opt/lem/.env`, every app
service recreated (standby and workers first, the active color last), and the `UI_API_TOKEN` repo
secret deleted. Verified at the edge: an old value now answers **401**, a new one clears the filter.
So every token value that shipped in a bundle before that date is dead, and the layer described
above is load-bearing rather than book-keeping. Nothing else needed changing — the one script that
uses a token reads it out of the env file at runtime, and the Postman environment stores
placeholders, not real values.

Every non-browser caller of `/api`, and what it authenticates on:

| Caller | Credential |
|---|---|
| SPA (`ui/src/api/client.ts`) | session cookie — **no bearer** |
| Tutorial capture harness (`marketing/video_tutorials.py`) | drives the SPA with a real session token seeded in BOTH `localStorage` (what `AuthContext` boots from and what rides in the `session_token` field) and the `lem_session` cookie (what the edge gate accepts) |
| Browser extension (`browser_extension/popup.js`) | none — posts only to the public, self-authenticating `/api/user/linkedin-cookie` with the user's `session_token` in the body |
| `scripts/generate_media_variants.sh` | bearer **+** `X-Admin-Secret` (an `/api/admin/*` route) |
| Postman collection (`docs/postman/`) | bearer, from the server `.env` |
| Stripe webhook | none — signature-verified, in `_PUBLIC_API_PREFIXES` |
| LinkedIn OAuth return trip | not under `/api` (`/auth/linkedin/*`), never gated here |
| Celery tasks | in-process; they call `db.py` directly and never loop through HTTP |

`db.update_user` lost its `email=` parameter in the same change. #914 removed its last caller, but
it still moved an account's address with a bare `UPDATE` — no `user_email_history` row, no PIN to
the new address, no session revoke — which is every guarantee `POST /user/email/change/init|verify`
exists to make. `email = %s` is out of `_ALLOWED_USER_CLAUSES` too, so the clause cannot be
reintroduced by a caller alone.

## CSRF

Cookie auth means a state-changing request can now be authenticated by something the browser
attaches automatically, which is the shape CSRF exploits. **Three** things stand between that and a
forged write:

- **`SameSite=Lax`** — the cookie is not attached to a cross-site POST at all. It rides only on
  top-level GET navigations, which is exactly what the LinkedIn OAuth return trip needs and nothing
  more. (`strict` would break that return trip; that is why it is `lax` and not tighter.) Since
  #950 the cookie is the browser's ONLY credential, so its attributes are pinned by test rather
  than by review: `TestSessionCookieAttributes` asserts `httponly` / `secure` / `samesite=lax` /
  `path=/` on what `_set_session_cookie` issues, that an unset or unusable `SESSION_COOKIE_SAMESITE`
  falls back to `lax` instead of 500ing a login, and that the four query-parameter routes below are
  `POST`-only — `Lax` *does* send the cookie on a top-level GET, so a state-changing `GET` would be
  forgeable by a bare link.
- Almost every mutating endpoint is `POST`/`PUT` with a JSON body — a form POST from another origin
  cannot set `Content-Type: application/json` without a preflight, and no CORS middleware is
  installed, so the preflight has nothing to succeed against.
- **The `X-LEM-Client` header** (issue #957) — required on every state-changing `/api` request that
  authenticates on the session **cookie**. This is the layer that covers the four query-parameter
  routes below, where the JSON-body layer does not exist.

The third one is a REPLACEMENT, and what it replaces matters. Between #950 and #957 there were only
two: in deployments with `API_ACCESS_TOKENS` set, `/api/*` also needed the bearer token, and a
cross-site form POST cannot set an `Authorization` header even when the attacker knows the value, so
it *did* work here despite being public. It was worthless as access control and real as a CSRF
layer; #950 retired it from the bundle and traded the second for the first. What #950 put in its
place is not a CSRF layer — the `/api` middleware accepts a session credential, and the browser
attaches the cookie by itself — so #957 restored the layer on its own terms rather than on a
credential's.

**"Almost" is exact, and #914 is why.** Four mutating routes take query parameters and no body —
`POST /create_weekly_content/`, `POST /invite_to_li_company_page/`, `POST /aws_test_get_my_profile/`
and `POST /automate_reply_commenting`. Before #914 they authenticated on a `user_id`/`post_id`
parameter, so the cookie was irrelevant to them; now they resolve the session like everything else,
which is what puts them under this heading at all. A cross-site form POST reaches them without a
preflight, so for those four the JSON-body layer is not there — and each of the four only ever
queues work for the CALLER's own account, so the worst a forged one buys is a job the user could
have started themselves. Even so the layer count is what matters, because a new query-parameter
mutating route inherits it: with `X-LEM-Client` it is **two** (`SameSite=Lax` + the header), where
between #950 and #957 it was one.

**And query parameters are not the only shape the JSON-body layer misses.** A cross-origin caller
can also produce `multipart/form-data` without a preflight (a plain `<form enctype=…>`, or
`fetch(…, {mode: 'no-cors', credentials: 'include'})` with a `FormData` body), and two mutating
routes take exactly that — `POST /user/newsletter-draft/cover` and `POST /avatar/training`, both
`Form(...)` + `UploadFile`. `/avatar/training` is the more expensive one: it spends an avatar
credit and starts a LoRA training run. They are covered because the layer was scoped to **every**
state-changing cookie-authenticated request rather than to the four routes that made the gap
visible — which is the whole argument for that scoping, made concrete. Enumerating "the four" as
the complete no-preflight set would have shipped a layer that missed these two.

### `X-LEM-Client` is not a secret

Its value is a constant in a public bundle (`'spa'`, set in `ui/src/api/client.ts`'s one request
interceptor) and it is meant to be. **The mechanism is that a cross-origin HTML form cannot set a
request header at all**, whatever the value would have been, and setting one from `fetch()` needs a
preflight the server answers nothing to. So the server checks that the header is PRESENT and never
what it says — comparing the value would buy nothing against an attacker who can read the bundle,
and would invite the next reader to rotate it like a token and put it in `.env`.

It is the same property the retired bearer token had, which is why #950 took a layer away without
meaning to — but held by a value that is not pretending to be a credential.

Enforcement is in `api/main._require_client_header()`, called from the **one resolver**
(`get_session_user_id`) on its cookie branch, before the scope check and before anything writes —
the same argument as the session-scope narrowing (#905): the credential this defends against is the
one the browser attaches by itself, so the check belongs where that credential is read, not at ~150
call sites. Refusal is **403 `client_header_required`**, never 401, because a 401 is the SPA's
sign-out signal — corroborated since #1358, but still a sign-out, and "your app is stale" is not one.

It applies to **every** state-changing cookie-authenticated `/api` request, not only those four —
`POST`, `PUT`, `PATCH` and `DELETE` alike. The four are what made the gap visible; covering only
them would leave the next query-only route uncovered, which is the failure this exists to stop.

Two deliberate exemptions:

- **Reads.** CSRF is a forged write; with no CORS the attacker cannot read the response, and
  requiring a header on GET would break the browser's own credentialed navigations (a plain
  `<a href>` download, an `<img>` src).
- **A bearer-authenticated caller.** Scripts, Postman and the admin tooling are not browsers and
  have no ambient credential to forge with. This exemption is for NON-BROWSER callers and is
  permanent — it is not a rollout shim to retire once caches turn over, though it happens to cover
  that too: an SPA bundle cached from before #950 still sends a bearer and no header. A request with
  an explicit `session_token` is likewise untouched — the attacker would have to know it, and it is
  httpOnly.

### The two assumptions underneath it

Both are load-bearing, both are pinned by a test, and both are the kind of thing an unrelated PR
could undo in one line:

1. **The SPA is same-origin with the API — by construction, not by deployment.** The axios client's
   `baseURL` is the RELATIVE `/api`, so every request is same-origin whatever the host (Vite dev
   server, docker-compose, the prod nginx edge), and a custom header on a same-origin request is
   never preflighted. An ABSOLUTE `baseURL` would put `X-LEM-Client` behind a CORS preflight the
   server answers nothing to — breaking every request, not just the writes.
   Pinned by `the baseURL is relative` in `ui/src/api/client.test.ts`.
2. **No CORS middleware is installed.** CORS with credentials would let a genuine cross-origin
   caller ask permission to send this header and reinstate the hole the layer closes.
   Pinned by `test_no_cors_middleware_is_installed`.

A third, smaller one: the request and the session cookie are stamped onto their ContextVars by the
SAME middleware block, so a live HTTP request can never carry the cookie without the request. That
is what makes "no request in scope → no-op" safe rather than a silent bypass, and it is why the
no-op logs at DEBUG (it is the expected shape for every Celery/direct caller, and warning on an
expected no-op files a defect for working code). Pinned by
`test_the_request_and_cookie_contextvars_are_set_together`.

### What is NOT covered by this layer, and why that is fine

`POST /auth/logout` is deliberately outside it — it swallows a failed session resolve so that a
logout always completes, which is the right call for a sign-out. Forced logout is a real if
low-severity CSRF target, and what covers it is the JSON-body layer: `LogoutRequest` is a body
model, so a cross-site form (limited to `text/plain`, `application/x-www-form-urlencoded` and
`multipart/form-data`) cannot produce a request FastAPI will accept.

### On the SPA side

A bundle cached from before this shipped sends no header and gets 403 `client_header_required` on
every write. That is a stale bundle, not a dead session, so `ui/src/api/client.ts` routes it into
the existing stale-chunk guard (`recoverFromChunkError`, issue #743): ONE reload lands on a bundle
that sends the header, and a second failure inside the cooldown surfaces "a new version was
released — please refresh" instead of looping. It never signs the user out — that is the 401 branch,
and is exactly why the refusal is a 403.

`tests/unit/api/test_csrf_client_header.py` is the standing proof, with a refused case per each of
the four routes, per unsafe method, and ahead of the scope check; `ui/src/api/client.test.ts` proves
the header rides on every request out of the one axios client and that the 403 reloads rather than
signs out.

**One env var still deletes the other layer.** `_samesite()` accepts `none` (a browser rejects
anything else, so the resolver has to), and `SESSION_COOKIE_SAMESITE=none` attaches the cookie to
cross-site POSTs. Between #950 and #957 that was the whole defence on those four routes; with
`X-LEM-Client` it is one of two again, which is a reason to leave it `lax` rather than a licence to
change it. Nothing in LEM needs otherwise: the cookie is only ever sent to LEM's own origin, and the
one cross-site arrival that matters (the LinkedIn OAuth return trip) is a top-level GET, which `Lax`
already covers.

If a future change adds CORS with credentials, sets `SESSION_COOKIE_SAMESITE=none`, or adds another
form-encoded/query-only mutating endpoint, this section is the thing that has to be revisited first.

## A 401 is about the endpoint, not about the session (issue #1358)

`/api/auth/session` is the ONE route whose 401 answers "am I signed in?". Every other 401 answers
only "this request was not served" — a route that lost its cookie resolution, a scope narrowing, a
handler asking the wrong question. Until #1358 `ui/src/api/client.ts` promoted any of them to a
global verdict: clear `lem_session`, `window.location.href = '/'`.

That is what made #1354 a lockout instead of a broken panel. `/api/dashboard/stats/` and
`/api/activity/` answered **200** throughout, the passkey login itself returned 200 — and the first
401 from a moved route discarded a session the browser had just been handed, then threw away the
client state that would have explained it. Users reported "cannot log in" for most of a working day
and login was never the thing that was broken. In the database every `sessions` row minted during
the incident has `last_seen_at = created_at + 1s`.

Three properties now, in `client.ts` + `contexts/AuthContext.tsx`:

- **Corroborate before tearing down.** A 401 from anywhere else fires ONE `/auth/session` request —
  deduped across a burst, and skipped entirely when no `lem_session` is held, which is also what
  stops a post-teardown burst from re-asking. Only a 401 back ends the session. A 200, a 5xx or a
  network failure leaves it alone: absence of proof that it died is not proof that it died. The
  original error still rejects, so the failing panel surfaces its own failure. The probe carries the
  stored value in the `session_token` **field**, exactly as `loadSession` does — that field is the
  only place `get_session_user_id` resolves an explicit token from, and since #1357 there is no
  header form of it at all — so a probe without it would carry no credential in the
  cookie-less fallback and 401 about a live session. Normally the value is the `cookie` sentinel,
  which the server ignores in favour of the cookie.
- **The session route's own 401 stays with the auth layer.** `AuthProvider` boots on it (drop the
  stored sentinel) and `login()` answers it by falling back to holding the token — the path that
  exists so a cookie a browser refused is never turned into a lockout. A teardown from underneath
  would break exactly that.
- **No hard redirect.** The teardown is announced as a window event (`SESSION_ENDED_EVENT`,
  `utils/sessionEnd.ts` — the same shape as the chunk-reload notice) and `AuthProvider` performs it
  as a state change. React Router moves the tab to the logged-out tree, client state and error
  boundaries survive, and `sessionEndedReason` gives `LoginModal` something to say. A deliberate
  `logout()` carries no reason — the user knows why that happened.

Proof: `ui/src/api/client.test.ts` (the #1354 shape — session valid, some endpoints 401, some 200,
user stays in; one probe per burst; sign-out once the session route agrees; never a redirect) and
`ui/src/contexts/AuthContext.test.tsx`.

## Per-device sessions

`GET /api/user/security` returns the account's live sessions (row id, label, first/last seen) plus
the recent `auth_audit_log` entries. It never returns a token, a token hash or an IP hash.

`POST /api/user/sessions/revoke` takes `{session_id}` or `{all_others: true}`. Single revocation is
scoped by `user_id` in SQL — an id belonging to another account is a 404, never a cross-account
revoke. Revocation sets `revoked_at`, and `get_session_user_id` refuses revoked rows.

The SPA surface is `SecurityCard.tsx` (Account & Billing section).

## Email as an attribute

`users.public_uid` (UUID, unique, backfilled for every existing row) is the identifier that may
appear in a URL, a log line or a support ticket. The sequential row id stays server-side.

`users.email_verified_at` is stamped only where a PIN was actually consumed — the email-PIN login
and the email change. The **no-mail-provider bypass login deliberately does not stamp it**: nobody
proved control of the address on that path, and 2c's step-up gate is meant to be able to trust the
column.

Changing an address is two calls: `/api/user/email/change/init` sends a PIN **to the new address**,
`/api/user/email/change/verify` consumes it and moves the account. On success every OTHER session is
revoked — an email change is exactly what an attacker does after stealing a session, so taking the
address back has to end those sessions. The move is written to `user_email_history` with the session
that made it.

Two deliberate refusals: an address owned by another account gets the same generic 400 as any other
rejected address (a distinct "already registered" reply would be an account-existence oracle), and
with no mail provider configured the flow is a 503 rather than an unconfirmed change — unlike login,
this flow has no bypass, because proving control of the new address IS the flow.

## Rate limiting

Two layers, deliberately different in kind:

- `utilities/auth_rate_limit.py` — fixed-window counters in **Redis**, per email and per client IP
  (`AUTH_INIT_MAX_PER_HOUR` 5, `AUTH_VERIFY_MAX_PER_HOUR` 10, `AUTH_IP_MAX_PER_HOUR` 30). It **fails
  open**: the API must not stop authenticating people because the broker restarted. A successful
  login clears the counters, so four fat-fingered PINs don't cost the rest of the hour.
- `db.verify_pin_for_email` — a **durable** attempt counter on `email_pin_auth`. After
  `PIN_MAX_ATTEMPTS` (5) wrong guesses the outstanding PIN is locked for `PIN_LOCKOUT_MINUTES` (15),
  and even the correct PIN is refused while the lock stands.

A new `/auth/email/init` clears the unused PIN rows and therefore the lock — that is what the
per-email init limiter bounds. Worst case is ~25 guesses an hour against a 10^6 space.

### Which address the per-IP bucket counts

`_client_ip` reads **`CF-Connecting-IP` first**, and that ordering is load-bearing. Cloudflare sets
that header on everything it proxies and overwrites whatever the client sent, so it is the one value
an attacker cannot choose. `X-Forwarded-For` is only the fallback for a deployment with no
Cloudflare in front: a proxy *appends* to the chain the client supplied, so its first entry is
attacker-controlled — reading that as the client would let one host mint itself a fresh per-IP
bucket per request and write a forged `ip_hash` into `auth_audit_log`. If a different edge is ever
put in front of the app, whatever header IT overwrites is what belongs at the top of that function.

## `auth_audit_log`

Every login (success, failure, rate-limited, PIN-locked), logout, session revoke and email change is
appended by `db.record_auth_event`. `user_id` is nullable on purpose: a failed login against an
unknown address has no account. The write is best effort — an audit failure must never fail a login
— and the raw IP is never stored, only its keyed hash.

## Environment

| Variable | Default | Why you'd change it |
|---|---|---|
| `SESSION_COOKIE_NAME` | `lem_session` | rarely |
| `SESSION_COOKIE_SECURE` | `true` | `false` for a plain-http local origin, or the browser drops the cookie |
| `SESSION_COOKIE_SAMESITE` | `lax` | `strict` breaks the LinkedIn OAuth return trip. **Never `none`** — since #950 `Lax` is the only CSRF defence the four query-parameter mutating routes have, and `none` removes it (see [CSRF](#csrf)) |
| `AUTH_INIT_MAX_PER_HOUR` | `5` | PIN emails per address per hour |
| `AUTH_VERIFY_MAX_PER_HOUR` | `10` | PIN submissions per address per hour |
| `AUTH_IP_MAX_PER_HOUR` | `30` | auth calls per client IP per hour |
| `PIN_MAX_ATTEMPTS` | `5` | wrong guesses before the PIN locks |
| `PIN_LOCKOUT_MINUTES` | `15` | how long the lock stands |

## What 2c changed about this

Phase **2c** shipped: passkeys, TOTP, recovery codes and a step-up gate — see
[`strong-authentication.md`](strong-authentication.md). Three things on this page moved:

- The **email PIN is a bootstrap**, not a login, for an account that enrolled a strong factor.
  `email_verified_at` still means the same thing (a PIN was consumed at that address) — it is
  stamped before the second-factor branch.
- **`/api/user/sessions/revoke` and `/api/user/email/change/init` are step-up gated.** Both are what
  an attacker holding a stolen session does first. An account with no strong factor still passes,
  so nothing changed for a user who has not enrolled.
- **`/api/user/extension-token` now mints an `extension`-scoped session** and is itself step-up
  gated. That scope is what later lets the extension POST a `li_at` without a WebAuthn ceremony it
  could never run.

## The `agent` scope — a credential a machine can hold (issue #1026)

A scheduled headless agent has no way to hold an identity: the `/api` bearer is deliberately not one
(above), the email PIN needs a mailbox, a passkey ceremony cannot be run headless, and a TOTP seed
cannot be re-exported after enrolment. `POST /api/user/agent-token` mirrors the extension token to
close that gap — minted **once, by a human, in the SPA**, behind the same step-up, then held by a
machine. `extension_scope_ok` is deliberately NOT passed to `_require_step_up`: a token that could
mint its successor would never need a human again.

`_AGENT_SESSION_SURFACE` is the list. It reaches the review queues, the settings that decide whether
queueing is safe (`/user/engagement-preferences`, `/user/automation-status`, `/dashboard/stats`) and
the create routes. It reaches **no** credential path, **not** the account mover, **not** session
revocation, and **neither minting endpoint** — a stolen agent token cannot mint its successor or
lock the owner out.

### An agent may queue work; only a human may approve it

(One exact exception, below the guards: an `operator` token on an `internal` or `sandbox` account may
approve an item explicitly; see [The fourth approval guard](#the-fourth-approval-guard--usersaccount_kind).
An `agent`, an `observer`, and an operator on a `standard` account may not, and no machine seat ever
gets the passive `auto_approve` default.)

This **cannot** be a path list — saving a draft and approving one are the same `PUT` — so it is
enforced server-side on the fields that turn a draft into a send. It took three guards, because
there are three ways a row reaches APPROVED and only the first one says "approve":

| Route shape | Reaches APPROVED via | Guard |
|---|---|---|
| the PUTs (`/connection_request`, `/outreach/target`, `/lead_signal`, `/curated/source` are on the agent surface; `/dm` and `/catchup/touch` carry the same guard but are not) | `action="approve"` | `_refuse_agent_approval` |
| the creates (`/schedule_dm`, `/connection_request`, `/outreach/target`) | `status="approved"` at insert time — no `action` field anywhere | `_refuse_agent_approved_status` |
| `POST /connection_request` with no status at all | the account's `connection_request_mode`, which is `auto_approve` **out of the box** | `_agent_scoped()` in the handler |

Guarding only the first left the other two open, and the second is the one that matters most: a
`POST /schedule_dm` carrying `status="approved"` lands a row `auto_check_scheduled_dms` then **sends
to a real person**. The third is worse in a quieter way — it is the guarantee broken by the agent
doing nothing at all, on nearly every account, because the account default is permissive.

**The guard has to run after the session is resolved.** Each guard reads the scope the resolver stamps
on the request. `act_on_curated_source` once called `_refuse_agent_approval` *before* resolving the
caller, so the guard saw no scope and refused nobody: an `agent` token could approve a curated post, and
an operator on a `standard` account could have too. It now resolves the session first.
`test_role_surface_invariants.py::TestTheGuardRunsAfterTheSessionIsResolved` fails if any guarded
handler runs its guard ahead of its session lookup.

**`PUT /user/engagement-preferences` is refused for an agent** (403 `agent_may_not_configure`; the
read still works). The scope surface matches on PATH, not method, so the entry added so the agent
could *read* whether automation was safe granted the write along with it — and that write sets the
approval modes above and every per-day cap. A token that cannot approve one item must not be able to
configure the account into approving all of them. **This is the general hazard of a path-scoped
surface: granting a path grants every method on it.** Check the verbs before adding an entry.

### A queue-only seat edits only what is still pending (issue #2684, MCP W1)

The approval guards stop a machine moving a draft INTO approved. They did not stop it editing or
cancelling a row a human had already acted on: an agent could rewrite an approved DM before it sent,
or cancel an approved invite. A path grants every verb, so the soft-cancel DELETEs counted too. Every
write route below is now **pending-only, in SQL**, for a queue-only seat:

| Route | Pending state |
|---|---|
| `PUT /dm`, `DELETE /dm` | `pending` |
| `PUT /connection_request`, `DELETE /connection_request` | `pending` (one carve-out, below) |
| `PUT /lead_signal` | `new` |
| `PUT /catchup/touch`, `DELETE /catchup/touch` | `pending` |
| `PUT /outreach/target`, `DELETE /outreach/target` | `pending` |
| `PUT /curated/source` (reject) | post `pending` and source `new`/`drafted`, one transaction |
| `POST /update_post/` | `pending` |

- `update_pending_row` (`platform/db/repositories/pending_edits.py`) locks the row with
  `SELECT … FOR UPDATE` and writes `UPDATE … WHERE id = %s AND user_id = %s AND status IN (…)`, so a
  status that moves between the check and the write still refuses the write. A row that has left
  pending is a **409 `edit_requires_pending`** and nothing is written. The locked read decides the
  answer, not `rowcount`. The connection does not set `CLIENT.FOUND_ROWS`, so an identical re-save
  changes zero rows, and it still counts as a success.
- It covers `cancel` and `dismiss` too, not only field saves. A machine never stamps `approved_by`.
- The curated reject (`reject_pending_curated_source`) locks and checks BOTH rows before writing
  either, so it never half-applies.
- **The backfill#44 carve-out** (ruled on #2684): a `PUT /connection_request` carrying
  `recipient_email` and no other field or action may also land on a `failed` row whose
  `failure_reason` is exactly `EMAIL_VERIFICATION_REQUIRED_MESSAGE`
  (`attach_email_to_connection_request`, the same predicate in SQL). It writes the address only, and
  the row stays `failed` until a human retries it. Any extra field takes the PUT back to the
  pending-only rule.
- **`PUT /lead` is a deliberate exception.** Of the agent surface's write routes, it is the only
  edit that is NOT pending-only. A lead is a scored CRM record, not a queued send, and it has no
  pending state. A seat may set its `notes`, manual `stage`, `deal_value` and dismiss/restore flag
  in any state, and none of those dispatches anything (`NOT_AN_APPROVAL_VECTOR` in
  `test_role_surface_invariants.py`). MCP W2's `lem_update_lead` relies on it.
- The rest of that surface's writes are as follows. The four creates (`POST /schedule_dm`,
  `/connection_request`, `/outreach/target` and `/curated/source`) make new rows under the approval
  guards above, not edits. `PUT /user/engagement-preferences` is refused outright
  (`agent_may_not_configure`). The operator adds `/leads/refresh` and the pause.
- **Who is held:** `_edits_pending_only()` is `_agent_scoped() and not _operator_may_approve()`. The
  operator exemption (an `operator` on an internal or sandbox account) keeps the human write path,
  exactly as it keeps the approval verbs and the `operator_approval` audit row. An MCP seat never
  leaves the pending-only path, not even for its internal/sandbox approval (MCP W2): that approval
  is a pending-only write of `status` (plus `approved_by = mcp:<session>`), so it can only move a
  row still waiting for review. A full session is untouched.

Three more rules ride the same seats:

- **Text only, refused rather than downgraded.** On `POST /schedule_post/` and `POST /update_post/`,
  a queue-only seat that supplies any media gets a **422 `machine_seat_text_only`** naming the
  fields (`_refuse_machine_media`). "Media" means a non-text `post_type`, `video_url`,
  `carousel_slides`, `image_url`, an explicit `use_avatar`, or a non-default `video_quality`.
  `status="approved"` is a 403 on both routes. A created post is a PENDING text post.
  - An edit writes `content` and `scheduled_time` only. An existing row's type, media, status,
    avatar choice and rejection reason stay exactly as stored, so a seat can revise a pending
    carousel's caption without stripping its slides.
  - `auto_backfill_missing_assets` selects only video and carousel/document rows, so a text draft
    is never the post it spends media on (`tests/integration/test_queue_only_edits_db.py`).
  - `POST /posts/bulk_update/` refuses every queue-only seat.
  - None of these four post routes is on a machine surface today. The guards are in place before
    one is.
- **A recipient is a LinkedIn profile, stored in one spelling.** Any recipient or target URL a
  queue-only seat names goes through `_normalised_linkedin_profile_url`. That covers
  `/schedule_dm`, `/connection_request` create and edit, `PUT /dm`, and the `/outreach/target`
  create, where it runs before the duplicate lookup.
  - Normalising strips whitespace, accepts `http`, lowercases the host, adds `www.`, and drops a
    query string or fragment (`?originalSubdomain=uk`).
  - The slug may be unicode or percent-encoded.
  - The stored form is `https://www.linkedin.com/in/<slug>/`.
  - Anything else gets **422 `linkedin_profile_url_required`**: another host, a company page, a
    path beneath a profile, credentials or a port in the URL. That includes the exempt operator.
  - A human's URL is neither checked nor rewritten.
  - **Existing rows are never rewritten.** Only a row a queue-only seat creates or edits from
    #2684 on is stored canonically; older rows keep the spelling their scraper or supplier saw.
    `GET /connection_requests`, `/dms` and `/outreach/targets` return stored values unchanged, so
    a supplier such as backfill sees the canonical URL on new rows only.
  - The outreach-target duplicate check therefore matches on the profile, not the string, for a
    queue-only seat. `get_outreach_target_by_profile` compares `profile_url_key`, which is the
    slug, percent-decoded and lowercased (`utilities/linkedin/profile_url.py`). An old
    `https://linkedin.com/in/jane-doe` row is a 409 for a new `…/in/Jane-Doe?originalSubdomain=uk`
    create, not a second row. A human's create keeps today's exact match.
  - `POST /connection_request` and `POST /schedule_dm` have no duplicate check to adjust.
- **The inbound address stays with the human.** `GET /user/engagement-preferences` neither calls
  `get_or_create_reply_inbound_token` nor returns `reply_inbound_address` for any non-human scope
  (agent, operator, observer). The address embeds a bearer secret, and for an account that has none,
  the read MINTS one.

`POST /schedule_post/` now also returns the new row's `post_id`, for every caller.

#### Healthy or broken

Every refusal above leaves one INFO line in the production log, with the code in the message and no
URL or email in it:

```
<UTC stamp> Queue-only seat refused: <code> | user_id=<id> action_type=<queue>
```

The code is one of `edit_requires_pending`, `machine_seat_text_only`,
`linkedin_profile_url_required` or `agent_may_not_bulk_update`. To read a day:

```bash
grep -c 'Queue-only seat refused: ' /opt/lem/logs/cqc_lem_YYYY_MM_DD.log
grep -o 'Queue-only seat refused: [a-z_]* | user_id=[0-9]*' /opt/lem/logs/cqc_lem_YYYY_MM_DD.log \
  | sort | uniq -c | sort -rn
```

- **Healthy:** zero lines, or a few for a seat that tried something it may not do once and then
  stopped.
- **Broken:** a steady run of one code for one `user_id`. That is a machine client retrying a
  refused write, and its owner should fix the client; the guard is working. Watch for a burst of
  `linkedin_profile_url_required` on `action_type=connection_request` right after a release. That
  is the backfill supplier sending URLs the normaliser rejects, so check its URL source before
  touching this code.
- A 409 a human reports is never one of these lines: full sessions do not take this path.

#### Rollback

**The revert is the only lever, by design. There is no flag, and none should be added.** Every
change here narrows what a machine seat may do, so reverting returns the seats to their previous,
wider behaviour and harms no data. A flag would itself be a path back to that wider behaviour, one
that a config change or a mistaken PostHog rollout could take without review. That is exactly the
weakening this change exists to prevent.

- **Schema-safe.** No migration ships with this change, so a revert touches no table.
- **Normal path:** `git revert <merge sha>` on a branch, a PR to `main`, then the normal release.
- **Urgent path:** `release:now` is allowed for this revert (`docs/release-fast-lane.md`). If even
  that is too slow, redeploy the previous release tag from the box, exactly as `docs/DEPLOYMENT.md`
  gives it (as the owner):

  ```bash
  cd /opt/lem && sudo ./scripts/backup.sh          # deploy.sh runs migrations and takes no backup
  sudo ls -t backups/ | grep '^db-' | head -1        # confirm a dump stamped just now exists
  sudo env DOCKER_CONFIG=/home/deploy/.docker bash ./scripts/deploy.sh vX.Y.Z
  sudo chown -R deploy:deploy /opt/lem/.git
  ```

  Use the tag before the release that shipped #2684 as `vX.Y.Z`.
- **Who runs it:** the operator on call, or the owner.
- Rows written canonically before the revert stay canonical afterwards. That is harmless, because
  every reader accepts that spelling.

### The TTL is fixed at mint, and never slid

`create_session(ttl_hours=...)` grants an agent session a long life (`ttl_days`, default 90) because
a weekly agent would find a 24h idle session dead every run. That parameter alone was not enough:
`resolve_session` slides EVERY session to `now + SESSION_IDLE_HOURS`, so the 90-day token was
rewritten to 24 hours on its **first request** — the same failure, now with a parameter that looked
like it had fixed it.

So an `agent` session is the one scope whose expiry never slides. Sliding it by the granted TTL
instead would have been worse: a machine calling on a schedule renews forever, making the credential
with the widest time window the only one with no ceiling. A fixed expiry is a real deadline that only
a human ceremony can extend — which is also why `SESSION_ABSOLUTE_MAX_DAYS` is not applied to it, as
that cap exists to bound a sliding window and there is none to bound. The row stays an ordinary,
per-device revocable session on the Security card, so a long TTL is not a one-way door.

`sessions.scope` is `VARCHAR(32)` and `auth_audit_log.event` is `VARCHAR(50)`, so `agent` and
`agent_token_minted` needed **no migration** — an ENUM would have.

### Cross-project suppliers — who actually holds an agent token

One system holds one today: **`christopherqueenconsulting/backfill`**, the outbound pipeline. Its
sender queues LinkedIn connection targets into LEM through `POST /api/connection_request` on an
`agent`-scoped token (`LEM_AGENT_TOKEN`) behind the `API_ACCESS_TOKENS` edge bearer, and reads
`GET /api/connection_requests` each run for its own dedupe. It deliberately never sends a `status` —
its client carries the "queue, never approve" rule in a comment, and LEM enforces the same rule
server-side regardless. Setup lives in that repo's `docs/DEPLOY.md`; it is the closest thing either
side has to an inter-repo contract doc, so a change to this surface belongs there too.

That is why the surface list above is a **contract, not an internal detail**. Adding a field to a
route on `_AGENT_SESSION_SURFACE` changes what an external system may send us — the live example is
`recipient_email` on `/connection_request` (#1836, paired with
`christopherqueenconsulting/backfill#44`), where a machine supplies a third party's address but a
human still approves every send. Since #2684 that supplier's `recipient_profile_url` must be a
LinkedIn profile URL, stored normalised as `https://www.linkedin.com/in/<slug>/`, and a PUT edits
only a `pending` request, except the address-only attach to an email-challenged `failed` one
(backfill#44, above).

## The `observer` scope — a read-only seat for an operations agent

An operations agent needs to look at the account — the review queues, whether automation is safe,
the dashboard, what happened to the account lately — without borrowing the owner's session or the
shared `X-Admin-Secret`. `agent` is the wrong shape: it carries the create routes, and its surface
matches on PATH, so every verb on a granted path comes with it. `observer` is the same credential
(minted once by a human, step-up gated, fixed TTL, cannot mint a successor) with a different
resolver rule: it is held to **read verbs on every path it reaches**.

`POST /api/user/observer-token` is `agent-token` line for line — human session only,
`_require_step_up` with `extension_scope_ok` **not** passed, `ttl_days` 1–365 (default 90), audited
as `observer_token_minted`. `sessions.scope` is `VARCHAR(32)` and `auth_audit_log.event` is
`VARCHAR(50)`, so there is **no migration**.

### Method-aware scopes

Until this scope every surface was a set of path literals. `_SCOPE_METHODS` adds the missing axis:
a scope listed there is limited to those verbs, and `_scope_allows(scope, path, method=None)`
enforces it in the same place it enforces the path. The verb comes off the request `ContextVar` the
middleware already stamps (`_request_object`), so no handler has to remember anything.

| Scope | Path rule | Verb rule |
|---|---|---|
| `extension`, `enroll`, `agent` | its surface | none — **unchanged, path only** |
| `observer` | `_OBSERVER_SESSION_SURFACE` | `GET`, `HEAD`, `OPTIONS` |

Three details are load-bearing:

- **No readable verb means refused.** A verb-limited scope that cannot learn its verb (no request in
  scope) is refused, never defaulted to "read". It is the same fail-closed rule as an unknown path or
  an unknown scope.
- **The observer surface is deliberately not the agent's.** It is the read half — the six queue
  reads, `/user/engagement-preferences`, `/user/automation-status`, `/dashboard/stats`,
  `/user/linkedin-profile-skills`, `/curated/sources` — plus `/auth/session`, `/app-info`, `/flags`
  and `/user/security` (the account's own device list and recent audit events; never a token, a token
  hash or an IP hash). Every create route is absent. `/health/deep` is not listed: it is public and
  has no session-gated variant.
- **Absent, as for the agent:** every credential path, the account mover, `/user/sessions/revoke`,
  and **all** minting endpoints. Today the only route on the surface with a write verb is
  `PUT /user/engagement-preferences`, which the verb rule refuses; the rule is what keeps the next
  route that shares a path with a read from becoming a write.

A refusal is **403 `session_scope_forbidden`** before the handler runs. What is recorded differs by
scope: an `extension` refusal is **audited** (`session_scope_denied`) and warned, because its surface
is one path and a refusal there cannot be an accident; an `observer` or `agent` refusal is a
**WARNING log line, not an audit row** (`Machine session refused outside its scope`, with `scope`,
`method`, `path` and a salted hash of the session — never the token); an enrolment hold stays DEBUG.
A machine seat reaching something it was not given is a misconfigured agent or a stolen token, and
nobody reads a DEBUG line. No audit row, so a probing agent cannot fill the account's recent-events
list.

### What an observer can read, and the access record

The observer's reads are the owner's queues, so they include **third parties' names, profile URLs
and message text** — see [`agent-roles.md` § Observer data exposure](agent-roles.md#observer-data-exposure)
for the record types, retention (the code purges nothing), and the owner's obligations to any agent or
vendor that receives the data. `GET /user/security` is bounded to the 50 most recent events for every
scope and drops `user_agent` for an observer. `label` on `POST /user/observer-token` takes letters,
digits, space and `._:-` only (max 120): it is shown on the Security card and kept in the audit log.

Reads are not logged one by one. The first successful observer request of each UTC day, per session,
writes one `observer_access` audit row (`utilities/observer_access.py`: a Redis `SET NX` window, fail
open, so an outage records the access rather than failing the read). `last_seen_at` alone says when a
token was last used, not what it read. Rotation, leak detection and the ordered rollback are in
[`agent-roles.md` § Observer incident and rollback](agent-roles.md#observer-incident-and-rollback).

### The route-table invariant

`tests/unit/api/test_role_surface_invariants.py` walks every route FastAPI serves, asks
`_scope_allows` whether each restricted role may reach each (path, method), and fails with the
offending routes if any role reaches a member of `FORBIDDEN_ROLE_ROUTES` (credentials, the account
mover, session revocation, token minting). It also fails if the read-only role reaches any write
verb, if a write-capable role reaches an approval-capable route whose handler no longer contains its
guard (`HANDLER_GUARDED_ROUTES`), or if a reachable write route with an `action`/`status` body field
has not been classified. A new role is one more entry in `ROLE_SCOPES`. The set of roles, who mints
each and what each cannot do: [`agent-roles.md`](agent-roles.md).

## The `operator` scope — a maintenance seat that may approve only on an internal account

An operations agent that does maintenance — look at the queues, re-score the leads, pause the
automation, check a job — should not need the owner's session or the shared `X-Admin-Secret` either.
`POST /api/user/operator-token` mints it exactly as it mints an agent token (human session, step-up,
`extension_scope_ok` not passed, fixed TTL never slid, audited as `operator_token_minted`, no
migration for the scope itself), with two differences that come from what the seat can do:

- **Only an internal or sandbox account, or an admin, can mint one**, and only such an account can use
  one on the admin routes. The seat includes `POST /admin/automation-pause`, which is **global**: it
  stops automation for every user, and only the owner's secret can lift it. A token on an ordinary
  account would be able to switch everyone's automation off and could not switch it back on, so the
  mint answers 403 `operator_not_permitted` (before asking for a step-up) and `_operator_session` re-checks
  the account on every use, failing closed. The pause is also capped for an operator at a finite 0–24
  hours. See [`agent-roles.md`](agent-roles.md#operator-who-may-hold-one-data-exposure-access-record-and-rollback).
- **`ttl_days` is 1–90, default 30**, shorter than the agent's and observer's, for the same reason.

**Surface.** `_OPERATOR_SESSION_SURFACE` is `_AGENT_SESSION_SURFACE` — so every agent guard applies —
plus `_OPERATOR_MAINTENANCE_SURFACE`:

| Route | Why it is in |
|---|---|
| `POST /leads/refresh` | re-scores the caller's own lead pipeline from rows already stored; no LinkedIn call, no send |
| `GET /admin/automation-status` | read the pause and 429-breaker state |
| `POST /admin/automation-pause` | the SAFE direction of the kill switch (it stops automation rather than starting it), but **global across all users** and liftable only with the secret, so internal/sandbox/admin accounts only and capped at 24 hours |
| `GET /admin/task-status/{id}` | read a queued task's state (the one templated entry: `_SCOPE_PATTERNS`, anchored full-match, one path segment). Not scoped to the caller's tasks: the result backend does not record a task's owner, so the limit is documented rather than enforced; the result text is withheld |

Left out on purpose, each because it sends, deletes, spends, rewrites data, or touches a credential:
`/admin/automation-resume` (re-starts what a human may have halted for account safety), every
`/admin/test/*` route (they send comments and DMs), `/admin/consolidate-duplicate-comments`
(deletes), `/admin/fix-video-urls`, `/admin/user/location`, `/admin/regenerate-*`,
`/admin/generate-media-variants`, `/admin/youtube-token`, and every user-admin route. No background-job
RETRY route exists in the API (the only `retry` is the connection-request action, which is an
approval and is guarded as one), and no route flips a feature flag — flags are PostHog-side — so
neither is on the surface.

**Admin routes keep `X-Admin-Secret`.** The three admin routes above gain an alternative: a session
that resolves as `operator` exactly. `_operator_session()` answers False for a full session of a
non-admin user, an agent, an observer, or no session, and those fall through to the secret check
unchanged. The secret works exactly as before on these and on every other admin route; it stays the
owner's break-glass. A non-browser operator should present its token as the `lem_session` cookie (with
`X-LEM-Client` on a state-changing call), not as a `session_token` query parameter, which can reach an
access log; the cookie is also what clears the edge filter when `API_ACCESS_TOKENS` is set.

### The fourth approval guard — `users.account_kind`

The agent has three guards because a row reaches APPROVED three ways. The operator adds a fourth, on
the *account*: an operator may approve only when the account is `internal` or `sandbox`.

| `account_kind` | Operator, explicit approve (`action="approve"`/`"retry"`, create with `status="approved"`) | Operator, no status on an `auto_approve` account |
|---|---|---|
| `standard` (default, every existing row) | refused — **403 `agent_may_not_approve`**, exactly like an agent | queued PENDING |
| `internal` | allowed, and audited as `operator_approval`; the send is **real** (an `internal` account is NOT dry-run) | **still queued PENDING** |
| `sandbox` | allowed, and audited as `operator_approval`; the send is a **dry run**: the lane completes the row without any LinkedIn call | **still queued PENDING** |

A real-person send never auto-approves for an operator: the passive `auto_approve` default speaks
for the human who left it set, not for a machine, on every account kind. `PUT
/user/engagement-preferences` (the approval modes and every cap) is refused for an operator on every
account kind too (`agent_may_not_configure`). `get_user_account_kind` fails closed — a missing row,
a database fault or any value other than the two names reads `standard`. The acting account is the
item's owner: every approving handler scopes the item to the caller's own user id, so another
account's item is a 404 before it is a question.

`users.account_kind` is `VARCHAR(16) NOT NULL DEFAULT 'standard'` (migration
`V20261104170555__add_users_account_kind.sql`, rollback noted in the file). The default means nobody
changes behaviour until a row is set by hand; there is deliberately no API or SPA control to set it.
Its one writer is the owner's command-line tool (`python -m cqc_lem.utilities.account_kind_admin`),
which refuses an admin account and a sandbox account holding LinkedIn credentials; a test walks the
route table to prove no machine role can reach it.

**The sandbox direction is the opposite one.** The reader above reads an unknown kind as `standard`,
the safe answer for an *approval*. For a *send* the safe answer is "do not send", so the send path
reads the kind with a separate, three-valued reader (`read_account_kind`) and allows only a readable
`standard` or `internal`; a `sandbox` account never acts on LinkedIn at all. See
[`agent-roles.md` § Sandbox tenant](agent-roles.md#sandbox-tenant).

**Leaving sandbox.** Because the send path reads the kind when a task runs, flipping an account off
`sandbox` makes everything already queued on it go live, including items an operator approved while it
was a dry run. The owner's tool refuses any move away from `sandbox` without `--allow-leave-sandbox`, and
refuses while the account has queued sends (DMs, connection requests, catch-up touches, lead responses,
outreach-funnel targets, posts) unless `--cancel-queued` cancels them in the same transaction. The
procedure, with the commands and the status each queue is cancelled to, is in
[`agent-roles.md` § Sandbox tenant](agent-roles.md#sandbox-tenant); it applies to a plain flip, not only
to a code rollback.

### Operator audit, access record and refusals

An operator request that is not a read writes one `auth_audit_log` row before the handler runs
(`operator_action`: role, method, path, account kind, client), and an approval writes an
`operator_approval` row (role, whether it came by `action` or `status`, account kind). Reads are not
audited one by one: the Security card shows the account's last 20 events, and a row per poll would
bury every human sign-in. Instead the first successful operator request of each UTC day, per session,
**reads included**, writes one `operator_access` row (scope, path, account kind, session row id; no
body, no address) through the same fail-open Redis window as the observer's. The path it stores is
the literal surface path, or the template `/admin/task-status/{id}` for the one templated entry —
never a concrete task id. Every audit write is best effort and never turns a request into a 500.

An operator refusal is **403 `session_scope_forbidden`** and a **WARNING log line** (the same
`Machine session refused outside its scope` template as the agent and observer, with a salted hash
of the session, never the token), not an audit row.

`POST /user/operator-token` validates `label` like the observer's: letters, digits, space and
`._:-` only, 120 characters at most, because it is shown on the Security card and kept in the audit
log. `GET /admin/task-status/{id}` **withholds the task's result text from an operator**
(`result_withheld: true`): a task's return value can carry whatever the task touched, and an operator
needs to know the job finished, not what it returned. The owner's bearer + secret pair still gets it.

## The `mcp` scopes — the user's own coding agent, behind one gate (epic #2682)

A user's own coding agent (Claude Code, Codex, Cursor, …) connects to `POST /api/mcp` with a URL and
a bearer token. The token is an ordinary `sessions` row, scope **`mcp`** or **`mcp_outreach`**, so
there is no new login and no new credential store. Full plan: `docs/agent-mcp-plan.md` §3.

| Scope | Reaches | Verbs |
|---|---|---|
| `mcp` | `_MCP_READ_PATHS`: the user's own settings, automation state, dashboard, posts, plan, generation status, performance, engagement preferences and DM templates, voice kit, newsletter settings/draft and subscriber counts, plus one templated grant, `GET /posts/{post_id}` (`_SCOPE_PATH_PATTERN_METHODS`). `/user/settings` returns `subscription: null` to any seat outside the human scopes, and the billing row is not read. W2 adds `_MCP_WRITE_METHODS`: `POST /schedule_post/` and `POST /update_post/` (PENDING text drafts) | `GET` on every read path; exactly the write verb each W2 tool sends on a write path (`_SCOPE_PATH_METHODS`) |
| `mcp_outreach` | `mcp` plus `_MCP_OUTREACH_EXTRA_READ_PATHS`: DMs, connection requests, leads, lead signals, catch-up touches, outreach targets, engagement targets (named people) and engagement suggestions (drafts written from strangers' posts). W2 adds `_MCP_OUTREACH_WRITE_METHODS`: `POST /schedule_dm`, `POST`+`PUT /connection_request`, `POST`+`PUT /outreach/target`, `PUT /lead_signal`, `PUT /catchup/touch`, `PUT /lead`, `PUT /dm` (the approval only) | as `mcp`; never DELETE or PATCH |

`mcp_outreach` is opted into at mint (owner ruling O11), because those lists hold other people's
data; its rows are cut to `_OBSERVER_ROW_FIELDS` exactly as an observer's are (`_FIELD_FILTERED_SCOPES`).
What each P3 tool calls, and the drift guard tying those calls to these grants, is in `docs/mcp-server.md`.
Both scopes are in `FIXED_TTL_SCOPES`, `_QUEUE_ONLY_SCOPES` (so the W2 write tools inherit every
approval guard and the `auto_approve` downgrade), `_WARN_ON_REFUSAL_SCOPES` and `_SCOPE_REFUSAL_CODE`.
They are **never** in `_operator_may_approve`. `FORBIDDEN_ROLE_ROUTES` lists `/user/mcp-token`, its
`rotate`, `/activity` and `info` and `/admin/mcp-kill`. Never reachable either: `/user/token_status`,
`/user/security`, `/user/posthog-stats`, `/user/affiliate`, billing, every `/admin/*` route,
`/posts/bulk_update`, `/review/bulk` and every other `/review/*` write, every DELETE, curated
sources (`tests/unit/api/mcp/test_mcp_scope.py`). The one `/review/*` read is
`lem_get_review_queue` (#2690): `GET /review/summary` (counts) on both scopes, and
`GET /review/queue` (the items) on `mcp_outreach` only. Since W2 both scopes are write-capable roles in
`test_role_surface_invariants.py`, so every approval-capable route they reach must refuse in its
handler (`HANDLER_GUARDED_ROUTES`, which now also lists `schedule_post`, `update_post`,
`update_scheduled_dm_endpoint` and `update_catchup_touch_endpoint`), and each role's reach of those
routes is pinned exactly (`CLASSIFIED_REACH`).

### MCP approval — internal and sandbox accounts only (owner ruling O1, W2)

Every MCP write lands pending, with ONE exception: `lem_approve_item` approves a DM, connection
request, lead signal, catch-up touch or outreach target (never a post). It is decided twice:

- **The tool** is listed in `tools/list` and run only when the account's `account_kind` is
  `internal` or `sandbox` (`writes.account_may_approve`, the same `INTERNAL_ACCOUNT_KINDS` set).
- **The route** decides again. `_refuse_agent_approval` grows an MCP branch, `_mcp_may_approve()`, that
  mirrors the operator exemption: for an `mcp`/`mcp_outreach` request it reads the acting account's
  kind once (`get_user_account_kind`, failing closed to `standard`; stamped per request in
  `_request_mcp`), allows `action="approve"`/`"retry"` only on internal/sandbox, and, once the pending-only
  write has moved the row (`_pending_edit_or_raise`), writes an **`mcp_approval`** audit row (role,
  via, path, account kind), the `operator_approval` twin. A refused approval leaves no such row. On a
  standard account it is the same **403 `agent_may_not_approve`** an agent gets.

Two deliberate differences from the operator: `_refuse_agent_approved_status` has NO MCP branch,
so a create asking for `approved` is refused on every account kind; and the approval itself is a
**pending-only write** (`update_pending_row`): approving a row already approved, sent, canceled or
failed is 409 `edit_requires_pending` and dispatches nothing. Each handler adds the approval's
columns (`_mcp_approval_fields`: `approved_by = mcp:<session id>`, never `user:<id>`, and
`approved_at`) and runs its side effects (the stale-DM slot reset, the lead-reply dispatch) only
around that write. `_agent_scoped()` stays True, so the passive `auto_approve` default never
opens. Pinned by `TestMcpApprovesOnlyOnInternalOrSandboxAccounts` and
`tests/unit/api/mcp/test_mcp_write_tools.py`.

### The audience binding — an MCP token is dead on raw `/api`

The tools (P3) call LEM's real routes through an in-process ASGI loopback, so those routes see an
ordinary cookie request. A stolen `mcp` token sent straight at `/api` would otherwise skip the kill
switch, the rollout flag, every limit and the access record. So each worker draws a random secret at
import (`api/mcp/dispatch.py`), the loopback sends it as `X-LEM-MCP-Dispatch`, and `_scope_checked`
refuses an mcp-scoped session without it: **403 `session_scope_forbidden` and a WARNING, before the
path check and before anything is written.** The secret never leaves the process (the loopback's
transport is `ASGITransport`, never a network one) and a restarted worker draws a new one.

### The identity carve-out — the gate resolves its own bearer

Every `/api` route learns its caller through `get_session_user_id()` (#914). `POST /api/mcp` is the
**one** exception. It is public at the edge by exact match (`_PUBLIC_API_EXACT`, never a prefix, so
`/api/mcp/x` stays gated), reads only `Authorization: Bearer` (an outer `lem_session` cookie is
ignored; a cookie with no bearer is 401 `cookie_only`), and resolves the token itself with
`resolve_session_checked`, imported through the `cqc_lem.utilities.db` facade. It admits **only**
the two MCP scopes: any other live session is the same 401 `invalid_token` and a WARNING. This is
the only path in `api/` other than `get_session_user_id` that calls a session resolver directly, and
`tests/unit/api/mcp/test_mcp_identity_carveout.py` fails the build on a third
(`test_api_route_identity.py` skips public paths, so it cannot see this one).

`resolve_session_checked` exists because `resolve_session` answers None for a database fault, which
for the gate would read as "invalid token, create a new one". It raises `SessionStoreUnavailable`
instead, and the gate answers **503 `mcp_unavailable`**. The gate calls it with
`mutate_scopes=MCP_SESSION_SCOPES`, so a session of any other scope presented there is only READ: its
idle window is not slid and `last_seen_at` is not touched. It also returns the row id and expiry for
the request's `McpPrincipal`. For the mcp scopes only, `last_seen_at` is written at most once every
60 seconds (`MCP_LAST_SEEN_THROTTLE_SECONDS`), because one tool call resolves its token at the gate
and again on every inner call; every other seat is unchanged.

The gate's order after the HTTP checks (`api/mcp/gate.py`): a token in the query string is 400, and
one that resolves to **any** session is revoked on the spot, audited `mcp_token_exposed` and its owner
emailed (WARNING, never the value); then two failure buckets, per client address (60 a minute) and
per (address, token digest) (30 a minute), checked BEFORE the session lookup so a flood of random
tokens never reaches the database (query-string lookups run under the per-address one too, at most 4
values a request); resolve; the `mcp-server-enabled` flag (403 `mcp_disabled`); concurrency (2 per
user, 8 per worker); the per-user tool-call budget; the principal; and the once-a-day `mcp_access`
row. Every Redis-backed limit fails CLOSED (503); `MCP_RATE_*` set to 0 refuses all. Every counter is
created with its TTL (`SET NX EX`, then `INCR`), so a refused attempt never refreshes it and none can
exist without one. Everything from the first concurrency slot to the SDK's last byte runs inside ONE
try/finally that returns both slots on every exit, cancellation included.

### Minting, rotating, revoking

`POST /api/user/mcp-token {label, ttl_days, outreach}` (`api/routers/mcp_tokens.py`) is the observer
mint tightened: 404 while the rollout flag is off for the account; a human session; **a strong factor
first** (403 `mcp_needs_strong_factor`, owner ruling O3 — the check runs before the ceremony); then
`_require_step_up` with `extension_scope_ok` **not** passed; `ttl_days` 1–90, default 30, fixed at
mint (O2); at most 10 live MCP tokens (409 `mcp_token_limit`), counted and inserted in one
transaction that holds the user's row lock (`create_session_within_cap`), so concurrent mints cannot
overshoot it; and 10 mints an hour (429, a Redis limiter that fails open). The token
is `lem_mcp_` + 64 hex, so a leaked one is recognisable; the stored hash covers the whole string.
Every mint is audited `mcp_token_minted` and emailed to the owner; a failed email never fails the
mint. `POST /api/user/mcp-token/rotate {session_id}` runs the same ceremony, checks ownership and
scope in SQL (`get_owned_session`), **revokes the old token first**, then mints one with the same
label, scope and TTL (`mcp_token_rotated`, emailed). `GET /api/user/mcp-token/info` lists the account's MCP
tokens with no token or hash, live ones first so a live token never drops off the list, plus
Redis activity counts that are null, never 0, when unreadable. The Security card's recent events
leave out every `mcp_*` row (`list_auth_audit_events(exclude_prefix="mcp_")`), so an agent's access
and mint rows cannot push the account's human sign-ins out of its window.
Revoking one is `POST /user/sessions/revoke`, as for every session.

Fleet-wide controls are owner-run: `POST /api/admin/mcp-kill {on}` (admin human session, step-up,
audited `mcp_kill_toggled`, hidden from the schema) or `scripts/mcp_kill.py on|off|status` sets the
`mcp:kill` key; `scripts/mcp_revoke_all.py --reason <why> --yes` revokes every MCP session with one
`mcp_sessions_revoked` row per user, in the same transaction. `sessions.scope` is `VARCHAR(32)` and
`auth_audit_log.event` `VARCHAR(50)`, so none of this needed a migration.

## The docs surface lives inside `/api` (issue #1020)

At the FastAPI defaults the docs surface sits at `/docs`, `/redoc` and `/openapi.json` — **outside**
`/api`, so the credential gate (which only inspects paths starting with `/api/`) never saw it and
all three were served to anyone. The app now declares `docs_url="/api/docs"`,
`redoc_url="/api/redoc"`, `openapi_url="/api/openapi.json"`, which puts them on the same side of
that boundary as everything they describe; they are then re-opened **deliberately** as leaf entries
in `_PUBLIC_API_PREFIXES` rather than by accident of routing.

Three details are load-bearing:

- **`swagger_ui_oauth2_redirect_url="/api/docs/oauth2-redirect"` must be set explicitly.** FastAPI
  defaults it to the literal `/docs/oauth2-redirect` and does NOT derive it from `docs_url`, so
  moving `docs_url` alone strands the helper outside `/api` and breaks Swagger's Authorize flow
  silently.
- **The old paths 301 to the new ones** (`_DOCS_REDIRECTS`), registered before the SPA catch-all —
  which would otherwise answer them with `index.html`. Permanent, matching the `/assets` redirect,
  so bookmarks, README links and Postman imports keep working.
- **`_hide_admin_routes_from_schema()` keeps every `/api/admin/*` operation out of the published
  schema.** It walks the route table and flips `include_in_schema`, rather than decorating eighteen
  routes with `include_in_schema=False`, because that failure mode is silent: a nineteenth admin
  route added later would publish itself and nothing would say so. The count is logged
  (`_ADMIN_ROUTES_HIDDEN`) so "nothing to hide" reads differently from "the walk matched nothing",
  and `test_no_admin_route_appears_in_the_public_schema` checks the outcome.

**Hidden is not gated.** The admin routes' auth is exactly what it was — `X-Admin-Secret` and, for
the engagement test routes, the bearer alongside it. What changed is that the public schema no
longer hands a prober the list of paths to aim at, and that Swagger's *Try it out* can no longer
drive them. Use curl or the checked-in Postman collection instead:
[`TESTING_ENGAGEMENT_API.md`](TESTING_ENGAGEMENT_API.md).

### What the published schema says a route RETURNS (issue #1219)

Every route answers with the same envelope, `ResponseModel` in `api/models.py`. Its `detail` was
`Any`, which is exactly nothing to a reader of a now-public schema: 130-odd operations all documented
the same empty object. `ResponseModel` is now generic, and each handler's return annotation names the
payload it actually produces — `ResponseModel[str]` for a message, `ResponseModel[dict[str, Any]]`
for an object, `ResponseModel[list[dict[str, Any]]]` for an array, `Optional[...]` where `None` is a
real answer ("nothing is queued") rather than an error.

Two properties are deliberate:

- **The parameter is a CONTAINER type, never a per-route field model.** FastAPI serializes the
  response *through* the annotation, so a model with named fields would silently DROP every key it
  does not declare — a documentation change that quietly deletes data the SPA reads. The container
  types narrow the schema while leaving the response bytes identical, which is why the OpenAPI diff
  for #1219 is `$ref` changes and nothing else.
- **Bare `ResponseModel` is still valid and still means `Any`.** Pydantic treats an unparametrized
  type variable as `Any`, so nothing had to change at once and a caller constructing the envelope by
  hand is unaffected. What catches a new un-annotated route is
  `test_no_operation_still_points_at_the_any_envelope`: the bare component is no longer referenced by
  any operation, so re-introducing it fails. `ResponseModel[Any]` is the escape hatch — exempted by
  name in that test file — and it says "this route genuinely has no one shape" on purpose.

The annotation is a runtime contract, not a comment: `ResponseModel[str]` returning a dict is a 500,
not a lax response. `test_no_literal_return_contradicts_its_annotation` reads the handlers' literal
`detail=` returns back out of the source, so that drift fails in the unit lane instead of on the
branch nobody exercised.

#### The SPA's types are GENERATED from that schema (issue #1446)

The published document is now the source of the SPA's response types, so a route and the browser
code reading it cannot drift silently. Three artefacts, all committed:

| Artefact | Written by | Read by |
|---|---|---|
| `src/cqc_lem/ui/openapi.json` | `poetry run python scripts/dump_openapi.py` | the generator |
| `src/cqc_lem/ui/src/api/schema.ts` (+ `schema.stamp.json`) | `npm run gen:api-types` (openapi-typescript, pinned in `package.json`) | the SPA |
| `src/cqc_lem/ui/src/api/types.ts` | a human, once | every call site |

**After changing any route's shape, run both commands and commit all four.** The dump imports the
app directly — no server, no database — and takes `app.openapi()` *after*
`_hide_admin_routes_from_schema()` has run, so `/api/admin/*` stays out of a file that ships to the
browser as types.

`tests/unit/api/test_openapi_snapshot.py` holds the whole chain from the REQUIRED Unit Tests lane.
App → snapshot is exact (the bytes are re-rendered and compared). Snapshot → TypeScript is checked
through `schema.stamp.json`, the hash of the schema the generator last ran on — that lane has no
node, so it cannot re-run the generator, and the stamp is what makes "regenerated one, forgot the
other" fail there anyway. `npm run check:api-types` re-runs the generator and diffs, which is the
exact answer wherever node is available.

`api/types.ts` is the only hand-written piece: `ApiEnvelope<T>` takes `status_code` from the
generated envelope component, and `GetDetail<'/api/…'>` picks a documented payload out of `paths`.

**Narrowing a payload beyond `Record<string, unknown>`** — which is where a `dict[str, Any]`
`detail` lands — is a documentation-only change, never a serialization one. Give the route
`responses={200: {"model": ResponseModel[X]}}` with `X` from `api/response_schemas.py`: FastAPI
uses it for the schema and keeps serializing through the return annotation, so every key the
handler returns is still on the wire, including ones no model declares. The rule that makes it safe
is that the model must be *derived* from what the handler really returns — the stored columns, or
the literal dict in the source — which is what `tests/unit/api/test_response_schemas.py` proves for
each one. A field documented but not returned is worse than an undocumented one: the SPA generates a
type from it and reads `undefined`. The same rule decides REQUIRED: `= None` on a model field
documents "may be absent" (`key?:` in the generated TypeScript), not "may be null" — so a key the
handler always writes is `Optional[X]` with no default, and only a genuinely partial record (the
Redis-backed ones, `extra="allow"`) keeps its defaults. On the payloads a PUT writes back whole, a
key the SPA is allowed to omit is a column a partial save resets.

Every payload the SPA reads is narrowed this way as of issue #1538 — the nine account-page reads
(engagement targets, story bank, DM templates, newsletter settings/subscribers/draft, groups, group
post draft, lead magnet) plus the dashboard's counters, planned tasks and activity feed and the
Content Studio's post page. Nothing in `ui/src/pages/account/types.ts` that names an endpoint
payload is hand-written any more; what stays there is the constants (`WEEKDAYS`,
`TARGET_CATEGORIES`, `STORY_KINDS`, `DM_EVENTS`, `CATCHUP_EVENTS`, `csv`/`parseCsv`) and one
`Editable<Row, Written>` helper. That helper exists because two of those payloads are also EDITED:
the roster and story-bank cards build rows that have never been saved, so the automation-owned
columns (`id`, the rotation counters, the follow/connect ladder) do not exist on them yet. It keeps
exactly the fields the matching PUT writes required and lets the rest be absent — every name and
type still coming from the schema. Widening one to a plain `Partial` would reintroduce the original
bug: the PUT replaces the whole row, so a droppable editable field is a column a save resets.

A `Literal[...]` in a response model is a second copy of a MySQL ENUM or a `StrEnum`, and it earns
that by giving the SPA a real union instead of `string` (the roster's badge logic is checked at
compile time off it). `TestTheDocumentedVocabulariesAreTheStoredOnes` pins every one of them against
the tuple or enum the writer uses, so the copy cannot drift. Where the server does NOT enforce a
vocabulary — the newsletter `cadence`, a post `status` — the model stays `str`, because documenting
a closed set nothing closes is the same kind of lie as documenting a field nothing returns.

The other unauthenticated surface, `GET /health/deep`, was trimmed in the same issue: it returns
**counts only** — no worker or queue names — and `"status":"healthy"` stays the first key of the
response, which is a monitor contract. See [`stack-watchdog.md`](stack-watchdog.md).
