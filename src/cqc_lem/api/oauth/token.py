"""`POST /api/oauth/token`: the code and refresh grants, for public clients only (#2692).

Form-encoded, at most 16 KB, no duplicate parameters. A credential in the QUERY string is refused,
and a refresh token there is revoked with its grant: a URL ends up in logs. Public clients
authenticate by `client_id` alone; any non-empty secret is `invalid_client`, but HTTP Basic with an
EMPTY secret and a matching id is accepted, because some public clients send exactly that.

Unknown, expired or used credentials log at DEBUG: they are the normal life of a token. Reuse
of a consumed code, and refresh reuse outside the lost-response window, are WARNINGs.
"""

import base64
import binascii
from typing import Optional
from urllib.parse import parse_qsl, unquote

from fastapi.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from cqc_lem.api.mcp.limits import (
    LimitsUnavailable,
    consume_oauth_bucket,
    oauth_failures_exceeded,
    record_oauth_failure,
)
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
    CODE_VERIFIER_RE,
    client_kind,
    destination_brand,
    resource_ok,
    s256,
)
from cqc_lem.api.spa_assets import NO_STORE_CACHE_CONTROL
from cqc_lem.utilities.crypto import hash_session_token
from cqc_lem.utilities.db import (
    OAuthStoreUnavailable,
    TokenOutcome,
    exchange_authorization_code,
    get_oauth_client,
    revoke_grant_by_token,
    rotate_refresh_token,
)
from cqc_lem.utilities.logger import log_debug, log_info, log_warning
from cqc_lem.utilities.observability import track_mcp_oauth

TOKEN_BODY_MAX = 16 * 1024
TOKEN_PER_CLIENT_PER_MIN = 60
TOKEN_PER_IP_PER_MIN = 300
TOKEN_FAILURES_PER_IP_PER_MIN = 30
_QUERY_SECRETS = ("code", "refresh_token", "code_verifier")
# Pinned in `log_escalation.BUILTIN_EXCLUDED_PREFIXES` would be wrong here: every one of these is a
# real alarm, so they keep escalating on repeat.
REFRESH_REUSE_LOG = "MCP OAuth refresh token reused: the grant was revoked"


class _ClientAuthError(Exception):
    """The client did not authenticate as a registered public client."""


def _token_response(outcome: TokenOutcome) -> JSONResponse:
    return JSONResponse(content={"access_token": outcome.access_token, "token_type": "Bearer",
                                 "expires_in": outcome.expires_in,
                                 "refresh_token": outcome.refresh_token, "scope": outcome.scope},
                        headers={"Cache-Control": NO_STORE_CACHE_CONTROL, "Pragma": "no-cache"})


def _parse_form(raw: bytes) -> Optional[dict[str, str]]:
    """`application/x-www-form-urlencoded` into a dict, or None when a parameter repeats."""
    try:
        pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=False)
    except (UnicodeDecodeError, ValueError):
        return None
    form: dict[str, str] = {}
    for key, value in pairs:
        if key in form:
            return None
        form[key] = value
    return form


