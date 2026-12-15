"""The proxy location watchdog: a proxy whose exit leaves the user's home area pauses browser lanes.

A provider can re-home a "static" IP to another state without notice (an Orlando IP became a
Boston one). `record_proxy_location` stores where each check located the exit; a `far` exit makes
`proxy_readiness` answer `away`, which blocks like `missing`. The daily task runs the same test as
"Test connection", confirms a new `far` before pausing, and emails once per pause.
"""

from unittest.mock import call, patch

import pytest

from cqc_lem.utilities import proxy
from cqc_lem.utilities.db import PROXY_GEO_FAR, PROXY_GEO_NEAR, PROXY_STATE_SET, ProxyRead

pytestmark = pytest.mark.unit

_URL = "http://u:p@home.proxy.example:3128"
_HOME = {"latitude": 28.54, "longitude": -81.38}
_NEAR = {"state": "ok", "exit_city": "Orlando", "exit_country": "US", "distance_km": 8.4,
         "near_home": True}
_FAR = {"state": "ok", "exit_city": "Boston", "exit_country": "US", "distance_km": 1782.6,
        "near_home": False}
_UNKNOWN = {"state": "ok", "exit_city": None, "exit_country": None, "distance_km": None,
            "near_home": None}
_SEALED = "lemv1:sealed-proxy"


class TestReadinessAway:
    def test_a_proxy_last_located_far_from_home_is_away_and_blocks(self):
        far = ProxyRead(state=PROXY_STATE_SET, url=_URL, geo_state=PROXY_GEO_FAR)
        with patch("cqc_lem.utilities.proxy.read_user_proxy", return_value=far):
            assert proxy.proxy_readiness(7) == proxy.PROXY_AWAY
            with pytest.raises(proxy.ProxyRequired) as refused:
                proxy.require_user_proxy(7, "feed")
        assert refused.value.state == proxy.PROXY_AWAY

    @pytest.mark.parametrize("geo_state", [PROXY_GEO_NEAR, None])
    def test_near_or_never_located_stays_ready(self, geo_state):
        read = ProxyRead(state=PROXY_STATE_SET, url=_URL, geo_state=geo_state)
        with patch("cqc_lem.utilities.proxy.read_user_proxy", return_value=read):
            assert proxy.proxy_readiness(7) == proxy.PROXY_READY


class TestRecordProxyLocation:
    def _record(self, result, previous, written=True):
        tested = ProxyRead(state=PROXY_STATE_SET, url=_URL, geo_state=previous, stored=_SEALED)
        with patch("cqc_lem.utilities.proxy.record_proxy_geo", return_value=written) as write:
            change = proxy.record_proxy_location(7, result, tested)
        return change, write

    def test_a_far_exit_pauses_and_stores_city_and_whole_km_for_the_tested_proxy(self):
        change, write = self._record(_FAR, PROXY_GEO_NEAR)
        assert change == PROXY_GEO_FAR
        write.assert_called_once_with(7, PROXY_GEO_FAR, "Boston", 1783, _SEALED)

    def test_a_near_exit_resumes_a_paused_account(self):
        change, write = self._record(_NEAR, PROXY_GEO_FAR)
        assert change == PROXY_GEO_NEAR
        write.assert_called_once_with(7, PROXY_GEO_NEAR, "Orlando", 8, _SEALED)

    @pytest.mark.parametrize("result, previous", [(_FAR, PROXY_GEO_FAR), (_NEAR, PROXY_GEO_NEAR),
                                                  (_NEAR, None)])
    def test_no_change_is_reported_as_none_but_still_refreshes_the_row(self, result, previous):
        change, write = self._record(result, previous)
        assert change is None
        write.assert_called_once()

    def test_an_exit_it_could_not_judge_writes_nothing(self):
        change, write = self._record(_UNKNOWN, PROXY_GEO_FAR)
        assert change is None
        write.assert_not_called()

    def test_a_failed_or_refused_write_pauses_no_one(self):
        # record_proxy_geo refuses when the proxy was replaced during the test.
        change, _ = self._record(_FAR, None, written=False)
        assert change is None

    def test_exit_km_of_rounds_and_reads_unknown_as_none(self):
        assert proxy.exit_km_of(_FAR) == 1783
        assert proxy.exit_km_of(_UNKNOWN) is None


def _set(geo_state=None):
    return ProxyRead(state=PROXY_STATE_SET, url=_URL, geo_state=geo_state, stored=_SEALED)


