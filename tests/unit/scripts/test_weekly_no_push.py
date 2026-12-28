"""LEM_NO_PUSH=1 keeps the weekly checks off GitHub (deploy user has no credential).

The two scripts shell out to docker, so the guard is checked statically: the findings branch must
come before every `git push` / `gh pr create` in the file.
"""

import pathlib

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
