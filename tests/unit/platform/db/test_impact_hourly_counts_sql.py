"""#2936: the impact leads query must GROUP BY the COALESCE expression, not the bare `stage` column.

MySQL resolves a GROUP BY name to the table column first, so grouping by `stage` while selecting
COALESCE(manual_stage, stage) violates only_full_group_by (error 1055).
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from cqc_lem.platform.db.repositories import posts as repo


def test_leads_query_groups_by_the_selected_expression():
    cur = MagicMock()
    cur.fetchall.return_value = []

    @contextmanager
    def _ctx(**_kw):
        yield cur

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = datetime(2026, 12, 2, tzinfo=timezone.utc)
    with patch.object(repo, "db_cursor", _ctx):
        out = repo.get_impact_hourly_counts(1, start, end)

    assert out == {"logs": [], "leads": []}
    leads_sql = cur.execute.call_args_list[1].args[0]
    assert "GROUP BY hour, COALESCE(manual_stage, stage)" in leads_sql


def test_hour_bucket_sql_has_no_percent_specifiers():
    """#2942: `%%` reaching MySQL unescaped made the bucket the literal '%Y-%m-%d %H'."""
    cur = MagicMock()
    cur.fetchall.return_value = []

    @contextmanager
    def _ctx(**_kw):
        yield cur

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch.object(repo, "db_cursor", _ctx):
        repo.get_impact_hourly_counts(1, start, start)

    for call in cur.execute.call_args_list:
        sql = call.args[0]
        assert "DATE_FORMAT" not in sql
        assert sql.count("%") == sql.count("%s")
