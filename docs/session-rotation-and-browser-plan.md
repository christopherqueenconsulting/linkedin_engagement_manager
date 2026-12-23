# Session rotation and browser plan

How LEM limits, spaces and varies the browser sessions it opens for one LinkedIn account, and what it
does about the browser itself. "Rotation" here means varied timing and lane order. It does not mean
rotating the browser identity: one account keeps one identity, and nothing in this plan spoofs or
randomises a fingerprint or gets past a CAPTCHA or checkpoint.

Everything below ships off. Times are Eastern (EST, UTC-5).

## What happened

Counted from `/opt/lem/logs`, user 1. A "session" is one `Selenium session '...' egress=` line.

| Period | Sessions a day | Signed in? |
|---|---|---|
| Nov 1 to 26 | 27 to 66, mean 40 | Yes: 1,008 "Already logged in" lines for 1,043 sessions |
| Nov 27 to Dec 7 | 56 to 204 | Almost never after Nov 27: the login form did not render |
| Dec 8 to 14 | 83 to 123 | No; from Dec 9 most ended at a failed proxy tunnel |
| Dec 15 | 79 | 7 did, after the proxy exit changed |
| Dec 16, before the first breaker trip (UTC day) | 128 in under 18 hours, up to 25 an hour | Yes |
| Since that trip (Dec 16, 12:40 PM) | 9 to 20 | Never in a lane; 78 breaker trips up to Dec 22, 7:11 PM |

- The "80 to 96 sessions a day" seen in mid-December is not a safe baseline. Those sessions mostly
  never reached LinkedIn. The last healthy baseline is November's 27 to 66.
- November used the same design as today: a new Chrome each time, with cookies loaded into it. So a
  fresh browser is not enough on its own to cause a 429.
- 92 of the 128 sessions before that trip were one lane, "Appreciation DMs", re-queueing itself. In the
  last four hours, 79 of 93 gaps across all lanes were between 120 and 149 seconds. #3033 fixed that loop.

**Volume is not the best explanation of the 429s.** Since September, 7 cookies captured from another
browser each signed in once and were then refused. The logs show this for 5; for the two on Dec 22 the
sign-in comes from the operator's record of the probe output. Two sessions created by a login inside
LEM's own browser lasted far longer: 3,142 sign-ins from Sep 3 to Nov 26, with one 429 after the first
1,043, and 133 from Dec 15, at up to 25 sessions an hour. The
first breaker trip came three minutes after a capture replaced that second one. The table and the tests
are on #3067.

So this plan is not a fix for the current 429s. It removes fixed timing and bursts, which are a risk of
their own, and it records whether a session was the first on a new cookie. **Do not capture a new cookie
while sign-ins are working.**

## Session budget

| Rule | Default | Why |
|---|---|---|
| Per rolling hour | 2 | The burst reached 25 |
| Per rolling 24 hours | 12, drawn daily between 7 and 12 | Under half of November's quietest day (27) |
| Gap after each session | 35 to 110 minutes, seeded | Removes the fixed two-minute and five-minute patterns |
| First two days after a warm-up | 3, then 6 | Ramp |

These are chosen limits, not LinkedIn limits. LinkedIn publishes none.

- **Where:** the policy is in `utilities/human_pacing.py`, the one cadence engine
  (`session_budget_decision`, `admit_session`). `selenium_util.get_driver_wait_pair` asks it once per
  session, under the account's session lock (#3007) and before Chrome starts.
- **Modes:** `SESSION_BUDGET_MODE=off|shadow|enforce`. `shadow` counts every session and logs what
  `enforce` would defer. It is an env setting, not a PostHog flag, because caps and other safety
  controls are never flags (`docs/feature-flags.md`).
- **Over budget:** the session raises `SessionDeferred` and the task runs again later. The wait is cut
  to the broker's visibility timeout, because a longer one would run the task twice (#3032). An
  identical run that is already waiting is not queued again. A run deferred 24 times, about a day, is
  dropped with an INFO line.
- **Never refused, still counted:** a session the user started, and the read-only probe.
- **Fails open** when Redis is unreachable, like the rest of the pacing engine. The 429 breaker and the
  pause are separate and unchanged.
