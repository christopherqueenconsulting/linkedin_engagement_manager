"""The MCP OAuth protocol endpoints (#2692): metadata, register, authorize, token, revoke.

Every repository call is patched where the handler looks it up; Redis is the in-memory fake from
the conftest. The flag is ON unless a test turns it off.
"""

import base64
import logging
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from cqc_lem.utilities.crypto import hash_session_token
from cqc_lem.utilities.db import OAuthClientCapReached, OAuthStoreUnavailable, TokenOutcome
from tests.unit.api.oauth.conftest import BASE_URL, CHATGPT_REDIRECT, CLIENT_ID, VERIFIER, client_row

pytestmark = pytest.mark.unit

_A = "cqc_lem.api.oauth.authorize"
_R = "cqc_lem.api.oauth.register"
_T = "cqc_lem.api.oauth.token"
_V = "cqc_lem.api.oauth.revoke"
_404 = b'{"status_code":404,"detail":"Not Found"}'
_FORM = {"Content-Type": "application/x-www-form-urlencoded"}
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# --- the flag OFF: today's behaviour, byte for byte ------------------------------------------------


class TestFlagOff:
    @pytest.fixture(autouse=True)
    def _off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_OAUTH_ENABLED", "false")

    @pytest.mark.parametrize("path", [
        "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/api/mcp",
        "/.well-known/oauth-protected-resource/other", "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-authorization-server/api/mcp", "/.well-known/openid-configuration",
        "/.well-known/openid-configuration/api/mcp",
    ])
    def test_well_known_is_the_same_json_404(self, api_client: Any, path: str) -> None:
        resp = api_client.get(path)
        assert resp.status_code == 404
        assert resp.content == _404
        assert "no-store" in resp.headers["cache-control"]

    @pytest.mark.parametrize("method,path", [
        ("GET", "/api/oauth/authorize?client_id=x"), ("POST", "/api/oauth/register"),
        ("POST", "/api/oauth/token"), ("POST", "/api/oauth/revoke"),
        ("GET", "/api/oauth/consent?request=" + "h" * 43),
        ("POST", "/api/oauth/consent"),
    ])
    def test_every_endpoint_is_the_same_404(self, api_client: Any, method: str, path: str) -> None:
        with patch(f"{_A}.get_oauth_client") as lookup, patch(f"{_R}.register_oauth_client") as reg:
            # A well-formed consent body, so the answer is the flag's 404 and not body validation.
            body = ({"session_token": "t", "request": "h" * 43, "decision": "deny"}
                    if path == "/api/oauth/consent" else None)
            resp = api_client.request(method, path, json=body)
        assert resp.status_code == 404
        assert resp.content == _404
        lookup.assert_not_called()
        reg.assert_not_called()


# --- metadata --------------------------------------------------------------------------------------


