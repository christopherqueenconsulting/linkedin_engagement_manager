"""By-hand smoke test of the LEM MCP OAuth authorization server (#2692, OA4). Never run in CI.

It plays a public OAuth client against a deployed (or local) stack, exactly as ChatGPT or claude.ai
would, with a loopback redirect. A human approves on LEM's real consent page, with step-up: the
script takes no shortcut around consent and touches no database.

Flag ON (the default mode), in order:

1. Metadata: the RFC 9728 protected-resource document (both paths) and the RFC 8414
   authorization-server document. `issuer` must equal `--base`, every endpoint must sit under it,
   PKCE is S256 only, the only client auth method is `none`, `iss` is advertised, both documents
   advertise `["mcp"]` and are `no-store`. `openid-configuration` stays a JSON 404.
2. The 401 from `POST /api/mcp` without a bearer names the protected-resource document.
3. DCR: register a public client with a loopback redirect. A requested `client_secret_post` comes
   back as `none` and no secret is issued. A custom-scheme redirect is refused, and an authorize
   with an unregistered redirect goes to LEM's own error page, never to that redirect.
4. Approval 1: the script prints a PKCE S256 authorize URL. The operator opens it in a browser that
   is signed in to LEM and approves. The browser lands on the loopback listener, or with `--paste`
   the operator pastes the address it landed on (hidden input). `state` and `iss` are checked.
5. Code exchange: a wrong verifier is refused WITHOUT consuming the code, then the right one gets an
   access and a refresh token. `initialize`, `tools/list` and `lem_whoami` run with the access token.
6. Refresh rotation: a new pair, both different, and the new access token works.
7. Reuse revokes the family: the OLD refresh token is presented again (within seconds, so the server
   logs it at INFO and sends no email). Then the NEW refresh token is refused and both access tokens
   are 401.
8. Approval 2 (skip with `--skip-revoke-round`): a second approval, then `POST /api/oauth/revoke`
   with the refresh token. The access token is 401, the refresh token is refused, and a second
   revoke and an unknown token are both `200 {}`.

`--flag-off` instead checks that, with `mcp-oauth` OFF, every OAuth path is the identical JSON 404
and the MCP 401 challenge is the bare `Bearer`. Run it before turning the flag on and after a
rollback.

Usage (`docs/mcp-server.md` "OAuth runbook"):

    python scripts/mcp_oauth_smoke.py --base https://<host> --flag-off
    python scripts/mcp_oauth_smoke.py --base https://<host>            # browser on THIS machine
    python scripts/mcp_oauth_smoke.py --base https://<host> --paste    # browser elsewhere

Every approval files a real grant (and the "connected" email). The script revokes every grant it
makes. No token, code or verifier is ever printed; failure details carry status codes and OAuth
`error` values only. Exit codes: 0 every check passed, 1 a check failed, 2 bad usage or no approval.
"""

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import logging
import secrets
import sys
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Optional, Sequence, TextIO
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2

PR_PATH = "/.well-known/oauth-protected-resource"
PR_MCP_PATH = PR_PATH + "/api/mcp"
AS_PATH = "/.well-known/oauth-authorization-server"
OPENID_PATH = "/.well-known/openid-configuration"
MCP_PATH = "/api/mcp"
CALLBACK_PATH = "/callback"
CLIENT_NAME = "OAuth smoke test"
FLAG_OFF_BODY = {"status_code": 404, "detail": "Not Found"}

_ACCEPT = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
_FORM = {"Content-Type": "application/x-www-form-urlencoded"}
_CLOSE_PAGE = (b"<!doctype html><meta charset=utf-8><title>LEM OAuth smoke</title>"
               b"<p>The smoke test has the response. You can close this tab.</p>")

# Waits for the browser's redirect and returns the URL it landed on (None when nothing came).
Waiter = Callable[[str], Optional[str]]


@dataclass
class Tokens:
    """One token response. Never printed: `__repr__` names no value."""

    access: str
    refresh: str
    scope: str
    expires_in: int

    def __repr__(self) -> str:
        """A token-free representation, so a stray `print` or traceback leaks nothing."""
        return f"Tokens(scope={self.scope!r}, expires_in={self.expires_in})"


