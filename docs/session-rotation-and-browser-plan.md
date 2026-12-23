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
| Dec 16, before the first 429 (UTC day) | 128 in under 18 hours, up to 25 an hour | Yes |
| Since the first 429 (Dec 16, 12:40 PM) | 9 to 20 | Never in a lane; 78 breaker trips up to Dec 22, 7:11 PM |

- The "80 to 96 sessions a day" seen in mid-December is not a safe baseline. Those sessions mostly
  never reached LinkedIn. The last healthy baseline is November's 27 to 66.
- November used the same design as today: a new Chrome each time, with cookies loaded into it. So a
  fresh browser is not enough on its own to cause a 429.
- 92 of the 128 sessions before the first 429 were one lane, "Appreciation DMs", re-queueing itself.
  In the last four hours, 79 of 93 gaps were between 120 and 149 seconds. #3033 fixed that loop.
- Since then most 429s came with no other session in the previous hour, so spacing alone does not
  clear the state the account is in now.

The ranked causes and one-variable experiments are in the diagnosis comment on #3067. The leading
one is not proven: a new `li_at` works for its first session and is refused on the next, whichever
client opens it. In every case so far the probe went first and the lane second.

**What this plan can and cannot do.** It prevents another burst like Dec 16 and records the numbers
needed to explain the next 429. It is not shown to end the current 429s.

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

The start delay is what takes lanes off the beat minute. Follow-ups, for example, has been opening at
exactly :00:04 past the hour or half hour.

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
because November worked without it. Experiment 3 on #3067 tests the idea without building it.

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

1. `SESSION_BUDGET_MODE=shadow` before the next `li_at` capture, so the capture is recorded. Nothing
   is refused.
2. Run the #3067 experiments, one variable at a time, each approved by the owner.
3. `invite-session-batch-enabled` once lanes sign in again.
4. `SESSION_BUDGET_MODE=enforce`. Before this, check that user-visible one-off work, such as an approved
   lead reply, is not dropped after a day of deferrals.
5. `SESSION_WARMUP_ENABLED=true`, only if experiment 1 shows that a second session on a token works.
6. The persistent profile, if experiment 3 supports it.

Rollback for each step is its own setting: `off` or `false`. Env settings take effect when the workers
are recreated. The Redis state (`pacing:session*`, `pacing:cookie_captured:*`) expires after 14 days.
