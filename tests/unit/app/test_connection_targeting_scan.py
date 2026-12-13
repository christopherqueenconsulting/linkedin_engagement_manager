"""Unit tests for the connection-candidate sourcing scan (issue #486)."""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_OUT = "cqc_lem.app.engagement.outreach"
_RS = "cqc_lem.app.run_scheduler"
# `_draft_connect_note` moved down to `utilities/dm_templates.py` (#1154) and took its LLM
# import with it, so the refinement call resolves THERE now.
_DM = "cqc_lem.utilities.dm_templates"

_ENGAGERS = [{"person_name": "Jane Doe",
              "person_profile_url": "https://www.linkedin.com/in/jane-doe",
              "occurred_at": datetime(2026, 7, 25, 9, 0, 0)}]


def _prefs(**over):
    prefs = {"connection_targeting_mode": "suggest", "connection_request_mode": "auto_approve",
             "max_invites_per_day": 10, "min_connection_icp_score": 55,
             "connection_target_authors": [], "focus_topics": ["revenue operations"]}
    prefs.update(over)
    return prefs


def _scan(prefs=None, engagers=None, requested=None, open_reqs=0, sent_today=0, facts=None,
          insert_id=7, max_new=None, adjacent=None, user_id=2, lead_activity=None):
    """Run the scan with every I/O boundary mocked; returns (result, insert_mock).

    Defaults to user 2: user 1 is the brand account, whose targets are always drafts (#2376).
    """
    from cqc_lem.app.engagement import outreach as ra
    patches = {
        "get_engagement_preferences": prefs if prefs is not None else _prefs(),
        "count_invites_sent_today": sent_today,
        "count_open_connection_requests": open_reqs,
        "get_engager_candidates": _ENGAGERS if engagers is None else engagers,
        "get_requested_person_keys": requested or set(),
        "get_profile_facts": facts or {},
        "get_lead_activity": lead_activity or [],
    }
    with patch.multiple(_OUT, **{k: MagicMock(return_value=v) for k, v in patches.items()}), \
         patch(f"{_DM}.get_ai_message_refinement", return_value="Refined note"), \
         patch(f"{_OUT}.enqueue_held") as enqueue, \
         patch(f"{_OUT}.insert_connection_request", return_value=insert_id) as insert, \
         patch(f"{_OUT}._adjacent_author_signals", return_value=adjacent or []), \
         patch(f"{_OUT}.get_current_profile") as profile, \
         patch(f"{_OUT}.quit_gracefully"):
        profile.return_value = (MagicMock(), MagicMock(), "me@x.com",
                               MagicMock(full_name="Me Myself"))
        out = ra.scan_connection_candidates.run(user_id=user_id, max_new=max_new)
        insert.enqueue = enqueue
        return out, insert


class TestScanGating:
    def test_mode_off_does_nothing(self):
        out, insert = _scan(prefs=_prefs(connection_targeting_mode="off"))
        insert.assert_not_called()
        assert "off" in out

    def test_no_budget_left_does_nothing(self):
        out, insert = _scan(sent_today=10)
        insert.assert_not_called()
        assert "budget" in out

    def test_open_targets_consume_the_budget(self):
        # 10 cap - 2 sent - 8 already queued = 0 left: never build a backlog.
        out, insert = _scan(sent_today=2, open_reqs=8)
        insert.assert_not_called()
        assert "budget" in out

    def test_no_candidates_found(self):
        out, insert = _scan(engagers=[])
        insert.assert_not_called()
        assert "No connection candidates" in out

    def test_all_candidates_already_requested(self):
        out, insert = _scan(requested={"in:jane-doe"})
        insert.assert_not_called()
        assert "deduped" in out


class TestEmptyScanIsNotAWarning:
    """Filing nothing is the scan's resting state, so none of its three empty outcomes may warn —
    a daily beat that warns escalates to ERROR and files a defect for working behaviour (#985).
    """

    @pytest.mark.parametrize("kwargs, marker", [
        ({"sent_today": 10}, "no invite budget left"),
        ({"engagers": []}, "nobody has engaged"),
        ({"requested": {"in:jane-doe"}}, "every candidate was already requested"),
    ])
    def test_empty_outcome_logs_debug_not_warning(self, kwargs, marker):
        with patch(f"{_OUT}.log_warning") as warn, patch(f"{_OUT}.log_debug") as debug:
            _out, insert = _scan(**kwargs)
        insert.assert_not_called()
        warn.assert_not_called()
        assert any(marker in str(call.args[0]) for call in debug.call_args_list)


