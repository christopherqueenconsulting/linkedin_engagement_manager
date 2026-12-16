"""A proxy that cannot carry the navigation is a transient, not a defect (#3024)."""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(profile_exc=None, nav_exc=None):
    from cqc_lem.app.engagement import outreach
    driver = MagicMock()
    driver.get.side_effect = nav_exc
    profile = {"side_effect": profile_exc} if profile_exc else {
        "return_value": (driver, MagicMock(), "e", MagicMock())}
    with patch.object(outreach, "skip_browser_lane", return_value=None), \
         patch.object(outreach, "get_current_profile", **profile), \
         patch.object(outreach, "quit_gracefully"), \
         patch.object(outreach, "log_warning") as warn, \
         patch.object(outreach, "log_error") as err:
        outreach.automate_profile_viewer_engagement.run(1)
    return warn, err


def test_proxy_fault_at_session_start_warns():
    warn, err = _run(profile_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_proxy_fault_mid_walk_warns():
    warn, err = _run(nav_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_other_failures_still_error():
    _, err = _run(profile_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    _, err = _run(nav_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
