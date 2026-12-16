"""Unit tests for the recommendation + collaboration appreciation-DM sources (issue #968).

Both surfaces are STANDING lists, so the two things that must hold are: nothing outside the
lookback window is thanked, and nobody is thanked twice however often the beat re-runs.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_OUT = "cqc_lem.app.engagement.outreach"

# `get_recent_recommendations` parses the card date against the real clock (no `now` injection
# point), so a fixed calendar date drifts out of the 30-day lookback window as time passes — this
# stays inside it regardless of when the suite runs.
_RECENT_DATE_TEXT = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%B %d, %Y")


@pytest.fixture(autouse=True)
def _appreciation_auto_approved():
    """Direct-send tests predate `appreciation_dm_mode` (#2664); the review path is tested below."""
    with patch(f"{_OUT}.may_auto_approve", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _no_sleeps():
    with patch("time.sleep"):
        yield


@pytest.fixture(autouse=True)
def _sources_on(monkeypatch):
    monkeypatch.setenv("APPRECIATION_SOURCES_ENABLED", "true")
    monkeypatch.delenv("APPRECIATION_LOOKBACK_DAYS", raising=False)


def _card(text: str, href: str = "https://www.linkedin.com/in/jane?trk=x", name: str = "Jane Doe"):
    """A card whose text is `text` and whose person link answers the author/actor chain."""
    link = MagicMock()
    link.get_attribute.return_value = href
    link.text = name
    card = MagicMock()
    card.text = text
    card.find_elements.return_value = [link] if href else []
    return card


class TestFlagAndWindow:
    def test_sources_are_off_by_default(self, monkeypatch):
        """An ungrounded scraper must not send DMs — the flip is the owner's."""
        from cqc_lem.app.engagement.outreach import (
            appreciation_sources_enabled,
            get_recent_collaborators,
            get_recent_recommendations,
        )
        monkeypatch.delenv("APPRECIATION_SOURCES_ENABLED", raising=False)
        driver = MagicMock()
        assert appreciation_sources_enabled() is False
        assert get_recent_recommendations(driver, MagicMock(), 1, "https://x/in/me") == {}
        assert get_recent_collaborators(driver, MagicMock(), 1) == {}
        driver.get.assert_not_called()

    def test_lookback_defaults_and_survives_garbage(self, monkeypatch):
        from cqc_lem.app.engagement.outreach import appreciation_lookback_days
        assert appreciation_lookback_days() == 30
        monkeypatch.setenv("APPRECIATION_LOOKBACK_DAYS", "7")
        assert appreciation_lookback_days() == 7
        monkeypatch.setenv("APPRECIATION_LOOKBACK_DAYS", "not-a-number")
        assert appreciation_lookback_days() == 30


class TestDateParsers:
    def test_recommendation_date_age(self):
        from datetime import datetime, timezone

        from cqc_lem.app.engagement.outreach import _parse_recommendation_date
        now = datetime(2026, 8, 3, tzinfo=timezone.utc)
        assert _parse_recommendation_date("July 24, 2026, Jane worked with me", now) == pytest.approx(10.0)
        # Two dates on one card (the recommendation text can quote another) -> the NEWEST wins.
        assert _parse_recommendation_date("March 1, 2020 ... July 24, 2026", now) == pytest.approx(10.0)

    def test_undated_recommendation_is_none_not_zero(self):
        """None means SKIP. Treating 'no date' as 'today' would blast every historical recommender."""
        from cqc_lem.app.engagement.outreach import _parse_recommendation_date
        assert _parse_recommendation_date("Jane worked with me") is None
        assert _parse_recommendation_date("") is None
        assert _parse_recommendation_date("Februray 30, 2026") is None

    @pytest.mark.parametrize("text,days", [("3d", 3.0), ("2w", 14.0), ("2mo", 60.0),
                                           ("1y", 365.0), ("5h", 0.0), ("45m", 0.0),
                                           ("2 months", 60.0), ("45 minutes", 0.0),
                                           ("3 days", 3.0), ("1 week", 7.0), ("2 years", 730.0)])
    def test_relative_age(self, text, days):
        from cqc_lem.app.engagement.outreach import _parse_relative_age_days
        assert _parse_relative_age_days(f"Jane mentioned you in a post {text}") == days

    def test_relative_age_none_when_unreadable(self):
        from cqc_lem.app.engagement.outreach import _parse_relative_age_days
        assert _parse_relative_age_days("Jane mentioned you in a post") is None

    @pytest.mark.parametrize("quoted", ["we hit $5m ARR", "shipped v2h of the SDK", "up 40% in Q3"])
    def test_a_number_inside_the_quoted_post_is_not_the_timestamp(self, quoted):
        """A notification card carries the quoted post as well as its own age. '$5m' clears a `\\b`,
        so without the standalone-token rule a two-year-old mention reads as posted minutes ago —
        and gets thanked.
        """
        from cqc_lem.app.engagement.outreach import _parse_relative_age_days
        assert _parse_relative_age_days(f"Jane mentioned you: '{quoted}' 2h") == 0.0

    def test_a_glued_timestamp_still_parses(self):
        """LinkedIn separates the age with a bullet on some surfaces and a newline on others."""
        from cqc_lem.app.engagement.outreach import _parse_relative_age_days
        assert _parse_relative_age_days("Jane mentioned you in a post • 3d") == 3.0
        assert _parse_relative_age_days("Jane mentioned you in a post\n3d") == 3.0
        assert _parse_relative_age_days("3d") == 3.0


class TestMentionStamp:
    """#2142: a mention card is dated by the notification's own stamp, never by the quoted comment.

    Live 2026-09-24: the stamp is the card's LAST line, after "N reactions • M comments".
    """

    _LIVE = ("Harold S. mentioned you in a comment in Atlanta Business.\n"
             "Hi Christopher! Thanks for the intro.\n2 reactions • 4 comments\n9h")

    def test_the_live_card_reads_its_stamp(self):
        from cqc_lem.app.engagement.outreach import _mention_stamp
        assert _mention_stamp(self._LIVE) == "9h"

    @pytest.mark.parametrize("quoted", ["We hit 5m ARR", "3d printing is back", "v2h shipped",
                                        "5m", "raised 5m"])
    def test_a_quoted_age_before_the_real_stamp_is_never_read(self, quoted):
        from cqc_lem.app.engagement.outreach import _mention_stamp, _parse_relative_age_days
        text = f"Jane mentioned you in a comment.\n{quoted}\n2 reactions • 4 comments\n2y"
        assert _mention_stamp(text) == "2y"
        assert _parse_relative_age_days(_mention_stamp(text)) == 730.0

    @pytest.mark.parametrize("text", [
        "Jane mentioned you in a comment.\nWe hit 5m ARR",
        "Jane mentioned you in a comment.\nwe raised 5m\n",
        "Jane mentioned you in a comment.\n3d printing\n2 reactions • 4 comments",
        "Jane mentioned you in a comment.\n5m ARR\n2h ago",
        "",
    ])
    def test_no_stamp_reads_empty_never_the_quoted_token(self, text):
        from cqc_lem.app.engagement.outreach import _mention_stamp, _parse_relative_age_days
        assert _mention_stamp(text) == ""
        assert _parse_relative_age_days(_mention_stamp(text)) is None

    @pytest.mark.parametrize("text,stamp", [("Jane mentioned you in a post • 3d", "3d"),
                                            ("Jane mentioned you\n3 days\n\n", "3 days"),
                                            ("Jane mentioned you\n45 min", "45 min"),
                                            ("Jane mentioned you\n2mo", "2mo")])
    def test_a_stamp_on_its_own_line_or_after_a_bullet_reads(self, text, stamp):
        from cqc_lem.app.engagement.outreach import _mention_stamp
        assert _mention_stamp(text) == stamp


def _rec_row(text: str, href: str = "https://www.linkedin.com/in/jane?trk=x",
             name: str = "Jane Doe\n· 1st\nHead of Ops") -> dict:
    """One row as `_RECOMMENDATION_ROWS_JS` returns it: the card block's text plus the `/in/`
    anchor it was resolved from.
    """
    return {"href": href, "name": name.split("\n")[0], "text": text}


class TestRecommendations:
    """#1007: the card read is a single JS pass over `/in/` anchors, not a locator ladder — the
    ladder was unmatchable on the live SDUI DOM and read zero cards forever.
    """

    def _run(self, rows, own="https://www.linkedin.com/in/me", page_dated=None):
        from cqc_lem.app.engagement.outreach import get_recent_recommendations
        driver = MagicMock()
        driver.execute_script.return_value = {
            "rows": rows, "anchors": len(rows) or 3,
            "page_dated": bool(rows) if page_dated is None else page_dated}
        with patch(f"{_OUT}.click_first"), \
             patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.log_warning") as warn:
            got = get_recent_recommendations(driver, MagicMock(), 1, own)
        return got, driver, warn

    def test_reads_the_received_tab_of_the_users_own_profile(self):
        got, driver, _ = self._run([_rec_row("Jane Doe\n· 1st\n"
                                             f"{_RECENT_DATE_TEXT}, Jane was Chris's client\nGreat work.")])
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}
        assert driver.get.call_args[0][0] == ("https://www.linkedin.com/in/me"
                                              "/details/recommendations/")

    def test_recommendation_older_than_the_window_is_not_thanked(self):
        got, _, _ = self._run([_rec_row("March 2, 2019, Jane was my client")])
        assert got == {}

    def test_a_date_shaped_line_that_is_not_a_date_is_skipped(self):
        """The JS only proves the SHAPE; `_parse_recommendation_date` is still the authority."""
        got, _, warn = self._run([_rec_row("February 30, 2026, Jane was my client"),
                                  _rec_row("March 2, 2019, John was my client",
                                           href="https://www.linkedin.com/in/john", name="John")])
        assert got == {}
        warn.assert_not_called()

    def test_blocks_that_all_fail_the_date_parser_still_warn(self):
        """The reader-vs-parser half of the tripwire: every block carried a date-SHAPED line and not
        one parsed. `page_dated` cannot see this — the page and the JS agree, the PARSER is what
        drifted — and without a warning it reads as 'no recent recommendations' forever.
        """
        got, _, warn = self._run([_rec_row("February 30, 2026, Jane was my client"),
                                  _rec_row("September 31, 2026, John was my client",
                                           href="https://www.linkedin.com/in/john", name="John")])
        assert got == {}
        warn.assert_called_once()
        assert "no readable date" in warn.call_args[0][0]

    def test_dated_cards_do_not_warn_even_when_all_are_old(self):
        got, _, warn = self._run([_rec_row("March 2, 2019, Jane was my client")])
        assert got == {}
        warn.assert_not_called()

    def test_empty_section_is_quiet(self):
        got, _, warn = self._run([], page_dated=False)
        assert got == {}
        warn.assert_not_called()

    def test_zero_cards_on_a_dated_page_is_drift_and_warns(self):
        """The failure this issue exists for: the page plainly shows dated recommendations and the
        read resolves none. Silently returning {} is how the dead ladder survived a merge.
        """
        got, _, warn = self._run([], page_dated=True)
        assert got == {}
        warn.assert_called_once()

    def test_an_unreadable_page_is_not_a_recommendation(self):
        from selenium.common.exceptions import WebDriverException

        from cqc_lem.app.engagement.outreach import get_recent_recommendations
        driver = MagicMock()
        driver.execute_script.side_effect = WebDriverException("no such execution context")
        with patch(f"{_OUT}.click_first"), patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.log_warning") as warn:
            assert get_recent_recommendations(driver, MagicMock(), 1,
                                              "https://www.linkedin.com/in/me") == {}
        assert warn.called

    def test_a_non_dict_script_result_is_not_a_crash(self):
        """An `undefined`/None answer from `execute_script` must read as 'nothing', not blow up the
        appreciation pass that called it.
        """
        from cqc_lem.app.engagement.outreach import get_recent_recommendations
        driver = MagicMock()
        driver.execute_script.return_value = None
        with patch(f"{_OUT}.click_first"), patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.log_warning") as warn:
            assert get_recent_recommendations(driver, MagicMock(), 1,
                                              "https://www.linkedin.com/in/me") == {}
        warn.assert_not_called()

    def test_own_profile_link_is_never_a_recommender(self):
        row = _rec_row(_RECENT_DATE_TEXT, href="https://www.linkedin.com/in/me/?trk=y", name="Me")
        got, _, _ = self._run([row])
        assert got == {}

    def test_the_render_poll_retries_an_empty_first_paint(self):
        """The SDUI page paints asynchronously — an immediate zero is not evidence of an empty
        section, so an empty read is re-tried before it is believed.
        """
        from cqc_lem.app.engagement.outreach import _RECOMMENDATION_RENDER_ATTEMPTS, get_recent_recommendations
        driver = MagicMock()
        empty = {"rows": [], "anchors": 4, "page_dated": False}
        painted = {"rows": [_rec_row(f"{_RECENT_DATE_TEXT}, Jane was my client")], "anchors": 4,
                   "page_dated": True}
        driver.execute_script.side_effect = [empty, empty, painted]
        with patch(f"{_OUT}.click_first"), patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.log_warning") as warn:
            got = get_recent_recommendations(driver, MagicMock(), 1,
                                             "https://www.linkedin.com/in/me")
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}
        assert driver.execute_script.call_count == 3
        assert _RECOMMENDATION_RENDER_ATTEMPTS >= 3
        warn.assert_not_called()

    def test_falls_back_to_the_stored_profile_url(self):
        from cqc_lem.app.engagement.outreach import get_recent_recommendations
        driver = MagicMock()
        driver.execute_script.return_value = {"rows": [], "anchors": 0, "page_dated": False}
        with patch(f"{_OUT}.click_first"), patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.get_linkedin_profile_url_by_user_id",
                   return_value="https://www.linkedin.com/in/stored/"):
            get_recent_recommendations(driver, MagicMock(), 1, "")
        assert driver.get.call_args[0][0] == ("https://www.linkedin.com/in/stored"
                                              "/details/recommendations/")

    def test_no_resolvable_profile_url_is_a_quiet_no_op(self):
        from cqc_lem.app.engagement.outreach import get_recent_recommendations
        driver = MagicMock()
        with patch(f"{_OUT}._own_profile_url", return_value=""), \
             patch(f"{_OUT}.log_warning") as warn:
            assert get_recent_recommendations(driver, MagicMock(), 1, "") == {}
        warn.assert_not_called()
        driver.get.assert_not_called()