class TestScanFiling:
    def test_files_a_pending_draft_in_suggest_mode(self):
        from cqc_lem.utilities.db import ConnectionRequestStatus
        out, insert = _scan()
        assert insert.call_count == 1
        kwargs = insert.call_args.kwargs
        assert insert.call_args.args == (2, "https://www.linkedin.com/in/jane-doe")
        assert kwargs["status"] == ConnectionRequestStatus.PENDING
        assert kwargs["recipient_name"] == "Jane Doe"
        assert kwargs["source"] == "own_post"
        assert kwargs["message"] == "Refined note"
        assert "engaged with your content" in kwargs["reasons"]
        assert "Filed 1" in out

    def test_auto_queue_mode_follows_connection_request_mode(self):
        from cqc_lem.utilities.db import ConnectionRequestStatus
        _out, insert = _scan(prefs=_prefs(connection_targeting_mode="auto_queue"))
        assert insert.call_args.kwargs["status"] == ConnectionRequestStatus.APPROVED

    def test_the_brand_accounts_targets_are_always_drafts(self):
        """Owner ruling (#2376): brand acquisition targets are drafts, even under auto_queue.

        The owner sends them; the scan still files them, as `pending`.
        """
        from cqc_lem.utilities.db import ConnectionRequestStatus
        with patch("cqc_lem.utilities.brand_account.BRAND_USER_ID", ""):
            out, insert = _scan(prefs=_prefs(connection_targeting_mode="auto_queue"), user_id=1)
        assert insert.call_args.kwargs["status"] == ConnectionRequestStatus.PENDING
        assert "Filed 1" in out

    def test_auto_queue_with_pre_review_still_needs_approval(self):
        from cqc_lem.utilities.db import ConnectionRequestStatus
        _out, insert = _scan(prefs=_prefs(connection_targeting_mode="auto_queue",
                                          connection_request_mode="pre_review"))
        assert insert.call_args.kwargs["status"] == ConnectionRequestStatus.PENDING

    def test_budget_caps_how_many_targets_are_filed(self):
        engagers = [{"person_name": f"P{i}",
                     "person_profile_url": f"https://www.linkedin.com/in/p{i}",
                     "occurred_at": datetime(2026, 7, 25, 9, 0, 0)} for i in range(8)]
        _out, insert = _scan(engagers=engagers, sent_today=8)  # 10 cap - 8 sent = 2
        assert insert.call_count == 2

    def test_explicit_max_new_overrides_the_per_scan_ceiling(self):
        engagers = [{"person_name": f"P{i}",
                     "person_profile_url": f"https://www.linkedin.com/in/p{i}",
                     "occurred_at": datetime(2026, 7, 25, 9, 0, 0)} for i in range(8)]
        _out, insert = _scan(engagers=engagers, max_new=1)
        assert insert.call_count == 1

    def test_per_scan_ceiling_env_falls_back_when_unparseable(self, monkeypatch):
        from cqc_lem.app.engagement import outreach as ra
        monkeypatch.setenv("MAX_NEW_CONNECT_TARGETS_PER_SCAN", "five")
        assert ra._connect_env_int("MAX_NEW_CONNECT_TARGETS_PER_SCAN", 5) == 5
        monkeypatch.setenv("MAX_NEW_CONNECT_TARGETS_PER_SCAN", "3")
        assert ra._connect_env_int("MAX_NEW_CONNECT_TARGETS_PER_SCAN", 5) == 3
        monkeypatch.delenv("MAX_NEW_CONNECT_TARGETS_PER_SCAN")
        assert ra._connect_env_int("MAX_NEW_CONNECT_TARGETS_PER_SCAN", 5) == 5

    def test_failed_insert_is_not_counted(self):
        out, insert = _scan(insert_id=None)
        assert insert.call_count == 1 and "Filed 0" in out

    def test_below_icp_floor_is_skipped(self):
        facts = {"https://www.linkedin.com/in/jane-doe": {"job_title": "intern",
                                                         "industry": "retail"}}
        out, insert = _scan(facts=facts, prefs=_prefs(min_connection_icp_score=90))
        insert.assert_not_called()
        assert "ICP floor" in out

    def test_adjacent_signals_are_included(self):
        from cqc_lem.utilities.connection_targeting import SOURCE_ADJACENT_POST, CandidateSignal
        adjacent = [CandidateSignal(person_name="Guru Fan",
                                    person_profile_url="https://www.linkedin.com/in/guru-fan",
                                    source=SOURCE_ADJACENT_POST, context_author="Guru Gary",
                                    context_url="https://x/feed/update/1",
                                    occurred_at=datetime(2026, 7, 25, 8, 0, 0))]
        _out, insert = _scan(prefs=_prefs(connection_target_authors=["https://x/in/guru-gary"]),
                             engagers=[], adjacent=adjacent)
        assert insert.call_args.kwargs["source"] == "adjacent_post"
        assert "adjacent authors" in insert.call_args.kwargs["reasons"]

    def test_adjacent_session_requests_images(self):
        """Issue #2456: the harvest's pages are fastboot, so images-blocked it read adjacent=0.

        `/recent-activity/*` is #1979's surface and a post permalink is #2020's.
        """
        from cqc_lem.app.engagement import outreach as ra
        with patch.multiple(_OUT, get_engagement_preferences=MagicMock(
                                return_value=_prefs(connection_target_authors=["https://x/in/g"])),
                            count_invites_sent_today=MagicMock(return_value=0),
                            count_open_connection_requests=MagicMock(return_value=0),
                            get_engager_candidates=MagicMock(return_value=[]),
                            _adjacent_author_signals=MagicMock(return_value=[]),
                            quit_gracefully=MagicMock()), \
             patch(f"{_OUT}.get_current_profile") as profile:
            profile.return_value = (MagicMock(), MagicMock(), "me@x.com", MagicMock(full_name="Me"))
            ra.scan_connection_candidates.run(user_id=2)
        assert profile.call_args.kwargs["needs_images"] is True

    def test_adjacent_sourcing_failure_still_files_own_post_engagers(self):
        from cqc_lem.app.engagement import outreach as ra
        with patch(f"{_OUT}.get_engagement_preferences",
                   return_value=_prefs(connection_target_authors=["https://x/in/guru"])), \
             patch(f"{_OUT}.count_invites_sent_today", return_value=0), \
             patch(f"{_OUT}.count_open_connection_requests", return_value=0), \
             patch(f"{_OUT}.get_engager_candidates", return_value=_ENGAGERS), \
             patch(f"{_OUT}.get_requested_person_keys", return_value=set()), \
             patch(f"{_OUT}.get_profile_facts", return_value={}), \
             patch(f"{_DM}.get_ai_message_refinement", return_value="Refined note"), \
             patch(f"{_OUT}.get_current_profile", side_effect=RuntimeError("no session")), \
             patch(f"{_OUT}.insert_connection_request", return_value=7) as insert:
            out = ra.scan_connection_candidates.run(user_id=1)
        assert insert.call_count == 1 and "Filed 1" in out

    def test_proxy_fault_mid_walk_warns_once_and_keeps_own_post_engagers(self):
        # Issue #2993: ERR_PROXY_AUTH_UNSUPPORTED on an author page warned once per author/post.
        from selenium.common.exceptions import WebDriverException

        from cqc_lem.app.engagement import outreach as ra
        proxy =WebDriverException("unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED")
        with patch(f"{_OUT}.get_engagement_preferences",
                   return_value=_prefs(connection_target_authors=["https://x/in/a", "https://x/in/b"])), \
             patch(f"{_OUT}.count_invites_sent_today", return_value=0), \
             patch(f"{_OUT}.count_open_connection_requests", return_value=0), \
             patch(f"{_OUT}.get_engager_candidates", return_value=_ENGAGERS), \
             patch(f"{_OUT}.get_requested_person_keys", return_value=set()), \
             patch(f"{_OUT}.get_profile_facts", return_value={}), \
             patch(f"{_DM}.get_ai_message_refinement", return_value="Refined note"), \
             patch(f"{_OUT}.get_current_profile",
                   return_value=(MagicMock(), MagicMock(), "me@x.com", MagicMock(full_name="Me"))), \
             patch("cqc_lem.utilities.linkedin.scrapper.get_profile_recent_activity",
                   side_effect=proxy) as read, \
             patch(f"{_OUT}.quit_gracefully"), \
             patch(f"{_OUT}.log_warning") as warn, \
             patch(f"{_OUT}.insert_connection_request", return_value=7) as insert:
            out = ra.scan_connection_candidates.run(user_id=1)
        assert read.call_count == 1
        warn.assert_called_once()
        assert insert.call_count == 1 and "Filed 1" in out


