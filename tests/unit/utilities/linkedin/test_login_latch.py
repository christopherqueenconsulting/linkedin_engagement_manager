"""Unit tests for the per-account login latch (issue #3008)."""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import WebDriverException

pytestmark = pytest.mark.unit

_MOD = "cqc_lem.utilities.linkedin.login_latch"
_HELPER = "cqc_lem.utilities.linkedin.helper"


class FakeRedis:
    """In-memory stand-in for the handful of commands the latch uses."""

    def __init__(self):
        self.store: dict = {}
        self.ttls: dict = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttls[key] = ex
        return True

    def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]

    def expire(self, key, seconds):
        self.ttls[key] = seconds

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.fixture
def redis():
    client = FakeRedis()
    with patch(f"{_MOD}.shared_redis_client", return_value=client):
        yield client


@pytest.fixture
def effects():
    """The three side effects of a trip: the status write, the proxy check write and the notice."""
    with patch("cqc_lem.utilities.linkedin.login_status.mark_not_signed_in") as status, \
            patch("cqc_lem.utilities.db.record_proxy_check") as check, \
            patch("cqc_lem.utilities.notifications.notify_login_latched") as notice:
        yield MagicMock(status=status, check=check, notice=notice)


class TestProxyAuth:
    def test_one_proxy_auth_failure_latches_and_tells_the_truth(self, redis, effects):
        from cqc_lem.utilities.linkedin.login_latch import (
            CAUSE_PROXY_AUTH,
            is_login_latched,
            latch_cause,
            record_proxy_auth_failure,
        )
        assert record_proxy_auth_failure(1) is True
        assert is_login_latched(1) and latch_cause(1) == CAUSE_PROXY_AUTH
        effects.status.assert_called_once_with(1, CAUSE_PROXY_AUTH)
        effects.check.assert_called_once_with(1, "auth_failed", verified=False)
        effects.notice.assert_called_once_with(1, CAUSE_PROXY_AUTH)

    def test_the_owner_hears_once_per_episode(self, redis, effects):
        from cqc_lem.utilities.linkedin.login_latch import record_proxy_auth_failure
        assert record_proxy_auth_failure(1) is True
        assert record_proxy_auth_failure(1) is False
        assert effects.notice.call_count == 1

    def test_no_user_is_a_no_op(self, redis, effects):
        from cqc_lem.utilities.linkedin.login_latch import record_proxy_auth_failure
        assert record_proxy_auth_failure(None) is False
        effects.notice.assert_not_called()


class TestFailedSessions:
    def test_latches_at_the_limit_not_before(self, redis, effects, monkeypatch):
        monkeypatch.delenv("LOGIN_LATCH_FAILURE_LIMIT", raising=False)
        from cqc_lem.utilities.linkedin.login_latch import (
            CAUSE_NOT_SIGNED_IN,
            is_login_latched,
            latch_cause,
            record_failed_session,
        )
        assert record_failed_session(2) == 1
        assert record_failed_session(2) == 2
        assert not is_login_latched(2)
        assert record_failed_session(2) == 3
        assert latch_cause(2) == CAUSE_NOT_SIGNED_IN
        effects.notice.assert_called_once_with(2, CAUSE_NOT_SIGNED_IN)
        effects.check.assert_not_called()  # the proxy was not the fault

    def test_limit_is_configurable_and_a_bad_value_falls_back(self, redis, effects, monkeypatch):
        from cqc_lem.utilities.linkedin.login_latch import is_login_latched, record_failed_session
        monkeypatch.setenv("LOGIN_LATCH_FAILURE_LIMIT", "1")
        record_failed_session(3)
        assert is_login_latched(3)
        monkeypatch.setenv("LOGIN_LATCH_FAILURE_LIMIT", "nope")
        record_failed_session(4)
        assert not is_login_latched(4)

    def test_the_latch_ttl_falls_back_on_a_bad_value(self, monkeypatch):
        from cqc_lem.utilities.linkedin.login_latch import _latch_ttl_seconds
        monkeypatch.setenv("LOGIN_LATCH_TTL_SECONDS", "x")
        assert _latch_ttl_seconds() == 7 * 24 * 3600


