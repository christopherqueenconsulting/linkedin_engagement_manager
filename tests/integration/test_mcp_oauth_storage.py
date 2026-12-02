"""The MCP OAuth storage against a live, migrated MySQL (#2692, design §8.2).

The unit lane proves each transaction's SQL shape with a fake cursor; this runs the real statements,
locks and foreign keys: a full code-to-refresh lifecycle, refresh reuse revoking the family, eager
revocation reaching an IDLE grant, exposure of an older access token, code single use under
concurrency, PAT isolation and housekeeping. Nothing that touches identity is patched.
"""

import threading
from datetime import datetime, timedelta, timezone

import mysql.connector
import pytest

from cqc_lem.api.oauth.validation import s256
from cqc_lem.utilities import db
from cqc_lem.utilities.crypto import hash_session_token

pytestmark = pytest.mark.integration

_EMAIL = "mcp-oauth-2692@example.test"
_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
_VERIFIER = "integration-verifier-" + "x" * 30


def _schema_available() -> bool:
    try:
        connection = mysql.connector.connect(connect_timeout=3, **db._get_mysql_config())
    except Exception:  # noqa: BLE001 - no server here: skip
        return False
    try:
        cursor = connection.cursor()
        cursor.execute("SHOW TABLES LIKE 'oauth_grants'")
        present = bool(cursor.fetchone())
        cursor.close()
        return present
    except Exception:  # noqa: BLE001
        return False
    finally:
        connection.close()


def _exec(sql: str, params: tuple = (), fetch: bool = False):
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


def _cleanup(user_id=None, client_ids=()):
    for client_id in client_ids:
        _exec("DELETE FROM oauth_clients WHERE client_id=%s", (client_id,))
    if user_id:
        _exec("DELETE FROM auth_audit_log WHERE user_id=%s", (user_id,))
        _exec("DELETE FROM sessions WHERE user_id=%s", (user_id,))
    _exec("DELETE FROM users WHERE email=%s", (_EMAIL,))


@pytest.fixture
def ctx():
    if not _schema_available():
        pytest.skip("no migrated MySQL schema with the OAuth tables available")
    _cleanup()
    uid = db.add_user_by_email(_EMAIL)
    assert uid
    clients: list = []
    yield {"user_id": uid, "clients": clients}
    _cleanup(uid, clients)


def _client(ctx) -> str:
    client_id = db.register_oauth_client("ChatGPT", [_REDIRECT],
                                         ["authorization_code", "refresh_token"], None, None)["client_id"]
    ctx["clients"].append(client_id)
    return client_id


def _approve(ctx, client_id: str, ttl_days: int = 30, scope: str = "mcp") -> tuple:
    handle = f"handle-{client_id}-{datetime.now().timestamp()}"
    db.create_authorization_request(hash_session_token(handle), hash_session_token("txn"),
                                    client_id, _REDIRECT, "st", s256(_VERIFIER),
                                    "http://testserver/api/mcp", scope)
    code = f"code-{handle}"
    approved = db.approve_authorization_request(hash_session_token(handle), ctx["user_id"], scope,
                                                ttl_days, hash_session_token(code),
                                                {"destination": "ChatGPT"})
    assert approved is not None
    return approved, code


def _exchange(client_id: str, code: str, verifier: str = _VERIFIER):
    return db.exchange_authorization_code(hash_session_token(code), client_id, _REDIRECT,
                                          s256(verifier), "ChatGPT")


def _grant(grant_id: int) -> dict:
    return _exec("SELECT * FROM oauth_grants WHERE id=%s", (grant_id,), fetch=True)[0]