class TestConnectNoteDrafting:
    def test_falls_back_to_the_template_when_the_llm_fails(self):
        from cqc_lem.utilities.connection_targeting import CandidateSignal, score_candidate
        from cqc_lem.utilities.dm_templates import _draft_connect_note
        candidate = score_candidate([CandidateSignal(person_name="Jane Doe",
                                                     person_profile_url="https://x/in/jane-doe")],
                                    datetime(2026, 7, 25))
        with patch(f"{_DM}.get_ai_message_refinement", side_effect=RuntimeError("llm down")):
            note = _draft_connect_note(1, candidate, topic="ops")
        assert "Jane" in note and "ops" in note

    def test_blank_refinement_falls_back_to_the_template(self):
        from cqc_lem.utilities.connection_targeting import CandidateSignal, score_candidate
        from cqc_lem.utilities.dm_templates import _draft_connect_note
        candidate = score_candidate([CandidateSignal(person_name="Jane Doe",
                                                     person_profile_url="https://x/in/jane-doe")],
                                    datetime(2026, 7, 25))
        with patch(f"{_DM}.get_ai_message_refinement", return_value="  "):
            assert "Jane" in _draft_connect_note(1, candidate)

    def test_refined_note_is_truncated_to_linkedins_limit(self):
        from cqc_lem.utilities.connection_targeting import CONNECT_NOTE_LIMIT, CandidateSignal, score_candidate
        from cqc_lem.utilities.dm_templates import _draft_connect_note
        candidate = score_candidate([CandidateSignal(person_name="Jane",
                                                     person_profile_url="https://x/in/jane")],
                                    datetime(2026, 7, 25))
        with patch(f"{_DM}.get_ai_message_refinement", return_value="x" * 500):
            assert len(_draft_connect_note(1, candidate)) == CONNECT_NOTE_LIMIT


