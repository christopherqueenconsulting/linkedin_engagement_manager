"""Per-account "login broken" latch: stop opening Chrome for an account that cannot sign in (#3008).

Every Selenium lane rediscovers a broken login on its own schedule, so one dead account opened
60-200 doomed Chrome sessions a day (the 2026-12 proxy 407 outage: 7 days, 0 sign-ins, nobody told).
The latch is the account-wide stop. It is set by either of two facts, and lives in Redis next to
the other per-user holds in `rate_limit.py`:

- `proxy_auth`: the proxy refused its credentials (`ERR_PROXY_AUTH_UNSUPPORTED`, i.e. a 407). One
  such session is proof enough — the proxy will answer every later session the same way.
- `not_signed_in`: `LOGIN_LATCH_FAILURE_LIMIT` (default 3) consecutive sessions ended without a
  signed-in state. Three because one failure can be a transient (a challenge page, a slow
  render) and two can still be a coincidence, while a lane that retries every 5-20 minutes burns
  at most three sessions before the stop. The same number the invite lane uses for a dead route.

Cleared by anything that changes the fact: a sign-in (`_persist_session_cookies`), a passing proxy
test (the test endpoint and the daily watchdog), or a newly saved cookie or proxy. The latch also
expires on its own after `LOGIN_LATCH_TTL_SECONDS` (default 7 days), which costs one probing
session, never a stuck account.

Gating is at the two places every browser session passes: `engagement_mode.skip_browser_lane`
(each lane, before it queues work) and `proxy.require_user_proxy` (`get_docker_driver`, the
backstop). Official-API lanes never call either, so they keep running. Fails OPEN: with Redis down
nothing is latched, because a status blip must not freeze a healthy account.
"""

import os
from typing import Optional

from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
from cqc_lem.utilities.logger import log_debug, log_info, log_warning

#: The proxy refused the account's credentials (HTTP 407 / `ERR_PROXY_AUTH_UNSUPPORTED`).
CAUSE_PROXY_AUTH = "proxy_auth"
#: Consecutive sessions ended without a signed-in LinkedIn state.
CAUSE_NOT_SIGNED_IN = "not_signed_in"

#: What a lane task returns when the latch stopped it.
LOGIN_LATCHED_SKIP_MESSAGE = "Skipped — LinkedIn login is broken for this account"

_LATCH_KEY = "linkedin:login_latch:{user_id}"
_STREAK_KEY = "linkedin:login_fail_streak:{user_id}"
_DEFAULT_FAILURE_LIMIT = 3
_DEFAULT_LATCH_TTL_SECONDS = 7 * 24 * 3600
# A streak must be CONSECUTIVE in practice, not "three in a month": it forgets itself after a day.
_STREAK_TTL_SECONDS = 24 * 3600


def _failure_limit() -> int:
    try:
        return max(1, int(os.getenv("LOGIN_LATCH_FAILURE_LIMIT", str(_DEFAULT_FAILURE_LIMIT))))
    except ValueError:
        return _DEFAULT_FAILURE_LIMIT


def _latch_ttl_seconds() -> int:
    try:
        return max(60, int(os.getenv("LOGIN_LATCH_TTL_SECONDS", str(_DEFAULT_LATCH_TTL_SECONDS))))
    except ValueError:
        return _DEFAULT_LATCH_TTL_SECONDS


def latch_cause(user_id: Optional[int]) -> Optional[str]:
    """Why this account's browser sessions are stopped, or None when they are not (or Redis is down)."""
    if not user_id:
        return None
    client = shared_redis_client()
    if client is None:
        return None
    try:
        value = client.get(_LATCH_KEY.format(user_id=int(user_id)))
    except Exception:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "ignore") or None
    return value if isinstance(value, str) and value else None


def is_login_latched(user_id: Optional[int]) -> bool:
    """Whether this account's browser sessions are stopped by the latch. Fails open."""
    return latch_cause(user_id) is not None


