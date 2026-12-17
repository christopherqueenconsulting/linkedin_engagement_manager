"""Unit tests for the DM scheduler task + scanner (issue #306)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from cqc_lem.app.task_outcome import LaneTaskFailed

pytestmark = pytest.mark.unit

_OUT = "cqc_lem.app.engagement.outreach"
_RS = "cqc_lem.app.run_scheduler"


class TestSendScheduledDm:
    def _dm(self, status="approved"):
        return {"id": 3, "user_id": 1, "recipient_profile_url": "https://x/in/jane",
                "message": "hi jane", "status": status}

    def test_sends_and_marks_sent(self):
        from cqc_lem.app.engagement import outreach as ra
        with patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=self._dm()), \
             patch("cqc_lem.utilities.db.count_dms_sent_today", return_value=0), \
             patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 10}), \
             patch(f"{_OUT}.send_dm_now", return_value=True) as send, \
             patch("cqc_lem.utilities.db.update_scheduled_dm_status") as upd:
            out = ra.send_scheduled_dm(3)
        send.assert_called_once_with(1, "https://x/in/jane", "hi jane")
        from cqc_lem.utilities.db import ScheduledDmStatus
        upd.assert_called_once_with(3, ScheduledDmStatus.SENT)
        assert "sent" in out

    def test_failed_send_marks_failed(self):
        from cqc_lem.app.engagement import outreach as ra
        with patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=self._dm()), \
             patch("cqc_lem.utilities.db.count_dms_sent_today", return_value=0), \
             patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 10}), \
             patch(f"{_OUT}.send_dm_now", return_value=False), \
             patch("cqc_lem.utilities.db.update_scheduled_dm_status") as upd, \
             pytest.raises(LaneTaskFailed, match="failed"):
            ra.send_scheduled_dm(3)
        from cqc_lem.utilities.db import ScheduledDmStatus
        upd.assert_called_once_with(3, ScheduledDmStatus.FAILED)

    def test_defers_when_cap_reached(self):
        from cqc_lem.app.engagement import outreach as ra
        with patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=self._dm()), \
             patch("cqc_lem.utilities.db.count_dms_sent_today", return_value=10), \
             patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 10}), \
             patch(f"{_OUT}.send_dm_now") as send, \
             patch("cqc_lem.utilities.db.update_scheduled_dm_status") as upd:
            out = ra.send_scheduled_dm(3)
        send.assert_not_called()  # over cap → never sends
        from cqc_lem.utilities.db import ScheduledDmStatus
        upd.assert_called_once_with(3, ScheduledDmStatus.APPROVED)  # deferred for next scan
        assert "cap" in out.lower()

    def test_dm_three_days_past_its_slot_returns_to_pending_unsent(self):
        # Issue #2103: five approved drafts went out 3-9 days late in one burst. An approval was
        # for a message at a time, so a DM that far past its slot goes back for re-approval.
        from cqc_lem.app.engagement import outreach as ra
        from cqc_lem.utilities.db import ScheduledDmStatus
        dm = dict(self._dm(status="scheduled"),
                  scheduled_time=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3))
        with patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=dm), \
             patch(f"{_OUT}.get_engagement_preferences") as prefs, \
             patch(f"{_OUT}.send_dm_now") as send, \
             patch("cqc_lem.utilities.db.update_scheduled_dm_status") as upd:
            out = ra.send_scheduled_dm(3)
        send.assert_not_called()
        prefs.assert_not_called()
        upd.assert_called_once_with(3, ScheduledDmStatus.PENDING)
        assert "pending" in out

    def test_dm_a_little_past_its_slot_still_sends(self):
        from cqc_lem.app.engagement import outreach as ra
        dm = dict(self._dm(), scheduled_time=datetime.now(timezone.utc) - timedelta(hours=6))
        with patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=dm), \
             patch("cqc_lem.utilities.db.count_dms_sent_today", return_value=0), \
             patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 10}), \
             patch(f"{_OUT}.send_dm_now", return_value=True) as send, \
             patch("cqc_lem.utilities.db.update_scheduled_dm_status"):
            ra.send_scheduled_dm(3)
        send.assert_called_once()

    def test_skips_non_sendable_status(self):
        from cqc_lem.app.engagement import outreach as ra
        with patch("cqc_lem.utilities.db.get_scheduled_dm", return_value=self._dm(status="sent")), \
             patch(f"{_OUT}.send_dm_now") as send:
            out = ra.send_scheduled_dm(3)
        send.assert_not_called()
        assert "not sendable" in out


class TestScheduledDmIsStale:
    def test_naive_slot_is_read_as_utc(self):
        from cqc_lem.app.engagement.outreach import scheduled_dm_is_stale
        now = datetime(2026, 9, 16, 0, 1, tzinfo=timezone.utc)
        assert scheduled_dm_is_stale(datetime(2026, 9, 13, 0, 0), now=now)
        assert not scheduled_dm_is_stale(datetime(2026, 9, 15, 0, 0), now=now)

    def test_no_slot_is_never_stale(self):
        from cqc_lem.app.engagement.outreach import scheduled_dm_is_stale
        assert not scheduled_dm_is_stale(None)


def _recent(minutes_ago: int = 5) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


class TestAutoCheckScheduledDms:
    def test_dispatches_for_active_user(self):
        from cqc_lem.app import run_scheduler as rs
        due = [(3, _recent(), 1)]
        with patch(f"{_RS}.get_due_scheduled_dms", return_value=due), \
             patch(f"{_RS}.get_orphaned_scheduled_dms", return_value=[]), \
             patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.get_user_ids_with_dms_in_flight", return_value=set()), \
             patch(f"{_RS}.update_scheduled_dm_status") as upd, \
             patch(f"{_RS}.send_scheduled_dm_batch") as task:
            out = rs.auto_check_scheduled_dms()
        task.apply_async.assert_called_once()
        assert task.apply_async.call_args.kwargs["kwargs"] == {"user_id": 1, "dm_ids": [3]}
        from cqc_lem.utilities.db import ScheduledDmStatus
        upd.assert_called_once_with(3, ScheduledDmStatus.SCHEDULED)
        assert "Scheduled 1" in out

    def test_skips_inactive_user(self):
        from cqc_lem.app import run_scheduler as rs
        due = [(3, _recent(), 99)]
        with patch(f"{_RS}.get_due_scheduled_dms", return_value=due), \
             patch(f"{_RS}.get_orphaned_scheduled_dms", return_value=[]), \
             patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.get_user_ids_with_dms_in_flight", return_value=set()), \
             patch(f"{_RS}.update_scheduled_dm_status") as upd, \
             patch(f"{_RS}.send_scheduled_dm_batch") as task:
            out = rs.auto_check_scheduled_dms()
        task.apply_async.assert_not_called()
        upd.assert_not_called()
        assert "No DMs" in out

    def test_requeues_orphaned_scheduled_dms(self):
        # A DM stuck in 'scheduled' (send task lost, e.g. container restart) gets re-queued
        # immediately — no eta, no second status flip. Mirrors the orphaned-post recovery.
        from cqc_lem.app import run_scheduler as rs
        orphan = [(7, datetime(2026, 7, 1, 9, tzinfo=timezone.utc), 1)]
        with patch(f"{_RS}.get_due_scheduled_dms", return_value=[]), \
             patch(f"{_RS}.get_orphaned_scheduled_dms", return_value=orphan) as orph, \
             patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.update_scheduled_dm_status") as upd, \
             patch(f"{_RS}.send_scheduled_dm") as task:
            out = rs.auto_check_scheduled_dms()
        orph.assert_called_once_with(lookback_hours=2)
        task.apply_async.assert_called_once_with(kwargs={"dm_id": 7})
        upd.assert_not_called()
        assert "re-queued 1 orphaned" in out

    def _run(self, due, in_flight=frozenset()):
        from cqc_lem.app import run_scheduler as rs
        with patch(f"{_RS}.get_due_scheduled_dms", return_value=due), \
             patch(f"{_RS}.get_orphaned_scheduled_dms", return_value=[]), \
             patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_RS}.get_user_ids_with_dms_in_flight", return_value=set(in_flight)), \
             patch(f"{_RS}.update_scheduled_dm_status") as upd, \
             patch(f"{_RS}.send_scheduled_dm_batch") as task:
            out = rs.auto_check_scheduled_dms()
        batches = {c.kwargs["kwargs"]["user_id"]: c.kwargs["kwargs"]["dm_ids"]
                   for c in task.apply_async.call_args_list}
        return out, batches, upd, task

    def test_one_users_due_dms_share_one_dispatch(self):
        # #3037: one task, one browser session per user rather than one login per message.
        due = [(10, _recent(60), 1), (11, _recent(50), 1), (12, _recent(40), 1)]
        _, batches, _, task = self._run(due)
        assert batches == {1: [10, 11, 12]}
        task.apply_async.assert_called_once()

    def test_each_user_gets_their_own_batch(self):
        due = [(10, _recent(30), 1), (20, _recent(30), 2)]
        _, batches, _, task = self._run(due)
        assert batches == {1: [10], 2: [20]}
        assert task.apply_async.call_count == 2

    def test_batch_eta_is_the_latest_slot_so_no_dm_leaves_early(self):
        slot = datetime.now(timezone.utc) + timedelta(hours=1)
        due = [(10, _recent(), 1), (11, slot, 1)]
        _, _, _, task = self._run(due)
        assert task.apply_async.call_args.kwargs["eta"] == slot

    def test_stale_due_dm_returns_to_pending_and_is_not_dispatched(self):
        from cqc_lem.utilities.db import ScheduledDmStatus
        due = [(10, datetime.now(timezone.utc) - timedelta(days=3), 1), (11, _recent(), 1)]
        out, batches, upd, _ = self._run(due)
        assert batches == {1: [11]}
        upd.assert_any_call(10, ScheduledDmStatus.PENDING)
        assert "returned 1 stale" in out

    def test_user_with_a_batch_in_flight_gets_no_new_dispatch(self):
        due = [(10, _recent(), 1), (20, _recent(), 2)]
        _, batches, upd, _ = self._run(due, in_flight={1})
        assert batches == {2: [20]}
        assert all(c.args[0] != 10 for c in upd.call_args_list)  # left 'approved'

    def test_dms_past_the_batch_cap_stay_approved(self):
        from cqc_lem.app.engagement.outreach import SCHEDULED_DM_BATCH_MAX_COUNT
        due = [(i, _recent(), 1) for i in range(10, 10 + SCHEDULED_DM_BATCH_MAX_COUNT + 3)]
        _, batches, upd, _ = self._run(due)
        assert len(batches[1]) == SCHEDULED_DM_BATCH_MAX_COUNT
        assert {c.args[0] for c in upd.call_args_list} == set(batches[1])

    def test_followup_beat_runs_hourly_not_every_30_minutes(self):
        from cqc_lem.app.my_celery import app
        entry = app.conf.beat_schedule["send-due-dm-followups"]
        assert entry["task"] == "cqc_lem.app.run_scheduler.auto_send_due_followups"
        assert entry["schedule"]._orig_minute == "0"
        assert entry["schedule"]._orig_hour == "*"

    def test_golden_hour_sweep_cadence_is_untouched(self):
        from cqc_lem.app.my_celery import app
        sweeps = [k for k in app.conf.beat_schedule if "golden" in k]
        assert sweeps  # present; this PR does not move them


    def test_reaper_requeues_one_orphan_per_user_per_run(self):
        # Issue #2103: a restart loses a user's whole staggered batch; re-queueing every orphan at
        # once would send it as the burst the stagger exists to prevent. (The orphan path still
        # re-queues the single-DM task: its wire name stays registered, #3037.)
        from cqc_lem.app import run_scheduler as rs
        t = datetime(2026, 9, 1, 9, tzinfo=timezone.utc)
        orphan = [(7, t, 1), (8, t, 1), (9, t, 2)]
        with patch(f"{_RS}.get_due_scheduled_dms", return_value=[]), \
             patch(f"{_RS}.get_orphaned_scheduled_dms", return_value=orphan), \
             patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_RS}.update_scheduled_dm_status"), \
             patch(f"{_RS}.send_scheduled_dm") as task:
            out = rs.auto_check_scheduled_dms()
        requeued = [c.kwargs["kwargs"]["dm_id"] for c in task.apply_async.call_args_list]
        assert requeued == [7, 9]
        assert "re-queued 2 orphaned" in out
