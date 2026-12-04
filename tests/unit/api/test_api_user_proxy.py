"""Unit tests for `/api/user/proxy*` — the user's own egress proxy (per-user proxy plan, PR 1).

The write follows `POST /user/linkedin-cookie`: session, suggest-only refusal, step-up, then 422.
No response ever carries the proxy username or password.
"""

from datetime import datetime
from unittest.mock import patch

import pytest

from cqc_lem.utilities.db import ProxyRead

pytestmark = pytest.mark.unit

_M = "cqc_lem.api.main"
_USER = "cqc_lem.api.routers.user"
_STATE = "cqc_lem.utilities.engagement_mode.get_user_engagement_state"
_TOKEN = "tok_test"
# Test-only values, built at runtime so a secret scanner never sees a literal credential pair.
_PROXY_USER = "-".join(("fixture", "user"))
_PROXY_PASS = "-".join(("fixture", "pass"))
_URL = f"http://{_PROXY_USER}:{_PROXY_PASS}@proxy.example.net:8080"
_SET = ProxyRead(state="set", url=_URL, verified_at=datetime(2026, 11, 30, 9, 0, 0),
                 last_check="ok")
_BODY = {"session_token": _TOKEN, "protocol": "http", "host": "proxy.example.net", "port": 8080,
         "username": _PROXY_USER, "password": _PROXY_PASS}


def _no_secret(text: str) -> None:
    assert _PROXY_USER not in text and _PROXY_PASS not in text


class TestGetProxy:
    def test_reports_host_and_port_never_credentials(self, api_client, signed_in):
        with patch(f"{_USER}.read_user_proxy", return_value=_SET):
            resp = api_client.get(f"/api/user/proxy?session_token={_TOKEN}")
        assert resp.status_code == 200
        assert resp.json()["detail"] == {
            "state": "set", "configured": True, "protocol": "http", "host": "proxy.example.net",
            "port": 8080, "verified_at": "2026-11-30T09:00:00", "last_check": "ok",
            "geo_state": None, "exit_city": None, "exit_km": None, "geo_checked_at": None}
        _no_secret(resp.text)

    @pytest.mark.parametrize("state", ["missing", "unreadable"])
    def test_not_configured_states_say_which(self, api_client, signed_in, state):
        with patch(f"{_USER}.read_user_proxy", return_value=ProxyRead(state=state)):
            detail = api_client.get(f"/api/user/proxy?session_token={_TOKEN}").json()["detail"]
        assert detail["state"] == state and detail["configured"] is False
        assert detail["host"] is None and detail["verified_at"] is None

    def test_401_without_a_session(self, api_client):
        with patch(f"{_M}.get_session_user_id", return_value=None):
            resp = api_client.get("/api/user/proxy?session_token=bad")
        assert resp.status_code == 401


