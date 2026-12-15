"""Egress proxy for the automation browser: the user's OWN static residential proxy, or no browser.

LinkedIn checks that an account's activity comes from where its owner lives, so a user's browser
session egresses only through the proxy that user saved (`users.proxy_url`, sealed at rest). There
is no fallback: the shared `REGION_PROXIES` / `PROXY_URL` chain is retired, because a shared or
regional IP does not place the account at its owner's home, and direct egress is the datacenter IP
behind the sustained /feed 429s.

`proxy_readiness` is the ONE answer to "may this account have a browser session?" as far as egress
goes. It fails CLOSED: `missing` (nothing saved) and `unreadable` (a database fault, a saved proxy
that will not decrypt, or one with no host or a bad port) both block, and so does `away`: the last
check that located the proxy's exit found it farther than `PROXY_NEAR_HOME_KM` from the user's Login
Location (`record_proxy_location`, run daily by `auto_check_proxy_location` and by every "Test
connection"). A provider can re-home a "static" IP to another state without notice; `away` keeps
LinkedIn from seeing the account there until a check reads it near home again. Two
layers use it, the same shape as the suggest-only gate in `engagement_mode`: every Selenium lane
asks `skip_browser_lane` first, and `get_docker_driver` calls `require_user_proxy` as the
backstop, which raises `ProxyRequired` before the session pool is touched.

This is a safety control, not a feature flag: nothing here reads PostHog or an environment
fallback. A session opened with no `user_id` (internal tooling that never signs in to LinkedIn)
has no proxy to apply and egresses direct. REST-API posting and content generation never open a
browser, so they are not gated. Posture: docs/PER_USER_PROXY.md.
"""

from typing import Optional
from urllib.parse import urlparse

from cqc_lem.utilities.db import (
    PROXY_GEO_FAR,
    PROXY_GEO_NEAR,
    PROXY_STATE_MISSING,
    PROXY_STATE_SET,
    PROXY_STATE_UNREADABLE,
    ProxyRead,
    read_user_proxy,
    record_proxy_geo,
)
from cqc_lem.utilities.logger import log_info, log_warning

#: The account's own proxy is saved and decrypts: a browser session may open.
PROXY_READY = "ready"
#: No proxy is saved for the account (or there is no such account).
PROXY_MISSING = "missing"
#: The database could not be read, or the saved proxy will not decrypt. Blocks, like `missing`.
PROXY_UNREADABLE = "unreadable"
#: The saved proxy URL has no host, so no route can be built from it. Blocks, like `missing`.
PROXY_INVALID = "invalid"
#: The proxy works, but its exit was last located far from the Login Location. Blocks, like `missing`.
PROXY_AWAY = "away"

#: What a lane task returns when it skipped because the account has no usable proxy.
PROXY_REQUIRED_SKIP_MESSAGE = "Skipped — no usable proxy for this account"


class ProxyRequired(BaseException):
    """A browser session was requested for an account without a usable proxy of its own.

    Raised by `get_docker_driver` (through `require_user_proxy`) before the session pool is touched,
    and by `selenium_util.apply_proxy` for a saved URL it cannot route. The Celery task base ends the
    run as `no_op`: no retry, no failure, no `$exception`.

    A `BaseException` on purpose, like `engagement_window.SessionDeferred`: lanes wrap session
    opening in `except Exception` and would log this designed refusal as a failure. Only the task
    base and the content-generation cached-profile fallbacks catch it.

    Attributes:
        user_id: The account whose session was refused.
        state: Why: `missing`, `unreadable` or `invalid`.
        session_name: The session label, when the refusal knows it.
    """

    def __init__(self, user_id: Optional[int], state: str, session_name: Optional[str] = None) -> None:
        """Record which account was refused, why, and for which session."""
        label = f"Browser session '{session_name}'" if session_name else "Browser session"
        super().__init__(f"{label} refused — no usable proxy for this account ({state})")
        self.user_id = user_id
        self.state = state
        self.session_name = session_name


class LoginLatched(ProxyRequired):
    """A browser session was requested for an account whose login latch is set (#3008).

    A `ProxyRequired` on purpose, so every place that already ends a refused session as a no-op
    (the Celery task base, the content-generation fallbacks) treats it the same way.

    Attributes:
        cause: Why the latch is set: `proxy_auth` or `not_signed_in`.
    """

    def __init__(self, user_id: Optional[int], cause: str, session_name: Optional[str] = None) -> None:
        """Record which account was refused, why the latch is set, and for which session."""
        super().__init__(user_id, cause, session_name)
        label = f"Browser session '{session_name}'" if session_name else "Browser session"
        self.args = (f"{label} refused — LinkedIn login is latched for this account ({cause})",)
        self.cause = cause


