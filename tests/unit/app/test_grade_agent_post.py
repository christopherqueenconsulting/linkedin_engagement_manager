"""grade_agent_post (issue #2927, Phase 2): grade-on-save for a post an MCP agent stored."""
import hashlib
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.app import run_content_plan as rcp
from cqc_lem.api.mcp.limits import KillState, LimitsUnavailable
from cqc_lem.utilities.ai_spend_cap import DailyAICapReached

BAD = ("We shipped a faster deploy pipeline this week.\n\n"
       "Read more at https://example.com/post #ai #llmops 🚀")
PREFS = {"use_hashtags": 0, "use_emojis": 0, "link_in_first_comment": True}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _row(content: str = BAD, status: str = "pending", created_via: str = "mcp") -> dict:
    return {"id": 5, "content": content, "post_type": "text", "status": status,
            "created_via": created_via}


def _run(*, row=None, sha=None, judge=None, claim=True, cap_raises=False, persisted=True, flag=True, killed=False, recent=None,
         similar=False):
    """Run the grade with every collaborator stubbed; returns (result, mocks)."""
    row = row if row is not None else _row()
    sha = sha if sha is not None else _sha(row["content"])
    judge = judge if judge is not None else MagicMock(return_value={"score": 88, "reasons": []})
    reset = datetime(2026, 12, 5, tzinfo=timezone.utc)
    enforce = MagicMock(side_effect=DailyAICapReached(7, 1.0, 0.5, reset) if cap_raises else None)
    mocks = {"judge": judge, "persist": MagicMock(return_value=persisted), "enforce": enforce,
             "claim": MagicMock(return_value=claim) if not isinstance(claim, Exception)
             else MagicMock(side_effect=claim),
             "status": MagicMock(), "similarity": MagicMock(return_value={
                 "too_similar": similar, "score": 0.97, "threshold": 0.8, "match": "x",
                 "measure": "embedding"})}
    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch.object(rcp, "_agent_post", return_value=(7, row)))
        enter(patch("cqc_lem.utilities.flags.flag_enabled", return_value=flag))
        enter(patch("cqc_lem.api.mcp.limits.kill_env_set", return_value=killed))
        enter(patch("cqc_lem.api.mcp.limits.read_kill_key", return_value=KillState.OFF))
        enter(patch.object(rcp, "get_engagement_preferences", return_value=PREFS))
        enter(patch.object(rcp, "load_profile_for_user", return_value=None))
        enter(patch.object(rcp, "get_profile_synthesis", return_value=None))
        enter(patch.object(rcp, "get_lead_magnet_settings", return_value={}))
        enter(patch.object(rcp, "_fact_anchors", return_value=[]))
        enter(patch("cqc_lem.utilities.marketing.affiliate.is_affiliate_content",
                    return_value=False))
        enter(patch.object(rcp, "get_recent_post_texts", return_value=recent or []))
        enter(patch.object(rcp, "post_similarity_report", mocks["similarity"]))
        enter(patch.object(rcp, "score_authenticity", mocks["judge"]))
        enter(patch("cqc_lem.utilities.ai_spend_cap.enforce", mocks["enforce"]))
        enter(patch("cqc_lem.api.mcp.spend.claim_spend", mocks["claim"]))
        enter(patch("cqc_lem.utilities.db.persist_agent_post_grade", mocks["persist"]))
        enter(patch.object(rcp, "update_db_post_status", mocks["status"]))
        result = rcp.grade_agent_post(5, sha)
    return result, mocks


def _gates(result, name):
    return [f for f in result["findings"] if f["gate"] == name]


def test_full_grade_records_scores_and_the_preference_finding():
    result, m = _run()
    assert result["authenticity_score"] == 88 and result["dwell_score"] is not None
    assert _gates(result, "preference_format")
    assert not _gates(result, "unscored")
    args = m["persist"].call_args.args
    assert args[:3] == (5, 7, _sha(BAD)) and args[4] == 88 and args[5] == result["dwell_score"]
    m["status"].assert_not_called()


def test_a_failed_judge_leaves_the_score_null_and_says_unscored():
    result, m = _run(judge=MagicMock(return_value=None))
    assert result["authenticity_score"] is None
    (finding,) = _gates(result, "unscored")
    assert finding["demoted"] is False and "unscored" in finding["details"]
    assert m["persist"].call_args.args[4] is None
    assert m["judge"].call_args.kwargs["strict"] is True


def test_a_low_score_adds_a_holding_authenticity_finding_but_never_a_status_write():
    result, m = _run(judge=MagicMock(return_value={"score": 12, "reasons": ["generic"]}))
    assert _gates(result, "authenticity")[0]["demoted"] is True
    m["status"].assert_not_called()


