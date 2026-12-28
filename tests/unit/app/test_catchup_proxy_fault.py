"""A proxy that cannot carry the navigation is a transient, not a defect (#2975).

Chrome's `net::ERR_PROXY_AUTH_UNSUPPORTED` surfaced from `automate_catchup_touches` as a
`log_error`, filing a grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(profile_exc=None, scrape_exc=None):
    from cqc_lem.app.engagement import outreach
    profile = {"side_effect": profile_exc} if profile_exc else {
        "return_value": (MagicMock(), MagicMock(), "e", {})}
    with patch.object(outreach, "skip_browser_lane", return_value=None), \
         patch.object(outreach, "get_engagement_preferences",
                      return_value={"catchup_event_types": ["birthday"]}), \
         patch.object(outreach, "get_current_profile", **profile), \
         patch.object(outreach, "_scrape_catchup_moments", side_effect=scrape_exc), \
         patch.object(outreach, "quit_gracefully"), \
         patch.object(outreach, "report_catchup_run"), \
         patch.object(outreach, "log_warning") as warn, \
         patch.object(outreach, "log_error") as err:
        outreach.automate_catchup_touches.run(1)
    return warn, err


def test_proxy_fault_at_session_start_warns():
    warn, err = _run(profile_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_proxy_fault_mid_scrape_warns():
    warn, err = _run(scrape_exc=WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()


def test_other_failures_still_error():
    _, err = _run(profile_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()
    _, err = _run(scrape_exc=WebDriverException("unknown error: other"))
    err.assert_called_once()


_CRASH = "tab crashed\n  (Session info: chrome=158.0.8127.36)"


def test_tab_crash_mid_scrape_warns_not_errors():
    warn, err = _run(scrape_exc=WebDriverException(_CRASH))
    warn.assert_not_called()  # note_tab_crash logs via selenium_util's own logger
    err.assert_not_called()


def test_tab_crash_at_session_start_does_not_error():
    _, err = _run(profile_exc=WebDriverException(_CRASH))
    err.assert_not_called()