class TestCollaborators:
    def _run(self, cards):
        from cqc_lem.app.engagement.outreach import get_recent_collaborators
        driver = MagicMock()
        with patch(f"{_OUT}.find_all_first", return_value=cards), \
             patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.getText", side_effect=lambda el: el.text):
            got = get_recent_collaborators(driver, MagicMock(), 1)
        return got, driver

    def test_recent_mention_becomes_a_collaborator(self):
        got, driver = self._run([_card("Jane Doe mentioned you in a post\n3d")])
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}
        assert "filter=mentions" in driver.get.call_args[0][0]

    def test_non_mention_card_is_skipped(self):
        """A mentions-filtered feed still mixes in other cards — the card has to SAY it."""
        got, _ = self._run([_card("Jane Doe posted: hiring now 1d")])
        assert got == {}

    def test_mention_older_than_the_window_is_skipped(self):
        got, _ = self._run([_card("Jane Doe tagged you in a post\n6mo")])
        assert got == {}

    def test_undated_mention_is_skipped(self):
        got, _ = self._run([_card("Jane Doe mentioned you in a post")])
        assert got == {}

    def test_company_actor_is_skipped(self):
        got, _ = self._run([_card("Acme mentioned you in a post\n2d",
                                  href="https://www.linkedin.com/company/acme")])
        assert got == {}

    def test_empty_feed_is_a_quiet_no_op(self):
        got, _ = self._run([])
        assert got == {}

    def test_actor_name_falls_back_to_the_card_sentence(self):
        """The live grounding run (#968) found an actor link with NO text — the name only existed in
        the card's own sentence. Read it from there rather than DM a real person as "there".
        """
        got, _ = self._run([_card("Status is online\nUnread notification.\n"
                                  "Utkarsh Tiwari mentioned you in a comment in a group\n2h",
                                  href="https://www.linkedin.com/in/utkarsh%2Dtiwari%2D98164814b",
                                  name="")])
        assert got == {"https://www.linkedin.com/in/utkarsh-tiwari-98164814b": "Utkarsh Tiwari"}

    def test_notification_chrome_is_never_read_as_a_name(self):
        """Same line as the verb, so the bound on the fallback is what keeps it honest."""
        from cqc_lem.app.engagement.outreach import _mention_actor_name
        assert _mention_actor_name("Unread notification. Jane Doe mentioned you in a post") == "Jane Doe"
        assert _mention_actor_name("mentioned you in a post 2h") == ""
        assert _mention_actor_name("") == ""

    def test_link_text_still_wins_over_the_sentence(self):
        got, _ = self._run([_card("Someone Else mentioned you in a post\n1d", name="Jane Doe")])
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}

    def test_the_card_is_dated_by_its_own_stamp_not_the_quoted_comment(self):
        """#2142: the live card quotes the whole comment, and only its LAST line is the stamp."""
        got, _ = self._run([_card("Jane Doe mentioned you in a comment.\nWe hit 5m ARR last week\n"
                                  "2 reactions • 4 comments\n2y")])
        assert got == {}

    def test_a_card_without_a_stamp_is_skipped_not_dated_from_the_quote(self):
        got, _ = self._run([_card("Jane Doe mentioned you in a comment.\n3d printing, 5m ARR\n"
                                  "2 reactions • 4 comments")])
        assert got == {}

    def test_percent_encoded_slug_is_one_person_not_two(self):
        """SDUI escapes the hyphens in a vanity slug. Encoded and decoded must key the ledger the
        same way or the once-ever guarantee quietly breaks.
        """
        from cqc_lem.app.engagement.outreach import _normalize_profile_url
        assert (_normalize_profile_url("https://www.linkedin.com/in/jane%2Ddoe%2D1234?trk=x")
                == _normalize_profile_url("https://www.linkedin.com/in/jane-doe-1234/")
                == "https://www.linkedin.com/in/jane-doe-1234")


