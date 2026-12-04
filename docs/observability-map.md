# Observability map — the per-surface invariants

[CLAUDE.md](../CLAUDE.md) § **Observability** is the index: one row per surface, naming the ONE
module and the invariant that bites. This file holds the paragraph behind each row; the doc named in
each heading holds the rationale, contracts, sample code and edge cases.

Track events via `utilities/observability.py` (`track_llm_call` / `track_task` / `track_api_call`).
Plan with the CLAUDE.md table, drill in here, then read the linked doc. Doc paths in the headings
below are repo-root relative (`docs/llm-analytics.md` is this file's sibling).

## The event registry (issue #1218) — `utilities/observability.py`
Every server-side capture goes through ONE `_emit()`; what an event CARRIES is declared in `EVENTS`,
so each `track_*` is a one-liner and its docstring is free to be only about WHY. **Adding an event
means adding an `EventSpec`, never a new `posthog.capture`** — a capture written outside `_emit`
skips the coercions and is invisible to the contract below (`test_observability_events.py` fails the
build on a second call site).

Pick the field constructor deliberately: `count()` is 0 when absent ("none happened"),
`count_or_none()` stays None because the ABSENCE is the reading, `flag()` is a real boolean, and
**`label()` is a string a dashboard tile or ALERT filters on**. That last one is the load-bearing
choice — PostHog matches a property filter against the INGESTED type, so one boolean row makes
`status = "paused"` match nothing and the alert silently never fires. A numeric property an alert
COMPARES (`status_code >= 500`) is the opposite case and stays `prop()`. The pairs a provisioned
alert actually filters on are pinned in `ALERT_FILTERED` in the test, so demoting one fails CI.
A filtered property must also be a DECLARED field: `**extra` is applied after the coercions, so a
value a call site passes that way reaches PostHog untouched and the contract cannot see it. That is
why `track_task` names `state` — the Celery-failure alert's filter — as an argument of its own.

## End-user MCP server (epic #2682) — `docs/mcp-server.md`
The #2927 grade-on-save adds no event: its spend is the daily AI cap plus the `MCP_SPEND_REVIEW` sub-cap.
Two LEM events through `_emit`: `mcp_tool_call` (one per tool call, on `str(user_id)`; `tool`,
`outcome`, `client_name` and `scope` are labels, `latency_ms`, `inner_status` and `inner_calls`
numbers) and `mcp_auth_refused` (one per request the gate turns away, anonymous, `reason` a label).
The OAuth authorization server (#2692) adds `mcp_oauth`: one per protocol step, `step` (register, authorize, consent, token_code, token_refresh, revoke), `outcome` and `client_kind` (chatgpt, claude, unknown, from the redirect host only) all labels, on the user when known. It never carries a token, code, state, handle or URI.
Each tool's inner route calls still emit their own `api_call` under the REAL route, so a tool call
is visible twice, at the MCP level and at the route level, by design.

**The one named exception to the one-`_emit` rule** (owner ruling O8): `capture_mcp_analytics`
hands each tool call to `posthog.mcp.PostHogMCP.capture_tool_call`, which owns PostHog's `$mcp_*`
vocabulary and its MCP dashboards. It is held to a stricter contract than `_emit`: `parameters`,
`response` and `error` are always None (only the tool NAME, duration and outcome code go out),
the SDK's `instrument()` wrapper is not used (it captures both and injects a `context` argument
into every tool schema), `mcp_exception_autocapture` is off (a refused call is a result, never an
`$exception`), and it is off whenever `_emit` is. `tests/unit/api/mcp/test_mcp_analytics.py` puts
canaries in a tool's arguments and result and proves neither reaches any capture.

## LLM analytics (issue #647, traces #746) — `docs/llm-analytics.md`
Two streams, never summed: `llm_call` (app, cost ESTIMATE — every money question reads this) vs
`$ai_generation`/`$ai_embedding` (proxy-native, post-fallback, provider-priced — latency/error/
volume). `utilities/ai/client.py` is the ONE client and both its hooks (`_attach_attribution`,
`_attach_trace`) must stay. **Pipeline traces** group a post/edition/comment's 5–6 calls into ONE
`$ai_trace` with per-step `$ai_span`s: `@llm_pipeline` on the three roots (`create_text_post`,
`generate_newsletter_edition`, `generate_ai_response` — supersedes `attribute_llm_cost`), `@llm_step`
on the SHARED-core step functions, never at a call site. Nested trace = span; span with no trace =
no-op; `LLM_TRACING_ENABLED=false` mints nothing.

## Error tracking (issue #648) — `docs/error-tracking.md`
Logs (`logger.py` → PostHog Logs) carry message+context; `$exception` is the grouped/fingerprinted
ISSUE alerting + the error→GitHub-issue cron — NOT redundant. Use
`observability.capture_exception(...)` for caught-and-not-reraised. Never capture `HTTPException` —
4xx is a response, not an issue.

## Browser-side analytics (issue #646) — `docs/posthog-advanced-surface.md`
ONE SPA surface: `ui/src/utils/analytics.ts` — never call `posthog` directly. `distinct_id =
String(user_id)` matches `observability.py` so browser+Celery+proxy share ONE PostHog person.
Env-gated at BUILD time (`VITE_POSTHOG_KEY`); no key → lazy chunk never fetched → no-op.
`maskProps()` (adds `ph-no-capture` + `data-ph-mask`) goes on every content editor.

## Session replay (issue #649) — `docs/session-replay.md`
Rules live in the SDK: `VITE_POSTHOG_REPLAY_SAMPLE` slice + EVERY `$exception`/feedback session, both
via one `ensureSessionRecorded()`. Local `sampleRate` takes precedence — never set project sampling
(multiplies). Canvas off; inputs masked; network capture timings only.

## KPI funnels, dashboards, alerts + weekly report (issue #650) — `docs/kpi-dashboards.md`
`scripts/posthog_provision.py` owns Health + Growth dashboards, four threshold alerts, the weekly
Growth email. Alert tiles must be native single-series `TrendsQuery` filtering on STRING props
(boolean filters match nothing → silent alerts). Money tiles read `$ai_generation`, never `llm_call`.
`mark_rate_limited()` emits `rate_limit_trip` (a WARNING log never reaches PostHog).

## Experiments (issue #652) — `docs/experiments.md`
`utilities/experiments.py` is the adapter onto PostHog Experiments, NOT a third implementation.
**Unresolvable experiment = CONTROL arm** (no key, `EXPERIMENTS_ENABLED=false`, inconclusive, SDK
raises — no env fallback per experiment). Flags must use rollout-% / distinct-ID only. Three
registered: `cost-routing-arm`, `comment-contract-prompt`, `post-media-variant`.

## Marketing attribution — UTMs (issue #658) — `docs/marketing-attribution.md`
`utilities/marketing/attribution.py` is the ONE place. Two rules: only OWNED destinations tagged
(`is_owned_link`); existing UTMs never overwritten (`build_utm_url` fills missing only,
`mark_placement` replaces `utm_content` only). `signup_completed_web` (browser) ≠ `signup_completed`
(API) — never summed.

## Model-tier evaluation harness (issue #721) — `docs/model-benchmarks/README.md`
`scripts/benchmark_models.py` measures candidates vs each tier's contract suite (NO user data),
beside the current champion. Deterministic checks are source of truth (the in-repo linters, not a
copy); the LLM judge is PostHog Evaluations filtered on `benchmark_run_id` (production never carries
it → the customer is never billed). **The suite scores a FIRST draft, production ships an n-th**
(#910): every check is `contract` (the call site consumes it — the ABSOLUTE floor) or `repairable`
(a regeneration gate retries it — advisory). A run where every case of every model errored is a
harness outage, not a scorecard of zeros, and is REFUSED (#923). Only `recommend` becomes a swap,
and recommendations are RENDERED, never written.

## Content-quality telemetry (issue #630) — `docs/content-quality-telemetry.md`
`auto_nightly_content_quality` is the TREND LINE (other gates are one-time verdicts). Scores
posts/comments/editions into `content_quality_scores`: weighted slop (HARD ×3), self-similarity,
**stored** authenticity (no fresh judge call), hook length, impression-weighted ER. **Unscored is
never zero** — each dimension has its own sample size. Never pauses (safety is #629).
A carousel/document post also produces ONE deck reading on `surface="carousel"` (#1513) — slide
count, per-slide body length, characters the layout DROPPED at render, template, slides with a photo
band — read from the render receipt written next to the slides, because the clip can only be
measured while the render happens. `deck_probe` is `ok`/`missing`/`unreadable`, and an unread deck
carries NULL dimensions. `post_outcome` carries `post_type` as a `label()`, which is what makes
"do carousels out-reach text posts?" answerable next to `saves`.

## Comment gate verdicts — `utilities/ai/ai_helper.py`
One `comment_gate` event per comment that enters the gate (`_gated_comment`, plus the #1833
no-body refusal in `generate_ai_response`). The nightly `content_quality` reading cannot carry
these verdicts: it scores SHIPPED comments only and never sees the target post. All four
filtered properties are `label()`:
- `outcome`: `shipped`, `stripped` (shipped after the #2136 rewrite dropped the invented claim),
  `skipped_gate`, `skipped_no_post_body`, or `no_draft` (the model answered nothing).
- `post_body`: `readable` / `unreadable` on the feed path, `unchecked` on the second wave.
- `grounding`: the #1834 verdict on the LAST graded draft — `grounded`, `ungrounded`, `stripped`,
  or `unchecked` (severity `off`, the second wave, or no draft graded). `ungrounded` on a
  `shipped` row is the WARN-severity case.
`ungrounded_count` is None when unchecked, never 0. `ungrounded_attempts` counts the drafts that
invented a number, including drafts a later retry replaced. `failed_checks` holds check NAMES
only (`contract`, `grounding`, `forbidden_claim`, `similarity`, `slop`). No post or draft text is
sent, so this needs no `LLM_PROMPT_LOGGING_FEATURES` sign-off.

## Image generation telemetry (issue #1291)
Every AI still image carries its surface on the `media_cost` event: `meta.surface` is threaded
from the caller (`post_image` / `carousel` / `newsletter` / `video` / `thumbnail`), so per-surface
spend and volume are queryable in PostHog. The bounded vision gate emits `image_gate_verdict` for
**every** gated render: `verdict` is `accepted` / `rejected` / `unchecked` (the fail-open outage
case, distinguishable from a pass), alongside the surface, issue categories, attempt count, and
whether the gate actually ran (`checked`). This is the trend line for image quality; it does not
change the gate's decision or thresholds.

## Media integrity (issue #1377)
`auto_media_integrity_scan` emits ONE `media_integrity` event a week, account-wide
(`DISTINCT_SYSTEM`), grading `posts.image_url` / `video_url` against the assets volume.
**`dangling` is the only defect counter** — media gone from a post that has NOT published — and it
is never summed with `missing_expected`, which is `purge_post_assets` clearing a published post's
local copy on purpose. `has_dangling` is the `label()` an alert tile filters on; `with_brief` is how
much of the corpus carries a render-brief receipt, i.e. how much of it rubric row R6 can be scored
against at all. `rows` + `truncated` are the COVERAGE half and are not optional reading: the scan is
capped at the newest `MEDIA_INTEGRITY_SCAN_LIMIT` rows, so `dangling = 0` on a `truncated` reading
only ever meant "nothing dangles in the rows it reached". `truncated` is a `label()` for the same
reason `has_dangling` is. The event exists because the image audits have to read a production volume
and production rows to answer any of this — PostHog is the side of that line they can reach.

## SDUI selector evidence (issues #1117, #1270) — `docs/sdui-probe-coverage.md`
`track_selector_evidence` ships ONE bounded DOM sample (`_SELECTOR_EVIDENCE_MAX_CANDIDATES=8`)
whenever a locator chain that would normally warn resolves nothing on a page that DID render — the
feed's Recent-sort control (`surface='feed_sort_control'`) and a comment thread's own sort control
(`surface='comment_sort_control'`) today. It exists because prod runs `LOG_LEVEL=INFO` /
`POSTHOG_LOG_LEVEL=WARNING`, so the DEBUG line that used to carry the DOM shape never left the
worker, and raising it to WARNING would file a grouped `$exception` for a page LEM is only trying to
READ, not one it broke. `surface` is a `label()` so a dashboard tile can filter/breakdown on it; an
EMPTY `candidates` list is still emitted on purpose — a scan that came back blind is itself the
reading, and suppressing it is how a rotted surface looks un-drifted. `docs/kpi-dashboards.md` has
the provisioned Health tile; `docs/sdui-probe-coverage.md` has the (accepted, not-a-bug) overlap this
creates with the weekly drift sweep's own `drift` filing.

## Motion-prompt lint (issue #1277) — `docs/content-core.md`
One `motion_prompt_check` event per graded motion prompt, emitted BEFORE a Runway credit is spent:
`verdict` (`pass` / `warn` / `regenerate` / `hold` / `unchecked`) next to `enforced`, plus the model,
the attempt number, the names of the checks that fired and the banned phrases they matched. While
`video-motion-lint-hold` is off, `enforced=false` with hard findings is the measurement the decision
to promote the lint to a spend gate is made on — how often it WOULD have held a render. The prompt
body is never sent: `evidence` carries only phrases from LEM's own fixed `MOTION_BANNED_*` lists,
which is why the opening check (whose only evidence is prompt text) reports none.

## Slop-lint regeneration (issue #1434, widened #1536) — `docs/content-core.md`
One `slop_retry` event per steered regeneration, from every loop that runs the bounded SLOP retry:
the newsletter, the short-form surfaces (`lint_repaired`: seed comments, replies, DMs, group and
post drafts) and the affiliate promo draft. So `surface` is a real breakdown — it was
newsletter-only between #1434 and #1536, which is worth knowing when reading rows from that window.
**One retry loop is deliberately not here:** the comment quality gate (`ai_helper._gated_comment`,
#617) — the path a top-level FEED comment takes — regenerates on a SHARED budget where a slop
violation sits next to contract and similarity failures, and it SKIPS the post rather than shipping
anything, so there is no kept-vs-discarded draft to grade. Its regenerations are logged (DEBUG, per
attempt), never emitted. Read `surface="comment"` as the `lint_repaired` comment paths (seed
comments, thread replies, reply follow-ups) only — it is not the comment surface's total retry
volume.
`outcome` is the reading: `cleared` (a HARD check was firing and none remains), `traded` (it fixed
what it was steered on and tripped a DIFFERENT check — the failure mode a whole-draft rewrite has
and a targeted edit does not), `worsened`, `persisted`, `lost` (the regeneration returned nothing;
counted, because it still spent a call and dropping it flatters the clear rate), or `unsteered` —
the draft carried NO HARD check going in, so the call was spent on something else and cleared
nothing. That last one is not a curiosity: on the newsletter the structural floor (#1435) shares
this budget, so a slop-clean edition that is too short regenerates with no slop check to fix, and
folding those rows into `cleared` would inflate exactly the clear-rate #1530 has to read here. Grade
the clear-rate over the rows that were steered (`hard_before > 0`, i.e. everything but `unsteered`).
This event exists because the
finished draft is not evidence: it records only what was still firing when the budget ran out, so
`cleared` and `traded` are indistinguishable afterwards — which is why #1434 could not measure the
clear-rate from the 10-edition newsletter corpus. `kept` says whether that regeneration's draft
actually survived (`slop_lint.keep_retry` discards one that came back worse) and is NOT derivable
from `outcome` — a `persisted` row can be either the draft that shipped or one that was thrown
away, and a call that bought nothing is the whole argument about the budget. `attempt` next to
`max_attempts` is what a per-surface budget change (`SLOP_LINT_MAX_ATTEMPTS_<SURFACE>`) should be
decided on. Check NAMES only: a violation's `evidence` is draft text.

## Feature flags (issue #651) — `docs/feature-flags.md`
`utilities/flags.py` is the ONE place; **fail open to env var** (no key, disabled, undefined,
inconclusive, SDK raises → all return the flag's env var). `only_evaluate_locally=True` → ZERO
network per check, flip lands without restart. Read at CALL SITE, never at import. **Safety controls
are NOT flags** (429 breaker, holds, pauses, per-day caps stay in Redis/env). SPA bootstraps from
`GET /api/flags` — not through posthog-js.

## Surveys — NPS/CSAT (issue #653) — `docs/surveys.md`
TWO owners. PostHog Surveys: NPS (30d past ACTIVATION, not signup) + post-quality CSAT (on
`post_approved` once `posts_approved >= 5`). `utilities/surveys.py` keeps the bespoke ones —
trial-T-3d review (#499) + fix CSAT (#502). Type **`api`**, rendered headless in
`PostHogSurveyModal.tsx`. ONE answer = TWO paths (native `$survey_response` + POST
`/api/survey/posthog` → `feedback` row), counted ONCE — `track_survey_response` deliberately NOT
emitted. Detractor (NPS ≤6 / CSAT ≤2) or any free text stays `new`; happy+blank → `resolved`.
`markSurveySeen()` advances the 30d wait — drop it and the throttle stops silently.

## Endpoints panel + release annotations (issue #654) — `docs/kpi-dashboards.md`
**Endpoints** (PostHog beta): HogQL as a versioned cached HTTP route — the Dashboard's "Live stats"
with no MySQL reporting layer. Every query scoped with `distinct_id = {variables.distinct_id}` (ONE
shared project → un-scoped leaks across customers); resolves against ONE `InsightVariable`, and the
endpoint is `blocked_endpoint` until it exists. `GET /user/posthog-stats` is server-side only — the
personal API key never reaches the browser; any failure → `available: false` for that panel.
**Release annotations**: `scripts/posthog_annotate.py` posts `"vX.Y.Z deployed"` per deploy (needs
a GH secret — `POSTHOG_ANNOTATION_API_KEY`, falling back to `POSTHOG_PERSONAL_API_KEY`, #1453);
absent/outage → no-op, never a failed release. Which key each PostHog consumer reads is resolved in
ONE place, `utilities/posthog_keys.py` (`docs/kpi-dashboards.md`).
