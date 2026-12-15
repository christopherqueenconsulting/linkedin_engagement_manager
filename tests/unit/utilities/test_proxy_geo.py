"""Unit tests for `utilities/proxy_geo.py`: the rotating exit-geo lookup. All I/O is mocked."""

import dataclasses
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from cqc_lem.utilities import proxy_geo as pg

pytestmark = pytest.mark.unit

_URL = "http://alice:s3cret@proxy.example.net:8080"
_REDIS = "cqc_lem.utilities.linkedin.rate_limit.shared_redis_client"

def _boston(country):
    return pg.ExitGeo(city="Boston", country=country, latitude=pytest.approx(42.36, abs=0.01),
                      longitude=pytest.approx(-71.06, abs=0.01))


# Real response shapes, captured by curl from the production VPS directly (no proxy) on 2026-12-07.
# Only fields that do not identify the host (IP, hostname, ISP/ASN) are kept; every location field
# the normalizers read is verbatim, including the types (geojs.io sends numbers as strings).
BODIES = {
    "ipapi.co": {"version": "IPv6", "city": "Boston", "region": "Massachusetts", "region_code": "MA",
                 "country": "US", "country_name": "United States", "country_code": "US",
                 "postal": "02284", "latitude": 42.35843, "longitude": -71.05977,
                 "timezone": "America/New_York"},
    "ip-api.com": {"status": "success", "country": "United States", "countryCode": "US",
                   "region": "MA", "regionName": "Massachusetts", "city": "Boston", "zip": "02112",
                   "lat": 42.3602, "lon": -71.0594, "timezone": "America/New_York"},
    "ipinfo.io": {"city": "Boston", "region": "Massachusetts", "country": "US",
                  "loc": "42.3584,-71.0598", "postal": "02108", "timezone": "America/New_York"},
    "ipwho.is": {"success": True, "type": "IPv6", "continent": "North America",
                 "country": "United States", "country_code": "US", "region": "Massachusetts",
                 "city": "Boston", "latitude": 42.3584287, "longitude": -71.0597679},
    "freeipapi.com": {"ipVersion": 6, "latitude": 42.3601, "longitude": -71.0589,
                      "countryName": "United States", "countryCode": "US", "cityName": "Boston",
                      "regionName": "Massachusetts", "regionCode": "MA", "zipCode": "02112"},
    "geojs.io": {"accuracy": 20, "city": "Boston", "continent_code": "NA", "country": "United States",
                 "country_code": "US", "latitude": "42.3602", "longitude": "-71.0594",
                 "region": "Massachusetts", "timezone": "America/New_York"},
    "ip.guide": {"network": {"autonomous_system": {"country": "LT"}},
                 "location": {"city": "Boston", "country": "United States",
                              "timezone": "America/New_York", "latitude": 42.3602,
                              "longitude": -71.0594}},
    "ipapi.is": {"is_bogon": False, "city": "Boston", "region": "Massachusetts",
                 "country": "United States", "lat": 42.35843, "lon": -71.05977,
                 "timezone": "America/New_York"},
    "ip.sb": {"region": "Massachusetts", "region_code": "MA", "city": "Boston", "postal_code": "02112",
              "latitude": 42.3602, "continent_code": "NA", "country": "United States",
              "timezone": "America/New_York", "country_code": "US", "longitude": -71.0594},
    "geoiplookup.io": {"latitude": 42.3601, "longitude": -71.0589, "postal_code": "", "city": "Boston",
                       "country_code": "US", "country_name": "United States",
                       "region": "Massachusetts", "success": True, "premium": False},
}
# What `ExitGeo.country` reads as per provider: a code where the endpoint sends one, else the name.
_COUNTRY = {"ipapi.is": "United States", "ip.guide": "United States"}


