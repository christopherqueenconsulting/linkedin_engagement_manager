#!/usr/bin/env python3
"""Let a PERSON sign in to LinkedIn once inside LEM's own Chrome, and save that session (#3067).

It opens one Chrome on the watchable debug node with the account's own proxy, location and language,
opens the LinkedIn sign-in page, and waits. It never types, clicks, solves or fills anything: a
person does the whole sign-in through noVNC. When the feed is really up it calls
``_persist_session_cookies`` once, says ``saved`` or ``not saved: <reason code>``, and closes Chrome.

    sudo docker exec -i celery_worker_selenium python - --user-id 1 \
        < scripts/linkedin_manual_signin.py

Piped over stdin like the live probe, from a checkout. It needs a deployed release that has
``get_docker_driver(verify_tls=True)`` and otherwise refuses with ``tls_verify_unsupported``
(exit 75, no browser).

Chrome is opened with ``headless=False``. `get_docker_driver` defaults to headless, and a headless
Chrome draws no window, so the person would see only an empty desktop in the viewer.

**The automation pause is deliberately NOT checked.** Lanes must stay stopped while a person signs
in, so the pause is expected to be ON. This one person-driven session is the only exception to it
(approved by the owner on 2026-12-22, #3067). The script never sets, clears or shortens the pause.
The 429 breaker is different: it is read first, it fails CLOSED, and there is no override.

Exit codes: ``0`` saved, ``1`` not saved, ``75`` refused before any browser opened (429 breaker,
debug node or account busy). ``2`` is argparse's own "bad arguments", for example no ``--user-id``.
"""

import argparse
import inspect
import json
import sys
import time
import traceback
from typing import Callable, Optional
from urllib.parse import urlsplit

import requests
from selenium.common.exceptions import NoSuchWindowException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver

from cqc_lem.app.engagement.feed import _FEED_CARD_MARKER_SEL
from cqc_lem.utilities import selenium_util
from cqc_lem.utilities.db import get_user_email
from cqc_lem.utilities.demo_mode import guard_linkedin
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.linkedin import rate_limit
from cqc_lem.utilities.linkedin.helper import (
    _persist_session_cookies,
    _text_is_rate_limited,
    _text_is_redirect_loop,
)
from cqc_lem.utilities.linkedin.share_composer import SHARE_BOX_LOCATORS
from cqc_lem.utilities.logger import log_error

EXIT_SAVED = 0
EXIT_NOT_SAVED = 1
EXIT_REFUSED = 75  # EX_TEMPFAIL, as in the live probe: "wait and retry", never "this failed"

REPORT_JSON_BEGIN = "===LEM-SIGNIN-JSON-BEGIN==="
REPORT_JSON_END = "===LEM-SIGNIN-JSON-END==="

SIGNIN_URL = "https://www.linkedin.com/login"
SESSION_NAME = "Manual Sign-in"
DEFAULT_WAIT_MINUTES = 15
# Well under the 65-minute account lock, so the lock can never lapse while the browser is open.
MAX_WAIT_MINUTES = 30
POLL_SECONDS = 3
MAX_UNREADABLE_POLLS = 10

_CHALLENGE_PATHS = ("/checkpoint", "/challenge", "/captcha", "/security-verification")
_FEED_MARKERS = [(By.CSS_SELECTOR, _FEED_CARD_MARKER_SEL), *SHARE_BOX_LOCATORS]


class Refused(Exception):
    """The run declined to start; carries only a reason code."""


class NotSaved(Exception):
    """The run ended with nothing saved; carries only a reason code."""


def say(line: str) -> None:
    """Write one operator-facing line now, so it is visible while the script waits."""
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def wait_minutes(value: str) -> int:
    """Argparse type for ``--wait-minutes``: a whole number from 1 to the hard maximum."""
    minutes = int(value)
    if not 1 <= minutes <= MAX_WAIT_MINUTES:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_WAIT_MINUTES}")
    return minutes


