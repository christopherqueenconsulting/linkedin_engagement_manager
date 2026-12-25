"""Human-pacing engine — the one place engagement CADENCE is decided (issue #626).

LinkedIn's comment-bot detection keys on cadence, not content: engaging seconds after a post
appears, machine-exact daily start times, identical intervals, and a flat daily volume are all
signals no human produces. Three knobs live here, plus the governor that keeps them honest:

1. **Read-time delay** (`read_delay_seconds`) — before commenting we wait as long as it would take
   to actually READ the target post (scaled by its length) plus a little browse time, floored at
   `PACING_READ_MIN_SECONDS` and ceilinged at `PACING_READ_MAX_SECONDS`. We never interact faster
   than a human could have read the thing.
2. **Schedule jitter** (`dispatch_jitter_seconds`) — beat-dispatched engagement tasks get a random
   forward countdown instead of firing on the crontab minute. The delay is forward-only because a
   beat tick cannot dispatch into the past; the staggered per-user slot (issue #554) already
   supplies the "±" half by spreading users across a window. Replies to comments on the user's OWN
   post use the `PACE_RESPONSIVE` profile — answering fast is human, so those are jittered by
   seconds, not by an hour.
3. **Variable daily volume** (`daily_budget`) — each day's allowance is a random draw from the
   user's configured cap (40–100% by default) with weekend asymmetry and occasional rest days,
   rather than the same number every day. The draw is seeded from (user, action, day) so it is
   STABLE: a retry, a second worker, or a Redis outage all re-derive the same number instead of
   re-rolling a fresh (possibly larger) budget mid-day.

`record_action` / `remaining_actions` are the account-level governor: every engagement lane
(commenting, replies, DMs, invites) reports what it spent into one per-day counter, so the combined
traffic can't exceed the account envelope even though each lane checks its own cap separately.

4. **Browser-session budget** (`session_budget_decision`) — how many browser sessions one account may
   open per hour and per day, how far apart, and when the next one may start. Off unless
   `SESSION_BUDGET_MODE` says otherwise (docs/session-rotation-and-browser-plan.md).

Everything here fails OPEN. No Redis, or `HUMAN_PACING_ENABLED=false`, degrades to the pre-#626
behaviour (full cap, no jitter, no added delay) rather than blocking engagement. The breaker in
`utilities/linkedin/rate_limit.py` is a separate, harder gate and is unaffected — pacing only ever
makes us slower, never more aggressive.

Nothing here sleeps longer than `MAX_INLINE_SLEEP_SECONDS`: a Celery worker must never be parked on
a long sleep, so anything beyond a read delay is expressed as an `apply_async(countdown=...)`.
"""

import hashlib
import os
import random
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional

from cqc_lem.utilities.linkedin.rate_limit import seconds_since_last_rate_limit, shared_redis_client
from cqc_lem.utilities.logger import log_debug, log_info, log_warning

