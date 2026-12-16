"""Shared circuit breaker for LinkedIn HTTP 429 rate-limiting.

LinkedIn rate-limits by egress IP, so a 429 hit by one engagement task means every
other Selenium task (comments, replies, viewer DMs, appreciation DMs) will also be
throttled. Without coordination each task independently spins up a browser, navigates
to the feed, and re-trips the limit — which prolongs the block. This breaker records
the 429 in Redis with a cooldown TTL so subsequent tasks skip the LinkedIn navigation
until it expires. Fails open: if Redis is unavailable the breaker no-ops and callers
behave as before.
"""

import json
import os
import sys
import time
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Optional

from cqc_lem.utilities.logger import log_info, log_warning

_COOLDOWN_KEY = "linkedin:429_cooldown"
_TRIP_COUNT_KEY = "linkedin:429_trip_count"   # consecutive trips → escalating cooldown
_PAUSE_KEY = "linkedin:automation_paused"     # manual global Selenium pause
_LAST_TRIP_KEY = "linkedin:429_last_trip"   # unix time of the latest trip, for the comment ramp
_LAST_TRIP_TTL_SECONDS = 14 * 24 * 3600
_DEFAULT_COOLDOWN_SECONDS = 1800  # 30 min
_DEFAULT_MAX_COOLDOWN_SECONDS = 6 * 60 * 60  # cap the escalation at 6h
# Grace window added to the cooldown when setting the consecutive-trip counter's TTL. The counter is
# what drives escalation; tying its lifetime to (cooldown + grace) instead of a fixed 24h makes the
# escalation SELF-RESETTING: once a full cooldown elapses without a fresh trip (the throttle lifted,
# so the post-cooldown probe either succeeded → clear_rate_limit, or simply didn't re-trip), the
# counter expires and the next 429 starts back at the base cooldown. A fixed 24h TTL let the counter
# outlive several 6h cooldowns, pinning escalation at the cap long after conditions improved.
_DEFAULT_TRIP_COUNT_GRACE_SECONDS = 30 * 60  # 30 min


class LinkedInRateLimited(RuntimeError):
    """LinkedIn is rate-limiting this session (HTTP 429) — back off before retrying.

    Subclasses RuntimeError so existing broad handlers keep treating it as a fatal,
    back-off-worthy login failure. Also raised when automation is manually paused.
    """


class LinkedInChallengeUnsolved(LinkedInRateLimited):
    """A login checkpoint (device approval / captcha / email PIN) the ladder could not clear.

    Rate-limit-class on purpose: an account-level checkpoint is never the target's fault, so every
    `except LinkedInRateLimited` handler defers the work and charges no attempt against whoever it
    was for; the ACCOUNT's own cooldown (`mark_challenge_unsolvable`) stops the next run
    re-submitting a live checkpoint page. It is a subclass, not a reworded LinkedInRateLimited, only
    so a caller can name it a distinct outcome — it adds no behaviour of its own.
    """


class LinkedInSessionMissing(LinkedInRateLimited):
    """No usable `li_at`: the stored cookie is absent or was rejected, and automation never falls
    back to the password form (#3006).

    Rate-limit-class so every caller defers without charging an attempt; it does NOT trip the 429
    breaker (nothing was throttled). The user is asked for a fresh cookie by the throttled
    reconnect notice.
    """


class LinkedInEgressUnreachable(LinkedInRateLimited):
    """The browser never reached linkedin.com — the egress route (proxy, DNS, host network) failed.

    Rate-limit-class so every caller keeps deferring the work exactly as before (#2320): nothing
    was sent to LinkedIn, so nothing is charged and the 429 breaker is never tripped. It is a
    subclass only so the login gate can say WHICH back-off this is — the generic "rate limit,
    pause, or challenge cooldown" line read as a LinkedIn throttle during a nine-hour proxy outage
    (#2346) — and so the persistence tracker below can count it.
    """


class LinkedInEgressDown(RuntimeError):
    """Filed ONCE when `LinkedInEgressUnreachable` has persisted past the escalation window (#2346).

    Never raised: it exists so the one escalation carries a stable exception type, which is what
    PostHog groups an error-tracking issue on. Deliberately NOT a `LinkedInRateLimited` subclass —
    `log_escalation` treats that family as self-clearing and never escalates it, which is exactly
    how the outage stayed silent.
    """


def _cooldown_seconds() -> int:
    try:
        return int(os.getenv("LINKEDIN_RATE_LIMIT_COOLDOWN_SECONDS", str(_DEFAULT_COOLDOWN_SECONDS)))
    except ValueError:
        return _DEFAULT_COOLDOWN_SECONDS


def _max_cooldown_seconds() -> int:
    try:
        return int(os.getenv("LINKEDIN_RATE_LIMIT_MAX_COOLDOWN_SECONDS", str(_DEFAULT_MAX_COOLDOWN_SECONDS)))
    except ValueError:
        return _DEFAULT_MAX_COOLDOWN_SECONDS


def _trip_count_grace_seconds() -> int:
    try:
        return int(os.getenv("LINKEDIN_RATE_LIMIT_TRIP_GRACE_SECONDS", str(_DEFAULT_TRIP_COUNT_GRACE_SECONDS)))
    except ValueError:
        return _DEFAULT_TRIP_COUNT_GRACE_SECONDS


