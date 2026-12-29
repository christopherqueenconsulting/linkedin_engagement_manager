"""The connect rail: profile-degree reads, the invite dialog, and the four invite tasks (#1154).

First slice out of `run_automation.py` under the layered-architecture program. It is a closed
sub-graph — every caller of `invite_to_connect_now`, `_profile_is_first_degree`,
`_open_connect_invite_dialog`, `_add_connect_note` and `_submit_connect_invite` is in this file, and
the two entry points the rest of the app uses (`invite_to_connect`, `send_roster_connect_invite`)
are reached through `.apply_async`, which is a wire name rather than an import.

**Every task here pins `name='cqc_lem.app.run_automation.<fn>'`, and that is load-bearing.** Celery
derives a task's name from `<module>.<function>`, so moving a task RENAMES it — silently. The three
`celeryconfig.task_routes` keys naming these tasks are plain strings that would simply stop matching,
messages already queued under the old name would be rejected `NotRegistered` and dropped, and the
`QueueOnce` Redis lock key (which embeds the task name, and which none of these tasks release before
running) would re-key mid-flight and let a duplicate invite through. Pinning makes the wire name, the
lock key and the routed queue byte-identical to the pre-move ones.
`tests/unit/app/test_task_name_stability.py` freezes that; do not remove a `name=` to "tidy up".

The module imports NOTHING from `run_automation` — that is what keeps the dependency one-way, since
`run_automation` imports two of these tasks back. Three names had to be re-sourced to achieve it:
`grade_zero_walk` from `utilities.linkedin.zero_walk`, `profile_slug` from `utilities.lead_scoring`,
and `strip_non_bmp`, which moved to `utilities.linkedin_formatter` alongside the
`normalize_public_text` it wraps.
"""

import re
import time
from urllib.parse import unquote

from selenium.common import StaleElementReferenceException, TimeoutException, WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait

from cqc_lem.app.my_celery import app as shared_task
from cqc_lem.app.queue_once import QueueOnce
from cqc_lem.utilities.ai.ai_helper import get_ai_message_refinement
from cqc_lem.utilities.ai.outbound_qa import (
    SURFACE_INVITE_NOTE as OUTBOUND_SURFACE_INVITE_NOTE,
    refusal_reason as outbound_refusal_reason,
)
from cqc_lem.utilities.brand_account import ACQUISITION_HOLD_REASON, acquisition_outbound_held
from cqc_lem.utilities.connection_targeting import SOURCE_ROSTER
from cqc_lem.utilities.db import (
    ACCOUNT_RESTRICTED_MESSAGE,
    ALREADY_CONNECTED_MESSAGE,
    CONNECT_NOTE_MAX_CHARS,
    CONNECTION_REQUEST_SENT_MESSAGE,
    EMAIL_VERIFICATION_REQUIRED_MESSAGE,
    FOLLOW_ONLY_MESSAGE,
    INVITE_ALREADY_PENDING_MESSAGE,
    INVITE_EMAIL_CHALLENGE_MESSAGE,
    INVITE_LIMIT_REACHED_MESSAGE,
    INVITE_NOT_SENT_MESSAGE,
    INVITE_UNCONFIRMED_MESSAGE,
    NO_CONNECT_BUTTON_MESSAGE,
    ConnectionRequestStatus,
    ConnectStatus,
    InviteOutcome,
    LogActionType,
    LogResultType,
    get_engagement_preferences,
    get_user_password_pair_by_id,
    insert_connection_request,
    insert_new_log,
    set_target_connect_status,
)
from cqc_lem.utilities.demo_mode import DemoModeError
from cqc_lem.utilities.engagement_mode import (
    SANDBOX_DRY_RUN_MESSAGE,
    sandbox_dry_run,
    skip_browser_lane,
)
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.human_pacing import (
    ACTION_INVITE,
    engagement_caps_from_prefs,
    in_session_gap_seconds,
    record_action,
    remaining_actions,
    session_action_count,
)
from cqc_lem.utilities.lead_scoring import profile_slug
from cqc_lem.utilities.linkedin.company_page_inviter import (
    INVITE_STATUS_DISABLED,
    INVITE_STATUS_FAILED,
    INVITE_STATUS_PAUSED,
    INVITE_STATUS_RATE_LIMITED,
    INVITE_STATUS_SESSION_FAILED,
    automate_invitations,
    plan_daily_invites,
)
from cqc_lem.utilities.linkedin.helper import (
    is_first_degree,
    is_login_timeout,
    is_proxy_transport_error,
    login_to_linkedin,
)
from cqc_lem.utilities.linkedin.rate_limit import (
    INVITE_HOLD_DEFAULT_SECONDS,
    LinkedInChallengeUnsolved,
    LinkedInRateLimited,
    clear_invite_dialog_misses,
    hold_invites,
    invite_hold_reason,
    is_automation_paused,
    is_invites_held,
    rate_limit_cooldown_remaining,
    record_invite_dialog_miss,
)
from cqc_lem.utilities.linkedin.stale_invites import (
    WITHDRAW_STATUS_DISABLED,
    WITHDRAW_STATUS_FAILED,
    WITHDRAW_STATUS_PAUSED,
    WITHDRAW_STATUS_SESSION_FAILED,
    plan_withdrawals,
    withdraw_stale_invites,
)
from cqc_lem.utilities.linkedin.zero_walk import DRIFT, grade_zero_walk
from cqc_lem.utilities.linkedin_formatter import strip_non_bmp
from cqc_lem.utilities.logger import log_debug, log_error, log_info, log_warning
from cqc_lem.utilities.observability import (
    track_company_page_invite_run,
    track_invite_outcome,
    track_stale_invite_run,
)
from cqc_lem.utilities.selenium_util import (
    click_element_wait_retry,
    click_first,
    element_label,
    find_deep_elements,
    find_first,
    get_driver_wait_pair,
    is_proxy_tunnel_failure,
    quit_gracefully,
)


@shared_task.task(name='cqc_lem.app.run_automation.clean_stale_invites',
                  bind=True, base=QueueOnce, once={'graceful': True}, reject_on_worker_lost=True,
                  rate_limit='2/m', queue='se_outreach')
def clean_stale_invites(self, user_id: int):
    """Withdraw this user's pending connection invites older than the threshold (issue #969).

    The budget is decided BEFORE a browser session is opened: most days are paced to zero even with
    the lane on (`STALE_INVITE_WITHDRAWAL_ENABLED`, default true since #1006) — a Chrome slot spent
    discovering that is a slot an engagement lane needed. Returns the run report so a Flower run and
    the `stale_invite_run` event tell the same story.
    """
    if skipped := skip_browser_lane(user_id, "clean_stale_invites"):
        return skipped
    task_name = "clean_stale_invites"

    plan = plan_withdrawals(user_id)
    if plan["allowance"] <= 0:
        report = {"status": plan["status"], "cap": plan["cap"],
                  "withdrawn_today": plan["withdrawn_today"],
                  "threshold_days": plan["threshold_days"]}
        # DEBUG for the switched-off case: someone deliberately set the switch (or a zero cap /
        # threshold), it repeats for every active user every night, and it is working behaviour —
        # an INFO line here is one row per user per day saying nothing happened on purpose.
        emit = log_debug if plan["status"] == WITHDRAW_STATUS_DISABLED else log_info
        emit(f"Stale-invite withdrawal skipped — {plan['status']} "
             f"(cap {plan['cap']}, withdrawn today {plan['withdrawn_today']})",
             user_id=user_id, task_name=task_name, action_type="invite")
        track_stale_invite_run(user_id, report)
        return report

    # Session acquisition is INSIDE the reporting path: "the browser never came up" and "LinkedIn's
    # markup moved" need different fixes, and an escaping exception would emit nothing at all —
    # indistinguishable from a day paced down to zero.
    try:
        driver, wait = get_driver_wait_pair(session_name='Withdraw Stale Invites', user_id=user_id)
    except LinkedInRateLimited as e:
        # Since #3031 the breaker gate refuses BEFORE Chrome starts, so an open breaker lands here
        # rather than at login. Same working-behaviour skip as the in-session handler below (DEBUG,
        # PAUSED), never the session-failed ERROR: it is not a browser that failed to come up.
        log_debug(f"clean_stale_invites deferred before the browser (throttled): {e}",
                  user_id=user_id, task_name=task_name, action_type="invite")
        report = {"status": WITHDRAW_STATUS_PAUSED, "cap": plan["cap"],
                  "withdrawn_today": plan["withdrawn_today"],
                  "threshold_days": plan["threshold_days"]}
        track_stale_invite_run(user_id, report)
        return report
    except Exception as e:
        log_error("Could not start a browser session to withdraw stale invites", exc=e,
                  user_id=user_id, task_name=task_name, action_type="invite")
        report = {"status": WITHDRAW_STATUS_SESSION_FAILED, "cap": plan["cap"],
                  "withdrawn_today": plan["withdrawn_today"],
                  "threshold_days": plan["threshold_days"]}
        track_stale_invite_run(user_id, report)
        return report

    try:
        user_email, user_password = get_user_password_pair_by_id(user_id)
        login_to_linkedin(driver, wait, user_email, user_password)
        report = withdraw_stale_invites(driver, wait, user_id, plan=plan)
    except LinkedInRateLimited as e:
        # The breaker opened between the plan and the page. Not a failure of this lane — defer.
        # DEBUG for the same reason send_roster_connect_invite's copy of this is: an open breaker
        # is working behaviour, it is reported where it is DETECTED (rate_limit.mark_rate_limited),
        # and this lane retries on the next rotation by design.
        log_debug(f"clean_stale_invites deferred (throttled): {e}", user_id=user_id,
                  task_name=task_name, action_type="invite")
        report = {"status": WITHDRAW_STATUS_PAUSED, "cap": plan["cap"],
                  "withdrawn_today": plan["withdrawn_today"],
                  "threshold_days": plan["threshold_days"]}
    except TimeoutException as e:
        if not is_login_timeout(e):
            # Only the login-form / post-login feed misses have already warned
            # (helper.login_to_linkedin); any other timeout is unwarned, so it must still file an error.
            log_error("Error while withdrawing stale invites", exc=e, user_id=user_id,
                      task_name=task_name, action_type="invite")
        else:
            log_debug("Stale-invite withdrawal skipped — LinkedIn login did not complete", exc=e,
                      user_id=user_id, task_name=task_name, action_type="invite")
        report = {"status": WITHDRAW_STATUS_FAILED, "cap": plan["cap"],
                  "withdrawn_today": plan["withdrawn_today"],
                  "threshold_days": plan["threshold_days"]}
    except Exception as e:
        if is_proxy_tunnel_failure(e):
            # The proxy could not carry the navigation (#2587, #2974): transient, nothing reached
            # LinkedIn, so one escalating warning rather than a `$exception` per occurrence.
            log_warning("Error while withdrawing stale invites — proxy failed", exc=e,
                        user_id=user_id, task_name=task_name, action_type="invite")
        else:
            log_error("Error while withdrawing stale invites", exc=e, user_id=user_id,
                      task_name=task_name, action_type="invite")
        report = {"status": WITHDRAW_STATUS_FAILED, "cap": plan["cap"],
                  "withdrawn_today": plan["withdrawn_today"],
                  "threshold_days": plan["threshold_days"]}
    finally:
        quit_gracefully(driver)

    track_stale_invite_run(user_id, report)
    log_info(f"Withdrew {report.get('withdrawn') or 0} stale invite(s) ({report.get('status')})",
             user_id=user_id, task_name=task_name, action_type="invite")
    return report


# The connection-degree badge on a profile page. `span.dist-value` / `span.distance-badge` are
# CLASS anchors, and class anchors are gone from the SDUI profile — both were confirmed dead on
# 2026-08-03, which left this read (and, through `profile.is_1st_connection`, the whole
# profile-viewer 1st-vs-other branch) blind. The chain leads with what the page still WRITES: an
# element whose whole rendered text IS the degree badge. Class anchors stay last, as a legacy tail
# that costs nothing if a pre-SDUI layout is ever served (issues #623, #1021).
#
# The badge is matched by its EXACT text, never by leaf-ness. The chain once required a childless
# node (`not(*)`), but on 2026-08-31 LinkedIn wrapped the badge text beside a child element (an
# icon), so no childless node carried it and the chain matched nothing while the page still rendered
# the degree line — the split the zero-walk tripwire caught (#1021). An exact `normalize-space()`
# match isolates the badge without depending on it being a leaf: an icon child adds no text, and an
# ancestor carrying the badge plus anything else no longer reads as a bare token.
#
# The text shapes are ONE expression, not separate locators, because a single location path comes
# back in DOCUMENT order — and document order is the only thing that attributes a badge to THIS
# profile.
# `<main>` carries other people's badges too (mutual-connection highlights, "More profiles for
# you"), so the top card's badge is the FIRST one and every later one names a different entity —
# the #1012 rule read backwards. Separate locators would let a highlight's bare "1st" outrank the
# top card's "2nd degree connection" purely because its locator came first in the list.
_DEGREE_TOKENS = ("1st", "2nd", "3rd", "3rd+")
# Every exact form the badge renders in: the bare token and the spelled-out "… degree connection",
# each with or without LinkedIn's leading "· " separator.
_DEGREE_BADGE_STRINGS = tuple(
    f"{prefix}{token}{suffix}"
    for token in _DEGREE_TOKENS
    for prefix in ("", "· ")
    for suffix in ("", " degree connection"))
_DEGREE_LEAF_XPATH = (
    "//main//*[self::span or self::div or self::li or self::p]["
    + " or ".join(f"normalize-space()='{text}'" for text in _DEGREE_BADGE_STRINGS)
    + "]")
_PROFILE_DEGREE_LOCATORS = [
    (By.XPATH, _DEGREE_LEAF_XPATH),
    (By.CSS_SELECTOR, "main span.dist-value"),
    (By.CSS_SELECTOR, "main span.distance-badge"),
    (By.XPATH, "//main//span[contains(@class,'distance-badge')]"),
]

# The cross-check for a chain that matched NOTHING: the page's own degree line, read out of the
# rendered text rather than through a locator. Whole-line on purpose — a loose `\b1st\b` would
# fire on a headline ("1st place, 2026 awards") and warn on a healthy profile forever.
_DEGREE_LINE_RE = re.compile(r"^(?:·\s*)?(1st|2nd|3rd)\+?(?:\s+degree(?:\s+connection)?)?$",
                             re.IGNORECASE)


def _matching_degree_lines(driver) -> "list[str] | None":
    """Every degree-badge LINE the page's own rendered text carries, or None if unreadable.

    In document order — the fallback value below relies on that: the FIRST line is the top card's,
    same rule as the locator chain (#1012).
    """
    try:
        text = driver.find_element(By.TAG_NAME, "main").text or ""
    except Exception:
        return None
    return [line for line in (raw.strip() for raw in text.splitlines()) if _DEGREE_LINE_RE.match(line)]


def _degree_lines_on_page(driver) -> "int | None":
    """How many degree-badge LINES the page renders, or None when the read itself failed."""
    lines = _matching_degree_lines(driver)
    return None if lines is None else len(lines)


# A hydrating SDUI profile swaps nodes out from under a walk, so one detached element must not
# blind a page that read perfectly well everywhere else. Two attempts: the second exists for the
# case where `find_elements` ITSELF goes stale mid-enumeration, which no per-element guard can save.
_DEGREE_READ_ATTEMPTS = 2


def _element_text(element) -> str:
    """One guarded read of an element's text; `""` when the node has detached.

    Read ONCE, deliberately: the old code read `.text` twice per element — once to test it, once to
    append it — so the guard and the value could disagree, and the second read was where the page
    had had time to re-render.
    """
    try:
        return element.text or ""
    except StaleElementReferenceException:
        return ""


