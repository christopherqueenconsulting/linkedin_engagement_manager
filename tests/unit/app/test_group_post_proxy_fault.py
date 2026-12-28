"""A proxy that cannot carry the navigation is a transient, not a defect (#3023, regression of #2999).

`net::ERR_PROXY_AUTH_UNSUPPORTED` from `auto_post_to_group` was logged at ERROR, filing a grouped
`$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(profile_exc=None, get_exc=None):
    from cqc_lem.app.engagement import feed
    driver = MagicMock()
    driver.get.side_effect = get_exc
    profile = {"side_effect": profile_exc} if profile_exc else {
        "return_value": (driver, MagicMock(), "e", {})}
    draft = {"id": 5, "user_id": 1, "status": str(feed.GroupPostDraftStatus.READY),
             "content": "hello", "media_url": None}
    with patch.object(feed, "skip_browser_lane", return_value=None), \
         patch.object(feed, "get_group_post_draft", return_value=draft), \
         patch.object(feed, "get_current_profile", **profile), \
         patch.object(feed, "quit_gracefully") as quit_, \
         patch.object(feed, "log_warning") as warn, \
         patch.object(feed, "log_error") as err:
        result = feed.auto_post_to_group.run(1, "123", draft_id=5)
    return result, warn, err, quit_


def test_proxy_fault_at_session_start_warns():
    result, warn, err, _ = _run(profile_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()
    assert result.startswith("Skipped")


def test_proxy_fault_mid_walk_warns_and_quits():
    result, warn, err, quit_ = _run(get_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()
    quit_.assert_called_once()
    assert result.startswith("Skipped")


def test_rate_limited_at_session_start_warns_not_errors():
    from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited
    result, warn, err, _ = _run(profile_exc=LinkedInRateLimited("breaker open"))
    warn.assert_called_once()
    err.assert_not_called()
    assert result.startswith("Skipped — rate limited")


def test_other_failures_still_error():
    result, _, err, _ = _run(profile_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    assert result.startswith("Failed")


def test_other_walk_failure_still_errors():
    result, _, err, _ = _run(get_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    assert result.startswith("Error")
