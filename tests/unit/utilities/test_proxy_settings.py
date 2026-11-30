"""Unit tests for `utilities/proxy_settings.py` (per-user proxy plan, PR 1). All I/O is mocked."""

import socket
from unittest.mock import MagicMock, patch

import pytest
import requests

from cqc_lem.utilities import proxy_settings as ps

pytestmark = pytest.mark.unit

_URL = "http://alice:s3cret@proxy.example.net:8080"


class TestProviderSettings:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("PROXY_SIGNUP_URL", raising=False)
        monkeypatch.delenv("PROXY_PROVIDER_NAME", raising=False)
        assert ps.proxy_signup_url() == "https://bestproxy.com/"
        assert ps.proxy_provider_name() == "BestProxy"

    def test_read_at_call_time(self, monkeypatch):
        monkeypatch.setenv("PROXY_SIGNUP_URL", " https://p.example/ ")
        monkeypatch.setenv("PROXY_PROVIDER_NAME", "P")
        assert ps.proxy_signup_url() == "https://p.example/"
        assert ps.proxy_provider_name() == "P"


class TestAssembleProxyUrl:
    def test_with_credentials(self):
        assert ps.assemble_proxy_url("http", "Proxy.Example.net", 8080, "alice", "s3cret") == _URL

    def test_credentials_are_percent_encoded(self):
        url = ps.assemble_proxy_url("http", "proxy.example.net", 1080, "a@b", "p:w/d")
        assert url == "http://a%40b:p%3Aw%2Fd@proxy.example.net:1080"

    def test_allowlisted_socks5_is_accepted(self):
        assert ps.assemble_proxy_url("SOCKS5", "proxy.example.net", 1080, None, None) == \
            "socks5://proxy.example.net:1080"

    @pytest.mark.parametrize("user,secret", [("alice", "s3cret"), ("alice", None)])
    def test_credentialed_socks5_is_refused(self, user, secret):
        # Neither Chrome nor the forwarder can authenticate to SOCKS, so it could never carry a
        # session; storing it would only let a TCP-accept test call it verified.
        with pytest.raises(ps.ProxyInputError, match="socks5"):
            ps.assemble_proxy_url("socks5", "proxy.example.net", 1080, user, secret)

    def test_allowlisted_proxy_has_no_credentials(self):
        assert ps.assemble_proxy_url("https", "8.8.8.8", 443, "", "") == "https://8.8.8.8:443"
        assert ps.assemble_proxy_url("http", "8.8.4.4", 3128, None, None) == "http://8.8.4.4:3128"

    def test_username_without_password(self):
        assert ps.assemble_proxy_url("http", "proxy.example.net", 80, "alice", None) == \
            "http://alice@proxy.example.net:80"

    @pytest.mark.parametrize("protocol,host,port,user,secret", [
        ("ftp", "proxy.example.net", 80, None, None),
        ("http", "redis", 6379, None, None),
        ("http", "litellm.internal", 4000, None, None),
        ("http", "box.local", 80, None, None),
        ("http", "10.0.0.5", 80, None, None),
        ("http", "127.0.0.1", 80, None, None),
        ("http", "169.254.169.254", 80, None, None),
        ("http", "203.0.113.9", 80, None, None),
        ("http", "::1", 80, None, None),
        ("http", "bad host.example", 80, None, None),
        ("http", "-bad.example", 80, None, None),
        ("http", "", 80, None, None),
        ("http", "proxy.example.net", 0, None, None),
        ("http", "proxy.example.net", 65536, None, None),
        ("http", "proxy.example.net", True, None, None),
        ("http", "proxy.example.net", 80, None, "orphan-password"),
        ("http", "proxy.example.net", 80, "a\nb", "x"),
        ("http", "proxy.example.net", 80, "u" * 129, "x"),
    ])
    def test_rejected(self, protocol, host, port, user, secret):
        with pytest.raises(ps.ProxyInputError):
            ps.assemble_proxy_url(protocol, host, port, user, secret)

    def test_too_long_to_store(self):
        host = ".".join(["a" * 60] * 4) + ".net"
        with pytest.raises(ps.ProxyInputError, match="too long"):
            ps.assemble_proxy_url("http", host, 8080, "u" * 128, "p" * 60)

    def test_error_messages_never_echo_the_password(self):
        with pytest.raises(ps.ProxyInputError) as err:
            ps.assemble_proxy_url("http", "proxy.example.net", 80, "a\x00", "s3cret")
        assert "s3cret" not in str(err.value)


class TestDescribeProxyUrl:
    def test_never_returns_credentials(self):
        assert ps.describe_proxy_url(_URL) == {"protocol": "http", "host": "proxy.example.net",
                                               "port": 8080}

    def test_unparseable_port_reads_as_nothing(self):
        assert ps.describe_proxy_url("http://h.example:notaport") == {
            "protocol": None, "host": None, "port": None}


def _addrinfo(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]