class TestAdjacentAuthorHarvest:
    def _commenter(self, name="Guru Fan", href="https://www.linkedin.com/in/guru-fan"):
        """A card whose AVATAR anchor comes first — the shape that named nobody until #1091."""
        comment = MagicMock()
        comment.anchors = [{"href": href, "text": "", "aria": ""}]
        if name:
            comment.anchors.append({"href": href, "text": name, "aria": ""})
        return comment

    def _driver(self):
        driver = MagicMock()
        driver.execute_script.side_effect = lambda script, *args: (
            args[0].anchors if args and isinstance(getattr(args[0], "anchors", None), list)
            else None)
        return driver

    def test_harvests_commenters_with_post_context(self):
        from cqc_lem.app.engagement import outreach as ra
        driver = self._driver()
        with patch(f"{_OUT}._comment_items_from_thread", return_value=[self._commenter()]), \
             patch(f"{_OUT}.time.sleep"):
            signals = ra._harvest_post_commenters(driver, "https://x/feed/update/1", "Guru Gary",
                                                  datetime(2026, 7, 25))
        assert len(signals) == 1
        assert signals[0].person_profile_url == "https://www.linkedin.com/in/guru-fan"
        assert signals[0].context_author == "Guru Gary"
        assert signals[0].source == "adjacent_post"

    def test_skips_comments_with_no_author_link(self):
        from cqc_lem.app.engagement import outreach as ra
        broken = MagicMock()
        broken.anchors = []                      # a card carrying no /in/ anchor at all
        nameless = self._commenter(name="")      # avatar anchor only — href, but nobody named
        with patch(f"{_OUT}._comment_items_from_thread", return_value=[broken, nameless]), \
             patch(f"{_OUT}.time.sleep"):
            signals = ra._harvest_post_commenters(self._driver(), "https://x/p", "G",
                                                  datetime(2026, 7, 25))
        assert signals == []

    def test_walks_each_authors_recent_posts_and_drops_ourselves(self):
        from cqc_lem.app.engagement import outreach as ra
        from cqc_lem.utilities.connection_targeting import SOURCE_ADJACENT_POST, CandidateSignal
        harvested = [CandidateSignal(person_name="Me Myself", person_profile_url="https://x/in/me",
                                     source=SOURCE_ADJACENT_POST),
                     CandidateSignal(person_name="Guru Fan", person_profile_url="https://x/in/fan",
                                     source=SOURCE_ADJACENT_POST)]
        with patch("cqc_lem.utilities.linkedin.scrapper.get_profile_recent_activity",
                   return_value=[{"link": "https://x/feed/update/1"},
                                 {"link": "https://x/feed/update/2"},
                                 {"link": "https://x/feed/update/3"}]), \
             patch(f"{_OUT}._harvest_post_commenters", return_value=harvested) as harvest:
            signals = ra._adjacent_author_signals(MagicMock(), 1, ["https://x/in/guru-gary"],
                                                  "Me Myself", datetime(2026, 7, 25))
        assert harvest.call_count == 2  # capped at _MAX_ADJACENT_POSTS_PER_AUTHOR
        assert [s.person_name for s in signals] == ["Guru Fan", "Guru Fan"]

    def test_unreadable_author_and_post_are_skipped(self):
        from cqc_lem.app.engagement import outreach as ra
        with patch("cqc_lem.utilities.linkedin.scrapper.get_profile_recent_activity",
                   side_effect=Exception("profile gone")):
            assert ra._adjacent_author_signals(MagicMock(), 1, ["https://x/in/a"], "Me",
                                               datetime(2026, 7, 25)) == []
        with patch("cqc_lem.utilities.linkedin.scrapper.get_profile_recent_activity",
                   return_value=[{"link": None}, {"link": "https://x/p"}]), \
             patch(f"{_OUT}._harvest_post_commenters", side_effect=Exception("post gone")):
            assert ra._adjacent_author_signals(MagicMock(), 1, ["https://x/in/a"], "Me",
                                               datetime(2026, 7, 25)) == []

    def test_logs_one_count_line_per_author(self):
        """Issue #2456: a zero must say WHICH stage emptied it — the page, or the posts' comments."""
        from cqc_lem.app.engagement import outreach as ra
        from cqc_lem.utilities.connection_targeting import SOURCE_ADJACENT_POST, CandidateSignal
        fan = CandidateSignal(person_name="Fan", person_profile_url="https://x/in/fan",
                              source=SOURCE_ADJACENT_POST)
        activity = {"https://x/in/a": [{"link": "https://x/feed/update/1"}, {"link": None}],
                    "https://x/in/b": []}
        with patch("cqc_lem.utilities.linkedin.scrapper.get_profile_recent_activity",
                   side_effect=lambda _d, url, **_kw: activity[url]), \
             patch(f"{_OUT}._harvest_post_commenters", return_value=[fan]), \
             patch(f"{_OUT}.log_info") as info:
            ra._adjacent_author_signals(MagicMock(), 1, ["https://x/in/a", "https://x/in/b"],
                                        "Me", datetime(2026, 7, 25))
        lines = [str(c.args[0]) for c in info.call_args_list
                 if str(c.args[0]).startswith("Adjacent author harvest")]
        assert lines == [
            "Adjacent author harvest: https://x/in/a activity=2 posts=1 commenters=1",
            "Adjacent author harvest: https://x/in/b activity=0 posts=0 commenters=0",
        ]

    def test_author_display_name_from_slug(self):
        from cqc_lem.app.engagement import outreach as ra
        assert ra._author_display_name("https://www.linkedin.com/in/jane-doe-1a2b3c") == "Jane Doe"
        assert ra._author_display_name("not-a-profile") == ""


