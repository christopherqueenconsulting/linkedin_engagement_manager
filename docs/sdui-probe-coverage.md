# SDUI surface inventory + probe coverage matrix

Issue #1013. Every Selenium touchpoint in `app/engagement/*` (the feed, group and roster walks, the
newsletter rail, the connect rail, the publish/sweep lane and the DM/outreach lane all moved there
in #1154, and `app/run_automation.py` was deleted in #1206) and `utilities/linkedin/*`, the
read-only probe flag that grounds it, and the production-path tripwire that stops a zero result
from reading as "nothing to do".

Read this with `docs/sdui-selenium-notes.md` (what the live DOM actually looks like) and the
**linkedin-live-validation** skill (who may run a probe, and how).

## Why this exists

Three surfaces were found dead-or-dangerous within days in August 2026, each silently:

| | What broke | How long it was invisible |
|---|---|---|
| #964 | Catch-up card locators never matched the SDUI DOM | `no_moments` daily while the feed showed ten |
| #1009 | `//ul[@aria-label="List of Entities"]` gone | every run engaged 0 viewers, for weeks |
| #1012 | Unscoped `Invite ` locator matched the suggestion rail | ~20 invites sent to **random people** |

One failure shape: pre-SDUI anchors (`<ul>`/`<li>`, `artdeco-*`, rotated aria-labels), unscoped
matches, and success measured as "a click landed" instead of "the outcome is provably present".

## The matrix

`scripts/linkedin_live_validation.py --surfaces` prints this as JSON — that is the source of truth
(`SURFACES`), and unit tests fail the build if a row here has no CLI flag, or if a surface in the
code is missing from this table.

