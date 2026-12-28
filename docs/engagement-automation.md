# Engagement automation internals

## Engagement mode — suggest-only accounts (`utilities/engagement_mode.py`, issue #2367)

Every account has a `users.engagement_mode`: `automate` or `suggest`. Free-trial accounts get
engagement as **suggestions only** — no Selenium or browser automation ever runs on their LinkedIn
account. `utilities/engagement_mode.py` is the one place the mode is decided.

**The rule.** An account may have a browser only when BOTH hold:

1. its stored `engagement_mode` is exactly `automate`, and
2. it is not on a trial — `subscription_status` is not `trial` AND `subscription_tier` is not
   `free_trial`.

Everything else is `suggest`. `get_user_engagement_state` reads the mode and both subscription
columns in ONE query, so the two halves cannot disagree. Condition 2 is what makes the ruling hold
for accounts that existed before this column: the migration added it with `DEFAULT 'automate'`, so
a pre-existing trial account stores `automate` — and is still suggest-only, because it is on a
trial. A paid account that was `automate` before stays `automate`.

**Who is which.** New accounts do not rely on the column default: every creation path in
`platform/db/repositories/users.py` writes `suggest` explicitly — `add_user_by_email` (trial
signup), `add_user`, and the INSERT half of the OAuth upsert in `add_user_with_access_token`. The
upsert's `ON DUPLICATE KEY UPDATE` half does not touch the column, so an account that re-connects
keeps its mode. The API exposes the resolved mode read-only (`GET /user/settings` →
`engagement_mode`).

**Sandbox accounts.** `users.account_kind = 'sandbox'` is read in the same query and the same gate: only
`standard` and `internal` can read `automate`, so a sandbox account (and any account whose kind is
missing, unreadable or unrecognised) reads `suggest` whatever its mode says. The API publish helpers
add `guard_send`, and five queue-fed send lanes complete their row as a dry run. Posture, choke points
and how an account is flagged: [`agent-roles.md` § Sandbox tenant](agent-roles.md#sandbox-tenant).

**Fail closed.** A missing row, a DB fault, an exception from the reader, a reading without its
subscription half, or any mode value other than exactly `automate` is `suggest`. `GET
/user/settings` reports the same resolved value, so the SPA never shows `automate` for an account
the lanes treat as `suggest`. This is a per-account safety control, not a feature flag: it never
falls back to an environment variable and is never read from PostHog.

**Three layers.**

1. **Dispatcher.** The run_scheduler fan-outs drop suggest accounts before queueing a Selenium
   task (`_browser_lane_users`), and the approval-queue dispatchers (`auto_check_scheduled_dms`,
   `auto_check_connection_requests`, `auto_check_catchup_touches`) skip a suggest account's rows,
   leaving them `approved` and unchanged. The pre-post warm-up is not queued either; the post itself
   is. This is an efficiency layer — nothing relies on it.
2. **Lane task.** Every Selenium lane task calls `skip_browser_lane(user_id, task)` first (row-id
   tasks right after resolving the row's user) and returns `SUGGEST_ONLY_SKIP_MESSAGE`.
3. **Backstop.** `get_docker_driver` calls `require_browser_automation` whenever it is given a
   `user_id`, before the Grid is touched, and raises `SuggestOnlyEngagement`. Reaching it means a
   lane is missing its layer-2 check. Sessions with no `user_id` (tutorial capture, load test) are
   not engagement lanes and are not affected.

The live profile scrape that post and carousel generation use for personalisation
(`_resolve_user_profile`, `generate_carousel_content`) is skipped for a suggest account, which goes
straight to the cached profile.

**Not gated:** publishing approved posts through the OAuth `w_member_social` API
(`post_to_linkedin`). That is not a browser, and trial scope includes it.

**Connection (issue #2368).** A suggest account connects through LinkedIn sign-in (the OAuth
`w_member_social` flow) only. LEM never collects or stores a LinkedIn password, session cookie or
verification PIN for it. `credential_collection_allowed` applies the same fail-closed rule as the
browser check, and every credential write path checks it:

- `PUT /user/linkedin-password`, `POST /user/linkedin-cookie` (the SPA paste and the browser
  extension) and `POST /user/extension-token` return **403** with
  `detail.code = "suggest_mode_oauth_only"`. The check runs before step-up, so nothing is stored.
- The SendGrid PIN webhook stays 200 (SendGrid retries anything else), but `_store_pin` refuses
  the code, so no PIN is stored.
- `GET /user/account-readiness` drops the `linkedin_session` item, and the daily "connect your
  LinkedIn session" email is not sent.
- No admin route writes these credentials. An admin route that ever does must refuse a suggest
  account in the same way, because the ruling is about the account, not about who is asking.
  `tests/unit/api/test_suggest_mode_credentials.py` fails if a new API caller of a credential
  setter has no gate.

In the SPA, the Setup section shows only the LinkedIn sign-in controls and a one-line note for these
accounts. The refusal is expected, so it logs at INFO, never as a warning. Cookie persistence after a
Selenium login (`helper.store_cookies`) is not gated here: a suggest account cannot open a browser
session in the first place (layer 3 above).

### Suggestions

Where a lane has a finished draft and no browser read is needed to produce it, a suggest account
gets the draft stored in `engagement_suggestions` instead of sent. The SPA lists the newest 50 on
the Settings page ("Engagement suggestions", `EngagementSuggestionsCard`) with a copy button; a target URL is a
link only when it starts with `https://`, and plain text otherwise. A failed read is 503, never an
empty list. The account-readiness checklist marks the LinkedIn session and display name optional
for a suggest account, since only browser lanes use them. `dedup_key` (unique per user) makes a re-dispatched task a no-op, and the seed and
second-wave lanes check it before their LLM call. Every key is fixed-length — the comment and DM
keys hash the URL as well as the message — so the column's 255-character limit can never truncate
two drafts into one key.

| Source | Kind | Produced for a suggest account in v1? |
|---|---|---|
| `auto_seed_comment_on_post` — the first comment on the user's own published post | comment | **Yes.** Same generator and held link as the API path. Dedup key `seed:<post_id>` |
| `auto_second_wave_comment` — the 6–8h self-comment | comment | **Yes.** Dedup key `second_wave:<post_id>`. No golden-hour report, because nothing was published |
| `comment_on_post` — a drafted comment handed to the send task | comment | **Yes** when it is dispatched. Its v1 dispatchers (profile-viewer walk, outreach funnel) are browser lanes and skip for a suggest account, so in practice this is a backstop |
| `send_private_dm` — a drafted DM handed to the send task | dm | **Yes** when it is dispatched (for example the admin send route). Its automated dispatchers are browser lanes and skip |
| Feed, group and roster commenting; reply sweeps; comment follow-ups; DM follow-ups; profile-viewer DMs; appreciation DMs; catch-up touches; lead responses; invites | — | **No.** Each needs a browser READ (the feed, a thread, a profile) before there is anything to draft, so the whole lane is skipped |

**A read fault never converts a comment.** The seed and second-wave lanes post a live comment for
an `automate` account, so they divert to a suggestion only when the mode was actually READ as
`suggest` (`read_engagement_mode`, three-valued). On a read fault they generate nothing, post
nothing and return `ENGAGEMENT_MODE_UNREADABLE_MESSAGE`. The seed is retried: the
`get_posts_missing_their_seed_comment` reconciler in `auto_check_scheduled_posts` re-arms it on
the next tick. The second wave is not retried — it is discretionary amplification, and a missed one
costs less than a wrong one. The reconciler skips only accounts READ as `suggest`, whose seed is a
suggestion and never a COMMENT log row (it would otherwise re-find the post on every tick).

**Retention.** Suggestion rows are kept until the account is deleted: the foreign key is
`ON DELETE CASCADE`, so deleting the `users` row removes them. No account-deletion flow exists yet,
and there is no daily database-cleanup beat to hang an age-based purge on, so nothing removes them
by age. The SPA only ever shows the newest 50.

### Before the first deploy

The trial rule takes the browser away from every account that is on a trial, including accounts
that are automating today. That set may be larger than expected: migration `V22` marked every
account that was connected when it ran as `subscription_status='trial'`,
`subscription_tier='free_trial'`, and nothing since has necessarily moved those accounts off it.
`get_active_user_ids` accepts a trial with `trial_ends_at IS NULL`, so an account still running its
lanes today is no evidence that it is paid.

1. **List the accounts that would lose their browser.** Run this from `/opt/lem` through the
   production `mysql` service (credentials from the container's own environment, as below):

   ```bash
   cd /opt/lem
   docker compose -f docker-compose.yml -f docker-compose.prod.yml exec mysql \
     sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u"$MYSQL_USER" "$MYSQL_DATABASE" -e "SELECT id, engagement_mode, subscription_status, subscription_tier, trial_ends_at FROM users WHERE engagement_mode='"'"'automate'"'"' AND (subscription_status='"'"'trial'"'"' OR subscription_tier='"'"'free_trial'"'"');"'
   ```

   That query needs the `engagement_mode` column, so it runs once the migration has applied. To
   check before the deploy, run the same query without the column. The migration gives every
   pre-existing row `automate` (`NOT NULL DEFAULT 'automate'`, never NULL), so both forms list
   exactly the rows the resolver will move to `suggest`:

   ```sql
   SELECT id, subscription_status, subscription_tier, trial_ends_at FROM users
   WHERE subscription_status='trial' OR subscription_tier='free_trial';
   ```
2. **The owner decides, per listed account,** whether it should keep automating.
3. **Moving an account off trial.**
   - *The sanctioned path is Stripe.* A paid Stripe subscription moves the account: the billing
     webhook (`customer.subscription.*`, `invoice.payment_succeeded`) and the daily (06:00)
     `sync_stripe_subscriptions` beat write `subscription_status` and `subscription_tier` through
     `update_subscription_from_stripe` (Stripe `active` → `active`, `trialing` → `trial`). The admin
     `subscription-grant` route does NOT move an account: it only extends
     `subscription_current_period_end`, and leaves status and tier as they are.
   - *For an account with no Stripe subscription*, the only
     path is an owner-authorized UPDATE, through the same `mysql` service. Values must come from the
     ENUMs: status `active | inactive | trial | cancelled | past_due` (V24), tier
     `free_trial | starter | professional | enterprise` (V22):

     ```sql
     UPDATE users SET subscription_status='active', subscription_tier='<starter|professional|enterprise>' WHERE id=<id>;
     SELECT id, subscription_status, subscription_tier FROM users WHERE id=<id>;
     ```

     This changes more than engagement mode: `active` also takes the account out of trial expiry
     in `get_active_user_ids`, and the tier is what billing reports read. If the account has a
     Stripe customer, a later webhook or the daily sync can overwrite these values. A webhook that
     carries no recognised price leaves the tier as it is, so `free_trial` can survive a Stripe
     `active` status, and the account then stays suggest-only.
   - *Any listed account the owner does not move* becomes suggest-only on the first lane run after
     the deploy. That is the design.
4. **Hold the merge until the check is done.** This migration is additive, so the release
   train's migration gate does not hold it (that gate holds only non-additive migrations,
   `docs/DEPLOYMENT.md` § "Deploy hold & drift alerts"). It ships on the first release after the
   merge. Merge this change only after steps 1–3 are complete, and do not apply `release:now`
   before then (`docs/release-fast-lane.md`). The only hold in place is the issue's
   `risk:migration` + `needs-human` labels, which park the PR for the owner. `risk:*` on its own is
   advisory (`docs/contribution-security.md`).

### Operating it

**Switching an account to `automate`.** Only the owner may authorize this, and never for a trial
account — the resolver ignores a stored `automate` on a trial account (rule 2 above), so the switch
would do nothing until the account is paid. Run it as the deploy user, from `/opt/lem`, against the
production MySQL compose service `mysql`. Credentials come from the container's own environment
variables (`MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_DATABASE`), never from the command line:

```bash
cd /opt/lem
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec mysql \
  sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u"$MYSQL_USER" "$MYSQL_DATABASE"'
```

```sql
UPDATE users SET engagement_mode='automate' WHERE id=<id>;
SELECT id, engagement_mode FROM users WHERE id=<id>;
```

The same `UPDATE` with `'suggest'` reverts it. The mode is read on every lane run and every
dispatch (nothing caches it), so the change takes effect on the next lane run with no restart.

**Which accounts are suggest-only right now** — the same rule the resolver applies:

```sql
SELECT id, engagement_mode, subscription_status, subscription_tier FROM users
WHERE engagement_mode <> 'automate'
   OR subscription_status = 'trial'
   OR subscription_tier = 'free_trial';
```

**What it leaves in the logs** (production logs at INFO, `docs/production-logs.md`):

- A skip is the mode working, so it is never a warning. The FIRST skip per account per UTC day is
  INFO — `<task> skipped — suggest-only engagement mode`, with `user_id` — so an account wrongly
  left in `suggest` leaves one trace a day in the persistent log. Every later skip that day is
  DEBUG and does not reach the production log. The once-a-day claim is a Redis key
  (`engagement_mode:skip_logged:<user_id>:<date>`); with Redis down, or the claim erroring, the
  skip falls back to DEBUG rather than logging every skip at INFO.
- A read fault is a WARNING, and escalates on repeat like any other: the reader logs
  `Could not read engagement mode` (a MySQL error), and the resolver logs
  `Engagement mode unreadable — treating the account as suggest-only` (anything else the reader
  raised). Either way the account is treated as `suggest` for that run. A repeated one escalates to
  a grouped `$exception`, which goes to the owner as the alert.
- A backstop hit — a lane that reached `get_docker_driver` without its own check — raises
  `SuggestOnlyEngagement` (`Browser session '<session>' refused — the account is suggest-only`).
  It surfaces as that lane's task failure (its error log or failed result, with
  `SuggestOnlyEngagement` in the exception) and is a defect in the lane, not in the account.

**Rollback.**

- *Image rollback.* Rolling back to an image from before #2367 leaves the `engagement_mode` column
  and the `engagement_suggestions` table in place. The old code never reads either, so every
  account behaves as it did before — including trial accounts, which get automation again. No
  schema change is needed to roll back, and none should be made.
- *One account.* Restore an account's mode with the `UPDATE` above.
- *A partial migration.* MySQL DDL auto-commits, so a Flyway run that dies mid-file keeps what it
  already did. The migration is ordered so a replay is safe: the idempotent
  `CREATE TABLE IF NOT EXISTS engagement_suggestions` runs first and the `ALTER TABLE users ADD
  COLUMN` runs last. If the ALTER failed, re-running the migration completes it. If the ALTER ran
  but Flyway did not record the version (the process died between the two), a replay fails on the
  duplicate column. Recover by dropping the column
  (`ALTER TABLE users DROP COLUMN engagement_mode;`, through the same `mysql` service as above),
  clearing any failed history row with Flyway's `repair`, and re-running the migration. Dropping
  is safe: every account comes back on the column default, and any trial account that signed up
  in between is still suggest-only through the trial rule. The alternative — recording the
  version as applied by hand in `flyway_schema_history` — is an owner decision. Both are owner
  actions, from `/opt/lem`.

### Tests

`tests/unit/app/test_engagement_mode_lanes.py` drives every lane task with `get_docker_driver`
replaced by a mock that fails if called, for `suggest`, for three unreadable readings, and for a
trial account whose stored mode is `automate`. Its `TestEveryBrowserLaneIsCovered` reads the lane
modules and fails when a new function that opens a session has no test. The resolver (including
the trial rule), backstop, store, dispatchers, creation paths and read-fault deferral are covered
in `tests/unit/utilities/test_engagement_mode.py`. The unit-lane autouse fixture
`_engagement_mode_defaults_to_automate` models a pre-existing PAID account, because the reader
fails closed with no MySQL. A suggest-mode test patches the same name.

## Profile freshness — the on-demand re-scrape (issue #1076)

Every comment and DM is written in a voice distilled from the user's own profile, so a stale profile
is a stale voice. `POST /user/linkedin-profile/refresh` is the ONE on-demand re-scrape:
`claim_profile_refresh` takes a Redis window (1/user/day, fails OPEN) BEFORE dispatch, then
`update_stale_profile(force_refresh=True)` bypasses **both** profile caches — by-user AND by-URL —
and re-distils the voice brief. Without `force_refresh` a profile cached within the last day is just
read back, which is right for the beat and wrong for someone who edited their profile a minute ago.

It always answers **202**, never 429: a second press the same day is an expected no-op and logs at
DEBUG. It is absent from `_AGENT_SESSION_SURFACE`, so a headless token can never spend a Chrome slot
on it. Without the button, a profile edit waits for the ≤7-day `auto_refresh_profile_syntheses` beat.

Full design detail for the engagement subsystems that CLAUDE.md's "Engagement automation"
section only names. This doc is the load-bearing detail; CLAUDE.md keeps the one-line invariant +
pointer.

Since #1154 the code lives entirely in `app/engagement/` — the feed walk, the group composer and the
roster tail are `feed.py`, the connect rail `invites.py`, the newsletter rail `newsletter.py`,
publishing plus the post-publish sweeps (`post_to_linkedin`, the reply sweep, comment follow-ups,
comment outcomes, post/audience stats) `posting.py`, and DMs plus outreach (appreciation, the
profile-viewer walk, the connect-candidate scan, the outreach funnel, the catch-up lane)
`outreach.py`. `app/run_automation.py` is GONE — #1154 emptied it to a re-export shim and #1206
deleted it — so **patch the module that OWNS the code**; there is nothing else left to patch. Every
task still answers to its ORIGINAL wire name (`cqc_lem.app.run_automation.<fn>`), pinned in its own
decorator, so nothing about routing or the beat changed. That spelling is a wire identifier, not a
module path: it is still correct in `celeryconfig.task_routes` and must never be "corrected".

## Feed commenting on the SDUI feed (`comment_on_feed_inline`, issues #622 / #817)

The commenting engine was rebuilt for LinkedIn's SDUI: the old `urn:` / `feed-shared-*` anchors are
gone, so every lookup goes through the resilient `find_first` / `click_first` / `find_all_first`
helpers in `utilities/linkedin/helper.py`, compose+submit happens inline on the card, and every
composer lookup is scoped to its OWN post (`_post_composer_for_card` / `_reply_composer_for_comment`
— a miss is a DEBUG no-op, never a warning). Targeting, per-day caps and voice/tone come from
`engagement_preferences`. Runs pre-post (~15 min before a scheduled post) and daily at a golden hour.

### The pre-post window is ONE pass per lane per post (issue #2093)

Both pre-post lanes — feed commenting and the profile-viewer walk — used to self-requeue every
`future_forward` seconds across their window, and each pass opened a fresh LinkedIn session: a new
session every ~85 s, with a peak of 41 in one 30-minute bucket against 9-15 on ordinary days.
Now each lane takes `claim_pre_post_lane(user_id, post_id, lane)` (`utilities/engagement_window.py`,
Redis `SET NX`, 24h TTL) before its session opens. A second dispatch for the same post returns
`no_op: …` and opens nothing, and a window run never requeues. The golden-hour loop, which has no
`post_id`, is unchanged. The commenting claim is taken AFTER the per-user run lock, so a run that
loses the lock to a golden-hour loop does not use up the post's one pass. With no Redis the claim
fails OPEN.

The walk also claims each viewer once per UTC day (`claim_profile_viewer_touch`) before it dispatches
`engage_with_profile_viewer`. That task's own `has_engaged_url_with_x_days` check counts only a
SUCCESS row, which is written after the attempt finishes. An in-flight or failed engagement therefore
never read as touched, and viewers were revisited 5-9 times in one window.

When the comment budget is spent, the log line names the limiter that applied: `cap` only when
today's comments reached `max_comments_per_day`, and otherwise `pacing` (the paced draw or the
account envelope).

