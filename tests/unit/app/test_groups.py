"""Unit tests for Groups engagement (enumeration, commenting, posting, dispatchers)."""

from unittest.mock import MagicMock, call, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from selenium.common.exceptions import WebDriverException

from cqc_lem.app.task_outcome import LaneTaskFailed
from cqc_lem.platform.db.enums import GroupPostDraftStatus

pytestmark = pytest.mark.unit

_FEED = "cqc_lem.app.engagement.feed"
_RS = "cqc_lem.app.run_scheduler"
_DB = "cqc_lem.utilities.db"
_ZW = "cqc_lem.utilities.linkedin.zero_walk"


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch(f"{_FEED}.time.sleep"):
        yield


def _clock(*values):
    """A `time.time` stand-in that walks the given instants and then holds the last one.

    Holding rather than raising StopIteration keeps a test pinned to the behaviour it is asserting,
    instead of failing on however many clock reads the code happens to make after the interesting one.
    """
    remaining = list(values)
    held = {"v": values[-1]}

    def _now():
        if remaining:
            held["v"] = remaining.pop(0)
        return held["v"]

    return _now


class TestUserGroupsDB:
    def test_upsert_and_enabled_and_bulk(self, fake_cursor):
        conn, cur = fake_cursor(fetch_all=[("123",), ("456",)])
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_enabled_group_ids, set_groups_enabled, upsert_user_group
            assert upsert_user_group(1, "123", "Growth Group") is True
            assert get_enabled_group_ids(1) == ["123", "456"]
            assert set_groups_enabled(1, {"123": False, "456": True}) is True

    def test_bare_bool_payload_only_touches_engagement(self, fake_cursor):
        """The pre-#769 SPA bundle still sends {group_id: bool} — that must not reset post_enabled."""
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import set_groups_enabled
            assert set_groups_enabled(1, {"123": False}) is True
        sql = cur.execute.call_args[0][0]
        assert "enabled=%s" in sql and "post_enabled" not in sql
        assert cur.execute.call_args[0][1] == (0, 1, "123")

    def test_dict_payload_writes_both_flags(self, fake_cursor):
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import set_groups_enabled
            assert set_groups_enabled(1, {"123": {"enabled": True, "post_enabled": False}}) is True
        sql, params = cur.execute.call_args[0][0], cur.execute.call_args[0][1]
        assert "enabled=%s" in sql and "post_enabled=%s" in sql
        assert params == (1, 0, 1, "123")

    def test_empty_group_state_writes_nothing(self, fake_cursor):
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import set_groups_enabled
            assert set_groups_enabled(1, {"123": {}}) is True
        cur.execute.assert_not_called()

    def test_disable_switches_engagement_off_without_deleting_the_row(self, fake_cursor):
        """#1487: the user has to be able to turn it back on, so the row survives and post_enabled is untouched."""
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import disable_user_groups
            assert disable_user_groups(1, ["77427", "60878"], reason="recommendation_rail") is True
        sql, params = cur.execute.call_args[0][0], cur.execute.call_args[0][1]
        assert "UPDATE user_groups SET enabled=0" in sql
        assert "DELETE" not in sql.upper() and "post_enabled" not in sql
        assert "group_id IN (%s,%s)" in sql
        assert params == (1, "77427", "60878")

    def test_a_disable_names_the_user_and_the_groups_it_switched_off(self, fake_cursor):
        conn, _ = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn), \
             patch("cqc_lem.platform.db.repositories.groups.log_info") as info:
            from cqc_lem.utilities.db import disable_user_groups
            disable_user_groups(9, ["77427"], reason="join_control_on_group_page")
        assert info.call_args.kwargs["user_id"] == 9
        assert info.call_args.kwargs["group_ids"] == "77427"
        assert info.call_args.kwargs["reason"] == "join_control_on_group_page"

    def test_disabling_nothing_writes_nothing(self, fake_cursor):
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import disable_user_groups
            assert disable_user_groups(1, []) is False
            assert disable_user_groups(1, ["", None]) is False
        cur.execute.assert_not_called()

    def test_a_disabled_group_is_still_listed_for_the_account_ui(self, fake_cursor):
        """`enabled=0` has to stay visible — a deleted row is a switch the user can never flip back."""
        conn, cur = fake_cursor(fetch_all=[{"group_id": "77427", "group_name": "Off", "enabled": 0,
                                            "post_enabled": 0, "last_posted_at": None}])
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_user_groups
            rows = get_user_groups(1)
        assert rows == [{"group_id": "77427", "group_name": "Off", "enabled": False,
                         "post_enabled": False, "last_posted_at": None}]
        assert "WHERE user_id=%s" in cur.execute.call_args[0][0]
        assert "enabled=1" not in cur.execute.call_args[0][0]

    def test_next_group_for_post_is_least_recently_posted(self, fake_cursor):
        conn, cur = fake_cursor(fetch_one={"group_id": "456", "group_name": "Sales"})
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_next_group_for_post
            assert get_next_group_for_post(1) == {"group_id": "456", "group_name": "Sales"}
        sql = cur.execute.call_args[0][0]
        # Posting is gated on post_enabled ALONE — a group can take posts without being commented in.
        assert "post_enabled=1" in sql and "enabled=1" not in sql.replace("post_enabled=1", "")
        # Never-TRIED groups sort first, then oldest first. Ordering is on the run column, not the
        # success column — an unpostable group must not be "next" forever (issue #858).
        assert "COALESCE(last_post_run_at, last_posted_at) IS NULL DESC" in sql
        assert "COALESCE(last_post_run_at, last_posted_at) ASC" in sql

    def test_next_group_for_post_none_when_nothing_opted_in(self, fake_cursor):
        conn, cur = fake_cursor(fetch_one=None)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_next_group_for_post
            assert get_next_group_for_post(1) is None

    def test_record_group_post_stamps_the_row(self, fake_cursor):
        """A successful post is also a run, so both columns advance."""
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import record_group_post
            assert record_group_post(1, "123") is True
        sql = cur.execute.call_args[0][0]
        assert "last_posted_at=NOW()" in sql and "last_post_run_at=NOW()" in sql
        assert cur.execute.call_args[0][1] == (1, "123")

    def test_record_group_post_run_never_claims_a_post(self, fake_cursor):
        """Issue #858: a try advances the rotation without pretending anything shipped."""
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import record_group_post_run
            assert record_group_post_run(1, "123") is True
        sql = cur.execute.call_args[0][0]
        assert "last_post_run_at=NOW()" in sql and "last_posted_at" not in sql.replace(
            "last_post_run_at", "")
        assert cur.execute.call_args[0][1] == (1, "123")

    def test_record_group_post_run_failure_is_visible(self, fake_cursor):
        """A lost stamp leaves the group least-recently-tried — i.e. it re-creates the starvation —
        and the caller can do nothing with the False, so the failure has to log at ERROR.
        """
        import mysql.connector
        conn, cur = fake_cursor()
        cur.execute.side_effect = mysql.connector.Error("connection gone")
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn), \
             patch("cqc_lem.platform.db.repositories.groups.log_error") as logged:
            from cqc_lem.utilities.db import record_group_post_run
            assert record_group_post_run(1, "123") is False
        logged.assert_called_once()
        assert logged.call_args.kwargs["user_id"] == 1

    def test_enabled_group_ids_order_least_recently_walked_first(self, fake_cursor):
        """Issue #1719: no ORDER BY meant the comment walk always started from the same row order.

        A user with more enabled groups than one run covers had the SAME tail groups skipped
        forever. NULL (never walked) sorts first, oldest walked next.
        """
        conn, cur = fake_cursor(fetch_all=[("123",), ("456",)])
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_enabled_group_ids
            assert get_enabled_group_ids(1) == ["123", "456"]
        sql = cur.execute.call_args[0][0]
        assert "last_comment_run_at IS NULL DESC" in sql
        assert "last_comment_run_at ASC" in sql

    def test_record_group_comment_run_stamps_the_row(self, fake_cursor):
        """Issue #1719: mirrors `record_group_post_run` (#858) for the commenting lane.

        Stamped whether or not a comment landed, so an empty feed still moves to the back of the
        rotation.
        """
        conn, cur = fake_cursor()
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import record_group_comment_run
            assert record_group_comment_run(1, "123") is True
        sql = cur.execute.call_args[0][0]
        assert "last_comment_run_at=NOW()" in sql
        assert cur.execute.call_args[0][1] == (1, "123")

    def test_record_group_comment_run_failure_is_visible(self, fake_cursor):
        import mysql.connector
        conn, cur = fake_cursor()
        cur.execute.side_effect = mysql.connector.Error("connection gone")
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn), \
             patch("cqc_lem.platform.db.repositories.groups.log_error") as logged:
            from cqc_lem.utilities.db import record_group_comment_run
            assert record_group_comment_run(1, "123") is False
        logged.assert_called_once()
        assert logged.call_args.kwargs["user_id"] == 1