class TestPutProxy:
    def test_assembles_and_stores_the_url(self, api_client, signed_in):
        with patch(f"{_USER}.update_user_proxy", return_value=True) as store, \
             patch(f"{_USER}.read_user_proxy", return_value=_SET):
            resp = api_client.put("/api/user/proxy", json=_BODY)
        assert resp.status_code == 200
        store.assert_called_once_with(signed_in, _URL)
        assert resp.json()["detail"]["host"] == "proxy.example.net"
        _no_secret(resp.text)

    @pytest.mark.parametrize("patch_body", [
        {"host": "redis"}, {"host": "10.0.0.5"}, {"port": 0}, {"port": 70000},
        {"username": None}, {"host": "bad host.example"}, {"protocol": "socks5"},
    ])
    def test_422_and_nothing_stored(self, api_client, signed_in, patch_body):
        with patch(f"{_USER}.update_user_proxy", return_value=True) as store:
            resp = api_client.put("/api/user/proxy", json={**_BODY, **patch_body})
        assert resp.status_code == 422
        store.assert_not_called()

    def test_unknown_protocol_is_rejected(self, api_client, signed_in):
        with patch(f"{_USER}.update_user_proxy", return_value=True) as store:
            resp = api_client.put("/api/user/proxy", json={**_BODY, "protocol": "ftp"})
        assert resp.status_code == 422
        store.assert_not_called()

    def test_500_when_the_write_fails(self, api_client, signed_in):
        with patch(f"{_USER}.update_user_proxy", return_value=False):
            resp = api_client.put("/api/user/proxy", json=_BODY)
        assert resp.status_code == 500

    def test_suggest_account_is_refused_before_step_up(self, api_client):
        state = {"engagement_mode": "suggest", "subscription_status": "active",
                 "subscription_tier": "professional", "account_kind": "standard"}
        with patch(f"{_M}.get_session_user_id", return_value=42), \
             patch(_STATE, return_value=state), \
             patch(f"{_USER}.step_up_satisfied", return_value=True) as step_up, \
             patch(f"{_USER}.update_user_proxy") as store:
            resp = api_client.put("/api/user/proxy", json=_BODY)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "suggest_mode_oauth_only"
        assert "proxy" in resp.json()["detail"]["message"]
        step_up.assert_not_called()
        store.assert_not_called()

    def test_step_up_is_required(self, api_client, signed_in):
        with patch(f"{_USER}.step_up_satisfied", return_value=False), \
             patch(f"{_USER}.record_auth_event"), \
             patch(f"{_USER}.available_methods", return_value=["passkey"]), \
             patch(f"{_USER}.update_user_proxy") as store:
            resp = api_client.put("/api/user/proxy", json=_BODY)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "step_up_required"
        store.assert_not_called()

    def test_401_without_a_session(self, api_client):
        with patch(f"{_M}.get_session_user_id", return_value=None), \
             patch(f"{_USER}.update_user_proxy") as store:
            resp = api_client.put("/api/user/proxy", json=_BODY)
        assert resp.status_code == 401
        store.assert_not_called()


class TestDeleteProxy:
    def test_clears_the_proxy(self, api_client, signed_in):
        with patch(f"{_USER}.update_user_proxy", return_value=True) as store:
            resp = api_client.request("DELETE", "/api/user/proxy", json={"session_token": _TOKEN})
        assert resp.status_code == 200
        store.assert_called_once_with(signed_in, None)

    def test_step_up_is_required(self, api_client, signed_in):
        with patch(f"{_USER}.step_up_satisfied", return_value=False), \
             patch(f"{_USER}.record_auth_event"), \
             patch(f"{_USER}.available_methods", return_value=["passkey"]), \
             patch(f"{_USER}.update_user_proxy") as store:
            resp = api_client.request("DELETE", "/api/user/proxy", json={"session_token": _TOKEN})
        assert resp.status_code == 403
        store.assert_not_called()

    def test_500_when_the_write_fails(self, api_client, signed_in):
        with patch(f"{_USER}.update_user_proxy", return_value=False):
            resp = api_client.request("DELETE", "/api/user/proxy", json={"session_token": _TOKEN})
        assert resp.status_code == 500

    def test_401_without_a_session(self, api_client):
        with patch(f"{_M}.get_session_user_id", return_value=None):
            resp = api_client.request("DELETE", "/api/user/proxy", json={"session_token": "bad"})
        assert resp.status_code == 401


