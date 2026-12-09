"""A proxy that cannot carry the navigation is a transient, not a defect (#2960).

Chrome's `net::ERR_PROXY_AUTH_UNSUPPORTED` surfaced from `invite_to_connect_now` as a
`log_error`, filing a grouped `$exception`. Nothing reached LinkedIn, so it warns once instead.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import WebDriverException

pytestmark = pytest.mark.unit

_PROFILE = "https://www.linkedin.com/in/jane-doe/"


def _run(exc):
    from cqc_lem.app.engagement import invites
    with patch.object(invites, "get_user_password_pair_by_id", return_value=("e", "p")), \
         patch.object(invites, "get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
         patch.object(invites, "login_to_linkedin", side_effect=exc), \
         patch.object(invites, "insert_new_log"), \
         patch.object(invites, "quit_gracefully"), \
         patch.object(invites, "log_warning") as warn, \
         patch.object(invites, "log_error") as err:
        result = invites.invite_to_connect_now(1, _PROFILE)
    return result, warn, err


def test_proxy_auth_unsupported_warns_instead_of_erroring():
    (sent, _reason), warn, err = _run(
        WebDriverException("unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"))
    assert sent is False
    warn.assert_called_once()
    err.assert_not_called()


def test_other_webdriver_failures_still_error():
    _, warn, err = _run(WebDriverException("unknown error: something else"))
    err.assert_called_once()
    warn.assert_not_called()
