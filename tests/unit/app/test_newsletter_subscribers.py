"""Unit tests for newsletter subscriber-growth tracking + opt-in invite flow (issue #400)."""

from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_NL = "cqc_lem.app.engagement.newsletter"
_RS = "cqc_lem.app.run_scheduler"


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("time.sleep"), patch("random.uniform", return_value=0):
        yield


class TestParseSubscriberCount:
    @pytest.mark.parametrize("text,expected", [
        ("1,234 subscribers", 1234),
        ("1 subscriber", 1),
        ("3.2K subscribers", 3200),
        ("2M subscribers", 2_000_000),
        ("987 subscribers • Weekly", 987),
        ("", None),
        ("No count here", None),
        (None, None),
    ])
    def test_parse(self, text, expected):
        from cqc_lem.app.engagement.newsletter import _parse_subscriber_count
        assert _parse_subscriber_count(text) == expected


class TestReadSubscriberCount:
    def test_none_when_no_url(self):
        from cqc_lem.app.engagement.newsletter import _read_newsletter_subscriber_count
        assert _read_newsletter_subscriber_count(MagicMock(), MagicMock(), None) is None

    def test_reads_from_element(self):
        from cqc_lem.app.engagement.newsletter import _read_newsletter_subscriber_count
        el = MagicMock()
        with patch(f"{_NL}.find_first", return_value=el), \
             patch(f"{_NL}.getText", return_value="4,560 subscribers"):
            out = _read_newsletter_subscriber_count(MagicMock(), MagicMock(), "https://x/newsletter")
        assert out == 4560

    def test_falls_back_to_body_text(self):
        from cqc_lem.app.engagement.newsletter import _read_newsletter_subscriber_count
        driver = MagicMock()
        driver.find_element.return_value.text = "Header 88 subscribers footer"
        with patch(f"{_NL}.find_first", return_value=None):
            out = _read_newsletter_subscriber_count(driver, MagicMock(), "https://x/newsletter")
        assert out == 88

    def test_none_when_unreadable(self):
        from cqc_lem.app.engagement.newsletter import _read_newsletter_subscriber_count
        driver = MagicMock()
        driver.find_element.side_effect = Exception("no body")
        with patch(f"{_NL}.find_first", return_value=None):
            assert _read_newsletter_subscriber_count(driver, MagicMock(), "https://x") is None


class TestInviteConnections:
    def test_zero_cap_no_op(self):
        from cqc_lem.app.engagement.newsletter import _invite_connections_to_newsletter
        with patch(f"{_NL}.click_first") as cf:
            assert _invite_connections_to_newsletter(MagicMock(), MagicMock(), 0) == 0
        cf.assert_not_called()

    def test_zero_when_no_invite_button(self):
        from cqc_lem.app.engagement.newsletter import _invite_connections_to_newsletter
        with patch(f"{_NL}.click_first", return_value=None):
            assert _invite_connections_to_newsletter(MagicMock(), MagicMock(), 10) == 0

    def test_selects_up_to_cap_and_sends(self):
        from cqc_lem.app.engagement.newsletter import _invite_connections_to_newsletter
        boxes = [MagicMock() for _ in range(10)]
        with patch(f"{_NL}.click_first", return_value=MagicMock()), \
             patch(f"{_NL}.get_elements_as_list_wait_stale", return_value=boxes):
            invited = _invite_connections_to_newsletter(MagicMock(), MagicMock(), 3)
        assert invited == 3

    def test_zero_when_no_checkboxes(self):
        from cqc_lem.app.engagement.newsletter import _invite_connections_to_newsletter
        with patch(f"{_NL}.click_first", return_value=MagicMock()), \
             patch(f"{_NL}.get_elements_as_list_wait_stale", return_value=[]):
            assert _invite_connections_to_newsletter(MagicMock(), MagicMock(), 5) == 0

    def test_zero_when_send_button_missing(self):
        from cqc_lem.app.engagement.newsletter import _invite_connections_to_newsletter
        boxes = [MagicMock() for _ in range(3)]
        # First click (open dialog) succeeds; send-button click returns None.
        with patch(f"{_NL}.click_first", side_effect=[MagicMock(), None]), \
             patch(f"{_NL}.get_elements_as_list_wait_stale", return_value=boxes):
            assert _invite_connections_to_newsletter(MagicMock(), MagicMock(), 3) == 0


