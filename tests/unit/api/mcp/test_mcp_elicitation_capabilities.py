"""Elicitation capability spike on the stateless transport (#2928, phase 5 of #2923).

Three questions, one test group each, asserting what SDK 2.3.0 ACTUALLY does on
`POST /api/mcp` (`stateless_http=True, json_response=True`). A negative answer is asserted as a
negative: the pass or fail of these tests is not the finding, the asserted behaviour is. Every
request goes through the real gate, SDK server, `LemMCPServer` and `calls.call_tool`; only what a
test names is patched, and no production code changes.

1. What the handler can read on a stateless request: the protocol version and the client's
   declared elicitation capabilities (form and URL).
2. Whether an `MCPError(-32042)` reaches the client as a JSON-RPC error.
3. Whether a hand-built `InputRequiredResult` passes through `_handle_call_tool` unchanged.
"""

import dataclasses
import json
from contextlib import contextmanager
from typing import Any, Iterator, Optional
from unittest.mock import MagicMock, patch

import pytest
from mcp.shared.exceptions import MCPError, UrlElicitationRequiredError
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
    URL_ELICITATION_REQUIRED,
    CallToolResult,
    ClientCapabilities,
    ElicitationCapability,
    ElicitRequestURLParams,
    InputRequiredResult,
)

from cqc_lem.api.mcp import calls, tools as registry

from ._admitted import JSON_HEADERS, TOKEN, admitted

pytestmark = pytest.mark.unit

LEGACY = "2025-11-25"
MODERN = "2026-07-28"
_FORM_AND_URL = {"elicitation": {"form": {}, "url": {}}}


