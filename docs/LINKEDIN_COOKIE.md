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

## Option C: a person signs in inside LEM's own Chrome (operator test, #3067)

`scripts/linkedin_manual_signin.py` opens one Chrome on the debug node with the account's own proxy,
location and language, opens the LinkedIn sign-in page, and waits. It never types, clicks or solves
anything. When the feed is up it stores the session through `_persist_session_cookies`, once, and
closes Chrome. This is a test for #3067, not a routine way to connect. The automated password login
stays removed (#3006).

**The automation pause stays on the whole time.** This session, run by a person, is the only
exception to the pause (owner approval 2026-12-22, #3067). The script does not check, set or clear
the pause. It prints whether the pause is on. The 429 breaker is different: if it is open or cannot
be read, the script refuses, and there is no override.

### Before you start

- Get the owner's go-ahead for this run. LinkedIn may ask for a security check, and in the worst case
  it may restrict the account. LEM cannot undo that.
- Stay clear of the release windows: 12 AM, 6 AM, 12 PM and 6 PM Eastern. A deploy removes the
  pause ([#3078](https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3078))
  and can close the browser. The sign-in and both lane checks take over two hours, so start soon after
  a window ends.
- Set the pause for 4 hours, on the VPS. It replaces the pause that is there, so first read the time
  left, and skip this step if more than 4 hours remain:

```bash
cd /opt/lem
# read the pause: minutes left, and why
sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.linkedin import rate_limit as r; print(r.automation_pause_remaining() // 60, r.automation_pause_reason())"
# set it for 4 hours
sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.linkedin.rate_limit import pause_automation; print(pause_automation(14400, 'manual: #3067 test'))"
```

### Operator: start it

From the checkout that has the script, on the VPS:

```bash
sudo docker exec -i celery_worker_selenium python - --user-id 1 < scripts/linkedin_manual_signin.py
```

Tell the owner when it prints `Chrome is open on the sign-in page`. It waits 15 minutes;
`--wait-minutes` accepts 1 to 30. Ctrl-C stops your terminal, not the script inside the container.
To end it early, close the Chrome window in the viewer.

### Owner: sign in once

1. On your computer, run `ssh -L 7900:localhost:7900 <vps>` and leave it open.
2. Open `http://localhost:7900` and connect with the viewer password from
   [Selenium debugging](SELENIUM_DEBUGGING.md). You see Chrome on the LinkedIn sign-in page.
3. Type your email and password yourself, in the email and password form. Do not use "Sign in with
   Google" or a passkey. Sign in to the account LEM runs, and no other: the script saves whichever
   account is signed in.
4. If "Keep me logged in" is shown, leave it on. Click **Sign in** once.
5. If LinkedIn asks for a code or for approval in the phone app, complete it once.
6. When the feed appears, take your hands off. Chrome closes by itself.

Do not click **Sign in** a second time, log out, use "sign out of all sessions", press Connect in
the browser extension, or send the password or a code to anyone. If the first try fails, stop.

### Read the result

| Last line | Exit code | Meaning |
|---|---|---|
| `saved` | 0 | The session is stored. |
| `not saved: timeout` or `challenge_not_cleared` | 1 | The feed never appeared, or a security check was still open. |
| `not saved: rate_limited` or `redirect_loop` | 1 | LinkedIn is throttling. Stop, and leave the pause on. |
| `not saved: browser_closed` or `browser_unreadable` | 1 | Chrome was closed or stopped answering. |
| `not saved: signin_page_failed` | 1 | The sign-in page did not load. Check the proxy. |
| `not saved: store_failed` | 1 | The sign-in worked but the save did not. Look for `Could not persist` in the log. |
| `not saved: unknown_user` | 1 | No account email was found for that `--user-id`. |
| `not saved: error_<type>` | 1 | Something unexpected failed. The log has the detail. |
| `not saved: breaker_open` or `breaker_unreadable` | 75 | No browser opened. Wait for the 429 breaker to clear. |
| `not saved: debug_node_…` or `account_…` | 75 | No browser opened. The debug node or the account is in use or unreachable. |

A short JSON report follows, with the same reason code and no secrets. Above it, the app's own log
lines name the proxy host, so do not paste the full output anywhere public.

Confirm the save in the log. Log times and file dates are UTC:

```bash
grep -E "Selenium session 'Manual Sign-in'|Cookies stored to DB!|Could not persist" \
  /opt/lem/logs/cqc_lem_$(date -u +%Y_%m_%d).log | tail -5
```

`Cookies stored to DB!` must come after the `Manual Sign-in` line. Lanes write the same sentence.

### Afterwards: does the session last?

1. Leave the pause on and wait at least 60 minutes.
2. Just before one lane is due (Follow-ups, on the hour or half hour), lift the pause:

```bash
cd /opt/lem && sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.linkedin.rate_limit import resume_automation; print(resume_automation())"
```

3. Watch the log. At the first `Already logged in!` or `circuit breaker OPEN`, set the pause again
   with the command above. The pause covers every lane, so another lane due in the same minute may
   also start.

```bash
tail -F /opt/lem/logs/cqc_lem_$(date -u +%Y_%m_%d).log | grep --line-buffered -E "Already logged in!|circuit breaker OPEN"
```

4. If it signed in, repeat steps 1 to 3 once. If the breaker opened, stop.
5. Record both results on #3067 and leave the pause on. The owner decides what happens next.

**Rollback.** The save replaces the stored session. To go back, leave the pause on and connect again
with Option A.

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