def pkce_pair() -> tuple[str, str]:
    """A fresh RFC 7636 verifier (64 characters) and its S256 challenge (43 characters)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _error_of(resp: httpx2.Response) -> str:
    """The response's OAuth `error` (or MCP `reason`), never anything else from its body."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    return str(body.get("error") or body.get("reason") or "")[:60]


def _status(resp: httpx2.Response) -> str:
    error = _error_of(resp)
    return f"HTTP {resp.status_code}" + (f" {error}" if error else "")


class OAuthSmoke:
    """One run: the HTTP client, the base URL, the running tally and the output stream."""

    def __init__(self, base: str, out: TextIO, client: Optional[httpx2.Client] = None) -> None:
        """Prepare a run against `base`.

        Args:
            base: The deployment's origin, e.g. `https://lem.example.com`. It must equal the issuer.
            out: Where each check's line is written.
            client: An HTTP client to use instead of a fresh one (tests pass a mock transport).
        """
        self.base = base.rstrip("/")
        self.out = out
        self.client = client or httpx2.Client(timeout=30, follow_redirects=False)
        self.failures = 0
        self.endpoints: dict[str, str] = {}
        self._ids = 0

    def check(self, ok: bool, label: str, detail: str = "") -> bool:
        """Record one check and write its line. `detail` must never carry a credential."""
        if not ok:
            self.failures += 1
        self.out.write(f"[{'PASS' if ok else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}\n")
        return ok

    def note(self, line: str) -> None:
        """Write an informational line."""
        self.out.write(f"       {line}\n")

    def url(self, path: str) -> str:
        """An absolute URL on the base."""
        return self.base + path

    def endpoint(self, name: str, fallback: str) -> str:
        """An endpoint from the authorization-server document, or the documented default path."""
        return self.endpoints.get(name) or self.url(fallback)

    def rpc(self, token: Optional[str], method: str,
            params: Optional[dict] = None) -> httpx2.Response:
        """POST one JSON-RPC message to the MCP endpoint."""
        self._ids += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._ids, "method": method}
        if params is not None:
            body["params"] = params
        headers = dict(_ACCEPT)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post(self.url(MCP_PATH), content=json.dumps(body), headers=headers)

    def form(self, url: str, data: dict[str, str]) -> httpx2.Response:
        """POST a form-encoded body, the only shape the token and revoke endpoints accept."""
        return self.client.post(url, content=urlencode(data), headers=dict(_FORM))