def _resolve_redis_url() -> str:
    """The Redis URL this process should use.

    The Celery broker URL when it points at Redis; on AWS the broker is SQS and the result backend
    is Redis, so fall back to that, then to the local default.
    """
    url = os.getenv("CELERY_BROKER_URL", "")
    if not url.startswith("redis"):
        url = os.getenv("CELERY_RESULT_BACKEND", "")
    if not url.startswith("redis"):
        url = f"redis://redis:{os.getenv('REDIS_PORT', '6379')}/0"
    return url


# One client per (pid, url). `Redis.from_url` builds its OWN ConnectionPool every call, and the
# pool disconnects when the object is collected — so re-deriving the handle per operation cost a
# TCP handshake per Redis command, on paths that run per Selenium action. Keyed on pid because
# Celery forks its workers: a pool built before the fork would hand the same socket to parent and
# child, the same hazard `db.py`'s pool is pid-keyed for.
_CLIENT_STATE: dict = {"client": None, "pid": None, "url": None}


def reset_redis_client() -> None:
    """Drop the cached handle so the next call rebuilds it (tests, and a changed URL)."""
    _CLIENT_STATE.update(client=None, pid=None, url=None)


def _redis_client():
    """Redis handle for the breaker, or None if unavailable (breaker then no-ops).

    Cached per process — see `_CLIENT_STATE`. Never caches a failure: an unavailable Redis returns
    None and is retried on the next call, because "Redis was down once" must not become "the
    breaker is off for the life of this worker".
    """
    try:
        import redis
    except Exception:
        return None
    url = _resolve_redis_url()
    pid = os.getpid()
    if (_CLIENT_STATE["client"] is not None
            and _CLIENT_STATE["pid"] == pid
            and _CLIENT_STATE["url"] == url):
        return _CLIENT_STATE["client"]
    try:
        client = redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    except Exception:
        return None
    _CLIENT_STATE.update(client=client, pid=pid, url=url)
    return client


def shared_redis_client():
    """Public handle to the same Redis this breaker uses (None when unavailable), so other
    runtime-state helpers reuse one URL-resolution rule instead of re-deriving it.
    """
    return _redis_client()


def redis_url() -> str:
    """The Redis URL this process resolves, for a caller that needs its OWN client settings.

    The MCP kill switch reads with sub-second timeouts and no retry, which this module's shared
    2s client does not have. It still takes the URL from here, so there is one resolution rule.
    """
    return _resolve_redis_url()


def mark_rate_limited(reason: str = "") -> None:
    """Trip the breaker — one task's 429 stops the Selenium lanes for everyone on this egress IP.

    The cooldown DOUBLES per consecutive trip (up to the cap) rather than staying fixed, because a
    fixed window is what produced the doom loop: it expired, some task probed LinkedIn, drew a fresh
    429 and re-tripped it every 30 minutes for days. `reason` is stored as the breaker's value purely
    for whoever is reading Redis later.

    Fails open and silently: with Redis unavailable this is a no-op, so a caller may never treat a
    return from here as proof the breaker is open.
    """
    client = _redis_client()
    if client is None:
        return
    try:
        # Escalating back-off: each CONSECUTIVE trip doubles the cooldown — base, 2x, 4x, … up to a
        # cap. A fixed 30-min cooldown meant that as soon as it expired some task probed LinkedIn,
        # drew a fresh 429 and re-tripped it every ~30 min forever (the doom loop). Escalation probes
        # less and less often so the throttled IP can actually recover. The consecutive-trip counter
        # is cleared by a successful login (clear_rate_limit) OR self-expires once a full cooldown +
        # grace elapses with no new trip — see the counter-TTL note below.
        try:
            trips = int(client.incr(_TRIP_COUNT_KEY))
        except Exception:
            trips = 1
        seconds = min(_max_cooldown_seconds(), _cooldown_seconds() * (2 ** max(0, trips - 1)))
        # Counter lives exactly as long as this back-off window plus a grace period. If the throttle
        # lifts, the post-cooldown probe won't re-trip within grace, the counter expires, and the
        # NEXT 429 (if any) escalates from scratch — instead of staying pinned at the cap for a day.
        try:
            client.expire(_TRIP_COUNT_KEY, seconds + _trip_count_grace_seconds())
        except Exception:
            # Best-effort TTL refresh — the counter still has its previous TTL, so a failure here
            # just means slightly less-precise self-reset timing, not a broken breaker. Swallow it.
            pass
        client.set(_COOLDOWN_KEY, reason or "429", ex=seconds)
        try:
            client.setex(_LAST_TRIP_KEY, _LAST_TRIP_TTL_SECONDS, str(int(time.time())))
        except Exception:
            pass  # the ramp reads a missing stamp as unknown and holds, so a lost write is safe
        log_warning(f"LinkedIn 429 circuit breaker OPEN for {seconds}s (consecutive trip #{trips}) "
                    "— Selenium engagement paused", action_type="rate_limit", http_status=429)
        # The warning above stops at the log; PostHog only forwards ERROR and up by default. Emit
        # the trip as its own event so the 429 dashboard tile and its spike alert have a signal
        # (issue #650). Imported here — observability reaches back into this module for Redis.
        # In its own try: the breaker is already OPEN by this point, so a telemetry failure must not
        # fall into the handler below and log "Failed to set the circuit breaker" — that would send
        # whoever is debugging a doom loop looking for a breaker that is in fact working.
        try:
            from cqc_lem.utilities.observability import track_rate_limit_trip
            track_rate_limit_trip(seconds, trips, reason or "429")
        except Exception as e:
            log_warning("Failed to track LinkedIn 429 trip (breaker is open regardless)", exc=e,
                        action_type="rate_limit")
    except Exception as e:
        log_warning("Failed to set LinkedIn 429 circuit breaker", exc=e, action_type="rate_limit")


