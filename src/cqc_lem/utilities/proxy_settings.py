"""The user's own egress proxy, as the API sees it (per-user proxy plan, PR 1).

Three jobs, all for `/api/user/proxy*`:

* **Build** the stored URL from the fields a provider hands out (`host:port:user:pass`), so a user
  never hand-assembles one, and refuse anything that could not be a public proxy.
* **Test** it: the existing `egress_probe.probe_proxy` proves the proxy is reachable and accepts the
  credentials, then ONE small request through the proxy to an IP-geolocation endpoint
  (rotated across free providers by `proxy_geo`, never LinkedIn) reads where the exit IP is. The
  geo half fails OPEN to unknown: a far or unknown exit is a warning for the user, never a block.
* **Bound** how often a user may run that test (`claim_proxy_test`, Redis, fails open).

Nothing here returns a username or password. The provider shown in the SPA is read from the
environment on every call, so it changes without a rebuild.
"""

import ipaddress
import math
import os
import re
import socket
from typing import Optional
from urllib.parse import quote, urlparse

from cqc_lem.utilities import proxy_geo
from cqc_lem.utilities.logger import log_debug, log_warning
from cqc_lem.utilities.proxy_geo import ExitGeo

PROXY_PROTOCOLS = ("http", "https", "socks5")
# The encrypted envelope of a URL this long still fits users.proxy_url (VARCHAR(500)):
# `lemv1:<version>:` + 16 chars of nonce + `:` + base64url(len + 16-byte tag) is under 480 chars.
MAX_PROXY_URL_CHARS = 320
_MAX_CREDENTIAL_CHARS = 128
_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

DEFAULT_PROXY_SIGNUP_URL = "https://bestproxy.com/"
DEFAULT_PROXY_PROVIDER_NAME = "BestProxy"
DEFAULT_NEAR_HOME_KM = 150.0
DEFAULT_GEO_TIMEOUT_SECONDS = 5.0
DEFAULT_TEST_MAX_PER_HOUR = 6
_TEST_WINDOW_SECONDS = 3600
_EARTH_RADIUS_KM = 6371.0088


class ProxyInputError(ValueError):
    """The proxy fields cannot make a usable public proxy URL. The message is safe to show."""


def proxy_signup_url() -> str:
    """Where the SPA sends a user to buy a proxy (`PROXY_SIGNUP_URL`), read at call time."""
    return (os.getenv("PROXY_SIGNUP_URL") or "").strip() or DEFAULT_PROXY_SIGNUP_URL


def proxy_provider_name() -> str:
    """The provider name the SPA shows next to that link (`PROXY_PROVIDER_NAME`), read at call time."""
    return (os.getenv("PROXY_PROVIDER_NAME") or "").strip() or DEFAULT_PROXY_PROVIDER_NAME


def _env_float(name: str, default: float) -> float:
    try:
        return float((os.getenv(name) or "").strip() or default)
    except ValueError:
        return default


def _check_host_syntax(host: str) -> str:
    """Return the host if it can name a public proxy, else raise `ProxyInputError`.

    An IP literal must be a global address; a name must be dotted, so a compose service name
    (`redis`, `litellm`) can never be stored and then probed from inside the stack.
    """
    host = (host or "").strip().lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (len(host) > 253 or len(labels) < 2 or not all(_LABEL_RE.match(x) for x in labels)
                or labels[-1] in ("local", "internal", "localhost")):
            raise ProxyInputError("Enter the proxy host name or IP address your provider gave you.")
        return host
    if address.version != 4 or not address.is_global:
        raise ProxyInputError("The proxy host must be a public IPv4 address or a host name.")
    return host


def assemble_proxy_url(protocol: str, host: str, port: int, username: Optional[str],
                       password: Optional[str]) -> str:
    """Build `scheme://[user:pass@]host:port` from a provider's fields.

    Args:
        protocol: `http`, `https` or `socks5` (socks5 only without credentials).
        host: The proxy host name or public IPv4 address.
        port: 1-65535.
        username: The proxy username, or None for an IP-allowlisted proxy.
        password: The proxy password; requires a username.

    Returns:
        The URL, with the credentials percent-encoded.

    Raises:
        ProxyInputError: A field is missing, malformed, or the URL would not fit at rest.
    """
    scheme = (protocol or "").strip().lower()
    if scheme not in PROXY_PROTOCOLS:
        raise ProxyInputError("Protocol must be http, https or socks5.")
    clean_host = _check_host_syntax(host)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ProxyInputError("Port must be a number from 1 to 65535.")
    user = (username or "").strip()
    secret = password or ""
    if secret and not user:
        raise ProxyInputError("A proxy password needs a username.")
    if scheme == "socks5" and user:
        # Chrome cannot authenticate to a SOCKS proxy and the forwarder carries HTTP(S) only, so a
        # credentialed socks5 proxy could never carry a session, however well its test went.
        raise ProxyInputError("A socks5 proxy with a username is not supported. Use your "
                              "provider's http proxy details, or an IP-allowlisted socks5 proxy.")
    for value in (user, secret):
        if len(value) > _MAX_CREDENTIAL_CHARS or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ProxyInputError("The proxy username or password is not valid.")
    auth = ""
    if user:
        auth = quote(user, safe="") + (":" + quote(secret, safe="") if secret else "") + "@"
    url = f"{scheme}://{auth}{clean_host}:{port}"
    if len(url) > MAX_PROXY_URL_CHARS:
        raise ProxyInputError("The proxy details are too long to store.")
    return url


