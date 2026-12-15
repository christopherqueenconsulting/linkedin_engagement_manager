"""Unit tests for graceful profile fallback in `linkedin.session.get_current_profile`.

The function moved down out of `run_automation` in #1154 and took its imports with it, so this
is the module whose bindings it reads. #1206 then deleted `run_automation` outright, so the stale
patch target that used to rebind names nothing looks at now raises instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import WebDriverException

pytestmark = pytest.mark.unit

_SESSION = "cqc_lem.utilities.linkedin.session"


def _patches():
    return {
        "get_user_password_pair_by_id": patch(f"{_SESSION}.get_user_password_pair_by_id",
                                              return_value=("e@x.com", "pw")),
        "get_driver_wait_pair": patch(f"{_SESSION}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())),
        "login_to_linkedin": patch(f"{_SESSION}.login_to_linkedin"),
        "quit_gracefully": patch(f"{_SESSION}.quit_gracefully"),
    }


class TestGetCurrentProfile:
    def test_falls_back_to_cached_profile_when_live_scrape_fails(self):
        cached = MagicMock(name="CachedProfile")
        p = _patches()
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], \
             p["login_to_linkedin"], p["quit_gracefully"], \
             patch(f"{_SESSION}.get_my_profile", side_effect=RuntimeError("auth-wall")), \
             patch(f"{_SESSION}.load_profile_for_user", return_value=cached) as mock_cache:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            driver, wait, email, profile = get_current_profile(user_id=1)
        mock_cache.assert_called_once_with(1)
        assert profile is cached

    def test_raises_when_login_fails(self):
        # Login failure (e.g. 429) is fatal — must propagate so the caller backs off.
        p = _patches()
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], \
             p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=RuntimeError("HTTP 429 rate-limited")):
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(RuntimeError, match="429"):
                get_current_profile(user_id=1)

    def test_raises_when_no_profile_anywhere(self):
        p = _patches()
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], \
             p["login_to_linkedin"], p["quit_gracefully"], \
             patch(f"{_SESSION}.get_my_profile", side_effect=RuntimeError("scrape failed")), \
             patch(f"{_SESSION}.load_profile_for_user", return_value=None):
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(RuntimeError, match="Profile unavailable"):
                get_current_profile(user_id=1)

    def test_raises_the_named_profile_unavailable_type(self):
        # Issue #1947: callers need a specific type to catch (apart from any other RuntimeError
        # out of login) so they can downgrade this expected, self-clearing condition to a WARNING
        # instead of filing it as an immediate `$exception`.
        from cqc_lem.utilities.linkedin.session import ProfileUnavailableError
        p = _patches()
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], \
             p["login_to_linkedin"], p["quit_gracefully"], \
             patch(f"{_SESSION}.get_my_profile", side_effect=RuntimeError("scrape failed")), \
             patch(f"{_SESSION}.load_profile_for_user", return_value=None):
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(ProfileUnavailableError):
                get_current_profile(user_id=1)

    def test_tab_crashed_on_login_logs_warning_not_error(self):
        # Issue #1749: a WebDriverException "tab crashed" during the very first login navigation
        # is a dead browser tab (usually a Grid slot reused from a previous OOM-killed session),
        # never a login/rate-limit fault — it must still propagate (the run is over either way) but
        # must not file a grouped PostHog defect for a known-transient Selenium fault.
        p = _patches()
        crash = WebDriverException("Message: tab crashed\n  (Session info: chrome=151.0.7922.108)")
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=crash), \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(WebDriverException):
                get_current_profile(user_id=1)
        warn.assert_called_once()
        assert warn.call_args.kwargs.get("exc") is crash
        err.assert_not_called()

    def test_proxy_tunnel_failure_on_login_logs_warning_not_error(self):
        # Issue #2937 (regression of #2605): this shared helper logged ERROR before re-raising,
        # so the caller-side downgrade never stopped the `$exception`. Warn where detected.
        p = _patches()
        tunnel = WebDriverException("unknown error: net::ERR_TUNNEL_CONNECTION_FAILED")
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=tunnel), \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(WebDriverException):
                get_current_profile(user_id=1)
        warn.assert_called_once()
        assert warn.call_args.kwargs.get("exc") is tunnel
        err.assert_not_called()

    def test_login_timeout_logs_debug_not_error(self):
        # Issue #1919: PostHog grouped 22 occurrences/24h of `TimeoutException: Finding Username
        # Field` off this exact call site. `login_to_linkedin` already logs the unrecognized
        # challenge/checkpoint page at WARNING (#1908) before re-raising; this ONE place —
        # `get_current_profile`, shared by every lane — was still filing an immediate, ungrouped
        # `$exception` via the generic `else: log_error` branch on every attempt regardless of
        # which caller was running it.
        from selenium.common.exceptions import TimeoutException
        p = _patches()
        timeout = TimeoutException("Finding Username Field")
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=timeout), \
             patch(f"{_SESSION}.log_debug") as dbg, \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(TimeoutException):
                get_current_profile(user_id=1)
        # #2857: login_to_linkedin already warned where it detected the miss; no second warning here.
        dbg.assert_called_once()
        assert dbg.call_args.kwargs.get("exc") is timeout
        warn.assert_not_called()
        err.assert_not_called()

    def test_rate_limited_login_logs_warning_not_error(self):
        # Issue #1920: `LinkedInRateLimited` is a known, self-clearing back-off (429 breaker,
        # manual pause, or a per-account challenge cooldown) — not a fresh failure to page on.
        # Every lane sharing this one gate must stop filing an ERROR for it.
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited
        p = _patches()
        breaker = LinkedInRateLimited("LinkedIn 429 circuit breaker open")
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=breaker), \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(LinkedInRateLimited):
                get_current_profile(user_id=1)
        warn.assert_called_once()
        assert warn.call_args.kwargs.get("exc") is breaker
        err.assert_not_called()

    def test_missing_session_cookie_is_debug_not_a_warning(self):
        """#3006: waiting for a fresh li_at is expected; a warning would escalate on repeat."""
        from cqc_lem.utilities.linkedin.rate_limit import (
            LinkedInRateLimited,
            LinkedInSessionMissing,
        )
        p = _patches()
        missing = LinkedInSessionMissing("Not signed in: no stored LinkedIn session cookie.")
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=missing), \
             patch(f"{_SESSION}.log_debug") as dbg, \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(LinkedInRateLimited):
                get_current_profile(user_id=1)
        dbg.assert_called_once()
        warn.assert_not_called()
        err.assert_not_called()

    def test_egress_unreachable_login_names_the_route_not_a_rate_limit(self):
        """A browser that never reached linkedin.com is not a LinkedIn throttle (#2346).

        Still WARNING and still re-raised (every lane defers exactly as before), but the line says
        it was the egress route, so nobody goes looking for a rate limit that does not exist.
        """
        from cqc_lem.utilities.linkedin.rate_limit import (
            LinkedInEgressUnreachable,
            LinkedInRateLimited,
        )
        p = _patches()
        down = LinkedInEgressUnreachable("Base page did not load on LinkedIn's origin")
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=down), \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(LinkedInRateLimited):
                get_current_profile(user_id=1)
        warn.assert_called_once()
        assert "could not reach linkedin.com" in warn.call_args.args[0]
        assert "rate limit" not in warn.call_args.args[0]
        assert warn.call_args.kwargs.get("exc") is down
        err.assert_not_called()

    def test_other_login_failures_still_log_error(self):
        p = _patches()
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], p["quit_gracefully"], \
             patch(f"{_SESSION}.login_to_linkedin", side_effect=RuntimeError("HTTP 429 rate-limited")), \
             patch(f"{_SESSION}.log_warning") as warn, \
             patch(f"{_SESSION}.log_error") as err:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            with pytest.raises(RuntimeError):
                get_current_profile(user_id=1)
        err.assert_called_once()
        warn.assert_not_called()

    def test_returns_live_profile_on_success(self):
        live = MagicMock(name="LiveProfile")
        p = _patches()
        with p["get_user_password_pair_by_id"], p["get_driver_wait_pair"], \
             p["login_to_linkedin"], p["quit_gracefully"], \
             patch(f"{_SESSION}.get_my_profile", return_value=live), \
             patch(f"{_SESSION}.load_profile_for_user") as mock_cache:
            from cqc_lem.utilities.linkedin.session import get_current_profile
            _, _, _, profile = get_current_profile(user_id=1)
        assert profile is live
        mock_cache.assert_not_called()
