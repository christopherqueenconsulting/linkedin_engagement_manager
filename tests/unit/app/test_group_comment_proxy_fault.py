"""A proxy that cannot carry the navigation is a transient, not a defect (#2982).

`net::ERR_PROXY_AUTH_UNSUPPORTED` from `auto_comment_in_groups` was logged at ERROR / re-raised,
filing a grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

from cqc_lem.app.task_outcome import LaneTaskFailed

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(profile_exc=None, get_exc=None):
    from cqc_lem.app.engagement import feed
    driver = MagicMock()
    driver.get.side_effect = get_exc
    profile = {"side_effect": profile_exc} if profile_exc else {
        "return_value": (driver, MagicMock(), "e", {})}
    with patch.object(feed, "skip_browser_lane", return_value=None), \
         patch.object(feed, "get_enabled_group_ids", return_value=["1"]), \
         patch.object(feed, "get_current_profile", **profile), \
         patch.object(feed, "get_engagement_preferences", return_value={}), \
         patch.object(feed, "get_recent_engagers", return_value=[]), \
         patch.object(feed, "quit_gracefully"), \
         patch.object(feed, "log_warning") as warn, \
         patch.object(feed, "log_error") as err:
        try:
            result = feed.auto_comment_in_groups.run(1)
        except LaneTaskFailed as exc:
            result = exc
    return result, warn, err


def test_proxy_fault_at_session_start_warns():
    _, warn, err = _run(profile_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_proxy_fault_mid_walk_warns_and_stops():
    _, warn, err = _run(get_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_other_failures_still_error():
    _, _, err = _run(profile_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()


def test_other_walk_failure_still_raises():
    with pytest.raises(WebDriverException):
        _run(get_exc=WebDriverException("unknown error: other"))
