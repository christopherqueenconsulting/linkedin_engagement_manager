"""Posting and the read-only sweeps that follow a post — publish it, then measure what it earned.

Step 4 of the `run_automation.py` split (#1154). Posting and sweeps move as ONE module because they
are one graph: `post_to_linkedin` publishes, and every sweep here reads back what that publish
produced — replies under it, follow-ups to those replies, the comment outcomes at T+24h, and the
post/audience stats. Measured before anything moved: 10 tasks, 72 symbols, and **zero** symbols
shared with the outreach/DM remainder, so nothing had to be left behind.

**Every task here pins `name='cqc_lem.app.run_automation.<fn>'`, and that is load-bearing.** Celery
derives a task's name from `<module>.<function>`, so moving one RENAMES it silently: four of these
ten are named as plain strings in `celeryconfig.task_routes` and would stop matching, messages
already queued under the old name would be rejected `NotRegistered` and dropped, and the `QueueOnce`
lock key embeds the task name, so it would re-key mid-deploy — for `post_to_linkedin`, whose lock is
keyed on `post_id`, that means publishing the same post twice.
`scripts/restructure/celery_inventory.py` diffed across the move is what proves none of that happened.

`automate_reply_commenting` re-queues ITSELF with `globals()[current_function_name].apply_async`.
`current_function_name` is `frame.f_code.co_name`, so the lookup reads THIS module's globals and
stays correct — but only because the task and its module moved together. Never split or wrap it.

The module imports NOTHING from `run_automation` — that is what keeps the dependency one-way, since
`run_automation` imports the ten tasks back for `run_scheduler` and `api/*` to keep reading by name.
The one edge that runs the other way is a WIRE edge: `post_to_linkedin` dispatches the seed comment
and the second wave into `app.engagement.feed` by `.apply_async`, never by calling them.

Posture for every lane below — the golden-hour reply amplifier (#622/#401), the comment-quality
contract on a reply (#617), the owned-asset CTA loop (#624), comment outcomes and the demotion hold
(#628) — is `docs/engagement-automation.md`.
"""

import hashlib
import inspect
import os
import random
import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

import pytz
from selenium.common.exceptions import TimeoutException
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver

# `post_to_linkedin` dispatches both self-comments into the feed cluster (#1154) by `.apply_async` —
# a name on a message, not a call — and feed imports nothing back, so the edge runs one way.
from cqc_lem.app.engagement.feed import auto_second_wave_comment, auto_seed_comment_on_post
from cqc_lem.app.my_celery import app as shared_task
from cqc_lem.app.queue_once import QueueOnce
from cqc_lem.app.task_outcome import TaskOutcome, landed_or_no_op, lane_result
from cqc_lem.utilities import golden_hour as _golden
from cqc_lem.utilities.ai.ai_helper import (
    generate_comment_reply_followup,
    generate_thread_reply,
    get_or_create_profile_synthesis,
    synthesize_profile,
)
from cqc_lem.utilities.ai.comment_safety import (
    CHECK_OUTBOUND_CONTACT_OR_LINK,
    CommentVerdict,
    classify_comment,
    outbound_contact_or_link,
)
from cqc_lem.utilities.ai.content_alignment import (
    ARTIFACT_KIND_LEAD_MAGNET,
    resolve_artifact_delivery,
    split_link_for_first_comment,
)
from cqc_lem.utilities.ai.outbound_qa import (
    SURFACE_COMMENT as OUTBOUND_SURFACE_COMMENT,
    outbound_violations,
)
from cqc_lem.utilities.approval_modes import ARTIFACT_DM_MODE, may_auto_approve
from cqc_lem.utilities.audience_stats import (
    parse_connection_count,
    parse_follower_count,
    parse_profile_views,
    parse_search_appearances,
)
from cqc_lem.utilities.db import (
    AGENT_POST_PLACEHOLDER,
    DEFAULT_POSTING_DAYS,
    SCHEDULED_DM_SOURCE_ARTIFACT,
    SCHEDULED_DM_SOURCE_NURTURE,
    LeadSignalChannel,
    LeadSignalSource,
    LogActionType,
    LogResultType,
    PostStatus,
    PostType,
    ScheduledDmStatus,
    count_followup_replies_today,
    count_scheduled_dms_created_today,
    get_carousel_slides,
    get_comment_followup,
    get_comment_outcome_backfill_targets,
    get_comment_outcome_targets,
    get_engagement_preferences,
    get_lead_magnet_settings,
    get_linked_in_profile_by_user_id,
    get_linkedin_profile_url_by_user_id,
    get_post_archetype,
    get_post_content,
    get_post_curated_context,
    get_post_manual_publish,
    get_post_message_from_log_for_user,
    get_post_status,
    get_post_type,
    get_post_types_for_user,
    get_post_url_from_log_for_user,
    get_post_user_id,
    get_post_video_url,
    get_reader_disagreements,
    get_recent_commented_rows_with_text,
    get_recent_navigable_commented_posts,
    get_recent_posted_post_ids,
    get_shipped_variant_keys,
    get_uncaptured_posted_post_ids,
    get_user_blog_url,
    get_user_password_pair_by_id,
    get_user_timezone,
    has_open_scheduled_dm,
    has_received_lead_magnet,
    insert_new_log,
    insert_scheduled_dm,
    normalize_posting_days,
    own_comment_count_or_none,
    record_comment_followup,
    record_comment_outcome,
    record_connection_accepted,
    record_follower_stat,
    record_lead_magnet_sent,
    record_lead_reply_event,
    record_post_stats,
    set_profile_synthesis,
    update_commented_post_key,
    update_db_post_content,
    update_db_post_first_comment_link,
    update_db_post_status,
    upsert_engager,
)
from cqc_lem.utilities.demo_mode import DemoModeError
from cqc_lem.utilities.dm_templates import render_dm_placeholders
from cqc_lem.utilities.engagement_mode import (
    SANDBOX_DRY_RUN_MESSAGE,
    may_send,
    sandbox_dry_run,
    skip_browser_lane,
)
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.env_constants import LI_API_VERSION
from cqc_lem.utilities.flags import OCCASION_NATIVE_PUBLISH, flag_enabled
from cqc_lem.utilities.golden_hour import _record_golden_hour_report, _reply_outcome
from cqc_lem.utilities.human_pacing import (
    ACTION_REPLY,
    record_action,
)
from cqc_lem.utilities.lead_scoring import (
    _flag_lead_signal,
    _href_is_profile,
    profile_slug,
)

# The native occasion composer's mechanics (#1088). Imported as a MODULE so its state constants and
# its drive function are one patch target — the task here owns the policy and nothing else.
from cqc_lem.utilities.linkedin import share_composer as _occasion, zero_walk as _zw

# The SDUI mechanics every engagement cluster shares moved down to `utilities/linkedin/*` (#1154).
# They are imported by their ORIGINAL names, underscore and all: the bodies moved verbatim, so one
# spelling still greps to one place, and the test patches that follow them are a pure module-path
# change. Nothing here is re-exported — a symbol this module no longer reads is simply gone, so a
# stale `patch("...run_automation._card_for_textbox")` raises AttributeError instead of binding a
# name nothing reads and passing having tested nothing.
from cqc_lem.utilities.linkedin.cards import (
    _BARE_COUNT_RE,
    _FEED_POST_TEXT_SEL,
    _X_LOWER_ARIA,
    _X_LOWER_TEXT,
    _card_for_textbox,
    _feed_post_urn_from_card,
    _norm_prefix,
    _normalize_post_text,
    _parse_count,
    _post_permalink_from_card,
    _post_social_counts,
    rendered_signal_labels as _rendered_signal_labels,
)
from cqc_lem.utilities.linkedin.composer import (
    _COMMENT_REPLY_CONTROL_SCOPED,
    _comment_items,
    _comment_items_from_thread,
    _reply_composer_for_comment,
    _reply_under_comment_inline,
    _type_and_submit_reply,
    comment_author_identity,
)
from cqc_lem.utilities.linkedin.helper import can_open_dm_thread, is_first_degree, is_login_timeout
from cqc_lem.utilities.linkedin.member_post_analytics import (
    fetch_member_post_analytics,
    get_member_post_analytics_access_token,
    log_member_post_analytics_failure,
    log_member_post_analytics_summary,
    member_post_analytics_enabled_for_user,
    member_post_analytics_max_posts_per_sweep,
)
from cqc_lem.utilities.linkedin.poster import (
    object_urn_from_post_url,
    share_animated_image_on_linkedin,
    share_carousel_on_linkedin,
    share_document_on_linkedin,
    share_on_linkedin,
)
from cqc_lem.utilities.linkedin.rate_limit import (
    LinkedInEgressUnreachable,
    LinkedInRateLimited,
    _redis_client,
    acquire_run_lock,
    release_run_lock,
)
from cqc_lem.utilities.linkedin.session import get_current_profile
from cqc_lem.utilities.linkedin.sort_evidence import (
    SORT_CANDIDATE_SCAN_CAP,
    build_sort_control_scan_js,
    scan_sort_control_candidates,
)
from cqc_lem.utilities.log_escalation import masked_recipient
from cqc_lem.utilities.logger import log_debug, log_error, log_info, log_warning
from cqc_lem.utilities.observability import (
    FEATURE_COMMENT,
    llm_attribution,
    track_audience_snapshot,
    track_comment_outcome,
    track_outcome_reader_disagreement,
    track_post_outcome,
    track_selector_evidence,
)
from cqc_lem.utilities.profile_skills_window import record_profile_skills_change
from cqc_lem.utilities.selenium_util import (
    click_first,
    find_first,
    is_proxy_tunnel_failure,
    is_tab_crashed,
    note_tab_crash,
    quit_gracefully,
)
from cqc_lem.utilities.trial_access import trial_lapsed

__all__ = [
    # The publishing tasks and the sweeps that follow them. `run_scheduler` and `api/*` import each
    # by name from THIS module (#1206 deleted the `run_automation` shim); only the pinned Celery
    # `name=` still spells `run_automation`.
    "auto_publish_occasion_post",
    "auto_scrape_post_stats",
    "automate_reply_commenting",
    "capture_follower_stats",
    "post_to_linkedin",
    "process_comment_followups_for_url",
    "reconcile_recent_comment_urns",
    "sweep_comment_followups",
    "sweep_comment_outcomes",
    "check_outcome_reader_disagreement",
    "sweep_reply_comments",
    "update_stale_profile",
    # The reply amplifier's vocabulary. Nothing INSIDE this module reads these three — they are the
    # in-module names for `utilities/golden_hour.py`'s constants, and `test_reply_sweep.py` /
    # `test_human_pacing_integration.py` assert the sweep countdowns against them. CodeQL reports
    # them as unused globals unless the public surface is declared (the `lgtm[]` comments beside
    # them are the retired suppression syntax and no longer count); `run_automation.__all__` carries
    # the same declaration for the same reason.
    "_GOLDEN_HOUR_MAX_SWEEPS",
    "_GOLDEN_HOUR_MINUTES",
    "_GOLDEN_HOUR_REPLY_SWEEPS",
]

# ── the images exemption every reader in this module shares (issue #2020) ───────────────────────
# Each Selenium session opened below reads a page LinkedIn fastboots through `<img>` load events —
# a post permalink (`/feed/update/*`), or a profile's `/recent-activity/*` for the URN reconcile.
# With the bandwidth saver on, such a page never mounts at all, so each one passes
# `needs_images=True`. Live-confirmed 2026-09-10, one post, both ways in a single probe run:
# images blocked → every detail signal read 0, `detail_lines` empty, no comment-sort control;
# images on, same URL → 4 comments off the detail page and the sort control found. Same class as
# `/messaging/*` (#1774), `/groups/*` (#1778) and the roster activity page (#1979). The exemption
# stays scoped, and `TestNeedsImagesExemptionIsScoped` is the brake: a new call site means naming
# the surface and the probe run that grounded it.


# ── zero-walk tripwire (issues #1013, #1021) ────────────────────────────────────────────────────
# The grading itself lives in utilities/linkedin/zero_walk.py. `run_automation` keeps its own alias
# of the same module for the catch-up walk: aliasing the upstream original in BOTH modules is what
# lets neither import the other (#1154). Kept under the name the moved body already used.
_grade_zero_walk = _zw.grade_zero_walk


# The zero-walk cross-check for a stats read that scored EVERY signal 0 (issue #1021): a post with
# no engagement and a post whose layout the parser no longer matches look identical in the numbers.
# Deliberately a DIFFERENT vocabulary from _STACKED_LABEL_FIRST — a cross-check that only knows the
# labels the parser maps could never see the rename that broke it — and it demands a NON-ZERO count
# beside the label, so a genuinely quiet post ("Impressions / 0") reads `empty`, never drift.
_CROSSCHECK_LABEL_RE = re.compile(
    r"^(?:reaction|like|comment|repost|share|save|impression|view|member[s]?\s+reached)s?$",
    re.IGNORECASE)


