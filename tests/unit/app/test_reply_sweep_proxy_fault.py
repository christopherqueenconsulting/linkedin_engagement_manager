"""A proxy that cannot carry the navigation is a transient, not a defect (#2981).

Chrome's `net::ERR_PROXY_AUTH_UNSUPPORTED` at `sweep_reply_comments` session start was a
`log_error`, filing a grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(exc):
    from cqc_lem.app.engagement import posting
    with patch.object(posting, "skip_browser_lane", return_value=None), \
         patch.object(posting, "get_engagement_preferences", return_value={}), \
         patch.object(posting, "get_recent_posted_post_ids", return_value=[1]), \
         patch.object(posting, "acquire_run_lock", return_value="tok"), \
         patch.object(posting, "release_run_lock") as release, \
         patch.object(posting, "get_current_profile", side_effect=exc), \
         patch.object(posting, "_retry_golden_hour_sweep", return_value=False), \
         patch.object(posting, "log_warning") as warn, \
         patch.object(posting, "log_error") as err:
        result = posting.sweep_reply_comments.run(1)
    release.assert_called_once()
    return result, warn, err


def test_proxy_fault_at_session_start_warns():
    result, warn, err = _run(WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()
    assert result.startswith("Failed to start reply sweep")


def test_other_failures_still_error():
    _, warn, err = _run(WebDriverException("unknown error: other"))
    err.assert_called_once()
    warn.assert_not_called()


def test_tab_crash_at_session_start_does_not_error():
    _, warn, err = _run(WebDriverException("tab crashed\n  (Session info: chrome=158.0.8127.36)"))
    err.assert_not_called()
    warn.assert_not_called()  # note_tab_crash logs via selenium_util's own logger
