"""The consent API (#2692): who may answer, in which browser, and what an approval costs.

The REAL resolver runs (`get_session_user_id`), with only the database lookup under it patched
(`main._db_resolve_session`), so the scope rules and the CSRF header are the production ones.
"""

from contextlib import ExitStack
from typing import Any, Iterator
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from cqc_lem.utilities.crypto import hash_session_token
from cqc_lem.utilities.db import ApprovedGrant, OAuthGrantCapReached
from tests.unit.api.oauth.conftest import BASE_URL, CHATGPT_REDIRECT, CLIENT_ID, HANDLE, TXN, UID, request_row

pytestmark = pytest.mark.unit

_C = "cqc_lem.api.oauth.consent"
_USER = "cqc_lem.api.routers.user"
_COOKIE = {"Cookie": f"lem_oauth_txn={TXN}"}


class _State:
    def __init__(self, stack: ExitStack) -> None:
        self.stack = stack

    def patch(self, target: str, **kwargs: Any) -> MagicMock:
        return self.stack.enter_context(patch(target, **kwargs))


@pytest.fixture
def s() -> Iterator[_State]:
    """A signed-in human (`full`), strong factor, step-up satisfied, a pending request."""
    with ExitStack() as stack:
        st = _State(stack)
        st.resolve = st.patch("cqc_lem.api.main._db_resolve_session",
                              return_value={"user_id": UID, "scope": "full"})
        st.request = st.patch(f"{_C}.get_authorization_request", return_value=request_row())
        st.live = st.patch(f"{_C}.list_live_grants", return_value=[])
        st.email = st.patch(f"{_C}.get_user_email", return_value="owner@example.test")
        st.factor = st.patch(f"{_C}.has_strong_factor", return_value=True)
        st.step_up = st.patch(f"{_USER}.step_up_satisfied", return_value=True)
        st.patch(f"{_USER}.available_methods", return_value=["passkey"])
        st.denied_audit = st.patch(f"{_USER}.record_auth_event", return_value=True)
        st.mint = st.patch(f"{_C}.claim_mint", return_value=True)
        st.approve = st.patch(f"{_C}.approve_authorization_request", return_value=ApprovedGrant(
            grant_id=9, client_id=CLIENT_ID, redirect_uri=CHATGPT_REDIRECT, state="st-1",
            scope="mcp"))
        st.deny = st.patch(f"{_C}.deny_authorization_request",
                           return_value={"client_id": CLIENT_ID, "redirect_uri": CHATGPT_REDIRECT,
                                         "state": "st-1"})
        st.audit = st.patch(f"{_C}.record_auth_event", return_value=True)
        st.notify = st.patch("cqc_lem.api.mcp.notify.notify_token_event", return_value=True)
        yield st


def _get(api: Any, headers: Any = _COOKIE, token: str = "tok") -> Any:
    return api.get(f"/api/oauth/consent?request={HANDLE}&session_token={token}", headers=headers)


def _post(api: Any, headers: Any = _COOKIE, **body: Any) -> Any:
    payload = {"session_token": "tok", "request": HANDLE, "decision": "approve", **body}
    return api.post("/api/oauth/consent", json=payload, headers=headers)


class TestRead:
    def test_the_page_read(self, api_client: Any, s: _State) -> None:
        resp = _get(api_client)
        assert resp.status_code == 200, resp.text
        d = resp.json()["detail"]
        assert d["destination_brand"] == "ChatGPT" and d["redirect_host"] == "chatgpt.com"
        assert d["redirect_uri"] == CHATGPT_REDIRECT and d["client_id"] == CLIENT_ID
        assert d["name_mismatch"] is False and d["outreach_requested"] is False
        assert d["ttl_options"] == [7, 30, 90] and d["default_ttl"] == 30
        assert d["account"]["email_masked"] == "o***@example.test"
        assert d["enabled"] is True and d["has_strong_factor"] is True
        assert d["superseded_grant"] is None and d["at_grant_cap"] is False
        assert d["live_grants"] is None
        assert resp.headers["x-frame-options"] == "DENY"
        s.request.assert_called_once_with(hash_session_token(HANDLE))

    def test_supersede_by_redirect_and_the_cap(self, api_client: Any, s: _State) -> None:
        old = {"grant_id": 3, "client_id": "lem_mcpc_old", "client_name": "ChatGPT",
               "redirect_uri": CHATGPT_REDIRECT, "created_at": None, "last_used_at": None}
        s.live.return_value = [old]
        d = _get(api_client).json()["detail"]
        assert d["superseded_grant"]["grant_id"] == 3 and d["at_grant_cap"] is False
        others = [{**old, "grant_id": i, "client_id": f"c{i}", "redirect_uri": f"https://x{i}.io/cb"}
                  for i in range(10, 20)]
        s.live.return_value = others
        d = _get(api_client).json()["detail"]
        assert d["at_grant_cap"] is True and len(d["live_grants"]) == 10

    def test_name_mismatch_and_outreach_requested(self, api_client: Any, s: _State) -> None:
        s.request.return_value = request_row(client_name="ChatGPT", redirect_uri="https://x.io/cb",
                                             requested_scope="mcp mcp_outreach")
        d = _get(api_client).json()["detail"]
        assert d["destination_brand"] is None and d["name_mismatch"] is True
        assert d["outreach_requested"] is True