class TestLifecycle:
    def test_code_to_refresh_to_reuse(self, ctx):
        client_id = _client(ctx)
        approved, code = _approve(ctx, client_id)

        login_sql = "SELECT last_login FROM users WHERE id=%s"
        before = _exec(login_sql, (ctx["user_id"],), fetch=True)[0]["last_login"]
        assert _exchange(client_id, code, verifier="wrong-" + "y" * 40).outcome == "invalid_grant"
        issued = _exchange(client_id, code)
        assert issued.outcome == "issued", "a wrong verifier must not have consumed the code"
        found = db.resolve_session_checked(issued.access_token)
        assert found["scope"] == "mcp" and found["oauth_grant_id"] == approved.grant_id
        after = _exec(login_sql, (ctx["user_id"],), fetch=True)[0]["last_login"]
        assert after == before, "issuing a token is not a login"

        rotated = db.rotate_refresh_token(hash_session_token(issued.refresh_token), client_id, None,
                                          "ChatGPT")
        assert rotated.outcome == "issued"
        reused = db.rotate_refresh_token(hash_session_token(issued.refresh_token), client_id, None,
                                         "ChatGPT")
        assert reused.outcome == "refresh_reused" and reused.within_grace is True
        assert _grant(approved.grant_id)["revoked_reason"] == "refresh_reused"
        assert db.resolve_session_checked(rotated.access_token) is None
        assert db.resolve_session_checked(issued.access_token) is None

    def test_a_second_code_exchange_revokes_the_grant(self, ctx):
        client_id = _client(ctx)
        approved, code = _approve(ctx, client_id)
        assert _exchange(client_id, code).outcome == "issued"
        assert _exchange(client_id, code).outcome == "code_reused"
        assert _grant(approved.grant_id)["revoked_reason"] == "code_reused"

    def test_access_ttl_is_capped_at_the_grant(self, ctx):
        client_id = _client(ctx)
        approved, code = _approve(ctx, client_id)
        soon = (datetime.now(timezone.utc) + timedelta(minutes=10)).replace(tzinfo=None)
        _exec("UPDATE oauth_grants SET expires_at=%s WHERE id=%s", (soon, approved.grant_id))
        issued = _exchange(client_id, code)
        assert issued.outcome == "issued" and issued.expires_in <= 600