class TestGroupPostDraftDB:
    def test_create_returns_the_new_id(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import create_group_post_draft
            assert create_group_post_draft(1, "g1", "  An insight.  ", group_name="AI") == 7
        assert cur.execute.call_args[0][1] == (1, "g1", "AI", "An insight.", "ready")

    def test_create_refuses_empty_text(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import create_group_post_draft
            assert create_group_post_draft(1, "g1", "   ") is None
        cur.execute.assert_not_called()

    def test_open_draft_reads_only_the_ready_row(self, fake_cursor):
        conn, cur = fake_cursor(fetch_one={"id": 7, "user_id": 1, "group_id": "g1",
                                          "group_name": "AI", "content": "x", "status": "ready",
                                          "created_at": None, "updated_at": None,
                                          "published_at": None}, lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_open_group_post_draft
            assert get_open_group_post_draft(1)["id"] == 7
        assert cur.execute.call_args[0][1] == (1, "ready")

    def test_open_draft_is_none_when_nothing_is_queued(self, fake_cursor):
        conn, _ = fake_cursor(fetch_one=None, lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_open_group_post_draft
            assert get_open_group_post_draft(1) is None

    def test_publishing_stamps_the_ship_time_with_the_status(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import GroupPostDraftStatus, update_group_post_draft
            assert update_group_post_draft(7, status=GroupPostDraftStatus.PUBLISHED) is True
        sql = cur.execute.call_args[0][0]
        assert "status = %s" in sql and "published_at = NOW()" in sql
        assert cur.execute.call_args[0][1] == ("published", 7)

    def test_skipping_never_claims_a_ship_time(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import GroupPostDraftStatus, update_group_post_draft
            assert update_group_post_draft(7, status=GroupPostDraftStatus.SKIPPED) is True
        assert "published_at" not in cur.execute.call_args[0][0]

    def test_edit_writes_the_trimmed_text(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import update_group_post_draft
            assert update_group_post_draft(7, content="  my words  ") is True
        assert cur.execute.call_args[0][1] == ("my words", 7)

    def test_update_with_nothing_to_write_is_a_no_op(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import update_group_post_draft
            assert update_group_post_draft(7) is False
        cur.execute.assert_not_called()

    def test_attaching_media_writes_the_kind_alongside_the_url(self, fake_cursor):
        """A row can never say "there is media" without saying what it is (issue #1224).

        The publish run reads the kind to decide what it is handing the composer.
        """
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import GroupPostMediaType, update_group_post_draft
            assert update_group_post_draft(7, media_url="http://x/api/assets?file_name=a.png",
                                           media_type=GroupPostMediaType.IMAGE) is True
        assert cur.execute.call_args[0][1] == ("http://x/api/assets?file_name=a.png", "image", 7)

    def test_clearing_media_is_distinct_from_saying_nothing_about_it(self, fake_cursor):
        """The three-valued `media_url`: an explicit None detaches, an OMITTED one changes nothing.

        A text edit that dropped the author's image a minute after they attached it is the bug this
        shape exists to prevent.
        """
        conn, cur = fake_cursor(lastrowid=7)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import update_group_post_draft
            assert update_group_post_draft(7, media_url=None) is True
            assert cur.execute.call_args[0][1] == (None, None, 7)

            cur.execute.reset_mock()
            assert update_group_post_draft(7, content="just the text") is True
        assert "media_url" not in cur.execute.call_args[0][0]

    def test_the_studio_sees_a_skipped_draft_so_it_can_be_restored(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7,
                                fetch_one={"id": 7, "user_id": 1, "group_id": "g1",
                                           "group_name": "AI", "content": "x", "status": "skipped",
                                           "media_url": None, "media_type": None,
                                           "created_at": None, "updated_at": None,
                                           "published_at": None})
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_current_group_post_draft
            assert get_current_group_post_draft(1)["status"] == "skipped"
        assert cur.execute.call_args[0][1] == (1, "ready", "skipped", "ready")
        # An open draft outranks a skipped one whatever the ids say, so restoring an old skip can
        # never hide the post that is about to ship.
        assert "ORDER BY status = %s DESC" in cur.execute.call_args[0][0]

    def test_the_studio_never_sees_a_published_or_failed_draft(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7, fetch_one=None)
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_current_group_post_draft
            assert get_current_group_post_draft(1) is None
        assert "published" not in cur.execute.call_args[0][1]
        assert "failed" not in cur.execute.call_args[0][1]

    def test_only_the_users_own_two_statuses_are_settable_from_the_spa(self):
        from cqc_lem.utilities.db import GroupPostDraftStatus
        assert [str(s) for s in GroupPostDraftStatus.user_settable()] == ["ready", "skipped"]

    def test_post_enabled_ids_read_the_posting_flag_not_the_commenting_one(self, fake_cursor):
        conn, cur = fake_cursor(lastrowid=7, fetch_all=[("g1",), ("g2",)])
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_post_enabled_group_ids
            assert get_post_enabled_group_ids(1) == ["g1", "g2"]
        assert "post_enabled=1" in cur.execute.call_args[0][0]

    def test_an_unreadable_switch_answers_unknown_not_opted_out(self, fake_cursor):
        """[] means "no group takes posts", which CANCELS a reviewed draft — a failed read must
        never be able to say that, so it answers None.
        """
        import mysql.connector
        conn, cur = fake_cursor(lastrowid=7)
        cur.execute.side_effect = mysql.connector.Error("db down")
        with patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn):
            from cqc_lem.utilities.db import get_post_enabled_group_ids
            assert get_post_enabled_group_ids(1) is None


class TestDraftGroupPost:
    def test_writes_the_draft_for_that_group_without_a_browser(self):
        """Issue #932: the text is written days ahead off the CACHED profile — no Chrome session."""
        from cqc_lem.app.engagement.feed import auto_draft_group_post
        with patch(f"{_FEED}.get_open_group_post_draft", return_value=None), \
             patch(f"{_FEED}.load_profile_for_user", return_value=MagicMock()), \
             patch(f"{_FEED}.get_engagement_preferences",
                   return_value={"group_post_mode": "auto_approve"}), \
             patch(f"{_FEED}.get_or_create_profile_synthesis", return_value="synth"), \
             patch(f"{_FEED}.generate_group_post", return_value="A useful insight.") as gen, \
             patch(f"{_FEED}.create_group_post_draft", return_value=11) as create, \
             patch(f"{_FEED}.get_current_profile") as gcp:
            result = auto_draft_group_post.run(user_id=1, group_id="g1", group_name="AI Leaders")
        assert result == "Drafted group post 11"
        gcp.assert_not_called()
        assert gen.call_args.kwargs["group_name"] == "AI Leaders"
        create.assert_called_once_with(1, "g1", "A useful insight.", group_name="AI Leaders",
                                       status=GroupPostDraftStatus.READY)

    @pytest.mark.parametrize("prefs,env,expected", [
        ({}, None, GroupPostDraftStatus.SKIPPED),
        ({"group_post_mode": "pre_review"}, None, GroupPostDraftStatus.SKIPPED),
        ({"group_post_mode": "auto_approve"}, None, GroupPostDraftStatus.READY),
        ({"group_post_mode": "auto_approve"}, "off", GroupPostDraftStatus.SKIPPED),
        ({"group_post_mode": "auto_approve"}, "true", GroupPostDraftStatus.READY),
    ])
    def test_group_post_mode_decides_ready_or_held(self, monkeypatch, prefs, env, expected):
        """Issue #2624: pre_review stores the draft SKIPPED (restorable, never published)."""
        from cqc_lem.app.engagement.feed import auto_draft_group_post
        if env is None:
            monkeypatch.delenv("GROUP_POST_AUTO_APPROVE", raising=False)
        else:
            monkeypatch.setenv("GROUP_POST_AUTO_APPROVE", env)
        with patch(f"{_FEED}.get_open_group_post_draft", return_value=None), \
             patch(f"{_FEED}.load_profile_for_user", return_value=MagicMock()), \
             patch(f"{_FEED}.get_engagement_preferences", return_value=prefs), \
             patch(f"{_FEED}.get_or_create_profile_synthesis", return_value="synth"), \
             patch(f"{_FEED}.generate_group_post", return_value="A useful insight."), \
             patch(f"{_FEED}.create_group_post_draft", return_value=11) as create:
            auto_draft_group_post.run(user_id=1, group_id="g1", group_name="AI")
        assert create.call_args.kwargs["status"] == expected

    def test_an_unpublished_draft_is_never_replaced(self):
        """The waiting draft may already carry the user's edits — a second generation would bin them."""
        from cqc_lem.app.engagement.feed import auto_draft_group_post
        with patch(f"{_FEED}.get_open_group_post_draft", return_value={"id": 3}), \
             patch(f"{_FEED}.generate_group_post") as gen, \
             patch(f"{_FEED}.create_group_post_draft") as create:
            result = auto_draft_group_post.run(user_id=1, group_id="g1")
        assert "already awaiting review" in result
        gen.assert_not_called()
        create.assert_not_called()

    def test_no_cached_profile_skips_quietly(self):
        from cqc_lem.app.engagement.feed import auto_draft_group_post
        with patch(f"{_FEED}.get_open_group_post_draft", return_value=None), \
             patch(f"{_FEED}.load_profile_for_user", return_value=None), \
             patch(f"{_FEED}.generate_group_post") as gen, \
             patch(f"{_FEED}.log_warning") as warned:
            result = auto_draft_group_post.run(user_id=1, group_id="g1")
        assert result == "No cached profile to draft from"
        gen.assert_not_called()
        warned.assert_not_called()

    def test_empty_generation_stores_nothing(self):
        from cqc_lem.app.engagement.feed import auto_draft_group_post
        with patch(f"{_FEED}.get_open_group_post_draft", return_value=None), \
             patch(f"{_FEED}.load_profile_for_user", return_value=MagicMock()), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_or_create_profile_synthesis", return_value="synth"), \
             patch(f"{_FEED}.generate_group_post", return_value="   "), \
             patch(f"{_FEED}.create_group_post_draft") as create:
            result = auto_draft_group_post.run(user_id=1, group_id="g1")
        assert result == "No group post generated"
        create.assert_not_called()


def _directory_driver(rows, crosscheck_hits: int = 0):
    """A driver whose `/groups/` read answers with `rows` and whose page renders `crosscheck_hits` group rows.

    `execute_script` serves the scroll calls (which return None) and then the directory read; the
    zero-walk cross-check goes through `find_elements`, so the two reads stay independent here
    exactly as they are on the page.
    """
    driver = MagicMock()
    driver.execute_script.side_effect = lambda script, *a: rows if "compareDocumentPosition" in script else None
    driver.find_elements.return_value = [MagicMock()] * crosscheck_hits
    return driver


class TestEnumerateJoinedGroups:
    """#1316: `/groups/` renders the joined list and a recommendation rail with identical hrefs."""

    def test_a_recommended_group_is_never_stored_as_a_membership(self):
        from cqc_lem.app.engagement.feed import _enumerate_joined_groups
        driver = _directory_driver([
            ["3063585", "Data Science Community (moderated)", "Groups listing"],
            ["10529815", "C2C and W2 positions", "Groups you might be interested in"],
            ["154024", "WordPress", "Groups you might be interested in"],
        ])
        assert _enumerate_joined_groups(driver) == [("3063585", "Data Science Community (moderated)")]

    def test_a_row_no_heading_could_be_attributed_to_is_kept(self):
        """A row no heading could be attributed to is kept.

        Dropping on an unreadable section would empty the sync the first time LinkedIn re-words a
        heading — the same silent failure, pointed the other way.
        """
        from cqc_lem.app.engagement.feed import _enumerate_joined_groups
        driver = _directory_driver([["77427", "A group", ""], ["99", "Another", None]])
        assert _enumerate_joined_groups(driver) == [("77427", "A group"), ("99", "Another")]

    def test_zero_joined_groups_is_drift_when_the_page_still_renders_rows(self):
        """The tripwire this issue exists for.

        A filter that swallowed the joined list, or an id shape that rotated, must not read as
        "this user is in no groups".
        """
        from cqc_lem.app.engagement import feed
        driver = _directory_driver([["10529815", "Offered", "Groups you might be interested in"]],
                                   crosscheck_hits=50)
        with patch(f"{_ZW}.log_warning") as warn:
            assert feed._enumerate_joined_groups(driver, user_id=1) == []
        assert warn.called
        assert driver.find_elements.call_args[0][1] == feed._GROUPS_DIRECTORY_CROSSCHECK_SEL

    def test_zero_on_a_page_that_renders_no_rows_either_is_a_quiet_day(self):
        from cqc_lem.app.engagement.feed import _enumerate_joined_groups
        driver = _directory_driver([], crosscheck_hits=0)
        with patch(f"{_ZW}.log_warning") as warn:
            assert _enumerate_joined_groups(driver, user_id=1) == []
        warn.assert_not_called()

    def test_a_non_empty_walk_never_pays_for_the_crosscheck(self):
        from cqc_lem.app.engagement.feed import _enumerate_joined_groups
        driver = _directory_driver([["1", "A", "Groups listing"]], crosscheck_hits=50)
        with patch(f"{_ZW}.log_warning") as warn:
            assert _enumerate_joined_groups(driver) == [("1", "A")]
        driver.find_elements.assert_not_called()
        warn.assert_not_called()

    def test_the_reading_keeps_the_recommended_ids_the_walk_dropped(self):
        """#1487 reconciles against them, so "the page called this an offer" cannot be thrown away."""
        from cqc_lem.app.engagement.feed import _read_groups_directory
        driver = _directory_driver([
            ["3063585", "Data Science Community", "Groups listing"],
            ["10529815", "C2C and W2 positions", "Groups you might be interested in"],
            ["77427", "Unattributed", ""],
        ])
        reading = _read_groups_directory(driver)
        assert reading.joined == [("3063585", "Data Science Community"), ("77427", "Unattributed")]
        # A row no heading could be attributed to is NOT a recommendation either — it is unanswered.
        assert reading.recommended == ["10529815"]


class TestSyncUserGroups:
    def test_login_timeout_is_a_skip_not_an_error(self):
        """Issue #2884: `TimeoutException: Finding Username Field` already warned in the session."""
        from selenium.common import TimeoutException

        from cqc_lem.app.engagement.feed import auto_sync_user_groups
        with patch(f"{_FEED}.get_current_profile",
                   side_effect=TimeoutException("Finding Username Field")), \
             patch(f"{_FEED}.log_error") as err, \
             patch(f"{_FEED}._read_groups_directory") as walk:
            result = auto_sync_user_groups.run(user_id=1)
        err.assert_not_called()
        walk.assert_not_called()
        assert "login did not complete" in str(result)

    def test_other_timeout_still_errors(self):
        from selenium.common import TimeoutException

        from cqc_lem.app.engagement.feed import auto_sync_user_groups
        with patch(f"{_FEED}.get_current_profile", side_effect=TimeoutException("Page load")), \
             patch(f"{_FEED}.log_error") as err:
            result = auto_sync_user_groups.run(user_id=1)
        err.assert_called_once()
        assert str(result).startswith("Failed")

    def test_upserts_enumerated(self):
        from cqc_lem.app.engagement.feed import GroupsDirectoryReading, auto_sync_user_groups
        reading = GroupsDirectoryReading(joined=[("1", "A"), ("2", "B")], recommended=[])
        with patch(f"{_FEED}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}._read_groups_directory", return_value=reading), \
             patch(f"{_FEED}._reconcile_stored_groups", return_value=[]), \
             patch(f"{_FEED}.upsert_user_group") as up, patch(f"{_FEED}.quit_gracefully"):
            result = auto_sync_user_groups.run(user_id=1)
        assert up.call_count == 2 and result == "Synced 2 group(s)"

    def test_the_walk_is_told_whose_sync_it_is(self):
        """A drift warning nobody can attribute to a user is a defect report with no subject."""
        from cqc_lem.app.engagement.feed import GroupsDirectoryReading, auto_sync_user_groups
        with patch(f"{_FEED}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}._read_groups_directory",
                   return_value=GroupsDirectoryReading(joined=[], recommended=[])) as walk, \
             patch(f"{_FEED}._reconcile_stored_groups", return_value=[]), \
             patch(f"{_FEED}.upsert_user_group"), patch(f"{_FEED}.quit_gracefully"):
            auto_sync_user_groups.run(user_id=42)
        assert walk.call_args.kwargs["user_id"] == 42

    def test_the_reconcile_runs_on_the_same_walk_and_is_reported(self):
        """The sync's own answer has to say a group went quiet — that write is otherwise invisible."""
        from cqc_lem.app.engagement.feed import GroupsDirectoryReading, auto_sync_user_groups
        reading = GroupsDirectoryReading(joined=[("1", "A")], recommended=["9"])
        driver, wait = MagicMock(), MagicMock()
        with patch(f"{_FEED}.get_current_profile", return_value=(driver, wait, "e", MagicMock())), \
             patch(f"{_FEED}._read_groups_directory", return_value=reading), \
             patch(f"{_FEED}._reconcile_stored_groups", return_value=["9"]) as rec, \
             patch(f"{_FEED}.upsert_user_group"), patch(f"{_FEED}.quit_gracefully"):
            result = auto_sync_user_groups.run(user_id=7)
        assert rec.call_args[0] == (driver, wait, 7, reading)
        assert result == "Synced 1 group(s), disabled 1"

    def test_session_open_requests_needs_images(self):
        """Issue #1778: /groups/ is fastboot too, same as /messaging/* (#1774).

        Its `<img>` load events drive the client boot, so a bandwidth-saver session with images
        blocked never mounts `<main>` at all.
        """
        from cqc_lem.app.engagement.feed import GroupsDirectoryReading, auto_sync_user_groups
        with patch(f"{_FEED}.get_current_profile",
                  return_value=(MagicMock(), MagicMock(), "e", MagicMock())) as gcp, \
             patch(f"{_FEED}._read_groups_directory",
                   return_value=GroupsDirectoryReading(joined=[], recommended=[])), \
             patch(f"{_FEED}._reconcile_stored_groups", return_value=[]), \
             patch(f"{_FEED}.upsert_user_group"), patch(f"{_FEED}.quit_gracefully"):
            auto_sync_user_groups.run(user_id=1)
        assert gcp.call_args.kwargs["needs_images"] is True


class TestReconcileStoredGroups:
    """#1487: the rows the pre-#1316 sync already invented are still sitting `enabled=1`."""

    @staticmethod
    def _reading(joined=(("1", "A"),), recommended=()):
        from cqc_lem.app.engagement.feed import GroupsDirectoryReading
        return GroupsDirectoryReading(joined=list(joined), recommended=list(recommended))

    def _run(self, reading, stored, crosscheck_hits=None, membership=None):
        """Drive the reconcile with the DB and the group-page confirmation stubbed out.

        The cross-check defaults to ONE control per joined row, which is what the live page renders
        (50 for 50 rows on 2026-08-14) — a fixed number would make every reading look like drift.
        """
        from cqc_lem.app.engagement import feed
        if crosscheck_hits is None:
            crosscheck_hits = len(reading.joined)
        driver, wait = MagicMock(), MagicMock()
        driver.find_elements.return_value = [MagicMock()] * max(crosscheck_hits, 0)
        if crosscheck_hits < 0:
            driver.find_elements.side_effect = WebDriverException("no session")
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=list(stored)), \
             patch(f"{_FEED}.disable_user_groups", return_value=True) as disable, \
             patch(f"{_FEED}._confirm_group_membership",
                   side_effect=lambda d, w, gid, user_id=None: (membership or {}).get(gid, "unknown")) as confirm:
            disabled = feed._reconcile_stored_groups(driver, wait, 1, reading)
        return disabled, disable, confirm

    def test_a_walk_that_enumerated_nothing_disables_nothing(self):
        """The fail-closed floor: a directory that would not render is not evidence of leaving."""
        disabled, disable, confirm = self._run(self._reading(joined=()), stored=["77427"])
        assert disabled == []
        disable.assert_not_called()
        confirm.assert_not_called()

    def test_an_unreadable_crosscheck_disables_nothing(self):
        disabled, disable, _ = self._run(self._reading(recommended=["9"]), stored=["9"],
                                         crosscheck_hits=-1)
        assert disabled == []
        disable.assert_not_called()

    def test_a_blind_crosscheck_is_drift_and_still_disables_nothing(self):
        """A tripwire that sees no rows on a page the walk read is the #1316 `crosscheck_blind` finding."""
        from cqc_lem.app.engagement import feed
        driver, wait = MagicMock(), MagicMock()
        driver.find_elements.return_value = []
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["9"]), \
             patch(f"{_FEED}.disable_user_groups") as disable, \
             patch(f"{_FEED}.log_warning") as warn:
            assert feed._reconcile_stored_groups(driver, wait, 1,
                                                 self._reading(recommended=["9"])) == []
        disable.assert_not_called()
        assert warn.called

    def test_a_stored_group_the_page_files_under_a_recommendation_is_disabled(self):
        disabled, disable, confirm = self._run(self._reading(recommended=["10529815"]),
                                               stored=["1", "10529815"])
        assert disabled == ["10529815"]
        assert disable.call_args[0][:2] == (1, ["10529815"])
        assert disable.call_args.kwargs["reason"] == "recommendation_rail"
        # The page SAID it is an offer, so nothing has to be asked twice.
        confirm.assert_not_called()

    def test_absence_from_one_walk_is_never_enough_on_its_own(self):
        """The walk scrolls a fixed distance and caps at 60 anchors — absence can be lazy-load."""
        disabled, disable, confirm = self._run(self._reading(), stored=["1", "77427"],
                                               membership={"77427": "member"})
        assert disabled == []
        disable.assert_not_called()
        assert confirm.call_count == 1

    @pytest.mark.parametrize("answer,expected", [("not_member", ["77427"]), ("member", []),
                                                 ("pending", []), ("unknown", [])])
    def test_only_a_group_page_that_says_not_member_disables_an_absent_row(self, answer, expected):
        disabled, disable, _ = self._run(self._reading(), stored=["1", "77427"],
                                         membership={"77427": answer})
        assert disabled == expected
        assert disable.called is bool(expected)
        if expected:
            assert disable.call_args.kwargs["reason"] == "join_control_on_group_page"

    def test_a_group_still_enumerated_is_never_confirmed_or_disabled(self):
        disabled, disable, confirm = self._run(self._reading(joined=[("1", "A"), ("2", "B")]),
                                               stored=["1", "2"])
        assert disabled == []
        confirm.assert_not_called()
        disable.assert_not_called()

    def test_the_confirmation_cap_is_reported_rather_than_silently_dropped(self):
        from cqc_lem.app.engagement import feed
        stored = [str(n) for n in range(100, 100 + feed.GROUP_RECONCILE_MAX_CONFIRMATIONS + 3)]
        with patch(f"{_FEED}.log_debug") as debug:
            _, _, confirm = self._run(self._reading(), stored=stored)
        assert confirm.call_count == feed.GROUP_RECONCILE_MAX_CONFIRMATIONS
        assert any("left unconfirmed" in str(c.args[0]) for c in debug.call_args_list)

    def test_the_capped_run_draws_from_the_whole_backlog_not_its_head(self):
        """A fixed head re-asks the same ids weekly, so a tail behind the cap is never reached."""
        from cqc_lem.app.engagement import feed
        cap = feed.GROUP_RECONCILE_MAX_CONFIRMATIONS
        stored = [str(n) for n in range(100, 100 + cap + 3)]
        with patch(f"{_FEED}.random.sample", side_effect=lambda pop, k: list(pop)[-k:]) as sample:
            _, _, confirm = self._run(self._reading(), stored=stored)
        assert sample.call_args[0] == (stored, cap)
        assert [c.args[2] for c in confirm.call_args_list] == stored[-cap:]

    def test_a_backlog_inside_the_cap_is_not_sampled_at_all(self):
        from cqc_lem.app.engagement import feed
        stored = [str(n) for n in range(100, 100 + feed.GROUP_RECONCILE_MAX_CONFIRMATIONS)]
        with patch(f"{_FEED}.random.sample") as sample:
            _, _, confirm = self._run(self._reading(), stored=stored)
        sample.assert_not_called()
        assert confirm.call_count == len(stored)

    def test_a_walk_that_kept_fewer_joined_rows_than_the_page_renders_disables_none_on_the_heading(self):
        """A re-worded joined heading files memberships as offers — the cross-check counts them."""
        disabled, disable, confirm = self._run(
            self._reading(joined=[("1", "A")], recommended=["77427"]),
            stored=["1", "77427"], crosscheck_hits=2, membership={"77427": "member"})
        assert disabled == []
        disable.assert_not_called()
        # Demoted to the absent population, so the group's OWN page is the evidence instead.
        assert confirm.call_count == 1

    def test_a_walk_that_ran_out_of_anchors_is_not_read_as_heading_drift(self):
        """The 60-anchor cap explains a short walk without anything having been mis-attributed."""
        from cqc_lem.app.engagement import feed
        joined = [(str(n), "G") for n in range(1, feed._GROUP_DIRECTORY_ANCHOR_CAP)]
        disabled, disable, confirm = self._run(
            feed.GroupsDirectoryReading(joined=joined, recommended=["77427"]),
            stored=["77427"], crosscheck_hits=len(joined) + 40)
        assert disabled == ["77427"]
        assert disable.call_args.kwargs["reason"] == "recommendation_rail"
        confirm.assert_not_called()

    def test_the_anchor_cap_constant_matches_the_walk(self):
        """Two copies of 60 that drift would make a full walk read as heading drift."""
        from cqc_lem.app.engagement import feed
        assert f"out.length >= {feed._GROUP_DIRECTORY_ANCHOR_CAP}" in feed._GROUP_DIRECTORY_JS

    def test_an_unreadable_enabled_list_reconciles_nothing(self):
        """`get_enabled_group_ids` answers [] on a DB blip, which must read as "nothing to do"."""
        disabled, disable, confirm = self._run(self._reading(), stored=[])
        assert disabled == []
        disable.assert_not_called()
        confirm.assert_not_called()


class TestGroupMembershipAnswer:
    """#1316 grounding: the live header carried NO membership control — the share box carried it."""

    @pytest.mark.parametrize("controls,share_box,expected", [
        ([], True, "member"),
        ([], False, "unknown"),
        (["Join"], False, "not_member"),
        (["Request to join"], False, "not_member"),
        (["Requested"], False, "pending"),
        (["Leave group"], False, "member"),
        # Both signals at once is a CONTRADICTION — the header scope reaching a rail card's Join —
        # and the disabling direction never wins one.
        (["Join"], True, "unknown"),
    ])
    def test_the_three_valued_answer(self, controls, share_box, expected):
        from cqc_lem.app.engagement.feed import _group_membership_answer
        assert _group_membership_answer(controls, share_box) == expected

    def test_a_group_whose_NAME_contains_join_is_not_read_as_not_member(self):
        """#1012 one layer down: a substring match makes the answer depend on the group's name."""
        from cqc_lem.app.engagement.feed import _group_membership_answer
        assert _group_membership_answer(["More options for Join the Data Guild"], True) == "member"

    def test_a_page_that_will_not_render_answers_unknown(self):
        from cqc_lem.app.engagement.feed import _confirm_group_membership
        driver = MagicMock()
        driver.get.side_effect = WebDriverException("gone")
        assert _confirm_group_membership(driver, MagicMock(), "77427", user_id=1) == "unknown"

    def test_the_confirmation_reads_the_header_and_clicks_nothing(self):
        from cqc_lem.app.engagement import feed
        driver, wait = MagicMock(), MagicMock()
        driver.execute_script.return_value = ["Join"]
        with patch(f"{_FEED}.find_first", return_value=None) as find:
            assert feed._confirm_group_membership(driver, wait, "77427") == "not_member"
        assert driver.get.call_args[0][0] == "https://www.linkedin.com/groups/77427/"
        assert find.call_args.kwargs["required"] is False
        driver.execute_script.assert_called_once_with(feed._GROUP_HEADER_CONTROLS_JS)


class TestCommentInGroups:
    def test_comments_each_enabled_group(self):
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=1) as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.quit_gracefully"):
            result = auto_comment_in_groups.run(user_id=1)
        assert cfi.call_count == 2 and "across 2 group" in result
        # Issue #1719: every reached group is stamped, whether or not it produced a comment, so
        # the next run's rotation moves past it instead of walking it first again.
        assert recorded.call_args_list == [call(1, "1"), call(1, "2")]

    def test_session_open_requests_needs_images(self):
        """Issue #1778: without images the group feed page never mounts `<main>` at all.

        That reads as indistinguishable from the account being restricted or the surface having
        changed.
        """
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1"]), \
             patch(f"{_FEED}.get_current_profile",
                  return_value=(MagicMock(), MagicMock(), "e", MagicMock())) as gcp, \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=0), \
             patch(f"{_FEED}.record_group_comment_run"), \
             patch(f"{_FEED}.quit_gracefully"):
            auto_comment_in_groups.run(user_id=1)
        assert gcp.call_args.kwargs["needs_images"] is True

    def test_login_timeout_is_a_noop_not_an_error(self):
        """Issue #2861: `TimeoutException: Finding Username Field` already warned in the session.

        The lane must not re-log it at ERROR (a second ungrouped $exception).
        """
        from selenium.common import TimeoutException

        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1"]), \
             patch(f"{_FEED}.get_current_profile",
                   side_effect=TimeoutException("Finding Username Field")), \
             patch(f"{_FEED}.log_error") as err, \
             patch(f"{_FEED}.comment_on_feed_inline") as cfi:
            result = auto_comment_in_groups.run(user_id=1)
        err.assert_not_called()
        cfi.assert_not_called()
        assert "login did not complete" in str(result)

    def test_a_group_page_that_never_rendered_is_skipped_not_counted_as_an_empty_feed(self):
        """Issue #1777: a group page can render NO `<main>` at all — a login wall, an interstitial.

        A live grounding run found this on a group id previously grounded working, while the home
        feed in the SAME session rendered normally. The feed engine's own zero-walk cross-check
        reads a FEED anchor, which answers zero on a page that never rendered too, so it must never
        be asked in the first place.
        """
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        driver.find_elements.return_value = []  # no <main> — the page did not render
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline") as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.quit_gracefully"):
            result = auto_comment_in_groups.run(user_id=1)
        cfi.assert_not_called()  # never asked the feed engine to grade a page that isn't there
        assert warned.call_count == 2  # once per group — recurrence is what escalates real drift
        assert "did not render" in warned.call_args.args[0]
        # Still stamped — an unrendered group rotates to the back exactly like an empty one, or a
        # stuck group would starve the walk (issue #1719).
        assert recorded.call_args_list == [call(1, "1"), call(1, "2")]
        assert "across 2 group" in result

    def test_no_enabled_groups(self):
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=[]), \
             patch(f"{_FEED}.get_current_profile") as gp:
            result = auto_comment_in_groups.run(user_id=1)
        assert "No enabled groups" in result
        gp.assert_not_called()

    def test_a_login_cooldown_is_a_skip_not_an_error(self):
        """Issue #1942: a login cooldown must skip, not file an ERROR.

        `get_current_profile` re-raises `LinkedInRateLimited` for a known, self-clearing back-off
        (429 breaker, manual pause, or this account's own challenge-unsolvable cooldown, #1920)
        after already logging it at WARNING. The old blanket `except Exception` here re-logged it
        at ERROR, filing a grouped $exception for a run that was never going to succeed until the
        cooldown clears on its own.
        """
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1"]), \
             patch(f"{_FEED}.get_current_profile",
                  side_effect=LinkedInRateLimited("cooling down for ~1044s")), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.log_error") as err:
            result = auto_comment_in_groups.run(user_id=1)
        assert "Skipped" in result and "rate limited" in result
        warned.assert_called_once()
        err.assert_not_called()

    def test_a_session_quit_out_from_under_the_run_ends_it_on_what_shipped(self):
        """Issue #988: a deploy recreates the containers once the drain window is spent, so a group
        walk that outlives it loses its browser. That is a routine release, not a defect — the run
        keeps the comments it already posted, logs INFO, and never raises.
        """
        from selenium.common import InvalidSessionIdException

        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        driver.get.side_effect = [None, InvalidSessionIdException("Unable to find session with ID: abc")]
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2", "3"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=2) as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.log_info") as info, \
             patch(f"{_FEED}.log_error") as err, \
             patch(f"{_FEED}.quit_gracefully") as quit_driver:
            result = auto_comment_in_groups.run(user_id=1)
        assert result == "Commented 2 time(s) before the browser session ended"
        assert cfi.call_count == 1  # the second group is unreachable on a dead session
        assert info.called and not err.called
        quit_driver.assert_called_once_with(driver)
        # Group "2" was never reached (dead session at `driver.get`), so it is NOT stamped — it
        # stays least-recently-walked and is next in line rather than skipped again.
        recorded.assert_called_once_with(1, "1")

    def test_a_crashed_tab_ends_the_run_in_failure_on_what_shipped(self):
        """Issue #1746: Chrome can kill the renderer behind a tab (usually an OOM after many group
        navigations in one session) without invalidating the session itself. No further navigation
        on that tab will succeed either, so the walk ends the same way a lost session does — keep
        what already shipped, warn (this IS an anomaly, unlike a routine deploy), never raise into
        an unhandled `$exception`.
        """
        from selenium.common import WebDriverException

        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        driver.get.side_effect = [
            None,
            WebDriverException("Message: tab crashed\n  (Session info: chrome=151.0.7922.108)"),
        ]
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2", "3"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=2) as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.log_error") as err, \
             patch(f"{_FEED}.quit_gracefully") as quit_driver, \
             pytest.raises(LaneTaskFailed, match="Commented 2 time\\(s\\) before the browser tab crashed"):
            # Ends the run in Celery FAILURE (#2097) — a raise the lane owns, filed by its warning.
            auto_comment_in_groups.run(user_id=1)
        assert cfi.call_count == 1  # the second group is unreachable on the crashed tab
        assert warned.called and not err.called
        quit_driver.assert_called_once_with(driver)
        # Group "2" was never reached, so it is NOT stamped — it stays least-recently-walked.
        recorded.assert_called_once_with(1, "1")

    def test_the_walk_hands_its_deadline_to_the_feed_engine(self):
        """Issue #1198: one slow group must not be able to spend the whole task budget.

        So the deadline goes INTO `comment_on_feed_inline`, not just around it.
        """
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}._group_walk_deadline", return_value=4000.0), \
             patch(f"{_FEED}.time.time", return_value=1000.0), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=1) as cfi, \
             patch(f"{_FEED}.record_group_comment_run"), \
             patch(f"{_FEED}.quit_gracefully"):
            auto_comment_in_groups.run(user_id=1)
        assert cfi.call_args.kwargs["deadline_ts"] == 4000.0

    def test_out_of_time_stops_between_groups_and_keeps_what_shipped(self):
        """Issue #1198: reaching the soft time limit kills the run mid-comment.

        So the walk stops itself first — remaining groups are skipped, the posted comments stand,
        and nothing raises.
        """
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2", "3"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}._group_walk_deadline", return_value=4000.0), \
             patch(f"{_FEED}.time.time", side_effect=_clock(1000.0, 1000.0, 9999.0)), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=2) as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.quit_gracefully") as quit_driver:
            result = auto_comment_in_groups.run(user_id=1)
        assert result == "Commented 2 time(s) across 1 group(s) before running out of time"
        assert cfi.call_count == 1  # groups 2 and 3 were never opened
        assert warned.called
        quit_driver.assert_called_once_with(driver)
        # Group "1" was walked, so it is stamped; "2" and "3" were skipped by the deadline and stay
        # untouched — issue #1719's rotation puts them first next run instead of skipping them again.
        recorded.assert_called_once_with(1, "1")

    def test_a_run_sets_out_only_for_the_groups_its_budget_fits(self):
        """Issue #2134: 25 groups against a ~50-minute budget reached 4-5 and warned every run.

        The run plans the rotation's head instead — the rest are deferred at DEBUG, never skipped
        with a warning, and are left unstamped so they lead the next run.
        """
        from cqc_lem.app.engagement.feed import GROUP_WALK_SECONDS_PER_GROUP, auto_comment_in_groups
        enabled = [str(i) for i in range(25)]
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=enabled), \
             patch(f"{_FEED}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}._group_walk_deadline", return_value=1000.0 + 3 * GROUP_WALK_SECONDS_PER_GROUP), \
             patch(f"{_FEED}.time.time", return_value=1000.0), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=1) as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.log_debug") as debugged, \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.quit_gracefully"):
            result = auto_comment_in_groups.run(user_id=1)
        assert cfi.call_count == 3 and result == "Commented 3 time(s) across 3 group(s)"
        assert recorded.call_args_list == [call(1, "0"), call(1, "1"), call(1, "2")]
        assert not warned.called
        assert any("planned 3 of 25" in c.args[0] for c in debugged.call_args_list)

    def test_each_group_gets_an_even_share_of_what_is_left(self):
        """Issue #2134: one slow group must not spend the budget the groups after it were planned on."""
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2", "3"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}._group_walk_deadline", return_value=1900.0), \
             patch(f"{_FEED}.time.time", side_effect=_clock(1000.0, 1000.0, 1500.0, 1700.0)), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=0) as cfi, \
             patch(f"{_FEED}.record_group_comment_run"), \
             patch(f"{_FEED}.quit_gracefully"):
            auto_comment_in_groups.run(user_id=1)
        # 900s over 3 groups, then the 400s left over 2 (group one overran its 300s), then all 200s.
        assert [c.kwargs["deadline_ts"] for c in cfi.call_args_list] == [1300.0, 1700.0, 1900.0]

    def test_the_soft_time_limit_itself_is_absorbed_not_crashed(self):
        """Issue #1198: the backstop for a run whose reserve was not enough.

        SoftTimeLimitExceeded derives from Exception, so the loop's session-lost handler re-raises
        it — it must land on the run's own handler, keep the comments already posted, and quit
        Chrome.
        """
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}._group_walk_deadline", return_value=None), \
             patch(f"{_FEED}.comment_on_feed_inline", side_effect=SoftTimeLimitExceeded()), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.log_error") as err, \
             patch(f"{_FEED}.quit_gracefully") as quit_driver:
            result = auto_comment_in_groups.run(user_id=1)
        assert result == "Commented 0 time(s) before the task time limit"
        assert warned.called and not err.called
        quit_driver.assert_called_once_with(driver)

    @pytest.mark.parametrize("message", [
        # Issue #1784: the relay dropped one command.
        "Message: Failed to execute request (POST http://localhost:2867/session/abc/"
        "execute/sync)\nStacktrace:\njava.io.UncheckedIOException: Failed to execute "
        "request (POST http://localhost:2867/session/abc/execute/sync)",
        # Issue #2478: the relay's HTTP client executor was already shut down.
        "Message: Task java.util.concurrent.FutureTask@31a5783a[Not completed, task = "
        "java.util.concurrent.Executors$RunnableAdapter@3b5d134a[Wrapped task = "
        "org.openqa.selenium.remote.http.jdk.JdkHttpClient$$Lambda/0x00007601b029ef50@359afa51]] "
        "rejected from java.util.concurrent.ThreadPoolExecutor@6f1d2a3b[Terminated, pool size = 0]",
    ])
    def test_a_grid_relay_error_ends_the_run_in_failure_on_what_shipped(self, message):
        """Issues #1784/#2478: the Grid hub's relay to the node can drop a single command mid-walk.

        That is Grid infrastructure, not an application defect — treated like a crashed tab: stop,
        keep what already shipped, warn instead of crashing into an unhandled `$exception`.
        """
        from selenium.common import WebDriverException

        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        driver.get.side_effect = [None, WebDriverException(message)]
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1", "2", "3"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline", return_value=2) as cfi, \
             patch(f"{_FEED}.record_group_comment_run") as recorded, \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.log_error") as err, \
             patch(f"{_FEED}.quit_gracefully") as quit_driver, \
             pytest.raises(LaneTaskFailed, match="Commented 2 time\\(s\\) before the Grid relay failed"):
            auto_comment_in_groups.run(user_id=1)
        assert cfi.call_count == 1  # the second group is unreachable once the relay dropped
        assert warned.called and not err.called
        quit_driver.assert_called_once_with(driver)
        # Group "2" was never reached, so it is NOT stamped — it stays least-recently-walked.
        recorded.assert_called_once_with(1, "1")

    def test_a_real_failure_mid_run_still_raises(self):
        """Only a lost session or a crashed tab is absorbed — anything else stays a crash, and a defect."""
        from cqc_lem.app.engagement.feed import auto_comment_in_groups
        driver = MagicMock()
        with patch(f"{_FEED}.get_enabled_group_ids", return_value=["1"]), \
             patch(f"{_FEED}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_FEED}.get_engagement_preferences", return_value={}), \
             patch(f"{_FEED}.get_recent_engagers", return_value=set()), \
             patch(f"{_FEED}.comment_on_feed_inline", side_effect=RuntimeError("boom")), \
             patch(f"{_FEED}.quit_gracefully"):
            with pytest.raises(RuntimeError):
                auto_comment_in_groups.run(user_id=1)


