"""`GET`/`POST /api/oauth/consent`: what the consent page shows, and the user's decision (#2692).

Both need a signed-in HUMAN session of scope `full`: no machine, extension, enroll, recovery or MCP
session gets through, whatever the role surfaces say. Both also need the `lem_oauth_txn` cookie the
authorize step set in THIS browser, so a handle copied into another browser is refused.

Approving is a mint under owner ruling O3, cheapest check first and nothing consumed before step-up
passes: the request is pending, both flags are on for the user, the kill switch, a strong factor,
step-up, the shared mint bucket, then ONE transaction (supersede, cap, grant, code). Denying needs no
step-up. The code goes back in `redirect_to`, which the SPA follows only after checking it starts
with the registered redirect.

What the page shows about the destination comes from the redirect alone (`KNOWN_DESTINATIONS`),
never from the client-chosen name, and never claims "verified": anyone can start a flow in their own
ChatGPT or Claude account and send the link to someone else (the residual risk, `docs/mcp-server.md`).
"""

import secrets
from datetime import datetime, timezone
from hmac import compare_digest
from typing import Any, Literal, Optional

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from cqc_lem.api.mcp.limits import claim_mint
from cqc_lem.api.models import SessionTokenField
from cqc_lem.api.oauth.common import (
    FRAME_HEADERS,
    TXN_COOKIE,
    TXN_COOKIE_PATH,
    Kill,
    kill_state_sync,
    preamble_sync,
    router,
)
from cqc_lem.api.oauth.validation import (
    DEFAULT_TTL_DAYS,
    TTL_OPTIONS_DAYS,
    append_query,
    client_kind,
    destination_brand,
    name_mismatch,
    redirect_host,
)
from cqc_lem.utilities.auth_factors import has_strong_factor
from cqc_lem.utilities.crypto import hash_session_token
from cqc_lem.utilities.db import (
    OAUTH_GRANT_CAP,
    SESSION_SCOPE_FULL,
    SESSION_SCOPE_MCP,
    SESSION_SCOPE_MCP_OUTREACH,
    AuthAuditEvent,
    OAuthGrantCapReached,
    OAuthStoreUnavailable,
    approve_authorization_request,
    deny_authorization_request,
    get_authorization_request,
    get_user_email,
    list_live_grants,
    record_auth_event,
)
from cqc_lem.utilities.flags import MCP_OAUTH, MCP_SERVER, flag_enabled
from cqc_lem.utilities.logger import log_debug, log_info
from cqc_lem.utilities.observability import track_mcp_oauth

HANDLE_MAX = 128


class OAuthConsentDecision(BaseModel):
    """Body of `POST /api/oauth/consent`."""

    session_token: SessionTokenField = None
    request: str = Field(min_length=16, max_length=HANDLE_MAX)
    decision: Literal["approve", "deny"]
    outreach: bool = False
    ttl_days: Literal[7, 30, 90] = DEFAULT_TTL_DAYS


def _refuse(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message, **extra},
                         headers=dict(FRAME_HEADERS))


def _require_full_session() -> None:
    """403 unless THIS request resolved a `full` human session (the resolver stamped its scope)."""
    if _main._request_session_scope.get() != SESSION_SCOPE_FULL:
        raise _refuse(403, "session_scope_forbidden", "Connecting an app needs your own sign-in.")


def _load_request(handle: str, http_request: Request) -> dict:
    """The pending request behind a handle, bound to this browser by the txn cookie."""
    try:
        row = get_authorization_request(hash_session_token(handle))
    except OAuthStoreUnavailable:
        raise _refuse(503, "mcp_unavailable", "Could not read this request. Try again.")
    if not row:
        raise _refuse(404, "not_found", "This connection request does not exist.")
    cookie = (http_request.cookies.get(TXN_COOKIE) or "") if http_request is not None else ""
    if not cookie or not compare_digest(hash_session_token(cookie) or "", row["txn_hash"] or ""):
        raise _refuse(403, "consent_browser_mismatch",
                      "Start again from the app, in this browser.")
    if row["status"] != "pending":
        raise _refuse(409, "already_decided", "This request was already answered.")
    expires = row.get("expires_at")
    if isinstance(expires, datetime) and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if not isinstance(expires, datetime) or expires <= datetime.now(timezone.utc):
        raise _refuse(410, "expired", "This request expired. Start again from the app.")
    return row