def _degree_badge_texts(driver) -> "list[str] | None":
    """Every degree-badge text the locator chain can READ, in chain-then-document order, or None
    when the read itself failed. None and [] are different answers: an unreadable page grounds
    nothing, an empty chain on a readable page is the zero worth cross-checking. A matched node with
    no text counts as neither — a locator that resolves to an empty element is as blind as one that
    resolves to nothing.

    Two ways to get None, and only one of them is a defect. A page that went STALE under the walk is
    a hydrating profile behaving normally: it is retried once and, if it loses both attempts, logged
    at DEBUG — warning on it filed a fingerprinted issue twice per profile per attempt for working
    behaviour (#1038/#1039). Any OTHER exception means the read could not happen at all — a dead
    driver, a lost session — and that still warns with `exc=`.
    """
    for attempt in range(_DEGREE_READ_ATTEMPTS):
        texts: "list[str]" = []
        try:
            for by, selector in _PROFILE_DEGREE_LOCATORS:
                for element in driver.find_elements(by, selector):
                    text = _element_text(element)
                    if text.strip():
                        texts.append(text)
        except StaleElementReferenceException as e:
            if attempt + 1 < _DEGREE_READ_ATTEMPTS:
                time.sleep(1)  # let the re-render settle, then walk the chain again
                continue
            log_debug(f"Degree-badge chain went stale on every attempt: {e}",
                      action_type="invite_connect")
            return None
        except Exception as e:
            log_warning("Could not read the connection-degree badge; attempting the invite anyway",
                        exc=e, action_type="invite_connect")
            return None
        return texts
    return None


def _profile_is_first_degree(driver) -> bool:
    """True only when THIS profile's own badge says 1st degree. Fails open (False) on any read
    problem — a missed badge just means we try the invite, which is the old behaviour. A chain that
    matched NO badge at all is cross-checked against the page's own degree line first, so the blind
    read that #1012 paid for cannot recur silently (issue #1021).

    Only the FIRST badge is judged, never "any of them": the top card is the first thing under
    <main>, and every badge below it — a mutual-connection highlight, a "More profiles for you"
    card — belongs to somebody else. Reading those would abort the invite to a 2nd-degree target
    just because one of their mutuals is a 1st, which is #1012's mistake in a read instead of a
    click.

    A chain graded DRIFT is used as a VALUE now, not just a cross-check (#1843): the page's own
    words are independent of the chain and already proven unambiguous by the grade itself, so
    falling open to False here would attempt an invite on a target the page plainly shows is
    already 1st-degree — burning the ~90s session and the #1814 attempt ceiling on a target with no
    Connect affordance to find. The warning still fires; this only stops the READ from being wrong
    while the chain is being re-grounded.
    """
    texts = _degree_badge_texts(driver)
    if texts is None:
        return False
    if texts:
        return is_first_degree(texts[0])
    lines = _matching_degree_lines(driver)
    verdict = grade_zero_walk(None if lines is None else len(lines),
                              "Profile degree-badge chain", action_type="invite_connect")
    if verdict == DRIFT:
        return is_first_degree(lines[0])
    return False


def _wait_for_profile_top_card(driver, wait) -> None:
    """Best-effort settle for the profile top card before the degree read runs (#1843).

    `driver.get()` returns once the shell loads; the top card (name + degree badge) paints after,
    client-side. Every other profile navigation in this app settles before reading (the
    `wait_for_ajax` calls throughout `utilities/linkedin/scrapper.py`) — this call site never did,
    so the degree read ran on the very first paint and drifted (`selector drift`) on 100% of invite
    attempts on 2026-09-01, even though a settled read of the SAME profiles grounds cleanly
    (`--profile-scrape`, docs/sdui-selenium-notes.md). Waits for whichever the page shows first —
    the name or the badge itself — rather than `_degree_badge_texts`, which logs on a genuine
    failure: polling that here would multiply one warning by the poll count instead of leaving it
    to the single read that follows. Falls through silently on timeout; the read's own
    None/[]/DRIFT handling covers a page that never settles, exactly as before this existed.

    The name anchor is `h2`, not `h1`. Measured live 2026-09-01: a profile page carries NO `h1` at
    all, in `main` or anywhere else, and the member's name is the FIRST `h2` under `main`. An `h1`
    clause here would never match, leaving the badge as the only thing gating the wait.
    """
    try:
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, "main h2") or
                             d.find_elements(By.XPATH, _DEGREE_LEAF_XPATH))
    except Exception:
        # Deliberate, and the reason it is not logged: settling is best-effort. A page that never
        # paints is already handled by the degree read's own None/[]/DRIFT path, and warning here
        # would file a second grouped issue for every profile the one read below already reports.
        pass


# Grounded live 2026-08-03 (docs/sdui-selenium-notes.md): the profile top card carries NO
# "Invite <name> to connect" button on the current layout — the only buttons matching
# //main//button[contains(@aria-label,"Invite ")] are the "More profiles for you" rail, so an
# unscoped click INVITED A RANDOM SUGGESTED PERSON and then failed on the missing Send dialog.
# The top-card More menu's Connect item is an <a role=menuitem> linking to /preload/custom-invite,
# which means the invite dialog is addressable by URL — that hazard-free route leads, and no
# locator here may ever click an Invite button that names someone other than the target.
_CONNECT_INVITE_URL = "https://www.linkedin.com/preload/custom-invite/?vanityName={slug}"

# The dialog's own controls, unchanged across the rotation: its presence — not a click having
# landed — is what proves the invite flow is actually open for the TARGET.
_CONNECT_DIALOG_LOCATORS = [
    (By.XPATH, '//button[@aria-label="Send without a note"]'),
    (By.XPATH, '//button[@aria-label="Add a note"]'),
]

_PROFILE_MORE_MENU_LOCATORS = [
    (By.XPATH, '//main//button[@aria-label="More" or normalize-space()="More"]'),
    (By.XPATH, '//main//button[contains(@aria-label,"More actions")]'),  # pre-2026 label
]

_CONNECT_MENU_ITEM_LOCATORS = [
    (By.XPATH, '//a[@role="menuitem"][contains(@href,"custom-invite")]'),
    (By.XPATH, '//*[@role="menuitem"][normalize-space()="Connect"]'),
]

# Issue #1734: user reports (and the 2026-08-03 grounding above was ONE profile's rotation, not
# every one) show LinkedIn placing Connect two different ways depending on the target — a bare
# button directly on the top card for some profiles, buried in the More menu for others. The URL
# and More-menu routes below miss the direct-button case entirely, so a target whose page renders
# it that way had no route to the dialog at all.
#
# Re-grounded live 2026-08-31 (#1790): LinkedIn now phrases the profile's OWN top-card button the
# IDENTICAL way as a "People also viewed" rail card's stranger button — both
# `aria-label="Invite <Name> to connect"` (confirmed on `nikunj-bajaj-10476824` and `johnwinner`).
# The blanket `not(starts-with(@aria-label,"Invite"))` exclusion this locator used to carry, built
# to dodge #1012, now excludes the legitimate target's own button too — route 2 fell through on
# both profiles. So the exclusion is gone from the XPath: it matches a bare "Connect" (label or
# text) OR ANY "Invite … to connect" aria-label, and `_click_own_connect_button` decides, in
# Python, which of those candidates is provably the target — never the XPath alone, the same split
# `_click_own_custom_invite_anchor` already uses for the href route below.
_PROFILE_CONNECT_BUTTON_XPATH = (
    '//main//button[normalize-space()="Connect" or @aria-label="Connect" '
    'or starts-with(@aria-label,"Invite ")]'
)

# A button carries no href to attribute by slug, unlike the custom-invite anchor below — so
# identity is checked against the page's OWN <title> instead. LinkedIn writes the loaded profile's
# exact display name there ("<Name> | LinkedIn"), the same name it puts in the button's aria-label,
# so an EXACT, whole-string match (never a prefix or substring) is the discipline
# `_anchor_invite_slug` already applies to hrefs: "Jane" must not match "Janet Doe" — #1012's rule
# read for a name instead of a slug. A bare "Connect" label carries no name at all and is trusted
# outright: the rail's own controls are never bare (#1012's original 2026-08-03 grounding).
_INVITE_LABEL_RE = re.compile(r"^invite\s+(.+?)\s+to connect$", re.IGNORECASE)
_TITLE_PREFIX_RE = re.compile(r"^\(\d+\+?\)\s*")
_TITLE_SUFFIX_RE = re.compile(r"\s*[|\-–—]\s*linkedin\s*$", re.IGNORECASE)
_GENERIC_PROFILE_TITLES = {"linkedin", "feed", "search", "messaging", "notifications"}


def _target_name_from_title(driver) -> str:
    """The loaded profile's own display name, off the page's `<title>` ('<Name> | LinkedIn').

    Best-effort and read-only: `""` when the title is unreadable or reads like a non-profile shell
    page, never a guess. Mirrors `_name_from_title` in `scrapper.py`, applied to `driver.title`
    directly rather than a BeautifulSoup-parsed source.
    """
    try:
        # The PARSE is inside the guard as well as the read: a title that comes back as anything
        # other than text is exactly as unreadable as one that raised, and the callers' fallback
        # for "no name" is already the fallback for "could not look".
        name = _TITLE_SUFFIX_RE.sub("", _TITLE_PREFIX_RE.sub("", driver.title or "")).strip()
    except Exception:
        return ""
    if not name or name.lower() in _GENERIC_PROFILE_TITLES:
        return ""
    return name


def _connect_button_names_target(label: str, target_name: str) -> bool:
    """Whether a candidate Connect control's OWN label may be trusted for THIS loaded profile."""
    label = " ".join((label or "").split()).strip()
    if label.lower() == "connect":
        return True
    match = _INVITE_LABEL_RE.match(label)
    if not match or not target_name:
        return False
    candidate = " ".join(match.group(1).split()).strip().lower()
    target = " ".join(target_name.split()).strip().lower()
    return bool(candidate) and candidate == target


def _click_own_connect_button(driver, wait, user_id: int) -> bool:
    """Click the target's own top-card Connect button and report whether the dialog opened.

    The button-route counterpart to `_click_own_custom_invite_anchor` below: every candidate is
    walked in document order and refused unless `_connect_button_names_target` can attribute it to
    the loaded profile, so a "People also viewed" rail card's identically-phrased stranger button
    can never be the one clicked (#1790). THIS element is clicked, never a re-lookup — a re-lookup
    would hand a re-render whichever button the XPath happens to yield first.
    """
    try:
        candidates = driver.find_elements(By.XPATH, _PROFILE_CONNECT_BUTTON_XPATH)
    except Exception as e:
        log_debug(f"Could not enumerate profile Connect buttons: {e}", user_id=user_id,
                  action_type="invite_connect")
        return False
    if not candidates:
        return False

    # Read only when there is something to check identity against — most misses never render a
    # Connect-shaped button at all, and reading the title is wasted work on every one of them.
    target_name = _target_name_from_title(driver)
    for button in candidates:
        if not _connect_button_names_target(element_label(button), target_name):
            continue
        try:
            if not button.is_displayed():
                continue
            wait.until(EC.element_to_be_clickable(button))
            ActionChains(driver).move_to_element(button).click().perform()
        except Exception as e:
            log_debug(f"Profile Connect button was not clickable: {e}", user_id=user_id,
                      action_type="invite_connect")
            return False
        # The outcome is the gate, never the click (docs/sdui-selenium-notes.md).
        return _connect_dialog_present(driver, wait, user_id)
    return False

# Re-grounded live 2026-08-29 (#1733, three profiles, docs/sdui-selenium-notes.md). Two layouts, one
# shared truth, and one dead route:
#
#   * layout A (2 of 3 profiles): NO Connect control on the top card at all. Connect lives in the
#     More menu as `<a role="menuitem" href="/preload/custom-invite/?vanityName=<slug>">Connect</a>`.
#   * layout B (1 of 3): a top-card `<a aria-label="Invite <Owner> to connect"
#     href="/preload/custom-invite/?vanityName=<slug>">Connect</a>` and NO Connect item in the More
#     menu — so neither layout is "the" layout and both routes have to stay.
#   * DEAD: `driver.get(<that URL>)`. The preload route is an in-app route, not a page. Navigating
#     to it directly now renders a COMPLETELY blank document — empty `<main>`, empty `<body>`, not
#     one control. That is why all three shipped routes missed on every profile: the URL route
#     navigated there, and the More-menu route CLICKED a link to the same place. The link must be
#     clicked in-app, never navigated to.
#
# `_PROFILE_CONNECT_BUTTON_XPATH` above cannot see layout B either: the control is an `<a>`, and
# that chain matches `//main//button` only.
#
# The href is a HARDER #1012 guard than any label. A suggestion-rail control for a stranger carries
# THAT STRANGER's `vanityName`, so requiring the anchor's own slug to equal the target's is
# machine-checkable identity rather than name-matching — and it is checked in Python, so no locator
# literal here names a person and the rail-hazard regression test needs no edit to accommodate it.
_CUSTOM_INVITE_ANCHOR_XPATH = '//a[contains(@href,"custom-invite")]'
_VANITY_NAME_RE = re.compile(r"[?&]vanityName=([^&#]+)", re.IGNORECASE)


def _anchor_invite_slug(element) -> str:
    """The slug an anchor's own custom-invite href names, lowercased.

    `""` when unreadable, and the caller refuses that: a control we cannot attribute is precisely
    the one never to click.
    """
    try:
        href = element.get_attribute("href") or ""
    except Exception:
        return ""
    match = _VANITY_NAME_RE.search(href)
    if not match:
        return ""
    return unquote(match.group(1)).strip().strip("/").lower()


def _click_own_custom_invite_anchor(driver, wait, user_id: int, slug: str) -> bool:
    """Click the TARGET's own custom-invite link and report whether the dialog opened.

    Serves both layouts: the top-card anchor and the More-menu item are the same element shape, so
    one reader covers them and a third rotation between the two costs nothing.

    Refuses every anchor whose `vanityName` is not exactly `slug` — the rail's anchors are that
    check's whole purpose. Exact equality, never a prefix: `chris` must not match `chris-queen`.
    """
    if not slug:
        return False
    try:
        anchors = driver.find_elements(By.XPATH, _CUSTOM_INVITE_ANCHOR_XPATH)
    except Exception as e:
        log_debug(f"Could not enumerate custom-invite anchors: {e}", user_id=user_id,
                  action_type="invite_connect")
        return False

    wanted = slug.strip().strip("/").lower()
    for anchor in anchors:
        if _anchor_invite_slug(anchor) != wanted:
            continue
        try:
            if not anchor.is_displayed():
                continue
            # THIS element, never a re-lookup: re-finding by the XPath would click whichever
            # custom-invite anchor the page happens to yield first, which on a profile carrying the
            # suggestion rail is a stranger's. That re-lookup IS #1012.
            wait.until(EC.element_to_be_clickable(anchor))
            ActionChains(driver).move_to_element(anchor).click().perform()
        except Exception as e:
            log_debug(f"Custom-invite anchor was not clickable: {e}", user_id=user_id,
                      action_type="invite_connect")
            return False
        # The outcome is the gate, never the click (docs/sdui-selenium-notes.md).
        return _connect_dialog_present(driver, wait, user_id)
    return False