class TestGroupWalkDeadline:
    """`_group_walk_deadline` — the budget arithmetic behind the #1198 stop."""

    def _task(self, timelimit):
        task = MagicMock()
        task.request.timelimit = timelimit
        return task

    def test_reads_the_soft_limit_off_the_request_first(self):
        """Celery orders the header (hard, soft) — reading index 0 would budget off the wrong one."""
        from cqc_lem.app.engagement.feed import GROUP_WALK_RESERVE_SECONDS, _group_walk_deadline
        assert _group_walk_deadline(self._task((5400, 4800)), 1000.0) == 1000.0 + 4800 - GROUP_WALK_RESERVE_SECONDS

    def test_falls_back_to_the_app_config(self):
        from cqc_lem.app.engagement.feed import (
            GROUP_WALK_RESERVE_SECONDS,
            _group_walk_deadline,
            shared_task,
        )
        soft = shared_task.conf.task_soft_time_limit
        assert soft, "the app must configure a soft time limit for the walk to budget against"
        assert _group_walk_deadline(self._task(None), 1000.0) == 1000.0 + soft - GROUP_WALK_RESERVE_SECONDS

    def test_a_limit_tighter_than_the_reserve_still_leaves_a_budget(self):
        """Otherwise the first deadline check would refuse group one and nothing would be commented.

        A stricter limit must shorten the walk, not cancel it.
        """
        from cqc_lem.app.engagement.feed import GROUP_WALK_MIN_BUDGET_SECONDS, _group_walk_deadline
        assert _group_walk_deadline(self._task((120, 60)), 1000.0) == 1000.0 + GROUP_WALK_MIN_BUDGET_SECONDS

    def test_the_plan_takes_the_head_that_fits_and_never_less_than_one(self):
        from cqc_lem.app.engagement.feed import GROUP_WALK_SECONDS_PER_GROUP, _plan_group_walk
        groups = ["a", "b", "c", "d"]
        assert _plan_group_walk(groups, 0.0, 2.5 * GROUP_WALK_SECONDS_PER_GROUP) == ["a", "b"]
        assert _plan_group_walk(groups, 0.0, 10.0) == ["a"]
        assert _plan_group_walk(groups, 0.0, None) == groups

    def test_an_unbounded_walk_has_no_share_deadline(self):
        from cqc_lem.app.engagement.feed import _group_share_deadline
        assert _group_share_deadline(1000.0, None, 3) is None
        # A walk already past its deadline hands the group nothing, never a deadline in the past-past.
        assert _group_share_deadline(1000.0, 900.0, 3) == 1000.0

    def test_no_limit_anywhere_leaves_the_walk_unbounded(self):
        from cqc_lem.app.engagement.feed import _group_walk_deadline
        unbounded_app = MagicMock()
        unbounded_app.conf.task_soft_time_limit = None
        with patch(f"{_FEED}.shared_task", unbounded_app):
            assert _group_walk_deadline(self._task(None), 1000.0) is None


