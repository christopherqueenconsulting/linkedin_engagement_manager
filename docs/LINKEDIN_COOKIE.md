# Connect LinkedIn by session cookie (recommended)

The most reliable, lowest-friction way to keep a user's automation logged in **without
triggering LinkedIn's "Check your app" new-device challenge** is to reuse their existing
LinkedIn session instead of doing a fresh password login.

> **Automation never falls back to the password form (#3006).** With no stored `li_at`, or one
> LinkedIn rejects, `login_to_linkedin` raises `LinkedInSessionMissing`, sends the throttled
> reconnect email and stops until a fresh cookie is saved. A 429 at `/feed` (cookies or not) trips
> the 429 breaker instead of re-authenticating.

## Why this works

LinkedIn challenges a login when it sees a **fresh password sign-in from a new
device/IP** — exactly what our Selenium login does. But if we present the user's already
established session cookie (`li_at`), LinkedIn sees a continued, trusted session and does
**not** challenge it. `login_to_linkedin` already tries stored cookies first, so once a
valid `li_at` is saved, the password step (and its 2FA challenge) is skipped entirely.

`li_at` is an **httpOnly** cookie — page JavaScript can't read it, which is why the
one-click capture uses a browser extension (the `chrome.cookies` API can).

**Since issue #745, `li_at` is the DEFAULT engagement login, not a nicety.** Every Selenium
engagement lane logs in through `login_to_linkedin`, which tries stored cookies first; the stored
password is the fallback, and the fallback is the path that draws a challenge. An account with no
valid `li_at` is therefore an account whose engagement lanes are one challenge away from doing
nothing — which is exactly how automation can look "configured" while sending zero comments,
replies and DMs.

Where the two login paths meet is `_persist_session_cookies`, and that is also where a sign-in is
recorded for session-health reporting — see [LinkedIn session health](linkedin-session-health.md).
When LinkedIn does challenge, the PIN is answered without a human at the keyboard by
`linkedin/verification_pin.py` — see [Email-reply verification PIN](EMAIL_PIN_VERIFICATION.md).

## Option A — one-click browser extension (least steps)

The source lives at `src/cqc_lem/browser_extension/` (a minimal Chrome/Edge MV3 extension)
and ships inside the app image. Users don't need the repo — the account page's **LinkedIn
Session** card has a **Download extension** button, served by
`GET /api/extension/linkedin-connect.zip`.

1. On the account page, click **Download extension** and unzip it (or, for developers,
   use the `src/cqc_lem/browser_extension/` folder directly).
2. `chrome://extensions` → enable **Developer mode** → **Load unpacked** → select the
   unzipped folder.
3. Be signed in to `linkedin.com` in that browser.
4. Click the extension → set **LEM URL** (default prod) → paste your **LEM session
   token** once (the account card's **Copy my LEM token** button provides it) → **Connect**.

It reads `li_at` (+ `JSESSIONID`) and POSTs them to `POST /api/user/linkedin-cookie`.
After that, automation reuses the session; re-click **Connect** if the session ever
disconnects.

> A Chrome Web Store listing (true one-click install, no Developer mode) is being prepared
> separately and will replace the side-load steps once Google approves it.

## Option B — manual paste (no extension)

1. On `linkedin.com`: DevTools (F12) → **Application** → **Cookies** →
   `https://www.linkedin.com` → copy the **Value** of `li_at`.
2. Send it to the endpoint:

```bash
curl -X POST "$LEM_URL/api/user/linkedin-cookie" \
  -H "Content-Type: application/json" \
  -d '{"session_token":"<your LEM session token>","li_at":"<li_at value>"}'
```

## Option C: the owner signs in inside LEM's own Chrome (operator test, #3067)

`scripts/linkedin_manual_signin.py` opens one Chrome on the debug node with the account's own proxy,
location and language, opens the LinkedIn sign-in page, and waits. It never types, clicks or solves
anything. When the feed is up it stores the session through `_persist_session_cookies`, once, and
closes Chrome. This is a test for #3067, not a routine way to connect. The automated password login
stays removed (#3006).

**Only for the owner's own account (`--user-id 1`).** Never run it for another user: it would have
that person type their password into a browser an operator controls.

**The automation pause stays on the whole time.** This session, run by a person, is the only
exception to the pause (owner approval 2026-12-22, recorded on #3067). The script reads the pause
only to print whether it is on. It never refuses because of it, and never sets or clears it. The 429
breaker is different: if it is open or cannot be read, the script refuses, and there is no override.

### Before you start

1. **Get the owner's go-ahead for this run.** LinkedIn may ask for a security check, and in the worst
   case it may restrict the account. LEM cannot undo that.
2. **Stay clear of deploys.** A deploy leaves a manual pause in place
   ([#3078](https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3078),
   fixed), but it recreates the containers, which ends a running sign-in and can close the browser.
   Releases ship at about 12 AM, 6 AM, 12 PM and 6 PM Eastern (standard time), and a PR labelled
   `release:now` ships when it merges, so check that none is open. The sign-in and both lane checks
   take over two hours.
3. **Make sure nobody else can see the screen.** The owner types a password on it, and the viewer
   password is public (it is in this repo), so it protects nothing.
   - Two public hostnames reach this Chrome, and they are not the same thing:

     | Hostname | What it is | Use it for the sign-in? |
     |---|---|---|
     | `lemvnc` | The noVNC screen of the debug node, the one node this script uses ([Selenium Grid](SELENIUM_GRID.md)) | **Yes, use this one.** It shows only that node's screen. |
     | `lemgrid` | The Selenium Grid console and hub, for every node (`docker-compose.grid.yml`). Its live view of a session shows the same screen. | Only if `lemvnc` does not load. Open the session named `Manual Sign-in` and no other. |

     `lemvnc` is documented as behind Cloudflare Access ([Selenium debugging](SELENIUM_DEBUGGING.md)). Who the Access policies let in is set in Cloudflare,
     not in this repo: **the owner confirms that only they are on both.** Both must send a stranger to
     the Cloudflare Access login.
     Check both, every time:

     ```bash
     for h in lemvnc lemgrid; do for p in / /status; do
       echo "$h$p"; curl -sI --max-time 10 "https://$h.christopherqueenconsulting.com$p" | grep -iE '^HTTP|^location'
     done; done
     ```

     **All four must answer `302` with a `location` on `cloudflareaccess.com`. If any does not, or
     does not answer, stop.** Tell the owner, and do not run this until Access guards that hostname
     again or the hostname is removed from the tunnel. If the tunnel has any other hostname for the
     Grid or the viewer, check it the same way.
   - Close every other viewer tab. From the start of the script until it exits, only the owner
     connects. No operator or agent watches, records or takes
     screenshots.
   - Nobody starts the Selenium MCP browser or a live probe. They would share the screen. If one
     appears, the script stops with `debug_node_shared`. If the owner sees a second window, they
     stop typing.
4. **Set the pause for 7 days.** On the VPS, in a `tmux` session so a dropped connection cannot
   interrupt a step, define these once. The later steps use them:

   ```bash
   lem() { (cd /opt/lem && sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.linkedin import rate_limit as r; $1"); }
   pause_left() { lem "print('pause minutes left:', r.automation_pause_remaining() // 60, r.automation_pause_reason())"; }
   # Sets or renews this procedure's own pause. It never writes over a pause somebody else set.
   pause_on() { lem "w = r.automation_pause_reason() or 'manual: #3067'; print('pause set:', r.pause_automation(7 * 86400, 'manual: #3067 test')) if w.startswith('manual: #3067') else print('pause NOT changed, another pause is in force:', w)"; pause_left; }
   # Lift the pause until one lane signs in or is refused, for 10 minutes at most. It runs in a
   # subshell, so the EXIT trap sets the pause again when it ends, Ctrl-C included.
   let_one_lane_run() (
     log=/opt/lem/logs/cqc_lem_$(date -u +%Y_%m_%d).log; out=$(mktemp)
     test -r "$log" || { echo "cannot read $log: pause not touched"; exit 1; }
     lem "raise SystemExit(not (r.automation_pause_reason() or '').startswith('manual: #3067'))" ||
       { echo 'the pause in force is not from this procedure: pause not touched'; exit 1; }
     results=(-e 'Already logged in!' -e 'Not signed in:' -e 'circuit breaker OPEN')
     timeout 660 tail -n 0 -F "$log" > "$out" 2>/dev/null & watcher=$!
     trap 'kill $watcher; pause_on; rm -f "$out"' EXIT
     trap 'exit 1' INT TERM HUP
     lem "print('pause lifted:', r.resume_automation())"
     for _ in $(seq 300); do grep -qF "${results[@]}" "$out" && break; sleep 2; done
     echo 'browser sessions opened:'; grep -F "Selenium session '" "$out" | sed -E 's/ egress=.*[|]/ |/'
     echo 'result:'; grep -m1 -ohF "${results[@]}" "$out" || echo 'none in 10 minutes'
   )
   pause_left
   ```

   `pause_left` prints the minutes left and the reason. Act on the reason:
   - none, or `manual: #3067…`: run `pause_on`, and check that it prints `pause set: True`.
   - `deploy`: a deploy is running. Wait for it to finish, then run `pause_left` again.
   - anything else: somebody else's pause is in force, for example the suppression tripwire's. Leave it
     as it is and tell the owner. The sign-in can go ahead under it if at least 60 minutes are left. The
     lane check cannot, until the owner has ended that pause and `pause_on` prints `pause set: True`.

**What "leave the pause on" means below.** Run `pause_on`. It sets a full 7 days, and a deploy leaves
that pause in place with its reason and remaining time (#3078). Until the owner decides what happens
next, the operator who ran this test stays responsible for the pause. As a precaution, after every
release window and every `release:now` merge:

1. **Wait until the deploy has finished.** Repeat this until every run for the new version says
   `completed`:

   ```bash
   gh run list -R christopherqueenconsulting/linkedin_engagement_manager --workflow build-and-push.yml --limit 3
   ```

2. Run `pause_left`. If the reason is `manual: #3067 test`, the pause held. If it is `deploy`, the deploy
   is still running: wait and run it again. If it shows no reason, the pause ran out, was lifted, or
   Redis cannot be read: find out which, tell the owner that lanes may have run, then run `pause_on`.
   Leave any other reason as it is and tell the owner.

Do step 2 as well if the VPS restarts or a step is cut off. After a restart, or in a new terminal, define
the functions above again first. If the operator cannot keep doing that, they say so to the owner before
they stop. Only the owner decides to lift the pause (`lem "print(r.resume_automation())"`).

### Operator: start it

**Only for the owner's own account (`--user-id 1`). Never run it for another user.** Check step 3
above first. Then, on the VPS, from the root of a checkout that has the script
(`ls scripts/linkedin_manual_signin.py`). The run needs a deployed release that has the
certificate check, and refuses with `tls_verify_unsupported` otherwise:

```bash
sudo docker exec -i celery_worker_selenium python - --user-id 1 < scripts/linkedin_manual_signin.py
```

Tell the owner when it prints `Chrome is open on the sign-in page`. It waits 15 minutes;
`--wait-minutes` accepts 1 to 30. Ctrl-C stops your terminal, not the script inside the container.
To end it early, the owner closes the Chrome window in the viewer.

### Owner: sign in once

1. Open <https://lemvnc.christopherqueenconsulting.com> and pass the Cloudflare Access login.
2. Connect with the viewer password from [Selenium debugging](SELENIUM_DEBUGGING.md). You see Chrome on
   the LinkedIn sign-in page. If you see an empty desktop, tell the operator and type nothing. (If the
   address does not load, use the `lemgrid` session view, or the SSH tunnel described there.)
3. If Chrome shows a certificate warning, type nothing and tell the operator, who stops the run.
   Otherwise type your email and password yourself, in the email and password form. Do not use "Sign in with
   Google" or a passkey. Sign in to the account LEM runs, and no other: the script saves whichever
   account is signed in.
4. If "Keep me logged in" is shown, leave it on. Click **Sign in** once.
5. If LinkedIn asks for a code or for approval in the phone app, complete it once.
6. When the feed appears, take your hands off. Chrome closes by itself.

Do not click **Sign in** a second time, log out, use "sign out of all sessions", press Connect in
the browser extension, or send the password or a code to anyone. If the first try fails, stop.

**If someone else saw or used the screen:** in LinkedIn, from your usual browser, open Settings, Sign
in & security, "Where you're signed in" and end the new session, then change your password. Leave
the pause on and note it on #3067.

### Read the result

| Result line | Exit code | Meaning |
|---|---|---|
| `saved` | 0 | The session is stored. |
| `not saved: timeout` or `challenge_not_cleared` | 1 | The feed never appeared, or a security check was still open. |
| `not saved: rate_limited` or `redirect_loop` | 1 | LinkedIn is throttling. Stop, and leave the pause on. |
| `not saved: browser_closed` or `browser_unreadable` | 1 | Chrome was closed, or Chrome or the Grid stopped answering. |
| `not saved: debug_node_shared` | 1 | Another session opened on the debug node. Find out whose before trying again. |
| `not saved: signin_page_failed` | 1 | The sign-in page did not load. Check the proxy. |
| `not saved: store_failed` | 1 | The sign-in worked but the save did not. Look for `Could not persist` in the log. |
| `not saved: unknown_user` | 1 | No account email was found for that `--user-id`. |
| `not saved: error_<type>` | 1 | Something unexpected failed. The log has a `Manual sign-in failed` line with the error type and code location. |
| `not saved: tls_verify_unsupported` | 75 | No browser opened. The deployed release cannot verify certificates yet: wait for the release that ships this script. |
| `not saved: breaker_open` or `breaker_unreadable` | 75 | No browser opened. Wait for the 429 breaker to clear. |
| `not saved: debug_node_busy`, `debug_node_unavailable` or `debug_node_unreadable` | 75 | No browser opened. The debug node is in use, or could not be reached. |
| `not saved: account_busy` or `account_lock_unavailable` | 75 | No browser opened. Another session holds the account, or its lock could not be taken. |
| No such line | any | The run was cut off. Treat it as unknown and check the log as below. The Grid closes an abandoned Chrome after 10 minutes, and the account lock clears within 65 minutes. |

A short JSON report follows, with the same reason code and no secrets. Above it, the app's own log
lines name the proxy host, so do not paste the full output anywhere public.

Confirm the save in the log. Log times and file dates are UTC. This leaves out the proxy host:

```bash
grep -ohE -e ".*Selenium session 'Manual Sign-in'" -e '.*Cookies stored to DB!' \
  -e '.*Could not persist' -e '.*Manual sign-in failed.*' \
  /opt/lem/logs/cqc_lem_$(date -u +%Y_%m_%d).log* | sort | tail -5
```

`Cookies stored to DB!` must come after the `Manual Sign-in` line. Lanes write the same sentence.

**#3067 is public.** Record there only the reason code, the UTC times and the phrase that matched. Never
paste a log line or terminal output: the app's log lines name the proxy host.

### Afterwards: does the session last?

This lets one real lane run. Follow-ups starts on the hour, and only when a follow-up is due. It may
send that follow-up, as it would on any other day.

1. Wait at least 60 minutes, then run `pause_left`. If it shows 0 minutes, the pause ran out, was lifted, or
   Redis cannot be reached. Run `pause_on`, check that it prints `pause set: True`, and start the 60
   minutes again: a lane may have used the session.
2. Two or three minutes before the hour, count the follow-ups that are due. Avoid 7 PM Eastern
   standard time, when the UTC log file changes.

   ```bash
   lem "from datetime import datetime, timezone; from cqc_lem.utilities.db import get_due_followups as g; print('due:', sum(f['user_id'] == 1 for f in g(datetime.now(timezone.utc))))"
   ```

   If it prints `due: 0`, do not lift the pause. Try again before the next hour, from step 1's `pause_left`.
3. Let one lane run. This lifts the pause, waits for the first result, and sets the pause again:

   ```bash
   let_one_lane_run
   ```

   If it prints `pause not touched`, nothing was lifted and no lane ran: go back to "Before you start"
   step 4, or fix the log path it names. Otherwise check that it ends with `pause set: True`. If it says `pause NOT changed`, somebody else paused
   automation meanwhile: leave that pause and tell the owner. If it says neither, run `pause_on`. The
   pause covers every lane and every account, so something other than Follow-ups may run in those minutes.
4. Read what it printed. The result counts only if at least one session was opened and **every** session
   line says `user_id=1`. Otherwise it may belong to another account: treat it as no result.
   - `Already logged in!`: the session held. Repeat steps 1 to 3 once, then stop.
   - `Not signed in:` or `circuit breaker OPEN`: LinkedIn refused the session. Stop, and leave the pause on.
   - No result: repeat from step 2 at a later hour, three tries at most. Then stop,
     and leave the pause on.
5. Record the results on #3067, as described above, and leave the pause on. The owner decides what
   happens next.

**Rollback.** The save replaces the stored session, and the old one is not kept. To replace it again,
leave the pause on and connect with Option A. To end the new session at LinkedIn too, sign it out
under "Where you're signed in".

## The endpoint

`POST /api/user/linkedin-cookie` — body `{ session_token, li_at, jsessionid? }`.
Authenticated by the user's LEM `session_token`. Validates `li_at` and stores it via the
standard cookie store (`store_linkedin_li_at` → `store_cookies`), so the existing
cookie-first `login_to_linkedin` path picks it up. Returns 422 on a malformed `li_at`,
401 on a bad session.

**Suggest-only accounts are not asked for a cookie** (issue #2368). An account in suggest
mode (every trial account) connects through LinkedIn sign-in (OAuth) only. For it, this
endpoint, `PUT /api/user/linkedin-password` and `POST /api/user/extension-token` return
**403** with `detail.code = "suggest_mode_oauth_only"` and store nothing. The SPA hides the
cookie, extension and password controls for these accounts. See
[engagement-automation.md](engagement-automation.md) § Engagement mode.

## Security

`li_at` is **as sensitive as a password** — anyone holding it can act as that LinkedIn
user. It is the user's own session, sent only to their own LEM instance over HTTPS and
stored in the same `cookies` table the automation already uses. Treat it accordingly;
rotate by signing out of LinkedIn (which invalidates it) and reconnecting.

## Combine with the proxy (required for browser automation)

Cookie reuse removes the *login* challenge. The user's own static residential proxy
([`PER_USER_PROXY.md`](PER_USER_PROXY.md)) keeps the session's IP consistent and near home. It is
required: an account with no usable proxy of its own gets no browser session at all, cookie or not.
A cookie can still be saved before the proxy is, so setup order does not matter.
