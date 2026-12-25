"""Several approved invites through one browser session (`invite-session-batch-enabled`)."""

from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import WebDriverException

from cqc_lem.app import run_scheduler
from cqc_lem.app.engagement import invites
from cqc_lem.utilities.db import ConnectionRequestStatus
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited

pytestmark = pytest.mark.unit

_INV = "cqc_lem.app.engagement.invites"


@pytest.fixture
def lane():
    """The batch with every collaborator stubbed; five approved rows, room for all of them."""
    stubs = {
        f"{_INV}.sandbox_dry_run": False, f"{_INV}.skip_browser_lane": None, f"{_INV}.is_invites_held": False,
        f"{_INV}.get_engagement_preferences": {"max_invites_per_day": 20}, f"{_INV}.remaining_actions": 10,
        f"{_INV}.session_action_count": 3, f"{_INV}.in_session_gap_seconds": 60.0,
        f"{_INV}.get_user_password_pair_by_id": ("u@example.com", "pw"), f"{_INV}.login_to_linkedin": True,
        f"{_INV}.is_automation_paused": False, f"{_INV}.rate_limit_cooldown_remaining": 0,
        f"{_INV}._send_connection_request": "sent", f"{_INV}.quit_gracefully": None, f"{_INV}.time.sleep": None,
        "cqc_lem.utilities.db.get_approved_connection_requests": [(i, 1) for i in range(1, 6)] + [(9, 2)],
        "cqc_lem.utilities.db.count_invites_sent_today": 0,
        "cqc_lem.utilities.db.update_connection_request_status": True,
        "cqc_lem.utilities.db.claim_approved_connection_request": True,
    }
    driver = MagicMock(current_url="https://www.linkedin.com/feed/")
    with ExitStack() as stack:
        mocks = {t.rsplit(".", 1)[-1]: stack.enter_context(patch(t, return_value=v)) for t, v in stubs.items()}
        mocks["open"] = stack.enter_context(patch(f"{_INV}.get_driver_wait_pair",
                                                  return_value=(driver, MagicMock())))
        mocks["driver"] = driver
        yield mocks


def _run():
    return invites.send_connection_request_batch.run(user_id=1)


def test_one_session_serves_the_whole_batch(lane):
    assert _run() == "Connection request batch: 3 of 3 attempted"
    lane["open"].assert_called_once()
    lane["login_to_linkedin"].assert_called_once()
    assert [c.args[0] for c in lane["_send_connection_request"].call_args_list] == [1, 2, 3]
    assert all(c.kwargs["session"][0] is lane["driver"] for c in lane["_send_connection_request"].call_args_list)
    assert [c.args[0] for c in lane["claim_approved_connection_request"].call_args_list] == [1, 2, 3]
    assert lane["sleep"].call_count == 2
    lane["quit_gracefully"].assert_called_once_with(lane["driver"])


def test_the_daily_budget_bounds_the_batch(lane):
    lane["remaining_actions"].return_value = 1
    _run()
    assert lane["_send_connection_request"].call_count == 1
    lane["remaining_actions"].return_value = 0
    assert _run() == "Connection request batch: nothing to send"


@pytest.mark.parametrize("name", ["is_automation_paused", "rate_limit_cooldown_remaining"])
def test_a_brake_mid_batch_leaves_the_rest_approved(lane, name):
    lane[name].side_effect = [0, 1]
    assert _run() == "Connection request batch: 1 of 3 attempted"
    assert lane["claim_approved_connection_request"].call_count == 1
    lane["quit_gracefully"].assert_called_once()


def test_a_dead_browser_stops_before_the_next_row_is_claimed(lane):
    type(lane["driver"]).current_url = property(MagicMock(side_effect=WebDriverException("tab crashed")))
    assert _run() == "Connection request batch: 0 of 3 attempted"
    lane["claim_approved_connection_request"].assert_not_called()


def test_the_time_limit_stops_the_batch(lane):
    lane["in_session_gap_seconds"].return_value = invites.INVITE_BATCH_MAX_SECONDS + 1
    assert _run() == "Connection request batch: 1 of 3 attempted"


@pytest.mark.parametrize("where,exc", [
    ("open", SessionDeferred(1, "Invite batch", "session_budget_gap", datetime.now(timezone.utc))),
    ("open", LinkedInRateLimited("breaker open")),
    ("login_to_linkedin", LinkedInRateLimited("429")),
    ("login_to_linkedin", WebDriverException("gone")),
])
def test_a_session_that_never_signs_in_touches_no_row(lane, where, exc):
    lane[where].side_effect = exc
    assert _run() == "Connection request batch: 0 of 3 attempted"
    lane["claim_approved_connection_request"].assert_not_called()
    assert lane["quit_gracefully"].called is (where != "open")


def test_a_row_cancelled_after_the_list_was_read_is_never_sent(lane):
    lane["claim_approved_connection_request"].side_effect = lambda request_id: request_id != 2
    assert _run() == "Connection request batch: 2 of 3 attempted"
    assert [c.args[0] for c in lane["_send_connection_request"].call_args_list] == [1, 3]
    lane["update_connection_request_status"].assert_not_called()


def test_gates_before_the_browser(lane):
    lane["is_invites_held"].return_value = True
    assert "held" in _run()
    lane["skip_browser_lane"].return_value = "skipped"
    assert _run() == "skipped"
    lane["sandbox_dry_run"].return_value = True
    _run()
    assert {c.args[1] for c in lane["update_connection_request_status"].call_args_list} == {
        ConnectionRequestStatus.SENT}
    lane["open"].assert_not_called()


def test_an_open_session_is_used_and_left_open():
    driver = MagicMock(current_url="https://www.linkedin.com/in/sam/")
    with patch(f"{_INV}.get_driver_wait_pair") as opened, patch(f"{_INV}.login_to_linkedin") as login, \
            patch(f"{_INV}._profile_is_first_degree", return_value=True), patch(f"{_INV}.insert_new_log"), \
            patch(f"{_INV}._wait_for_profile_top_card"), patch(f"{_INV}.quit_gracefully") as closed:
        sent, _reason = invites.invite_to_connect_now(1, "https://www.linkedin.com/in/sam/",
                                                      session=(driver, MagicMock()))
    assert sent is False
    for mock in (opened, login, closed):
        mock.assert_not_called()


@pytest.mark.parametrize("batched", [True, False])
def test_the_scan_dispatches_one_batch_per_user_only_with_the_flag(batched):
    sch = "cqc_lem.app.run_scheduler"
    stubs = {
        "_skip_if_throttled": False, "get_approved_connection_requests": [(1, 1), (2, 1), (3, 1)],
        "get_active_user_ids": [1], "skip_browser_lane": None, "is_invites_held": False,
        "get_engagement_preferences": {"max_invites_per_day": 5}, "count_invites_sent_today": 0,
        "remaining_actions": 5, "flag_enabled": batched, "get_orphaned_connection_requests": [],
        "update_connection_request_status": True, "_bounded_jitter": 60,
    }
    with ExitStack() as stack:
        mocks = {n: stack.enter_context(patch(f"{sch}.{n}", return_value=v)) for n, v in stubs.items()}
        single = stack.enter_context(patch(f"{sch}.send_connection_request"))
        batch = stack.enter_context(patch(f"{sch}.send_connection_request_batch"))
        run_scheduler.auto_check_connection_requests.run()
    assert single.apply_async.call_count == (0 if batched else 3)
    assert batch.apply_async.call_count == (1 if batched else 0)
    if batched:
        assert batch.apply_async.call_args.kwargs["kwargs"] == {"user_id": 1}
        mocks["update_connection_request_status"].assert_not_called()
