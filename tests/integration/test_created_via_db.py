"""Issue #2691 (MCP P7, owner ruling O9): `created_via` round-trips through a real MySQL.

The unit lane pins the SQL text and the parameter order. Only a real server proves the migration
added the column to `curated_sources`, that each writer's value lands in it, that the readers hand it
back, and that an omitted value is stored NULL (unknown), never a default.
"""

from typing import Any, Iterator

import mysql.connector
import pytest

from cqc_lem.utilities import db
from cqc_lem.utilities.db import CreatedVia

pytestmark = pytest.mark.integration

_EMAIL = "created-via-2691@example.test"


def _schema_available() -> bool:
    """True when the configured MySQL is reachable and carries the curated_sources table."""
    try:
        connection = mysql.connector.connect(connect_timeout=3, **db._get_mysql_config())
    except Exception:  # noqa: BLE001 - unset/incomplete DB env means "no server here", so skip
        return False
    try:
        cursor = connection.cursor()
        cursor.execute("SHOW TABLES LIKE 'curated_sources'")
        present = bool(cursor.fetchone())
        cursor.close()
        return present
    except Exception:  # noqa: BLE001
        return False
    finally:
        connection.close()


def _exec(sql: str, params: tuple = (), fetch: bool = False) -> Any:
    connection = db.get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(sql, params)
        rows = cursor.fetchall() if fetch else None
        connection.commit()
        return rows
    finally:
        cursor.close()
        connection.close()


def _cleanup() -> None:
    uid = db.get_user_id(_EMAIL)
    if uid:
        # curated_sources carries no FK to users, so it is not cleared by the cascade.
        _exec("DELETE FROM curated_sources WHERE user_id=%s", (uid,))
    _exec("DELETE FROM users WHERE email=%s", (_EMAIL,))


@pytest.fixture
def user_id() -> Iterator[int]:
    if not _schema_available():
        pytest.skip("no migrated MySQL schema available")
    _cleanup()
    db.add_user(_EMAIL, "x")
    uid = db.get_user_id(_EMAIL)
    assert uid, "test user was not created"
    yield uid
    _cleanup()


def test_a_curated_source_keeps_its_creator_and_an_unnamed_one_is_null(user_id: int) -> None:
    pasted = db.insert_curated_source(user_id, {"platform": "manual", "url": "https://a.test/1"},
                                      created_via=CreatedVia.UI)
    legacy = db.insert_curated_source(user_id, {"platform": "manual", "url": "https://a.test/2"})
    assert pasted and legacy
    assert db.get_curated_source(pasted, user_id=user_id)["created_via"] == "ui"
    assert db.get_curated_source(legacy, user_id=user_id)["created_via"] is None
    # A re-collected URL is a no-op, so the first writer's provenance stands.
    assert db.insert_curated_source(user_id, {"platform": "rss", "url": "https://a.test/1"},
                                    created_via=CreatedVia.PIPELINE) is None
    listed = {r["id"]: r["created_via"] for r in db.get_curated_sources(user_id)}
    assert listed == {pasted: "ui", legacy: None}


def test_an_outreach_target_keeps_its_creator(user_id: int) -> None:
    target = db.insert_outreach_target(user_id, "https://www.linkedin.com/in/created-via-2691",
                                       created_via=CreatedVia.PIPELINE)
    assert target
    assert db.get_outreach_target(target)["created_via"] == "pipeline"