# What an out-of-network profile offers INSTEAD of Connect (#1813). `Following` counts as much as
# `Follow` — the #979 ladder's follow rung may already have fired on this target, and a followed
# stranger is no more connectable than an unfollowed one.
_FOLLOW_LABEL_RE = re.compile(r"^follow(?:ing)?(?:\s+(.+))?$", re.IGNORECASE)
# The invite is ALREADY OUT — the ONE vocabulary for that, read by two callers who need opposite
# things from it. `_profile_offers_follow_only` reads it as a DISQUALIFIER: a pending invite is not
# a target fact, it is the ordinary NO_CONNECT_BUTTON_MESSAGE case, whose own text says "invite may
# already be pending". `_pending_invite_affordance` reads the same words as the POSITIVE evidence
# that a send landed (#1867). Both need `invitation sent`, which the top card shows in place of
# `Pending` on some rotations, so it belongs here rather than in a second near-identical regex.
_INVITE_PENDING_LABEL_RE = re.compile(r"^(?:pending|invitation sent|withdraw)\b", re.IGNORECASE)


def _follow_button_names_target(label: str, target_name: str) -> bool:
    """Whether a Follow control can be attributed to THIS loaded profile.

    The mirror of `_connect_button_names_target`, and it has to be: the "People also viewed" rail
    ships a Follow button per card, so an unattributed match would read every rail-bearing profile
    as out of network. A BARE `Follow` is trusted outright for the reason a bare `Connect` is — the
    rail's own controls always carry a name (#1012's 2026-08-03 grounding) — and a named one must
    match the page's own title EXACTLY, never as a prefix.
    """
    match = _FOLLOW_LABEL_RE.match(" ".join((label or "").split()).strip())
    if not match:
        return False
    named = match.group(1)
    if named is None:
        return True
    if not target_name:
        return False
    return " ".join(named.split()).lower() == " ".join(target_name.split()).lower()


def _profile_offers_follow_only(driver, slug: str) -> bool:
    """Whether this profile PROVES it is out of network: Follow on offer, nothing connect-shaped.

    Class B of #1813, measured on `burkegriffin`, `scott-stephenson-` and `aditabraham`: no
    custom-invite anchor, no Connect button, a `Follow` control on the top card. Failing is correct
    for these; what is not correct is grading them as a selector miss, because that arms the miss
    streak and its 6-hour hold — one out-of-network target then brakes the lane for every reachable
    one behind it, and the queue drains slower than it fills.

    Fail-CLOSED, the same posture `_invite_restriction_reason` keeps: every clause has to be
    positively read, so an unreadable page, a page with no attributable Follow, or a slug we cannot
    resolve all fall through to the ordinary miss. This claim ends a target's retries, and a claim
    needs evidence.
    """
    wanted = (slug or "").strip().strip("/").lower()
    if not wanted:
        return False
    try:
        anchors = driver.find_elements(By.XPATH, _CUSTOM_INVITE_ANCHOR_XPATH)
        controls = driver.find_elements(
            By.CSS_SELECTOR, "main button, main a, main [role='button']")[:80]
    except Exception:
        return False
    if any(_anchor_invite_slug(anchor) == wanted for anchor in anchors):
        return False
    if not controls:
        # An empty read is not a reading. A page that rendered nothing says nothing about the
        # target, and calling that "out of network" would retire a reachable person forever.
        return False

    target_name = _target_name_from_title(driver)
    follows = False
    for control in controls:
        label = element_label(control)
        if not label:
            continue
        if _INVITE_PENDING_LABEL_RE.match(label) or _connect_button_names_target(label, target_name):
            return False
        follows = follows or _follow_button_names_target(label, target_name)
    return follows


# The dialog itself. Declared HERE, above the first reader, because two of them need it: the
# restriction reader below and the control scan further down, which searches it first so its budget
# is spent INSIDE the overlay rather than on the page chrome that precedes it in document order
# (#1813).
_CONNECT_DIALOG_CONTAINER_CSS = "[role='dialog'], [role='alertdialog'], dialog"
# How much of the overlay's prose is worth carrying. Long enough for a wall notice and its
# follow-up sentence, short enough that a log line stays one line.
_OVERLAY_TEXT_LIMIT = 400


def _overlay_notice_text(driver) -> str:
    """The words an open dialog is showing, shadow roots included — `""` when there are none.

    The ONE reader of the overlay's prose, deliberately: `_miss_evidence` PRINTS this and
    `_invite_restriction_reason` MATCHES on it, so what a log line shows is byte-for-byte what the
    detector looked at. Two readers would let the log say "weekly invitation limit" while the
    detector, scanning something slightly different, still returned None — which is the exact
    confusion #1813 spent nineteen days in.

    Best-effort: `find_deep_elements` answers `[]` rather than raising when the query cannot run,
    and neither caller may cost the run.
    """
    text = " ".join(_element_text(container)
                    for container in find_deep_elements(driver, _CONNECT_DIALOG_CONTAINER_CSS,
                                                        visible_only=True, limit=3))
    return " ".join(text.split())[:_OVERLAY_TEXT_LIMIT]


# The vocabulary LinkedIn uses when the ACCOUNT, not the profile, is why no dialog rendered. Mirrors
# `invite_limit_signal` in scripts/linkedin_live_validation.py — the probe imports production, never
# the other way round, so the two lists are pinned against each other by a unit test instead.
_INVITE_LIMIT_RE = re.compile(
    r"weekly invitation limit"
    r"|reached the (?:weekly )?limit"
    r"|maximum number of invitations"
    r"|you(?:'|’)?ve (?:used all|reached) your invitation"
    r"|no invitations? (?:left|remaining)"
    r"|try again (?:in|next week)",
    re.IGNORECASE)
_ACCOUNT_RESTRICTED_RE = re.compile(
    r"we(?:'|’)?ve restricted your account"
    r"|your account has been (?:temporarily )?restricted"
    r"|temporarily restricted",
    re.IGNORECASE)


def _invite_restriction_reason(driver) -> "str | None":
    """Which account-level wall the page NAMES, or None.

    Reads `main`, `body` and every open dialog, because the notice renders outside `main` as often
    as in it — and then reads the dialog AGAIN across the shadow boundary (#1813). #1733 moved the
    Connect dialog into an open shadow root and taught only `_connect_dialog_present` to cross it;
    `driver.find_elements` cannot, so a wall notice mounted in that overlay was invisible here. It
    still returned None, which is the ordinary-miss path — so a walled account and a dead selector
    wrote the identical line, and the whole lane read as selector-broken while LinkedIn was simply
    refusing. WHERE a claim is mounted is not evidence about whether it was made.

    Returns None on an unreadable page and that stays deliberate: a restriction is a claim, a claim
    needs evidence, and an unreadable page must fall through to the ordinary miss rather than
    manufacture an account-wide hold out of a failed read. The shadow pass only ADDS text — it can
    turn a None into a named wall, never a named wall into a None.
    """
    chunks = []
    for selector in ("main", "body", _CONNECT_DIALOG_CONTAINER_CSS):
        try:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                text = _element_text(element)
                if text:
                    chunks.append(text)
        except Exception:
            continue
    try:
        overlay = _overlay_notice_text(driver)
    except Exception:
        overlay = ""
    if overlay:
        chunks.append(overlay)
    body = " ".join(chunks)
    if not body.strip():
        return None
    if _ACCOUNT_RESTRICTED_RE.search(body):
        return ACCOUNT_RESTRICTED_MESSAGE
    if _INVITE_LIMIT_RE.search(body):
        return INVITE_LIMIT_REACHED_MESSAGE
    return None


# Exactly what `_invite_restriction_reason` can return, named so the caller's branch is a membership
# test rather than "whatever that function happened to answer". A reason about the ACCOUNT holds the
# lane; a reason about the TARGET (`FOLLOW_ONLY_MESSAGE`) never may.
_ACCOUNT_WALL_REASONS = frozenset({INVITE_LIMIT_REACHED_MESSAGE, ACCOUNT_RESTRICTED_MESSAGE})


# Grounded live 2026-08-29 (#1733): the Connect dialog MOVED INTO AN OPEN SHADOW ROOT (the overlay
# layer hosted on `div.theme--light`), which is the same rotation #1621 found under the share-box
# composer. Its controls are unchanged — `Add a note` / `Send without a note` / `Send invitation`,
# `textarea#custom-message` — but neither XPath nor `driver.find_elements` crosses a shadow
# boundary, so an OPEN dialog read EXACTLY like one that never opened. That is why every route
# reported a miss while the click behind it was working the whole time.
#
# So every lookup from here to the Send click goes through `find_deep_elements`, which means CSS
# only (XPath cannot address a shadow tree at all) and label matching in Python. The XPath locators
# above are kept as the light-DOM first pass — cheap, and still correct for an account that has not
# been moved to the shadow-mounted overlay yet.
_CONNECT_DIALOG_CONTROL_CSS = "button, a, [role='button']"
# `_CONNECT_DIALOG_CONTAINER_CSS` — the dialog the control scan below is scoped to — is declared
# above `_invite_restriction_reason`, which reads the same container for its wall notice.
_SEND_WITHOUT_NOTE_LABEL = "send without a note"
_ADD_NOTE_LABEL = "add a note"
_SEND_INVITATION_LABEL = "send invitation"


def _dialog_control_candidates(driver) -> list:
    """The controls to search for a dialog button, nearest surface first.

    Scoped to the OPEN DIALOG before the document, because `find_deep_elements` stops after `limit`
    matches **in document order** and the overlay is mounted last. On a profile page the first sixty
    visible controls are the global nav, the top card and the "People also viewed" rail, so a
    document-wide scan spent its whole budget before reaching the dialog and reported an open dialog
    as absent — #1813, measured in production 2026-09-01, where the SAME run read
    `Add a note / Send without a note` out of the dialog container while the control scan returned
    the nav bar.

    Scoping is also a harder #1012 guard than any label: a control found inside the invite dialog
    cannot be a rail card's button for a stranger, because the rail is not in the dialog.

    The document-wide pass is kept as the fallback for a rotation that mounts these controls without
    a dialog role — losing that would trade one blind spot for another.
    """
    for container in find_deep_elements(driver, _CONNECT_DIALOG_CONTAINER_CSS,
                                        visible_only=True, limit=3):
        scoped = find_deep_elements(driver, _CONNECT_DIALOG_CONTROL_CSS,
                                    visible_only=True, limit=60, root=container)
        if scoped:
            return scoped
    return find_deep_elements(driver, _CONNECT_DIALOG_CONTROL_CSS, visible_only=True, limit=60)


def _deep_dialog_control(driver, labels: "tuple[str, ...]"):
    """The first visible dialog control matching one of `labels`, shadow roots included.

    Ordered by `labels`, not document order: the caller's first label is its most exact intent, and
    settling for a later one when an earlier matches is how a walk presses the control next to the
    one it wanted (#1012).
    """
    controls = _dialog_control_candidates(driver)
    for wanted in labels:
        for control in controls:
            if element_label(control).startswith(wanted):
                return control
    return None


def _connect_dialog_present(driver, wait, user_id: int) -> bool:
    """Whether the Connect dialog's OWN controls are on screen — light DOM or shadow root."""
    if find_first(driver, wait, _CONNECT_DIALOG_LOCATORS, "Connect invite dialog",
                  required=False, warn_on_miss=False, max_try=1, visible_only=True,
                  user_id=user_id) is not None:
        return True
    return _deep_dialog_control(driver, (_SEND_WITHOUT_NOTE_LABEL, _ADD_NOTE_LABEL)) is not None


# Class C (#1836): a subset of targets render an EMAIL-VERIFICATION variant of the Connect dialog —
# same `Add a note to your invitation?` heading, same `Add a note` / `Send without a note` controls
# _connect_dialog_present already matches, but it refuses to send without the recipient's email. Two
# variants captured production 2026-09-01 (both fixtures below, verbatim):
#
#   verification: "...To verify this member knows you, please enter their email to connect. You can
#                  also include a personal note. Learn why Add a note Send without a note..."
#   ordinary:     "...Personalize your invitation to Kaitlyn Albertoli by adding a note. LinkedIn
#                  members are more likely to accept invitations that include a note...."
#
# The prose is the only thing that differs, so the input is the primary signal and the prose is the
# fallback for a rotation that renders the notice differently but keeps the same input. Both
# variants expose `Send without a note` and only one of them sends, so the control scan cannot tell
# them apart and this read is the only thing that can.
_CONNECT_DIALOG_EMAIL_INPUT_CSS = "input[type='email']"
_CONNECT_DIALOG_WANTS_EMAIL_RE = re.compile(r"enter their email", re.IGNORECASE)
_EMAIL_REDACTION_RE = re.compile(r"\b[^\s@]+@[^\s@]+\b")


def _connect_dialog_wants_email_from_text(text: "str | None") -> "bool | None":
    """Pure text → three-valued reading.

    Split out from `_connect_dialog_wants_email` so the exact production strings above can be
    asserted against it directly, with no driver to mock.

    Three-valued, matching `ThreadState`'s posture: unreadable text is UNKNOWN, never "wants email"
    — an undetected verification variant must fall through to the ordinary send/miss path rather
    than manufacture a false skip.
    """
    normalized = " ".join((text or "").split())
    if not normalized:
        return None
    return bool(_CONNECT_DIALOG_WANTS_EMAIL_RE.search(normalized))


def _find_connect_dialog_email_input(driver: WebDriver) -> "WebElement | None":
    """The OPEN dialog's email input, shadow root included, or None.

    Scoped to the dialog CONTAINER the same way `_overlay_evidence` is, so a rail card's unrelated
    input can never answer this.
    """
    for container in find_deep_elements(driver, _CONNECT_DIALOG_CONTAINER_CSS, visible_only=True,
                                        limit=3):
        found = find_deep_elements(driver, _CONNECT_DIALOG_EMAIL_INPUT_CSS, visible_only=True,
                                   limit=1, root=container)
        if found:
            return found[0]
    return None


def _connect_dialog_wants_email(driver: WebDriver) -> "bool | None":
    """Whether the OPEN Connect dialog is the email-verification variant (issue #1836).

    The input is the primary signal; the prose is the fallback for a rotation that renders the
    notice differently but keeps the same input.

    The prose comes off `_overlay_notice_text` and nowhere else. That function is the ONE reader of
    the overlay's words on purpose — a second reader scanning something slightly different is how a
    log line and a detector come to tell different stories, which is the confusion #1813 spent
    nineteen days in. This detector pays the same tax as `_invite_restriction_reason`: what it
    matched on is byte-for-byte what a miss line would have printed.
    """
    if _find_connect_dialog_email_input(driver) is not None:
        return True
    return _connect_dialog_wants_email_from_text(_overlay_notice_text(driver))


def _fill_connect_dialog_email(field: "WebElement", email: str, user_id: int) -> bool:
    """Type a known email into the OPEN Connect dialog's verification input (issue #1836).

    The caller passes the element that answered, so a shadow-mounted control is never re-found by a
    fresh query that cannot see it (#1733).
    """
    try:
        field.click()
        field.clear()
        field.send_keys(email)
        return True
    except Exception:
        log_warning("Could not type the recipient's email into the Connect dialog",
                    user_id=user_id, action_type="invite_connect")
        return False


