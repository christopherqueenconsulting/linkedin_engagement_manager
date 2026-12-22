"""Unit tests for database utility functions."""

import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

_GET_CONN = "cqc_lem.platform.db.connection.get_db_connection"

_MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "compose/local/database/migrations"
_POSTS_STATUS_ENUM = re.compile(
    r"ALTER\s+TABLE\s+posts\s+MODIFY\s+COLUMN\s+status\s+ENUM\(([^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)


def _declared_post_status_values() -> set:
    """The values `posts.status` actually accepts after every migration has run.

    Flyway orders by numeric version, so the newest `MODIFY COLUMN status` wins — that restated
    list is the whole vocabulary, since MySQL requires every kept value to be repeated.
    """
    declared = None
    for path in sorted(_MIGRATIONS_DIR.glob("V*__*.sql"),
                       key=lambda p: int(p.name.split("__")[0][1:])):
        match = _POSTS_STATUS_ENUM.search(path.read_text())
        if match:
            declared = match.group(1)
    assert declared is not None, "no migration declares the posts.status ENUM"
    return set(re.findall(r"'([^']+)'", declared))


@pytest.mark.unit
class TestPostUrlFromLogForUser:
    """Issue #800: missing POST success log used to raise TypeError on cursor.fetchone()[0]."""

    def test_returns_url_when_log_row_exists(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_url_from_log_for_user

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = ("https://www.linkedin.com/feed/update/urn:li:ugcPost:123",)

            result = get_post_url_from_log_for_user(7, 42)

        assert result == "https://www.linkedin.com/feed/update/urn:li:ugcPost:123"

    def test_returns_none_when_no_log_row_exists(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_url_from_log_for_user

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None

            result = get_post_url_from_log_for_user(7, 42)

        assert result is None

    def test_returns_none_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_post_url_from_log_for_user

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("boom")

            result = get_post_url_from_log_for_user(7, 42)

        assert result is None


@pytest.mark.unit
class TestUserOwnsPosts:
    """Issue #914: the authorisation read standing between one account and another's drafts."""

    def test_true_when_every_id_belongs_to_the_user(self, mock_database_connection):
        from cqc_lem.utilities.db import user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (3,)
            assert user_owns_posts(7, [1, 2, 3]) is True

    def test_false_when_one_id_is_missing_or_foreign(self, mock_database_connection):
        from cqc_lem.utilities.db import user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (2,)
            assert user_owns_posts(7, [1, 2, 4242]) is False

    def test_duplicate_ids_do_not_inflate_the_expected_count(self, mock_database_connection):
        """COUNT(DISTINCT id) is compared against the DISTINCT input, or [5, 5] would never match."""
        from cqc_lem.utilities.db import user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (1,)
            assert user_owns_posts(7, [5, 5]) is True

    def test_query_is_scoped_by_user_id(self, mock_database_connection):
        from cqc_lem.utilities.db import user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (1,)
            user_owns_posts(7, [5])
        sql, params = mock_database_connection["cursor"].execute.call_args[0]
        assert "user_id = %s" in sql
        assert params[0] == 7

    def test_empty_inputs_are_false(self, mock_database_connection):
        from cqc_lem.utilities.db import user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            assert user_owns_posts(7, []) is False
            assert user_owns_posts(None, [1]) is False
        mock_database_connection["cursor"].execute.assert_not_called()

    def test_a_db_error_raises_rather_than_answering_false(self, mock_database_connection):
        """Still a refusal at the call site, but a truthful one: the query never ran, so nothing was
        proved either way and reporting that as "not owned" (403) hides an outage behind a
        permission error.
        """
        import mysql.connector

        from cqc_lem.utilities.db import OwnershipUnprovable, user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("boom")
            with pytest.raises(OwnershipUnprovable):
                user_owns_posts(7, [1])

    def test_a_db_error_still_closes_the_cursor_and_connection(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import OwnershipUnprovable, user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("boom")
            with pytest.raises(OwnershipUnprovable):
                user_owns_posts(7, [1])
        mock_database_connection["cursor"].close.assert_called_once()
        mock_database_connection["connection"].close.assert_called_once()

    def test_false_when_the_row_is_missing(self, mock_database_connection):
        from cqc_lem.utilities.db import user_owns_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None
            assert user_owns_posts(7, [1]) is False


@pytest.mark.unit
class TestPostMutationsAreOwnerScoped:
    """Issue #914: the ownership check is the gate, the WHERE scope is what makes forgetting it
    harmless — and it closes the window between the check and the write.
    """

    def test_bulk_update_scopes_the_where_clause(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, bulk_update_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 2
            assert bulk_update_posts([1, 2], status=PostStatus.APPROVED, user_id=7) is True
        sql, params = mock_database_connection["cursor"].execute.call_args[0]
        assert "AND user_id = %s" in sql
        assert params[-1] == 7

    def test_bulk_update_without_a_user_id_is_unscoped(self, mock_database_connection):
        """The parameter is optional so the non-API callers keep working unchanged."""
        from cqc_lem.utilities.db import PostStatus, bulk_update_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            bulk_update_posts([1], status=PostStatus.APPROVED)
        sql, _ = mock_database_connection["cursor"].execute.call_args[0]
        assert "user_id" not in sql

    def test_soft_delete_forwards_the_owner(self, mock_database_connection):
        from cqc_lem.utilities.db import soft_delete_posts

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            soft_delete_posts([9], rejection_reason="nope", user_id=7)
        sql, params = mock_database_connection["cursor"].execute.call_args[0]
        assert "AND user_id = %s" in sql
        assert params[-1] == 7

    def test_update_db_post_scopes_the_where_clause(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, PostType, update_db_post

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert update_db_post("body", None, datetime(2026, 8, 2, 12, 0), PostType.TEXT, 9,
                                  PostStatus.PENDING, user_id=7) is True
        sql, params = mock_database_connection["cursor"].execute.call_args[0]
        # Owner scope, then the MCP placeholder guard (issue #2689) and its three parameters.
        assert sql.rstrip().endswith("AND user_id = %s AND (content = %s OR %s <> %s)")
        assert params[-4] == 7

    def test_update_db_post_without_a_user_id_is_unscoped(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, PostType, update_db_post

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            update_db_post("body", None, datetime(2026, 8, 2, 12, 0), PostType.TEXT, 9,
                           PostStatus.PENDING)
        sql, _ = mock_database_connection["cursor"].execute.call_args[0]
        assert "user_id" not in sql

    def test_rejection_reason_scopes_the_where_clause(self, mock_database_connection):
        """The sibling write `/update_post/` makes right after `update_db_post` — every write on
        this table carries the scope or the claim "forgetting the gate is harmless" is not true.
        """
        from cqc_lem.utilities.db import update_db_post_rejection_reason

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert update_db_post_rejection_reason(9, "too salesy", user_id=7) is True
        sql, params = mock_database_connection["cursor"].execute.call_args[0]
        assert sql.rstrip().endswith("AND user_id = %s")
        assert params[-1] == 7

    def test_rejection_reason_without_a_user_id_is_unscoped(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_rejection_reason

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            update_db_post_rejection_reason(9, "too salesy")
        sql, _ = mock_database_connection["cursor"].execute.call_args[0]
        assert "user_id" not in sql


@pytest.mark.unit
class TestPostMessageFromLogForUser:
    def test_returns_message_when_log_row_exists(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_message_from_log_for_user

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = ("Hello world",)

            result = get_post_message_from_log_for_user(7, 42)

        assert result == "Hello world"

    def test_returns_none_when_no_log_row_exists(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_message_from_log_for_user

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None

            result = get_post_message_from_log_for_user(7, 42)

        assert result is None

    def test_returns_none_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_post_message_from_log_for_user

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("boom")

            result = get_post_message_from_log_for_user(7, 42)

        assert result is None


@pytest.mark.unit
class TestPostStatusEnum:
    def test_enum_values(self):
        from cqc_lem.utilities.db import PostStatus
        assert PostStatus.PLANNING == "planning"
        assert PostStatus.PENDING == "pending"
        assert PostStatus.APPROVED == "approved"
        assert PostStatus.REJECTED == "rejected"
        assert PostStatus.SCHEDULED == "scheduled"
        assert PostStatus.POSTED == "posted"

    def test_enum_is_string(self):
        from cqc_lem.utilities.db import PostStatus
        assert isinstance(PostStatus.PENDING.value, str)
        assert str(PostStatus.PENDING) == "pending"

    def test_the_enum_is_the_migration_s_enum(self):
        # Issue #1567: PostStatus.ERROR existed in Python but never in the column, so every write of
        # it raised "1265 Data truncated for column 'status'" and the failed post kept its old
        # status. Read the effective ENUM off the migrations (last MODIFY wins, Flyway's numeric
        # version order) so a member added without one fails HERE, not at 3am in a Celery task.
        from cqc_lem.utilities.db import PostStatus
        assert {m.value for m in PostStatus} == _declared_post_status_values()

    def test_error_is_a_declared_column_value(self):
        from cqc_lem.utilities.db import PostStatus
        assert PostStatus.ERROR.value in _declared_post_status_values()


@pytest.mark.unit
class TestPostTypeEnum:
    def test_enum_values(self):
        from cqc_lem.utilities.db import PostType
        assert PostType.TEXT == "text"
        assert PostType.CAROUSEL == "carousel"
        assert PostType.VIDEO == "video"


@pytest.mark.unit
class TestLogActionTypeEnum:
    def test_enum_values(self):
        from cqc_lem.utilities.db import LogActionType
        assert LogActionType.COMMENT == "comment"
        assert LogActionType.DM == "dm"
        assert LogActionType.POST == "post"
        assert LogActionType.ENGAGED == "engaged"
        assert LogActionType.INVITE == "invite"
        assert LogActionType.FOLLOW == "follow"
        assert LogActionType.GROUP_COMMENT == "group_comment"

    def test_every_member_is_a_value_the_column_accepts(self):
        # MySQL strict mode rejects an ENUM value the column does not declare, and insert_new_log
        # swallows that error — so a member missing from the migration is a log row silently lost.
        import re
        from pathlib import Path

        from cqc_lem.utilities.db import LogActionType
        migrations = Path(__file__).resolve().parents[3] / "compose/local/database/migrations"
        declared = set()
        for path in migrations.glob("V*.sql"):
            for values in re.findall(r"action_type\s+ENUM\s*\(([^)]*)\)", path.read_text(),
                                     re.IGNORECASE):
                declared |= set(re.findall(r"'([^']*)'", values))
        assert {m.value for m in LogActionType} <= declared

    def test_comment_readers_count_group_comments(self, mock_database_connection):
        from cqc_lem.utilities.db import count_comments_today
        cursor = mock_database_connection["cursor"]
        cursor.fetchone.return_value = (3,)
        with patch("cqc_lem.platform.db.connection.get_db_connection",
                   return_value=mock_database_connection["connection"]):
            assert count_comments_today(1) == 3
        sql, params = cursor.execute.call_args[0]
        assert "action_type IN (%s,%s)" in sql
        assert params == (1, "comment", "group_comment", "success")


@pytest.mark.unit
class TestUpdateDbPostStatus:
    def test_executes_correct_sql(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, update_db_post_status

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_db_post_status(19, PostStatus.APPROVED)

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert "UPDATE" in args[0].upper()
            assert PostStatus.APPROVED.value in args[1]
            assert 19 in args[1]
            mock_database_connection["connection"].commit.assert_called_once()

    def test_returns_false_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import PostStatus, update_db_post_status

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("DB error")

            result = update_db_post_status(19, PostStatus.APPROVED)

            assert result is False


@pytest.mark.unit
class TestUpdateDbPostContent:
    def test_executes_update_with_content(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_content

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_db_post_content(19, "New content here")

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert "New content here" in args[1]
            assert 19 in args[1]

    def test_returns_false_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import update_db_post_content

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert update_db_post_content(19, "content") is False


@pytest.mark.unit
class TestUpdateDbPostRejectionReason:
    def test_executes_update_with_reason(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_rejection_reason

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_db_post_rejection_reason(19, "Too promotional")

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert "UPDATE" in args[0].upper()
            assert "rejection_reason" in args[0].lower()
            assert "Too promotional" in args[1]
            assert 19 in args[1]

    def test_blank_reason_stored_as_null(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_rejection_reason

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            update_db_post_rejection_reason(19, "   ")

            args = mock_database_connection["cursor"].execute.call_args[0]
            assert args[1][0] is None

    def test_returns_false_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import update_db_post_rejection_reason

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert update_db_post_rejection_reason(19, "reason") is False


@pytest.mark.unit
class TestGetPostRejectionReason:
    def test_returns_reason_when_present(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_rejection_reason

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = ("Too salesy",)

            assert get_post_rejection_reason(19) == "Too salesy"

    def test_returns_none_when_missing(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_rejection_reason

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = (None,)

            assert get_post_rejection_reason(19) is None

    def test_returns_none_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_post_rejection_reason

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert get_post_rejection_reason(19) is None


@pytest.mark.unit
class TestSoftDeletePosts:
    """Both halves of `soft_delete_posts`: WHAT status it writes, and that the reason rides along.

    These were two classes of the same name (#2037). The second shadowed the first, so
    `test_passes_rejection_reason_to_bulk_update` was defined and never collected — the
    rejection-reason path went untested for as long as both existed.
    """

    def test_sets_status_to_rejected(self, mock_database_connection):
        from cqc_lem.utilities.db import soft_delete_posts

        with patch("cqc_lem.platform.db.repositories.posts.bulk_update_posts") as mock_bulk:
            mock_bulk.return_value = True

            result = soft_delete_posts([10, 11])

            assert result is True
            mock_bulk.assert_called_once()
            _, kwargs = mock_bulk.call_args
            assert kwargs["status"].value == "rejected"

    def test_passes_rejection_reason_to_bulk_update(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, soft_delete_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            soft_delete_posts([7, 8], rejection_reason="Too long")

            args = mock_database_connection["cursor"].execute.call_args[0]
            assert PostStatus.REJECTED.value in args[1]
            assert "Too long" in args[1]


@pytest.mark.unit
class TestUpdateDbPostVideoUrl:
    def test_executes_update_with_url(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_video_url

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_db_post_video_url(19, "https://example.com/video.mp4")

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert "https://example.com/video.mp4" in args[1]
            assert 19 in args[1]


@pytest.mark.unit
class TestUpdateDbPostVideoModel:
    """The render model persisted per post (issue #1410)."""

    def test_writes_the_model_key(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_video_model

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_db_post_video_model(19, "veo3.1_fast")

            assert result is True
            sql, params = mock_database_connection["cursor"].execute.call_args[0]
            assert "video_model" in sql
            assert params == ("veo3.1_fast", 19)

    def test_none_clears_the_column(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_video_model

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            update_db_post_video_model(19, None)

            _sql, params = mock_database_connection["cursor"].execute.call_args[0]
            assert params == (None, 19)

    def test_a_long_model_is_truncated_to_the_column_width(self, mock_database_connection):
        from cqc_lem.utilities.db import update_db_post_video_model

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            update_db_post_video_model(19, "m" * 90)

            _sql, params = mock_database_connection["cursor"].execute.call_args[0]
            assert params[0] == "m" * 32


@pytest.mark.unit
class TestGetPosts:
    def test_returns_tuple_of_list_and_total(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 1}
            mock_database_connection["cursor"].fetchall.return_value = [
                {"id": 1, "content": "Test", "status": "pending", "post_type": "text",
                 "scheduled_time": "2024-01-01 12:00:00", "video_url": None, "carousel_slides": None}
            ]

            posts, total = get_posts(60)

            assert isinstance(posts, list)
            assert total == 1

    def test_pagination_params_forwarded(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, limit=25, offset=50, sort_order='desc', status_filter='pending')

            calls = mock_database_connection["cursor"].execute.call_args_list
            # Second call is the data query; it should contain LIMIT/OFFSET params
            data_call_args = calls[1][0][1]
            assert 25 in data_call_args  # limit
            assert 50 in data_call_args  # offset

    def test_status_filter_applied(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, status_filter='approved')

            calls = mock_database_connection["cursor"].execute.call_args_list
            count_call_params = calls[0][0][1]
            assert 'approved' in count_call_params

    def test_default_view_excludes_planning_skeleton_rows(self, mock_database_connection):
        """A `planning` skeleton row never appears in the default Review & Edit list (issue #1722).

        An unfilled row (body 'TBD') showing up unfiltered reads as a missing/duplicate post, not
        as a draft still queued to generate.
        """
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42)

            calls = mock_database_connection["cursor"].execute.call_args_list
            count_sql, count_params = calls[0][0]
            assert "status != %s" in count_sql
            assert 'planning' in count_params

    def test_explicit_planning_filter_is_respected(self, mock_database_connection):
        """An explicit `status_filter='planning'` is never overridden by the default exclusion.

        Only the unfiltered view hides `planning` rows — an explicit ask for them (e.g. internal
        tooling) still gets them.
        """
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, status_filter='planning')

            calls = mock_database_connection["cursor"].execute.call_args_list
            count_sql, count_params = calls[0][0]
            assert "status = %s" in count_sql
            assert "status != %s" not in count_sql
            assert 'planning' in count_params

    def test_post_type_filter_applied(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, post_type_filter='Video')

            calls = mock_database_connection["cursor"].execute.call_args_list
            count_sql, count_params = calls[0][0]
            assert "post_type = %s" in count_sql
            assert 'video' in count_params  # lowercased

    def test_search_adds_like_condition(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, search='ai AND marketing')

            count_sql, count_params = mock_database_connection["cursor"].execute.call_args_list[0][0]
            assert "content LIKE %s" in count_sql
            assert '%ai%' in count_params and '%marketing%' in count_params

    def test_sort_by_whitelisted_column(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, sort_by='status')

            data_sql = mock_database_connection["cursor"].execute.call_args_list[1][0][0]
            assert "ORDER BY status" in data_sql

    def test_sort_by_rejects_injection(self, mock_database_connection):
        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            get_posts(42, sort_by='content; DROP TABLE posts')

            data_sql = mock_database_connection["cursor"].execute.call_args_list[1][0][0]
            assert "DROP TABLE" not in data_sql
            assert "ORDER BY scheduled_time" in data_sql  # safe default

    def test_db_error_returns_empty(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("boom")

            posts, total = get_posts(42, search='ai')

            assert posts == [] and total == 0

    def test_start_date_filter_adds_lower_bound(self, mock_database_connection):
        from datetime import datetime, timezone

        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            start = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
            get_posts(42, start_date=start)

            count_sql, count_params = mock_database_connection["cursor"].execute.call_args_list[0][0]
            assert "scheduled_time >= %s" in count_sql
            assert datetime(2026, 7, 1, 0, 0, 0) in count_params

    def test_end_date_filter_adds_upper_bound(self, mock_database_connection):
        from datetime import datetime, timezone

        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            end = datetime(2026, 7, 31, 12, 30, 0, tzinfo=timezone.utc)
            get_posts(42, end_date=end)

            count_sql, count_params = mock_database_connection["cursor"].execute.call_args_list[0][0]
            assert "scheduled_time <= %s" in count_sql
            assert datetime(2026, 7, 31, 12, 30, 0) in count_params

    def test_date_range_converts_offset_to_naive_utc(self, mock_database_connection):
        from datetime import datetime, timedelta, timezone

        from cqc_lem.utilities.db import get_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"total": 0}
            mock_database_connection["cursor"].fetchall.return_value = []

            # EDT (UTC-4) midnight -> 04:00 UTC naive
            edt = timezone(timedelta(hours=-4))
            start = datetime(2026, 7, 15, 0, 0, 0, tzinfo=edt)
            get_posts(42, start_date=start)

            count_params = mock_database_connection["cursor"].execute.call_args_list[0][0][1]
            assert datetime(2026, 7, 15, 4, 0, 0) in count_params


@pytest.mark.unit
class TestBuildContentSearchClause:
    def test_empty_returns_none(self):
        from cqc_lem.utilities.db import build_content_search_clause
        assert build_content_search_clause('') == (None, [])
        assert build_content_search_clause('   ') == (None, [])
        assert build_content_search_clause(None) == (None, [])

    def test_single_term(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('ai')
        assert sql == 'content LIKE %s'
        assert params == ['%ai%']

    def test_and_or_not(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('ai AND marketing')
        assert ' AND ' in sql and params == ['%ai%', '%marketing%']
        sql, _ = build_content_search_clause('ai OR marketing')
        assert ' OR ' in sql
        sql, _ = build_content_search_clause('NOT ai')
        assert 'NOT' in sql

    def test_implicit_and(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('ai marketing')
        assert ' AND ' in sql and params == ['%ai%', '%marketing%']

    def test_grouping_and_phrase(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('(ai OR ml) AND NOT "growth hacking"')
        assert params == ['%ai%', '%ml%', '%growth hacking%']
        assert ' OR ' in sql and ' AND ' in sql and 'NOT' in sql

    def test_wildcards_escaped(self):
        from cqc_lem.utilities.db import build_content_search_clause
        _, params = build_content_search_clause('50%_off')
        assert params == ['%50\\%\\_off%']

    def test_unbalanced_falls_back_to_literal(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('(unbalanced OR')
        assert sql == 'content LIKE %s'
        assert params == ['%(unbalanced OR%']

    def test_custom_column(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, _ = build_content_search_clause('hi', column='message')
        assert sql == 'message LIKE %s'

    def test_empty_quotes_tokenize_to_nothing(self):
        from cqc_lem.utilities.db import build_content_search_clause
        # Non-blank input that yields no tokens (empty quoted phrase) → treated as no search.
        assert build_content_search_clause('""') == (None, [])

    def test_too_many_terms_falls_back_to_literal(self):
        from cqc_lem.utilities.db import build_content_search_clause
        query = " ".join(f"t{i}" for i in range(25))  # exceeds the term cap
        sql, params = build_content_search_clause(query)
        assert sql == 'content LIKE %s'
        assert params == [f"%{query}%"]

    def test_open_paren_without_close_falls_back(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('(ai')
        assert sql == 'content LIKE %s'
        assert params == ['%(ai%']

    def test_trailing_tokens_fall_back(self):
        from cqc_lem.utilities.db import build_content_search_clause
        sql, params = build_content_search_clause('ai )')
        assert sql == 'content LIKE %s'
        assert params == ['%ai )%']


@pytest.mark.unit
class TestGetPostByEmailIsGone:
    """`get_post_by_email` turned an ADDRESS into somebody's posts — the exact shape `GET /posts/`
    used to authenticate on. Its one caller resolves the session now, so the wrapper was deleted
    rather than deprecated (issue #914); this test is what stops it coming back.
    """

    def test_address_keyed_post_reader_no_longer_exists(self):
        import cqc_lem.utilities.db as db

        assert not hasattr(db, "get_post_by_email")


@pytest.mark.unit
class TestInsertPost:
    def test_inserts_post_and_returns_true(self, mock_database_connection):
        from cqc_lem.utilities.db import PostType, insert_post

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn, \
             patch("cqc_lem.platform.db.repositories.posts.get_user_id") as mock_get_user:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_get_user.return_value = 60
            mock_database_connection["cursor"].rowcount = 1

            result = insert_post(
                "test@example.com",
                "Test content",
                datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                PostType.TEXT,
            )

            assert result is True
            assert mock_database_connection["cursor"].execute.called
            mock_database_connection["connection"].commit.assert_called_once()

    def test_returns_false_when_user_not_found(self, mock_database_connection):
        from cqc_lem.utilities.db import PostType, insert_post

        with patch("cqc_lem.platform.db.repositories.posts.get_user_id") as mock_get_user:
            mock_get_user.return_value = None

            result = insert_post(
                "unknown@example.com",
                "content",
                datetime.now(tz=timezone.utc),
                PostType.TEXT,
            )

            assert result is False

    def test_inserts_with_explicit_status(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, PostType, insert_post

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn, \
             patch("cqc_lem.platform.db.repositories.posts.get_user_id", return_value=60):
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            insert_post("test@example.com", "content",
                        datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                        PostType.TEXT, status=PostStatus.APPROVED)

            sql, params = mock_database_connection["cursor"].execute.call_args[0]
            assert "status" in sql
            assert PostStatus.APPROVED.value in params

    def test_status_defaults_to_pending(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, PostType, insert_post

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn, \
             patch("cqc_lem.platform.db.repositories.posts.get_user_id", return_value=60):
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            insert_post("test@example.com", "content",
                        datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc), PostType.TEXT)

            _, params = mock_database_connection["cursor"].execute.call_args[0]
            assert PostStatus.PENDING.value in params


@pytest.mark.unit
class TestGetUserId:
    def test_returns_user_id_for_known_email(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_id

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            # cursor uses dictionary=True so fetchone returns a dict
            mock_database_connection["cursor"].fetchone.return_value = {"id": 42}

            result = get_user_id("test@example.com")

            assert result == 42

    def test_returns_none_for_unknown_email(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_id

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = None

            result = get_user_id("nobody@example.com")

            assert result is None


@pytest.mark.unit
class TestInsertPostExtended:
    def test_inserts_with_video_url(self, mock_database_connection):
        from cqc_lem.utilities.db import PostType, insert_post

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn, \
             patch("cqc_lem.platform.db.repositories.posts.get_user_id") as mock_uid:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_uid.return_value = 10
            mock_database_connection["cursor"].rowcount = 1

            result = insert_post(
                "test@example.com",
                "Video post",
                datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc),
                PostType.VIDEO,
                video_url="https://cdn.example.com/video.mp4",
            )

            assert result is True
            call_args = mock_database_connection["cursor"].execute.call_args[0]
            assert "https://cdn.example.com/video.mp4" in call_args[1]

    def test_inserts_with_carousel_slides(self, mock_database_connection):
        import json

        from cqc_lem.utilities.db import PostType, insert_post

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn, \
             patch("cqc_lem.platform.db.repositories.posts.get_user_id") as mock_uid:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_uid.return_value = 10
            mock_database_connection["cursor"].rowcount = 1

            slides = ["Slide one text", "Slide two text"]
            result = insert_post(
                "test@example.com",
                "Carousel caption",
                datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc),
                PostType.CAROUSEL,
                carousel_slides=slides,
            )

            assert result is True
            call_args = mock_database_connection["cursor"].execute.call_args[0]
            # carousel_slides should be serialized as JSON
            assert json.dumps(slides) in call_args[1]


@pytest.mark.unit
class TestGetPostType:
    def test_returns_post_type_enum(self, mock_database_connection):
        from cqc_lem.utilities.db import PostType, get_post_type

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"post_type": "carousel"}

            result = get_post_type(5)

            assert result == PostType.CAROUSEL

    def test_returns_none_when_not_found(self, mock_database_connection):
        from cqc_lem.utilities.db import get_post_type

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = None

            result = get_post_type(999)

            assert result is None


@pytest.mark.unit
class TestGetCarouselSlides:
    def test_returns_parsed_slides(self, mock_database_connection):
        import json

        from cqc_lem.utilities.db import get_carousel_slides

        slides = ["First slide", "Second slide"]
        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {
                "carousel_slides": json.dumps(slides)
            }

            result = get_carousel_slides(5)

            assert result == slides

    def test_returns_empty_list_when_null(self, mock_database_connection):
        from cqc_lem.utilities.db import get_carousel_slides

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {"carousel_slides": None}

            result = get_carousel_slides(5)

            assert result == []


@pytest.mark.unit
class TestBulkUpdatePosts:
    def test_updates_status_for_multiple_ids(self, mock_database_connection):
        from cqc_lem.utilities.db import PostStatus, bulk_update_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 3

            result = bulk_update_posts([1, 2, 3], status=PostStatus.APPROVED)

            assert result is True
            call_args = mock_database_connection["cursor"].execute.call_args[0]
            assert "approved" in call_args[1]
            mock_database_connection["connection"].commit.assert_called_once()

    def test_returns_false_for_empty_list(self, mock_database_connection):
        from cqc_lem.utilities.db import bulk_update_posts

        result = bulk_update_posts([])

        assert result is False

    def test_returns_false_when_no_fields_provided(self, mock_database_connection):
        from cqc_lem.utilities.db import bulk_update_posts

        result = bulk_update_posts([1, 2])

        assert result is False


@pytest.mark.unit
class TestUpdateLinkedinConnectionStatus:
    def test_updates_status(self, mock_database_connection):
        from cqc_lem.utilities.db import update_linkedin_connection_status

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_linkedin_connection_status(42, "connected")

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert "connected" in args[1]
            assert 42 in args[1]

    def test_returns_false_on_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import update_linkedin_connection_status

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert update_linkedin_connection_status(42, "disconnected") is False


@pytest.mark.unit
class TestGetUserSubscriptionInfo:
    def test_returns_subscription_dict(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_subscription_info

        expected = {
            "subscription_status": "trial",
            "subscription_tier": "free_trial",
            "trial_started_at": None,
            "trial_ends_at": None,
            "stripe_customer_id": None,
            "stripe_subscription_id": None,
        }
        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = expected

            result = get_user_subscription_info(7)

            assert result == expected

    def test_returns_none_on_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_user_subscription_info

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert get_user_subscription_info(7) is None


@pytest.mark.unit
class TestUpdateSubscriptionFromStripe:
    def test_updates_matching_customer(self, mock_database_connection):
        from cqc_lem.utilities.db import update_subscription_from_stripe

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_subscription_from_stripe("cus_123", "active", "starter", "sub_456")

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert "cus_123" in args[1]
            assert "active" in args[1]

    def test_returns_false_on_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import update_subscription_from_stripe

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert update_subscription_from_stripe("cus_123", "active", None, None) is False


@pytest.mark.unit
class TestGetUserPreferences:
    def test_returns_preferences(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_preferences

        expected = {"last_login_inactivate_delay": 90, "auto_schedule_posts": 0}
        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = expected

            result = get_user_preferences(5)

            assert result == expected

    def test_returns_defaults_on_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_user_preferences

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            result = get_user_preferences(5)
            # On DB error, safe defaults are returned so automation is not silently broken
            from cqc_lem.utilities.db import DEFAULT_CONTENT_BUFFER_DAYS, DEFAULT_CONTENT_BUFFER_MAX_POSTS
            # auto_schedule_posts falls back to False (#2366): an unreadable row holds posts for approval.
            assert result == {"last_login_inactivate_delay": None, "auto_schedule_posts": False,
                              "content_buffer_days": DEFAULT_CONTENT_BUFFER_DAYS,
                              "content_buffer_max_posts": DEFAULT_CONTENT_BUFFER_MAX_POSTS,
                              "content_language": None}

    def test_returns_defaults_when_row_missing(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_preferences

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = None

            result = get_user_preferences(99)
            assert result["auto_schedule_posts"] is False


@pytest.mark.unit
class TestUpdateUserPreferences:
    def test_updates_with_delay_and_auto_schedule(self, mock_database_connection):
        from cqc_lem.utilities.db import update_user_preferences

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_user_preferences(10, 60, True)

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert 60 in args[1]
            assert 1 in args[1]   # auto_schedule_posts=True → 1
            assert 10 in args[1]

    def test_null_delay_for_never(self, mock_database_connection):
        from cqc_lem.utilities.db import update_user_preferences

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 1

            result = update_user_preferences(10, None, False)

            assert result is True
            args = mock_database_connection["cursor"].execute.call_args[0]
            assert None in args[1]
            assert 0 in args[1]   # auto_schedule_posts=False → 0

    def test_returns_false_on_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import update_user_preferences

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert update_user_preferences(10, 90, False) is False


@pytest.mark.unit
class TestAdminStaysActive:
    """An `is_admin = 1` account never pays, so Stripe state must not take it out of any lane (#3074)."""

    def test_active_gate_lets_admin_through_subscription_check(self, mock_database_connection):
        from cqc_lem.utilities.db import get_active_user_ids

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = []

            get_active_user_ids()

            sql = mock_database_connection["cursor"].execute.call_args[0][0]
            assert "is_admin = 1" in sql
            # The admin bypass sits inside the subscription clause, not beside the other gates.
            assert sql.index("is_admin = 1") < sql.index("subscription_status = 'active'")
            assert sql.index("is_admin = 1") > sql.index("Must have an active or unexpired")
            # The other gates (token, disabled) still apply to an admin.
            assert "disabled_at IS NULL" in sql
            assert "linkedin_connection_status = 'connected'" in sql

    def test_token_gate_lets_admin_through_subscription_check(self, mock_database_connection):
        from cqc_lem.utilities.db import get_linkedin_token_user_ids

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = [(1,)]

            assert get_linkedin_token_user_ids() == [1]

            sql = mock_database_connection["cursor"].execute.call_args[0][0]
            assert sql.index("is_admin = 1") < sql.index("subscription_status = 'active'")

    @pytest.mark.parametrize("tier", [None, "starter"])
    def test_stripe_writer_never_matches_an_admin(self, mock_database_connection, tier):
        from cqc_lem.utilities.db import update_subscription_from_stripe

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].rowcount = 0

            result = update_subscription_from_stripe("cus_admin", "cancelled", tier, None)

            assert result is False
            sql = mock_database_connection["cursor"].execute.call_args[0][0]
            assert "stripe_customer_id = %s AND is_admin = 0" in sql


@pytest.mark.unit
class TestGetActiveUserIds:
    def test_returns_user_ids_from_query(self, mock_database_connection):
        from cqc_lem.utilities.db import get_active_user_ids

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = [(1,), (2,), (3,)]

            result = get_active_user_ids()

            assert result == [1, 2, 3]

    def test_returns_empty_list_on_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_active_user_ids

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            assert get_active_user_ids() == []

    def test_query_includes_linkedin_and_subscription_checks(self, mock_database_connection):
        from cqc_lem.utilities.db import get_active_user_ids

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = []

            get_active_user_ids()

            sql = mock_database_connection["cursor"].execute.call_args[0][0]
            assert "linkedin_connection_status" in sql

    def test_query_excludes_admin_disabled_users(self, mock_database_connection):
        # Issue #1603 — a disabled account must be absent from the ONE per-user gate every
        # automation lane reads through this function, not just from a badge nobody checks.
        from cqc_lem.utilities.db import get_active_user_ids

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = []

            get_active_user_ids()

            sql = mock_database_connection["cursor"].execute.call_args[0][0]
            assert "disabled_at IS NULL" in sql
            assert "subscription_status" in sql
            assert "last_login_inactivate_delay" in sql


# ---------------------------------------------------------------------------
# get_user_access_token — must use correct columns (not the old token_expiry)
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestGetUserAccessToken:
    def test_returns_token_when_not_expired(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_access_token

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = {
                "access_token": "my-access-token"
            }

            result = get_user_access_token(60)

        assert result == "my-access-token"

    def test_returns_none_when_token_missing(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_access_token

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = None

            result = get_user_access_token(99)

        assert result is None

    def test_sql_uses_access_token_created_at_not_token_expiry(self, mock_database_connection):
        """Regression: query must reference access_token_created_at, not the non-existent token_expiry."""
        from cqc_lem.utilities.db import get_user_access_token

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchone.return_value = None

            get_user_access_token(1)

        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "token_expiry" not in sql, (
            "token_expiry column does not exist; query references a non-existent column"
        )
        assert "access_token_created_at" in sql

    def test_returns_none_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_user_access_token

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            result = get_user_access_token(1)

        assert result is None


# ---------------------------------------------------------------------------
# get_orphaned_scheduled_posts — recovery for tasks lost on container restart
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestGetOrphanedScheduledPosts:
    def test_returns_posts_in_scheduled_status_past_cutoff(self, mock_database_connection):
        from cqc_lem.utilities.db import get_orphaned_scheduled_posts

        rows = [
            (1485, datetime(2026, 6, 19, 19, 45, 0, tzinfo=timezone.utc), 60),
        ]
        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = rows

            result = get_orphaned_scheduled_posts(lookback_hours=2)

        assert result == rows

    def test_returns_empty_list_when_none_orphaned(self, mock_database_connection):
        from cqc_lem.utilities.db import get_orphaned_scheduled_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = []

            result = get_orphaned_scheduled_posts()

        assert result == []

    def test_sql_filters_by_scheduled_status_and_cutoff(self, mock_database_connection):
        from cqc_lem.utilities.db import get_orphaned_scheduled_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = []

            get_orphaned_scheduled_posts(lookback_hours=3)

        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "scheduled" in sql.lower()
        assert "scheduled_time" in sql

    def test_cutoff_is_lookback_hours_before_now(self, mock_database_connection):
        """The cutoff passed to the query must be approximately (now - lookback_hours)."""
        from datetime import timedelta

        from cqc_lem.utilities.db import get_orphaned_scheduled_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].fetchall.return_value = []

            before = datetime.now(timezone.utc)
            get_orphaned_scheduled_posts(lookback_hours=2)
            after = datetime.now(timezone.utc)

        cutoff_arg = mock_database_connection["cursor"].execute.call_args[0][1][0]
        # cutoff should be roughly (now - 2h)
        expected_lo = before - timedelta(hours=2, seconds=5)
        expected_hi = after - timedelta(hours=2) + timedelta(seconds=5)
        assert expected_lo <= cutoff_arg <= expected_hi

    def test_returns_empty_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_orphaned_scheduled_posts

        with patch("cqc_lem.platform.db.connection.get_db_connection") as mock_conn:
            mock_conn.return_value = mock_database_connection["connection"]
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")

            result = get_orphaned_scheduled_posts()

        assert result == []


@pytest.mark.unit
class TestCatchupContactFrequency:
    """Per-contact cooldown/cap reads and the durable send claim (issue #1078)."""

    def test_last_catchup_sent_at_reads_max_timestamp(self, mock_database_connection):
        from cqc_lem.utilities.db import last_catchup_sent_at

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            sent = datetime(2026, 8, 7, 12, 0, 0)
            mock_database_connection["cursor"].fetchone.return_value = (sent,)
            result = last_catchup_sent_at(1, "https://www.linkedin.com/in/jane")
        assert result == sent

    def test_last_catchup_sent_at_returns_none_when_no_history(self, mock_database_connection):
        from cqc_lem.utilities.db import last_catchup_sent_at

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (None,)
            assert last_catchup_sent_at(1, "https://www.linkedin.com/in/jane") is None

    def test_last_catchup_sent_at_returns_none_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import last_catchup_sent_at

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")
            assert last_catchup_sent_at(1, "https://www.linkedin.com/in/jane") is None

    def test_catchup_touches_in_flight_are_the_users_with_a_sending_row(self, mock_database_connection):
        from cqc_lem.utilities.db import get_user_ids_with_catchup_touches_in_flight

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchall.return_value = [(7,), (9,)]
            result = get_user_ids_with_catchup_touches_in_flight()
        assert result == {7, 9}
        assert "status = 'sending'" in mock_database_connection["cursor"].execute.call_args.args[0]

    def test_catchup_touches_in_flight_fails_open_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import get_user_ids_with_catchup_touches_in_flight

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]), \
             patch("cqc_lem.platform.db.repositories.outreach.log_error"):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")
            assert get_user_ids_with_catchup_touches_in_flight() == set()

    def test_count_catchup_touches_for_contact_in_window_counts_sent_rows(self, mock_database_connection):
        from cqc_lem.utilities.db import count_catchup_touches_for_contact_in_window

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (3,)
            result = count_catchup_touches_for_contact_in_window(1, "https://www.linkedin.com/in/jane", 7)
        assert result == 3

    def test_count_catchup_touches_zero_when_days_non_positive(self, mock_database_connection):
        from cqc_lem.utilities.db import count_catchup_touches_for_contact_in_window

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            result = count_catchup_touches_for_contact_in_window(1, "https://www.linkedin.com/in/jane", 0)
        assert result == 0
        mock_database_connection["cursor"].execute.assert_not_called()

    def test_count_catchup_touches_zero_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import count_catchup_touches_for_contact_in_window

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")
            result = count_catchup_touches_for_contact_in_window(1, "https://www.linkedin.com/in/jane", 7)
        assert result == 0

    def test_claim_catchup_send_attempt_true_on_insert(self, mock_database_connection):
        from cqc_lem.utilities.db import claim_catchup_send_attempt

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert claim_catchup_send_attempt(3, 1, "https://www.linkedin.com/in/jane", "job_change", "2026-08") is True

    def test_claim_catchup_send_attempt_false_on_duplicate(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import claim_catchup_send_attempt

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.IntegrityError("dup")
            assert claim_catchup_send_attempt(
                3, 1, "https://www.linkedin.com/in/jane", "job_change", "2026-08"
            ) is False

    def test_release_catchup_send_attempt_deletes_the_claim(self, mock_database_connection):
        from cqc_lem.utilities.db import release_catchup_send_attempt

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert release_catchup_send_attempt(
                1, "https://www.linkedin.com/in/jane", "job_change", "2026-08") is True
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert sql.startswith("DELETE FROM catchup_send_attempts")

    def test_release_catchup_send_attempt_false_when_nothing_to_release(self, mock_database_connection):
        from cqc_lem.utilities.db import release_catchup_send_attempt

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 0
            assert release_catchup_send_attempt(
                1, "https://www.linkedin.com/in/jane", "job_change", "2026-08") is False

    def test_release_catchup_send_attempt_false_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import release_catchup_send_attempt

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("boom")
            assert release_catchup_send_attempt(
                1, "https://www.linkedin.com/in/jane", "job_change", "2026-08") is False

    def test_count_existing_double_sent_catchups_counts_repeated_sends(self, mock_database_connection):
        """It has to read `logs`.

        `catchup_touches` is UNIQUE on the milestone identity, so counting duplicates THERE could only
        ever report zero — and the duplicate this issue is about is one touch row sent twice.
        """
        from cqc_lem.utilities.db import count_existing_double_sent_catchups

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = (42,)
            assert count_existing_double_sent_catchups() == 42
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "FROM logs l" in sql and "action_type = 'dm'" in sql

    def test_count_existing_double_sent_catchups_zero_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import count_existing_double_sent_catchups

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")
            assert count_existing_double_sent_catchups() == 0

    def test_list_existing_double_sent_catchups_rolls_duplicates_up_per_contact(
            self, mock_database_connection):
        """The count alone can't be judged — box 3 of #1113 wants the (user, contact) pairs."""
        from cqc_lem.utilities.db import list_existing_double_sent_catchups

        first, last = datetime(2026, 8, 1, 9, 12), datetime(2026, 8, 1, 9, 14)
        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchall.return_value = [
                {"user_id": 1, "profile_url": "https://www.linkedin.com/in/jane",
                 "sends": 3, "duplicate_bodies": 1,
                 "first_sent_at": first, "last_sent_at": last, "repeat_gap_seconds": 120},
            ]
            assert list_existing_double_sent_catchups() == [
                {"user_id": 1, "profile_url": "https://www.linkedin.com/in/jane",
                 "sends": 3, "duplicate_bodies": 1,
                 "first_sent_at": first, "last_sent_at": last, "repeat_gap_seconds": 120},
            ]
        # Rows are read by column NAME, so a positional cursor would blow up in prod on a mock that
        # hands back dicts regardless — assert the dict cursor was actually asked for.
        mock_database_connection["connection"].cursor.assert_called_with(dictionary=True)
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "FROM logs l" in sql and "action_type = 'dm'" in sql
        # The DM body groups the duplicate but is never returned — it is message content.
        assert "d.message" not in sql.split(") d")[1]

    def test_list_existing_double_sent_catchups_reports_an_unstamped_gap_as_unknown(
            self, mock_database_connection):
        """An unstamped row has no gap, and 0 is the strongest retry signal there is.

        `logs.created_at` carries no NOT NULL, so that reading must never be invented.
        """
        from cqc_lem.utilities.db import list_existing_double_sent_catchups

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchall.return_value = [
                {"user_id": 1, "profile_url": "https://www.linkedin.com/in/jane",
                 "sends": 2, "duplicate_bodies": 1,
                 "first_sent_at": None, "last_sent_at": None, "repeat_gap_seconds": None},
            ]
            assert list_existing_double_sent_catchups()[0]["repeat_gap_seconds"] is None

    def test_list_existing_double_sent_catchups_empty_on_db_error(self, mock_database_connection):
        import mysql.connector

        from cqc_lem.utilities.db import list_existing_double_sent_catchups

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].execute.side_effect = mysql.connector.Error("err")
            assert list_existing_double_sent_catchups() == []

    def test_marking_a_touch_sent_stamps_last_sent_at(self, mock_database_connection):
        """The cooldown reads `last_sent_at`, so the status move is what has to write it."""
        from cqc_lem.utilities.db import CatchupTouchStatus, update_catchup_touch_status

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert update_catchup_touch_status(3, CatchupTouchStatus.SENT) is True
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "last_sent_at = NOW()" in sql

    def test_a_non_sent_status_move_leaves_last_sent_at_alone(self, mock_database_connection):
        from cqc_lem.utilities.db import CatchupTouchStatus, update_catchup_touch_status

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert update_catchup_touch_status(3, CatchupTouchStatus.SENDING) is True
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "last_sent_at" not in sql

    def test_patching_a_touch_to_sent_also_stamps_last_sent_at(self, mock_database_connection):
        from cqc_lem.utilities.db import CatchupTouchStatus, update_catchup_touch

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].rowcount = 1
            assert update_catchup_touch(3, message="ty", status=CatchupTouchStatus.SENT) is True
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        assert "last_sent_at = NOW()" in sql and "message = %s" in sql


@pytest.mark.unit
class TestEngagementPreferencesDefaults1078:
    """Issue #1078: per-contact catch-up frequency defaults and validation."""

    def _row(self, **overrides):
        base = {col: None for col in (
            "tone", "comment_length", "comment_style", "use_emojis", "use_hashtags",
            "include_topics", "exclude_topics", "include_keywords", "exclude_keywords",
            "include_authors", "exclude_authors", "post_types", "focus_topics",
            "business_goals", "personal_goals", "authenticity_score_min",
            "post_similarity_max_pct", "min_reactions", "max_post_age_hours",
            "reply_to_own_comments", "max_comments_per_day", "max_dms_per_day",
            "max_invites_per_day", "max_company_page_invites_per_day",
            "connection_request_mode", "connection_targeting_mode", "connection_target_authors",
            "min_connection_icp_score", "default_buyer_stage", "default_video_quality",
            "reply_check_mode", "reply_sweeps_per_day", "reply_max_post_age_days",
            "feed_fallback_when_empty", "link_in_first_comment", "max_catchup_touches_per_day",
            "catchup_touch_mode", "catchup_event_types", "catchup_message_source",
            "min_catchup_contact_interval_days", "max_catchup_touches_per_contact_days",
            "posts_per_week", "posting_days", "text_post_images", "roster_auto_follow",
            "max_follows_per_day", "roster_auto_connect")}
        base.update(overrides)
        return base

    def test_defaults_are_applied_when_row_missing(self, mock_database_connection):
        from cqc_lem.utilities.db import (
            CATCHUP_MAX_PER_CONTACT_DAYS_DEFAULT,
            CATCHUP_MIN_CONTACT_INTERVAL_DAYS_DEFAULT,
            update_engagement_preferences,
        )

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None
            mock_database_connection["cursor"].rowcount = 1
            update_engagement_preferences(1, {})
        sql = mock_database_connection["cursor"].execute.call_args[0][0]
        params = mock_database_connection["cursor"].execute.call_args[0][1]
        assert "min_catchup_contact_interval_days" in sql
        assert "max_catchup_touches_per_contact_days" in sql
        # The two catch-up defaults are the last numeric columns before posts_per_week.
        assert params[40] == CATCHUP_MIN_CONTACT_INTERVAL_DAYS_DEFAULT
        assert params[41] == CATCHUP_MAX_PER_CONTACT_DAYS_DEFAULT

    def test_out_of_range_values_are_clamped(self, mock_database_connection):
        from cqc_lem.utilities.db import (
            CATCHUP_MAX_PER_CONTACT_DAYS_MAX,
            CATCHUP_MIN_CONTACT_INTERVAL_DAYS_MAX,
            update_engagement_preferences,
        )

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None
            mock_database_connection["cursor"].rowcount = 1
            update_engagement_preferences(1, {
                "min_catchup_contact_interval_days": 9999,
                "max_catchup_touches_per_contact_days": 9999,
            })
        params = mock_database_connection["cursor"].execute.call_args[0][1]
        assert params[40] == CATCHUP_MIN_CONTACT_INTERVAL_DAYS_MAX
        assert params[41] == CATCHUP_MAX_PER_CONTACT_DAYS_MAX

    def test_negative_values_are_clamped_to_zero(self, mock_database_connection):
        from cqc_lem.utilities.db import update_engagement_preferences

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None
            mock_database_connection["cursor"].rowcount = 1
            update_engagement_preferences(1, {
                "min_catchup_contact_interval_days": -5,
                "max_catchup_touches_per_contact_days": -1,
            })
        params = mock_database_connection["cursor"].execute.call_args[0][1]
        assert params[40] == 0
        assert params[41] == 0

    def test_unparseable_values_fall_back_to_the_defaults(self, mock_database_connection):
        """A junk value must not reach the column — the guard falls back rather than raising."""
        from cqc_lem.utilities.db import (
            CATCHUP_MAX_PER_CONTACT_DAYS_DEFAULT,
            CATCHUP_MIN_CONTACT_INTERVAL_DAYS_DEFAULT,
            update_engagement_preferences,
        )

        with patch(_GET_CONN, return_value=mock_database_connection["connection"]):
            mock_database_connection["cursor"].fetchone.return_value = None
            mock_database_connection["cursor"].rowcount = 1
            update_engagement_preferences(1, {
                "min_catchup_contact_interval_days": "soon",
                "max_catchup_touches_per_contact_days": ["nope"],
            })
        params = mock_database_connection["cursor"].execute.call_args[0][1]
        assert params[40] == CATCHUP_MIN_CONTACT_INTERVAL_DAYS_DEFAULT
        assert params[41] == CATCHUP_MAX_PER_CONTACT_DAYS_DEFAULT
