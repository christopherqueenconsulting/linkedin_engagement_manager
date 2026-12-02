"""`scripts/mcp_oauth_smoke.py`: its checks pass on a healthy server and FAIL on a wrong one (#2692).

A fake authorization server and MCP endpoint (an `httpx2.MockTransport`) play LEM, and a fake waiter
plays the operator approving on the consent page, so the script's own logic is under test: what it
sends, what it compares, that a mismatch is a non-zero exit, and that no credential is ever printed.
The live run against a real stack, with a human approving, is the script's job, not this file's.
"""

import base64
import hashlib
import importlib.util
import io
import json
import re
import secrets
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest

pytestmark = pytest.mark.unit

_SPEC = importlib.util.spec_from_file_location(
    "mcp_oauth_smoke", Path(__file__).resolve().parents[3] / "scripts" / "mcp_oauth_smoke.py")
smoke = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(smoke)

BASE = "https://lem.example"
_NOT_FOUND = {"status_code": 404, "detail": "Not Found"}
_NO_STORE = {"Cache-Control": "no-store"}


@pytest.fixture(autouse=True)
def _restore_http_loggers() -> Any:
    """`main()` quiets the `httpx`/`httpx2` loggers for the process; give later tests theirs back."""
    import logging

    saved = {name: logging.getLogger(name).level for name in ("httpx", "httpx2")}
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class FakeLEM:
    """Just enough of the LEM authorization server and MCP endpoint, with knobs to break it."""

    def __init__(self, flag_on: bool = True, issuer: str = BASE, reuse_revokes: bool = True,
                 failed_verifier_consumes: bool = False, revoke_works: bool = True) -> None:
        self.flag_on = flag_on
        self.issuer = issuer
        self.reuse_revokes = reuse_revokes
        self.failed_verifier_consumes = failed_verifier_consumes
        self.revoke_works = revoke_works
        self.clients: dict[str, list[str]] = {}
        self.codes: dict[str, dict] = {}
        self.access: dict[str, int] = {}
        self.refresh: dict[str, dict] = {}
        self.revoked: set[int] = set()
        self.grants = 0
        self.secrets_issued: list[str] = []
        self.revocations: list[str] = []

    # The consent page: what a human approving in the browser produces.
    def approve(self, authorize_url: str, deny: bool = False, state: Optional[str] = None) -> str:
        q = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
        assert q["redirect_uri"] in self.clients[q["client_id"]]
        assert q["resource"] == f"{BASE}/api/mcp"
        params = {"state": state if state is not None else q["state"], "iss": self.issuer}
        if deny:
            params["error"] = "access_denied"
        else:
            code = secrets.token_urlsafe(32)
            self.secrets_issued.append(code)
            self.grants += 1
            self.codes[code] = {"client_id": q["client_id"], "redirect_uri": q["redirect_uri"],
                                "challenge": q["code_challenge"], "grant": self.grants,
                                "used": False}
        if not deny:
            params["code"] = code
        return f"{q['redirect_uri']}?{urlencode(params)}"

    def _issue(self, grant: int) -> dict:
        access, refresh = "lem_mcp_at_" + secrets.token_hex(16), "lem_mcp_rt_" + secrets.token_hex(16)
        self.secrets_issued += [access, refresh]
        self.access[access] = grant
        self.refresh[refresh] = {"grant": grant, "used": False}
        return {"access_token": access, "token_type": "Bearer", "expires_in": 3600,
                "refresh_token": refresh, "scope": "mcp"}

    def _token(self, form: dict) -> httpx2.Response:
        def bad(error: str) -> httpx2.Response:
            return httpx2.Response(400, json={"error": error}, headers=_NO_STORE)

        if form.get("client_id") not in self.clients:
            return httpx2.Response(401, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            row = self.codes.get(form.get("code", ""))
            if row is None or row["grant"] in self.revoked:
                return bad("invalid_grant")
            if row["used"]:
                self.revoked.add(row["grant"])
                return bad("invalid_grant")
            if _s256(form.get("code_verifier", "")) != row["challenge"]:
                row["used"] = self.failed_verifier_consumes
                return bad("invalid_grant")
            row["used"] = True
            return httpx2.Response(200, json=self._issue(row["grant"]), headers=_NO_STORE)
        row = self.refresh.get(form.get("refresh_token", ""))
        if row is None or row["grant"] in self.revoked:
            return bad("invalid_grant")
        if row["used"]:
            if self.reuse_revokes:
                self.revoked.add(row["grant"])
            return bad("invalid_grant")
        row["used"] = True
        return httpx2.Response(200, json=self._issue(row["grant"]), headers=_NO_STORE)

    def _mcp(self, request: httpx2.Request) -> httpx2.Response:
        auth = request.headers.get("authorization", "")
        if not auth:
            challenge = (f'Bearer resource_metadata="{self.issuer}/.well-known/oauth-protected-resource'
                         '/api/mcp", scope="mcp"' if self.flag_on else "Bearer")
            return httpx2.Response(401, json={"reason": "missing_token"},
                                   headers={"WWW-Authenticate": challenge})
        grant = self.access.get(auth.removeprefix("Bearer "))
        if grant is None or grant in self.revoked:
            return httpx2.Response(401, json={"reason": "invalid_token"})
        body = json.loads(request.content)
        if body["method"] == "initialize":
            result: Any = {"serverInfo": {"name": "lem"}}
        elif body["method"] == "tools/list":
            result = {"tools": [{"name": "lem_whoami"}, {"name": "lem_list_posts"}]}
        else:
            result = {"structuredContent": {"scope": "mcp", "account_name": "jane"}}
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/mcp":
            return self._mcp(request)
        if not self.flag_on or path.startswith("/.well-known/openid-configuration"):
            return httpx2.Response(404, json=_NOT_FOUND, headers=_NO_STORE)
        iss = self.issuer
        if path in ("/.well-known/oauth-protected-resource/api/mcp",
                    "/.well-known/oauth-protected-resource"):
            return httpx2.Response(200, headers=_NO_STORE, json={
                "resource": f"{iss}/api/mcp", "authorization_servers": [iss],
                "scopes_supported": ["mcp"], "bearer_methods_supported": ["header"]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, headers=_NO_STORE, json={
                "issuer": iss, "authorization_endpoint": f"{iss}/api/oauth/authorize",
                "token_endpoint": f"{iss}/api/oauth/token",
                "registration_endpoint": f"{iss}/api/oauth/register",
                "revocation_endpoint": f"{iss}/api/oauth/revoke",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["mcp"],
                "authorization_response_iss_parameter_supported": True})
        if path.startswith("/api/oauth/") and request.method == "POST" and not request.content:
            return httpx2.Response(415, json={"error": "invalid_request"})
        if path == "/api/oauth/register":
            body = json.loads(request.content)
            if not all(u.startswith(("http://127.0.0.1", "https://")) for u in body["redirect_uris"]):
                return httpx2.Response(400, json={"error": "invalid_redirect_uri"})
            client_id = "lem_mcpc_" + secrets.token_hex(8)
            self.clients[client_id] = body["redirect_uris"]
            return httpx2.Response(201, json={"client_id": client_id,
                                              "redirect_uris": body["redirect_uris"],
                                              "token_endpoint_auth_method": "none"})
        if path == "/api/oauth/authorize":
            q = request.url.params
            if q.get("redirect_uri") not in self.clients.get(q.get("client_id", ""), []):
                return httpx2.Response(302, headers={"location": "/oauth/error?reason=redirect_mismatch"})
            return httpx2.Response(302, headers={"location": "/oauth/consent?request=x"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        if path == "/api/oauth/token":
            return self._token(form)
        if path == "/api/oauth/revoke":
            self.revocations.append(form["token"])
            row = self.refresh.get(form["token"])
            if row is not None and self.revoke_works:
                self.revoked.add(row["grant"])
            return httpx2.Response(200, json={})
        return httpx2.Response(404, json=_NOT_FOUND)


def _authorize_urls(out: io.StringIO) -> list[str]:
    return re.findall(r"^\s+(https://\S+/api/oauth/authorize\?\S+)$", out.getvalue(), re.M)


def _run(fake: FakeLEM, *extra: str, deny: bool = False, bad_state: bool = False,
         no_redirect: bool = False) -> tuple[int, str]:
    out = io.StringIO()

    def waiter(redirect_uri: str) -> Optional[str]:
        if no_redirect:
            return None
        return fake.approve(_authorize_urls(out)[-1], deny=deny,
                            state="forged" if bad_state else None)

    client = httpx2.Client(transport=httpx2.MockTransport(fake.handle))
    code = smoke.main(["--base", BASE, *extra], out=out, client=client, waiter=waiter)
    return code, out.getvalue()


def _assert_no_secret(fake: FakeLEM, text: str) -> None:
    for value in fake.secrets_issued:
        assert value not in text
    assert "lem_mcp_at_" not in text and "lem_mcp_rt_" not in text
    assert "code=" not in text


def test_a_healthy_server_passes_every_step_and_prints_no_credential() -> None:
    fake = FakeLEM()
    code, text = _run(fake)
    assert code == 0, text
    assert "FAIL" not in text
    assert len(_authorize_urls(io.StringIO(text))) == 2
    assert fake.grants == 2 and fake.revoked == {1, 2}
    _assert_no_secret(fake, text)


def test_the_authorize_url_is_pkce_s256_with_the_canonical_resource_and_no_secret() -> None:
    fake = FakeLEM()
    _code, text = _run(fake, "--skip-revoke-round")
    [url] = _authorize_urls(io.StringIO(text))
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["resource"] == f"{BASE}/api/mcp" and q["scope"] == "mcp"
    assert q["redirect_uri"].startswith("http://127.0.0.1:") and q["redirect_uri"].endswith("/callback")
    assert "code_verifier" not in q


def test_skip_revoke_round_approves_once_and_still_leaves_no_live_grant() -> None:
    fake = FakeLEM()
    code, text = _run(fake, "--skip-revoke-round")
    assert code == 0, text
    assert "[SKIP] revocation round" in text
    assert fake.grants == 1 and fake.revoked == {1}


def test_a_server_that_does_not_revoke_the_family_on_reuse_fails() -> None:
    fake = FakeLEM(reuse_revokes=False)
    code, text = _run(fake, "--skip-revoke-round")
    assert code == 1
    assert "[FAIL] the reuse revoked the family" in text
    # The cleanup still revoked the grant the broken server left live.
    assert fake.revoked == {1}
    _assert_no_secret(fake, text)


def test_a_failed_verifier_that_consumes_the_code_fails() -> None:
    code, text = _run(FakeLEM(failed_verifier_consumes=True), "--skip-revoke-round")
    assert code == 1
    assert "[FAIL] approval 1: the code exchanges after the failed try (not consumed)" in text


def test_a_revoke_that_does_not_cut_access_fails() -> None:
    code, text = _run(FakeLEM(revoke_works=False))
    assert code == 1
    assert "[FAIL] the revoked grant's access token is 401" in text


def test_a_wrong_issuer_fails_the_metadata_and_iss_checks() -> None:
    fake = FakeLEM(issuer="https://other.example")
    code, text = _run(fake, "--skip-revoke-round")
    assert code == 1
    assert "[FAIL]   issuer equals --base - the issuer is PUBLIC_BASE_URL; pass that" in text
    assert "[FAIL]   authorization_servers is [<base>]" in text


def test_a_forged_state_stops_before_any_exchange() -> None:
    fake = FakeLEM()
    code, text = _run(fake, bad_state=True)
    assert code == 2
    assert "[FAIL] approval 1: state matches" in text
    assert not fake.access


def test_a_denial_is_reported_and_nothing_is_exchanged() -> None:
    fake = FakeLEM()
    code, text = _run(fake, deny=True)
    assert code == 2
    assert "[FAIL] approval 1: approved - error=access_denied" in text
    assert not fake.access


def test_no_redirect_is_exit_2() -> None:
    code, text = _run(FakeLEM(), no_redirect=True)
    assert code == 2
    assert "[FAIL] approval 1: the browser came back - no redirect arrived" in text


def test_a_flag_on_run_against_a_flag_off_server_stops_at_the_metadata() -> None:
    fake = FakeLEM(flag_on=False)
    code, text = _run(fake)
    assert code == 1
    assert "Is mcp-oauth on for `system`" in text
    assert not fake.clients


def test_flag_off_mode_passes_on_a_flag_off_server() -> None:
    code, text = _run(FakeLEM(flag_on=False), "--flag-off")
    assert code == 0, text
    assert text.count("[PASS] flag off:") == 9


def test_flag_off_mode_fails_on_a_flag_on_server() -> None:
    code, text = _run(FakeLEM(), "--flag-off")
    assert code == 1
    assert "[FAIL] flag off: GET /.well-known/oauth-authorization-server is the JSON 404" in text
    assert "[FAIL] flag off: the MCP 401 challenge is the bare Bearer" in text


@pytest.mark.parametrize("base", ["lem.example", "https://lem.example/app", "ftp://lem.example"])
def test_a_base_that_is_not_an_origin_is_bad_usage(base: str) -> None:
    out = io.StringIO()
    assert smoke.main(["--base", base, "--flag-off"], out=out) == 2
    assert "--base must be an origin" in out.getvalue()


def test_an_out_of_range_port_is_bad_usage() -> None:
    out = io.StringIO()
    assert smoke.main(["--base", BASE, "--port", "70000"], out=out) == 2


def test_tokens_and_approvals_never_show_their_values() -> None:
    tokens = smoke.Tokens(access="lem_mcp_at_x", refresh="lem_mcp_rt_y", scope="mcp", expires_in=60)
    approval = smoke.Approval(redirect_uri="http://127.0.0.1:1/callback", verifier="v" * 43, code="c0de")
    assert "lem_mcp_" not in repr(tokens)
    assert "c0de" not in repr(approval) and "v" * 43 not in repr(approval)


def test_the_pkce_pair_is_rfc7636_s256() -> None:
    verifier, challenge = smoke.pkce_pair()
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
    assert challenge == _s256(verifier) and len(challenge) == 43


def test_the_loopback_listener_captures_only_the_callback() -> None:
    listener = smoke.LoopbackListener(0)
    try:
        assert listener.redirect_uri == f"http://127.0.0.1:{listener.port}/callback"
        hits: list[int] = []

        def browser() -> None:
            for path in ("/favicon.ico", "/callback?code=abc&state=s"):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{listener.port}{path}") as r:
                        hits.append(r.status)
                except urllib.error.HTTPError as exc:
                    hits.append(exc.code)

        thread = threading.Thread(target=browser)
        thread.start()
        landed = listener.wait(listener.redirect_uri, timeout=10)
        thread.join(10)
        assert landed == f"http://127.0.0.1:{listener.port}/callback?code=abc&state=s"
        assert hits == [404, 200]
        assert listener.wait(listener.redirect_uri, timeout=0.6) is None
    finally:
        listener.close()


def test_the_paste_waiter_reads_hidden_input_and_treats_blank_as_nothing() -> None:
    prompts: list[str] = []
    answers = iter(["  http://127.0.0.1:1/callback?code=x  ", "   "])

    def ask(text: str) -> str:
        prompts.append(text)
        return next(answers)

    wait = smoke.paste_waiter(ask)
    assert wait("http://127.0.0.1:1/callback") == "http://127.0.0.1:1/callback?code=x"
    assert wait("http://127.0.0.1:1/callback") is None
    assert "60 seconds" in prompts[0] and "hidden" in prompts[0]


def test_paste_mode_uses_the_hidden_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLEM()
    out = io.StringIO()
    monkeypatch.setattr(smoke.getpass, "getpass",
                        lambda _prompt: fake.approve(_authorize_urls(out)[-1]))
    client = httpx2.Client(transport=httpx2.MockTransport(fake.handle))
    code = smoke.main(["--base", BASE, "--paste", "--skip-revoke-round"], out=out, client=client)
    assert code == 0, out.getvalue()
    _assert_no_secret(fake, out.getvalue())


def test_listener_mode_waits_on_the_loopback_and_releases_the_port(
        monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLEM()
    out = io.StringIO()
    closed: list[bool] = []

    class _Listener:
        def __init__(self, port: int) -> None:
            self.redirect_uri = "http://127.0.0.1:5555/callback"

        def wait(self, redirect_uri: str, timeout: float) -> Optional[str]:
            assert timeout == 5.0
            return fake.approve(_authorize_urls(out)[-1])

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(smoke, "LoopbackListener", _Listener)
    client = httpx2.Client(transport=httpx2.MockTransport(fake.handle))
    code = smoke.main(["--base", BASE, "--timeout", "5", "--skip-revoke-round"], out=out,
                      client=client)
    assert code == 0, out.getvalue()
    assert closed == [True]