def _resp(status=200, payload=None, headers=None, json_error=None):
    response = MagicMock()
    response.status_code = status
    response.headers = headers or {}
    if json_error:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def _serve(overrides=None, default="ok"):
    """A `requests.get` stand-in: each provider answers its real shape unless overridden.

    `overrides` maps URL -> a response or an exception to raise. `default` is "ok", or the
    response / exception every other URL gets.
    """
    overrides = overrides or {}
    by_url = {p.url: BODIES[p.name] for p in pg.PROVIDERS}
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        outcome = overrides.get(url, default)
        if isinstance(outcome, str):
            outcome = _resp(200, by_url[url])
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    get.calls = calls
    get.urls = lambda: [c[0] for c in calls]
    return get


class FakeRedis:
    """The few Redis commands `proxy_geo` uses, with no clock: a key lives until it is cleared."""

    def __init__(self):
        self.data, self.ttls, self.sets = {}, {}, []

    def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    def ttl(self, key):
        return self.ttls.get(key, -1)

    def expire(self, key, seconds):
        self.ttls[key] = seconds

    def set(self, key, value, ex=None):
        self.data[key] = value
        self.ttls[key] = ex
        self.sets.append((key, ex))

    def exists(self, key):
        return 1 if key in self.data else 0

    def delete(self, key):
        self.data.pop(key, None)
        self.ttls.pop(key, None)


@pytest.fixture(autouse=True)
def _fresh_state():
    pg._local.clear()
    yield
    pg._local.clear()


@pytest.fixture
def logs():
    with patch.object(pg, "log_debug") as debug, patch.object(pg, "log_info") as info:
        yield SimpleNamespace(debug=debug, info=info)


def _lookup(get, override=None, timeout=5.0):
    with patch.object(pg.requests, "get", side_effect=get):
        return pg.lookup(_URL, timeout=timeout, override_url=override)


def _start_at(fake, index):
    """Make the NEXT lookup's rotation start at `PROVIDERS[index]`."""
    fake.data[pg._CURSOR_KEY] = index + len(pg.PROVIDERS) * 3


class TestRegistry:
    def test_at_most_ten_unique_keyless_providers(self):
        assert 1 <= len(pg.PROVIDERS) <= 10
        assert len({p.name for p in pg.PROVIDERS}) == len(pg.PROVIDERS)
        assert len({p.url for p in pg.PROVIDERS}) == len(pg.PROVIDERS)
        # No query string means no key or token can live in the registry.
        assert all("?" not in p.url and p.url.startswith(("https://", "http://"))
                   for p in pg.PROVIDERS)

    def test_every_provider_has_a_captured_response_below(self):
        assert {p.name for p in pg.PROVIDERS} == set(BODIES)

    @pytest.mark.parametrize("provider", pg.PROVIDERS, ids=lambda p: p.name)
    def test_normalizer_reads_the_real_response_shape(self, provider):
        geo = provider.normalize(BODIES[provider.name])
        assert geo == _boston(_COUNTRY.get(provider.name, "US"))

    @pytest.mark.parametrize("name,body", [
        ("ipapi.co", {"error": True, "reason": "RateLimited"}),
        ("ip-api.com", {"status": "fail", "message": "reserved range"}),
        ("ipinfo.io", {"bogon": True}),
        ("ipwho.is", {"success": False, "message": "You've hit the monthly limit"}),
        ("freeipapi.com", {"message": "Too many requests"}),
        ("geojs.io", {}),
        ("ip.guide", {"location": "elsewhere"}),
        ("ip.guide", {}),
        ("ipapi.is", {"error": "Rate limit exceeded"}),
        ("ip.sb", {"code": 403}),
        ("geoiplookup.io", {"success": False, "error": "limit"}),
    ])
    def test_normalizer_reads_an_error_body_as_unknown(self, name, body):
        provider = next(p for p in pg.PROVIDERS if p.name == name)
        assert provider.normalize(body) is None

    def test_non_numeric_coordinates_are_dropped(self):
        provider = next(p for p in pg.PROVIDERS if p.name == "geojs.io")
        geo = provider.normalize({"city": "Austin", "country_code": "US",
                                  "latitude": "nan", "longitude": "x"})
        assert geo.city == "Austin" and geo.latitude is None and geo.longitude is None

    def test_ipinfo_without_a_comma_has_no_coordinates(self):
        provider = next(p for p in pg.PROVIDERS if p.name == "ipinfo.io")
        geo = provider.normalize({"city": "Leeds", "country": "GB", "loc": "53.8"})
        assert geo.city == "Leeds" and geo.latitude == 53.8 and geo.longitude is None

    def test_city_and_country_are_length_capped(self):
        provider = next(p for p in pg.PROVIDERS if p.name == "geojs.io")
        geo = provider.normalize({"city": "c" * 300, "country_code": "k" * 300})
        assert len(geo.city) == 100 and len(geo.country) == 64