class TestDailyWatchdog:
    @pytest.fixture
    def env(self):
        with patch("cqc_lem.app.run_scheduler.get_active_user_ids", return_value=[7]), \
             patch("cqc_lem.utilities.db.get_user_geo", return_value=_HOME), \
             patch("cqc_lem.utilities.notifications.notify_proxy_away", return_value=True) as email, \
             patch("cqc_lem.utilities.db.record_proxy_probe", return_value=True) as probe, \
             patch("cqc_lem.utilities.proxy.record_proxy_geo", return_value=True) as write:
            yield {"email": email, "write": write, "probe": probe}

    def _run(self, reads, results):
        from cqc_lem.app import run_scheduler
        with patch("cqc_lem.utilities.db.read_user_proxy", side_effect=reads), \
             patch("cqc_lem.utilities.proxy_settings.run_proxy_test", side_effect=results) as test:
            summary = run_scheduler.auto_check_proxy_location()
        return summary, test

    def test_a_moved_proxy_is_confirmed_then_paused_and_emailed_once(self, env):
        first = {**_FAR, "provider": "ipinfo.io"}
        summary, test = self._run([_set(PROXY_GEO_NEAR)], [first, {**_FAR, "provider": "ip-api.com"}])
        assert test.call_args_list == [call(_URL, (28.54, -81.38)),
                                       call(_URL, (28.54, -81.38), avoid_provider="ipinfo.io")]
        env["write"].assert_called_once_with(7, PROXY_GEO_FAR, "Boston", 1783, _SEALED)
        # The distance comes from the test itself, never a re-read of the row.
        env["email"].assert_called_once_with(7, "Boston", 1783)
        assert "1 paused" in summary

    def test_one_far_reading_the_confirmation_contradicts_pauses_no_one(self, env):
        summary, _ = self._run([_set(PROXY_GEO_NEAR)], [_FAR, _NEAR])
        env["write"].assert_called_once_with(7, PROXY_GEO_NEAR, "Orlando", 8, _SEALED)
        env["email"].assert_not_called()
        assert "0 paused" in summary

    def test_an_already_paused_account_only_retries_a_failed_email(self, env):
        _, test = self._run([_set(PROXY_GEO_FAR)], [_FAR])
        assert test.call_count == 1  # no confirmation needed: nothing changes
        env["email"].assert_called_once_with(7, "Boston", 1783, retry=True)

    def test_a_paused_account_back_near_home_resumes_without_an_email(self, env):
        summary, _ = self._run([_set(PROXY_GEO_FAR)], [_NEAR])
        env["email"].assert_not_called()
        assert "1 resumed" in summary

    def test_an_unlocatable_exit_leaves_the_account_as_it_was(self, env):
        self._run([_set(PROXY_GEO_FAR)], [_UNKNOWN])
        env["write"].assert_not_called()

    @pytest.mark.parametrize("state", ["missing", "unreadable"])
    def test_no_usable_proxy_is_left_to_the_nudge(self, env, state):
        _, test = self._run([ProxyRead(state=state)], [])
        test.assert_not_called()

    def test_without_a_login_location_nothing_is_judged(self, env):
        with patch("cqc_lem.utilities.db.get_user_geo", return_value={"latitude": None}):
            _, test = self._run([_set()], [])
        test.assert_not_called()

    def test_one_failing_account_does_not_stop_the_rest(self, env):
        from cqc_lem.app import run_scheduler
        with patch("cqc_lem.app.run_scheduler.get_active_user_ids", return_value=[7, 8]), \
             patch("cqc_lem.utilities.db.read_user_proxy", side_effect=[RuntimeError("db"), _set()]), \
             patch("cqc_lem.utilities.proxy_settings.run_proxy_test", return_value=_NEAR), \
             patch("cqc_lem.app.run_scheduler.log_warning") as warned:
            summary = run_scheduler.auto_check_proxy_location()
        assert warned.call_count == 1
        assert "1 located" in summary

    def test_an_unreadable_check_is_counted_stored_and_never_changes_geo_state(self, env):
        summary, _ = self._run([_set(PROXY_GEO_FAR)], [{**_UNKNOWN, "state": "auth_failed"}])
        env["probe"].assert_called_once_with(7, "auth_failed", _SEALED)
        env["write"].assert_not_called()
        assert "0 located, 1 unreadable (auth_failed=1)" in summary

    def test_an_ok_probe_with_no_location_reads_as_exit_not_located(self, env):
        summary, _ = self._run([_set()], [_UNKNOWN])
        env["probe"].assert_called_once_with(7, "ok", _SEALED)
        assert "1 unreadable (exit_not_located=1)" in summary

    def test_a_confirmation_that_cannot_locate_the_exit_pauses_no_one(self, env):
        summary, _ = self._run([_set(PROXY_GEO_NEAR)], [_FAR, _UNKNOWN])
        env["write"].assert_not_called()
        env["email"].assert_not_called()
        assert "0 paused" in summary

    def test_a_located_check_also_stores_its_probe(self, env):
        self._run([_set(PROXY_GEO_NEAR)], [_NEAR])
        env["probe"].assert_called_once_with(7, "ok", _SEALED)

    def test_a_host_that_is_not_public_is_skipped_quietly(self, env):
        from cqc_lem.utilities.proxy_settings import ProxyInputError
        with patch("cqc_lem.app.run_scheduler.log_warning") as warned:
            self._run([_set()], ProxyInputError("private"))
        warned.assert_not_called()
        env["write"].assert_not_called()

    def test_it_is_on_the_daily_beat(self):
        from cqc_lem.app.my_celery import app
        entry = app.conf.beat_schedule["check-proxy-location"]
        assert entry["task"] == "cqc_lem.app.run_scheduler.auto_check_proxy_location"


