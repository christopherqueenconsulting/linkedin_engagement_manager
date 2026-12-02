"""`POST /api/oauth/revoke`: RFC 7009 token revocation (#2692).

Revocation is by possession, so `client_id` is optional: present, it must match the grant's client;
absent, the grant is revoked anyway. A PAT, another client's token or an unknown token changes
nothing. The answer is `200 {}` whatever happened, and it is NEVER blocked by the kill switch or by
Redis: stopping issue must not stop a user or a client from cutting access.
"""

from fastapi.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from cqc_lem.api.mcp.limits import LimitsUnavailable, consume_oauth_bucket
from cqc_lem.api.oauth.common import (
    BodyTooLarge,
    client_ip,
    media_type,
    oauth_error,
    preamble,
    read_body,
    router,
)
from cqc_lem.api.oauth.token import TOKEN_BODY_MAX, _basic_credentials, _ClientAuthError, _parse_form
from cqc_lem.utilities.db import OAuthStoreUnavailable, revoke_grant_by_token
from cqc_lem.utilities.logger import log_debug
from cqc_lem.utilities.observability import track_mcp_oauth

# Per address, so a token-guessing loop cannot hammer the grant table through revocation.
REVOKE_PER_IP_PER_MIN = 120


@router.post("/revoke", include_in_schema=False)
async def oauth_revoke(request: Request) -> JSONResponse:
    """Revoke the grant behind a refresh token or an OAuth access token."""
    _iss, refusal = await preamble()
    if refusal is not None:
        return refusal
    if media_type(request) != "application/x-www-form-urlencoded":
        return oauth_error(415, "invalid_request", "Use application/x-www-form-urlencoded.")
    try:
        form = _parse_form(await read_body(request, TOKEN_BODY_MAX))
    except BodyTooLarge:
        return oauth_error(413, "invalid_request", "The request body is too large.")
    if form is None:
        return oauth_error(400, "invalid_request", "A parameter is repeated or malformed.")
    try:
        basic = _basic_credentials(request.headers.get("authorization"))
    except _ClientAuthError:
        return oauth_error(401, "invalid_client", "Client authentication failed.")
    if form.get("client_secret") or (basic is not None and basic[1]):
        return oauth_error(401, "invalid_client", "Client authentication failed.")
    client_id = form.get("client_id") or (basic[0] if basic else None) or None
    token = form.get("token") or ""
    if not token:
        return oauth_error(400, "invalid_request", "token is required.")
    try:
        allowed = await run_in_threadpool(consume_oauth_bucket, "revoke_ip", client_ip(request),
                                          REVOKE_PER_IP_PER_MIN, 60)
    except LimitsUnavailable:
        # Redis never blocks revocation: with the limiter down, the revoke still runs.
        allowed = True
    if not allowed:
        log_debug("MCP OAuth revoke refused: rate limited")
        return oauth_error(429, "temporarily_unavailable", "Too many requests.",
                           headers={"Retry-After": "60"})
    try:
        revoked = await run_in_threadpool(revoke_grant_by_token, client_id, token, "client")
    except OAuthStoreUnavailable:
        return oauth_error(503, "temporarily_unavailable", "Revocation is unavailable right now.")
    if revoked:
        track_mcp_oauth("revoke", "ok", user_id=revoked.get("user_id"))
    else:
        log_debug("MCP OAuth revoke: nothing to revoke")
        track_mcp_oauth("revoke", "noop")
    return JSONResponse(content={})