def _basic_credentials(header: Optional[str]) -> Optional[tuple[str, str]]:
    """`(client_id, secret)` from an HTTP Basic header, or None when there is none."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise _ClientAuthError() from None
    user, sep, secret = decoded.partition(":")
    if not sep:
        raise _ClientAuthError()
    return unquote(user), unquote(secret)


def _client_id(request: Request, form: dict[str, str]) -> str:
    """The authenticated public client's id. A non-empty secret anywhere is refused.

    Raises:
        _ClientAuthError: No id, conflicting ids, or a secret was presented.
    """
    basic = _basic_credentials(request.headers.get("authorization"))
    form_id = form.get("client_id") or None
    if form.get("client_secret"):
        raise _ClientAuthError()
    if basic is not None:
        basic_id, secret = basic
        if secret or not basic_id or (form_id is not None and form_id != basic_id):
            raise _ClientAuthError()
        return basic_id
    if not form_id:
        raise _ClientAuthError()
    return form_id


async def _fail(ip: Optional[str], status: int, error: str, description: Optional[str] = None,
                headers: Optional[dict[str, str]] = None) -> JSONResponse:
    await run_in_threadpool(record_oauth_failure, ip)
    return oauth_error(status, error, description, headers=headers)


async def _exposed_query_secret(request: Request) -> Optional[JSONResponse]:
    """A credential in the query string: refused, and a refresh token there revokes its grant."""
    query = request.query_params
    present = sorted(name for name in _QUERY_SECRETS if name in query)
    if not present:
        return None
    ip = client_ip(request)
    values = [value for value in query.getlist("refresh_token")[:2] if value]
    if values:
        # The same per-address limits as the body path, before any DB call. They fail OPEN here:
        # with Redis down, a leaked refresh token must still be revoked.
        try:
            limited = (not await run_in_threadpool(consume_oauth_bucket, "token_ip", ip,
                                                   TOKEN_PER_IP_PER_MIN, 60)
                       or await run_in_threadpool(oauth_failures_exceeded, ip,
                                                  TOKEN_FAILURES_PER_IP_PER_MIN))
        except LimitsUnavailable:
            limited = False
        if limited:
            log_debug("MCP OAuth token refused: rate limited (credential in query string)")
            return oauth_error(429, "temporarily_unavailable", "Too many requests.",
                               headers={"Retry-After": "60"})
    revoked = 0
    for value in values:
        try:
            if await run_in_threadpool(revoke_grant_by_token, None, value, "exposed"):
                revoked += 1
            else:
                await run_in_threadpool(record_oauth_failure, ip)
        except OAuthStoreUnavailable:
            # The store is down, so this token cannot be revoked now. The request is refused below
            # either way; the store outage is logged where it is raised.
            continue
    if revoked:
        log_warning("MCP OAuth token request refused: a refresh token in the query string was revoked",
                    params=present, revoked=revoked)
    else:
        log_debug("MCP OAuth token request refused: credential in query string", params=present)
    return oauth_error(400, "invalid_request", "Send credentials in the request body, never a URL.")


@router.post("/token", include_in_schema=False)
async def oauth_token(request: Request) -> JSONResponse:
    """Exchange an authorization code, or rotate a refresh token."""
    iss, refusal = await preamble()
    if refusal is not None:
        return refusal
    exposed = await _exposed_query_secret(request)
    if exposed is not None:
        return exposed
    if await kill_state() is not Kill.OFF:
        return oauth_error(503, "temporarily_unavailable", "The token endpoint is unavailable.")
    ip = client_ip(request)
    try:
        if (not await run_in_threadpool(consume_oauth_bucket, "token_ip", ip,
                                        TOKEN_PER_IP_PER_MIN, 60)
                or await run_in_threadpool(oauth_failures_exceeded, ip,
                                           TOKEN_FAILURES_PER_IP_PER_MIN)):
            log_debug("MCP OAuth token refused: rate limited")
            return oauth_error(429, "temporarily_unavailable", "Too many requests.",
                               headers={"Retry-After": "60"})
    except LimitsUnavailable:
        return oauth_error(503, "temporarily_unavailable", "The token endpoint is unavailable.")
    if media_type(request) != "application/x-www-form-urlencoded":
        return oauth_error(415, "invalid_request", "Use application/x-www-form-urlencoded.")
    try:
        raw = await read_body(request, TOKEN_BODY_MAX)
    except BodyTooLarge:
        return oauth_error(413, "invalid_request", "The request body is too large.")
    form = _parse_form(raw)
    if form is None:
        return await _fail(ip, 400, "invalid_request", "A parameter is repeated or malformed.")

    basic_used = (request.headers.get("authorization") or "").lower().startswith("basic ")
    try:
        client_id = _client_id(request, form)
        client = await run_in_threadpool(get_oauth_client, client_id)
    except _ClientAuthError:
        client = None
    except OAuthStoreUnavailable:
        return oauth_error(503, "temporarily_unavailable", "The token endpoint is unavailable.")
    if not client:
        log_debug("MCP OAuth token refused: client authentication failed")
        return await _fail(ip, 401, "invalid_client", "Client authentication failed.",
                           headers={"WWW-Authenticate": "Basic"} if basic_used else None)
    try:
        if not await run_in_threadpool(consume_oauth_bucket, "token_client", client_id,
                                       TOKEN_PER_CLIENT_PER_MIN, 60):
            return oauth_error(429, "temporarily_unavailable", "Too many requests.",
                               headers={"Retry-After": "60"})
    except LimitsUnavailable:
        return oauth_error(503, "temporarily_unavailable", "The token endpoint is unavailable.")

    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        return await _code_grant(form, client, iss, ip)
    if grant_type == "refresh_token":
        return await _refresh_grant(form, client, iss, ip)
    return await _fail(ip, 400, "unsupported_grant_type", "Use authorization_code or refresh_token.")


def _label(client: dict, redirect_uri: Optional[str]) -> str:
    return destination_brand(redirect_uri or "") or "Connected app"


async def _code_grant(form: dict[str, str], client: dict, iss: str,
                      ip: Optional[str]) -> JSONResponse:
    code, verifier = form.get("code") or "", form.get("code_verifier") or ""
    redirect_uri = form.get("redirect_uri") or ""
    kind = client_kind(redirect_uri)
    if not CODE_VERIFIER_RE.fullmatch(verifier) or not code or not redirect_uri:
        return await _fail(ip, 400, "invalid_request", "code, redirect_uri and code_verifier are required.")
    if not resource_ok(form.get("resource"), iss):
        return await _fail(ip, 400, "invalid_target", "The requested resource is not served here.")
    try:
        outcome = await run_in_threadpool(exchange_authorization_code, hash_session_token(code),
                                          client["client_id"], redirect_uri, s256(verifier),
                                          _label(client, redirect_uri))
    except OAuthStoreUnavailable:
        return oauth_error(503, "temporarily_unavailable", "The token endpoint is unavailable.")
    if outcome.outcome == "issued":
        track_mcp_oauth("token_code", "ok", kind, user_id=outcome.user_id)
        return _token_response(outcome)
    if outcome.outcome == "code_reused":
        log_warning("MCP OAuth authorization code reused: the grant was revoked",
                    user_id=outcome.user_id, grant_id=outcome.grant_id,
                    client_id=client["client_id"])
    else:
        log_debug("MCP OAuth code exchange refused", outcome=outcome.outcome)
    track_mcp_oauth("token_code", outcome.outcome, kind, user_id=outcome.user_id)
    return await _fail(ip, 400, "invalid_grant", "The authorization code is invalid or expired.")


async def _refresh_grant(form: dict[str, str], client: dict, iss: str,
                         ip: Optional[str]) -> JSONResponse:
    refresh = form.get("refresh_token") or ""
    kind = client_kind((client.get("redirect_uris") or [None])[0])
    if not refresh:
        return await _fail(ip, 400, "invalid_request", "refresh_token is required.")
    if not resource_ok(form.get("resource"), iss):
        return await _fail(ip, 400, "invalid_target", "The requested resource is not served here.")
    raw_scope = form.get("scope")
    requested = set(raw_scope.split()) if raw_scope is not None else None
    try:
        outcome = await run_in_threadpool(rotate_refresh_token, hash_session_token(refresh),
                                          client["client_id"], requested,
                                          _label(client, (client.get("redirect_uris") or [None])[0]))
    except OAuthStoreUnavailable:
        return oauth_error(503, "temporarily_unavailable", "The token endpoint is unavailable.")
    if outcome.outcome == "issued":
        track_mcp_oauth("token_refresh", "ok", kind, user_id=outcome.user_id)
        return _token_response(outcome)
    track_mcp_oauth("token_refresh", outcome.outcome, kind, user_id=outcome.user_id)
    if outcome.outcome == "invalid_scope":
        return await _fail(ip, 400, "invalid_scope", "The requested scope exceeds the grant.")
    if outcome.outcome == "refresh_reused":
        if outcome.within_grace:
            log_info("MCP OAuth refresh token presented twice within the grace window: grant revoked",
                     user_id=outcome.user_id, grant_id=outcome.grant_id)
        else:
            log_warning(REFRESH_REUSE_LOG, user_id=outcome.user_id, grant_id=outcome.grant_id,
                        client_id=client["client_id"])
            _notify_reuse(outcome.user_id)
    else:
        log_debug("MCP OAuth refresh refused", outcome=outcome.outcome)
    return await _fail(ip, 400, "invalid_grant", "The refresh token is invalid or expired.")


def _notify_reuse(user_id: Optional[int]) -> None:
    """Email the owner that a connected app's refresh token was replayed. Never raises."""
    if user_id is None:
        return
    from cqc_lem.api.mcp.notify import notify_token_event

    notify_token_event(int(user_id), "replayed", label="A connected app", scope=None)