class TestHostIsPublic:
    def test_public(self):
        with patch.object(ps.socket, "getaddrinfo", return_value=_addrinfo("8.8.8.8")):
            assert ps.host_is_public("proxy.example.net") is True

    def test_any_private_address_refuses(self):
        with patch.object(ps.socket, "getaddrinfo", return_value=_addrinfo("8.8.8.8", "10.0.0.5")):
            assert ps.host_is_public("proxy.example.net") is False

    def test_unresolvable_refuses(self):
        with patch.object(ps.socket, "getaddrinfo", side_effect=socket.gaierror("nx")):
            assert ps.host_is_public("proxy.example.net") is False

    def test_no_addresses_or_no_host_refuses(self):
        with patch.object(ps.socket, "getaddrinfo", return_value=[]):
            assert ps.host_is_public("proxy.example.net") is False
        assert ps.host_is_public(None) is False

    def test_garbage_address_refuses(self):
        with patch.object(ps.socket, "getaddrinfo", return_value=_addrinfo("not-an-ip")):
            assert ps.host_is_public("proxy.example.net") is False


class TestHaversine:
    def test_zero(self):
        assert ps.haversine_km(30.0, -97.0, 30.0, -97.0) == 0.0

    def test_known_distance(self):
        # Austin -> Dallas is ~293 km great-circle.
        assert 285 < ps.haversine_km(30.2672, -97.7431, 32.7767, -96.7970) < 300


def _response(status=200, payload=None, json_error=None):
    resp = MagicMock()
    resp.status_code = status
    if json_error:
        resp.json.side_effect = json_error
    else:
        resp.json.return_value = payload
    return resp


class TestLookupExitGeo:
    def test_ipapi_shape_through_the_proxy(self, monkeypatch):
        monkeypatch.delenv("PROXY_GEO_LOOKUP_URL", raising=False)
        payload = {"city": "Austin", "country_code": "US", "country": "US",
                   "latitude": 30.2, "longitude": -97.7}
        with patch.object(ps.requests, "get", return_value=_response(payload=payload)) as get:
            geo = ps.lookup_exit_geo(_URL)
        assert geo == ps.ExitGeo(city="Austin", country="US", latitude=30.2, longitude=-97.7)
        args, kwargs = get.call_args
        assert args[0] == "https://ipapi.co/json/"
        assert kwargs["proxies"] == {"http": _URL, "https": _URL}
        assert kwargs["timeout"] == 5.0 and kwargs["allow_redirects"] is False

    def test_ip_api_shape_and_configured_endpoint(self, monkeypatch):
        monkeypatch.setenv("PROXY_GEO_LOOKUP_URL", "http://ip-api.com/json")
        monkeypatch.setenv("PROXY_GEO_TIMEOUT_SECONDS", "2.5")
        payload = {"city": "Leeds", "countryCode": "GB", "lat": "53.8", "lon": "-1.5"}
        with patch.object(ps.requests, "get", return_value=_response(payload=payload)) as get:
            geo = ps.lookup_exit_geo(_URL)
        assert geo == ps.ExitGeo(city="Leeds", country="GB", latitude=53.8, longitude=-1.5)
        assert get.call_args[0][0] == "http://ip-api.com/json"
        assert get.call_args[1]["timeout"] == 2.5

    def test_socks5_resolves_dns_at_the_exit(self):
        url = "socks5://u:p@proxy.example.net:1080"
        with patch.object(ps.requests, "get", return_value=_response(payload={})) as get:
            ps.lookup_exit_geo(url)
        assert get.call_args[1]["proxies"]["https"] == "socks5h://u:p@proxy.example.net:1080"

    @pytest.mark.parametrize("response", [
        _response(status=429, payload={}),
        _response(payload={"error": True, "reason": "RateLimited"}),
        _response(payload=["not", "a", "dict"]),
        _response(payload={"ip": "1.2.3.4"}),
        _response(json_error=ValueError("not json")),
    ])
    def test_unreadable_answer_is_unknown(self, response):
        with patch.object(ps.requests, "get", return_value=response):
            assert ps.lookup_exit_geo(_URL) is None

    def test_network_failure_is_unknown(self):
        with patch.object(ps.requests, "get", side_effect=requests.ConnectionError(_URL)):
            assert ps.lookup_exit_geo(_URL) is None

    def test_non_numeric_coordinates_are_dropped(self):
        payload = {"city": "Austin", "country_code": "US", "latitude": "nan", "longitude": "x"}
        with patch.object(ps.requests, "get", return_value=_response(payload=payload)):
            geo = ps.lookup_exit_geo(_URL)
        assert geo.city == "Austin" and geo.latitude is None and geo.longitude is None


