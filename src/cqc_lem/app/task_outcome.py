"""The ONE outcome vocabulary a lane task ends on, so Celery's task state matches what happened (#2097).

A lane that catches its own failure and returns a string ends in Celery SUCCESS. Across 20,841 runs
in the 2026-09 audit window that meant 0 FAILURE and 0 RETRY, while the newsletter, profile-viewer
and DM lanes delivered nothing — so the `celery_task` failure tile had nothing it could ever fire on.

A lane now names its outcome through `lane_result`. `landed` and `no_op` return the result text as
before. `failed` raises `LaneTaskFailed` carrying that text, and a raised exception is the only
thing that makes Celery record FAILURE and emit the `task-failed` event Flower counts.
`update_state(FAILURE)` + `Ignore` writes the backend but emits no such event, so it stays blind.
`on_task_failure` does not file a `LaneTaskFailed` to PostHog: the lane has already logged the
failure at its own level, and that log line owns the `$exception`.

What counts as `failed`: the run was stopped by a FAULT — a session that would not open, a raise, a
crashed tab, a publish flow that did not complete, a send that did not land. A designed stop (the 429
back-off, a dedup skip, a daily cap, a walk's own time budget, a deploy ending the session) is
`no_op` or `landed`, by whether anything landed.
"""

from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Optional

from celery import Task

from cqc_lem.utilities.ai_spend_cap import DailyAICapReached
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.human_pacing import (
    BUDGET_REASON_DAY,
    BUDGET_REASON_GAP,
    BUDGET_REASON_HOUR,
    BUDGET_REASON_START,
    BUDGET_REASON_WARMUP,
    claim_deferral,
)
from cqc_lem.utilities.linkedin.rate_limit import (
    begin_egress_task_scope,
    egress_unreachable_in_task,
    end_egress_task_scope,
)
from cqc_lem.utilities.logger import log_debug, log_info, log_warning
from cqc_lem.utilities.proxy import PROXY_REQUIRED_SKIP_MESSAGE, ProxyRequired

BUSY_DEFERRAL_REASON = "account_session_busy"  # `selenium_util._take_account_session_lock`
# Neither a busy account nor a spent session budget is guaranteed to clear by its eta, so both are
# bounded. Unbounded, each beat would add one more waiting copy of a lane the budget cannot fit.
BUDGET_DEFERRAL_REASONS = frozenset({BUDGET_REASON_HOUR, BUDGET_REASON_DAY, BUDGET_REASON_GAP,
                                     BUDGET_REASON_START, BUDGET_REASON_WARMUP})
BUSY_DEFERRALS_HEADER = "lem_busy_deferrals"
MAX_BUSY_DEFERRALS = 5
# Arguments that say WHICH item a dropped run was for. Never message or comment text.
_DROPPED_ITEM_KEYS = ("signal_id", "post_link", "profile_url", "dm_id", "request_id", "touch_id",
                      "edition_id", "post_id", "group_id")
MAX_BUDGET_DEFERRALS = 24  # each wait is at most about an hour, so this is roughly one day


class TaskOutcome(str, Enum):
    """How a lane run ended. Only `FAILED` changes the Celery state."""

    LANDED = "landed"
    NO_OP = "no_op"
    FAILED = "failed"


class LaneTaskFailed(Exception):
    """Raised by `lane_result` to end a lane task in Celery FAILURE; its message is the result text."""


def landed_or_no_op(landed: int) -> TaskOutcome:
    """The outcome of a run that ended without a fault: `LANDED` when it delivered anything at all."""
    return TaskOutcome.LANDED if landed else TaskOutcome.NO_OP


def lane_result(outcome: TaskOutcome, message: str, cause: Optional[BaseException] = None) -> str:
    """Return `message` as the task result, or raise `LaneTaskFailed` when the outcome is `FAILED`.

    Args:
        outcome: How the run ended.
        message: The result text Flower shows, for every outcome.
        cause: The exception behind a failure, chained so the task traceback keeps it.

    Returns:
        `message`, for a `LANDED` or `NO_OP` outcome.

    Raises:
        LaneTaskFailed: When `outcome` is `FAILED`.
    """
    if outcome is TaskOutcome.FAILED:
        if cause is None:
            # Never `from None`: that would suppress the implicit context of a raise inside `except`.
            raise LaneTaskFailed(message)
        raise LaneTaskFailed(message) from cause
    return message