| Surface | Code | Probe flag | In the weekly sweep | Production tripwire |
|---|---|---|---|---|
| Home feed "Sort by → Recent" | `_switch_feed_to_recent` | `--feed-sort` | yes | `feed_sort` on the funnel + `feed_scan` (#817). A home feed that rendered cards and still resolved no sort control also ships a bounded DOM sample as `sdui_selector_evidence` (`surface='feed_sort_control'`) — the same two-pass scan the comment sweep uses (`utilities/linkedin/sort_evidence.py`), shipped as an EVENT so prod's log filters cannot drop it (#1270). Nothing is emitted off the home feed or on a feed the zero-walk cross-check says rendered nothing |
| Feed card walk + reactions | `_card_for_textbox` / `react_to_post_inline` | `--reaction-probe` | yes | `feed_walk` / `cards_seen` (and `textboxes_seen`) on the funnel — zero markers is cross-checked against the REACTION control (`_FEED_WALK_CROSSCHECK_SEL`), never against a marker the walk already counts; `no_text` (image/video-only cards) and `not_walked` (budget spent / deadline passed) are DEBUG, only `drift` warns (#1013/#1081) |
| Feed share-box composer | `_post_composer_for_card` | `--probe-composer` | yes | per-card miss is a DEBUG no-op by design (#876). The probe reports the COMPOSER's own controls and nothing else: it used to fall back to a page-wide `<button>` scan whenever its container lookup missed, so a composer that never opened graded `ok` on the feed's 84 controls behind it — a closed composer is `drift` now (#1621). The drift evidence is read BEFORE the Escape and names which of three fixes it needs — full-page route, shadow/iframe mount, or the press itself (#2066) |
| Profile-views viewer list | `_PROFILE_VIEWER_ROWS_JS` | `--profile-views` | yes | zero rows vs the page's headline stat (#1009) |
| Profile header scrape + degree badge | `parse_profile_header` / `_profile_is_first_degree` | `--profile-scrape` | yes | no name vs the page's `/in/` links; no badge vs the page's own degree LINE (#1021) |
| Profile experience rows (`/details/experience/`) | `parse_profile_experiences` | `--profile-experiences` | yes | dated rows the parser cannot read is drift; an entity with no date range yields nothing rather than a guessed company (#970); every role parsed and NONE attributed is drift too, some blank is not (`experiences_without_company`, #1096); `dated_line_containers` names the ancestor chain each dated line actually sits in, so a render with no markup vocabulary is readable from the first report (#1465) |
| Own-profile audit fields (headline / About / Featured / banner / custom URL) | `parse_profile_header(is_main_user=True)` | `--profile-audit-fields` | yes — `_sweep_own_profile` (the account's own profile ONLY; any other URL is refused before navigation, #2755) | all five resolve is `ok`; the page renders a field's section (About / Featured heading line, a cover/background element) but the parser read `unknown` is drift; a page that did not render, or a miss with no section on the page, is `unknown`. Every unknown field carries `dom_readings` (nearest section, heading text, sanitised HTML snippet) so the locator chain can be written from the first report. Read-only. Grounds the #2745 selectors; `PROFILE_AUDIT_ENABLED` stays off until it passes |
| Connect invite entry points (top-card Connect / More menu / custom-invite anchor) | `_open_connect_invite_dialog` | `--connect-dialog` | yes — `_resolve_connect_dialog_target` (`engagement_targets`: connected/pending first, then any active roster target — safe because `install_read_only_guard` refuses every Connect/Invite/Send click, #1770/#2224) | dialog controls must be present before Send (#1012); a missing note affordance is graded against the bare-send control, never warned (#1039). The sweep grades the entry points production CLICKS, resolved never clicked: `ok` when the direct Connect control, the More menu or a `custom-invite` anchor resolves; `drift` only when the profile rendered its owner, none resolved, and it is not 1st-degree, pending or walled. The custom-invite URL render is evidence only — it is the dead route 4 and graded `unknown` every week (#2224)<br>**Send fallbacks (2026-12-28):** `_submit_connect_invite` and the DM composer (`outreach._find_dm_composer`) carry role/label rungs AFTER their original locators: whole-text `Send` / `Send now` / `Send invitation` / `Send without a note` inside the INVITE dialog only, and a visible editor labelled `message` (never a search box; two matches means no guess). Both were added blind — the `li_at` was rejected, so they are **unverified against the live DOM**. To tell which rung answered, grep `/opt/lem/logs/cqc_lem_YYYY_MM_DD.log` for `Found Send Connection Button by role/text fallback` / `by exact label in the dialog's shadow root` (invites) and `Message composer found by role/label fallback` (DMs, INFO). Only the invite miss warning (`Failed to send the connection request (no Send button on the open Connect dialog)`) carries `dialog_controls`, the dialog's own control labels with any member name cut, as grounding evidence; the DM miss is still the original `DM send skipped — Send button not found`. The probe stays read-only and does not click Send |
| Catch-up moment cards | `_CATCHUP_CARD_LOCATORS` | `--catchup-cards` | yes | zero cards vs `main div[role='listitem']` (#1013). The reading also carries `default_response` — per classified card, whether the OLD chip/trigger locators (`_CATCHUP_SUGGESTED_TEXT_LOCATORS`/`_CATCHUP_MESSAGE_TRIGGER_LOCATORS`) still resolve, plus the `body` param harvested off every card's own "Message" anchor. Live 2026-08-31 found 0/10 on the old locators and 10/10 on the anchor — LinkedIn's default response had moved and every touch was silently sending the generic fallback (#1774) |
| Group share box / editor | `auto_post_to_group` | `--group-composer` | yes — `_resolve_group_target` (`user_groups`, enabled, #1770) | `_unpostable` rotates past the group (#858). The editor and Post button are resolved inside the container `share_composer.find_composer_container` returns, which walks shadow roots — on `/feed/` the same modal mounts inside `div#interop-outlet`'s shadow root, where no light-DOM lookup and no XPath can reach it (#1621) |
| Share box → More → Celebrate an occasion → occasion type | `share_composer.publish_occasion_natively` / `auto_publish_occasion_post` | `--occasion-composer` | yes | every step grades its own zero-walk (`zero_walk` on the blocked warning), and a blocked run puts the draft back on the queue rather than skipping it (#1088). Unlike the group composer, a missing affordance here is never legitimate — every member's composer carries the occasion route — so a rendered feed makes any later miss `drift`. `type_hits` is a hit PER archetype, asked exactly the way the walk picks (exact label, then the word-bounded fallback), because `OCCASION_TYPE_LABELS` must never be widened to a neighbouring occasion (#1012) — a count that cannot resolve what the same run clicks re-grounds the map from nothing (#1621): "Certification" sits next to "Educational milestone" and clicking it publishes a claim nobody made. **Grounding this probe was the precondition for flipping `OCCASION_NATIVE_PUBLISH_ENABLED` on** — the flag now defaults ON (#1088) since #1621/#1693 grounded the route; re-run this probe whenever the page moves. Since #1621 the reading also carries `share_box_dom` (the trigger's own DOM nest, read BEFORE the click), `deep_overlay` (dialogs/editors/modals anywhere, shadow roots and iframes included) and `share_box_activation` (which press opens the composer, asked only when the shipped one did not) — the three readings that separate a rotated trigger from a composer mounted where the lookup cannot see it. #2067 adds the four that say WHERE, once those say something opened: `composer_host` (the editor's own ancestors, shadow hosts crossed), `overflow_controls` (what the composer's overflow actually expands to), `occasion_word_scan` (anything on the page whose label says "celebrate" or "occasion" — a renamed affordance still says one, a withdrawn route says neither) and, after the entry click, `url_after_entry` + `occasion_screen` (the `Select occasion` panel and every ancestor's option labels), because the entry is an `<a href>` that NAVIGATES and leaves the pre-click container stale. `chain_source` reads `image+script` when this copy of the script carries a label the deployed image does not — a pre-merge grounding pass, never a deployed one |
| Groups directory + a group's membership controls | `_enumerate_joined_groups` / `auto_comment_in_groups` | `--group-membership` | yes | directory anchors the sync matched none of, or that no section heading could be attributed to (the reading that says whether the sync counts recommendation cards as joins — unanswered is drift, never `ok`); an enumerated id sitting under a recommendation heading (#1316); a blind zero-walk tripwire — `_GROUPS_DIRECTORY_CROSSCHECK_SEL` matching nothing on a directory that rendered group anchors, which would make an empty sync grade as a quiet day; a group header carrying no join/leave control (#1052) |
| Group feed post card → Comment → inline composer | `_post_composer_for_card` / `_single_post_scope` | `--group-feed-composer` | yes | per-card miss is a DEBUG no-op by design, so the walk itself is the tripwire: posts the page renders that the card walk reached none of, or a composer mounted on the page that the card-scoped resolver claimed for no card, is drift; the home feed is the control (#916/#928). The control explains a group drift and never grades the surface: it was worst-wins, so a home feed with no composer filed a resolved group feed as drift (#2462) |
| Home feed post card → Comment → inline composer | `_post_composer_for_card` / `_single_post_scope` | `--home-feed-composer` | yes | grades home-feed drift independently so it files against its own sweep key (`sdui-drift-home_feed_composer`, #2467). Graded `ok` by the 2026-11-23 sweep, but marginal (1 of 3 cards resolved; a card whose composer mounted but no box was card-owned is the open shape, #2593). Readings: `docs/sdui-selenium-notes.md` (#2576) |
| Company-page invite modal | `automate_invitations` | `--company-invite` | yes | zero ticked boxes vs the picker's own rows → `drift` ≠ `no_candidates` (#1021). The credit cross-check is a CHAIN (#2068): the modal mounts OUTSIDE `<main>`, which is what `page_text` reads, so a single `credits available` regex over the page sample graded this surface `unknown` for three sweeps while the readers under it resolved 50/50 credits and 20 rows — `panel_text` (the modal's own text) and the panel's own controls (`Learn more about credits` / `Unselect all`) are the later rungs, and `credits_copy_source` names which one answered — a dialog only counts as the panel when it says something about invites, since an unrelated overlay reads as "the panel opened" and suppresses the re-navigation below. The chain stays independent of `get_available_credits`, or every drift (copy present, counter unread) would read `unknown`. The vanity company URL also redirects to the numeric `/admin/dashboard/` one and DROPS the `?invite=true` that opens the panel, so the probe re-issues that navigation ONCE against where it landed — still read-only, the panel opens from the URL and no control is clicked. The standalone flag requests `needs_images` like the group/roster surfaces do: without images the dashboard never renders and the run grades `unknown` before reaching the panel (live 2026-09-14) |
| Invitation manager → Sent | `read_pending_invites` | `--sent-invites` | yes | zero rows vs the page's own empty-state copy (#969) |
| Roster activity Follow control | `_resolve_follow_control` | `--roster-follow` | yes — `_resolve_roster_target` (`engagement_targets`, active, #1770) | `unknown` clicks nothing; blocked visits recorded (#962). The page is fastboot like `/messaging/*`/`/groups/*` — `--roster-follow`/`--roster-connect` request `needs_images=True` or the read reproduces an empty-`<main>` misread instead of grounding the surface (#1979). A 1st-degree connection renders no toggle at all, so a miss on the owner-named control falls back to the page-native connected signal (`following`, no click, #1979); a genuine three-route miss is cross-checked against the page's own post cards |
| Roster activity connection state | `_resolve_connect_state` | `--roster-connect` | yes — `_resolve_roster_target` (`engagement_targets`, active, #1770) | `unknown` never escalates; read-only advancement only moves forward (#979). The resolver's reading rides as `connect_state`, never `state` — until #2464 it WAS `state`, so the sweep graded this surface neither `ok` nor `drift` for weeks. Graded against the owner-named controls: `ok` on a resolved Pending/connected, or on the owner's card rendering with nothing to contradict `unknown`; `drift` when an owner-named Pending (or Message with no Connect) control is on the page and the resolver missed it. The cross-check scans the resolver's OWN selector (`button, [role='button'], a[role='link']`), and a bare nameless `Connect` anywhere counts as Connect offered — the resolver reads one inside the owner's card, so a `<button>`-only scan would grade a correct `unknown` as drift |
| Recommendations + mentions | `_recommendation_reading` / `_mention_cards` (`_MENTION_CARD_LOCATORS` + the #2065 climb) | `--appreciation-sources` | yes | undated card is SKIPPED, never thanked (#968); zero recommendation cards vs the page's own "Month D, YYYY" (`page_dated`, #1007) and zero mention cards vs the page's own "mentioned/tagged you" lines (`page_mentions`, #1374) — either way a zero the page contradicts is `drift`, not `unknown` |
| Newsletter/article editor | `find_article_editor_elements` | `--article-editor-url` | yes | `editor_ready` gates the publish walk (#771/#804). `/article/new/` is fastboot like `/messaging/*`/`/groups/*`: both publish sessions and `--article-editor-url` request `needs_images=True` (#2094). Live 2026-09-25, same account: images-blocked rendered zero buttons and graded every route MISSING (editions 11 and 13 failed at `article_title` that way); images-on resolved title/body/Next on their FIRST route (`title_placeholder`, `body_aria`, `next_text`). A miss there is `NewsletterPublishIncomplete` — logged with `exc=` and chained to the task's FAILURE |
| Newsletter page (subscriber label + edition list) | `_read_newsletter_subscriber_count` | `--newsletter-url` | yes — `_resolve_newsletter_page_target` (`newsletter_settings.newsletter_url`, #1770; falls back to the freshest published edition, whose page carries the same header — the scheduled publish path left the URL blank until #2228) | the page's own "N subscribers" text vs a `None` from the reader → every `track_newsletter_subscribers` snapshot writes NULL and the growth series flatlines (#1284). Repeatable: it also reads a THIRD-PARTY newsletter, which is how an editorial audit names a real exemplar |
| Published newsletter edition (article body) | n/a — editorial evidence only | `--newsletter-edition` | yes — `_resolve_newsletter_edition_target` (`newsletter_editions`, freshest published, #1770) | never `drift`: it grounds no production chain, it samples a real exemplar's hook/structure/CTA for `docs/content-quality-audits/newsletter.md` (#1284) |
| Own post detail + analytics counts | `_post_social_counts` | `--post-url` | yes — `_resolve_own_post_target` (`posts`, freshest published, #1770) | all-zero vs a non-zero count beside the page's own label; drift leaves the post uncaptured (#1021) |
| Post media render (document vs image) | media anchors | `--post-url` | yes — `_resolve_own_post_target` (`posts`, freshest published, #1770) | n/a — a diagnostic, not a lane |
| Comment thread + sort | `_comment_items` / `_switch_comment_sort` | `--comment-outcome-url` | yes — `_resolve_own_post_target` (`posts`, freshest published, #1770) | `visible_most_relevant` is three-valued; NULL excluded (#628). A thread that rendered but yielded no sort control also ships a bounded DOM sample as `sdui_selector_evidence` (`surface='comment_sort_control'`, with the `post_url` to re-run the probe against) — an EVENT, because prod's `LOG_LEVEL=INFO` / `POSTHOG_LOG_LEVEL=WARNING` drops the DEBUG line that carried it before (#1117). That scan is ALSO the level gate AND the visibility gate: grounded 2026-08-14, a short thread has no sort control at all, so only a scan row that still NAMES a sort (`reason='keyword'`) warns and only such a row keeps the reading NULL — everything else is DEBUG, and a comment found there records `visible_most_relevant=1` unless the scan came back BLIND (`[]` is equally a failed read, so it stays NULL) (`docs/sdui-selenium-notes.md`). The probe reads the label silently for the same reason |
| Comment card author identity | `comment_author_identity` | `--commenter-read` | yes (own freshest post; a URL is optional) | it reads each card BOTH ways — the naive first `a[href*='/in/']` and the header anchor — and grades the SHIPPED read: `drift` when the header read names nobody, and the gap against the naive read is drift only on an image that still ships it (`reader_source='script'`), because after #1091 that gap is the fix working and would otherwise file weekly. That gap is #1091: the avatar anchor (no text) and an @mention in the body are both `/in/` links, so the naive read named nobody, `upsert_engager` was skipped in silence and `post_engagers` recorded nothing for a month while replies on the same cards kept landing |
| Message-thread ladder | `open_message_thread` | `--dm-thread-url` | yes — `_resolve_message_thread_target` (`dm_followups`, most recent, #1770) | `ThreadState.UNKNOWN` skips (#731) |
| Post permalink card → Comment → composer | `_permalink_post_card` / `_post_composer_for_card` | `--permalink-comment` | yes — `_resolve_own_post_target` (`posts`, freshest published, #1770) | a comment that does not land is a FAILURE row, never SUCCESS (#966). Graded by `permalink_comment_state`: `ok` when the card production would pick (URN match, or the top-card fallback) yields a Comment action AND a mounted composer; `drift` when either is missing, when no card resolved though the page shows its own `Comment` control, or when the top card is another post on the permalink itself. The probe shipped with no `state` at all, so three sweeps summarised a resolved composer as `unknown` (#2400) |
| Stored cookie jar vs Selenium client (does the feed 429 follow the jar or the client?) | `login_to_linkedin` stored-cookie load + `_text_is_rate_limited` / `_text_is_redirect_loop` / `_text_is_transport_error` | `--clean-jar` | no — runs alone, never with another probe | an attribution run, not a locator chain, so it grades by comparison and never files an issue: STEP 1 (control) opens the public login page with no cookies and counts it as the login form when the credential-form locators (polled a few seconds, the fields mount after load) match a displayed element (`login_form_signal` `locator`) or, failing that, the page text carries the sign-in wording plus "email or phone" plus "password" (`body_text`; `login_form_found` stays the locator result only); STEP 2 (clean jar) installs ONLY the stored `li_at` + `JSESSIONID` in a fresh browser and opens `/feed/`. With the control rendered by either signal a conclusive read is never `unknown`: `ok` = the clean jar signed in, so the OTHER stored cookies (`bcookie` / `bscookie` / `lidc` / `li_rm` / `liap`) draw the 429; `drift` = the clean jar got a 429, a redirect loop, a challenge or a bounce to login (`signed_out`: `li_at` stale or rejected), attribution `li_at_or_client`; `unknown` = either the control was a 429, a loop or a transport error (the block needs no cookie, so it follows the client or its egress, attribution `client_or_egress`, and step 2 is skipped on a 429 or a loop so a throttled client is not asked again), or attribution `undetermined`: the control matched neither signal (check the page first), no `li_at` was stored or readable, `li_at` was not in the browser after install (`cookie_install_failed`, step 2 not run), or the clean-jar read was a transport error or unrecognised. It opens a bare browser: no password sign-in, no cookie persisted, no breaker write, cookie NAMES only in the report, and the only fields that can carry page text are `final_path` (two segments at most, long ids and tokens masked, nothing after `/in/`) and `body_sample` (masked; the cookie-less control page is always sampled, the clean-jar page only when it is a short error page of at most 600 characters, and it is withheld for a signed-in, challenge, signed-out or unrecognised page); re-read the JSON before pasting it into a public issue. The 429 breaker is read first and fails closed, as for every probe. Deliberately not a `SURFACES` row: it grounds no production locator, and a row would list it as skipped in every weekly sweep |

**Not a Selenium surface**, so deliberately not in the matrix: post publishing and document upload
(`/rest/posts`, `/rest/documents` — grounded by `scripts/linkedin_version_check.py`), token refresh,
and email-PIN verification.

## The three-state verdict

Every probe grades itself into exactly one of three states, next to its prose `verdict`. Only
`drift` becomes an issue, and it is only ever claimed against a **page-native cross-check** — a
headline count, the page's own empty-state copy, or an anchor the chain should have matched.

| State | Means | What happens |
|---|---|---|
| `ok` | The chain resolved what production needs | nothing |
| `drift` | The PAGE shows content the locator cannot see | ONE deduped `agent:ready` issue |
| `unknown` | The page did not render, or the surface is legitimately absent | reported, **never filed** |

`unknown` is not a soft `drift`. A page that did not render grounds nothing, and filing it would
put the same non-finding in the backlog every Monday until it buried the real drift underneath —
which is the same mistake as reading "nothing found" as "nothing there", pointed the other way.

Where a run cannot grade a half of its surface it says so rather than passing: `--profile-scrape`
against your OWN profile reports `degree_grounded: false`, because your own profile carries no
degree badge and a green verdict there would claim coverage the run does not have.

## The weekly drift cron

`scripts/weekly_sdui_drift_check.sh` (host cron, as `lem`, Mondays 16:00 UTC):

```cron
40 6 * * 1 /home/lem/<repo-clone>/scripts/weekly_sdui_drift_check.sh
```

0. **The probe and the filer are read from `$PROBE_REF` (`origin/main` by default), not from the
   checkout's working files** (issue #2085). `scripts/` is not in the image, so both are piped in
   off disk from `$REPO` — and `$REPO` is an ordinary git checkout nobody pulls. On 2026-09-21 it
   sat one commit behind, re-ran the pre-#2069 company-invite probe, graded `company_invite`
   `unknown` for a fourth week and re-filed the blind-spot issue that fix had already closed. The
   sweep now `git fetch`es, resolves each script with `git show` into a temp dir (`pin_script`),
   and logs the revision that measured the week. It is read-only on the checkout — nothing is
   reset, pulled into a branch or checked out — and it fails OPEN to the working copy, because a
   sweep on a stale probe still measures more than no sweep at all. A fail-open pin **ALERTs**,
   though: it is this same defect in miniature, and a `WARNING` in a log nobody greps is how four
   sweeps went unnoticed. The one
   file this cannot cover is the cron entry's own `weekly_sdui_drift_check.sh`; a checkout that
   differs from the ref there is ALERTed, not tolerated silently.
1. Runs `linkedin_live_validation.py --sweep` inside `celery_worker_selenium` — every surface in the
   matrix, ONE Chrome session, off-peak. Since #1770 the 11 surfaces that used to need a
   caller-supplied target resolve one from the account's own data first
   (`resolve_sweep_targets` — the freshest post, the newsletter, an enabled group, an active roster
   member, a DM thread); a resolver that finds nothing grades that surface `unknown`, same as a page
   that never rendered. A probe that raises is recorded `unknown` and the sweep
   continues; one rotated surface must not cost the reading of the others that did not rotate.
   The sweep checks the session FIRST (`sweep_session_state`): a signed-out one renders an auth wall
   at every surface, which reads as `drift` on nearly all of them at once, so it grades every probe
   `unknown` and probes nothing. That check fails OPEN — only LinkedIn's own challenge URL or guest
   copy stands the sweep down, never an unreadable page.
2. `scripts/sdui_drift_issues.py --apply` files ONE `agent:ready` issue per `drift`, with the probe
   JSON, the reproduce command and real acceptance criteria. Labels: `agent:ready`, `bug`,
   `priority:high`, `risk:live-linkedin` (re-grounding cannot be verified without a live run, so the
   merge belongs to the owner).
3. Dedup is the probe key (`sdui-drift-<key>` in the body) against **OPEN** issues only. Unlike the
   PostHog error filer, a CLOSED issue does not suppress a re-file: a surface that rotted, got
   re-grounded, and rotted again six months later is a new defect.
4. **Phase 2 (issue #1770): silence must not read as green.** The filer also reads the season of
   sweeps kept in `$SDUI_DRIFT_DIR` (`--history-dir`, up to 90 days) and grades each surface's
   trailing 3-sweep window: one that graded neither `ok` nor `drift` anywhere in that window —
   never rendered, never resolved a target, or the probe itself kept raising — is a coverage BLIND
   SPOT, a different defect from a rotted locator, so it files with its own dedup marker
   (`sdui-stale-<key>`, `scripts/sdui_drift_issues.py:stale_marker`) and no `risk:live-linkedin`
   label (there is no locator to re-ground, only a coverage gap to close). A surface graded `ok` or
   `drift` even once in the window is measured and never gets one.

5. **A wide LinkedIn-side redesign can exceed `--max-new` in one run.** The default cap is 5 new
   issues per run (`DEFAULT_MAX_NEW` in `sdui_drift_issues.py`) — a `drift` surface past the cap is
   `skip`ped, not lost: no `sdui-drift-<key>` marker was ever written for it, so it has nothing to
   dedup against and simply re-grades `drift` on next Monday's run, when it competes for that run's 5
   slots. Today's answer to "many surfaces rotated at once" is genuinely **wait for next week's
   run(s)** — acceptable at weekly cadence, and not something to fix by raising the cap or filing
   retroactively for a run that already capped out.

Env overrides: `SDUI_PROBE_REF` (the ref the probe and filer are pinned to, default
`origin/main`), `SDUI_PROBE_CONTAINER`, `SDUI_PROBE_USER_ID`, `SDUI_PROBE_PROFILE_URL` (a
2nd/3rd-degree profile, so the degree badge is actually grounded), `SDUI_DRIFT_DIR`,
`SDUI_DRIFT_REPO`, `DRY_RUN=1`.

The report is printed between `===LEM-PROBE-JSON-BEGIN===` / `===LEM-PROBE-JSON-END===` fences,
because the probe does NOT own its stdout: it runs inside the worker, where
`cqc_lem.utilities.logger` writes there too (`get_current_profile` logs before the first probe).
`sdui_drift_issues.fenced_report` is the ONE place that capture is cut back down to the report —
an ad-hoc second parse would fail on the first log line and read as "no drift".

The sweep is read-only in the way that matters: it sends no invite, posts nothing, comments on
nothing, ticks no checkbox, and clicks no Send / Post / Invite control. The composer probes open a
composer and close it with Escape without typing.

Since #1301 that is **enforced, not intended**: `install_read_only_guard()` patches Selenium once
the session is up, so no probe can type a printable character (every LinkedIn write starts there)
or press a control whose label commits something — via `WebElement.click`, `ActionChains` or
`arguments[0].click()` alike. Two gates run before the browser opens: the 429 breaker / automation
pause, read **fail-CLOSED** (unreadable refuses), and the Grid debug-node pin, so a probe never
takes one of the eight Chrome slots the lanes are sized for. A refusal exits **75** — a WAIT, which
the weekly cron logs and does not alert on. That is what lets a pipeline agent run the probe
itself; the conditions are in the **linkedin-live-validation** skill. One route is deliberately
un-probeable as a result: the message-thread ladder's messaging-SEARCH fallback types a name and
presses Enter, so it grades `unknown` naming the guard.

## Gaps (tracked, not silent)

Every walk in the matrix now carries a production tripwire (#1021 closed the last three). What is
deliberately left, and why:

- **Connect-dialog note affordance** — a missing `Add a note` button is the expected quota-spent
  fallback (`_add_connect_note` sends the invite bare and logs DEBUG, #1039) and is also what a
  rotated label would look like, and production cannot tell them apart: the dialog renders exactly
  the same way once a free account's personalized invites are spent. Warning on it filed a
  fingerprinted defect per lost note, so the reading moved to the probe — `--connect-dialog` reports
  `note_affordance_present` / `bare_send_present` and says so in its verdict. It is deliberately
  NOT graded `drift`: the probe account's own quota state is not knowable from the page. Since #1770
  the weekly sweep resolves a target for this probe too (a roster member already connected or
  pending, never a stranger), so this reading is no longer human-run-only — but a human pointing
  `--connect-dialog` at a specific profile can still ask about a target the sweep would decline.
- **Feed share-box composer** — a per-card composer miss stays a DEBUG no-op (#876). The card walk
  above it is what has the tripwire; warning per card would file a defect for a post that legitimately
  renders no composer. The SHARE-BOX half does have one as of #2066: `auto_post_to_group` grades a
  container that resolved nothing against `share_composer.composer_open_signal` before deciding the
  group refuses member posts, because only that verdict may stamp the draft `FAILED` and rotate past
  the group.
- **Home feed post card → Comment → inline composer** (the feed-commenting lane,
  `_post_composer_for_card` on the home feed). Since #2467 the `home_feed_composer` key grades this
  path on its own, and the 2026-11-23 sweep graded it `ok` — marginally, 1 of 3 cards. The
  `group_feed_composer` probe still clicks Comment on a few home-feed cards as its control, but that
  control only explains a group verdict and never sets the grade. A green `group_feed_composer` says
  nothing about home-feed comment posting. What stays open: a card whose composer mounted but no box
  was card-owned (#2593). If drift returns, the weekly sweep refiles it through the dedup marker.
- **Post media render** — a diagnostic, not a lane. Nothing in production reads it, so there is no
  zero to misread.
- **Target resolution can still come back empty** (issue #1770) — a brand-new account with no
  published post, no enabled group, no roster, no newsletter or no DM history resolves nothing for
  the surfaces that need one, and grades `unknown` rather than skipping in silence
  (`scripts/linkedin_live_validation.py:resolve_sweep_targets`). Their production paths fail CLOSED
  the same way (`unknown` skips, a blocked visit is recorded) — the tripwire in a shape a sweep
  provides once a target exists.

The tripwires and the sweep answer different questions and both are kept: the sweep grades a surface
once a week from a read-only session; the tripwire grades the read production actually made, per run.

### The one thing a tripwire cannot do

A tripwire says a locator went blind; it cannot say what the replacement is. That still takes a live
`--profile-scrape` / `--company-invite` run and the `degree_anchors` / `page_text` it hands back —
which is why every re-grounding PR carries `risk:live-linkedin` and merges by the owner.

## Overlap with the daily log-escalation cron (accepted, not a bug)

The weekly sweep is not the only path onto a rotted surface. A total selector-miss hit by
PRODUCTION (never this read-only probe) logs a `log_warning`; three of the SAME warning in 24h
escalates to a grouped PostHog `$exception` (`utilities/log_escalation.py`), and the daily
`scripts/posthog_error_issues.py` cron (`docs/error-tracking.md`) files its own `agent:ready` issue
same-day, deduped on `posthog-issue-<id>` — a completely different marker scheme from this sweep's
`sdui-drift-<key>`. So the SAME rotted surface can legitimately produce TWO open GitHub issues under
two different titles: one same-day from a live production hit, one from next Monday's sweep
re-confirming the same locator (or finding it first, if production never happened to touch that
surface that day). **This is a known, accepted overlap — not an inconsistency to fix by unifying the
marker schemes.** The two paths answer different questions (a live production miss vs. a read-only
weekly ground-truth check), and merging their dedup would make one silently suppress the other's
finding. Before treating a second filing as a duplicate-issue bug in either filer, check whether an
open issue for the same surface already exists under the OTHER marker scheme.
