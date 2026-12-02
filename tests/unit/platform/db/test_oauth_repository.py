"""The MCP OAuth storage (#2692): the transactions that decide every security property.

Each test drives one repository function against the shared fake cursor and asserts on the SQL it
ran, because what matters is what is WRITTEN, and in which order: a code is not consumed by a failed
check, a reuse revokes the family, grants are locked before sessions, PATs never see OAuth rows.
"""

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import mysql.connector
import pytest

from cqc_lem.api.oauth.validation import s256
from cqc_lem.utilities.crypto import hash_session_token

pytestmark = pytest.mark.unit

_ERR = mysql.connector.Error("boom")
C = "lem_mcpc_client"
V = "v" * 64


def _conn(conn: Any) -> Any:
    return patch("cqc_lem.platform.db.connection.get_db_connection", return_value=conn)


def _sql(cursor: Any) -> list[str]:
    return [c.args[0] for c in cursor.execute.call_args_list]


def _writes(cursor: Any) -> list[str]:
    return [s for s in _sql(cursor) if s.lstrip().split()[0] in ("UPDATE", "INSERT", "DELETE")]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _request(**kw: Any) -> dict:
    row = {"id": 5, "client_id": C, "redirect_uri": "https://chatgpt.com/cb",
           "code_challenge": s256(V), "status": "approved", "grant_id": 9,
           "code_expires_at": (_now() + timedelta(seconds=50)).replace(tzinfo=None)}
    row.update(kw)
    return row


def _grant(**kw: Any) -> dict:
    row = {"id": 9, "user_id": 42, "client_id": C, "scope": "mcp",
           "expires_at": (_now() + timedelta(days=30)).replace(tzinfo=None), "revoked_at": None,
           "current_session_id": 700, "client_name_at_consent": "ChatGPT",
           "redirect_uri": "https://chatgpt.com/cb", "client_disabled": 0}
    row.update(kw)
    return row


def _exchange(fake_cursor: Any, fetch_one: list, verifier: str = V, redirect: str = "https://chatgpt.com/cb",
              client: str = C, fetch_all: Any = None) -> tuple:
    from cqc_lem.utilities.db import exchange_authorization_code

    # The unlocked owner read, then the shared users-row lock, come before the request lock.
    conn, cursor = fake_cursor(fetch_one_side_effect=[{"user_id": 42}, {"id": 42}, *fetch_one],
                               fetch_all_side_effect=fetch_all, lastrowid=700)
    with _conn(conn):
        out = exchange_authorization_code(hash_session_token("code"), client, redirect,
                                          s256(verifier), "ChatGPT")
    return out, cursor, conn