class TestZeroMentionCardsIsGradedNotAssumed:
    """#1374: an empty mentions feed and a rotated card wrapper were the same reading.

    The probe read `cards: 0` on a surface #982 had resolved a card on, and nothing in production
    could tell the two apart. Every rung of `_MENTION_CARD_LOCATORS` is about the card container, so
    the cross-check has to be the page's OWN sentences — the SDUI invariant from #1013: zero is not
    "nothing to do" until the page agrees.
    """

    def _run(self, page_text, raises=False):
        from cqc_lem.app.engagement.outreach import get_recent_collaborators
        driver = MagicMock()
        if raises:
            from selenium.common.exceptions import WebDriverException
            driver.find_element.side_effect = WebDriverException("session died mid-read")
        else:
            root = MagicMock()
            root.text = page_text
            driver.find_element.return_value = root
        with patch(f"{_OUT}.find_all_first", return_value=[]), \
             patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.getText", side_effect=lambda el: el.text), \
             patch("cqc_lem.utilities.linkedin.zero_walk.log_warning") as warn, \
             patch("cqc_lem.utilities.linkedin.zero_walk.log_debug") as debug:
            got = get_recent_collaborators(driver, MagicMock(), 1)
        return got, warn, debug

    def test_zero_cards_while_the_page_still_says_mentioned_you_is_drift(self):
        got, warn, _ = self._run("Notifications\nJane Doe mentioned you in a post 2h\n"
                                 "Amit tagged you in a comment 3d")
        assert got == {}
        assert warn.call_count == 1
        assert "selector drift" in warn.call_args[0][0]

    def test_a_page_that_shows_no_mention_line_is_an_ordinary_quiet_day(self):
        """DEBUG, not WARNING.

        The beat re-queues every ~60s, so warning on a quiet feed would escalate to ERROR and file a
        grouped $exception for a no-op.
        """
        got, warn, debug = self._run("Notifications\nNo new notifications")
        assert got == {} and warn.call_count == 0 and debug.call_count == 1

    def test_an_unreadable_page_is_never_recorded_as_an_empty_one(self):
        got, warn, _ = self._run(None, raises=True)
        assert got == {} and warn.call_count == 0

    def test_the_count_is_taken_from_the_page_not_the_card_chain(self):
        from cqc_lem.app.engagement.outreach import _mentions_page_native_count
        driver = MagicMock()
        root = MagicMock()
        root.text = "Jane mentioned you in a post 2h\nAmit tagged you in a comment 3d"
        driver.find_element.return_value = root
        with patch(f"{_OUT}.getText", side_effect=lambda el: el.text):
            assert _mentions_page_native_count(driver, 1) == 2
        # `find_element` is what was asked, so nothing here rides on the card locators at all.
        assert driver.find_elements.call_count == 0

    def test_a_body_fallback_covers_a_page_with_no_main(self):
        from selenium.common.exceptions import NoSuchElementException

        from cqc_lem.app.engagement.outreach import _mentions_page_native_count
        driver = MagicMock()
        root = MagicMock()
        root.text = "Jane mentioned you in a post 2h"
        driver.find_element.side_effect = [NoSuchElementException("no main"), root]
        with patch(f"{_OUT}.getText", side_effect=lambda el: el.text):
            assert _mentions_page_native_count(driver, 1) == 1

    def test_a_text_read_that_dies_mid_session_is_none_not_zero(self):
        """The element resolved and then the read failed — still "we could not ask", never "zero"."""
        from selenium.common.exceptions import WebDriverException

        from cqc_lem.app.engagement.outreach import _mentions_page_native_count
        driver = MagicMock()
        driver.find_element.return_value = MagicMock()
        with patch(f"{_OUT}.getText", side_effect=WebDriverException("session died mid-read")):
            assert _mentions_page_native_count(driver, 1) is None

    def test_a_text_read_that_answers_nothing_readable_is_none_not_zero(self):
        from cqc_lem.app.engagement.outreach import _mentions_page_native_count
        driver = MagicMock()
        with patch(f"{_OUT}.getText", return_value=None):
            assert _mentions_page_native_count(driver, 1) is None