def _rendered_count_signals(text: str) -> int:
    """How many engagement counts the PAGE renders as a non-zero number beside its own label.

    Shares the parser's adjacency assumption but not its label map: a layout that moves a value away
    from its label counts 0 here, which grades `empty` — the fail-safe direction for a tripwire.
    """
    lines = [line.strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    found = 0
    for i, line in enumerate(lines):
        if not _CROSSCHECK_LABEL_RE.match(line.rstrip(":")):
            continue
        neighbours = ([lines[i - 1]] if i else []) + ([lines[i + 1]] if i + 1 < len(lines) else [])
        if any(_BARE_COUNT_RE.match(n) and _parse_count(n) > 0 for n in neighbours):
            found += 1
    return found


def _rendered_comment_count(text: "str | None") -> "int | None":
    """What the page's own social bar says the COMMENT count is, or None when it cannot be read.

    The zero-walk cross-check for a comment walk that found nothing (issue #2020). Deliberately
    narrower than `_rendered_count_signals`, which answers "does this page render ANY non-zero
    engagement count" — a post with three reactions and genuinely no comments would make that one
    say drift. None is load-bearing: an unreadable page must never be recorded as "the page says
    zero comments".
    """
    lines = [line.strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    for i, line in enumerate(lines):
        if not re.match(r"^comments?$", line.rstrip(":"), re.IGNORECASE):
            continue
        # The FOLLOWING line only — never the preceding one. On the analytics layout every row is
        # `<label>` then `<value>`, so a row's value sits directly above the NEXT row's label: read
        # backwards and "Comments" happily returns the reactions count, which is how a post with 3
        # reactions and no comments would grade as selector drift. `_stacked_counts` in
        # `linkedin/cards.py` takes the same direction for the same reason.
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if _BARE_COUNT_RE.match(nxt):
            return _parse_count(nxt)
    return None


def _main_text(driver) -> "str | None":
    """The rendered <main> text, or None when it cannot be read at all."""
    try:
        return driver.find_element(By.TAG_NAME, "main").text or ""
    except Exception:
        return None


def _reply_to_comment_inline(driver, wait, comment_el, reply_text: str, user_id: int = None) -> bool:
    """Open a comment's inline reply box, type the reply, and submit (same SDUI pattern as
    post_comment_inline: role=textbox composer + Ctrl+Enter fallback). The composer is resolved
    against THIS comment (`_reply_composer_for_comment`), never page-wide. Returns True if posted.

    The comment's action bar is HOVER-HIDDEN — same as the Like control `_react_to_comment_inline`
    hovers for, and the Reply button `_reply_under_comment_inline`'s #478 fix scrolls + hovers for
    on the other reply path (issue #1899: a reply to a comment on our OWN post never actually
    landed because this path skipped that step, so `click_first`'s `visible_only` lookup found
    nothing to click). Scroll + hover first, same as the other two.
    """
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", comment_el)
        try:
            ActionChains(driver).move_to_element(comment_el).pause(0.5).perform()  # reveal action bar
        except Exception:
            pass  # hover is best-effort; the click_first lookup below still runs
        if click_first(driver, wait, [(By.CSS_SELECTOR, _COMMENT_REPLY_CONTROL_SCOPED)],
                       "Open reply box", parent_element=comment_el, required=False, user_id=user_id) is None:
            return False
        time.sleep(random.uniform(1.5, 3))
        composer = _reply_composer_for_comment(driver, comment_el, user_id=user_id)
        if composer is None:
            return False
        return _type_and_submit_reply(driver, composer, reply_text, user_id=user_id)
    except Exception as e:
        log_warning("Inline reply post failed", exc=e, action_type="reply", user_id=user_id)
        return False


_ANALYTICS_URL = "https://www.linkedin.com/analytics/post-summary/{urn}/"


def _post_analytics_counts(driver, post_url: str) -> dict:
    """Counts from the author's own post-analytics page. Prefers the URN the detail page redirected
    to (the logged permalink holds a share/ugcPost URN; analytics keys off the activity URN LinkedIn
    resolves it to). Best-effort — {} when no URN, no page, or nothing parseable.
    """
    try:
        current = getattr(driver, "current_url", None)
        urn = (object_urn_from_post_url(current if isinstance(current, str) else "")
               or object_urn_from_post_url(post_url or ""))
        if not urn:
            return {}
        driver.get(_ANALYTICS_URL.format(urn=urn))
        time.sleep(random.uniform(4, 6))
        container = driver.find_element(By.TAG_NAME, "main")
        return {k: v for k, v in _post_social_counts(container).items() if v}
    except Exception as e:
        if is_tab_crashed(e):
            # Not "the page was unavailable": the renderer died, so the sweep has to reopen the
            # session and read this post again (#2112) instead of recording detail-only counts.
            raise
        log_warning("Post analytics page unavailable", exc=e, task_name="auto_scrape_post_stats")
        return {}


def _post_stats_backfill_bounds() -> Tuple[int, int]:
    """(window days, per-run cap) for the never-captured backfill (issue #809). A typo'd env value
    falls back to the defaults rather than taking the whole sweep down.
    """
    def _read(name: str, default: int) -> int:
        try:
            return max(0, int((os.environ.get(name) or "").strip() or default))
        except ValueError:
            return default
    return _read("POST_STATS_BACKFILL_DAYS", 90), _read("POST_STATS_BACKFILL_MAX", 5)


# Tab-crash reopens one sweep may spend (#2112). Each costs a fresh login, and a crash that follows
# every reopen is not memory pressure the recycle can outrun, so the sweep stops rather than loop.
_POST_STATS_MAX_TAB_RECOVERIES = 2


def _post_stats_recycle_every() -> int:
    """Posts one Chrome session reads before the sweep swaps it for a fresh one (#2112).

    Every post is two navigations (detail + analytics) in one renderer, and the 1.5 GiB node memcg
    OOM-killed it after 4-7 posts on 2026-09-21..23. 0 disables recycling; a typo'd value falls back
    to the default.
    """
    try:
        return max(0, int((os.environ.get("POST_STATS_RECYCLE_EVERY") or "").strip() or 3))
    except ValueError:
        return 3


def _swap_post_stats_session(user_id: int, old_driver) -> Tuple[Optional[object], bool]:
    """Give the sweep's current session back and open a fresh one.

    Used for the MID-sweep swap only: the posts already recorded stand, so a reopen that fails
    ends the sweep on them. `get_current_profile` has already logged why at its own level, so this
    line is INFO — a second warning would double-count one fault.

    Returns:
        `(driver, rate_limited)`. `driver` is None when no session could be had; `rate_limited` is
        True when that was the 429 back-off, a designed stop rather than a fault (#2097).
    """
    quit_gracefully(old_driver)
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, _wait, _email, _profile = get_current_profile(user_id=user_id, session_name="Post Stats",
                                                              measurement_only=True, needs_images=True)
        return driver, False
    except Exception as e:
        log_info(f"Could not reopen the post-stats session ({type(e).__name__}) — stopping the sweep",
                 user_id=user_id, task_name="auto_scrape_post_stats")
        return None, isinstance(e, LinkedInRateLimited)


def _scrape_one_post_stats(driver: WebDriver, user_id: int, pid: int, url: str,
                           post_types: dict[int, Any], shipped_variants: dict[int, Any]) -> bool:
    """Read one post's detail + analytics pages and record its stats. True when a row was written.

    A crashed tab raises out of here (from either navigation) so the sweep can reopen the session
    and read this same post again (#2112).
    """
    driver.get(url)
    time.sleep(random.uniform(4, 6))
    try:
        container = driver.find_element(By.TAG_NAME, "main")
    except Exception:
        container = None
    detail_text = _main_text(driver) if container is not None else None
    counts = _post_social_counts(container) if container is not None else {}
    # The detail page's social bar carries reactions/comments/reposts; saves and a reliable
    # impression count exist ONLY on the author's analytics page — merge by max so a signal
    # the analytics view doesn't render can't zero out one the detail page did.
    for key, val in _post_analytics_counts(driver, url).items():
        counts[key] = max(counts.get(key) or 0, val)
    # WHICH signals the two pages put a number against, as opposed to what those numbers
    # were (issue #2023). `_post_social_counts` flattens a label it never found to 0, which
    # is right for scoring and wrong for a stored reading: "the analytics page rendered no
    # Saves row" and "the page said 0 saves" become the same row and the claim stops being
    # falsifiable. `_post_analytics_counts` leaves the driver ON the analytics page, so its
    # text is readable here without navigating again — the same thing the zero-walk
    # cross-check below already relies on.
    seen = (_rendered_signal_labels(detail_text)
            | _rendered_signal_labels(_main_text(driver)))
    # NOTHING parsed (a readable page always yields the full zero-filled dict) means the page
    # never rendered — auth wall, 429, dead permalink — not that the post earned nothing.
    # Recording those zeros publishes a fabricated row to the analytics panel, and for a
    # backfilled post it is permanent: one bad read retires it from the never-captured queue
    # and the dashboard measures a lie instead of a gap (#809).
    if not counts:
        log_debug("Post page unreadable — leaving it uncaptured", user_id=user_id,
                  post_id=pid, task_name="auto_scrape_post_stats")
        return False
    # An all-zero read is the OTHER fabricated row (#1021): a quiet post and a rotated
    # layout score identically. Ask the page — the analytics view is the one on screen now,
    # so both texts are cross-checked — and leave a drifted read uncaptured for the same
    # reason an unreadable one is left: a written zero is permanent for a backfilled post.
    if not any(counts.values()):
        texts = [text for text in (detail_text, _main_text(driver)) if text is not None]
        native = sum(_rendered_count_signals(text) for text in texts) if texts else None
        if _grade_zero_walk(native, "Post social-count parse", user_id=user_id,
                            post_id=pid, task_name="auto_scrape_post_stats") == "drift":
            return False
    # How many of `comments` are OURS — the #344 seed and the #622 second wave are in that
    # total on every post we publish (issue #2023). Measured 2026-09-10 across the last 20
    # published posts: 19 carry exactly 2 comments and both are ours, so the unadjusted
    # number is structurally >= 2 and almost entirely us. `own_comment_count_or_none`
    # rather than the capped reader: a failed read must not claim we left none, which would
    # book our own comments as audience engagement.
    own_comments = own_comment_count_or_none(user_id, url)
    record_post_stats(user_id, pid, counts.get("reactions", 0), counts.get("comments", 0),
                      reposts=counts.get("reposts") or 0,
                      impressions=counts.get("impressions") or None,
                      saves=counts.get("saves") if "saves" in seen else None,
                      own_comments=own_comments)
    track_post_outcome(post_id=pid, reactions=counts.get("reactions", 0),
                       comments=counts.get("comments", 0), reposts=counts.get("reposts") or 0,
                       impressions=counts.get("impressions") or None,
                       saves=counts.get("saves") if "saves" in seen else None,
                       own_comments=own_comments, user_id=user_id,
                       post_type=post_types.get(pid),
                       variant_key=shipped_variants.get(pid))
    return True


def _record_member_api_post_stats(user_id: int, post_id: int, post_url: str,
                                  post_types: dict[int, Any], shipped_variants: dict[int, Any],
                                  api_counts: dict[str, Optional[int]]) -> bool:
    """Persist complete API totals; reject partial reads because missing is not zero."""
    counts = {}
    # API totals must be complete before one snapshot is written; Selenium reads visible card
    # values and preserves absent metrics as NULL, so its capture path has different semantics.
    for name in ("impressions", "reactions", "comments", "reposts", "saves"):
        current = api_counts.get(name)
        if current is None:
            return False
        counts[name] = current

    # This helper reads the saved post comments from MySQL; it never opens Selenium.
    own_comments = own_comment_count_or_none(user_id, post_url)
    # Its own `source='api'` row, never merged with a scraped one and never sent to PostHog (#2702,
    # LinkedIn's API terms).
    return record_post_stats(
        user_id, post_id, counts["reactions"], counts["comments"],
        reposts=counts["reposts"], impressions=counts["impressions"],
        saves=counts["saves"], own_comments=own_comments, source="api")


def _post_stats_capture_summary(total_captured: int, api_captured: int) -> str:
    """Preserve legacy scrape summary when Community API captured no posts."""
    if not api_captured:
        return f"Scraped stats for {total_captured} post(s)"
    return (f"Captured stats for {total_captured} post(s) "
            f"({api_captured} through Community API)")


@shared_task.task(name='cqc_lem.app.run_automation.auto_scrape_post_stats',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id']},
                  queue='se_content')
def auto_scrape_post_stats(self, user_id: int) -> str:
    """Capture post metrics for the user's recent posts.

    Feeds personalized post-time recommendations and the content feedback loop. An allowlisted
    Community API token captures up to the configured post cap first; Selenium handles the
    remaining posts and serves as fallback when an API read fails.
    """
    if skipped := skip_browser_lane(user_id, "auto_scrape_post_stats"):
        return skipped
    post_ids = get_recent_posted_post_ids(user_id)
    # The analytics dashboard reads a 90-day window while this sweep only walks the last few weeks,
    # so a post that missed its capture while it was fresh stayed unmeasurable forever (issue #809).
    # Top the sweep up with a bounded number of never-captured posts from the wider window.
    backfill_days, backfill_max = _post_stats_backfill_bounds()
    if backfill_max:
        already = set(post_ids)
        post_ids = post_ids + [pid for pid in get_uncaptured_posted_post_ids(
            user_id, days=backfill_days, limit=backfill_max) if pid not in already]
    if not post_ids:
        return lane_result(TaskOutcome.NO_OP, "No recent posts to scrape")
    # One query for the whole sweep, so every outcome event can name the A/B variant its post shipped
    # (issues #396/#652) without a lookup inside the Selenium loop.
    shipped_variants = get_shipped_variant_keys(user_id)
    # Same one-query-per-sweep reason: every outcome event names the FORMAT its post shipped as
    # (issue #1513), so reach and saves are readable per format instead of pooled.
    post_types = get_post_types_for_user(user_id)
    api_access_token = None
    api_max_posts = 0
    api_posts_attempted = 0
    api_captured = 0
    if member_post_analytics_enabled_for_user(user_id):
        api_max_posts = member_post_analytics_max_posts_per_sweep()
        if api_max_posts:
            # In the temporary Dev-app bridge this is a separately encrypted OAuth token; the
            # normal users.access_token remains bound to the existing LEM app.
            api_access_token = get_member_post_analytics_access_token(user_id)
    if api_access_token and api_max_posts:
        api_only_ids = set()
        api_metrics_read = 0
        api_failures = 0
        for pid in post_ids:
            if api_posts_attempted >= api_max_posts:
                break
            url = get_post_url_from_log_for_user(user_id, pid)
            if not url:
                continue
            api_posts_attempted += 1
            api_counts, api_failure = fetch_member_post_analytics(
                url, api_access_token, LI_API_VERSION)
            api_metrics_read += len(api_counts)
            if api_failure:
                log_member_post_analytics_failure(api_failure, user_id, pid)
                api_failures += 1
                break
            if _record_member_api_post_stats(
                    user_id, pid, url, post_types, shipped_variants, api_counts):
                api_only_ids.add(pid)
                api_captured += 1
        log_member_post_analytics_summary(user_id, api_posts_attempted, api_captured,
                                          api_metrics_read, api_failures)
        if api_only_ids:
            post_ids = [pid for pid in post_ids if pid not in api_only_ids]
    if not post_ids:
        return lane_result(landed_or_no_op(api_captured),
                           f"Captured stats for {api_captured} post(s) through Community API")
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, user_email, my_profile = get_current_profile(user_id=user_id, session_name="Post Stats",
                                                                   measurement_only=True, needs_images=True)
    except LinkedInRateLimited as e:
        # A known, self-clearing back-off (429 breaker, manual pause, or this account's own
        # challenge-unsolvable cooldown, #1920) — not a fresh failure. Every sibling task that
        # opens a session through get_current_profile (automate_reply_commenting, the comment
        # sweeps) already treats this the same way; this task's generic except-Exception was
        # re-logging it as an ERROR (a fresh, ungrouped PostHog $exception) on every occurrence
        # even though get_current_profile itself already warned and this sweep just retries on
        # its next scheduled beat.
        log_warning("Post stats scrape skipped — LinkedIn rate-limited", exc=e, user_id=user_id,
                    task_name="auto_scrape_post_stats")
        return lane_result(landed_or_no_op(api_captured),
                           "Skipped browser fallback — rate limited" if api_captured else
                           "Skipped — rate limited")
    except Exception as e:
        if is_proxy_tunnel_failure(e):
            # The proxy could not open its tunnel (#2605): transient, nothing reached LinkedIn,
            # and the next beat retries — a warning that escalates only on recurrence.
            log_warning("Post stats scrape skipped — proxy tunnel failed", exc=e, user_id=user_id,
                        task_name="auto_scrape_post_stats")
            return lane_result(landed_or_no_op(api_captured),
                               "Skipped browser fallback — proxy tunnel failed" if api_captured else
                               "Skipped — proxy tunnel failed")
        if is_login_timeout(e):
            # DEBUG: `login_to_linkedin` already warned with the page it saw; an ERROR here filed a
            # second `$exception` for the same event, and the next beat retries (#2877).
            log_debug("Post stats scrape skipped — LinkedIn login did not complete", exc=e,
                      user_id=user_id, task_name="auto_scrape_post_stats")
        else:
            log_error("Error getting profile for post stats", exc=e, user_id=user_id,
                      task_name="auto_scrape_post_stats")
        if api_captured:
            return lane_result(landed_or_no_op(api_captured),
                               f"Community API updated {api_captured} post(s); browser fallback failed")
        return lane_result(TaskOutcome.FAILED, f"Failed: {e}", cause=e)
    # One renderer reading post after post is what the node memcg OOM-kills (#2112, same fault as
    # #1746): recycle the session every `recycle_every` posts, and when a tab still crashes, reopen
    # and resume AT the post it crashed on — the ones already recorded stand either way.
    recycle_every = _post_stats_recycle_every()
    scraped = read_on_session = recoveries = 0
    i = 0
    try:
        while i < len(post_ids):
            pid = post_ids[i]
            url = get_post_url_from_log_for_user(user_id, pid)
            if not url:
                i += 1
                continue
            if recycle_every and read_on_session >= recycle_every:
                driver, rate_limited = _swap_post_stats_session(user_id, driver)
                if driver is None:
                    total_captured = scraped + api_captured
                    return lane_result(landed_or_no_op(total_captured)
                                       if rate_limited else TaskOutcome.FAILED,
                                       f"{_post_stats_capture_summary(total_captured, api_captured)} before "
                                       f"the session could "
                                       f"not be reopened")
                read_on_session = 0
            try:
                recorded = _scrape_one_post_stats(
                    driver, user_id, pid, url, post_types, shipped_variants)
            except Exception as e:
                if is_proxy_tunnel_failure(e):
                    log_warning(f"Post stats scrape ended after {scraped} of {len(post_ids)} post(s) — "
                                f"proxy tunnel failed", exc=e, user_id=user_id,
                                task_name="auto_scrape_post_stats")
                    total_captured = scraped + api_captured
                    return lane_result(landed_or_no_op(total_captured),
                                       f"{_post_stats_capture_summary(total_captured, api_captured)} before "
                                       f"the proxy tunnel failed")
                if not is_tab_crashed(e):
                    raise
                if recoveries >= _POST_STATS_MAX_TAB_RECOVERIES:
                    # Crashing again straight after fresh sessions is not the memory growth the
                    # recycle answers, so this one IS the anomaly — a warning that escalates if it
                    # recurs, never an unhandled $exception (#1751).
                    log_warning(f"Browser tab crashed after {scraped} of {len(post_ids)} post(s) and "
                                f"{recoveries} reopen(s) — stopping post-stats scrape", exc=e,
                                user_id=user_id, task_name="auto_scrape_post_stats")
                    total_captured = scraped + api_captured
                    return lane_result(TaskOutcome.FAILED,
                                       f"{_post_stats_capture_summary(total_captured, api_captured)} before "
                                       f"the browser tab crashed", cause=e)
                recoveries += 1
                log_info(f"Browser tab crashed after {scraped} of {len(post_ids)} post(s) — reopening "
                         f"the session to resume", user_id=user_id, post_id=pid,
                         task_name="auto_scrape_post_stats")
                driver, rate_limited = _swap_post_stats_session(user_id, driver)
                if driver is None:
                    total_captured = scraped + api_captured
                    return lane_result(landed_or_no_op(total_captured)
                                       if rate_limited else TaskOutcome.FAILED,
                                       f"{_post_stats_capture_summary(total_captured, api_captured)} before "
                                       f"the browser tab crashed", cause=e)
                read_on_session = 0
                continue
            read_on_session += 1
            scraped += int(recorded)
            i += 1
        total_captured = scraped + api_captured
        return lane_result(landed_or_no_op(total_captured),
                           _post_stats_capture_summary(total_captured, api_captured))
    finally:
        if driver is not None:
            quit_gracefully(driver)


# The author's OWN analytics surface. Profile views and search appearances are rendered as summary
# cards on the profile-views page, so that one load usually yields both; the search-appearances page
# is only opened when it didn't.
_PROFILE_VIEWS_URL = "https://www.linkedin.com/analytics/profile-views/"
_SEARCH_APPEARANCES_URL = "https://www.linkedin.com/analytics/search-appearances/"


def _read_page_text(driver, url: str) -> str:
    """Navigate and return the page's visible text (prefers <main>, falls back to <body>). Empty
    string when the page can't be read — never raises.
    """
    try:
        driver.get(url)
    except Exception as e:
        log_warning("Could not open page for audience capture", exc=e, task_name="capture_follower_stats")
        return ""
    time.sleep(random.uniform(4, 6))
    for tag in ("main", "body"):
        try:
            text = driver.find_element(By.TAG_NAME, tag).text or ""
        except Exception:
            continue
        # An EMPTY <main> is as unread as a missing one (LinkedIn renders parts of the analytics
        # surface outside it, and a half-hydrated shell reads blank), so keep falling back.
        if text.strip():
            return text
    return ""


def capture_audience_snapshot(driver, profile_url: "str | None") -> dict:
    """Read the user's follower/connection counts off their own profile and their profile-view /
    search-appearance counts off their own analytics surface (issue #627).

    Best-effort PER SIGNAL and fail-closed: a missing anchor leaves that key None (recorded as SQL
    NULL = "not measured"), never 0, and never raises — a LinkedIn DOM change must not take the
    daily capture, or anything downstream of it, down with it.
    """
    counts = {"follower_count": None, "connection_count": None,
              "profile_views": None, "search_appearances": None}
    if profile_url:
        text = _read_page_text(driver, profile_url)
        counts["follower_count"] = parse_follower_count(text)
        counts["connection_count"] = parse_connection_count(text)
    else:
        log_warning("No LinkedIn profile URL — skipping follower capture",
                    task_name="capture_follower_stats")
    analytics_text = _read_page_text(driver, _PROFILE_VIEWS_URL)
    counts["profile_views"] = parse_profile_views(analytics_text)
    counts["search_appearances"] = parse_search_appearances(analytics_text)
    if counts["search_appearances"] is None:
        counts["search_appearances"] = parse_search_appearances(
            _read_page_text(driver, _SEARCH_APPEARANCES_URL))
    return counts


@shared_task.task(name='cqc_lem.app.run_automation.capture_follower_stats',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id']},
                  queue='se_content')
def capture_follower_stats(self, user_id: int):
    """Daily audience telemetry: snapshot the user's follower/connection counts and (when the
    surface is reachable) their profile views + search appearances (issue #627). Audience growth is
    the outcome the whole system exists to produce and was previously untracked. One row per run
    feeds the growth panel's 7/30-day deltas; unreadable signals are stored as NULL.
    """
    if skipped := skip_browser_lane(user_id, "capture_follower_stats"):
        return skipped
    try:
        driver, wait, user_email, my_profile = get_current_profile(user_id=user_id,
                                                                  session_name="Audience Stats",
                                                                  measurement_only=True)
    except Exception as e:
        if isinstance(e, LinkedInRateLimited):
            # Known self-clearing back-off (429 breaker, pause, challenge cooldown) — tomorrow's
            # beat retries, so a warning that escalates only on recurrence, not a fresh ERROR.
            log_warning("Audience capture skipped — LinkedIn rate-limited", exc=e, user_id=user_id,
                        task_name="capture_follower_stats")
        elif isinstance(e, TimeoutException):
            # Login form never rendered; `get_current_profile` already warned where it happened
            # (#1908/#1919). Re-reporting here would file the same event twice — DEBUG (#2865).
            log_debug("Audience capture could not start — login selector never resolved",
                      exc=e, user_id=user_id, task_name="capture_follower_stats")
        elif is_proxy_tunnel_failure(e):
            # The proxy could not open its tunnel (#2605, #2962): transient, nothing reached
            # LinkedIn, and tomorrow's beat retries — a warning that escalates only on recurrence.
            log_warning("Audience capture skipped — proxy tunnel failed", exc=e, user_id=user_id,
                        task_name="capture_follower_stats")
        elif not note_tab_crash(e, task_name="capture_follower_stats", crash_logged_upstream=True,
                                user_id=user_id):
            log_error("Error getting profile for audience capture", exc=e, user_id=user_id,
                      task_name="capture_follower_stats")
        return f"Failed: {e}"
    try:
        profile_url = get_linkedin_profile_url_by_user_id(user_id)
        if not profile_url:
            candidate = getattr(my_profile, "profile_url", None)
            profile_url = str(candidate) if candidate else None
        counts = capture_audience_snapshot(driver, profile_url)
        from cqc_lem.utilities.linkedin.member_post_analytics import member_audience_counts
        try:
            api_counts = member_audience_counts(user_id)
        except Exception as e:
            log_debug("API audience counts unavailable; keeping scraped values",
                      error_type=type(e).__name__, user_id=user_id,
                      task_name="capture_follower_stats")
            api_counts = {}
        sources: dict = {}
        for key, source_key in (("follower_count", "follower_source"),
                                ("connection_count", "connection_source")):
            if api_counts.get(key) is not None:
                counts[key] = api_counts[key]
                sources[source_key] = "api"
        if not record_follower_stat(user_id, **counts, **sources):
            log_warning("No audience signal readable — snapshot skipped", user_id=user_id,
                        task_name="capture_follower_stats")
            return "No audience signals readable"
        track_audience_snapshot(user_id=user_id, **counts, **sources)
        log_info("Audience snapshot captured", user_id=user_id, task_name="capture_follower_stats")
        return (f"Followers: {counts['follower_count'] if counts['follower_count'] is not None else 'unknown'}; "
                f"profile views: {counts['profile_views'] if counts['profile_views'] is not None else 'unknown'}")
    except Exception as e:
        if not note_tab_crash(e, task_name="capture_follower_stats", user_id=user_id):
            log_error("Audience capture error", exc=e, user_id=user_id,
                      task_name="capture_follower_stats")
        return f"Audience capture error: {e}"
    finally:
        quit_gracefully(driver)


# Max replies posted per post in a single sweep — a volume backstop so a huge comment thread (or an
# unexpected re-trigger) can never fire an unbounded burst. Already-replied comments are skipped
# regardless, so this only ever caps NEW replies.
_MAX_REPLIES_PER_SWEEP = 15

# Golden-hour reply amplifier (#401): the first ~hour after publishing is the top 2026 reach window,
# so on event mode we sweep own-post comments repeatedly across it instead of once — every comment
# left while the post is still being distributed gets a timely, substantive reply. Sweep count is
# env-tunable (GOLDEN_HOUR_REPLY_SWEEPS); each sweep is QueueOnce + 429-safe, so an extra/overlapping
# run is harmless and a rate-limited session skips cleanly.
# The timing decisions themselves live in utilities/golden_hour.py (issue #622) so they can be tested
# without importing the task module; these names stay as the in-module vocabulary.
_GOLDEN_HOUR_MINUTES = _golden.GOLDEN_HOUR_MINUTES  # lgtm[py/unused-global-variable]
_GOLDEN_HOUR_REPLY_SWEEPS = _golden.GOLDEN_HOUR_REPLY_SWEEPS  # lgtm[py/unused-global-variable]
_GOLDEN_HOUR_MAX_SWEEPS = _golden.GOLDEN_HOUR_MAX_SWEEPS  # lgtm[py/unused-global-variable]
_golden_hour_sweep_countdowns = _golden.sweep_countdowns


# --- inbound hot-lead detection (issue #483) ---------------------------------------------------
# Every read path below already HAS the text — someone asking "how much?" or "can you help with X?"
# is the warmest lead we get, and we were dropping it. Detection rides those existing reads: no new
# scraping, no extra navigation. A hit records a lead_signals row with an APPROVAL-GATED draft.
_MAX_LEAD_FLAGS_PER_SWEEP = 10  # volume backstop: a draft costs an LLM call, so bound them per run


# --- comment safety filter ----------------------------------------------------------------------
# Owner ruling: keep comment auto-replies, but only positive, safe replies go out. The INBOUND half
# runs before any side effect of the reply flows below, so a scam or hostile comment earns no
# reaction, reply, lead flag or log row; the OUTBOUND half refuses a drafted reply that is
# unsendable or reads scammy/hostile itself. Posture: docs/engagement-automation.md.

def _unsafe_verdict(text: str) -> "CommentVerdict | None":
    """Return the verdict for an incoming comment that must NOT be engaged with, else None.

    Pure: no logging here, because the reply sweep first has to rule out that the comment is our
    own (our link seed reads as `link_push`) before it counts or logs anything.

    Args:
        text: The incoming comment or reply body.

    Returns:
        The scam/hostile verdict, or None when the comment is safe.
    """
    verdict = classify_comment(text)
    return None if verdict.is_safe else verdict


def _log_unsafe_skip(verdict: "CommentVerdict", user_id: int, post_id: "int | None" = None,
                     task_name: str = "sweep_reply_comments") -> None:
    """Log ONE skipped comment at DEBUG — the verdict and check names, never the text.

    DEBUG, never a warning: filtering a scam comment is the filter working, and the logger's
    recurrence escalation would otherwise file a defect for every spammy week. The per-post / per-run
    INFO roll-up is `_log_filter_summary`.

    Args:
        verdict: The unsafe verdict.
        user_id: The account the sweep runs for.
        post_id: Our post's id, when the sweep has one.
        task_name: The sweep, for the log context.
    """
    log_debug(f"Skipping unsafe comment: {verdict.label} ({', '.join(verdict.reasons)})",
              user_id=user_id, post_id=post_id, task_name=task_name, action_type="reply")


def _log_filter_summary(reason_counts: Counter, filtered: int, user_id: int,
                        post_id: "int | None" = None,
                        task_name: str = "sweep_reply_comments") -> None:
    """Log ONE INFO line when the safety filter skipped anything (never the comment text).

    Stable template; the counts ride as context so prod (INFO) can see the filter working without
    DEBUG on.

    Args:
        reason_counts: How often each check fired across the skipped comments.
        filtered: How many comments were skipped.
        user_id: The account the sweep runs for.
        post_id: Our post's id for the reply sweep; None for a follow-up run.
        task_name: The sweep, for the log context.
    """
    if not filtered:
        return
    reasons = ",".join(f"{name}:{n}" for name, n in sorted(reason_counts.items()))
    log_info("Comment safety filter skipped comments", user_id=user_id, post_id=post_id,
             task_name=task_name, action_type="reply", filtered=filtered, reasons=reasons)


def _is_own_comment(driver, comment, our_slug: str) -> bool:
    """Return True when this comment card was authored by us; False when unreadable.

    Args:
        driver: The live driver.
        comment: The comment card element.
        our_slug: Our profile slug.

    Returns:
        Whether the card's header author is our profile.
    """
    try:
        return bool(our_slug) and _href_is_profile(comment_author_identity(driver, comment).profile_url,
                                                   our_slug)
    except Exception:
        return False


def _outbound_reply_refusal(response: str, user_id: int, post_id: "int | None" = None) -> "str | None":
    """Return why a drafted reply must not be posted, or None when it may go out.

    Three gates, in order: `outbound_qa` (assistant asides, prompt leaks, placeholders — the same
    gate `post_comment_inline` applies to feed comments), the comment-safety classifier, and
    `outbound_contact_or_link` (any link, domain, @handle or phone number). Together they make a
    scammy or hostile reply of ours far less likely; they cannot catch what no pattern describes.

    The refusal WARNS with check names only — a draft we cannot send is a generation defect, but it
    may have been steered by an attacker's comment, so the draft itself goes to DEBUG and never into
    an escalated warning or an auto-filed issue.

    Args:
        response: The drafted reply.
        user_id: The account the sweep runs for.
        post_id: Our post's id, when the sweep has one.

    Returns:
        A log-ready reason built from check names, or None.
    """
    violations = outbound_violations(response, surface=OUTBOUND_SURFACE_COMMENT)
    refusal = ", ".join(violations) if violations else None
    if not refusal:
        verdict = classify_comment(response)
        if not verdict.is_safe:
            refusal = f"reads {verdict.label} ({', '.join(verdict.reasons)})"
    if not refusal and outbound_contact_or_link(response):
        refusal = CHECK_OUTBOUND_CONTACT_OR_LINK
    if refusal:
        log_warning(f"Refusing to post an unsendable reply: {refusal}", user_id=user_id,
                    post_id=post_id, action_type="reply")
        log_debug("Refused reply draft", user_id=user_id, post_id=post_id, action_type="reply",
                  response=re.sub(r"\s+", " ", str(response or ""))[:120])
    return refusal


def _reply_target_key(user_id: int, post_id: int, commenter_slug: str, comment_text: str) -> str:
    """Stable Redis key for a specific comment on a specific post so the reply sweep never replies
    to the SAME comment twice across golden-hour sweeps. Keyed on identity (commenter slug) + a
    normalized prefix of the comment text — the same inputs the follow-up path uses for its dedup.
    If we cannot resolve the commenter we fall back to a text-only hash so the dedup still has a
    chance to prevent duplicates.
    """
    text_norm = _normalize_post_text(comment_text)[:200]
    who = (commenter_slug or "").strip().lower()
    if not who:
        who = hashlib.sha1(text_norm.encode("utf-8", "ignore")).hexdigest()[:16]
    digest = hashlib.sha1(f"{who}|{text_norm}".encode("utf-8", "ignore")).hexdigest()[:20]
    return f"linkedin:replied_to_own_comment:{user_id}:{post_id}:{digest}"


def _has_replied_to_comment(user_id: int, post_id: int, commenter_slug: str, comment_text: str) -> bool:
    """True if we have already recorded a reply to this comment (best-effort Redis check; fails
    open when Redis is unavailable).
    """
    client = _redis_client()
    if client is None:
        return False
    try:
        return bool(client.get(_reply_target_key(user_id, post_id, commenter_slug, comment_text)))
    except Exception:
        return False


def _record_replied_to_comment(user_id: int, post_id: int, commenter_slug: str, comment_text: str,
                               ttl_days: int = 3) -> None:
    """Mark a comment as replied-to in Redis so later sweeps skip it. TTL covers the reply look-back
    window plus a small buffer; clamped so a misconfigured value can't pin keys forever.
    """
    client = _redis_client()
    if client is None:
        return
    ttl_seconds = max(1, min(15 * 24 * 60 * 60, int(ttl_days) * 24 * 60 * 60))
    try:
        client.set(_reply_target_key(user_id, post_id, commenter_slug, comment_text), "1", ex=ttl_seconds)
    except Exception as e:
        log_warning("Could not record replied-to-comment marker", exc=e, user_id=user_id,
                    post_id=post_id, action_type="reply")


def _followup_refused_key(user_id: int, reply_key: str) -> str:
    return f"linkedin:followup_draft_refused:{user_id}:{reply_key}"


def _followup_draft_refused(user_id: int, reply_key: str) -> bool:
    """Return True when a draft for this follow-up reply was refused recently (fails open).

    Args:
        user_id: The account the sweep runs for.
        reply_key: The follow-up reply key (`_followup_reply_key`).

    Returns:
        Whether the short-lived refusal marker is set.
    """
    client = _redis_client()
    if client is None or not reply_key:
        return False
    try:
        return bool(client.get(_followup_refused_key(user_id, reply_key)))
    except Exception:
        return False


def _record_followup_draft_refused(user_id: int, reply_key: str) -> None:
    """Latch a refused follow-up draft for the follow-up window, so it is not re-drafted.

    Kept apart from `comment_followups.replied`, which also feeds the daily reply cap.

    Args:
        user_id: The account the sweep runs for.
        reply_key: The follow-up reply key (`_followup_reply_key`).
    """
    client = _redis_client()
    if client is None or not reply_key:
        return
    try:
        client.set(_followup_refused_key(user_id, reply_key), "1",
                   ex=(_FOLLOWUP_WINDOW_DAYS + 1) * 24 * 60 * 60)
    except Exception as e:
        log_warning("Could not record refused follow-up draft marker", exc=e, user_id=user_id,
                    action_type="reply")


def _comment_asks_for_keyword(comment_text: str, keyword: str) -> bool:
    r"""Did this comment use the lead-magnet keyword as a WORD?

    A bare substring test is what made the delivery irrelevant to the person receiving it (issue
    #1528): a keyword of `AUDIT` matched "auditing our stack", `GUIDE` matched "guidelines", and the
    commenter — who never asked for anything — got a DM draft pushing a resource. The keyword is the
    consent signal in "comment X and I'll send it", so it has to be the whole word.

    Word edges are `\w` boundaries asserted around the escaped keyword rather than `\b`, so a
    keyword the user saved with punctuation or spaces ("THE AUDIT", "#AUDIT") still matches.
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return False
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", comment_text or "", re.IGNORECASE) is not None


def _queue_artifact_delivery(user_id: int, profile_url: str, first_name: str, comment_text: str,
                             lead_magnet: dict, prefs: dict, post_id: int = None,
                             blog_url: str = "", connection_degree: str = None) -> "int | None":
    """Deliver the owned asset a commenter asked for by keyword — as an APPROVAL-GATED draft in the
    operator's existing scheduled_dms queue, never as a direct send (issue #624).

    Comment-gated delivery ("comment X and I'll send it") is the mechanic that makes an artifact CTA
    worth writing, but DM-ing every commenter at volume is a spam surface, so the payload goes
    through the same queue the #485 nurture drafts use: one open draft per thread, a per-day drafting
    cap, and a human approval before anything leaves. `send_scheduled_dm` then re-checks the user's
    max_dms_per_day at send time, so the cap is enforced on delivery too.

    `connection_degree` is the badge the reply sweep already read off the comment card. This lane
    OPENS a new DM thread with a stranger, so a 2nd/3rd+ commenter's draft could never be delivered
    — it sat in the queue until someone approved it and the send failed (issue #1528). An unreadable
    badge still queues: `can_open_dm_thread` fails open.

    Returns the scheduled_dms id, or None when nothing was queued. Best-effort and NON-FATAL — a
    delivery that can't be drafted must never break the reply sweep it rides on.
    """
    try:
        delivery = resolve_artifact_delivery(lead_magnet)
        if delivery["kind"] != ARTIFACT_KIND_LEAD_MAGNET or not delivery["deliverable"]:
            return None
        if not _comment_asks_for_keyword(comment_text, delivery["keyword"]):
            return None
        if not profile_url or has_received_lead_magnet(user_id, profile_url):
            return None
        if not can_open_dm_thread(connection_degree):
            # DEBUG, not a warning: a 2nd/3rd+ commenter is the ordinary case on a post that
            # travelled, and the sweep re-reads the same card every pass — an expected no-op.
            log_debug(f"Artifact delivery: {first_name or profile_url} is "
                      f"{connection_degree} — a DM thread cannot be opened with them; skipping",
                      user_id=user_id, post_id=post_id, action_type="dm")
            return None
        # One open draft per person, across BOTH mechanics: a commenter who is already mid-nurture
        # must not also get an artifact draft stacked on the same thread.
        if (has_open_scheduled_dm(user_id, profile_url, source=SCHEDULED_DM_SOURCE_ARTIFACT)
                or has_open_scheduled_dm(user_id, profile_url, source=SCHEDULED_DM_SOURCE_NURTURE)):
            # DEBUG: "one open draft per person" is the designed rule, and the sweep re-reads the
            # same comment on every pass — an expected no-op, logged as one.
            log_debug(f"Artifact delivery: {first_name or profile_url} already has a queued draft; "
                      f"skipping", user_id=user_id, action_type="dm")
            return None
        cap = int((prefs or {}).get("max_dms_per_day") or 0)
        if count_scheduled_dms_created_today(user_id, source=SCHEDULED_DM_SOURCE_ARTIFACT) >= cap:
            log_info(f"Artifact delivery: daily draft cap ({cap}) reached", user_id=user_id,
                     action_type="dm")
            return None

        message = render_dm_placeholders(delivery["message"], first_name=(first_name or "").split(" ")[0],
                                         blog_url=blog_url or "")
        if not str(message or "").strip():
            log_warning("Artifact delivery: the lead-magnet message rendered empty — nothing to send",
                        user_id=user_id, post_id=post_id, action_type="dm")
            return None
        # Due now: the operator's approval is the only gate on timing, and a resource someone just
        # asked for is worthless a day late.
        due = datetime.now(timezone.utc).replace(tzinfo=None)
        # `artifact_dm_mode` (issue #2624): review by default; `auto_approve` files it approved.
        status = (ScheduledDmStatus.APPROVED if may_auto_approve(user_id, ARTIFACT_DM_MODE, prefs)
                  else ScheduledDmStatus.PENDING)
        dm_id = insert_scheduled_dm(user_id, profile_url, message, due,
                                    recipient_name=first_name or None,
                                    status=status,
                                    source=SCHEDULED_DM_SOURCE_ARTIFACT)
        if not dm_id:
            log_warning(f"Artifact delivery: drafted the lead magnet for "
                        f"{masked_recipient(first_name, profile_url)} but the scheduled_dms insert "
                        f"failed", user_id=user_id, action_type="dm")
            return None
        # Recorded on QUEUE, not on send: the row's job is to stop us drafting the same resource for
        # the same person on every sweep, and the draft already exists once it is in the queue.
        record_lead_magnet_sent(user_id, profile_url, post_id)
        log_info(f"Artifact delivery queued for approval to {first_name or profile_url} "
                 f"(keyword '{delivery['keyword']}')", user_id=user_id, post_id=post_id,
                 action_type="dm")
        return dm_id
    except Exception as e:
        log_warning("Artifact delivery could not be queued", exc=e, user_id=user_id, post_id=post_id,
                    action_type="dm")
        return None


def _reply_to_comments_on_open_post(driver, wait, user_id: int, post_id: int, my_profile,
                                    profile_synthesis: str) -> dict:
    """Navigate to the user's own post and reply to comments on it (thread-builder replies, plus
    reciprocity/lead-magnet handling). Shared by the per-post reply task and the recent-posts sweep.
    Returns a `_reply_outcome` dict (status + counts + human summary). Assumes the caller already
    has a live driver/profile.
    """
    post_url = get_post_url_from_log_for_user(user_id, post_id)
    if not post_url:
        log_info(f"No successful post URL for post {post_id}; skipping replies.")
        return _reply_outcome("no_post_url", "No post URL")
    # Ground replies in the canonical post body (posts table); fall back to the log message.
    post_message = get_post_content(post_id) or get_post_message_from_log_for_user(user_id, post_id)

    log_info("Replying to Comments of Post ID", post_id=post_id)
    if driver.current_url != post_url:
        driver.get(post_url)

    # `_load_comment_thread` FIRST, and it is not optional (issue #2020). This sweep used to go
    # straight from `driver.get` to a 'Load more comments' click loop on the default 1080-tall
    # window — but #478 established live that a tall viewport, not scrolling, is what lazy-renders
    # the comments a long post pushes below the fold. Every OTHER reader of this same page already
    # calls it (`_read_comment_outcome`, `_run_single_post_followup`, and the lead-response reply in
    # `outreach._reply_to_person_on_post` resizes by hand for the same reason); the golden-hour reply
    # sweep never did. So it read an unrendered thread, found no 'Load more' control to click, exited
    # on the first miss and reported `Comments Found: 0` — on 100% of sweeps in the production log,
    # every day, never once non-zero, on posts whose own analytics page reported 4 comments. The
    # helper also expands the '…more' / 'previous replies' controls, which is what the removed loop
    # was for.
    _load_comment_thread(driver)

    comments = _comment_items_from_thread(driver)
    log_info(f"Comments Found: {len(comments)}")
    if not comments:
        # Zero-walk tripwire (#1013, #2020). This sweep reported `Comments Found: 0` on EVERY
        # reading in the production log and nothing ever graded it, so a reader that had gone blind
        # was indistinguishable from a post nobody commented on — for months.
        #
        # The cross-check is the post's OWN social bar, not another comment-list selector. Both
        # comment-list anchors are candidates for the same rot — `_comment_items_from_thread` walks
        # up from `button[aria-label='Reply']` and `_comment_items` keys on
        # `[data-testid*='commentList']` — and zero_walk's whole point is that asking a chain to
        # vouch for itself proves nothing. The social bar is a different vocabulary AND was live-read
        # working on 2026-09-10 (4 comments off the detail page) in the same run where BOTH item
        # walks returned nothing, so it is the anchor that would actually have caught this.
        _grade_zero_walk(_rendered_comment_count(_main_text(driver)),
                         "Post comment-thread walk", user_id=user_id, post_id=post_id,
                         task_name="sweep_reply_comments")

    # our profile slug — used to detect comments we AUTHORED or already replied to (the loop-breaker).
    our_slug = profile_slug(str(my_profile.profile_url))
    # LOOP SAFETY: without our slug we can't tell our own comments / already-replied ones apart, so a
    # sweep could reply to our own comments and re-reply every run. Fail SAFE — skip replying entirely.
    if not our_slug:
        log_warning("Reply sweep: could not resolve own profile slug — skipping replies to avoid "
                    "duplicate/self replies", user_id=user_id, post_id=post_id, action_type="reply")
        return _reply_outcome("no_profile_slug", "Skipped — no profile slug for dedup",
                              comments_found=len(comments))

    comments_replied_count = 0
    comments_filtered = 0
    filtered_reasons: Counter = Counter()
    leads_flagged = 0
    prefs = get_engagement_preferences(user_id)
    lead_magnet = get_lead_magnet_settings(user_id)
    lead_magnet_blog_url = get_user_blog_url(user_id) if lead_magnet.get("enabled") else ""
    # Redis dedup TTL covers the configured look-back window plus one day so a comment that stays
    # alive across sweeps is only ever replied to once. Clamped to a sensible max.
    reply_dedup_ttl_days = min(14, max(1, int(prefs.get("reply_max_post_age_days") or 2) + 1))
    for comment in comments:
        # Per-post volume backstop: never fire an unbounded burst of replies from one sweep.
        if comments_replied_count >= _MAX_REPLIES_PER_SWEEP:
            log_info(f"Reply cap reached ({_MAX_REPLIES_PER_SWEEP}) for post {post_id}")
            break
        try:
            tb = comment.find_elements(By.CSS_SELECTOR, "[data-testid='expandable-text-box']")
            comment_text = ((tb[0].text if tb else comment.text) or "").strip()
        except Exception:
            continue
        short_comment_text = comment_text[:75]
        # Safety filter FIRST: a scam or hostile comment gets nothing — no engager row, lead flag,
        # artifact DM, reaction, LLM draft or log row (owner ruling; this narrows #1899's floor).
        unsafe = _unsafe_verdict(comment_text)
        if unsafe is not None:
            # Our own link seed (`link_in_first_comment`) reads as `link_push`, so rule out our own
            # comment before counting — otherwise every sweep "filters" the user's own seed.
            if _is_own_comment(driver, comment, our_slug):
                log_debug("Skipping own comment", user_id=user_id, post_id=post_id)
            else:
                comments_filtered += 1
                filtered_reasons.update(unsafe.reasons)
                _log_unsafe_skip(unsafe, user_id, post_id=post_id)
            continue
        # Reciprocity + lead-magnet: read the commenter, record them as an engager, and
        # (if enabled) DM them the resource when their comment contains the trigger keyword.
        commenter_slug = ""
        try:
            # The HEADER anchor, never the first /in/ link on the card (#1091): the avatar anchor
            # carries the href with no text and an @mention in the body carries text for the wrong
            # person, so the naive read named nobody and skipped the capture below in silence.
            # SDUI packs "Name Verified Profile 1st" into one link — the reader keeps the name and
            # keeps the badge separately (it tells the connection scan who we're already connected
            # to, issue #623).
            _author = comment_author_identity(driver, comment)
            _ename, _eprofile, _edegree = _author.name, _author.profile_url, _author.connection_degree
            commenter_slug = profile_slug(_eprofile)
            # Never reply to a comment WE authored (seed, second-wave, or manual). It reads as the
            # user talking to themselves in the activity feed and stacks "responses" on their own post.
            if _href_is_profile(_eprofile, our_slug):
                log_debug("Skipping own comment", user_id=user_id, post_id=post_id, comment_text=short_comment_text)
                continue
            if not _ename:
                # Countable, and distinct from the exception below: the card rendered and we read it,
                # but nothing on it was name-like, so the name-keyed capture has no key to use.
                log_debug("Commenter name unreadable; skipping engager/lead capture",
                          user_id=user_id, post_id=post_id, comment_text=short_comment_text)
            elif _ename.lower() != (my_profile.full_name or "").lower():
                upsert_engager(user_id, _ename, _eprofile, connection_degree=_edegree)
                if _eprofile and is_first_degree(_edegree or ""):
                    # Opportunistic acceptance (#2658): the badge was already on this card, so a
                    # sent invite to this person is accepted. No navigation is added for it.
                    record_connection_accepted(user_id, _eprofile)
                # Inbound intent (#483): this commenter may be raising their hand — flag + draft.
                if leads_flagged < _MAX_LEAD_FLAGS_PER_SWEEP and _flag_lead_signal(
                        user_id, comment_text, LeadSignalSource.POST_COMMENT, f"post:{post_id}",
                        person_name=_ename, person_profile_url=_eprofile,
                        channel=LeadSignalChannel.REPLY, post_id=post_id, context_url=post_url,
                        context_text=post_message, my_profile=my_profile, prefs=prefs,
                        profile_synthesis=profile_synthesis):
                    leads_flagged += 1
                # Comment-gated artifact delivery (#624): approval-gated draft, never a direct send.
                _queue_artifact_delivery(user_id, _eprofile, _ename, comment_text, lead_magnet,
                                         prefs, post_id=post_id, blog_url=lead_magnet_blog_url,
                                         connection_degree=_edegree)
        except Exception:
            # A card without a readable /in/ link is routine SDUI variance; only the
            # reciprocity/lead capture is skipped — the reply flow below still proceeds.
            log_debug("Commenter read failed; skipping engager/lead capture",
                      user_id=user_id, post_id=post_id, comment_text=short_comment_text)
        # Already replied if our own profile link already appears in this comment's replies.
        # Use exact slug matching rather than a raw substring so a short slug does not match every
        # longer slug that contains it.
        already_replied = False
        if our_slug:
            try:
                for a in comment.find_elements(By.CSS_SELECTOR, "a[href*='/in/']"):
                    if _href_is_profile(a.get_attribute("href") or "", our_slug):
                        already_replied = True
                        break
            except Exception:
                already_replied = False
        # Cross-sweep backstop: even if the DOM does not show our previous reply (collapsed thread,
        # re-render, etc.), Redis remembers we already replied to this commenter+text on this post.
        if not already_replied and _has_replied_to_comment(user_id, post_id, commenter_slug, comment_text):
            log_debug("Already replied to this comment in a previous sweep", user_id=user_id, post_id=post_id, comment_text=short_comment_text)
            already_replied = True
        if already_replied:
            log_debug("Already replied to this comment", user_id=user_id, post_id=post_id, comment_text=short_comment_text)
            continue
        log_debug("Responding to this comment", user_id=user_id, post_id=post_id, comment_text=short_comment_text)
        # A reaction is the FLOOR engagement every comment on our own post gets — a comment that
        # doesn't warrant a full reply still ends with our account acknowledging it (issue #1899).
        # Best-effort and idempotent: `_react_to_comment_inline`'s own aria-pressed check skips a
        # comment we already liked, so this never duplicates across sweeps.
        if _react_to_comment_inline(driver, wait, comment, user_id=user_id):
            insert_new_log(user_id=user_id, post_id=post_id, action_type=LogActionType.ENGAGED,
                           result=LogResultType.SUCCESS, post_url=post_url,
                           message="Reacted to comment on our post")
        # Thread-builder: reply in a way that ends with a follow-up question so the commenter
        # replies again — first-hour thread depth is the top 2026 reach signal.
        with llm_attribution(user_id=user_id, feature=FEATURE_COMMENT):
            response = generate_thread_reply(post_message, comment_text, my_profile,
                                             prefs=prefs,
                                             profile_synthesis=profile_synthesis,
                                             user_id=user_id)
        log_debug("AI Generated Response to Comment", user_id=user_id, post_id=post_id, response=response)
        # A refused draft falls through to the FAILURE row below, so the refusal stays visible.
        refused = bool(response) and bool(_outbound_reply_refusal(response, user_id, post_id=post_id))
        if (response and not refused
                and _reply_to_comment_inline(driver, wait, comment, response, user_id=user_id)):
            insert_new_log(user_id=user_id, post_id=post_id, action_type=LogActionType.REPLY,
                           result=LogResultType.SUCCESS, post_url=post_url, message=response)
            record_action(user_id, ACTION_REPLY)  # tracked, but outside the outbound envelope (#626)
            comments_replied_count += 1
            _record_replied_to_comment(user_id, post_id, commenter_slug, comment_text,
                                       ttl_days=reply_dedup_ttl_days)
            time.sleep(random.uniform(5, 12))
        else:
            insert_new_log(user_id=user_id, post_id=post_id, action_type=LogActionType.REPLY,
                           result=LogResultType.FAILURE, post_url=post_url, message=response)
            if refused:
                # Remember a REFUSED draft like a sent reply, so the next sweep does not re-draft
                # (and re-warn about) the same comment for the life of the dedup window.
                _record_replied_to_comment(user_id, post_id, commenter_slug, comment_text,
                                           ttl_days=reply_dedup_ttl_days)
    _log_filter_summary(filtered_reasons, comments_filtered, user_id, post_id=post_id)
    summary = f"Replied to {comments_replied_count} comments"
    if comments_filtered:
        summary += f", filtered {comments_filtered} unsafe"
    return _reply_outcome("ok", summary, comments_found=len(comments),
                          replies_sent=comments_replied_count, comments_filtered=comments_filtered)


_EGRESS_DOWN_STATUS = "egress_down"


def _retry_golden_hour_sweep(user_id: int, sweep_slot: int, attempt: int, status: str) -> bool:
    """A golden-hour sweep that could not run at all REPORTS itself and then gets one more chance
    while the window is still open — the #401 amplifier used to lose the whole hour to a single
    transient 429, and the audit could never tell that apart from a post nobody commented on.

    The report is what makes the difference visible: it carries `status` ("rate_limited",
    "session_failed", or "egress_down", which reports but never retries) against the freshest
    post's latency, so a silent hour has a cause in PostHog instead of an absence.
    Returns True when a retry was scheduled — bounded by `sweep_retry_countdown` (attempts AND
    window), so a sustained rate-limit decays to nothing instead of hammering LinkedIn.
    """
    post_ids = get_recent_posted_post_ids(user_id, days=1)
    if not post_ids:
        return False
    # The report carries the latency reading the retry decision needs, so the post age is read once.
    report = _record_golden_hour_report(user_id, post_ids[0], sweep_slot,
                                        _reply_outcome(status, f"Sweep could not run ({status})"))
    if status == _EGRESS_DOWN_STATUS:
        # A proxy/egress outage outlasts the ~8-minute retry backoff, so every retry would open a
        # Chrome session against a route known to be down (16 lines a day in the 2026-12 outage).
        return False
    countdown = _golden.sweep_retry_countdown(report.get("latency_minutes") if report else None,
                                              attempt)
    if countdown is None:
        return False
    sweep_reply_comments.apply_async(
        kwargs={'user_id': user_id, 'sweep_slot': sweep_slot, 'attempt': int(attempt) + 1},
        countdown=countdown)
    log_info(f"Golden-hour sweep retry {int(attempt) + 1} scheduled in {countdown}s ({status})",
             user_id=user_id, action_type="reply", task_name="sweep_reply_comments")
    return True


@shared_task.task(name='cqc_lem.app.run_automation.sweep_reply_comments',
                  bind=True, base=QueueOnce,
                  once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id', 'sweep_slot']},
                  queue='se_engage')
def sweep_reply_comments(self, user_id: int, sweep_slot: int = 0, attempt: int = 0):
    """Reply to new comments across the user's RECENT posts in ONE Selenium session. Triggered by a
    forwarded comment-notification email (event mode) or the scheduled dispatcher — replacing the old
    24h-per-post polling loop that drove the 429 rate-limiting. 429-safe: a rate-limited session logs
    a clean skip and returns (a later trigger/sweep retries). sweep_slot is part of the QueueOnce key
    so the golden-hour amplifier can enqueue several distinct sweeps for one user (same user_id+slot
    still dedups); the single-shot scheduled/API triggers leave it at 0.

    Every post swept emits a golden-hour report (issue #622) — comments found, replies sent, minutes
    since publish — so the amplifier's silence can be diagnosed instead of guessed at. `attempt` is
    the in-window retry counter; it is NOT part of the QueueOnce key, so a retry of the same slot
    still dedups against a concurrently-queued one.
    """
    if skipped := skip_browser_lane(user_id, "sweep_reply_comments"):
        return skipped
    prefs = get_engagement_preferences(user_id)
    days = int(prefs.get("reply_max_post_age_days") or 2)
    post_ids = get_recent_posted_post_ids(user_id, days=days)
    if not post_ids:
        return "No recent posts to sweep"
    # Single-flight: QueueOnce uses unlock_before_run (frees the lock at task START to avoid a
    # crashed task holding it forever), which leaves a narrow window where the email-event trigger
    # and the scheduled dispatcher could start two concurrent sweeps and double-reply. This lock
    # closes that window; it fails OPEN if Redis is down. (Belt-and-suspenders with #474.)
    lock_name = f"sweep_reply_comments:{user_id}"
    lock_token = acquire_run_lock(lock_name, ttl_seconds=1800)
    if lock_token is None:
        # DEBUG: the comment above says this lock exists precisely BECAUSE two sweeps can start —
        # losing the race is the mechanism working, not a degraded run.
        log_debug(f"Another reply sweep is already running for user {user_id} — skipping.")
        return "Skipped — another reply sweep in progress"
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, _user_email, my_profile = get_current_profile(user_id=user_id, session_name="Reply Sweep",
                                                                    needs_images=True)
    except LinkedInRateLimited as e:
        # `LinkedInEgressUnreachable` is rate-limit-class (#2320) but an outage, not a throttle:
        # report it as `egress_down` and never retry.
        egress_down = isinstance(e, LinkedInEgressUnreachable)
        # DEBUG, not WARNING: this is the documented 429-safe path (a clean skip a later
        # trigger/sweep retries), not a degraded run. The golden-hour amplifier retries up to
        # GOLDEN_HOUR_MAX_RETRIES times ~7min apart, so a single automation pause/breaker window
        # (often ~30min — a deploy pause or a 429 cooldown) reliably produces 3+ hits here, which
        # used to cross the recurrence-escalation threshold and file a PostHog defect for the
        # breaker/pause working exactly as designed (issue #1926).
        log_debug(f"Reply sweep skipped — LinkedIn rate-limited: {e}", user_id=user_id,
                  task_name="sweep_reply_comments")
        release_run_lock(lock_name, lock_token)
        retried = _retry_golden_hour_sweep(user_id, sweep_slot, attempt,
                                           _EGRESS_DOWN_STATUS if egress_down else "rate_limited")
        return "Skipped — rate limited" + (" (retry scheduled)" if retried else "")
    except TimeoutException as e:
        # DEBUG: the login form never rendered. `login_to_linkedin` already warned with the page it
        # saw and `get_current_profile` warned again (issues #1908/#1919) — warn where you detect,
        # not where you notice. An ERROR here filed a second ungrouped `$exception` (issue #2862).
        log_debug(f"Reply sweep skipped — login form never appeared: {e}", user_id=user_id,
                  task_name="sweep_reply_comments")
        release_run_lock(lock_name, lock_token)
        retried = _retry_golden_hour_sweep(user_id, sweep_slot, attempt, "session_failed")
        return f"Failed to start reply sweep: {e}" + (" (retry scheduled)" if retried else "")
    except Exception as e:
        proxy_failed = is_proxy_tunnel_failure(e)
        if proxy_failed:
            # The proxy could not carry the navigation (#2587, #2981): transient, nothing reached
            # LinkedIn, so one escalating warning rather than a `$exception` per occurrence.
            log_warning("Reply sweep skipped — proxy failed", exc=e, user_id=user_id,
                        task_name="sweep_reply_comments")
        elif note_tab_crash(e, task_name="sweep_reply_comments", crash_logged_upstream=True,
                            user_id=user_id):
            pass  # renderer died at session start; get_current_profile already warned, next sweep retries
        else:
            log_error("Error starting reply sweep", exc=e, user_id=user_id,
                      task_name="sweep_reply_comments")
        release_run_lock(lock_name, lock_token)
        retried = _retry_golden_hour_sweep(user_id, sweep_slot, attempt,
                                           _EGRESS_DOWN_STATUS if proxy_failed else "session_failed")
        return f"Failed to start reply sweep: {e}" + (" (retry scheduled)" if retried else "")
    try:
        profile_synthesis = get_or_create_profile_synthesis(user_id, my_profile)
        swept = 0
        for post_id in post_ids:
            try:
                outcome = _reply_to_comments_on_open_post(driver, wait, user_id, post_id, my_profile,
                                                          profile_synthesis)
                swept += 1
            except Exception as e:
                log_warning("Reply sweep: post failed", exc=e, user_id=user_id, post_id=post_id,
                            task_name="sweep_reply_comments")
                outcome = _reply_outcome("error", f"Reply sweep failed: {e}")
            _record_golden_hour_report(user_id, post_id, sweep_slot, outcome)
        return f"Swept replies on {swept}/{len(post_ids)} recent posts"
    finally:
        quit_gracefully(driver)
        release_run_lock(lock_name, lock_token)


# --- follow-up on replies to OUR automated comments on OTHERS' posts (issue #478) --------------
# When someone (usually the author) replies to a comment WE automated, we react to their reply and,
# if it asks a question, post a voice-aligned answer. Scoped to OUR automated comments ONLY: the
# posts come from the commented_posts ledger (which only holds comments comment_on_feed_inline made
# — never anything the user typed by hand), so a manual comment is structurally out of scope.
_FOLLOWUP_WINDOW_DAYS = 3           # only revisit posts we commented on this recently
_MAX_FOLLOWUP_REACTS_PER_RUN = 25   # volume backstop per post-sweep
_MAX_FOLLOWUP_REPLIES_PER_DAY = 10  # cap on auto-replies/day (a real DM-like touch)


def _post_url_from_key(key: str) -> "str | None":
    """A navigable LinkedIn post URL from a ledger key. feedurn://urn:li:activity:<id> ->
    https://www.linkedin.com/feed/update/urn:li:activity:<id>/. Returns None for the legacy
    feedpost:// hash keys (not navigable) or anything unrecognized.
    """
    if not key:
        return None
    key = str(key)
    if key.startswith("feedurn://"):
        urn = key[len("feedurn://"):]
        return f"https://www.linkedin.com/feed/update/{urn}/" if urn.startswith("urn:li:") else None
    if key.startswith("http"):
        return key
    return None


def _reply_is_question(text: str) -> bool:
    """True if a reply is asking us something (worth an auto-reply). A literal '?' is the primary
    signal; strip URLs first so a link's query string never counts. Reactions are handled
    separately — this only gates whether we also post a reply.
    """
    if not text:
        return False
    stripped = re.sub(r"https?://\S+", " ", text)
    return "?" in stripped


def _followup_reply_key(post_key: str, replier_href: str, reply_text: str) -> str:
    """Stable dedup id for a specific reply so we react/reply to it AT MOST ONCE (the #474 lesson —
    key on identity, not raw text). Anchored to the post, the replier's profile slug, and a
    NORMALIZED hash of the reply text.
    """
    slug = ""
    if replier_href:
        m = re.search(r"/in/([^/?#]+)", replier_href)
        slug = (m.group(1).lower() if m else "")
    norm = _normalize_post_text(reply_text)[:200]
    digest = hashlib.sha1(f"{slug}|{norm}".encode("utf-8", "ignore")).hexdigest()[:16]
    return f"{post_key}#reply:{slug}:{digest}"


def _react_to_comment_inline(driver, wait, comment_el, user_id: int = None) -> bool:
    """Like a comment/reply (best-effort, non-fatal). The action bar is HOVER-HIDDEN (the react
    button is zero-size until the comment is hovered), so hover first, then click the react control
    ('Open reactions menu' on this SDUI; a single click applies the default Like). If the click
    opens the reaction flyout instead, pick the visible 'Like'. Skips if already reacted.
    """
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", comment_el)
        try:
            ActionChains(driver).move_to_element(comment_el).pause(0.7).perform()  # reveal the bar
            time.sleep(random.uniform(0.5, 1.0))
        except Exception:
            pass  # hover is best-effort; a headless/again-stale element still gets the click below
        btns = comment_el.find_elements(
            By.CSS_SELECTOR,
            "button[aria-label^='React '], button[aria-label='Like'], "
            "button[aria-label='Open reactions menu'], button[aria-label*='Like']")
        for b in btns:
            if (b.get_attribute("aria-pressed") or "").lower() == "true":
                return False  # already liked
            try:
                sz = b.size or {}
                if sz.get("width", 0) > 0 and sz.get("height", 0) > 0:
                    ActionChains(driver).move_to_element(b).pause(0.3).click(b).perform()
                else:  # still zero-size after hover — bypass interactability
                    driver.execute_script("arguments[0].click();", b)
            except Exception:
                driver.execute_script("arguments[0].click();", b)
            time.sleep(random.uniform(1, 2))
            # If a reaction flyout opened rather than applying Like, click the visible Like option.
            if (b.get_attribute("aria-pressed") or "").lower() != "true":
                for lk in driver.find_elements(
                        By.CSS_SELECTOR, "button[aria-label='Like'], button[aria-label^='React Like']"):
                    try:
                        if lk.is_displayed() and (lk.size or {}).get("width", 0) > 0:
                            ActionChains(driver).move_to_element(lk).pause(0.2).click(lk).perform()
                            time.sleep(random.uniform(0.8, 1.4)); break
                    except Exception:
                        continue
            return True
        labels = [b.get_attribute("aria-label") for b in comment_el.find_elements(By.CSS_SELECTOR, "button")]
        log_warning(f"No like button matched on reply; buttons={[l for l in labels if l][:8]}",
                    action_type="engaged", user_id=user_id)
        return False
    except Exception as e:
        if is_tab_crashed(e):
            # A dead renderer fails every later reply too — swallowing it here warned once per
            # reply, which recurs into a grouped $exception (#2570). Let the sweep end the run.
            raise
        log_warning("Could not react to comment reply", exc=e, action_type="engaged", user_id=user_id)
        return False


def _load_comment_thread(driver) -> None:
    """Make a post's comment thread actually render: a TALL viewport is what lazy-renders comments a
    long post pushes far below the fold (scrolling alone on the default 1080-tall window did not —
    validated live, issue #478), then scroll down and expand the '…more' / 'previous replies'
    controls. Best-effort throughout; every step is optional.
    """
    try:
        driver.set_window_size(1400, 3400)
    except Exception:
        pass  # some drivers reject resize; the scrolling below is the fallback
    for _ in range(10):
        driver.execute_script("window.scrollBy(0, 1000);")
        time.sleep(random.uniform(0.9, 1.4))
        cl = driver.find_elements(By.CSS_SELECTOR, "[data-testid*='commentList']")
        if cl:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", cl[0])
    clicked: list = []
    for _ in range(6):
        exp = [b for b in _reply_expansion_controls(driver) if b not in clicked]
        if not exp:
            break
        try:
            clicked.append(exp[0])
            driver.execute_script("arguments[0].click();", exp[0]); time.sleep(random.uniform(1.2, 2))
        except Exception:
            break


# Load-more / previous-replies controls ONLY (#1012). A bare "Reply" or a "…see more" text expander
# must never match: the first posts a reply composer, the second is a different affordance.
_REPLY_EXPANSION_LABEL = re.compile(
    r"^\s*(load|show|view|see)\s+(\d+\s+)?(more|previous|earlier)\s+(comments?|repl(y|ies))\b"
    r"|^\s*(\d+\s+)?(more|previous)\s+repl(y|ies)\b|^\s*\d+\s+repl(y|ies)\s*$", re.I)
_REPLY_EXPANSION_SELECTORS = ("main button", "main [role='button']", "[data-testid*='commentList'] button")


def _reply_expansion_controls(driver) -> list:
    """Find load-more / previous-replies controls through an anchor chain (#2621).

    The `[data-testid*='commentList']` scope the old matcher used matches nothing on today's SDUI
    permalink, so no control was ever clicked. Each rung is tried until one yields a match.
    """
    for css in _REPLY_EXPANSION_SELECTORS:
        try:
            found = [b for b in driver.find_elements(By.CSS_SELECTOR, css)
                     if _REPLY_EXPANSION_LABEL.search(
                         ((b.text or "").strip() or (b.get_attribute("aria-label") or "").strip()))]
        except Exception:
            continue
        if found:
            return found
    return []


def _followup_on_post_comment_replies(driver, wait, user_id: int, post_url: str, post_key: str,
                                      my_profile, profile_synthesis: str, prefs: dict,
                                      replies_remaining: int) -> dict:
    """Revisit ONE post we commented on: react to replies to our comment, answer question-replies,
    and flag buying intent. Returns {'reacted': n, 'replied': n, 'leads': n, 'filtered': n,
    'filtered_reasons': {check: n}}.
    Best-effort/non-fatal (issues #478, #483).
    """
    result = {"reacted": 0, "replied": 0, "leads": 0, "filtered": 0, "filtered_reasons": {}}
    path = urlparse(str(my_profile.profile_url)).path
    our_slug = path.split("/")[2] if len(path.split("/")) > 2 else None
    if not our_slug:
        log_warning("Follow-up: no profile slug — skipping to avoid mis-scoping", user_id=user_id,
                    action_type="reply")
        return result
    if driver.current_url.split("?")[0].rstrip("/") != post_url.split("?")[0].rstrip("/"):
        driver.get(post_url)
        time.sleep(random.uniform(2.5, 4))
    _load_comment_thread(driver)

    items = _comment_items(driver)
    our_conts = [c for (_tb, c, a) in items if f"/in/{our_slug}" in a]
    log_info(f"Follow-up: {len(items)} comment box(es), {len(our_conts)} ours, on {post_url}",
             user_id=user_id, task_name="sweep_comment_followups")

    # Nested under ours OR @mentioning us (LinkedIn auto-prepends the @mention of the person being
    # replied to). The sibling-after-ours rule is the outcome READER's only: this sweep ACTS
    # (reacts, replies, flags leads), so it keeps the narrower rule.
    followup_replies = [c for c, _a in _replies_to_comment(driver, our_conts, items, our_slug)]
    for tb, cont, author in items:
        if result["reacted"] >= _MAX_FOLLOWUP_REACTS_PER_RUN:
            break
        if not author or f"/in/{our_slug}" in author:
            continue  # skip our own comments/replies
        if cont not in followup_replies:
            continue
        try:
            reply_text = (tb.text or "").strip()
        except Exception:
            continue
        if not reply_text:
            continue
        # Same safety filter as the reply sweep: a scam or hostile reply to our comment gets no
        # lead flag, no reaction and no answer.
        unsafe = _unsafe_verdict(reply_text)
        if unsafe is not None:
            result["filtered"] += 1
            for reason in unsafe.reasons:
                result["filtered_reasons"][reason] = result["filtered_reasons"].get(reason, 0) + 1
            _log_unsafe_skip(unsafe, user_id, task_name="sweep_comment_followups")
            continue
        # Inbound intent (#483): a reply to our comment is a prime place for "can you help with X?".
        if result["leads"] < _MAX_LEAD_FLAGS_PER_SWEEP and _flag_lead_signal(
                user_id, reply_text, LeadSignalSource.COMMENT_REPLY, post_key,
                person_profile_url=author, channel=LeadSignalChannel.REPLY, context_url=post_url,
                my_profile=my_profile, prefs=prefs, profile_synthesis=profile_synthesis):
            result["leads"] += 1
        reply_key = _followup_reply_key(post_key, author, reply_text)
        state = get_comment_followup(user_id, reply_key) or {}
        did_react = bool(state.get("reacted"))
        did_reply = bool(state.get("replied"))
        if not did_react and _react_to_comment_inline(driver, wait, cont, user_id=user_id):
            result["reacted"] += 1
            did_react = True
            record_comment_followup(user_id, post_key, reply_key, reacted=True)
            insert_new_log(user_id=user_id, action_type=LogActionType.ENGAGED,
                           result=LogResultType.SUCCESS, post_url=post_url,
                           message="Reacted to reply on our comment")
        if (not did_reply and replies_remaining > 0 and _reply_is_question(reply_text)
                and not _followup_draft_refused(user_id, reply_key)):
            # We are a GUEST replying in someone else's thread — not the post author (issue #478).
            with llm_attribution(user_id=user_id, feature=FEATURE_COMMENT):
                response = generate_comment_reply_followup(reply_text, my_profile, prefs=prefs,
                                                           profile_synthesis=profile_synthesis,
                                                           user_id=user_id)
            refused = bool(response) and bool(_outbound_reply_refusal(response, user_id))
            if refused:
                # Latch the refusal so an outsider's reply cannot make every sweep re-draft and
                # re-warn. A separate marker: `comment_followups.replied` feeds the daily cap.
                _record_followup_draft_refused(user_id, reply_key)
            if (response and not refused
                    and _reply_under_comment_inline(driver, wait, cont, response, user_id=user_id)):
                result["replied"] += 1
                replies_remaining -= 1
                record_comment_followup(user_id, post_key, reply_key, reacted=did_react, replied=True)
                insert_new_log(user_id=user_id, action_type=LogActionType.REPLY,
                               result=LogResultType.SUCCESS, post_url=post_url, message=response)
                record_action(user_id, ACTION_REPLY)  # tracked, outside the outbound envelope (#626)
                time.sleep(random.uniform(5, 12))
    return result


@shared_task.task(name='cqc_lem.app.run_automation.sweep_comment_followups',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id']},
                  queue='se_engage')
def sweep_comment_followups(self, user_id: int):
    """Revisit posts we automated a comment on in the last few days and follow up on replies to our
    comment: react to each reply, and answer question-replies (issue #478). Only touches OUR
    automated comments (the commented_posts ledger). QueueOnce + single-flight lock + 429-safe.
    """
    if skipped := skip_browser_lane(user_id, "sweep_comment_followups"):
        return skipped
    return _run_comment_followups_sweep(user_id)


def _run_comment_followups_sweep(user_id: int) -> str:
    """Body of sweep_comment_followups, extracted so it is unit-testable without the QueueOnce/Redis
    task wrapper.
    """
    posts = get_recent_navigable_commented_posts(user_id, days=_FOLLOWUP_WINDOW_DAYS)
    if not posts:
        return "No recent navigable commented posts to follow up on"
    lock_name = f"sweep_comment_followups:{user_id}"
    lock_token = acquire_run_lock(lock_name, ttl_seconds=1800)
    if lock_token is None:
        return "Skipped — another follow-up sweep in progress"
    prefs = get_engagement_preferences(user_id)
    replies_remaining = max(0, _MAX_FOLLOWUP_REPLIES_PER_DAY - count_followup_replies_today(user_id))
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, _email, my_profile = get_current_profile(user_id=user_id, session_name="Comment Follow-ups",
                                                               needs_images=True)
    except LinkedInRateLimited as e:
        log_warning("Follow-up sweep skipped — rate-limited", exc=e, user_id=user_id,
                    task_name="sweep_comment_followups")
        release_run_lock(lock_name, lock_token)
        return "Skipped — rate limited"
    except Exception as e:
        # A tab that crashed on the first login navigation was already warned about by
        # `get_current_profile`; this wrapper only notes it (#2393).
        if is_proxy_tunnel_failure(e):
            # The proxy could not open its tunnel (#2597): transient, nothing reached LinkedIn.
            log_warning("Follow-up sweep skipped — proxy tunnel failed", exc=e, user_id=user_id,
                        task_name="sweep_comment_followups")
        elif isinstance(e, TimeoutException):
            # Login form never rendered; `get_current_profile` already warned with the page
            # snippet (#1908); a second warning would re-emit at ERROR. Next cycle retries (#2864).
            log_debug("Follow-up sweep skipped — LinkedIn login did not complete", exc=e,
                      user_id=user_id, task_name="sweep_comment_followups")
        elif not note_tab_crash(e, task_name="sweep_comment_followups", crash_logged_upstream=True,
                                user_id=user_id):
            log_error("Error starting follow-up sweep", exc=e, user_id=user_id,
                      task_name="sweep_comment_followups")
        release_run_lock(lock_name, lock_token)
        return f"Failed to start follow-up sweep: {e}"
    reacted = replied = leads = filtered = 0
    try:
        synthesis = get_or_create_profile_synthesis(user_id, my_profile)
        filtered_reasons: Counter = Counter()
        for row in posts:
            key = row.get("post_key")
            url = _post_url_from_key(key)
            if not url:
                continue
            try:
                r = _followup_on_post_comment_replies(driver, wait, user_id, url, key, my_profile,
                                                      synthesis, prefs, replies_remaining)
                reacted += r["reacted"]; replied += r["replied"]; replies_remaining -= r["replied"]
                leads += r.get("leads", 0)
                filtered += r.get("filtered", 0)
                filtered_reasons.update(r.get("filtered_reasons") or {})
            except Exception as e:
                if is_tab_crashed(e):
                    # The renderer died, so every later post would fail on the same dead tab and
                    # warn once each — one crash recurring into a grouped $exception (#2393). End
                    # the sweep instead; what already shipped is recorded per post.
                    raise
                log_warning("Follow-up: post failed", exc=e, user_id=user_id,
                            task_name="sweep_comment_followups")
        _log_filter_summary(filtered_reasons, filtered, user_id, task_name="sweep_comment_followups")
        return (f"Follow-ups: reacted {reacted}, replied {replied}, leads {leads}, "
                f"filtered {filtered} across {len(posts)} post(s)")
    except Exception as e:
        if is_proxy_tunnel_failure(e):
            log_warning("Follow-up sweep ended — proxy tunnel failed", exc=e, user_id=user_id,
                        task_name="sweep_comment_followups")
            return (f"Follow-ups stopped — proxy tunnel failed: reacted {reacted}, replied {replied}, "
                    f"leads {leads} before the failure")
        if not note_tab_crash(e, task_name="sweep_comment_followups", user_id=user_id):
            raise  # unchanged: any other fault still fails the task and is filed by the Celery hook
        return (f"Follow-ups stopped — browser tab crashed: reacted {reacted}, replied {replied}, "
                f"leads {leads} before the crash")
    finally:
        quit_gracefully(driver)
        release_run_lock(lock_name, lock_token)


@shared_task.task(name='cqc_lem.app.run_automation.process_comment_followups_for_url',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id', 'post_url']},
                  queue='se_engage')
def process_comment_followups_for_url(self, user_id: int, post_url: str):
    """Single-post entrypoint for the follow-up feature — run it against ONE post URL (manual/API/
    verification), independent of the ledger. Reacts to replies on our comment and answers
    questions, same as the sweep (issue #478).
    """
    if skipped := skip_browser_lane(user_id, "process_comment_followups_for_url"):
        return skipped
    return _run_single_post_followup(user_id, post_url)


def _run_single_post_followup(user_id: int, post_url: str) -> str:
    """Body of process_comment_followups_for_url, extracted for unit testing (no QueueOnce/Redis)."""
    key = None
    m = re.search(r"urn:li:(?:activity|ugcPost|share):\d+", post_url or "")
    if m:
        key = f"feedurn://{m.group(0).lower()}"
    if not key:
        return "No activity URN in the given URL"
    lock_name = f"sweep_comment_followups:{user_id}"
    lock_token = acquire_run_lock(lock_name, ttl_seconds=1800)
    if lock_token is None:
        return "Skipped — another follow-up run in progress"
    prefs = get_engagement_preferences(user_id)
    replies_remaining = max(0, _MAX_FOLLOWUP_REPLIES_PER_DAY - count_followup_replies_today(user_id))
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, _email, my_profile = get_current_profile(user_id=user_id,
                                                               session_name="Comment Follow-up (single)",
                                                               needs_images=True)
    except Exception as e:
        log_error("Error starting single follow-up", exc=e, user_id=user_id,
                  task_name="process_comment_followups_for_url")
        release_run_lock(lock_name, lock_token)
        return f"Failed: {e}"
    try:
        synthesis = get_or_create_profile_synthesis(user_id, my_profile)
        url = _post_url_from_key(key)
        r = _followup_on_post_comment_replies(driver, wait, user_id, url, key, my_profile,
                                              synthesis, prefs, replies_remaining)
        _log_filter_summary(Counter(r.get("filtered_reasons") or {}), r.get("filtered", 0), user_id,
                            task_name="process_comment_followups_for_url")
        return (f"Follow-up on {url}: reacted {r['reacted']}, replied {r['replied']}, "
                f"leads {r.get('leads', 0)}, filtered {r.get('filtered', 0)}")
    finally:
        quit_gracefully(driver)
        release_run_lock(lock_name, lock_token)


def _scrape_activity_comment_urns(driver, wait, my_profile) -> dict:
    """Map {normalized comment text -> post URL} from the user's own recent-activity/comments page.
    Each activity card holds the post's /feed/update/ permalink plus the comment we left, so we can
    recover the navigable URN for comments the ledger only has a hash for. Best-effort; validated on
    a supervised run (issue #478).
    """
    mapping = {}
    path = urlparse(str(my_profile.profile_url)).path.rstrip("/")
    if not path:
        return mapping
    driver.get(f"https://www.linkedin.com{path}/recent-activity/comments/")
    time.sleep(random.uniform(3, 5))
    for _ in range(8):
        driver.execute_script("window.scrollBy(0, 1400);")
        time.sleep(random.uniform(1.5, 2.5))
    for box in driver.find_elements(By.CSS_SELECTOR, _FEED_POST_TEXT_SEL):
        try:
            text = (box.text or "").strip()
            if len(text) < 15:
                continue
            card = _card_for_textbox(driver, box) or box
            url = _post_permalink_from_card(card)
            if not url:
                urn = _feed_post_urn_from_card(card, driver=driver)
                url = f"https://www.linkedin.com/feed/update/{urn}/" if urn else None
            if url:
                mapping[_normalize_post_text(text)[:200]] = url
        except Exception:
            continue
    return mapping


@shared_task.task(name='cqc_lem.app.run_automation.reconcile_recent_comment_urns',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id']},
                  queue='se_engage')
def reconcile_recent_comment_urns(self, user_id: int, days: int = _FOLLOWUP_WINDOW_DAYS):
    """Backfill: recover navigable URNs for recent 'feedpost://' ledger rows via the user's own
    recent-activity/comments page, so pre-#474 comments become follow-up-able. Matches each activity
    comment to a ledger row by our comment text, then upgrades the key to feedurn:// (issue #478).
    """
    if skipped := skip_browser_lane(user_id, "reconcile_recent_comment_urns"):
        return skipped
    return _run_reconcile_comment_urns(user_id, days)


def _run_reconcile_comment_urns(user_id: int, days: int = _FOLLOWUP_WINDOW_DAYS) -> str:
    """Body of reconcile_recent_comment_urns, extracted for unit testing (no QueueOnce/Redis)."""
    stale = [r for r in get_recent_commented_rows_with_text(user_id, days=days)
             if str(r.get("post_key", "")).startswith("feedpost://")]
    if not stale:
        return "No stale (feedpost://) commented posts in window"
    lock_name = f"reconcile_comment_urns:{user_id}"
    lock_token = acquire_run_lock(lock_name, ttl_seconds=1200)
    if lock_token is None:
        return "Skipped — reconcile already running"
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, _email, my_profile = get_current_profile(user_id=user_id,
                                                               session_name="Reconcile Comment URNs",
                                                               needs_images=True)
    except Exception as e:
        log_error("Error starting reconcile", exc=e, user_id=user_id, task_name="reconcile_recent_comment_urns")
        release_run_lock(lock_name, lock_token)
        return f"Failed: {e}"
    try:
        mapping = _scrape_activity_comment_urns(driver, wait, my_profile)  # {our_comment_text_norm: post_url}
        upgraded = 0
        for row in stale:
            old_key = row["post_key"]
            body = (row.get("comment_text") or "").strip()
            url = mapping.get(_normalize_post_text(body)[:200]) if body else None
            m = re.search(r"urn:li:(?:activity|ugcPost|share):\d+", url or "")
            if not m:
                continue
            new_key = f"feedurn://{m.group(0).lower()}"
            if update_commented_post_key(user_id, old_key, new_key):
                upgraded += 1
        return f"Reconciled {upgraded}/{len(stale)} stale commented-post keys"
    finally:
        quit_gracefully(driver)
        release_run_lock(lock_name, lock_token)


# --- Comment outcome tracking (issue #628) -------------------------------------------------
# LEM posted comments and never looked back. LinkedIn's May 2026 enforcement demotes
# automated-looking comments out of the default 'Most relevant' comment view — a SILENT kill that
# makes the whole commenting effort worthless while every log still says "success". This sweep
# revisits each posted comment once at T+24h and records what it actually earned: author replies,
# likes, replies in the thread, and whether it is still visible under the default sort.
_OUTCOME_MIN_AGE_HOURS = 24    # give the thread a day to earn a reply before judging it
_OUTCOME_MAX_AGE_HOURS = 168   # a sweep missed for days still records the sample (never re-checked)
_MAX_OUTCOME_CHECKS_PER_RUN = 15  # volume backstop — one post navigation each

# LinkedIn's comment sort control renders as a button carrying the CURRENT sort ("Most relevant" /
# "Most recent"). The default is 'Most relevant', which is the view the demotion signal is about.
_SORT_MOST_RELEVANT = "most relevant"
_SORT_MOST_RECENT = "most recent"

# The case fold (`_X_LOWER_TEXT` / `_X_LOWER_ARIA`) is shared with the feed sort control above:
# LinkedIn renders 'Most recent', and a literal case-sensitive match against any other casing
# silently never fires — which would leave the sort flip permanently failing and the demotion
# signal permanently NULL.
# XPath's normalize-space() is the WHOLE SUBTREE's text, so an unbounded contains() on a generic
# element also matches every ancestor wrapper up to <body> — and find_first returns the first match
# in document order, i.e. the outermost one. That element's .text is then the whole page, so the
# sort would be decided by any comment that happens to say 'most recent', and clicking it would
# never open the real control (a click on a wrapper does not activate the button inside it). Any
# locator that is not already restricted to a <button> carries this bound.
_X_SHORT_TEXT = "string-length(normalize-space()) < 40"
_COMMENT_SORT_LOCATORS = [
    # LinkedIn's SDUI uses data-testid for stable identity; prefer that over text/aria-label drift.
    # The KNOWN testid leads; the wildcard behind it requires both substrings, since a bare *='sort'
    # would also claim an unrelated sort control on the page.
    (By.CSS_SELECTOR, "[data-testid='comment-sort-dropdown']"),
    (By.CSS_SELECTOR, "button[data-testid*='sort'][data-testid*='comment']"),
    # Older / fallback: any button whose text or aria-label names the current sort.
    (By.XPATH, f"//button[contains({_X_LOWER_ARIA},'sort') and "
               f"(contains({_X_LOWER_TEXT},'{_SORT_MOST_RELEVANT}') or "
               f"contains({_X_LOWER_TEXT},'{_SORT_MOST_RECENT}'))]"),
    (By.XPATH, f"//button[{_X_LOWER_TEXT}='{_SORT_MOST_RELEVANT}' or "
               f"{_X_LOWER_TEXT}='{_SORT_MOST_RECENT}']"),
    (By.XPATH, f"//button[contains({_X_LOWER_TEXT},'{_SORT_MOST_RELEVANT}') or "
               f"contains({_X_LOWER_TEXT},'{_SORT_MOST_RECENT}')]"),
    # Some renders surface the control as a non-button interactive element (role=button) or plain
    # labeled div. The label extractor below still decides whether it really is the sort control,
    # so these stay broad — but bounded to a node whose OWN text is the label (see _X_SHORT_TEXT).
    (By.XPATH, f"//*[self::button or @role='button'][contains({_X_LOWER_ARIA},'sort')]"),
    (By.XPATH, f"//*[self::button or @role='button'][{_X_SHORT_TEXT}]"
               f"[contains({_X_LOWER_TEXT},'{_SORT_MOST_RELEVANT}') or "
               f"contains({_X_LOWER_TEXT},'{_SORT_MOST_RECENT}')]"),
    # Innermost div only: a click bubbles UP to whatever handler owns the control, so the deepest
    # labeled node is both the right label to read and the right node to click.
    (By.XPATH, f"//div[not(.//div)][{_X_SHORT_TEXT}]"
               f"[contains({_X_LOWER_TEXT},'{_SORT_MOST_RELEVANT}') or "
               f"contains({_X_LOWER_TEXT},'{_SORT_MOST_RECENT}')]"),
]


def _sort_option_locators(target: str) -> list:
    """Menu-option locators for ONE sort, compared case-insensitively against the lowercase target.
    An exact-case literal ('Most Recent') never matches LinkedIn's 'Most recent', and a sort flip
    that can never find its option makes every absent comment read as unfindable instead of
    demoted — the one reading this feature exists to produce.
    """
    target = (target or "").strip().lower()
    return [
        (By.XPATH, "//*[self::button or @role='menuitem' or @role='menuitemradio']"
                   f"[{_X_LOWER_TEXT}='{target}']"),
        (By.XPATH, f"//*[{_X_LOWER_TEXT}='{target}']"),
    ]

# A rendered comment is truncated behind '…more' until expanded, so our comment is matched on a
# truncation-proof normalized PREFIX (the #474 lesson applied to comment bodies), never full text.
_COMMENT_MATCH_PREFIX_CHARS = 60

# The reaction count sits on/next to the comment's own reactions control. Document order is what
# scopes it: our comment's control precedes the nested replies inside the same container.
_COMMENT_LIKE_COUNT_JS = (
    "const c=arguments[0];"
    "for(const el of c.querySelectorAll('button,span,a')){"
    "  const t=((el.getAttribute('aria-label')||'')+' '+(el.innerText||'')).trim();"
    "  const m=t.match(/([0-9][0-9.,]*[KMkm]?)\\s*(?:reaction|like)/i);"
    "  if(m) return m[1];"
    "}return '';")


# Reading a candidate's label costs two Selenium round-trips, and the broad tail of the chain can
# match many nodes on a busy thread. Only the first few per locator are worth checking — the same
# number the evidence scan caps at, so a locator walk and the sample describing it stay comparable.
_SORT_CANDIDATE_SCAN_CAP = SORT_CANDIDATE_SCAN_CAP

# ONE spelling of the control's name, shared by `find_first` and the evidence report that decides
# the miss's level. The escalation dedup key is (masked message + call site), so the two paths must
# say the identical thing or a drift warning and its history stop being the same problem.
_SORT_CONTROL_LABEL = "Comment sort control"

# When the sort control cannot be read on a page that DID render comments, capture the
# sort-control-like candidates so the next locator iteration has fresh evidence. The two-pass scan
# itself lives in `utilities/linkedin/sort_evidence.py` — the home feed loses its own sort control
# to the same drift (#1270) and ships the same evidence, so there is ONE implementation and two
# surfaces parameterise it. Read the invariants there; what this module supplies is the comment
# thread's shape.
#
# The scan ROOT is the main column, not the comment list: `_COMMENT_SORT_LOCATORS` search the whole
# document and the control renders ABOVE the list, so a scan scoped inside the list would be
# structurally unable to describe the very element that went missing.
#
# The anchor is the live-grounded comment one (utilities/linkedin/composer.py, validated #478).
# Comments are NOT <article> elements on SDUI, so guessing one here would leave the header pass
# unanchored on every real page. The list is also the prose container: inside the thread only a
# LABEL may match the sort keywords, because one comment reading 'sort of agree' would otherwise
# fill the cap with comment text and starve the header pass.
_COMMENT_LIST_SEL = "[data-testid*='commentList']"
_SORT_CONTROL_DIAGNOSTIC_JS = build_sort_control_scan_js(
    item_selectors=[f"{_COMMENT_LIST_SEL} [data-testid='expandable-text-box']", _COMMENT_LIST_SEL],
    prose_container=_COMMENT_LIST_SEL,
)


def _sort_from_element(el) -> str:
    """The sort an element names ('most relevant' / 'most recent'), or '' when it names neither —
    which is how a wrong-but-matching node is told apart from the real control.
    """
    try:
        text = f"{el.get_attribute('aria-label') or ''} {el.text or ''}".lower()
    except Exception:
        return ""
    if _SORT_MOST_RECENT in text:
        return _SORT_MOST_RECENT
    if _SORT_MOST_RELEVANT in text:
        return _SORT_MOST_RELEVANT
    return ""


def _diagnose_sort_control_miss(driver) -> list[dict]:
    """Candidate elements in the post's main column that look sort-control-ish, as shippable evidence.

    Called only when a rendered thread yields no readable sort control. The scan is bounded and
    read-only; it returns structured descriptors (tag, data-testid, aria-label, role, text, and the
    `reason` the pass matched) so the next locator iteration can be written against production
    evidence rather than guesses. `_report_sort_control_miss` is what ships them.
    """
    return scan_sort_control_candidates(driver, _SORT_CONTROL_DIAGNOSTIC_JS)


def _page_still_names_a_sort(candidates: list[dict]) -> bool:
    """True when the evidence scan found an element that STILL names a sort we could not resolve.

    This is the page-native cross-check that tells selector rot apart from an affordance LinkedIn
    simply did not render. Only the scan's `keyword` pass matches on sort wording; a `header` /
    `unanchored` row is "here are the short-labeled controls above the thread", which is what the
    scan reports when nothing on the page mentions sorting at all.
    """
    return any((c or {}).get("reason") == "keyword" for c in candidates or [])


def _report_sort_control_miss(driver, user_id: int, post_url: str) -> list[dict]:
    """Ship the captured DOM evidence for an unreadable comment sort control, and return it.

    This is also where the miss picks its LEVEL, which is why `_read_comment_outcome` reads the
    label with `warn_on_miss=False`: the level cannot be chosen before the evidence exists.

    The rendered thread was too weak a cross-check (#1063). Four `--comment-outcome-url` probe runs
    on posts that had warned in production (2026-08-14, threads of 1–2 comments) each returned ONE
    candidate — the post's own overflow menu, `Open control menu for post by <author>` — and nothing
    anywhere in the main column naming a sort: **LinkedIn renders no comment sort control on a short
    thread**, because there is nothing to sort. Meanwhile the same locator chain read
    'most relevant' on 21 of 22 checked readings, so it is not rotted. Warning on the absence filed
    21 `Selector miss: Comment sort control` warnings and 2 grouped `$exception`s against working
    behaviour, which is exactly what "never warn on an expected no-op" forbids. A page that still
    NAMES a sort we cannot resolve is the real drift and still warns.

    The DEBUG line #1118 added never left the worker: prod runs `LOG_LEVEL=INFO` with
    `POSTHOG_LOG_LEVEL=WARNING`, so the evidence #818 was told to iterate from was dropped at the
    handler and 20 unreadable readings in the following week produced none of it. An analytics event
    is the product that survives both filters. `post_url` rides along because re-grounding needs a
    thread to run the `--comment-outcome-url` probe against, and the sweep is the only thing that
    knows one. The candidates themselves ride the EVENT and not the log line: an aria-label names
    whoever wrote the post, and a warning is forwarded to PostHog Logs where the event's own
    bounded sample already is.

    Never raises: evidence collection must not cost the outcome reading it rode in on.
    """
    try:
        candidates = _diagnose_sort_control_miss(driver)
        emit = log_warning if _page_still_names_a_sort(candidates) else log_debug
        emit(f"Selector miss: {_SORT_CONTROL_LABEL}",
             user_id=user_id, action_type="scrape", task_name="sweep_comment_outcomes",
             post_url=post_url, candidate_count=len(candidates))
        track_selector_evidence("comment_sort_control", candidates, user_id=user_id,
                                post_url=post_url, task_name="sweep_comment_outcomes")
        return candidates
    except Exception as e:
        log_debug(f"Could not capture sort-control evidence: {e}", user_id=user_id,
                  action_type="scrape", task_name="sweep_comment_outcomes")
        return []


def _find_comment_sort_control(driver, wait, *, warn_on_miss: bool = True):
    """The comment sort control, preferring a candidate whose own label actually reads as a sort.

    find_first hands back the first match of the first locator that yields ANY element — it never
    looks at what it found. One unrelated 'sort' button matched by a broad fallback would therefore
    be returned forever, read as unreadable, and never warn ('Selector miss' only fires on a TOTAL
    miss), which is exactly the starved denominator #818 is about. Walking the chain here lets such
    a node fall through to a locator that names the real sort. Some renders label the control only
    inside its popup, so an unvalidated candidate is still returned when nothing in the chain parses
    — that is the pre-existing behaviour, and the click path in `_switch_comment_sort` needs it.

    `warn_on_miss` is the caller's page-native cross-check. `_read_comment_outcome` passes False and
    grades the miss itself from the evidence scan (#1117) — a rendered thread was not enough, since
    LinkedIn renders no sort control on a short one. The retries still run; only the level changes.
    """
    fallback = None
    for locator in _COMMENT_SORT_LOCATORS:
        try:
            els = driver.find_elements(*locator)[:_SORT_CANDIDATE_SCAN_CAP]
        except Exception:
            continue
        for el in els:
            if _sort_from_element(el):
                return el
            if fallback is None:
                fallback = el
    if fallback is not None:
        return fallback
    # Nothing at all yet: fall back to find_first for its wait/retry, and for the Selector-miss line
    # at whatever level `warn_on_miss` asked for.
    return find_first(driver, wait, _COMMENT_SORT_LOCATORS, _SORT_CONTROL_LABEL, required=False,
                      warn_on_miss=warn_on_miss)


def _comment_sort_label(driver, wait, *, warn_on_miss: bool = True) -> str:
    """The comment sort currently applied, lowercased ('most relevant' / 'most recent'), or '' when
    the control isn't present. '' is load-bearing: without knowing the sort we cannot say whether an
    absent comment was demoted, so the visibility reading stays NULL rather than guessing.
    """
    try:
        btn = _find_comment_sort_control(driver, wait, warn_on_miss=warn_on_miss)
    except Exception:
        return ""
    return _sort_from_element(btn) if btn is not None else ""


def _switch_comment_sort(driver, wait, target: str = _SORT_MOST_RECENT) -> bool:
    """Best-effort flip of the comment sort. True only when the control afterwards reports `target`
    — an unverified flip would let 'not found here' be read as a demotion when the sort never
    actually changed.
    """
    try:
        btn = _find_comment_sort_control(driver, wait)
        if btn is None:
            return False
        driver.execute_script("arguments[0].click();", btn)
        time.sleep(random.uniform(1, 2))
        opt = find_first(driver, wait, _sort_option_locators(target), f"{target} sort option",
                         required=False)
        if opt is None:
            return False
        driver.execute_script("arguments[0].click();", opt)
        time.sleep(random.uniform(2, 3.5))
        return _comment_sort_label(driver, wait) == target
    except Exception as e:
        log_warning("Comment sort switch failed", exc=e, action_type="scrape")
        return False


def _comment_text_matches(rendered: str, logged: str) -> bool:
    """True when a rendered comment box is the comment we logged. Compares truncation-proof
    normalized prefixes in BOTH directions, so a '…more'-collapsed render still matches the full
    text we stored. Empty on either side never matches — two blank reads must not collide.
    """
    a = _norm_prefix(rendered, _COMMENT_MATCH_PREFIX_CHARS)
    b = _norm_prefix(logged, _COMMENT_MATCH_PREFIX_CHARS)
    if not a or not b:
        return False
    return a.startswith(b) or b.startswith(a)


def _find_our_comment(items: list, our_slug: str, comment_text: str):
    """Our comment's container within a rendered thread, or None.

    Falls back to the single container authored by us when the text doesn't match: the
    commented_posts ledger makes our automated commenting at-most-once per post, so one comment of
    ours on the post IS this comment even when an @mention or emoji re-render broke the prefix
    match. With several of ours present (a manual comment, a reply) the text has to decide.
    """
    if not our_slug:
        return None
    ours = [(tb, cont) for (tb, cont, author) in items if _href_is_profile(author, our_slug)]
    if not ours:
        return None
    for tb, cont in ours:
        try:
            text = tb.text or ""
        except Exception:
            continue
        if _comment_text_matches(text, comment_text):
            return cont
    return ours[0][1] if len(ours) == 1 else None


def _comment_like_count(driver, container) -> int:
    """Reactions on one comment (0 when none/unreadable)."""
    try:
        return _parse_count(driver.execute_script(_COMMENT_LIKE_COUNT_JS, container) or "")
    except Exception:
        return 0


_LEFT_JS = "return arguments[0].getBoundingClientRect().left;"


def _replies_to_comment(driver, ours: list, items: list, our_slug: str = "",
                        siblings: bool = False) -> list:
    """Return [(container, author_href)] replying to any container in `ours`, once each (#2621).

    A reply is to our comment when it is (a) DOM-nested under ours, (b) with
    `siblings`, rendered AFTER ours and indented deeper than it until the next comment at ours' own
    level (LinkedIn renders replies as siblings, 79369696), or (c) its body @mentions us.

    `siblings` is opt-in: only the read-only outcome reader takes it. The follow-up sweep acts on
    what it finds, so it keeps nested + @mention.
    """
    out: list = []
    seen: list = []

    def take(cont, author) -> None:
        if cont not in seen:
            seen.append(cont)
            out.append((cont, author or ""))

    for _tb, cont, author in items:
        if cont in ours:
            continue
        for o in ours:
            try:
                nested = driver.execute_script(
                    "return arguments[0]!==arguments[1] && arguments[0].contains(arguments[1]);", o, cont)
            except Exception:
                continue
            if nested:
                take(cont, author)
                break
    if siblings:
        for o in ours:
            try:
                base = driver.execute_script(_LEFT_JS, o)
            except Exception:
                continue
            if base is None:
                continue
            after = False
            for _tb, cont, author in items:
                if cont == o:
                    after = True
                    continue
                if not after:
                    continue
                try:
                    left = driver.execute_script(_LEFT_JS, cont)
                except Exception:
                    break
                if left is None or left <= base:
                    break  # the next comment at ours' own level: the thread ended
                take(cont, author)
    if our_slug:
        for tb, cont, author in items:
            if cont in ours:
                continue
            try:
                mentions = bool(tb.find_elements(By.CSS_SELECTOR, f"a[href*='/in/{our_slug}']"))
            except Exception:
                mentions = False
            if mentions:
                take(cont, author)
    return out


def _thread_replies(driver, our_cont, items: list, our_slug: str = "", v2: bool = False) -> list:
    """Replies to ONE comment for the outcome reader.

    v1 (default) is nested-only, exactly as it shipped; v2 (`COMMENT_OUTCOME_READER_V2`) adds
    sibling-after-ours and @mention.
    """
    return _replies_to_comment(driver, [our_cont], items, our_slug if v2 else "", siblings=v2)


_ACTOR_HREF_JS = (
    "const root=document.querySelector('main')||document.body;"
    "for(const a of root.querySelectorAll(\"a[href*='/in/'], a[href*='/company/']\")){"
    "  if(a.closest(\"[data-testid*='commentList']\")) continue;"
    "  return (a.href||'').split('?')[0];"
    "}return '';")


def _actor_slug(href: str) -> str:
    """Slug of a profile (/in/) or company page (/company/) href, lowercased; '' for neither."""
    m = re.search(r"/(?:in|company)/([^/?#]+)", href or "")
    return m.group(1).lower() if m else ""


def _post_author_href(driver) -> str:
    """The post author's /in/ or /company/ href on a permalink page.

    It is the first actor link under <main> in document order. The post card header precedes the
    thread, so it wins without relying on the `commentList` test id (gone from today's SDUI, which
    let a commenter win); that skip is kept for the generation that still serves it.
    """
    try:
        return driver.execute_script(_ACTOR_HREF_JS) or ""
    except Exception:
        return ""


def comment_outcome_reader_v2() -> bool:
    """Whether `COMMENT_OUTCOME_READER_V2` is on (default OFF until the owner's live validation).

    On: the sibling-aware reader runs and its rows carry `reader_version=2`; off keeps the v1 reading.
    """
    return (os.environ.get("COMMENT_OUTCOME_READER_V2") or "").strip().lower() in ("1", "true", "yes", "on")


# Skip reasons for a comment-outcome read that could not find our comment (issue #2032). Stable
# strings: `docs/content-quality-telemetry.md` groups by them, and the demotion verdict excludes
# whichever of them means "we could not look".
OUTCOME_SKIP_POST_UNAVAILABLE = "post-unavailable"
OUTCOME_SKIP_COMMENT_REMOVED = "comment-removed"
OUTCOME_SKIP_UNREADABLE = "unreadable"


def _comment_outcome_skip_reason(driver, items: list) -> str:
    """WHY our comment was not found — asked of the PAGE, not inferred from the reader (issue #2032).

    It used to be `"post-unavailable" if not items else "comment-not-found"`: a claim about the post
    derived entirely from the reader's own empty result. That is the #1013 zero-walk anti-pattern,
    and it was wrong at scale — 39 of 96 outcome rows were discarded, 23 of them as
    `post-unavailable` on pages where our comment demonstrably existed, because the comment readers
    had gone blind (#2020). Those 39 rows are the denominator of the author-reply rate, so the one
    metric this sweep exists to produce was computed on a corpus 41% of which had been thrown away
    for a reason nobody had checked.

    Three answers, and the middle one is the only one that means what the old string claimed:

    * `unreadable` — the walk found nothing AND the page's own social bar says there are comments.
      We could not look; the row is excluded from the demotion denominator, not counted against us.
    * `post-unavailable` — nothing rendered and the page agrees there is nothing: deleted, gated, or
      an auth wall.
    * `comment-removed` — the thread rendered other people's comments and ours is not among them,
      which is the only reading that is genuinely about OUR comment.
    """
    if items:
        return OUTCOME_SKIP_COMMENT_REMOVED
    rendered = _rendered_comment_count(_main_text(driver))
    if rendered is None or rendered > 0:
        # The page says there ARE comments (or could not be read at all) while the walk saw none —
        # we cannot attribute this to the post or to our comment, so it grounds neither.
        return OUTCOME_SKIP_UNREADABLE
    return OUTCOME_SKIP_POST_UNAVAILABLE


def _read_comment_outcome(driver, wait, user_id: int, post_url: str, our_slug: str,
                          comment_text: str) -> dict:
    """Revisit ONE post and read what our comment there actually earned (issue #628).

    Returns the kwargs `record_comment_outcome` takes. A post or comment we cannot find is a
    graceful SKIP with a reason (deleted, private, removed) — never a fabricated zero, which would
    drag the reply rate down with data we never observed.
    """
    outcome = {"status": "checked", "skip_reason": None, "author_replied": False,
               "reply_count": 0, "like_count": 0, "visible_most_relevant": None,
               "our_reply_sent": False}
    # Stamped up front so a SKIPPED v2 attempt is a v2 row, not an unread v1 one the backfill would
    # select again forever (#2663).
    if comment_outcome_reader_v2():
        outcome["reader_version"] = 2
    driver.get(post_url)
    time.sleep(random.uniform(2.5, 4))
    _load_comment_thread(driver)

    items = _comment_items(driver)
    # Read the label SILENTLY: what the miss means is decided further down, by the evidence scan, and
    # a level cannot be picked before the evidence exists. A rendered thread was the cross-check
    # (#1063) and it was too weak — LinkedIn renders no sort control on a short thread, so a normal
    # 1-comment revisit warned. `_report_sort_control_miss` owns the warning now (#1117).
    sort_label = _comment_sort_label(driver, wait, warn_on_miss=False)
    ours = _find_our_comment(items, our_slug, comment_text)
    # A rendered thread with an unreadable sort control is the #818 starvation signal — captured
    # HERE, before the skip below returns, because whether we found OUR comment says nothing about
    # whether the page rendered a sort control, and gating the evidence on it threw away most of the
    # readings that had any (#1117). This call is also the miss's ONLY log line, and its scan is the
    # only thing that can tell an absent affordance from selector rot — which the reading below then
    # needs, so it runs before the visibility decision, not after it.
    no_sort_offered = False
    if items and not sort_label:
        evidence = _report_sort_control_miss(driver, user_id, post_url)
        # A BLIND scan is not evidence of an absent affordance. `scan_sort_control_candidates`
        # returns [] both for "nothing describable on the page" and for "the read itself failed",
        # deliberately not telling them apart, and `_report_sort_control_miss` returns [] from its
        # own except path too — so an `execute_script` fault would otherwise read as "LinkedIn
        # offered no ordering" and record a healthy 1. That is "we couldn't tell" filed as "fine",
        # which is the one thing this three-valued column exists to prevent. A page that rendered
        # comments at all has header controls to describe, so [] here is the abnormal case: it stays
        # NULL. The LEVEL decision below is unaffected — evidence we do not have never warns.
        no_sort_offered = bool(evidence) and not _page_still_names_a_sort(evidence)

    visible = None
    if ours is not None:
        # Only the DEFAULT sort answers the question this feature exists to ask — or the absence of
        # any sort at all, which answers it the same way (#1117, owner decision 2B): on a thread
        # LinkedIn offered no ordering for, every comment is shown and there is nothing to be
        # demoted within, so a comment we FOUND is visible. Gated on a scan that described the page
        # and named no sort in it, so it never fires on a page still NAMING a control we cannot
        # reach, nor on a capture that saw nothing; NULL there is the starved denominator #818 is
        # about, and the only way this inference can be wrong is to UNDER-report demotion, which
        # softens the commenting hold rather than falsely tripping it.
        visible = True if sort_label == _SORT_MOST_RELEVANT or no_sort_offered else None
    elif sort_label == _SORT_MOST_RELEVANT and _switch_comment_sort(driver, wait, _SORT_MOST_RECENT):
        _load_comment_thread(driver)
        items = _comment_items(driver)
        ours = _find_our_comment(items, our_slug, comment_text)
        # Present under 'Most recent' but absent from 'Most relevant' IS the demotion signal.
        visible = False if ours is not None else None

    outcome["visible_most_relevant"] = visible
    if ours is None:
        outcome["status"] = "skipped"
        outcome["skip_reason"] = _comment_outcome_skip_reason(driver, items)
        # DEBUG: the comment above already calls a `post-unavailable` skip working behaviour, and
        # the caller writes the skip as a durable comment_outcomes row — that is the record.
        log_debug(f"Comment outcome skipped ({outcome['skip_reason']}) on {post_url}",
                  user_id=user_id, action_type="scrape", task_name="sweep_comment_outcomes")
        return outcome

    v2 = comment_outcome_reader_v2()
    replies = _thread_replies(driver, ours, items, our_slug, v2=v2)
    author_href = _post_author_href(driver)
    author_slug = _actor_slug(author_href) if v2 else profile_slug(author_href)
    outcome["like_count"] = _comment_like_count(driver, ours)
    outcome["reply_count"] = sum(1 for _c, a in replies if not _href_is_profile(a, our_slug))
    outcome["our_reply_sent"] = any(_href_is_profile(a, our_slug) for _c, a in replies)
    outcome["author_replied"] = bool(author_slug) and any(
        (_actor_slug(a) if v2 else profile_slug(a)) == author_slug
        for _c, a in replies if not _href_is_profile(a, our_slug))
    if v2:
        outcome["reader_version"] = 2
    if outcome["author_replied"]:
        outcome["_author_slug"] = author_slug  # popped by the sweep before the row is written
    return outcome


@shared_task.task(name='cqc_lem.app.run_automation.sweep_comment_outcomes',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id']},
                  queue='se_engage')
def sweep_comment_outcomes(self, user_id: int):
    """Revisit comments we posted ~24h ago and record what each one earned — author replies, likes,
    thread replies, and whether it is still visible under LinkedIn's default 'Most relevant' sort
    (issue #628). Read-only on LinkedIn: it navigates and reads, it never comments or reacts.
    """
    if skipped := skip_browser_lane(user_id, "sweep_comment_outcomes"):
        return skipped
    return _run_comment_outcomes_sweep(user_id)


def check_outcome_reader_disagreement(user_id: int) -> int:
    """Daily tripwire (#2663): the follow-up sweep saw replies on a post whose latest v2 outcome says 0.

    DB-only, no browser. A no-op while `COMMENT_OUTCOME_READER_V2` is off (v1 zeros are unscored).
    Logs ONE warning per user and emits `outcome_reader_disagreement`; returns the disagreement count.
    """
    if not comment_outcome_reader_v2():
        return 0
    found = get_reader_disagreements(user_id)
    bad = int(found.get("disagreeing_posts") or 0)
    if bad <= 0:
        return 0
    log_warning("Comment outcome reader disagrees with the follow-up sweep: replies seen, reader read none",
                user_id=user_id, task_name="check_outcome_reader_disagreement")
    track_outcome_reader_disagreement(user_id, bad, int(found.get("followup_posts") or 0))
    return bad


def _run_comment_outcomes_sweep(user_id: int) -> str:
    """Body of sweep_comment_outcomes, extracted so it is unit-testable without the QueueOnce/Redis
    task wrapper.
    """
    targets = get_comment_outcome_targets(user_id, min_age_hours=_OUTCOME_MIN_AGE_HOURS,
                                          max_age_hours=_OUTCOME_MAX_AGE_HOURS,
                                          limit=_MAX_OUTCOME_CHECKS_PER_RUN)
    # v2 backfill (#2663): spare capacity in this run's cap re-reads v1-only comments, known
    # positives first. New comments always take the slots first; the cap is shared, never exceeded.
    spare = _MAX_OUTCOME_CHECKS_PER_RUN - len(targets)
    if spare > 0 and comment_outcome_reader_v2():
        targets = targets + get_comment_outcome_backfill_targets(
            user_id, min_age_hours=_OUTCOME_MIN_AGE_HOURS,
            max_age_hours=_OUTCOME_MAX_AGE_HOURS, limit=spare)
    if not targets:
        return "No comments due an outcome check"
    lock_name = f"sweep_comment_outcomes:{user_id}"
    lock_token = acquire_run_lock(lock_name, ttl_seconds=1800)
    if lock_token is None:
        return "Skipped — another outcome sweep in progress"
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, _email, my_profile = get_current_profile(user_id=user_id,
                                                              session_name="Comment Outcomes",
                                                              needs_images=True)
    except LinkedInRateLimited as e:
        log_warning("Comment outcome sweep skipped — rate-limited", exc=e, user_id=user_id,
                    task_name="sweep_comment_outcomes")
        release_run_lock(lock_name, lock_token)
        return "Skipped — rate limited"
    except Exception as e:
        # A tab that crashed on the first login navigation was already warned about by
        # `get_current_profile`; this wrapper only notes it, as the follow-up sweep does (#2393).
        if is_login_timeout(e):
            # `login_to_linkedin` already warned where the login form never rendered; an ERROR here
            # files a second ungrouped `$exception`, and the next beat retries (#2898).
            log_debug("Comment outcome sweep skipped — LinkedIn login did not complete",
                      user_id=user_id, task_name="sweep_comment_outcomes")
        elif not note_tab_crash(e, task_name="sweep_comment_outcomes", crash_logged_upstream=True,
                                user_id=user_id):
            log_error("Error starting comment outcome sweep", exc=e, user_id=user_id,
                      task_name="sweep_comment_outcomes")
        release_run_lock(lock_name, lock_token)
        return f"Failed to start comment outcome sweep: {e}"
    checked = skipped = 0
    try:
        our_slug = profile_slug(str(my_profile.profile_url))
        if not our_slug:
            log_warning("Comment outcomes: no profile slug — cannot identify our own comments",
                        user_id=user_id, task_name="sweep_comment_outcomes")
            return "Skipped — no profile slug"
        for row in targets:
            key = row.get("post_url")
            url = _post_url_from_key(key)
            if not url:
                continue
            try:
                outcome = _read_comment_outcome(driver, wait, user_id, url, our_slug,
                                                row.get("message") or "")
            except Exception as e:
                if is_tab_crashed(e):
                    # Same as the follow-up sweep: every later post would fail on the dead tab and
                    # warn once each, recurring into a grouped $exception. End the sweep instead.
                    raise
                log_warning("Comment outcome check failed", exc=e, user_id=user_id,
                            task_name="sweep_comment_outcomes")
                continue
            author_slug = outcome.pop("_author_slug", None)
            record_comment_outcome(user_id, row.get("log_id"), post_key=key, **outcome)
            if author_slug:
                # Outcome tracking (#2658 P4): the post author answered our comment — one event per
                # comment (log id), from the read just made; no extra navigation, nothing sent.
                record_lead_reply_event(user_id, "comment", f"comment:{row.get('log_id')}",
                                        person_profile_url=f"https://www.linkedin.com/in/{author_slug}/")
            track_comment_outcome(user_id, row.get("log_id"), outcome, post_key=key)
            if outcome["status"] == "skipped":
                skipped += 1
            else:
                checked += 1
            time.sleep(random.uniform(4, 9))  # human pacing between post visits
        return f"Comment outcomes: checked {checked}, skipped {skipped} of {len(targets)} comment(s)"
    except Exception as e:
        if not note_tab_crash(e, task_name="sweep_comment_outcomes", user_id=user_id):
            raise
        return (f"Comment outcomes stopped — browser tab crashed: checked {checked}, "
                f"skipped {skipped} of {len(targets)} comment(s)")
    finally:
        quit_gracefully(driver)
        release_run_lock(lock_name, lock_token)


@shared_task.task(name='cqc_lem.app.run_automation.automate_reply_commenting',
                  bind=True, base=QueueOnce,
                  once={'graceful': True, 'unlock_before_run': True, 'keys': ['user_id', 'post_id']},
                  queue='se_engage')
def automate_reply_commenting(self, user_id: int, post_id: int, loop_for_duration: int = 60, future_forward=0):
    """Reply to recent comments left on a single post. Retained for the manual/API trigger and
    back-compat; the default post-publish path now uses sweep_reply_comments (event/scheduled mode).
    429-safe: a rate-limited session returns cleanly instead of dying before the re-queue.
    """
    if skipped := skip_browser_lane(user_id, "automate_reply_commenting"):
        return skipped
    try:
        # needs_images=True — the fastboot exemption noted at the top of this module (#2020).
        driver, wait, user_email, my_profile = get_current_profile(user_id=user_id,
                                                                   session_name="Reply to Comments",
                                                                   needs_images=True)
    except LinkedInRateLimited as e:
        log_warning("Reply commenting skipped — LinkedIn rate-limited", exc=e, user_id=user_id,
                    task_name="automate_reply_commenting")
        return "Skipped — rate limited"
    except Exception as e:
        log_error("Error while getting profile for reply commenting", exc=e, user_id=user_id, task_name="automate_reply_commenting")
        return f"Failed to start reply commenting: {e}"

    try:

        start_time = datetime.now()

        # Stable VOICE synthesis reused across every reply in this run (voice source, not the raw JSON).
        profile_synthesis = get_or_create_profile_synthesis(user_id, my_profile)

        result = _reply_to_comments_on_open_post(driver, wait, user_id, post_id, my_profile,
                                                 profile_synthesis)["summary"]

        # Re-schedule the task in the queue for the future
        if loop_for_duration:
            elapsed_time = datetime.now() - start_time

            # If the loop for duration is more than 30 minutes, increase future forward timeby 5 minutes
            if loop_for_duration > (60 * 30):
                future_forward += 1

            # Future forward is an index. Use it to get the number of seconds to go forward
            future_forward_times = [0, 60 * 5, 60 * 10, 60 * 15, 60 * 30, 60 * 60]

            # Cap the future_forward to the length of the future_forward_times list
            if future_forward > len(future_forward_times) - 1:
                future_forward = len(future_forward_times) - 1

            future_forward_time = future_forward_times[future_forward]

            new_loop_for_duration = round(loop_for_duration - elapsed_time.total_seconds() - future_forward_time)
            frame = inspect.currentframe()
            current_function_name = frame.f_code.co_name
            args, _, _, values = inspect.getargvalues(frame)
            kwargs = {arg: values[arg] for arg in args}
            # myprint(f"{current_function_name} parameters: {kwargs}")

            if new_loop_for_duration < 0:
                # DEBUG on both branches: this is the re-queue loop's own bookkeeping, and the
                # duration running out IS its exit condition.
                log_debug(f"Loop duration reached. Stopping {current_function_name} task...")
            else:
                # Change the value of the loop_for_duration and future_forward parameters
                kwargs['loop_for_duration'] = new_loop_for_duration
                kwargs['future_forward'] = future_forward
                # Add our function call back to the task queue
                log_debug(
                    f"Adding {current_function_name} back to queue for {future_forward_time} seconds in the future...")
                # Remove 'self' from kwargs if it exists
                if 'self' in kwargs:
                    del kwargs['self']

                # Call self again in the future
                globals()[current_function_name].apply_async(kwargs=kwargs, countdown=future_forward_time)
    except Exception as e:
        log_error("Error while replying to comments", exc=e, user_id=user_id, post_id=post_id, task_name="automate_reply_commenting")
        result = f"Error while replying to comments: {e}"
    finally:
        quit_gracefully(driver)

    return result


def _cached_profile_is_fresh(user_id: int) -> bool:
    """True when the user's cached profile is inside the getter's freshness window. Any read fault
    is False: an unreadable cache never suppresses a refresh."""
    try:
        return bool(get_linked_in_profile_by_user_id(user_id))
    except Exception as e:
        log_debug("Could not read the profile cache; refreshing", exc=e, user_id=user_id,
                  task_name="update_stale_profile")
        return False


@shared_task.task(name='cqc_lem.app.run_automation.update_stale_profile',
                  bind=True, base=QueueOnce, once={'graceful': True}, reject_on_worker_lost=True,
                  rate_limit='1/m', queue='se_outreach')
def update_stale_profile(self, user_id: int, force_refresh: bool = False):
    """Re-scrape the user's OWN LinkedIn profile and refresh the voice synthesis distilled from it.

    The scrape is a side effect of `get_current_profile`; the session is closed immediately because
    nothing else here needs a browser, and a Selenium slot held past its use is one an engagement
    lane wanted. A login failure returns a message string rather than raising, so one user's broken
    session shows up in that task's result instead of as a worker exception.

    `force_refresh` is what makes this task an ON-DEMAND refresh (issue #1076) rather than a daily
    sweep: without it a profile cached within the last day is simply read back, which is right for
    the beat and wrong for a user who edited their profile a minute ago and pressed the button. It
    also splits the `QueueOnce` key, so a manual refresh is deduped against other manual refreshes
    and never swallowed by an in-flight sweep.

    The synthesis refresh is best-effort and never fails a scrape that already succeeded.
    """
    if skipped := skip_browser_lane(user_id, "update_stale_profile"):
        return skipped
    if not force_refresh and _cached_profile_is_fresh(user_id):
        # The getter reads a row past its freshness window as absent, so a hit means a scrape
        # would only log in and read the cache back — a session for nothing (#3032).
        log_debug("Profile cache is fresh — not opening a browser", user_id=user_id,
                  task_name="update_stale_profile")
        return "Profile already fresh"
    log_info(f"Updating Stale Profile. User ID: {user_id}")
    try:
        driver, wait, user_email, my_profile = get_current_profile(
            user_id=user_id, session_name="Update Stale Profile", force_refresh=force_refresh,
            user_started=force_refresh)  # only the SPA refresh button sets force_refresh (#2628)
    except LinkedInRateLimited as e:
        # A known, self-clearing back-off (429 breaker, manual pause, or this account's own
        # challenge-unsolvable cooldown per issue #1920) — not a fresh failure, so WARNING rather
        # than the ERROR the generic except below gives. Every sibling task already treats this the
        # same way (`process_user_followups`, `automate_reply_commenting`, …); this task was
        # missing the catch, so every breaker trip during the daily sweep filed its own
        # error-tracking occurrence instead of being recognized as an expected skip (issue #1946).
        log_warning("Profile refresh skipped — LinkedIn rate-limited or cooling down", exc=e,
                    user_id=user_id, task_name="update_stale_profile")
        return f"Skipped — rate limited: {e}"
    except TimeoutException as e:
        # Login selector miss (e.g. an unrecognized challenge page, #1908). `get_current_profile`
        # already warns where it happens (#1919); re-reporting here would file the SAME event
        # under a second fingerprint, so DEBUG (same as `process_user_followups`, #2863).
        log_debug("Profile refresh could not start — login selector never resolved", exc=e,
                  user_id=user_id, task_name="update_stale_profile")
        return f"Failed to update profile: {e}"
    except Exception as e:
        if is_proxy_tunnel_failure(e):
            # The proxy could not carry the navigation (#2587, #2988): transient, nothing reached
            # LinkedIn, so one escalating warning rather than a `$exception` per occurrence.
            log_warning("Profile refresh skipped — proxy failed", exc=e, user_id=user_id,
                        task_name="update_stale_profile")
        else:
            log_error("Error while updating stale profile", exc=e, user_id=user_id,
                      task_name="update_stale_profile")
        return f"Failed to update profile: {e}"
    quit_gracefully(driver)
    # A fresh scrape should yield a fresh voice synthesis — regenerate it now so the cached brief never
    # lags the profile it was distilled from. Best-effort: never fail the refresh over this.
    if my_profile is not None:
        try:
            synthesis = synthesize_profile(my_profile)
            if synthesis:
                set_profile_synthesis(user_id, synthesis)
        except Exception as e:
            log_warning("Could not refresh profile synthesis after scrape", exc=e, user_id=user_id,
                        task_name="update_stale_profile")
        # Issue #1075: a forced refresh is exactly when skill reordering happens. Record any change
        # and open the re-index window so the next posts/comments echo the new top-5 skills.
        try:
            record_profile_skills_change(user_id, my_profile)
        except Exception as e:
            log_debug("Could not record profile-skills change after refresh", exc=e, user_id=user_id,
                      task_name="update_stale_profile")
    return "Profile Updated Successfully"


def _animated_loop_for(user_id: int, post_id: int, image_url: Optional[str]) -> Optional[str]:
    """The animated loop to publish in place of the still, or None to publish as before.

    Only when `ANIMATED_POST_ENABLED` is on for this user AND a loop is stored beside the post's
    CURRENT still (docs/animated-posts.md) — the loop is named off the still, so a replaced image
    has none. Never raises: a loop is an enhancement and must never cost the post.
    """
    if not image_url:
        return None
    try:
        from cqc_lem.utilities.animated_loop import animated_post_enabled
        from cqc_lem.utilities.post_image import post_loop_abs_path
        if not animated_post_enabled(user_id):
            return None
        return post_loop_abs_path(image_url)
    except Exception as e:
        log_warning("Could not look up the post's animated loop — publishing the still", exc=e,
                    user_id=user_id, post_id=post_id, action_type="post")
        return None


def _affiliate_disclosure_gate(user_id: int, post_id: int, content: str,
                               first_comment_links: Optional[list] = None) -> Optional[str]:
    """Refuse to publish affiliate promotion that carries no FTC disclosure (issue #737).

    Returns None when the post may publish, or the task's return string when it may not. A blocked
    post is flagged ERROR rather than dropped: it is the author's own material and a human has to
    decide whether to add the disclosure or remove the link — silently publishing an undisclosed
    paid endorsement is the one outcome that is not available.

    Non-affiliate posts (virtually all of them) never touch a disclosure requirement, and any
    unexpected failure here publishes: this is a compliance check on a rare shape of post, not a new
    way for the whole posting path to break.
    """
    try:
        from cqc_lem.utilities.marketing.affiliate import disclosure_report
        graded = "\n".join([content or "", *(first_comment_links or [])])
        report = disclosure_report(graded, user_id=user_id)
    except Exception as e:
        log_warning("Affiliate disclosure check failed — publishing", exc=e,
                    user_id=user_id, post_id=post_id)
        return None
    if report.get("ok"):
        return None

    reason = report.get("reason")
    message = ("Post carries your referral link but no FTC affiliate disclosure — add the "
               "disclosure or remove the link, then re-approve."
               if reason == "missing_ftc_disclosure" else
               "Post carries a referral link but this deployment has no affiliate disclosure "
               "configured (AFFILIATE_DISCLOSURE_TEXT).")
    update_db_post_status(post_id, PostStatus.ERROR)
    log_error(f"Post blocked: {reason}", user_id=user_id, post_id=post_id, action_type="post")
    insert_new_log(user_id=user_id, action_type=LogActionType.POST, result=LogResultType.FAILURE,
                   post_id=post_id, message=message)
    try:
        from cqc_lem.utilities.observability import AFFILIATE_DISCLOSURE_BLOCKED, track_affiliate_event
        track_affiliate_event(AFFILIATE_DISCLOSURE_BLOCKED, user_id=user_id, post_id=post_id,
                              reason=reason)
    except Exception as e:
        log_warning("Could not track affiliate disclosure block", exc=e, user_id=user_id)
    return f"Post {post_id} flagged 'error' — {reason}"


def _curated_context(user_id: int, post_id: int) -> Optional[dict]:
    """The curated-source context of this post, or None for an ordinary post.

    An UNREADABLE context is treated as an ordinary post, logged: the curated gate's fail-closed
    half is upstream, where a curated draft is never auto-approved, so a post reaching here was
    approved by a human or is not curated at all.
    """
    context = get_post_curated_context(post_id)
    if context and context.get("unreadable"):
        log_warning("Could not read whether this post is curated — publishing it as an ordinary "
                    "post", user_id=user_id, post_id=post_id, task_name="post_to_linkedin")
        return None
    return context


@shared_task.task(name='cqc_lem.app.run_automation.post_to_linkedin',
                  bind=True, base=QueueOnce, once={'graceful': True, 'keys': ['post_id']}, reject_on_worker_lost=True,
                  rate_limit='2/m')
def post_to_linkedin(self, user_id: int, post_id: int):
    """Posts to LinkedIn using the LinkedIn API - https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin#creating-a-share-on-linkedin"""
    task_id = f"{self.request.id}-{user_id}-{post_id}"
    log_info(f"Post To LinkedIn | Task ID: {task_id}")

    # Skip if already posted — prevents duplicate posts when the task is re-queued
    if get_post_status(post_id) == PostStatus.POSTED.value:
        # DEBUG: this guard exists BECAUSE the task is re-queued, so tripping it is the guard
        # working. The comment above says as much.
        log_debug(f"Post {post_id} already posted. Skipping duplicate execution.")
        return f"Post {post_id} already posted — skipped"

    # An MCP agent's post still holding its placeholder body was never written (issue #2689), so it
    # must never publish, whatever its status says. The ready-to-post query already excludes it;
    # this is the cross-check at the choke point every publish passes through, ahead of the sandbox
    # dry run so not even a simulated publish happens. ERROR, not a re-queue: it needs a human.
    # INFO: a designed refusal of one specific row, logged once per post.
    if (get_post_content(post_id) or "").strip() == AGENT_POST_PLACEHOLDER:
        update_db_post_status(post_id, PostStatus.ERROR)
        log_info("Refused to publish an MCP agent post that was never written", user_id=user_id,
                 post_id=post_id, task_name="post_to_linkedin")
        return f"Post {post_id} still holds the agent placeholder — not published"

    # A sandbox account never reaches LinkedIn: complete the post as a dry run, before anything is read
    # for the publish. POSTED is the post's "published" — the account kind, not the row, says nothing
    # went out. Unreadable or unrecognised kinds do NOT land here; `guard_send` in the poster helpers
    # refuses them.
    if sandbox_dry_run(user_id, "post_to_linkedin"):
        update_db_post_status(post_id, PostStatus.POSTED)
        return f"Post {post_id}: {SANDBOX_DRY_RUN_MESSAGE}"

    # The other half of the sandbox gate, and the reason it is spelled out here rather than left to the
    # publish helpers' `guard_send`: an account whose kind cannot be READ (a database fault, a missing
    # row, a value nobody recognises) must not publish, and must not be turned into a task failure or a
    # retry loop either. The post row is left exactly as it is (still approved or scheduled, so the
    # next beat picks it up once the kind reads again), nothing is generated or sent, and the helpers'
    # `guard_send` stays behind this as the backstop for any other caller.
    if not may_send(user_id):
        log_info(f"Post {post_id} not published: the account's kind cannot be read or may not send",
                 user_id=user_id, post_id=post_id, task_name="post_to_linkedin",
                 action_type="sandbox_refused")
        return f"Post {post_id} not published — account may not send (left unchanged)"

    # An occasion/milestone draft publishes through LinkedIn's native composer, which has no API
    # entity (issue #1074) — sharing it here would post it as an ordinary text update, losing the
    # entity the post exists for. The scheduler never dispatches one; this is the cross-check at the
    # single choke point every publish passes through, so any other caller is refused too.
    if get_post_manual_publish(post_id):
        log_warning("Refused to auto-publish a post marked for native (manual) publishing",
                    user_id=user_id, post_id=post_id, task_name="post_to_linkedin")
        return f"Post {post_id} publishes natively — skipped"

    # A free trial that ended with no paid plan publishes nothing (issue #2380). The scheduler stops
    # dispatching for such a user; this is the cross-check for a post queued with an eta before the
    # trial ended, and for the orphan re-queue. The post goes back to APPROVED with no actor — a
    # re-queue, not an approval (#2116) — so it publishes on the next scan after the user upgrades.
    if trial_lapsed(user_id):
        update_db_post_status(post_id, PostStatus.APPROVED)
        log_info("Post not published: the free trial has ended", user_id=user_id, post_id=post_id,
                 task_name="post_to_linkedin")
        return f"Post {post_id} not published — free trial ended"

    # Login and publish post to LinkedIn
    user_email, user_password = get_user_password_pair_by_id(user_id)
    log_info(f"Posting to LinkedIn as user: {user_email}")

    # Get the post content
    content = get_post_content(post_id)

    prefs = get_engagement_preferences(user_id)

    # Link-in-first-comment (issue #392 - C3): an external link in the BODY costs ~60-68% reach, so
    # hold the link back here - the single choke point every post (generated OR hand-written) passes
    # through - and stash it for the seed comment dispatched below. Only links that will actually be
    # carried are removed, so nothing is ever silently lost. The split is in-memory only; the DB is
    # not touched until the publish succeeds, so a failed share leaves the original body+link intact
    # for a retry.
    content, first_comment_links = split_link_for_first_comment(
        content, enabled=bool(prefs.get("link_in_first_comment", True)))

    # FTC 16 CFR §255 (issue #737): extra trial time is compensation, so a post that publishes the
    # user's own referral link is a paid endorsement and must disclose the material connection IN
    # the content. Graded on the body AND the link the #392 split just carried out of it — a link in
    # the first comment is still the same post's endorsement, and grading the trimmed body alone
    # would let every affiliate post pass by having its link moved.
    gate = _affiliate_disclosure_gate(user_id, post_id, content, first_comment_links)
    if gate:
        return gate

    log_info(f"Posting to LinkedIn: {content}")

    post_type = get_post_type(post_id)
    log_info(f"Post type: {post_type}")

    # A curated post (docs/curated-sources.md) comments on someone else's content, so it publishes
    # through its own treatment (reshare / re-chart / link card) and ONLY on a human's approval.
    curated = _curated_context(user_id, post_id)
    if curated is not None:
        from cqc_lem.app.run_curated_sources import curated_publish_refusal, publish_curated_post

        refusal = curated_publish_refusal(curated)
        if refusal:
            reason, back_to = refusal
            # Spelled per branch so neither write can ever be read as an approval (#2116).
            if back_to == PostStatus.PENDING:
                update_db_post_status(post_id, PostStatus.PENDING)
            else:
                update_db_post_status(post_id, PostStatus.ERROR)
            log_warning(f"Refused to publish a curated post: {reason}", user_id=user_id,
                        post_id=post_id, task_name="post_to_linkedin")
            insert_new_log(user_id=user_id, action_type=LogActionType.POST,
                           result=LogResultType.FAILURE, post_id=post_id,
                           message=f"Curated post not published: {reason}. Status set to "
                                   f"'{back_to.value}'.")
            return f"Post {post_id} curated publish refused — {reason}"
        content, urn = publish_curated_post(user_id, post_id, content, curated)
        if not urn:
            update_db_post_status(post_id, PostStatus.ERROR)
            log_error("Curated post not published — flagged 'error' for a human", user_id=user_id,
                      post_id=post_id, action_type="post", api_provider="linkedin")
            insert_new_log(user_id=user_id, action_type=LogActionType.POST,
                           result=LogResultType.FAILURE, post_id=post_id,
                           message="Curated post not published. Status set to 'error'.")
            return f"Post {post_id} flagged 'error' — curated post not published"
    elif post_type in (PostType.CAROUSEL, PostType.DOCUMENT):
        slides = get_carousel_slides(post_id)
        label = "Document" if post_type == PostType.DOCUMENT else "Carousel"
        log_info(f"{label} slides ({len(slides)}): {slides}")
        # No slides, or no real per-slide images → don't post a placeholder deck.
        # Flag the post 'error' so it surfaces for manual/dev fix instead of failing silently.
        if not slides:
            urn = None
        elif post_type == PostType.DOCUMENT:
            # Native document/PDF: the same slides bundled into one swipeable deck.
            urn = share_document_on_linkedin(user_id, content, slides, post_id=post_id)
        else:
            urn = share_carousel_on_linkedin(user_id, content, slides)
        if not urn:
            # Only a missing/empty slide list is definitively an asset problem; a publish that
            # returned no URN could equally be missing credentials or an API failure, so don't
            # tell ops to go fix images when the deck may have been fine.
            reason = ("no real slide images" if not slides
                      else "publish returned no URN (check slide images, LinkedIn credentials and API logs)")
            update_db_post_status(post_id, PostStatus.ERROR)
            log_error(f"{label} not posted: {reason} — flagged 'error' for manual fix",
                      user_id=user_id, post_id=post_id, action_type="post", api_provider="linkedin")
            insert_new_log(user_id=user_id, action_type=LogActionType.POST, result=LogResultType.FAILURE,
                           post_id=post_id,
                           message=f"{label} not posted: {reason}. Status set to 'error'.")
            return f"Post {post_id} flagged 'error' — {label.lower()} not posted: {reason}"
    elif post_type == PostType.VIDEO:
        video_url = get_post_video_url(post_id)
        if video_url:
            log_info(f"Adding to Post | Video URL: {video_url}")
        urn = share_on_linkedin(user_id, content, video_url)
    else:
        # Single-image text post: attach the generated image when one exists. A missing image —
        # or even a failed lookup — never blocks the post: text publishes bare (the image is
        # enhancement, not a required asset, unlike a video post's video).
        try:
            from cqc_lem.utilities.db import get_post_image_url
            image_url = get_post_image_url(post_id)
        except Exception as e:
            log_warning("Could not read the post's image — publishing bare", exc=e,
                        user_id=user_id, post_id=post_id, action_type="post")
            image_url = None
        loop_path = _animated_loop_for(user_id, post_id, image_url)
        if loop_path:
            log_info("Adding to Post | animated loop beside the image", user_id=user_id,
                     post_id=post_id, action_type="post")
            urn = share_animated_image_on_linkedin(user_id, content, loop_path, image_url)
        elif image_url:
            log_info(f"Adding to Post | Image URL: {image_url}")
            urn = share_on_linkedin(user_id, content, image_url)
        else:
            urn = share_on_linkedin(user_id, content)

    if urn:
        post_url = f"https://www.linkedin.com/feed/update/{urn}/"
        log_info(f"Successfully created post using /posts API endpoint: {post_url}")

        # Update DB with status=posted
        update_db_post_status(post_id, PostStatus.POSTED)

        # Affiliate promotion that actually reached an audience (issue #770). Emitted from the
        # publish path rather than the writer, because "generated" and "published" are genuinely
        # different numbers — a promo post the author never approved is one of them and not the
        # other, and that gap is the honest read on whether the program is working.
        try:
            from cqc_lem.utilities.marketing.affiliate_content import record_promo_published
            record_promo_published(user_id, post_id, content,
                                   first_comment_links=first_comment_links, post_url=post_url)
        except Exception as e:
            log_warning("Could not track affiliate promo publish", exc=e, user_id=user_id,
                        post_id=post_id)

        # Only now — with the post actually live — persist the link split. Keeps the stored post in
        # sync with what published (the preview, the seed comment's grounding, and the post history
        # all read this back) without stranding the post in a link-held-back state if sharing failed.
        if first_comment_links:
            update_db_post_content(post_id, content)
            update_db_post_first_comment_link(post_id, "\n".join(first_comment_links))
            log_info(f"Held {len(first_comment_links)} link(s) back for the first comment",
                     user_id=user_id, post_id=post_id, action_type="post", task_name="post_to_linkedin")

        # Purge local media now that LinkedIn has re-hosted it — keeps the assets
        # volume bounded. Best-effort: never let cleanup failure break posting.
        try:
            from cqc_lem.utilities.utils import purge_post_assets
            purge_post_assets(post_id, video_url=get_post_video_url(post_id) if post_type == PostType.VIDEO else None)
        except Exception as e:
            # WARNING: purge_post_assets warns on the per-file failures it OWNS (#1186), so an
            # exception ESCAPING it is a different fault — and an asset we never delete keeps
            # accumulating on the shared volume until someone looks.
            log_warning("Could not purge this post's local media — the assets volume keeps it",
                        exc=e, user_id=user_id, post_id=post_id, task_name="post_to_linkedin")

        # Store the ACTUAL post body as the log message — not a status string. Seed comments and
        # thread replies read this back via get_post_message_from_log_for_user() to ground the AI in
        # the real post; a status string like "Successfully created post..." made the model write
        # comments about the /posts API instead of the post's subject.
        insert_new_log(user_id=user_id, action_type=LogActionType.POST, result=LogResultType.SUCCESS, post_id=post_id,
                       post_url=post_url,
                       message=content)

        # Seed the author's own FIRST comment ~3 min in (the post's golden hour). Dispatched HERE,
        # not from the scheduler: the seed needs the published post's URL, which only exists once
        # this task succeeds, and it is API-driven like posting itself (no Selenium, so the
        # active-user/throttle gates the scheduler applies to browser work don't belong on it).
        # This is also what guarantees a link held back above is actually delivered.
        auto_seed_comment_on_post.apply_async(kwargs={'user_id': user_id, 'post_id': post_id},
                                              countdown=3 * 60)

        # Reply/comment follow-up per the user's reply_check_mode (replaces the old 24h polling loop
        # that drove LinkedIn 429s). event → a golden-hour reply amplifier: several sweeps spread
        # across the first hour (#401) so every comment left while the post is being distributed gets
        # a timely reply, not just one at 35 min; scheduled → the beat dispatcher handles it; off →
        # nothing.
        reply_mode = prefs.get("reply_check_mode", "event")
        if reply_mode == "event":
            sweeps = _golden.reply_sweeps()
            # Distinct sweep_slot per sweep → distinct QueueOnce key, so celery-once enqueues all of
            # them; keyed only on user_id, the 2nd/3rd apply_async would be dropped as duplicates.
            for slot, countdown in enumerate(_golden_hour_sweep_countdowns(sweeps)):
                sweep_reply_comments.apply_async(kwargs={'user_id': user_id, 'sweep_slot': slot},
                                                 countdown=countdown)

        # Second wave (issue #622): ONE self-comment 6–8h out, when LinkedIn re-surfaces a post that
        # is still earning. Dispatched from here for the same reason the seed comment is — it needs
        # the published post's URL — and gated at run time (cap, pause, quality) rather than here,
        # so a re-dispatch can never stack a second one onto the same post.
        if _golden.second_wave_enabled():
            # First hop only — the task re-arms itself until its 6–8h offset is reached, so the
            # broker never holds a message longer than its visibility timeout (see the task).
            auto_second_wave_comment.apply_async(
                kwargs={'user_id': user_id, 'post_id': post_id},
                countdown=_golden.second_wave_first_countdown(user_id, post_id))

        return "Post successfully created"

    else:
        log_error("Failed to create post using /posts API endpoint", user_id=user_id, post_id=post_id, action_type="post", api_provider="linkedin")
        # Update DB with status=failed in the logs table
        insert_new_log(user_id=user_id, action_type=LogActionType.POST, result=LogResultType.FAILURE, post_id=post_id,
                       message="Failed to create post using /posts API endpoint.")

        return "Failed to create post using /posts API endpoint"


# How long a blocked native-publish attempt keeps its lock. The dispatcher scans every 10 minutes,
# so without a bound a rotated composer would open a Chrome session six times an hour for a post
# that cannot publish — spending slots the engagement lanes need on a question already answered.
# Released the moment the run resolves the row either way.
_OCCASION_PUBLISH_RETRY_SECONDS = 3600

# The publish states that leave nothing behind on LinkedIn: nothing was typed, or it was typed and
# never submitted, so the row goes back on the queue for the next attempt. Everything NOT in here
# either published or may have — those are never retried automatically (see the task).
_OCCASION_RETRYABLE_STATES = frozenset({
    _occasion.NO_SHARE_BOX,
    _occasion.NO_COMPOSER,
    _occasion.NO_OCCASION_ENTRY,
    _occasion.NO_OCCASION_TYPE,
    _occasion.NO_EDITOR,
    _occasion.NO_POST_BUTTON,
    _occasion.DRIVER_ERROR,
})


def _occasion_publish_day_allowed(user_id: int) -> bool:
    """Is TODAY one of the weekdays this user lets LEM publish on (`posting_days`, issue #581)?

    The automated lane is bounded by the same cadence preference the content plan is: a user who
    switched weekends off did not switch them off for one kind of post. It bounds only the
    AUTOMATION — #1074's copy-and-paste handoff is untouched, so the author can still publish an
    occasion by hand on any day.

    Fails OPEN. An unreadable preference must not silently strand a dated announcement; the cost of
    being wrong the other way is a post going out on a day the user would have allowed anyway.

    Args:
        user_id: The post's owner.

    Returns:
        True when today (in the user's own timezone) is an allowed posting day.
    """
    try:
        prefs = get_engagement_preferences(user_id) or {}
        days = (normalize_posting_days(prefs.get("posting_days"))
                if prefs.get("posting_days") is not None else list(DEFAULT_POSTING_DAYS))
        local_now = datetime.now(pytz.timezone(get_user_timezone(user_id)))
    except Exception as e:
        log_warning("Could not read the posting-day bound for a native publish — allowing it",
                    exc=e, user_id=user_id, task_name="auto_publish_occasion_post")
        return True
    return local_now.weekday() in days


@shared_task.task(name='cqc_lem.app.run_automation.auto_publish_occasion_post',
                  bind=True, base=QueueOnce, once={'graceful': True, 'unlock_before_run': True,
                                                   'keys': ['post_id']},
                  queue='se_content')
def auto_publish_occasion_post(self, user_id: int, post_id: int):
    """Publish ONE approved occasion/milestone draft through LinkedIn's native composer (#1088).

    Phase 2 of #1074. The occasion entity has no REST equivalent, so `post_to_linkedin` refuses
    these rows outright and always will — this task is the browser doing what the author would
    otherwise do by hand, and it exists only while `occasion-native-publish-enabled` is on.

    The row is CLAIMED (`scheduled`) before Chrome opens, for the reason every write-through-a-
    browser lane claims first: an occasion announcement published twice is a public, un-deletable
    embarrassment, and the outcome read that would tell us it already went out is exactly the read
    that can fail. So the claim is released back to `approved` only for the states that provably
    left nothing on LinkedIn, and a click whose outcome never answered is held at `error` for a
    human — who still has the Content Studio's "I posted this" control to resolve it.

    Returns a short status string naming what happened, for the Celery result and the logs.
    """
    if skipped := skip_browser_lane(user_id, "auto_publish_occasion_post"):
        return skipped
    task_name = "auto_publish_occasion_post"
    if not flag_enabled(OCCASION_NATIVE_PUBLISH, user_id):
        # DEBUG: OFF is the shipped default, so this is the expected no-op, not a degraded run.
        log_debug("Native occasion publishing is off — leaving the draft for the author",
                  user_id=user_id, post_id=post_id, task_name=task_name)
        return "Native occasion publishing is off"

    # A free trial that ended with no paid plan publishes nothing (issue #2380) — the native
    # composer is a publish path too. Nothing is claimed, so the draft stays APPROVED and goes out on
    # a later scan if the user upgrades. DEBUG: every scan meets the same draft until then.
    if trial_lapsed(user_id):
        log_debug("Occasion post not published: the free trial has ended", user_id=user_id,
                  post_id=post_id, task_name=task_name)
        return f"Post {post_id} not published — free trial ended"

    # Cross-checks at the choke point, in the same spirit as post_to_linkedin's: the dispatcher's
    # query already filters on all three, so any of them failing here means some OTHER caller
    # reached this task with a row it must never touch.
    if get_post_user_id(post_id) != user_id:
        log_warning("Refused to publish an occasion post for a different account",
                    user_id=user_id, post_id=post_id, task_name=task_name)
        return f"Post {post_id} is not this user's — skipped"
    if not get_post_manual_publish(post_id):
        log_warning("Refused to native-publish a post that publishes through the API",
                    user_id=user_id, post_id=post_id, task_name=task_name)
        return f"Post {post_id} publishes through the API — skipped"
    status = get_post_status(post_id)
    if status != PostStatus.APPROVED.value:
        # DEBUG: the row moving on between the scan and this run is the claim working.
        log_debug(f"Occasion post {post_id} is '{status}', not approved — skipping",
                  user_id=user_id, post_id=post_id, task_name=task_name)
        return f"Post {post_id} is '{status}' — skipped"

    archetype = get_post_archetype(post_id)
    if archetype not in _occasion.OCCASION_TYPE_LABELS:
        log_warning("Occasion draft has no composer mapping for its archetype — the author "
                    "publishes this one by hand", user_id=user_id, post_id=post_id,
                    task_name=task_name)
        return f"Post {post_id} has no occasion type mapping — skipped"

    if not _occasion_publish_day_allowed(user_id):
        # DEBUG: the user's own cadence bound, doing its job.
        log_debug("Today is not one of this user's posting days — the occasion draft waits",
                  user_id=user_id, post_id=post_id, task_name=task_name)
        return f"Post {post_id} waits for an allowed posting day"

    content = get_post_content(post_id)
    if not (content or "").strip():
        log_warning("Occasion draft has no content to publish", user_id=user_id, post_id=post_id,
                    task_name=task_name)
        return f"Post {post_id} has no content — skipped"

    # Bounds how often a BLOCKED post re-opens a browser (see the constant). Held across the run and
    # released only when the row is resolved, so a drifted composer costs one session an hour.
    lock_name = f"occasion_publish:{post_id}"
    lock_token = acquire_run_lock(lock_name, ttl_seconds=_OCCASION_PUBLISH_RETRY_SECONDS)
    if lock_token is None:
        # DEBUG: the cool-down is the guard working.
        log_debug(f"Occasion post {post_id} attempted recently — waiting out the retry window",
                  user_id=user_id, post_id=post_id, task_name=task_name)
        return f"Post {post_id} is inside its retry window — skipped"

    # Claim BEFORE the browser opens: the dispatcher's query only sees 'approved', so this is what
    # stops a second tick starting a duplicate announcement while this one is mid-composer. A claim
    # that did not land means the row is still in that query, so nothing may be published against it
    # — the whole guarantee rests on this write.
    if not update_db_post_status(post_id, PostStatus.SCHEDULED):
        log_warning("Could not claim the occasion draft — refusing to publish unclaimed",
                    user_id=user_id, post_id=post_id, task_name=task_name)
        release_run_lock(lock_name, lock_token)
        return f"Post {post_id} could not be claimed — skipped"

    try:
        driver, wait, user_email, my_profile = get_current_profile(
            user_id=user_id, session_name="Occasion Post")
    except SessionDeferred:
        # No composer was opened and the task base re-queues this run: un-claim the row, or the
        # re-run would find it 'scheduled' and skip it.
        update_db_post_status(post_id, PostStatus.APPROVED)
        release_run_lock(lock_name, lock_token)
        raise
    except DemoModeError:
        # DEMO_MODE (#2372) refused before a browser opened. Released to 'approved' (the branch
        # below), the dispatcher would re-run it every beat for a day and publish it once demo mode
        # is off. Held at 'error' instead — the same hold an abandoned claim gets — so the author
        # decides. The INFO line is what tells this hold apart from a real publish failure — both
        # leave the post at 'error'.
        log_info(f"Occasion post {post_id} held: demo mode", user_id=user_id, post_id=post_id,
                 task_name=task_name)
        update_db_post_status(post_id, PostStatus.ERROR)
        release_run_lock(lock_name, lock_token)
        return f"Post {post_id} held at error (DEMO_MODE)"
    except Exception as e:
        log_error("Error getting profile for the native occasion publish", exc=e, user_id=user_id,
                  post_id=post_id, task_name=task_name)
        update_db_post_status(post_id, PostStatus.APPROVED)
        release_run_lock(lock_name, lock_token)
        return f"Failed: {e}"

    try:
        result = _occasion.publish_occasion_natively(driver, wait, archetype, content,
                                                     user_id=user_id, post_id=post_id)
    finally:
        quit_gracefully(driver)

    if result.state == _occasion.PUBLISHED:
        update_db_post_status(post_id, PostStatus.POSTED)
        # The log message is the post BODY, the same convention post_to_linkedin follows — the
        # sweeps and the seed-comment grounding read it back, and a status string there is what
        # made a model write about the API instead of the post (#344).
        insert_new_log(user_id=user_id, action_type=LogActionType.POST,
                       result=LogResultType.SUCCESS, post_id=post_id, message=content)
        release_run_lock(lock_name, lock_token)
        log_info("Occasion post published natively", user_id=user_id, post_id=post_id,
                 action_type="post", task_name=task_name)
        return f"Post {post_id} published natively"

    if result.state in _OCCASION_RETRYABLE_STATES:
        # Nothing reached LinkedIn, so the row goes back on the queue. The LOCK is deliberately NOT
        # released — the next attempt waits out the cool-down instead of re-opening Chrome on the
        # next 10-minute scan for a composer that has already answered.
        update_db_post_status(post_id, PostStatus.APPROVED)
        # DEBUG when the step graded itself: `grade_zero_walk` already owns the WARNING for a drift
        # verdict, and warning again here would file a SECOND grouped `$exception` for one blocked
        # run — while an `empty`/`unknown` verdict grounds nothing and must not warn at all. A
        # browser fault grades nothing, so there it is this line or no signal (utilities/CLAUDE.md).
        blocked = log_warning if result.zero_walk is None else log_debug
        blocked(f"Native occasion publish blocked: {result.reason}", user_id=user_id,
                post_id=post_id, action_type="post", task_name=task_name,
                zero_walk=result.zero_walk)
        return f"Post {post_id} not published: {result.reason}"

    # The Post button was clicked and the feed never confirmed it. The post may be live, so this is
    # the one outcome that is never retried: it is held for a human, who can mark it posted from the
    # Content Studio (the row is still `manual_publish`, so that control is exactly where it was).
    update_db_post_status(post_id, PostStatus.ERROR)
    insert_new_log(user_id=user_id, action_type=LogActionType.POST, result=LogResultType.FAILURE,
                   post_id=post_id,
                   message="Occasion post was submitted but could not be confirmed on the feed — "
                           "check LinkedIn, then mark it posted or re-approve it.")
    log_error(f"Native occasion publish unconfirmed: {result.reason}", user_id=user_id,
              post_id=post_id, action_type="post", task_name=task_name)
    release_run_lock(lock_name, lock_token)
    return f"Post {post_id} flagged 'error' — {result.reason}"
