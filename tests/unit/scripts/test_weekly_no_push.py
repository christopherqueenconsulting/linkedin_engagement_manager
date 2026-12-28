"""LEM_NO_PUSH=1 stops the weekly checks pushing a branch or opening a PR.

The two scripts shell out to docker, so the guard order is checked statically and `open_pr` is run
on its own against a scratch repo.
"""

import os
import pathlib
import subprocess

import pytest

pytestmark = pytest.mark.unit

_SCRIPTS = pathlib.Path(__file__).resolve().parents[3] / "scripts"


@pytest.mark.parametrize("name", ["weekly_model_check.sh", "weekly_linkedin_version_check.sh"])
def test_no_push_guard_precedes_push_and_pr(name: str) -> None:
    """The LEM_NO_PUSH exit sits before the first push and the first PR create."""
    text = (_SCRIPTS / name).read_text()
    guard = text.index('"${LEM_NO_PUSH:-}" = "1"')
    assert guard < text.index("git push")
    assert guard < text.index("gh pr create")
    assert "git format-patch" in text


def _open_pr(name: str, tmp_path: pathlib.Path, mutate: str, state_dir: pathlib.Path,
             break_fetch: bool = False) -> str:
    """Run the script's own `open_pr` under LEM_NO_PUSH=1 against a scratch repo."""
    text = (_SCRIPTS / name).read_text()
    start = text.index("open_pr(){")
    function = text[start : text.index("\n}\n", start) + 3]
    repo = tmp_path / "repo"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LEM_NO_PUSH": "1"}
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test"]
    for args in (["init", "-q", "-b", "main", str(repo)],
                 ["-C", str(repo), "commit", "-q", "--allow-empty", "-m", "base"],
                 ["-C", str(repo), "remote", "add", "origin",
                  str(tmp_path / "nowhere" if break_fetch else repo)]):
        subprocess.run(git + args, check=True, env=env)
    call = 'open_pr auto/x title body mutate' if "model" in name else "open_pr 202601"
    script = f"""
set -uo pipefail
. {_SCRIPTS}/lib/findings_patch.sh
REPO={repo} DIR={state_dir} LOG={tmp_path}/log PY=({mutate})
log(){{ echo "LOG $1"; }}
alert(){{ echo "ALERT $1"; }}
mutate(){{ {mutate} "$1"; }}
{function}
{call}
echo "NOTE ${{PR_NOTE:-}}"
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env).stdout


def _stage(tmp_path: pathlib.Path) -> str:
    """A fake mutator (and version rewriter) that stages the two files a bump touches."""
    fake = tmp_path / "stage.sh"
    fake.write_text('#!/bin/sh\nmkdir -p src/cqc_lem/utilities\n'
                    'echo x > .env.example\necho x > src/cqc_lem/utilities/env_constants.py\n'
                    'git add -A\n')
    fake.chmod(0o755)
    return str(fake)


@pytest.mark.parametrize("name", ["weekly_model_check.sh", "weekly_linkedin_version_check.sh"])
def test_no_push_writes_a_readable_patch_and_says_no_pr(name: str, tmp_path: pathlib.Path) -> None:
    """With no git identity configured, a patch is still written and the note names it."""
    out = _open_pr(name, tmp_path, _stage(tmp_path), tmp_path / "state")
    patches = list((tmp_path / "state" / "findings").glob("*.patch"))
    assert len(patches) == 1
    assert patches[0].stat().st_mode & 0o044 == 0o044
    assert f"NOTE No PR was opened: the findings patch is at {patches[0]}" in out
    assert "ALERT" in out
    assert "PR opened" not in out


@pytest.mark.parametrize("name", ["weekly_model_check.sh", "weekly_linkedin_version_check.sh"])
def test_no_push_patch_failure_alerts(name: str, tmp_path: pathlib.Path) -> None:
    """An unwritable findings directory alerts instead of reading as success."""
    blocked = tmp_path / "state"
    blocked.write_text("a file, so mkdir fails")
    out = _open_pr(name, tmp_path, _stage(tmp_path), blocked)
    assert "ALERT" in out and "findings patch FAILED" in out
    assert "PR opened" not in out


@pytest.mark.parametrize("name", ["weekly_model_check.sh", "weekly_linkedin_version_check.sh"])
def test_no_push_worktree_failure_alerts(name: str, tmp_path: pathlib.Path) -> None:
    """A handoff that never got a worktree is alerted, not only logged."""
    out = _open_pr(name, tmp_path, _stage(tmp_path), tmp_path / "state", break_fetch=True)
    assert "ALERT" in out and "worktree could not be created" in out