def _overlay_evidence(driver) -> "tuple[list[str], str]":
    """What a SHADOW-PIERCING scan can see that the light DOM cannot: controls, then notice text.

    #1733 established that the Connect dialog mounts inside an open shadow root and taught
    `_connect_dialog_present` to cross that boundary. The miss evidence beside it was left on
    `driver.find_elements`, which cannot — so every dump describes the profile page and none
    describes what happened after the click, which is the only interesting part of a miss.

    Two readings, because a miss has two shapes and they need different evidence:

    - **controls** answers "did an overlay render at all". Only labels the light-DOM `main` pass
      cannot reach are worth printing; repeating the profile's own buttons would bury the signal.
    - **text** answers "did it render a wall notice". It comes off `_overlay_notice_text`, which is
      also what `_invite_restriction_reason` matches on since #1813 — so the words a miss line
      prints ARE the words the detector read, and the two can never tell different stories.

    Best-effort, like the rest of the evidence path: `find_deep_elements` returns `[]` rather than
    raising when the query cannot run, and evidence must never cost the run.
    """
    controls: list = []
    for control in find_deep_elements(driver, _CONNECT_DIALOG_CONTROL_CSS,
                                      visible_only=True, limit=60):
        label = element_label(control)
        if label and label not in controls:
            controls.append(_EMAIL_REDACTION_RE.sub("[redacted email]", label[:60]))
        if len(controls) >= 25:
            break
    return controls, _EMAIL_REDACTION_RE.sub("[redacted email]", _overlay_notice_text(driver))


def _miss_evidence(driver) -> str:
    """A one-line description of what the page DID offer, for the total-miss log.

    Twenty identical `NO_CONNECT_BUTTON_MESSAGE` failures over 17 days produced zero diagnosable
    artifacts and needed a live session to explain (#1733). The next rotation should be readable
    from the log line it writes. Best-effort — evidence must never cost the run.

    Reads BOTH document layers (#1813). The light-DOM half describes the profile; the overlay half
    describes the dialog surface, and a miss where those two disagree — affordance present, overlay
    empty — is a different defect from one where neither has anything.
    """
    try:
        anchors = [(a.get_attribute("href") or "")[:120]
                   for a in driver.find_elements(By.XPATH, _CUSTOM_INVITE_ANCHOR_XPATH)[:5]]
    except Exception:
        anchors = []
    try:
        labels = []
        for control in driver.find_elements(
                By.CSS_SELECTOR, "main button, main a, main [role='button']")[:60]:
            label = (control.get_attribute("aria-label") or control.text or "").strip()
            if label and label not in labels:
                labels.append(label[:60])
            if len(labels) >= 25:
                break
    except Exception:
        labels = []
    try:
        overlay_controls, overlay_text = _overlay_evidence(driver)
    except Exception:
        overlay_controls, overlay_text = [], ""
    seen = {label.lower() for label in labels}
    overlay_only = [label for label in overlay_controls if label not in seen]
    return (f"custom-invite anchors={anchors} main controls={labels} "
            f"overlay controls={overlay_only} overlay text={overlay_text!r}")


def _open_connect_invite_dialog(driver, wait, user_id: int,
                                profile_url: str) -> "tuple[bool, str | None]":
    """Open the Connect invite dialog for the profile at `profile_url`.

    Four routes, cheapest and safest first (re-grounded 2026-08-29, #1733):

    1. the target's OWN custom-invite anchor already on the profile page — layout B's top-card
       `<a>`, which the button route below cannot see because it is not a `<button>`;
    2. the direct top-card Connect BUTTON (#1734), for the accounts that render one — attributed to
       the target by its own label (`_connect_button_names_target`) rather than excluded outright,
       since LinkedIn now phrases the target's OWN button the same way as a rail stranger's (#1790);
    3. the More menu, then the target's own custom-invite anchor inside it — layout A, where the
       top card carries no Connect control at all;
    4. navigating the custom-invite URL, last and expected to fail: that route is an in-app route,
       and a direct `driver.get` of it now renders a blank document. It is kept only so an account
       for which it still works is not regressed, and it is why routes 1 and 3 CLICK the link.

    Returns `(opened, reason)`. `opened` is True only when the dialog's own controls are provably
    present — a landed click is never success. False is an ordinary outcome (invite already pending,
    Connect not offered, or the SDUI rotated again) and is why the total miss is a WARNING, not an
    error (issue #571).

    `reason` is None for that ordinary miss, and otherwise names one of the two failures that are
    NOT a miss and must not be graded as one. Each has a different owner (#1813):

    * an account-level wall the page NAMES (`INVITE_LIMIT_REACHED_MESSAGE` /
      `ACCOUNT_RESTRICTED_MESSAGE`) — the ACCOUNT is stopped, so the caller holds the whole lane and
      the target keeps its turn (#1733);
    * `FOLLOW_ONLY_MESSAGE` — the TARGET is out of network, so the caller retires this one row and
      touches neither the streak nor the hold.
    """
    slug = profile_slug(profile_url)

    if profile_url != driver.current_url:
        driver.get(profile_url)

    if _click_own_custom_invite_anchor(driver, wait, user_id, slug):
        log_info("Connect dialog opened via the profile's own custom-invite link")
        return True, None

    if _click_own_connect_button(driver, wait, user_id):
        log_info("Connect dialog opened via the profile page's direct Connect button")
        return True, None

    if click_first(driver, wait, _PROFILE_MORE_MENU_LOCATORS, "Profile More menu",
                   required=False, warn_on_miss=False, max_try=1, use_action_chain=True,
                   user_id=user_id) is not None:
        # The menu's Connect item is the same slug-bearing anchor as layout B's, so it goes through
        # the same attribution rather than a locator that would click whichever menu item matched.
        if _click_own_custom_invite_anchor(driver, wait, user_id, slug):
            log_info("Connect dialog opened via the profile More menu")
            return True, None
        item = click_first(driver, wait, _CONNECT_MENU_ITEM_LOCATORS, "Connect menu item",
                           required=False, warn_on_miss=False, max_try=1, use_action_chain=True,
                           user_id=user_id)
        if item is not None and _connect_dialog_present(driver, wait, user_id):
            log_info("Connect dialog opened via the profile More menu")
            return True, None

    # Taken HERE, while the PROFILE is still loaded: route 4 navigates away to a page that renders
    # nothing, and evidence gathered there would describe the blank page rather than the miss.
    evidence = _miss_evidence(driver)
    restriction = _invite_restriction_reason(driver)
    # Read here for the same reason the evidence is, and it also SAVES route 4: a profile carrying
    # no connect affordance at all has nothing for the custom-invite URL to preload, so navigating
    # there would spend a page load to re-learn what the top card already said (#1813). A named
    # account wall wins — that is about us, not them, and this target is still owed its turn.
    follow_only = restriction is None and _profile_offers_follow_only(driver, slug)

    if slug and restriction is None and not follow_only:
        driver.get(_CONNECT_INVITE_URL.format(slug=slug))
        if _connect_dialog_present(driver, wait, user_id):
            log_info("Connect dialog opened via the custom-invite URL")
            return True, None
        # #1733 called this route's page blank, measured with light-DOM reads — which is exactly
        # what a shadow-mounted overlay looks like. If the in-app route DID render something, this
        # is the only place it can be seen, so the evidence is extended rather than discarded.
        try:
            url_controls, url_text = _overlay_evidence(driver)
        except Exception:
            url_controls, url_text = [], ""
        evidence = f"{evidence} | after url route: controls={url_controls} text={url_text!r}"

    if restriction:
        # INFO, not a warning: this is the detector working. The hold the caller sets is the record
        # that matters, and warning here would file a grouped defect for an account fact.
        log_info(f"No Connect dialog because the account is walled: {restriction}")
        return False, restriction

    if follow_only:
        # INFO, not a warning, for the reason above: nothing here is broken. Warning would file one
        # grouped defect per out-of-network person in the queue, and the queue is full of them.
        log_info(f"No Connect dialog — this profile offers Follow only (out of network). {evidence}")
        return False, FOLLOW_ONLY_MESSAGE

    log_warning("No route opened the Connect invite dialog for this profile",
                user_id=user_id, action_type="invite_connect")
    log_info(f"Connect-dialog miss evidence for {profile_url}: {evidence}")
    return False, None


# The bare-send control is the dialog's own word for "no note is on offer here": a quota-spent
# dialog renders it and NO Add-a-note (both labels live-grounded 2026-08-03,
# docs/sdui-selenium-notes.md). Same `contains` form _submit_connect_invite clicks, so the
# cross-check below can never disagree with the send that immediately follows it.
_SEND_WITHOUT_NOTE_XPATH = '//button[contains(@aria-label,"Send without a note")]'
_CONNECT_BARE_SEND_LOCATORS = [(By.XPATH, _SEND_WITHOUT_NOTE_XPATH)]

_CONNECT_NOTE_BUTTON_LOCATORS = [
    (By.XPATH, '//button[contains(@aria-label,"Add a note")]'),
    (By.XPATH, '//button[normalize-space()="Add a note"]'),
]


# The note field mounts INSIDE the Connect dialog, and that dialog mounts in an OPEN SHADOW ROOT —
# where an XPath cannot reach it at all. So the note lookup is CSS through `find_deep_elements`, the
# same way #1813 reaches the dialog's buttons; the XPath below is kept only as the light-DOM
# fallback. Until #1841 the note was looked up by XPath alone and EVERY invite shipped noteless.
_CONNECT_NOTE_INPUT_CSS = "textarea#custom-message"
# Only ever applied INSIDE the dialog container. A bare `textarea` matched document-wide is how a
# personalised note gets typed into some other composer on the page (#1012); inside the open dialog
# it can only be the note field, which is what keeps this safe when LinkedIn rotates the id away.
_CONNECT_NOTE_INPUT_FALLBACK_CSS = "textarea, [contenteditable='true']"
_CONNECT_NOTE_TEXTAREA_XPATH = '//textarea[@id="custom-message"]'

# The note field renders in RESPONSE to the Add-a-note click, so the first query can arrive a beat
# early. `find_deep_elements` is one JS pass with no wait of its own — unlike the XPath call it
# replaces, which carried the `wait`. This is that wait.
_NOTE_INPUT_POLL_ATTEMPTS = 4
_NOTE_INPUT_POLL_SECONDS = 0.5


def _deep_dialog_input(driver, css: str = _CONNECT_NOTE_INPUT_CSS,
                       fallback_css: str = _CONNECT_NOTE_INPUT_FALLBACK_CSS):
    """The dialog's own text field matching `css`, shadow roots included.

    The input half of `_deep_dialog_control`, and the same three rules:

    - **Container-scoped first.** `find_deep_elements` stops after `limit` matches in DOCUMENT
      order and the overlay is mounted last, so a document-wide scan can spend its budget on page
      chrome before reaching the dialog (#1813). Scoping is also a harder #1012 guard than any
      selector: a field found inside the invite dialog cannot be another composer on the page.
    - **Document-wide only for the EXACT selector.** A rotation that drops the dialog role must not
      lose the field, but the broad fallback is unambiguous only inside the dialog, so it never
      leaves it.
    - **Return the element the query answered with.** The caller must type into THAT handle: a
      shadow-mounted field cannot be re-found by an XPath that never saw it (#1733), which is the
      trap that produced #1841.

    #1836 needs the email input of this same dialog; it reuses this with its own selectors rather
    than growing a second helper.

    Args:
        driver: The Selenium driver.
        css: The exact CSS for the wanted field. **CSS only** — XPath cannot address a shadow tree.
        fallback_css: A broader selector, tried only within the dialog container.

    Returns:
        The matching element, or None when the dialog never rendered one.
    """
    for attempt in range(_NOTE_INPUT_POLL_ATTEMPTS):
        containers = find_deep_elements(driver, _CONNECT_DIALOG_CONTAINER_CSS,
                                        visible_only=True, limit=3)
        for selector in (css, fallback_css):
            for container in containers:
                found = next(iter(find_deep_elements(driver, selector, visible_only=True,
                                                     limit=2, root=container)), None)
                if found is not None:
                    return found
        found = next(iter(find_deep_elements(driver, css, visible_only=True, limit=2)), None)
        if found is not None:
            return found
        if attempt + 1 < _NOTE_INPUT_POLL_ATTEMPTS:
            time.sleep(_NOTE_INPUT_POLL_SECONDS)
    return None


def _add_connect_note(driver, wait, message: str, user_id: int) -> bool:
    """Type a personalized note into an OPEN Connect dialog. Best-effort by design (issue #573):
    LinkedIn hides the note affordance once a free account's personalized-invite quota is spent, and
    a note that can't be attached must not cost us the invite — the caller sends it bare instead.
    The note is stripped of non-BMP characters first because ChromeDriver's send_keys raises on the
    emoji an AI-written note routinely carries.

    A MISSING affordance is not a failure at all (issue #1039). It is the quota-spent no-op this
    docstring already describes, the fallback is in hand, and warning on it filed a fingerprinted
    defect for working behaviour once per lost note — so it is DEBUG, and the bare-send control the
    dialog still shows is what says which no-op it was. A step that fails AFTER the affordance
    answered is a genuine degraded path and still warns with `exc=`.
    """
    note_button = (find_first(driver, wait, _CONNECT_NOTE_BUTTON_LOCATORS, "Add a note button",
                              required=False, warn_on_miss=False, max_try=1, visible_only=True,
                              user_id=user_id)
                   or _deep_dialog_control(driver, (_ADD_NOTE_LABEL,)))
    if note_button is None:
        if (find_first(driver, wait, _CONNECT_BARE_SEND_LOCATORS, "Send without a note",
                       required=False, warn_on_miss=False, max_try=1, visible_only=True,
                       user_id=user_id) is not None
                or _deep_dialog_control(driver, (_SEND_WITHOUT_NOTE_LABEL,)) is not None):
            log_debug("Connect dialog offers no Add-a-note affordance (personalized-invite quota "
                      "spent) — sending the invite bare", user_id=user_id,
                      action_type="invite_connect")
        else:
            # Not the quota case: the dialog proven open moments ago no longer shows either of its
            # controls. This is DEBUG too, because the invite it costs us is the ONE thing
            # _submit_connect_invite is about to log as a warning — warning here would file a second
            # grouped issue for that same lost invite, which is exactly what #1038 fixed.
            log_debug("Connect dialog is no longer showing its own controls; attaching no note",
                      user_id=user_id, action_type="invite_connect")
        return False

    try:
        # The affordance answered a moment ago, so failing here is a real degraded path — it raises
        # into the warning below rather than reading as "not on offer". THE ELEMENT THAT ANSWERED is
        # what gets clicked: a shadow-mounted control cannot be re-found by the XPath that never saw
        # it (#1733).
        note_button.click()

        # Shadow-aware FIRST, light DOM second: the dialog this runs against mounts its textarea in
        # a shadow root, where the XPath below cannot see it (#1841). The XPath stays for the
        # rotations that still render the field in the light DOM.
        message_box = _deep_dialog_input(driver)
        if message_box is None:
            message_box = click_element_wait_retry(
                driver, wait, _CONNECT_NOTE_TEXTAREA_XPATH, "Finding Message Box",
                max_retry=1, use_action_chain=True)
        else:
            message_box.click()
        try:
            message_box.clear()
        except Exception:
            # A `contenteditable` note field is not clearable and opens empty anyway, so this is a
            # no-op — never a reason to drop the note the whole lane exists to send.
            log_debug("Note field would not clear; typing into it as-is", user_id=user_id,
                      action_type="invite_connect")

        for _ in range(3):
            if len(message) > CONNECT_NOTE_MAX_CHARS:
                message = get_ai_message_refinement(message, CONNECT_NOTE_MAX_CHARS)
            else:
                break

        message_box.send_keys(strip_non_bmp(message)[:CONNECT_NOTE_MAX_CHARS])

        # The Send button only enables once the textarea has registered input.
        time.sleep(2)
        log_info("Added note to the connection request")
        return True
    except Exception as e:
        log_warning("Could not attach a note to the connection request; sending it without one",
                    exc=e, user_id=user_id, action_type="invite_connect")
        return False


# The Send button's aria-label differs between the bare dialog and the one carrying a note, and a
# note attempt can leave the dialog in either state — so both are tried, preferred label first.
_SEND_INVITE_XPATHS = ('//button[contains(@aria-label,"Send invitation")]',
                       _SEND_WITHOUT_NOTE_XPATH)