class TestMentionFeedIsPolledUntilItPaints:
    """#2135: after #2074 shipped, production never resolved a mention card on any day.

    The probe, which waits 5s before reading, resolved the same feed's card. Production read once
    after a 2-4s wait, so an unpainted feed read as a quiet day, and on 2026-09-29 the sentences
    painted between the walk and its cross-check, which read as drift 3 runs in a row.
    """

    def _run(self, card_reads, page_texts):
        from cqc_lem.app.engagement.outreach import get_recent_collaborators
        driver = MagicMock()
        roots = []
        for text in page_texts:
            root = MagicMock()
            root.text = text
            roots.append(root)
        driver.find_element.side_effect = roots
        with patch(f"{_OUT}._mention_cards", side_effect=card_reads) as walk, \
             patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.getText", side_effect=lambda el: el.text), \
             patch("cqc_lem.utilities.linkedin.zero_walk.log_warning") as warn:
            got = get_recent_collaborators(driver, MagicMock(), 1)
        return got, walk, warn

    def test_a_card_that_paints_on_a_later_read_is_found(self):
        card = _card("Jane Doe mentioned you in a comment\n9h")
        got, walk, warn = self._run([[], [], [card]], ["Notifications", "Notifications"])
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}
        assert walk.call_count == 3
        warn.assert_not_called()

    def test_sentences_painting_after_an_early_walk_are_not_drift(self):
        """The 2026-09-29 signature: walk sees nothing, then the page shows a mention line."""
        card = _card("Jane Doe mentioned you in a comment\n9h")
        got, _, warn = self._run([[], [card]], ["Jane Doe mentioned you in a comment 9h"])
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}
        warn.assert_not_called()

    def test_a_feed_that_never_paints_is_read_the_bounded_number_of_times(self):
        from cqc_lem.app.engagement.outreach import _MENTION_RENDER_ATTEMPTS
        got, walk, warn = self._run([[]] * _MENTION_RENDER_ATTEMPTS,
                                    ["Notifications"] * _MENTION_RENDER_ATTEMPTS)
        assert got == {}
        assert walk.call_count == _MENTION_RENDER_ATTEMPTS >= 3
        warn.assert_not_called()

    def test_drift_is_graded_off_the_last_read_only(self):
        """Every read sees the sentence and no card resolves: that is still drift, logged once."""
        from cqc_lem.app.engagement.outreach import _MENTION_RENDER_ATTEMPTS
        got, _, warn = self._run([[]] * _MENTION_RENDER_ATTEMPTS,
                                 ["Notifications"] * (_MENTION_RENDER_ATTEMPTS - 1)
                                 + ["Jane Doe mentioned you in a comment 9h"])
        assert got == {}
        assert warn.call_count == 1