def _json(resp: httpx2.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _no_store(resp: httpx2.Response) -> bool:
    return "no-store" in (resp.headers.get("cache-control") or "")


# --- flag OFF -------------------------------------------------------------------------------------


def run_flag_off_checks(smoke: OAuthSmoke) -> None:
    """With `mcp-oauth` OFF: every OAuth path is the identical JSON 404, and the 401 is bare."""
    probes = [("GET", PR_MCP_PATH), ("GET", PR_PATH), ("GET", AS_PATH), ("GET", OPENID_PATH),
              ("POST", "/api/oauth/register"), ("GET", "/api/oauth/authorize"),
              ("POST", "/api/oauth/token"), ("POST", "/api/oauth/revoke")]
    for method, path in probes:
        resp = smoke.client.request(method, smoke.url(path))
        smoke.check(resp.status_code == 404 and _json(resp) == FLAG_OFF_BODY and _no_store(resp),
                    f"flag off: {method} {path} is the JSON 404", _status(resp))
    resp = smoke.rpc(None, "tools/list")
    challenge = resp.headers.get("www-authenticate") or ""
    smoke.check(resp.status_code == 401 and challenge == "Bearer",
                "flag off: the MCP 401 challenge is the bare Bearer",
                f"HTTP {resp.status_code}, challenge {challenge[:60]!r}")


# --- flag ON: metadata and registration -----------------------------------------------------------


def run_metadata_checks(smoke: OAuthSmoke) -> bool:
    """Step 1-2. Returns False when the server is not serving OAuth at all (nothing else can run)."""
    resp = smoke.client.get(smoke.url(PR_MCP_PATH))
    doc = _json(resp)
    if not smoke.check(resp.status_code == 200, f"protected-resource metadata at {PR_MCP_PATH}",
                       _status(resp)):
        smoke.note("Is mcp-oauth on for `system`, and is --base the PUBLIC_BASE_URL?")
        return False
    smoke.check(doc.get("resource") == smoke.url(MCP_PATH), "  resource is <base>/api/mcp")
    smoke.check(doc.get("authorization_servers") == [smoke.base], "  authorization_servers is [<base>]")
    smoke.check(doc.get("scopes_supported") == ["mcp"], '  scopes_supported is ["mcp"]')
    smoke.check(doc.get("bearer_methods_supported") == ["header"], "  bearer in the header only")
    smoke.check(_no_store(resp), "  Cache-Control: no-store")
    root = smoke.client.get(smoke.url(PR_PATH))
    smoke.check(root.status_code == 200 and _json(root) == doc,
                f"the same document at {PR_PATH}", _status(root))

    resp = smoke.client.get(smoke.url(AS_PATH))
    doc = _json(resp)
    if not smoke.check(resp.status_code == 200, "authorization-server metadata", _status(resp)):
        return False
    smoke.check(doc.get("issuer") == smoke.base, "  issuer equals --base",
                "" if doc.get("issuer") == smoke.base else "the issuer is PUBLIC_BASE_URL; pass that")
    names = ("authorization_endpoint", "token_endpoint", "registration_endpoint",
             "revocation_endpoint")
    under = all(str(doc.get(n) or "").startswith(smoke.base + "/") for n in names)
    smoke.check(under, "  every endpoint is under the issuer")
    if under:
        smoke.endpoints = {n: str(doc[n]) for n in names}
    smoke.check(doc.get("code_challenge_methods_supported") == ["S256"], "  PKCE is S256 only")
    smoke.check(doc.get("token_endpoint_auth_methods_supported") == ["none"],
                "  public clients only (auth method none)")
    smoke.check(doc.get("authorization_response_iss_parameter_supported") is True,
                "  iss on every authorization response (RFC 9207)")
    smoke.check(doc.get("response_types_supported") == ["code"], "  response type code only")
    smoke.check(set(doc.get("grant_types_supported") or []) == {"authorization_code", "refresh_token"},
                "  code and refresh grants")
    smoke.check(doc.get("scopes_supported") == ["mcp"], "  scopes_supported is [\"mcp\"]")
    smoke.check(_no_store(resp), "  Cache-Control: no-store")

    resp = smoke.client.get(smoke.url(OPENID_PATH))
    smoke.check(resp.status_code == 404 and _json(resp) == FLAG_OFF_BODY,
                "openid-configuration is a JSON 404", _status(resp))

    resp = smoke.rpc(None, "tools/list")
    challenge = resp.headers.get("www-authenticate") or ""
    smoke.check(resp.status_code == 401 and f'resource_metadata="{smoke.url(PR_MCP_PATH)}"' in challenge,
                "the MCP 401 names the protected-resource document", f"HTTP {resp.status_code}")
    return True


def register_client(smoke: OAuthSmoke, redirect_uri: str) -> Optional[str]:
    """Step 3. Register the smoke client; returns its `client_id`, or None when it was refused."""
    register = smoke.endpoint("registration_endpoint", "/api/oauth/register")
    resp = smoke.client.post(register, content=json.dumps({
        "client_name": CLIENT_NAME, "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post"}), headers=dict(_ACCEPT))
    doc = _json(resp)
    client_id = doc.get("client_id")
    if not smoke.check(resp.status_code == 201 and isinstance(client_id, str) and bool(client_id),
                       "DCR registers a public client", _status(resp)):
        return None
    smoke.note(f"client_id: {client_id}")
    smoke.check(doc.get("token_endpoint_auth_method") == "none" and "client_secret" not in doc,
                "  a requested client_secret_post comes back as none, with no secret")
    smoke.check(doc.get("redirect_uris") == [redirect_uri], "  the loopback redirect is stored verbatim")

    bad = smoke.client.post(register, content=json.dumps({"redirect_uris": ["lem-smoke://callback"]}),
                            headers=dict(_ACCEPT))
    smoke.check(bad.status_code == 400 and _error_of(bad) == "invalid_redirect_uri",
                "a custom-scheme redirect is refused", _status(bad))

    elsewhere = "https://smoke.invalid/callback"
    _verifier, challenge = pkce_pair()
    resp = smoke.client.get(smoke.endpoint("authorization_endpoint", "/api/oauth/authorize"), params={
        "response_type": "code", "client_id": client_id, "redirect_uri": elsewhere,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    location = resp.headers.get("location") or ""
    smoke.check(resp.status_code == 302 and urlsplit(location).path == "/oauth/error"
                and "reason=redirect_mismatch" in location and not location.startswith(elsewhere),
                "an unregistered redirect goes to LEM's error page, never to the client",
                f"HTTP {resp.status_code}")
    return client_id


# --- flag ON: the browser round trip --------------------------------------------------------------


@dataclass
class Approval:
    """What one browser approval needs to be exchanged: the redirect and the PKCE verifier."""

    redirect_uri: str
    verifier: str
    code: str

    def __repr__(self) -> str:
        """A credential-free representation."""
        return f"Approval(redirect_uri={self.redirect_uri!r})"


def authorize_url(smoke: OAuthSmoke, client_id: str, redirect_uri: str, challenge: str,
                  state: str, scope: str) -> str:
    """The PKCE S256 authorization URL the operator opens. It carries no credential."""
    query = urlencode({"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
                       "code_challenge": challenge, "code_challenge_method": "S256",
                       "state": state, "resource": smoke.url(MCP_PATH), "scope": scope})
    return f"{smoke.endpoint('authorization_endpoint', '/api/oauth/authorize')}?{query}"


def approve(smoke: OAuthSmoke, client_id: str, redirect_uri: str, scope: str, wait: Waiter,
            round_name: str) -> Optional[Approval]:
    """Print the authorize URL, wait for the browser's redirect, and check `state` and `iss`."""
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    smoke.out.write(f"\n[ACTION] {round_name}: open this URL in a browser signed in to LEM, check "
                    "the consent page shows the redirect host 127.0.0.1, then approve:\n\n"
                    f"    {authorize_url(smoke, client_id, redirect_uri, challenge, state, scope)}\n\n")
    landed = wait(redirect_uri)
    if not smoke.check(bool(landed), f"{round_name}: the browser came back", "no redirect arrived"):
        return None
    parts = urlsplit(landed or "")
    query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    smoke.check(f"{parts.scheme}://{parts.netloc}{parts.path}" == redirect_uri,
                f"{round_name}: it returned to the registered redirect")
    if not smoke.check(hmac.compare_digest(query.get("state", ""), state),
                       f"{round_name}: state matches"):
        return None
    smoke.check(query.get("iss") == smoke.base, f"{round_name}: iss is the issuer (RFC 9207)")
    if "error" in query:
        smoke.check(False, f"{round_name}: approved", f"error={query['error'][:40]}")
        return None
    code = query.get("code") or ""
    if not smoke.check(bool(code), f"{round_name}: a code arrived"):
        return None
    return Approval(redirect_uri=redirect_uri, verifier=verifier, code=code)


def exchange(smoke: OAuthSmoke, client_id: str, approval: Approval,
             label: str) -> Optional[Tokens]:
    """Step 5: a wrong verifier first (must not consume the code), then the real exchange."""
    token_url = smoke.endpoint("token_endpoint", "/api/oauth/token")
    base_form = {"grant_type": "authorization_code", "code": approval.code,
                 "redirect_uri": approval.redirect_uri, "client_id": client_id,
                 "resource": smoke.url(MCP_PATH)}
    wrong, _ = pkce_pair()
    resp = smoke.form(token_url, {**base_form, "code_verifier": wrong})
    smoke.check(resp.status_code == 400 and _error_of(resp) == "invalid_grant",
                f"{label}: a wrong verifier is refused", _status(resp))
    resp = smoke.form(token_url, {**base_form, "code_verifier": approval.verifier})
    return _tokens(smoke, resp, f"{label}: the code exchanges after the failed try (not consumed)")


def _tokens(smoke: OAuthSmoke, resp: httpx2.Response, label: str) -> Optional[Tokens]:
    doc = _json(resp)
    ok = (resp.status_code == 200 and isinstance(doc.get("access_token"), str)
          and isinstance(doc.get("refresh_token"), str) and doc.get("token_type") == "Bearer")
    if not smoke.check(ok, label, _status(resp)):
        return None
    tokens = Tokens(access=doc["access_token"], refresh=doc["refresh_token"],
                    scope=str(doc.get("scope") or ""), expires_in=int(doc.get("expires_in") or 0))
    smoke.check(0 < tokens.expires_in <= 3600, "  the access token lasts at most an hour",
                f"expires_in {tokens.expires_in}")
    smoke.check(tokens.scope in ("mcp", "mcp mcp_outreach"), "  the scope is mcp or mcp+outreach",
                tokens.scope)
    smoke.check(_no_store(resp), "  Cache-Control: no-store")
    return tokens


def run_mcp_checks(smoke: OAuthSmoke, tokens: Tokens, label: str) -> None:
    """`initialize`, `tools/list` and `lem_whoami` with an OAuth access token."""
    resp = smoke.rpc(tokens.access, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "lem-mcp-oauth-smoke", "version": "1"}})
    info = (_json(resp).get("result") or {}).get("serverInfo") or {}
    smoke.check(resp.status_code == 200 and info.get("name") == "lem", f"{label}: initialize",
                _status(resp))
    resp = smoke.rpc(tokens.access, "tools/list")
    names = [t.get("name") for t in (_json(resp).get("result") or {}).get("tools") or []]
    smoke.check(resp.status_code == 200 and "lem_whoami" in names, f"{label}: tools/list",
                f"{len(names)} tools")
    resp = smoke.rpc(tokens.access, "tools/call", {"name": "lem_whoami", "arguments": {}})
    result = _json(resp).get("result") or {}
    who = result.get("structuredContent") or {}
    expected = "mcp_outreach" if "mcp_outreach" in tokens.scope.split() else "mcp"
    smoke.check(resp.status_code == 200 and not result.get("isError") and who.get("scope") == expected,
                f"{label}: lem_whoami answers with the granted scope", str(who.get("scope")))
    if who.get("account_name"):
        smoke.note(f"account: {who.get('account_name')}")


def _refused(smoke: OAuthSmoke, access: str) -> bool:
    resp = smoke.rpc(access, "tools/list")
    return resp.status_code == 401


def refresh(smoke: OAuthSmoke, client_id: str, refresh_token: str) -> httpx2.Response:
    """One refresh-grant request."""
    return smoke.form(smoke.endpoint("token_endpoint", "/api/oauth/token"), {
        "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id,
        "resource": smoke.url(MCP_PATH)})


def run_rotation_and_reuse(smoke: OAuthSmoke, client_id: str, first: Tokens) -> Optional[Tokens]:
    """Steps 6-7: rotation, then replaying the old refresh token revokes the whole family.

    Returns the rotated tokens (None when rotation failed), so the caller can clean up after a
    server that did NOT revoke the family.
    """
    rotated = _tokens(smoke, refresh(smoke, client_id, first.refresh), "refresh rotates the pair")
    if rotated is None:
        return None
    smoke.check(rotated.refresh != first.refresh and rotated.access != first.access,
                "  both tokens are new")
    smoke.check(rotated.scope == first.scope, "  the scope is the grant's", rotated.scope)
    run_mcp_checks(smoke, rotated, "rotated token")

    resp = refresh(smoke, client_id, first.refresh)
    smoke.check(resp.status_code == 400 and _error_of(resp) == "invalid_grant",
                "replaying the OLD refresh token is refused", _status(resp))
    resp = refresh(smoke, client_id, rotated.refresh)
    smoke.check(resp.status_code == 400 and _error_of(resp) == "invalid_grant",
                "the reuse revoked the family: the NEW refresh token is refused too", _status(resp))
    smoke.check(_refused(smoke, rotated.access) and _refused(smoke, first.access),
                "both access tokens of the revoked grant are 401")
    return rotated


def run_revocation(smoke: OAuthSmoke, client_id: str, tokens: Tokens) -> None:
    """Step 8: RFC 7009 revocation by refresh token cuts the access token and the refresh token."""
    revoke_url = smoke.endpoint("revocation_endpoint", "/api/oauth/revoke")
    resp = smoke.form(revoke_url, {"token": tokens.refresh, "token_type_hint": "refresh_token",
                                   "client_id": client_id})
    smoke.check(resp.status_code == 200 and _json(resp) == {}, "revoke answers 200 {}", _status(resp))
    smoke.check(_refused(smoke, tokens.access), "the revoked grant's access token is 401")
    resp = refresh(smoke, client_id, tokens.refresh)
    smoke.check(resp.status_code == 400 and _error_of(resp) == "invalid_grant",
                "the revoked refresh token is refused", _status(resp))
    resp = smoke.form(revoke_url, {"token": tokens.refresh, "client_id": client_id})
    smoke.check(resp.status_code == 200 and _json(resp) == {}, "a second revoke is a 200 no-op",
                _status(resp))
    resp = smoke.form(revoke_url, {"token": "lem_mcp_rt_" + secrets.token_hex(32)})
    smoke.check(resp.status_code == 200 and _json(resp) == {}, "an unknown token is a 200 no-op",
                _status(resp))


def revoke_quietly(smoke: OAuthSmoke, client_id: str, tokens: Optional[Tokens]) -> None:
    """Best-effort cleanup after a failed run, so the smoke never leaves a live grant behind."""
    if tokens is None:
        return
    try:
        smoke.form(smoke.endpoint("revocation_endpoint", "/api/oauth/revoke"),
                   {"token": tokens.refresh, "client_id": client_id})
    except httpx2.HTTPError:
        smoke.out.write("[ACTION] disconnect the smoke grant in LEM -> Agents -> Connected apps\n")


# --- waiting for the browser ----------------------------------------------------------------------


class LoopbackListener:
    """A one-shot HTTP listener on 127.0.0.1 that captures the redirect the browser lands on."""

    def __init__(self, port: int = 0) -> None:
        """Bind now, so the redirect URI (with its port) is known before registration.

        Args:
            port: The port to bind on 127.0.0.1; 0 picks a free one.
        """
        captured: list[str] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the stdlib's handler name
                if urlsplit(self.path).path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                captured.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(_CLOSE_PAGE)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                # The stdlib logs every request line, which here carries the code. Say nothing.
                return

        self._captured = captured
        self.server = HTTPServer(("127.0.0.1", port), _Handler)
        self.server.timeout = 0.5
        self.port = int(self.server.server_address[1])

    @property
    def redirect_uri(self) -> str:
        """The loopback redirect URI to register."""
        return f"http://127.0.0.1:{self.port}{CALLBACK_PATH}"

    def wait(self, redirect_uri: str, timeout: float = 600.0) -> Optional[str]:
        """Serve until one callback arrives or `timeout` passes; returns the full URL it carried."""
        start = len(self._captured)
        deadline = time.monotonic() + timeout
        while len(self._captured) == start and time.monotonic() < deadline:
            self.server.handle_request()
        if len(self._captured) == start:
            return None
        return f"http://127.0.0.1:{self.port}{self._captured[-1]}"

    def close(self) -> None:
        """Release the port."""
        self.server.server_close()


def paste_waiter(prompt: Optional[Callable[[str], str]] = None) -> Waiter:
    """A waiter that asks the operator to paste the address the browser landed on (hidden input)."""

    def wait(redirect_uri: str) -> Optional[str]:
        ask = prompt or getpass.getpass
        value = ask(f"Paste the full address the browser landed on ({redirect_uri}?code=...), "
                    "within 60 seconds of approving. Input is hidden: ")
        return value.strip() or None

    return wait


# --- main -----------------------------------------------------------------------------------------


def run_flag_on(smoke: OAuthSmoke, redirect_uri: str, wait: Waiter, scope: str,
                revoke_round: bool) -> int:
    """Every flag-on step. Returns the exit code."""
    if not run_metadata_checks(smoke):
        return _finish(smoke)
    client_id = register_client(smoke, redirect_uri)
    if client_id is None:
        return _finish(smoke)

    approval = approve(smoke, client_id, redirect_uri, scope, wait, "approval 1")
    if approval is None:
        smoke.out.write("No approval arrived; nothing after it can run.\n")
        _finish(smoke)
        return 2
    first = exchange(smoke, client_id, approval, "approval 1")
    if first is not None:
        run_mcp_checks(smoke, first, "access token")
        rotated = run_rotation_and_reuse(smoke, client_id, first)
        revoke_quietly(smoke, client_id, rotated or first)

    if revoke_round:
        approval = approve(smoke, client_id, redirect_uri, scope, wait, "approval 2")
        second = exchange(smoke, client_id, approval, "approval 2") if approval else None
        if second is not None:
            run_mcp_checks(smoke, second, "approval 2")
            run_revocation(smoke, client_id, second)
    else:
        smoke.out.write("[SKIP] revocation round (--skip-revoke-round)\n")
    return _finish(smoke)


def _finish(smoke: OAuthSmoke) -> int:
    smoke.out.write(f"{'OK' if smoke.failures == 0 else 'FAILED'}: {smoke.failures} failed check(s)\n")
    return 0 if smoke.failures == 0 else 1


def main(argv: Optional[Sequence[str]] = None, out: TextIO = sys.stdout,
         client: Optional[httpx2.Client] = None, waiter: Optional[Waiter] = None) -> int:
    """Run the OAuth smoke test.

    Args:
        argv: Arguments, defaulting to `sys.argv[1:]`.
        out: Where results are written.
        client: An HTTP client to use (tests pass a mock transport).
        waiter: Returns the URL the browser landed on, in place of the listener or the paste prompt
            (tests pass one that plays the consent page).

    Returns:
        The process exit code.
    """
    parser = argparse.ArgumentParser(description="Smoke-test the LEM MCP OAuth server by hand.")
    parser.add_argument("--base", required=True,
                        help="The deployment's origin; it must equal PUBLIC_BASE_URL (the issuer).")
    parser.add_argument("--flag-off", action="store_true",
                        help="Only check that every OAuth path is the flag-off 404.")
    parser.add_argument("--paste", action="store_true",
                        help="Do not listen on loopback: paste the address the browser landed on.")
    parser.add_argument("--port", type=int, default=0,
                        help="The loopback port for the redirect (default: a free one).")
    parser.add_argument("--scope", choices=("mcp", "mcp mcp_outreach"), default="mcp",
                        help="The scope to request. Outreach is granted only if you tick it.")
    parser.add_argument("--skip-revoke-round", action="store_true",
                        help="One approval only: skip the revocation round.")
    parser.add_argument("--timeout", type=float, default=600.0,
                        help="Seconds to wait for the browser on loopback (default 600).")
    args = parser.parse_args(argv)
    # The HTTP client logs request URLs at INFO. None carries a credential, but keep it quiet.
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)

    parts = urlsplit(args.base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.path.strip("/"):
        out.write("--base must be an origin such as https://lem.example.com (no path).\n")
        return 2
    if not 0 <= args.port <= 65535:
        out.write("--port must be between 0 and 65535.\n")
        return 2

    smoke = OAuthSmoke(args.base, out, client)
    if args.flag_off:
        run_flag_off_checks(smoke)
        return _finish(smoke)

    listener: Optional[LoopbackListener] = None
    if waiter is not None:
        redirect_uri = f"http://127.0.0.1:{args.port or 8765}{CALLBACK_PATH}"
        wait = waiter
    else:
        listener = LoopbackListener(args.port)
        redirect_uri = listener.redirect_uri
        if args.paste:
            # Bound only to reserve a free port number; nothing listens in paste mode.
            listener.close()
            listener = None
            wait = paste_waiter()
        else:
            bound = listener

            def wait(uri: str) -> Optional[str]:
                return bound.wait(uri, args.timeout)

    try:
        return run_flag_on(smoke, redirect_uri, wait, args.scope, not args.skip_revoke_round)
    finally:
        if listener is not None:
            listener.close()


if __name__ == "__main__":
    sys.exit(main())
