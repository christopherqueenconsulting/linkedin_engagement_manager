"""Fewer LinkedIn browser sessions per account (#3032, phase 1: items 1-3)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_OUT = "cqc_lem.app.engagement.outreach"
_POST = "cqc_lem.app.engagement.posting"
_RS = "cqc_lem.app.run_scheduler"


# --- item 2: jitter clamp ------------------------------------------------------------------

def test_jitter_is_clamped_below_visibility_timeout():
    from cqc_lem.app import run_scheduler as rs
    with patch.object(rs, "dispatch_jitter_seconds", return_value=90 * 60):
        got = rs._bounded_jitter()
    assert got == rs._MAX_JITTER_COUNTDOWN_SECONDS
    assert got <= rs.visibility_timeout - 15 * 60


def test_jitter_below_the_ceiling_is_untouched():
    from cqc_lem.app import run_scheduler as rs
    with patch.object(rs, "dispatch_jitter_seconds", return_value=42):
        assert rs._bounded_jitter() == 42


def test_dispatch_sites_use_the_bounded_helper():
    import inspect

    from cqc_lem.app import run_scheduler as rs
    src = inspect.getsource(rs)
    assert "countdown=dispatch_jitter_seconds()" not in src


# --- item 1: appreciation budget before the browser ----------------------------------------

def test_appreciation_budget_spent_opens_no_browser():
    from cqc_lem.app.engagement import outreach
    with patch(f"{_OUT}.skip_browser_lane", return_value=None), \
         patch(f"{_OUT}._appreciation_dm_budget", return_value=0), \
         patch(f"{_OUT}.get_driver_wait_pair") as drv:
        res = outreach.automate_appreciation_dms_for_user.run(user_id=1)
    drv.assert_not_called()
    assert res["status"] == "no_op" and res["sent"] == 0


# --- item 1: follow-up re-reads only -------------------------------------------------------

def _row(reads, due_at):
    return {"unreadable_reads": reads, "due_at": due_at}


def test_only_backoff_rereads_do_not_justify_a_session():
    from cqc_lem.app.engagement import outreach
    now = datetime.now(timezone.utc)
    rows = [_row(outreach.UNREADABLE_READ_CEILING + 1, now - timedelta(minutes=20))]
    assert outreach._followups_worth_a_session(rows, now) is False


def test_real_work_alongside_rereads_justifies_a_session():
    from cqc_lem.app.engagement import outreach
    now = datetime.now(timezone.utc)
    rows = [_row(outreach.UNREADABLE_READ_CEILING + 1, now), _row(0, now)]
    assert outreach._followups_worth_a_session(rows, now) is True


def test_long_overdue_reread_is_not_starved():
    from cqc_lem.app.engagement import outreach
    now = datetime.now(timezone.utc)
    stale = now - timedelta(hours=outreach.REREAD_FOLD_GRACE_HOURS + 1)
    assert outreach._followups_worth_a_session(
        [_row(outreach.UNREADABLE_READ_CEILING + 1, stale)], now) is True


def test_unknown_due_at_never_skips():
    from cqc_lem.app.engagement import outreach
    assert outreach._followups_worth_a_session(
        [{"unreadable_reads": 9}], datetime.now(timezone.utc)) is True


def test_followup_task_skips_browser_for_rereads_only():
    from cqc_lem.app.engagement import outreach
    now = datetime.now(timezone.utc)
    due = [{"user_id": 1, "profile_url": "u", "unreadable_reads": 9, "due_at": now}]
    with patch(f"{_OUT}.skip_browser_lane", return_value=None), \
         patch(f"{_OUT}.get_due_followups", return_value=due), \
         patch(f"{_OUT}.get_current_profile") as gcp:
        res = outreach.process_user_followups.run(1)
    gcp.assert_not_called()
    assert res.startswith("Skipped")


# --- item 1: profile staleness -------------------------------------------------------------

def test_fresh_profile_cache_opens_no_browser():
    from cqc_lem.app.engagement import posting
    with patch(f"{_POST}.skip_browser_lane", return_value=None), \
         patch(f"{_POST}.get_linked_in_profile_by_user_id", return_value="{}"), \
         patch(f"{_POST}.get_current_profile") as gcp:
        res = posting.update_stale_profile.run(1)
    gcp.assert_not_called()
    assert res == "Profile already fresh"


def test_force_refresh_ignores_the_cache():
    from cqc_lem.app.engagement import posting
    with patch(f"{_POST}.skip_browser_lane", return_value=None), \
         patch(f"{_POST}.get_linked_in_profile_by_user_id", return_value="{}"), \
         patch(f"{_POST}.get_current_profile", side_effect=RuntimeError("x")) as gcp:
        posting.update_stale_profile.run(1, force_refresh=True)
    gcp.assert_called_once()


def test_unreadable_cache_never_suppresses_refresh():
    from cqc_lem.app.engagement import posting
    with patch(f"{_POST}.get_linked_in_profile_by_user_id", side_effect=RuntimeError("db")):
        assert posting._cached_profile_is_fresh(1) is False


# --- item 3: scheduled DM failure is on the record -----------------------------------------

def test_scheduled_dm_failure_logs_at_info():
    from cqc_lem.app.engagement import outreach
    dm = {"user_id": 1, "status": "approved", "scheduled_time": None,
          "recipient_profile_url": "u", "message": "m"}
    with patch(f"{_OUT}.skip_browser_lane", return_value=None), \
         patch(f"{_OUT}.sandbox_dry_run", return_value=False), \
         patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=dm), \
         patch("cqc_lem.utilities.db.count_dms_sent_today", return_value=0), \
         patch("cqc_lem.utilities.db.update_scheduled_dm_status"), \
         patch(f"{_OUT}.get_engagement_preferences", return_value={}), \
         patch(f"{_OUT}.remaining_actions", return_value=5), \
         patch(f"{_OUT}.send_dm_now", return_value=False), \
         patch(f"{_OUT}.log_info", MagicMock()) as info:
        with pytest.raises(Exception):  # a failed send fails the lane task
            outreach.send_scheduled_dm.run(7)
    assert any("failed after login" in str(c) for c in info.call_args_list)
