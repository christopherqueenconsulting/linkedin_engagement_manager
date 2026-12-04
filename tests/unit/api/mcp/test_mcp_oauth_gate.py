"""The MCP gate under the `mcp-oauth` flag (#2692): challenges, OAuth tokens, per-grant activity.

Flag off, the gate is byte-identical to before. Flag on, a 401 names the RFC 9728 metadata and an
OAuth access token (a session row with `oauth_grant_id`) is admitted, counted per grant.
"""

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ._admitted import JSON_HEADERS, TOKEN, admitted, rpc, session_row
from .conftest import BASE_URL, FakeRedis

pytestmark = pytest.mark.unit

_METADATA = f"{BASE_URL}/.well-known/oauth-protected-resource/api/mcp"
_INIT = {"protocolVersion": "2025-06-18", "capabilities": {},
         "clientInfo": {"name": "oauth-test", "version": "0"}}


def _post(client: Any, **headers: str) -> Any:
    return client.post("/api/mcp", content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                       headers={**JSON_HEADERS, **headers})


@pytest.fixture
def flag(monkeypatch: pytest.MonkeyPatch) -> Any:
    def _set(on: bool) -> None:
        monkeypatch.setenv("MCP_OAUTH_ENABLED", "true" if on else "false")
        monkeypatch.setenv("MCP_SERVER_ENABLED", "true")
    return _set


class TestChallenge:
    def test_flag_off_headers_are_unchanged(self, api_client: Any, fake_redis: FakeRedis,
                                            flag: Any) -> None:
        flag(False)
        assert _post(api_client).headers["www-authenticate"] == "Bearer"
        assert _post(api_client, Cookie="lem_session=x").headers["www-authenticate"] == "Bearer"
        invalid = _post(api_client, Authorization="Bearer nope")
        assert invalid.headers["www-authenticate"] == 'Bearer error="invalid_token"'

    def test_flag_on_names_the_metadata(self, api_client: Any, fake_redis: FakeRedis,
                                        flag: Any) -> None:
        flag(True)
        expected = f'Bearer resource_metadata="{_METADATA}", scope="mcp"'
        missing = _post(api_client)
        assert missing.status_code == 401 and missing.headers["www-authenticate"] == expected
        assert _post(api_client, Cookie="lem_session=x").headers["www-authenticate"] == expected
        invalid = _post(api_client, Authorization="Bearer nope")
        assert invalid.headers["www-authenticate"] == (
            f'Bearer error="invalid_token", resource_metadata="{_METADATA}", scope="mcp"')
        assert invalid.json()["reason"] == "invalid_token"

    def test_a_spoofed_host_does_not_reach_the_challenge(self, api_client: Any,
                                                         fake_redis: FakeRedis, flag: Any) -> None:
        flag(True)
        resp = _post(api_client, **{"X-Forwarded-Host": "evil.example"})
        assert "evil" not in resp.headers["www-authenticate"]

    def test_the_flag_read_is_local_evaluation_only(self, api_client: Any, fake_redis: FakeRedis,
                                                    flag: Any) -> None:
        from cqc_lem.utilities import flags

        flag(False)
        with patch.object(flags, "local_evaluation_available", return_value=True), \
                patch.object(flags, "_ensure_loaded", return_value=True), \
                patch("posthog.get_feature_flag", return_value=True) as lookup:
            resp = _post(api_client)
        assert "resource_metadata" in resp.headers["www-authenticate"]
        assert lookup.called
        assert all(c.kwargs.get("only_evaluate_locally") is True for c in lookup.call_args_list)


class TestOAuthTokens:
    def test_an_oauth_token_with_the_flag_off_is_the_invalid_401(self, api_client: Any,
                                                                 fake_redis: FakeRedis,
                                                                 resolver: MagicMock,
                                                                 flag: Any) -> None:
        flag(False)
        resolver.return_value = {**session_row(), "oauth_grant_id": 9}
        resp = rpc(api_client, "initialize", _INIT)
        assert resp.status_code == 401
        assert resp.json()["reason"] == "invalid_token"
        assert resp.headers["www-authenticate"] == 'Bearer error="invalid_token"'

    def test_an_oauth_token_with_the_flag_on_is_admitted(self, api_client: Any,
                                                         fake_redis: FakeRedis,
                                                         resolver: MagicMock, flag: Any) -> None:
        flag(True)
        seen: list = []
        from cqc_lem.api.mcp import gate

        real = gate._record_access

        def _spy(principal: Any, token: str, summary: Any) -> None:
            seen.append(principal)
            real(principal, token, summary)

        with admitted(resolver), patch.object(gate, "_record_access", side_effect=_spy):
            resolver.return_value = {**session_row(), "oauth_grant_id": 9}
            resp = rpc(api_client, "initialize", _INIT)
        assert resp.status_code == 200, resp.text
        assert seen and seen[0].oauth_grant_id == 9
        assert fake_redis.store.get("mcp:gclient:9") == "oauth-test"
        assert not any(k.startswith("mcp:client:") for k in fake_redis.store)

    def test_a_pat_has_no_grant(self, api_client: Any, fake_redis: FakeRedis,
                                resolver: MagicMock, flag: Any) -> None:
        flag(True)
        with admitted(resolver):
            resp = rpc(api_client, "initialize", _INIT)
        assert resp.status_code == 200
        assert fake_redis.store.get("mcp:client:901") == "oauth-test"


class TestPerGrantAccess:
    def test_the_daily_claim_and_activity_are_keyed_per_grant(self, fake_redis: FakeRedis) -> None:
        from cqc_lem.api.mcp import gate

        principal = gate.McpPrincipal(user_id=7, session_id=55, scope="mcp", expires_at=None,
                                      client_name="ChatGPT", oauth_grant_id=9)
        with patch("cqc_lem.api.main._record_daily_access") as daily, \
                patch.object(gate, "claim_mcp_access", return_value=True) as claim:
            gate._record_access(principal, TOKEN, gate.RpcSummary(tool_calls=1))
            daily.call_args.args[2]("session-key-ignored")
        claim.assert_called_once_with("grant:9")
        assert any(k.startswith("mcp:gcalls:9:") for k in fake_redis.store)
        assert fake_redis.store["mcp:gclient:9"] == "ChatGPT"
        assert not any(k.startswith("mcp:calls:55") for k in fake_redis.store)

    def test_a_pat_keeps_the_session_claim(self, fake_redis: FakeRedis) -> None:
        from cqc_lem.api.mcp import gate

        principal = gate.McpPrincipal(user_id=7, session_id=55, scope="mcp", expires_at=None,
                                      client_name=None)
        with patch("cqc_lem.api.main._record_daily_access") as daily:
            gate._record_access(principal, TOKEN, gate.RpcSummary(tool_calls=1))
        assert daily.call_args.args[2] is gate.claim_mcp_access
        assert any(k.startswith("mcp:calls:55:") for k in fake_redis.store)

    def test_grant_activity_reads_none_when_unreadable(self, fake_redis: FakeRedis) -> None:
        from cqc_lem.api.mcp.limits import read_grant_activity, record_activity

        record_activity(None, "c", True, grant_id=4)
        assert read_grant_activity([4]) == {4: {"calls_7d": 1, "last_client_name": "c"}}
        fake_redis.raises = True
        assert read_grant_activity([4]) is None