def _mask_email(email: Optional[str]) -> Optional[str]:
    if not email or "@" not in email:
        return None
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def _grant_view(grant: dict) -> dict:
    return {"grant_id": grant["grant_id"], "client_name": grant.get("client_name"),
            "redirect_host": redirect_host(grant.get("redirect_uri") or ""),
            "destination_brand": destination_brand(grant.get("redirect_uri") or ""),
            "created_at": _main._utc_iso(grant.get("created_at")),
            "last_used_at": _main._utc_iso(grant.get("last_used_at"))}


def _user_enabled(user_id: int) -> bool:
    return flag_enabled(MCP_OAUTH, user_id) and flag_enabled(MCP_SERVER, user_id)


def _flag_or_404() -> str:
    iss, refusal = preamble_sync()
    if refusal is not None:
        raise HTTPException(status_code=refusal.status_code,
                            detail="Not Found" if refusal.status_code == 404 else
                            "The authorization server is unavailable.")
    return iss


@router.get("/consent", responses={
    200: {"description": "What the consent page shows for this request"},
    401: {"description": "Invalid or expired session"},
    403: {"description": "Not a full human session, or another browser started this request"},
    404: {"description": "No such request, or the authorization server is not enabled"},
    409: {"description": "Already decided"},
    410: {"description": "Expired"},
})
def oauth_consent_info(handle: str = Query(alias="request", min_length=16, max_length=HANDLE_MAX),
                       session_token: SessionTokenField = None,
                       http_request: Request = None) -> JSONResponse:  # type: ignore[assignment]
    """The consent page's read: the client, where the code goes, the account, and the choices."""
    _flag_or_404()
    user_id = _main.get_session_user_id(session_token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    _require_full_session()
    row = _load_request(handle, http_request)
    try:
        live = list_live_grants(user_id)
    except OAuthStoreUnavailable:
        raise _refuse(503, "mcp_unavailable", "Could not read your connected apps. Try again.")
    uri = row["redirect_uri"]
    brand = destination_brand(uri)
    # Approving revokes every live grant for the same client OR the same exact redirect, so those
    # do not count toward the cap the approval would hit.
    replaced = [g for g in live if g["client_id"] == row["client_id"] or g["redirect_uri"] == uri]
    superseded = replaced[0] if replaced else None
    at_cap = len(live) - len(replaced) >= OAUTH_GRANT_CAP
    requested = (row.get("requested_scope") or "").split()
    body = {
        "client_name": row.get("client_name"),
        "client_id": row["client_id"],
        "redirect_uri": uri,
        "redirect_host": redirect_host(uri),
        "destination_brand": brand,
        "name_mismatch": name_mismatch(row.get("client_name"), brand),
        "client_registered_at": _main._utc_iso(row.get("client_registered_at")),
        "outreach_requested": SESSION_SCOPE_MCP_OUTREACH in requested,
        "ttl_options": list(TTL_OPTIONS_DAYS),
        "default_ttl": DEFAULT_TTL_DAYS,
        "account": {"display_name": None,
                    "email_masked": _mask_email(get_user_email(user_id))},
        "has_strong_factor": bool(has_strong_factor(user_id)),
        "enabled": bool(_user_enabled(user_id)),
        "superseded_grant": ({"grant_id": superseded["grant_id"],
                              "created_at": _main._utc_iso(superseded.get("created_at")),
                              "client_name": superseded.get("client_name")}
                             if superseded else None),
        "at_grant_cap": at_cap,
        "live_grants": [_grant_view(g) for g in live] if at_cap else None,
    }
    track_mcp_oauth("consent", "shown", client_kind(uri), user_id=user_id)
    return JSONResponse(content={"status_code": 200, "detail": body}, headers=dict(FRAME_HEADERS))


def _clear_txn(response: JSONResponse) -> JSONResponse:
    response.delete_cookie(TXN_COOKIE, path=TXN_COOKIE_PATH, secure=True, httponly=True,
                           samesite="lax")
    return response


def _require_mint(user_id: int, session_token: Optional[str], http_request: Optional[Request]) -> None:
    """Strong factor, then step-up, then the mint bucket shared with PATs (owner ruling O3)."""
    if not has_strong_factor(user_id):
        raise _refuse(403, "mcp_needs_strong_factor",
                      "Add a passkey or an authenticator app before connecting an app.")
    from cqc_lem.api.routers.user import _require_step_up  # deferred: routers.user imports main
    _require_step_up(user_id, session_token, "authorize_mcp_oauth", http_request=http_request)
    if not claim_mint(user_id):
        raise HTTPException(status_code=429, headers={"Retry-After": "3600"}, detail={
            "code": "mcp_mint_rate_limited",
            "message": "Too many agent connections created in the last hour. Try again later.",
        })


@router.post("/consent", responses={
    200: {"description": "`redirect_to`: where the browser goes next"},
    401: {"description": "Invalid or expired session"},
    403: {"description": "Not a full session, wrong browser, disabled, no strong factor or step-up"},
    404: {"description": "No such request, or the authorization server is not enabled"},
    409: {"description": "Already decided, or at the connected-app limit (`live_grants`)"},
    410: {"description": "Expired"},
    429: {"description": "Too many connections this hour"},
    503: {"description": "Unavailable, or switched off by the operator"},
})
def oauth_consent_decide(request: OAuthConsentDecision,
                         http_request: Request = None) -> JSONResponse:  # type: ignore[assignment]
    """Approve or deny a pending request. Approve is a mint: strong factor, step-up, email."""
    iss = _flag_or_404()
    user_id = _main.get_session_user_id(request.session_token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    _require_full_session()
    row = _load_request(request.request, http_request)
    if row.get("client_disabled"):
        raise _refuse(409, "already_decided", "This app can no longer be connected.")
    uri, kind = row["redirect_uri"], client_kind(row["redirect_uri"])
    handle_hash = hash_session_token(request.request)

    if request.decision == "deny":
        try:
            denied = deny_authorization_request(handle_hash, user_id)
        except OAuthStoreUnavailable:
            raise _refuse(503, "mcp_unavailable", "Could not record that. Try again.")
        if not denied:
            raise _refuse(409, "already_decided", "This request was already answered.")
        record_auth_event(AuthAuditEvent.MCP_OAUTH_DENIED, user_id=user_id,
                          ip=_main._client_ip(http_request),
                          user_agent=_main._user_agent(http_request),
                          details={"client_id": row["client_id"],
                                   "redirect_host": redirect_host(uri)})
        track_mcp_oauth("consent", "denied", kind, user_id=user_id)
        target = append_query(uri, {"error": "access_denied", "state": row.get("state"), "iss": iss})
        return _clear_txn(JSONResponse(content={"status_code": 200,
                                                "detail": {"redirect_to": target}}))

    if not _user_enabled(user_id):
        raise _refuse(403, "mcp_disabled", "Connecting apps is not enabled for this account yet.")
    kill = kill_state_sync()
    if kill is Kill.ON:
        raise _refuse(503, "mcp_disabled_by_operator", "The LEM MCP server is switched off.")
    if kill is Kill.UNREADABLE:
        raise _refuse(503, "mcp_unavailable", "The LEM MCP server is unavailable. Try again.")
    _require_mint(user_id, request.session_token, http_request)

    scope = SESSION_SCOPE_MCP_OUTREACH if request.outreach else SESSION_SCOPE_MCP
    brand = destination_brand(uri)
    code = secrets.token_urlsafe(32)
    try:
        approved = approve_authorization_request(
            handle_hash, user_id, scope, request.ttl_days, hash_session_token(code),
            {"destination": brand or "unknown", "redirect_host": redirect_host(uri)})
    except OAuthGrantCapReached as cap:
        raise _refuse(409, "mcp_oauth_grant_limit",
                      f"You already have {OAUTH_GRANT_CAP} connected apps. Revoke one first.",
                      live_grants=[_grant_view(g) for g in cap.live_grants])
    except OAuthStoreUnavailable:
        raise _refuse(503, "mcp_unavailable", "Could not connect the app. Try again.")
    if approved is None:
        raise _refuse(409, "already_decided", "This request was already answered.")

    from cqc_lem.api.mcp.notify import notify_token_event
    notify_token_event(user_id, "connected", label=brand or "An unverified app", scope=scope)
    log_info("MCP OAuth grant created", user_id=user_id, grant_id=approved.grant_id, scope=scope,
             ttl_days=request.ttl_days, destination=brand or "unknown",
             superseded=len(approved.superseded_grant_ids))
    track_mcp_oauth("consent", "approved", kind, user_id=user_id)
    target = append_query(approved.redirect_uri, {"code": code, "state": approved.state, "iss": iss})
    log_debug("MCP OAuth consent answered", user_id=user_id)
    return _clear_txn(JSONResponse(content={"status_code": 200, "detail": {"redirect_to": target}}))


from cqc_lem.api import main as _main  # noqa: E402  — last; main imports this package
