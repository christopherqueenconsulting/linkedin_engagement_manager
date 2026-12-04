"""`POST /api/oauth/register`: RFC 7591 dynamic client registration, public clients only (#2692).

No secret is ever issued. A requested secret auth method is REPLACED with `none` and echoed (RFC 7591
§2 lets the server substitute), because refusing it would fail a client that ignores our metadata
when substituting works. Logo, policy and similar URLs are dropped: no client URL is ever fetched.
"""

import json
from typing import Any
from urllib.parse import urlsplit

from fastapi.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from cqc_lem.api.mcp.limits import LimitsUnavailable, consume_oauth_bucket
from cqc_lem.api.oauth.common import (
    BodyTooLarge,
    Kill,
    client_ip,
    kill_state,
    media_type,
    oauth_error,
    preamble,
    read_body,
    router,
)
from cqc_lem.api.oauth.validation import (
    REDIRECT_URIS_MAX,
    client_kind,
    redirect_host,
    sanitise_client_name,
    valid_redirect_uri,
)
from cqc_lem.utilities.crypto import hash_client_ip
from cqc_lem.utilities.db import (
    OAuthClientCapReached,
    OAuthStoreUnavailable,
    register_oauth_client,
)
from cqc_lem.utilities.logger import log_debug, log_error, log_info
from cqc_lem.utilities.observability import track_mcp_oauth

REGISTER_BODY_MAX = 8 * 1024
# Per address only. There is deliberately NO global registration bucket: any fleet-wide refusal is a
# lever a handful of addresses can pull to shut every connector out for the window. Storage is
# bounded by `OAUTH_CLIENT_CAP`, which evicts never-granted clients older than an hour, so a flood
# can only refuse registrations by filling the cap inside one hour (`docs/mcp-server.md` "OAuth").
# Not lowered further: a connector platform registers from shared egress addresses.
REGISTER_PER_IP_PER_HOUR = 30
_HOUR = 3600
_ALLOWED_GRANTS = {"authorization_code", "refresh_token"}


def _invalid(error: str = "invalid_client_metadata") -> JSONResponse:
    description = ("A redirect URI is not acceptable." if error == "invalid_redirect_uri"
                   else "The client metadata is not acceptable.")
    return oauth_error(400, error, description)


def _validate(body: dict[str, Any], own_host: str) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Return `(clean_metadata, None)` or `(None, refusal)`. Descriptions never echo input."""
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= REDIRECT_URIS_MAX:
        return None, _invalid("invalid_redirect_uri")
    if not all(valid_redirect_uri(u, own_host) for u in uris):
        return None, _invalid("invalid_redirect_uri")
    grants = body.get("grant_types", ["authorization_code", "refresh_token"])
    if (not isinstance(grants, list) or not grants or not all(isinstance(g, str) for g in grants)
            or not set(grants) <= _ALLOWED_GRANTS or "authorization_code" not in grants):
        return None, _invalid()
    responses = body.get("response_types", ["code"])
    if responses != ["code"]:
        return None, _invalid()
    name, refused = sanitise_client_name(body.get("client_name"))
    if refused:
        return None, _invalid()
    requested = body.get("token_endpoint_auth_method")
    if requested is not None and not isinstance(requested, str):
        return None, _invalid()
    return {"redirect_uris": list(uris), "grant_types": sorted(set(grants), key=grants.index),
            "client_name": name, "auth_method_requested": requested or "none"}, None


@router.post("/register", include_in_schema=False)
async def oauth_register(request: Request) -> JSONResponse:
    """Register one public client. 201 with its `client_id`; never a secret."""
    iss, refusal = await preamble()
    if refusal is not None:
        return refusal
    if await kill_state() is not Kill.OFF:
        return oauth_error(503, "temporarily_unavailable", "Registration is unavailable.")
    ip = client_ip(request)
    try:
        allowed = await run_in_threadpool(consume_oauth_bucket, "register_ip", ip,
                                          REGISTER_PER_IP_PER_HOUR, _HOUR)
    except LimitsUnavailable:
        return oauth_error(503, "temporarily_unavailable", "Registration is unavailable.")
    if not allowed:
        log_debug("MCP OAuth registration refused: rate limited")
        return oauth_error(429, "temporarily_unavailable", "Too many registrations.",
                           headers={"Retry-After": "3600"})
    if media_type(request) != "application/json":
        return oauth_error(415, "invalid_client_metadata", "Content-Type must be application/json.")
    try:
        raw = await read_body(request, REGISTER_BODY_MAX)
    except BodyTooLarge:
        return oauth_error(413, "invalid_client_metadata", "The request body is too large.")
    try:
        body = json.loads(raw or b"null")
    except (ValueError, UnicodeDecodeError):
        body = None
    if not isinstance(body, dict):
        return _invalid()
    own_host = (urlsplit(iss).hostname or "").lower()
    clean, refusal = _validate(body, own_host)
    if refusal is not None:
        track_mcp_oauth("register", "invalid")
        return refusal
    try:
        stored = await run_in_threadpool(
            register_oauth_client, clean["client_name"], clean["redirect_uris"],
            clean["grant_types"], hash_client_ip(ip), request.headers.get("user-agent"))
    except OAuthClientCapReached:
        log_error("MCP OAuth registration refused: client cap reached, nothing to evict")
        return oauth_error(503, "temporarily_unavailable", "Registration is unavailable.")
    except OAuthStoreUnavailable:
        return oauth_error(503, "temporarily_unavailable", "Registration is unavailable.")
    requested = clean["auth_method_requested"]
    log_info("OAuth client registered", client_id=stored["client_id"],
             redirect_hosts=sorted({redirect_host(u) for u in clean["redirect_uris"]}),
             # The requested method is an enum-like string; cut it, it is client input.
             auth_method_requested=str(requested)[:32],
             fields=sorted(str(k)[:40] for k in body)[:20])
    track_mcp_oauth("register", "ok", client_kind(clean["redirect_uris"][0]))
    return JSONResponse(status_code=201, content={
        "client_id": stored["client_id"],
        "client_id_issued_at": stored["client_id_issued_at"],
        "client_name": clean["client_name"],
        "redirect_uris": clean["redirect_uris"],
        "grant_types": clean["grant_types"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    })