# Engagement lanes the governor accounts for. Each maps to one per-day cap in engagement_preferences.
ACTION_COMMENT = "comment"
ACTION_REPLY = "reply"
ACTION_DM = "dm"
ACTION_INVITE = "invite"
# Company-page invites (issue #732) draw their OWN daily budget: they run on a different, smaller cap
# (`max_company_page_invites_per_day`) than connection invites, and `daily_budget` keys its stored
# draw on the action alone — so sharing ACTION_INVITE would let whichever lane ran first that day
# write the other's budget, silently halving the connection lane whenever page invites drew first.
# It is deliberately NOT in ENVELOPE_ACTIONS / ACTION_CAP_PREF: page invites still SPEND the account
# envelope (they `record_action` under ACTION_INVITE, which is also their harder ceiling), they just
# must not enlarge it with a second cap of their own.
ACTION_COMPANY_INVITE = "company_invite"
# Affiliate promotional CONTENT (issue #770). Deliberately outside ENGAGEMENT_ACTIONS/ENVELOPE_ACTIONS:
# it is a generated POST, and posting is API-driven — it was never gated by the engagement envelope
# (the same reason #629's suppression pause covers engagement only). It draws its own daily budget
# purely so the writer inherits the rest-day and variable-volume behaviour every other lane has.
ACTION_AFFILIATE_PROMO = "affiliate_promo"
# Following a roster target (issue #962). LinkedIn rate-limits follows and bulk-following is one of
# the oldest bot signatures there is, so this lane draws its own small daily budget rather than
# riding the comment lane's. It is deliberately NOT in ENVELOPE_ACTIONS: a follow is one click on a
# page the roster pass already opened, and letting it into the envelope would ENLARGE the account's
# daily allowance by its cap (`account_envelope` sums every envelope lane's budget) — the opposite
# of what a conservative opt-in should do. The caller still passes `caps`, so an account that has
# spent its comment/DM/invite envelope stops following too: bounded by the envelope, never adding
# to it.
ACTION_FOLLOW = "follow"
# Withdrawing a stale pending invite (issue #969). Its own key for the same reason ACTION_COMPANY_
# INVITE has one — it runs on a different cap (`STALE_INVITE_WITHDRAWALS_PER_DAY`) and would
# otherwise overwrite the connection lane's stored daily draw. Deliberately NOT in ENVELOPE_ACTIONS:
# `account_envelope` sums every envelope lane's budget, so joining it would ENLARGE a day's outbound
# allowance — and a withdrawal is housekeeping, not outbound engagement. The caller still passes
# `caps`, so an account that has spent its envelope stops withdrawing too: bounded by it, never
# adding to it.
ACTION_WITHDRAW_INVITE = "withdraw_invite"
ENGAGEMENT_ACTIONS = (ACTION_COMMENT, ACTION_REPLY, ACTION_DM, ACTION_INVITE)

# Which preference key caps each lane.
ACTION_CAP_PREF = {
    ACTION_COMMENT: "max_comments_per_day",
    ACTION_DM: "max_dms_per_day",
    ACTION_INVITE: "max_invites_per_day",
    ACTION_FOLLOW: "max_follows_per_day",
}

# Lanes that spend the account envelope. Replies are deliberately NOT one of them: a reply is an
# answer to someone who spoke to us on our OWN post, and going quiet on those to protect a
# commenting budget is worse for the account than the cadence risk it would avoid (the G7 golden-hour
# exemption). They are still recorded per-lane for visibility, and still jittered (PACE_RESPONSIVE) —
# they just never consume what discretionary outbound spends.
ENVELOPE_ACTIONS = (ACTION_COMMENT, ACTION_DM, ACTION_INVITE)

# Jitter profiles.
PACE_STANDARD = "standard"      # discretionary outbound — jitter by tens of minutes
PACE_RESPONSIVE = "responsive"  # answering someone on our own post — jitter by seconds

# A Celery worker parked on a sleep is a worker not doing work; long delays must be scheduled with
# countdown/eta instead. Every inline pacing sleep this module hands out is clamped below this.
MAX_INLINE_SLEEP_SECONDS = 300

_DEFAULTS = {
    "PACING_READ_MIN_SECONDS": 45.0,
    "PACING_READ_MAX_SECONDS": 240.0,
    "PACING_READ_WPM": 240.0,
    "PACING_BROWSE_MIN_SECONDS": 3.0,
    "PACING_BROWSE_MAX_SECONDS": 25.0,
    "PACING_JITTER_MIN_MINUTES": 30.0,
    "PACING_JITTER_MAX_MINUTES": 90.0,
    "PACING_RESPONSIVE_JITTER_MAX_SECONDS": 180.0,
    "PACING_DM_GAP_MIN_MINUTES": 8.0,
    "PACING_DM_GAP_MAX_MINUTES": 20.0,
    "PACING_BUDGET_MIN_RATIO": 0.4,
    "PACING_BUDGET_MAX_RATIO": 1.0,
    "PACING_REST_DAY_CHANCE": 0.08,
    "PACING_WEEKEND_RATIO": 0.55,
    "SESSION_BUDGET_PER_HOUR": 2.0,
    "SESSION_BUDGET_PER_DAY": 12.0,
    "SESSION_BUDGET_MIN_RATIO": 0.6,
    "SESSION_GAP_MIN_MINUTES": 35.0,
    "SESSION_GAP_MAX_MINUTES": 110.0,
    "SESSION_WARMUP_DWELL_MIN_SECONDS": 40.0,
    "SESSION_WARMUP_DWELL_MAX_SECONDS": 110.0,
}

