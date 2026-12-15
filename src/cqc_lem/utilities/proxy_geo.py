"""Read where a proxy's exit IP is, rotating across free IP-geolocation endpoints.

One free endpoint is a single point of failure: ipapi.co answers 429 after about 1,000 requests a day
per IP, and a shared residential exit can be rate limited by other callers. So `lookup` walks a
registry of keyless endpoints that each return the CALLER's own location (no IP in the URL, because
the request goes THROUGH the user's proxy and the exit IP is the caller).

* **Rotation.** A cursor in Redis (`shared_redis_client()`) makes successive lookups start at
  different providers, so none is exhausted. With no Redis it rotates in-process.
* **Cooldown.** A 429 parks that provider for its `Retry-After` (else 15 minutes). A provider that
  keeps ANSWERING with something unusable is parked after a few strikes. A transport error is never
  a strike: it is as likely the user's proxy as the provider, and counting it would let one bad
  proxy park a provider for every other user.
* **Bounded.** At most `MAX_ATTEMPTS` requests, and at most `MAX_ATTEMPTS * timeout` seconds of
  wall time, per lookup.
* **Quiet.** Each failed attempt is a DEBUG line naming the provider and the HTTP status or the
  exception CLASS (exception text can carry the proxy URL, credentials included). When every attempt
  fails there is ONE INFO line, never a warning: an unreadable exit is an expected unknown, and a
  repeated warning would file a defect for it.

Only the request itself leaves the exit IP: no user data, no user id, a generic User-Agent.
"""

import dataclasses
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

from cqc_lem.utilities.logger import log_debug, log_info

MAX_ATTEMPTS = 4
DEFAULT_COOLDOWN_SECONDS = 900
MAX_COOLDOWN_SECONDS = 6 * 3600
STRIKE_THRESHOLD = 3
STRIKE_WINDOW_SECONDS = 600
STRIKE_COOLDOWN_SECONDS = 300
_CURSOR_TTL_SECONDS = 30 * 24 * 3600
_KEY_PREFIX = "proxy_geo:"
_CURSOR_KEY = _KEY_PREFIX + "cursor"
# A provider that cannot place an IP answers with the middle of the country, not an error: geojs.io
# put a Boston exit at 37.751,-97.822 with `accuracy: 1000` (km), about 1,700 km from where every
# other provider placed it. Such an answer is unusable as an exit location, so it reads as unreadable.
MAX_ACCURACY_KM = 200.0
COUNTRY_CENTROIDS: tuple[tuple[float, float], ...] = (
    (37.751, -97.822),  # US (MaxMind / geojs.io default)
    (60.0, -95.0),      # CA
    (-27.0, 133.0),     # AU
)
_CENTROID_TOLERANCE_DEG = 0.01
_HEADERS = {"Accept": "application/json", "User-Agent": "proxy-exit-check/1.0"}


@dataclass(frozen=True)
class ExitGeo:
    """Where a proxy's exit IP is, as the geolocation endpoint reported it."""

    city: Optional[str]
    country: Optional[str]
    latitude: Optional[float]
    longitude: Optional[float]
    provider: Optional[str] = None


Normalizer = Callable[[dict], Optional[ExitGeo]]


@dataclass(frozen=True)
class GeoProvider:
    """One keyless endpoint and the function that maps its JSON onto `ExitGeo`."""

    name: str
    url: str
    normalize: Normalizer


def _as_float(value: object) -> Optional[float]:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _geo(city: object, country: object, lat: object, lon: object) -> Optional[ExitGeo]:
    """Build an `ExitGeo`, or None when the answer names no place at all."""
    geo = ExitGeo(
        city=str(city)[:100] if city else None,
        country=str(country)[:64] if country else None,
        latitude=_as_float(lat),
        longitude=_as_float(lon),
    )
    if geo.city is None and geo.country is None and geo.latitude is None:
        return None
    return geo


