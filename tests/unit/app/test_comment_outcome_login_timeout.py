"""#2898: a login-form timeout in the comment outcome sweep is DEBUG, not a second ERROR."""

from unittest.mock import patch

import pytest
from selenium.common.exceptions import TimeoutException

pytestmark = pytest.mark.unit

POST = "cqc_lem.app.engagement.posting"


def _run(exc):
    from cqc_lem.app.engagement.posting import _run_comment_outcomes_sweep
    with patch(f"{POST}.get_comment_outcome_targets",
               return_value=[{"log_id": 1, "post_url": "u", "message": "m"}]), \
         patch(f"{POST}.comment_outcome_reader_v2", return_value=False), \
         patch(f"{POST}.acquire_run_lock", return_value="tok"), \
         patch(f"{POST}.release_run_lock") as release, \
         patch(f"{POST}.get_current_profile", side_effect=exc), \
         patch(f"{POST}.note_tab_crash", return_value=False), \
         patch(f"{POST}.log_error") as err, patch(f"{POST}.log_debug") as dbg:
        result = _run_comment_outcomes_sweep(1)
    return result, err, dbg, release


def test_login_form_timeout_logs_debug_and_releases_lock():
    result, err, dbg, release = _run(TimeoutException("Finding Username Field"))
    assert not err.called
    assert dbg.called
    assert release.called
    assert result.startswith("Failed to start comment outcome sweep")


def test_other_timeout_still_errors():
    _result, err, _dbg, _release = _run(TimeoutException("Something else"))
    assert err.called
