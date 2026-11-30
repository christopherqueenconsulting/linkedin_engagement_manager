"""The per-user proxy gate (per-user proxy plan, PR 3): the account's OWN proxy, or no browser.

Replaces the zero-setup resolution tests: the `REGION_PROXIES` / `PROXY_URL` fallback chain is
retired, so those env vars must never route a user session again.
"""

from unittest.mock import patch

import pytest

from cqc_lem.utilities import proxy
from cqc_lem.utilities.db import (
    PROXY_STATE_MISSING,
    PROXY_STATE_SET,
    PROXY_STATE_UNREADABLE,
    ProxyRead,
)

pytestmark = pytest.mark.unit

_READ = "cqc_lem.utilities.proxy.read_user_proxy"
_URL = "http://u:p@home.proxy.example:3128"


def _read(state, url=None):
    return patch(_READ, return_value=ProxyRead(state=state, url=url))


class TestProxyReadiness:
    def test_a_saved_proxy_that_decrypts_is_ready(self):
        with _read(PROXY_STATE_SET, _URL):
            assert proxy.proxy_readiness(7) == proxy.PROXY_READY

    def test_no_saved_proxy_is_missing(self):
        with _read(PROXY_STATE_MISSING):
            assert proxy.proxy_readiness(7) == proxy.PROXY_MISSING

    def test_a_proxy_that_will_not_decrypt_or_a_db_fault_is_unreadable(self):
        with _read(PROXY_STATE_UNREADABLE):
            assert proxy.proxy_readiness(7) == proxy.PROXY_UNREADABLE

    def test_a_set_state_without_a_url_is_never_ready(self):
        """Fail closed on a malformed reading: `set` with nothing to route through is no proxy."""
        with _read(PROXY_STATE_SET, None):
            assert proxy.proxy_readiness(7) == proxy.PROXY_UNREADABLE

    @pytest.mark.parametrize("url", [
        "http://:3128",                      # no host
        "http://u:p@",                       # credentials, no host
        "http://home.proxy.example:notaport",  # a port that is not a number
        "http://home.proxy.example:99999",   # a port out of range
    ])
    def test_a_decryptable_url_apply_proxy_cannot_route_is_unreadable(self, url):
        """Same parser as `apply_proxy`: a URL the seam would refuse is never reported `ready`."""
        with _read(PROXY_STATE_SET, url):
            assert proxy.proxy_readiness(7) == proxy.PROXY_UNREADABLE
            with pytest.raises(proxy.ProxyRequired) as refused:
                proxy.require_user_proxy(7, "Post Comment")
        assert refused.value.state == proxy.PROXY_UNREADABLE

    def test_readiness_and_apply_proxy_share_one_parser(self):
        assert proxy.proxy_host_port(_URL) == ("home.proxy.example", 3128)
        assert proxy.proxy_host_port("http://home.proxy.example") == ("home.proxy.example", None)
        assert proxy.proxy_host_port("http://h:bad") == ("", None)
        assert proxy.proxy_host_port(None) == ("", None)

    def test_a_reader_that_raises_is_unreadable_and_warns_once(self):
        with patch(_READ, side_effect=TypeError("unset DB port")), \
             patch("cqc_lem.utilities.proxy.log_warning") as warn:
            assert proxy.proxy_readiness(7) == proxy.PROXY_UNREADABLE
        warn.assert_called_once()
        assert warn.call_args.kwargs["user_id"] == 7

    def test_no_account_is_missing_without_a_read(self):
        with patch(_READ) as read:
            assert proxy.proxy_readiness(None) == proxy.PROXY_MISSING
        read.assert_not_called()

    def test_the_retired_env_fallbacks_never_make_an_account_ready(self, monkeypatch):
        """The whole point of the plan: a shared or regional IP is not the user's home."""
        monkeypatch.setenv("REGION_PROXIES", '{"US":"http://region:3128","DEFAULT":"http://d:3128"}')
        monkeypatch.setenv("PROXY_URL", "http://global:3128")
        with _read(PROXY_STATE_MISSING):
            assert proxy.proxy_readiness(7) == proxy.PROXY_MISSING
            with pytest.raises(proxy.ProxyRequired):
                proxy.require_user_proxy(7, "Post Comment")


class TestRequireUserProxy:
    def test_returns_the_accounts_own_url(self):
        with _read(PROXY_STATE_SET, _URL):
            assert proxy.require_user_proxy(7, "Post Comment") == _URL

    @pytest.mark.parametrize("state, expected", [
        (PROXY_STATE_MISSING, "missing"),
        (PROXY_STATE_UNREADABLE, "unreadable"),
    ])
    def test_raises_proxy_required_with_the_reason(self, state, expected):
        with _read(state), pytest.raises(proxy.ProxyRequired) as refused:
            proxy.require_user_proxy(7, "Post Comment")
        assert refused.value.user_id == 7
        assert refused.value.state == expected
        assert refused.value.session_name == "Post Comment"
        assert "Post Comment" in str(refused.value)

    def test_the_message_never_carries_the_url(self):
        with _read(PROXY_STATE_UNREADABLE), pytest.raises(proxy.ProxyRequired) as refused:
            proxy.require_user_proxy(7)
        assert "proxy.example" not in str(refused.value)
        assert str(refused.value).startswith("Browser session refused")


class TestProxyRequiredIsNotAnException:
    def test_lane_except_exception_blocks_do_not_swallow_it(self):
        """A designed refusal passes through a lane's `except Exception` to the task base.

        Same as SessionDeferred: caught as an Exception, it would be logged as a failure.
        """
        assert issubclass(proxy.ProxyRequired, BaseException)
        assert not issubclass(proxy.ProxyRequired, Exception)
        with pytest.raises(proxy.ProxyRequired):
            try:
                raise proxy.ProxyRequired(1, proxy.PROXY_MISSING)
            except Exception:  # pragma: no cover - the assertion is that this never runs
                pytest.fail("ProxyRequired was caught as an Exception")


def test_the_module_has_no_fallback_resolver_left():
    """`resolve_proxy` and its env chain are gone, so nothing can re-grow a shared fallback."""
    assert not hasattr(proxy, "resolve_proxy")
    assert not hasattr(proxy, "_region_proxies")
