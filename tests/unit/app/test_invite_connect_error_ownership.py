"""One lost invite must file ONE issue, not two (issues #1038 / #1042).

The 2026-08-03 rail hazard (#1012) storm surfaced this: `_submit_connect_invite` logs the lost
invite at ERROR with `exc=` — the deliberate #573 error, owned by the step that saw it — and then
every task wrapper re-logged the SAME reason at WARNING. Under the escalation contract a repeated
warning is promoted to ERROR and files its own grouped `$exception`, so a single failed invite
arrived as two PostHog issues and two auto-filed GitHub issues (#1038 for the TimeoutException,
#1042 for the restatement). The wrappers now log the reason at DEBUG: the owning step keeps the
severity, the wrappers keep the breadcrumb.
"""

from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.utilities.db import ALREADY_CONNECTED_MESSAGE, INVITE_NOT_SENT_MESSAGE, NO_CONNECT_BUTTON_MESSAGE

pytestmark = pytest.mark.unit

# The connect rail moved to its own module (#1154); patches for it must bind THERE, because that
# is the module whose globals the invite code reads.
_INV = "cqc_lem.app.engagement.invites"

# Every reason invite_to_connect_now can hand back with sent=False. Each is already logged by the
# step that owns it, so none of them may re-emit from a wrapper.
_OWNED_REASONS = [ALREADY_CONNECTED_MESSAGE, NO_CONNECT_BUTTON_MESSAGE, INVITE_NOT_SENT_MESSAGE,
                  "Error while inviting to connect: boom"]


class TestInviteToConnectWrapper:
    @pytest.mark.parametrize("reason", _OWNED_REASONS)
    def test_a_failure_the_core_already_logged_is_not_re_warned(self, reason):
        from cqc_lem.app.engagement import invites as ra
        with patch(f"{_INV}.invite_to_connect_now", return_value=(False, reason)), \
             patch(f"{_INV}.log_warning") as log_warning, \
             patch(f"{_INV}.log_error") as log_error, \
             patch(f"{_INV}.log_debug") as log_debug:
            out = ra.invite_to_connect(1, "https://x/in/jane")

        assert reason in out
        log_warning.assert_not_called()
        log_error.assert_not_called()
        log_debug.assert_called_once()  # the breadcrumb stays, at a level that never escalates
        assert log_debug.call_args.kwargs["user_id"] == 1


class TestRosterWrapper:
    def test_a_failed_roster_invite_badges_the_row_without_re_warning(self):
        from cqc_lem.app.engagement import invites as ra
        from cqc_lem.utilities.db import ConnectStatus
        with patch(f"{_INV}.invite_to_connect_now", return_value=(False, INVITE_NOT_SENT_MESSAGE)), \
             patch(f"{_INV}.set_target_connect_status") as status, \
             patch(f"{_INV}.log_warning") as log_warning, \
             patch(f"{_INV}.log_debug") as log_debug:
            out = ra.send_roster_connect_invite(1, "https://x/in/jane")

        status.assert_called_once_with(1, "https://x/in/jane", ConnectStatus.FAILED)
        assert INVITE_NOT_SENT_MESSAGE in out
        log_warning.assert_not_called()
        log_debug.assert_called_once()


class TestProactiveWrapper:
    def test_a_failed_request_stores_the_reason_without_re_warning(self):
        # Below the attempt ceiling (issue #1814) — the reason is still recorded where it is
        # actionable (via record_connection_request_attempt, not a re-statement), and the wrapper's
        # own log stays DEBUG since it is not the terminal attempt.
        from cqc_lem.app.engagement import invites as ra
        req = {"id": 3, "user_id": 1, "recipient_profile_url": "https://x/in/jane",
               "message": "hi jane", "status": "approved"}
        with patch("cqc_lem.utilities.db.get_connection_request", return_value=req), \
             patch("cqc_lem.utilities.db.count_invites_sent_today", return_value=0), \
             patch(f"{_INV}.get_engagement_preferences", return_value={"max_invites_per_day": 10}), \
             patch(f"{_INV}.invite_to_connect_now", return_value=(False, INVITE_NOT_SENT_MESSAGE)), \
             patch("cqc_lem.utilities.db.record_connection_request_attempt", return_value=(False, 1)) as rec, \
             patch(f"{_INV}.log_warning") as log_warning, \
             patch(f"{_INV}.log_debug") as log_debug:
            ra.send_connection_request(3)

        rec.assert_called_once_with(3, INVITE_NOT_SENT_MESSAGE, terminal=False)
        log_warning.assert_not_called()
        log_debug.assert_called_once()


class TestOneLostInviteFilesOneIssue:
    def test_the_dialog_with_no_send_button_warns_exactly_once(self):
        """End to end through the real core: the ONE log is a warning, with exc=."""
        from cqc_lem.app.engagement import invites as ra

        def click(driver, wait, xpath, label, **kwargs):
            raise Exception(f"no element for {xpath}")  # no Send affordance in either state

        with patch(f"{_INV}.get_user_password_pair_by_id", return_value=("e@x", "pw")), \
             patch(f"{_INV}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
             patch(f"{_INV}.login_to_linkedin"), \
             patch(f"{_INV}._profile_is_first_degree", return_value=False), \
             patch(f"{_INV}._open_connect_invite_dialog", return_value=(True, None)), \
             patch(f"{_INV}.click_element_wait_retry", side_effect=click), \
             patch(f"{_INV}.time.sleep"), \
             patch(f"{_INV}.insert_new_log"), \
             patch(f"{_INV}.record_action"), \
             patch(f"{_INV}.quit_gracefully"), \
             patch(f"{_INV}.log_warning") as log_warning, \
             patch(f"{_INV}.log_error") as log_error:
            out = ra.invite_to_connect(1, "https://x/in/jane")

        assert INVITE_NOT_SENT_MESSAGE in out
        log_warning.assert_called_once()  # #3112: a warning; repeats escalate via the recurrence rule
        assert isinstance(log_warning.call_args.kwargs.get("exc"), Exception)
        log_error.assert_not_called()  # no per-invite ERROR fingerprint for the same lost invite