class TestSchedulerDispatch:
    def test_dispatches_per_active_user(self):
        from cqc_lem.app import run_scheduler as rs
        with patch(f"{_RS}._skip_if_throttled", return_value=False), \
             patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_OUT}.scan_connection_candidates.apply_async") as dispatch:
            out = rs.auto_scan_connection_candidates()
        assert dispatch.call_count == 2
        assert "2 user(s)" in out

    def test_skips_when_throttled(self):
        from cqc_lem.app import run_scheduler as rs
        with patch(f"{_RS}._skip_if_throttled", return_value=True), \
             patch(f"{_OUT}.scan_connection_candidates.apply_async") as dispatch:
            out = rs.auto_scan_connection_candidates()
        dispatch.assert_not_called()
        assert out == "Automation throttled"

    def test_beat_schedule_includes_the_scan(self):
        from cqc_lem.app.my_celery import app
        entry = app.conf.beat_schedule["scan-connection-candidates"]
        assert entry["task"] == "cqc_lem.app.run_scheduler.auto_scan_connection_candidates"

    def test_scan_runs_on_the_outreach_lane(self):
        from cqc_lem.app.engagement import outreach as ra
        assert ra.scan_connection_candidates.queue == "se_outreach"


class TestCandidateFunnelLine:
    """Every scan past the mode check logs ONE per-stage funnel line at INFO (issue #2101), so the
    stage that empties the set is readable off the production log, where DEBUG is not written.
    """

    def _funnel(self, **scan_kwargs):
        with patch(f"{_OUT}.log_info") as info:
            _scan(**scan_kwargs)
        lines = [c for c in info.call_args_list
                 if str(c.args[0]).startswith("Connection candidate funnel")]
        assert len(lines) == 1
        return lines[0].kwargs

    def test_no_budget_reports_the_budget_stage(self):
        stages = self._funnel(sent_today=10)
        assert (stages["budget"], stages["own_post"], stages["filed"]) == (0, 0, 0)

    def test_no_signals_reports_empty_sources(self):
        stages = self._funnel(engagers=[])
        assert stages["budget"] > 0
        assert (stages["own_post"], stages["adjacent"], stages["ranked"]) == (0, 0, 0)

    def test_deduped_candidates_report_signals_but_no_ranked(self):
        stages = self._funnel(requested={"in:jane-doe"})
        assert (stages["own_post"], stages["ranked"], stages["filed"]) == (1, 0, 0)

    def test_a_filed_candidate_reports_every_stage(self):
        stages = self._funnel(facts={"https://www.linkedin.com/in/jane-doe":
                                     {"headline": "VP revenue operations"}})
        assert stages["own_post"] == 1
        assert stages["ranked"] >= stages["filed"]

    def test_mode_off_logs_no_funnel(self):
        with patch(f"{_OUT}.log_info") as info:
            _scan(prefs=_prefs(connection_targeting_mode="off"))
        assert not any(str(c.args[0]).startswith("Connection candidate funnel")
                       for c in info.call_args_list)