class TestClear:
    def test_clear_lifts_the_latch_and_forgets_the_streak(self, redis, effects):
        from cqc_lem.utilities.linkedin.login_latch import (
            clear_login_latch,
            is_login_latched,
            record_failed_session,
            record_proxy_auth_failure,
        )
        record_failed_session(1)
        record_proxy_auth_failure(1)
        assert clear_login_latch(1, "proxy_test") is True
        assert not is_login_latched(1)
        assert not redis.store
        assert clear_login_latch(1, "proxy_test") is False

    def test_a_cleared_account_can_be_told_again_next_episode(self, redis, effects):
        from cqc_lem.utilities.linkedin.login_latch import clear_login_latch, record_proxy_auth_failure
        record_proxy_auth_failure(1)
        clear_login_latch(1, "signed_in")
        record_proxy_auth_failure(1)
        assert effects.notice.call_count == 2


class TestFailsOpen:
    def test_without_redis_nothing_latches(self, effects):
        with patch(f"{_MOD}.shared_redis_client", return_value=None):
            from cqc_lem.utilities.linkedin.login_latch import (
                clear_login_latch,
                is_login_latched,
                record_failed_session,
                record_proxy_auth_failure,
            )
            assert record_proxy_auth_failure(1) is False
            assert record_failed_session(1) == 0
            assert not is_login_latched(1)
            assert clear_login_latch(1, "x") is False
        effects.notice.assert_not_called()

    def test_a_redis_error_is_a_no_op(self, effects):
        broken = MagicMock()
        for name in ("get", "set", "incr", "expire", "delete"):
            getattr(broken, name).side_effect = RuntimeError("down")
        with patch(f"{_MOD}.shared_redis_client", return_value=broken):
            from cqc_lem.utilities.linkedin.login_latch import (
                clear_login_latch,
                is_login_latched,
                record_failed_session,
                record_proxy_auth_failure,
            )
            assert not is_login_latched(1)
            assert record_proxy_auth_failure(1) is False
            assert record_failed_session(1) == 0
            assert clear_login_latch(1, "x") is False

    def test_a_failing_side_effect_never_raises_into_the_login(self, redis):
        from cqc_lem.utilities.linkedin.login_latch import record_proxy_auth_failure
        with patch("cqc_lem.utilities.linkedin.login_status.mark_not_signed_in",
                   side_effect=RuntimeError), \
                patch("cqc_lem.utilities.db.record_proxy_check", side_effect=RuntimeError), \
                patch("cqc_lem.utilities.notifications.notify_login_latched",
                      side_effect=RuntimeError):
            assert record_proxy_auth_failure(1) is True

    def test_bytes_from_redis_are_decoded(self):
        client = MagicMock()
        client.get.return_value = b"proxy_auth"
        with patch(f"{_MOD}.shared_redis_client", return_value=client):
            from cqc_lem.utilities.linkedin.login_latch import latch_cause
            assert latch_cause(1) == "proxy_auth"


