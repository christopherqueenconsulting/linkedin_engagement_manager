"""Acquiring a logged-in LinkedIn browser session, and giving it back (#1154).

Lifted VERBATIM out of `app/run_automation.py`, where `get_current_profile` had 25 direct readers —
more than any other symbol in that module, and spanning every engagement cluster. It is the front
door to a Chrome session, not a task, so it lives here.

Chrome capacity is a **fixed pool** of session slots shared by the Celery Selenium lanes
(`SE_NODE_MAX_SESSIONS`), so a driver that is acquired and never quit does not merely slow things
down — it permanently removes one of about eight slots until the worker process is recycled.
`browser_session` is the structural answer to that; `get_current_profile` deliberately raises rather
than swallowing an acquisition failure, because a 429, an auth wall and an unresolvable profile are
answered differently by each caller.

The fallback chain is the other invariant: a live profile refresh can fail on its own (auth-wall on
the profile view, DOM churn) while the feed is perfectly reachable, so a failed scrape falls back to
the cached profile and only a session with NEITHER is fatal.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import NamedTuple, Tuple

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.wait import WebDriverWait

from cqc_lem.utilities.db import get_user_password_pair_by_id
from cqc_lem.utilities.linkedin.helper import (
    get_my_profile,
    is_login_timeout,
    load_profile_for_user,
    login_to_linkedin,
)
from cqc_lem.utilities.linkedin.profile import LinkedInProfile
from cqc_lem.utilities.linkedin.rate_limit import (
    LinkedInEgressUnreachable,
    LinkedInRateLimited,
    LinkedInSessionMissing,
)
from cqc_lem.utilities.logger import log_debug, log_error, log_info, log_warning
from cqc_lem.utilities.selenium_util import (
    get_driver_wait_pair,
    is_proxy_tunnel_failure,
    is_tab_crashed,
    quit_gracefully,
)


class ProfileUnavailableError(RuntimeError):
    """Neither a live scrape nor a cached profile resolved for this user (issue #1947).

    A `RuntimeError` subclass, not a new hierarchy — every existing `except RuntimeError` /
    `pytest.raises(RuntimeError, ...)` still matches. The point of naming it is so a caller can
    catch THIS specific, expected condition (a fresh account with nothing cached yet, or a
    transient scrape miss) apart from a genuinely unknown `RuntimeError` and log it at the level
    the recurrence-escalation contract expects — WARNING, not an immediate `$exception`
    (`utilities/CLAUDE.md`).
    """


def get_current_profile(user_id: int, session_name: str = "Get Current Profile",
                        measurement_only: bool = False, debug: bool = False,
                        force_refresh: bool = False, debug_required: bool = False,
                        needs_images: bool = False, user_started: bool = False) -> Tuple[
    WebDriver, WebDriverWait, str, LinkedInProfile]:
    """Update the profile of the user.

    `measurement_only` marks a read-only stat-capture session, which keeps running under the
    suppression tripwire's own pause (and only that one) so recovery stays measurable — see
    rate_limit.is_measurement_paused.

    `debug` requests the watchable Grid debug node (if free) for live inspection; it falls
    back to the normal pool when the node is busy or absent. `debug_required` removes that
    fallback and raises `DebugNodeUnavailable` instead — the live-validation probe an autonomous
    agent runs must never take a slot the engagement lanes are sized for (#1301).

    `force_refresh` makes the scrape bypass the profile cache (issue #1076). The cached FALLBACK
    below is unaffected on purpose: a forced scrape that fails still beats acting on nothing, and
    the caller learns from the synthesis it gets back, not from a missing profile.

    `needs_images` passes straight through to `get_driver_wait_pair` (#1774, widened by #1778) — a
    caller whose session will read a `/messaging/*` OR `/groups/*` surface (the follow-up thread
    ladder; group sync, commenting and posting) sets this `True` to exempt itself from the
    bandwidth saver, which otherwise stops either LinkedIn fastboot SPA from ever mounting.
    Defaults `False`, unchanged for every other caller.

    `user_started` exempts the session from the #2628 session window; pass it only from an entry
    point the user triggered (the on-demand profile refresh).
    """
    log_info("Getting Updated Profile")

    user_email, user_password = get_user_password_pair_by_id(user_id)

    try:
        driver, wait = get_driver_wait_pair(session_name=session_name, user_id=user_id, debug=debug,
                                            debug_required=debug_required, needs_images=needs_images,
                                            user_started=user_started)
    except LinkedInRateLimited as e:
        # #3031 follow-up: the 429 breaker / manual pause now refuses here, BEFORE Chrome starts,
        # where it used to refuse inside `login_to_linkedin`. Same expected back-off, same single
        # shared WARNING and the same re-raise to every lane's own handler below; there is no
        # driver to quit.
        log_warning("LinkedIn session not started (rate limit, pause, or challenge cooldown)",
                    exc=e, user_id=user_id)
        raise

    # Login first — a failure here (e.g. HTTP 429 rate-limit, expired cookie) is fatal
    # for this run; abort cleanly so the caller backs off instead of hammering LinkedIn.
    try:
        login_to_linkedin(driver, wait, user_email, user_password,
                          measurement_only=measurement_only)
    except LinkedInRateLimited as e:
        # A known, self-clearing back-off — the 429 breaker, a manual pause, or (issue #1920) this
        # account's own challenge-unsolvable cooldown — not a fresh failure to page on. Every lane
        # that calls `get_current_profile` shares this one gate, so downgrading here (like the
        # tab-crash branch below) is the single place that stops ALL of them from filing an ERROR
        # for a condition `login_to_linkedin` already expects and will clear on its own.
        if isinstance(e, LinkedInSessionMissing):
            # Expected while waiting for a fresh li_at; login_to_linkedin already logged the reason
            # and sent the throttled reconnect notice, so a warning here would only file a defect.
            log_debug("LinkedIn login skipped — no usable session cookie", exc=e, user_id=user_id)
        elif isinstance(e, LinkedInEgressUnreachable):
            # Named apart from the generic line below (#2346): during a nine-hour proxy outage the
            # "rate limit" wording sent the reader looking for a LinkedIn throttle that did not
            # exist. Persistence is escalated once by login_to_linkedin
            # (_note_egress_failure in helper.py), not here.
            log_warning("LinkedIn login deferred — the browser could not reach linkedin.com "
                        "through its egress route", exc=e, user_id=user_id)
        else:
            log_warning("LinkedIn login backed off (rate limit, pause, or challenge cooldown)",
                        exc=e, user_id=user_id)
        quit_gracefully(driver)
        raise e
    except Exception as e:
        if is_tab_crashed(e):
            # The renderer behind this freshly-acquired session's tab was already dead (a Grid slot
            # reused from a previous heavy session that OOM-killed it, issue #1746) before the very
            # first navigation — never a login/rate-limit fault. The caller aborts this run and
            # quits the session the same as any other login failure; only the severity changes, to
            # a warning that escalates if it starts recurring (issue #1749).
            log_warning("Browser tab crashed on the first login navigation", exc=e, user_id=user_id)
        elif is_proxy_tunnel_failure(e):
            # The proxy could not open its tunnel on the login navigation (#2937, regression of
            # #2605): transient, nothing reached LinkedIn. WARN once here, where it is detected —
            # recurrence escalates; every caller re-reports it at DEBUG.
            log_warning("LinkedIn login failed — proxy tunnel could not be opened", exc=e,
                        user_id=user_id)
        elif isinstance(e, TimeoutException):
            # The login form never rendered — `login_to_linkedin` already logged the page it
            # actually saw at WARNING before re-raising (issue #1908). This is the ONE place every
            # `get_current_profile` caller shares, so downgrading here (like the tab-crash and
            # rate-limit branches above) is what stops it, not a per-caller re-catch: issue #1919
            # found the exact same TimeoutException still filing an immediate, ungrouped
            # `$exception` here 22x/day even after a caller-level downgrade, because this branch
            # ran and logged ERROR before the exception ever reached the caller's `except`.
            # DEBUG, not a second warning: `login_to_linkedin` already warned with the page snippet
            # where it detected the miss, and a repeat here re-emitted at ERROR as a grouped
            # `$exception` for the same event (#2857). Warn where you detect, not where you notice.
            log_debug("LinkedIn login failed — form fields never appeared", exc=e, user_id=user_id)
        else:
            log_error("LinkedIn login failed", exc=e, user_id=user_id)
        quit_gracefully(driver)
        raise

    # A live profile refresh can fail independently (auth-wall on the profile view,
    # transient DOM change) even when the feed is reachable. Don't let that abort the
    # whole task — fall back to the user's cached profile so commenting can proceed.
    try:
        my_profile = get_my_profile(driver, wait, user_email, user_password, user_id=user_id,
                                    force_refresh=force_refresh)
    except Exception as e:
        if is_login_timeout(e):
            # get_my_profile logs in again on a cache miss; `login_to_linkedin` already warned with
            # the page snippet where it detected the miss, so a second warning carrying `exc=`
            # re-files the same event as a grouped TimeoutException (#2994, regression of #2952).
            log_debug("Live profile refresh skipped — login timed out; falling back to cached "
                      "profile", exc=e, user_id=user_id)
        elif is_tab_crashed(e):
            # The renderer died mid-refresh (OOM). The lane's own first navigation on this tab
            # fails the same way and reports it once (`note_tab_crash`), so a warning here would
            # file the same crash under a second fingerprint (#3086, regression of #2828).
            log_debug("Live profile refresh skipped — browser tab crashed; falling back to "
                      "cached profile", exc=e, user_id=user_id)
        else:
            log_warning("Live profile refresh failed; falling back to cached profile", exc=e,
                        user_id=user_id)
        my_profile = None

    if my_profile is None and user_id is not None:
        my_profile = load_profile_for_user(user_id)

    if my_profile is None:
        log_error("No profile available (live scrape failed and no cached profile)", user_id=user_id)
        quit_gracefully(driver)
        raise ProfileUnavailableError(
            "Profile unavailable: live scrape failed and no cached profile to fall back on")

    return driver, wait, user_email, my_profile


class LinkedInSession(NamedTuple):
    """The four values every browser-driven task carries around together.

    A NamedTuple on purpose: `driver, wait, user_email, my_profile = session` still unpacks exactly
    as the bare tuple did, so this is additive for anything that already destructures the result of
    `get_current_profile`.
    """

    driver: WebDriver
    wait: WebDriverWait
    user_email: str
    my_profile: LinkedInProfile


@contextmanager
def browser_session(user_id: int, session_name: str, **kwargs) -> "Iterator[LinkedInSession]":
    """Hold a logged-in LinkedIn session for the duration of a block, and always give it back.

    Chrome capacity is a FIXED pool of session slots shared by the Selenium lanes
    (`SE_NODE_MAX_SESSIONS`), so a driver that is acquired and not quit does not degrade
    performance — it permanently removes one of about eight slots until the worker process is
    recycled. That teardown is currently a `try/finally` written out by hand in 24 task bodies, and
    nothing stops the 25th from forgetting it.

    Deliberately does NOT catch the acquisition failure. `get_current_profile` raises on a 429, an
    auth wall, or a profile that will not resolve, and each caller answers that differently — some
    return a message string the beat records, some re-raise for a retry, one is a measurement-only
    run that must stay quiet. Guessing one of those would be worse than the four lines it saves.

    Args:
        user_id: Whose stored credentials and proxy the session runs as.
        session_name: The label the Grid session is tagged with, for VNC and logs.
        **kwargs: Forwarded to `get_current_profile` — `measurement_only`, `debug`, `force_refresh`.

    Yields:
        A `LinkedInSession`, which also unpacks as the historical
        `(driver, wait, user_email, my_profile)` 4-tuple.
    """
    driver, wait, user_email, my_profile = get_current_profile(
        user_id=user_id, session_name=session_name, **kwargs)
    try:
        yield LinkedInSession(driver=driver, wait=wait, user_email=user_email, my_profile=my_profile)
    finally:
        quit_gracefully(driver)