_ICP_DEF = {"segments": [{"id": "ops", "name": "Ops", "role_titles": ["head of operations"]}],
            "exclusions": {}}
_JANE = "https://www.linkedin.com/in/jane-doe"


class TestIcpRubricFlag:
    """Issue #2630: the rubric runs only behind the per-user flag; off is today's behaviour."""

    def test_flag_on_files_rubric_provenance(self):
        facts = {_JANE: {"job_title": "Head of Operations", "company_name": "Initech",
                         "industry": "Software"}}
        _out, insert = _scan(prefs=_prefs(icp_builder_enabled=True, icp_definition=_ICP_DEF,
                                          min_connection_icp_score=0), facts=facts)
        kwargs = insert.call_args.kwargs
        assert kwargs["segment_id"] == "ops"
        assert kwargs["icp_rubric_version"] == "v1"
        assert set(kwargs["icp_components"]) == {"role", "firmographic", "engagement",
                                                  "reachability", "timing"}
        assert kwargs["icp_reason"] and kwargs["icp_score"] is not None

    def test_flag_on_holds_candidate_without_facts(self):
        out, insert = _scan(prefs=_prefs(icp_builder_enabled=True, icp_definition=_ICP_DEF),
                            facts={})
        insert.assert_not_called()
        assert "No new connection candidates" in out

    def test_held_candidate_is_queued_for_scrape(self):
        _out, insert = _scan(prefs=_prefs(icp_builder_enabled=True, icp_definition=_ICP_DEF),
                             facts={})
        insert.enqueue.assert_called_once_with(2, [_JANE])

    def test_recently_touched_candidate_is_neither_filed_nor_queued(self):
        facts = {_JANE: {"job_title": "Head of Operations", "company_name": "Initech"}}
        activity = [{"kind": "dm", "person_profile_url": _JANE}]
        out, insert = _scan(prefs=_prefs(icp_builder_enabled=True, icp_definition=_ICP_DEF,
                                         min_connection_icp_score=0),
                            facts=facts, lead_activity=activity)
        insert.assert_not_called()
        insert.enqueue.assert_not_called()
        assert "No new connection candidates" in out

    def test_flag_off_never_queues(self):
        _out, insert = _scan(prefs=_prefs(icp_builder_enabled=False, icp_definition=_ICP_DEF))
        insert.enqueue.assert_not_called()

    def test_flag_on_without_definition_keeps_legacy_scoring(self):
        _out, insert = _scan(prefs=_prefs(icp_builder_enabled=True, icp_definition=None))
        assert "segment_id" not in insert.call_args.kwargs

    def test_flag_off_ignores_definition(self):
        _out, insert = _scan(prefs=_prefs(icp_builder_enabled=False, icp_definition=_ICP_DEF))
        assert "segment_id" not in insert.call_args.kwargs
