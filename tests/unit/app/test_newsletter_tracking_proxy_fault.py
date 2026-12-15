"""A proxy that cannot carry the navigation is a transient, not a defect (#3011, sibling of #2999).

`net::ERR_PROXY_AUTH_UNSUPPORTED` from `track_newsletter_subscribers` was logged at ERROR, filing a
grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(profile_exc=None, read_exc=None):
    from cqc_lem.app.engagement import newsletter
    profile = {"side_effect": profile_exc} if profile_exc else {
        "return_value": (MagicMock(), MagicMock(), "e", {})}
    with patch.object(newsletter, "skip_browser_lane", return_value=None), \
         patch.object(newsletter, "get_newsletter_settings",
                      return_value={"enabled": True, "newsletter_url": "https://x"}), \
         patch.object(newsletter, "get_current_profile", **profile), \
         patch.object(newsletter, "_read_newsletter_subscriber_count", side_effect=read_exc), \
         patch.object(newsletter, "record_newsletter_subscriber_stat"), \
         patch.object(newsletter, "quit_gracefully") as quit_, \
         patch.object(newsletter, "log_warning") as warn, \
         patch.object(newsletter, "log_error") as err:
        result = newsletter.track_newsletter_subscribers.run(1)
    return result, warn, err, quit_


def test_proxy_fault_at_session_start_warns():
    result, warn, err, _ = _run(profile_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()
    assert result.startswith("Skipped")


def test_proxy_fault_mid_walk_warns_and_quits():
    result, warn, err, quit_ = _run(read_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()
    quit_.assert_called_once()
    assert result.startswith("Skipped")


def test_other_start_failure_still_errors():
    result, _, err, _ = _run(profile_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    assert result.startswith("Failed")


def test_other_walk_failure_still_errors():
    result, _, err, _ = _run(read_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    assert result.startswith("Newsletter tracking error")