class TestMetadata:
    def test_protected_resource_document(self, api_client: Any) -> None:
        for path in ("/.well-known/oauth-protected-resource/api/mcp",
                     "/.well-known/oauth-protected-resource"):
            resp = api_client.get(path)
            assert resp.status_code == 200
            assert "no-store" in resp.headers["cache-control"]
            assert resp.json() == {
                "resource": f"{BASE_URL}/api/mcp", "authorization_servers": [BASE_URL],
                "scopes_supported": ["mcp"], "bearer_methods_supported": ["header"],
                "resource_name": "LEM", "resource_documentation": f"{BASE_URL}/agents/install.md"}

    def test_other_suffixes_keep_the_404(self, api_client: Any) -> None:
        assert api_client.get("/.well-known/oauth-protected-resource/x").content == _404
        assert api_client.get("/.well-known/oauth-authorization-server/api/mcp").content == _404

    def test_authorization_server_document(self, api_client: Any) -> None:
        doc = api_client.get("/.well-known/oauth-authorization-server").json()
        assert doc["issuer"] == BASE_URL
        assert doc["code_challenge_methods_supported"] == ["S256"]
        assert doc["token_endpoint_auth_methods_supported"] == ["none"]
        assert doc["scopes_supported"] == ["mcp"]
        assert doc["authorization_response_iss_parameter_supported"] is True
        assert doc["registration_endpoint"] == f"{BASE_URL}/api/oauth/register"
        assert "jwks_uri" not in doc and "client_id_metadata_document_supported" not in doc
        prm = api_client.get("/.well-known/oauth-protected-resource/api/mcp").json()
        assert doc["issuer"] == prm["authorization_servers"][0]

    def test_documents_validate_against_the_sdk_models(self, api_client: Any) -> None:
        from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

        OAuthMetadata.model_validate(api_client.get("/.well-known/oauth-authorization-server").json())
        ProtectedResourceMetadata.model_validate(
            api_client.get("/.well-known/oauth-protected-resource/api/mcp").json())

    def test_a_spoofed_host_changes_no_url(self, api_client: Any) -> None:
        doc = api_client.get("/.well-known/oauth-authorization-server",
                             headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
        assert "evil" not in doc.text

    def test_an_invalid_base_url_is_503(self, api_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://lem.example.com/sub")
        resp = api_client.get("/.well-known/oauth-authorization-server")
        assert resp.status_code == 503


# --- register --------------------------------------------------------------------------------------


def _register(client: Any, body: Any, **kw: Any) -> Any:
    return client.post("/api/oauth/register", json=body, **kw)


class TestRegister:
    @pytest.fixture
    def store(self) -> Any:
        with patch(f"{_R}.register_oauth_client",
                   return_value={"client_id": CLIENT_ID, "client_id_issued_at": 1}) as mock:
            yield mock

    def test_a_public_client_is_registered(self, api_client: Any, store: MagicMock) -> None:
        resp = _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT], "client_name": "ChatGPT",
                                      "logo_uri": "https://evil/x.png", "scope": "mcp_outreach"})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body == {"client_id": CLIENT_ID, "client_id_issued_at": 1, "client_name": "ChatGPT",
                        "redirect_uris": [CHATGPT_REDIRECT],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"], "token_endpoint_auth_method": "none"}
        assert "client_secret" not in body and "logo_uri" not in body

    @pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic"])
    def test_a_secret_method_is_substituted_with_none(self, api_client: Any, store: MagicMock,
                                                      method: str) -> None:
        resp = _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT],
                                      "token_endpoint_auth_method": method})
        assert resp.status_code == 201
        assert resp.json()["token_endpoint_auth_method"] == "none"
        assert "client_secret" not in resp.json()

    @pytest.mark.parametrize("body,error", [
        ({"redirect_uris": ["http://example.org/cb"]}, "invalid_redirect_uri"),
        ({"redirect_uris": []}, "invalid_redirect_uri"),
        ({"redirect_uris": ["https://a.example/cb"] * 6}, "invalid_redirect_uri"),
        ({"redirect_uris": [f"{BASE_URL}/cb"]}, "invalid_redirect_uri"),
        ({"redirect_uris": [CHATGPT_REDIRECT], "client_name": "LEM official"},
         "invalid_client_metadata"),
        ({"redirect_uris": [CHATGPT_REDIRECT], "client_name": "go to evil.com"},
         "invalid_client_metadata"),
        ({"redirect_uris": [CHATGPT_REDIRECT], "grant_types": ["client_credentials"]},
         "invalid_client_metadata"),
        ({"redirect_uris": [CHATGPT_REDIRECT], "grant_types": ["refresh_token"]},
         "invalid_client_metadata"),
        ({"redirect_uris": [CHATGPT_REDIRECT], "response_types": ["token"]},
         "invalid_client_metadata"),
        ([CHATGPT_REDIRECT], "invalid_client_metadata"),
    ])
    def test_invalid_metadata(self, api_client: Any, store: MagicMock, body: Any, error: str) -> None:
        resp = _register(api_client, body)
        assert resp.status_code == 400
        assert resp.json()["error"] == error
        assert "evil" not in resp.text and "LEM official" not in resp.text
        store.assert_not_called()

    def test_wrong_content_type_and_size(self, api_client: Any, store: MagicMock) -> None:
        assert api_client.post("/api/oauth/register", data="x=1", headers=_FORM).status_code == 415
        big = {"redirect_uris": [CHATGPT_REDIRECT], "client_name": "x" * 9000}
        assert _register(api_client, big).status_code == 413
        store.assert_not_called()

    def test_limits_fail_closed(self, api_client: Any, store: MagicMock, fake_redis: Any) -> None:
        fake_redis.raises = True
        resp = _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT]})
        assert resp.status_code == 503
        store.assert_not_called()

    def test_per_ip_limit(self, api_client: Any, store: MagicMock) -> None:
        codes = [_register(api_client, {"redirect_uris": [CHATGPT_REDIRECT]}).status_code
                 for _ in range(31)]
        assert codes[:30] == [201] * 30 and codes[30] == 429

    def test_no_fleet_wide_bucket_can_refuse_registration(self, api_client: Any,
                                                          store: MagicMock) -> None:
        """A global daily cap would let a few addresses shut every connector out for the day."""
        from cqc_lem.api.mcp.limits import consume_oauth_bucket

        buckets: list = []

        def _spy(bucket: str, subject: Any, cap: int, window: int) -> bool:
            buckets.append((bucket, subject))
            return consume_oauth_bucket(bucket, subject, cap, window)

        with patch(f"{_R}.consume_oauth_bucket", side_effect=_spy):
            assert _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT]}).status_code == 201
        assert [b for b, _ in buckets] == ["register_ip"]
        assert all(subject is not None for _, subject in buckets), "every bucket is per address"

    def test_killed_registration_is_503(self, api_client: Any, store: MagicMock,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_SERVER_KILL", "1")
        assert _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT]}).status_code == 503
        store.assert_not_called()

    def test_the_cap_with_nothing_to_evict_is_503_and_one_error(self, api_client: Any) -> None:
        with patch(f"{_R}.register_oauth_client", side_effect=OAuthClientCapReached()), \
                patch(f"{_R}.log_error") as err:
            resp = _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT]})
        assert resp.status_code == 503
        err.assert_called_once()


