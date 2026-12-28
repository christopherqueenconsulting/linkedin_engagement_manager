"""A Connect dialog that opens but offers no Send counts toward the miss streak (#3096)."""

from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_INV = "cqc_lem.app.engagement.invites"


def _invite(dispatched: bool):
    from cqc_lem.app.engagement import invites as ra
    driver = MagicMock()
    driver.current_url = "about:blank"
    with patch(f"{_INV}.get_user_password_pair_by_id", return_value=("e@x", "pw")), \
         patch(f"{_INV}.get_driver_wait_pair", return_value=(driver, MagicMock())), \
         patch(f"{_INV}.login_to_linkedin"), \
         patch(f"{_INV}._profile_is_first_degree", return_value=False), \
         patch(f"{_INV}._open_connect_invite_dialog", return_value=(True, None)), \
         patch(f"{_INV}._find_connect_dialog_email_input", return_value=None), \
         patch(f"{_INV}._connect_dialog_wants_email", return_value=False), \
         patch(f"{_INV}._add_connect_note", return_value=False), \
         patch(f"{_INV}._submit_connect_invite", return_value=dispatched), \
         patch(f"{_INV}._confirm_invite_outcome", return_value="sent"), \
         patch(f"{_INV}.record_action"), \
         patch(f"{_INV}.record_invite_dialog_miss") as miss, \
         patch(f"{_INV}.clear_invite_dialog_misses") as clear, \
         patch(f"{_INV}.insert_new_log"), \
         patch(f"{_INV}.quit_gracefully"):
        result = ra.invite_to_connect_now(1, "https://www.linkedin.com/in/jane/")
    return result, miss, clear


def test_no_send_button_records_a_streak_miss():
    from cqc_lem.utilities.db import INVITE_NOT_SENT_MESSAGE
    (sent, reason), miss, clear = _invite(False)
    assert sent is False and reason == INVITE_NOT_SENT_MESSAGE
    miss.assert_called_once_with(1)
    clear.assert_not_called()


def test_a_dispatched_invite_clears_the_streak_and_records_no_miss():
    _result, miss, clear = _invite(True)
    miss.assert_not_called()
    clear.assert_called_once_with(1)


def test_no_send_button_logs_a_warning_not_an_error():
    """The lost invite is a warning (#3112): the miss streak's hold is the brake, not a $exception."""
    from selenium.common.exceptions import TimeoutException
    from cqc_lem.app.engagement import invites as ra
    with patch(f"{_INV}.click_element_wait_retry", side_effect=TimeoutException("Finding Send")), \
         patch(f"{_INV}._deep_dialog_control", return_value=None), \
         patch(f"{_INV}.log_warning") as warn, \
         patch(f"{_INV}.log_error") as err:
        assert ra._submit_connect_invite(MagicMock(), MagicMock(), 1, with_note=False) is False
    warn.assert_called_once()
    assert isinstance(warn.call_args.kwargs["exc"], TimeoutException)
    err.assert_not_called()