class TestMentionCardLocatorsFallBackToBody:
    """#1985: production warned "Mention card walk matched nothing" for several minutes straight.

    Real recurring drift, not a one-off. Every rung of `_MENTION_CARD_LOCATORS` was scoped under
    `<main>`, but `_mentions_page_native_count` (the cross-check this walk is graded against)
    already falls back to `<body>` when the SPA doesn't paint a `<main>` landmark on this load.
    That asymmetry alone reproduces the exact signature: the cross-check finds a mention sentence,
    the card chain sees nothing, with no change to the card markup itself.
    """

    def test_locators_carry_a_body_scoped_fallback(self):
        from cqc_lem.app.engagement.outreach import _MENTION_CARD_LOCATORS
        assert any("body" in value for _, value in _MENTION_CARD_LOCATORS)

    def test_walk_finds_cards_under_body_when_main_never_painted(self):
        """Prove the new rungs actually catch what the main-scoped ones miss.

        `find_all_first` tries every rung in order, so an unreachable fallback would pass
        `test_locators_carry_a_body_scoped_fallback` while still never firing in production.
        """
        from cqc_lem.app.engagement.outreach import _MENTION_CARD_LOCATORS
        from cqc_lem.utilities.selenium_util import find_all_first
        card = MagicMock()

        def fake_find_elements(_by, value):
            return [card] if value.startswith("body") else []

        driver = MagicMock()
        driver.find_elements.side_effect = fake_find_elements
        assert find_all_first(driver, _MENTION_CARD_LOCATORS) == [card]


class TestMentionCardChainIsExhaustedBeforeZero:
    """#2065: the sweep graded this surface `drift` twice and #1985's body fallback did not move it.

    Zero cards resolved against a page rendering two "mentioned you" lines, twice over.

    Live grounding on 2026-09-14 explained why: the notifications feed carries NO `[data-view-name]`
    anywhere in the document and NO `article`, so every named rung is unmatchable on the DOM shipping
    now. The rungs stay (LinkedIn serves several generations at once, #2020) and the live-grounded
    climb is appended, so what must hold is that the chain is ORDERED and only its exhaustion is
    allowed to mean "no cards".
    """

    def test_a_named_rung_that_matches_is_the_answer_and_no_script_runs(self):
        from cqc_lem.app.engagement.outreach import _mention_cards
        card = MagicMock()
        driver = MagicMock()
        with patch(f"{_OUT}.find_all_first", return_value=[card]):
            assert _mention_cards(driver, 1) == [card]
        driver.execute_script.assert_not_called()

    def test_the_climb_runs_only_once_every_named_rung_has_missed(self):
        from cqc_lem.app.engagement.outreach import _MENTION_CARDS_JS, _mention_cards
        card = MagicMock()
        driver = MagicMock()
        driver.execute_script.return_value = [card]
        with patch(f"{_OUT}.find_all_first", return_value=[]):
            assert _mention_cards(driver, 1) == [card]
        driver.execute_script.assert_called_once_with(_MENTION_CARDS_JS, "")

    def test_the_climb_keeps_the_body_fallback_and_the_mention_sentence(self):
        """Both halves of the read are in the JS, so they are asserted there.

        `<main>` first with a `<body>` fallback mirrors `_mentions_page_native_count` — the
        cross-check this walk is graded against — and that asymmetry alone read as drift in #1985.
        A mentions-filtered feed still mixes in "X posted", so a block only counts when it SAYS it
        was a mention.
        """
        from cqc_lem.app.engagement.outreach import _MENTION_CARDS_JS
        assert "document.querySelector('main') || document.body" in _MENTION_CARDS_JS
        assert "(mentioned|tagged)" in _MENTION_CARDS_JS

    def test_a_climb_that_dies_is_an_empty_read_at_debug_never_a_warning(self):
        """A miss is DEBUG, never a warning.

        The beat re-queues every ~60s, so a warning here would escalate to ERROR and file a grouped
        `$exception` for a transient miss.
        """
        from selenium.common.exceptions import WebDriverException

        from cqc_lem.app.engagement.outreach import _mention_cards
        driver = MagicMock()
        driver.execute_script.side_effect = WebDriverException("session died mid-read")
        with patch(f"{_OUT}.find_all_first", return_value=[]), \
             patch(f"{_OUT}.log_debug") as debug, patch(f"{_OUT}.log_warning") as warn:
            assert _mention_cards(driver, 1) == []
        assert debug.call_count == 1 and warn.call_count == 0

    def test_anything_that_is_not_a_list_of_elements_is_no_reading(self):
        from cqc_lem.app.engagement.outreach import _mention_cards
        card = MagicMock()
        driver = MagicMock()
        with patch(f"{_OUT}.find_all_first", return_value=[]):
            for answer in (None, "boom", {"cards": 1}):
                driver.execute_script.return_value = answer
                assert _mention_cards(driver, 1) == []
            driver.execute_script.return_value = [card, None]
            assert _mention_cards(driver, 1) == [card]

    def test_the_walk_the_zero_grader_reads_is_the_whole_chain(self):
        """The page-native cross-check must grade an EXHAUSTED chain, never just the named rungs.

        Otherwise the climb could resolve cards and the grader would still be told zero.
        """
        from cqc_lem.app.engagement.outreach import get_recent_collaborators
        driver = MagicMock()
        driver.execute_script.return_value = [_card("Jane Doe mentioned you in a post\n2h")]
        with patch(f"{_OUT}.find_all_first", return_value=[]), \
             patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.getText", side_effect=lambda el: el.text), \
             patch(f"{_OUT}._grade_zero_walk") as grade:
            got = get_recent_collaborators(driver, MagicMock(), 1)
        assert got == {"https://www.linkedin.com/in/jane": "Jane Doe"}
        grade.assert_not_called()