class TestGenericNormalizer:
    """The operator override has always understood both ipapi.co and ip-api.com field names."""

    def test_ipapi_names(self):
        geo = pg._normalize_generic({"city": "Austin", "country_code": "US", "country": "US",
                                     "latitude": 30.2, "longitude": -97.7})
        assert geo == pg.ExitGeo("Austin", "US", 30.2, -97.7)

    def test_ip_api_names(self):
        geo = pg._normalize_generic({"city": "Leeds", "countryCode": "GB", "lat": "53.8", "lon": "-1.5"})
        assert geo == pg.ExitGeo("Leeds", "GB", 53.8, -1.5)

    @pytest.mark.parametrize("body", [{"error": True}, {"ip": "1.2.3.4"}])
    def test_unreadable_is_unknown(self, body):
        assert pg._normalize_generic(body) is None


class TestRetryAfter:
    @pytest.mark.parametrize("header,expected", [
        ("120", 120), (" 30 ", 30), ("0", 1), ("-5", 1), ("999999", pg.MAX_COOLDOWN_SECONDS),
        (None, pg.DEFAULT_COOLDOWN_SECONDS), ("", pg.DEFAULT_COOLDOWN_SECONDS),
        ("Wed, 21 Oct 2026 07:28:00 GMT", pg.DEFAULT_COOLDOWN_SECONDS),
        ("inf", pg.DEFAULT_COOLDOWN_SECONDS),
    ])
    def test_seconds(self, header, expected):
        headers = {} if header is None else {"Retry-After": header}
        assert pg._retry_after_seconds(_resp(429, headers=headers)) == expected

    def test_a_response_with_no_headers_object_gets_the_default(self):
        assert pg._retry_after_seconds(SimpleNamespace()) == pg.DEFAULT_COOLDOWN_SECONDS


class TestRotation:
    def test_successive_lookups_start_at_different_providers(self):
        get = _serve()
        for _ in range(3):
            assert _lookup(get) is not None
        assert get.urls() == [pg.PROVIDERS[0].url, pg.PROVIDERS[1].url, pg.PROVIDERS[2].url]

    def test_every_provider_gets_a_turn_and_the_cursor_wraps(self):
        get = _serve()
        for _ in range(len(pg.PROVIDERS) + 1):
            _lookup(get)
        assert get.urls()[:len(pg.PROVIDERS)] == [p.url for p in pg.PROVIDERS]
        assert get.urls()[-1] == pg.PROVIDERS[0].url

    def test_a_failure_moves_on_to_the_next_provider_in_rotated_order(self):
        get = _serve({pg.PROVIDERS[0].url: _resp(500)})
        geo = _lookup(get)
        assert geo is not None
        assert get.urls() == [pg.PROVIDERS[0].url, pg.PROVIDERS[1].url]

    def test_order_wraps_round_the_end_of_the_registry(self):
        fake = FakeRedis()
        _start_at(fake, len(pg.PROVIDERS) - 1)
        get = _serve(default=requests.ConnectionError("down"))
        with patch(_REDIS, return_value=fake):
            _lookup(get)
        assert get.urls() == [pg.PROVIDERS[-1].url, pg.PROVIDERS[0].url, pg.PROVIDERS[1].url,
                              pg.PROVIDERS[2].url]

    def test_cursor_lives_in_redis_so_processes_share_it(self):
        fake = FakeRedis()
        get = _serve()
        with patch(_REDIS, return_value=fake):
            _lookup(get)
            _lookup(get)
        assert fake.data[pg._CURSOR_KEY] == 2
        assert fake.ttls[pg._CURSOR_KEY] == pg._CURSOR_TTL_SECONDS
        assert get.urls() == [pg.PROVIDERS[0].url, pg.PROVIDERS[1].url]

    def test_the_request_is_the_exit_ip_alone(self):
        get = _serve()
        _lookup(get, timeout=2.5)
        url, kwargs = get.calls[0]
        assert kwargs["proxies"] == {"http": _URL, "https": _URL}
        assert kwargs["timeout"] == 2.5 and kwargs["allow_redirects"] is False
        assert kwargs["headers"] == {"Accept": "application/json", "User-Agent": "proxy-exit-check/1.0"}

    def test_socks5_resolves_dns_at_the_exit(self):
        get = _serve()
        with patch.object(pg.requests, "get", side_effect=get):
            pg.lookup("socks5://u:p@proxy.example.net:1080", timeout=5.0)
        assert get.calls[0][1]["proxies"]["https"] == "socks5h://u:p@proxy.example.net:1080"


