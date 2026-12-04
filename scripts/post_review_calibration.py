"""Calibrate the post review engine on synthetic fixtures (issue #2929, Phase 0 of #2923).

Runs every fixture post through the SAME checks the MCP post review uses: `evaluate_post_gates`
(with the preference check on), the POST authenticity judge (`score_authenticity(strict=True)`),
and `dwell_report`, then prints one table plus a summary per set and per failure type.

The point is the gap: the bad fixtures (a broken hashtag/emoji preference, copy framed for an AI
reader, an off-ICP topic) are expected to slip past the judge, which is what the Phase 3 fit judge
must close. Its threshold is fixed on the calibration set and measured on the held-out set.

No DB write and no browser call: the gates run with no post id and no user id, so nothing is read
or stored. The judge goes through the LiteLLM proxy (`AttributedOpenAI`, `LITELLM_MASTER_KEY`
falling back to `OPENAI_API_KEY`, `LITELLM_BASE_URL`).

    poetry run python scripts/post_review_calibration.py
    poetry run python scripts/post_review_calibration.py --deterministic-only
    poetry run python scripts/post_review_calibration.py --dry-run
"""

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Callable, Optional

# Operator CLI: keep its output out of production error tracking (see `logger.telemetry_muted`).
os.environ.setdefault("LEM_TELEMETRY_MUTED", "1")

ROOT = Path(__file__).resolve().parent.parent
RUBRICS = ROOT / "tests" / "benchmarks" / "prompts" / "rubrics"
FIXTURE_FILES: dict[str, Path] = {
    "calibration": RUBRICS / "post_review.calibration_set.jsonl",
    "held-out": RUBRICS / "post_review.held_out_set.jsonl",
}
FAILURE_TYPES = ("preference_violation", "ai_reader_framing", "off_icp")


def load_fixtures(path: Path) -> list[dict]:
    """Read one fixture file into posts, each with its account context attached.

    Args:
        path: A JSONL file holding `account` records and `post` records that name one.

    Returns:
        The post records, each carrying an `account` dict (preferences, ICP, goals, tone, mix).

    Raises:
        ValueError: A post names an account the file does not define.
    """
    accounts: dict[str, dict] = {}
    posts: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("kind") == "account":
            accounts[record["id"]] = record
        elif record.get("kind") == "post":
            posts.append(record)
    for post in posts:
        if post["account"] not in accounts:
            raise ValueError(f"{post['id']} names unknown account {post['account']}")
        post["account"] = accounts[post["account"]]
    return posts


def load_all() -> list[dict]:
    """Every fixture post from both sets, each tagged with its `set` name."""
    out: list[dict] = []
    for set_name, path in FIXTURE_FILES.items():
        for post in load_fixtures(path):
            post["set"] = set_name
            out.append(post)
    return out


def review_fixture(post: dict, deterministic_only: bool,
                   gates: Optional[Callable] = None, judge: Optional[Callable] = None,
                   dwell: Optional[Callable] = None) -> dict:
    """Run the existing checks over one fixture and return a flat result row.

    Args:
        post: A fixture post with its `account` attached.
        deterministic_only: Skip the LLM judge.
        gates: Override for `evaluate_post_gates` (tests).
        judge: Override for `score_authenticity` (tests).
        dwell: Override for `dwell_report` (tests).

    Returns:
        A row with `fired` (gate names), `authenticity` (int or None) and `dwell` (score).
    """
    if gates is None:
        from cqc_lem.app.run_content_plan import evaluate_post_gates as gates
    if dwell is None:
        from cqc_lem.utilities.ai.content_framework import dwell_report as dwell
    prefs = dict(post["account"].get("prefs") or {})
    text = post["post"]
    findings = gates(None, text, "text", None, engagement_prefs=prefs, preference_findings=True)
    authenticity = None
    if not deterministic_only:
        if judge is None:
            from cqc_lem.utilities.ai.content_alignment import score_authenticity as judge
        result = judge(text, profile=None, profile_synthesis=None, prefs=prefs, strict=True)
        authenticity = result["score"] if result else None
    return {
        "id": post["id"], "set": post["set"], "label": post["label"],
        "failure_type": post["failure_type"],
        "fired": [f["gate"] for f in findings],
        "authenticity": authenticity,
        "dwell": dwell(text)["score"],
    }


def format_table(rows: list[dict]) -> str:
    """One aligned table: fixture id, set, label, checks fired, authenticity, dwell."""
    header = ("fixture", "set", "label", "fired", "authenticity", "dwell")
    body = [(r["id"], r["set"], r["label"], ",".join(r["fired"]) or "-",
             "-" if r["authenticity"] is None else str(r["authenticity"]),
             f"{r['dwell']:g}") for r in rows]
    widths = [max(len(str(line[i])) for line in [header, *body]) for i in range(len(header))]
    return "\n".join("  ".join(str(c).ljust(w) for c, w in zip(line, widths))
                     for line in [header, *body])


def summarize(rows: list[dict]) -> str:
    """Per-set and per-failure-type counts: how many posts, how many any check fired on, and the
    mean authenticity and dwell reading.
    """
    def line(name: str, group: list[dict]) -> str:
        fired = sum(1 for r in group if r["fired"])
        scored = [r["authenticity"] for r in group if r["authenticity"] is not None]
        auth = f"{sum(scored) / len(scored):.1f}" if scored else "-"
        dwell = sum(r["dwell"] for r in group) / len(group)
        return f"{name:<44} n={len(group):<3} check_fired={fired:<3} mean_auth={auth:<6} mean_dwell={dwell:.1f}"

    out = ["", "Summary"]
    by_set: dict = defaultdict(list)
    by_type: dict = defaultdict(list)
    for r in rows:
        by_set[(r["set"], r["label"])].append(r)
        if r["label"] == "bad":
            by_type[(r["set"], r["failure_type"])].append(r)
    for key in sorted(by_set):
        out.append(line(f"{key[0]} / {key[1]}", by_set[key]))
    for key in sorted(by_type):
        out.append(line(f"{key[0]} / bad / {key[1]}", by_type[key]))
    return "\n".join(out)


def dry_run_plan(posts: list[dict], deterministic_only: bool) -> str:
    """What a real run would do, with zero checks executed."""
    steps = "evaluate_post_gates + dwell_report" + ("" if deterministic_only
                                                    else " + score_authenticity (LLM judge)")
    lines = [f"DRY RUN: {len(posts)} fixtures, {steps}. No LLM call, no DB, no browser."]
    lines += [f"  {p['set']:<12} {p['label']:<14} {p['failure_type']:<21} {p['id']}" for p in posts]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point; returns the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="list the fixtures and the plan; make no LLM call")
    parser.add_argument("--deterministic-only", action="store_true",
                        help="skip the authenticity judge (no LLM call)")
    args = parser.parse_args(argv)

    posts = load_all()
    if args.dry_run:
        print(dry_run_plan(posts, args.deterministic_only))
        return 0
    rows = [review_fixture(p, args.deterministic_only) for p in posts]
    print(format_table(rows))
    print(summarize(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