class TestMentionCardLinkingTheUserIsStillACard:
    """#2426: a mention IS a link to the mentioned profile.

    A card that quotes the comment renders "@<user>" as an `/in/<own slug>` anchor. The climb
    counted that as a second person, stopped below the "mentioned you" sentence and dropped the
    card, while the page still said it: three drift warnings on 2026-10-14, all after #2332's
    render poll shipped. The user's own slug is never a person on the card.
    """

    _OWN = "https://www.linkedin.com/in/christopher%2Dqueen/"

    def test_the_climb_is_told_the_users_own_slug(self):
        from cqc_lem.app.engagement.outreach import _MENTION_CARDS_JS, _mention_cards
        driver = MagicMock()
        driver.execute_script.return_value = []
        with patch(f"{_OUT}.find_all_first", return_value=[]):
            _mention_cards(driver, 1, self._OWN)
        driver.execute_script.assert_called_once_with(_MENTION_CARDS_JS, "/in/christopher-queen")

    def test_the_climb_drops_the_own_slug_and_stops_at_a_second_sentence(self):
        from cqc_lem.app.engagement.outreach import _MENTION_CARDS_JS
        assert "arguments[0]" in _MENTION_CARDS_JS
        assert "s === OWN ? '' : s" in _MENTION_CARDS_JS
        assert "match(SENTENCES) || []).length > 1) break;" in _MENTION_CARDS_JS

    def test_profile_slug_matches_the_scripts_key(self):
        from cqc_lem.app.engagement.outreach import _profile_slug
        assert _profile_slug("https://www.linkedin.com/in/Jane%2DDoe?trk=x") == "/in/jane-doe"
        assert _profile_slug("https://www.linkedin.com/company/acme") == ""
        assert _profile_slug("") == ""

    def _card(self, *links):
        card = MagicMock()
        card.text = "Harold Sams mentioned you in a comment.\n@Christopher Queen great point\n9h"
        elements = []
        for href, name in links:
            link = MagicMock()
            link.get_attribute.return_value = href
            link.text = name
            elements.append(link)
        card.find_elements.return_value = elements
        return card

    def _run(self, cards, profile_url=None, stored=None):
        from cqc_lem.app.engagement.outreach import get_recent_collaborators
        driver = MagicMock()
        with patch(f"{_OUT}.find_all_first", return_value=cards), \
             patch(f"{_OUT}.wait_for_ajax"), \
             patch(f"{_OUT}.get_linkedin_profile_url_by_user_id", return_value=stored), \
             patch(f"{_OUT}.getText", side_effect=lambda el: el.text):
            got = get_recent_collaborators(driver, MagicMock(), 1, profile_url)
        return got, driver

    def test_the_users_own_link_is_never_the_person_thanked(self):
        card = self._card((self._OWN, "Christopher Queen"),
                          ("https://www.linkedin.com/in/harold-sams", "Harold Sams"))
        got, _ = self._run([card], profile_url=self._OWN)
        assert got == {"https://www.linkedin.com/in/harold-sams": "Harold Sams"}

    def test_the_own_link_is_matched_on_slug_not_spelling(self):
        """A stored URL can differ from the card's href in case or host; it is still the user."""
        card = self._card(("https://www.linkedin.com/in/christopher-queen/?trk=x", "Christopher Queen"),
                          ("https://www.linkedin.com/in/harold-sams", "Harold Sams"))
        got, _ = self._run([card], profile_url="http://linkedin.com/in/Christopher-Queen")
        assert got == {"https://www.linkedin.com/in/harold-sams": "Harold Sams"}

    def test_the_stored_url_stands_in_without_leaving_the_page(self):
        card = self._card((self._OWN, "Christopher Queen"),
                          ("https://www.linkedin.com/in/harold-sams", "Harold Sams"))
        got, driver = self._run([card], stored=self._OWN)
        assert got == {"https://www.linkedin.com/in/harold-sams": "Harold Sams"}
        assert [c.args[0] for c in driver.get.call_args_list] == [
            "https://www.linkedin.com/notifications/?filter=mentions"]

    def test_a_card_linking_only_the_user_thanks_nobody(self):
        got, _ = self._run([self._card((self._OWN, "Christopher Queen"))], profile_url=self._OWN)
        assert got == {}

    def test_a_company_actor_is_still_skipped_not_replaced_by_a_quoted_person(self):
        card = self._card(("https://www.linkedin.com/company/acme", "Acme"),
                          ("https://www.linkedin.com/in/someone-quoted", "Someone"))
        got, _ = self._run([card], profile_url=self._OWN)
        assert got == {}

    def test_an_unreadable_link_is_no_person(self):
        from selenium.common.exceptions import StaleElementReferenceException

        from cqc_lem.app.engagement.outreach import _MENTION_ACTOR_LOCATORS, _card_person
        card = MagicMock()
        link = MagicMock()
        link.get_attribute.side_effect = StaleElementReferenceException("gone")
        card.find_elements.return_value = [link]
        assert _card_person(card, _MENTION_ACTOR_LOCATORS, exclude=self._OWN) == ("", "")
        card.find_elements.side_effect = StaleElementReferenceException("gone")
        assert _card_person(card, _MENTION_ACTOR_LOCATORS) == ("", "")

    def test_the_task_hands_the_profile_url_to_the_mentions_read(self):
        """`own_profile_url` used to be set only on the recommendations branch."""
        import inspect

        from cqc_lem.app.engagement import outreach
        src = inspect.getsource(outreach.automate_appreciation_dms_for_user)
        assert "get_recent_collaborators(driver, wait, user_id, own_profile_url)" in src


class TestDispatchDedup:
    """`automate_appreciation_dms_for_user` re-queues itself every ~60s, so the ledger claim is the
    only thing standing between one thank-you and a thank-you a minute.
    """

    def _dispatch(self, thanked: bool, claimed: bool = True):
        from cqc_lem.app.engagement.outreach import _dispatch_appreciation_dms
        with patch(f"{_OUT}.has_appreciation_touch", return_value=thanked) as has, \
             patch(f"{_OUT}.claim_appreciation_touch", return_value=claimed) as claim, \
             patch(f"{_OUT}.build_dm_from_template", return_value="Thanks Jane!") as build, \
             patch(f"{_OUT}.send_private_dm") as send, \
             patch(f"{_OUT}.enqueue_next_followup"):
            sent = _dispatch_appreciation_dms(
                1, MagicMock(), "recommendation_received",
                {"https://www.linkedin.com/in/jane": "Jane Doe"})
        return sent, has, claim, build, send

    def test_first_pass_claims_then_sends(self):
        sent, _, claim, _, send = self._dispatch(thanked=False)
        assert sent == 1
        claim.assert_called_once()
        send.apply_async.assert_called_once()

    def test_already_thanked_costs_no_llm_call_and_sends_nothing(self):
        sent, _, claim, build, send = self._dispatch(thanked=True)
        assert sent == 0
        build.assert_not_called()
        claim.assert_not_called()
        send.apply_async.assert_not_called()

    def test_an_ungranted_claim_never_sends(self):
        """A concurrent pass won the row, or the ledger is unreadable — both mean don't send."""
        sent, _, _, _, send = self._dispatch(thanked=False, claimed=False)
        assert sent == 0
        send.apply_async.assert_not_called()

    def test_missing_template_does_not_burn_the_claim(self):
        from cqc_lem.app.engagement.outreach import _dispatch_appreciation_dms
        with patch(f"{_OUT}.has_appreciation_touch", return_value=False), \
             patch(f"{_OUT}.claim_appreciation_touch") as claim, \
             patch(f"{_OUT}.build_dm_from_template", return_value=None), \
             patch(f"{_OUT}.send_private_dm") as send, \
             patch(f"{_OUT}.log_warning"):
            assert _dispatch_appreciation_dms(1, MagicMock(), "collaboration",
                                              {"https://x/in/jane": "Jane"}) == 0
        claim.assert_not_called()
        send.apply_async.assert_not_called()


