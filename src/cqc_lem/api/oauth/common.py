"""What every MCP OAuth endpoint shares: the router, the preamble, the error shapes, body reading.

The preamble, in this order (`docs/mcp-server.md` "OAuth"):

1. The `mcp-oauth` flag, read for `system` from local evaluation in the thread pool. Off is a JSON
   404 identical to the well-known one, so with the flag off nothing here exists.
2. `PUBLIC_BASE_URL` must be an origin, else 503 (logged ERROR once).
3. The MCP kill switch (env, then Redis, unreadable = on) for register, authorize, consent POST and
   token. Revocation is NEVER blocked by it, nor by Redis.
"""

from enum import Enum
from typing import Any, Optional

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from cqc_lem.api.mcp.limits import KillState, kill_env_set, read_kill_key
from cqc_lem.api.oauth.validation import issuer
from cqc_lem.api.spa_assets import NO_STORE_CACHE_CONTROL
from cqc_lem.utilities.flags import MCP_OAUTH, flag_enabled

router = APIRouter(prefix="/api/oauth")

TXN_COOKIE = "lem_oauth_txn"
TXN_COOKIE_PATH = "/api/oauth"

# On every response that reaches the browser's address bar or could be framed.
FRAME_HEADERS = {"Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                 "Content-Security-Policy": "frame-ancestors 'none'"}


class Kill(Enum):
    """What the MCP kill switch reads for an OAuth step."""

    OFF = "off"
    ON = "on"
    UNREADABLE = "unreadable"


def not_found() -> JSONResponse:
    """The flag-off answer: byte-identical to `main._well_known_not_found()`."""
    return JSONResponse(status_code=404, headers={"Cache-Control": NO_STORE_CACHE_CONTROL},
                        content={"status_code": 404, "detail": "Not Found"})


def oauth_error(status_code: int, error: str, description: Optional[str] = None,
                headers: Optional[dict[str, str]] = None) -> JSONResponse:
    """An RFC 6749 §5.2 error body. `description` is always a static string, never echoed input."""
    body: dict[str, Any] = {"error": error}
    if description:
        body["error_description"] = description
    all_headers = {"Cache-Control": NO_STORE_CACHE_CONTROL, "Pragma": "no-cache", **(headers or {})}
    return JSONResponse(status_code=status_code, content=body, headers=all_headers)


async def oauth_enabled() -> bool:
    """The `mcp-oauth` rollout flag for `system`. Local evaluation only, in the thread pool."""
    return bool(await run_in_threadpool(flag_enabled, MCP_OAUTH))


async def preamble() -> tuple[Optional[str], Optional[JSONResponse]]:
    """Steps 1-2. Returns `(issuer, None)`, or `(None, refusal)`."""
    if not await oauth_enabled():
        return None, not_found()
    iss = issuer()
    if iss is None:
        return None, oauth_error(503, "temporarily_unavailable",
                                 "The authorization server is not configured.")
    return iss, None


def preamble_sync() -> tuple[Optional[str], Optional[JSONResponse]]:
    """`preamble` for a sync handler, which already runs in the thread pool."""
    if not flag_enabled(MCP_OAUTH):
        return None, not_found()
    iss = issuer()
    if iss is None:
        return None, oauth_error(503, "temporarily_unavailable",
                                 "The authorization server is not configured.")
    return iss, None


def kill_state_sync() -> Kill:
    """`kill_state` for a sync handler."""
    if kill_env_set():
        return Kill.ON
    state = read_kill_key()
    if state is KillState.ON:
        return Kill.ON
    if state is KillState.UNREADABLE:
        return Kill.UNREADABLE
    return Kill.OFF


async def kill_state() -> Kill:
    """Step 3: the env switch, then the Redis key. An unreadable key reads as UNREADABLE."""
    if kill_env_set():
        return Kill.ON
    state = await run_in_threadpool(read_kill_key)
    if state is KillState.ON:
        return Kill.ON
    if state is KillState.UNREADABLE:
        return Kill.UNREADABLE
    return Kill.OFF


def client_ip(request: Request) -> Optional[str]:
    """The caller's address by the CF-Connecting-IP-first rule every `/api` route uses."""
    from cqc_lem.api.main import _client_ip  # lazy: main imports this package

    return _client_ip(request)


class BodyTooLarge(Exception):
    """The request body passed the endpoint's cap."""


async def read_body(request: Request, cap: int) -> bytes:
    """Read the body, refusing once it passes `cap` bytes rather than after.

    Raises:
        BodyTooLarge: The declared or streamed length passed `cap`.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > cap:
                raise BodyTooLarge()
        except ValueError:
            raise BodyTooLarge() from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            raise BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def media_type(request: Request) -> str:
    """The request's Content-Type without parameters, lower-cased."""
    return (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
