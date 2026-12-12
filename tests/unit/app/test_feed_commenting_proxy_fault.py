"""A proxy that cannot carry the navigation is a transient, not a defect (#2987).

`net::ERR_PROXY_AUTH_UNSUPPORTED` from `automate_commenting` was logged at ERROR, filing a
grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(profile_exc=None, nav_exc=None):
    from cqc_lem.app.engagement import feed
    profile = {"side_effect": profile_exc} if profile_exc else {
        "return_value": (MagicMock(), MagicMock(), "e", {})}
    with patch.object(feed, "skip_browser_lane", return_value=None), \
         patch.object(feed, "is_commenting_held", return_value=False), \
         patch.object(feed, "_comment_allowance_today", return_value=5), \
         patch.object(feed, "acquire_run_lock", return_value="tok"), \
         patch.object(feed, "release_run_lock"), \
         patch.object(feed, "get_current_profile", **profile), \
         patch.object(feed, "navigate_to_feed", side_effect=nav_exc), \
         patch.object(feed, "comment_on_feed_inline", return_value=0), \
         patch.object(feed, "quit_gracefully"), \
         patch.object(feed, "log_warning") as warn, \
         patch.object(feed, "log_error") as err:
        result = feed.automate_commenting.run(1)
    return result, warn, err


def test_proxy_fault_at_session_start_warns():
    _, warn, err = _run(profile_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_proxy_fault_mid_walk_warns():
    _, warn, err = _run(nav_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_other_failures_still_error():
    _, _, err = _run(profile_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    _, _, err = _run(nav_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