class TestCooldown:
    def test_a_429_parks_the_provider_for_its_retry_after(self):
        fake = FakeRedis()
        first = pg.PROVIDERS[0]
        get = _serve({first.url: _resp(429, headers={"Retry-After": "120"})})
        with patch(_REDIS, return_value=fake):
            assert _lookup(get) is not None
        assert (pg._cooldown_key(first.name), 120) in fake.sets

    def test_without_retry_after_the_default_cooldown_applies(self):
        fake = FakeRedis()
        get = _serve({pg.PROVIDERS[0].url: _resp(429)})
        with patch(_REDIS, return_value=fake):
            _lookup(get)
        assert (pg._cooldown_key(pg.PROVIDERS[0].name), pg.DEFAULT_COOLDOWN_SECONDS) in fake.sets

    def test_a_parked_provider_is_skipped_by_the_next_lookup(self):
        fake = FakeRedis()
        first = pg.PROVIDERS[0]
        with patch(_REDIS, return_value=fake):
            _lookup(_serve({first.url: _resp(429)}))
            _start_at(fake, 0)
            second = _serve()
            assert _lookup(second) is not None
        assert first.url not in second.urls()
        assert second.urls() == [pg.PROVIDERS[1].url]

    def test_the_cooldown_ends_in_process_when_its_time_is_up(self):
        clock = [1000.0]
        fake_time = SimpleNamespace(monotonic=lambda: clock[0])
        first = pg.PROVIDERS[0]
        with patch.object(pg, "time", fake_time):
            _lookup(_serve({first.url: _resp(429, headers={"Retry-After": "60"})}))
            ids = []
            for elapsed in (30.0, 61.0):
                clock[0] = 1000.0 + elapsed
                pg._local[pg._CURSOR_KEY] = (len(pg.PROVIDERS) * 5, clock[0] + 99)
                get = _serve()
                _lookup(get)
                ids.append(first.url in get.urls())
        assert ids == [False, True]

    def test_every_provider_parked_returns_none_without_a_request(self, logs):
        for provider in pg.PROVIDERS:
            pg._mark(pg._cooldown_key(provider.name), 600)
        get = _serve()
        assert _lookup(get) is None
        assert get.calls == []
        logs.info.assert_called_once()
        assert logs.info.call_args.kwargs["attempts"] == 0
        assert "ipapi.co=cooling_down" in logs.info.call_args.kwargs["providers"]

    def test_three_unusable_answers_park_a_provider(self):
        fake = FakeRedis()
        first = pg.PROVIDERS[0]
        with patch(_REDIS, return_value=fake):
            for _ in range(pg.STRIKE_THRESHOLD):
                _start_at(fake, 0)
                _lookup(_serve({first.url: _resp(503)}))
            assert fake.exists(pg._cooldown_key(first.name))
            assert (pg._cooldown_key(first.name), pg.STRIKE_COOLDOWN_SECONDS) in fake.sets
            assert not fake.exists(pg._strikes_key(first.name))

    def test_below_the_threshold_nothing_is_parked(self):
        fake = FakeRedis()
        first = pg.PROVIDERS[0]
        with patch(_REDIS, return_value=fake):
            for _ in range(pg.STRIKE_THRESHOLD - 1):
                _start_at(fake, 0)
                _lookup(_serve({first.url: _resp(503)}))
            assert not fake.exists(pg._cooldown_key(first.name))

    def test_a_good_answer_clears_the_strikes(self):
        first = pg.PROVIDERS[0]
        for answer in (_resp(503), _resp(503), "ok", _resp(503), _resp(503)):
            pg._local[pg._CURSOR_KEY] = (len(pg.PROVIDERS) * 5, 10 ** 12)
            _lookup(_serve({first.url: answer}))
        assert not pg._is_marked(pg._cooldown_key(first.name))

    def test_transport_errors_are_never_strikes(self):
        # A dead proxy looks identical to a dead provider, and counting it would park the provider
        # for every other user.
        first = pg.PROVIDERS[0]
        for _ in range(pg.STRIKE_THRESHOLD + 2):
            pg._local[pg._CURSOR_KEY] = (len(pg.PROVIDERS) * 5, 10 ** 12)
            _lookup(_serve({first.url: requests.ConnectTimeout("t")}))
        assert not pg._is_marked(pg._cooldown_key(first.name))
        assert pg._strikes_key(first.name) not in pg._local

    @pytest.mark.parametrize("answer", [
        _resp(200, ["not", "a", "dict"]),
        _resp(200, {"ip": "1.2.3.4"}),
        _resp(200, json_error=ValueError("not json")),
    ])
    def test_a_200_with_no_location_counts_as_a_strike_and_moves_on(self, answer):
        first = pg.PROVIDERS[0]
        get = _serve({first.url: answer})
        assert _lookup(get) is not None
        assert get.urls() == [first.url, pg.PROVIDERS[1].url]
        assert pg._local[pg._strikes_key(first.name)][0] == 1