def test_similarity_finding_joins_when_the_draft_repeats_a_recent_post():
    result, _ = _run(recent=["an earlier post"], similar=True)
    assert _gates(result, "similarity")


def test_content_changed_since_enqueue_grades_nothing():
    result, m = _run(sha=_sha("an older body"))
    assert result is None
    m["persist"].assert_not_called()
    m["judge"].assert_not_called()


def test_a_post_that_left_pending_is_not_graded():
    result, m = _run(row=_row(status="approved"))
    assert result is None and not m["persist"].called


def test_a_person_s_own_post_is_not_graded():
    result, m = _run(row=_row(created_via=None))
    assert result is None and not m["persist"].called


def test_flag_off_at_run_time_grades_nothing():
    result, m = _run(flag=False)
    assert result is None and not m["persist"].called


def test_an_edit_during_the_grade_makes_the_guarded_write_a_no_op():
    result, m = _run(persisted=False)
    assert result is None
    m["persist"].assert_called_once()


def test_over_the_review_sub_cap_saves_deterministic_findings_and_spends_no_llm():
    result, m = _run(claim=False)
    m["judge"].assert_not_called()
    m["similarity"].assert_not_called()
    assert _gates(result, "preference_format") and _gates(result, "unscored")
    assert result["authenticity_score"] is None


def test_an_unreadable_sub_cap_spends_nothing():
    result, m = _run(claim=LimitsUnavailable())
    m["judge"].assert_not_called()
    assert _gates(result, "unscored")


def test_the_daily_ai_cap_stops_the_llm_tier_before_the_sub_cap_is_claimed():
    result, m = _run(cap_raises=True)
    m["claim"].assert_not_called()
    m["judge"].assert_not_called()
    assert _gates(result, "unscored")


def test_the_kill_switch_stops_the_llm_tier_only():
    result, m = _run(killed=True)
    m["judge"].assert_not_called()
    assert _gates(result, "preference_format") and _gates(result, "unscored")


def test_the_task_wrapper_delegates():
    with patch.object(rcp, "grade_agent_post", return_value={"ok": 1}) as run:
        assert rcp.grade_agent_post_task.run(5, "abc") == {"ok": 1}
    run.assert_called_once_with(5, "abc")


# --- the provenance consumers ---------------------------------------------------------------


@pytest.mark.parametrize("created_via,expected", [("mcp", False), (None, True)])
def test_an_agent_created_post_is_never_auto_approved(created_via, expected):
    """Even with auto_schedule on and every gate passing — the Rescore path shares this helper."""
    with patch("cqc_lem.utilities.db.get_post_created_via", return_value=created_via), \
            patch.object(rcp, "_curated_post_needs_review", return_value=False), \
            patch.object(rcp, "get_post_ever_gate_demoted", return_value=False):
        assert rcp._may_auto_approve(7, 5, True, []) is expected


def test_unreadable_provenance_holds_the_post():
    from cqc_lem.utilities.db import OwnershipUnprovable

    with patch("cqc_lem.utilities.db.get_post_created_via", side_effect=OwnershipUnprovable("x")):
        assert rcp._may_auto_approve(7, 5, True, []) is False


def test_a_human_rescore_of_an_agent_post_writes_no_approved_status():
    db = "cqc_lem.utilities.db."
    stubs = [
        (db + "get_post_created_via", "mcp"), (db + "get_post_status", "pending"),
        (db + "get_post_type", "text"), (db + "get_post_user_id", 7),
        (db + "get_post_video_url", None),
    ]
    own = {"_curated_post_needs_review": False, "get_post_ever_gate_demoted": False,
           "get_post_content": "A fine post.", "_engagement_prefs_for_gates": ({}, True),
           "load_profile_for_user": None, "get_or_create_profile_synthesis": None,
           "get_post_authenticity_score": 95, "_post_archetype_or_none": None,
           "evaluate_post_gates": [], "get_recent_post_texts": [], "_fact_anchors_for": [],
           "_cta_keyword_for": None, "_post_material_sources": [],
           "_recorded_unbacked_specifics": [], "_post_content_mix": None,
           "get_user_preferences": {"auto_schedule_posts": True}}
    with ExitStack() as stack:
        for target, value in stubs:
            stack.enter_context(patch(target, return_value=value))
        for name, value in own.items():
            stack.enter_context(patch.object(rcp, name, return_value=value))
        for name in ("_score_and_persist_authenticity", "_persist_gate_findings"):
            stack.enter_context(patch.object(rcp, name))
        write = stack.enter_context(patch.object(rcp, "update_db_post_status"))
        result = rcp.rescore_post(5)
    write.assert_not_called()
    assert result["status"] == "pending"