- **With the session window** (`SESSION_WINDOW_MODE`, #2628): the window decides which hours are
  allowed and is stricter (3 to 4 sessions a day). Both can be on; the lower limit wins.

### Fewer sessions for the same work

`invite-session-batch-enabled` sends 2 to 5 approved invites through one session
(`send_connection_request_batch`), 45 to 200 seconds apart and at most 25 minutes in total. The daily
invite cap, the approval requirement and the per-invite rules do not change. A request stays
`approved` until its turn, so a batch that stops early loses nothing. Scheduled DMs already work this
way (#3037).

Next candidates, not built: follow-ups with the reply sweep, and post stats with audience stats.

## Variation

Every draw uses the engine's seeding rule, so a retry gets the same answer.

| What varies | Seeded on |
|---|---|
| Daily session cap | account, date |
| Gap to the next session | account, start time of the last session |
| Lane order behind a gap (0 to 6 minutes each) | account, lane, date |
| Start after an idle hour or more (2 to 17 minutes) | account, hour |
| Invites per session | account, date, invites already sent |
| Idle time between invites | account, request |

The start delay is what takes lanes off the beat minute. Follow-ups, for example, opened
within 8 seconds of the hour or half hour in all 22 of its sessions from Dec 17 to 22.

## Browser

**Decision: move to one persistent Chrome profile per account, after the experiments on #3067. Not
built here.**

| | Fresh Chrome each session (today) | Persistent profile per account |
|---|---|---|
| Works? | Yes in November; not since Dec 16 | Untested here |
| Continuity | Only the cookies in the database | Cookies, local storage and cache carry over |
| Looks like | A new device with an old login, every time | The same browser coming back |
| Cost | None | A volume, a lock and a pinned node per account |
| Risk | The current state | A corrupted or leaked profile holds a live session |

Continuity is the argument for it. The evidence that it would have prevented these 429s is weak,
because November worked without it. Wait for the first test on #3067 (a sign-in made inside LEM's own
browser) before building it.

Requirements when it is built:

- Flag-gated and off by default. Turning the flag off returns to a fresh Chrome plus stored cookies, so
  the `cookies` table stays the source of truth.
- **One stable identity.** User agent, locale, timezone, window size and hardware profile stay the same
  for an account. LEM already sets locale and timezone from the account, fixes the window at 1920x1080
  and leaves Chrome's own user agent alone; that stays. A Chrome image upgrade changes the version,
  as it does for any user.
- **Images.** Some lanes load images and some block them, so one account shows two behaviours. A
  persistent profile should use one setting. The cost is proxy bandwidth.
- **Proxy unchanged:** the forwarder, one port per account, failing closed (`docs/PER_USER_PROXY.md`).
- **Slots unchanged.** The account lock already allows one session per account, so a profile needs no
  extra slot and `SE_NODE_MAX_SESSIONS` still equals the summed `SELENIUM_CONCURRENCY`
  (`tests/unit/app/test_selenium_capacity.py`). The profile must be reachable from whichever node takes
  the session: a shared volume, or a node pinned per account.
- **At rest:** the profile holds a live session outside the encrypted table, so it needs its own
  encryption and deletion rule (`docs/secrets-at-rest.md`) and a security review first.

## Warm-up and cool-down

`SESSION_WARMUP_ENABLED=true`, only under `enforce`. When a cookie capture or a 429 is newer than the
last warm-up, the next session signs in, scrolls the feed for 40 to 110 seconds and closes. The lane
that opened it is deferred. The day cap is then 3, then 6, then the normal draw.

**Do not turn this on while captured cookies are refused after one sign-in.** The warm-up would use up
that one sign-in and no lane would run.

If the warm-up itself fails, it is not marked as done. The lane is still deferred, and the next session
tries again. The log then says `Browser-session warm-up did not finish`. After three of those in a day,
set `SESSION_WARMUP_ENABLED=false` (see "Changing a setting").

After a 429 the breaker holds first; the warm-up is the first session once it closes. #3068 (a long hold
after repeated trips, with one alert) stays its own change: when it lands, the warm-up is the first
session after that hold.

If a token really is refused on its second session, a warm-up spends the first one. Run experiment 1
before turning this on.

## When something fails

