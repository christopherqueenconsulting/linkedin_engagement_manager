"""The per-user proxy gate across its layers (per-user proxy plan, PR 3).

`tests/unit/utilities/test_proxy_readiness.py` covers the three-valued read and `ProxyRequired`;
`test_selenium_egress_identity.py` covers the `get_docker_driver` seam and `test_selenium_proxy.py`
the fail-closed `apply_proxy`. This file covers everything that stands on them: the lane check
(`skip_browser_lane`), the dispatcher and orphan filters, the Celery task base that ends a refused
run as `no_op`, and the two content-generation fallbacks that keep the cached profile.
"""

from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.utilities import engagement_mode as em
from cqc_lem.utilities.db import PROXY_STATE_MISSING, PROXY_STATE_UNREADABLE, ProxyRead
from cqc_lem.utilities.proxy import PROXY_REQUIRED_SKIP_MESSAGE, ProxyRequired

pytestmark = pytest.mark.unit

_READ = "cqc_lem.utilities.proxy.read_user_proxy"
_MODE = "cqc_lem.utilities.engagement_mode.get_user_engagement_state"


def _no_proxy(state=PROXY_STATE_MISSING):
    return patch(_READ, return_value=ProxyRead(state=state))


def _suggest():
    return patch(_MODE, return_value={"engagement_mode": "suggest", "subscription_status": "active",
                                      "subscription_tier": "professional",
                                      "account_kind": "standard"})


class _Sentinel(Exception):
    pass


class TestSkipBrowserLane:
    @pytest.mark.parametrize("state", [PROXY_STATE_MISSING, PROXY_STATE_UNREADABLE])
    def test_an_automate_account_without_a_usable_proxy_is_skipped(self, state):
        with _no_proxy(state), \
             patch("cqc_lem.utilities.engagement_mode.log_debug") as debug, \
             patch("cqc_lem.utilities.engagement_mode.log_warning") as warn:
            assert em.skip_browser_lane(3, "automate_commenting") == PROXY_REQUIRED_SKIP_MESSAGE
        debug.assert_called_once()
        message = debug.call_args.args[0]
        assert "automate_commenting skipped — no usable proxy" in message
        assert state in message and "suggest" not in message
        assert debug.call_args.kwargs == {"user_id": 3, "task_name": "automate_commenting"}
        warn.assert_not_called()

    def test_the_default_saved_proxy_runs_the_lane(self):
        with patch("cqc_lem.utilities.engagement_mode.log_debug") as debug:
            assert em.skip_browser_lane(3, "automate_commenting") is None
        debug.assert_not_called()

    def test_the_first_proxy_skip_of_the_day_is_info_and_the_rest_debug(self):
        claims = iter([True, False])
        redis = MagicMock()
        redis.set.side_effect = lambda *a, **k: next(claims)
        with _no_proxy(), \
             patch("cqc_lem.utilities.linkedin.rate_limit.shared_redis_client", return_value=redis), \
             patch("cqc_lem.utilities.engagement_mode.log_info") as info, \
             patch("cqc_lem.utilities.engagement_mode.log_debug") as debug:
            em.skip_browser_lane(3, "automate_commenting")
            em.skip_browser_lane(3, "sweep_reply_comments")
        info.assert_called_once()
        assert "no usable proxy" in info.call_args.args[0]
        debug.assert_called_once()
        # Its own claim, so a suggest-mode skip earlier in the day cannot hide the first proxy skip.
        assert redis.set.call_args.args[0].startswith("proxy_required:skip_logged:3:")
        assert redis.set.call_args.kwargs["nx"] is True

    def test_a_suggest_account_is_skipped_by_its_mode_without_reading_the_proxy(self):
        with _suggest(), patch(_READ) as read, \
             patch("cqc_lem.utilities.engagement_mode.log_debug") as debug:
            assert em.skip_browser_lane(3, "automate_commenting") == em.SUGGEST_ONLY_SKIP_MESSAGE
        read.assert_not_called()
        assert "suggest-only" in debug.call_args.args[0]

    def test_credential_collection_is_not_gated_on_the_proxy(self):
        """A user must be able to save a cookie before they have bought a proxy."""
        with _no_proxy():
            assert em.browser_automation_allowed(3) is True
            assert em.credential_collection_allowed(3) is True


