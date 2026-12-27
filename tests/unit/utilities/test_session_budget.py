"""Browser-session budget, gap, warm-up and reporting (docs/session-rotation-and-browser-plan.md)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import WebDriverException

from cqc_lem.utilities import human_pacing as hp, selenium_util as su
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.linkedin import helper
from cqc_lem.utilities.linkedin.rate_limit import (
    LinkedInChallengeUnsolved,
    LinkedInEgressUnreachable,
    LinkedInRateLimited,
    LinkedInSessionMissing,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc).timestamp()
HOUR = 3600


class FakeRedis:
    """The handful of commands the budget uses, returning bytes like the real client."""

    def __init__(self):
        self.kv, self.z = {}, {}

    def get(self, key):
        value = self.kv.get(key)
        return None if value is None else str(value).encode()

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    def zadd(self, key, mapping):
        self.z.setdefault(key, {}).update(mapping)

    def zrangebyscore(self, key, low, high, withscores=False):
        return sorted(((m.encode(), s) for m, s in self.z.get(key, {}).items() if s >= low),
                      key=lambda row: row[1])

    def zremrangebyscore(self, key, low, high):
        self.z[key] = {m: s for m, s in self.z.get(key, {}).items() if s > high}

    def expire(self, key, seconds):
        return True


class BrokenRedis:
    def __getattr__(self, name):
        def boom(*args, **kwargs):
            raise ConnectionError("redis down")
        return boom


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(hp, "shared_redis_client", lambda: fake)
    monkeypatch.setattr(hp, "seconds_since_last_rate_limit", lambda: None)
    for name in ("SESSION_BUDGET_MODE", "SESSION_WARMUP_ENABLED", "SESSION_BUDGET_PER_DAY",
                 "SESSION_BUDGET_PER_HOUR", "SESSION_GAP_MIN_MINUTES", "SESSION_GAP_MAX_MINUTES"):
        monkeypatch.delenv(name, raising=False)
    return fake


@pytest.fixture
def enforce(monkeypatch, redis):
    monkeypatch.setenv("SESSION_BUDGET_MODE", "enforce")
    return redis


def _ledger(*ages, next_start=NOW - 1, **kw):
    return hp.SessionLedger(starts=tuple(sorted(NOW - a for a in ages)), next_start=next_start, **kw)


class TestDecision:
    def test_within_budget(self, redis):
        assert hp.session_budget_decision(1, "Follow-ups", _ledger(3 * HOUR), NOW).allowed

    def test_hour_cap(self, redis):
        d = hp.session_budget_decision(1, "x", _ledger(600, 1200), NOW)
        assert not d.allowed and d.reason == hp.BUDGET_REASON_HOUR
        assert d.retry_at >= NOW - 1200 + HOUR

    def test_day_cap_holds_for_a_trailing_day(self, redis):
        d = hp.session_budget_decision(1, "x", _ledger(*[HOUR * (i + 2) for i in range(12)]), NOW)
        assert d.reason == hp.BUDGET_REASON_DAY and d.retry_at > NOW

    def test_gap(self, redis):
        d = hp.session_budget_decision(1, "x", _ledger(1800, next_start=NOW + 900), NOW)
        assert d.reason == hp.BUDGET_REASON_GAP and d.retry_at >= NOW + 900

    @pytest.mark.parametrize("next_start", [None, NOW - 2 * HOUR])
    def test_a_beat_arrival_on_an_idle_account_is_moved_off_the_beat_minute(self, redis, next_start):
        d = hp.session_budget_decision(1, "x", _ledger(next_start=next_start), NOW)
        assert d.reason == hp.BUDGET_REASON_START
        assert NOW + 120 <= d.retry_at <= NOW + 17 * 60 + 6 * 60

    def test_a_user_started_session_is_never_refused(self, redis):
        assert hp.session_budget_decision(1, "x", _ledger(60, 120, 180, next_start=NOW + 999), NOW, True).allowed


class TestSeededDraws:
    def test_a_retry_never_rerolls_and_days_differ(self, redis):
        assert hp.session_gap_seconds(1, NOW) == hp.session_gap_seconds(1, NOW)
        gaps = {hp.session_gap_seconds(1, NOW + i * 60) for i in range(20)}
        assert len(gaps) == 20 and all(35 * 60 <= g <= 110 * 60 for g in gaps)
        caps = [hp.session_day_cap(1, NOW + i * 86400) for i in range(30)]
        assert len(set(caps)) > 1 and all(7 <= c <= 12 for c in caps)

    def test_action_counts_and_in_session_gaps_stay_in_range(self, redis):
        counts = {hp.session_action_count(1, "invite", 2, 5, sequence=i) for i in range(40)}
        assert counts == {2, 3, 4, 5}
        assert 45 <= hp.in_session_gap_seconds(1, "invite", 7) <= 200
        assert hp.in_session_gap_seconds(1, "invite", 7) == hp.in_session_gap_seconds(1, "invite", 7)

    def test_lane_order_changes_between_days(self, redis):
        lanes = ["Follow-ups", "Group Commenting", "Invite batch", "Audience Stats"]
        orders = {tuple(sorted(lanes, key=lambda lane, d=d: hp._lane_spread(1, lane, NOW + d * 86400)))
                  for d in range(10)}
        assert len(orders) > 1


class TestAdmit:
    @pytest.mark.parametrize("raw", ["", "off", "nonsense"])
    def test_off_touches_nothing(self, monkeypatch, redis, raw):
        monkeypatch.setenv("SESSION_BUDGET_MODE", raw)
        assert hp.admit_session(1, "x", now=NOW) is None
        hp.note_cookie_captured(1, NOW)
        assert not redis.kv and not redis.z

    def test_shadow_counts_every_session_and_refuses_none(self, monkeypatch, redis):
        monkeypatch.setenv("SESSION_BUDGET_MODE", "shadow")
        for i in range(4):
            _decision, context = hp.admit_session(1, "x", now=NOW + i * 60)
        assert context["sessions_last_hour"] == 3 and context["minutes_since_last_session"] == 1.0
        assert len(redis.z["pacing:sessions:1"]) == 4

    def test_enforce_parks_the_account_then_admits_then_holds_the_gap(self, enforce):
        first, _ = hp.admit_session(1, "x", now=NOW)
        assert first.reason == hp.BUDGET_REASON_START and not enforce.z
        other, _ = hp.admit_session(1, "y", now=NOW + 60)
        assert other.reason == hp.BUDGET_REASON_GAP
        again, _ = hp.admit_session(1, "x", now=first.retry_at)
        assert again.allowed and len(enforce.z["pacing:sessions:1"]) == 1
        third, _ = hp.admit_session(1, "y", now=first.retry_at + 30 * 60)
        assert third.reason == hp.BUDGET_REASON_GAP

    def test_a_simulated_day_of_constant_demand_stays_inside_the_budget(self, enforce):
        now, opened = NOW, []
        while now < NOW + 86400:
            decision, _ = hp.admit_session(1, "x", now=now)
            if decision.allowed:
                opened.append(now)
            now += 120
        assert 5 <= len(opened) <= 12
        assert min(b - a for a, b in zip(opened, opened[1:])) >= 35 * 60

    def test_sessions_since_cookie(self, monkeypatch, redis):
        monkeypatch.setenv("SESSION_BUDGET_MODE", "shadow")
        hp.admit_session(1, "x", now=NOW)
        assert hp.admit_session(1, "x", now=NOW + 1)[1]["sessions_since_cookie"] is None
        hp.note_cookie_captured(1, NOW + 2)
        assert hp.admit_session(1, "x", now=NOW + 62)[1]["sessions_since_cookie"] == 0
        context = hp.admit_session(1, "x", now=NOW + 122)[1]
        assert context["sessions_since_cookie"] == 1 and context["minutes_since_cookie"] == 2.0

    def test_fails_open(self, monkeypatch, redis):
        monkeypatch.setenv("SESSION_BUDGET_MODE", "enforce")
        monkeypatch.setenv("SESSION_WARMUP_ENABLED", "true")
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        for client in (None, BrokenRedis()):
            monkeypatch.setattr(hp, "shared_redis_client", lambda client=client: client)
            assert hp.admit_session(1, "x", now=NOW) is None
            assert hp.session_warmup_due(1, NOW) is False
            assert hp.claim_deferral(1, "t", (), {}, until) is True
            hp.note_cookie_captured(1)

    def test_an_identical_waiting_run_is_claimed_once(self, redis):
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        assert hp.claim_deferral(1, "t", (), {"user_id": 1}, until)
        assert not hp.claim_deferral(1, "t", (), {"user_id": 1}, until)
        assert hp.claim_deferral(1, "t", (), {"user_id": 1, "post_id": 2}, until)


class TestWarmup:
    def test_needs_both_switches(self, monkeypatch, redis):
        monkeypatch.setenv("SESSION_WARMUP_ENABLED", "true")
        assert not hp.session_warmup_enabled()
        monkeypatch.setenv("SESSION_BUDGET_MODE", "shadow")
        assert not hp.session_warmup_enabled()

    def test_due_after_a_cookie_or_a_429_and_not_after_the_warmup(self, monkeypatch, enforce):
        monkeypatch.setenv("SESSION_WARMUP_ENABLED", "true")
        assert not hp.session_warmup_due(1, NOW)
        hp.note_cookie_captured(1, NOW)
        assert hp.session_warmup_due(1, NOW + 60)
        hp.note_session_warmed(1, NOW + 120)
        assert not hp.session_warmup_due(1, NOW + 180)
        monkeypatch.setattr(hp, "seconds_since_last_rate_limit", lambda: 10)
        assert hp.session_warmup_due(1, NOW + 300)

    def test_ramp(self, monkeypatch, enforce):
        monkeypatch.setenv("SESSION_WARMUP_ENABLED", "true")
        assert hp.session_day_cap(1, NOW + HOUR, warmed_at=NOW) == 3
        assert hp.session_day_cap(1, NOW + 25 * HOUR, warmed_at=NOW) == 6
        assert hp.session_day_cap(1, NOW + 49 * HOUR, warmed_at=NOW) >= 7

    def test_dwell_is_inline_safe(self, monkeypatch, redis):
        monkeypatch.setenv("SESSION_WARMUP_DWELL_MAX_SECONDS", "9999")
        assert 40 <= hp.warmup_dwell_seconds(1, NOW) <= hp.MAX_INLINE_SLEEP_SECONDS


class TestSeam:
    def _admitted(self, allowed, mode, reason="session_budget_gap"):
        decision = hp.SessionBudgetDecision(allowed, reason, None if allowed else NOW + 600)
        return patch.object(hp, "admit_session", return_value=(decision, {"mode": mode}))

    def test_no_user_or_off(self):
        assert su._admit_to_session_budget(None, "x") is None
        with patch.object(hp, "admit_session", return_value=None):
            assert su._admit_to_session_budget(1, "x") is None

    def test_enforce_defers_and_reports(self):
        with self._admitted(False, "enforce"), \
                patch("cqc_lem.utilities.observability.track_browser_session") as track:
            with pytest.raises(SessionDeferred) as raised:
                su._admit_to_session_budget(1, "x")
        assert raised.value.eta.timestamp() == NOW + 600
        assert track.call_args[0][1] == "deferred"

    def test_shadow_and_allowed_return_the_context(self):
        with self._admitted(False, "shadow"):
            assert su._admit_to_session_budget(1, "x")["user_id"] == 1
        with self._admitted(True, "enforce") as admit:
            assert su._admit_to_session_budget(1, "x", exempt=True)["exempt"] is True
        assert admit.call_args.kwargs["user_started"] is True

    def test_a_deferral_opens_no_browser_and_frees_the_account_lock(self):
        lock = ("account-session:1", "tok")
        with patch.object(su, "_refuse_while_backed_off"), \
                patch.object(su, "_take_account_session_lock", return_value=lock), \
                patch.object(su, "_release_account_session_lock") as release, \
                patch.object(su, "get_docker_driver") as chrome, \
                patch("cqc_lem.utilities.observability.track_browser_session"), \
                self._admitted(False, "enforce"):
            with pytest.raises(SessionDeferred):
                su.get_driver_wait_pair(session_name="x", user_id=1)
        chrome.assert_not_called()
        release.assert_called_once_with(lock)

    def test_the_context_rides_on_the_driver(self):
        driver = MagicMock(window_handles=["w"])
        with patch.object(su, "_refuse_while_backed_off"), \
                patch.object(su, "_take_account_session_lock", return_value=None), \
                patch.object(su, "get_docker_driver", return_value=driver), \
                self._admitted(True, "shadow"):
            got, _wait = su.get_driver_wait_pair(session_name="x", user_id=1)
        assert got.lem_session_context["mode"] == "shadow"


def _context(**kw):
    return {"user_id": 1, "lane": "Follow-ups", "mode": "enforce", "budget_reason": "within_budget",
            "browser_mode": "fresh_profile", "started_at": NOW, "exempt": False, "sessions_last_hour": 1,
            "sessions_last_day": 4, "minutes_since_last_session": 60.0, "sessions_since_cookie": 1,
            "minutes_since_cookie": 62.0, **kw}


class TestLoginReporting:
    @pytest.fixture
    def track(self):
        with patch("cqc_lem.utilities.observability.track_browser_session") as track, \
                patch.object(helper, "_user_id_for_email", return_value=1), \
                patch.object(helper, "record_failed_session"):
            yield track

    def _login(self, driver, **login):
        with patch.object(helper, "_login_to_linkedin", **login):
            return helper.login_to_linkedin(driver, MagicMock(), "u@example.com", "pw")

    def test_silent_without_a_context(self, track):
        assert self._login(MagicMock(), return_value=True) is True
        track.assert_not_called()

    def test_reports_once_per_session(self, track):
        driver = MagicMock(lem_session_context=_context())
        with patch.object(helper, "rate_limit_cooldown_remaining", return_value=0), \
                patch.object(helper, "session_warmup_due", return_value=False):
            self._login(driver, return_value=True)
            self._login(driver, return_value=True)
        track.assert_called_once()
        assert track.call_args[0][1] == "signed_in"

    @pytest.mark.parametrize("exc,cooldowns,outcome", [
        (LinkedInRateLimited("429"), [0, 1800], "rate_limited"),
        (LinkedInRateLimited("open"), [900], "backed_off"),
        (LinkedInRateLimited("paused"), [0, 0], "backed_off"),
        (LinkedInSessionMissing("no li_at"), [0], "cookie_rejected"),
        (LinkedInChallengeUnsolved("wall"), [0], "challenge"),
        (LinkedInEgressUnreachable("route"), [0], "egress_unreachable"),
        (WebDriverException("ERR_TUNNEL_CONNECTION_FAILED"), [0], "egress_unreachable"),
        (ValueError("x"), [0], "error"),
    ])
    def test_failure_outcomes(self, track, exc, cooldowns, outcome):
        driver = MagicMock(lem_session_context=_context())
        with patch.object(helper, "rate_limit_cooldown_remaining", side_effect=cooldowns):
            with pytest.raises(type(exc)):
                self._login(driver, side_effect=exc)
        assert track.call_args[0][1] == outcome

    @pytest.mark.parametrize("scroll_error,warmed", [(None, 1), (WebDriverException("gone"), 0)])
    def test_a_due_warmup_reads_the_feed_quits_and_defers_the_lane(self, track, scroll_error, warmed):
        driver = MagicMock(lem_session_context=_context())
        driver.execute_script.side_effect = scroll_error
        with patch.object(helper, "rate_limit_cooldown_remaining", return_value=0), \
                patch.object(helper, "session_warmup_due", return_value=True), \
                patch.object(helper, "note_session_warmed") as note, \
                patch.object(helper.time, "sleep"):
            with pytest.raises(SessionDeferred) as raised:
                self._login(driver, return_value=True)
        assert raised.value.reason == hp.BUDGET_REASON_WARMUP
        assert raised.value.eta.timestamp() > NOW + 35 * 60
        assert note.call_count == warmed
        driver.quit.assert_called_once()
        driver.get.assert_not_called()

    def test_an_exempt_session_is_never_turned_into_a_warmup(self, track):
        driver = MagicMock(lem_session_context=_context(exempt=True))
        with patch.object(helper, "rate_limit_cooldown_remaining", return_value=0), \
                patch.object(helper, "session_warmup_due", return_value=True):
            assert self._login(driver, return_value=True) is True

    def test_event_shape(self):
        from cqc_lem.utilities import observability as obs
        with patch.object(obs, "_emit") as emit:
            obs.track_browser_session(1, "rate_limited", _context(sessions_since_cookie=None))
        spec, source, _extra = emit.call_args[0]
        assert spec.event == "browser_session" and source["outcome"] == "rate_limited"


class TestRequeue:
    def _task(self, deferrals=None, kwargs=None):
        from cqc_lem.app.task_outcome import BUSY_DEFERRALS_HEADER, DailyCapAwareTask
        task = DailyCapAwareTask()
        task.name = "t"
        task.request_stack = MagicMock(top=MagicMock(headers={BUSY_DEFERRALS_HEADER: deferrals}))
        with patch.object(DailyCapAwareTask, "_busy_deferrals", return_value=deferrals or 0), \
                patch("cqc_lem.app.task_outcome.Task.apply_async") as apply_async, \
                patch("cqc_lem.app.task_outcome.claim_deferral", return_value=self.claimed):
            eta = datetime.now(timezone.utc) + timedelta(hours=20)
            result = task._requeue_deferred(SessionDeferred(1, "x", hp.BUDGET_REASON_DAY, eta), (), kwargs or {})
        return result, apply_async

    claimed = True

    def test_a_long_wait_is_cut_to_the_broker_limit(self):
        from cqc_lem.app.celeryconfig import visibility_timeout
        _result, apply_async = self._task()
        wait = apply_async.call_args.kwargs["eta"] - datetime.now(timezone.utc)
        assert wait.total_seconds() < visibility_timeout

    def test_dropped_after_the_limit(self):
        result, apply_async = self._task(deferrals=24)
        assert result.startswith("Dropped: session budget") and not apply_async.called

    @pytest.mark.parametrize("kwargs,named", [
        ({"signal_id": 7}, "signal_id=7"),
        ({"user_id": 1, "profile_url": "https://x/in/sam", "message": "private text"}, "profile_url=https://x/in/sam"),
        ({"user_id": 1, "post_link": "https://x/p/1", "comment_text": "private text"}, "post_link=https://x/p/1"),
    ])
    def test_the_drop_line_names_the_item_but_never_its_text(self, kwargs, named):
        with patch("cqc_lem.app.task_outcome.log_info") as log:
            self._task(deferrals=24, kwargs=kwargs)
        line = log.call_args.args[0]
        assert named in line and "private text" not in str(log.call_args)

    def test_a_duplicate_waiting_run_is_dropped(self):
        self.claimed = False
        result, apply_async = self._task()
        assert "already waiting" in result and not apply_async.called
