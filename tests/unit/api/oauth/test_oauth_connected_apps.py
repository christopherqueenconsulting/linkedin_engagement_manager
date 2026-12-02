"""The Agents tab's connected apps (`/api/user/mcp-oauth`, #2692) and the housekeeping beat."""

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from cqc_lem.utilities.db import OAuthStoreUnavailable
from tests.unit.api.oauth.conftest import CHATGPT_REDIRECT, CLIENT_ID, UID

pytestmark = pytest.mark.unit

_R = "cqc_lem.api.routers.mcp_oauth"
_USER = "cqc_lem.api.routers.user"


def _grant(**kw: Any) -> dict:
    row = {"grant_id": 9, "client_id": CLIENT_ID, "client_name": "ChatGPT",
           "redirect_uri": CHATGPT_REDIRECT, "scope": "mcp", "created_at": datetime(2026, 12, 1),
           "last_used_at": None, "expires_at": datetime.now() + timedelta(days=29),
           "revoked_at": None, "revoked_reason": None}
    row.update(kw)
    return row


@pytest.fixture
def human() -> Any:
    with patch("cqc_lem.api.main._db_resolve_session",
               return_value={"user_id": UID, "scope": "full"}) as mock:
        yield mock


class TestList:
    def test_grants_are_listed_with_activity(self, api_client: Any, human: Any) -> None:
        with patch(f"{_R}.list_oauth_grants", return_value=[
                _grant(), _grant(grant_id=3, revoked_at=datetime(2026, 11, 1), revoked_reason="user",
                                 redirect_uri="https://x.io/cb", client_name="Thing")]), \
                patch(f"{_R}.read_grant_activity", return_value={9: {"calls_7d": 4}, 3: {}}):
            resp = api_client.get("/api/user/mcp-oauth/grants?session_token=tok")
        assert resp.status_code == 200, resp.text
        detail = resp.json()["detail"]
        assert detail["enabled"] is True
        first, second = detail["grants"]
        assert first["destination_brand"] == "ChatGPT" and first["redirect_host"] == "chatgpt.com"
        assert first["calls_7d"] == 4 and first["revoked"] is False and first["expired"] is False
        assert second["destination_brand"] is None and second["revoked"] is True
        assert second["revoked_reason"] == "user"
        assert "redirect_uri" not in first and "token" not in resp.text

    def test_listed_with_the_flag_off(self, api_client: Any, human: Any,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_OAUTH_ENABLED", "false")
        with patch(f"{_R}.list_oauth_grants", return_value=[_grant()]), \
                patch(f"{_R}.read_grant_activity", return_value=None):
            detail = api_client.get("/api/user/mcp-oauth/grants?session_token=tok").json()["detail"]
        assert detail["enabled"] is False and detail["grants"][0]["calls_7d"] is None

    def test_a_failed_read_is_503_never_empty(self, api_client: Any, human: Any) -> None:
        with patch(f"{_R}.list_oauth_grants", return_value=None):
            assert api_client.get("/api/user/mcp-oauth/grants?session_token=tok").status_code == 503

    @pytest.mark.parametrize("scope", ["agent", "observer", "mcp", "recovery"])
    def test_only_a_full_session(self, api_client: Any, human: Any, scope: str) -> None:
        human.return_value = {"user_id": UID, "scope": scope}
        with patch(f"{_R}.list_oauth_grants", return_value=[]) as read:
            resp = api_client.get("/api/user/mcp-oauth/grants?session_token=tok")
        assert resp.status_code == 403
        read.assert_not_called()


class TestRevoke:
    def _post(self, api: Any, grant_id: int = 9) -> Any:
        return api.post("/api/user/mcp-oauth/grants/revoke",
                        json={"session_token": "tok", "grant_id": grant_id})

    def test_revoke_is_step_up_gated_and_owner_scoped(self, api_client: Any, human: Any) -> None:
        with patch(f"{_USER}.step_up_satisfied", return_value=True), \
                patch(f"{_R}.revoke_oauth_grant", return_value={"id": 9}) as revoke:
            resp = self._post(api_client)
        assert resp.status_code == 200
        revoke.assert_called_once_with(UID, 9, "user")

    def test_step_up_refused(self, api_client: Any, human: Any) -> None:
        with patch(f"{_USER}.step_up_satisfied", return_value=False), \
                patch(f"{_USER}.available_methods", return_value=["passkey"]), \
                patch(f"{_USER}.record_auth_event"), \
                patch(f"{_R}.revoke_oauth_grant") as revoke:
            assert self._post(api_client).status_code == 403
        revoke.assert_not_called()

    def test_another_users_grant_is_404(self, api_client: Any, human: Any) -> None:
        with patch(f"{_USER}.step_up_satisfied", return_value=True), \
                patch(f"{_R}.revoke_oauth_grant", return_value=None):
            assert self._post(api_client, 12345).status_code == 404

    def test_a_store_fault_is_503(self, api_client: Any, human: Any) -> None:
        with patch(f"{_USER}.step_up_satisfied", return_value=True), \
                patch(f"{_R}.revoke_oauth_grant", side_effect=OAuthStoreUnavailable()):
            assert self._post(api_client).status_code == 503


def test_housekeeping_beat_is_scheduled_daily() -> None:
    from cqc_lem.app.my_celery import app

    entry = app.conf.beat_schedule["oauth-housekeeping"]
    assert entry["task"] == "cqc_lem.app.run_scheduler.auto_oauth_housekeeping"


def test_housekeeping_task_runs_the_repository() -> None:
    from cqc_lem.app import run_scheduler

    with patch("cqc_lem.utilities.db.oauth_housekeeping", return_value={"a": 1, "b": 2}):
        assert "3 row" in str(run_scheduler.auto_oauth_housekeeping.run())
    with patch("cqc_lem.utilities.db.oauth_housekeeping", return_value=None):
        assert "failed" in str(run_scheduler.auto_oauth_housekeeping.run())


def test_the_oauth_pages_are_never_framed_and_send_no_referrer() -> None:
    from cqc_lem.api.spa_assets import spa_index_headers

    for path in ("oauth/consent", "oauth/error"):
        headers = spa_index_headers(path)
        assert headers["Referrer-Policy"] == "no-referrer" and headers["X-Frame-Options"] == "DENY"
        assert headers["Content-Security-Policy"] == "frame-ancestors 'none'"
        assert "no-store" in headers["Cache-Control"]
    assert "X-Frame-Options" not in spa_index_headers("account")
    assert "X-Frame-Options" not in spa_index_headers()


def test_nginx_keeps_credential_query_strings_out_of_the_access_log() -> None:
    """The `$uri` path map (F12): `$uri` never holds the query, so the PATH must be matched."""
    import re
    from pathlib import Path

    conf = (Path(__file__).resolve().parents[4] / "compose" / "prod" / "nginx"
            / "default.conf.tmpl").read_text(encoding="utf-8")
    block = conf.split("map $uri $lem_is_mcp_path {", 1)[1].split("}", 1)[0]
    pattern = re.compile(block.split()[0].lstrip("~"))
    for path in ("/api/mcp", "/api/mcp/", "/api/oauth/token", "/api/oauth/revoke",
                 "/api/oauth/register", "/api/oauth/token/"):
        assert pattern.search(path), path
    for path in ("/api/oauth/authorize", "/api/oauth/consent", "/oauth/consent", "/api/mcpx",
                 "/api/oauth/token?x=1"):
        assert not pattern.search(path), path
