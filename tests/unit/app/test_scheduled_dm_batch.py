"""#3037: several due scheduled DMs share ONE browser session."""
from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.app.engagement import outreach
from cqc_lem.utilities.db import ScheduledDmStatus
from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited

pytestmark = pytest.mark.unit

_OUT = "cqc_lem.app.engagement.outreach"


def _item(i):
    return {"dm_id": i, "profile_url": f"https://www.linkedin.com/in/p{i}/", "message": f"hello {i}"}


class _Session:
    """Patches everything send_dms_in_one_session touches; `attempts` is the per-DM result queue."""

    def __init__(self, attempts, gap=1, clock=None):
        self.attempts = list(attempts)
        self.gap = gap
        self.clock = clock

    def __enter__(self):
        self.patches = {
            "pair": patch(f"{_OUT}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())),
            "creds": patch(f"{_OUT}.get_user_password_pair_by_id", return_value=("e", "p")),
            "login": patch(f"{_OUT}.login_to_linkedin"),
            "attempt": patch(f"{_OUT}._attempt_dm_in_session", side_effect=self.attempts),
            "record": patch(f"{_OUT}._record_dm_attempt"),
            "quit": patch(f"{_OUT}.quit_gracefully"),
            "gap": patch(f"{_OUT}.dm_send_gap_seconds", return_value=self.gap),
            "sleep": patch(f"{_OUT}.time.sleep"),
            "refuse": patch(f"{_OUT}.outbound_refusal_reason", return_value=None),
        }
        self.m = {k: p.start() for k, p in self.patches.items()}
        return self

    def __exit__(self, *exc):
        for p in self.patches.values():
            p.stop()


class TestSendDmsInOneSession:
    def test_one_session_and_one_login_for_every_dm(self):
        with _Session([True, True, False]) as s:
            out = outreach.send_dms_in_one_session(1, [_item(1), _item(2), _item(3)], 3600)
        assert out == {1: True, 2: True, 3: False}
        s.m["pair"].assert_called_once()
        s.m["login"].assert_called_once()
        s.m["quit"].assert_called_once()
        assert s.m["record"].call_count == 3

    def test_gap_between_dms_is_the_seeded_draw_of_the_previous_dm(self):
        with _Session([True, True], gap=7) as s:
            outreach.send_dms_in_one_session(1, [_item(1), _item(2)], 3600)
        s.m["gap"].assert_called_once_with(1, 1)

    def test_duration_cap_stops_the_batch_and_leaves_the_rest_unreached(self):
        import itertools
        ticks = itertools.count(0, 1000)  # the fake clock advances 1000s per reading
        with _Session([True, True, True], gap=1000) as s, \
             patch(f"{_OUT}.time.monotonic", side_effect=lambda: next(ticks)):
            out = outreach.send_dms_in_one_session(1, [_item(1), _item(2), _item(3)], 2500)
        # DM 2: 1000 elapsed + 1000 gap fits; DM 3: 2000 + 1000 > 2500 does not.
        assert out == {1: True, 2: True}
        s.m["quit"].assert_called_once()

    def test_mid_batch_rate_limit_stops_without_marking_the_unreached(self):
        with _Session([True, LinkedInRateLimited("429"), True]) as s:
            out = outreach.send_dms_in_one_session(1, [_item(1), _item(2), _item(3)], 3600)
        assert out == {1: True}
        assert s.m["record"].call_count == 1
        s.m["quit"].assert_called_once()

    def test_a_failed_attempt_is_recorded_failed_and_the_batch_continues(self):
        with _Session([RuntimeError("boom"), True]) as s:
            out = outreach.send_dms_in_one_session(1, [_item(1), _item(2)], 3600)
        assert out == {1: False, 2: True}
        assert s.m["record"].call_count == 2

    def test_a_tab_crash_ends_the_batch(self):
        with _Session([RuntimeError("tab crashed"), True]) as s, \
             patch(f"{_OUT}.note_tab_crash", return_value=True):
            out = outreach.send_dms_in_one_session(1, [_item(1), _item(2)], 3600)
        assert out == {1: False}

    def test_login_failure_fails_every_row_so_it_is_not_retried_each_scan(self):
        with _Session([True]) as s:
            s.m["login"].side_effect = RuntimeError("login")
            out = outreach.send_dms_in_one_session(1, [_item(1), _item(2)], 3600)
        assert out == {1: False, 2: False}
        s.m["quit"].assert_called_once()

    def test_login_rate_limit_leaves_rows_unreached(self):
        with _Session([True]) as s:
            s.m["login"].side_effect = LinkedInRateLimited("429")
            out = outreach.send_dms_in_one_session(1, [_item(1)], 3600)
        assert out == {}

    def test_refused_body_fails_without_opening_a_browser(self):
        with _Session([]) as s:
            s.m["refuse"].return_value = "placeholder"
            out = outreach.send_dms_in_one_session(1, [_item(1)], 3600)
        assert out == {1: False}
        s.m["pair"].assert_not_called()

    def test_breaker_before_the_browser_propagates(self):
        with _Session([]) as s:
            s.m["pair"].side_effect = LinkedInRateLimited("429")
            with pytest.raises(LinkedInRateLimited):
                outreach.send_dms_in_one_session(1, [_item(1)], 3600)


def _row(i, source=None, status="approved"):
    return {"status": status, "user_id": 1, "scheduled_time": None, "source": source,
            "recipient_profile_url": f"https://www.linkedin.com/in/p{i}/", "message": f"m{i}",
            "recipient_name": "N"}


class TestSendScheduledDmBatchTask:
    def _run(self, rows, outcomes=None, budget=10, sandbox=False, skip=None, raises=None,
             ids=None):
        ids = ids if ids is not None else list(rows)
        with patch("cqc_lem.utilities.db.get_scheduled_dm", side_effect=lambda i: rows.get(i)), \
             patch("cqc_lem.utilities.db.update_scheduled_dm_status") as upd, \
             patch("cqc_lem.utilities.db.count_dms_sent_today", return_value=0), \
             patch(f"{_OUT}.sandbox_dry_run", return_value=sandbox), \
             patch(f"{_OUT}.skip_browser_lane", return_value=skip), \
             patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 10}), \
             patch(f"{_OUT}.remaining_actions", return_value=budget), \
             patch(f"{_OUT}.send_dms_in_one_session", side_effect=raises,
                   return_value=outcomes) as send, \
             patch(f"{_OUT}.enqueue_next_followup") as ladder:
            out = outreach.send_scheduled_dm_batch.run(user_id=1, dm_ids=ids)
        return out, upd, send, ladder

    def test_reached_rows_become_sent_or_failed_and_unreached_return_to_approved(self):
        rows = {1: _row(1), 2: _row(2), 3: _row(3)}
        _, upd, send, _ = self._run(rows, outcomes={1: True, 2: False})
        send.assert_called_once()
        calls = {c.args[0]: c.args[1] for c in upd.call_args_list}
        assert calls == {1: ScheduledDmStatus.SENT, 2: ScheduledDmStatus.FAILED,
                         3: ScheduledDmStatus.APPROVED}

    def test_daily_cap_defers_the_overflow_without_sending_it(self):
        rows = {1: _row(1), 2: _row(2)}
        _, upd, send, _ = self._run(rows, outcomes={1: True}, budget=1)
        assert [i["dm_id"] for i in send.call_args.args[1]] == [1]
        assert {c.args[0]: c.args[1] for c in upd.call_args_list}[2] == ScheduledDmStatus.APPROVED

    def test_no_budget_opens_no_session(self):
        _, _, send, _ = self._run({1: _row(1)}, budget=0)
        send.assert_not_called()

    def test_count_cap(self):
        rows = {i: _row(i) for i in range(1, outreach.SCHEDULED_DM_BATCH_MAX_COUNT + 3)}
        _, _, send, _ = self._run(rows, outcomes={})
        assert len(send.call_args.args[1]) == outreach.SCHEDULED_DM_BATCH_MAX_COUNT

    def test_throttle_before_browser_defers_every_row(self):
        rows = {1: _row(1), 2: _row(2)}
        _, upd, _, _ = self._run(rows, raises=LinkedInRateLimited("429"))
        assert {c.args[1] for c in upd.call_args_list} == {ScheduledDmStatus.APPROVED}

    def test_rows_not_sendable_are_skipped_and_stale_go_pending(self):
        rows = {1: _row(1, status="canceled"), 2: _row(2)}
        rows[2]["user_id"] = 99
        out, upd, send, _ = self._run(rows)
        send.assert_not_called()
        upd.assert_not_called()

    def test_viewer_sourced_row_starts_its_ladder_only_when_landed(self):
        rows = {1: _row(1, source=outreach.SCHEDULED_DM_SOURCE_PROFILE_VIEWER),
                2: _row(2, source=outreach.SCHEDULED_DM_SOURCE_PROFILE_VIEWER)}
        _, _, _, ladder = self._run(rows, outcomes={1: True, 2: False})
        ladder.assert_called_once()

    def test_sandbox_completes_rows_without_a_session(self):
        rows = {1: _row(1)}
        _, upd, send, _ = self._run(rows, sandbox=True)
        send.assert_not_called()
        upd.assert_called_once_with(1, ScheduledDmStatus.SENT)

    def test_suggest_only_account_gets_no_session(self):
        _, _, send, _ = self._run({1: _row(1)}, skip="skipped")
        send.assert_not_called()

    def test_batch_bounds_sit_under_the_task_limits(self):
        from cqc_lem.app.celeryconfig import task_soft_time_limit, task_time_limit
        assert outreach.SCHEDULED_DM_BATCH_MAX_SECONDS < task_soft_time_limit < task_time_limit