# Fallback rungs for the Send control (2026-12-28; locators unverified against the live DOM — the
# `li_at` was rejected, so no probe could run). Every one is scoped to the OPEN DIALOG, never the
# page, and matches the control's WHOLE visible text or `aria-label` (or, for the two long labels
# only, an `aria-label` prefix such as "Send invitation to <name>"): a control whose label names a
# different action or entity is never pressed (#1012).
# Only a dialog that is the INVITE dialog (it says "invitation" / "Add a note", or holds the note
# field) counts, so another open dialog's bare `Send` can never answer (#1012).
_SEND_FALLBACK_DIALOG_XPATH = (
    "//*[(@role='dialog' or @role='alertdialog' or self::dialog) and "
    "(contains(normalize-space(.),'invitation') or contains(normalize-space(.),'Add a note') "
    "or .//textarea)]")
_SEND_FALLBACK_PREFIX_LABELS = ("Send invitation", "Send without a note")
_SEND_FALLBACK_NOTE_ORDER = ("Send invitation", "Send now", "Send", "Send without a note")


def _send_fallback_labels(with_note: bool) -> "tuple[str, ...]":
    """The fallback Send labels, the one this dialog state most likely wants first."""
    if with_note:
        return _SEND_FALLBACK_NOTE_ORDER
    return ("Send without a note",) + tuple(
        label for label in _SEND_FALLBACK_NOTE_ORDER if label != "Send without a note")


def _send_fallback_xpath(label: str) -> str:
    """XPath for a button-ish element INSIDE the dialog whose whole text/aria-label is `label`."""
    clauses = [f"normalize-space(.)='{label}'", f"normalize-space(@aria-label)='{label}'"]
    if label in _SEND_FALLBACK_PREFIX_LABELS:
        clauses.append(f"starts-with(normalize-space(@aria-label),'{label}')")
    return (f"{_SEND_FALLBACK_DIALOG_XPATH}//*[(self::button or @role='button') "
            f"and ({' or '.join(clauses)})]")


def _scoped_dialog_control(driver, labels: "tuple[str, ...]"):
    """The first control INSIDE an open dialog whose whole label is one of `labels`, else None."""
    for container in find_deep_elements(driver, _CONNECT_DIALOG_CONTAINER_CSS,
                                        visible_only=True, limit=3):
        controls = find_deep_elements(driver, _CONNECT_DIALOG_CONTROL_CSS, visible_only=True,
                                      limit=60, root=container)
        for wanted in labels:
            for control in controls:
                if element_label(control) == wanted:
                    return control
    return None


def _click_send_fallback(driver, user_id: int, with_note: bool) -> "tuple[bool, Exception | None]":
    """Press the dialog's Send control by role + visible text, light DOM then shadow roots.

    No waits: the dialog is already proven open, so a miss here is a miss, and every rung before this
    one has already spent its timeout. Returns `(clicked, last_error)`.
    """
    last_error: Exception = None
    labels = _send_fallback_labels(with_note)
    for label in labels:
        try:
            candidates = driver.find_elements(By.XPATH, _send_fallback_xpath(label))
        except WebDriverException as e:
            last_error = e
            continue
        for element in candidates:
            try:
                if not element.is_displayed():
                    continue
                element.click()
                log_info("Found Send Connection Button by role/text fallback and clicked it")
                return True, None
            except WebDriverException as e:  # stale or intercepted: try the next candidate
                last_error = e

    # DIALOG-SCOPED ONLY, never the document-wide fallback `_deep_dialog_control` allows: a bare
    # `Send` is a label a feed card and a messaging form also carry (#1012).
    exact = tuple(label.lower() for label in labels)
    for attempt in range(2):
        send = _scoped_dialog_control(driver, exact)
        if send is None:
            break
        try:
            send.click()
            log_info("Found Send Connection Button by exact label in the dialog's shadow root "
                     "and clicked it")
            return True, None
        except StaleElementReferenceException as e:
            last_error = e
            if attempt == 0:
                continue
        except WebDriverException as e:
            last_error = e
            break
    return False, last_error


_NAME_TAIL_RE = re.compile(r"\b(to|for|with)\b .*$")


def _dialog_control_labels(driver, limit: int = 12) -> "list[str]":
    """The labels the open dialog's controls answer to — evidence for the next locator grounding.

    Carried on the miss warning as context (not in its message, so the dedup key stays stable). Never
    raises: this is diagnostics on a path that is already failing.
    """
    try:
        labels = (element_label(c) for c in _dialog_control_candidates(driver))
        # "send invitation to <member name>" carries a third party's name: keep the verb, drop the rest.
        return [_NAME_TAIL_RE.sub(r"\1 …", label)[:40] for label in labels if label][:limit]
    except Exception:
        return []


def _submit_connect_invite(driver, wait, user_id: int, with_note: bool) -> bool:
    """Click Send on the open Connect dialog. False only when NEITHER Send affordance is clickable,
    which loses the invite outright — logged as a warning that escalates on repeat (#3112).

    A `StaleElementReferenceException` is a DIFFERENT failure than a missing button: the dialog's
    own animation (or the note step just before this) can swap the Send button's DOM node out from
    under `click_element_wait_retry` between it locating the element and clicking it —
    `click_element_wait_retry` itself never retries that case (issue #1745). One re-locate-and-click
    attempt per label rides that race out before it is treated as "no Send button at all".
    """
    xpaths = _SEND_INVITE_XPATHS if with_note else tuple(reversed(_SEND_INVITE_XPATHS))
    last_error: Exception = None
    for xpath in xpaths:
        for attempt in range(2):
            try:
                click_element_wait_retry(driver, wait, xpath, "Finding Send Connection Button",
                                         max_retry=1, use_action_chain=True)
                log_info("Found Send Connection Button and clicked it")
                return True
            except StaleElementReferenceException as e:
                last_error = e
                if attempt == 0:
                    log_debug("Send button went stale mid-click — retrying", user_id=user_id,
                             action_type="invite_connect")
                    continue
            except Exception as e:
                last_error = e  # wrong label for this dialog state — try the other one
                break

    # The same two labels, across the shadow boundary the XPaths above cannot cross (#1733). The
    # preference order still follows `with_note`, so the two passes can never disagree about which
    # Send this dialog state wants.
    labels = ((_SEND_INVITATION_LABEL, _SEND_WITHOUT_NOTE_LABEL) if with_note
              else (_SEND_WITHOUT_NOTE_LABEL, _SEND_INVITATION_LABEL))
    for attempt in range(2):
        send = _deep_dialog_control(driver, labels)
        if send is None:
            break
        try:
            send.click()
            log_info("Found Send Connection Button in the dialog's shadow root and clicked it")
            return True
        except StaleElementReferenceException as e:
            last_error = e
            if attempt == 0:
                log_debug("Shadow-mounted Send button went stale mid-click — retrying",
                          user_id=user_id, action_type="invite_connect")
                continue
        except Exception as e:
            last_error = e
            break

    # Last rungs of the chain (2026-12-28): the same dialog's controls by ROLE and VISIBLE TEXT
    # rather than by a `<button aria-label=...>` shape, for a rotation that renders Send as a
    # `role=button` element or labels it plainly `Send` / `Send now`. Everything above ran first, so
    # a dialog that still answers to the old shapes behaves exactly as before.
    clicked, fallback_error = _click_send_fallback(driver, user_id, with_note)
    if clicked:
        return True
    last_error = fallback_error or last_error

    # A WARNING, not an error (#3112): the caller counts this toward the miss streak, whose hold
    # is the brake (#3096), and the FAILURE row it writes is the record of the lost invite. An
    # ERROR with exc= filed a grouped TimeoutException per lost invite even while the hold was
    # doing its job. A run of them that outlasts the hold still escalates (once is a warning,
    # repeatedly is a defect).
    log_warning("Failed to send the connection request (no Send button on the open Connect dialog)",
                exc=last_error, user_id=user_id, action_type="invite_connect",
                dialog_controls=_dialog_control_labels(driver))
    return False


# LinkedIn's email-verification challenge (#1867): the dialog asks for the member's email address,
# still renders `Send without a note`, still accepts the click, and sends nothing. Matched against
# `_overlay_notice_text` — the same reading `_invite_restriction_reason` uses — so a log line and
# this detector can never tell different stories about what the overlay said.
_EMAIL_CHALLENGE_RE = re.compile(
    r"enter (?:their|his|her|the member(?:'|’)?s) email"
    r"|verify this member knows you"
    r"|enter (?:an |the )?email address to connect",
    re.IGNORECASE)

# The profile's OWN top card — the one container the confirmation read may look in. `main` is not
# it: the "People also viewed" / "More profiles for you" rails are inside `main` too, they are
# visible, and their cards come LATER in document order, so any control budget spread over `main` is
# a coin toss and a rail card's bare `Pending` would write a false send (#1012, in a read).
#
# Grounded live on `https://www.linkedin.com/in/harshal-karanpuriya/`, 2026-09-01:
#
#   h1 in document: 0        <- there is NO h1 anywhere on a profile
#   first h2 in main: "Harshal Karanpuriya"
#   sections in main: 7, of which 2 contain the name node
#     outer wrapper: 253 controls   <- spans most of `main`, rail included
#     real top card:  15 controls
#
# So the heading is an **h2**, and the card is the DEEPEST section containing it. Every section
# containing one node is an ancestor of the next, so `find_deep_elements` document order runs
# outermost-to-innermost and the LAST match is the innermost. Taking the first would scan the
# 253-control wrapper — the rail-in-the-read-window hazard, arrived at by a different door.
_PROFILE_TOP_CARD_CSS = "main section"
_PROFILE_NAME_HEADING_CSS = "h2"
_PROFILE_TOP_CARD_CONTROL_CSS = "button, a, [role='button']"
_PROFILE_SECTION_SCAN_LIMIT = 12
# Slack inside the right container, not a fence: the measured card carries 15 controls, half of
# them the 0x0 sticky-header duplicates `visible_only` discards.
_PROFILE_TOP_CARD_CONTROL_LIMIT = 30
# The pending affordance's own vocabulary, plus punctuation — everything a label can say WITHOUT
# naming anybody. Subtracting it leaves the residue: empty for a bare control, otherwise the person
# it belongs to. Subtraction rather than parsing a trailing name is what makes `Pending, click to
# withdraw` read as bare instead of as an invite pending for somebody called "withdraw".
#
# English-only, so a localized account reads every send as `unconfirmed` — fail-closed, and visible
# as a `reason=unconfirmed` rate rather than as false sends. Watch that rate after deploy.
_PENDING_LABEL_VOCABULARY_RE = re.compile(
    r"\b(?:pending|invitation|invite|sent|click|to|withdraw|the|your)\b|[^\w\s]", re.IGNORECASE)
# The confirmation reads get their OWN short wait. `_connect_dialog_present` goes through
# `find_first`, which blocks on `wait.until`, so reusing the session wait (10 s) would spend a full
# timeout per negative check. Worst case here is bounded at **3 x 3 s + 2 x 1 s = 11 s** of held
# browser session, and only on the unconfirmed path; a confirmed send returns on the first read.
# That matters because this fires most often exactly when LinkedIn is challenging, and every
# Selenium lane draws from the same fixed pool of Chrome slots.
_INVITE_CONFIRM_ATTEMPTS = 3
_INVITE_CONFIRM_READ_TIMEOUT_SECONDS = 3
_INVITE_CONFIRM_SETTLE_SECONDS = 1

# Every result that means OUR INVITATION IS OUT — the `connection_requests` row, which fails CLOSED,
# so only positively-read evidence is in it (#1867). Whether the account's pacing envelope was spent
# is a DIFFERENT question, answered by the Send click rather than by any verdict, so it is not a set.
_INVITE_SENT_RESULTS = frozenset({CONNECTION_REQUEST_SENT_MESSAGE, INVITE_ALREADY_PENDING_MESSAGE})


def _pending_button_names_target(label: str, target_name: str) -> bool:
    """Whether a pending-invite affordance can be attributed to THIS loaded profile.

    A bare `Pending` / `Invitation sent` / `Withdraw` is trusted, because the caller has already
    proven the container is the target's own card. A NAMED one must match the page's own title
    exactly, and an unreadable title refuses it: this is the positive half of a fail-closed verdict,
    so a guess here writes a row we cannot take back (#1867).
    """
    if not _INVITE_PENDING_LABEL_RE.match(" ".join((label or "").split()).strip()):
        return False
    residue = _pending_label_residue(label)
    if not residue:
        return True
    return bool(target_name) and residue == _pending_label_residue(target_name)


def _pending_label_residue(text: str) -> str:
    """What a label says once the pending vocabulary and punctuation are subtracted, normalized.

    Both sides of the comparison go through it, so a hyphen or a comma cannot be the reason a
    genuine send reads as unconfirmed.
    """
    return " ".join(_PENDING_LABEL_VOCABULARY_RE.sub(" ", text or "").split()).lower()


def _heading_names_target(heading_text: str, target_name: str) -> bool:
    """Whether a section heading names the loaded profile.

    Whole-name prefix rather than pure equality: the heading and the page `<title>` are two
    different renderings of one person, and a card headed "Jane Doe, MBA" under a title of
    "Jane Doe" is the same card. REASONED, not measured — the one profile this was grounded on
    matched exactly — and bounded on a word boundary so "Jan" can never match "Jane Doe".

    Deliberately not the reverse: the title is already stripped to the bare name, so a heading
    SHORTER than it is a different node and refuses.
    """
    heading = " ".join((heading_text or "").split()).lower()
    wanted = " ".join((target_name or "").split()).lower()
    if not heading or not wanted:
        return False
    return heading == wanted or heading.startswith(wanted + " ") or heading.startswith(wanted + ",")


def _target_top_card(driver: WebDriver, target_name: str) -> "WebElement | None":
    """The DEEPEST section that carries the loaded profile's own name heading, or None.

    Deepest, not first: two sections contain the name node on a real profile and the outer one is a
    253-control wrapper spanning most of `main`, rail included. Reading that wrapper is the
    #1012-in-a-read hazard the scope exists to close, so the innermost is the only safe fence.

    Fails closed — no title, no section, no matching heading all answer None, and the verdict falls
    to `unconfirmed`, which is never a send.
    """
    if not target_name:
        return None
    deepest = None
    for container in find_deep_elements(driver, _PROFILE_TOP_CARD_CSS, visible_only=True,
                                        limit=_PROFILE_SECTION_SCAN_LIMIT):
        for heading in find_deep_elements(driver, _PROFILE_NAME_HEADING_CSS, visible_only=True,
                                          limit=2, root=container):
            if _heading_names_target(element_label(heading), target_name):
                deepest = container  # sections containing one node nest; the last is the innermost
                break
    return deepest


def _invite_is_pending(driver: WebDriver, user_id: int) -> bool:
    """`_pending_invite_affordance`, guarded, for callers outside the confirmation loop's own guard.

    A read that throws is "no evidence", never an escape: the caller's next step is a decision about
    a row, and an exception there would skip it entirely.
    """
    try:
        return _pending_invite_affordance(driver)
    except WebDriverException as e:
        log_debug(f"Could not read the top card for a pending invite: {e}", user_id=user_id,
                  action_type="invite_connect")
        return False