class TestGates:
    def test_skip_browser_lane_stops_a_latched_account(self, redis, effects):
        from cqc_lem.utilities.engagement_mode import skip_browser_lane
        from cqc_lem.utilities.linkedin.login_latch import LOGIN_LATCHED_SKIP_MESSAGE, record_proxy_auth_failure
        record_proxy_auth_failure(1)
        with patch("cqc_lem.utilities.engagement_mode.browser_automation_allowed", return_value=True), \
                patch("cqc_lem.utilities.engagement_mode.proxy_readiness", return_value="ready"):
            assert skip_browser_lane(1, "lane") == LOGIN_LATCHED_SKIP_MESSAGE

    def test_skip_browser_lane_lets_an_unlatched_account_through(self, redis):
        from cqc_lem.utilities.engagement_mode import skip_browser_lane
        with patch("cqc_lem.utilities.engagement_mode.browser_automation_allowed", return_value=True), \
                patch("cqc_lem.utilities.engagement_mode.proxy_readiness", return_value="ready"):
            assert skip_browser_lane(1, "lane") is None

    def test_the_driver_backstop_raises_login_latched(self, redis, effects):
        from cqc_lem.utilities.linkedin.login_latch import record_proxy_auth_failure
        from cqc_lem.utilities.proxy import LoginLatched, ProxyRequired, require_user_proxy
        record_proxy_auth_failure(1)
        read = MagicMock(state="set", url="http://u:p@proxy.example:8080", geo_state=None)
        with patch("cqc_lem.utilities.proxy._read", return_value=read), \
                patch("cqc_lem.utilities.proxy._state_of", return_value="ready"):
            with pytest.raises(LoginLatched) as raised:
                require_user_proxy(1, "feed")
        assert isinstance(raised.value, ProxyRequired)
        assert raised.value.cause == "proxy_auth"
        assert "feed" in str(raised.value) and "latched" in str(raised.value)

    def test_the_backstop_returns_the_url_when_unlatched(self, redis):
        from cqc_lem.utilities.proxy import require_user_proxy
        read = MagicMock(url="http://proxy.example:8080")
        with patch("cqc_lem.utilities.proxy._read", return_value=read), \
                patch("cqc_lem.utilities.proxy._state_of", return_value="ready"):
            assert require_user_proxy(1) == "http://proxy.example:8080"


class TestLoginWrapper:
    def _call(self, inner_result=None, inner_error=None, uid=7):
        from cqc_lem.utilities.linkedin import helper
        inner = MagicMock(return_value=inner_result, side_effect=inner_error)
        with patch(f"{_HELPER}._login_to_linkedin", inner), \
                patch(f"{_HELPER}._user_id_for_email", return_value=uid), \
                patch(f"{_HELPER}.record_proxy_auth_failure") as auth, \
                patch(f"{_HELPER}.record_failed_session") as failed:
            try:
                result = helper.login_to_linkedin(MagicMock(), MagicMock(), "a@b.c", "pw")
            except WebDriverException as e:
                return e, auth, failed
        return result, auth, failed

    def test_a_proxy_407_latches_and_reraises(self):
        error, auth, failed = self._call(
            inner_error=WebDriverException("Message: unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"))
        assert isinstance(error, WebDriverException)
        auth.assert_called_once_with(7)
        failed.assert_not_called()

    def test_another_webdriver_error_does_not_latch(self):
        _, auth, failed = self._call(inner_error=WebDriverException("net::ERR_NAME_NOT_RESOLVED"))
        auth.assert_not_called()
        failed.assert_not_called()

    def test_a_session_that_ends_not_signed_in_is_counted(self):
        result, auth, failed = self._call(inner_result=False)
        assert result is False
        failed.assert_called_once_with(7)
        auth.assert_not_called()

    def test_a_signed_in_session_counts_nothing(self):
        result, auth, failed = self._call(inner_result=True)
        assert result is True
        failed.assert_not_called()

    def test_is_proxy_auth_failure_is_narrow(self):
        from cqc_lem.utilities.linkedin.helper import is_proxy_auth_failure
        assert is_proxy_auth_failure(WebDriverException("net::ERR_PROXY_AUTH_UNSUPPORTED"))
        assert not is_proxy_auth_failure(WebDriverException("net::ERR_TUNNEL_CONNECTION_FAILED"))
        assert not is_proxy_auth_failure(ValueError("ERR_PROXY_AUTH_UNSUPPORTED"))

    def test_persisting_a_sign_in_clears_the_latch(self):
        from cqc_lem.utilities.linkedin import helper
        driver = MagicMock()
        driver.get_cookies.return_value = []
        with patch(f"{_HELPER}._user_id_for_email", return_value=7), \
                patch(f"{_HELPER}.mark_signed_in"), \
                patch(f"{_HELPER}.clear_login_latch") as clear, \
                patch(f"{_HELPER}.store_cookies", return_value=True):
            assert helper._persist_session_cookies(driver, "a@b.c") is True
        clear.assert_called_once_with(7, "signed_in")