class TestDailyDmBudget:
    """A standing list can hand back a month of people at once, so the appreciation lane spends the
    SAME per-day DM allowance every other DM lane does. Whoever it can't afford is left UNCLAIMED,
    so a later pass thanks them rather than nobody ever doing so.
    """

    _PEOPLE = {f"https://www.linkedin.com/in/p{i}": f"Person {i}" for i in range(5)}

    def _dispatch(self, budget):
        from cqc_lem.app.engagement.outreach import _dispatch_appreciation_dms
        with patch(f"{_OUT}.has_appreciation_touch", return_value=False), \
             patch(f"{_OUT}.claim_appreciation_touch", return_value=True) as claim, \
             patch(f"{_OUT}.build_dm_from_template", return_value="Thanks!"), \
             patch(f"{_OUT}.send_private_dm") as send, \
             patch(f"{_OUT}.enqueue_next_followup"):
            sent = _dispatch_appreciation_dms(1, MagicMock(), "collaboration", dict(self._PEOPLE),
                                              budget)
        return sent, claim, send

    def test_the_budget_caps_the_burst(self):
        sent, claim, send = self._dispatch(2)
        assert sent == 2
        assert send.apply_async.call_count == 2

    def test_the_unaffordable_rest_is_never_claimed(self):
        """Claiming them would burn their one shot at being thanked without sending anything."""
        _, claim, _ = self._dispatch(2)
        assert claim.call_count == 2

    def test_a_spent_budget_sends_nothing(self):
        sent, claim, send = self._dispatch(0)
        assert sent == 0
        claim.assert_not_called()
        send.apply_async.assert_not_called()

    def test_no_budget_means_unbounded(self):
        """None is for callers that have already bounded themselves — the task never passes it."""
        sent, _, send = self._dispatch(None)
        assert sent == len(self._PEOPLE)
        assert send.apply_async.call_count == len(self._PEOPLE)

    def test_budget_is_the_shared_dm_allowance_not_a_new_one(self):
        from cqc_lem.app.engagement.outreach import _appreciation_dm_budget
        with patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 20}), \
             patch(f"{_OUT}.count_dms_sent_today", return_value=18), \
             patch(f"{_OUT}.engagement_caps_from_prefs", return_value={"dm": 20}), \
             patch(f"{_OUT}.remaining_actions", return_value=2) as remaining:
            assert _appreciation_dm_budget(1) == 2
        assert remaining.call_args[0][1] == "dm"
        assert remaining.call_args[1]["caps"] == {"dm": 20}

    def test_a_negative_remainder_is_clamped_to_zero(self):
        from cqc_lem.app.engagement.outreach import _appreciation_dm_budget
        with patch(f"{_OUT}.get_engagement_preferences", return_value={"max_dms_per_day": 5}), \
             patch(f"{_OUT}.count_dms_sent_today", return_value=9), \
             patch(f"{_OUT}.engagement_caps_from_prefs", return_value={}), \
             patch(f"{_OUT}.remaining_actions", return_value=-4):
            assert _appreciation_dm_budget(1) == 0


