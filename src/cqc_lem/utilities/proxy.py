"""Egress proxy for the automation browser: the user's OWN static residential proxy, or no browser.

LinkedIn checks that an account's activity comes from where its owner lives, so a user's browser
session egresses only through the proxy that user saved (`users.proxy_url`, sealed at rest). There
is no fallback: the shared `REGION_PROXIES` / `PROXY_URL` chain is retired, because a shared or
regional IP does not place the account at its owner's home, and direct egress is the datacenter IP
behind the sustained /feed 429s.

`proxy_readiness` is the ONE answer to "may this account have a browser session?" as far as egress
goes. It is three-valued and fails CLOSED: `missing` (nothing saved) and `unreadable` (a database
fault, a saved proxy that will not decrypt, or one with no host or a bad port) both block. Two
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
    PROXY_STATE_MISSING,
    PROXY_STATE_SET,
    PROXY_STATE_UNREADABLE,
    ProxyRead,
    read_user_proxy,
)
from cqc_lem.utilities.logger import log_warning

#: The account's own proxy is saved and decrypts: a browser session may open.
PROXY_READY = "ready"
#: No proxy is saved for the account (or there is no such account).
PROXY_MISSING = "missing"
#: The database could not be read, or the saved proxy will not decrypt. Blocks, like `missing`.
PROXY_UNREADABLE = "unreadable"
#: The saved proxy URL has no host, so no route can be built from it. Blocks, like `missing`.
PROXY_INVALID = "invalid"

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
        return PROXY_READY if proxy_host_port(read.url)[0] else PROXY_UNREADABLE
    if read.state == PROXY_STATE_MISSING:
        return PROXY_MISSING
    return PROXY_UNREADABLE


def proxy_readiness(user_id: Optional[int]) -> str:
    """Whether the account's own proxy is usable for a browser session.

    Args:
        user_id: The account. None (no account at all) is `missing`.

    Returns:
        `ready` only when a proxy is saved, decrypts AND has a routable host and port; `missing` when
        none is saved; `unreadable` for a database fault, a proxy that will not decrypt, or a URL
        with no host or a bad port.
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
    """
    read = _read(user_id)
    state = _state_of(read)
    if state != PROXY_READY:
        raise ProxyRequired(user_id, state, session_name)
    return read.url
