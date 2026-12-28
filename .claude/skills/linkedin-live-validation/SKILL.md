---
name: linkedin-live-validation
description: Use when a LinkedIn selector, scrape, or automation flow may have drifted, or before/after changing Selenium selectors — how to run the read-only live probe inside the selenium worker and read its JSON report.
---

# Live LinkedIn selector grounding

> **Who may RUN the probe: the owner.** Pipeline agents run under a `dontAsk` permission profile
> that denies the `sudo docker exec` the probe launches through, so an agent that needs a live
> reading asks for the run in a Decision Comment. Since #1301 the probe is also safe by MECHANISM —
> before it, "read-only" was a property of the prose while headless lanes ran with
> `--dangerously-skip-permissions`. The three mechanisms:
>
> 1. **It cannot write.** `install_read_only_guard()` patches Selenium the moment the session is up
>    (signing in is the one step that legitimately types — credentials and the emailed PIN — through
>    production's own login path), so for every probe that follows: no
>    printable character can be typed anywhere (every LinkedIn write starts with typed content) and
>    no control whose own label commits something — Post, Send, Publish, Connect, Invite, Withdraw,
>    Follow, Like, Join — can be clicked, via `WebElement.click`, `ActionChains` **or**
>    `arguments[0].click()`. There is no override flag. Escape still closes a composer.
> 2. **It cannot spend rate budget behind the breaker's back.** The 429 breaker and the manual
>    automation pause are read BEFORE Chrome opens and fail **CLOSED** — an unreadable breaker
>    refuses too. **There is NO override flag.** A breaker stuck open is cleared at the breaker
>    itself — the state this reads — never by teaching the probe to ignore it.
> 3. **It cannot take a production Chrome slot.** `--require-debug-node` pins the session to the
>    watchable Grid node and refuses if it is unavailable. **Agents must always pass it.** That node
>    offers 2 sessions (one probe + one MCP browser); a third is refused in about a second rather
>    than queued, so a refusal is fast and unambiguous. The Selenium MCP browser
>    (`selenium-lem` in `.mcp.json`) is pinned there too, with no opt-out.
>
> **Being off the pool is not being safe.** The debug node reaches the same live LinkedIn on the
> same real account — it protects production CAPACITY, nothing else. Conditions 1 and 2 protect the
> **probe**; the Selenium MCP browser (`selenium-lem`) is pinned to the same node for capacity isolation
> but is interactive and NOT read-only-guarded, so it must be treated as a live browser you drive by
> hand. Do not use it to post, comment, send invites/DMs, or change settings.
>
> **A refusal is a WAIT, not a failure.** Exit code **75** with a fenced JSON `refusal` block naming
> `rate_limit_breaker_open` / `rate_limit_breaker_unreadable` / `debug_node_unavailable` /
> `debug_node_pin_unsupported`. Re-run later; do NOT open a `needs-human` on the first one.
>
> **Still an escalation (`needs-human` + a Decision Comment):** anything needing a WRITE on
> LinkedIn (posting, commenting, sending an invite or DM, changing a setting) — no flag makes that
> possible; a breaker that stays open across repeated attempts; and any probe run that needs a
> credential or an account decision. The **Fix invariants** below apply to every agent and need no
> probe run at all.
>
> The agent form of the command (note the flag, and that 75 means wait):
>
> ```bash
> sudo docker exec -i celery_worker_selenium python - --user-id 1 --require-debug-node --feed-sort \
>     < scripts/linkedin_live_validation.py
> ```

The probe (`scripts/linkedin_live_validation.py`) is **read-only** — it navigates and reads, posts/comments/changes nothing. `scripts/` is not baked into the image, so pipe it in on stdin — **from the checkout you are validating**, not whatever directory the shell landed in (`/home/lem/linkedin_engagement_manager` tracks `main`, so a branch's new capture is absent there and its report key never appears). Every report names the piped copy's optional captures in `probe_script.capabilities`: a capability listed there but missing from a surface means the PAGE had nothing, a capability absent from that list means the SCRIPT had nothing.

```bash
sudo docker exec -i celery_worker_selenium python - --user-id 1 \
    --post-url 'https://www.linkedin.com/feed/update/urn:li:activity:<id>/' \
    < scripts/linkedin_live_validation.py
```


### `--clean-jar`: is the 429 the stored jar or the client?

```bash
sudo docker exec -i celery_worker_selenium python - --user-id 1 --require-debug-node --clean-jar \
    < scripts/linkedin_live_validation.py
```

Run it from the checkout you are validating, **once**, after the breaker has cleared (it runs alone, with no other probe flag, and re-running it while the account is throttled only adds requests).

- **Prerequisites:** the `celery_worker_selenium` container and the debug node are up, the user has a stored `li_at` and a saved, working proxy, no other session holds the account, the session window is open, and the 429 breaker and manual pause are clear (they are read first and fail closed).
- **Outcomes:** exit **0** with a `clean_jar` block means read `state` and `attribution` — exit 0 does **not** mean healthy (`drift` and `unknown` also exit 0). Exit **75** with a `refusal` block means wait and re-run (`debug_node_unavailable`, `session_deferred`); `proxy_required` means fix the user's saved proxy first. A traceback with no JSON means nothing was written and the browser is closed by `finally` once the probe started; step 2 may already have sent `li_at`, so confirm the session (below) before any re-run, and do not re-run if you cannot. Paste only the JSON between `REPORT_JSON_BEGIN` and `REPORT_JSON_END` into a public issue, never stderr or a traceback (a WebDriver error can name the node's host and port).
- **Session risk and recovery:** step 2 sends the stored `li_at` without its companion cookies. LinkedIn may end that session (unconfirmed), and reverting the code does not undo it. If it does, the engagement lanes stop signing in until a fresh cookie is saved. **Confirm after every run that reached step 2, including one that ended in a traceback:** `clean_jar.class` = `signed_in` shows `li_at` worked at run time; for any other result, once the breaker clears, look for a sign-in recorded later than the run ([docs/linkedin-session-health.md](../../../docs/linkedin-session-health.md)). The manual pause (and the breaker) blocks every lane sign-in before cookies load, so no new sign-in is recorded while either is on, and its absence then does not mean the session is gone. To confirm: do not pause yet, or lift the pause with `POST /api/admin/automation-resume`; wait for the breaker to clear and a lane to run; then read the last sign-in time on the Account page's sign-in card or `GET /user/linkedin-signin-status`; pause again if needed. Until then do not re-run the probe. If the session is gone, the account owner supplies a fresh cookie by [docs/LINKEDIN_COOKIE.md](../../../docs/LINKEDIN_COOKIE.md). After a `drift` result, once the session is confirmed or given up, consider pausing automation, because this probe writes no breaker state: `POST /api/admin/automation-pause?hours=N` with the `X-Admin-Secret` header, undone by `POST /api/admin/automation-resume` ([docs/AUTOMATION_COOLDOWN.md](../../../docs/AUTOMATION_COOLDOWN.md)).
- **Control signal:** the control counts as the login form when the production credential-form locators (username and password, polled for a few seconds because the fields mount after load) match a displayed element (`control.login_form_signal` = `locator`, and `login_form_found` is true), OR, failing that, the page text carries the sign-in wording plus "email or phone" plus "password" (`login_form_signal` = `body_text`, `login_form_found` false). `none` means neither matched.
- **Reading it (the grading table):** with the control rendered by EITHER signal, a conclusive clean-jar read is never `unknown`: clean jar `signed_in` = `ok` / `other_stored_cookies` (the OTHER stored cookies are the cause); `rate_limited_429`, `redirect_loop`, `challenge` or `signed_out` = `drift` / `li_at_or_client` (`signed_out` means `li_at` is stale or rejected, the others that it is throttled or walled, so `li_at` itself or the client); a clean-jar `transport_error` or an unrecognised read stays `unknown`/`undetermined` (re-run only after the session is confirmed, below). `unknown` with `client_or_egress` = the control itself was a 429, a loop or a transport error; with `undetermined` = the control rendered a page that matched neither signal (`login_form_signal` = `none`), no `li_at` was stored or readable, or `li_at` was not present in the browser after install (`clean_jar.class` = `cookie_install_failed`, step 2 not run), so check the page, the stored session or the cookie rather than blaming the client.
- **What the report can carry:** cookie NAMES only, never a value. Free text can appear in `final_path`, `body_sample`, the refusal `detail` and the breaker `reason`; the last two are fixed text or masked, and the first two are masked as follows: `final_path` (at most two path segments, long ids masked, nothing after `/in/`) and `body_sample` (200 characters, emails / addresses / foreign hostnames / long tokens masked; the cookie-less control page is always sampled, the clean-jar page only when it is a short error page of at most 600 characters, so a long rendered page that merely quotes an error string is WITHHELD along with every signed-in, challenge, signed-out or unrecognised page). Re-read the JSON before pasting it into a public issue.

Flags (combine as needed): `--user-id` (default 1) · `--surfaces` (print the surface → probe coverage matrix as JSON; no browser, no network) · `--sweep` [+ `--sweep-profile-url`] (every target-free probe in ONE session — what the weekly drift cron runs) · `--post-url` (own-post render + stats) · `--probe-composer` (composer controls, opens then Escapes) · `--comment-outcome-url` + `--our-slug` + `--comment-text` (comment-outcome readability) · `--dm-thread-url` + `--dm-thread-name` (thread resolution) · `--article-editor-url` (newsletter editor; never clicks Next, so `publish` grades UNKNOWN not MISSING) · `--feed-sort` (Recent-sort control) · `--reaction-probe` + `--reaction-cards N` + `--reaction-open-menu` · `--roster-follow <profile-url>` (top-card Follow/Following control on a roster target's activity page, #962 — resolves and describes it, clicks nothing) · `--roster-connect <profile-url>` (what that same top card says about our CONNECTION — Pending / 1st-degree / Message, #979 — read-only, sends no invite) · `--appreciation-sources` (Recommendations Received + mentions notification feed, #968 — reports per card what the appreciation-DM triggers would do; messages nobody, claims no ledger row) · `--sent-invites` [+ `--sent-invite-days N`] (pending sent invites and how their "Sent … ago" stamps parse, #969 — withdraws nothing; zero rows is graded against the page's own empty state, so a clean account and a rotated anchor read differently) · `--connect-dialog <profile-url>` (custom-invite URL renders the dialog? plus every "Invite … to connect" control naming SOMEONE ELSE, #1012 — never clicks Send or an Invite control) · `--profile-scrape <profile-url>` (name/headline/degree badge vs the page's own text; use a 2nd/3rd-degree profile or the degree half reads `degree_grounded: false`) · `--profile-experiences <profile-url>` (what the rebuilt experience parser reads off `/details/experience/`, beside the raw lines and every rung's hit count, #970) · `--catchup-cards` (#964) · `--group-composer <group-id>` (opens the share box, never clicks Post) · `--group-membership [<group-id>]` (#1052 — the groups directory as the shipped sync reads it, plus one group page's own join/leave controls; defaults to the first DB-enabled group, clicks nothing, joins/leaves nobody) · `--group-feed-composer [<group-id>]` [+ `--group-feed-cards N`] (#928 — walks a GROUP feed and reports per card whether the comment composer `auto_comment_in_groups` needs resolves, with `_COMMENT_ACTION_LOCATORS` hit counts and whether #916's `_single_post_scope` widening is what found the box; runs the home feed as a control, defaults to the first DB-enabled group, opens each composer and Escapes it, types and submits nothing) · `--company-invite` [+ `--company-url`] (credits/invitee rows/checkboxes; ticks nothing, never clicks Invite) · `--permalink-comment <post-url>` (card → Comment action → composer on a post permalink, #966 — opens the composer and Escapes it, types and submits nothing) · `--clean-jar` (attributes a feed 429 to the stored cookie JAR or the Selenium CLIENT in one read-only run, **alone** — it cannot combine with another probe or `--sweep`: STEP 1 opens the public login page with NO cookies (control); STEP 2 installs ONLY the stored `li_at` + `JSESSIONID` in a fresh browser and opens `/feed/`. Report block `clean_jar`: `control.class`, `clean_jar.class` (`signed_in` / `rate_limited_429` / `redirect_loop` / `transport_error` / `challenge` / `signed_out` / `unknown`), each with the final URL path (no query) and a masked 200-char body sample (the cookie-less control page is always sampled; the clean-jar page only when it is a short error page, and it is withheld for signed-in, challenge, signed-out or unrecognised pages), plus `state` and `attribution`; `clean_jar.class` can also be `not_run_control_blocked`, `cookie_install_failed`, `no_stored_li_at` or `stored_cookies_unreadable`. `ok` = the other stored cookies are the cause; `drift` = `li_at` itself or the client; `unknown` / `client_or_egress` = the control was a 429, a loop or a transport error, so the block follows the client or its egress (step 2 is then skipped on a 429 or loop); `unknown` / `undetermined` = the control matched neither login signal, no `li_at` was stored or readable, `li_at` was not in the browser after install, or the clean-jar read was a transport error or unrecognised (see the grading table above). It signs in with nothing, persists no cookie, writes no breaker state and prints cookie NAMES only; the breaker is still read first and fails closed) · `--watch` (the noVNC debug node — the default since #1301, so this flag now only says so out loud) · `--require-debug-node` (refuse rather than fall back to a production Chrome slot — **agents always**).

Reading the report: a run that refused carries `refusal` and NO surfaces — read `reason` and
`wait_seconds`, then re-run; it grounds nothing. A run that started carries `read_only_guard`
(what the guard refused, plus `unlabelled_clicks` — presses on controls with no readable label,
the one thing the click half cannot classify) and `breaker`. Otherwise: every probe carries a
three-state `state` next to its prose `verdict` — `ok` (chain resolved), `drift` (the PAGE shows content the locator can't see — the only state the weekly cron files an issue for), `unknown` (page didn't render; grounds nothing, never filed). A `post_stats` signal sourced from `none` while the analytics page plainly shows a number = layout drift — the `*_lines` arrays hold the new layout; update the selector rows in `docs/sdui-selenium-notes.md`. Paste the JSON into the issue.

Fix invariants: locators are `data-testid` / `aria-label` / href / TEXT — **never class names**. Composer lookups scoped to their OWN card (`_post_composer_for_card` / `_reply_composer_for_comment`), no page-wide fallback. **Success is the OUTCOME being present, never a click having landed**; **never click a control whose label names a different entity than the target**; **zero items is not "nothing to do" until the page agrees** (`_report_zero_walk`); **a locator is an ordered CHAIN of strategies, and only an exhausted chain means "not found"** — LinkedIn serves different DOMs by day/viewer/degree/route (#2020, `_COMMENT_ANCHOR_LADDER`). **A selector miss is a DEBUG no-op, never `log_warning`** (a repeated warning files a defect). Strip non-BMP emoji before `send_keys` (`_strip_non_bmp()`). No-browser alternative for post stats: `scripts/linkedin_post_stats_api_probe.py --post-id <lem id>`.

Authoritative: `docs/sdui-probe-coverage.md` (surface → probe matrix + the weekly drift cron), `docs/LIVE_VALIDATION_FORMAT_AND_STATS.md` §4, `docs/sdui-selenium-notes.md`, `docs/SELENIUM_DEBUGGING.md`.