def _is_country_level(geo: ExitGeo) -> bool:
    """True when the coordinates are a known country centroid: the provider only knew the country."""
    if geo.latitude is None or geo.longitude is None:
        return False
    return any(abs(geo.latitude - lat) <= _CENTROID_TOLERANCE_DEG
               and abs(geo.longitude - lon) <= _CENTROID_TOLERANCE_DEG
               for lat, lon in COUNTRY_CENTROIDS)


def _too_coarse(data: dict) -> bool:
    """True when the answer carries an `accuracy` radius (km) wider than `MAX_ACCURACY_KM`."""
    accuracy = _as_float(data.get("accuracy"))
    return accuracy is not None and accuracy > MAX_ACCURACY_KM


def _flat(city: str, country: str, lat: str, lon: str,
          failed: Optional[Callable[[dict], bool]] = None) -> Normalizer:
    """A normalizer for an endpoint whose location fields sit at the top level of the JSON."""

    def normalize(data: dict) -> Optional[ExitGeo]:
        if failed is not None and failed(data):
            return None
        return _geo(data.get(city), data.get(country), data.get(lat), data.get(lon))

    return normalize


def _normalize_ipinfo(data: dict) -> Optional[ExitGeo]:
    """ipinfo.io keeps the coordinates in one `"lat,lon"` string called `loc`."""
    lat, _, lon = str(data.get("loc") or "").partition(",")
    return _geo(data.get("city"), data.get("country"), lat, lon)


def _normalize_ip_guide(data: dict) -> Optional[ExitGeo]:
    """ip.guide nests the place under `location`."""
    place = data.get("location")
    if not isinstance(place, dict):
        return None
    return _geo(place.get("city"), place.get("country"), place.get("latitude"), place.get("longitude"))


def _normalize_generic(data: dict) -> Optional[ExitGeo]:
    """Both field-name families the operator override has always understood.

    ipapi.co (`latitude`/`country_code`) and ip-api.com (`lat`/`countryCode`).
    """
    if data.get("error"):
        return None
    country = data.get("country_code") or data.get("countryCode") or data.get("country")
    return _geo(data.get("city"), country, data.get("latitude", data.get("lat")),
                data.get("longitude", data.get("lon")))


# Each URL below answered HTTP 200 with the shape its normalizer reads, requested directly from
# the production VPS with no proxy. Dropped after the same check: ipwhois.app (429 on every try),
# reallyfreegeoip.org (Cloudflare challenge), geoplugin.net (paid only), ifconfig.co (no city, and
# placed a US exit in Cyprus), db-ip.com free (blocked as abusive). ip-api.com is HTTP only on its
# free tier. freeipapi.com's documented URL 307s to the one listed, and redirects are not followed.
PROVIDERS: tuple[GeoProvider, ...] = (
    GeoProvider("ipapi.co", "https://ipapi.co/json/",
                _flat("city", "country_code", "latitude", "longitude",
                      failed=lambda d: bool(d.get("error")))),
    GeoProvider("ip-api.com", "http://ip-api.com/json/",
                _flat("city", "countryCode", "lat", "lon",
                      failed=lambda d: d.get("status") != "success")),
    GeoProvider("ipinfo.io", "https://ipinfo.io/json", _normalize_ipinfo),
    GeoProvider("ipwho.is", "https://ipwho.is/",
                _flat("city", "country_code", "latitude", "longitude",
                      failed=lambda d: d.get("success") is False)),
    GeoProvider("freeipapi.com", "https://free.freeipapi.com/api/v1/json",
                _flat("cityName", "countryCode", "latitude", "longitude")),
    GeoProvider("geojs.io", "https://get.geojs.io/v1/ip/geo.json",
                _flat("city", "country_code", "latitude", "longitude", failed=_too_coarse)),
    GeoProvider("ip.guide", "https://ip.guide/", _normalize_ip_guide),
    GeoProvider("ipapi.is", "https://api.ipapi.is/",
                _flat("city", "country", "lat", "lon", failed=lambda d: "error" in d)),
    GeoProvider("ip.sb", "https://api.ip.sb/geoip",
                _flat("city", "country_code", "latitude", "longitude")),
    GeoProvider("geoiplookup.io", "https://json.geoiplookup.io/",
                _flat("city", "country_code", "latitude", "longitude",
                      failed=lambda d: d.get("success") is False)),
)