class TestStatusAndNotice:
    def test_mark_not_signed_in_replaces_a_stale_signed_in(self):
        from cqc_lem.utilities.linkedin import login_status
        written = {}
        with patch.object(login_status, "_read", return_value={"signed_in_at": "t0"}), \
                patch.object(login_status, "_write",
                             side_effect=lambda uid, status, ttl: written.update(status)):
            login_status.mark_not_signed_in(1, "proxy_auth")
        assert written == {"state": "not_signed_in", "cause": "proxy_auth", "signed_in_at": "t0"}

    def test_session_health_reads_not_signed_in_as_needs_owner(self):
        from cqc_lem.utilities.linkedin.session_health import SESSION_NEEDS_OWNER, classify_user
        assert classify_user({"state": "not_signed_in"}, 0, False) == SESSION_NEEDS_OWNER

    @pytest.mark.parametrize("cause,needle", [("proxy_auth", "proxy refused"),
                                              ("not_signed_in", "not signed in")])
    def test_the_email_names_the_cause(self, cause, needle):
        from cqc_lem.utilities import email
        with patch.object(email, "_dispatch_email", return_value=True) as dispatch:
            assert email.send_login_latched_email("a@b.c", cause) is True
        assert needle in dispatch.call_args.args[1]

    def test_notify_sends_to_the_owner(self):
        from cqc_lem.utilities import notifications
        with patch.object(notifications, "credential_collection_allowed", return_value=True), \
                patch.object(notifications, "get_user_email", return_value="a@b.c"), \
                patch("cqc_lem.utilities.email.send_login_latched_email", return_value=True) as send:
            assert notifications.notify_login_latched(1, "proxy_auth") is True
        send.assert_called_once_with("a@b.c", "proxy_auth")

    def test_notify_skips_suggest_only_and_addressless(self):
        from cqc_lem.utilities import notifications
        with patch.object(notifications, "credential_collection_allowed", return_value=False):
            assert notifications.notify_login_latched(1, "proxy_auth") is False
        with patch.object(notifications, "credential_collection_allowed", return_value=True), \
                patch.object(notifications, "get_user_email", return_value=None):
            assert notifications.notify_login_latched(1, "proxy_auth") is False


class TestWatchdog:
    def test_lifts_a_proxy_auth_latch_when_the_probe_passes(self, redis, effects):
        from cqc_lem.app.run_scheduler import _lift_proxy_auth_latch_if_fixed
        from cqc_lem.utilities.linkedin.login_latch import is_login_latched, record_proxy_auth_failure
        record_proxy_auth_failure(1)
        with patch("cqc_lem.utilities.egress_probe.probe_proxy", return_value="auth_failed"):
            _lift_proxy_auth_latch_if_fixed(1, "http://p")
        assert is_login_latched(1)
        with patch("cqc_lem.utilities.egress_probe.probe_proxy", return_value="ok"):
            _lift_proxy_auth_latch_if_fixed(1, "http://p")
        assert not is_login_latched(1)

    def test_leaves_a_not_signed_in_latch_alone(self, redis, effects):
        from cqc_lem.app.run_scheduler import _lift_proxy_auth_latch_if_fixed
        from cqc_lem.utilities.linkedin.login_latch import is_login_latched, record_failed_session
        for _ in range(3):
            record_failed_session(1)
        with patch("cqc_lem.utilities.egress_probe.probe_proxy", return_value="ok") as probe:
            _lift_proxy_auth_latch_if_fixed(1, "http://p")
        probe.assert_not_called()
        assert is_login_latched(1)