_READY_DRAFT = {"id": 11, "user_id": 1, "group_id": "123", "group_name": "AI Leaders",
                "content": "A useful insight.", "status": "ready"}


class TestPostToGroup:
    def _driver_patches(self):
        return patch(f"{_FEED}.get_current_profile",
                     return_value=(MagicMock(), MagicMock(), "e", MagicMock()))

    def _driver_patches_with(self, driver):
        return patch(f"{_FEED}.get_current_profile",
                     return_value=(driver, MagicMock(), "e", MagicMock()))

    @staticmethod
    def _deep(editor=None, media_input=None):
        """Stand in for the shadow-aware lookup, answering by WHICH selector was asked for.

        Since #1621 the editor and the composer's file input both come through
        `find_deep_elements` — the composer mounts in a shadow root, where `find_elements` and
        every XPath are blind.
        """
        from cqc_lem.app.engagement import feed

        def _fn(driver, css, **kwargs):
            if css == feed._GROUP_EDITOR_CSS:
                return [editor] if editor is not None else []
            return [media_input] if media_input is not None else []
        return _fn

    @staticmethod
    def _control(post_button=None, trigger=None, confirm=None):
        """Stand in for the container-scoped label match, answering by which control was asked for."""
        from cqc_lem.app.engagement import feed

        def _fn(container, labels, exact=False, css=None):
            asked = tuple(labels or ())
            if asked == tuple(feed._GROUP_POST_BUTTON_LABELS):
                return post_button
            if asked == tuple(feed._GROUP_MEDIA_TRIGGER_LABELS):
                return trigger
            if asked == tuple(feed._GROUP_MEDIA_CONFIRM_LABELS):
                return confirm
            return None
        return _fn

    def test_publishes_the_reviewed_draft_and_stamps_rotation(self):
        """Issue #932: the published text is the draft the user could read and revise — nothing is
        generated here. Only a post that actually shipped moves the rotation on.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        box = MagicMock()
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.generate_group_post") as gen, \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=box)), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock())), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders",
                                            draft_id=11)
        assert result == "Posted to group"
        gen.assert_not_called()
        box.send_keys.assert_called_once_with("A useful insight.")
        rec.assert_called_once_with(1, "123")
        assert str(upd.call_args.kwargs["status"]) == "published"
        # record_group_post stamps both columns itself — the success path never double-stamps.
        run.assert_not_called()

    def test_session_open_requests_needs_images(self):
        """Issue #1778: the group share box lives on the same fastboot page as the read lanes.

        Same fix shape as the two above — dead with images blocked.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with self._driver_patches() as gcp, \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=MagicMock())), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock())), \
             patch(f"{_FEED}.record_group_post"), \
             patch(f"{_FEED}.update_group_post_draft"), \
             patch(f"{_FEED}.record_group_post_run"), patch(f"{_FEED}.quit_gracefully"):
            auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders", draft_id=11)
        assert gcp.call_args.kwargs["needs_images"] is True

    def test_media_goes_in_before_the_text(self):
        """Media goes in first because the uploader takes over the composer while it transcodes.

        Text typed first is what the overlay discards (issue #1224). The published result names what
        shipped with it.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        draft = {**_READY_DRAFT, "media_url": "http://x/api/assets?file_name=i.png",
                 "media_type": "image"}
        order = []
        media_input = MagicMock()
        media_input.send_keys.side_effect = lambda *_: order.append("media")
        box = MagicMock()
        box.send_keys.side_effect = lambda *_: order.append("text")
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=draft), \
             patch(f"{_FEED}.post_media_abs_path", return_value="/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements",
                   side_effect=self._deep(editor=box, media_input=media_input)), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock(), confirm=MagicMock())), \
             patch(f"{_FEED}.record_group_post"), patch(f"{_FEED}.update_group_post_draft"), \
             patch(f"{_FEED}.record_group_post_run"), patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "Posted to group with image"
        assert order == ["media", "text"]
        media_input.send_keys.assert_called_once_with("/assets/i.png")

    @pytest.mark.parametrize("failure", ["gone_from_disk", "no_control"])
    def test_media_that_will_not_attach_still_ships_the_post(self, failure):
        """Fail OPEN, like the article cover — text alone is worth more than no post at all.

        The warning is what makes the drift visible (it escalates on repeat).
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        draft = {**_READY_DRAFT, "media_url": "http://x/api/assets?file_name=i.png",
                 "media_type": "image"}
        box = MagicMock()
        # gone_from_disk never reaches a lookup; no_control finds no file input and no media
        # trigger — inside the composer or page-wide — and then resolves the editor.
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=draft), \
             patch(f"{_FEED}.post_media_abs_path",
                   return_value=None if failure == "gone_from_disk" else "/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_first", return_value=None), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=box)), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock())), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "Posted to group"
        box.send_keys.assert_called_once_with("A useful insight.")
        rec.assert_called_once_with(1, "123")
        run.assert_not_called()
        assert str(upd.call_args.kwargs["status"]) == "published"
        warned.assert_called_once()

    def test_a_text_only_draft_never_opens_the_media_chain(self):
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.post_media_abs_path") as resolved, \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=MagicMock())), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock())), \
             patch(f"{_FEED}.record_group_post"), patch(f"{_FEED}.update_group_post_draft"), \
             patch(f"{_FEED}.record_group_post_run"), patch(f"{_FEED}.quit_gracefully"):
            assert auto_post_to_group.run(user_id=1, group_id="123", draft_id=11) == "Posted to group"
        resolved.assert_not_called()

    def test_the_composers_own_upload_control_is_tried_before_any_other_on_the_page(self):
        """#1012's rule, applied to an upload.

        A group page carries other file inputs — the messaging overlay's declares an image `accept`
        too — and writing the draft's file into one of those uploads the image somewhere the user
        never asked for while the run still reports the media as attached. The TRIGGER chain is held
        to the same shape and for a harder reason: it is the one control we CLICK, and messaging
        labels its own attachment control "Add a photo".
        """
        from cqc_lem.app.engagement.feed import (
            _GROUP_MEDIA_CONFIRM_LOCATORS,
            _GROUP_MEDIA_INPUT_LOCATORS,
            _GROUP_MEDIA_TRIGGER_LOCATORS,
        )
        for chain in (_GROUP_MEDIA_INPUT_LOCATORS, _GROUP_MEDIA_TRIGGER_LOCATORS,
                      _GROUP_MEDIA_CONFIRM_LOCATORS):
            scoped = [i for i, (_, value) in enumerate(chain) if "role='dialog'" in value]
            unscoped = [i for i, (_, value) in enumerate(chain) if "role='dialog'" not in value]
            assert scoped, chain
            # Page-wide stays as the last resort (the share box is inline on some variants), but it
            # can never be reached while a composer-scoped control resolves.
            assert max(scoped) < min(unscoped)
            # …and the last resort is not a long shot: the messaging overlay rides EVERY LinkedIn
            # page, so an unscoped locator that could match inside it is the control we would land
            # on the moment the composer's own drifts.
            for i in unscoped:
                assert "msg-overlay" in chain[i][1], chain[i]

    def test_a_media_overlay_we_could_not_close_never_blames_the_group(self):
        """Fail-open has to hold for what the media step LEAVES BEHIND, not just for the upload.

        The uploader's overlay is OURS. An editor or Post button missing after we opened it says the
        overlay is still up — so stamping the draft FAILED and rotating past the group (what
        `_unpostable` does) would cost the week AND blame a healthy group. The draft stays `ready`
        for the next weekly slot.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        draft = {**_READY_DRAFT, "media_url": "http://x/api/assets?file_name=i.png",
                 "media_type": "image"}
        # input found, then a composer with no commit control at all (an expected variant), then the
        # editor lookup that misses.
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=draft), \
             patch(f"{_FEED}.post_media_abs_path", return_value="/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_first", return_value=None), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements",
                   side_effect=self._deep(media_input=MagicMock())), \
             patch(f"{_FEED}.find_composer_control", side_effect=self._control()), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "Group post editor not found"
        upd.assert_not_called()   # the draft is still the user's to publish next slot
        run.assert_not_called()   # the rotation does not move past a group that opened its composer
        rec.assert_not_called()
        assert warned.called

    def test_a_video_draft_publishes_and_names_what_shipped_with_it(self):
        from cqc_lem.app.engagement.feed import auto_post_to_group
        draft = {**_READY_DRAFT, "media_url": "http://x/api/assets?file_name=v.mp4",
                 "media_type": "video"}
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=draft), \
             patch(f"{_FEED}.post_media_abs_path", return_value="/assets/v.mp4"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements",
                   side_effect=self._deep(editor=MagicMock(), media_input=MagicMock())), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock(), confirm=MagicMock())), \
             patch(f"{_FEED}.record_group_post"), patch(f"{_FEED}.update_group_post_draft"), \
             patch(f"{_FEED}.record_group_post_run"), patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "Posted to group with video"

    def test_a_composer_we_never_touched_still_reports_the_group_as_unpostable(self):
        """The reverse: with no media in the draft nothing of ours is on screen.

        A missing editor there is the group refusing member posts, which must still retire the draft
        and rotate past it (issue #858) — the media fix must not swallow that.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep()), \
             patch(f"{_FEED}.find_composer_control", side_effect=self._control()), \
             patch(f"{_FEED}.record_group_post"), \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "Group post editor not found"
        assert str(upd.call_args.kwargs["status"]) == "failed"
        run.assert_called_once_with(1, "123")

    def test_a_composer_that_never_opened_rotates_past_the_group(self):
        """#1621: the share box was clicked and no composer container resolved.

        Nothing of ours is on screen, so this is the same fact as an unpostable group — but it is
        named separately, because a composer that opened somewhere the lookup cannot reach is what
        stamped healthy drafts FAILED for weeks.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=None), \
             patch(f"{_FEED}.composer_open_signal", return_value=0), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=MagicMock())), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock())), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "Group composer did not open"
        rec.assert_not_called()
        run.assert_called_once_with(1, "123")
        assert str(upd.call_args.kwargs["status"]) == "failed"

    @pytest.mark.parametrize("signal,expected", [(1, "drift"), (None, "unknown")])
    def test_a_composer_the_page_still_shows_never_blames_the_group(self, signal, expected):
        """#2066: zero items is not "nothing to do" until the page agrees (#1013).

        The share box now navigates to a full-page `/sharing/compose` route with no `role='dialog'`
        on it at all, so a container chain that has not caught up resolves nothing while the
        composer is plainly on screen. Reaching `_unpostable` there stamps a healthy draft FAILED
        and rotates past a postable group — weekly, silently. Drift leaves the draft `ready` so the
        group keeps its turn. An UNREADABLE cross-check (`None`) is not drift, and must not be
        treated as one either — but it is not evidence the group is unpostable, so it holds too.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=None), \
             patch(f"{_FEED}.composer_open_signal", return_value=signal), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=MagicMock())), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=MagicMock())), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == f"Group composer container unresolved ({expected})"
        rec.assert_not_called()
        upd.assert_not_called()   # the draft is still the user's to publish next slot
        run.assert_not_called()   # and the group keeps its turn in the rotation

    @pytest.mark.parametrize("draft", [
        None,
        {**_READY_DRAFT, "status": "skipped"},
        {**_READY_DRAFT, "user_id": 2},
    ])
    def test_never_publishes_without_a_reviewed_draft(self, draft):
        """A draft that was skipped, belongs to someone else, or is simply gone means NO post —
        falling back to a fresh generation would ship the un-previewed post #932 removed.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with patch(f"{_FEED}.get_group_post_draft", return_value=draft), \
             patch(f"{_FEED}.get_current_profile") as gcp, \
             patch(f"{_FEED}.generate_group_post") as gen, \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.record_group_post_run") as run:
            result = auto_post_to_group.run(user_id=1, group_id="123", draft_id=11)
        assert result == "No group post draft to publish"
        gcp.assert_not_called()
        gen.assert_not_called()
        rec.assert_not_called()
        run.assert_not_called()

    def test_a_dispatch_carrying_no_draft_id_publishes_nothing(self):
        """The pre-#932 call shape (no draft) must not resurrect the un-previewed publish path."""
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with patch(f"{_FEED}.get_group_post_draft") as get_draft, \
             patch(f"{_FEED}.get_current_profile") as gcp:
            result = auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders")
        assert result == "No group post draft to publish"
        get_draft.assert_not_called()
        gcp.assert_not_called()

    @pytest.mark.parametrize("miss,expected", [
        ("share_box", "Group share box not found"),
        ("editor", "Group post editor not found"),
        ("post_button", "Group Post button not found"),
    ])
    def test_unpostable_group_advances_the_rotation_without_claiming_a_post(self, miss, expected):
        """Issue #858: a group whose composer never renders (admin-only / announcement) is stamped
        as TRIED so it moves to the back of the queue — but `last_posted_at` stays untouched. The
        draft was written for THAT group, so it dies with the group's turn (#932).
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        editor = None if miss == "editor" else MagicMock()
        post_button = None if miss == "post_button" else MagicMock()
        with self._driver_patches(), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first",
                   return_value=None if miss == "share_box" else MagicMock()), \
             patch(f"{_FEED}.find_composer_container", return_value=MagicMock()), \
             patch(f"{_FEED}.find_deep_elements", side_effect=self._deep(editor=editor)), \
             patch(f"{_FEED}.find_composer_control",
                   side_effect=self._control(post_button=post_button)), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders",
                                            draft_id=11)
        assert result == expected
        run.assert_called_once_with(1, "123")
        rec.assert_not_called()
        assert str(upd.call_args.kwargs["status"]) == "failed"

    def test_share_box_drift_warns_when_page_text_still_carries_the_signal(self):
        """Issue #1107: share-box signal visible but the locator chain cannot resolve it.

        When the page plainly renders "Start a post" but the control lookup misses, we are looking
        at selector drift rather than an admin-only group.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        driver = MagicMock()
        body = MagicMock()
        body.text = "Some group header\nStart a post\nRecommended for you"
        driver.find_element.return_value = body
        with self._driver_patches_with(driver), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first", return_value=None), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, \
             patch(f"{_FEED}.log_warning") as warn, \
             patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders",
                                            draft_id=11)
        assert result == "Group share box control drifted"
        run.assert_called_once_with(1, "123")
        rec.assert_not_called()
        assert str(upd.call_args.kwargs["status"]) == "failed"
        warn.assert_called_once()
        assert "drifted" in warn.call_args[0][0].lower()

    def test_share_box_absent_without_signal_is_not_drift(self):
        """If the page text has no share-box signal at all, the group is simply unpostable."""
        from cqc_lem.app.engagement.feed import auto_post_to_group
        driver = MagicMock()
        body = MagicMock()
        body.text = "Some group header\nRecommended for you"
        driver.find_element.return_value = body
        with self._driver_patches_with(driver), \
             patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.click_first", return_value=None), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run, \
             patch(f"{_FEED}.log_warning") as warn, \
             patch(f"{_FEED}.quit_gracefully"):
            result = auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders",
                                            draft_id=11)
        assert result == "Group share box not found"
        run.assert_called_once_with(1, "123")
        rec.assert_not_called()
        assert str(upd.call_args.kwargs["status"]) == "failed"
        warn.assert_not_called()

    def test_failure_before_the_group_is_reached_does_not_advance_the_rotation(self):
        """A dead session is transient and not the group's fault — it keeps its turn, and the draft
        stays open so next week's run publishes the text the user already approved.
        """
        from cqc_lem.app.engagement.feed import auto_post_to_group
        with patch(f"{_FEED}.get_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_FEED}.get_current_profile", side_effect=Exception("no session")), \
             patch(f"{_FEED}.record_group_post") as rec, \
             patch(f"{_FEED}.update_group_post_draft") as upd, \
             patch(f"{_FEED}.record_group_post_run") as run:
            result = auto_post_to_group.run(user_id=1, group_id="123", group_name="AI Leaders",
                                            draft_id=11)
        assert "Failed" in result
        rec.assert_not_called()
        run.assert_not_called()
        upd.assert_not_called()


