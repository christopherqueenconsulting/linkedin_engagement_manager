# Curated outside sources

Phase 1 of #2260. LEM drafts a post that comments on SOMEONE ELSE'S content and credits them: a
LinkedIn post reshared with our commentary, a figure re-charted from a source, or a link to an
article. The research behind every rule here is [curated-sources-research.md](curated-sources-research.md).

**OFF by default** (`CURATED_SOURCES_ENABLED`, PostHog flag `curated-sources-enabled`). With it off
nothing is collected and no slot is ever curated. **Every curated draft is held PENDING for its
owner**, and only an approval a human made can publish it.

| | |
|---|---|
| The ONE place (rules) | `utilities/curated_sources.py` — guardrails, credit, ceiling, little-text escaper, allowlist loader |
| Collectors | `utilities/curated_collectors.py` — LinkedIn hook, RSS, BLS, manual paste |
| Writer | `utilities/ai/curated_commentary.py` — commentary through the content core; re-chart figures |
| Publisher | `utilities/linkedin/reshare.py` — versioned `/rest/posts` helpers beside `poster.py` |
| Orchestration | `app/run_curated_sources.py` — collector beat, slot drafter, publish gate |
| API | `api/routers/curated.py` — `/api/curated/sources`, `/api/curated/source` |
| Storage | `curated_sources` table; `posts.curated_source_id`, `posts.source_treatment` (`V20261007070433`) |
| Allowlist | `src/cqc_lem/resources/curated_feeds.json` (a PROPOSAL), or `CURATED_FEEDS_PATH` |
| Telemetry | `curated_source` event: `stage` (collect/draft/publish), `status`, `platform`, `treatment`, `reason` |

## Owner decisions (2026-10-07)

- **Reshare scope:** anyone relevant — peers, competitors, customers, brands.
- **Ceiling:** at most ONE curated post in any THREE consecutive posts, and only in a `value` or
  `authority` slot of the 70/20/10 mix, never `promo`.
- **Politics is an ABSOLUTE filter**, on every platform, with no approval override: partisan or
  electoral content, named politicians, and regulators' statements. Truth Social, Reddit and Threads
  are excluded outright.
- **Screenshots: never.** There is no screenshot treatment and no code path that captures one.
- **X:** no paid reads. Paste an X (or any) URL with its author and text through `POST
  /api/curated/source`.
- **No heads-up DM** to the original author. **No Gartner/Forrester** content or citations (no client
  access, and their terms forbid quoting).
- **Government-data charts still need approval.** Nothing auto-approves in phase 1.

## Flow

1. **Collect.** The `collect-curated-sources` beat (00:45 UTC, before the 01:30 content run) reads
   each allowlisted feed ONCE and the BLS watchlist, and records candidates for every active user
   with the flag on. The feed and roster lanes record the post they are about to engage
   (`record_linkedin_candidate`, home feed only, never group feeds). Every candidate goes through
   `screen_candidate` and is stored `new` or `blocked` with its reason — a blocked row is kept as
   evidence the filter ran, and the `(user_id, url_hash)` key stops a re-collected URL being offered
   again. Each row records who created it in `created_via` (#2691, `CreatedVia`): `pipeline` for a
   collector, `ui` for a URL pasted in the SPA, `agent` for one an agent/operator seat queued
   (`mcp` if an MCP seat ever reaches the route). NULL is unknown, every row written before the
   column existed; it is never backfilled. `platform` is a different fact: where the content lives.
2. **Draft.** `create_content` asks `curated_content_for_slot` before writing a TEXT post. It claims
   the slot only when the flag is on, the slot is `value`/`authority`, and no curated post sits within
   two posts either side (`get_curated_neighbors` + `ceiling_allows`). It re-runs the block gate,
   requires provenance (URL, a named author or publisher, a snapshot), picks a treatment, writes the
   commentary, and screens our OWN commentary with the political filter too. A slot it does not
   claim gets the ordinary post, unchanged.
3. **Hold.** `_may_auto_approve` returns False for every curated post, so the draft lands PENDING
   whatever `auto_schedule_posts` says. For a flag-on user an unreadable "is this curated?" also
   holds the post (fail closed, costs a click).
4. **Approve.** The owner approves in the Content Studio (the card shows the source, treatment and
   the exact credit line) or with `PUT /api/curated/source {action: "approve"}`. Either records
   `approved_by = 'user:<id>'`.
5. **Publish.** `post_to_linkedin` routes a curated post through `curated_publish_refusal`: an
   approval no human made (`system:*` or none) sends it back to PENDING; a source the guardrails now
   block, or a treatment the source no longer allows, holds it at ERROR. Otherwise
   `publish_curated_post` re-applies the `Source:` line (an owner edit cannot strip the credit) and
   publishes by treatment.

## Treatments

| Treatment | When | Mechanics |
|---|---|---|
| `reshare` | A LinkedIn post whose share/ugcPost URN we hold | `/rest/posts` + `reshareContext.parent`; per LinkedIn's docs it embeds and credits the original (not yet seen live, see Still owed). An `urn:li:activity` is refused before any request (`build_reshare_body`). A 4xx is `ReshareRefused`: the source is blocked, never retried |
| `rechart` | Figures that validate against the SOURCE text, under a licence that permits a derivative (`RECHART_LICENCES`) | `image_graphics` stat_card / highlight_chart. `validate_graphic_facts` keeps only figures that are their sentence's own substring; `render_graphic` re-checks before drawing and refuses (`UngroundedFactError`). The card carries `Source: <publisher>, <title>`; the body carries the credit line |
| `link` | Everything else with a URL (including a LinkedIn post we cannot reshare — `link_only`) | Article card; the thumbnail is the publisher's `og:image`, fetched over https, ≤5 MB, uploaded unmodified. A thumbnail failure costs the image, never the post |

Licences: `public_domain` (BLS/Census), `cc_by`, `cc_by_sa`, `facts_only` and `editorial` may be
re-charted; `cc_by_nd`, `linkedin_native` and `unknown` may not; `cc_nc` is blocked outright.

## Guardrails (`screen_candidate`, collect AND draft AND publish)

In order — the first that fires is the stored `block_reason`:

1. `excluded_platform` — truthsocial.com, reddit.com / redd.it, threads.net / threads.com.
2. `analyst_terms` — gartner.com / forrester.com, or any text citing Gartner or Forrester.
3. `political` — a term list (electoral, partisan, offices, regulators, named politicians,
   culture-war topics) over title, excerpt, author, publisher and URL. Case-sensitive for acronyms
   whose lowercase is an ordinary word (`SEC`, `GOP`). It errs towards blocking; a false positive
   only costs a candidate.
4. `paywall` — the collector's flag, or a paywall marker in the excerpt.
5. `licence_nc` — any NonCommercial licence.

Draft time adds `no_provenance` (no URL, no named author/publisher, or no snapshot) and refuses a
commentary that states a number the source does not, is under 280 characters, left a `[[...]]`
placeholder, or trips the political filter itself.

## The commentary

Written in the author's voice through the shared content core (`voice_reference`,
`alignment_directive` with the slot's mix class, `post_writing_directive`, `style_directive`,
`hashtag_directive`), then the slop lint with its bounded repair (`lint_repaired`), then the facts
rule with the source snapshot as the ONLY anchors (`fact_grounding_report`), one steered retry. It
must name the source in its own words ("X found…"); the `Source: Author, "Title", Publisher.` line
is appended deterministically by `with_credit`. No URL goes in the body — the link card carries it,
and the link-in-first-comment split would otherwise move it.