class TestRunProxyTest:
    def _run(self, probe_state, geo, home, public=True, url=_URL):
        with patch.object(ps, "host_is_public", return_value=public), \
             patch("cqc_lem.utilities.egress_probe.probe_proxy", return_value=probe_state) as probe, \
             patch.object(ps, "lookup_exit_geo", return_value=geo) as lookup:
            return ps.run_proxy_test(url, home), probe, lookup

    def test_socks5_ok_without_traffic_through_it_is_not_ok(self):
        # A SOCKS probe `ok` is only a TCP accept; with no geo answer through the proxy nothing
        # proved it carries traffic, so it must not read as verified.
        result, _, lookup = self._run("ok", None, (30.0, -97.0), url="socks5://proxy.example.net:1080")
        assert result["state"] == "unknown"
        lookup.assert_called_once_with("socks5://proxy.example.net:1080")

    def test_socks5_ok_with_a_geo_answer_through_it_stays_ok(self):
        geo = ps.ExitGeo(city="Austin", country="US", latitude=30.2, longitude=-97.7)
        result, _, _ = self._run("ok", geo, None, url="socks5://proxy.example.net:1080")
        assert result["state"] == "ok" and result["exit_city"] == "Austin"

    def test_near_home(self, monkeypatch):
        monkeypatch.delenv("PROXY_NEAR_HOME_KM", raising=False)
        geo = ps.ExitGeo(city="Round Rock", country="US", latitude=30.5083, longitude=-97.6789)
        result, probe, _ = self._run("ok", geo, (30.2672, -97.7431))
        probe.assert_called_once_with(_URL)
        assert result["state"] == "ok" and result["exit_city"] == "Round Rock"
        assert result["exit_country"] == "US"
        assert 20 < result["distance_km"] < 35 and result["near_home"] is True

    def test_far_exit_is_a_warning_not_a_failure(self, monkeypatch):
        monkeypatch.setenv("PROXY_NEAR_HOME_KM", "100")
        geo = ps.ExitGeo(city="Dallas", country="US", latitude=32.7767, longitude=-96.7970)
        result, _, _ = self._run("ok", geo, (30.2672, -97.7431))
        assert result["state"] == "ok" and result["near_home"] is False

    def test_no_login_location_leaves_distance_unknown(self):
        geo = ps.ExitGeo(city="Dallas", country="US", latitude=32.7, longitude=-96.8)
        result, _, _ = self._run("ok", geo, None)
        assert result["distance_km"] is None and result["near_home"] is None
        assert result["exit_city"] == "Dallas"

    def test_unknown_geo_fails_open(self):
        result, _, _ = self._run("ok", None, (30.0, -97.0))
        assert result == {"state": "ok", "exit_city": None, "exit_country": None,
                          "distance_km": None, "near_home": None}

    def test_failed_probe_skips_the_geo_request(self):
        result, _, lookup = self._run("auth_failed", None, (30.0, -97.0))
        assert result["state"] == "auth_failed"
        lookup.assert_not_called()

    def test_private_host_is_refused_before_any_connection(self):
        with pytest.raises(ps.ProxyInputError):
            self._run("ok", None, None, public=False)


class TestClaimProxyTest:
    _CLIENT = "cqc_lem.utilities.linkedin.rate_limit.shared_redis_client"

    def test_fails_open_without_redis(self):
        with patch(self._CLIENT, return_value=None):
            assert ps.claim_proxy_test(7) is None

    def test_fails_open_on_a_redis_error(self):
        client = MagicMock()
        client.incr.side_effect = RuntimeError("down")
        with patch(self._CLIENT, return_value=client):
            assert ps.claim_proxy_test(7) is None

    def test_first_claim_stamps_the_window(self, monkeypatch):
        monkeypatch.delenv("PROXY_TEST_MAX_PER_HOUR", raising=False)
        client = MagicMock()
        client.incr.return_value = 1
        client.ttl.return_value = -1
        with patch(self._CLIENT, return_value=client):
            assert ps.claim_proxy_test(7) is None
        client.incr.assert_called_once_with("proxy_test:7")
        client.expire.assert_called_once_with("proxy_test:7", 3600)

    def test_within_the_limit(self):
        client = MagicMock()
        client.incr.return_value = 3
        client.ttl.return_value = 1000
        with patch(self._CLIENT, return_value=client):
            assert ps.claim_proxy_test(7) is None
        client.expire.assert_not_called()

    def test_over_the_limit_reports_the_wait(self, monkeypatch):
        monkeypatch.setenv("PROXY_TEST_MAX_PER_HOUR", "2")
        client = MagicMock()
        client.incr.return_value = 3
        client.ttl.return_value = 1234
        with patch(self._CLIENT, return_value=client):
            assert ps.claim_proxy_test(7) == 1234

    def test_key_with_no_expiry_is_repaired(self):
        client = MagicMock()
        client.incr.return_value = 50
        client.ttl.return_value = -1
        with patch(self._CLIENT, return_value=client):
            assert ps.claim_proxy_test(7) == 3600
        client.expire.assert_called_once_with("proxy_test:7", 3600)

    def test_bad_limit_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("PROXY_TEST_MAX_PER_HOUR", "lots")
        client = MagicMock()
        client.incr.return_value = 6
        client.ttl.return_value = 10
        with patch(self._CLIENT, return_value=client):
            assert ps.claim_proxy_test(7) is None