def _pending_invite_affordance(driver: WebDriver) -> bool:
    """Whether the target's OWN top card now shows the invite as pending.

    The outcome half of the #1013 rule this lane broke: success is the outcome being present, never
    a click having landed. Reads through `find_deep_elements` because the card can be mounted in the
    same open shadow root the Connect dialog moved into (#1733) — CSS-only, since XPath cannot
    address a shadow tree at all.

    Fails CLOSED at every step: no attributable card, no controls, no attributable label all answer
    False. An unreadable page is not a send.
    """
    target_name = _target_name_from_title(driver)
    card = _target_top_card(driver, target_name)
    if card is None:
        return False
    controls = find_deep_elements(driver, _PROFILE_TOP_CARD_CONTROL_CSS, visible_only=True,
                                  limit=_PROFILE_TOP_CARD_CONTROL_LIMIT, root=card)
    return any(_pending_button_names_target(element_label(control), target_name)
               for control in controls)


# The ONE map from a confirmation verdict to the operator-facing sentence the rest of the rail
# passes around. The ENUM is what the code branches on — a copy-edit to one of these sentences must
# never be able to change whether an irreversible row is written — and the enum's own value is the
# stable dashboard word. `test_every_outcome_has_a_message_and_a_dashboard_word` keeps it total.
_OUTCOME_MESSAGES = {
    InviteOutcome.SENT: CONNECTION_REQUEST_SENT_MESSAGE,
    InviteOutcome.ALREADY_PENDING: INVITE_ALREADY_PENDING_MESSAGE,
    InviteOutcome.EMAIL_CHALLENGE: INVITE_EMAIL_CHALLENGE_MESSAGE,
    InviteOutcome.UNCONFIRMED: INVITE_UNCONFIRMED_MESSAGE,
    InviteOutcome.INVITE_LIMIT: INVITE_LIMIT_REACHED_MESSAGE,
    InviteOutcome.ACCOUNT_RESTRICTED: ACCOUNT_RESTRICTED_MESSAGE,
}
# The wall reader answers in messages; this is the only place they become verdicts. Total over
# `_ACCOUNT_WALL_REASONS`, which is the complete range of `_invite_restriction_reason`.
_RESTRICTION_OUTCOMES = {
    INVITE_LIMIT_REACHED_MESSAGE: InviteOutcome.INVITE_LIMIT,
    ACCOUNT_RESTRICTED_MESSAGE: InviteOutcome.ACCOUNT_RESTRICTED,
}


def _confirm_invite_outcome(driver: WebDriver, user_id: int) -> InviteOutcome:
    """What the page says happened after Send was clicked — the verdict, in place of the click.

    A click that does not raise is not an invitation (#1867). Three-valued, and never `sent` on an
    unreadable page: a false negative costs one retry, a false positive costs a row the account
    owner cannot reconcile against LinkedIn's own sent list.

    * `SENT` — the dialog is GONE **and** the target's own top card shows the invite pending. Both,
      because either alone is satisfied by a dialog that closed on a refusal.
    * `EMAIL_CHALLENGE` — the overlay wants the member's email address. Expected and named, so
      DEBUG: a repeated `log_warning` re-emits at ERROR and files one grouped `$exception`
      (`src/cqc_lem/utilities/CLAUDE.md`), i.e. one page per unverifiable person in the queue.
    * `INVITE_LIMIT` / `ACCOUNT_RESTRICTED` — a wall can surface AFTER the click as easily as
      before it, and it is about the ACCOUNT, so it holds the lane rather than paging.
    * `UNCONFIRMED` — the click landed and nothing could be read. Genuinely anomalous, so it takes
      the one `log_warning`.
    """
    wait = WebDriverWait(driver, _INVITE_CONFIRM_READ_TIMEOUT_SECONDS)
    for attempt in range(_INVITE_CONFIRM_ATTEMPTS):
        if attempt:
            time.sleep(_INVITE_CONFIRM_SETTLE_SECONDS)
        try:
            # Positive evidence first: a landed invite is the one reading no other state can
            # imitate. The WHOLE attempt is guarded, because this reads the top card WHILE it
            # re-renders behind a dismissing dialog — the likeliest StaleElementReference site in
            # the flow, and an escape here would skip the retry, skip the verdict, and lose the one
            # `log_warning` this path owes. A failed read is that attempt answering "no evidence".
            confirmed = (not _connect_dialog_present(driver, wait, user_id)
                         and _pending_invite_affordance(driver))
            overlay = "" if confirmed else _overlay_notice_text(driver)
        except WebDriverException as e:
            log_debug(f"Could not read the page while confirming the invite: {e}",
                      user_id=user_id, action_type="invite_connect")
            continue
        if confirmed:
            log_info("Connection request confirmed — the profile now shows the invite pending",
                     user_id=user_id, action_type="invite_connect")
            return InviteOutcome.SENT
        if _EMAIL_CHALLENGE_RE.search(overlay):
            log_debug("Invitation needs this member's email address before LinkedIn will send it; "
                      "not recording it as sent", user_id=user_id, action_type="invite_connect")
            return InviteOutcome.EMAIL_CHALLENGE
        # A wall can surface AFTER the click as easily as before it, and `unconfirmed` would page
        # for a state we understand — the same noise argument that keeps the challenge at DEBUG.
        # The reader is the one the pre-click path already trusts with this decision, and it still
        # answers None on an unreadable page, so nothing here manufactures a hold.
        restriction = _invite_restriction_reason(driver)
        if restriction:
            log_debug(f"LinkedIn refused the invitation after Send: {restriction}",
                      user_id=user_id, action_type="invite_connect")
            return _RESTRICTION_OUTCOMES[restriction]
    log_warning("Send was clicked but the invitation could not be confirmed; leaving the request "
                "unsent rather than recording a send we cannot see", user_id=user_id,
                action_type="invite_connect")
    return InviteOutcome.UNCONFIRMED


def invite_to_connect_now(user_id: int, profile_url: str, message: str = None,
                          recipient_email: "str | None" = None,
                          session: "tuple[WebDriver, WebDriverWait] | None" = None) -> "tuple[bool, str]":
    """Core connect-invite send: open the profile, click Connect (+ optional note), log the result.
    Returns (sent, result_message) — the message is the failure reason when `sent` is False, which
    the proactive flow stores on the request row (issue #623). Shared by invite_to_connect (reactive
    profile-viewer flow) and send_connection_request (issue #398 approval-gated proactive flow) so
    both use the same send + log path (mirrors send_dm_now). Re-raises LinkedInRateLimited when the
    kill-switch / 429 breaker is open so callers can defer rather than record a false failure.

    `recipient_email` (issue #1836) is used ONLY when the dialog that opens turns out to be the
    email-verification variant; `invite_to_connect` and `send_roster_connect_invite` never pass one,
    so this defaults to None and their callers are unchanged.

    `session` is an open, signed-in `(driver, wait)` the caller owns: no login happens here and the
    browser is left open. `send_connection_request_batch` uses it to send several invites in one.
    """
    # The note is LLM-authored and goes verbatim to a named human, so it answers to the same gate as
    # a DM (#1963). The VERDICT differs, though, and that is the whole point: a DM *is* its body, so
    # a refused body means there is nothing to send — but a note is an optional extra on an invite we
    # already decided to send, and #573 already built the bare-send path for exactly this. Dropping
    # the note keeps the invite; refusing the invite would throw away a good one over a bad garnish
    # and burn the request's attempt ceiling for a target nothing was wrong with.
    if message:
        note_refusal = outbound_refusal_reason(message, surface=OUTBOUND_SURFACE_INVITE_NOTE)
        if note_refusal:
            log_warning(f"Dropping an unsendable connect note for {profile_url}; sending the "
                        f"invite bare: {note_refusal}", user_id=user_id,
                        action_type="invite_connect", refusal_reason=note_refusal)
            message = None

    if session is None:
        user_email, user_password = get_user_password_pair_by_id(user_id)
        driver, wait = get_driver_wait_pair(session_name='Invite to Connect', user_id=user_id)
    else:
        driver, wait = session

    invite_sent = False
    dispatched = False  # did we push a Send at LinkedIn — the pacing question, not the row question

    try:

        try:
            if session is None:
                login_to_linkedin(driver, wait, user_email, user_password)
        except TimeoutException as e:
            # Login itself never completed — e.g. an unrecognized challenge/checkpoint page
            # (#1908) — which is a fact about THIS SESSION, not about `profile_url`. The generic
            # `except Exception` below would record it as a per-target failure, burning this
            # request's attempt ceiling until `record_connection_request_attempt`'s terminal
            # threshold escalates "exhausted its attempts; giving up" for a target we never even
            # reached (#1924). Defer like a 429 instead — nothing was learned about this target.
            raise LinkedInRateLimited(
                f"LinkedIn login failed before inviting to connect: {e}") from e
        except (LinkedInRateLimited, DemoModeError):
            # Already rate-limit-class (breaker, pause, or `LinkedInChallengeUnsolved`) — pass it
            # through as-is. `LinkedInRateLimited` IS a RuntimeError, so the re-wrap below would
            # otherwise erase the subclass `send_connection_request` reads its outcome word from.
            # A DEMO_MODE refusal (#2372) is a RuntimeError too: re-wrapped, it would defer the row
            # to 'approved' instead of the 'pending' hold `send_connection_request` gives it.
            raise
        except RuntimeError as e:
            # `login_to_linkedin` raises a plain RuntimeError when every automated way to clear a
            # login challenge (Arkose, email PIN, manual approval) failed
            # (`helper._handle_challenge`, issue #1920) — an account-level fact, not something
            # `profile_url` did. `_handle_challenge` already recorded the per-account cooldown
            # before raising, so the NEXT call backs off instead of repeating the dance; the
            # generic `except Exception` below would still burn THIS request's attempt ceiling and
            # file a fresh ERROR for a failure that already degrades gracefully — 79 occurrences
            # for one account in under 5h (#1918). Defer exactly like the TimeoutException case
            # above.
            raise LinkedInRateLimited(
                f"LinkedIn login failed before inviting to connect: {e}") from e

        if profile_url != driver.current_url:
            # Open the profile URL
            driver.get(profile_url)
            _wait_for_profile_top_card(driver, wait)

        log_info(f"Inviting to connect: {profile_url}")

        # Already connected? There is no Connect button to find — bail with a reason instead of
        # burning a session hunting for one and recording an opaque failure.
        if _profile_is_first_degree(driver):
            log_info("Skipping invite: already a 1st-degree connection", user_id=user_id,
                     action_type="invite_connect")
            insert_new_log(user_id=user_id, action_type=LogActionType.INVITE,
                           result=LogResultType.FAILURE, post_url=profile_url,
                           message=ALREADY_CONNECTED_MESSAGE)
            return False, ALREADY_CONNECTED_MESSAGE

        # Open the Connect dialog. With none open the note/send steps below can only fail, and
        # their errors would bury the real reason — so stop here with a named one instead.
        opened, dialog_reason = _open_connect_invite_dialog(driver, wait, user_id, profile_url)
        already_pending = (
            not opened
            and (dialog_reason or NO_CONNECT_BUTTON_MESSAGE) == NO_CONNECT_BUTTON_MESSAGE
            and _invite_is_pending(driver, user_id))
        if not opened and not already_pending:
            # Three outcomes, three different owners (#1813). A wall LinkedIn NAMED is about the
            # ACCOUNT and holds the whole lane. A route that merely missed counts toward the miss
            # streak, so a dead selector cannot turn a queue backlog into a burst of automated
            # profile visits the invite cap never sees (#1732). Follow-only is about the TARGET and
            # must do NEITHER: braking the lane over someone who was never reachable is how one
            # out-of-network row costs every reachable row behind it a six-hour hold.
            reason = dialog_reason or NO_CONNECT_BUTTON_MESSAGE
            if dialog_reason in _ACCOUNT_WALL_REASONS:
                hold_invites(user_id, INVITE_HOLD_DEFAULT_SECONDS, reason=dialog_reason)
            elif dialog_reason != FOLLOW_ONLY_MESSAGE:
                record_invite_dialog_miss(user_id)
            insert_new_log(user_id=user_id, action_type=LogActionType.INVITE,
                           result=LogResultType.FAILURE, post_url=profile_url,
                           message=reason)
            return False, reason

        if already_pending:
            # The ordinary miss's own text already guessed at this — "invite may already be
            # pending" — and the page can now be asked instead. Our invitation IS out, so the row's
            # goal is met and re-dispatching it every cycle only spends Chrome slots.
            #
            # This is the return path for a real send that read as `unconfirmed` (#1867): the row
            # went back to 'approved', the retry finds no Connect button BECAUSE the invite is
            # pending, and without this it lands on `no_connect_affordance` forever — the same
            # undercount this issue is about, one step downstream. It falls through to the shared
            # bookkeeping below, where `dispatched` stays False: nothing was pushed this visit, so
            # the pacing envelope is not charged twice for one invitation.
            log_info("Invitation to this profile is already pending — recording it as sent",
                     user_id=user_id, action_type="invite_connect")
            result = INVITE_ALREADY_PENDING_MESSAGE
        else:
            # Class C (#1836): the dialog opened, but it may be the email-verification variant,
            # which will not accept the invite without the recipient's email. Both variants expose
            # the same `Send without a note` control and only one of them sends, so without this
            # read the lane clicks it, the click lands, nothing raises, and — before #1867 — the row
            # was recorded SENT for an invite LinkedIn never accepted (production evidence,
            # 2026-09-01). `_confirm_invite_outcome` now catches that after the fact; this catches
            # it BEFORE the click, which is strictly less egress and keeps the account's invite
            # envelope unspent on a person LinkedIn was never going to let us reach.
            #
            # A target fact — LinkedIn is deliberately gating THIS person, not a selector that
            # missed — so it deliberately sits BELOW record_invite_dialog_miss / hold_invites above,
            # both of which are for a dialog that never opened at all.
            email_field = _find_connect_dialog_email_input(driver)
            wants_email = email_field is not None or _connect_dialog_wants_email(driver)
            if wants_email and not recipient_email:
                log_debug("Connect dialog demands an email we do not have; cannot send",
                          user_id=user_id, action_type="invite_connect")
                result = EMAIL_VERIFICATION_REQUIRED_MESSAGE
            elif wants_email and (email_field is None
                                  or not _fill_connect_dialog_email(email_field, recipient_email,
                                                                    user_id)):
                result = EMAIL_VERIFICATION_REQUIRED_MESSAGE
            else:
                # The note is an optional extra on an invite we already decided to send — a missing
                # note affordance must not abandon an open Connect dialog, so it goes out bare (#573).
                noted = bool(message) and _add_connect_note(driver, wait, message, user_id)
                # Add-a-note can replace the dialog node. Re-find only after that transition, then
                # re-fill so a valid address is never silently dropped before Send.
                if wants_email and noted:
                    email_field = _find_connect_dialog_email_input(driver)
                if wants_email and noted and (email_field is None
                                              or not _fill_connect_dialog_email(
                                                  email_field, recipient_email, user_id)):
                    result = EMAIL_VERIFICATION_REQUIRED_MESSAGE
                else:
                    # TWO steps, and only the second one may say 'sent' (#1867).
                    # `_submit_connect_invite` answers whether a Send affordance was CLICKABLE — the
                    # #573 failure it owns, and a real one. Whether an invitation now EXISTS is a
                    # different question that only re-reading the page can answer, and answering it
                    # from the click wrote ten false rows.
                    dispatched = _submit_connect_invite(driver, wait, user_id, with_note=noted)
                    result = (_OUTCOME_MESSAGES[_confirm_invite_outcome(driver, user_id)]
                              if dispatched else INVITE_NOT_SENT_MESSAGE)
    except (LinkedInRateLimited, DemoModeError):
        # Kill-switch / 429 breaker is open — let the caller defer instead of logging a false failure.
        # A DEMO_MODE refusal (#2372) likewise goes to the caller, which holds the row at 'pending'.
        raise
    except Exception as e:
        if is_proxy_tunnel_failure(e):
            # The proxy could not carry the navigation (#2587, #2960): transient, nothing reached
            # LinkedIn, so one escalating warning rather than a `$exception` per occurrence.
            log_warning("Error while inviting to connect — proxy failed", exc=e, user_id=user_id,
                        action_type="invite_connect")
        else:
            log_error("Error while inviting to connect", exc=e, user_id=user_id,
                      action_type="invite_connect")
        result = f"Error while inviting to connect: {e}"
        insert_new_log(user_id=user_id, action_type=LogActionType.INVITE,
                       result=LogResultType.FAILURE, post_url=profile_url, message=str(e))
    else:
        invite_sent = result in _INVITE_SENT_RESULTS
        insert_new_log(user_id=user_id, action_type=LogActionType.INVITE,
                       result=LogResultType.SUCCESS if invite_sent else LogResultType.FAILURE,
                       post_url=profile_url, message=result)
        if result in _ACCOUNT_WALL_REASONS:
            # A wall read AFTER the click is the same fact about the ACCOUNT as one read before it,
            # and the pre-click path holds the lane for it. Not doing so here would let a walled
            # account keep opening Chrome sessions to be refused one profile at a time.
            hold_invites(user_id, INVITE_HOLD_DEFAULT_SECONDS, reason=result)
        if dispatched:
            # Charged on the DISPATCH, not on the row (#1867), and read off the CLICK rather than
            # off the verdict so a new verdict cannot silently fall out of the accounting. The row
            # is a claim about what LinkedIn did and fails CLOSED; the envelope is a claim about
            # how hard we pushed, and a Send we could not read is still a Send we clicked —
            # LinkedIn may well have counted it. Pacing under the true figure is the direction that
            # gets accounts restricted, so this one fails OPEN.
            record_action(user_id, ACTION_INVITE)  # account-level governor (issue #626)
            clear_invite_dialog_misses(user_id)  # the dialog opened; the miss streak starts over
        elif result == INVITE_NOT_SENT_MESSAGE:
            # The dialog opened but no Send affordance resolved (#3096): the same dead-selector
            # shape as a dialog that never opened, so it counts toward the same streak. Without
            # it the lane re-dispatched the queue into the fault — 15 grouped errors in an hour
            # for one user, each a ~90 s Chrome session. The error log in
            # `_submit_connect_invite` is a warning (#3112) that escalates on repeat.
            record_invite_dialog_miss(user_id)
    finally:
        if session is None:
            quit_gracefully(driver)  # Close the driver

    return invite_sent, result