class TestDispatchers:
    def test_browser_lane_users_drops_accounts_without_a_proxy(self):
        from cqc_lem.app.run_scheduler import _browser_lane_users
        reads = {1: ProxyRead(state="set", url="http://a:1"), 2: ProxyRead(state=PROXY_STATE_MISSING),
                 3: ProxyRead(state=PROXY_STATE_UNREADABLE)}
        with patch(_READ, side_effect=reads.get):
            assert _browser_lane_users([1, 2, 3], "auto_daily_engagement") == [1]

    @pytest.mark.parametrize("state", [PROXY_STATE_MISSING, PROXY_STATE_UNREADABLE])
    def test_an_orphan_of_a_proxy_less_account_is_not_requeued(self, state):
        from cqc_lem.app import run_scheduler
        with _no_proxy(state), patch.object(run_scheduler, "log_debug") as debug:
            assert run_scheduler._orphan_is_suggest_only(4, "auto_check_scheduled_dms",
                                                         "scheduled DM") is True
        assert "no usable proxy" in debug.call_args.args[0]

    def test_an_orphan_of_a_ready_account_is_requeued(self):
        from cqc_lem.app import run_scheduler
        assert run_scheduler._orphan_is_suggest_only(4, "auto_check_scheduled_dms",
                                                     "scheduled DM") is False

    def test_an_orphan_of_a_suggest_account_is_held_without_reading_the_proxy(self):
        from cqc_lem.app import run_scheduler
        with _suggest(), patch(_READ) as read, patch.object(run_scheduler, "log_debug") as debug:
            assert run_scheduler._orphan_is_suggest_only(4, "auto_check_scheduled_dms",
                                                         "scheduled DM") is True
        read.assert_not_called()
        assert "suggest-only" in debug.call_args.args[0]


class TestTaskBase:
    def _task(self, body):
        from celery import Celery

        from cqc_lem.app.task_outcome import DailyCapAwareTask

        app = Celery("proxy-gate-test", task_cls=DailyCapAwareTask)
        task = app.task(body, name="proxy_gate_test.t")
        task.apply_async = MagicMock(side_effect=AssertionError("a refusal is never re-queued"))
        return task

    def test_a_refused_session_ends_the_run_as_a_no_op(self):
        def body(user_id):
            raise ProxyRequired(user_id, "missing", "Post Comment")

        task = self._task(body)
        with patch("cqc_lem.app.task_outcome.log_debug") as debug, \
             patch("celery.Task.apply_async") as base_apply:
            assert task(7) == PROXY_REQUIRED_SKIP_MESSAGE
        base_apply.assert_not_called()
        debug.assert_called_once()
        assert debug.call_args.kwargs["user_id"] == 7

    def test_a_refusal_from_the_seam_reaches_the_base_through_a_lanes_except_exception(self):
        """The lane pattern that would log a refusal as a failure, if it were an Exception."""
        def body(user_id):
            try:
                with _no_proxy():
                    from cqc_lem.utilities.selenium_util import get_docker_driver
                    get_docker_driver(user_id=user_id, session_name="Post Comment")
            except Exception:  # pragma: no cover - the assertion is that this never runs
                pytest.fail("a lane's except Exception swallowed ProxyRequired")
            return "landed"

        task = self._task(body)
        with patch("cqc_lem.utilities.selenium_util._wait_for_selenium_ready") as ready:
            assert task(7) == PROXY_REQUIRED_SKIP_MESSAGE
        ready.assert_not_called()


class TestContentFallbacks:
    def test_resolve_user_profile_keeps_the_cached_profile(self):
        from cqc_lem.app import run_content_plan as rcp
        cached = MagicMock()
        with patch.object(rcp, "get_user_password_pair_by_id", return_value=("e", "p")), \
             patch.object(rcp, "get_driver_wait_pair",
                          side_effect=ProxyRequired(1, "missing", "Create Text Post")), \
             patch.object(rcp, "get_my_profile") as live, \
             patch.object(rcp, "load_profile_for_user", return_value=cached):
            assert rcp._resolve_user_profile(1) is cached
        live.assert_not_called()

    def test_resolve_user_profile_survives_an_open_breaker(self):
        """#3031: the pre-Chrome breaker gate must not abort post generation."""
        from cqc_lem.app import run_content_plan as rcp
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited
        cached = MagicMock()
        with patch.object(rcp, "get_user_password_pair_by_id", return_value=("e", "p")), \
             patch.object(rcp, "get_driver_wait_pair", side_effect=LinkedInRateLimited("open")), \
             patch.object(rcp, "get_my_profile") as live, \
             patch.object(rcp, "load_profile_for_user", return_value=cached):
            assert rcp._resolve_user_profile(1) is cached
        live.assert_not_called()

    def test_carousel_generation_uses_the_cached_profile_quietly(self):
        from cqc_lem.utilities.ai import ai_helper
        with patch("cqc_lem.utilities.db.get_user_password_pair_by_id", return_value=("e", "p")), \
             patch("cqc_lem.utilities.selenium_util.get_driver_wait_pair",
                   side_effect=ProxyRequired(5, "missing", "Carousel AI")), \
             patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user",
                   side_effect=_Sentinel()) as cached, \
             patch.object(ai_helper, "log_warning") as warn, \
             patch.object(ai_helper, "log_debug") as debug:
            # The cached-profile read is the first thing after the refused scrape; stopping there
            # proves the order without driving the whole carousel generator.
            with pytest.raises(Exception):
                ai_helper.generate_carousel_content(5, "awareness", {})
        cached.assert_called_once_with(5)
        assert not any("Could not load user profile" in str(c.args[0]) for c in warn.call_args_list)
        assert any("no usable proxy" in str(c.args[0]) for c in debug.call_args_list)