def seconds_since_last_rate_limit() -> "int | None":
    """Seconds since the breaker last tripped, within the 14-day memory.

    Returns:
        0+ when a trip is remembered; None when none is remembered OR Redis is unreadable. The two
        are indistinguishable here on purpose — the comment ramp treats None as unknown and holds.
    """
    client = _redis_client()
    if client is None:
        return None
    try:
        raw = client.get(_LAST_TRIP_KEY)
        if raw is None:
            return None
        text = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        return max(0, int(time.time()) - int(text))
    except Exception:
        return None


def rate_limit_cooldown_remaining() -> int:
    """Seconds left on the breaker, or 0 if closed / Redis unavailable."""
    client = _redis_client()
    if client is None:
        return 0
    try:
        ttl = client.ttl(_COOLDOWN_KEY)
    except Exception:
        return 0
    return ttl if ttl and ttl > 0 else 0


def clear_rate_limit(reason: str) -> None:
    """Close the breaker AND reset the consecutive-trip counter.

    Called on a successful login, so the next 429 (if any) starts the escalation from the base
    cooldown again. ``reason`` is required and every clear is logged at INFO with its caller
    (#2092): a host cron cleared the breaker daily for 63 days with nothing on record, so a clear
    that cannot say why — or from where — is not allowed to happen silently.

    Args:
        reason: Why the breaker is being lifted, e.g. ``"login_success"``.
    """
    frame = sys._getframe(1)
    caller = f"{frame.f_globals.get('__name__', '?')}.{frame.f_code.co_name}"
    client = _redis_client()
    if client is None:
        return
    try:
        keys_cleared = client.delete(_COOLDOWN_KEY, _TRIP_COUNT_KEY)
    except Exception as e:
        log_warning("Could not clear rate-limit keys", exc=e, reason=reason, caller=caller)
        return
    log_info("LinkedIn rate-limit breaker cleared", reason=reason, caller=caller,
             keys_cleared=keys_cleared)


# --- Manual global automation pause -------------------------------------------------
# A kill-switch to halt ALL Selenium automation (feed commenting, replies, DMs, stats, invites) for
# a set window so a rate-limited account/IP can recover. Enforced centrally in login_to_linkedin
# (every Selenium task logs in) and short-circuited by the high-volume beat dispatchers. Redis-backed
# with a TTL so it auto-expires; fails open (no Redis → not paused) like the breaker.

def pause_automation(seconds: int, reason: str = "manual") -> bool:
    """Pause all Selenium automation for `seconds`. Returns True if the pause was stored."""
    client = _redis_client()
    if client is None:
        return False
    stored_reason = reason or "manual"
    try:
        client.set(_PAUSE_KEY, stored_reason, ex=max(1, int(seconds)))
        # INFO, not WARNING (issue #917): storing a pause is a deliberate state transition, never a
        # degraded path detected HERE. Every caller that considers its own pause a defect already
        # says so where it detects it — the suppression tripwire escalates CRITICAL (#629), the 429
        # breaker warns in mark_rate_limited, and maintenance mode logs its own INFO with the drain
        # detail. The deploy pause is routine (one per release, 4x daily), so a warning here was
        # re-emitted at ERROR on repeat and filed a grouped $exception for working behaviour.
        log_info(f"Automation PAUSED for {int(seconds)}s (reason: {stored_reason})",
                 action_type="rate_limit")
        return True
    except Exception as e:
        log_warning("Failed to set automation pause", exc=e, action_type="rate_limit")
        return False


def resume_automation() -> bool:
    """Lift a manual pause immediately. Returns True on success (or no-op when nothing was paused)."""
    client = _redis_client()
    if client is None:
        return False
    try:
        client.delete(_PAUSE_KEY)
        return True
    except Exception:
        return False


def automation_pause_remaining() -> int:
    """Seconds left on a manual pause, or 0 if not paused / Redis unavailable."""
    client = _redis_client()
    if client is None:
        return 0
    try:
        ttl = client.ttl(_PAUSE_KEY)
    except Exception:
        return 0
    return ttl if ttl and ttl > 0 else 0


def automation_pause_reason() -> "str | None":
    """The reason string stored with the current pause, or None when nothing is paused.

    Lets a caller tell ITS OWN pause apart from someone else's — the deploy maintenance mode
    (utilities/maintenance.py) only lifts a pause it set, so a 429/manual pause survives a deploy.
    """
    client = _redis_client()
    if client is None:
        return None
    try:
        value = client.get(_PAUSE_KEY)
    except Exception:
        return None
    if value is None:
        return None
    return value.decode("utf-8", "ignore") if isinstance(value, bytes) else str(value)