_BUDGET_KEY = "pacing:budget:{action}:{user_id}:{day}"
_USED_KEY = "pacing:used:{user_id}:{day}"
_USED_TOTAL_FIELD = "total"
# Long enough to outlast the day it was written on (any timezone), short enough to garbage-collect.
_DAY_TTL_SECONDS = 36 * 60 * 60


def pacing_enabled() -> bool:
    """False turns the whole engine into a no-op — full cap, no jitter, no added read delay."""
    return (os.environ.get("HUMAN_PACING_ENABLED") or "true").strip().lower() not in ("0", "false", "no")


def _env_float(name: str) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return _DEFAULTS[name]
    try:
        return float(raw)
    except ValueError:
        log_warning(f"{name} ignored (not a number: {raw!r})")
        return _DEFAULTS[name]


def _today(day: Optional[date] = None) -> date:
    return day or datetime.now(timezone.utc).date()


def _seeded_rng(*parts) -> random.Random:
    """A Random seeded from the given parts — the same (user, action, day) always draws the same
    numbers, which is what makes a day's budget survive retries and Redis outages alike.
    """
    salt = os.environ.get("PACING_SEED") or ""
    digest = hashlib.sha256(":".join([salt] + [str(p) for p in parts]).encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


# --- 1. read-time delay ------------------------------------------------------------------------

def read_delay_seconds(content: str, rng: Optional[random.Random] = None) -> float:
    """How long to wait before engaging with a post of this length, in seconds.

    Reading time at `PACING_READ_WPM` plus a random browse/scroll allowance, clamped into
    [`PACING_READ_MIN_SECONDS`, `PACING_READ_MAX_SECONDS`]. The floor is the point: a 12-word post
    still costs 45s, because commenting three seconds after a post rendered is the single loudest
    bot tell. Returns 0.0 when pacing is disabled.
    """
    if not pacing_enabled():
        return 0.0
    rng = rng or random
    words = len((content or "").split())
    wpm = max(1.0, _env_float("PACING_READ_WPM"))
    reading = words / wpm * 60.0
    browse = rng.uniform(_env_float("PACING_BROWSE_MIN_SECONDS"), _env_float("PACING_BROWSE_MAX_SECONDS"))
    low = max(0.0, _env_float("PACING_READ_MIN_SECONDS"))
    # The ceiling also keeps this sleep inline-safe: a worker never parks past MAX_INLINE_SLEEP_SECONDS.
    high = min(float(MAX_INLINE_SLEEP_SECONDS), max(low, _env_float("PACING_READ_MAX_SECONDS")))
    return min(high, max(low, reading + browse))


def pace_read(content: str, user_id: Optional[int] = None) -> float:
    """Sleep for `read_delay_seconds(content)` and return the delay actually used."""
    delay = read_delay_seconds(content)
    if delay <= 0:
        return 0.0
    log_debug(f"Human-pacing read delay {delay:.0f}s before engaging", user_id=user_id,
              action_type="comment", duration_ms=int(delay * 1000))
    time.sleep(delay)
    return delay


# --- 2. schedule jitter ------------------------------------------------------------------------

def dispatch_jitter_seconds(profile: str = PACE_STANDARD,
                            rng: Optional[random.Random] = None) -> int:
    """A countdown (seconds) to hand `apply_async` so a beat-dispatched engagement task doesn't
    start on the crontab's exact minute. `PACE_RESPONSIVE` keeps replies on our own post fast
    (seconds of jitter) while still breaking the machine-exact timing. 0 when pacing is disabled.
    """
    if not pacing_enabled():
        return 0
    rng = rng or random
    if profile == PACE_RESPONSIVE:
        return int(rng.uniform(0.0, max(0.0, _env_float("PACING_RESPONSIVE_JITTER_MAX_SECONDS"))))
    low = max(0.0, _env_float("PACING_JITTER_MIN_MINUTES")) * 60.0
    high = max(low, _env_float("PACING_JITTER_MAX_MINUTES") * 60.0)
    return int(rng.uniform(low, high))


def dm_send_gap_seconds(user_id: int, dm_id: int) -> int:
    """The minimum gap (seconds) to hold after one scheduled DM before the next one to go out.

    A backlog of approved DMs that all fell due at once used to leave in one burst — five in two
    minutes, seven in under five (issue #2103). The draw is seeded on (user, dm), so a re-run scan
    re-derives the same gap instead of re-rolling it. 0 when pacing is disabled.
    """
    if not pacing_enabled():
        return 0
    low = max(0.0, _env_float("PACING_DM_GAP_MIN_MINUTES")) * 60.0
    high = max(low, _env_float("PACING_DM_GAP_MAX_MINUTES") * 60.0)
    return int(_seeded_rng(user_id, "dm_gap", dm_id).uniform(low, high))


# --- 3. variable daily volume ------------------------------------------------------------------

def is_rest_day(user_id: int, day: Optional[date] = None) -> bool:
    """True on the occasional day this account does no discretionary engagement at all. Account-level
    (not per-lane) — a human who is offline is offline for everything.
    """
    if not pacing_enabled():
        return False
    chance = min(1.0, max(0.0, _env_float("PACING_REST_DAY_CHANCE")))
    return _seeded_rng("rest", user_id, _today(day).isoformat()).random() < chance


def _draw_budget(user_id: int, action: str, cap: int, day: date) -> int:
    rng = _seeded_rng("budget", user_id, action, day.isoformat())
    low = max(0.0, _env_float("PACING_BUDGET_MIN_RATIO"))
    high = max(low, _env_float("PACING_BUDGET_MAX_RATIO"))
    ratio = rng.uniform(low, high)
    if day.weekday() >= 5:  # Sat/Sun — real people post and comment less on weekends
        ratio *= max(0.0, _env_float("PACING_WEEKEND_RATIO"))
    if is_rest_day(user_id, day):
        return 0
    # A non-zero cap always keeps at least one action: the draw shapes volume, it must not silently
    # zero out a lane the user explicitly enabled (that is what rest days are for).
    return max(1, int(round(cap * ratio)))


def daily_budget(user_id: int, action: str, cap: int, day: Optional[date] = None) -> int:
    """Today's allowance for one engagement lane — a stable random draw from `cap`.

    Persisted in Redis for the day so a mid-day cap edit (or a re-run) doesn't change the number
    already being spent against; the draw is seeded anyway, so with no Redis the same value is
    re-derived rather than re-rolled. Returns `cap` unchanged when pacing is disabled.

    The stored value is still clamped to the CURRENT cap on the way out: stability must never make
    us more aggressive than the user's own setting, so lowering a cap mid-day (the one edit someone
    makes because they're worried about the account) takes effect immediately.
    """
    cap = max(0, int(cap or 0))
    if not pacing_enabled() or cap == 0:
        return cap
    day = _today(day)
    key = _BUDGET_KEY.format(action=action, user_id=int(user_id), day=day.isoformat())
    client = shared_redis_client()
    if client is not None:
        try:
            stored = client.get(key)
            if stored is not None:
                return max(0, min(cap, int(stored)))
        except (ValueError, TypeError):
            pass  # corrupt value — fall through and re-derive
        except Exception as e:
            log_warning("Could not read today's pacing budget", exc=e, user_id=user_id)
            client = None
    budget = _draw_budget(user_id, action, cap, day)
    if client is not None:
        try:
            client.set(key, budget, ex=_DAY_TTL_SECONDS)
        except Exception as e:
            log_warning("Could not persist today's pacing budget", exc=e, user_id=user_id)
    return budget


def engagement_caps_from_prefs(prefs: Optional[dict]) -> Dict[str, int]:
    """The per-lane caps the governor's envelope is built from, read off engagement_preferences.

    Only ENVELOPE_ACTIONS appear — replies are outside the envelope on purpose (see above).
    """
    prefs = prefs or {}
    caps: Dict[str, int] = {}
    for action in ENVELOPE_ACTIONS:
        try:
            caps[action] = max(0, int(prefs.get(ACTION_CAP_PREF[action]) or 0))
        except (TypeError, ValueError):
            caps[action] = 0
    return caps


# --- the account-level governor ----------------------------------------------------------------

def record_action(user_id: int, action: str, count: int = 1) -> None:
    """Report one completed engagement action into the shared per-day counter. Best-effort.

    Only ENVELOPE_ACTIONS add to the account total; a reply is counted in its own field so the day
    can still be audited, without letting a busy thread on the user's own post eat the outbound
    budget.
    """
    if count <= 0:
        return
    client = shared_redis_client()
    if client is None:
        return
    key = _USED_KEY.format(user_id=int(user_id), day=_today().isoformat())
    try:
        client.hincrby(key, action, int(count))
        if action in ENVELOPE_ACTIONS:
            client.hincrby(key, _USED_TOTAL_FIELD, int(count))
        client.expire(key, _DAY_TTL_SECONDS)
    except Exception as e:
        log_warning("Could not record engagement action for pacing", exc=e, user_id=user_id)


def actions_used_today(user_id: int, action: Optional[str] = None,
                       day: Optional[date] = None) -> int:
    """Actions this account has spent today across every lane (or in one lane when `action` is
    given). 0 when Redis is unavailable — the governor then can't restrict anything, which is the
    intended fail-open.
    """
    client = shared_redis_client()
    if client is None:
        return 0
    key = _USED_KEY.format(user_id=int(user_id), day=_today(day).isoformat())
    try:
        raw = client.hget(key, action or _USED_TOTAL_FIELD)
    except Exception as e:
        log_warning("Could not read today's pacing usage", exc=e, user_id=user_id)
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def account_envelope(user_id: int, caps: Dict[str, int], day: Optional[date] = None) -> int:
    """The account's total engagement allowance today — the sum of every lane's paced budget. This
    is what stops commenting, DMs and invites from each spending a full cap on the same day.
    """
    return sum(daily_budget(user_id, action, cap, day) for action, cap in (caps or {}).items())


def remaining_actions(user_id: int, action: str, cap: int, used_today: int,
                      caps: Optional[Dict[str, int]] = None, day: Optional[date] = None) -> int:
    """How many more `action`s this account may take right now.

    The smaller of what the lane has left (its paced budget minus what the DB says it already spent)
    and what the account envelope has left across every lane. Pass `caps` (from
    `engagement_caps_from_prefs`) to engage the account-level governor; without it the envelope is
    just this lane and the call degrades to the per-lane budget.

    With pacing disabled the envelope is skipped entirely, not just softened: the whole point of the
    switch is that it restores the pre-#626 behaviour, and pre-#626 each lane spent its own cap with
    no shared pool at all.
    """
    lane_left = max(0, daily_budget(user_id, action, cap, day) - max(0, int(used_today or 0)))
    if not caps or not pacing_enabled():
        return lane_left
    envelope_left = max(0, account_envelope(user_id, caps, day) - actions_used_today(user_id, day=day))
    return min(lane_left, envelope_left)


# --- 4. browser-session budget -----------------------------------------------------------------
#
# A SESSION is one Chrome that signs in to the account. `daily_budget` bounds actions; nothing bounded
# sessions, and on 2026-12-16 one account opened 128 of them in under 18 hours, most of them two
# minutes apart. The state is a sorted set of session start times plus the earliest time the next one
# may start. Callers hold the per-account session lock (#3007), so read-then-write needs no script.

SESSION_BUDGET_MODE_ENV = "SESSION_BUDGET_MODE"
SESSION_BUDGET_OFF = "off"
SESSION_BUDGET_SHADOW = "shadow"
SESSION_BUDGET_ENFORCE = "enforce"

BUDGET_REASON_OK = "within_budget"
BUDGET_REASON_USER_STARTED = "user_started"
BUDGET_REASON_HOUR = "session_budget_hour"
BUDGET_REASON_DAY = "session_budget_day"
BUDGET_REASON_GAP = "session_budget_gap"
BUDGET_REASON_START = "session_budget_start"
BUDGET_REASON_WARMUP = "session_warmup"

# Every session today is a new Chrome profile with the stored cookies loaded into it. Reported so a
# persistent-profile session can be told apart once one exists.
BROWSER_MODE_FRESH = "fresh_profile"

_SESSIONS_KEY = "pacing:sessions:{user_id}"
_NEXT_SESSION_KEY = "pacing:session_next:{user_id}"
_COOKIE_CAPTURED_KEY = "pacing:cookie_captured:{user_id}"
_WAITING_KEY = "pacing:session_waiting:{user_id}:{digest}"
_WARMED_KEY = "pacing:session_warmed:{user_id}"
_SESSION_STATE_TTL_SECONDS = 14 * 24 * 3600
_HOUR_SECONDS = 3600
_DAY_SECONDS = 24 * 3600
# An arrival this long after the account became free did not come from a deferral we timed: it came
# straight off a beat, on the beat's minute. It is parked for a few seeded minutes first.
_START_SLACK_SECONDS = 60 * 60
_START_OFFSET_SECONDS = (2 * 60, 17 * 60)
_LANE_SPREAD_SECONDS = 6 * 60
# Day caps for the first two days after a warm-up, before the full budget applies again.
_RAMP_DAY_CAPS = (3, 6)


@dataclass(frozen=True)
class SessionLedger:
    """What is known about one account's recent sessions. Times are unix seconds, oldest first."""

    starts: tuple = ()
    next_start: Optional[float] = None
    warmed_at: Optional[float] = None
    cookie_captured_at: Optional[float] = None


@dataclass(frozen=True)
class SessionBudgetDecision:
    """Whether a session may open now; `retry_at` (unix seconds) is set only when it may not."""

    allowed: bool
    reason: str
    retry_at: Optional[float] = None


def session_budget_mode() -> str:
    """`off` (default), `shadow` (count and report) or `enforce`. Anything unrecognised is `off`."""
    raw = (os.environ.get(SESSION_BUDGET_MODE_ENV) or SESSION_BUDGET_OFF).strip().lower()
    return raw if raw in (SESSION_BUDGET_SHADOW, SESSION_BUDGET_ENFORCE) else SESSION_BUDGET_OFF


def session_warmup_enabled() -> bool:
    """Warm-up runs only under `enforce`: it ends a session early, which shadow must never do."""
    on = (os.environ.get("SESSION_WARMUP_ENABLED") or "false").strip().lower() in ("1", "true", "yes", "on")
    return on and session_budget_mode() == SESSION_BUDGET_ENFORCE


def _utc_day(now: float) -> date:
    return datetime.fromtimestamp(now, timezone.utc).date()


def session_day_cap(user_id: int, now: float, warmed_at: Optional[float] = None) -> int:
    """Sessions allowed in the trailing 24 hours: a stable daily draw, lower just after a warm-up."""
    ceiling = max(1, int(_env_float("SESSION_BUDGET_PER_DAY")))
    low = min(1.0, max(0.0, _env_float("SESSION_BUDGET_MIN_RATIO")))
    ratio = _seeded_rng("session_day", user_id, _utc_day(now).isoformat()).uniform(low, 1.0)
    cap = max(1, int(round(ceiling * ratio)))
    if warmed_at is not None and session_warmup_enabled():
        days = int(max(0.0, now - warmed_at) // _DAY_SECONDS)
        if days < len(_RAMP_DAY_CAPS):
            cap = min(cap, _RAMP_DAY_CAPS[days])
    return cap


def session_gap_seconds(user_id: int, started_at: float) -> float:
    """The wait after the session that started at `started_at`, seeded on it so a retry never re-rolls."""
    low = max(0.0, _env_float("SESSION_GAP_MIN_MINUTES")) * 60.0
    high = max(low, _env_float("SESSION_GAP_MAX_MINUTES") * 60.0)
    return _seeded_rng("session_gap", user_id, int(started_at)).uniform(low, high)


def session_action_count(user_id: int, action: str, low: int, high: int,
                         day: Optional[date] = None, sequence: int = 0) -> int:
    """How many actions one session takes, drawn from [`low`, `high`]; `sequence` separates sessions."""
    return _seeded_rng("session_actions", user_id, action, _today(day).isoformat(),
                       sequence).randint(low, max(low, high))


def in_session_gap_seconds(user_id: int, action: str, item_id: int) -> float:
    """The idle time after one action before the next in the same session, seeded on that action."""
    return _seeded_rng("in_session_gap", user_id, action, item_id).uniform(45.0, 200.0)


def _lane_spread(user_id: int, lane: str, now: float) -> float:
    """Extra wait that puts the lanes queued behind one gap in a different order each day."""
    return _seeded_rng("lane_order", user_id, lane, _utc_day(now).isoformat()).uniform(
        0.0, _LANE_SPREAD_SECONDS)


def session_budget_decision(user_id: int, lane: str, ledger: SessionLedger, now: float,
                            user_started: bool = False) -> SessionBudgetDecision:
    """Pure decision: may this account open a browser session for `lane` at `now`?

    A session the user asked for is never refused, but it is counted like any other.
    """
    if user_started:
        return SessionBudgetDecision(True, BUDGET_REASON_USER_STARTED)

    def later(reason: str, at: float) -> SessionBudgetDecision:
        return SessionBudgetDecision(False, reason, max(at, now + 60.0) + _lane_spread(user_id, lane, now))

    day = [t for t in ledger.starts if t > now - _DAY_SECONDS]
    hour = [t for t in day if t > now - _HOUR_SECONDS]
    day_cap = session_day_cap(user_id, now, ledger.warmed_at)
    if len(day) >= day_cap:
        return later(BUDGET_REASON_DAY, day[-day_cap] + _DAY_SECONDS)
    hour_cap = max(1, int(_env_float("SESSION_BUDGET_PER_HOUR")))
    if len(hour) >= hour_cap:
        return later(BUDGET_REASON_HOUR, hour[-hour_cap] + _HOUR_SECONDS)
    if ledger.next_start is not None and now < ledger.next_start:
        return later(BUDGET_REASON_GAP, ledger.next_start)
    if ledger.next_start is None or now - ledger.next_start > _START_SLACK_SECONDS:
        offset = _seeded_rng("session_start", user_id, int(now // _HOUR_SECONDS)).uniform(*_START_OFFSET_SECONDS)
        return later(BUDGET_REASON_START, now + offset)
    return SessionBudgetDecision(True, BUDGET_REASON_OK)


def _read_stamp(client: Any, key: str) -> Optional[float]:
    raw = client.get(key)
    return None if raw is None else float(raw)


def _read_ledger(client: Any, user_id: int, now: float) -> SessionLedger:
    rows = client.zrangebyscore(_SESSIONS_KEY.format(user_id=user_id), now - _SESSION_STATE_TTL_SECONDS,
                                "+inf", withscores=True)
    return SessionLedger(
        starts=tuple(float(score) for _member, score in rows),
        next_start=_read_stamp(client, _NEXT_SESSION_KEY.format(user_id=user_id)),
        warmed_at=_read_stamp(client, _WARMED_KEY.format(user_id=user_id)),
        cookie_captured_at=_read_stamp(client, _COOKIE_CAPTURED_KEY.format(user_id=user_id)))


def _session_context(lane: str, ledger: SessionLedger, now: float, decision: SessionBudgetDecision,
                     mode: str) -> dict:
    captured = ledger.cookie_captured_at
    return {
        "lane": lane, "mode": mode, "budget_reason": decision.reason, "started_at": now,
        "browser_mode": BROWSER_MODE_FRESH,
        "sessions_last_hour": sum(t > now - _HOUR_SECONDS for t in ledger.starts),
        "sessions_last_day": sum(t > now - _DAY_SECONDS for t in ledger.starts),
        "minutes_since_last_session": round((now - ledger.starts[-1]) / 60.0, 1) if ledger.starts else None,
        "sessions_since_cookie": (None if captured is None
                                  else sum(t >= captured for t in ledger.starts)),
        "minutes_since_cookie": None if captured is None else round((now - captured) / 60.0, 1),
    }


def admit_session(user_id: int, lane: str, user_started: bool = False,
                  now: Optional[float] = None) -> "tuple[SessionBudgetDecision, dict] | None":
    """Decide and, when the session goes ahead, count it. None when the budget is off or unreadable.

    Call it holding the account's session lock. `shadow` counts every session and reports what
    `enforce` would have deferred. The dict describes the session BEFORE this one was counted.
    """
    mode = session_budget_mode()
    client = shared_redis_client() if mode != SESSION_BUDGET_OFF else None
    if client is None:
        return None
    now = time.time() if now is None else now
    user_id = int(user_id)
    try:
        ledger = _read_ledger(client, user_id, now)
        decision = session_budget_decision(user_id, lane, ledger, now, user_started)
        context = _session_context(lane, ledger, now, decision, mode)
        next_key = _NEXT_SESSION_KEY.format(user_id=user_id)
        if mode == SESSION_BUDGET_ENFORCE and not decision.allowed:
            if decision.reason == BUDGET_REASON_START:
                # Park the whole account, not just this lane: the next beat tick must wait it out too.
                client.set(next_key, decision.retry_at, ex=_SESSION_STATE_TTL_SECONDS)
            return decision, context
        key = _SESSIONS_KEY.format(user_id=user_id)
        client.zadd(key, {f"{now:.3f}": now})
        client.zremrangebyscore(key, "-inf", now - _SESSION_STATE_TTL_SECONDS)
        client.expire(key, _SESSION_STATE_TTL_SECONDS)
        client.set(next_key, now + session_gap_seconds(user_id, now), ex=_SESSION_STATE_TTL_SECONDS)
        return decision, context
    except Exception as e:
        log_warning("Could not read the browser-session budget", exc=e, user_id=user_id)
        return None


def claim_deferral(user_id: int, task_name: str, args: Any, kwargs: Any, until: datetime) -> bool:
    """True when this run may wait for a session, False when an identical one already is.

    Beats keep producing the same lane while the account has no session to give it. The claim ends
    just before `until`, so the waiting run can claim again if it is deferred once more. Fails open.
    """
    client = shared_redis_client()
    if client is None:
        return True
    call = repr((args, sorted((kwargs or {}).items())))
    digest = hashlib.sha256(f"{task_name}:{call}".encode("utf-8")).hexdigest()[:24]
    wait = int((until - datetime.now(timezone.utc)).total_seconds()) - 5
    try:
        return bool(client.set(_WAITING_KEY.format(user_id=int(user_id), digest=digest), "1",
                               nx=True, ex=max(1, wait)))
    except Exception as e:
        log_warning("Could not record a deferred browser session", exc=e, user_id=user_id)
        return True


def _stamp(key: str, user_id: int, now: Optional[float]) -> None:
    client = shared_redis_client()
    if client is None:
        return
    try:
        client.set(key.format(user_id=int(user_id)), time.time() if now is None else now,
                   ex=_SESSION_STATE_TTL_SECONDS)
    except Exception as e:
        log_warning("Could not record browser-session state", exc=e, user_id=user_id)


def note_cookie_captured(user_id: int, now: Optional[float] = None) -> None:
    """Record that the user just supplied a fresh LinkedIn session cookie. No-op while the budget is off."""
    if session_budget_mode() != SESSION_BUDGET_OFF:
        _stamp(_COOKIE_CAPTURED_KEY, user_id, now)


def note_session_warmed(user_id: int, now: Optional[float] = None) -> None:
    """Record a finished warm-up, which starts the day-cap ramp."""
    _stamp(_WARMED_KEY, user_id, now)
    log_info("Browser-session warm-up finished; lanes resume on the ramped budget", user_id=user_id)


def session_warmup_due(user_id: int, now: Optional[float] = None) -> bool:
    """True when a cookie capture or a 429 is newer than the last warm-up. False when unreadable."""
    if not session_warmup_enabled():
        return False
    client = shared_redis_client()
    if client is None:
        return False
    now = time.time() if now is None else now
    try:
        captured = _read_stamp(client, _COOKIE_CAPTURED_KEY.format(user_id=int(user_id)))
        warmed = _read_stamp(client, _WARMED_KEY.format(user_id=int(user_id)))
    except Exception as e:
        log_warning("Could not read the warm-up state", exc=e, user_id=user_id)
        return False
    since_trip = seconds_since_last_rate_limit()
    events = [t for t in (captured, None if since_trip is None else now - since_trip) if t is not None]
    return bool(events) and max(events) > (warmed or 0.0)


def warmup_dwell_seconds(user_id: int, now: Optional[float] = None) -> float:
    """How long the read-only warm-up stays on the feed."""
    low = max(0.0, _env_float("SESSION_WARMUP_DWELL_MIN_SECONDS"))
    high = min(float(MAX_INLINE_SLEEP_SECONDS), max(low, _env_float("SESSION_WARMUP_DWELL_MAX_SECONDS")))
    now = time.time() if now is None else now
    return _seeded_rng("warmup", user_id, int(now // _HOUR_SECONDS)).uniform(low, max(low, high))