def _read(user_id: int) -> ProxyRead:
    """`read_user_proxy`, with anything it raises read as `unreadable` (fail closed)."""
    try:
        return read_user_proxy(user_id)
    except Exception as e:
        # The reader catches MySQL errors itself; anything reaching here (an unset DB port's
        # TypeError, say) is a fault it could not see. WARNING: a gate that cannot read its input
        # blocks every browser lane for this account until someone looks.
        log_warning("Proxy unreadable — refusing the account's browser sessions", exc=e,
                    user_id=user_id)
        return ProxyRead(state=PROXY_STATE_UNREADABLE)


def proxy_host_port(proxy_url: Optional[str]) -> tuple[str, Optional[int]]:
    """The host and port `selenium_util.apply_proxy` routes to, parsed the one way both use.

    Returns:
        `(host, port)`; port is None when the URL names none. `("", None)` for a URL with no host,
        or a port that is not a number or is out of range — a URL no route can be built from.
    """
    parsed = urlparse(proxy_url or "")
    try:
        return parsed.hostname or "", parsed.port
    except ValueError:  # a port that is not a number, or out of range
        return "", None


def _state_of(read: ProxyRead) -> str:
    if read.state == PROXY_STATE_SET and read.url:
        # A URL that decrypts but cannot be routed is not ready: `apply_proxy` would refuse it at
        # the seam, so the lane check must skip it rather than let the run reach a ProxyRequired.
        if not proxy_host_port(read.url)[0]:
            return PROXY_UNREADABLE
        return PROXY_AWAY if read.geo_state == PROXY_GEO_FAR else PROXY_READY
    if read.state == PROXY_STATE_MISSING:
        return PROXY_MISSING
    return PROXY_UNREADABLE


def proxy_readiness(user_id: Optional[int]) -> str:
    """Whether the account's own proxy is usable for a browser session.

    Args:
        user_id: The account. None (no account at all) is `missing`.

    Returns:
        `ready` only when a proxy is saved, decrypts, has a routable host and port AND was not last
        located far from home; `away` when it was; `missing` when none is saved; `unreadable` for a
        database fault, a proxy that will not decrypt, or a URL with no host or a bad port.
    """
    if user_id is None:
        return PROXY_MISSING
    return _state_of(_read(user_id))


def require_user_proxy(user_id: int, session_name: Optional[str] = None) -> str:
    """The account's own proxy URL, or raise `ProxyRequired`.

    Args:
        user_id: The account the session would run as.
        session_name: The session label, for the refusal.

    Returns:
        The decrypted `scheme://[user:pass@]host:port`.

    Raises:
        ProxyRequired: No proxy is saved, or it cannot be read or routed.
        LoginLatched: The account's login latch is set (`linkedin/login_latch.py`, #3008).
    """
    read = _read(user_id)
    state = _state_of(read)
    if state != PROXY_READY:
        raise ProxyRequired(user_id, state, session_name)
    from cqc_lem.utilities.linkedin.login_latch import latch_cause
    cause = latch_cause(user_id)
    if cause:
        raise LoginLatched(user_id, cause, session_name)
    return read.url


def exit_km_of(result: dict) -> Optional[int]:
    """The test's distance from the Login Location in whole kilometres, or None when unknown."""
    distance = result.get("distance_km")
    return int(round(distance)) if isinstance(distance, (int, float)) else None


def record_proxy_location(user_id: int, result: dict, tested: ProxyRead) -> Optional[str]:
    """Store where a proxy test located the exit, and say whether that paused or resumed the account.

    The ONE writer of `users.proxy_geo_state`, shared by the daily watchdog and "Test connection".
    A test that could not judge distance (`near_home` is None: no Login Location, or the exit could
    not be located) writes nothing, so an unreadable lookup neither pauses nor resumes anyone. Nor
    does a test of a proxy the user replaced while it ran (`record_proxy_geo` checks).

    Args:
        user_id: The account.
        result: `proxy_settings.run_proxy_test` output.
        tested: The `ProxyRead` the test ran against: its stored location is the "before".

    Returns:
        `PROXY_GEO_FAR` when this test paused the account (it was not `far` before),
        `PROXY_GEO_NEAR` when it resumed one that was, else None (no change, or nothing written).
    """
    near_home = result.get("near_home")
    if near_home is None:
        return None
    geo_state = PROXY_GEO_NEAR if near_home else PROXY_GEO_FAR
    exit_km = exit_km_of(result)
    if not record_proxy_geo(user_id, geo_state, result.get("exit_city"), exit_km, tested.stored):
        return None
    previous = tested.geo_state
    if geo_state == previous:
        return None
    if geo_state == PROXY_GEO_FAR:
        log_info(f"Proxy exits {exit_km} km from the Login Location — pausing LinkedIn browser lanes",
                 user_id=user_id, action_type="proxy_location")
        return PROXY_GEO_FAR
    if previous == PROXY_GEO_FAR:
        log_info("Proxy exits near the Login Location again — LinkedIn browser lanes resume",
                 user_id=user_id, action_type="proxy_location")
        return PROXY_GEO_NEAR
    return None