def is_automation_paused() -> bool:
    """Whether the manual/deploy/suppression kill-switch is standing right now.

    Only that switch — the 429 breaker is a separate, independent gate
    (`rate_limit_cooldown_remaining`), so neither answer implies the other. Fails open: no Redis
    reads as NOT paused, because a Redis outage must not be able to freeze every Selenium lane.
    """
    return automation_pause_remaining() > 0


# --- per-user commenting quality hold -------------------------------------------------
# Narrower than the global pause above: this stops ONE user's feed commenting when their comments
# are measurably being demoted out of LinkedIn's 'Most relevant' view (issue #628), while leaving
# their posting, replies and DMs alone — the problem is the comments, not the account. Redis-backed
# with a TTL and fails OPEN (no Redis -> not held), like everything else in this module.

_COMMENT_HOLD_KEY = "linkedin:comment_quality_hold:{user_id}"


def hold_commenting(user_id: int, seconds: int, reason: str = "comment quality") -> bool:
    """Hold this user's feed commenting for `seconds`. Returns True if the hold was stored."""
    client = _redis_client()
    if client is None:
        return False
    try:
        # Resolved once, so the log line below describes what was actually STORED. It used to
        # interpolate the raw arguments, so a defaulted reason logged "(reason: )" and a clamped
        # TTL logged "for 0s" while Redis held "comment quality" for 1s.
        ttl = max(1, int(seconds))
        stored_reason = reason or "comment quality"
        client.set(_COMMENT_HOLD_KEY.format(user_id=int(user_id)), stored_reason, ex=ttl)
        # INFO, not WARNING: storing a hold is a state transition, not a degraded path detected
        # here. The only caller (auto_weekly_comment_quality) follows this with the deliberate
        # log_critical that IS the needs-human flag for issue #628, so warning here filed a second
        # grouped $exception for one verdict. See #917/#1826 and the state-setter section of
        # docs/error-tracking.md.
        log_info(f"Feed commenting HELD for user {user_id} for {ttl}s "
                 f"(reason: {stored_reason})", action_type="comment", user_id=int(user_id))
        return True
    except Exception as e:
        log_warning("Failed to set commenting hold", exc=e, action_type="comment",
                    user_id=user_id)
        return False


def release_commenting_hold(user_id: int) -> bool:
    """Lift a commenting hold immediately (owner action once the comments are fixed)."""
    client = _redis_client()
    if client is None:
        return False
    try:
        client.delete(_COMMENT_HOLD_KEY.format(user_id=int(user_id)))
        return True
    except Exception:
        return False


def commenting_hold_remaining(user_id: int) -> int:
    """Seconds left on this user's commenting hold, or 0 when not held / Redis unavailable."""
    client = _redis_client()
    if client is None:
        return 0
    try:
        ttl = client.ttl(_COMMENT_HOLD_KEY.format(user_id=int(user_id)))
    except Exception:
        return 0
    return ttl if ttl and ttl > 0 else 0


def commenting_hold_reason(user_id: int) -> "str | None":
    """The reason stored with this user's commenting hold, or None when nothing is held."""
    client = _redis_client()
    if client is None:
        return None
    try:
        value = client.get(_COMMENT_HOLD_KEY.format(user_id=int(user_id)))
    except Exception:
        return None
    if value is None:
        return None
    return value.decode("utf-8", "ignore") if isinstance(value, bytes) else str(value)


def is_commenting_held(user_id: int) -> bool:
    """Whether THIS user's feed commenting is held on comment quality (issue #628).

    Narrower than the global pause on purpose: their posting, replies and DMs keep running, because
    the measured problem is the comments and not the account. Fails open (no Redis -> not held).
    """
    return commenting_hold_remaining(user_id) > 0


# The same shape again, for connection invites (#1733/#1732). Two things trip it, and neither is a
# reason to stop the rest of the account:
#
#   * LinkedIn naming an account-level invitation limit or restriction — a WEEKLY ceiling, hence the
#     default TTL. `pause_automation` would be wrong: it is the global Selenium pause, and it would
#     stop commenting, DMs, the feed walk and the newsletter for a week over an invite quota. A 429
#     trip would be wrong too: the breaker is about HTTP throttling and escalates a SHARED cooldown.
#   * a run of invites that could not open a Connect dialog at all. Those failures cost nothing
#     against `max_invites_per_day` (which counts successful sends off immutable `logs` rows), so a
#     dead selector turned a queue backlog into ~20 automated profile visits in twelve hours —
#     precisely the surface LinkedIn's automation detection watches. This is a SAFETY control, so it
#     is deliberately not a feature flag.
#
# Fails OPEN, like everything else here: with Redis down the worst case is one wasted Chrome session
# that re-detects the wall and re-sets the hold, which self-heals. Failing closed would freeze a
# healthy account's outbound on an infrastructure blip.
_INVITE_HOLD_KEY = "linkedin:invite_hold:{user_id}"
_INVITE_FAILURE_KEY = "linkedin:invite_dialog_misses:{user_id}"

INVITE_HOLD_DEFAULT_SECONDS = 7 * 24 * 3600  # the ceiling LinkedIn enforces is weekly
INVITE_MISS_HOLD_SECONDS = 6 * 3600          # a dead route: stop for the day, not the week
INVITE_MISS_STREAK_LIMIT = 3