def _trip(user_id: int, cause: str) -> bool:
    """Set the latch once per episode; on the setting call record the truth and tell the owner.

    The `SET NX` IS the once-per-episode claim, so two workers failing together cannot both notify.

    Returns:
        True only for the call that set the latch.
    """
    client = shared_redis_client()
    if client is None:
        return False
    try:
        newly_set = bool(client.set(_LATCH_KEY.format(user_id=int(user_id)), cause, nx=True,
                                    ex=_latch_ttl_seconds()))
    except Exception as e:
        log_debug(f"Could not set the login latch: {type(e).__name__}", user_id=user_id,
                  action_type="login")
        return False
    if not newly_set:
        return False
    # A state transition, not a degraded path detected here: INFO (error-tracking contract).
    log_info(f"LinkedIn login latched for user {user_id} (cause: {cause}) — browser sessions stopped",
             user_id=user_id, action_type="login")
    _record_truth(user_id, cause)
    _notify_owner(user_id, cause)
    return True


def _record_truth(user_id: int, cause: str) -> None:
    """Keep `linkedin:login_status` and `users.proxy_last_check` honest about the failure."""
    try:
        from cqc_lem.utilities.linkedin.login_status import mark_not_signed_in
        mark_not_signed_in(user_id, cause)
    except Exception as e:
        log_debug(f"Could not record the not-signed-in status: {type(e).__name__}", user_id=user_id,
                  action_type="login")
    if cause != CAUSE_PROXY_AUTH:
        return
    try:
        from cqc_lem.utilities.db import record_proxy_check
        record_proxy_check(user_id, "auth_failed", verified=False)
    except Exception as e:
        log_debug(f"Could not record the proxy check: {type(e).__name__}", user_id=user_id,
                  action_type="login")


def _notify_owner(user_id: int, cause: str) -> None:
    try:
        from cqc_lem.utilities.notifications import notify_login_latched
        notify_login_latched(user_id, cause)
    except Exception as e:
        # The latch is already set and the email is best effort; one warning, where it is detected.
        log_warning("Could not send the login-latch notice", exc=e, user_id=user_id,
                    action_type="login")


def record_proxy_auth_failure(user_id: Optional[int]) -> bool:
    """A session met the proxy's credential refusal: latch the account at once.

    Returns:
        True when this call set the latch.
    """
    if not user_id:
        return False
    return _trip(int(user_id), CAUSE_PROXY_AUTH)


def record_failed_session(user_id: Optional[int]) -> int:
    """Count one session that ended not signed in, and latch the account at the limit.

    Returns:
        The streak length; 0 when Redis is unavailable (nothing counted, nothing latched).
    """
    if not user_id:
        return 0
    client = shared_redis_client()
    if client is None:
        return 0
    key = _STREAK_KEY.format(user_id=int(user_id))
    try:
        streak = int(client.incr(key))
        client.expire(key, _STREAK_TTL_SECONDS)
    except Exception as e:
        log_debug(f"Could not count a failed login session: {type(e).__name__}", user_id=user_id,
                  action_type="login")
        return 0
    if streak >= _failure_limit():
        _trip(int(user_id), CAUSE_NOT_SIGNED_IN)
    return streak


def clear_login_latch(user_id: Optional[int], reason: str) -> bool:
    """Lift the latch and forget the streak: the fact that set them has changed.

    Args:
        user_id: The account.
        reason: Why, for the log (`signed_in`, `proxy_test`, `cookie_saved`, `proxy_saved`).

    Returns:
        True when a latch was actually lifted.
    """
    if not user_id:
        return False
    client = shared_redis_client()
    if client is None:
        return False
    try:
        client.delete(_STREAK_KEY.format(user_id=int(user_id)))
        lifted = bool(client.delete(_LATCH_KEY.format(user_id=int(user_id))))
    except Exception:
        return False
    if lifted:
        log_info(f"LinkedIn login latch cleared for user {user_id} ({reason})", user_id=user_id,
                 action_type="login")
    return lifted
