"""`GET /api/oauth/authorize`: validate, store a pending request, hand the browser to consent (#2692).

Phase A never redirects to the client: until the client exists and the `redirect_uri` is a
byte-exact registered entry, an error goes to OUR error page, so this endpoint can never be an open
redirect. Phase B errors redirect to the client with `error`, `state` and, always, the RFC 9207
`iss`. Then a pending request is stored (10 minutes), a `lem_oauth_txn` cookie binds it to THIS
browser, and the browser goes to the SPA's consent page with a one-time handle.

The handle and `state` reach the access log (nginx, uvicorn); that is accepted, because neither is
usable without the txn cookie, a signed-in session and step-up. Neither is ever written to our logs.
"""

import secrets
from typing import Optional
from urllib.parse import quote

from fastapi.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cqc_lem.api.mcp.limits import LimitsUnavailable, consume_oauth_bucket
from cqc_lem.api.oauth.common import (
    FRAME_HEADERS,
    TXN_COOKIE,
    TXN_COOKIE_PATH,
    Kill,
    client_ip,
    kill_state,
    preamble,
    router,
)
from cqc_lem.api.oauth.validation import (
    CODE_CHALLENGE_RE,
    STATE_MAX,
    append_query,
    canonical_resource,
    client_kind,
    normalise_resource,
    redirect_registered,
    requested_scopes,
)
from cqc_lem.utilities.crypto import hash_session_token
from cqc_lem.utilities.db import (
    OAUTH_REQUEST_TTL_SECONDS,
    OAuthStoreUnavailable,
    create_authorization_request,
    get_oauth_client,
)
from cqc_lem.utilities.logger import log_debug
from cqc_lem.utilities.observability import track_mcp_oauth

AUTHORIZE_PER_IP_PER_MIN = 60
CONSENT_PAGE = "/oauth/consent"
ERROR_PAGE = "/oauth/error"

_PARAMS = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method",
           "resource", "scope", "state")


def _redirect(location: str) -> RedirectResponse:
    return RedirectResponse(location, status_code=302, headers=dict(FRAME_HEADERS))


def error_page(reason: str) -> RedirectResponse:
    """Phase A: our own error page, never the client's redirect."""
    return _redirect(f"{ERROR_PAGE}?reason={quote(reason)}")


def _client_error(redirect_uri: str, error: str, state: Optional[str], iss: str) -> RedirectResponse:
    """Phase B: back to the validated client redirect, `iss` always present."""
    descriptions = {"invalid_request": "The authorization request is malformed.",
                    "unsupported_response_type": "Only response_type=code is supported.",
                    "invalid_target": "The requested resource is not served here.",
                    "temporarily_unavailable": "The server is unavailable right now."}
    return _redirect(append_query(redirect_uri, {"error": error,
                                                 "error_description": descriptions.get(error),
                                                 "state": state, "iss": iss}))


@router.get("/authorize", include_in_schema=False)
async def oauth_authorize(request: Request) -> Response:
    """Validate an authorization request and send the browser to the consent page."""
    iss, refusal = await preamble()
    if refusal is not None:
        return refusal
    try:
        if not await run_in_threadpool(consume_oauth_bucket, "authorize_ip", client_ip(request),
                                       AUTHORIZE_PER_IP_PER_MIN, 60):
            log_debug("MCP OAuth authorize refused: rate limited")
            return error_page("rate_limited")
    except LimitsUnavailable:
        return error_page("temporarily_unavailable")

    items = request.query_params.multi_items()
    names = [k for k, _ in items if k in _PARAMS]
    if len(names) != len(set(names)):
        return error_page("invalid_request")
    params = dict(items)
    try:
        client = await run_in_threadpool(get_oauth_client, params.get("client_id") or "")
    except OAuthStoreUnavailable:
        return error_page("temporarily_unavailable")
    if not client:
        log_debug("MCP OAuth authorize refused: unknown client")
        return error_page("unknown_client")
    redirect_uri = params.get("redirect_uri")
    if not redirect_uri or not redirect_registered(client["redirect_uris"], redirect_uri):
        log_debug("MCP OAuth authorize refused: redirect mismatch")
        return error_page("redirect_mismatch")

    state = params.get("state")
    if state is not None and len(state) > STATE_MAX:
        # The oversized state is not echoed back: a client sending one gets no state at all.
        return _client_error(redirect_uri, "invalid_request", None, iss)
    if params.get("response_type") != "code":
        return _client_error(redirect_uri, "unsupported_response_type", state, iss)
    challenge = params.get("code_challenge") or ""
    if not CODE_CHALLENGE_RE.fullmatch(challenge):
        return _client_error(redirect_uri, "invalid_request", state, iss)
    if params.get("code_challenge_method") != "S256":
        return _client_error(redirect_uri, "invalid_request", state, iss)
    resource = params.get("resource")
    if resource is not None and normalise_resource(resource) != canonical_resource(iss):
        return _client_error(redirect_uri, "invalid_target", state, iss)
    scopes, _outreach = requested_scopes(params.get("scope"))
    if await kill_state() is not Kill.OFF:
        return _client_error(redirect_uri, "temporarily_unavailable", state, iss)

    handle = secrets.token_urlsafe(32)
    txn = secrets.token_urlsafe(32)
    try:
        await run_in_threadpool(
            create_authorization_request, hash_session_token(handle), hash_session_token(txn),
            client["client_id"], redirect_uri, state, challenge, canonical_resource(iss),
            " ".join(scopes))
    except OAuthStoreUnavailable:
        return _client_error(redirect_uri, "temporarily_unavailable", state, iss)
    track_mcp_oauth("authorize", "ok", client_kind(redirect_uri))
    response = _redirect(f"{CONSENT_PAGE}?request={quote(handle)}")
    response.set_cookie(TXN_COOKIE, txn, max_age=OAUTH_REQUEST_TTL_SECONDS, path=TXN_COOKIE_PATH,
                        secure=True, httponly=True, samesite="lax")
    return response