def hold_invites(user_id: int, seconds: int = INVITE_HOLD_DEFAULT_SECONDS,
                 reason: str = "invite limit") -> bool:
    """Hold this user's outbound connection invites for `seconds`. True if the hold was stored."""
    client = _redis_client()
    if client is None:
        return False
    try:
        # Resolved once, so the log line below describes what was actually STORED. It used to
        # interpolate the raw arguments, so a defaulted reason logged "(reason: None)" and a
        # clamped TTL logged "for 0s" while Redis held "invite limit" for 1s.
        ttl = max(1, int(seconds))
        stored_reason = reason or "invite limit"
        client.set(_INVITE_HOLD_KEY.format(user_id=int(user_id)), stored_reason, ex=ttl)
        # INFO, not WARNING: a stored hold is a state transition, not a degraded path detected here
        # — both callers already log at the level their own trigger deserves. See #917 and the
        # state-setter section of docs/error-tracking.md.
        log_info(f"Connection invites HELD for user {user_id} for {ttl}s "
                 f"(reason: {stored_reason})", action_type="invite_connect", user_id=int(user_id))
        return True
    except Exception as e:
        log_warning("Failed to set invite hold", exc=e, action_type="invite_connect",
                    user_id=user_id)
        return False


def release_invite_hold(user_id: int) -> bool:
    """Lift an invite hold immediately (owner action once the wall has cleared)."""
    client = _redis_client()
    if client is None:
        return False
    try:
        client.delete(_INVITE_HOLD_KEY.format(user_id=int(user_id)))
        client.delete(_INVITE_FAILURE_KEY.format(user_id=int(user_id)))
        return True
    except Exception:
        return False


def invite_hold_remaining(user_id: int) -> int:
    """Seconds left on this user's invite hold, or 0 when not held / Redis unavailable."""
    client = _redis_client()
    if client is None:
        return 0
    try:
        ttl = client.ttl(_INVITE_HOLD_KEY.format(user_id=int(user_id)))
    except Exception:
        return 0
    return ttl if ttl and ttl > 0 else 0


def invite_hold_reason(user_id: int) -> "str | None":
    """The reason stored with this user's invite hold, or None when nothing is held."""
    client = _redis_client()
    if client is None:
        return None
    try:
        value = client.get(_INVITE_HOLD_KEY.format(user_id=int(user_id)))
    except Exception:
        return None
    if value is None:
        return None
    return value.decode("utf-8", "ignore") if isinstance(value, bytes) else str(value)


def is_invites_held(user_id: int) -> bool:
    """Whether THIS user's connection invites are held. Fails open (no Redis -> not held)."""
    return invite_hold_remaining(user_id) > 0


def record_invite_dialog_miss(user_id: int) -> int:
    """Count one invite that could not open a Connect dialog, and hold the lane at the limit.

    The streak key expires on its own, so a single miss between working invites can never accumulate
    into a hold across days — only a genuine RUN of them does. Returns the streak length; 0 when
    Redis is unavailable, which is the fail-open answer (nothing counted, nothing held).
    """
    client = _redis_client()
    if client is None:
        return 0
    key = _INVITE_FAILURE_KEY.format(user_id=int(user_id))
    try:
        streak = int(client.incr(key))
        if streak == 1:
            client.expire(key, INVITE_MISS_HOLD_SECONDS)
    except Exception as e:
        log_warning("Failed to count an invite dialog miss", exc=e, action_type="invite_connect")
        return 0
    if streak >= INVITE_MISS_STREAK_LIMIT and not is_invites_held(user_id):
        hold_invites(user_id, INVITE_MISS_HOLD_SECONDS,
                     reason=f"{streak} consecutive invites could not open a Connect dialog")
    return streak


def clear_invite_dialog_misses(user_id: int) -> None:
    """Reset the miss streak — an invite that went out proves the route works."""
    client = _redis_client()
    if client is None:
        return
    try:
        client.delete(_INVITE_FAILURE_KEY.format(user_id=int(user_id)))
    except Exception:
        return


# --- suppression tripwire state -------------------------------------------------
# The record of WHY engagement was auto-paused for silent-suppression (issue #629). The pause itself
# is the global `pause_automation` breaker above — this is the per-user evidence beside it, so the
# Account banner can explain the stop in plain language and the daily check can tell its own trip
# apart from a manual/maintenance pause. Deliberately has NO TTL: the tripwire never auto-resumes, a
# human clears it via clear_suppression_trip. Fails open (no Redis -> not tripped) like the rest.

_SUPPRESSION_KEY = "linkedin:suppression_trip:{user_id}"
SUPPRESSION_PAUSE_REASON_PREFIX = "suppression"


def suppression_pause_reason(user_id: int) -> str:
    """The `pause_automation` reason string this tripwire writes, tagged with the user whose signals
    tripped it so a later run can tell its own pause apart from a manual or maintenance one.
    """
    return f"{SUPPRESSION_PAUSE_REASON_PREFIX}:{int(user_id)}"