class TestRedisDown:
    def test_no_redis_still_rotates_in_process(self):
        with patch(_REDIS, return_value=None):
            get = _serve()
            for _ in range(2):
                assert _lookup(get) is not None
        assert get.urls() == [pg.PROVIDERS[0].url, pg.PROVIDERS[1].url]

    def test_cooldown_works_without_redis(self):
        with patch(_REDIS, return_value=None):
            _lookup(_serve({pg.PROVIDERS[0].url: _resp(429)}))
            pg._local[pg._CURSOR_KEY] = (len(pg.PROVIDERS) * 5, 10 ** 12)
            get = _serve()
            _lookup(get)
        assert pg.PROVIDERS[0].url not in get.urls()

    def test_a_redis_handle_that_raises_falls_back_and_nothing_escapes(self, logs):
        broken = MagicMock()
        for command in ("incr", "ttl", "expire", "set", "exists", "delete"):
            getattr(broken, command).side_effect = ConnectionError("redis://:hunter2@cache:6379")
        get = _serve({pg.PROVIDERS[0].url: _resp(429)})
        with patch(_REDIS, return_value=broken):
            assert _lookup(get) is not None
            pg._local[pg._CURSOR_KEY] = (len(pg.PROVIDERS) * 5, 10 ** 12)
            again = _serve()
            assert _lookup(again) is not None
        assert pg.PROVIDERS[0].url not in again.urls()
        assert "hunter2" not in repr(logs.debug.call_args_list)

    def test_resolving_the_handle_raising_is_the_same_as_no_redis(self):
        with patch(_REDIS, side_effect=RuntimeError("boom")):
            assert _lookup(_serve()) is not None


