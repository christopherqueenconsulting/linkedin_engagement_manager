"""The OAuth 2.1 authorization server for the LEM MCP server (issue #2692, epic #2682 P7).

Behind the `mcp-oauth` flag, default OFF: off, every endpoint here answers the same JSON 404 the
well-known paths always did. Hand-rolled on the standard library; `mcp.server.auth` is never imported
(its routes add `CORSMiddleware(allow_origins="*")`, compare secrets in plaintext and default PKCE and
redirect rules looser than ours). Posture: `docs/mcp-server.md` "OAuth".

Importing this package registers every handler on `router` (prefix `/api/oauth`), which
`api/main.py` includes.
"""

from cqc_lem.api.oauth import authorize, consent, register, revoke, token  # noqa: F401
from cqc_lem.api.oauth.common import router

__all__ = ["router"]