class TestCodeExchange:
    def test_a_good_exchange_consumes_then_issues(self, fake_cursor: Any) -> None:
        out, cursor, conn = _exchange(fake_cursor, [_request(), _grant()])
        assert out.outcome == "issued"
        assert out.access_token.startswith("lem_mcp_at_") and out.refresh_token.startswith("lem_mcp_rt_")
        assert out.expires_in == 3600 and out.scope == "mcp" and out.user_id == 42
        sql = _sql(cursor)
        assert "FOR UPDATE" not in sql[0], "the owner read takes no lock"
        user_lock = next(i for i, s in enumerate(sql) if s.startswith("SELECT id FROM users"))
        request_lock = next(i for i, s in enumerate(sql)
                            if "FROM oauth_authorization_requests" in s and "FOR UPDATE" in s)
        grant_lock = next(i for i, s in enumerate(sql) if "FROM oauth_grants g" in s)
        assert "FOR SHARE" in sql[user_lock]
        assert user_lock < request_lock < grant_lock, "users -> request -> grant, as approve"
        writes = _writes(cursor)
        assert writes[0].startswith("UPDATE oauth_authorization_requests SET status")
        session_insert = next(c for c in cursor.execute.call_args_list
                              if c.args[0].startswith("INSERT INTO sessions"))
        assert "oauth_grant_id" in session_insert.args[0]
        assert session_insert.args[1][-1] == 9
        assert session_insert.args[1][0] == hash_session_token(out.access_token)
        assert not any("last_login" in s for s in sql), "a token issue is not a login"
        rt = next(c for c in cursor.execute.call_args_list
                  if c.args[0].startswith("INSERT INTO oauth_refresh_tokens"))
        assert rt.args[1][0] == hash_session_token(out.refresh_token)
        conn.commit.assert_called_once()

    @pytest.mark.parametrize("kwargs", [{"verifier": "w" * 64},
                                        {"redirect": "https://chatgpt.com/cb/"},
                                        {"client": "lem_mcpc_other"}])
    def test_a_failed_check_does_not_consume_the_code(self, fake_cursor: Any, kwargs: dict) -> None:
        out, cursor, _ = _exchange(fake_cursor, [_request(), _grant()], **kwargs)
        assert out.outcome == "invalid_grant"
        assert _writes(cursor) == []

    def test_the_right_verifier_still_works_after_a_wrong_one(self, fake_cursor: Any) -> None:
        bad, _c, _ = _exchange(fake_cursor, [_request(), _grant()], verifier="w" * 64)
        good, _c2, _ = _exchange(fake_cursor, [_request(), _grant()])
        assert bad.outcome == "invalid_grant" and good.outcome == "issued"

    @pytest.mark.parametrize("request_row", [None, _request(status="pending"),
                                             _request(status="denied"),
                                             _request(code_expires_at=datetime(2020, 1, 1))])
    def test_unknown_unapproved_or_expired_codes(self, fake_cursor: Any, request_row: Any) -> None:
        out, cursor, _ = _exchange(fake_cursor, [request_row, _grant()])
        assert out.outcome == "invalid_grant" and _writes(cursor) == []

    @pytest.mark.parametrize("grant", [_grant(revoked_at=datetime(2026, 1, 1)),
                                       _grant(expires_at=datetime(2020, 1, 1)),
                                       _grant(client_disabled=1), None])
    def test_a_dead_grant_issues_nothing(self, fake_cursor: Any, grant: Any) -> None:
        out, cursor, _ = _exchange(fake_cursor, [_request(), grant])
        assert out.outcome == "invalid_grant" and _writes(cursor) == []

    def test_a_second_exchange_revokes_the_grant(self, fake_cursor: Any) -> None:
        out, cursor, _ = _exchange(fake_cursor, [_request(status="exchanged")],
                                   fetch_all=[[{"id": 9, "user_id": 42, "client_id": C}]])
        assert out.outcome == "code_reused" and out.user_id == 42
        calls = cursor.execute.call_args_list
        revoke = next(c for c in calls if c.args[0].startswith("UPDATE oauth_grants SET revoked_at"))
        assert revoke.args[1][1] == "code_reused"
        audits = [c.args[1][2] for c in calls if c.args[0].startswith("INSERT INTO auth_audit_log")]
        assert "mcp_oauth_code_reused" in audits and "mcp_oauth_revoked" in audits
        assert not any(c.args[0].startswith("INSERT INTO sessions") for c in calls)

    def test_the_access_ttl_is_capped_at_the_grant(self, fake_cursor: Any) -> None:
        grant = _grant(expires_at=(_now() + timedelta(seconds=600)).replace(tzinfo=None))
        out, cursor, _ = _exchange(fake_cursor, [_request(), grant])
        assert out.outcome == "issued" and 590 <= out.expires_in <= 600
        insert = next(c for c in cursor.execute.call_args_list
                      if c.args[0].startswith("INSERT INTO sessions"))
        expires_at = insert.args[1][2]
        assert expires_at <= _now() + timedelta(seconds=601)

    def test_an_unknown_code_takes_no_lock(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import exchange_authorization_code

        conn, cursor = fake_cursor(fetch_one_side_effect=[None])
        with _conn(conn):
            out = exchange_authorization_code(hash_session_token("code"), C, "r", "c", "l")
        assert out.outcome == "invalid_grant" and len(_sql(cursor)) == 1

    def test_a_store_fault_raises(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import OAuthStoreUnavailable, exchange_authorization_code

        conn, _ = fake_cursor(execute_error=_ERR)
        with _conn(conn), pytest.raises(OAuthStoreUnavailable):
            exchange_authorization_code("h", C, "r", "c", "l")


def _rotate(fake_cursor: Any, fetch_one: list, fetch_all: Any = None, client: str = C,
            scope: Any = None) -> tuple:
    from cqc_lem.utilities.db import rotate_refresh_token

    if fetch_one and fetch_one[0] is not None:
        # The unlocked token read carries the grant's owner; the shared users-row lock follows.
        fetch_one = [{**fetch_one[0], "user_id": 42}, {"id": 42}, *fetch_one[1:]]
    conn, cursor = fake_cursor(fetch_one_side_effect=fetch_one, fetch_all_side_effect=fetch_all,
                               lastrowid=701)
    with _conn(conn):
        out = rotate_refresh_token(hash_session_token("rt"), client, scope, "ChatGPT")
    return out, cursor


def _token(**kw: Any) -> dict:
    row = {"id": 30, "grant_id": 9, "expires_at": (_now() + timedelta(days=20)).replace(tzinfo=None),
           "used_at": None, "revoked_at": None}
    row.update(kw)
    return row


class TestRefresh:
    def test_rotation_marks_used_and_issues_a_new_pair(self, fake_cursor: Any) -> None:
        out, cursor = _rotate(fake_cursor, [{"grant_id": 9}, _grant(), _token(), {"revoked_at": None}])
        assert out.outcome == "issued"
        sql = _sql(cursor)
        grant_lock = next(i for i, s in enumerate(sql) if "FROM oauth_grants g" in s)
        token_lock = next(i for i, s in enumerate(sql) if "FROM oauth_refresh_tokens" in s
                          and "FOR UPDATE" in s)
        assert grant_lock < token_lock, "grant row locked before the token row"
        user_lock = next(i for i, s in enumerate(sql) if s.startswith("SELECT id FROM users"))
        assert "FOR SHARE" in sql[user_lock] and user_lock < grant_lock, (
            "users row before the grant, the order approve takes them in")
        assert any(s.startswith("UPDATE oauth_refresh_tokens SET used_at") for s in sql)
        assert any(s.startswith("DELETE FROM sessions WHERE oauth_grant_id") for s in sql)
        assert not any("last_login" in s for s in sql)

    def test_an_unknown_token(self, fake_cursor: Any) -> None:
        out, cursor = _rotate(fake_cursor, [None])
        assert out.outcome == "invalid_grant" and _writes(cursor) == []

    def test_another_clients_token_is_invalid_without_reuse_handling(self, fake_cursor: Any) -> None:
        out, cursor = _rotate(fake_cursor, [{"grant_id": 9}, _grant(), _token(used_at=datetime(2026, 1, 1))],
                              client="lem_mcpc_other")
        assert out.outcome == "invalid_grant" and _writes(cursor) == []

    def test_reuse_inside_the_window_revokes_and_is_graced(self, fake_cursor: Any) -> None:
        used = (_now() - timedelta(seconds=5)).replace(tzinfo=None)
        out, cursor = _rotate(fake_cursor, [{"grant_id": 9}, _grant(), _token(used_at=used), {"n": 1}],
                              fetch_all=[[{"id": 9, "user_id": 42, "client_id": C}]])
        assert out.outcome == "refresh_reused" and out.within_grace is True
        revoke = next(c for c in cursor.execute.call_args_list
                      if c.args[0].startswith("UPDATE oauth_grants SET revoked_at"))
        assert revoke.args[1][1] == "refresh_reused"
        assert not any(s.startswith("INSERT INTO sessions") for s in _sql(cursor))

    @pytest.mark.parametrize("token,newer", [
        (_token(used_at=(_now() - timedelta(minutes=5)).replace(tzinfo=None)), 1),
        (_token(used_at=(_now() - timedelta(seconds=5)).replace(tzinfo=None)), 2),
        (_token(revoked_at=(_now() - timedelta(seconds=5)).replace(tzinfo=None)), 1),
    ])
    def test_reuse_outside_the_window_still_revokes(self, fake_cursor: Any, token: dict,
                                                    newer: int) -> None:
        out, cursor = _rotate(fake_cursor, [{"grant_id": 9}, _grant(), token, {"n": newer}],
                              fetch_all=[[{"id": 9, "user_id": 42, "client_id": C}]])
        assert out.outcome == "refresh_reused" and out.within_grace is False
        assert any(s.startswith("UPDATE oauth_grants SET revoked_at") for s in _sql(cursor))
        audits = [c.args[1][2] for c in cursor.execute.call_args_list
                  if c.args[0].startswith("INSERT INTO auth_audit_log")]
        assert "mcp_oauth_refresh_reused" in audits

    def test_the_backstop_revokes_a_grant_whose_session_was_revoked(self, fake_cursor: Any) -> None:
        out, cursor = _rotate(fake_cursor,
                              [{"grant_id": 9}, _grant(), _token(), {"revoked_at": datetime(2026, 1, 1)}],
                              fetch_all=[[{"id": 9, "user_id": 42, "client_id": C}]])
        assert out.outcome == "invalid_grant"
        revoke = next(c for c in cursor.execute.call_args_list
                      if c.args[0].startswith("UPDATE oauth_grants SET revoked_at"))
        assert revoke.args[1][1] == "session_revoked"

    def test_the_backstop_on_a_missing_session(self, fake_cursor: Any) -> None:
        out, _ = _rotate(fake_cursor, [{"grant_id": 9}, _grant(), _token(), None],
                         fetch_all=[[{"id": 9, "user_id": 42, "client_id": C}]])
        assert out.outcome == "invalid_grant"

    @pytest.mark.parametrize("grant_scope,requested,outcome", [
        ("mcp", {"mcp"}, "issued"), ("mcp", {"mcp", "mcp_outreach"}, "invalid_scope"),
        ("mcp_outreach", {"mcp"}, "issued"), ("mcp_outreach", {"mcp", "mcp_outreach"}, "issued"),
        ("mcp", {"admin"}, "invalid_scope"),
    ])
    def test_scope_can_narrow_never_widen(self, fake_cursor: Any, grant_scope: str,
                                          requested: set, outcome: str) -> None:
        out, _ = _rotate(fake_cursor, [{"grant_id": 9}, _grant(scope=grant_scope), _token(),
                                       {"revoked_at": None}], scope=requested)
        assert out.outcome == outcome
        if outcome == "issued":
            assert out.scope == ("mcp mcp_outreach" if grant_scope == "mcp_outreach" else "mcp")

    def test_an_expired_grant(self, fake_cursor: Any) -> None:
        out, cursor = _rotate(fake_cursor, [{"grant_id": 9}, _grant(expires_at=datetime(2020, 1, 1)),
                                            _token()])
        assert out.outcome == "invalid_grant" and _writes(cursor) == []


class TestApprove:
    def _approve(self, fake_cursor: Any, fetch_one: list, fetch_all: list) -> tuple:
        from cqc_lem.utilities.db import approve_authorization_request

        conn, cursor = fake_cursor(fetch_one_side_effect=fetch_one, fetch_all_side_effect=fetch_all,
                                   lastrowid=9)
        with _conn(conn):
            out = approve_authorization_request("hh", 42, "mcp", 30, "codehash",
                                                {"destination": "ChatGPT", "redirect_host": "chatgpt.com"})
        return out, cursor, conn

    _REQ = {"id": 5, "client_id": C, "redirect_uri": "https://chatgpt.com/cb", "state": "s",
            "resource": "http://testserver/api/mcp", "client_name": "ChatGPT"}

    def test_approve_supersedes_inserts_and_attaches_the_code(self, fake_cursor: Any) -> None:
        out, cursor, conn = self._approve(fake_cursor, [{"id": 42}, dict(self._REQ)],
                                          [[{"id": 3, "user_id": 42, "client_id": C}], []])
        assert out.grant_id == 9 and out.superseded_grant_ids == [3] and out.state == "s"
        sql = _sql(cursor)
        assert sql[0].startswith("SELECT id FROM users WHERE id = %s FOR UPDATE")
        supersede = next(c for c in cursor.execute.call_args_list
                         if c.args[0].startswith("SELECT id, user_id, client_id FROM oauth_grants"))
        assert "client_id = %s OR redirect_uri = %s" in supersede.args[0]
        attach = next(c for c in cursor.execute.call_args_list
                      if c.args[0].startswith("UPDATE oauth_authorization_requests"))
        assert "codehash" in attach.args[1]
        audit = [c for c in cursor.execute.call_args_list
                 if c.args[0].startswith("INSERT INTO auth_audit_log")
                 and c.args[1][2] == "mcp_oauth_granted"]
        assert audit and '"superseded_grant_id": 3' in audit[0].args[1][7]
        conn.commit.assert_called_once()

    def test_at_the_cap_nothing_is_committed(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import OAuthGrantCapReached

        live = [{"grant_id": i, "client_id": f"c{i}", "client_name": None,
                 "redirect_uri": f"https://x{i}.io", "created_at": None, "last_used_at": None}
                for i in range(10)]
        with pytest.raises(OAuthGrantCapReached) as cap:
            self._approve(fake_cursor, [{"id": 42}, dict(self._REQ)], [[], live])
        assert len(cap.value.live_grants) == 10

    def test_a_request_that_is_not_pending(self, fake_cursor: Any) -> None:
        out, cursor, _ = self._approve(fake_cursor, [{"id": 42}, None], [])
        assert out is None and _writes(cursor) == []


class TestRevokeByToken:
    def _revoke(self, fake_cursor: Any, fetch_one: list, client: Any = None,
                fetch_all: Any = None) -> tuple:
        from cqc_lem.utilities.db import revoke_grant_by_token

        conn, cursor = fake_cursor(fetch_one_side_effect=fetch_one, fetch_all_side_effect=fetch_all)
        with _conn(conn):
            return revoke_grant_by_token(client, "lem_mcp_rt_x"), cursor

    def test_a_refresh_token_without_a_client_id(self, fake_cursor: Any) -> None:
        out, cursor = self._revoke(fake_cursor, [{"grant_id": 9}],
                                   fetch_all=[[{"id": 9, "user_id": 42, "client_id": C}]])
        assert out["id"] == 9
        assert any(s.startswith("UPDATE oauth_grants SET revoked_at") for s in _sql(cursor))

    def test_another_clients_token_is_a_noop(self, fake_cursor: Any) -> None:
        out, cursor = self._revoke(fake_cursor, [{"grant_id": 9}, {"client_id": C}],
                                   client="lem_mcpc_other")
        assert out is None and _writes(cursor) == []

    def test_a_pat_or_unknown_token_is_a_noop(self, fake_cursor: Any) -> None:
        out, cursor = self._revoke(fake_cursor, [None, None])
        assert out is None and _writes(cursor) == []
        assert "oauth_grant_id IS NOT NULL" in _sql(cursor)[1]


class TestEagerRevocation:
    def test_sign_out_everywhere_revokes_grants_before_sessions(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import revoke_other_sessions

        conn, cursor = fake_cursor(fetch_all_side_effect=[[{"id": 9, "user_id": 42, "client_id": C}],
                                                          [{"oauth_grant_id": 9, "n": 1}]],
                                   rowcount=2)
        with _conn(conn):
            # The grant's live access row is counted: the later UPDATE no longer sees it.
            assert revoke_other_sessions(42, keep_token="keep") == 3
        sql = _sql(cursor)
        lock = next(i for i, s in enumerate(sql) if "FROM oauth_grants" in s and "FOR UPDATE" in s)
        grant_sessions = next(i for i, s in enumerate(sql)
                              if s.startswith("UPDATE sessions SET revoked_at = %s WHERE oauth_grant_id"))
        user_sessions = next(i for i, s in enumerate(sql)
                             if s.startswith("UPDATE sessions SET revoked_at = %s WHERE user_id"))
        assert lock < grant_sessions < user_sessions
        reason = next(c for c in cursor.execute.call_args_list
                      if c.args[0].startswith("UPDATE oauth_grants SET revoked_at"))
        assert reason.args[1][1] == "session_revoked"
        # Expired rows too: no `expires_at` filter on the grant's sessions.
        assert "expires_at" not in sql[grant_sessions]

    def test_revoke_all_revokes_an_idle_grant(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import MCP_SESSION_SCOPES, revoke_sessions_by_scope

        # No live session at all (the connector is idle), one live grant.
        conn, cursor = fake_cursor(fetch_all_side_effect=[[{"id": 9, "user_id": 7, "client_id": C}],
                                                          [], []])
        with _conn(conn):
            assert revoke_sessions_by_scope(MCP_SESSION_SCOPES, reason="incident") == 0
        calls = cursor.execute.call_args_list
        revoke = next(c for c in calls if c.args[0].startswith("UPDATE oauth_grants SET revoked_at"))
        assert revoke.args[1][1] == "revoke_all"
        lock = next(c for c in calls if "FROM oauth_grants WHERE (scope IN" in c.args[0])
        assert "expires_at" not in lock.args[0], "every grant, whether or not its session is live"
        audits = {c.args[1][2] for c in calls if c.args[0].startswith("INSERT INTO auth_audit_log")}
        assert audits == {"mcp_oauth_revoked", "mcp_sessions_revoked"}
        conn.commit.assert_called_once()

    def test_revoke_all_counts_access_rows_revoked_through_their_grant(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import MCP_SESSION_SCOPES, revoke_sessions_by_scope

        # User 7: one live OAuth access row (revoked through its grant) and two PATs.
        conn, cursor = fake_cursor(fetch_all_side_effect=[[{"id": 9, "user_id": 7, "client_id": C}],
                                                          [{"oauth_grant_id": 9, "n": 1}],
                                                          [{"user_id": 7, "n": 2}]],
                                   rowcount=2)
        with _conn(conn):
            assert revoke_sessions_by_scope(MCP_SESSION_SCOPES, reason="incident") == 3
        audit = next(c for c in cursor.execute.call_args_list
                     if c.args[0].startswith("INSERT INTO auth_audit_log")
                     and c.args[1][2] == "mcp_sessions_revoked")
        assert '"revoked": 3' in audit.args[1][7], "the audit row and the total agree"

    def test_an_exposed_live_access_token_is_reported_when_the_grant_update_took_its_row(
            self, fake_cursor: Any) -> None:
        """The exposure still reads as revoked when the grant's UPDATE already took the row.

        On real MySQL the grant's sessions UPDATE revokes this row, so a per-row UPDATE after it
        changes 0 rows; the caller must still audit, email and warn.
        """
        from cqc_lem.utilities.db import revoke_session_by_token

        conn, cursor = fake_cursor(
            fetch_one_side_effect=[{"id": 4, "user_id": 7, "scope": "mcp", "label": "ChatGPT",
                                    "oauth_grant_id": 9}, {"id": 4}],
            fetch_all_side_effect=[[{"id": 9}], [{"id": 9, "user_id": 7, "client_id": C}]],
            rowcount=0)
        with _conn(conn):
            found = revoke_session_by_token("lem_mcp_at_x")
        assert found == {"user_id": 7, "session_id": 4, "scope": "mcp", "label": "ChatGPT"}
        sql = _sql(cursor)
        row_lock = next(i for i, s in enumerate(sql) if s.startswith("SELECT id FROM sessions"))
        grant_revoke = next(i for i, s in enumerate(sql)
                            if s.startswith("UPDATE oauth_grants SET revoked_at"))
        assert row_lock < grant_revoke, "the row's liveness is read before the grant takes it"

    def test_an_already_revoked_access_row_is_not_reported(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import revoke_session_by_token

        conn, _ = fake_cursor(
            fetch_one_side_effect=[{"id": 4, "user_id": 7, "scope": "mcp", "label": "ChatGPT",
                                    "oauth_grant_id": 9}, None],
            fetch_all_side_effect=[[], []], rowcount=0)
        with _conn(conn):
            assert revoke_session_by_token("lem_mcp_at_x") is None

    def test_revoking_one_live_oauth_row_is_true_when_the_grant_took_it(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import revoke_session

        conn, _ = fake_cursor(fetch_one_side_effect=[{"oauth_grant_id": 9}, {"id": 4}],
                              fetch_all_side_effect=[[{"id": 9}],
                                                     [{"id": 9, "user_id": 7, "client_id": C}]],
                              rowcount=0)
        with _conn(conn):
            assert revoke_session(7, 4) is True

    def test_an_exposed_oauth_access_token_revokes_its_grant(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import revoke_session_by_token

        conn, cursor = fake_cursor(fetch_one={"id": 4, "user_id": 7, "scope": "mcp", "label": "ChatGPT",
                                              "oauth_grant_id": 9},
                                   fetch_all=[{"id": 9, "user_id": 7, "client_id": C}])
        with _conn(conn):
            assert revoke_session_by_token("lem_mcp_at_x")["session_id"] == 4
        revoke = next(c for c in cursor.execute.call_args_list
                      if c.args[0].startswith("UPDATE oauth_grants SET revoked_at"))
        assert revoke.args[1][1] == "exposed"

    def test_an_exposed_refresh_token_revokes_its_grant(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import revoke_session_by_token

        conn, cursor = fake_cursor(fetch_one_side_effect=[None, {"id": 9, "user_id": 7, "scope": "mcp"}],
                                   fetch_all=[{"id": 9, "user_id": 7, "client_id": C}])
        with _conn(conn):
            found = revoke_session_by_token("lem_mcp_rt_x")
        assert found == {"user_id": 7, "session_id": None, "scope": "mcp", "label": "Connected app"}

    def test_revoking_one_session_row_revokes_its_grant(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import revoke_session

        conn, cursor = fake_cursor(fetch_one={"oauth_grant_id": 9},
                                   fetch_all=[{"id": 9, "user_id": 7, "client_id": C}])
        with _conn(conn):
            assert revoke_session(7, 4) is True
        lock = next(c for c in cursor.execute.call_args_list if "FROM oauth_grants" in c.args[0])
        assert lock.args[1] == (9, 7), "scoped to the owner"


class TestPatIsolation:
    @pytest.mark.parametrize("call", [
        lambda db: db.count_active_sessions(7, ("mcp",)),
        lambda db: db.list_sessions_by_scope(7, ("mcp",)),
        lambda db: db.get_owned_session(7, 1, ("mcp",)),
        lambda db: db.list_user_sessions(7),
        lambda db: db.create_session_within_cap(7, ("mcp",), 10, "mcp"),
    ])
    def test_pat_readers_exclude_oauth_rows(self, fake_cursor: Any, call: Any) -> None:
        from cqc_lem.utilities import db

        conn, cursor = fake_cursor(fetch_one=(0,), fetch_all=[])
        with _conn(conn):
            call(db)
        reads = [s for s in _sql(cursor) if "FROM sessions" in s]
        assert reads and all("oauth_grant_id IS NULL" in s for s in reads)


class TestClients:
    def test_registration_evicts_a_never_granted_client_at_the_cap(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import register_oauth_client

        conn, cursor = fake_cursor(fetch_one=(5000,), rowcount=1)
        with _conn(conn):
            out = register_oauth_client("n", ["https://a.io/cb"], ["authorization_code"], None, None)
        assert out["client_id"].startswith("lem_mcpc_")
        evict = next(s for s in _sql(cursor) if s.startswith("DELETE FROM oauth_clients"))
        assert "ever_granted = 0" in evict
        assert _sql(cursor)[-1].startswith("INSERT INTO oauth_clients")

    def test_nothing_to_evict(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import OAuthClientCapReached, register_oauth_client

        conn, cursor = fake_cursor(fetch_one=(5000,), rowcount=0)
        with _conn(conn), pytest.raises(OAuthClientCapReached):
            register_oauth_client("n", ["https://a.io/cb"], ["authorization_code"], None, None)
        conn.commit.assert_not_called()

    def test_get_client_decodes_json(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import get_oauth_client

        conn, _ = fake_cursor(fetch_one={"client_id": C, "client_name": None,
                                         "redirect_uris": '["https://a.io/cb"]',
                                         "grant_types": b'["authorization_code"]', "created_at": None})
        with _conn(conn):
            row = get_oauth_client(C)
        assert row["redirect_uris"] == ["https://a.io/cb"]
        assert row["grant_types"] == ["authorization_code"]
        assert get_oauth_client("") is None and get_oauth_client("x" * 65) is None


class TestHousekeeping:
    def test_it_deletes_each_set_and_reports_counts(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import oauth_housekeeping

        conn, cursor = fake_cursor(rowcount=2)
        with _conn(conn):
            counts = oauth_housekeeping()
        assert counts == {"requests": 2, "sessions": 2, "refresh_tokens": 2,
                          "never_granted_clients": 2, "idle_clients": 2}
        assert all(s.startswith("DELETE") for s in _sql(cursor))
        assert not any("NOW()" in s for s in _sql(cursor))

    def test_a_fault_is_none(self, fake_cursor: Any) -> None:
        from cqc_lem.utilities.db import oauth_housekeeping

        conn, _ = fake_cursor(execute_error=_ERR)
        with _conn(conn):
            assert oauth_housekeeping() is None


def test_no_sql_in_the_oauth_repository_uses_now() -> None:
    import ast
    import inspect

    from cqc_lem.platform.db.repositories import oauth

    strings = [n.value for n in ast.walk(ast.parse(inspect.getsource(oauth)))
               if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and n.value.lstrip().split(" ")[0] in ("SELECT", "UPDATE", "INSERT", "DELETE")]
    assert strings, "the walk found no SQL"
    assert not any("NOW()" in s.upper() for s in strings)


def test_a_non_ascii_redirect_is_compared_not_crashed(fake_cursor: Any) -> None:
    """`hmac.compare_digest` raises TypeError on a non-ASCII `str`; the repository compares bytes."""
    out, cursor, _ = _exchange(fake_cursor, [_request(), _grant()], redirect="https://münchen.example/cb")
    assert out.outcome == "invalid_grant" and _writes(cursor) == []