def record_direct_invite(user_id: int, profile_url: str, message: "str | None",
                         source: "str | None") -> "int | None":
    """Write the `connection_requests` row for an invite that went out WITHOUT one (issue #2101).

    `send_connection_request` sends an existing row, but the direct rails — `invite_to_connect`
    (profile viewer on auto-send, the outreach funnel's connect stage) and the roster ladder —
    never had one, so a confirmed invite was invisible to the ledger and to
    `get_requested_person_keys`, the dedup that keeps the sourcing scan from re-filing that person.
    Filed straight at SENT: it does not touch the daily cap, which is counted from `logs`.
    """
    request_id = insert_connection_request(user_id, profile_url, message=message,
                                           status=ConnectionRequestStatus.SENT, source=source)
    if not request_id:
        log_warning("A sent invite has no connection_requests row: the ledger insert failed",
                    user_id=user_id, action_type="invite_connect", source=source)
    return request_id


@shared_task.task(name='cqc_lem.app.run_automation.invite_to_connect',
                  bind=True, base=QueueOnce, once={'graceful': True, 'keys': ['user_id', 'profile_url']},
                  reject_on_worker_lost=True, rate_limit='1/m', queue='se_outreach')
def invite_to_connect(self, user_id: int, profile_url: str, message: str = None,
                      source: str = None):
    """Send a LinkedIn connection request on a direct (unqueued) rail.

    Used by the profile viewer on auto-send and the outreach funnel's connect stage. Thin wrapper
    over invite_to_connect_now; a throttle / kill-switch defers silently.

    `source` is the `connection_requests.source` of the ledger row a confirmed send writes. It is
    optional so a message queued before it existed still runs.
    """
    if skipped := skip_browser_lane(user_id, "invite_to_connect"):
        return skipped
    try:
        sent, reason = invite_to_connect_now(user_id, profile_url, message)
    except LinkedInRateLimited as e:
        # DEBUG, matching send_roster_connect_invite: an open breaker is working behaviour and is
        # already reported where it is detected.
        log_debug(f"invite_to_connect deferred (throttled): {e}", user_id=user_id,
                  action_type="invite_connect", task_name="invite_to_connect")
        return "Invitation deferred (LinkedIn throttled)"
    if sent:
        record_direct_invite(user_id, profile_url, message, source)
        return CONNECTION_REQUEST_SENT_MESSAGE
    # DEBUG, not a warning: every reason invite_to_connect_now returns has ALREADY been logged by
    # the step that owns it — at ERROR with exc= for a dialog with no Send button, WARNING for no
    # route to the dialog, INFO for an existing connection. Restating it here forked a SECOND
    # grouped $exception (and a second auto-filed issue) for one lost invite (#1038 / #1042).
    log_debug(f"Connection request failed: {reason}", user_id=user_id, action_type="invite_connect",
              task_name="invite_to_connect")
    return f"Connection Request Failed: {reason}"


@shared_task.task(name='cqc_lem.app.run_automation.send_roster_connect_invite',
                  bind=True, base=QueueOnce, once={'graceful': True, 'keys': ['user_id', 'profile_url']},
                  reject_on_worker_lost=True, rate_limit='1/m', queue='se_outreach')
def send_roster_connect_invite(self, user_id: int, profile_url: str, message: str = None):
    """Send the roster ladder's ONE connection request for a target (issue #979).

    A thin wrapper over the SAME `invite_to_connect_now` rail the reactive and proactive flows use —
    it exists only to write the outcome back onto the roster row, so the badge tells the truth about
    what happened. It runs on `se_outreach` rather than inline in the roster pass because the rail
    opens its OWN Chrome session, and a second session inside the roster pass's would take a slot
    out of the pool the Selenium lanes share.

    The status is already 'requested' before this runs (the one-shot guarantee). Only two things
    move it: a send that could not happen at all — throttled, nothing reached LinkedIn — hands the
    target back to the ladder, and a real failure is terminal ('failed'), never auto-retried.
    """
    if skipped := skip_browser_lane(user_id, "send_roster_connect_invite"):
        return skipped
    try:
        sent, reason = invite_to_connect_now(user_id, profile_url, message)
    except LinkedInRateLimited as e:
        # Nothing went out, so the one shot was not spent. DEBUG, not a warning: an open breaker is
        # working behaviour and this lane retries on the next rotation by design.
        log_debug(f"Roster connect invite deferred (throttled): {e}", user_id=user_id,
                  action_type="invite_connect", task_name="send_roster_connect_invite")
        set_target_connect_status(user_id, profile_url, ConnectStatus.NEEDS_CONNECTION)
        return "Roster connection request deferred (LinkedIn throttled)"
    if sent:
        record_direct_invite(user_id, profile_url, message, SOURCE_ROSTER)
        return CONNECTION_REQUEST_SENT_MESSAGE
    if reason == ALREADY_CONNECTED_MESSAGE:
        # Not a failure — the ladder's goal was already met, so record the truth rather than badging
        # a connected account as a failed invite.
        set_target_connect_status(user_id, profile_url, ConnectStatus.CONNECTED)
        return ALREADY_CONNECTED_MESSAGE
    if reason in _ACCOUNT_WALL_REASONS:
        # The wall is the account, so the target's one shot was never spent — hand it back to the
        # ladder exactly as a throttle does, rather than badging a reachable person 'failed'.
        set_target_connect_status(user_id, profile_url, ConnectStatus.NEEDS_CONNECTION)
        log_debug(f"Roster connection request deferred: {reason}", user_id=user_id,
                  action_type="invite_connect", task_name="send_roster_connect_invite")
        return f"Roster connection request deferred: {reason}"
    if reason == FOLLOW_ONLY_MESSAGE:
        # Out of network (#1813). 'failed' is exactly right and is the state the ladder ALREADY has
        # for it — terminal for SENDING, still re-read every run by `advance_roster_connect`, so a
        # user who connects by hand clears the badge. Nothing new is invented here, and the ladder's
        # follow rung goes on owning this target: following is the only reach they offer.
        set_target_connect_status(user_id, profile_url, ConnectStatus.FAILED)
        log_debug(f"Roster connection request stopped — {reason}", user_id=user_id,
                  action_type="invite_connect", task_name="send_roster_connect_invite")
        return f"Roster connection request stopped: {reason}"
    set_target_connect_status(user_id, profile_url, ConnectStatus.FAILED)
    # The 'failed' badge is the record that matters here; the reason itself was already logged by
    # the step that owns it, so re-warning would double-count it into a second issue (#1038).
    log_debug(f"Roster connection request failed: {reason}", user_id=user_id,
              action_type="invite_connect", task_name="send_roster_connect_invite")
    return f"Roster connection request failed: {reason}"


# What `invite_outcome`'s `result` can be (issue #1813). Three, not two: a DEFERRED row keeps its
# turn and will be dispatched again, so counting it as a failure would make a healthy lane running
# into its own daily cap look identical to one LinkedIn has walled.
INVITE_RESULT_SENT = "sent"
INVITE_RESULT_FAILED = "failed"
INVITE_RESULT_DEFERRED = "deferred"

# The short, stable words `reason` is filtered and broken down on. The MESSAGE constants are prose,
# written for the human reading a failed row in the Connections table, and PostHog matches a
# property filter on the exact ingested string — so a message reworded for clarity would silently
# empty every tile built on it. This map is the seam that lets the prose move and the vocabulary
# stay put. Anything unmapped is `error`: the only reasons that reach here without a constant are
# the formatted exception strings `invite_to_connect_now` returns.
INVITE_REASON_UNMAPPED = "error"
# The defer word for an unsolvable login checkpoint. A named constant, not a bare literal, because
# the reason is asserted verbatim in the invite_outcome test and PostHog matches it on the exact
# ingested string — one edit that drifted the two apart would silently empty the tile.
INVITE_OUTCOME_CHALLENGE = "challenge"
_INVITE_OUTCOME_REASONS = {
    CONNECTION_REQUEST_SENT_MESSAGE: "sent",
    ALREADY_CONNECTED_MESSAGE: "already_connected",
    NO_CONNECT_BUTTON_MESSAGE: "no_connect_affordance",
    FOLLOW_ONLY_MESSAGE: "follow_only",
    INVITE_NOT_SENT_MESSAGE: "send_failed",
    INVITE_LIMIT_REACHED_MESSAGE: "invite_limit",
    ACCOUNT_RESTRICTED_MESSAGE: "account_restricted",
    # Send was clicked and the invitation still is not there (#1867). Split from `send_failed`
    # because the two have different owners: `email_challenge` is #1836's queue and a breakdown on
    # it says how much of the backlog is waiting on that fix, while `unconfirmed` is the read
    # itself failing and belongs to this lane.
    INVITE_EMAIL_CHALLENGE_MESSAGE: "email_challenge",
    INVITE_UNCONFIRMED_MESSAGE: "unconfirmed",
    INVITE_ALREADY_PENDING_MESSAGE: "already_pending",
}

# Reasons that are facts about the TARGET and will not change on a retry, so the row is retired on
# the FIRST read rather than spending a Chrome session per cycle to learn the same thing (#1813,
# #1867). `unconfirmed` is deliberately NOT here: a read that failed says nothing about the target.
_TERMINAL_TARGET_REASONS = frozenset({FOLLOW_ONLY_MESSAGE, INVITE_EMAIL_CHALLENGE_MESSAGE})


def _invite_outcome_reason(reason: str) -> str:
    """The dashboard word for a send result message."""
    return _INVITE_OUTCOME_REASONS.get(reason or "", INVITE_REASON_UNMAPPED)


@shared_task.task(name='cqc_lem.app.run_automation.send_connection_request',
                  bind=True, base=QueueOnce, once={'graceful': True, 'keys': ['request_id']},
                  reject_on_worker_lost=True, rate_limit='1/m', queue='se_outreach')
def send_connection_request(self, request_id: int):
    """Send one approved proactive connection request (issue #398) in a browser session of its own."""
    return _send_connection_request(request_id)


# One batch session: a seeded 2 to 5 invites, and never longer than this.
INVITE_BATCH_MIN_COUNT = 2
INVITE_BATCH_MAX_COUNT = 5
INVITE_BATCH_MAX_SECONDS = 25 * 60


def _session_is_alive(driver: WebDriver) -> bool:
    """False once the browser or its tab is gone, so a dead session cannot fail the rows behind it."""
    try:
        return bool(driver.current_url)
    except WebDriverException as e:
        log_debug(f"Invite batch session is gone: {type(e).__name__}", action_type="invite_connect")
        return False


@shared_task.task(name='cqc_lem.app.run_automation.send_connection_request_batch',
                  bind=True, base=QueueOnce, once={'graceful': True, 'keys': ['user_id']},
                  reject_on_worker_lost=True, rate_limit='2/m', queue='se_outreach')
def send_connection_request_batch(self, user_id: int):
    """Send a few of one user's approved connection requests through ONE browser session.

    The rows are read here, not passed in, so a duplicate or late dispatch has nothing to strand: a
    request stays 'approved' until its own turn, and one the batch never reached is simply still
    'approved' for the next scan. Every per-row rule is `_send_connection_request`'s.
    """
    from cqc_lem.utilities.db import (
        claim_approved_connection_request,
        count_invites_sent_today,
        get_approved_connection_requests,
        update_connection_request_status,
    )
    approved = [rid for rid, uid in get_approved_connection_requests() if uid == user_id]
    if sandbox_dry_run(user_id, "send_connection_request_batch"):
        for request_id in approved[:INVITE_BATCH_MAX_COUNT]:
            update_connection_request_status(request_id, ConnectionRequestStatus.SENT)
        return f"Connection request batch: {SANDBOX_DRY_RUN_MESSAGE}"
    if skipped := skip_browser_lane(user_id, "send_connection_request_batch"):
        return skipped
    if is_invites_held(user_id):
        return "Connection request batch: invites are held"
    prefs = get_engagement_preferences(user_id)
    used = count_invites_sent_today(user_id)
    left = remaining_actions(user_id, ACTION_INVITE, int(prefs.get("max_invites_per_day") or 0), used,
                             caps=engagement_caps_from_prefs(prefs))
    size = session_action_count(user_id, ACTION_INVITE, INVITE_BATCH_MIN_COUNT, INVITE_BATCH_MAX_COUNT,
                                sequence=used)
    request_ids = approved[:max(0, min(left, size))]
    if not request_ids:
        return "Connection request batch: nothing to send"

    user_email, user_password = get_user_password_pair_by_id(user_id)
    reached = 0
    driver = None
    try:
        driver, wait = get_driver_wait_pair(session_name='Invite batch', user_id=user_id)
        started = time.monotonic()
        login_to_linkedin(driver, wait, user_email, user_password)
        for index, request_id in enumerate(request_ids):
            if index:
                gap = in_session_gap_seconds(user_id, ACTION_INVITE, request_ids[index - 1])
                if time.monotonic() - started + gap > INVITE_BATCH_MAX_SECONDS:
                    break
                time.sleep(gap)
            if (is_automation_paused() or rate_limit_cooldown_remaining() > 0 or is_invites_held(user_id)
                    or not _session_is_alive(driver)):
                break
            if not claim_approved_connection_request(request_id):
                continue  # cancelled or edited since the batch read its list
            _send_connection_request(request_id, session=(driver, wait))
            reached += 1
    except (LinkedInRateLimited, DemoModeError, SessionDeferred) as e:
        # Working behaviour, already reported where it was detected; nothing was marked 'sending'.
        # `SessionDeferred` stops here too: the 5-minute scan dispatches the next batch itself.
        log_debug(f"Connection request batch deferred: {e}", user_id=user_id,
                  action_type="invite_connect", task_name="send_connection_request_batch")
    except (TimeoutException, WebDriverException) as e:
        log_warning("Connection request batch stopped: the browser session failed", exc=e,
                    user_id=user_id, action_type="invite_connect",
                    task_name="send_connection_request_batch")
    finally:
        if driver is not None:
            quit_gracefully(driver)
    summary = f"Connection request batch: {reached} of {len(request_ids)} attempted"
    log_info(summary, user_id=user_id, action_type="invite_connect",
             task_name="send_connection_request_batch")
    return summary


