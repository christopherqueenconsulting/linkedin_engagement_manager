# Documentation index

Every tracked `docs/**/*.md`, one line each. This file exists so that an author — human or
agent — can find the doc that **already owns** a topic instead of appending a new row to
`CLAUDE.md`. An unindexed doc is invisible, and an invisible doc is why the same posture
gets written twice.

**★ marks a doc that `CLAUDE.md` (or a directory-scoped `CLAUDE.md`) points at directly.**
Those are the load-bearing ones: a root table row names the symbol and the invariant's
failure direction, and the ★ doc holds the full posture behind it.

Adding a doc? Add its line here in the same commit. Renaming or deleting one? Fix this
index and the `CLAUDE.md` row that points at it, or the pointer becomes a dead end.

---

## Start here

- ★ [Spec, Verifier, Environment](spec-verifier-environment.md) — grounding an issue before any code is written; the `spec-first` skill's authority
- ★ [Agent Workflow Playbook](AGENT_WORKFLOW_PLAYBOOK.md) — issues, PRs, labels, Decision Comments; the human contract for the pipeline
- [Cross-project context](cross-project-context.md) — the CQC vault as shared memory across projects: this project's vault note, handoff packets, tracker, how decisions reach Christopher
- ★ [Gauntlet Loop](gauntlet-loop.md) — the optional pre-PR quality bar: builder/critic pairs blind-compared against a reference exemplar
- ★ [Docstrings & lint — the house standard](docstring-standard.md) — Google convention, the `.ruff-baseline` ratchet, `agent:docfix`
- [Testing LinkedIn engagement via the API](TESTING_ENGAGEMENT_API.md) — hitting comment / reply / DM by hand
- [Postman collection](postman/README.md) — the LEM engagement request collection and its environments
- [Owner action tracker](OWNER_ACTION_TRACKER.md) — everything waiting on a human, not on code
- [Host crons](host-crons.md) — inventory of every host cron (both users); each runs the DEPLOYED tag via `run_at_deployed_tag.sh`
- [VPS go-live checklist](SETUP_CHECKLIST.md) — the manual actions a fresh box still needs

## Content generation, scheduling & quality