def is_suppression_pause(reason: "str | None") -> bool:
    """Was this pause set by the suppression tripwire, rather than by a human or a deploy?

    A PREFIX match, so it holds for the per-user form `suppression:<id>` that
    `suppression_pause_reason` writes. Missing or empty reads False: an unattributed pause is treated
    as somebody else's, which is the safe direction — the tripwire only ever lifts its OWN pause.
    """
    return bool(reason) and str(reason).startswith(SUPPRESSION_PAUSE_REASON_PREFIX)


def is_measurement_paused() -> bool:
    """Whether the standing pause also stops READ-ONLY measurement (post-stat / follower capture).

    Every pause does — except the suppression tripwire's own, which must not. The daily stats scrape
    is what produces the very readings the tripwire re-evaluates: freeze it and the engagement trend
    stays stuck at the collapsed numbers forever, so a recovered account can never be seen to have
    recovered and the daily re-arm extends the pause indefinitely. It would also make the notice the
    user is sent ("your scheduled posts still publish and we keep collecting your analytics")
    untrue. The 429 breaker still gates these lanes separately — this only narrows OUR pause.
    """
    if not is_automation_paused():
        return False
    return not is_suppression_pause(automation_pause_reason())


def record_suppression_trip(user_id: int, reason: str, detail: "dict | None" = None,
                            tripped_at: "str | None" = None) -> bool:
    """Persist the trip. Returns True if it was stored."""
    client = _redis_client()
    if client is None:
        return False
    payload = {"user_id": int(user_id), "reason": reason or "suppression",
               "tripped_at": tripped_at or datetime.now(timezone.utc).isoformat(),
               "detail": detail or {}}
    try:
        client.set(_SUPPRESSION_KEY.format(user_id=int(user_id)), json.dumps(payload, default=str))
        return True
    except Exception as e:
        log_warning("Failed to record suppression trip", exc=e, user_id=int(user_id),
                    action_type="rate_limit")
        return False


def clear_suppression_trip(user_id: int) -> bool:
    """Human re-enable: forget the trip. Lifting the automation pause is the caller's separate,
    explicit step — clearing the record must never be what silently restarts engagement.
    """
    client = _redis_client()
    if client is None:
        return False
    try:
        client.delete(_SUPPRESSION_KEY.format(user_id=int(user_id)))
        return True
    except Exception:
        return False


def suppression_trip_state(user_id: int) -> "dict | None":
    """The stored trip for this user, or None when the tripwire has not fired (or Redis is down)."""
    client = _redis_client()
    if client is None:
        return None
    try:
        raw = client.get(_SUPPRESSION_KEY.format(user_id=int(user_id)))
    except Exception:
        return None
    if raw is None:
        return None
    text = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
    try:
        state = json.loads(text)
    except ValueError:
        return {"user_id": int(user_id), "reason": text, "tripped_at": None, "detail": {}}
    return state if isinstance(state, dict) else None


def is_suppression_tripped(user_id: int) -> bool:
    """Whether the tripwire has fired for this user and no human has cleared it.

    Separate question from whether automation is currently paused: the trip record carries NO TTL, so
    it outlives the pause it caused and only `clear_suppression_trip` ends it. Fails open (no Redis ->
    not tripped), so an outage can never manufacture a standing trip.
    """
    return suppression_trip_state(user_id) is not None


# --- egress failure streak (#2346) ------------------------------------------------
# `LinkedInEgressUnreachable` is a self-clearing back-off for ONE session — and the log escalation
# deliberately never escalates that family. That is right for a blip and wrong for an outage: on
# 2026-10-09 every Selenium lane failed this way for over nine hours and nothing went past WARNING.
# This streak is the separate signal: per user, it remembers when the current run of egress
# failures began and how many sessions it has cost, so login_to_linkedin can escalate ONCE when it
# persists. Any successful login clears it. Fails open like everything else here: with Redis down
# nothing is counted and nothing escalates, which is today's behaviour, never a false alarm.

_EGRESS_STREAK_KEY = "linkedin:egress_streak:{user_id}"
_DEFAULT_EGRESS_ESCALATE_AFTER_SECONDS = 2 * 3600
_DEFAULT_EGRESS_ESCALATE_MIN_FAILURES = 3
# Long enough to span any realistic outage, short enough that a streak abandoned by a user who
# stopped automating does not sit in Redis forever. Refreshed on every failure.
_EGRESS_STREAK_TTL_SECONDS = 7 * 24 * 3600
# Owner email cadence (#2620): one per 24h slot counted from the escalation. Each slot is claimed
# with an HSETNX on `notified_<slot>`, so two workers failing together cannot both send.
_EGRESS_RENOTIFY_SECONDS = 24 * 3600
_EGRESS_NOTIFIED_PREFIX = "notified_"
# Words only (failure kind, host class) — never a host, port or credential.
_EGRESS_LABEL_FIELDS = ("kind", "host_class")


def _egress_escalate_after_seconds() -> int:
    try:
        return max(0, int(os.getenv("LINKEDIN_EGRESS_ESCALATE_AFTER_SECONDS",
                                    str(_DEFAULT_EGRESS_ESCALATE_AFTER_SECONDS))))
    except ValueError:
        return _DEFAULT_EGRESS_ESCALATE_AFTER_SECONDS