def _send_connection_request(request_id: int,
                             session: "tuple[WebDriver, WebDriverWait] | None" = None) -> str:
    """Send an approved proactive connection request (issue #398). Enforces the per-day invite cap at
    send time (defers back to 'approved' for the next scan when the cap is hit or LinkedIn is
    throttled) and updates the connection_requests status. Reuses invite_to_connect_now, so it
    honors the rate-limit / kill-switch.
    """
    from cqc_lem.utilities.db import (
        ConnectionRequestStatus,
        count_invites_sent_today,
        get_connection_request,
        record_connection_request_attempt,
        update_connection_request_status,
    )
    req = get_connection_request(request_id)
    if not req or req["status"] not in (ConnectionRequestStatus.APPROVED, ConnectionRequestStatus.SENDING):
        return f"Connection request {request_id} not sendable (status={req['status'] if req else 'missing'})"

    user_id = req["user_id"]
    if sandbox_dry_run(user_id, "send_connection_request"):
        # Before the acquisition hold and the caps: a sandbox row is completed, never held or counted.
        update_connection_request_status(request_id, ConnectionRequestStatus.SENT)
        return f"Connection request {request_id}: {SANDBOX_DRY_RUN_MESSAGE}"
    if skipped := skip_browser_lane(user_id, "send_connection_request"):
        return skipped
    # Real dispatches this row has already spent. The three defers below add nothing to it — they
    # never reach LinkedIn — which is what makes `attempts == 0` mean "not attempted" on the event.
    attempts_before = int(req.get("attempts") or 0)
    if acquisition_outbound_held(user_id, req.get("source"),
                                 approved_by=req.get("approved_by")):
        # Owner ruling (#2376): a prospect sourced for the brand's own marketing is the owner's to
        # send. Back to 'pending' (the draft stays visible, nothing was attempted), not 'approved',
        # so the dispatcher does not re-pick it every scan.
        update_connection_request_status(request_id, ConnectionRequestStatus.PENDING,
                                         failure_reason=ACQUISITION_HOLD_REASON)
        log_debug(f"send_connection_request: {request_id} {ACQUISITION_HOLD_REASON}",
                  user_id=user_id, action_type="invite_connect",
                  task_name="send_connection_request")
        return f"Connection request {request_id} {ACQUISITION_HOLD_REASON}"
    if is_invites_held(user_id):
        # Re-checked here as well as in the scanner, the same way the daily cap is: the row may have
        # been dispatched before the wall was detected. Deferred to APPROVED, never FAILED — nothing
        # was attempted, so nothing failed.
        reason = invite_hold_reason(user_id) or "connection invites are held"
        log_debug(f"send_connection_request: invites held, deferring {request_id}: {reason}",
                  user_id=user_id, action_type="invite_connect",
                  task_name="send_connection_request")
        update_connection_request_status(request_id, ConnectionRequestStatus.APPROVED,
                                         failure_reason=reason)
        track_invite_outcome(user_id, INVITE_RESULT_DEFERRED, "invites_held", attempts_before)
        return f"Connection request {request_id} deferred ({reason})"

    prefs = get_engagement_preferences(user_id)
    if count_invites_sent_today(user_id) >= int(prefs.get("max_invites_per_day") or 0):
        log_info(f"send_connection_request: daily invite cap reached for user {user_id}; deferring {request_id}")
        update_connection_request_status(request_id, ConnectionRequestStatus.APPROVED)  # retry on next scan
        track_invite_outcome(user_id, INVITE_RESULT_DEFERRED, "daily_cap", attempts_before)
        return f"Connection request {request_id} deferred (daily invite cap reached)"

    try:
        sent, reason = invite_to_connect_now(user_id, req["recipient_profile_url"], req["message"],
                                             recipient_email=req.get("recipient_email"),
                                             session=session)
    except LinkedInRateLimited as e:
        # DEBUG, matching the other two wrappers: the request stays 'approved' and the next scan
        # picks it up, so nothing was lost and nothing here is new information.
        log_debug(f"send_connection_request: throttled, deferring {request_id}: {e}",
                  user_id=user_id, action_type="invite_connect",
                  task_name="send_connection_request")
        update_connection_request_status(request_id, ConnectionRequestStatus.APPROVED)  # retry on next scan
        # An unsolvable login checkpoint defers exactly like a 429 — no attempt charged — but it is
        # a distinct wall word so a breakdown separates "the account could not sign in" from a
        # genuine throttle, instead of the account-level outage landing in the `error` bucket.
        reason = INVITE_OUTCOME_CHALLENGE if isinstance(e, LinkedInChallengeUnsolved) else "throttled"
        track_invite_outcome(user_id, INVITE_RESULT_DEFERRED, reason, attempts_before)
        return f"Connection request {request_id} deferred (LinkedIn {reason})"
    except DemoModeError:
        # DEMO_MODE (#2372) refused before a browser opened — no attempt is charged. Left
        # 'sending', the orphan reaper would re-queue this on every beat and send the invite to a
        # real person once demo mode is turned off; 'pending' needs a human to approve it again.
        update_connection_request_status(request_id, ConnectionRequestStatus.PENDING)
        return f"Connection request {request_id} held at pending (DEMO_MODE)"
    if sent:
        update_connection_request_status(request_id, ConnectionRequestStatus.SENT,
                                         count_attempt=True)
        track_invite_outcome(user_id, INVITE_RESULT_SENT, _invite_outcome_reason(reason),
                             attempts_before + 1)
        return f"Connection request {request_id} -> sent"
    if reason == EMAIL_VERIFICATION_REQUIRED_MESSAGE:
        # Class C (#1836): a target fact, not selector drift or an account wall — terminal on the
        # FIRST occurrence rather than record_connection_request_attempt's ceiling. Retrying without
        # a new email would spend up to three ~90s Chrome sessions learning nothing new; `retry`
        # (PUT action=retry, refused for an agent session) is the way back in once one is supplied.
        update_connection_request_status(request_id, ConnectionRequestStatus.FAILED, failure_reason=reason)
        log_debug(f"Connection request {request_id} failed: {reason}", user_id=user_id,
                 action_type="invite_connect", task_name="send_connection_request")
        return f"Connection request {request_id} -> failed ({reason})"
    # A real attempt reached LinkedIn and did not send (issue #1814) — this counts toward the
    # ceiling, unlike the three defers above. The reason was already logged at its owning step; a
    # warning here would only fork a second grouped issue for the same invite (#1038).
    log_debug(f"Connection request {request_id} failed: {reason}", user_id=user_id,
              action_type="invite_connect", task_name="send_connection_request")
    # Two reasons are facts about the TARGET, not about a run, so they will read the same on every
    # retry. Retiring them on the FIRST read is what stops one unreachable row costing a ~90 s
    # Chrome session per cycle on the lane every reachable row shares.
    #
    #   * out of network (#1813) — the profile offers Follow and nothing connect-shaped;
    #   * the email challenge (#1867) — LinkedIn wants an address we do not have, so the invite
    #     cannot go out however many sessions we spend on it. A counter would only reach the same
    #     terminal state N sessions later. The row lands 'failed' carrying
    #     INVITE_EMAIL_CHALLENGE_MESSAGE, which is how #1836 finds them to re-approve once it can
    #     supply the address — 'failed' is terminal for AUTOMATION, never for the user.
    unsendable_target = reason in _TERMINAL_TARGET_REASONS
    out_of_network = reason == FOLLOW_ONLY_MESSAGE
    terminal, attempts = record_connection_request_attempt(request_id, reason,
                                                           terminal=unsendable_target)
    # `attempts` is 0 only when the write itself failed, and an event reporting a zero denominator
    # for a dispatch that DID happen is the exact blind spot this event closes.
    track_invite_outcome(user_id, INVITE_RESULT_FAILED if terminal else INVITE_RESULT_DEFERRED,
                         _invite_outcome_reason(reason), attempts or attempts_before + 1)
    if unsendable_target:
        # DEBUG, not the warning below: nothing is broken, and one grouped issue per unsendable
        # person in the queue is how a working lane gets paged for someone else's privacy settings.
        log_debug(f"Connection request {request_id} retired — {reason}", user_id=user_id,
                  action_type="invite_connect", task_name="send_connection_request")
        detail = "out of network, Follow only" if out_of_network else "email challenge, see #1836"
        return f"Connection request {request_id} -> failed ({detail})"
    if terminal and reason == NO_CONNECT_BUTTON_MESSAGE:
        # Expected no-op (#3100): the profile offers no Connect because the invite is usually
        # already pending. The ceiling retiring that row is the lane working, not a defect; a real
        # selector drift is counted by the invite miss streak, which escalates on its own.
        log_debug(f"Connection request {request_id} exhausted its attempts; giving up: {reason}",
                  user_id=user_id, action_type="invite_connect", task_name="send_connection_request")
        return f"Connection request {request_id} -> failed (attempt {attempts}, giving up)"
    if terminal:
        # Escalating on purpose (issue #1814): a target that survives the ceiling has genuinely
        # never been reachable, and the recurrence rule promotes a repeat of this to ERROR — which
        # is the intent, not noise, since it stops costing a browser session every cycle.
        log_warning(f"Connection request {request_id} exhausted its attempts; giving up: {reason}",
                    user_id=user_id, action_type="invite_connect", task_name="send_connection_request")
        return f"Connection request {request_id} -> failed (attempt {attempts}, giving up)"
    return f"Connection request {request_id} deferred for retry (attempt {attempts}): {reason}"


@shared_task.task(name='cqc_lem.app.run_automation.automate_invites_to_company_page_for_user',
                  bind=True, base=QueueOnce, once={'graceful': False}, reject_on_worker_lost=True,
                  rate_limit='4/m', queue='se_outreach')
def automate_invites_to_company_page_for_user(self, user_id: int):
    """Send this user's paced daily drip of company-page invites (issue #732).

    The budget is decided BEFORE a browser session is opened: on most days the allowance is zero
    (rest day, budget already spent, single-digit cap already reached) and a Chrome slot spent to
    discover that is a slot an engagement lane needed. A paused account stands down here too — page
    invites are discretionary amplification, never a response owed to someone.
    """
    if skipped := skip_browser_lane(user_id, "automate_invites_to_company_page_for_user"):
        return skipped
    task_name = "automate_invites_to_company_page_for_user"

    if is_automation_paused():
        report = {"status": INVITE_STATUS_PAUSED}
        log_info("Company page invites skipped — automation paused", user_id=user_id,
                 task_name=task_name, action_type="company_invite")
        track_company_page_invite_run(user_id, report)
        return "Company page invites skipped — automation paused"

    plan = plan_daily_invites(user_id)
    if plan["allowance"] <= 0:
        report = {"status": plan["status"], "cap": plan["cap"], "sent_today": plan["sent_today"]}
        # Same split clean_stale_invites makes: DEBUG for the switched-off case, which is the
        # DEFAULT for any user with no company page and repeats for every active user every day.
        emit = log_debug if plan["status"] == INVITE_STATUS_DISABLED else log_info
        emit(f"Company page invites skipped — {plan['status']} "
             f"(cap {plan['cap']}, sent today {plan['sent_today']})",
             user_id=user_id, task_name=task_name, action_type="company_invite")
        track_company_page_invite_run(user_id, report)
        return f"No company page invites to send ({plan['status']})"

    # Session acquisition is INSIDE the reporting path: a run that could not start a browser is the
    # one failure mode `company_page_invite_run` exists to make visible, and letting the exception
    # escape here would emit nothing at all — indistinguishable from a day paced down to zero.
    try:
        # needs_images=True (#2095): images-blocked, the invite modal never rendered its credit
        # counter — the lane read 0/0 on 15 of 15 runs while the probe read 50/50 the same days.
        driver, wait = get_driver_wait_pair(session_name='Company Page Invites', user_id=user_id,
                                            needs_images=True)
    except LinkedInRateLimited as e:
        # The expected back-off (#2353), as every sibling lane treats it: WARNING, not an $exception.
        log_warning("Company page invites skipped — LinkedIn rate-limited or cooling down", exc=e,
                    user_id=user_id, task_name=task_name, action_type="company_invite")
        track_company_page_invite_run(user_id, {"status": INVITE_STATUS_RATE_LIMITED,
                                                "cap": plan["cap"], "sent_today": plan["sent_today"]})
        return "Company page invites skipped — LinkedIn rate-limited or cooling down"
    except Exception as e:
        log_error("Could not start a browser session for company page invites", exc=e,
                  user_id=user_id, task_name=task_name, action_type="company_invite")
        track_company_page_invite_run(user_id, {"status": INVITE_STATUS_SESSION_FAILED,
                                                "cap": plan["cap"], "sent_today": plan["sent_today"]})
        return "Company page invites skipped — browser session unavailable"

    try:
        report = automate_invitations(driver, wait, user_id, plan=plan)
    except LinkedInRateLimited as e:
        log_warning("Company page invites skipped — LinkedIn rate-limited or cooling down", exc=e,
                    user_id=user_id, task_name=task_name, action_type="company_invite")
        report = {"status": INVITE_STATUS_RATE_LIMITED, "cap": plan["cap"],
                  "sent_today": plan["sent_today"]}
    except TimeoutException as e:
        if not is_login_timeout(e):
            # Only the login-form / post-login feed misses have already warned
            # (helper.login_to_linkedin); any other timeout (password field, credits counter,
            # invite modal) is unwarned, so it must still file an error.
            log_error("Error while inviting to company page", exc=e, user_id=user_id,
                      task_name=task_name, action_type="company_invite")
        else:
            log_debug("Company page invites skipped — LinkedIn login did not complete", exc=e,
                      user_id=user_id, task_name=task_name, action_type="company_invite")
        report = {"status": INVITE_STATUS_FAILED, "cap": plan["cap"], "sent_today": plan["sent_today"]}
    except Exception as e:
        if is_proxy_transport_error(e):
            # The account's own proxy refused Chrome (#2963): the fix is on the proxy, not in code.
            log_warning("Company page invites skipped — the browser could not use the account's "
                        "proxy", exc=e, user_id=user_id, task_name=task_name,
                        action_type="company_invite")
        else:
            log_error("Error while inviting to company page", exc=e, user_id=user_id,
                      task_name=task_name, action_type="company_invite")
        report = {"status": INVITE_STATUS_FAILED, "cap": plan["cap"], "sent_today": plan["sent_today"]}
    finally:
        quit_gracefully(driver)

    track_company_page_invite_run(user_id, report)
    result = (f"Invited {report.get('invites_sent') or 0} people to the company page "
              f"({report.get('status')}).")
    log_info(result, user_id=user_id, task_name=task_name, action_type="company_invite")
    return result
