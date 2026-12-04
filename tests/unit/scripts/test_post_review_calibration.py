"""Pins `scripts/post_review_calibration.py` and its fixtures (issue #2929, Phase 0 of #2923).

What has to hold: a dry run and a deterministic-only run make no LLM call, no DB access and no
browser call; both fixture sets have enough bad and owner-approved items across enough audiences;
the two sets share no text; and no fixture carries a real URL.
"""

import importlib.util
import pathlib
import re
from collections import Counter
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = pathlib.Path("scripts/post_review_calibration.py")
_EXAMPLE_DOMAIN = re.compile(r"(^|\.)(example\.(com|org|net)|invalid|test)$")
_URL = re.compile(r"(https?://|www\.)([^\s/)\]]+)", re.IGNORECASE)
_BARE_DOMAIN = re.compile(r"\b[\w-]+\.(com|org|net|io|co|ai)\b", re.IGNORECASE)


@pytest.fixture(scope="module")
def cal():
    spec = importlib.util.spec_from_file_location("post_review_calibration", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def posts(cal):
    return cal.load_all()


def test_each_set_has_enough_bad_and_approved_items(cal, posts):
    for set_name in cal.FIXTURE_FILES:
        in_set = [p for p in posts if p["set"] == set_name]
        bad = Counter(p["failure_type"] for p in in_set if p["label"] == "bad")
        approved = [p for p in in_set if p["label"] == "owner-approved"]
        assert sum(bad.values()) >= 6
        assert all(bad[t] >= 2 for t in cal.FAILURE_TYPES), bad
        assert len(approved) >= 6
        assert len({p["account"]["audience_type"] for p in in_set}) >= 3


def test_sets_share_no_post_text_and_ids_are_unique(cal, posts):
    texts = [p["post"] for p in posts]
    assert len(set(texts)) == len(texts)
    assert len({p["id"] for p in posts}) == len(posts)
    by_set = {s: {p["post"] for p in posts if p["set"] == s} for s in cal.FIXTURE_FILES}
    assert not (by_set["calibration"] & by_set["held-out"])


def test_fixtures_carry_account_context_and_no_real_urls(posts):
    for p in posts:
        acct = p["account"]
        for key in ("prefs", "icp", "goals", "tone", "audience_mix"):
            assert acct.get(key), (p["id"], key)
        for _, host in _URL.findall(p["post"]):
            assert _EXAMPLE_DOMAIN.search(host.lower()), (p["id"], host)
        assert not _BARE_DOMAIN.search(p["post"]), p["id"]
        assert "@" not in p["post"]


def test_unknown_account_is_rejected(cal, tmp_path):
    f = tmp_path / "x.jsonl"
    f.write_text('{"kind": "post", "id": "p", "account": "nope", "post": "t"}\n')
    with pytest.raises(ValueError):
        cal.load_fixtures(f)


def test_dry_run_lists_every_fixture_without_any_call(cal, posts, capsys):
    with patch("cqc_lem.utilities.ai.content_alignment.score_authenticity") as judge, \
            patch("cqc_lem.app.run_content_plan.evaluate_post_gates") as gates:
        assert cal.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert all(p["id"] in out for p in posts)
    judge.assert_not_called()
    gates.assert_not_called()


def test_deterministic_only_prints_every_fixture_with_no_llm_call(
        cal, posts, capsys, mock_database_connection, mock_selenium_driver):
    with patch("cqc_lem.utilities.ai.ai_helper._call_llm") as llm:
        assert cal.main(["--deterministic-only"]) == 0
    out = capsys.readouterr().out
    assert all(p["id"] in out for p in posts)
    assert "Summary" in out
    llm.assert_not_called()
    mock_database_connection["connection"].cursor.assert_not_called()
    mock_database_connection["cursor"].execute.assert_not_called()
    mock_selenium_driver.assert_not_called()


def test_hashtag_violation_fires_the_preference_check(cal, posts):
    post = next(p for p in posts if p["id"] == "cal-bad-pref-01")
    row = cal.review_fixture(post, deterministic_only=True)
    assert "preference_format" in row["fired"]
    assert row["authenticity"] is None


def test_judge_is_called_strict_and_score_is_reported(cal, posts):
    judge = MagicMock(return_value={"score": 93, "reasons": [], "flagged": False})
    row = cal.review_fixture(posts[0], deterministic_only=False, judge=judge)
    assert row["authenticity"] == 93
    assert judge.call_args.kwargs["strict"] is True


def test_unreadable_judge_is_none_not_a_score(cal, posts):
    row = cal.review_fixture(posts[0], deterministic_only=False, judge=MagicMock(return_value=None))
    assert row["authenticity"] is None


def test_summary_groups_by_set_and_failure_type(cal):
    rows = [
        {"id": "a", "set": "calibration", "label": "bad", "failure_type": "off_icp",
         "fired": [], "authenticity": 92, "dwell": 70.0},
        {"id": "b", "set": "calibration", "label": "owner-approved", "failure_type": "none",
         "fired": ["x"], "authenticity": None, "dwell": 80.0},
    ]
    text = cal.summarize(rows)
    assert "calibration / bad / off_icp" in text
    assert "calibration / owner-approved" in text
    assert "mean_auth=92.0" in text
    assert "mean_auth=-" in text
    assert "a" in cal.format_table(rows)