class TestTheNudgeLeavesAwayAccountsAlone:
    def test_an_away_account_gets_no_add_a_proxy_email(self):
        from cqc_lem.app import run_scheduler
        with patch("cqc_lem.app.run_scheduler.get_active_user_ids", return_value=[7]), \
             patch("cqc_lem.app.run_scheduler.proxy_readiness", return_value=proxy.PROXY_AWAY), \
             patch("cqc_lem.utilities.notifications.notify_proxy_required") as nudge, \
             patch("cqc_lem.utilities.notifications.clear_proxy_unreadable_marker"):
            run_scheduler.auto_notify_missing_proxy()
        nudge.assert_not_called()


class TestProxyAwayEmail:
    def test_names_the_exit_and_distance_and_links_settings(self):
        from cqc_lem.utilities import email
        with patch.object(email, "_dispatch_email", return_value=True) as send:
            assert email.send_proxy_away_email("a@example.com", "Boston", 1783,
                                               settings_url="https://app.example/account")
        _, subject, html = send.call_args.args[:3]
        assert "paused" in subject
        assert "Boston" in html and "1,783 km" in html
        assert "https://app.example/account" in html

    def test_the_city_is_escaped(self):
        from cqc_lem.utilities import email
        with patch.object(email, "_dispatch_email", return_value=True) as send:
            email.send_proxy_away_email("a@example.com", "<b>x</b>", None, settings_url="https://x.example")
        html = send.call_args.args[2]
        assert "<b>x</b>" not in html and "&lt;b&gt;" in html

    def test_unknown_city_and_distance_still_read_well(self):
        from cqc_lem.utilities import email
        with patch.object(email, "_dispatch_email", return_value=True) as send:
            email.send_proxy_away_email("a@example.com", None, None, settings_url="https://x.example")
        assert "a different place." in " ".join(send.call_args.args[2].split())


class _FakeRedis:
    def __init__(self, keys=()):
        self.keys = set(keys)

    def exists(self, key):
        return key in self.keys

    def set(self, key, value, ex=None):
        self.keys.add(key)

    def delete(self, key):
        self.keys.discard(key)


_MARKER = "lem:proxy_away_unsent:7"
_REDIS = "cqc_lem.utilities.linkedin.rate_limit.shared_redis_client"


class TestNotifyProxyAway:
    def _notify(self, redis, sent=True, retry=False):
        from cqc_lem.utilities import notifications
        with patch(_REDIS, return_value=redis), \
             patch.object(notifications, "credential_collection_allowed", return_value=True), \
             patch.object(notifications, "get_user_email", return_value="a@example.com"), \
             patch("cqc_lem.utilities.email.send_proxy_away_email", return_value=sent) as send:
            result = notifications.notify_proxy_away(7, "Boston", 1783, retry=retry)
        return result, send

    def test_emails_the_owner(self):
        result, send = self._notify(_FakeRedis())
        assert result is True
        send.assert_called_once_with("a@example.com", "Boston", 1783)

    def test_a_failed_send_leaves_a_marker_that_a_retry_clears(self):
        redis = _FakeRedis()
        assert self._notify(redis, sent=False)[0] is False
        assert _MARKER in redis.keys
        assert self._notify(redis, retry=True)[0] is True
        assert _MARKER not in redis.keys

    def test_a_retry_without_a_marker_sends_nothing(self):
        result, send = self._notify(_FakeRedis(), retry=True)
        assert result is False
        send.assert_not_called()

    def test_a_retry_without_redis_sends_nothing_but_a_first_send_still_goes(self):
        assert self._notify(None, retry=True)[1].call_count == 0
        assert self._notify(None)[0] is True

    def test_a_suggest_only_account_is_never_emailed(self):
        from cqc_lem.utilities import notifications
        with patch.object(notifications, "credential_collection_allowed", return_value=False), \
             patch("cqc_lem.utilities.email.send_proxy_away_email") as send:
            assert notifications.notify_proxy_away(7, "Boston", 1783) is False
        send.assert_not_called()

    def test_a_send_failure_is_a_warning_not_a_crash(self):
        from cqc_lem.utilities import notifications
        with patch.object(notifications, "credential_collection_allowed", return_value=True), \
             patch.object(notifications, "get_user_email", return_value="a@example.com"), \
             patch("cqc_lem.utilities.email.send_proxy_away_email", side_effect=RuntimeError("smtp")), \
             patch.object(notifications, "log_warning") as warned:
            assert notifications.notify_proxy_away(7, "Boston", 1783) is False
        warned.assert_called_once()