class TestGroupMediaTranscodeWait:
    """What the media overlay is given before the run commits it (issue #1443).

    LinkedIn transcodes a video server-side and keeps the overlay's commit control disabled until it
    is done, so the wait is on that CONTROL rather than on a clock: a window sized on an image
    upload is what leaves an empty media frame on the published post.
    """

    def _url(self) -> str:
        return "http://x/api/assets?file_name=v.mp4"

    def _confirm(self, enabled=True):
        control = MagicMock()
        control.is_enabled.return_value = enabled
        control.get_attribute.return_value = None
        return control

    def test_a_video_waits_for_the_commit_control_to_become_clickable(self):
        from cqc_lem.app.engagement.feed import _MEDIA_ATTACHED, _attach_group_media
        confirm = MagicMock()
        confirm.is_enabled.side_effect = [False, False, True]
        confirm.get_attribute.return_value = None
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/v.mp4"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock(), confirm, confirm, confirm]) as looked:
            state = _attach_group_media(MagicMock(), MagicMock(), self._url(), user_id=1,
                                        media_type="video")
        assert state == _MEDIA_ATTACHED
        # Clicked once, and only after the third poll said it was clickable.
        confirm.click.assert_called_once()
        assert looked.call_count == 4

    def test_a_transcode_that_never_finishes_leaves_our_overlay_up(self):
        """LEFT_OPEN, not ATTACHED.

        The caller must not read the editor it then cannot find as this group refusing member posts.
        """
        from cqc_lem.app.engagement.feed import (
            _MEDIA_LEFT_OPEN,
            _VIDEO_READY_POLLS,
            _attach_group_media,
        )
        confirm = self._confirm(enabled=False)
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/v.mp4"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock()] + [confirm] * _VIDEO_READY_POLLS) as looked:
            state = _attach_group_media(MagicMock(), MagicMock(), self._url(), user_id=1,
                                        media_type="video")
        assert state == _MEDIA_LEFT_OPEN
        confirm.click.assert_not_called()
        assert looked.call_count == 1 + _VIDEO_READY_POLLS
        warned.assert_called_once()

    def test_an_image_is_not_held_to_the_video_window(self):
        from cqc_lem.app.engagement.feed import (
            _IMAGE_READY_POLLS,
            _MEDIA_LEFT_OPEN,
            _VIDEO_READY_POLLS,
            _attach_group_media,
        )
        assert _IMAGE_READY_POLLS < _VIDEO_READY_POLLS
        confirm = self._confirm(enabled=False)
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.log_warning"), \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock()] + [confirm] * _IMAGE_READY_POLLS) as looked:
            state = _attach_group_media(MagicMock(), MagicMock(), self._url(), user_id=1,
                                        media_type="image")
        assert state == _MEDIA_LEFT_OPEN
        assert looked.call_count == 1 + _IMAGE_READY_POLLS

    def test_a_composer_with_no_commit_step_is_an_expected_no_op(self):
        """Never warn on the absence.

        Some composer variants have no Next/Done at all, and warning on working behaviour is what
        files a defect against it (the escalation contract).
        """
        from cqc_lem.app.engagement.feed import (
            _IMAGE_READY_POLLS,
            _MEDIA_ATTACHED,
            _attach_group_media,
        )
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock()] + [None] * _IMAGE_READY_POLLS):
            state = _attach_group_media(MagicMock(), MagicMock(), self._url(), user_id=1,
                                        media_type="image")
        assert state == _MEDIA_ATTACHED
        warned.assert_not_called()

    def test_a_missed_poll_costs_a_poll_not_the_sessions_selector_timeout(self):
        """The poll lookup gets its OWN short wait, not the session's.

        The shared wait is `WAIT_DEFAULT_TIMEOUT` (15s), so re-finding the commit control through it
        would spend the window on the ABSENT case — an expected composer variant — and leave the
        BUSY case, the transcode this wait exists for, with only the sleeps. Both would then read as
        a number of polls that is nothing like the wall clock they cost.
        """
        from cqc_lem.app.engagement.feed import (
            _CONFIRM_LOOKUP_SECONDS,
            _IMAGE_READY_POLLS,
            _attach_group_media,
        )
        from cqc_lem.utilities.env_constants import WAIT_DEFAULT_TIMEOUT
        assert _CONFIRM_LOOKUP_SECONDS < WAIT_DEFAULT_TIMEOUT
        session_wait = MagicMock()
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock()] + [None] * _IMAGE_READY_POLLS) as looked:
            _attach_group_media(MagicMock(), session_wait, self._url(), user_id=1,
                                media_type="image")
        poll_waits = [call.args[1] for call in looked.call_args_list[1:]]
        assert len(poll_waits) == _IMAGE_READY_POLLS
        assert all(w is not session_wait for w in poll_waits)
        assert all(w._timeout == _CONFIRM_LOOKUP_SECONDS for w in poll_waits)

    def test_the_poll_only_accepts_a_control_that_is_actually_on_screen(self):
        """`visible_only`, the way `click_first` (which this replaced) asks for it.

        LinkedIn ships hidden duplicates of a control and the locator chain's last two entries are
        page-wide, so a hidden `Next` can match. A hidden button reads as ENABLED — nothing about
        `is_enabled()` or `aria-disabled` says it is on screen — so the poll would call it ready and
        click it, and a click on a non-displayed element raises. That lands in the attach failure
        path: `left_open`, a warning, and the week's group post never published.
        """
        from cqc_lem.app.engagement.feed import _IMAGE_READY_POLLS, _attach_group_media
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/i.png"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock()] + [None] * _IMAGE_READY_POLLS) as looked:
            _attach_group_media(MagicMock(), MagicMock(), self._url(), user_id=1,
                                media_type="image")
        polls = looked.call_args_list[1:]
        assert len(polls) == _IMAGE_READY_POLLS
        assert all(call.kwargs.get("visible_only") is True for call in polls)

    def test_the_video_window_is_minutes_of_real_clock(self):
        """The transcode this exists for takes minutes, so the poll count has to buy minutes.

        LinkedIn transcodes server-side and a 200 MB upload is not done in a couple of minutes;
        committing before it is, is exactly the empty media frame the wait prevents.
        """
        from cqc_lem.app.engagement.feed import _MEDIA_POLL_SECONDS, _VIDEO_READY_POLLS
        assert _VIDEO_READY_POLLS * min(_MEDIA_POLL_SECONDS) >= 3 * 60

    def test_a_video_stops_re_asking_for_a_control_that_was_never_there(self):
        """ABSENT is answered on its own budget, not the transcode's.

        The overlay renders its commit control DISABLED, so "not there at all" is a question about
        the overlay; spending the whole video window re-asking it would hold a Chrome slot for
        minutes on the one answer that is an expected no-op.
        """
        from cqc_lem.app.engagement.feed import (
            _CONFIRM_ABSENT_POLLS,
            _MEDIA_ATTACHED,
            _VIDEO_READY_POLLS,
            _attach_group_media,
        )
        assert _CONFIRM_ABSENT_POLLS < _VIDEO_READY_POLLS
        with patch(f"{_FEED}.post_media_abs_path", return_value="/assets/v.mp4"), \
             patch(f"{_FEED}.click_first", return_value=MagicMock()), \
             patch(f"{_FEED}.log_warning") as warned, \
             patch(f"{_FEED}.find_first",
                   side_effect=[MagicMock()] + [None] * _VIDEO_READY_POLLS) as looked:
            state = _attach_group_media(MagicMock(), MagicMock(), self._url(), user_id=1,
                                        media_type="video")
        assert state == _MEDIA_ATTACHED
        assert looked.call_count == 1 + _CONFIRM_ABSENT_POLLS
        warned.assert_not_called()

    def test_an_aria_disabled_control_is_not_clickable_yet(self):
        from cqc_lem.app.engagement.feed import _media_control_ready
        still_uploading = MagicMock()
        still_uploading.is_enabled.return_value = True
        still_uploading.get_attribute.return_value = "true"
        assert _media_control_ready(still_uploading) is False

    def test_a_draft_with_no_kind_recorded_falls_back_to_the_stored_file(self):
        """A row with no kind recorded still has to get the right window.

        `media_type` was added with the media itself, and the file on disk is the same answer one
        step later.
        """
        from cqc_lem.app.engagement.feed import _media_is_video
        assert _media_is_video(None, "/assets/clip.mp4") is True
        assert _media_is_video(None, "/assets/pic.png") is False
        assert _media_is_video(None, "/assets/notes.txt") is False
        assert _media_is_video("video", "/assets/pic.png") is True