class TestTheBeatSpendsOneBudget:
    """The three triggers share ONE day's allowance — three lanes each spending the full cap is the
    burst the cap exists to prevent.
    """

    def _run(self, budget, dispatched=0):
        from cqc_lem.app.engagement.outreach import automate_appreciation_dms_for_user
        with patch(f"{_OUT}.get_user_password_pair_by_id", return_value=("a@b.c", "pw")), \
             patch(f"{_OUT}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
             patch(f"{_OUT}.login_to_linkedin"), \
             patch(f"{_OUT}.quit_gracefully"), \
             patch(f"{_OUT}.load_profile_for_user", return_value=MagicMock(profile_url="")), \
             patch(f"{_OUT}.accept_connection_request", return_value={}), \
             patch(f"{_OUT}._appreciation_dm_budget", return_value=budget), \
             patch(f"{_OUT}._dispatch_appreciation_dms", return_value=dispatched) as dispatch, \
             patch(f"{_OUT}.get_recent_recommendations", return_value={}) as recs, \
             patch(f"{_OUT}.get_recent_collaborators", return_value={}) as mentions:
            automate_appreciation_dms_for_user.run(user_id=1)
        return dispatch, recs, mentions

    def test_a_spent_budget_never_opens_the_scrapers(self):
        """Two page loads to build a list we cannot act on — and the standing lists are the pages
        most worth not hammering.
        """
        dispatch, recs, mentions = self._run(budget=0)
        recs.assert_not_called()
        mentions.assert_not_called()
        assert dispatch.call_count == 0  # no browser opens at all with a budget of 0 (#3032)

    def test_what_one_trigger_spends_the_next_one_cannot(self):
        """Two of the day's DMs left: connections take one, recommendations take the other, and
        the mentions scan never opens.
        """
        dispatch, recs, mentions = self._run(budget=2, dispatched=1)
        recs.assert_called_once()
        mentions.assert_not_called()
        assert [call.args[-1] for call in dispatch.call_args_list] == [2, 1]

    def test_a_healthy_budget_runs_all_three(self):
        dispatch, recs, mentions = self._run(budget=20)
        recs.assert_called_once()
        mentions.assert_called_once()
        assert dispatch.call_count == 3


class TestRateLimitedLoginIsDeferredNotErrored:
    """Login-challenge cooldown must be deferred, not filed as an error.

    A login-challenge cooldown (issue #1944, PostHog `LinkedInRateLimited`) is a known,
    self-clearing back-off — the same as every sibling task in this module already treats it
    (`process_user_followups`, `send_lead_response`, …). It must never file an error-tracking
    occurrence.
    """

    def test_rate_limited_login_is_a_warning_not_an_error(self):
        from cqc_lem.app.engagement.outreach import automate_appreciation_dms_for_user
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited

        with patch(f"{_OUT}.get_user_password_pair_by_id", return_value=("a@b.c", "pw")), \
             patch(f"{_OUT}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
             patch(f"{_OUT}.login_to_linkedin",
                   side_effect=LinkedInRateLimited(
                       "LinkedIn login challenge for this account was unsolvable and is cooling "
                       "down for ~17788s before the next attempt.")), \
             patch(f"{_OUT}.quit_gracefully"), \
             patch(f"{_OUT}.log_warning") as warning, \
             patch(f"{_OUT}.log_error") as error:
            result = automate_appreciation_dms_for_user.run(user_id=1)

        error.assert_not_called()
        warning.assert_called_once()
        assert result["status"] == "rate_limited"
        assert "rate limited" in result["message"].lower()


class TestTheResultReportsWhatWasSent:
    """Issue #2096: the lane answered "Appreciation DMs Sent" 44 of 44 times while
    `appreciation_touches` held 0 rows. The result carries counts, and a pass that sent nothing
    says so.
    """

    def _run(self, accepted=None, recommenders=None, collaborators=None, dispatched=0):
        from cqc_lem.app.engagement.outreach import automate_appreciation_dms_for_user
        with patch(f"{_OUT}.get_user_password_pair_by_id", return_value=("a@b.c", "pw")), \
             patch(f"{_OUT}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())) as pair, \
             patch(f"{_OUT}.login_to_linkedin"), \
             patch(f"{_OUT}.quit_gracefully"), \
             patch(f"{_OUT}.load_profile_for_user", return_value=MagicMock(profile_url="")), \
             patch(f"{_OUT}.accept_connection_request", return_value=accepted or {}), \
             patch(f"{_OUT}._appreciation_dm_budget", return_value=20), \
             patch(f"{_OUT}._dispatch_appreciation_dms", return_value=dispatched), \
             patch(f"{_OUT}.get_recent_recommendations", return_value=recommenders), \
             patch(f"{_OUT}.get_recent_collaborators", return_value=collaborators):
            result = automate_appreciation_dms_for_user.run(user_id=1)
        return result, pair

    def test_zero_found_is_a_no_op_that_never_says_sent(self):
        result, _ = self._run()
        assert result["status"] == "no_op"
        assert result["sent"] == 0
        assert result["found"] == 0
        assert "Sent" not in str(result)

    def test_found_but_nothing_dispatched_is_still_a_no_op(self):
        result, _ = self._run(recommenders={"https://li/in/a": "Ann"})
        assert result["status"] == "no_op"
        assert result["found"] == 1
        assert result["sent"] == 0

    def test_dispatches_are_counted_across_sources(self):
        result, _ = self._run(accepted={"https://li/in/a": "Ann"},
                              recommenders={"https://li/in/b": "Bo"},
                              collaborators={"https://li/in/c": "Cy"}, dispatched=1)
        assert result["status"] == "sent"
        assert result["found"] == 3
        assert result["sent"] == 3

    def test_the_session_requests_images(self):
        _, pair = self._run()
        assert pair.call_args.kwargs["needs_images"] is True

    def test_an_unexpected_failure_is_an_error_result(self):
        from cqc_lem.app.engagement.outreach import automate_appreciation_dms_for_user
        with patch(f"{_OUT}.get_user_password_pair_by_id", return_value=("a@b.c", "pw")), \
             patch(f"{_OUT}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
             patch(f"{_OUT}.login_to_linkedin", side_effect=RuntimeError("boom")), \
             patch(f"{_OUT}.quit_gracefully"), \
             patch(f"{_OUT}.log_error"):
            result = automate_appreciation_dms_for_user.run(user_id=1)
        assert result["status"] == "error"
        assert result["sent"] == 0


class TestAppreciationDmModeReview:
    """Issue #2664: `appreciation_dm_mode=pre_review` files a PENDING draft instead of sending."""

    def _dispatch(self, allows: bool, dm_id=9):
        from cqc_lem.app.engagement.outreach import _dispatch_appreciation_dms
        with patch(f"{_OUT}.may_auto_approve", return_value=allows), \
             patch(f"{_OUT}.has_appreciation_touch", return_value=False), \
             patch(f"{_OUT}.claim_appreciation_touch", return_value=True), \
             patch(f"{_OUT}.build_dm_from_template", return_value="Thanks Jane!"), \
             patch(f"{_OUT}.insert_scheduled_dm", return_value=dm_id) as ins, \
             patch(f"{_OUT}.send_private_dm") as send, \
             patch(f"{_OUT}.enqueue_next_followup") as enq:
            sent = _dispatch_appreciation_dms(
                1, MagicMock(), "recommendation_received",
                {"https://www.linkedin.com/in/jane": "Jane Doe"})
        return sent, ins, send, enq

    def test_pre_review_files_pending_and_starts_no_ladder(self):
        from cqc_lem.utilities.db import SCHEDULED_DM_SOURCE_APPRECIATION, ScheduledDmStatus
        sent, ins, send, enq = self._dispatch(False)
        assert sent == 1
        send.apply_async.assert_not_called()
        enq.assert_not_called()
        assert ins.call_args.kwargs["status"] is ScheduledDmStatus.PENDING
        assert ins.call_args.kwargs["source"] == SCHEDULED_DM_SOURCE_APPRECIATION

    def test_auto_approve_sends_directly(self):
        sent, ins, send, enq = self._dispatch(True)
        assert sent == 1
        send.apply_async.assert_called_once()
        enq.assert_called_once()
        ins.assert_not_called()

    def test_a_failed_insert_counts_nothing(self):
        sent, _ins, send, _enq = self._dispatch(False, dm_id=None)
        assert sent == 0
        send.apply_async.assert_not_called()