# ── Shared state: Redis when it answers, this process otherwise ────────────────

_local: dict[str, tuple[int, float]] = {}
_local_lock = threading.Lock()


def _redis():
    """The shared Redis handle, or None. Never raises: rotation must work without it."""
    try:
        from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client

        return shared_redis_client()
    except Exception:
        return None


def _incr(key: str, ttl: int) -> int:
    """Increment a counter that expires `ttl` seconds after its first increment."""
    client = _redis()
    if client is not None:
        try:
            count = int(client.incr(key))
            if count == 1 or int(client.ttl(key)) < 0:
                client.expire(key, ttl)
            return count
        except Exception as e:
            log_debug(f"Proxy exit geo state in Redis unavailable: {type(e).__name__}")
    now = time.monotonic()
    with _local_lock:
        count, expires = _local.get(key, (0, 0.0))
        if expires <= now:
            count, expires = 0, now + ttl
        _local[key] = (count + 1, expires)
        return count + 1


def _mark(key: str, ttl: int) -> None:
    """Set a flag that clears itself after `ttl` seconds."""
    ttl = max(int(ttl), 1)
    with _local_lock:
        _local[key] = (1, time.monotonic() + ttl)
    client = _redis()
    if client is not None:
        try:
            client.set(key, "1", ex=ttl)
        except Exception as e:
            log_debug(f"Proxy exit geo state in Redis unavailable: {type(e).__name__}")


def _is_marked(key: str) -> bool:
    """True while the flag is set. Redis is the authority while it answers, else this process."""
    client = _redis()
    if client is not None:
        try:
            return bool(client.exists(key))
        except Exception as e:
            log_debug(f"Proxy exit geo state in Redis unavailable: {type(e).__name__}")
    with _local_lock:
        _, expires = _local.get(key, (0, 0.0))
    return expires > time.monotonic()


def _clear(key: str) -> None:
    with _local_lock:
        _local.pop(key, None)
    client = _redis()
    if client is not None:
        try:
            client.delete(key)
        except Exception as e:
            log_debug(f"Proxy exit geo state in Redis unavailable: {type(e).__name__}")


def _cooldown_key(name: str) -> str:
    return f"{_KEY_PREFIX}cooldown:{name}"


def _strikes_key(name: str) -> str:
    return f"{_KEY_PREFIX}strikes:{name}"


def _strike(name: str) -> None:
    """Count one unusable ANSWER; park the provider after `STRIKE_THRESHOLD` of them."""
    if _incr(_strikes_key(name), STRIKE_WINDOW_SECONDS) >= STRIKE_THRESHOLD:
        _mark(_cooldown_key(name), STRIKE_COOLDOWN_SECONDS)
        _clear(_strikes_key(name))


def _retry_after_seconds(response: requests.Response) -> int:
    """The cooldown a 429 asks for: `Retry-After` in seconds, else the default, capped."""
    try:
        seconds = int(float(str(response.headers.get("Retry-After")).strip()))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return DEFAULT_COOLDOWN_SECONDS
    return min(max(seconds, 1), MAX_COOLDOWN_SECONDS)


# ── The lookup ────────────────────────────────────────────────────────────────

def _requests_proxy_url(proxy_url: str) -> str:
    """socks5 resolves the lookup host at the proxy (`socks5h`), so DNS leaves from the exit too."""
    return "socks5h" + proxy_url[len("socks5"):] if proxy_url.startswith("socks5://") else proxy_url