def build_parser() -> argparse.ArgumentParser:
    """Build the command line. There is no flag that skips a gate."""
    parser = argparse.ArgumentParser(description="Save a session a person signs in to by hand.")
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("--wait-minutes", type=wait_minutes, default=DEFAULT_WAIT_MINUTES,
                        help=f"how long to wait for the feed (1 to {MAX_WAIT_MINUTES})")
    return parser


def require_breaker_closed() -> None:
    """Refuse unless Redis proves the 429 breaker is clear.

    Read directly because `rate_limit_cooldown_remaining()` answers 0 when Redis is down, which is
    right for a lane and wrong here: a sign-in attempt during a throttle is what must not happen.
    """
    client = rate_limit.shared_redis_client()
    if client is None:
        raise Refused("breaker_unreadable")
    try:
        is_open = bool(client.exists(rate_limit._COOLDOWN_KEY))
    except Exception:
        raise Refused("breaker_unreadable") from None
    if is_open:
        raise Refused("breaker_open")


def debug_node_sessions() -> int:
    """How many sessions the debug node is running; `Refused` when the Grid cannot say.

    `debug_node_status()` only says a slot is free. The node has two, so a second session could
    share the screen the person is typing a password into.
    """
    guard_linkedin("scripts.linkedin_manual_signin")
    url = f"http://{selenium_util.SELENIUM_HUB_HOST}:{selenium_util.SELENIUM_HUB_PORT}/status"
    try:
        response = requests.get(url, timeout=5)
        response.raise_for_status()
        nodes = response.json()["value"]["nodes"]
        slots = [slot for node in nodes
                 if f"//{selenium_util.SELENIUM_DEBUG_NODE_HOST}:" in str(node.get("uri"))
                 for slot in node["slots"]]
    except Exception:
        raise Refused("debug_node_unreadable") from None
    if not slots:
        raise Refused("debug_node_unavailable")
    return sum(1 for slot in slots if slot.get("session"))


def take_account_lock(user_id: int) -> tuple:
    """Hold the per-account session lock, so no lane can open a second browser for this account."""
    try:
        lock = selenium_util._take_account_session_lock(user_id, SESSION_NAME)
    except SessionDeferred:
        raise Refused("account_busy") from None
    if lock is None or lock[1] in selenium_util._LOCK_FAILOPEN_TOKENS:
        raise Refused("account_lock_unavailable")
    return lock


def read_page(driver: WebDriver) -> str:
    """Name the page Chrome is on: `signed_in`, `rate_limited`, `redirect_loop`, `challenge`, `other`.

    `signed_in` needs three things at once: a linkedin.com /feed address, a control only a rendered
    feed has, and an `li_at` cookie. The address alone proves nothing, because Chrome's own 429 and
    redirect-loop pages keep /feed in the address bar. The cookie is tested for presence only.
    """
    url = urlsplit(driver.current_url or "")
    on_linkedin = url.hostname in ("linkedin.com", "www.linkedin.com")
    if (on_linkedin and url.path.rstrip("/") == "/feed"
            and any(driver.find_elements(*marker) for marker in _FEED_MARKERS)
            and (driver.get_cookie("li_at") or {}).get("value")):
        return "signed_in"
    body = " ".join(element.text or "" for element in driver.find_elements(By.TAG_NAME, "body"))
    if _text_is_rate_limited(body):
        return "rate_limited"
    if _text_is_redirect_loop(body):
        return "redirect_loop"
    return "challenge" if url.path.startswith(_CHALLENGE_PATHS) else "other"


def wait_for_person(driver: WebDriver, seconds: int, sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.monotonic) -> None:
    """Return once the person is signed in; raise `NotSaved` for every other ending.

    A security check is waited out, because the person may finish it, but it is never success. A 429
    or a redirect loop ends the wait at once: staying on it only adds requests to a throttle. So
    does a second session on the debug node, because it shares the screen the person types on.
    """
    deadline = clock() + seconds
    page, unreadable = "other", 0
    while clock() < deadline:
        try:
            if debug_node_sessions() > 1:
                raise NotSaved("debug_node_shared")
            page = read_page(driver)
            unreadable = 0
        except (Refused, WebDriverException) as e:
            if isinstance(e, NoSuchWindowException) or selenium_util.is_session_lost(e):
                raise NotSaved("browser_closed") from None
            unreadable += 1  # mid-navigation, or the Grid did not answer
            if unreadable >= MAX_UNREADABLE_POLLS:
                raise NotSaved("browser_unreadable") from None
        if page == "signed_in":
            return
        if page in ("rate_limited", "redirect_loop"):
            raise NotSaved(page)
        sleep(POLL_SECONDS)
    raise NotSaved("challenge_not_cleared" if page == "challenge" else "timeout")