def _egress_escalate_min_failures() -> int:
    try:
        return max(1, int(os.getenv("LINKEDIN_EGRESS_ESCALATE_MIN_FAILURES",
                                    str(_DEFAULT_EGRESS_ESCALATE_MIN_FAILURES))))
    except ValueError:
        return _DEFAULT_EGRESS_ESCALATE_MIN_FAILURES


def _decode_streak(raw: "dict | None") -> "dict | None":
    """A Redis hash (bytes or str keys) as {first_at, count, escalated_at}, or None when empty."""
    if not raw:
        return None
    out: dict = {}
    notified = 0
    for k, v in raw.items():
        key = k.decode("utf-8", "ignore") if isinstance(k, bytes) else str(k)
        val = v.decode("utf-8", "ignore") if isinstance(v, bytes) else v
        if key in _EGRESS_LABEL_FIELDS:
            out[key] = str(val)[:64]
            continue
        if key.startswith(_EGRESS_NOTIFIED_PREFIX):
            notified += 1
            continue
        try:
            out[key] = int(val)
        except (TypeError, ValueError):
            continue
    if "first_at" not in out:
        return None
    out["notified"] = notified
    out.setdefault("count", 0)
    out.setdefault("escalated_at", None)
    return out


def record_egress_failure(user_id: int, now: "float | None" = None, kind: "str | None" = None,
                          host_class: "str | None" = None) -> "dict | None":
    """Count one session whose browser never reached linkedin.com, and say whether to escalate.

    Args:
        user_id: The account whose session failed.
        now: Epoch seconds; defaults to the wall clock (tests pass it).
        kind: Failure kind word (``base_page_not_origin``, ``feed_transport_error``); the latest
            one is kept on the streak.
        host_class: Class of the page the browser sat on (``linkedin``, ``browser_error_page``,
            ``other``, ``unknown``).

    Returns:
        ``{"first_at", "count", "elapsed_seconds", "escalate_now", "notify_now", "kind",
        "host_class"}``, or None when Redis is
        unavailable (fail open: nothing counted, nothing escalates). ``escalate_now`` is True for
        exactly ONE failure per streak — the first one at which the streak is both at least
        ``LINKEDIN_EGRESS_ESCALATE_MIN_FAILURES`` sessions long AND older than
        ``LINKEDIN_EGRESS_ESCALATE_AFTER_SECONDS``. Both, not either: the session floor alone
        would page on a burst of retries inside a few minutes (a deploy, a proxy blip), and the
        window alone would page on two sessions hours apart. The once-only claim is an ``HSETNX``,
        so two workers failing at the same moment cannot both escalate. ``notify_now`` is True when
        the owner email is due: at the escalation, then at most once per 24h while the streak lasts.
    """
    client = _redis_client()
    if client is None:
        return None
    key = _EGRESS_STREAK_KEY.format(user_id=int(user_id))
    ts = int(now if now is not None else time.time())
    try:
        client.hsetnx(key, "first_at", ts)
        client.hincrby(key, "count", 1)
        for field, value in (("kind", kind), ("host_class", host_class)):
            if value:
                client.hset(key, field, str(value)[:64])
        client.expire(key, _EGRESS_STREAK_TTL_SECONDS)
        state = _decode_streak(client.hgetall(key))
    except Exception as e:
        log_warning("Failed to record a LinkedIn egress failure", exc=e, action_type="login")
        return None
    if state is None:
        return None
    elapsed = max(0, ts - state["first_at"])
    escalate_now = False
    if (state["escalated_at"] is None and state["count"] >= _egress_escalate_min_failures()
            and elapsed >= _egress_escalate_after_seconds()):
        try:
            escalate_now = bool(client.hsetnx(key, "escalated_at", ts))
        except Exception:
            escalate_now = False
    notify_now = False
    escalated_at = ts if escalate_now else state["escalated_at"]
    if escalated_at is not None:
        slot = max(0, ts - escalated_at) // _EGRESS_RENOTIFY_SECONDS
        try:
            notify_now = bool(client.hsetnx(key, f"{_EGRESS_NOTIFIED_PREFIX}{slot}", ts))
        except Exception:
            notify_now = False
    return {"first_at": state["first_at"], "count": state["count"], "elapsed_seconds": elapsed,
            "escalate_now": escalate_now, "notify_now": notify_now,
            "kind": state.get("kind"), "host_class": state.get("host_class")}


def clear_egress_failures(user_id: "int | None") -> "dict | None":
    """Forget this user's egress failure streak — a successful login proves the route works.

    Returns:
        The streak that was cleared (``first_at``, ``count``, ``escalated_at``, ``notified`` — the
        number of owner emails sent), so the caller can log a recovery for one that had escalated;
        None when there was none or Redis is down.
    """
    if not user_id:
        return None
    client = _redis_client()
    if client is None:
        return None
    key = _EGRESS_STREAK_KEY.format(user_id=int(user_id))
    try:
        state = _decode_streak(client.hgetall(key))
        if state is not None:
            client.delete(key)
        return state
    except Exception:
        return None


def egress_streak_state(user_id: int) -> "dict | None":
    """The current streak for this user.

    Returns:
        The streak, or None when the last session reached LinkedIn — or when Redis is unavailable,
        which this fail-open helper cannot tell apart.
    """
    client = _redis_client()
    if client is None:
        return None
    try:
        return _decode_streak(client.hgetall(_EGRESS_STREAK_KEY.format(user_id=int(user_id))))
    except Exception:
        return None