class DailyCapAwareTask(Task):
    """Every LEM task's base: the free-trial daily AI cap ends a run as `no_op`, never FAILURE (#2378).

    So does `ProxyRequired` — a browser session refused because the account has no usable proxy of
    its own (per-user proxy plan): no retry, no failure, no `$exception`.

    The cap is a designed stop, exactly the kind the outcome contract above calls `no_op`. Without
    this, a refusal raised mid-task would end the task in Celery FAILURE and count against the
    `celery_task` failure alert for working behaviour. Converted HERE, at the task boundary, because
    a task cannot know in advance which of its calls the cap will refuse.

    `app.Task` for the Celery app (`task_cls`) and mixed into `queue_once.QueueOnce`, so a
    `QueueOnce`-based task gets it too.
    """

    abstract = True

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Run the task; a cap or proxy refusal returns a `no_op` result, an egress-blocked run raises.

        Raises:
            LaneTaskFailed: The task's last login could not reach linkedin.com through the egress
                route and the lane deferred (see `egress_failed_result`).
        """
        token = begin_egress_task_scope()
        try:
            try:
                result = super().__call__(*args, **kwargs)
            except DailyAICapReached as exc:
                # DEBUG: the gate already logged the user's transition once at INFO.
                log_debug("Task stopped by the free-trial daily AI cap", user_id=exc.user_id,
                          task_name=getattr(self, "name", None))
                return lane_result(TaskOutcome.NO_OP,
                                   f"Paused by the free-trial daily AI cap until {exc.resets_at.isoformat()}")
            except SessionDeferred as exc:
                return self._requeue_deferred(exc, args, kwargs)
            except ProxyRequired as exc:
                # A designed stop, not a fault: the account has no usable proxy of its own, so no
                # browser opens until the user saves one. DEBUG — `skip_browser_lane` already
                # logged the account's first skip of the day at INFO.
                log_debug(f"Task stopped — no usable proxy for this account ({exc.state})",
                          user_id=exc.user_id, task_name=getattr(self, "name", None))
                return lane_result(TaskOutcome.NO_OP, PROXY_REQUIRED_SKIP_MESSAGE)
            if token is not None and egress_unreachable_in_task():
                return egress_failed_result(result)
            return result
        finally:
            end_egress_task_scope(token)

    def _busy_deferrals(self) -> int:
        """How many account-busy deferrals brought this run here (0 when the header is absent)."""
        request = getattr(self, "request", None)
        raw = getattr(request, BUSY_DEFERRALS_HEADER, None)
        if raw is None:
            raw = (getattr(request, "headers", None) or {}).get(BUSY_DEFERRALS_HEADER)
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _budget_eta(eta: datetime) -> datetime:
        """`eta` kept inside the broker's visibility timeout, past which an eta task runs twice (#3032)."""
        from cqc_lem.app.celeryconfig import visibility_timeout
        longest = datetime.now(timezone.utc) + timedelta(seconds=max(60, visibility_timeout - 15 * 60))
        return min(eta, longest)

    def _requeue_deferred(self, exc: SessionDeferred, args: Any, kwargs: Any) -> str:
        """Re-run this task at the next session window, so an out-of-window run is deferred, never dropped (#2628).

        If the re-queue itself fails the original error is raised: a lost deferral must not read as
        a success.
        """
        headers: dict[str, Any] = {}
        over_budget = exc.reason in BUDGET_DEFERRAL_REASONS
        eta = self._budget_eta(exc.eta) if over_budget else exc.eta
        if over_budget and not claim_deferral(exc.user_id, getattr(self, "name", ""), args, kwargs, eta):
            log_debug("Deferred task dropped: the same run is already waiting for a session",
                      user_id=exc.user_id, task_name=getattr(self, "name", None))
            return lane_result(TaskOutcome.NO_OP, "Dropped: the same run is already waiting for a session")
        if exc.reason == BUSY_DEFERRAL_REASON or over_budget:
            # A busy account is not a window: nothing guarantees it frees up, and this re-queue
            # sits outside QueueOnce, so an unbounded one looped 92 sessions into a 429 (#3031).
            count = self._busy_deferrals() + 1
            if over_budget and count > MAX_BUDGET_DEFERRALS:
                # INFO: demand above the budget is what the budget is for, not a defect.
                item = ", ".join(f"{k}={kwargs[k]}" for k in _DROPPED_ITEM_KEYS if kwargs.get(k))
                log_info(f"Task dropped: no browser session left in the account's budget ({item or 'no item'})",
                         user_id=exc.user_id, task_name=getattr(self, "name", None))
                return lane_result(TaskOutcome.NO_OP,
                                   f"Dropped: session budget spent after {MAX_BUDGET_DEFERRALS} deferrals")
            if not over_budget and count > MAX_BUSY_DEFERRALS:
                log_warning("Task dropped after repeated account-busy deferrals", user_id=exc.user_id,
                            task_name=getattr(self, "name", None), deferrals=MAX_BUSY_DEFERRALS)
                return lane_result(TaskOutcome.NO_OP,
                                   f"Dropped: account still busy after {MAX_BUSY_DEFERRALS} deferrals")
            headers[BUSY_DEFERRALS_HEADER] = count
        try:
            # Celery's own apply_async, NOT self.apply_async: a QueueOnce task still holds its dedup
            # lock while running, and a graceful rejection returns quietly, which would drop the run.
            extra = {"headers": headers} if headers else {}
            Task.apply_async(self, args=args, kwargs=kwargs, eta=eta, **extra)
        except Exception as requeue_error:
            raise exc from requeue_error
        log_debug("Task deferred to the next session window", user_id=exc.user_id,
                  task_name=getattr(self, "name", None))
        return lane_result(TaskOutcome.NO_OP, f"Deferred to the next session window: {eta.isoformat()}")


EGRESS_FAILED_PREFIX = "Egress unreachable"


def egress_failed_result(result: Any) -> str:
    """End a run whose browser never reached linkedin.com in Celery FAILURE (#2620).

    The lane already deferred the work its own way (no attempt charged, the 429 breaker untouched)
    and the login gate already counted the failure toward the once-per-streak escalation (#2346).
    This only stops the run READING as a success: before, "Skipped — rate limited" ended in
    SUCCESS, so a 10-hour outage on 2026-11-23 showed nothing but successful tasks. A route that
    does not work is a fault under the outcome contract above, not a designed stop.

    Args:
        result: What the lane returned; kept in the failure text.

    Raises:
        LaneTaskFailed: Always, carrying ``"Egress unreachable — ..."`` and the lane's own text.
    """
    return lane_result(TaskOutcome.FAILED,
                       f"{EGRESS_FAILED_PREFIX} — the browser could not reach linkedin.com through "
                       f"its egress route; the lane deferred: {result}")