**The author's voice, never the vendor's (showcase round 4).** curated_1 shipped "OpenAI reports
that Jump Trading is using our models", which reads as if the author worked at OpenAI. The prompt
now tells the writer to refer to the publisher and its products in the third person. The
deterministic check `vendor_voice_hits` covers first-person-plural possessives on a vendor-product
noun ("our models", "our API", "our platform") and "we launched/released/announced". A hit gets ONE
rewrite with the phrases named (`vendor_voice_directive`). Anything that survives is re-pointed at
the publisher by name (`third_person_vendor`). The author's own "our clients", "our team" or "we
built" is never touched.

Every `/rest/posts` commentary on this path is escaped with `escape_little_text` (reserved
`\ | { } @ [ ] ( ) < > # * _ ~`; a `#word` becomes the `{hashtag|\#|word}` template). Since
#2261 the same holds for every OTHER `/rest/posts` body: `poster._create_document_post_versioned`
and `poster._create_image_post_versioned` escape the commentary they are given, so they are the
ONE escaping layer for document and image posts — `share_curated_image_on_linkedin` passes its
commentary through RAW, or it would be escaped twice. The legacy `/ugcPosts` path
(`shareCommentary.text`) is not the little format and is not escaped.

## The pick (showcase round 4)

All four curated posts in the round-4 gauntlet were big-vendor announcements, two of them from
Google, so they read as a news feed rather than a point of view. `curated_content_for_slot` now
reads up to `CANDIDATE_POOL` (20) fresh candidates and orders them with `rank_candidates` before it
tries the first `DRAFT_CANDIDATES` (3):

1. a publisher that none of the last `PUBLISHER_DIVERSITY_WINDOW` (3) drafted curated posts used
   (`get_recent_curated_publishers`);
2. an item that talks to a small-business owner's world (`smb_relevant`: owners, shops, invoices,
   payroll, customers, wages, prices…);
3. the source class (`source_class`): government data (`gov_data` platform or public-domain
   licence), then independent newsletters and blogs (`facts_only`), then anything else, then vendor
   press rooms (`editorial`) last;
4. freshness, which is the collector's order.

An unreadable publisher history only loses the first preference.

**Audience fit (showcase round 6).** curated_1, a teen college-planner announcement, fitted neither
of the author's audiences. Before any commentary is written, each of the first `FIT_CANDIDATES` (6)
ranked items is scored 0-10 for its relevance to the author's readers. The readers are
`audience_brief(prefs)`: the `audience_mix` primary and secondary descriptions plus the focus
topics. `score_audience_fit` makes ONE `lem-simple` call. When it cannot run, the deterministic
`audience_token_fit` is used instead. An item below `CURATED_AUDIENCE_FIT_MIN` (default 5) is
blocked as `audience_fit:<score>`. At most `DRAFT_CANDIDATES` fitting items are drafted. An author
with no described audience is not scored at all.