def egress_streak_summary() -> "dict | None":
    """Fleet-wide egress outage reading for `/health/deep` (#2620): only escalated streaks count.

    Returns:
        ``{"down_since", "failures", "kind"}`` — ``down_since`` is the earliest ``first_at`` among
        escalated streaks (None when none), ``failures`` their summed session count and ``kind``
        the oldest streak's failure kind. None when Redis is unavailable, so callers report nulls.
    """
    client = _redis_client()
    if client is None:
        return None
    try:
        streaks = []
        for key in client.scan_iter(match=_EGRESS_STREAK_KEY.format(user_id="*"), count=100):
            state = _decode_streak(client.hgetall(key))
            if state is not None and state.get("escalated_at") is not None:
                streaks.append(state)
    except Exception:
        return None
    if not streaks:
        return {"down_since": None, "failures": 0, "kind": None}
    oldest = min(streaks, key=lambda st: st["first_at"])
    return {"down_since": oldest["first_at"], "failures": sum(st["count"] for st in streaks),
            "kind": oldest.get("kind")}


# --- egress failure inside the current task (#2620) -------------------------------
# A lane that catches `LinkedInEgressUnreachable` returns "Skipped — rate limited" and Celery records
# SUCCESS. On 2026-11-23 that hid a 10-hour outage: every run said succeeded. The lane's own
# handling stays exactly as it is (deferral, no attempt charged, no 429 breaker). What changes is
# the task boundary: `DailyCapAwareTask` opens a scope per task, the login gate marks it when the
# browser never reached linkedin.com, and a task that ends with the mark still set is reported as
# FAILED (see `app/task_outcome.py`). A later successful login in the same task clears the mark.
# Outside a task (no scope) marking is a no-op.

_EGRESS_TASK_SCOPE: ContextVar[Optional[dict]] = ContextVar("lem_egress_task_scope", default=None)


def begin_egress_task_scope() -> Optional[Token]:
    """Open a per-task egress scope; None when one is already open (a task called inside a task).

    Returns:
        The token to pass to `end_egress_task_scope`, or None for a nested call, which then shares
        the outer task's scope so the outermost task is the one that reports.
    """
    if _EGRESS_TASK_SCOPE.get() is not None:
        return None
    return _EGRESS_TASK_SCOPE.set({"unreachable": False})


def end_egress_task_scope(token: Optional[Token]) -> None:
    """Close the scope `begin_egress_task_scope` opened (no-op for a nested call's None)."""
    if token is not None:
        _EGRESS_TASK_SCOPE.reset(token)


def mark_egress_unreachable_in_task(unreachable: bool = True) -> None:
    """Record (or, after a login that worked, clear) that this task's browser never reached LinkedIn."""
    scope = _EGRESS_TASK_SCOPE.get()
    if scope is not None:
        scope["unreachable"] = bool(unreachable)


def egress_unreachable_in_task() -> bool:
    """Whether the current task's last login attempt failed on the egress route."""
    scope = _EGRESS_TASK_SCOPE.get()
    return bool(scope and scope.get("unreachable"))


# --- single-flight task locks -------------------------------------------------
# A per-user run lock so overlapping schedules of the SAME Selenium task (e.g. feed commenting
# fired by the pre-post trigger, the golden-hour beat, and its own self-requeue) can't run
# concurrently and double-act on the feed. Fails OPEN: if Redis is unavailable the lock no-ops
# (returns a sentinel token) so behaviour is unchanged rather than blocking the task entirely.
_LOCK_PREFIX = "linkedin:runlock:"
_LOCK_FAILOPEN = ("no-redis", "lock-error")


def acquire_run_lock(name: str, ttl_seconds: int = 1800) -> "str | None":
    """Try to take a named single-flight lock. Returns an opaque token to pass to
    release_run_lock() if acquired (or a fail-open sentinel if Redis is down), else None when
    another holder is active. TTL auto-expires the lock if the holder crashes without releasing.
    """
    client = _redis_client()
    if client is None:
        return "no-redis"  # fail open — don't block the task when Redis is unavailable
    token = f"{os.getpid()}-{name}"
    try:
        if client.set(f"{_LOCK_PREFIX}{name}", token, nx=True, ex=max(1, int(ttl_seconds))):
            return token
        return None
    except Exception as e:
        log_warning("Run-lock acquire failed — proceeding without lock", exc=e, action_type="rate_limit")
        return "lock-error"  # fail open


def release_run_lock(name: str, token: "str | None") -> None:
    """Release a lock only if we still hold the same token (never free another holder's lock, e.g.
    one that TTL-expired and was reacquired). No-ops for the fail-open sentinels.
    """
    if not token or token in _LOCK_FAILOPEN:
        return
    client = _redis_client()
    if client is None:
        return
    try:
        current = client.get(f"{_LOCK_PREFIX}{name}")
        if current is not None and current.decode("utf-8", "ignore") == token:
            client.delete(f"{_LOCK_PREFIX}{name}")
    except Exception as e:
        log_warning("Could not release run lock", exc=e, lock_name=name)