class TestAllFail:
    def test_returns_none_with_one_info_line_and_no_exception_text(self, logs):
        secret_laden = requests.ConnectionError(f"HTTPSConnectionPool via {_URL} failed")
        get = _serve(default=secret_laden)
        assert _lookup(get) is None
        assert len(get.calls) == pg.MAX_ATTEMPTS
        logs.info.assert_called_once()
        message = logs.info.call_args.args[0]
        context = logs.info.call_args.kwargs
        assert context["attempts"] == pg.MAX_ATTEMPTS
        assert context["providers"] == ", ".join(
            f"{p.name}=ConnectionError" for p in pg.PROVIDERS[:pg.MAX_ATTEMPTS])
        everything = repr(logs.info.call_args_list) + repr(logs.debug.call_args_list)
        for leaked in ("s3cret", "alice", "proxy.example.net", "HTTPSConnectionPool"):
            assert leaked not in everything
        assert "ConnectionError" in repr(logs.debug.call_args_list)
        assert message.startswith("Proxy exit location unreadable")

    def test_each_failed_attempt_is_a_debug_line_naming_the_provider_and_status(self, logs):
        get = _serve(default=_resp(503))
        _lookup(get)
        statuses = [(c.kwargs["api_provider"], c.kwargs["http_status"])
                    for c in logs.debug.call_args_list]
        assert statuses == [(p.name, 503) for p in pg.PROVIDERS[:pg.MAX_ATTEMPTS]]

    def test_a_429_reason_is_listed_in_the_one_info_line(self, logs):
        get = _serve(default=_resp(429))
        assert _lookup(get) is None
        assert logs.info.call_args.kwargs["providers"].startswith("ipapi.co=429, ip-api.com=429")

    def test_nothing_is_logged_above_info_and_no_warning_helper_is_imported(self):
        assert not hasattr(pg, "log_warning") and not hasattr(pg, "log_error")

    def test_success_logs_no_info_line(self, logs):
        assert _lookup(_serve()) is not None
        logs.info.assert_not_called()


