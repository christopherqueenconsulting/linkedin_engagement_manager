"""review_post_text (issue #2922, Phase 1): the side-effect-free deterministic review tier."""
from unittest.mock import patch

import pytest

from cqc_lem.app import run_content_plan as rcp
from cqc_lem.utilities.ai import slop_lint
from cqc_lem.utilities.ai.content_alignment import score_authenticity

BAD = "We shipped a faster deploy pipeline this week.\n\nRead more at https://example.com/post #ai #llmops 🚀"


def _review(prefs, text=BAD, lead_magnet=None, owner_affiliate=False):
    with patch.object(rcp, "get_engagement_preferences", return_value=prefs), \
            patch.object(rcp, "load_profile_for_user", return_value=None), \
            patch.object(rcp, "get_profile_synthesis", return_value=None), \
            patch.object(rcp, "get_lead_magnet_settings", return_value=lead_magnet or {}), \
            patch.object(rcp, "_fact_anchors", return_value=[]), \
            patch("cqc_lem.utilities.marketing.affiliate.is_affiliate_content",
                  return_value=owner_affiliate) as aff:
        return rcp.review_post_text(7, text), aff


def _gate(report, name):
    return [f for f in report["findings"] if f["gate"] == name]


def test_hashtags_and_emoji_flagged_when_off_even_though_slop_passes():
    report, _ = _review({"use_hashtags": 0, "use_emojis": 0})
    (finding,) = _gate(report, "preference_format")
    assert finding["demoted"] is False
    assert any("#ai" in d and "#llmops" in d for d in finding["details"])
    assert not _gate(report, "ai_slop")


def test_allowed_hashtags_have_no_finding():
    report, _ = _review({"use_hashtags": 1, "use_emojis": 1})
    assert not _gate(report, "preference_format")


def test_too_many_hashtags_flagged_even_when_on():
    text = "A real post about deploys.\n\n#a #b #c #d"
    report, _ = _review({"use_hashtags": 1, "use_emojis": 1}, text=text)
    assert _gate(report, "preference_format")


def test_link_moves_to_first_comment_preview():
    report, _ = _review({"link_in_first_comment": True})
    preview = report["publish_preview"]
    assert preview["first_comment"] == ["https://example.com/post"]
    assert "https://example.com/post" not in preview["body"]
    assert preview["over_limit"] is False


def test_affiliate_is_keyed_on_user_without_a_post_row():
    report, aff = _review({}, owner_affiliate=True)
    assert _gate(report, "affiliate_promo")
    assert aff.call_args.kwargs["user_id"] == 7


def test_promo_artifact_reported_not_applicable_never_passed():
    report, _ = _review({})
    assert report["not_applicable"] == ["promo_artifact: unclassified"]


def test_review_writes_nothing_and_calls_no_llm():
    with patch.object(rcp, "_resolve_user_profile") as resolve, \
            patch.object(rcp, "get_or_create_profile_synthesis") as create, \
            patch.object(rcp, "post_similarity_report") as sim, \
            patch.object(rcp, "get_driver_wait_pair") as driver, \
            patch.object(rcp, "update_db_post_gate_reason") as write:
        _review({"use_hashtags": 0})
    for mocked in (resolve, create, sim, driver, write):
        mocked.assert_not_called()


def test_lint_default_is_unchanged_for_own_pipeline():
    plain = slop_lint.lint_report(BAD, "post", prefs={"use_hashtags": 0})
    assert not any(v["check"] == "preference_format" for v in plain["violations"])
    graded = slop_lint.lint_report(BAD, "post", prefs={"use_hashtags": 0}, check_preferences=True)
    assert any(v["check"] == "preference_format" for v in graded["warnings"])
    assert graded["passes"] is True


def test_preference_format_is_off_on_other_surfaces():
    report = slop_lint.lint_report(BAD, "comment", prefs={"use_hashtags": 0}, check_preferences=True)
    assert not any(v["check"] == "preference_format" for v in report["violations"])


def test_banned_phrase_is_warn_on_post_only_when_asked():
    prefs = {"comment_style": 'No buzzwords (i.e "hits home")'}
    text = "This one really hits home for ops teams."
    assert not slop_lint.lint_report(text, "post", prefs=prefs)["violations"] or not any(
        v["check"] == "preference_banned_phrase"
        for v in slop_lint.lint_report(text, "post", prefs=prefs)["violations"])
    asked = slop_lint.lint_report(text, "post", prefs=prefs, check_preferences=True)
    assert any(v["check"] == "preference_banned_phrase" for v in asked["warnings"])


@pytest.mark.parametrize("reply", ["", "not json at all"])
def test_strict_judge_returns_none_on_bad_reply(reply):
    class _Msg:
        content = reply

    class _Resp:
        choices = [type("C", (), {"message": _Msg})()]

    with patch("cqc_lem.utilities.ai.ai_helper._call_llm", return_value=_Resp()):
        assert score_authenticity("A post.", strict=True) is None
        assert score_authenticity("A post.", strict=False)["score"] == 100


def test_strict_judge_returns_none_on_error_and_empty():
    with patch("cqc_lem.utilities.ai.ai_helper._call_llm", side_effect=RuntimeError("down")):
        assert score_authenticity("A post.", strict=True) is None
        assert score_authenticity("A post.")["score"] == 100
    assert score_authenticity("   ", strict=True) is None