class TestWhoMayAnswer:
    @pytest.mark.parametrize("scope", ["agent", "observer", "operator", "assist", "extension",
                                       "enroll", "recovery", "mcp", "mcp_outreach"])
    def test_only_a_full_human_session(self, api_client: Any, s: _State, scope: str) -> None:
        s.resolve.return_value = {"user_id": UID, "scope": scope}
        with patch("cqc_lem.api.main.enrollment_required", return_value=True):
            for resp in (_get(api_client), _post(api_client)):
                assert resp.status_code == 403, (scope, resp.text)
        s.approve.assert_not_called()

    def test_no_session_is_401(self, api_client: Any, s: _State) -> None:
        s.resolve.return_value = None
        assert _get(api_client).status_code == 401
        assert _post(api_client).status_code == 401

    def test_a_cookie_write_needs_the_client_header(self, api_client: Any, s: _State) -> None:
        headers = {"Cookie": f"lem_oauth_txn={TXN}; lem_session=browser"}
        resp = api_client.post("/api/oauth/consent", headers=headers,
                               json={"session_token": "cookie", "request": HANDLE,
                                     "decision": "approve"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "client_header_required"
        ok = api_client.post("/api/oauth/consent", headers={**headers, "X-LEM-Client": "spa"},
                             json={"session_token": "cookie", "request": HANDLE,
                                   "decision": "approve"})
        assert ok.status_code == 200, ok.text

    @pytest.mark.parametrize("headers", [{}, {"Cookie": "lem_oauth_txn=someone-elses"}])
    def test_another_browser_is_refused(self, api_client: Any, s: _State, headers: dict) -> None:
        for resp in (_get(api_client, headers=headers), _post(api_client, headers=headers)):
            assert resp.status_code == 403
            assert resp.json()["detail"]["code"] == "consent_browser_mismatch"
        s.approve.assert_not_called()

    @pytest.mark.parametrize("row,status", [(None, 404),
                                            (request_row(status="approved"), 409),
                                            (request_row(status="denied"), 409),
                                            (request_row(expires_at=request_row()["created_at"]), 410)])
    def test_request_states(self, api_client: Any, s: _State, row: Any, status: int) -> None:
        s.request.return_value = row
        assert _get(api_client).status_code == status
        assert _post(api_client).status_code == status


class TestApprove:
    def test_approve_returns_the_code_redirect_with_iss(self, api_client: Any, s: _State) -> None:
        resp = _post(api_client)
        assert resp.status_code == 200, resp.text
        target = resp.json()["detail"]["redirect_to"]
        assert target.startswith(CHATGPT_REDIRECT + "?")
        query = parse_qs(urlsplit(target).query)
        assert query["state"] == ["st-1"] and query["iss"] == [BASE_URL]
        code = query["code"][0]
        args = s.approve.call_args.args
        assert args[:4] == (hash_session_token(HANDLE), UID, "mcp", 30)
        assert args[4] == hash_session_token(code)
        assert args[5] == {"destination": "ChatGPT", "redirect_host": "chatgpt.com"}
        assert "lem_oauth_txn=" in resp.headers["set-cookie"]
        assert "max-age=0" in resp.headers["set-cookie"].lower()

    def test_outreach_defaults_off_and_is_an_explicit_tick(self, api_client: Any, s: _State) -> None:
        _post(api_client)
        assert s.approve.call_args.args[2] == "mcp"
        _post(api_client, outreach=True, ttl_days=90)
        assert s.approve.call_args.args[2:4] == ("mcp_outreach", 90)

    @pytest.mark.parametrize("ttl", [0, 1, 14, 91, 365])
    def test_ttl_is_one_of_the_options(self, api_client: Any, s: _State, ttl: int) -> None:
        assert _post(api_client, ttl_days=ttl).status_code == 422
        s.approve.assert_not_called()

    def test_the_email_names_the_brand_never_the_client_name(self, api_client: Any,
                                                             s: _State) -> None:
        s.request.return_value = request_row(client_name="Totally Legit Helper",
                                             redirect_uri="https://x.io/cb")
        s.approve.return_value = ApprovedGrant(grant_id=9, client_id=CLIENT_ID,
                                               redirect_uri="https://x.io/cb", state=None,
                                               scope="mcp")
        _post(api_client)
        s.notify.assert_called_once_with(UID, "connected", label="An unverified app", scope="mcp")
        assert "Totally Legit" not in repr(s.notify.call_args_list)

    def test_check_order_no_strong_factor_before_step_up(self, api_client: Any, s: _State) -> None:
        s.factor.return_value = False
        resp = _post(api_client)
        assert resp.json()["detail"]["code"] == "mcp_needs_strong_factor"
        s.step_up.assert_not_called()
        s.mint.assert_not_called()

    def test_a_step_up_refusal_leaves_the_request_pending(self, api_client: Any, s: _State) -> None:
        s.step_up.return_value = False
        resp = _post(api_client)
        assert resp.status_code == 403
        s.mint.assert_not_called()
        s.approve.assert_not_called()
        s.deny.assert_not_called()

    def test_the_mint_bucket_is_shared_with_pats(self, api_client: Any, s: _State) -> None:
        s.mint.return_value = False
        resp = _post(api_client)
        assert resp.status_code == 429
        assert resp.json()["detail"]["code"] == "mcp_mint_rate_limited"
        s.approve.assert_not_called()

    def test_at_the_cap(self, api_client: Any, s: _State) -> None:
        s.approve.side_effect = OAuthGrantCapReached([{"grant_id": 1, "client_name": "X",
                                                       "redirect_uri": "https://x.io/cb",
                                                       "created_at": None, "last_used_at": None}])
        resp = _post(api_client)
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "mcp_oauth_grant_limit"
        assert detail["live_grants"][0]["grant_id"] == 1
        assert detail["live_grants"][0]["redirect_host"] == "x.io"
        s.notify.assert_not_called()

    def test_flags_off_for_the_user(self, api_client: Any, s: _State,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        with patch(f"{_C}._user_enabled", return_value=False):
            resp = _post(api_client)
        assert resp.json()["detail"]["code"] == "mcp_disabled"
        s.step_up.assert_not_called()

    def test_killed(self, api_client: Any, s: _State, fake_redis: Any) -> None:
        fake_redis.kill_value = b"1"
        resp = _post(api_client)
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "mcp_disabled_by_operator"
        s.approve.assert_not_called()

    def test_raced_decision_is_409(self, api_client: Any, s: _State) -> None:
        s.approve.return_value = None
        assert _post(api_client).status_code == 409


def test_consent_spends_the_same_mint_bucket_as_a_pat_mint() -> None:
    from cqc_lem.api.mcp import limits
    from cqc_lem.api.oauth import consent
    from cqc_lem.api.routers import mcp_tokens

    assert consent.claim_mint is limits.claim_mint is mcp_tokens.claim_mint


class TestDeny:
    def test_deny_needs_no_step_up(self, api_client: Any, s: _State) -> None:
        s.step_up.return_value = False
        s.factor.return_value = False
        resp = _post(api_client, decision="deny")
        assert resp.status_code == 200, resp.text
        target = resp.json()["detail"]["redirect_to"]
        query = parse_qs(urlsplit(target).query)
        assert query["error"] == ["access_denied"] and query["iss"] == [BASE_URL]
        assert query["state"] == ["st-1"]
        s.deny.assert_called_once_with(hash_session_token(HANDLE), UID)
        assert str(s.audit.call_args.args[0]) == "mcp_oauth_denied"
        assert s.audit.call_args.kwargs["details"] == {"client_id": CLIENT_ID,
                                                       "redirect_host": "chatgpt.com"}
        s.approve.assert_not_called()

    def test_deny_works_while_killed(self, api_client: Any, s: _State, fake_redis: Any) -> None:
        fake_redis.kill_value = b"1"
        assert _post(api_client, decision="deny").status_code == 200