**A link post needs its preview image.** A link treatment requires the publisher's fetchable
`og:image`, fetched at draft time when the collector had none (`discover_og_image`). Otherwise the
item is blocked as `link_no_preview_image` (`docs/image-stack.md`, showcase round 6).

**Structure, close and faithfulness (showcase round 7).** All four round-7 drafts opened "For a
small-business owner…", ran a 3-step checklist and closed on "Which…?", and three described features
or tests the source never did. The structure now rotates (`CURATED_STRUCTURES`, least recently used
against the author's recent curated posts); the opener and a "Which…?" close are cut in code; a
named product or feature the snapshot does not contain gets one rewrite and then loses its sentence
(`unsourced_names`, the source as the allow-list, like the number gate); and "In practice" / "I
tested it" is re-attributed to the source unless a story-bank fact mentions it. Detail:
`docs/content-core.md`, "Every printed figure has provenance".

The same pool feeds original posts. When every story-bank entry is cooling down (see
`docs/content-core.md`, "Freshness rules"), up to three `new` items ride into the post's prompt as
outside material, credited by name.

## The allowlist

`src/cqc_lem/resources/curated_feeds.json` is a **proposal**: 19 feeds (AI-vendor and SMB-tool
newsrooms, four reputable AI newsletters, BLS and Census release feeds), each answering 200 with an
RSS/Atom body on 2026-10-07, plus two BLS series (average hourly pay, unemployment rate). Edit it,
or point `CURATED_FEEDS_PATH` at an edited copy on the box. A feed that stops answering logs one
WARNING per run; an unreadable file collects nothing and says so.

## Still owed — live verification

**Member-token reshare: accepted for our own post (2026-10-07); someone else's post is still
untested.** LinkedIn's docs show only an organization author for a reshare. On 2026-10-07 a live
test approved by the owner reshared user 1's own post `urn:li:share:7513568851654074370` (published
12:00:10Z that day) through `/rest/posts` with `reshareContext`, using user 1's member token, and
LinkedIn returned `urn:li:share:7513738463985319937`. So a member author can create a reshare.
Not yet shown: a reshare of someone else's public post, and the permalink embedding the original
under the commentary (step 3). The flag stays OFF and phases 2-3 of #2260 stay deferred until the
one-shot test below passes. After deploy, as the owner or the main session:

1. Pick a PUBLIC LinkedIn post by someone else and copy its share or ugcPost URN. On the post, use
   "Copy link to post": the URL often carries `urn:li:share:N` or `urn:li:ugcPost:N`. An
   `urn:li:activity:N` link will NOT work as a parent.
2. Run it as user 1 in a prod-image container (the deployed tag, with the prod `.env`), e.g. `docker exec -it celery_worker python`:

   ```python
   from cqc_lem.utilities.linkedin.reshare import share_reshare_on_linkedin
   urn = share_reshare_on_linkedin(1, "Testing a reshare with commentary from LEM. "
                                      "Source: <author>, LinkedIn.", "urn:li:share:<N>")
   print(urn)
   ```
3. Pass: a `urn:li:share:` / `urn:li:ugcPost:` comes back AND the permalink
   `https://www.linkedin.com/feed/update/<urn>/` shows the original embedded under the commentary.
   Record the URN and the permalink on #2260, then delete the test post from the LinkedIn UI.
4. Fail: `ReshareRefused` (a 4xx). Record the status and response body on #2260; the feature then
   ships reshare-less (re-chart and link only) until resolved.
5. Anything else: do NOT run it again, because a second run can publish a second public reshare.
   - `None` printed: open user 1's recent activity on LinkedIn and check whether the reshare went
     live; delete any duplicate. `None` has three causes in `share_reshare_on_linkedin`:
     - no credentials. This logs only at DEBUG, so nothing reaches `/opt/lem/logs` in prod.
     - a read timeout that may have published. Grep `/opt/lem/logs` for `Reshare timed out`.
     - a 2xx with no id.
   - `requests.exceptions.HTTPError` (a 5xx): record it on #2260 the same way as a refusal.
   - `ValueError`: the parent was an `urn:li:activity:` URN, so nothing was sent. Go back to step 1.

Also unverified live: the link-post article card with an uploaded thumbnail, and whether the feed
container exposes share URNs often enough to make reshares common (most cards expose only the
activity URN, so most LinkedIn candidates will be `link_only`). The `curated_source` event's
`treatment` breakdown will show it.

## Plain text, same budget as a text post (#2241 showcase C)

LinkedIn renders no markdown, and `escape_little_text` would print `**bold**` as literal asterisks.
Every commentary draft goes through `curated_commentary.finish_post_text` (`sanitize_for_linkedin`
then `shape_for_dwell`, the text post's own finish), and `escape_little_text` sanitizes again before
escaping. Length follows the shared `post_writing_directive` budget (1300-2000 characters).