# --- authorize -------------------------------------------------------------------------------------


def _auth_params(**overrides: Any) -> dict:
    params = {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": CHATGPT_REDIRECT,
              "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "abc",
              "resource": f"{BASE_URL}/api/mcp", "scope": "mcp"}
    params.update(overrides)
    return {k: v for k, v in params.items() if v is not None}


class TestAuthorize:
    @pytest.fixture
    def client(self) -> Any:
        with patch(f"{_A}.get_oauth_client", return_value=client_row()) as mock:
            yield mock

    @pytest.fixture
    def create(self) -> Any:
        with patch(f"{_A}.create_authorization_request") as mock:
            yield mock

    def _get(self, api: Any, params: Any) -> Any:
        return api.get("/api/oauth/authorize", params=params, follow_redirects=False)

    def test_a_valid_request_goes_to_consent_with_a_txn_cookie(self, api_client: Any, client: Any,
                                                               create: MagicMock) -> None:
        resp = self._get(api_client, _auth_params())
        assert resp.status_code == 302
        location = resp.headers["location"]
        assert location.startswith("/oauth/consent?request=")
        handle = parse_qs(urlsplit(location).query)["request"][0]
        cookie = resp.headers["set-cookie"]
        assert cookie.startswith("lem_oauth_txn=")
        for attr in ("HttpOnly", "Secure", "SameSite=lax", "Path=/api/oauth", "Max-Age=600"):
            assert attr.lower() in cookie.lower(), attr
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        args = create.call_args.args
        assert args[0] == hash_session_token(handle)
        txn = cookie.split(";")[0].split("=", 1)[1]
        assert args[1] == hash_session_token(txn)
        assert args[2:] == (CLIENT_ID, CHATGPT_REDIRECT, "abc", CHALLENGE, f"{BASE_URL}/api/mcp",
                            "mcp")

    @pytest.mark.parametrize("params,reason", [
        (_auth_params(redirect_uri="https://evil.example/cb"), "redirect_mismatch"),
        (_auth_params(redirect_uri=None), "redirect_mismatch"),
        (_auth_params(redirect_uri=CHATGPT_REDIRECT + "/"), "redirect_mismatch"),
    ])
    def test_phase_a_never_redirects_to_the_client(self, api_client: Any, client: Any,
                                                   create: MagicMock, params: dict,
                                                   reason: str) -> None:
        resp = self._get(api_client, params)
        assert resp.status_code == 302
        assert resp.headers["location"] == f"/oauth/error?reason={reason}"
        create.assert_not_called()

    def test_unknown_client(self, api_client: Any, create: MagicMock) -> None:
        with patch(f"{_A}.get_oauth_client", return_value=None):
            resp = self._get(api_client, _auth_params())
        assert resp.headers["location"] == "/oauth/error?reason=unknown_client"

    def test_a_repeated_parameter_is_refused_without_redirect(self, api_client: Any, client: Any,
                                                              create: MagicMock) -> None:
        query = "&".join(f"{k}={v}" for k, v in _auth_params().items()) + "&state=second"
        resp = api_client.get(f"/api/oauth/authorize?{query}", follow_redirects=False)
        assert resp.headers["location"] == "/oauth/error?reason=invalid_request"

    @pytest.mark.parametrize("override,error", [
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"code_challenge": None}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"resource": "https://other.example/api/mcp"}, "invalid_target"),
    ])
    def test_phase_b_errors_redirect_with_iss(self, api_client: Any, client: Any, create: MagicMock,
                                              override: dict, error: str) -> None:
        resp = self._get(api_client, _auth_params(**override))
        location = resp.headers["location"]
        assert location.startswith(CHATGPT_REDIRECT + "?")
        query = parse_qs(urlsplit(location).query)
        assert query["error"] == [error]
        assert query["iss"] == [BASE_URL]
        assert query["state"] == ["abc"]
        create.assert_not_called()

    def test_state_bound(self, api_client: Any, client: Any, create: MagicMock) -> None:
        ok = self._get(api_client, _auth_params(state="s" * 2048))
        assert ok.headers["location"].startswith("/oauth/consent?")
        too_long = self._get(api_client, _auth_params(state="s" * 2049))
        assert "error=invalid_request" in too_long.headers["location"]

    def test_unknown_scopes_are_dropped_and_none_means_mcp(self, api_client: Any, client: Any,
                                                           create: MagicMock) -> None:
        self._get(api_client, _auth_params(scope="openid mcp_outreach"))
        assert create.call_args.args[-1] == "mcp_outreach"
        self._get(api_client, _auth_params(scope=None))
        assert create.call_args.args[-1] == "mcp"

    def test_killed_redirects_temporarily_unavailable(self, api_client: Any, client: Any,
                                                      create: MagicMock,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_SERVER_KILL", "1")
        resp = self._get(api_client, _auth_params())
        assert "error=temporarily_unavailable" in resp.headers["location"]
        create.assert_not_called()


# --- token -----------------------------------------------------------------------------------------


def _token(api: Any, data: dict, headers: Any = None, query: str = "") -> Any:
    return api.post(f"/api/oauth/token{query}", data=data, headers={**_FORM, **(headers or {})})


_ISSUED = TokenOutcome("issued", access_token="lem_mcp_at_" + "a" * 64,
                       refresh_token="lem_mcp_rt_" + "r" * 64, expires_in=3600, scope="mcp",
                       grant_id=9, user_id=42)


class TestToken:
    @pytest.fixture(autouse=True)
    def client(self) -> Any:
        with patch(f"{_T}.get_oauth_client", return_value=client_row()) as mock:
            yield mock

    @pytest.fixture
    def exchange(self) -> Any:
        with patch(f"{_T}.exchange_authorization_code", return_value=_ISSUED) as mock:
            yield mock

    @pytest.fixture
    def rotate(self) -> Any:
        with patch(f"{_T}.rotate_refresh_token", return_value=_ISSUED) as mock:
            yield mock

    def _code(self, **overrides: Any) -> dict:
        data = {"grant_type": "authorization_code", "code": "the-code", "client_id": CLIENT_ID,
                "redirect_uri": CHATGPT_REDIRECT, "code_verifier": VERIFIER,
                "resource": f"{BASE_URL}/api/mcp"}
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def test_a_code_exchange_issues_tokens(self, api_client: Any, exchange: MagicMock) -> None:
        resp = _token(api_client, self._code())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["token_type"] == "Bearer" and body["expires_in"] == 3600
        assert body["access_token"].startswith("lem_mcp_at_")
        assert body["refresh_token"].startswith("lem_mcp_rt_")
        assert "no-store" in resp.headers["cache-control"] and resp.headers["pragma"] == "no-cache"
        args = exchange.call_args.args
        from cqc_lem.api.oauth.validation import s256
        assert args[:4] == (hash_session_token("the-code"), CLIENT_ID, CHATGPT_REDIRECT, s256(VERIFIER))
        assert args[4] == "ChatGPT"

    def test_basic_with_an_empty_secret_is_accepted(self, api_client: Any, exchange: MagicMock) -> None:
        basic = base64.b64encode(f"{CLIENT_ID}:".encode()).decode()
        resp = _token(api_client, self._code(client_id=None), {"Authorization": f"Basic {basic}"})
        assert resp.status_code == 200

    @pytest.mark.parametrize("data_override,headers", [
        ({"client_secret": "s3cret"}, None),
        ({"client_id": None}, {"Authorization": "Basic " + base64.b64encode(
            f"{CLIENT_ID}:s3cret".encode()).decode()}),
        ({"client_id": "lem_mcpc_other"}, {"Authorization": "Basic " + base64.b64encode(
            f"{CLIENT_ID}:".encode()).decode()}),
        ({"client_id": None}, None),
        ({"client_id": None}, {"Authorization": "Basic !!notbase64"}),
    ])
    def test_client_authentication_failures(self, api_client: Any, exchange: MagicMock,
                                            data_override: dict, headers: Any) -> None:
        resp = _token(api_client, self._code(**data_override), headers)
        assert resp.status_code == 401
        assert resp.json()["error"] == "invalid_client"
        exchange.assert_not_called()

    def test_an_unknown_client_is_invalid_client(self, api_client: Any, client: MagicMock,
                                                 exchange: MagicMock) -> None:
        client.return_value = None
        assert _token(api_client, self._code()).json()["error"] == "invalid_client"

    @pytest.mark.parametrize("verifier", ["short", "a" * 129, "a" * 42 + "+", ""])
    def test_pkce_charset_is_checked_before_any_lookup(self, api_client: Any, exchange: MagicMock,
                                                       verifier: str) -> None:
        resp = _token(api_client, self._code(code_verifier=verifier))
        assert resp.status_code == 400 and resp.json()["error"] == "invalid_request"
        exchange.assert_not_called()

    def test_a_wrong_resource_is_invalid_target(self, api_client: Any, exchange: MagicMock) -> None:
        resp = _token(api_client, self._code(resource="https://evil.example/api/mcp"))
        assert resp.json()["error"] == "invalid_target"
        exchange.assert_not_called()

    def test_an_invalid_grant_is_debug(self, api_client: Any, exchange: MagicMock,
                                       caplog: pytest.LogCaptureFixture) -> None:
        exchange.return_value = TokenOutcome("invalid_grant")
        with patch(f"{_T}.log_warning") as warn:
            resp = _token(api_client, self._code())
        assert resp.status_code == 400 and resp.json()["error"] == "invalid_grant"
        warn.assert_not_called()

    def test_code_reuse_warns_and_is_invalid_grant(self, api_client: Any, exchange: MagicMock) -> None:
        exchange.return_value = TokenOutcome("code_reused", grant_id=9, user_id=42)
        with patch(f"{_T}.log_warning") as warn:
            resp = _token(api_client, self._code())
        assert resp.json()["error"] == "invalid_grant"
        warn.assert_called_once()

    def test_refresh_rotation(self, api_client: Any, rotate: MagicMock) -> None:
        resp = _token(api_client, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                                   "refresh_token": "lem_mcp_rt_x", "scope": "mcp"})
        assert resp.status_code == 200
        args = rotate.call_args.args
        assert args[0] == hash_session_token("lem_mcp_rt_x") and args[1] == CLIENT_ID
        assert args[2] == {"mcp"}

    def test_refresh_without_scope_passes_none(self, api_client: Any, rotate: MagicMock) -> None:
        _token(api_client, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                            "refresh_token": "x"})
        assert rotate.call_args.args[2] is None

    def test_scope_widening_is_invalid_scope(self, api_client: Any, rotate: MagicMock) -> None:
        rotate.return_value = TokenOutcome("invalid_scope")
        resp = _token(api_client, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                                   "refresh_token": "x", "scope": "mcp mcp_outreach"})
        assert resp.json()["error"] == "invalid_scope"

    def test_refresh_reuse_inside_the_grace_window_is_info_and_no_email(
            self, api_client: Any, rotate: MagicMock) -> None:
        rotate.return_value = TokenOutcome("refresh_reused", grant_id=9, user_id=42,
                                           within_grace=True)
        with patch(f"{_T}.log_warning") as warn, patch(f"{_T}.log_info") as info, \
                patch("cqc_lem.api.mcp.notify.notify_token_event") as notify:
            resp = _token(api_client, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                                       "refresh_token": "x"})
        assert resp.json()["error"] == "invalid_grant"
        warn.assert_not_called()
        info.assert_called_once()
        notify.assert_not_called()

    def test_refresh_reuse_outside_the_window_warns_and_emails(self, api_client: Any,
                                                               rotate: MagicMock) -> None:
        rotate.return_value = TokenOutcome("refresh_reused", grant_id=9, user_id=42)
        with patch(f"{_T}.log_warning") as warn, \
                patch("cqc_lem.api.mcp.notify.notify_token_event") as notify:
            resp = _token(api_client, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                                       "refresh_token": "x"})
        assert resp.json()["error"] == "invalid_grant"
        warn.assert_called_once()
        notify.assert_called_once()
        assert notify.call_args.args[:2] == (42, "replayed")

    @pytest.mark.parametrize("name", ["code", "code_verifier", "refresh_token"])
    def test_a_credential_in_the_query_string_is_refused(self, api_client: Any, exchange: MagicMock,
                                                          name: str) -> None:
        with patch(f"{_T}.revoke_grant_by_token", return_value=None) as revoke:
            resp = _token(api_client, self._code(), query=f"?{name}=leaked")
        assert resp.status_code == 400 and resp.json()["error"] == "invalid_request"
        exchange.assert_not_called()
        if name == "refresh_token":
            revoke.assert_called_once_with(None, "leaked", "exposed")
        else:
            revoke.assert_not_called()

    def test_an_exposed_refresh_token_that_resolves_warns(self, api_client: Any) -> None:
        with patch(f"{_T}.revoke_grant_by_token", return_value={"id": 9}), \
                patch(f"{_T}.log_warning") as warn:
            _token(api_client, {}, query="?refresh_token=leaked")
        warn.assert_called_once()

    def test_an_exposed_refresh_token_over_the_address_limit_is_429_with_no_db_call(
            self, api_client: Any) -> None:
        with patch(f"{_T}.consume_oauth_bucket", return_value=False), \
                patch(f"{_T}.revoke_grant_by_token") as revoke:
            resp = _token(api_client, {}, query="?refresh_token=leaked")
        assert resp.status_code == 429 and resp.headers["Retry-After"] == "60"
        revoke.assert_not_called()

    def test_an_exposed_refresh_token_that_misses_counts_as_a_failure(self, api_client: Any) -> None:
        with patch(f"{_T}.revoke_grant_by_token", return_value=None), \
                patch(f"{_T}.record_oauth_failure") as failure:
            resp = _token(api_client, {}, query="?refresh_token=guess")
        assert resp.status_code == 400
        failure.assert_called_once()

    def test_an_exposed_refresh_token_is_still_revoked_with_redis_down(self, api_client: Any,
                                                                      fake_redis: Any) -> None:
        fake_redis.raises = True
        with patch(f"{_T}.revoke_grant_by_token", return_value={"id": 9}) as revoke:
            resp = _token(api_client, {}, query="?refresh_token=leaked")
        assert resp.status_code == 400
        revoke.assert_called_once_with(None, "leaked", "exposed")

    def test_repeated_parameters_are_refused(self, api_client: Any, exchange: MagicMock) -> None:
        resp = api_client.post("/api/oauth/token", content=b"grant_type=a&grant_type=b",
                               headers=_FORM)
        assert resp.status_code == 400
        exchange.assert_not_called()

    def test_form_only(self, api_client: Any, exchange: MagicMock) -> None:
        assert api_client.post("/api/oauth/token", json=self._code()).status_code == 415

    def test_killed_is_503(self, api_client: Any, exchange: MagicMock,
                           monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_SERVER_KILL", "1")
        resp = _token(api_client, self._code())
        assert resp.status_code == 503 and resp.json()["error"] == "temporarily_unavailable"
        exchange.assert_not_called()

    def test_unreadable_redis_is_503(self, api_client: Any, exchange: MagicMock,
                                     fake_redis: Any) -> None:
        fake_redis.raises = True
        assert _token(api_client, self._code()).status_code == 503
        exchange.assert_not_called()

    def test_failures_per_address_are_capped(self, api_client: Any, exchange: MagicMock) -> None:
        exchange.return_value = TokenOutcome("invalid_grant")
        codes = [_token(api_client, self._code()).status_code for _ in range(31)]
        assert codes[:30] == [400] * 30 and codes[30] == 429

    def test_a_store_fault_is_503(self, api_client: Any) -> None:
        with patch(f"{_T}.exchange_authorization_code", side_effect=OAuthStoreUnavailable()):
            assert _token(api_client, self._code()).status_code == 503

    def test_unsupported_grant_type(self, api_client: Any) -> None:
        resp = _token(api_client, {"grant_type": "client_credentials", "client_id": CLIENT_ID})
        assert resp.json()["error"] == "unsupported_grant_type"


# --- revoke ----------------------------------------------------------------------------------------


class TestRevoke:
    def test_no_client_id_still_revokes(self, api_client: Any) -> None:
        with patch(f"{_V}.revoke_grant_by_token", return_value={"id": 9, "user_id": 42}) as rev:
            resp = api_client.post("/api/oauth/revoke", data={"token": "lem_mcp_rt_x"}, headers=_FORM)
        assert resp.status_code == 200 and resp.json() == {}
        rev.assert_called_once_with(None, "lem_mcp_rt_x", "client")

    def test_a_client_id_is_passed_for_matching(self, api_client: Any) -> None:
        with patch(f"{_V}.revoke_grant_by_token", return_value=None) as rev:
            resp = api_client.post("/api/oauth/revoke",
                                   data={"token": "t", "client_id": CLIENT_ID}, headers=_FORM)
        assert resp.status_code == 200 and resp.json() == {}
        assert rev.call_args.args[0] == CLIENT_ID

    def test_per_address_limit(self, api_client: Any) -> None:
        with patch(f"{_V}.revoke_grant_by_token", return_value=None) as rev:
            codes = [api_client.post("/api/oauth/revoke", data={"token": f"t{i}"},
                                     headers=_FORM).status_code for i in range(121)]
        assert codes[:120] == [200] * 120 and codes[120] == 429
        assert rev.call_count == 120

    def test_a_secret_is_refused(self, api_client: Any) -> None:
        with patch(f"{_V}.revoke_grant_by_token") as rev:
            resp = api_client.post("/api/oauth/revoke",
                                   data={"token": "t", "client_secret": "s"}, headers=_FORM)
        assert resp.status_code == 401
        rev.assert_not_called()

    def test_it_works_while_killed_and_with_redis_down(self, api_client: Any, fake_redis: Any,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_SERVER_KILL", "1")
        fake_redis.raises = True
        with patch(f"{_V}.revoke_grant_by_token", return_value={"id": 9, "user_id": 42}) as rev:
            resp = api_client.post("/api/oauth/revoke", data={"token": "t"}, headers=_FORM)
        assert resp.status_code == 200
        rev.assert_called_once()


# --- no secret ever reaches a log line ------------------------------------------------------------


def test_no_token_code_or_state_is_logged(api_client: Any, caplog: pytest.LogCaptureFixture) -> None:
    secrets_seen = ["the-secret-code", VERIFIER, "lem_mcp_rt_secretrefresh", "secret-state-xyz",
                    _ISSUED.access_token, _ISSUED.refresh_token]
    caplog.set_level(logging.DEBUG)
    with patch(f"{_A}.get_oauth_client", return_value=client_row()), \
            patch(f"{_A}.create_authorization_request"), \
            patch(f"{_T}.get_oauth_client", return_value=client_row()), \
            patch(f"{_T}.exchange_authorization_code", side_effect=[
                _ISSUED, TokenOutcome("code_reused", grant_id=9, user_id=42)]), \
            patch(f"{_T}.rotate_refresh_token", return_value=TokenOutcome("refresh_reused",
                                                                          grant_id=9, user_id=42)), \
            patch(f"{_T}.revoke_grant_by_token", return_value={"id": 9}), \
            patch("cqc_lem.api.mcp.notify.notify_token_event"), \
            patch(f"{_R}.register_oauth_client",
                  return_value={"client_id": CLIENT_ID, "client_id_issued_at": 1}):
        auth = api_client.get("/api/oauth/authorize", params=_auth_params(state="secret-state-xyz"),
                              follow_redirects=False)
        handle = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
        secrets_seen.append(handle)
        secrets_seen.append(auth.headers["set-cookie"].split(";")[0].split("=", 1)[1])
        code = {"grant_type": "authorization_code", "code": "the-secret-code", "client_id": CLIENT_ID,
                "redirect_uri": CHATGPT_REDIRECT, "code_verifier": VERIFIER}
        _token(api_client, code)
        _token(api_client, code)
        _token(api_client, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                            "refresh_token": "lem_mcp_rt_secretrefresh"})
        _token(api_client, {}, query="?refresh_token=lem_mcp_rt_secretrefresh")
        _register(api_client, {"redirect_uris": [CHATGPT_REDIRECT + "?q=secret-state-xyz"]})
    # httpx/httpcore are the TEST CLIENT's own request log (it prints the URL it sent), not the
    # server's; the server-side access log for these paths is the nginx map's job (§5).
    records = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    logged = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in records)
    assert "OAuth client registered" in logged and "code reused" in logged, (
        "the server's own lines were not captured, so this test proves nothing")
    for secret in secrets_seen:
        assert secret not in logged, secret
    assert CHATGPT_REDIRECT + "?q=" not in logged