`automate_commenting` reads that same budget (`_comment_allowance_today`) BEFORE it opens a session
(issue #2327). When the budget is 0, for example on a pacing rest day, the run returns `Skipped: …`
at DEBUG with no login and no requeue. Before this check, the golden-hour loop logged in every ~90 s
for its whole 15-minute window and commented nothing. An unreadable budget fails OPEN, because the
feed walk reads the same budget again and reports the fault.

### The scoring matrix is recency-DOMINANT

`_score_feed_post` ranks candidates on four weighted terms — recency (dominant), relevance,
reciprocity (the author engaged with us, or is an include-author target), and a healthy-activity
bonus off comment count. Each weight is env-overridable (`FEED_SCORE_W_RECENCY`,
`FEED_SCORE_W_RELEVANCE`, `FEED_SCORE_W_RECIPROCITY`, `FEED_SCORE_W_ACTIVITY`).

Because recency dominates, the matrix only does what #622 intended when the feed it ranks is
actually recency-ordered. With the sort control missing, the recency term re-ranks a pool LinkedIn
already reordered by engagement, and the run quietly degrades to roughly what #622 replaced.

### `_switch_feed_to_recent` — best-effort, but never silent (#817)

It flips the home feed from 'Top' to 'Recent' AND **reports what the run actually got**. The
returned state rides onto the feed funnel and the `feed_scan` event, so an unsorted scan can never
be read as recency-sorted:

| State | Meaning |
|---|---|
| `recent` | Confirmed on 'Recent' by the control itself |
| `top` | Control found, still on the algorithmic sort |
| `missing` | No sort control on the home feed at all |
| `unknown` | Control there, but which sort applies could not be read |
| `n/a` | A surface that never had one (group feed, roster activity) |

- `recent` is returned ONLY when the control confirms it **afterwards**. An unverified flip recorded
  as sorted tells the same lie the old silent no-op told.
- `_feed_sort_state` returns `''` (→ `unknown`) when the label is unreadable, **including a label
  naming BOTH sorts** — some dropdown triggers spell their options into the accessible name ("Sort
  by, currently Top, options Top and Recent"), and reading 'recent' out of one would skip the flip
  AND record the run as sorted.
- `missing` is graded against the PAGE before it is logged as drift (#1108). A dead session, a
  login wall and a rotated anchor all return the same `None` from `find_first`, so the lookup runs
  with `warn_on_miss=False` and hands the miss to `report_zero_walk` against
  `button[aria-label^='Hide post by']` — an anchor the sort chain does not use. Only a feed that
  provably rendered posts warns. **The returned state is `missing` in all three cases**: the
  cross-check moves the log level, never what the run reports it ranked. See
  `docs/sdui-selenium-notes.md` for what the live DOM measured.
- `_is_home_feed` gates the whole thing: group feeds and a roster author's recent-activity page
  reuse the same engine but never had the control, so a miss there is `n/a` at DEBUG. An
  **unreadable URL counts as NOT the home feed** (#872) — a dead session cannot say which surface it
  was on, and escalating on a guess costs a triage for working behaviour.
- Locators are an ordered fallback chain, most-stable anchor first: `aria-label` → `data-testid` →
  visible 'Sort by' text → a popup trigger whose whole label IS the current sort → any
  `role=button` carrying 'sort'. Class names are never keyed on.
- Fail-fast (`max_try=1`): this runs twice per run and each retry round burned `MAX_WAIT_RETRY` ×
  ~5s to report the same miss.

Live grounding: `scripts/linkedin_live_validation.py --feed-sort`.

### Never twice on one post — guards that do not trust the key (issue #2130)

The post-keyed dedup (`commented_posts` claim, URN key, content fingerprints — #474/#580) is only
as good as the key, and the 2026-09 audit found 22 same-post pairs 74-98 s apart anyway: after a
comment lands the card re-renders, a text node holding OUR comment reads as a fresh card, mints a
fresh key, and the second comment grounds on the first. Two guards in the walk sit beside the key:

- **Own-comment guard** (`_is_own_comment_text`): a card whose normalized text prefix matches one of
  our own comments — this run's, or any logged in the last 24 h
  (`get_recent_comment_texts(hours=24)`) — is never a post. Counted as `own_comment_skipped` on the
  funnel and the `feed_scan` event.
- **One author, one comment**: at most one comment per author per walk (in-memory), and per 30
  minutes across walks (Redis `linkedin:feed_author_cooldown:*`, set when a comment lands — a group
  run walks once per group). Fails OPEN without Redis or on a card that names no author.

### Which filter removed each post (issue #2102)

`passed filters 0` alone cannot say whether recency, reactions, excludes or the dedup ledger ate a
scan. The walk counts each post once, at the stage that removed it, into `feed_drops`; the roster
pass does the same into `roster_drops`. Both ride the feed funnel and the `Engagement scan:` line
(`feed drops {...}, roster drops {...}`), and a roster miss line names its own page's drops.
Reasons: `own_comment`, `author_cooldown`, `already_commented`, `excluded`, `too_old`,
`low_reactions`, `off_topic`, `include_miss`, `engage_failed` (roster adds
`no_comment_affordance` and `seen_this_run`). Counts only — they change no gate; the topic-gate
threshold and the fallback are an owner decision taken from these numbers.

### The key itself is a chain (issue #2151)

`_feed_post_identity` exhausts four rungs in order: the URN attribute on the card or a single-post
ancestor (`_feed_post_container_urn`, source `card`) → the card's `/feed/update/` anchor
(`permalink`) → a URN anywhere inside the card or its HTML (`card`) → the content hash (`hash`).
`_URN_SCAN_JS` labels each hit `container|` or `descendant|`, and only a container hit takes rung 1.

Grounded 2026-09-24 with `--group-feed-composer` on seven groups (`urn_evidence` per card): all 47
group cards carried their own `data-urn` two or three ancestors up, so every one was already
URN-keyed. The defect was the ORDER. On 15 of the 47, a `/feed/update/` anchor inside the card named
a different activity than the container. These were group shares of an existing post: the container
is the share, which is the thread our Comment lands in, and the anchor is the original. The old
permalink-first chain keyed the post on the original. When the anchor renders on one read and not
on the next, the same post gets two keys.

The same session's home-feed control keyed 3 of 6 cards on the hash, and those cards had no
URN-shaped attribute to read at all. So the hash-keyed share on the `Engagement scan:` line most
likely comes from the home feed, and possibly the roster pages (this probe did not read those). It
does not come from group-feed post cards. Read the ≥ 80% target from group runs only.

The roster pages went the same way (#2422). Every `Engagement scan:` line through 2026-10-06 keyed
roster posts on `card`; from 2026-10-07, the week the activity page was rebuilt (#2399), not one
did, and only an occasional `/feed/update/` anchor (`permalink`) saved a card from the hash. Three
scans in a row with no URN at all is what fires `No activity URN on ANY feed post examined this
scan`. `--roster-follow <url>` now reports `urn_evidence` for the page's first three post cards,
the same capture as the group walk, so the next rung is grounded from a live reading rather than
guessed.

That reading (2026-11-11, one roster profile, 3 card groups) found no URN in any attribute or href
on the rebuilt activity page: every card keyed `hash`, and the only post hrefs were the profile's
own activity URL. There is no rung to add, so the warning was scoped instead. It now fires only
when the scan examined home-feed posts and none resolved a URN, which is the #580 shape. A
roster-only scan whose comments keyed on the hash logs at INFO (`… the roster activity page carries
no post URN (#2422)`, with its key sources), and the `Engagement scan:` line still records the
counts. The hash stays safe across runs for these posts: `logs.post_url` keeps the `feedpost://`
key, `_norm_prefix` makes it proof against truncation, and each roster target is also bounded by
`_ROSTER_MAX_POSTS_PER_AUTHOR` and its weekly cap. (A roster comment starts the 30-minute author
cooldown, but the roster pass does not check it; only the home-feed walk does.)

## Replies on our own posts, and the seed comment (`sweep_reply_comments`, `auto_seed_comment_on_post`)

Two different jobs on the user's own post: **seed** the thread, then **answer** it.

### The seed comment is the user's own FIRST comment (`auto_seed_comment_on_post`, issue #344)

A value-adding open question or behind-the-scenes insight — no links — posted so the thread that
drives reach has somewhere to start, and so link-in-first-comment suppression is beaten by adding
real value rather than by hiding a link.

- **Posts through LinkedIn's socialActions API** (`w_member_social`, the same token that publishes
  posts), NOT Selenium. Commenting on your OWN post needs no browser and no login, so this lane is
  immune to the feed-navigation 429 that gates everything else here. Everything it needs — post
  body, voice synthesis, profile, prefs — is a DB read.
- **Grounded on the `posts` row** (`get_post_content`), falling back to the POST log only when the
  row is gone. Historical POST logs stored a *status string*, which is why seed comments once read
  as if they were about the `/posts` API instead of the post's subject.
- **Idempotent** on `has_user_commented_on_post_url`: a retried or re-dispatched task must not leave
  a SECOND comment (duplicate own-comments are what `consolidate_duplicate_comments_for_user` exists
  to clean up).
- A link **held back at publish time** (issue #392 — C3) is appended deterministically by
  `append_link_to_comment`; a link on its own still ships when the generator came back empty, since
  losing the link entirely is the worse failure.
- **No pinning.** LinkedIn exposes no pin API, and the seed's thread-starting value stands without it.

**The seed counts against the self-comment cap.** `SELF_COMMENT_MAX_PER_POST` (default 2 in
`utilities/golden_hour.py`, env-clamped to 1–5) is enforced on the **COUNT of our own comments on
that post URL**, not on which task ran — so the seed and the second wave can never stack into
thread-stuffing however either is re-dispatched, and neither task has to know the other ran.

### Replying is a SWEEP, not a per-post poll (`sweep_reply_comments`)

The default post-publish path walks new comments across the user's RECENT posts in **ONE Selenium
session**, triggered either by a forwarded comment-notification email (event mode) or by the
scheduled dispatcher. It replaced a 24h-per-post polling loop that was itself driving the 429.

- `sweep_slot` is part of the `QueueOnce` key, so the golden-hour amplifier can enqueue several
  distinct sweeps for one user while same-user-same-slot still dedups. `attempt` is the in-window
  retry counter and is deliberately **NOT** in the key, so a retry still dedups against a
  concurrently-queued sweep of the same slot.
- Every post swept emits a golden-hour report (below), so the amplifier's silence can be diagnosed
  rather than guessed at.
- 429-safe: a rate-limited session logs a clean skip and returns; a later trigger or sweep retries.

`automate_reply_commenting` (`app/engagement/posting.py`) is the **single-post** variant, retained
for the manual/API trigger and back-compat. It re-queues itself with a widening future-forward
ladder (0 / 5 / 10 / 15 / 30 / 60 min) until `loop_for_duration` runs out — the duration expiring is
its exit condition, which is why both branches of that bookkeeping log at DEBUG.

Both paths share `_reply_to_comments_on_open_post`, which is also the only writer of `post_engagers`
(see Reciprocity capture, below).

### Only positive, safe replies go out — the scam & hostility filter (`utilities/ai/comment_safety.py`)

Owner ruling: keep comment auto-replies, but filter scam and hostile comments before anything is
posted. Engaging a scam comment vouches for it in front of our audience and lifts it in the thread;
engaging a hostile one feeds the fight in public.

- **Inbound.** `classify_comment` runs on every comment the sweep reads, FIRST — before the engager
  upsert, the lead flag, the artifact delivery, the reaction and the LLM draft. A `scam` or
  `hostile` verdict skips the comment outright: no side effect and **no log row**, only a DEBUG
  `Skipping unsafe comment: <label> (<checks>)` line (never the comment body) and a
  `comments_filtered` count. This **narrows #1899's floor**: a filtered comment no longer gets the
  reaction every other comment gets. Our OWN comments are ruled out before anything is counted —
  `link_in_first_comment` puts a URL in our seed, which would otherwise read as `link_push` on
  every sweep.
- **Normalisation first.** Only the first 5,000 characters are read; the text is NFKC-folded
  (math-bold and fullwidth letters become ASCII), format characters (Unicode category Cf: zero-width
  spaces and joiners) are dropped, curly quotes fold and whitespace collapses — so a zero-width
  space inside "WhatsApp", or a fullwidth or math-bold spelling, still matches.
- **What it checks.** Scam: off-platform contact asks (a messenger named as a channel, "text me",
  a phone-number shape), money-for-nothing promises, crypto/forex "account manager" and
  fund-recovery pitches, any raw URL or link shortener, and any bare domain on a scam-typical TLD
  **in any case** (`cryptofx-pro.io`, `Cryptofxpro.io`, `CRYPTOFX-PRO.IO`). Exactly two shapes stay
  safe: a bare `linkedin.com` with no path, and a CAPITALISED, path-less, single-label brand on .com/.net/.org
  ("Booking.com", "ASP.NET"). A path (`Cryptofxpro.com/join`, `linkedin.com/in/…`) or any other TLD
  fires whatever the case. Also: "check my profile/bio", hacked-account
  recovery, and prize/giveaway claims. Hostile: profanity (the shared list in
  `utilities/text_safety.py`), insults aimed at the reader, threats, and hostility to the account
  ("stop spamming", "unfollowed", "this is spam"). Each family is a named check, and the reason names
  are stable. Checks key on how scam and hostile text is WRITTEN, not on topic words, so
  "investment", "crypto", "spam filter" and "Telegram" in a news sense stay safe — the false-positive
  guards in `tests/unit/utilities/ai/test_comment_safety.py` say which shapes are deliberately left
  alone. Known trade-off: a profane word in a positive comment ("damn good point") is filtered too.
- **Outbound.** Before a drafted reply is posted, `_outbound_reply_refusal` applies three gates to
  OUR draft: `outbound_qa.outbound_violations(…, SURFACE_COMMENT)`, `classify_comment`, and
  `outbound_contact_or_link` (reason of the same name: any listed-TLD domain in any case, any
  domain WITH a path on any TLD such as `scam.finance/x`, an @handle, an obfuscated dot such as "x dot com" or "x[.]io", a URL or a phone number). These make
  a scammy or hostile reply of ours much less likely; they only catch what a pattern describes. A
  refusal WARNS with **check names only** — the draft may have been steered by an attacker's
  comment, so its excerpt goes to DEBUG and never into an escalated `$exception` or auto-filed
  issue. In the reply sweep it writes the same REPLY/FAILURE row an unposted reply always wrote, and
  the comment is remembered in the reply dedup (`_record_replied_to_comment`) so the next sweep
  does not re-draft and re-warn it.
- **Skip-only, fail-closed by construction.** No hold-for-review queue in v1 (no migration). The
  classifier is pure and deterministic — no LLM, DB or Selenium — so there is no "model down, so it
  went out" path, and the same text always gets the same verdict.
- **Known v1 gaps.** Confusable homoglyphs (a Cyrillic "а" standing in for a Latin "a") are not
  folded, so a lookalike spelling can slip past; and every pattern is English-only.

**Operating it.**
- *Where the counts are.* Each swept post's golden-hour report carries `comments_filtered` — in the
  `Golden-hour reply_sweep on post N: … N filtered unsafe, …` log line and as a count on the
  `golden_hour_report` PostHog event. When anything was filtered, ONE INFO line per post (reply
  sweep) or per run (follow-ups) reads `Comment safety filter skipped comments` with `filtered=N`
  and `reasons=<check>:<n>,…` as context — never comment text. These land in the persistent prod
  log (`docs/production-logs.md`).
- *Checking a suspected false positive.* The classifier is pure (no DB, assets, Redis or LinkedIn),
  so a checkout of the DEPLOYED tag is enough — `git checkout vX.Y.Z`, then
  `PYTHONPATH=src poetry run python -c "from cqc_lem.utilities.ai.comment_safety import
  classify_comment; print(classify_comment('<the comment>'))"`. The verdict names the check that
  fired. To run it against the prod image instead, use the sidecar steps in
  `docs/content-quality-audits/video.md` §8 (the `lem_assets` mount there is only needed by
  scripts that read assets). To see the per-comment `Skipping unsafe comment` lines, set
  `LOG_LEVEL=DEBUG` in the production `.env`, restart the Celery workers so they pick it up, and
  REVERT it (and restart again) afterwards — prod runs at INFO on purpose
  (`docs/production-logs.md`).
- *Tuning a pattern.* Edit the check in `utilities/ai/comment_safety.py` and add the misfiring text
  as a false-positive guard in `tests/unit/utilities/ai/test_comment_safety.py` in the same change.
- *Rollback.* Code-only, deliberately not a flag (a safety control is never a flag,
  `docs/feature-flags.md`): revert the PR and ship through the normal release flow.

### Follow-ups on replies to OUR comments (`sweep_comment_followups`, issue #478)

The follow-up sweep revisits posts we commented on, reacts to replies to our comment and answers the
ones that ask a question. It applies the **same filter** (`_followup_on_post_comment_replies`): an
unsafe reply is skipped before the lead flag, the reaction and the answer, counted as `filtered`
(with per-check `filtered_reasons`) in the sweep summary and the per-run INFO line, and a drafted
answer passes the same three outbound gates before it is posted. A refused answer is latched in a
SEPARATE short-lived Redis marker (`linkedin:followup_draft_refused:<user>:<reply key>`, the
follow-up window plus a day), so an outsider's reply cannot make every sweep re-draft and re-warn
it into an auto-filed issue. It deliberately does not touch `comment_followups.replied`, which also
feeds the daily reply cap. Without Redis the marker fails open (re-drafts, as before).

## Golden-hour presence & second wave (`utilities/golden_hour.py`, issue #622)

The ONE place the first-hour amplifier's timing is decided.

- ONE `golden_hour_report` per swept post (comments found, replies sent, comments the safety
  filter skipped, minutes since REAL
  publish time from the POST log — not `scheduled_time`, or a late publish reads as a late
  sweep), INFO in-window and WARNING out, shipped via `track_golden_hour_report`.
- Posts older than a day emit nothing.
- `latency_minutes=None` + `within_window=False` when publish time unknown — unmeasured is
  never on-time.
- A sweep that could NOT run (429, session failure) emits its OWN report
  (`status=rate_limited`/`session_failed`) and retries (`sweep_retry_countdown`), bounded twice —
  by attempts AND by the window, so a retry past minute 90 is never scheduled.
- Reports scoped to twice the phase's window: every sweep walks yesterday's posts too, and
  grading revisits would bury the on-time rate.

**Second wave**: ONE self-comment 6–8h after publish (`auto_second_wave_comment`) that must ADD
substance — same #617 contract + similarity gate + slop lint as a feed comment (`_gated_comment`,
shared with `generate_ai_response`); ships NOTHING when no draft passes; specifics from story bank
(#620); posts through socialActions API like the seed (no browser, 429-immune). 6–8h wait in HOPS
(`second_wave_due_minutes` seeded on (user, post); `second_wave_hop_seconds` off
`CELERY_VISIBILITY_TIMEOUT`) — `task_acks_late` would redeliver an 8h countdown. Discretionary →
stands down under `is_automation_paused()`. Seed + second wave can never stack: cap on COUNT of
our own comments on that post URL (`count_user_comments_on_post_url`,
`SELF_COMMENT_MAX_PER_POST=2`), so neither task has to know the other ran.

### Reciprocity capture — who lands in `post_engagers` (issue #1091)

`_reply_to_comments_on_open_post` is the ONLY writer of `post_engagers`, and it writes one row per
THIRD-PARTY commenter on the user's own post. Our own seed / second-wave comments are skipped before
any capture, so a post whose thread is nothing but our own comments produces no rows — correctly.

The identity comes from `composer.comment_author_identity`, which reads the card's HEADER anchors —
never `find_element("a[href*='/in/']")`, whose first hit can be the avatar link (an href with no
text) or an @mention inside the body (someone else entirely, the #478 false "mine" match). A card
that names nobody is a **countable DEBUG** ("Commenter name unreadable"), because the name-keyed
half (`upsert_engager`, `_flag_lead_signal`) has no key while the href-keyed half (own-comment skip,
reply dedup) keeps working — which is exactly how an empty table can sit under a healthy-looking
reply sweep.

An empty `post_engagers` therefore has TWO causes that look identical in the DB, and only the live
probe separates them: **no third-party commenter existed** (`--commenter-read` grades `unknown` and
says so) versus **the reader rotated** (it grades `drift` — the SHIPPED header read naming nobody).
It reports the gap against the naive first-anchor read either way, but only grades that gap `drift`
on an image predating #1091, where the naive read is still what ships.
Measured 2026-08-14 on the three freshest posts: 6 comment cards, all ours, 0 third-party — the
first case, with `post_outcome` agreeing at 1–2 comments per post.

**Settled on 2026-08-16 (owner decision on #1091), so two things are deliberate, not gaps:**

- **A commenter is the ONLY input.** Reactions on our posts are NOT a `post_engagers` source.
  Widening reciprocity to reactors was considered and declined here: reacting is a far weaker signal
  than commenting, and it is a feature with its own acceptance criteria, not a repair for an empty
  table. An empty `post_engagers` under an `unknown` grade is an AUDIENCE fact — nobody commented —
  and belongs to the growth work (`docs/engagement-growth-analysis-2026-07.md`), never to this lane.
- **`unknown` raises nothing.** It stays a probe grade in the weekly sweep JSON:
  `scripts/sdui_drift_issues.py` files only `drift`, and no telemetry event or streak alert rides on
  it. A run of posts with zero third-party comments is read off impressions/`post_outcome`, not off
  a reciprocity alarm — making the empty table louder does not create engagement.

## DM templates, sequences and follow-ups (`build_dm_from_template`, `dm_templates`, `dm_followups`, `process_user_followups`)

A DM sequence is three tables' worth of state: a per-user template per `(event_type, step)` in
`dm_templates`, a due row per prospect-step in `dm_followups`, and one Celery task that drains them.

### Rendering a message (`build_dm_from_template`)

Template text → placeholder render (`{first_name}` / `{headline}` / `{blog_url}` / `{event_detail}`,
headline falling back to `"my professional field"`) → LLM refinement to the user's voice, ≤300 chars
→ humanization pass (issue #416 — A5) → deterministic slop lint with a bounded re-refine
(`lint_repaired`, issue #625 — D1).

Two fail-open decisions in that chain, both deliberate:

- The humanization pass **keeps the pre-humanize text** if the rewrite would exceed the 300-char DM
  budget.
- **A still-slopped DM is SENT**, with the offending patterns named in the log. A DM has no review
  queue, so dropping it would silently break the outreach sequence — the louder failure is the
  quiet one. Refinement raising at all falls back to the plainly-rendered template.

`None` comes back when no template exists for that `(event_type, step)`, and `None` is what ends a
sequence: the caller marks the row `stopped`.

#### `{blog_url}` is the one token with no grammatical fallback (issue #2061)

An empty `{first_name}` reads `"there"` and an empty `{event_detail}` reads `"the news"`. An empty
`{blog_url}` leaves a sentence that ends `"…here's a quick breakdown: "` and nothing after it — a
link-shaped hole, and every rewrite downstream treats a hole as something to fill. Over 24h in
September 2026 four follow-ups were refused by the outbound gate for an invented `[link]` and a
fifth was typed into a real inbox ending on the bare colon, all because the follow-up ladder, the
catch-up lane and the funnel call `build_dm_from_template` without a `blog_url`. Three rules now
close that:

- **The URL is resolved in `build_dm_from_template`**, the one place every DM lane renders through,
  from the user's stored `blog_url` — and only when the template actually contains the token, so a
  template that asks for no link costs no read.
- **With no URL anywhere, `render_dm_placeholders` drops the whole sentence carrying the token**
  rather than leaving the hole. A shorter message that is still true beats a promise with nothing
  behind it. A template that was ONLY its link clause renders empty, and that is the second way
  `None` comes back — the sequence stops instead of sending a fragment.
- **A rewrite may only polish what the template said.** Refine, humanize and the lint repair are
  three separate chances to put a slot name where a real value stood, so the refined body is graded
  by `outbound_qa` before it leaves: unsendable rewrite + sendable rendered template = send the
  template, logged at INFO. `send_dm_now` would otherwise refuse the body and drop the outreach
  step entirely.

### Scheduling the next step — and the reply check that has no step (`enqueue_next_followup`, issue #623)

If a template exists for the next step it is scheduled at `now + delay_hours`, `due_at` stored as
naive UTC to match `get_due_followups`.

When there is **NO** next step, a **reply check** is scheduled at that same step anyway. This is the
fix for a silent months-long dead end: the stock templates are step-0 only, so the no-next-step
branch used to end the thread the moment the first DM went out — nothing was queued in
`dm_followups`, `process_user_followups` therefore never ran, nobody's reply was ever read, and the
issue #485 auto-nurture that turns a reply into an approval-gated next message could not fire.
`scheduled_dms` had zero rows in production from V53 onward. The check costs one thread open: a
reply becomes a nurture draft, and silence falls into the existing "no template for this step"
branch and stops the sequence. Default wait 48h (`DM_REPLY_CHECK_DELAY_HOURS`).

### Draining the due rows (`process_user_followups`, `max_per_run=20`)

One Selenium session per run. `resolve_self_name` is resolved **once per run** — the saved display
name from Settings, with the scraped profile as fallback — and an empty result means every thread
reads `UNKNOWN` and nothing is sent, which is the intended outcome, logged as a warning naming the
setting to fix.

Per due row, `check_dm_replied` decides everything:

| `ThreadState` | What happens |
|---|---|
| `UNKNOWN` | **SKIP and leave the row `pending`.** We could not read the thread, so we do not know whether they answered — sending anyway is the one irreversible mistake in this lane (issue #731). The miss itself is DEBUG (`check_dm_replied` already warned where the read actually failed, issue #1750); `reset_unreadable_reads` clears `dm_followups.unreadable_reads` on any state it CAN read, called explicitly rather than hidden inside `mark_followup` so no future status move can wipe a live streak. Past `UNREADABLE_READ_CEILING` consecutive UNKNOWN reads, `process_user_followups` backs the row off by a growing, capped interval instead of leaving `due_at` untouched — a permanently-unreadable thread was re-opening a Chrome session on every 30-minute `send-due-dm-followups` beat forever, ~2.7h/day of `se_outreach` for one thread (issue #1815). Backing off is a READ-frequency change, never a send-safety one — the row stays `pending`, so a thread that later becomes readable still gets its follow-up, and each backoff step logs one `WARNING` (escalates to a grouped issue on recurrence), AFTER the count lands — a write that matched nothing means `due_at` never moved, so it is an `ERROR`, not a backoff announcement |
| `REPLIED` | Read the inbound message once and use it twice: buying-intent flagging (issue #483) and auto-nurture (issue #485). Stop the old sequence **FIRST** — the nurture path enqueues its own re-check, and a blanket stop afterwards would cancel it. If nurture produced no draft, the catch-up funnel (issue #482) is the fallback, and even that is skipped when the reply was an explicit stop intent |
| not replied, `event_type` is the nurture re-check | Mark `stopped`. Nurture **never** auto-sends a template — the drafted message is the operator's to approve |
| not replied, ordinary step | Render the template, dispatch `send_private_dm`, log `FOLLOWUP`, mark `sent`, and enqueue the next step — after two gates (issue #2115). **Spacing:** a successful `DM`/`FOLLOWUP` log row to the same recipient inside `FOLLOWUP_MIN_SPACING_HOURS` (48) defers the row in place (`defer_followup`, stays `pending`) until the window has passed, because a step's `delay_hours` defaults to 24 and put two near-identical DMs in one inbox on consecutive days; an unreadable log reads as "just touched" and defers. **Refusal:** the body is graded by the same `outbound_refusal_reason` `send_dm_now` applies, BEFORE dispatch — a refused body logs `FOLLOWUP`/`failure` with `Refused: <reason>`, marks `failed`, sends nothing and still enqueues the next step. Only dispatched bodies count toward the returned "Sent N" |

**An empty due-list is a WARNING, not a DEBUG no-op.** This task is only dispatched for users who
already have due rows, so "nothing due" means the row was consumed between dispatch and run — or
that nothing is being enqueued at all, which is exactly how the nurture queue stayed empty for
months (issue #623).

## DM conversation auto-nurture (`_nurture_after_reply`, `utilities/ai/dm_nurture.py`)

A reply used to END a sequence — now it's classified (interested / objection / not-now /
disinterest / neutral) and becomes an **approval-gated** context-aware next message queued as a
`pending` row in `scheduled_dms` (`source='nurture'`), one open draft per thread, per-day draft
cap, explicit disinterest stops the thread for good.

### The DM content gate (issue #2099)

Sent nurture DMs asked a contact for "15 minutes for a quick call" and claimed "a DoD LLM rollout
that cut false positives 30%" — neither in the user's material. `dm_nurture.dm_gate_reasons()` is
the ONE gate, run on every DM both writers produce (`_nurture_after_reply` and
`build_dm_from_template`). Owner decision on #2099:

| Check | Blocks when | Source |
|---|---|---|
| `meeting_ask` | a call/meeting ask (`content_alignment.meeting_ask_excerpts`, plus the DM-only question forms in `dm_nurture._DM_CALL_ASK_RE` — "Would a short call be useful?", "Open to a quick chat?", "Can we find 15 minutes?"; kept out of the post patterns because there the same question is often rhetorical and the repair deletes it) in a thread the contact has **not** replied in. A nurture thread is replied by definition, so there it is allowed | the posts' `meeting_cta` patterns |
| `unsourced_claim` | a number no anchor backs (`content_framework.fact_grounding_report`). Anchors: the story bank, the user's own template, the contact's own reply — **never our earlier DMs**, so an invented figure cannot vouch for itself. The ask's own "15 minutes" is blanked out first | `FACT_GROUNDING_SEVERITIES["dm"]` = HARD; `FACT_GROUNDING_SEVERITY_DM=warn` turns it off without a deploy |
| `slop` | any HARD `slop_lint` check on the `dm` surface | `lint_report(text, "dm")` |

A blocked DM is **never sent**. `build_dm_from_template` gives it ONE steered rewrite
(`dm_gate_directive`), then falls back to the rendered template if that passes, and otherwise returns
`None` — the callers' existing "nothing to send" answer. A blocked nurture draft is still filed, but
always `pending`, even under `nurture_dm_mode=auto_approve`, so it waits for the operator's edit
(the follow-up ladder and appreciation DMs have their own `followup_step_mode` /
`appreciation_dm_mode`, #2664; see `docs/graphs/engagement-outreach-dm.md`). An
unreadable story bank grades with no bank anchors (strict).

### An approved DM is sent near its slot, one at a time (`auto_check_scheduled_dms`, issue #2103)

Every approved `scheduled_dms` row — nurture drafts included — leaves through the
`auto_check_scheduled_dms` scanner and `send_scheduled_dm`. Two rules keep a backlog from leaving
as a burst (five drafts approved for 09-07..09-13 went out 3-9 days late within two minutes):

- **Staleness.** A DM more than `SCHEDULED_DM_STALE_DAYS` (default 2) past its `scheduled_time`
  goes back to `pending` for re-approval instead of sending — the approval was for a message at a
  time. `scheduled_dm_is_stale` is checked by the scanner and again at send time, so a row the
  orphan reaper re-queues is held to the same rule. A DM the daily cap keeps deferring ages out
  the same way. Re-approving a stale DM (`PUT /dm` `approve` with no new time) moves its slot to
  now, or the scanner would return it to `pending` again on the next scan.
- **Spacing.** One user's due DMs are staggered: each eta is at least `dm_send_gap_seconds`
  (`human_pacing`, `PACING_DM_GAP_MIN/MAX_MINUTES`, default 8-20, seeded on user + DM) after
  the previous one in that run. A stagger stops 15 min short of the smaller of the orphan
  reaper's 2h window and the broker `visibility_timeout` (`_MAX_DM_STAGGER_SECONDS`, same bound
  as catch-up touches), and the rest stay `approved` for a later scan. A user with a DM
  still in `scheduled` gets no new batch until it drains (`get_user_ids_with_dms_in_flight`,
  fails open). The orphan reaper re-queues at most ONE lost DM per user per beat, so a restart
  that drops a staggered batch does not re-send it as a burst. With `HUMAN_PACING_ENABLED=false`
  the gap is 0.

### Who the recipient is comes from stored data, never a page visit (issue #1625)

The draft used to know their first name and nothing else, so a short or neutral reply left it with
nothing to be specific about and it read as filler. `dm_nurture.recipient_context()` is the ONE
place that gap is filled, and it reads only what LEM already holds — **no profile visit is opened
to write a draft**. A Chrome session per draft was the alternative and was rejected: it is an
account-risk and cost decision the draft does not justify, and the lane must keep working on the
people we have never scraped.

| Field | Source | When it is missing |
|---|---|---|
| `first_name` | `recipient_first_name` (#2132): the profile HEADER name (`full_name` in the `profiles` cache) first; else the `dm_followups` row's name only when the profile URL's slug spells it | omitted from the prompt, and the draft, template fallback, `scheduled_dms.recipient_name` and the re-check row all greet nobody |
| `job_title` / `company_name` / `industry` | `db.get_profile_facts` — the by-URL `profiles` scrape cache, the same reader the nightly lead scorer uses for ICP fit | omitted; someone we never scraped is simply absent from that table |
| `thread_origin` | the follow-up row's `event_type`, mapped through `_THREAD_ORIGINS` | omitted — including on a `nurture` row, where the event type IS the sequence and the original trigger is not on the row |

**A `_THREAD_ORIGINS` phrase must say what its source actually observed, in the right direction** —
the prompt hands it to the model as ground truth, so an overstated one is a false claim about a real
relationship in a message to a real person. The two that read backwards from their names:
`connection_accepted` comes from `accept_connection_request`, so THEY invited US and the user
accepted (never "they accepted your request"); `collaboration` comes from `get_recent_collaborators`,
which walks the **mentions** feed, because LinkedIn exposes no collaboration event — #968 already had
to rewrite that event's default DM template for claiming a shared project, and the same wording must
not return through the prompt.

- **Missing is the normal case, not a fault.** The resolver returns whatever it found (`{}` is
  valid), `format_recipient_context` renders only the fields present, and a draft is never dropped
  for want of context — it is just less specific, which is the pre-#1625 behaviour. An unscraped
  profile logs DEBUG; only a failed *read* warns.
- **Context is not licence to invent.** The block is headed "everything I know about them, and
  nothing more", and the system prompt forbids inferring team size, budget, tools, problems or
  goals from a title or company, on top of the existing no-prices/no-timelines rules. The draft
  stays approval-gated either way.
- `JSON_UNQUOTE(JSON_EXTRACT(...))` hands back the four-character string `'null'` for a JSON null,
  so `_UNKNOWN_FACTS` filters it — otherwise the prompt reads "their title is null".
- **The stored name is never trusted on its own (#2132).** `dm_followups.first_name` is written by
  whichever lane opened the thread, and some read it from notification text: drafts went out
  addressed to "to", "on" and "liked", and one said "Hi Giri" to Saikumar. The URL is the
  recipient's identity, so a name it does not vouch for is dropped — "Hi there" beats the wrong name.
- When the LLM produces nothing the lane still falls back to `build_dm_from_template`, which
  ignores their reply entirely. That fallback is unchanged but now logs at INFO, so how often the
  least-relevant draft in the queue fires is readable.

## Message-thread resolution ladder (`utilities/linkedin/message_thread.py`, issue #731)

The ONE way LEM opens (and reads) a 1:1 thread.

- `open_message_thread` walks FIVE routes in order: profile anchor → tag-agnostic 'Message' text
  node → top-card **More** menu → direct compose URL from the profile URN (captured BEFORE any
  route navigates away) → messaging search. The legacy `button` route was retired 2026-09-01
  (#1796: zero matches on two live passes — the control is an `<a>`).
- Every profile-side Message control is attributed to the TARGET before it is clicked
  (`_control_belongs_to_target`, #1796): the target's own anchor carries NO `aria-label`, a
  "People also viewed" rail anchor carries `Message <Other Person>`, and a rail control is never
  clicked even when it is the only match. Candidates must also be shown (`is_displayed()` AND a
  non-zero size — the `0x0` sticky-header duplicate sits FIRST in document order).
- The ladder OWNS its windows (#1796): each route records `window_handles`, grades on the newest
  window, and closes what it opened — driver back on the original window — before the next route
  or the next person, success or failure. A thread verified in a new tab is re-homed onto the
  original by URL and verified again there, since `check_dm_replied` reads the sender from the
  window the driver is left on. `docs/sdui-selenium-notes.md` holds the measurements.
- A route only counts when the thread is **provably open** (`msg-s-*` events readable or compose
  form present), on either surface (profile may yield bottom-right `msg-overlay-*` chat, not
  `/messaging/`).
- Class names never keyed on — every locator is href / aria-label / TEXT.
- RIGHT person: compose URN comes from the person's own compose anchor or the URN beside their
  `/in/<slug>` in the page model (never "first URN in the document" — that's the viewer's own Me
  menu); a messaging-search row that links to a different slug is rejected outright.
- Names WHOLE-WORD (`name_matches`) — 'Chris' is a substring of 'Christine Baker' and reading her
  reply as ours sends the follow-up anyway.
- Bare compose form never ends the render wait (LinkedIn paints composer before message list);
  zero events = UNKNOWN.
- Verdict is **three-valued**: `ThreadState.REPLIED` / `NOT_REPLIED` / `UNKNOWN` — UNKNOWN makes
  the caller SKIP and leave the row due (a missed follow-up is recoverable, a follow-up to a
  reply is not).
- Self-name is a **required setting**, not a scrape: `users.linkedin_display_name`
  (Settings → Setup & Connection, its own `account-readiness` item) is what `resolve_self_name`
  compares against; scraped `profiles.data.full_name` is the fallback. One field, not
  first/last — message-group label is the full display name as ONE string.
- Winning route logged (`action_type='followup'`); `--dm-thread-url` reports the `reply_state`
  live.
- `--dm-thread-url` walks the ladder TRACED (`open_message_thread(trace=True)`, issue #2325), so
  its report carries, per route (`route_trace`): every candidate each scan saw (`aria_label_present`,
  `shown`, `belongs_to_target`), each element it chose, and the post-click surface (`url_path`,
  `composer`, `events`, `open_thread` and its `reason` from `open_thread_reason`). It also reports
  the top card's `degree` (`unknown` when no badge reads — never guessed) and the tab count
  `windows.before`/`after`. A walk whose every click reads `compose_screen_without_messages` is the
  no-prior-thread compose screen the ladder rejects by design (#1851) — the verdict names it rather
  than reading it as drift. Production walks leave `trace` off.
- Every thread reader walks open shadow roots too, and zero items is "nothing to do" only when the
  page agrees (#2463): after each failed route the ladder reads `message_editor_signal` (a visible
  editor labelled *message*, class-free). An editor the readers cannot see is selector drift — ONE
  warning per walk (`ThreadOpen.blind_routes`), and the probe reports it per route as
  `editor_signal`. Measurements: `docs/sdui-selenium-notes.md`.

### Reading a thread and SENDING into one are different questions (issue #1030)

`send_dm_now` NAVIGATES to an addressed composer via `open_addressed_composer` rather than clicking
its way there, and it refuses unless `composer_recipient` names someone — `compose_url_for` carries
both `recipient=` and `profileUrn=`. Sent means the message LANDED (`_dm_send_landed`), never that
the Send control took a click.

The ladder answers "can I read this thread". A send needs more, so `send_dm_now` does **not** use it.

- `open_addressed_composer` is the ONE entry point for a message about to be sent. It **navigates,
  never clicks**: the URN comes off the person's own profile page, the compose URL is rebuilt from
  it, and the composer's recipient is read back. A wrong thread costs the read path a wrong verdict;
  it costs the send path a message in a stranger's inbox (the #1012 hazard class).
- The compose URL needs **`recipient=` as well as `profileUrn=`** — `profileUrn` alone selects the
  thread but adds nobody, so the page opens on an empty "Enter message recipients" field. That
  composer is *open* (so `thread_reading` reports success) and addressed to no one; `compose_url_for`
  is the one place that URL is built, for both paths.
- `composer_recipient` is the proof, and `''` is never "probably fine" — no recipient means **do not
  send**. Refusing to congratulate someone is recoverable.
- The recipient read is a **chain** (`RECIPIENT_SOURCES`, 2026-11-25): the two recipient-container
  classes, then a dismissible pill inside the recipient typeahead, then a link whose href is the
  TARGET's own slug or URN id. Each source must be safe on its own: nothing inside a suggestion list
  counts, and two different names from a class-matched source never count. The winning source is
  logged on success (`via <source>`); a refusal stays ONE WARNING with each source's hit count, so
  chrome-only (hits, no name) and selector drift (no hits) read apart in the production log.
- The **Send click is a chain** too (`_DM_SEND_LOCATORS`, 2026-11-27): the
  `msg-form__send-button` / `msg-form__send-btn` classes, the composer form's submit, then a button labelled exactly `Send`
  inside a form that holds an editor, then the same exact label across shadow roots. Exact, never a
  substring: `Open send options` sits beside Send. A miss is ONE WARNING with each locator's hit
  count — hits on a miss mean the button was there but not clickable — and a FAILURE row, never the
  lane's `DM send failed` ERROR.
- **Sent means the message LANDED**, not that Send accepted a click (`_dm_send_landed`): our text as
  the newest message confirms; text still sitting in the composer disproves; unreadable trusts the
  click and warns, because reporting a delivered message as failed invites a duplicate send.
- What broke: LinkedIn renders the affordance as `<a href='/messaging/compose/…'>`, and
  `send_dm_now` was still clicking `button[aria-label*='Message']`. It matched nothing, so **every**
  DM failed at step one — private DMs, scheduled DMs, appreciation and catch-up congratulations all
  ride this one function. It stayed invisible because the failure logged at INFO, which never
  reaches PostHog and so never escalated; it logs ERROR now.

## Owned-asset CTA loop (`resolve_artifact_delivery` in `content_alignment.py` + `_queue_artifact_delivery`, issue #624)

The ONE map from a CTA to its asset, and it names the CHANNEL — **lead magnet** is the
comment-keyword mechanic whose payload is a DM; **newsletter** is a subscribe LINK.

- Newsletter's `newsletter_url` rides in `artifact_cta_line`; #392's `split_link_for_first_comment`
  decides where it lands — OFF-platform newsletter → first comment (link in body costs 19–60%
  reach), linkedin.com newsletter → body (penalty is off-platform only).
- Attribution matches on BOTH halves (`content` OR `first_comment_link`); a first-comment-only
  count reads 0 forever for the mainline LinkedIn newsletter.
- Keyword delivery is **approval-gated**: lands as a `pending` `scheduled_dms` row
  (`source='artifact'`); blocked by an open draft from EITHER mechanic in BOTH directions; capped
  on `max_dms_per_day` at drafting AND re-checked at send. `record_lead_magnet_sent` fires on
  QUEUE.
- **The keyword is the CONSENT signal, so it has to be a whole WORD** (#1528). A bare substring
  test matched `AUDIT` inside "auditing our stack" and delivered a resource to someone who never
  asked — read from their inbox, that is a DM about something irrelevant to them.
- **Only a commenter we can actually DM gets a draft** (#1528). This lane OPENS a new thread, and
  LinkedIn allows that to a 1st-degree connection only, so a 2nd/3rd+ commenter's draft was
  un-sendable the moment it was approved. The gate is `can_open_dm_thread` on the badge the sweep
  already read off the card, and it **fails OPEN** — an unrendered badge is unknown, not "not
  connected". A thread that is ALREADY open (#485 nurture) is never gated this way: they replied
  to us, so the thread exists whatever the badge says.
- Attribution rides on `GET /user/newsletter-subscribers` (`count_artifact_cta_deliveries`):
  subscriber growth reads against the CTAs that actually delivered. `newsletter_links` is None
  (not 0) with no URL.

## Profile-viewer outreach approval gate (`engage_with_profile_viewer`, issue #1137)

Profile-viewer engagement is the one outreach lane that dispatched genuinely COLD contact with no
per-user control: the person has not engaged with us, only looked. Both of its outbound branches are
now gated by **ONE** preference, `profile_viewer_dm_auto_send` (default OFF).

- **ONE toggle, both branches.** A visit resolves to exactly one of them — we are connected to this
  viewer or we are not — so "DM a stranger" and "invite a stranger" are the same decision seen from
  two sides, never two settings.
- OFF (the default) files a **PENDING** row and dispatches nothing: `scheduled_dms`
  (`source='profile_viewer'`) on the 1st-degree branch, `connection_requests`
  (`source='profile_viewer'`) on the other. The invite branch reuses #398's table, its
  `auto_check_connection_requests` beat and its existing Connections review UI — no new table, no
  new review surface. ON restores the pre-#1137 direct dispatch exactly.
- **The gate fails CLOSED.** `get_engagement_preferences` fails soft to an empty answer, and an
  empty answer reads as OFF — otherwise the runs where we could not read the user's posture are
  exactly the runs that send cold outreach unattended.
- **The COMMENT half is never gated.** Commenting on a 1st-degree viewer's post is public,
  reversible engagement, and it still wins over the DM fallback as it always did.
- **The follow-up ladder starts at the SEND, not the draft.** Direct dispatch starts the
  `profile_viewer` sequence when it fires; the gated path starts it in `send_scheduled_dm` when a
  `source='profile_viewer'` DM actually LANDS. Starting it at draft time would queue follow-ups for
  a conversation that may never be approved; not starting it at all would make gating the lane
  silently delete its follow-ups and the reply check behind them (#623).
- **Both queue paths dedup before writing**, because the analytics page lists the same viewer on
  consecutive days: the DM shares the one-open-draft-per-thread rule with #485 nurture and #624
  artifact (this is the coldest of the three, so it is the one that yields), and the invite reuses
  `get_requested_person_keys` — ever-requested, any status, the same rule the nightly sourcing scan
  follows. A skip is DEBUG; it is the designed no-op, not a missed opportunity.
- **Both dedups are read BEFORE the draft is written**, not just before the insert
  (`_profile_viewer_dm_blocked` / `_profile_viewer_connect_blocked`). A blocked visit is this lane's
  STEADY state rather than its exception: the walk re-lists the same viewer every loop for as long
  as they sit inside the lookback window, only the first visit can queue anything, and the invite
  half's dedup is PERMANENT. Asking at insert time would spend a template render + history-dedup
  call (DM), or an activity summary + personalised draft + refinement pass (invite), on every later
  visit, forever, for a row that can never be written. Direct dispatch asks neither question — it
  has no queue to collide with, which is the pre-#1137 behaviour the toggle restores.
- **The queued invite backlog stays inside the SHARED cap.** `count_open_connection_requests` counts
  a PENDING row as spent `max_invites_per_day`, and nothing ages one out, so `_queue_profile_viewer_connect`
  files only while `max_invites_per_day - sent_today - open_requests > 0` — exactly the arithmetic
  `_connect_target_budget` (#486) and `roster_connect_budget` (#979) spend. Without it, cap-many
  unapproved viewer drafts would hold BOTH of those lanes at zero permanently; direct dispatch never
  could, because an invite it sent counted only for the day it was sent.
- **Out of scope, deliberately:** roster connect escalation (T6). `roster_auto_connect=false`
  already means zero exposure with no dispatch path around it — that toggle IS the human in the
  loop. Full rubric and the round-2 revert: `docs/graphs/engagement-outreach-dm.md`.

## The outbound gate, and the audit that reads its backlog (`utilities/ai/outbound_qa.py`, issues #1964 / #1968)

`outbound_violations(text, surface=…)` is the last look at a body before it leaves for a real
person. It grades whether the text is a MESSAGE at all — an assistant aside ("To assist you
effectively, I need the actual message history JSON…"), a prompt-vocabulary leak, an unfilled
`[link]` — not its quality, and it is a fail-closed predicate on the send path, never a flag or
a score. `send_dm_now` refuses a tripped body and gives up on that message; `invite_to_connect_now`
drops a tripped invite note (`SURFACE_INVITE_NOTE`) and sends the invite bare, because the note
is optional on an invite already decided. The anchoring rule for every pattern is in the module
docstring: each one earns its place against the FALSE positive, since a hit discards real copy.

The gate bounds what SENDS. It does not count what was drafted before it existed and is still
sitting in an approval queue — those rows never reached the `Sending DM:` log line the 2026-09-04
incident was traced from. `scripts/audit_outbound_drafts.py` (#1968) is that count: every
`scheduled_dms.message` (graded as a DM) and `connection_requests.message` (graded as an invite
note; a NULL note is counted apart, never tripped) through the SAME predicate, reported by table /
status / source / check with an 80-char masked excerpt per row and never a full body. It reads
through `list_scheduled_dms_for_audit` / `list_connection_requests_for_audit` on the db facade —
the one cross-user, unpaged read of an outbound body — and those return **None on a fault**, which
the script refuses (exit 2) rather than report as zero. It is read-only by default; `--cancel` is
the one write and never a side effect of the report: it moves a tripped row to `canceled` only
while the row is still queued (`pending`/`approved`/`scheduled` for a DM, `pending`/`approved` for
a connection request — `sending` is in flight and belongs to its task), via the same status
updaters the SPA's Cancel button uses. `sent` / `failed` rows are the historical record and are
never touched. It runs from STDIN inside the production image
(`sudo docker exec -i celery_worker python - [--cancel] [--json] < scripts/audit_outbound_drafts.py`),
against `mysql_db`, never `lem-it-mysql`.

## Session window gate — shadow and enforce (`utilities/engagement_window.py`, issue #2628)

`session_window_decision(user_id, lane, now, tz, sessions_today, user_started, approved_comments,
post_times)` is the pure answer to "may a BACKGROUND browser session open now": Monday–Friday,
07:00–19:00 in the user's own timezone, inside window A (08:00–08:45) or C (12:30–13:15), at most
3 sessions per local day (4 when the volume needs a fourth block). Per-user windows and the
experiments are later phases.

- `SESSION_WINDOW_MODE=off|shadow|enforce`, read at call time, default **off**. With `off` or
  `shadow` every schedule and behaviour is unchanged (`test_session_window.py` pins it). Both
  modes run `observe_session_window` at `get_docker_driver`, the one seam every
  `get_driver_wait_pair` lane reaches (DMs, invites, stale-invite withdrawal, `comment_on_post`,
  content generation), so the gate needs no per-beat crontab edit.
- **Shadow** never refuses. A would-defer is an INFO line plus one `session_window_shadow` event
  (`reason`, `lane`, `window`), never `log_warning`. Reasons: `weekend`, `night`,
  `outside_window`, `over_daily_target`.
- **Enforce** raises `SessionDeferred` (a `BaseException`, so a lane's `except Exception` cannot log
  a designed deferral as a failure). `DailyCapAwareTask.__call__` catches it and re-queues the same
  task with `eta=next_window_start(...)` — the next block start on a weekday, a capped day skipped
  — and ends `no_op`. Deferred, never dropped; if the re-queue itself fails the deferral is
  raised so it never reads as success. The event is the shadow one with `window="deferred"`.
- **Volume-scaled blocks** (`session_blocks`): none approved is A and C; otherwise ~88 s per
  approved comment (`get_approved_comment_candidates`) spread over 2–4 blocks of 45–60 minutes
  (100 comments ≈ 3 × 49 min), the extra blocks at 16:00 (D) and 10:00 (E). **Window B** opens
  15 minutes before to 60 after each scheduled post (`get_scheduled_post_times`).
- Content generation (`run_content_plan._resolve_user_profile`, the `ai_helper` carousel) catches
  the deferral and writes from the cached profile instead of waiting.
- A NULL or unparseable `users.timezone` falls back to America/New_York, NOT UTC; a bad value warns
  once per process. The per-local-day session counter is Redis; Redis, DB or any state fault fails
  OPEN (the session opens).
- **User-started exemption is an explicit flag**, `get_docker_driver(user_started=True)` via
  `get_current_profile`, never a session-name match: the on-demand profile refresh
  (`update_stale_profile(force_refresh=True)`, the SPA button) passes it and the nightly sweep,
  which shares its session name, does not. A Publish click and a cookie/PIN login open no
  separate session today; one that does must pass the flag.
- **Per-user windows (#2767, Phase 3).** `engagement_preferences.session_windows` (JSON list of up to
  four `{"start","end"}` `HH:MM` entries, named A, C, D, E in time order) and `session_timezone` (IANA
  zone) replace the default A/C windows and `users.timezone` for that user. NULL means the defaults.
  `engagement_window.parse_session_windows` / `valid_session_timezone` validate on write (the
  upsert) AND on read: an inverted, overlapping, under-15-minute or out-of-range set (outside
  07:00–19:00, the owner's ban), or an unknown zone, falls back to the defaults at DEBUG, never a
  repeated warning. **Only `enforce` reads them** (`get_session_window_prefs`); `off` and `shadow`
  never touch the columns, so they stay byte-identical. The weekday-only rule, the night ban and the
  `user_started` exemption are not configurable. Volume blocks start at the user's own window starts.
- **Mode line + enforce-readiness audit (#2793).** Each worker process logs `Session window mode:
  off|shadow|enforce` once at INFO (`log_session_window_mode_once`, at worker start and on the first
  session), so `/opt/lem/logs` shows when the mode changed. `utilities/session_window_audit.py` is
  the read-only check that was a manual SQL query: for the last N (default 14) COMPLETE local days
  in the zone enforce resolves (`valid_session_timezone(session_timezone)`, else `users.timezone`,
  else America/New_York) it reports `logs` rows at night (19:00–07:00) or on a weekend, and browser
  sessions per local weekday against `SESSION_DAILY_CEILING`. Sessions are counted from the
  session-open line `get_docker_driver` writes to the persistent log (`cqc_lem_YYYY_MM_DD.log`, UTC
  dated, plus `.log.N` backups): `<UTC stamp>Z Selenium session '<name>' egress=… | user_id=N`; many
  sessions write no `logs` row. A line without `| user_id=` is ignored. A day whose log file is
  missing is unreadable, which is INSUFFICIENT, never PASS. Verdict: `PASS`; `FAIL` (each offender
  listed with time and name/action_type, so a human can rule out a user-started session, which the
  gate exempts by design); `INSUFFICIENT` (mode is not `enforce`, retained logs do not show enforce
  in force from the first audited day, or a day is unreadable). Run it with
  `sudo docker exec -i celery_worker python - [--json] [--days 14] [--user-id 1] < scripts/session_window_audit.py`.
  The Monday 13:00 UTC beat `auto_weekly_session_window_audit` (default queue, no browser) runs it
  for every active user and logs `Session window audit: user_id=N mode=… days=… verdict=…` at INFO;
  only `enforce` + `FAIL` calls `log_warning`. It writes nothing and changes no behaviour.
- The host-cron SDUI drift probe is not a Celery beat and is not gated; it runs Mondays 16:00 UTC.
- Owner action: run shadow for 7 days or more, then `SESSION_WINDOW_MODE=enforce`. Rollback:
  `off`.

## Browser-session budget (`utilities/human_pacing.py`)

`SESSION_BUDGET_MODE=off|shadow|enforce` (default off) bounds how many browser sessions an account
opens per hour and per day and spaces them with seeded gaps. `get_driver_wait_pair` asks
`admit_session` under the account's session lock, before Chrome starts; an over-budget session raises
`SessionDeferred`. The warm-up rule, the invite batch, the browser-profile decision and the rollout
order are in `docs/session-rotation-and-browser-plan.md`.

## Human pacing (`utilities/human_pacing.py`, issue #626)

The ONE place cadence is decided.

- Read-time delay (`pace_read` — length-scaled, floored at `PACING_READ_MIN_SECONDS`, ceilinged
  below `MAX_INLINE_SLEEP_SECONDS`).
- `dispatch_jitter_seconds` countdowns on every beat-dispatched engagement task (own-post replies
  use `PACE_RESPONSIVE`).
- `daily_budget`/`remaining_actions` turn each per-day cap into a stable random draw (weekend
  asymmetry + occasional rest days) under one account-level envelope.
- Seeded on (user, action, date) and persisted in Redis — a retry never re-rolls.
- Fails open — no Redis, or `HUMAN_PACING_ENABLED=false`, restores pre-#626 behaviour.
- Pacing only slows us down; the 429 breaker in `rate_limit.py` is the separate, harder gate.

### Catch-up touches leave one at a time (`auto_check_catchup_touches`, issue #2141)

The catch-up drip used to dispatch every approved touch inside the daily budget in the same beat,
with no eta — seven catch-up DMs went out in 4m50s on 09-21. It now spaces them the way
`auto_check_scheduled_dms` spaces scheduled DMs (#2103):

- **Stagger.** One user's touches get etas at least `dm_send_gap_seconds` apart (seeded on user +
  touch, so a re-run beat re-derives the same gap). The first leaves now.
- **Orphan window.** An eta never lands past `_MAX_CATCHUP_STAGGER_SECONDS` — the smaller of the
  reaper's 2h lookback and the broker `visibility_timeout` (~80 min by default), minus 15 min,
  measured from the `sending` claim. Past `visibility_timeout` Redis re-delivers a still-waiting eta
  task to a second worker (`task_acks_late`). A touch that would cross it is never claimed
  — it stays `approved`, does not spend the daily budget, and a later beat takes it.
- **No stacking.** A user with any touch still in `sending` gets no new batch that beat
  (`get_user_ids_with_catchup_touches_in_flight`, read before the run claims anything; fails open).
- **Orphans.** The reaper re-queues at most ONE lost touch per user per beat, so a restart that drops
  a staggered batch does not re-send it as a burst.

Touches held by either rule count as `spaced` on the `catchup_run` report, and a beat that only held
touches reports status `spaced` (DEBUG — it is the design working, every 20 minutes).

## Comment outcome tracking (`sweep_comment_outcomes` + `utilities/comment_outcomes.py`, issue #628)

Commenting used to be write-only. Read-only T+24h sweep revisits each un-checked `logs` comment
row, locates it via the #478 thread map, writes ONE `comment_outcomes` row: author replies,
thread replies, likes, whether we replied, `visible_most_relevant`.

- **Three-valued on purpose**: 1 present under 'Most relevant' — or present on a thread LinkedIn
  rendered no sort control for at all, since nothing is ordered there (#1117) — 0 absent under
  'Most relevant' but present under 'Most recent' (the May-2026 demotion signal), NULL when the
  sort control couldn't be read. NULL rows excluded from the demotion denominator. What separates
  the two no-label cases is the evidence scan: a row that still NAMES a sort is drift and stays
  NULL, a scan that came back blind stays NULL too (an empty capture is equally a failed read), and
  a scan that described the page without naming a sort is an affordance LinkedIn did not render.
- Unfindable comment = SKIPPED.
- Weekly report (`auto_weekly_comment_quality`) ships rates to PostHog + `/user/engagement-analytics`.
- Demotion rate > `COMMENT_DEMOTION_HOLD_RATE` on ≥`COMMENT_QUALITY_MIN_SAMPLE` readable readings
  **holds that user's feed commenting** (`hold_commenting` in `rate_limit.py` — narrower than
  `pause_automation`) and escalates as CRITICAL.
- **Reader v2 backfill + tripwire** (#2663, `COMMENT_OUTCOME_READER_V2` on only): the sweep spends any
  capacity left under `_MAX_OUTCOME_CHECKS_PER_RUN` on `get_comment_outcome_backfill_targets` —
  comments with a v1 row and no v2 row, `comment_followups` known positives first (exempt from the
  168 h ceiling). The re-read is a NEW `reader_version=2` row; the v1 row stays. A SKIPPED v2 read is
  stamped v2 up front, so it is never re-selected as an unread v1 row. `check_outcome_reader_disagreement`
  runs in the daily dispatch: ONE warning + `outcome_reader_disagreement` when the follow-up sweep saw
  replies on a post whose latest CHECKED v2 outcome reads `reply_count = 0`. A v1 row is unscored and a
  skipped row read nothing, so neither counts. Reader rules are unchanged.
- Live: `scripts/linkedin_live_validation.py --comment-outcome-url`.

## Suppression tripwire (`auto_suppression_tripwire` + `utilities/suppression.py`, issue #629)

2026 LinkedIn penalties are SILENT — a flagged account sees its reach step-collapse
(8,500→340 pattern) and stays collapsed 60–90 days, no notification.

- A daily beat reads each user's own `build_engagement_trend` series and compares **impressions
  per post** (or engagement per post when impressions weren't captured — a single impression-less
  day switches the whole comparison, never mixes scales) against their OWN trailing 14-day median.
- Days with no posts dropped BEFORE measurement — `SUPPRESSION_CONSECUTIVE_DAYS` means consecutive
  **posting** days, a weekend off is never a collapse.
- Posting days younger than `SUPPRESSION_MIN_POST_AGE_HOURS` (72, judged in whole days) are
  dropped too (#2114): a post still accruing impressions read against a MATURE median is an age
  artifact (live: 14 and 25 at ~1.5 days vs a median of 87 read as a 75–91% "drop"). `0` turns
  the gate off. The history window widens by the same days so the baseline stays full.
- Every daily reading logs at INFO (`Suppression reading for user N: state=… median=… recent=[…]`),
  so a long `watch` can be checked from `/opt/lem/logs`, not PostHog alone.
- The `suppression_check` event carries the same per-day reading: `reach_recent` (one
  `{date, value, drop, posts}` row per scored posting day) and `too_young_days`. `watch` needs
  only ONE of those days over the ratio, so `reach_max_drop` alone cannot tell one flat post from
  a real collapse.
- ≥`SUPPRESSION_DROP_RATIO` drop sustained, or #628's demotion verdict, `pause_automation()`s
  **engagement only** (posting is API-driven and never gated); read-only stat-capture lanes
  exempted via `is_measurement_paused` (freeze them and a recovered account can never be seen to
  recover).
- WHY recorded in Redis (`record_suppression_trip`, no TTL), emails the user, escalates as
  CRITICAL.
- Cold start / thin baseline (<`SUPPRESSION_MIN_BASELINE_POSTS`) / zero baseline = `unknown`,
  never actioned; one bad day = `watch`.
- Pause re-armed daily while the trip stands; only refreshed when the standing pause is the
  tripwire's own.
- Recovery is human: `POST /user/automation-resume` behind `SuppressionBanner.tsx` off
  `GET /user/automation-status` — reports a recovered reading beside the standing trip but leaves
  the decision to the user.

## Company-page invitations (`utilities/linkedin/company_page_inviter.py`, issue #732)

A paced DAILY drip, not the once-a-month blast it used to be.

- Run bounded by the SMALLEST of three ceilings: `max_company_page_invites_per_day` clamped by
  `max_invites_per_day` and run through `human_pacing`; **credit spread**
  `credits_remaining / days_left_in_month` (renews on the 1st, REFUNDED on accept); live credit
  count (hard stop at 0).
- A `0/0` counter is `credits_unknown`, never `credits_exhausted` (#2095): no pool at all means
  the counter never rendered. Skipped with a WARNING naming the reading; `0/N` stays exhausted.
  The session runs with `needs_images=True` — images-blocked, the lane read 0/0 on 15 of 15
  runs while the probe read 50/50 the same days.
- `plan_daily_invites` decides all of that BEFORE a Chrome session opens — most days the
  allowance is zero.
- Idempotency is durable, not Redis: today's spend SUMMED out of `logs` rows
  (`count_company_page_invites_sent_today` — one batched row carries a count).
- Every run emits `company_page_invite_run` — including the ones that send nothing, since a
  series carrying only sends can't tell "paced to zero" from "silently broken".
- A `LinkedInRateLimited` back-off (from the session or the batch) is `rate_limited` at WARNING,
  never `failed`/`session_failed` at ERROR — it self-clears, like every sibling lane's (#2353).

## Groups sync — and reconciling the rows it already wrote (issues #1316, #1487)

`/groups/` renders the joined list AND a rotating "Groups you might be interested in" rail on one
page, with identical `/groups/<id>/` hrefs. `_enumerate_joined_groups` used to take both, so the
weekly sync INVENTED memberships and `auto_comment_in_groups` walked into groups the account never
joined. #1316 filters on the nearest preceding heading; #1487 is the other half — the rows the old
sync already wrote are still sitting `enabled=1`, and only a write can clear them.

- **`_read_groups_directory` is the ONE walk**, and it reports BOTH populations: `joined` (what the
  sync upserts) and `recommended` (ids the page positively filed under a recommendation heading).
  `_enumerate_joined_groups` is the `joined` half under its old name, because that is what the
  read-only `--group-membership` probe drives.
- **Reconciling fails CLOSED at every step**, because the cost of being wrong is a group the user
  IS in going quiet with nobody to notice. A walk that enumerated nothing reconciles nothing; a
  cross-check (`_GROUPS_DIRECTORY_CROSSCHECK_SEL`) that could not be READ reconciles nothing; a
  cross-check that matched ZERO on a walk that found rows is the tripwire going blind — a WARNING,
  and still nothing disabled. That cross-check is one control per JOINED row, so it also counts
  them: a walk that kept FEWER joined rows than the page renders controls has had its heading
  attribution file memberships as offers (a re-worded joined heading does exactly that), and no id
  is disabled on a recommendation heading that run — they drop to the ABSENT population and are
  asked on their own pages instead. Only the 60-anchor cap explains a short walk innocently, so
  `_GROUP_DIRECTORY_ANCHOR_CAP` is a named constant a test holds against the walk's own literal.
- **"Not enumerated" is not "not a member."** The walk scrolls a fixed `(600, 1200, 1800)` and caps
  at 60 anchors while user 1 already renders 55, so absence can be lazy-load. Two populations, two
  standards of proof: an id the page filed under a recommendation heading is disabled on that
  reading alone; an id merely ABSENT is asked again on the group's OWN page
  (`_confirm_group_membership`), and only a header Join control disables it. `unknown` is a real
  answer and is never actioned.
- **The group-page reading is presence-of-share-box + absence-of-Join**, never a Leave button: the
  2026-08-14 live header carried no membership control at all. Controls are scoped to the header
  because the page renders a *Join* per card in its own recommendation rail — #1012 one layer down,
  in the reading rather than the click — and a label must LEAD with the verb, or a group named
  "Join the Data Guild" reads `not_member` with its share box on screen. A lead-Join AND a share box
  together is a CONTRADICTION, not a Join that outranks it — that is what the scope having reached a
  rail card looks like — so it answers `unknown` and the group is asked again next run.
- **A disable is `enabled=0`, never a DELETE.** `disable_user_groups` is its own auditable writer
  (not the SPA's `set_groups_enabled`): it only ever writes that one column, leaves `post_enabled`
  alone, logs the user and the ids it switched off, and leaves the row for `get_user_groups` so the
  Account UI can turn it back on. Whatever `GROUP_RECONCILE_MAX_CONFIRMATIONS` leaves over is logged,
  not silently dropped — and the ids inside the cap are SAMPLED from the whole backlog, never sliced
  off its front: `get_enabled_group_ids` answers in a DETERMINISTIC order (see rotation below), so a
  fixed head re-asks the same ids every week and a tail sitting behind more than ten real
  memberships is never reached at all.

## Group commenting rotates, the same way the weekly post already did (issue #1719)

`auto_comment_in_groups` (`_group_walk_deadline`, issue #1198) stops the walk between groups once
its own time budget is spent, deliberately keeping whatever it already commented rather than being
cut down mid-comment. That is right for ANY one run — the defect was what it did across runs:
`get_enabled_group_ids` carried no ORDER BY, so the walk started from the same fixed row order every
day, and any user with more enabled groups than one run covers had the SAME tail groups skipped by
"ran out of time" forever — never a one-off, which is exactly what turned this into a
`RecurringWarning` (3+ in 24h escalates to a grouped `$exception`, `utilities/log_escalation.py`).

Fixed the way #858 already fixed the identical starvation for the POSTING lane:
`last_comment_run_at` (least-recently-walked first, NULL sorts first) orders `get_enabled_group_ids`,
and `record_group_comment_run` stamps it for every group the walk REACHES this run — whether or not
a comment landed there, so an empty feed still moves to the back of the line. A group the deadline
causes the walk to SKIP is left untouched, so it sorts to the front next run instead of being
skipped again.

**The run is sized to its budget (issue #2134).** Rotation made the skipping fair but not rare: 25
enabled groups against a ~50-minute budget reached 4-5 per run, so "ran out of time" still fired in
11 of 14 runs (audit 2026-09-10 → 09-24, A-11) — a planned outcome reported as an anomaly.
`_plan_group_walk` now sets out only for the rotation's head the budget fits at
`GROUP_WALK_SECONDS_PER_GROUP` (5 min) apiece, always at least one; the rest are deferred at DEBUG
and lead the next run. `_group_share_deadline` hands each group an even share of what is LEFT as
its `deadline_ts`, so a stalling feed cannot spend the later groups' time and a fast one donates
its surplus. Fewer navigations per Chrome session also means less renderer memory, the cause of
the walk's "Browser tab crashed" stops. The "ran out of time" warning survives only as the signal
that a group overran its share by more than the reserve — a real defect when it repeats.

## Weekly group post — draft, preview, publish (issue #932)

A group post used to be written and published inside ONE Selenium run, so the only thing the user
ever saw about it was the per-group *Post* toggle: never the text, never a chance to revise it. It
is now two beats with a review window between them.

- **`auto_draft_group_post`** (beat `group-post-drafts`, Sundays 15:00) is the ONE place a group
  post's text is written. It opens NO browser — voice comes from the cached profile
  (`load_profile_for_user`) — so a draft costs one LLM call and no Chrome session slot. Which group
  it writes for is still the least-recently-TRIED post-enabled one (`get_next_group_for_post`, #769
  / #858), so the weekly slot keeps rotating.
- **`auto_post_to_group`** (beat `group-posts`, Tuesdays 15:00) publishes that draft and generates
  nothing. **A run with no READY draft publishes NOTHING** — falling back to a fresh generation
  would ship exactly the un-previewed post the draft replaced.
- **Silence ships it.** The resting state is `ready`, not a pending approval: the default cadence is
  unchanged, and a user who never opens the SPA still gets their weekly group post. The preview is
  there for the user who *does* want to look — they can rewrite the text or skip the week outright
  (`GroupsCard`, `GET`/`PUT /user/group-post-draft`, both scoped to the caller's OWN open draft; the
  request never names a draft id).
- **One open draft per user.** The draft beat skips a user who still has one, because that draft may
  already carry their edits — carrying it forward beats replacing it with a generation they never
  asked for. A publish run that never reached LinkedIn (dead session) leaves the draft open, so the
  text the user already approved is what ships next week.
- **The draft dies with its group's turn.** It was written FOR that group, so an unpostable group
  (#858) marks it `failed` as well as stamping `last_post_run_at`, and a group whose *Post* switch
  was turned off between the two beats marks it `skipped` rather than publishing into a group the
  user opted out of. Either way the next draft is written fresh for whichever group is next.
- **Only a user may cancel a post they approved.** "No group takes posts" is what cancels a draft, so
  `get_post_enabled_group_ids` answers `None` — never `[]` — when the read FAILS: a DB hiccup that
  said "empty" would silently skip every user's reviewed draft for the week, edits and all. Unknown
  leaves the draft open and it ships at the next slot.
- **An unsaved rewrite is unsaved changes.** The editor registers with the settings page's save
  registry (`useRegisterSaveSection('group-post', …)`), so *Save All* writes it and the
  unsaved-changes guard fires on leaving. Without that the page would report a clean save having
  written only the toggles, and the text the user thought they'd replaced is what would publish.
- **Skipping is reversible, and a group post can carry media** (issue #1224). The studio reads the
  newest `ready` OR `skipped` draft so a mis-click no longer costs the week; the user owns exactly
  those two statuses (`GroupPostDraftStatus.user_settable()`) and a restore that would make a SECOND
  open draft is a 409. Media rides the post-image surface, is gated by `owns_post_image_url`, goes
  into the composer BEFORE the text, and fails OPEN — text alone beats no post. Full posture,
  including the best-practice list the prompt and the studio share: **`docs/group-posts.md`**.
- **The undo window closes at the publish slot** (issue #1415). `utilities/group_post_slot.py` is the
  ONE place that boundary is computed — the first Tuesday 15:00 UTC after the row was last written,
  which is the slot the draft is WAITING ON. Not `created_at` alone: a draft the publish beat carried
  forward has a first slot already in the past, and measuring from it would make a skip on that row
  irreversible the moment it was made. The draft payload carries `can_undo_skip` / `undo_deadline` so
  the SPA shows **Undo skip** only while the PUT would honour it and says the skip is final after;
  the PUT refuses a late undo with 409. Undo restores the SAME row — never a regenerated draft, which
  is what the one-open-draft invariant forbids — and an undo on a week that was never skipped is an
  expected no-op (DEBUG). Unreadable timestamps fail OPEN: the accidental skip is the bug, and a
  restore ships at the next slot.

## Roster targets LEM can't comment on + opt-in auto-follow (issue #962)

The roster opens each target's `/recent-activity/all/` page directly, so no follow is needed to SEE
their posts. Authors who restrict commenting to connections or followers render **no comment
affordance at all**, and `comment_on_roster_posts` skips them fail-closed. Before #962 that skip was
invisible: the user could never learn that following or connecting would unlock the account.

- **The activity page is fastboot, the same way `/messaging/*` (#1774) and `/groups/*` (#1778)
  are** (#1979): its `<img>` load events drive the client boot, so a bandwidth-saver session with
  images blocked never mounts `<main>` at all — live-confirmed 2026-09-07 (a bare `"LinkedIn"`
  `<title>`, zero posts, the owner's name readable only inside the unrendered hydration payload).
  `automate_commenting` — the task `comment_on_roster_posts` runs inside, BEFORE the home feed gets
  a look — opens its session with `needs_images=True` for exactly that reason.

- **The signature is "posts, but nothing to comment with."** A visit that finds post text but where
  EVERY card resolves to `_card_for_textbox → None` records one blocked visit
  (`record_target_comment_blocked`). A page with no posts, or only short/reshare text nodes, is a
  plain skip and records NOTHING — "they haven't posted" says nothing about whether they accept
  comments, and badging those people would be a lie about their account.
- **The per-visit skip is DEBUG.** An author restricting comments is working behaviour on their side
  and repeats every rotation; warning on it would escalate and file a defect for a post nobody was
  ever allowed to comment on. Only the streak CROSSING `ENGAGEMENT_TARGET_BLOCKED_BADGE_STREAK`
  logs INFO, and exactly once (`streak == threshold`, not `>=`).
- **A landed comment clears the streak in the same statement.** `record_target_engagement` sets
  `comment_blocked_streak = 0` — the streak means "we could not comment here" and a comment IS the
  proof that we could. One statement, so the two can never disagree.
- **The badge names the fix, and does not overpromise.** Following unlocks a followers-only
  commenter; a connections-only one stays blocked, so the copy names both moves.
- **A truncated walk never badges anyone.** If the run's `deadline_ts` cuts the card walk short,
  "nothing offered a comment affordance" describes how far we got, not the author — that visit is
  dropped rather than recorded.
- **The run checks itself before it badges anybody** (`_record_blocked_visits`). Blocked visits are
  buffered and written after the walk, because `_card_for_textbox` drifting against LinkedIn's SDUI
  looks EXACTLY like a roster of restricted authors — and the badge would then tell the user
  something false about other people's accounts. Every visited target reading blocked, on a roster of
  3+, is treated as selector drift: `log_warning` and nothing persisted. Two out of two is an
  ordinary small roster and is recorded normally.
- **Auto-follow is OFF by default** (`roster_auto_follow`) and piggybacks on the roster pass only —
  the activity page is already open, so there is no dedicated follow session and no extra
  navigation. It runs AFTER the comment walk for that target: a follow click re-renders the top card
  and would stale the very cards the walk reads.
- **The follow lane draws its OWN paced budget** (`ACTION_FOLLOW`, cap `max_follows_per_day`,
  default 3). It is deliberately NOT in `ENVELOPE_ACTIONS`: `account_envelope` sums every envelope
  lane's budget, so joining it would ENLARGE a day's outbound allowance by the follow cap. The
  caller still passes `caps`, so the lane is **bounded by** the envelope without adding to it.
  Every hard gate applies too (`_follow_hold_reason`: `is_automation_paused` — which the #629
  suppression trip rides — and the 429 breaker), re-read per follow because a breaker can trip
  mid-run.
- **The control must NAME the page owner.** LinkedIn renders "Follow" inside feed cards and
  recommendation modules; clicking one of those follows the wrong account, which no retry undoes.
  The live probe for PR #963 proved neither anchor-walking nor geometry scopes this safely: the
  target's own `/in/<slug>` anchor also renders inside OTHER people's cards (an unbounded walk
  resolved "Follow Greg Hart" on Andrew Ng's page), and the first card's header Follow sits
  geometrically ABOVE the top-card Follow. What is stable is the display name: the page `<title>`
  ("Activity | \<Name\> | LinkedIn", read by `_activity_page_owner_name`, roster `name` as
  fallback) and every follow control's aria-label ("Follow \<Name\>") are written from the same
  string, so `_resolve_follow_control` accepts only owner-named labels (never a class name, never a
  bare nameless "Follow") — Route A prefers the control nearest the target's own exact-`/in/<slug>`
  anchor, Route B takes any owner-named control on the page. **A 1st-degree connection renders no
  toggle at all** (#1979) — LinkedIn auto-follows a connection and folds the control elsewhere — so a
  miss on both falls to Route C: the same page-native signal (`1st` badge, or the shortened top-card
  `Message <first>`) the sibling `_resolve_connect_state` already trusted resolves `following`, no
  element, and nothing is clicked either way. No owner name, or a miss on all three routes, returns
  `unknown` and clicks **nothing** — and a genuine three-route miss is cross-checked against the
  page's own follow affordance FOR THIS OWNER (`_follow_control_crosscheck_sel`:
  `[aria-label^="Follow <Name>" i]` and its Following/Unfollow siblings), so real drift escalates
  instead of reading as an ordinary quiet page forever. **The anchor has to be about the control,
  not about the page** (#2073): the first version cross-checked against the post cards, and an
  activity page renders posts whether or not it offers a follow control — so every page that
  legitimately has none (creator mode off, a restricted profile, a connection whose page-native
  signal did not resolve) graded as drift and warned on EVERY roster visit, until the repeat
  escalation filed an expected no-op as a recurring `$exception`. Naming the owner is also what
  keeps the "More profiles for you" rail's Follow buttons out of the count, and the read stays a raw
  CSS prefix match on the attribute — never the JS chain's own element filter, `shown()` visibility
  test, normalisation or route walk. **It is only PARTLY independent, and that is the one thing to
  know before trusting it**: it shares the chain's last assumption, that the label reads
  `"<verb> <owner>"`. A rotated ROUTE escalates in-lane; a rotated LABEL SHAPE answers zero to both
  questions and is silent here. The Monday drift sweep is what covers that residual — its
  `roster_follow` probe (`roster_follow_state` in `scripts/linkedin_live_validation.py`) still
  grades this surface against the page's POST CARDS and `sdui_drift_issues.py` files its own
  `agent:ready` issue, so the wrong-for-a-lane anchor keeps the one job it is right for. Its false
  positives cost a human one read of the probe's `visible_controls` (the re-grounding evidence)
  once a week, deduped to one open issue — not a recurring `$exception` per roster visit. Aligning
  that probe with the in-lane selector would silence this lane's total-rot detection entirely.
- **`following` is written only after the control confirms it.** LinkedIn REPLACES the top card
  rather than relabelling the button, so the check POLLS (`_await_follow_flip`) instead of re-reading
  once — losing that render race would cost the target a failed attempt it never earned. A flip that
  still never confirms counts as a failed attempt, because `following` is TERMINAL and recording it
  on a click that did not register is the one failure that never self-corrects. Two failures →
  `follow_failed`. A card that ALREADY says "Following" is recorded without a click and without
  spending budget: the zero-cost catch-up that stops the lane redoing this work every run.
- **Terminal means no more CLICKS, not no more reading.** A `follow_failed` target is re-read on
  later visits by `reconcile_roster_follow_state` — read-only, no click, no budget — and an
  affirmative "Following" clears the failure. An unverified flip is recorded as a failure precisely
  because it may have landed, so the next visit has to be allowed to notice that it did.
- **The daily budget is spent on the CLICK, not the outcome.** `record_action(ACTION_FOLLOW)` fires
  the moment the click is dispatched: LinkedIn saw the action whether or not we could read the
  result, and a lane whose verification broke must not be free to click every target on the roster.
  The remaining budget is re-read before every follow rather than decremented from a per-run local,
  so two overlapping runs for one user share one allowance instead of each spending the whole of it.
- **`FollowStatus` (db.py) is the ONE vocabulary** — the MySQL ENUM, the DOM reading the resolver
  returns, and every write site. A `StrEnum`, so a raw column value compares equal to a member with
  no conversion at any boundary, and a typo is an import error rather than a MySQL error at 3am.
- **Live grounding before the clicker:**
  `python -m scripts.linkedin_live_validation --roster-follow <profile-url>` opens the activity page
  and reports which state resolves plus every visible control label. Strictly read-only — nothing is
  clicked, nobody is followed. `unknown` on an account you know you don't follow means the top-card
  control rotated and the lane has gone quiet, not that the roster is fully followed.
- **Observability:** `roster_comment_blocked` / `roster_followed` ride the feed funnel and the
  `feed_scan` event. A rising blocked count with a flat followed count is a roster the user has to
  fix by connecting, not a broken selector.

## Appreciation-DM sources: recommendations + collaborations (issue #968)

`automate_appreciation_dms_for_user` advertises three triggers; two of them were permanent
empty-dict stubs, so only new connections ever produced a DM and the
`recommendation_received` / `collaboration` templates were dead code.

- **Two sources, both STANDING lists.** `get_recent_recommendations` reads the user's own
  profile → `/details/recommendations/` (Received tab); `get_recent_collaborators` reads the
  mentions notification feed (`/notifications/?filter=mentions`) — the nearest thing LinkedIn
  exposes to a collaboration event, i.e. somebody put this user's name in their own post or
  comment. Neither is an event queue: a recommendation never leaves the profile and a mention sits
  in the feed for weeks. Everything below follows from that.
- **Undated is SKIPPED, never thanked.** A card with no readable date could be from 2018, so
  `_parse_recommendation_date` / `_parse_relative_age_days` return `None` and the card is dropped.
  Only what falls inside `APPRECIATION_LOOKBACK_DAYS` (default 30) is a moment worth reacting to.
  Cards that render but NONE of which date is the one thing that warns: that is format drift, and
  it reads in production as "no recent recommendations" forever — a silently dead trigger. That
  tripwire survives the #1007 rebuild: the JS proves only the date SHAPE, so blocks that all resolve
  and none of which `_parse_recommendation_date` can read is the reader and the parser drifting
  apart, and it still warns.
- **A recommendation card is a DATE-CARRYING BLOCK around a `/in/` anchor, not a list item (#1007).**
  The 2026-08-03 grounding run found `/details/recommendations/` renders no `<li>`, no `<time>`, no
  `[data-view-name]` and nothing with `role='tab'`, so every rung of the original ladder was
  unmatchable and the scan read zero cards forever — the mentions half worked and this half was
  silently dead. `_RECOMMENDATION_ROWS_JS` reads the page in ONE call instead: climb from each
  `/in/` anchor to the outermost ancestor still about that one person (it stops the moment a second
  profile joins the block), keep the block only if it carries a "Month D, YYYY" line. That excludes
  the "Who your viewers also viewed" rail and the footer help-links list — the page's only
  `main div[role=list]` — structurally, not by class name, which is all this DOM has left. The tab
  click stays best-effort: the bare URL already lands on Received, and `?detailScreenTabIndex=2` is
  Pending, whose rows are recommendation *requests* and never thank-worthy.
- **`page_dated` is the recommendations tripwire.** Zero cards on a page whose text plainly carries
  "Month D, YYYY" is drift and warns; zero cards on a page with no date is an account nobody has
  recommended and stays a DEBUG no-op. Without that split the two readings are the same number,
  which is precisely how the dead ladder survived a merge. It is the page-vs-reader half only —
  the reader-vs-parser half is the undated-cards warning above, and both are needed.
- **The mentions half has the same tripwire, read off the page's own sentences (#1374).** Every rung
  of `_MENTION_CARD_LOCATORS` is about the card CONTAINER, so one SDUI wrapper rename answers zero to
  all four and reads exactly like a month with no mentions — which is the reading a probe run came
  back with on 2026-08-10 (`cards: 0`, `state: unknown`) on the same surface #982 had resolved a card
  on. `_mentions_page_native_count` counts "mentioned/tagged you" in the page's text, through no part
  of that chain, and `grade_zero_walk` decides what the zero means: the page still saying it while
  nothing resolves is drift and WARNS, the page saying nothing either is a quiet day at DEBUG, and an
  unreadable page is `unknown` and grounds nothing. Counting the same sentence production requires of
  a card is what makes it evidence rather than a second guess. The probe carries the identical read
  (`page_mentions` beside `cards`, `crosscheck_source` naming whether the image or the piped script
  answered) so its zero grades the same way. **The 2026-08-16 run settles the original question: 2
  cards, 2 dated, 2 in window, `page_mentions: 2` — the chain is intact and the August 10 feed was
  genuinely empty.**
- **`appreciation_touches` is the claim, and it is what makes this safe.** The beat re-queues
  itself every ~60s inside its window, so a standing list without a durable claim is a DM a minute.
  One row per (user, person, event_type); the unique key is the guarantee. `_dispatch_appreciation_dms`
  checks `has_appreciation_touch` BEFORE writing the message (a repeat costs no LLM call) and
  `claim_appreciation_touch` AFTER (so a missing template never burns a person's one shot). The
  claim lands before the send: a thank-you that fails to send is recoverable by a human, one sent
  twenty times is not — so an unreadable ledger reads as "don't send". `connection_accepted` flows
  through the same dispatcher and gets the same protection.
- **A profile URL is percent-DECODED before it keys anything.** SDUI escapes the hyphens of a
  vanity slug (`/in/jane%2Ddoe%2D1234`), and the 2026-08-03 grounding run returned exactly that,
  so `_normalize_profile_url` decodes the path as well as stripping query/fragment/trailing slash.
  Encoded and decoded are the same person; two spellings in `appreciation_touches` would mean two
  thank-yous. This is the shared normalizer, so the catch-up and roster ledgers get the same fix.
- **A name is read from the card's sentence when the actor link has none.** The same run found a
  mention whose `/in/` link rendered with no text at all, while the card plainly read *"Utkarsh
  Tiwari mentioned you in a comment in …"*. `_mention_actor_name` recovers the name from that
  sentence, bounded to the ≤5 punctuation-free words before the verb so notification chrome
  ("Unread notification.") can never be mistaken for a name. Nothing name-like left means the DM
  opens with "Hi there" — a deliberate fallback, since a generically addressed thank-you still
  beats not thanking someone who publicly featured you. The probe applies the same fallback, so a
  blank `name` in its report means production really would say "there".
- **The age has to be a STANDALONE token.** A notification card carries the quoted post as well as
  its own timestamp, and `$5m ARR` clears a `\b` just like `2h` does — so a word-boundary match
  would read a two-year-old mention as posted minutes ago and thank the person for it.
  `_RELATIVE_AGE_RE` requires start-of-text or a whitespace/bullet/bracket before the digits.
  Standalone is still not enough on a mention card, whose text is the WHOLE quoted comment ("we hit
  5m ARR" is a standalone `5m`), so since #2142 a mention is dated only by `_mention_stamp`: the
  age token that ends the card on its own line or after a bullet, which is where the live stamp
  sits (`docs/sdui-selenium-notes.md`). No stamp there means skip — never a whole-card fallback.
- **The stock `collaboration` template says what fired it.** A mention, not a project: *"thanks for
  the mention — genuinely appreciated. What are you working on at the moment?"*. It is the code
  DEFAULT only — a user who customized the template in `dm_templates` keeps theirs.
- **Appreciation DMs spend the ordinary per-day DM budget.** `_appreciation_dm_budget` is
  `remaining_actions(..., ACTION_DM, max_dms_per_day, count_dms_sent_today, caps=…)` — the same
  allowance and the same #626 account envelope `send_scheduled_dm` and the outreach funnel spend,
  computed ONCE per pass and threaded through all three triggers so they cannot each spend the cap.
  This is what the dedup ledger does not cover: the ledger stops one person being thanked twice,
  the budget stops thirty people being thanked at once, which is what the first pass after the flag
  is flipped would otherwise be. Whoever the budget cannot afford is left **unclaimed**, so a later
  pass thanks them; a spent budget also skips both scrapes rather than loading two pages for a list
  it cannot act on.
- **OFF until grounded.** `APPRECIATION_SOURCES_ENABLED` (default `false`, read at the call site)
  gates both scrapers. A scraper that finds nothing is a quiet no-op; one that finds the WRONG
  cards DMs real people, so the flip belongs to the owner after a live run of
  `python -m scripts.linkedin_live_validation --appreciation-sources` — read-only, messages
  nobody, claims no ledger row, and reports per card what production would do with it.
- **The result is counts, never a claim (#2096).** The task returned the string "Appreciation DMs
  Sent" on every pass — 44 of 44 in the September audit while `appreciation_touches` held 0 rows.
  It now returns `{"status", "found", "sent", "message"}`: `status` is `sent` only when a DM was
  dispatched, `no_op` when none was (logged DEBUG — a quiet day is not a fault), and
  `rate_limited` / `error` on the two catch paths. The session opens with `needs_images=True`: the
  recommendation and mention readers walk SDUI surfaces that a blocked-images session never mounts
  (the #1774/#1778 bug).

## Stale-invite withdrawal (`utilities/linkedin/stale_invites.py`, issue #969)

The beat `clean-up-stale-invites` had sat on the schedule at 02:00 every night returning
`{"status": "not_implemented"}`. Nothing withdrew anything, so pending invites accumulated forever —
LinkedIn caps how many may be outstanding at once, and a pile of months-old unanswered ones both eats
that ceiling and drags the acceptance rate the outreach features are judged on.

- **Withdrawing is ONE-WAY.** LinkedIn blocks re-inviting the same person for ~3 weeks afterwards, so
  every decision fails CLOSED. An invite whose "Sent … ago" stamp cannot be read is **never stale**
  (`parse_sent_age_days` returns `None`, and `None` is skipped), and a row with no resolvable
  Withdraw control is left alone.
- **Only the row's own `Sent …` line is parsed.** The text handed to the parser is the WHOLE card —
  name, headline, buttons — and a headline is free to read "10 years ago I started…". The trailing
  `ago` is required too. If LinkedIn ever stops writing "Sent", every row reads unreadable and the
  lane withdraws **nothing**; the run report's `unreadable` count (and one run-level warning when
  EVERY row is undated) is what makes that visible instead of silent.
- **ON by default since #1006 grounded it** (`STALE_INVITE_WITHDRAWAL_ENABLED`, default true;
  `false` — or any unrecognised value — still silences the beat). It shipped OFF because the
  selectors were written from the invitation manager as documented, not from a live grounding run,
  and an ungrounded Selenium lane that silently matches nothing is exactly how the catch-up lane
  (#792/#964) spent months doing nothing. The 2026-08-07 run closed that gap end to end: rows and
  their "Sent … ago" stamps read (43/43 dated, 0 unreadable), the list turned out to load on SCROLL
  rather than through a pager, and ONE owner-authorised real withdrawal proved the confirm dialog
  (a native `<dialog data-testid="dialog">` whose confirm button names the invitee). Re-ground it
  whenever the page moves:
  `python -m scripts.linkedin_live_validation --sent-invites` — strictly read-only, it resolves rows
  and describes them, **nothing is withdrawn by running it**. Zero rows has THREE readings and the
  probe separates them, because an account with nothing outstanding and a rotated row anchor report
  the same zero: it samples the page's own text (`page_text`) and reports the rendered empty state
  (`empty_state`, e.g. "no pending invitations"). Empty state ⇒ clean account, anchors **untested**;
  page text but no empty state ⇒ probable drift; no page text at all ⇒ the page never rendered and
  the run grounds nothing. The first live run (2026-08-03) returned zero rows on an account with no
  outstanding invites, which is why the distinction exists.
- **Paced and capped like every other Selenium lane.** `plan_withdrawals` decides the allowance
  BEFORE a Chrome session opens (most runs are zero and must cost no slot). The lane draws its own
  `ACTION_WITHDRAW_INVITE` budget — its own key, or `daily_budget` would overwrite the connection
  lane's stored draw with this different cap for the rest of the day — and is deliberately NOT in
  `ENVELOPE_ACTIONS`: housekeeping must never ENLARGE a day's outbound allowance. It still passes
  `caps`, so it is **bounded by** the envelope. Every hard gate (`is_automation_paused`, which the
  #629 suppression trip rides, and the 429 breaker) is re-read per withdrawal, because a breaker can
  trip mid-walk.
- **Oldest first.** The budget is small, so it is spent on the invites least likely to ever be
  accepted rather than on whichever row happened to render first. The list renders newest-first, so
  the run expands it (`_load_more_rows`, bounded) before reading — a walk that never loads past the
  first page can only see rows it must not touch, which looks exactly like "nothing is stale".
  `expansions` on the report says whether the walk ran out of road.
- **A handle read before a withdrawal is never spent after one.** A withdrawal RE-RENDERS the list —
  that is how verification works at all — so every click after the first re-reads the page and
  matches the target on its profile URL (`_resolve_control`). Re-using the original element handle
  has two failure modes and only one is harmless: the node is detached and the click raises, or the
  framework re-used that node for the row that shifted up into its place, and a one-way withdrawal
  lands on a DIFFERENT, possibly days-old invite. A row that cannot be re-identified is skipped —
  a missed withdrawal is recoverable next run, a wrong one is not. For the same reason a container
  holding more than one Withdraw control is rejected page-side rather than read as one row: it is the
  LIST, and accepting it would date every invite by the newest one's stamp.
- **The daily spend is counted on the CLICK, not the verdict.** One `logs` row per DISPATCHED
  withdrawal (`STALE_INVITE_WITHDRAWN_MESSAGE`; SUCCESS when the row was verifiably gone afterwards,
  FAILURE when it was not) and `count_invite_withdrawals_today` counts BOTH — the click already
  reached LinkedIn, and a lane whose verification broke must not be free to click every row on the
  page. Counting the immutable logs rather than Redis is what makes a second run the same day, or a
  worker restart, idempotent.
- **Only a verified withdrawal earns the success status.** A run that clicked without verifying, and
  a run whose stale rows all went stale before they could be clicked, both report `failed` — they are
  the two shapes selector rot takes here.
- **Observability:** every run emits `stale_invite_run`, including the ones that do nothing. A series
  carrying only withdrawals would reproduce exactly the invisible-stub problem this replaced;
  `rows_seen` is the tell.

## Connect escalation when following doesn't unblock commenting (`advance_roster_connect`, issue #979)

The invite budget is SHARED with every other invite lane, and this one is deliberately the junior
claimant: it may spend at most `ceil(remaining/3)` of `max_invites_per_day` on any run, so a roster
escalation can never starve the company-page drip or a direct connect. `requested` is written BEFORE
dispatch, so one target gets ONE shot even if the task is redelivered.

The rung above follow. The ladder per roster target is **blocked → follow (#962) → still blocked →
needs connection → (opt-in) auto-connect**, and every step of it is evidence-driven: a
connections-only author is indistinguishable from a followers-only one until a follow has been tried
and has failed to change anything.

- **`needs_connection` is a claim we have to have evidence for.** It is set only when a target is
  `follow_status='following'`, HAS a `followed_at`, and its PREVIOUS blocked visit was already after
  that follow — i.e. this is the SECOND post-follow blocked visit. One is a render race; two is the
  account telling us following was not the missing permission. A target that was never followed is
  never escalated, so a user who leaves auto-follow off never sees this badge from automation.
- **It is decided in the SAME statement that records the blocked visit**
  (`record_target_comment_blocked`), with `connect_status` assigned FIRST: MySQL evaluates SET
  clauses left to right, so updating `last_blocked_at` first would destroy the very evidence the
  test reads. The function returns a `BlockedVisit(streak, connect_status)` so the caller can
  announce the crossing exactly once, comparing against the state the run loaded.
- **A landed comment stands the escalation back down.** `record_target_engagement` resets
  `needs_connection` → `unknown` alongside the streak: commenting just worked, so "following didn't
  unlock commenting" is no longer true. Only that state is cleared — an invite already sent is a
  fact about LinkedIn that a comment does not undo. It stands down **in the run's own loaded row
  too**, not just in the database: the connect rung reads the roster row as the walk loaded it, so a
  target commented on THIS pass would otherwise still be carrying `needs_connection` when the rung
  runs a few lines later, and would spend its one invite on an account we had just proved we can
  comment on.
- **The badge names the ONE move left.** Distinct copy from the #962 badge
  ("Following didn't unlock commenting — connect with this account"), and it SUPERSEDES it: two
  badges naming different moves for one account is how a user stops reading either.
- **Free read-only advancement, every visit** (`reconcile_roster_connect_state`). LinkedIn already
  shows a Pending control or a 1st-degree marker on the page the roster pass has open, so
  `requested` and `connected` are read for nothing — no click, no budget, and NOT gated on either
  toggle, because a user who connected by hand must see their badge clear. It only ever moves
  FORWARD: `unknown` means "we could not tell", never "the invite vanished". `failed` is re-read
  for the same reason #962 re-reads `follow_failed` — terminal means no more SENDS, not no more
  reading, and a badge that can never clear is a permanently wrong answer. Only `connected` (the
  end of the ladder) and `unknown` (nothing has escalated) skip the read.
- **The connect reading names the page owner too** (`_CONNECT_STATE_JS`), for the reason
  `_FOLLOW_CONTROL_JS` does: "Connect" and "Message" render all over an activity page. A 1st-degree
  marker counts only inside the target's OWN `/in/<slug>` card, and a Message control counts only
  when LinkedIn is not still offering to Connect — open profiles expose Message to strangers.
  **One label is SHORTENED and needs the card, not the name:** LinkedIn writes the top card's
  Message control as "Message *Harshal*" (grounded 2026-08-03 — the full-name matcher missed it and
  only the 1st-degree marker carried that reading), and can render a bare "Connect" with no
  aria-label. Those two count ONLY inside the owner's own card (`ownerCard` — grow outward from the
  control until a profile link resolves; anyone else's link means we've grown into their module),
  never page-wide, because a "More profiles for you" rail can hold another Harshal. **Pending is
  always full-name**: LinkedIn writes it that way, and a wrong `requested` freezes the ladder
  instead of merely stalling it. The shortened path only ever adds a reading where the strict one
  returned `unknown` — it cannot take one away.
- **Auto-connect is OFF by default** (`roster_auto_connect`) and INDEPENDENT of `roster_auto_follow`
  — an invite is heavier and less reversible than a follow. It fires only for `needs_connection`
  targets and every hard gate applies (`_outbound_hold_reason`, re-read per target).
- **No new invite mechanic, and NOT via Outreach/Leads.** The invite is enqueued onto the existing
  rail — `send_roster_connect_invite` (`se_outreach`) is a thin wrapper over the same
  `invite_to_connect_now` the reactive profile-viewer and proactive #398 flows use. It runs as a
  task rather than inline because that rail opens its OWN Chrome session, and a second session
  inside the roster pass's would take a slot out of the pool the Selenium lanes share. Outreach /
  Leads / Pipeline are DM-sequence flows for prospects: a curated peer needs comment access, not a
  sales journey, and a second invite path would double-spend LinkedIn's invite tolerance.
- **Roster invites take a MINORITY share of the shared budget.** There is no roster invite cap:
  `roster_connect_budget` spends the same `max_invites_per_day` (`ACTION_INVITE`, with queued-but-
  unsent requests counted as spent) and takes at most `ceil(remaining / 3)`, min 1, so #398's lanes
  are never starved. Most days that arithmetic is 0–1 invites — the ladder is slow by design.
  The budget is re-read per target AND the run's own dispatches are subtracted (`queued_this_run`).
  Both halves are needed: unlike a follow, the send is ASYNCHRONOUS, so nothing durable records the
  invite until the task reaches LinkedIn — a re-read alone would hand every target in the walk the
  same "3 left" and invite a whole roster of restricted authors in one pass.
- **ONE shot per target, ever.** `requested` is written BEFORE the dispatch: a lost dispatch or a
  worker that dies mid-send must not leave the target eligible for a second invite. Only a send that
  provably never reached LinkedIn (429 breaker / kill-switch → `LinkedInRateLimited`) hands the
  target back to the ladder. A real failure is terminal (`failed`, badged, never auto-retried), and
  an "already connected" answer records `connected` rather than badging a connection as a failure.
  `ENGAGEMENT_TARGET_CONNECT_TERMINAL` is the closed vocabulary for that, and
  `queue_roster_connect_invite` re-checks it even though its caller already did.
- **`ConnectStatus` (db.py) is the ONE vocabulary** — MySQL ENUM, DOM reading, write sites — exactly
  as `FollowStatus` is, and a unit test parses the ENUM out of the migration so a member added
  without one fails in CI.
- **Live grounding:** `python -m scripts.linkedin_live_validation --roster-connect <profile-url>`
  reports what the top card says about our connection (Pending / 1st-degree / nothing readable) plus
  every visible control label. Read-only — no invite is sent. Note this rung ships NO new clicker at
  all: the only thing that clicks is the already-grounded Connect affordance on the profile page.
- **Observability:** `roster_connect_requested` rides the feed funnel — invites the ladder sent this
  run. A `requested` state read off the card (the user invited them by hand) is deliberately NOT
  counted there; it is not a send the run made.

## Why a Connect dialog did not open (`_open_connect_invite_dialog`, issue #1813)

The proactive lane (#398) had never delivered a single invite: `connection_requests` held 59 rows
with `COUNT(*) WHERE status='sent'` at **zero** since it shipped, every Celery run reported SUCCESS,
and every failure wrote the same warning. Three different things wore that one line. Telling them
apart is what this section is about — all three share the rail `invite_to_connect_now` owns, so all
three used to arm the same brake.

- **An account wall LinkedIn NAMES is about US, not the target** (`_invite_restriction_reason`).
  It holds the whole lane for 6 h and the target keeps its turn. Since #1733 moved the Connect
  dialog into an open shadow root, that reader crosses the boundary too: a limit notice mounted in
  the overlay is invisible to `driver.find_elements`, and the reader returns **None on unreadable
  by design**, so a walled account and a dead selector wrote the identical line. Where a claim is
  MOUNTED is not evidence about whether it was made. The None posture itself is unchanged — the
  shadow pass only ADDS text, and a restriction is still a claim that needs evidence.
  **One reader** (`_overlay_notice_text`) is behind both the detector and the miss-evidence line, so
  the words a log prints are the words the detector matched.
- **A follow-only profile is about the TARGET** (`_profile_offers_follow_only` →
  `FOLLOW_ONLY_MESSAGE`). No custom-invite anchor naming them, no Connect button naming them, no
  pending badge, and a `Follow` control on the top card: they are out of network. Failing is
  correct; **retrying is not, and braking the lane over them is worse.** The row goes terminal on
  the FIRST read (`record_connection_request_attempt(..., terminal=True)` — the ceiling exists to
  stop guessing, and this is not a guess), it feeds neither `record_invite_dialog_miss` nor the hold
  it arms, and it skips the custom-invite URL route because there is nothing there to preload. No
  new state: the #979 ladder's `failed` already means terminal-for-sending-but-still-re-read, and
  its follow rung goes on owning these people. The reading is **fail-CLOSED** — an unreadable page,
  an unattributable Follow (the "People also viewed" rail ships one per card) or a missing slug all
  fall back to the ordinary miss, because retiring a row ends someone's chance of an invite.
- **Everything else is the ordinary miss**, and only that counts toward the streak (#1732).

**Observability:** `invite_outcome` fires on EVERY dispatch of `send_connection_request` — sends,
failures and the four defers (`invites_held` / `daily_cap` / `throttled` / `challenge`) alike.
`challenge` is an unsolvable login checkpoint: rate-limit-class, so it defers and charges no attempt
like a 429, but it carries its own word so an account that cannot sign in does not hide behind
`throttled` or fall into the generic `error` bucket. `result` is sent / failed / deferred and
`reason` is a short, stable word mapped from the failure message, so a reworded message cannot
silently empty a tile; `attempts` counts real dispatches that reached LinkedIn, this one included,
and is 0 exactly when nothing was attempted. A series carrying only
sends would reproduce the bug it exists to catch, which is the same reason `track_stale_invite_run`
emits on empty runs. `docs/observability-map.md`.

## A connection request is 'sent' when the invitation EXISTS (issue #1867)

Ten `connection_requests` rows for user 1 were written `sent` on 2026-09-01 between 06:52 and 07:18,
and **none of those invitations reached LinkedIn** — checked by the account owner against the live
"Sent invitations" list. `_submit_connect_invite` returned True the instant `WebElement.click()` did
not raise, and nothing between that and `update_connection_request_status(..., SENT)` re-read the
page. That is the #1013 rule inverted: success is the OUTCOME being present, never a click having
landed.

The dialog says why the click could not have sent. `_overlay_notice_text` on `/in/wfalcon` read
*"Add a note to your invitation? To verify this member knows you, please enter their email to
connect."* — LinkedIn's **email-verification challenge**, which still renders `Send without a note`,
still accepts the click, and sends nothing. The ordinary dialog exposes the identical control. A
click-landed verdict cannot tell them apart, which is the whole defect.

- **Two steps, and only the second may say sent.** `_submit_connect_invite` answers whether a Send
  affordance was CLICKABLE (the #573 error it owns, unchanged). `_confirm_invite_outcome` answers
  whether an invitation now EXISTS, by re-reading the page.
- **A send needs BOTH halves.** The Connect dialog is gone **and** the target's own top card shows
  the invite pending (`Pending` / `Invitation sent` / a withdraw control). Either alone is satisfied
  by a dialog that closed on a refusal.
- **The card must PROVE it is the target's, and it must be the DEEPEST one.** Grounded live on
  `/in/harshal-karanpuriya` (2026-09-01): a profile carries **no `h1` at all** — the name is the
  first `h2` in `main` — and of the 7 sections under `main`, **two** contain the name node. The
  outer wrapper carries **253** controls and spans most of `main`, rail included; the real top card
  carries **15**. So `_target_top_card` takes the *innermost* name-bearing section (sections
  containing one node nest, so document order runs outermost-to-innermost and the last match is the
  card). Scoping to `main` plus a control budget, or to the first match, both put the rail inside
  the read window — and a rail card's bare `Pending`, from an invite we sent somebody else last
  week, is the exact irreversible row this section exists to prevent (#1012, in a read).
- **The reads are shadow-aware and fail closed on a throw.** `find_deep_elements` is the one lookup
  that crosses the shadow boundary — CSS-only, since XPath cannot address a shadow tree — and
  `visible_only` is what discards the sticky-header duplicate the top card renders for every
  control (`0x0`, `offsetParent === null`; "Message" and the Sales-Navigator control each appear
  twice in the measured 15). Every read is guarded: the card is read WHILE it re-renders behind a
  dismissing dialog, the likeliest `StaleElementReferenceException` site in the flow, and an escape
  would skip the retry, the verdict and the one `log_warning` the path owes.
- **The verdict is an `InviteOutcome`, not a sentence.** The enum decides whether an irreversible
  row is written, so a copy-edit to an operator-facing message cannot change behaviour; its value
  IS the `invite_outcome.reason` word, and `_OUTCOME_MESSAGES` is the display lookup. A post-click
  wall gets its own verdict (`invite_limit` / `account_restricted`) and holds the lane, rather than
  paging as `unconfirmed` for a state we understand.
- **Three verdicts, failing CLOSED.** `sent`; `email_challenge` when the overlay asks for the
  member's email; `unconfirmed` when the click landed and nothing could be read. An unreadable page
  is not a send: a false negative costs one retry, a false positive costs a row the account owner
  cannot reconcile against LinkedIn's own list.
- **Bounded cost.** The confirmation reads take their OWN 3 s wait, not the 10 s session one —
  `_connect_dialog_present` blocks on `wait.until`, so worst case is 3 x 3 s + 2 x 1 s = 11 s, and
  only on the unconfirmed path. Every Selenium lane draws from the same fixed pool of Chrome slots.
- **Escalation follows the contract.** `email_challenge` is an expected, named target fact and logs
  at DEBUG — a repeated `log_warning` re-emits at ERROR and files one grouped `$exception`, which
  would page us once per unverifiable person in the queue. `unconfirmed` is the genuine anomaly and
  gets the one `log_warning`.

### The row, the envelope and the return path

Three separate books, and #1867 is what stopped them being one:

- **`email_challenge` is TERMINAL on the first read**, like the out-of-network reading beside it.
  Until #1836 supplies an address the challenge is a permanent property of that TARGET, so a retry
  counter only reaches the same place N Chrome sessions later. The row lands **`failed`** — not
  `approved` — carrying `INVITE_EMAIL_CHALLENGE_MESSAGE`, which is the query #1836 uses to find
  them and re-approve. `failed` is terminal for AUTOMATION, never for the user.
  There is **no attempt cap on `connection_requests` beyond `CONNECTION_REQUEST_MAX_ATTEMPTS`**;
  adding one is separate work, and this non-requeuing status is what bounds the churn meanwhile.
- **`unconfirmed` is NOT terminal** — a read that failed says nothing about the target.
- **The pacing envelope is charged on the DISPATCH, not on the row.** The row is a claim about what
  LinkedIn did and fails CLOSED; the envelope is a claim about how hard we pushed and fails OPEN. A
  Send we clicked but could not read may well have been counted by LinkedIn, and pacing under the
  true figure is the direction that gets an account restricted.
- **`INVITE_ALREADY_PENDING_MESSAGE` closes the loop.** A real send that read `unconfirmed` goes
  back to `approved`; the retry finds no Connect button *because the invitation is pending*. The
  ordinary miss's own text already guessed at that ("invite may already be pending"), and the page
  can now be asked instead: a pending affordance on the ORDINARY miss grades the row `sent` with
  reason `already_pending`, and charges no envelope because nothing was dispatched that visit. An
  account wall or a follow-only reading is never re-read this way.
- **Observability:** `email_challenge`, `unconfirmed` and `already_pending` are `invite_outcome`
  reasons — values on the existing event, never a new capture. A breakdown on `reason` is now also
  the measure of how much of the backlog is waiting on #1836.

### Every rail writes a ledger row, and the scan reports its funnel (issue #2101)

- **A direct send files its own `connection_requests` row.** `send_connection_request` sends a row
  that already exists; the direct rails never had one — `invite_to_connect` (the profile viewer with
  `profile_viewer_dm_auto_send` ON, and the outreach funnel's connect stage) and
  `send_roster_connect_invite`. A confirmed invite on 2026-09-22 was therefore missing from the
  Connections view AND from `get_requested_person_keys`, the dedup that stops the sourcing scan
  re-filing that person. `record_direct_invite` now writes the row at **`sent`**, only when the rail
  returns sent, with `source` = `profile_viewer` / `outreach_funnel` / `roster`. It spends no cap:
  `count_invites_sent_today` counts `logs`, and `sent` is not an OPEN status. A failed insert
  warns and still reports the send; the invitation is out either way.
- **`scan_connection_candidates` logs ONE funnel line per scan at INFO** —
  `Connection candidate funnel: budget= own_post= adjacent= ranked= filed=` — on every exit past
  the mode check. The empty exits stay DEBUG (#985), and DEBUG is not written in production, so
  before this line the log could only say *that* a scan found nothing, never *which* stage emptied
  it. `own_post` is `post_engagers` in the 30-day lookback; `adjacent` is commenters harvested from
  `connection_target_authors`; `ranked` is what survived dedup, first-degree and the ICP floor.
- **The 14-day check failed, and the owner chose adjacent authors (issue #2169).** From 2026-09-25
  to 2026-10-09 the 15 daily scans read `own_post=0 adjacent=0 ranked=0 filed=0` every time, so
  0 of 15 met the "≥ 1 ranked candidate in ≥ 50% of scans" bar. The two sources were empty for
  different reasons. `own_post=0` is an AUDIENCE fact: no third party commented on our own posts in
  the lookback, and reactors are never recorded (#1091). `adjacent=0` was CONFIG:
  `connection_target_authors` was empty, so the harvest skipped without opening Chrome. On
  2026-10-17 the owner picked option A and configured three adjacent authors. No code changed.
  Widening `_CONNECT_ENGAGER_LOOKBACK_DAYS` was rejected because the sweeps show no third-party
  commenters to widen into. Counting reactors would be a new source and needs its own issue. A
  re-check of the funnel line, due 2026-10-31, is #2456.
- **Configured authors still read `adjacent=0`, because the session blocked images (issue #2456).**
  Every scan from 2026-10-17 to 2026-10-22 read `adjacent=0` with no adjacent-author warning. For
  example: `budget=5 own_post=1 adjacent=0 ranked=0 filed=0` on 2026-10-22. The `Connection
  Targeting` session opened with the bandwidth saver on. The harvest reads two kinds of page: an
  author's `/recent-activity/*` page and each post's permalink. Both are fastboot surfaces (#1979,
  #2020), so with images blocked they render nothing. `get_profile_recent_activity` then returned
  `[]`, which is not an exception, so the harvest was empty and nothing warned. The session now
  opens with `needs_images=True`. The harvest also logs one INFO line per author:
  `Adjacent author harvest: <url> activity= posts= commenters=`. A future zero shows where it
  came from: `activity=0` means the page parsed no posts, which points at the legacy activity-page
  selectors. `commenters=0` means the posts had no readable commenters.
- **After the images fix, the adjacent set is still empty, at `activity=0` (issue #2495).** The
  owner grepped `/opt/lem/logs` on 2026-11-12. There were 42 `Connection candidate funnel` scans
  from 2026-10-01 to 2026-11-11, all `user_id=1` with `budget=5`. `own_post` was above zero in 22
  of them. `adjacent`, `ranked` and `filed` were zero in all 42, so 0 of 42 met the "≥ 1 ranked
  candidate in ≥ 50% of scans" bar. The window also covers scans from before the fix deployed,
  but every scan reads zero, so the post-deploy scans fail the bar too. There were 59
  `Adjacent author harvest` lines from 2026-10-27
  on, covering the 3 configured authors, and every line read `activity=0 posts=0 commenters=0`.
  So the set empties at the FIRST stage: `get_profile_recent_activity` parses no posts from a
  `/recent-activity/` page even with images on. The permalink walker, dedup and the ICP floor were
  never reached. The own-post set empties at a different stage: `rank_candidates`. `own_post`
  summed to 22 over the 22 scans where it was above zero, so each of those scans had one
  engager signal, and `rank_candidates` dropped it every time. It drops a person who was already
  requested, has no profile URL, is a 1st-degree connection, or scores below the ICP floor. The
  funnel line does not say which of the four applied. The `connection_requests` count for
  `source='adjacent_post'` was not run; `filed=0` on every scan already shows none was filed. The
  next step is a live `/recent-activity/` probe and new activity-page selectors (#2551).
- **With images on, `activity=0` persisted, so the reader is now a per-card chain (issue #2551).**
  The #2495 re-check read 59 `Adjacent author harvest` lines from 2026-10-27 to 2026-11-11, and
  every one was `activity=0`. The old reader zipped three document-wide queries by position
  (`div[data-urn*=activity]`, `.update-components-text`, an actor sub-description span). None of
  them is an SDUI anchor. `parse_recent_activity` (`utilities/linkedin/scrapper.py`) now reads per
  card. An ordered chain of post-text anchors (`[data-testid='expandable-text-box']`, which the
  roster lane already reads on this page, then the legacy `.update-components-text`) finds each
  text box. From each box the walk climbs to its card and reads that card's URN (its own or an
  ancestor's attribute first, then its `/feed/update/` anchor), its text and its relative caption.
  The climb stops before any ancestor that spans two posts. A card with no readable caption keeps
  its post with `posted=None`; the day-window filter leaves it out. An empty result is graded
  through `grade_zero_walk`: text boxes on the page but no card resolved WARNS as drift, and a page
  with no post text is DEBUG. The chain is grounded by the `--roster-follow <url> --require-debug-node`
  probe's `activity_locators` reading: a match count per candidate locator, the distinct
  activity URNs in element attributes, the deployed chain's own parse, and one bounded card sample
  to cut the unit fixture from. Point it at an adjacent author's profile URL.

## A lane run ends in the Celery state its outcome earned (`app/task_outcome.py`, issue #2097)

The 2026-09 audit counted 0 FAILURE and 0 RETRY across 20,841 task runs. In the same window the
newsletter, the profile-viewer lane and the scheduled DMs delivered nothing. Each task caught its
own failure and returned a string, and a returned string is Celery SUCCESS. So the `celery_task`
failure tile had nothing it could fire on.

- **One vocabulary.** `TaskOutcome` has three values: `landed`, `no_op` and `failed`.
  `lane_result(outcome, message)` returns the message for the first two. For `failed` it raises
  `LaneTaskFailed`. Only a raise makes Celery record FAILURE and emit the `task-failed` event that
  Flower counts.
- **What `failed` means.** A fault stopped the run. Examples: a session that would not open, a
  raise, a crashed tab, a dropped Grid relay, a publish flow that did not complete, a DM that did not
  land, or a YouTube grant Google proved dead.
- **What is not a failure.** A designed stop is `no_op`, or `landed` if anything landed. Designed
  stops are the 429 back-off, a dedup skip, a daily cap, a walk's own time budget, a deploy ending
  the session, and an `unknown` token probe.
- **No second `$exception`.** `on_task_failure` does not file a `LaneTaskFailed`. The lane already
  logged the failure at its own level; a crashed tab, for example, is a warning that escalates on
  repeat (#1746). The FAILURE state is the count, and the log line owns the issue.
- **Where it applies.** It covers the six tasks the audit named: `auto_publish_edition`,
  `engage_with_profile_viewer`, `send_scheduled_dm`, `auto_scrape_post_stats`,
  `auto_comment_in_groups` and `auto_weekly_youtube_token_check`.
- **The ratchet.** `TestSwallowedFailureRatchet` in `test_selenium_lane_event_ratchet.py` extends
  the #1816 ratchet. It scans every `se_*` task for a broad `except` that returns a string. The
  known offenders are listed in `selenium_lane_swallow_baseline.json`. A new offender fails the
  build, and a fixed one must leave the list.
