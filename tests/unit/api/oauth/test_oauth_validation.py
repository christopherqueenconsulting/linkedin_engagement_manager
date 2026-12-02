"""The pure rules of the MCP OAuth server (#2692): redirect URIs, names, PKCE, destinations."""

import base64
import hashlib

import pytest

from cqc_lem.api.oauth import validation as v

pytestmark = pytest.mark.unit

OWN = "lem.example.com"


@pytest.mark.parametrize("uri", [
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/abc123",
    "https://claude.ai/api/mcp/auth_callback",
    "https://example.org/cb?x=1",
    "https://münchen.example/cb",          # an IDN is a DNS name; shown as punycode at consent
    "http://127.0.0.1:33418/callback",
    "http://localhost:9999/cb",
    "http://[::1]:8080/cb",
])
def test_acceptable_redirect_uris(uri: str) -> None:
    assert v.valid_redirect_uri(uri, OWN)


@pytest.mark.parametrize("uri", [
    "",
    "http://example.org/cb",               # non-loopback http
    "https://user:pw@example.org/cb",      # userinfo
    "https://example.org/cb#frag",         # fragment
    "https://*.example.org/cb",            # wildcard
    "cursor://callback",                   # custom scheme
    "javascript:alert(1)",
    "https://lem.example.com/cb",          # our own host
    "https://LEM.example.com/cb",
    "https://10.0.0.1/cb",                 # a bare IP is not a DNS host
    "https://localhost/cb",
    "https://example.org/a b",
    "https://example.org:99999/cb",        # malformed port
    "https://" + "a" * 600 + ".com/cb",    # over 512
    "https:///nohost",
    None, 12,
])
def test_refused_redirect_uris(uri: object) -> None:
    assert not v.valid_redirect_uri(uri, OWN)


def test_redirect_match_is_byte_exact() -> None:
    registered = ["https://chatgpt.com/connector_platform_oauth_redirect",
                  "http://127.0.0.1:33418/callback"]
    assert v.redirect_registered(registered, registered[0])
    assert v.redirect_registered(registered, registered[1])
    for near in ("https://chatgpt.com/connector_platform_oauth_redirect/",
                 "https://ChatGPT.com/connector_platform_oauth_redirect",
                 "https://chatgpt.com:443/connector_platform_oauth_redirect",
                 "http://127.0.0.1:33419/callback",
                 "https://chatgpt.com/connector_platform_oauth_redirect?x=1"):
        assert not v.redirect_registered(registered, near), near


def test_redirect_host_is_punycode() -> None:
    assert v.redirect_host("https://münchen.example/cb") == "xn--mnchen-3ya.example"
    assert v.redirect_host("https://ChatGPT.com/x") == "chatgpt.com"


@pytest.mark.parametrize("uri,brand", [
    ("https://chatgpt.com/connector_platform_oauth_redirect", "ChatGPT"),
    ("https://chatgpt.com/connector/oauth/xyz", "ChatGPT"),
    ("https://claude.ai/api/mcp/auth_callback", "Claude"),
    ("https://claude.com/api/mcp/auth_callback", "Claude"),
    ("https://chatgpt.com/elsewhere", None),
    ("https://chatgpt.com.evil.example/connector_platform_oauth_redirect", None),
    ("https://claude.ai:8443/api/mcp/auth_callback", None),
    ("http://claude.ai/api/mcp/auth_callback", None),
    ("https://example.org/cb", None),
])
def test_destination_brand_comes_from_the_redirect_only(uri: str, brand: object) -> None:
    assert v.destination_brand(uri) == brand


def test_known_destinations_never_says_verified() -> None:
    assert all("verif" not in entry[0].lower() for entry in v.KNOWN_DESTINATIONS)


@pytest.mark.parametrize("name,brand,mismatch", [
    ("ChatGPT", "ChatGPT", False),
    ("OpenAI connector", "ChatGPT", False),
    ("Claude", "Claude", False),
    ("ChatGPT", None, True),
    ("Claude helper", "ChatGPT", True),
    ("My tool", None, False),
    (None, None, False),
])
def test_name_mismatch(name: object, brand: object, mismatch: bool) -> None:
    assert v.name_mismatch(name, brand) is mismatch