- ★ [Unified content core](content-core.md) — framework / research / alignment shared by posts, comments and newsletters; the similarity + slop gates
- ★ [Content plan cadence & posting days](content-scheduling.md) — `POST_DAY_TYPES`, `posts_per_week`, `posting_days`; the plan is not one post a day
- ★ [Newsletter cover images](newsletter-covers.md) — upload lands `approved`, generated lands `pending_review`; notify-and-publish at the slot
- ★ [The image stack](image-stack.md) — one engine, two modules; staged concept → brief → prompt check → BLIND judge (#2241); `image_brief.py` authors, `image_gen.py` renders, `image_compose.py` typesets headlines, `image_graphics.py` draws verified data graphics, presets not per-type helpers
- [Visual archetypes research](visual-archetypes-research.md) — why covers and post images carry the idea or the evidence, not stock people; the seven archetypes, the selection order and the "piques interest" rubric the engine implements
- [Animated loop posts](animated-posts.md) — opt-in GIF cinemagraph of a text post's gated still via the Images API (`ANIMATED_POST_ENABLED`, OFF); needs a live grounding pass first
- [Motion design](motion-design.md) — the $0 kinetic title card and GIF loop: six rotated styles (counter, chart draw-in, checklist tick, before/after wipe, two kinetic-type), frame 0 = the complete piece (headline + final figure), hold-reset-build-hold, seamless GIFs, only traceable figures move
- [Curated outside sources](curated-sources.md) — reshare / re-chart / link posts that credit someone else's content (`CURATED_SOURCES_ENABLED`, OFF): guardrails, the 1-in-3 ceiling, owner-only approval, and the live reshare test still owed
- [Call ingest — audio](call-ingest-audio.md) — recordings to story-bank facts (`CALL_INGEST_ENABLED`, OFF): Whisper via `lem-transcribe`, own-voice enrollment, UNKNOWN never guessed, audio deleted on every path
- [Curated sources research](curated-sources-research.md) — the 2026-10-07 research behind it: LinkedIn reshare API, fair use and screenshots, licences, 19 source platforms ranked, the phased design
- [Weekly group post](group-posts.md) — statuses, media, and what actually works inside a LinkedIn group
- [Timezone contract](timezone-contract.md) — what is stored in UTC, what is rendered local, and where the boundary is
- [Authenticity rubric](AUTHENTICITY_RUBRIC.md) — the A1 anti-slop gate and the 360Brew defense it is built against
- [Avatar fidelity, preview, guardrails & video language](AVATAR_FIDELITY_AND_VIDEO_LANGUAGE.md) — LoRA likeness, the guardrail resolver, spoken-language rules
- [Format API feasibility](FORMAT_API_FEASIBILITY.md) — why document posts and article/newsletter publishing have no usable API

### Content-quality audits (per surface)

- ★ [Native video posts](content-quality-audits/video.md) — the video surface audit; burned-in captions, C2PA order, avatar sidecar rule
- [Text posts](content-quality-audits/text.md) — the writing surface audit and its banned scaffolds
- [Newsletters](content-quality-audits/newsletter.md) — the newsletter audit; `canned_scaffold` is HARD here, not WARN
- [Carousels](content-quality-audits/carousel.md) — the deck audit and the reference-value gate
- [Generated images](content-quality-audits/image.md) — the render audit: no text, no logos, focal concept
- [Video telemetry dimensions](content-quality-audits/video-telemetry.md) — what `content_quality_scores` stores for a video
- [Deck reference gate — worked example](examples/deck-reference-728/README.md) — before/after slides for the save-worthiness gate

## Engagement automation

- ★ [Engagement automation internals](engagement-automation.md) — the full posture for every lane row in `CLAUDE.md`'s engagement table
- [Session rotation and browser plan](session-rotation-and-browser-plan.md) — the browser-session budget, seeded spacing, warm-up rule and persistent-profile decision, all off by default
- [Automation cooldown & pause](AUTOMATION_COOLDOWN.md) — the 429 circuit breaker's escalation and the operator kill-switch
- [Event-driven reply notifications](REPLY_NOTIFICATIONS.md) — the forwarded-email reply path and its modes
- [LinkedIn re-index playbook](linkedin-reindex-playbook.md) — what to do when LinkedIn stops surfacing the account's posts
- [Engagement growth analysis — July 2026](engagement-growth-analysis-2026-07.md) — the low-engagement audit that produced issues #616-630
- [LEM system audit — 2026-09-10 → 09-24](audits/lem-system-audit-2026-09.md) — full two-week evidence-verified audit, gauntlet-reviewed; produced Milestones 30-31 (#2092-#2117 plus 7 reopened regressions)
- [Settings & configuration — research + IA proposal](SETTINGS_IA_RESEARCH.md) — how the engagement-preferences surface should be organised

## LinkedIn session, anti-bot & Selenium

- ★ [SDUI Selenium gotchas](sdui-selenium-notes.md) — the live-grounded anchor map; `data-testid` / `aria-label` over dead `urn:` selectors
- ★ [SDUI surface inventory + probe coverage](sdui-probe-coverage.md) — which surfaces have a read-only probe and a weekly drift sweep
- ★ [LinkedIn session health](linkedin-session-health.md) — sign-in visibility and OAuth token renewal; `unknown` means nothing recorded
- ★ [Selenium Grid](SELENIUM_GRID.md) — the horizontal browser path and the session-slot capacity invariant
- [Connect LinkedIn by session cookie](LINKEDIN_COOKIE.md) — `li_at` is the default engagement login; the extension and manual paths
- [Email-reply verification PIN](EMAIL_PIN_VERIFICATION.md) — answering LinkedIn's login challenge without a human at the keyboard
- [Demo mode](demo-mode.md) — `DEMO_MODE` refuses every LinkedIn client (HTTP and Selenium) before any connection and shows a croppable "Demo data" badge; a safety control, not a flag
- [Per-user egress proxy](PER_USER_PROXY.md) — REQUIRED, user-supplied static residential proxy: no own proxy, no LinkedIn browser session (fails closed); the forwarder that carries its credentials, and the weekly nudge
- [Egress & LinkedIn access at scale](EGRESS_AT_SCALE.md) — the build-vs-buy decision behind the proxy posture
- [Debugging the live browser](SELENIUM_DEBUGGING.md) — Selenium MCP + lemvnc against a running session
- [Self-healing Selenium Grid](Self%20Healing%20Grid.md) — grid recovery with Celery integration
- [Live validation — document posts & saves/impressions](LIVE_VALIDATION_FORMAT_AND_STATS.md) — what the read-only live probe grades

## Identity, auth & secrets

- ★ [Identity & sessions](identity-and-sessions.md) — `public_uid` as identity, session-token hashing, per-route authorisation, CSRF, session scopes
- [Machine roles](agent-roles.md) — the `observer`, `agent` and `operator` session scopes side by side: who mints, surface, verbs, TTL, what each cannot do
- [End-user MCP server](mcp-server.md) — what is built and how to run it: the gate → SDK → in-process loopback flow, the read tools per scope, third-party text fencing, limits, `mcp_smoke.py`, the kill switch (`mcp:kill` / `MCP_SERVER_KILL`), the verify `curl`, rollback and leaked-token rotation
- [End-user MCP server plan](agent-mcp-plan.md) — epic #2682: stateless `POST /api/mcp` for a user's own agent; the gate order, `mcp` scopes, queue-only writes, kill switch, PR breakdown and the binding owner rulings at the end
- ★ [Strong authentication](strong-authentication.md) — passkeys, TOTP, recovery codes, and the step-up contract
- ★ [Secrets at rest](secrets-at-rest.md) — AES-256-GCM per user+column; the field-name constants are AAD
- [Auth, identity & session-secret protection](AUTH_SECURITY_DESIGN.md) — the research and design doc the above three implement
- [Admin user management](admin-user-management.md) — the admin surfaces for users and feedback triage, their authorisation rules, and why a failed read is 503
- [Email deliverability](EMAIL_DELIVERABILITY.md) — keeping the login PIN email out of spam

## Observability & analytics

- ★ [Observability map](observability-map.md) — the per-surface invariants; the paragraph behind every row in `CLAUDE.md`'s observability table
- ★ [Error tracking](error-tracking.md) — `$exception` → PostHog issues → GitHub issues, and the warning-escalation contract
- ★ [LLM analytics](llm-analytics.md) — `llm_call` vs `$ai_generation`; never summed; the free-trial daily AI cap and the trial-end stop
- ★ [KPI dashboards & alerts](kpi-dashboards.md) — alert tiles must be single-series `TrendsQuery` on string properties
- ★ [Session replay](session-replay.md) — error-triggered plus sampled SPA recording; never set project sampling
- ★ [PostHog advanced surface](posthog-advanced-surface.md) — CDP destinations, Workflows, Logs, Scouts/Inbox
- ★ [Experiments](experiments.md) — unresolvable experiment means control; the registered experiment list
- ★ [Feature flags](feature-flags.md) — fails open to the env var; safety controls are never flags
- ★ [Surveys](surveys.md) — NPS/CSAT as `api`-type PostHog surveys rendered headless
- ★ [Content-quality telemetry](content-quality-telemetry.md) — the nightly trend line; unscored is never zero, and it gates nothing
- ★ [Marketing attribution](marketing-attribution.md) — only owned destinations get UTMs; existing ones are never overwritten
- ★ [Model-tier benchmarks](model-benchmarks/README.md) — the scoring suite, its contract floor, and how to read a scorecard; since #2251 also the `lem-vision`/`lem-image` benchmark (spend-capped), the OpenAI/Perplexity provider scan, and the generated **model registry** (every tier: order, price, last verdict, sunset, newer candidate)
- [Benchmark run — `bm-20260802-20ae40`](model-benchmarks/2026-08-02-bm-20260802-20ae40.md) — archived scorecard
- [Benchmark run — `bm-20260802-5fff18`](model-benchmarks/2026-08-02-bm-20260802-5fff18.md) — archived scorecard
- [Benchmark run — `bm-20260802-b84f19`](model-benchmarks/2026-08-02-bm-20260802-b84f19.md) — archived scorecard
- [Benchmark run — `bm-20260830-3048e1`](model-benchmarks/2026-08-30-bm-20260830-3048e1.md) — archived scorecard
- [Benchmark run — `bm-20260830-1e6b4e`](model-benchmarks/2026-08-30-bm-20260830-1e6b4e.md) — archived scorecard
- [Media benchmark run — `mm-20261007-9d8037`](model-benchmarks/2026-10-07-mm-20261007-9d8037.md) — `lem-vision`/`lem-image` scorecard behind the `gpt-image-2.5-sunburst` fallback
- [Benchmark run — `bm-20261008-d7ad92`](model-benchmarks/2026-10-08-bm-20261008-d7ad92.md) — `lem-simple`/`lem-medium`/`lem-router` scorecard behind the `gpt-5.4-mini` lem-medium promotion
- [Benchmark run — `bm-20261008-6dd2bf`](model-benchmarks/2026-10-08-bm-20261008-6dd2bf.md) — `lem-complex` scorecard behind the `gpt-6.1-sol` promotion
- ★ [Prompt evals](prompt-evals.md) — every LLM call site registered and versioned (`prompts.lock.json`), captured as production renders it; datasets, code + model graders, the change-driven weekly runner
- [Prompt inventory](prompt-evals/inventory.md) — GENERATED: one row per call site with family, status, version and latest verdicts
- [Prompt eval runs](prompt-evals/README.md) — GENERATED: the leaderboard, one row per prompt@version × model per run
- [Prompt eval run — `pe-20261008-0250fe`](prompt-evals/2026-10-08-pe-20261008-0250fe.md) — archived run report
- [Prompt eval run — `pe-20261012-b68015`](prompt-evals/2026-10-12-pe-20261012-b68015.md) — archived run report
- [Prompt eval run — `pe-20261016-eba194`](prompt-evals/2026-10-16-pe-20261016-eba194.md) — archived run report
- [Prompt eval run — `pe-20261016-f9bfc4`](prompt-evals/2026-10-16-pe-20261016-f9bfc4.md) — archived run report
- [Prompt eval run — `pe-20261016-655c78`](prompt-evals/2026-10-16-pe-20261016-655c78.md) — archived run report
- ★ [Stack watchdog & deep health](stack-watchdog.md) — the host watchdog and the `/health/deep` monitor contract
- ★ [Production log files](production-logs.md) — `/opt/lem/logs/`, one dated file per UTC day; INFO not DEBUG; grep beats `docker logs`

## Infrastructure, deploy & scaling

- [Off-host DB backups](offsite-backups.md) — the encrypted off-host copy of the nightly dump: design, one-time install, restore drill, watchdog alert
- ★ [VPS deployment runbook](DEPLOYMENT.md) — compose layering, image refs, the local-hotfix fallback, and the deploy-hold / drift alerts (additive migrations auto-deploy)
- ★ [Zero-downtime deploys & batched releases](zero-downtime-deploys.md) — the blue/green colour flip and the 4×-daily release windows
- ★ [The `release:now` fast lane](release-fast-lane.md) — shipping a PR at merge instead of the next window
- ★ [VPS scaling & concurrency plan](scaling-plan.md) — the browser-slot budget and what scales before it
- [Container resource limits & capacity review](container-resource-limits.md) — every service's memory/CPU ceiling, the 2026-12-22 findings, and the two-minute review runbook
- [VPS maintenance runbook](vps-maintenance.md) — `scripts/ops/vps_maintenance.sh`: ordered, dry-run-by-default package upgrades (low-risk third-party, then Docker, then the reboot decision), rollback per phase; cloud-init stays held; the two-VPS order, the read-only update health check (`scripts/ops/update_health_check.sh`) and its host install step
- ★ [Stale lazy chunks after a deploy](spa-deploy-freshness.md) — asset retention, the loop-guarded reload, `/api/app-info` polling
- ★ [Cost, performance & unit-economics plan](cost-performance-margin-plan.md) — the margin model and the cost-aware down-routing design
- [Selenium hosting — cost & feasibility](scaling-cost-options.md) — hosted/cloud vs self-managed comparison
- [Celery & Flower operations guide](celery-flower-guide.md) — queues, workers, beats, and reading Flower
- [Cost tracking](CostTracking.md) — the running third-party subscription tally

## Agent pipeline & contribution

- ★ [Agent pipeline v2](agent-pipeline-v2.md) — the `lem-agentd` daemon, its state machine, and the full `decide()` table
- [Model router rollout](agent-pipeline-model-router-rollout.md) — `LEM_ROUTER` shadow, reviews, full; the one-flag rollback; the pre-flight smoke and replay
- ★ [Contribution security](contribution-security.md) — a label is not an access control; provenance, not presence
- [Owner review on `main`](codeowners-enforcement-limit.md) — the Self-Modification Gate is the enforced owner review; code-owner review is off; scope = CODEOWNERS
- ★ [Branch cleanup](branch-cleanup.md) — the two layers that keep merged branches from reaccumulating
- [PostHog PR takeover](posthog-pr-takeover.md) — PostHog self-driving PRs become our issue + branch + PR, so `lem-agentd` iterates instead of PostHog's billed agent
- ★ [Git safety & multi-agent concurrency](git-safety-multi-agent.md) — worktree isolation, the stash race, the safe stash form, one-venv-many-worktrees
- [CodeQL PR gate](codeql-pr-gate.md) — how the diff-informed gate calibrates against the base ref
- [The Optional-typing guard](typing-guard.md) — advisory mypy over 13 modules
- [Branch cleanup audit — 2026-07-28](branch-cleanup-audit-2026-07-28.md) — the one-shot sweep that deleted 372 branches

## Marketing, product & business

- ★ [Marketing video tutorials](marketing-video-tutorials.md) — declarative `TutorialFlow` capture, fail-closed and cheapest-first
- [Demo recording seed](demo-recording.md) — `scripts/seed_demo_account.py --scene demo1|demo2|demo3`: one synthetic account on a LOCAL database, idempotent, no LinkedIn call
- ★ [YouTube publishing](youtube-publishing.md) — keeping the OAuth refresh token alive; `unknown` is not `needs_reauth`
- [Impact report](impact-report.md) — private before/after (14 d) report per release: admin route + owner email; GitHub gets one metric-free line
- [Launch & marketing plan](launch-and-marketing-plan.md) — the automated launch sequence
- [Marketing front page — UX target spec](marketing-page-ux-spec.md) — what the public page should be
- [Landing page update](LANDING_PAGE_UPDATE.md) — the landing-page copy revision
- [Landing design plan, 2026-11-24](design/landing-design-plan-2026-11-24.md) — the visual-first refine pass on the public landing page: section plan, tokens, wireframes and what each pass changed
- [Landing design pass review record, 2026-11-24](gauntlet/design-pass-2026-11-24/summary.md) — reviewer verdicts by round for the landing design pass
- [Affiliate / ambassador program](affiliate-program.md) — the referral mechanic and its payout model
- [Stripe billing setup guide](stripe-setup-guide.md) — provisioning products, prices and webhooks

## Architecture graphs

- [Graph directory](graphs/README.md) — what each graph covers and how to read them
- [Content generation](graphs/content-generation.md) — the generation call tree
- [Content scheduling & quality loop](graphs/content-scheduling-quality.md) — plan → schedule → gate → publish
- [Engagement — feed & reply](graphs/engagement-feed-reply.md) — the feed walk and reply sweep call tree
- [Engagement — outreach & DM](graphs/engagement-outreach-dm.md) — the DM and follow-up call tree
- [Deploy / release](graphs/deploy-release.md) — the release train end to end
- [Agent / issue shipping](graphs/agent-issue-shipping.md) — the pipeline's own path from issue to merge

## Historical roadmaps

- [Roadmap v1](RoadMap_v1.md) — superseded; kept for the decisions it records
- [Roadmap v2](RoadMap_v2.md) — superseded; kept for the decisions it records
