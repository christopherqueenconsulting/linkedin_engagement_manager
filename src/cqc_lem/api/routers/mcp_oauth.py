"""`/api/user/mcp-oauth`: the Agents tab's connected apps, and revoking one (#2692).

A connected app is an OAuth grant (`api/oauth/`). Listed and revocable with the `mcp-oauth` flag OFF
too, so a grant made before a rollback stays visible and can be cut. Only a human `full` session
reaches these routes; revoking is step-up gated and ownership-scoped (another account's grant id is a
404, indistinguishable from one that does not exist). A failed read is 503, never an empty list that
reads as "nothing is connected".
"""

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from cqc_lem.api.mcp.limits import read_grant_activity
from cqc_lem.api.models import ResponseModel, SessionTokenField
from cqc_lem.api.oauth.validation import destination_brand, redirect_host
from cqc_lem.utilities.db import (
    SESSION_SCOPE_FULL,
    OAuthStoreUnavailable,
    list_oauth_grants,
    revoke_oauth_grant,
)
from cqc_lem.utilities.flags import MCP_OAUTH, flag_enabled
from cqc_lem.utilities.logger import log_debug, log_info
from cqc_lem.utilities.observability import track_mcp_oauth

router = APIRouter(prefix="/api/user/mcp-oauth")


class McpOAuthRevokeRequest(BaseModel):
    """Body of `POST /api/user/mcp-oauth/grants/revoke`."""

    session_token: SessionTokenField = None
    grant_id: int = Field(ge=1)


def _caller(session_token: Optional[str]) -> int:
    """The signed-in human, on a `full` session only."""
    user_id = _main.get_session_user_id(session_token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    if _main._request_session_scope.get() != SESSION_SCOPE_FULL:
        raise HTTPException(status_code=403, detail={
            "code": "session_scope_forbidden",
            "message": "This session is not allowed to use that."})
    return user_id


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@router.get("/grants", responses={
    200: {"description": "This account's connected apps, live first"},
    401: {"description": "Invalid or expired session"},
    403: {"description": "Not a human session"},
    503: {"description": "The list could not be read"},
})
def list_mcp_oauth_grants(session_token: SessionTokenField = None) -> ResponseModel[dict[str, Any]]:
    """Every connected app on the account: where it returns to, its scope, dates and activity.

    `calls_7d` is null when Redis cannot be read: unknown, never 0. Never a token or a hash.
    """
    user_id = _caller(session_token)
    rows = list_oauth_grants(user_id)
    if rows is None:
        raise HTTPException(status_code=503, detail="Could not read your connected apps. Try again.")
    activity = read_grant_activity([r["grant_id"] for r in rows]) if rows else {}
    if activity is None:
        log_debug("MCP grant activity unreadable for the Agents tab", user_id=user_id)
    now = datetime.now(timezone.utc)
    grants = []
    for row in rows:
        uri = row.get("redirect_uri") or ""
        expires = _aware(row.get("expires_at"))
        stats = (activity or {}).get(int(row["grant_id"]), {})
        grants.append({
            "grant_id": row["grant_id"],
            "client_name": row.get("client_name"),
            "destination_brand": destination_brand(uri),
            "redirect_host": redirect_host(uri),
            "scope": row.get("scope"),
            "created_at": _main._utc_iso(row.get("created_at")),
            "last_used_at": _main._utc_iso(row.get("last_used_at")),
            "expires_at": _main._utc_iso(row.get("expires_at")),
            "calls_7d": stats.get("calls_7d") if activity is not None else None,
            "revoked": row.get("revoked_at") is not None,
            "revoked_reason": row.get("revoked_reason"),
            "expired": expires is not None and expires <= now,
        })
    return ResponseModel(status_code=200, detail={"enabled": flag_enabled(MCP_OAUTH, user_id),
                                                  "grants": grants})


@router.post("/grants/revoke", responses={
    200: {"description": "The connected app was disconnected"},
    401: {"description": "Invalid or expired session"},
    403: {"description": "Step-up required, or not a human session"},
    404: {"description": "No such live connected app on this account"},
    503: {"description": "The revoke could not be written"},
})
def revoke_mcp_oauth_grant(request: McpOAuthRevokeRequest,
                           http_request: Request = None) -> ResponseModel[dict[str, Any]]:  # type: ignore[assignment]
    """Disconnect one app: its grant, refresh tokens and access tokens, at once."""
    user_id = _caller(request.session_token)
    from cqc_lem.api.routers.user import _require_step_up  # deferred: routers.user imports main
    _require_step_up(user_id, request.session_token, "revoke_mcp_oauth_grant",
                     http_request=http_request)
    try:
        revoked = revoke_oauth_grant(user_id, request.grant_id, "user")
    except OAuthStoreUnavailable:
        raise HTTPException(status_code=503, detail="Could not disconnect the app. Try again.")
    if not revoked:
        raise HTTPException(status_code=404, detail="Connected app not found")
    log_info("MCP OAuth grant revoked by its owner", user_id=user_id, grant_id=request.grant_id)
    track_mcp_oauth("revoke", "user", user_id=user_id)
    return ResponseModel(status_code=200, detail={"grant_id": request.grant_id, "revoked": True})


from cqc_lem.api import main as _main  # noqa: E402  — last; see `routers/__init__.py`
