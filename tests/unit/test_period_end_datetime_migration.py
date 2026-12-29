"""Issue #3075: `subscription_current_period_end` widens to DATETIME without shifting any value.

TIMESTAMP caps at 2038-01-19, so a comp account cannot carry a later end date. The conversion is
only safe when the session is pinned to UTC first (TIMESTAMP converts through the session zone,
DATETIME does not), and only for a column that is still a TIMESTAMP.
"""
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_MIGRATION = (Path(__file__).resolve().parents[2] / "compose/local/database/migrations"
              / "V20261223220846__widen_subscription_current_period_end_to_datetime.sql")


@pytest.fixture(scope="module")
def sql() -> str:
    return _MIGRATION.read_text()


def _statements(sql: str) -> list[str]:
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()]


def test_session_is_pinned_to_utc_before_the_conversion(sql):
    stmts = _statements(sql)
    assert stmts[0] == "SET time_zone = '+00:00'"
    alter = next(i for i, s in enumerate(stmts) if "MODIFY COLUMN" in s)
    assert alter > 0


def test_converts_to_datetime_nullable_and_only_from_timestamp(sql):
    assert re.search(r"@_col_type\s*=\s*'timestamp'", sql)
    assert ("ALTER TABLE users MODIFY COLUMN subscription_current_period_end DATETIME NULL"
            in sql)


def test_trial_ends_at_is_left_alone(sql):
    code = "\n".join(s for s in _statements(sql))
    assert "trial_ends_at" not in code