class TestBoundedWallTime:
    def test_attempts_stop_when_the_budget_is_spent_and_the_last_is_clamped(self):
        clock = [0.0]
        timeouts = []

        def slow_get(url, **kwargs):
            timeouts.append(kwargs["timeout"])
            clock[0] += 9.0
            raise requests.Timeout("slow")

        with patch.object(pg, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            assert _lookup(slow_get, timeout=5.0) is None
        # Budget is MAX_ATTEMPTS * 5 = 20s: 0s -> 5, 9s -> 5, 18s -> the 2s that is left, 27s -> stop.
        assert timeouts == [5.0, 5.0, 2.0]


class TestOverride:
    _OVERRIDE = "https://geo.example.org/json?token=TOPSECRET"

    def test_the_override_is_tried_first_and_read_with_the_generic_normalizer(self):
        get = _serve({self._OVERRIDE: _resp(200, {"city": "Leeds", "countryCode": "GB",
                                                  "lat": "53.8", "lon": "-1.5"})})
        geo = _lookup(get, override=self._OVERRIDE)
        assert geo == pg.ExitGeo("Leeds", "GB", 53.8, -1.5, "override:geo.example.org")
        assert get.urls() == [self._OVERRIDE]

    def test_a_failing_override_falls_through_to_the_rotation(self):
        get = _serve({self._OVERRIDE: _resp(500)})
        assert _lookup(get, override=self._OVERRIDE) is not None
        assert get.urls() == [self._OVERRIDE, pg.PROVIDERS[0].url]

    def test_an_override_naming_a_registry_provider_is_that_provider_tried_once(self):
        get = _serve({pg.PROVIDERS[3].url: _resp(500)}, default=requests.ConnectionError("x"))
        assert _lookup(get, override="https://ipwho.is") is None
        urls = get.urls()
        assert urls[0] == pg.PROVIDERS[3].url
        assert len(urls) == len(set(urls))

    def test_a_registry_override_uses_the_registry_normalizer(self):
        ipinfo = next(p for p in pg.PROVIDERS if p.name == "ipinfo.io")
        get = _serve()
        geo = _lookup(get, override=ipinfo.url)
        assert get.urls() == [ipinfo.url]
        assert geo == dataclasses.replace(_boston("US"), provider="ipinfo.io")

    def test_the_override_is_named_by_host_only_in_logs_and_state(self, logs):
        get = _serve({self._OVERRIDE: _resp(429)})
        _lookup(get, override=self._OVERRIDE)
        assert any("override:geo.example.org" in key for key in pg._local)
        assert "TOPSECRET" not in repr(logs.debug.call_args_list) + repr(pg._local)

    def test_a_429_from_the_override_parks_it(self):
        get = _serve({self._OVERRIDE: _resp(429)})
        _lookup(get, override=self._OVERRIDE)
        again = _serve({self._OVERRIDE: _resp(200, {"city": "Leeds"})})
        _lookup(again, override=self._OVERRIDE)
        assert self._OVERRIDE not in again.urls()

    def test_an_unparseable_override_host_is_still_named(self):
        plan = pg._plan("not a url")
        assert plan[0].name == "override:unknown" and plan[0].url == "not a url"


# Captured from geojs.io on 2026-12-14 for a Boston exit: the US country centroid, accuracy in km.
GEOJS_CENTROID = {"accuracy": 1000, "city": "", "country": "United States", "country_code": "US",
                  "latitude": "37.751", "longitude": "-97.822", "timezone": "America/Chicago"}


class TestCountryLevelAnswers:
    _GEOJS = next(p for p in pg.PROVIDERS if p.name == "geojs.io")

    def test_a_wide_accuracy_radius_is_unreadable(self):
        assert self._GEOJS.normalize(GEOJS_CENTROID) is None

    def test_a_city_level_accuracy_is_kept(self):
        assert self._GEOJS.normalize({**BODIES["geojs.io"], "accuracy": 50}) is not None

    def test_a_centroid_with_no_accuracy_field_is_rejected_and_strikes_the_provider(self):
        centroid = {"city": "", "country_code": "US", "ip": "x", "latitude": 37.751, "longitude": -97.822}
        get = _serve({self._GEOJS.url: _resp(200, centroid)})
        with patch.object(pg.requests, "get", side_effect=get):
            geo, reason = pg._attempt(self._GEOJS, _URL, 5.0)
        assert geo is None and reason == "unreadable"

    def test_lookup_skips_the_centroid_and_uses_the_next_provider(self):
        _start_at_geojs = pg.PROVIDERS.index(self._GEOJS)
        fake = FakeRedis()
        _start_at(fake, _start_at_geojs)
        get = _serve({self._GEOJS.url: _resp(200, GEOJS_CENTROID)})
        with patch(_REDIS, return_value=fake):
            geo = _lookup(get)
        assert geo is not None and geo.city == "Boston"
        assert geo.provider == pg.PROVIDERS[_start_at_geojs + 1].name

    def test_a_missing_or_garbage_accuracy_is_not_a_reason_to_reject(self):
        assert self._GEOJS.normalize({**BODIES["geojs.io"], "accuracy": "n/a"}) is not None

    def test_geo_with_no_coordinates_is_not_country_level(self):
        assert not pg._is_country_level(pg.ExitGeo("Leeds", "GB", None, None))


class TestAvoidProvider:
    def test_the_avoided_provider_is_never_asked_and_the_answer_names_its_source(self):
        get = _serve()
        with patch.object(pg.requests, "get", side_effect=get):
            geo = pg.lookup(_URL, timeout=5.0, avoid_provider=pg.PROVIDERS[0].name)
        assert pg.PROVIDERS[0].url not in get.urls()
        assert geo.provider != pg.PROVIDERS[0].name and geo.provider is not None