class TestEagerRevocation:
    def _live(self, ctx):
        client_id = _client(ctx)
        approved, code = _approve(ctx, client_id)
        issued = _exchange(client_id, code)
        assert issued.outcome == "issued"
        return client_id, approved, issued

    def test_revoke_all_reaches_an_idle_grant(self, ctx):
        client_id, approved, issued = self._live(ctx)
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(tzinfo=None)
        _exec("UPDATE sessions SET expires_at=%s WHERE oauth_grant_id=%s", (past, approved.grant_id))
        db.revoke_sessions_by_scope(db.MCP_SESSION_SCOPES, reason="integration")
        out = db.rotate_refresh_token(hash_session_token(issued.refresh_token), client_id, None, "x")
        assert out.outcome == "invalid_grant"
        assert _grant(approved.grant_id)["revoked_reason"] == "revoke_all"

    def test_sign_out_everywhere_revokes_grants(self, ctx):
        client_id, approved, issued = self._live(ctx)
        db.revoke_other_sessions(ctx["user_id"])
        assert _grant(approved.grant_id)["revoked_reason"] == "session_revoked"
        assert db.rotate_refresh_token(hash_session_token(issued.refresh_token), client_id, None,
                                       "x").outcome == "invalid_grant"

    def test_exposure_of_the_previous_access_token_revokes_the_grant(self, ctx):
        client_id, approved, issued = self._live(ctx)
        rotated = db.rotate_refresh_token(hash_session_token(issued.refresh_token), client_id, None,
                                          "x")
        assert db.resolve_session_checked(issued.access_token) is not None, "still live (R6)"
        assert db.revoke_session_by_token(issued.access_token)
        assert _grant(approved.grant_id)["revoked_reason"] == "exposed"
        assert db.resolve_session_checked(rotated.access_token) is None

    def test_a_refresh_racing_sign_out_leaves_nothing_live(self, ctx):
        client_id, approved, issued = self._live(ctx)
        results: dict = {}
        barrier = threading.Barrier(2)

        def _refresh():
            barrier.wait()
            results["refresh"] = db.rotate_refresh_token(
                hash_session_token(issued.refresh_token), client_id, None, "x")

        def _sign_out():
            barrier.wait()
            results["signout"] = db.revoke_other_sessions(ctx["user_id"])

        threads = [threading.Thread(target=_refresh), threading.Thread(target=_sign_out)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert _grant(approved.grant_id)["revoked_at"] is not None
        live = _exec("SELECT COUNT(*) AS n FROM sessions WHERE oauth_grant_id=%s AND revoked_at IS NULL",
                     (approved.grant_id,), fetch=True)[0]["n"]
        assert live == 0


class TestConcurrencyAndIsolation:
    def test_one_code_two_concurrent_exchanges(self, ctx):
        client_id = _client(ctx)
        _approved, code = _approve(ctx, client_id)
        outcomes: list = []
        barrier = threading.Barrier(2)

        def _go():
            barrier.wait()
            outcomes.append(_exchange(client_id, code).outcome)

        threads = [threading.Thread(target=_go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(outcomes) == ["code_reused", "issued"]

    def test_approve_racing_a_refresh_for_the_same_user_neither_deadlocks(self, ctx):
        """Approve locks users then grants; refresh's sessions INSERT needs the users row (FK)."""
        client_id, _approved, issued = TestEagerRevocation()._live(ctx)
        other = _client(ctx)
        handle = f"handle-race-{datetime.now().timestamp()}"
        db.create_authorization_request(hash_session_token(handle), hash_session_token("txn"),
                                        other, _REDIRECT + "?race", "st", s256(_VERIFIER),
                                        "http://testserver/api/mcp", "mcp")
        results: dict = {}
        barrier = threading.Barrier(2)

        def _refresh():
            barrier.wait()
            try:
                results["refresh"] = db.rotate_refresh_token(
                    hash_session_token(issued.refresh_token), client_id, None, "x").outcome
            except db.OAuthStoreUnavailable:
                results["refresh"] = "unavailable"

        def _approve_other():
            barrier.wait()
            try:
                results["approve"] = db.approve_authorization_request(
                    hash_session_token(handle), ctx["user_id"], "mcp", 30,
                    hash_session_token("race-code"), {"destination": "ChatGPT"}) is not None
            except db.OAuthStoreUnavailable:
                results["approve"] = "unavailable"

        threads = [threading.Thread(target=_refresh), threading.Thread(target=_approve_other)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert results == {"refresh": "issued", "approve": True}, "no 1213 rollback on either side"

    def test_pat_readers_never_see_oauth_rows(self, ctx):
        client_id = _client(ctx)
        _approved, code = _approve(ctx, client_id)
        assert _exchange(client_id, code).outcome == "issued"
        assert db.list_sessions_by_scope(ctx["user_id"], db.MCP_SESSION_SCOPES) == []
        assert db.count_active_sessions(ctx["user_id"], db.MCP_SESSION_SCOPES) == 0

    def test_supersede_by_redirect_keeps_one_grant(self, ctx):
        first, _ = _approve(ctx, _client(ctx))
        second, _ = _approve(ctx, _client(ctx))
        assert second.superseded_grant_ids == [first.grant_id]
        assert _grant(first.grant_id)["revoked_reason"] == "superseded"

    def test_housekeeping_deletes_orphan_access_rows(self, ctx):
        client_id = _client(ctx)
        approved, code = _approve(ctx, client_id)
        assert _exchange(client_id, code).outcome == "issued"
        old = (datetime.now(timezone.utc) - timedelta(days=8)).replace(tzinfo=None)
        _exec("UPDATE oauth_grants SET revoked_at=%s, revoked_reason='user' WHERE id=%s",
              (old, approved.grant_id))
        counts = db.oauth_housekeeping()
        assert counts is not None and counts["sessions"] >= 1
        left = _exec("SELECT COUNT(*) AS n FROM sessions WHERE oauth_grant_id=%s",
                     (approved.grant_id,), fetch=True)[0]["n"]
        assert left == 0