def _plan(override_url: Optional[str]) -> list[GeoProvider]:
    """The providers in the order to try them: the operator override, then the rotated registry.

    An override that IS a registry URL is that provider (same normalizer, same cooldown), tried
    once. Any other override is read with `_normalize_generic` and named by host only, because its
    query string may carry a key.
    """
    start = (_incr(_CURSOR_KEY, _CURSOR_TTL_SECONDS) - 1) % len(PROVIDERS)
    rotated = list(PROVIDERS[start:] + PROVIDERS[:start])
    if not override_url:
        return rotated
    wanted = override_url.rstrip("/")
    first = next((p for p in PROVIDERS if p.url.rstrip("/") == wanted), None)
    if first is None:
        first = GeoProvider(f"override:{urlparse(override_url).hostname or 'unknown'}",
                            override_url, _normalize_generic)
    return [first] + [p for p in rotated if p is not first]


def _attempt(provider: GeoProvider, route: str, timeout: float) -> tuple[Optional[ExitGeo], str]:
    """One request through the proxy. Returns the geo (or None) and a short reason for the log."""
    try:
        response = requests.get(provider.url, proxies={"http": route, "https": route},
                                timeout=timeout, allow_redirects=False, headers=_HEADERS)
    except Exception as e:
        reason = type(e).__name__
        log_debug(f"Proxy exit geo attempt failed: {reason}", api_provider=provider.name)
        return None, reason
    status = response.status_code
    if status == 429:
        _mark(_cooldown_key(provider.name), _retry_after_seconds(response))
        log_debug("Proxy exit geo provider rate limited", api_provider=provider.name, http_status=status)
        return None, "429"
    if status != 200:
        _strike(provider.name)
        log_debug("Proxy exit geo provider answered non-200", api_provider=provider.name,
                  http_status=status)
        return None, str(status)
    try:
        data = response.json()
        geo = provider.normalize(data) if isinstance(data, dict) else None
    except Exception as e:
        geo = None
        log_debug(f"Proxy exit geo answer unparseable: {type(e).__name__}", api_provider=provider.name)
    if geo is not None and _is_country_level(geo):
        log_debug("Proxy exit geo answer is country-level", api_provider=provider.name)
        geo = None
    if geo is None:
        _strike(provider.name)
        return None, "unreadable"
    _clear(_strikes_key(provider.name))
    return dataclasses.replace(geo, provider=provider.name), "ok"


def lookup(proxy_url: str, *, timeout: float, override_url: Optional[str] = None,
           avoid_provider: Optional[str] = None) -> Optional[ExitGeo]:
    """Ask the rotated endpoints, THROUGH the proxy, where its exit IP is.

    Args:
        proxy_url: The user's decrypted proxy URL.
        timeout: Seconds per attempt. The whole lookup is bounded by `MAX_ATTEMPTS * timeout`.
        override_url: An operator-chosen endpoint to try before the registry, or None.
        avoid_provider: A provider name to skip, so a confirming lookup is an independent answer.

    Returns:
        The first readable exit location (`provider` names who gave it), or None when no
        provider could answer: unknown is the answer, not an error.
    """
    route = _requests_proxy_url(proxy_url)
    started = time.monotonic()
    budget = timeout * MAX_ATTEMPTS
    attempts = 0
    outcomes: list[str] = []
    for provider in _plan(override_url):
        if avoid_provider and provider.name == avoid_provider:
            continue
        remaining = budget - (time.monotonic() - started)
        if attempts >= MAX_ATTEMPTS or remaining <= 0:
            break
        if _is_marked(_cooldown_key(provider.name)):
            outcomes.append(f"{provider.name}=cooling_down")
            continue
        attempts += 1
        geo, reason = _attempt(provider, route, min(timeout, remaining))
        if geo is not None:
            return geo
        outcomes.append(f"{provider.name}={reason}")
    log_info("Proxy exit location unreadable: no geolocation provider answered",
             attempts=attempts, providers=", ".join(outcomes) or "none")
    return None