class SessionSaver:
    """Saves one session, once. A failed attempt is not retried either."""

    def __init__(self, user_email: str) -> None:
        """Bind the saver to the account the session will be stored for."""
        self._user_email = user_email
        self._attempted = False

    def save(self, driver: WebDriver) -> None:
        """Store the signed-in session, or raise `NotSaved`."""
        if self._attempted:
            raise NotSaved("already_attempted")
        self._attempted = True
        if not _persist_session_cookies(driver, self._user_email):
            raise NotSaved("store_failed")


def pause_line() -> str:
    """The one-line pause reminder, worded from what Redis says rather than assumed."""
    minutes = rate_limit.automation_pause_remaining() // 60
    if rate_limit.is_automation_paused():
        return (f"REMINDER: the automation pause is still ON ({minutes} min left) and must stay on. "
                "This script does not change it.")
    return ("WARNING: the automation pause is OFF. It must be on during this sign-in. "
            "This script does not change it.")


def sign_in_and_save(user_id: int, minutes: int) -> None:
    """Run the gates, open Chrome, wait for the person, save once, and always close Chrome."""
    # The script is piped into the deployed image, which may predate the certificate check.
    if "verify_tls" not in inspect.signature(selenium_util.get_docker_driver).parameters:
        raise Refused("tls_verify_unsupported")
    require_breaker_closed()
    if debug_node_sessions():
        raise Refused("debug_node_busy")
    user_email = get_user_email(user_id)
    if not user_email:
        raise NotSaved("unknown_user")
    lock = take_account_lock(user_id)
    driver = None
    try:
        try:
            driver = selenium_util.get_docker_driver(
                user_id=user_id, session_name=SESSION_NAME, debug_required=True,
                user_started=True, needs_images=True, headless=False, verify_tls=True)
        except selenium_util.DebugNodeUnavailable:
            raise Refused("debug_node_unavailable") from None
        try:
            driver.get(SIGNIN_URL)
        except WebDriverException:
            raise NotSaved("signin_page_failed") from None
        say(f"Chrome is open on the sign-in page. Waiting up to {minutes} min for a person to sign in.")
        wait_for_person(driver, minutes * 60)
        SessionSaver(user_email).save(driver)
    finally:
        if driver is not None:
            selenium_util.quit_gracefully(driver)
        selenium_util._release_account_session_lock(lock)


def main(argv: Optional[list[str]] = None) -> int:
    """Run once and report the outcome as a reason code. Error text is never printed or logged."""
    args = build_parser().parse_args(argv)
    say(pause_line())
    report = {"user_id": args.user_id, "saved": False, "refused": False, "reason": None}
    try:
        sign_in_and_save(args.user_id, args.wait_minutes)
        report["saved"], code = True, EXIT_SAVED
    except Refused as e:
        report.update(refused=True, reason=str(e))
        code = EXIT_REFUSED
    except NotSaved as e:
        report["reason"], code = str(e), EXIT_NOT_SAVED
    except Exception as e:
        # Type and place only: a driver or proxy error's message can carry the proxy host.
        frame = traceback.extract_tb(e.__traceback__)[-1]
        log_error(f"Manual sign-in failed: {type(e).__name__} in {frame.name} "
                  f"({frame.filename}:{frame.lineno})", user_id=args.user_id, action_type="login")
        report["reason"], code = f"error_{type(e).__name__}", EXIT_NOT_SAVED
    say("saved" if report["saved"] else f"not saved: {report['reason']}")
    say(f"{REPORT_JSON_BEGIN}\n{json.dumps(report, indent=2)}\n{REPORT_JSON_END}")
    return code


if __name__ == "__main__":
    sys.exit(main())
