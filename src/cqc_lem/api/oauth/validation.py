"""The pure rules of the MCP OAuth authorization server (#2692): URIs, names, PKCE, destinations.

No I/O here except reading `PUBLIC_BASE_URL`. Every URL the server publishes or redirects to is built
from that one configured origin, never from a request's Host header.
"""

import base64
import hashlib
import re
import unicodedata
from typing import Optional
from urllib.parse import urlencode, urlsplit, urlunsplit

from cqc_lem.api.spa_assets import public_base_url
from cqc_lem.utilities.logger import log_error

MCP_RESOURCE_PATH = "/api/mcp"
PROTECTED_RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource/api/mcp"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "[::1]", "::1", "localhost"})

CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
STATE_MAX = 2048
REDIRECT_URI_MAX = 512
REDIRECT_URIS_MAX = 5
CLIENT_NAME_MAX = 60
ACCEPTED_SCOPES = ("mcp", "mcp_outreach")
TTL_OPTIONS_DAYS = (7, 30, 90)
DEFAULT_TTL_DAYS = 30

# The ONLY source of the consent page's destination chip and of `client_kind` (§4.2). A brand is
# derived from where the code will be DELIVERED, never from the attacker-chosen `client_name`. It is
# never a claim of verification: anyone can start a flow in their own ChatGPT or Claude account.
KNOWN_DESTINATIONS: tuple[tuple[str, frozenset[str], tuple[str, ...], tuple[str, ...]], ...] = (
    # (brand, hosts, exact paths, path prefixes)
    ("ChatGPT", frozenset({"chatgpt.com"}), ("/connector_platform_oauth_redirect",),
     ("/connector/oauth/",)),
    ("Claude", frozenset({"claude.ai", "claude.com"}), ("/api/mcp/auth_callback",), ()),
)
_CLIENT_KINDS = {"ChatGPT": "chatgpt", "Claude": "claude"}
_BRAND_WORDS = re.compile(r"chatgpt|openai|claude|anthropic", re.IGNORECASE)

_logged_invalid_base: set[str] = set()


def issuer() -> Optional[str]:
    """The issuer: `PUBLIC_BASE_URL`, when it is an origin only (scheme, host, optional port).

    Anything with a path, query, fragment or userinfo is refused (None), logged ERROR once per
    process: the issuer must equal the RFC 9207 `iss` and `authorization_servers[0]` byte for byte.
    """
    base = public_base_url()
    try:
        parts = urlsplit(base)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        parts, port_ok = None, False
    valid = (parts is not None and port_ok and parts.scheme in ("https", "http")
             and bool(parts.hostname) and not parts.path and not parts.query
             and not parts.fragment and "@" not in parts.netloc)
    if valid:
        return base
    if base not in _logged_invalid_base:
        _logged_invalid_base.add(base)
        log_error("MCP OAuth unavailable: PUBLIC_BASE_URL is not an origin",
                  configured=bool(base))
    return None


def canonical_resource(iss: str) -> str:
    """The one protected resource: the issuer plus `/api/mcp`."""
    return iss + MCP_RESOURCE_PATH


def resource_metadata_url(iss: str) -> str:
    """The RFC 9728 document URL a 401 challenge points at."""
    return iss + PROTECTED_RESOURCE_METADATA_PATH


def normalise_resource(value: str) -> str:
    """Lower-case the scheme and host and strip ONE trailing `/`; the path is compared as given."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query,
                       parts.fragment))


def resource_ok(value: Optional[str], iss: str) -> bool:
    """An absent `resource` is the canonical one; a present one must normalise to it."""
    return value is None or normalise_resource(value) == canonical_resource(iss)


def _host_of(netloc_host: Optional[str]) -> str:
    return (netloc_host or "").lower()


def valid_redirect_uri(uri: object, own_host: Optional[str]) -> bool:
    """RFC 7591 registration rule for ONE redirect URI. Parsed with `urlsplit`, never normalised.

    `https` to a real DNS host, or `http` to loopback only. No userinfo, no fragment, no wildcard, no
    custom scheme, and never our own host (a code delivered to us would be an open redirect).
    """
    if not isinstance(uri, str) or not uri or len(uri) > REDIRECT_URI_MAX or "*" in uri:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 for ch in uri):
        return False
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 — raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.fragment or "#" in uri or "@" in parts.netloc or not parts.hostname:
        return False
    host = _host_of(parts.hostname)
    if own_host and host == own_host.lower():
        return False
    if parts.scheme == "http":
        return host in LOOPBACK_HOSTS
    if parts.scheme != "https":
        return False
    # A DNS name (an IDN is accepted and shown as punycode at consent), not a bare IP literal.
    if host in LOOPBACK_HOSTS or re.fullmatch(r"[0-9.]+", host) or host.startswith("["):
        return False
    return "." in host


def redirect_registered(registered: list, presented: str) -> bool:
    """Byte-exact match against the registered list (loopback ports included)."""
    return isinstance(presented, str) and any(isinstance(r, str) and r == presented
                                              for r in registered)


def redirect_host(uri: str) -> str:
    """The redirect's host in IDNA/punycode form, the way the consent page and audit rows show it."""
    try:
        host = urlsplit(uri).hostname or ""
    except ValueError:
        return ""
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return host.lower()