class TestGroupDispatchers:
    def test_drafts_target_the_rotated_group(self):
        from cqc_lem.app.run_scheduler import auto_group_post_drafts
        with patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_RS}.has_linkedin_session", return_value=True), \
             patch(f"{_DB}.get_next_group_for_post",
                   side_effect=lambda u: {"group_id": "g9", "group_name": "Sales"} if u == 1 else None), \
             patch("cqc_lem.app.engagement.feed.auto_draft_group_post") as t:
            result = auto_group_post_drafts()
        t.apply_async.assert_called_once_with(
            kwargs={'user_id': 1, 'group_id': "g9", 'group_name': "Sales"})
        assert "1/2" in result

    def test_drafts_skip_users_without_a_session(self):
        """Drafting opens no browser, but a user who cannot publish must not cost an LLM call."""
        from cqc_lem.app.run_scheduler import auto_group_post_drafts
        with patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.has_linkedin_session", return_value=False), \
             patch(f"{_DB}.get_next_group_for_post") as nxt, \
             patch("cqc_lem.app.engagement.feed.auto_draft_group_post") as t:
            result = auto_group_post_drafts()
        nxt.assert_not_called()
        t.apply_async.assert_not_called()
        assert "0/1" in result

    def test_group_posts_publish_the_reviewed_draft(self):
        from cqc_lem.app.run_scheduler import auto_group_posts
        with patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_RS}.has_linkedin_session", return_value=True), \
             patch(f"{_DB}.get_open_group_post_draft",
                   side_effect=lambda u: dict(_READY_DRAFT, group_id="g9", group_name="Sales") if u == 1 else None), \
             patch(f"{_DB}.get_post_enabled_group_ids", return_value=["g9"]), \
             patch("cqc_lem.app.engagement.feed.auto_post_to_group") as t:
            result = auto_group_posts()
        t.apply_async.assert_called_once_with(
            kwargs={'user_id': 1, 'group_id': "g9", 'group_name': "Sales", 'draft_id': 11})
        assert "1/2" in result

    def test_group_posts_skip_users_without_a_session(self):
        from cqc_lem.app.run_scheduler import auto_group_posts
        with patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.has_linkedin_session", return_value=False), \
             patch(f"{_DB}.get_open_group_post_draft") as draft, \
             patch("cqc_lem.app.engagement.feed.auto_post_to_group") as t:
            result = auto_group_posts()
        draft.assert_not_called()
        t.apply_async.assert_not_called()
        assert "0/1" in result

    def test_a_draft_whose_group_was_switched_off_is_dropped_not_published(self):
        """Turning Post off for a group between the draft and the slot means no post lands there."""
        from cqc_lem.app.run_scheduler import auto_group_posts
        with patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.has_linkedin_session", return_value=True), \
             patch(f"{_DB}.get_open_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_DB}.get_post_enabled_group_ids", return_value=["other"]), \
             patch(f"{_DB}.update_group_post_draft") as upd, \
             patch("cqc_lem.app.engagement.feed.auto_post_to_group") as t:
            result = auto_group_posts()
        t.apply_async.assert_not_called()
        assert str(upd.call_args.kwargs["status"]) == "skipped"
        assert "0/1" in result

    def test_unreadable_post_switches_hold_the_draft_rather_than_cancelling_it(self):
        """A DB hiccup must not be able to cancel a post the user read and approved — the draft
        stays open and ships at the next slot.
        """
        from cqc_lem.app.run_scheduler import auto_group_posts
        with patch(f"{_RS}.get_active_user_ids", return_value=[1]), \
             patch(f"{_RS}.has_linkedin_session", return_value=True), \
             patch(f"{_DB}.get_open_group_post_draft", return_value=dict(_READY_DRAFT)), \
             patch(f"{_DB}.get_post_enabled_group_ids", return_value=None), \
             patch(f"{_DB}.update_group_post_draft") as upd, \
             patch("cqc_lem.app.engagement.feed.auto_post_to_group") as t:
            result = auto_group_posts()
        t.apply_async.assert_not_called()
        upd.assert_not_called()
        assert "0/1" in result


    def test_group_engagement_dispatches_connected(self):
        from cqc_lem.app.run_scheduler import auto_group_engagement
        with patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_RS}.has_linkedin_session", side_effect=lambda u: u == 1), \
             patch(f"{_RS}._stagger_due", return_value=True), \
             patch("cqc_lem.app.engagement.feed.auto_comment_in_groups") as t:
            result = auto_group_engagement()
        t.apply_async.assert_called_once()
        assert "1/2" in result

    def test_group_engagement_waits_for_each_users_slot(self):
        """Issue #554: the beat ticks every 15 min, so a connected user still only runs when
        their staggered slot on the single se_content lane comes up.
        """
        from cqc_lem.app.run_scheduler import STAGGER_GROUP_ENGAGEMENT, auto_group_engagement
        with patch(f"{_RS}.get_active_user_ids", return_value=[1, 2]), \
             patch(f"{_RS}.has_linkedin_session", return_value=True), \
             patch(f"{_RS}._stagger_due", side_effect=lambda u, *_: u == 2) as due, \
             patch("cqc_lem.app.engagement.feed.auto_comment_in_groups") as t:
            result = auto_group_engagement()
        t.apply_async.assert_called_once_with(kwargs={'user_id': 2})
        assert due.call_args[0][1] is STAGGER_GROUP_ENGAGEMENT
        assert "1/2" in result


class TestGroupPostBeats:
    def test_the_draft_beat_lands_before_the_publish_beat(self):
        """The review window IS the feature (#932): a draft written after the publish slot would
        only ever be read once the post it describes had already gone out.
        """
        from cqc_lem.app.my_celery import app
        drafts = app.conf.beat_schedule["group-post-drafts"]
        posts = app.conf.beat_schedule["group-posts"]
        assert drafts["task"] == "cqc_lem.app.run_scheduler.auto_group_post_drafts"
        assert posts["task"] == "cqc_lem.app.run_scheduler.auto_group_posts"
        assert min(drafts["schedule"].day_of_week) < min(posts["schedule"].day_of_week)
