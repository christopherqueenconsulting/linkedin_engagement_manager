"""RFC 9728 protected-resource and RFC 8414 authorization-server metadata (#2692).

Emitted as PLAIN dicts: the SDK's pydantic models (`AnyHttpUrl`) may normalise a URL, while the issuer
must equal the RFC 9207 `iss` and `authorization_servers[0]` byte for byte. Those models are used only
in tests, to check the document shape.

`scopes_supported` is `["mcp"]` in both documents on purpose (RFC 8414 §2 lets a server leave a
supported scope out): a client that requests every advertised scope would otherwise make every
consent page say it asked for outreach. `mcp_outreach` is still accepted when requested.
"""

from typing import Optional

from starlette.responses import JSONResponse

from cqc_lem.api.oauth.common import preamble
from cqc_lem.api.oauth.validation import canonical_resource
from cqc_lem.api.spa_assets import NO_STORE_CACHE_CONTROL

ADVERTISED_SCOPES = ["mcp"]


def protected_resource_document(iss: str) -> dict:
    """The RFC 9728 document for the one protected resource, `/api/mcp`."""
    return {
        "resource": canonical_resource(iss),
        "authorization_servers": [iss],
        "scopes_supported": list(ADVERTISED_SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "LEM",
        "resource_documentation": f"{iss}/agents/install.md",
    }


def authorization_server_document(iss: str) -> dict:
    """The RFC 8414 document. Public clients only, S256 only, `iss` on every response."""
    return {
        "issuer": iss,
        "authorization_endpoint": f"{iss}/api/oauth/authorize",
        "token_endpoint": f"{iss}/api/oauth/token",
        "registration_endpoint": f"{iss}/api/oauth/register",
        "revocation_endpoint": f"{iss}/api/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(ADVERTISED_SCOPES),
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": f"{iss}/agents/install.md",
    }


def _document(body: dict) -> JSONResponse:
    # `no-store` explicitly: `/.well-known` sits outside `/api`, where the cache middleware never
    # reaches, and the tunnel caches a GET without one (#1527).
    return JSONResponse(content=body, headers={"Cache-Control": NO_STORE_CACHE_CONTROL})


async def protected_resource_response() -> Optional[JSONResponse]:
    """The RFC 9728 response, or None when the flag is off (the caller answers its own 404).

    A misconfigured base URL is the preamble's 503.
    """
    iss, refusal = await preamble()
    if refusal is not None:
        return None if refusal.status_code == 404 else refusal
    return _document(protected_resource_document(iss))


async def authorization_server_response() -> Optional[JSONResponse]:
    """The RFC 8414 response, or None when the flag is off (the caller answers its own 404)."""
    iss, refusal = await preamble()
    if refusal is not None:
        return None if refusal.status_code == 404 else refusal
    return _document(authorization_server_document(iss))