def destination_brand(uri: str) -> Optional[str]:
    """`"ChatGPT"`, `"Claude"` or None, from `KNOWN_DESTINATIONS` and the redirect alone."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.port not in (None, 443):
        return None
    host = _host_of(parts.hostname)
    for brand, hosts, exact, prefixes in KNOWN_DESTINATIONS:
        if host in hosts and (parts.path in exact or any(parts.path.startswith(p)
                                                          for p in prefixes)):
            return brand
    return None


def client_kind(uri: Optional[str]) -> str:
    """`chatgpt`, `claude` or `unknown`, for telemetry."""
    brand = destination_brand(uri) if uri else None
    return _CLIENT_KINDS.get(brand or "", "unknown")


def name_mismatch(client_name: Optional[str], brand: Optional[str]) -> bool:
    """True when the name claims a brand the redirect does not deliver to."""
    if not client_name:
        return False
    claimed = {m.group(0).lower() for m in _BRAND_WORDS.finditer(client_name)}
    if not claimed:
        return False
    expected = {"ChatGPT": {"chatgpt", "openai"}, "Claude": {"claude", "anthropic"}}.get(brand or "",
                                                                                     set())
    return not claimed <= expected


_REFUSED_NAME = re.compile(r"\blem\b|linkedin engagement manager", re.IGNORECASE)
_URL_LIKE = re.compile(r"://|www\.|\b[a-z0-9-]+\.[a-z]{2,}\b", re.IGNORECASE)


def sanitise_client_name(raw: object) -> tuple[Optional[str], bool]:
    """Clean a client-supplied name. Returns `(name_or_None, refused)`.

    NFKC, strip control and format characters (bidi, zero-width, BOM), collapse whitespace, cut to
    60 characters. A name passing as LEM or looking like a URL is REFUSED: it would otherwise read
    as LEM's own wording, or point the user somewhere, on the consent page.
    """
    if raw is None:
        return None, False
    if not isinstance(raw, str):
        return None, True
    text = unicodedata.normalize("NFKC", raw)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))
    text = " ".join(text.split())[:CLIENT_NAME_MAX].strip()
    if not text:
        return None, False
    if _REFUSED_NAME.search(text) or _URL_LIKE.search(text):
        return None, True
    return text, False


def s256(verifier: str) -> str:
    """`BASE64URL(SHA256(verifier))` without padding (RFC 7636 §4.2)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def requested_scopes(raw: Optional[str]) -> tuple[list[str], bool]:
    """Keep the accepted scopes, drop unknown ones. Returns `(kept, outreach_requested)`.

    Empty means `mcp`. `mcp_outreach` is only ever GRANTED when the user ticks it at consent.
    """
    kept = [s for s in (raw or "").split() if s in ACCEPTED_SCOPES]
    return (kept or ["mcp"]), "mcp_outreach" in kept


def append_query(uri: str, params: dict[str, Optional[str]]) -> str:
    """`uri` with `params` URL-encoded onto its query, the registered part kept byte for byte.

    RFC 6749 §3.1.2 says to retain the redirect's own query. Re-encoding it (`?flag` into
    `?flag=`, `%7E` into `~`) would also break the consent page, which follows `redirect_to` only
    when it starts with the registered URI exactly. A fragment, which registration refuses, would
    stay last.
    """
    added = urlencode([(k, v) for k, v in params.items() if v is not None])
    if not added:
        return uri
    base, hash_mark, fragment = uri.partition("#")
    if "?" not in base:
        separator = "?"
    elif base.endswith(("?", "&")):
        separator = ""
    else:
        separator = "&"
    return f"{base}{separator}{added}{hash_mark}{fragment}"
