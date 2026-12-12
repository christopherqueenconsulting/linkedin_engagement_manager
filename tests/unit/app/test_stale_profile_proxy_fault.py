"""A proxy that cannot carry the navigation is a transient, not a defect (#2988).

`net::ERR_PROXY_AUTH_UNSUPPORTED` at `update_stale_profile` session start was a `log_error`,
filing a grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROXY = "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"


def _run(exc):
    from cqc_lem.app.engagement import posting
    with patch.object(posting, "skip_browser_lane", return_value=None), \
         patch.object(posting, "get_current_profile", side_effect=exc), \
         patch.object(posting, "log_warning") as warn, \
         patch.object(posting, "log_error") as err:
        result = posting.update_stale_profile.run(1)
    return result, warn, err


def test_proxy_fault_warns():
    result, warn, err = _run(WebDriverException(_PROXY))
    warn.assert_called_once()
    err.assert_not_called()
    assert result.startswith("Failed to update profile")


def test_other_failures_still_error():
    _, warn, err = _run(WebDriverException("unknown error: other"))
    err.assert_called_once()
    warn.assert_not_called()