def describe_proxy_url(url: str) -> dict:
    """The parts of a proxy URL that are safe to show: protocol, host and port, never credentials."""
    try:
        parsed = urlparse(url)
        return {"protocol": (parsed.scheme or "").lower() or None,
                "host": parsed.hostname, "port": parsed.port}
    except ValueError:
        return {"protocol": None, "host": None, "port": None}


def host_is_public(host: Optional[str]) -> bool:
    """True when every address the host resolves to is a global IPv4/IPv6 address.

    Checked again at test time, because a stored name can resolve somewhere private later, and the
    test opens a connection from inside the stack.
    """
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    try:
        return bool(addresses) and all(ipaddress.ip_address(a.split("%", 1)[0]).is_global
                                       for a in addresses)
    except ValueError:
        return False


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two latitude/longitude points."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def lookup_exit_geo(proxy_url: str, avoid_provider: Optional[str] = None) -> Optional[ExitGeo]:
    """Ask a free IP-geolocation endpoint, THROUGH the proxy, where the proxy's exit IP is.

    Rotates across the keyless providers in `proxy_geo.PROVIDERS` so no single one is exhausted,
    skipping any that is cooling down after a 429. `PROXY_GEO_LOOKUP_URL`, when set, is tried
    FIRST. Each attempt is bounded by `PROXY_GEO_TIMEOUT_SECONDS`, and a lookup makes at most
    `proxy_geo.MAX_ATTEMPTS` of them. Never to LinkedIn.

    Args:
        proxy_url: The user's decrypted proxy URL.
        avoid_provider: A provider to skip, so a confirming lookup comes from a different one.

    Returns:
        The exit location, or None when it cannot be read: unknown is the answer, not an error.
    """
    return proxy_geo.lookup(
        proxy_url,
        timeout=_env_float("PROXY_GEO_TIMEOUT_SECONDS", DEFAULT_GEO_TIMEOUT_SECONDS),
        override_url=(os.getenv("PROXY_GEO_LOOKUP_URL") or "").strip() or None,
        avoid_provider=avoid_provider,
    )


def run_proxy_test(proxy_url: str, home: Optional[tuple],
                   avoid_provider: Optional[str] = None) -> dict:
    """Test a proxy end to end: reachable + credentials, then where its exit IP is.

    Args:
        proxy_url: The user's decrypted proxy URL.
        home: The user's Login Location as (latitude, longitude), or None when it is not set.
        avoid_provider: A geolocation provider to skip (the watchdog's confirming lookup).

    Returns:
        `{state, exit_city, exit_country, distance_km, near_home, provider}`. `state` is the
        `egress_probe` outcome, except that a socks5 `ok` whose exit could not be read is
        `unknown` (the probe only saw a TCP accept); the geo fields are None when unknown, and
        `near_home` is None whenever the distance is.

    Raises:
        ProxyInputError: The proxy host does not resolve to public addresses only.
    """
    from cqc_lem.utilities.egress_probe import EGRESS_OK, EGRESS_UNKNOWN, probe_proxy

    host = describe_proxy_url(proxy_url)["host"]
    if not host_is_public(host):
        raise ProxyInputError("The proxy host does not resolve to a public address.")
    state = probe_proxy(proxy_url)
    geo = lookup_exit_geo(proxy_url, avoid_provider) if state == EGRESS_OK else None
    if state == EGRESS_OK and geo is None and describe_proxy_url(proxy_url)["protocol"] == "socks5":
        # For SOCKS the probe's `ok` is only a TCP accept. Only the geo request, made THROUGH the
        # proxy, proves it carries traffic, so without one the test cannot call it verified.
        state = EGRESS_UNKNOWN
    distance = None
    if geo and home and geo.latitude is not None and geo.longitude is not None:
        distance = round(haversine_km(home[0], home[1], geo.latitude, geo.longitude), 1)
    near_home = None
    if distance is not None:
        near_home = distance <= _env_float("PROXY_NEAR_HOME_KM", DEFAULT_NEAR_HOME_KM)
    return {"state": state,
            "exit_city": geo.city if geo else None,
            "exit_country": geo.country if geo else None,
            "distance_km": distance,
            "near_home": near_home,
            "provider": geo.provider if geo else None}


def _test_key(user_id: int) -> str:
    return f"proxy_test:{int(user_id)}"


def claim_proxy_test(user_id: int) -> Optional[int]:
    """Claim one proxy test for the user in the current hour.

    Fails OPEN: with no Redis, or a Redis error, the test runs — the probe is a few small
    connections, and an unreadable limiter must not stop a user checking their own proxy.

    Args:
        user_id: The account.

    Returns:
        None when the test may run; otherwise the seconds until it may run again.
    """
    from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client

    limit = int(_env_float("PROXY_TEST_MAX_PER_HOUR", DEFAULT_TEST_MAX_PER_HOUR))
    client = shared_redis_client()
    if client is None:
        log_debug("Proxy-test limiter unavailable — allowing the test", user_id=user_id)
        return None
    try:
        count = int(client.incr(_test_key(user_id)))
        ttl = int(client.ttl(_test_key(user_id)))
        # Stamp the window on the first claim, and repair a key whose expire never landed.
        if count == 1 or ttl < 0:
            client.expire(_test_key(user_id), _TEST_WINDOW_SECONDS)
            ttl = _TEST_WINDOW_SECONDS
    except Exception as e:
        log_warning("Proxy-test limiter failed — allowing the test", exc=e, user_id=user_id)
        return None
    if count <= limit:
        return None
    return max(ttl, 1)