@pytest.fixture(autouse=True)
def enabled(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> None:
    """The rollout flag on (env fallback) and the in-memory Redis behind every limit."""
    monkeypatch.setenv("MCP_SERVER_ENABLED", "true")


@pytest.fixture
def mcp(resolver: MagicMock) -> Iterator[MagicMock]:
    """An admitted `mcp` token."""
    with admitted(resolver, "mcp") as inner:
        yield inner


def _post(client: Any, method: str, params: dict, *, version: Optional[str] = None,
          envelope: Optional[dict] = None, request_id: int = 1) -> Any:
    """POST one JSON-RPC request. `version` sets the header; `envelope` the 2026 `_meta` block."""
    headers = {**JSON_HEADERS, "Authorization": f"Bearer {TOKEN}"}
    params = dict(params)
    if version is not None:
        headers["MCP-Protocol-Version"] = version
    if envelope is not None:
        headers["Mcp-Method"] = method
        if "name" in params:
            headers["Mcp-Name"] = params["name"]
        params["_meta"] = {PROTOCOL_VERSION_META_KEY: version,
                           CLIENT_INFO_META_KEY: {"name": "spike", "version": "0"},
                           CLIENT_CAPABILITIES_META_KEY: envelope}
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return client.post("/api/mcp", content=json.dumps(body), headers=headers)


def _call_whoami(client: Any, **kw: Any) -> Any:
    return _post(client, "tools/call", {"name": "lem_whoami", "arguments": {}}, **kw)


@contextmanager
def _observe_session() -> Iterator[list[dict]]:
    """Record what `_handle_call_tool` can read from the SDK context, then answer as normal.

    `LemMCPServer._handle_call_tool` calls the module-level `_request(ctx)` first, so wrapping it
    sees the live `ServerRequestContext` without touching production code.
    """
    from cqc_lem.api.mcp import server as server_mod

    seen: list[dict] = []
    real = server_mod._request

    def spy(ctx: Any) -> Any:
        session = ctx.session
        probe = ClientCapabilities(elicitation=ElicitationCapability(form={}, url={}))
        seen.append({
            "ctx_protocol_version": ctx.protocol_version,
            "session_protocol_version": session.protocol_version,
            "client_capabilities": session.client_capabilities,
            "client_params": session.client_params,
            "supports_form_and_url": session.check_client_capability(probe),
            "can_send_request": session.can_send_request,
        })
        return real(ctx)

    with patch.object(server_mod, "_request", spy):
        yield seen


@pytest.fixture
def trivial_call() -> Iterator[None]:
    """`tools/call` answers a fixed result, so Q1 reads the SDK context without any DB read."""
    async def ok(request: Any, name: str, arguments: Any) -> CallToolResult:
        return CallToolResult(content=[], structured_content={"ok": True})

    with patch.object(calls, "call_tool", ok):
        yield


@pytest.mark.usefixtures("trivial_call")
class TestQ1WhatIsReadableOnAStatelessRequest:
    def test_legacy_client_version_comes_from_the_header_and_capabilities_are_unreadable(
            self, api_client: Any, mcp: MagicMock) -> None:
        with _observe_session() as seen:
            resp = _call_whoami(api_client, version=LEGACY)
        assert resp.status_code == 200 and "result" in resp.json()
        assert seen[0]["ctx_protocol_version"] == LEGACY
        assert seen[0]["client_capabilities"] is None
        assert seen[0]["supports_form_and_url"] is False
        assert seen[0]["can_send_request"] is False

    def test_legacy_initialize_capabilities_do_not_survive_to_the_next_request(
            self, api_client: Any, mcp: MagicMock) -> None:
        init = _post(api_client, "initialize", {
            "protocolVersion": LEGACY, "capabilities": _FORM_AND_URL,
            "clientInfo": {"name": "spike", "version": "0"}}, version=LEGACY)
        assert init.status_code == 200
        with _observe_session() as seen:
            resp = _call_whoami(api_client, version=LEGACY)
        assert resp.status_code == 200
        # The declaration went to a different request and a fresh connection never saw it.
        assert seen[0]["client_capabilities"] is None
        assert seen[0]["supports_form_and_url"] is False

    def test_no_version_header_reads_as_the_sdk_default(self, api_client: Any, mcp: MagicMock) -> None:
        from mcp.server.streamable_http_manager import DEFAULT_NEGOTIATED_VERSION

        with _observe_session() as seen:
            resp = _call_whoami(api_client)
        assert resp.status_code == 200
        assert seen[0]["ctx_protocol_version"] == DEFAULT_NEGOTIATED_VERSION
        assert seen[0]["client_capabilities"] is None

    def test_2026_envelope_carries_form_and_url_capabilities_per_request(
            self, api_client: Any, mcp: MagicMock) -> None:
        with _observe_session() as seen:
            resp = _call_whoami(api_client, version=MODERN, envelope=_FORM_AND_URL)
        assert resp.status_code == 200, resp.text
        assert seen[0]["ctx_protocol_version"] == MODERN
        caps = seen[0]["client_capabilities"]
        assert caps is not None and caps.elicitation is not None
        assert caps.elicitation.form is not None and caps.elicitation.url is not None
        assert seen[0]["supports_form_and_url"] is True
        # Readable, but still no server-to-client request: input must come back as a result.
        assert seen[0]["can_send_request"] is False

    def test_2026_envelope_without_url_capability_reads_as_form_only(
            self, api_client: Any, mcp: MagicMock) -> None:
        with _observe_session() as seen:
            resp = _call_whoami(api_client, version=MODERN, envelope={"elicitation": {"form": {}}})
        assert resp.status_code == 200, resp.text
        caps = seen[0]["client_capabilities"]
        assert caps.elicitation.form is not None and caps.elicitation.url is None
        # `check_capability` only tests that `elicitation` was declared at all: it cannot tell
        # form from URL, so Phases 6 and 7 must read `.form` / `.url` themselves.
        assert seen[0]["supports_form_and_url"] is True


def _url_error() -> UrlElicitationRequiredError:
    return UrlElicitationRequiredError([ElicitRequestURLParams(
        message="Confirm in LEM", url="https://example.test/review/1", elicitation_id="e-1")])


class TestQ2UrlElicitationError:
    def test_error_raised_in_the_handler_layer_reaches_the_client(
            self, api_client: Any, mcp: MagicMock) -> None:
        async def raising(request: Any, name: str, arguments: Any) -> CallToolResult:
            raise _url_error()

        with patch.object(calls, "call_tool", raising):
            resp = _call_whoami(api_client, version=LEGACY)
        body = resp.json()
        assert "error" in body, body
        assert body["error"]["code"] == URL_ELICITATION_REQUIRED
        assert body["error"]["data"]["elicitations"][0]["elicitationId"] == "e-1"

    def test_error_raised_inside_a_tool_is_swallowed_by_call_tool(
            self, api_client: Any, mcp: MagicMock) -> None:
        spec = registry.TOOLS_BY_NAME["lem_whoami"]

        async def run(loopback: Any, args: Any) -> Any:
            raise _url_error()

        swapped = {**registry.TOOLS_BY_NAME, "lem_whoami": dataclasses.replace(spec, run=run)}
        with patch.object(registry, "TOOLS_BY_NAME", swapped):
            resp = _call_whoami(api_client, version=LEGACY)
        body = resp.json()
        # No JSON-RPC error: `call_tool` catches everything and answers `upstream_error`.
        assert "error" not in body, body
        result = body["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["error"]["code"] == "upstream_error"
        assert str(URL_ELICITATION_REQUIRED) not in json.dumps(body)

    def test_a_non_elicitation_mcp_error_is_swallowed_the_same_way(
            self, api_client: Any, mcp: MagicMock) -> None:
        spec = registry.TOOLS_BY_NAME["lem_whoami"]

        async def run(loopback: Any, args: Any) -> Any:
            raise MCPError(code=-32001, message="x")

        swapped = {**registry.TOOLS_BY_NAME, "lem_whoami": dataclasses.replace(spec, run=run)}
        with patch.object(registry, "TOOLS_BY_NAME", swapped):
            body = _call_whoami(api_client, version=LEGACY).json()
        assert "error" not in body and body["result"]["isError"] is True


class TestQ3InputRequiredResult:
    @staticmethod
    def _input_required() -> InputRequiredResult:
        return InputRequiredResult(
            input_requests={"confirm": {
                "method": "elicitation/create",
                "params": {"mode": "form", "message": "Approve?",
                           "requestedSchema": {"type": "object", "properties": {
                               "ok": {"type": "boolean"}}}}}},
            request_state="opaque-state")

    def test_2026_client_receives_the_result_unchanged(self, api_client: Any, mcp: MagicMock) -> None:
        built = self._input_required()

        async def returning(request: Any, name: str, arguments: Any) -> InputRequiredResult:
            return built

        with patch.object(calls, "call_tool", returning):
            resp = _call_whoami(api_client, version=MODERN, envelope=_FORM_AND_URL)
        body = resp.json()
        assert "result" in body, body
        result = body["result"]
        assert result["resultType"] == "input_required"
        # The SDK seals `request_state` on the way out, so it is NOT byte-identical: the client
        # echoes the sealed value back and the SDK unseals it on the retry.
        assert result["requestState"] != "opaque-state"
        assert result["requestState"].startswith("v1.")
        assert set(result["inputRequests"]) == {"confirm"}
        assert result["inputRequests"]["confirm"]["method"] == "elicitation/create"
        assert "content" not in result and "isError" not in result

    def test_legacy_client_gets_a_result_it_cannot_act_on(self, api_client: Any, mcp: MagicMock) -> None:
        built = self._input_required()

        async def returning(request: Any, name: str, arguments: Any) -> InputRequiredResult:
            return built

        with patch.object(calls, "call_tool", returning):
            resp = _call_whoami(api_client, version=LEGACY)
        # `InputRequiredResult` is a 2026-07-28 shape: on a 2025-11-25 request the SDK refuses it.
        body = resp.json()
        assert body["error"]["code"] == -32603
        assert body["error"]["message"] == "Handler returned an invalid result"