class TestTestProxy:
    _RESULT = {"state": "ok", "exit_city": "Austin", "exit_country": "US", "distance_km": 12.3,
               "near_home": True}

    def _post(self, api_client):
        return api_client.post("/api/user/proxy/test", json={"session_token": _TOKEN})

    def test_runs_against_the_saved_proxy_and_records_a_pass(self, api_client, signed_in):
        with patch(f"{_USER}.read_user_proxy", return_value=_SET), \
             patch(f"{_USER}.claim_proxy_test", return_value=None), \
             patch(f"{_USER}.get_user_geo", return_value={"latitude": 30.2, "longitude": -97.7}), \
             patch(f"{_USER}.run_proxy_test", return_value=self._RESULT) as run, \
             patch(f"{_USER}.record_proxy_check", return_value=True) as record:
            resp = self._post(api_client)
        assert resp.status_code == 200
        assert resp.json()["detail"] == self._RESULT
        run.assert_called_once_with(_URL, (30.2, -97.7))
        record.assert_called_once_with(signed_in, "ok", verified=True)
        _no_secret(resp.text)

    def test_the_location_is_stored_through_the_watchdog_writer(self, api_client, signed_in):
        away = ProxyRead(state="set", url=_URL, geo_state="far")
        with patch(f"{_USER}.read_user_proxy", return_value=away), \
             patch(f"{_USER}.claim_proxy_test", return_value=None), \
             patch(f"{_USER}.get_user_geo", return_value={"latitude": 30.2, "longitude": -97.7}), \
             patch(f"{_USER}.run_proxy_test", return_value=self._RESULT), \
             patch(f"{_USER}.record_proxy_check", return_value=True), \
             patch(f"{_USER}.record_proxy_location", return_value="near") as located:
            resp = self._post(api_client)
        assert resp.status_code == 200
        # The tested read goes with it: its stored state is the "before", its sealed URL the guard.
        located.assert_called_once_with(signed_in, self._RESULT, away)

    def test_a_newly_far_exit_is_confirmed_before_it_is_stored(self, api_client, signed_in):
        far = {**self._RESULT, "exit_city": "Boston", "distance_km": 1782.6, "near_home": False}
        with patch(f"{_USER}.read_user_proxy", return_value=_SET), \
             patch(f"{_USER}.claim_proxy_test", return_value=None), \
             patch(f"{_USER}.get_user_geo", return_value={"latitude": 28.5, "longitude": -81.4}), \
             patch(f"{_USER}.run_proxy_test", side_effect=[far, self._RESULT]) as run, \
             patch(f"{_USER}.record_proxy_check", return_value=True), \
             patch(f"{_USER}.record_proxy_location", return_value=None) as located:
            resp = self._post(api_client)
        assert run.call_count == 2
        assert resp.json()["detail"] == self._RESULT  # the confirmation is what is shown and stored
        located.assert_called_once_with(signed_in, self._RESULT, _SET)

    def test_failure_is_recorded_without_verifying(self, api_client, signed_in):
        failing = {**self._RESULT, "state": "auth_failed", "exit_city": None}
        with patch(f"{_USER}.read_user_proxy", return_value=_SET), \
             patch(f"{_USER}.claim_proxy_test", return_value=None), \
             patch(f"{_USER}.get_user_geo", return_value=None), \
             patch(f"{_USER}.run_proxy_test", return_value=failing) as run, \
             patch(f"{_USER}.record_proxy_check", return_value=True) as record:
            resp = self._post(api_client)
        assert resp.status_code == 200
        run.assert_called_once_with(_URL, None)
        record.assert_called_once_with(signed_in, "auth_failed", verified=False)

    def test_409_when_no_proxy_is_saved(self, api_client, signed_in):
        with patch(f"{_USER}.read_user_proxy", return_value=ProxyRead(state="missing")), \
             patch(f"{_USER}.run_proxy_test") as run:
            resp = self._post(api_client)
        assert resp.status_code == 409
        run.assert_not_called()

    def test_503_when_the_proxy_is_unreadable(self, api_client, signed_in):
        with patch(f"{_USER}.read_user_proxy", return_value=ProxyRead(state="unreadable")), \
             patch(f"{_USER}.run_proxy_test") as run:
            resp = self._post(api_client)
        assert resp.status_code == 503
        run.assert_not_called()

    def test_429_when_the_hourly_limit_is_spent(self, api_client, signed_in):
        with patch(f"{_USER}.read_user_proxy", return_value=_SET), \
             patch(f"{_USER}.claim_proxy_test", return_value=1200), \
             patch(f"{_USER}.run_proxy_test") as run:
            resp = self._post(api_client)
        assert resp.status_code == 429
        assert resp.json()["detail"]["retry_after_seconds"] == 1200
        run.assert_not_called()

    def test_422_when_the_host_is_not_public(self, api_client, signed_in):
        from cqc_lem.utilities.proxy_settings import ProxyInputError
        with patch(f"{_USER}.read_user_proxy", return_value=_SET), \
             patch(f"{_USER}.claim_proxy_test", return_value=None), \
             patch(f"{_USER}.get_user_geo", return_value=None), \
             patch(f"{_USER}.run_proxy_test", side_effect=ProxyInputError("private")), \
             patch(f"{_USER}.record_proxy_check") as record:
            resp = self._post(api_client)
        assert resp.status_code == 422
        record.assert_not_called()

    def test_401_without_a_session(self, api_client):
        with patch(f"{_M}.get_session_user_id", return_value=None):
            resp = api_client.post("/api/user/proxy/test", json={"session_token": "bad"})
        assert resp.status_code == 401