| Event | Budget and rotation |
|---|---|
| 429 at `/feed` | Counted as a session. The breaker holds, then a warm-up |
| `li_at` rejected or missing | Counted. The user is asked for a new one. Never a password login (#3006, #3018) |
| Redirect loop | Existing handling: cookies cleared, no password; the breaker trips if it continues |
| Checkpoint | Existing per-account cooldown |
| Proxy failure | Counted, because a session is counted when it is admitted. The breaker is not touched |

## What is measured

In `shadow` and `enforce`, each session's first login writes one INFO line, `Browser session
outcome=...`, and one `browser_session` event through `utilities/observability.py`:

- `outcome`: `signed_in`, `rate_limited`, `backed_off`, `cookie_rejected`, `challenge`,
  `egress_unreachable`, `not_signed_in`, `error`, or `deferred`
- `lane`, `mode`, `budget_reason`, `browser_mode` (always `fresh_profile` today)
- `sessions_last_hour`, `sessions_last_day`, `minutes_since_last_session`
- `sessions_since_cookie`, `minutes_since_cookie`: 0 means the first session on a new cookie. Empty when
  the capture happened while the budget was off, or more than 14 days ago.

The probe's clean-jar run (#3071) does not use the shared login, so it is counted but reports no
outcome.

## Rollout

| Step | Turn on | Watch for | Go on when | Go back when |
|---|---|---|---|---|
| 1 | `SESSION_BUDGET_MODE=shadow`, before the next new cookie | 48 hours | `Browser session outcome=` lines appear for each lane that ran | `Could not read the browser-session budget` 3 times in a day |
| 2 | The #3067 tests, one at a time | As each test says | Two lane sessions, 60 minutes apart, both sign in | Any 429: stop and report |
| 3 | `invite-session-batch-enabled` | 3 days | Batches send, and no more than the daily invite cap | `Connection request batch stopped` 3 times in a day, or any 429 |
| 4 | `SESSION_BUDGET_MODE=enforce` | 7 days | Nothing in "Work that waits" was lost, and no 429 | `Task dropped: no browser session left` for any of the first three rows of "Work that waits" |
| 5 | `SESSION_WARMUP_ENABLED=true` | The next new cookie or 429 | `Browser-session warm-up finished`, then a lane signs in | Three failed warm-ups in a day, or a 429 right after one |
| 6 | The persistent profile | Not built | | |

Whoever operates LEM decides steps 1, 3, 4 and 5 on these readings. Step 2 needs the owner's approval
each time.

In step 1 the "would defer" count is higher than `enforce` would give, because shadow also counts the
sessions `enforce` would have held back.

### Changing a setting

The three `SESSION_*` settings are read by the API (which records a cookie capture) and by every Celery
worker, so all of them must restart. A redeploy of the current release does that: it drains running
tasks and keeps the site up.

```bash
sudo cp -p /opt/lem/.env "/root/lem-env.$(date -u +%Y%m%dT%H%M%S)"   # holds secrets, so keep it in /root
sudo nano /opt/lem/.env                                              # set the one line
TAG=$(sudo cat /opt/lem/.last_good_tag)
REPO=christopherqueenconsulting/linkedin_engagement_manager
gh workflow run deploy-vps.yml -R "$REPO" -f tag="$TAG"
gh run list -R "$REPO" --workflow deploy-vps.yml --limit 1           # take the run id from here
gh run watch <run id> -R "$REPO" --exit-status                       # wait: it must end in success
```

Without `gh`, run it on the box and wait for `Deploy of <tag> OK`:
`cd /opt/lem && sudo -H -u deploy ./scripts/deploy.sh "$TAG"`.

The redeploy lifts a manual pause (#3078). If one is on, read its reason and time left first, and set it
again straight after ("Pausing lanes for a test" has both commands). Lanes can run in between.

Check what each service now reads:

```bash
cd /opt/lem
for s in web_api_blue web_api_green celery_worker celery_worker_selenium celery_worker_selenium_prepost \
         celery_worker_selenium_outreach celery_worker_selenium_content; do
  echo -n "$s: "
  sudo ./scripts/compose.sh exec -T "$s" python -c "from cqc_lem.utilities import human_pacing as h; print(h.session_budget_mode(), h.session_warmup_enabled())"
done
```

**To go back:** set the line to `off` or `false`, redeploy and check again. Use the copy only if the file
itself was damaged and no release has run since, because a release writes `IMAGE_TAG` into it. Delete the
copy once the check passes: `sudo rm /root/lem-env.<time>`. The Redis state
(`pacing:session*`, `pacing:cookie_captured:*`) expires after 14 days and is ignored when the mode is
`off`.

**`invite-session-batch-enabled` is different.** It is a PostHog flag, and
`INVITE_SESSION_BATCH_ENABLED` in `.env` counts only while PostHog has no answer. Once the flag exists in
PostHog, turn it on and off there; no redeploy is needed. To see the live value for account 1:

```bash
sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.flags import flag_enabled, resolve_flag as r; k='invite-session-batch-enabled'; print('PostHog:', r(k, 1), 'in use:', flag_enabled(k, 1))"
```

`PostHog: None` means the `.env` value is in use. If the flag exists in PostHog and this still prints
`None`, run it again: the definitions may not have loaded yet. Before reverting the code, turn this flag off and let
queued batches finish, or a worker will receive a task it no longer knows.

### Reading the logs

`lemlog <date> <text>` reads every log file from that UTC date to now, so it covers a whole watch.

```bash
lemlog() { sudo grep -hF -- "$2" /opt/lem/logs/cqc_lem_*.log* | awk -v since="$1" '$1 >= since'; }
SINCE=2026-12-23                                     # the UTC date this step was turned on

lemlog $SINCE "Browser session outcome="             # one line per session that tried to sign in
lemlog $SINCE "Session budget shadow: would defer"
lemlog $SINCE "Session budget: deferring"
lemlog $SINCE "Task dropped: no browser session left"
lemlog $SINCE "Browser-session warm-up"
lemlog $SINCE "Could not read the browser-session budget"
lemlog $SINCE "Connection request batch"             # one line per batch, plus any that stopped
lemlog $SINCE "circuit breaker OPEN"
```

Invites sent today, against the daily cap, for account 1:

```bash
cd /opt/lem
sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.db import count_invites_sent_today as n, get_engagement_preferences as p; print(n(1), 'of', p(1).get('max_invites_per_day'))"
```

`Could not read the browser-session budget` means the limit was not applied to that session. If Redis is
not reachable at all, the budget is skipped without that line; the sign is that `Browser session
outcome=` lines stop while lanes still run.

### Work that waits

Under `enforce`, none of these is exempt. Only the profile refresh button and the probe are. A deferred
run is queued again up to 24 times, about a day.

| Work | Its row while waiting | After the last deferral | To send it again |
|---|---|---|---|
| Approved lead reply (`send_lead_response`) | `approved` | **Nothing re-queues it** | The account owner replies on LinkedIn by hand. The app has no button for a lead that is already approved, so it stays shown as `approved` |
| Trigger DM (`send_private_dm`) | No row | **Lost.** Its follow-ups still run | Send it by hand |
| Approved comment (`comment_on_post`) | Its claim is released | **Lost** unless the lane finds the post again | Comment by hand |
| Scheduled DM (`send_scheduled_dm`) | `scheduled` | Re-queued after 2 hours | Automatic; over the stale limit it returns to `pending` |
| Invite (`send_connection_request`) | `sending` | Re-queued after 2 hours | Automatic |
| Catch-up message (`send_catchup_touch`) | `sending` | Re-queued by the catch-up run | Automatic |
| Newsletter edition (`auto_publish_edition`) | `approved` | The hourly check starts it again | Automatic |
| Occasion post (`auto_publish_occasion_post`) | `approved` | The next post check starts it again | Automatic, while its slot is still recent |
| Group post (`auto_post_to_group`) | `ready` | Waits for the next weekly run | Automatic |

Before step 4, and daily during it, look for the first three:

```bash
lemlog $SINCE "Task dropped: no browser session left" | grep -E "send_lead_response|send_private_dm|comment_on_post"
```

Any line means go back to `shadow` and send that item by hand. The line names it: `signal_id` is the lead
in the Leads inbox, `profile_url` is the person the DM was for, and `post_link` is the post to comment
on. For a lead, this shows who and what:

```bash
sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.db import get_lead_signal; s = get_lead_signal(<signal_id>); print(s['person_profile_url'], s['context_url'], s['draft_response'])"
```

The text of a trigger DM or comment is not kept, so it has to be written again.

If a deploy interrupts an invite batch, the invite in progress can stay `sending` for up to 2 hours
before it is queued again. The others stay `approved`.

### Pausing lanes for a test

No pause survives a deploy today (#3078), and there is no switch that holds releases. So:

1. Pick a gap between release windows. They start at 12 AM, 6 AM, 12 PM and 6 PM EST (05, 11, 17 and 23
   UTC). Merge nothing labelled `release:now`, and do not change `.env`, during the test.
2. Set the pause for the length of the test, in seconds:

   ```bash
   cd /opt/lem
   sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.linkedin.rate_limit import pause_automation; print(pause_automation(14400, 'manual: #3067 test'))"
   ```

3. Check it before each session. The reason must still be yours, not `deploy` or `None`:

   ```bash
   sudo ./scripts/compose.sh exec -T celery_worker python -c "from cqc_lem.utilities.linkedin.rate_limit import automation_pause_reason as r, automation_pause_remaining as t; print(r(), t())"
   ```

4. To lift it, run the same command with `resume_automation()`. It lifts any pause, so check the reason
   first. A pause stops every lane and the probe, so lift it just before the session under test.