class TestTrackNewsletterSubscribers:
    def test_skips_when_disabled(self):
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        with patch(f"{_NL}.get_newsletter_settings", return_value={"enabled": False}), \
             patch(f"{_NL}.get_current_profile") as gp:
            result = track_newsletter_subscribers.run(user_id=1)
        assert "not enabled" in result
        gp.assert_not_called()

    def test_skips_when_no_url(self):
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        with patch(f"{_NL}.get_newsletter_settings",
                   return_value={"enabled": True, "newsletter_url": None}), \
             patch(f"{_NL}.get_latest_published_newsletter_edition_url", return_value=None), \
             patch(f"{_NL}.get_current_profile") as gp:
            result = track_newsletter_subscribers.run(user_id=1)
        assert "No newsletter URL" in result
        gp.assert_not_called()

    @pytest.mark.parametrize("message,expect_error", [
        ("Finding Username Field", False),
        ("Message: Waiting for Feed to load after login", False),
        ("Finding something else", True),
    ])
    def test_login_timeout_only_files_error_when_unwarned(self, message, expect_error):
        """#2899: the login-form miss already warned in `login_to_linkedin`; other timeouts must not go quiet."""
        from selenium.common.exceptions import TimeoutException

        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        settings = {"enabled": True, "newsletter_url": "https://li/newsletters/1"}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", side_effect=TimeoutException(message)), \
             patch(f"{_NL}.log_error") as err, \
             patch(f"{_NL}.log_debug") as dbg:
            result = track_newsletter_subscribers.run(user_id=1)
        assert result.startswith("Failed to start newsletter tracking")
        assert err.called is expect_error
        assert dbg.called is not expect_error

    def test_falls_back_to_freshest_published_edition_without_a_url(self):
        """#2228: with no `newsletter_url` on file, the tracker reads the freshest edition's page.

        An edition page carries the same "N subscribers" header the reader scans.
        """
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        settings = {"enabled": True, "newsletter_url": None,
                    "invite_connections_enabled": False, "max_invites_per_run": 50}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_latest_published_newsletter_edition_url",
                   return_value="https://li/pulse/ed") as latest, \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._read_newsletter_subscriber_count", return_value=503) as read, \
             patch(f"{_NL}.record_newsletter_subscriber_stat") as rec, \
             patch(f"{_NL}.quit_gracefully"):
            result = track_newsletter_subscribers.run(user_id=1)
        latest.assert_called_once_with(1)
        assert read.call_args[0][2] == "https://li/pulse/ed"
        rec.assert_called_once_with(1, subscriber_count=503, invites_sent=0)
        assert "Subscribers: 503" in result

    def test_captures_count_without_inviting_when_opted_out(self):
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        settings = {"enabled": True, "newsletter_url": "https://x/nl",
                    "invite_connections_enabled": False, "max_invites_per_run": 50}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._read_newsletter_subscriber_count", return_value=210), \
             patch(f"{_NL}._invite_connections_to_newsletter") as invite, \
             patch(f"{_NL}.record_newsletter_subscriber_stat") as rec, \
             patch(f"{_NL}.quit_gracefully"):
            result = track_newsletter_subscribers.run(user_id=1)
        invite.assert_not_called()
        rec.assert_called_once_with(1, subscriber_count=210, invites_sent=0)
        assert "Subscribers: 210" in result and "invited 0" in result

    def test_invites_within_cap_when_opted_in(self):
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        settings = {"enabled": True, "newsletter_url": "https://x/nl",
                    "invite_connections_enabled": True, "max_invites_per_run": 25}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._read_newsletter_subscriber_count", return_value=210), \
             patch(f"{_NL}._invite_connections_to_newsletter", return_value=25) as invite, \
             patch(f"{_NL}.record_newsletter_subscriber_stat") as rec, \
             patch(f"{_NL}.quit_gracefully"):
            result = track_newsletter_subscribers.run(user_id=1)
        invite.assert_called_once()
        assert invite.call_args[0][2] == 25  # cap threaded through
        rec.assert_called_once_with(1, subscriber_count=210, invites_sent=25)
        assert "invited 25" in result

    def test_records_unknown_when_count_unreadable(self):
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        settings = {"enabled": True, "newsletter_url": "https://x/nl",
                    "invite_connections_enabled": False, "max_invites_per_run": 50}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._read_newsletter_subscriber_count", return_value=None), \
             patch(f"{_NL}.record_newsletter_subscriber_stat") as rec, \
             patch(f"{_NL}.quit_gracefully"):
            result = track_newsletter_subscribers.run(user_id=1)
        rec.assert_called_once_with(1, subscriber_count=None, invites_sent=0)
        assert "unknown" in result

    def test_egress_unreachable_is_a_no_op_not_an_error(self):
        """A deferred login (here: egress down) already warned upstream — no second error issue."""
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInEgressUnreachable
        settings = {"enabled": True, "newsletter_url": "https://x/nl"}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", side_effect=LinkedInEgressUnreachable("egress down")), \
             patch(f"{_NL}.log_error") as log_error, \
             patch(f"{_NL}._read_newsletter_subscriber_count") as read, \
             patch(f"{_NL}.record_newsletter_subscriber_stat") as rec:
            result = track_newsletter_subscribers.run(user_id=1)
        log_error.assert_not_called()
        read.assert_not_called()
        rec.assert_not_called()
        assert "rate limited" in result

    def test_other_profile_failure_still_logs_an_error(self):
        from cqc_lem.app.engagement.newsletter import track_newsletter_subscribers
        settings = {"enabled": True, "newsletter_url": "https://x/nl"}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", side_effect=RuntimeError("boom")), \
             patch(f"{_NL}.log_error") as log_error:
            result = track_newsletter_subscribers.run(user_id=1)
        log_error.assert_called_once()
        assert "Failed to start newsletter tracking" in result


class TestAutoTrackFanout:
    def test_dispatches_per_enabled_user(self):
        from cqc_lem.app.run_scheduler import auto_track_newsletter_subscribers
        with patch(f"{_RS}._skip_if_throttled", return_value=False), \
             patch("cqc_lem.utilities.db.get_enabled_newsletter_user_ids", return_value=[1, 4, 7]), \
             patch("cqc_lem.app.engagement.newsletter.track_newsletter_subscribers") as task:
            result = auto_track_newsletter_subscribers()
        assert task.apply_async.call_count == 3
        assert "3 user" in result

    def test_skips_when_throttled(self):
        from cqc_lem.app.run_scheduler import auto_track_newsletter_subscribers
        with patch(f"{_RS}._skip_if_throttled", return_value=True), \
             patch("cqc_lem.app.engagement.newsletter.track_newsletter_subscribers") as task:
            result = auto_track_newsletter_subscribers()
        task.apply_async.assert_not_called()
        assert "throttled" in result.lower()
