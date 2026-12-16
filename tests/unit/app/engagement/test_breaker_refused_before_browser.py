"""Lanes handle the pre-Chrome breaker refusal from `get_driver_wait_pair` (#3031 follow-up).

#3031 moved the 429-breaker / manual-pause check in front of Chrome, so `LinkedInRateLimited` can
now come out of `get_driver_wait_pair` itself. Five callers had that call outside the handler that
used to see the same exception at login (appreciation DMs, comment_on_post, clean_stale_invites,
send_dm_now, get_current_profile); each must still answer with its expected skip.
"""
from unittest.mock import patch

import pytest

from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited

_FEED = "cqc_lem.app.engagement.feed"
_INVITES = "cqc_lem.app.engagement.invites"
_OUTREACH = "cqc_lem.app.engagement.outreach"


def test_appreciation_returns_rate_limited_instead_of_failing() -> None:
    from cqc_lem.app.engagement import outreach

    with patch(f"{_OUTREACH}.skip_browser_lane", return_value=None), \
         patch(f"{_OUTREACH}.get_user_password_pair_by_id", return_value=("u", "p")), \
         patch(f"{_OUTREACH}.get_driver_wait_pair",
               side_effect=LinkedInRateLimited("breaker open")), \
         patch(f"{_OUTREACH}.log_error") as log_error, \
         patch(f"{_OUTREACH}.quit_gracefully") as quit_:
        result = outreach.automate_appreciation_dms_for_user.run(user_id=1)

    assert result["status"] == "rate_limited"
    assert result["sent"] == 0
    log_error.assert_not_called()
    quit_.assert_not_called()  # no driver was ever opened


def test_comment_on_post_releases_the_claim_when_the_breaker_refuses() -> None:
    from cqc_lem.app.engagement import feed

    with patch(f"{_FEED}.skip_browser_lane", return_value=None), \
         patch(f"{_FEED}.has_user_commented_on_post_url", return_value=False), \
         patch(f"{_FEED}.has_commented_post", return_value=False), \
         patch(f"{_FEED}.claim_post_for_comment", return_value=True), \
         patch(f"{_FEED}.release_post_claim") as release, \
         patch(f"{_FEED}.log_error") as log_error, \
         patch(f"{_FEED}.get_driver_wait_pair",
               side_effect=LinkedInRateLimited("breaker open")):
        result = feed.comment_on_post.run(user_id=1, post_link="https://x/feed/update/1/",
                                          comment_text="hi")

    release.assert_called_once_with(1, "https://x/feed/update/1/")
    assert "rate limited" in result
    log_error.assert_not_called()


def test_stale_invite_withdrawal_reports_paused_without_an_error() -> None:
    from cqc_lem.app.engagement import invites

    plan = {"allowance": 3, "status": "ok", "cap": 5, "withdrawn_today": 0, "threshold_days": 21}
    with patch(f"{_INVITES}.skip_browser_lane", return_value=None), \
         patch(f"{_INVITES}.plan_withdrawals", return_value=plan), \
         patch(f"{_INVITES}.track_stale_invite_run") as track, \
         patch(f"{_INVITES}.log_error") as log_error, \
         patch(f"{_INVITES}.get_driver_wait_pair",
               side_effect=LinkedInRateLimited("breaker open")):
        report = invites.clean_stale_invites.run(user_id=1)

    assert report["status"] == invites.WITHDRAW_STATUS_PAUSED
    log_error.assert_not_called()
    track.assert_called_once()


def test_other_session_failures_still_report_session_failed() -> None:
    # The new branch must not swallow a real browser failure: that stays an ERROR.
    from cqc_lem.app.engagement import invites

    plan = {"allowance": 3, "status": "ok", "cap": 5, "withdrawn_today": 0, "threshold_days": 21}
    with patch(f"{_INVITES}.skip_browser_lane", return_value=None), \
         patch(f"{_INVITES}.plan_withdrawals", return_value=plan), \
         patch(f"{_INVITES}.track_stale_invite_run"), \
         patch(f"{_INVITES}.log_error") as log_error, \
         patch(f"{_INVITES}.get_driver_wait_pair", side_effect=RuntimeError("grid down")):
        report = invites.clean_stale_invites.run(user_id=1)

    assert report["status"] == invites.WITHDRAW_STATUS_SESSION_FAILED
    log_error.assert_called_once()


def test_send_dm_now_logs_a_failure_row_and_does_not_raise_when_the_breaker_refuses() -> None:
    from cqc_lem.app.engagement import outreach

    with patch(f"{_OUTREACH}.outbound_refusal_reason", return_value=None), \
         patch(f"{_OUTREACH}.get_user_password_pair_by_id", return_value=("u", "p")), \
         patch(f"{_OUTREACH}.get_driver_wait_pair",
               side_effect=LinkedInRateLimited("breaker open")), \
         patch(f"{_OUTREACH}.insert_new_log") as insert_log, \
         patch(f"{_OUTREACH}.log_error") as log_error, \
         patch(f"{_OUTREACH}.quit_gracefully") as quit_:
        sent = outreach.send_dm_now(1, "https://www.linkedin.com/in/x/", "hello")

    assert sent is False
    log_error.assert_not_called()
    quit_.assert_not_called()  # no driver was ever opened
    insert_log.assert_called_once()  # the lane's FAILURE row, as when the login raised it


def test_get_current_profile_reraises_the_refusal_with_a_warning_not_an_error() -> None:
    from cqc_lem.utilities.linkedin import session

    refusal = LinkedInRateLimited("breaker open")
    with patch(f"{session.__name__}.get_user_password_pair_by_id", return_value=("u", "p")), \
         patch(f"{session.__name__}.get_driver_wait_pair", side_effect=refusal), \
         patch(f"{session.__name__}.log_warning") as log_warning, \
         patch(f"{session.__name__}.log_error") as log_error, \
         patch(f"{session.__name__}.quit_gracefully") as quit_:
        with pytest.raises(LinkedInRateLimited) as raised:
            session.get_current_profile(user_id=1)

    assert raised.value is refusal  # the lanes' own handlers still see the same exception
    log_warning.assert_called_once()
    log_error.assert_not_called()
    quit_.assert_not_called()