@pytest.mark.parametrize("raw,expected", [
    ("ChatGPT", ("ChatGPT", False)),
    ("  Claude   desktop \n", ("Claude desktop", False)),
    ("Evil‮TPGtahC", ("EvilTPGtahC", False)),           # bidi override stripped
    ("zero​width", ("zerowidth", False)),
    ("Ｃｌａｕｄｅ", ("Claude", False)),                          # NFKC
    ("a" * 80, ("a" * 60, False)),
    ("", (None, False)),
    (None, (None, False)),
    ("LEM", (None, True)),
    ("Official lem connector", (None, True)),
    ("LinkedIn Engagement Manager", (None, True)),
    ("visit https://x.io", (None, True)),
    ("www.evil", (None, True)),
    ("evil.com support", (None, True)),
    (123, (None, True)),
])
def test_client_name_sanitising(raw: object, expected: tuple) -> None:
    assert v.sanitise_client_name(raw) == expected


def test_s256_matches_rfc7636_appendix_b() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert v.s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    digest = base64.urlsafe_b64encode(hashlib.sha256(b"x" * 43).digest()).decode().rstrip("=")
    assert v.s256("x" * 43) == digest


@pytest.mark.parametrize("verifier,ok", [("a" * 43, True), ("a" * 128, True), ("a" * 42, False),
                                         ("a" * 129, False), ("a" * 42 + "+", False),
                                         ("A-._~z" * 8, True)])
def test_verifier_charset(verifier: str, ok: bool) -> None:
    assert bool(v.CODE_VERIFIER_RE.fullmatch(verifier)) is ok


def test_scopes_keep_known_and_default_to_mcp() -> None:
    assert v.requested_scopes(None) == (["mcp"], False)
    assert v.requested_scopes("openid profile") == (["mcp"], False)
    assert v.requested_scopes("mcp mcp_outreach admin") == (["mcp", "mcp_outreach"], True)


def test_append_query_keeps_an_existing_query_and_encodes() -> None:
    out = v.append_query("https://example.org/cb?keep=1", {"code": "a b&c", "state": None,
                                                           "iss": "http://testserver"})
    assert out == "https://example.org/cb?keep=1&code=a+b%26c&iss=http%3A%2F%2Ftestserver"


@pytest.mark.parametrize("registered", [
    "https://x.example/cb?flag",          # a bare key is not rewritten to `flag=`
    "https://x.example/cb?a=b%20c",       # nor %20 to +
    "https://x.example/cb?a=%7E",         # nor %7E to ~
    "https://x.example/cb?",              # a trailing bare `?`
    "https://x.example/cb?a=1&",          # a trailing `&`
    "https://x.example/cb",
])
def test_append_query_keeps_the_registered_uri_byte_for_byte(registered: str) -> None:
    out = v.append_query(registered, {"code": "c1", "state": None})
    assert out.startswith(registered)
    rest = out[len(registered):]
    assert rest in ("?code=c1", "&code=c1", "code=c1")
    assert "??" not in out and "&&" not in out


def test_append_query_with_nothing_to_add_is_the_uri() -> None:
    assert v.append_query("https://x.example/cb?flag", {"state": None}) == "https://x.example/cb?flag"


@pytest.mark.parametrize("base,ok", [
    ("https://lem.example.com", True), ("http://localhost:8000", True),
    ("https://lem.example.com/", True),            # one trailing slash is stripped
    ("https://lem.example.com/app", False), ("https://lem.example.com?x=1", False),
    ("https://u@lem.example.com", False), ("ftp://lem.example.com", False), ("", False),
])
def test_issuer_must_be_an_origin(monkeypatch: pytest.MonkeyPatch, base: str, ok: bool) -> None:
    monkeypatch.setenv("PUBLIC_BASE_URL", base)
    assert (v.issuer() is not None) is ok


def test_an_invalid_issuer_logs_error_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://lem.example.com/once-only-path")
    with pytest.MonkeyPatch.context() as m:
        calls: list = []
        m.setattr(v, "log_error", lambda *a, **k: calls.append(a))
        v.issuer()
        v.issuer()
    assert len(calls) == 1


@pytest.mark.parametrize("value,ok", [
    (None, True), ("http://testserver/api/mcp", True), ("HTTP://TESTSERVER/api/mcp/", True),
    ("http://testserver/api/mcp//", False), ("http://testserver/api/MCP", False),
    ("http://evil/api/mcp", False), ("http://testserver", False),
])
def test_resource_check(value: object, ok: bool) -> None:
    assert v.resource_ok(value, "http://testserver") is ok
