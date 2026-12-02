"""Shared state for the MCP OAuth authorization-server tests (#2692).

Autouse: a configured `PUBLIC_BASE_URL` matching TestClient's host, no env kill switch, the
`mcp-oauth` flag ON (a test that needs it off sets `MCP_OAUTH_ENABLED=false`), and an in-memory Redis
behind every OAuth bucket and the kill switch. Repository functions are patched per test where the
handler LOOKS THEM UP (`cqc_lem.api.oauth.<module>.<name>`).
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from cqc_lem.utilities.crypto import hash_session_token

from ..mcp.conftest import FakeRedis

BASE_URL = "http://testserver"
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
CLIENT_ID = "lem_mcpc_" + "c" * 32
HANDLE = "h" * 43
TXN = "t" * 43
UID = 42
VERIFIER = "v" * 64


@pytest.fixture(autouse=True)
def _oauth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE_URL)
    monkeypatch.delenv("MCP_SERVER_KILL", raising=False)
    monkeypatch.setenv("MCP_OAUTH_ENABLED", "true")
    monkeypatch.setenv("MCP_SERVER_ENABLED", "true")


@pytest.fixture(autouse=True)
def fake_redis() -> Iterator[FakeRedis]:
    fake = FakeRedis()
    with patch("cqc_lem.api.mcp.limits._redis", return_value=fake):
        yield fake


def client_row(**overrides: Any) -> dict:
    row = {"client_id": CLIENT_ID, "client_name": "ChatGPT", "redirect_uris": [CHATGPT_REDIRECT],
           "grant_types": ["authorization_code", "refresh_token"],
           "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc)}
    row.update(overrides)
    return row


def request_row(**overrides: Any) -> dict:
    row = {"id": 5, "txn_hash": hash_session_token(TXN), "client_id": CLIENT_ID,
           "redirect_uri": CHATGPT_REDIRECT, "state": "st-1", "resource": BASE_URL + "/api/mcp",
           "requested_scope": "mcp", "status": "pending",
           "created_at": datetime.now(timezone.utc),
           "expires_at": datetime.now(timezone.utc) + timedelta(minutes=9),
           "client_name": "ChatGPT", "client_registered_at": datetime(2026, 12, 1),
           "client_disabled": False}
    row.update(overrides)
    return row
