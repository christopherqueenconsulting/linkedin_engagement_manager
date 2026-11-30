"""Unit tests for apply_proxy (Selenium egress proxy wiring)."""

import base64
import io
import json
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.utilities.selenium_util import apply_proxy

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _forwarder_off(monkeypatch):
    """The legacy tests below describe the forwarder-OFF path; each forwarder test turns it on."""
    monkeypatch.delenv("PROXY_FORWARDER_HOST", raising=False)
    monkeypatch.delenv("PROXY_FORWARDER_BASE_PORT", raising=False)


def _args(options):
    return [c.args[0] for c in options.add_argument.call_args_list]


def _extension_files(b64):
    z = zipfile.ZipFile(io.BytesIO(base64.b64decode(b64)))
    return {n: z.read(n).decode() for n in z.namelist()}


def test_plain_host_port():
    opts = MagicMock()
    apply_proxy(opts, "http://10.0.0.5:8080")
    assert "--proxy-server=http://10.0.0.5:8080" in _args(opts)


def test_socks_scheme_preserved():
    opts = MagicMock()
    apply_proxy(opts, "socks5://exit.local:1080")
    assert "--proxy-server=socks5://exit.local:1080" in _args(opts)


def test_inline_credentials_stripped_from_proxy_server():
    opts = MagicMock()
    apply_proxy(opts, "http://user:secret@host.example:3128")
    # creds must NOT appear in the --proxy-server arg
    proxy_args = [a for a in _args(opts) if a.startswith("--proxy-server")]
    assert proxy_args == ["--proxy-server=http://host.example:3128"]
    assert all("secret" not in a for a in _args(opts))


@pytest.mark.parametrize("url", ["not-a-url", "http://host.example:notaport", ""])
def test_an_unroutable_url_refuses_the_session_never_unproxied(url):
    """Fail closed (per-user proxy plan): the old path dropped to direct egress here."""
    from cqc_lem.utilities.proxy import PROXY_INVALID, ProxyRequired
    opts = MagicMock()
    with patch("cqc_lem.utilities.selenium_util.log_warning") as warn, \
         pytest.raises(ProxyRequired) as refused:
        apply_proxy(opts, url, user_id=5)
    assert refused.value.state == PROXY_INVALID
    assert refused.value.user_id == 5
    assert not any(a.startswith("--proxy-server") for a in _args(opts))
    warn.assert_called_once()
    assert "host.example" not in warn.call_args.args[0]


def test_a_fault_while_applying_propagates_instead_of_going_direct():
    opts = MagicMock()
    opts.add_argument.side_effect = RuntimeError("options broke")
    with pytest.raises(RuntimeError, match="options broke"):
        apply_proxy(opts, "http://10.0.0.5:8080")


def test_default_scheme_when_missing():
    opts = MagicMock()
    apply_proxy(opts, "//bare.host:9000")
    assert "--proxy-server=http://bare.host:9000" in _args(opts)


def test_credentialed_proxy_loads_auth_extension():
    opts = MagicMock()
    apply_proxy(opts, "http://user:secret@host.example:3128")
    # host:port still passed bare (no creds); auth handled by the extension
    assert "--proxy-server=http://host.example:3128" in _args(opts)
    opts.add_encoded_extension.assert_called_once()
    b64 = opts.add_encoded_extension.call_args.args[0]
    files = _extension_files(b64)
    assert "manifest.json" in files and "background.js" in files
    manifest = json.loads(files["manifest.json"])
    assert manifest["manifest_version"] == 3
    assert "webRequestAuthProvider" in manifest["permissions"]
    assert "user" in files["background.js"] and "secret" in files["background.js"]


def test_username_only_no_extension():
    opts = MagicMock()
    apply_proxy(opts, "http://user@host.example:3128")
    assert "--proxy-server=http://host.example:3128" in _args(opts)
    opts.add_encoded_extension.assert_not_called()


def test_no_extension_for_authless_proxy():
    opts = MagicMock()
    apply_proxy(opts, "http://10.0.0.5:8080")
    opts.add_encoded_extension.assert_not_called()


def test_sticky_username_with_special_chars_embedded_safely():
    # DataImpulse sticky username carries ';' and '.' targeting params
    user = "acct__cr.us;state.florida;city.jacksonville;sessid.lem001"
    opts = MagicMock()
    apply_proxy(opts, f"http://{user}:pw123@gw.dataimpulse.com:10000")
    b64 = opts.add_encoded_extension.call_args.args[0]
    bg = _extension_files(b64)["background.js"]
    # embedded via json.dumps → the exact username string round-trips inside a JS literal
    assert json.dumps(user) in bg


# --- the proxy forwarder (#2620) -------------------------------------------------------------


def test_forwarder_on_routes_chrome_to_the_users_port_with_no_credentials(monkeypatch):
    monkeypatch.setenv("PROXY_FORWARDER_HOST", "proxy-forwarder")
    opts = MagicMock()
    apply_proxy(opts, "http://user:secret@host.example:3128", user_id=7)
    assert [a for a in _args(opts) if a.startswith("--proxy-server")] == \
        ["--proxy-server=http://proxy-forwarder:20007"]
    assert all("secret" not in a and "user" not in a for a in _args(opts))
    opts.add_encoded_extension.assert_not_called()


def test_forwarder_on_also_carries_an_authless_http_proxy(monkeypatch):
    monkeypatch.setenv("PROXY_FORWARDER_HOST", "proxy-forwarder")
    opts = MagicMock()
    apply_proxy(opts, "https://host.example:3128", user_id=2)
    assert "--proxy-server=http://proxy-forwarder:20002" in _args(opts)


def test_forwarder_on_leaves_socks_on_the_direct_path(monkeypatch):
    monkeypatch.setenv("PROXY_FORWARDER_HOST", "proxy-forwarder")
    opts = MagicMock()
    apply_proxy(opts, "socks5://exit.local:1080", user_id=7)
    assert "--proxy-server=socks5://exit.local:1080" in _args(opts)


def test_forwarder_on_without_a_user_keeps_the_legacy_path(monkeypatch):
    monkeypatch.setenv("PROXY_FORWARDER_HOST", "proxy-forwarder")
    opts = MagicMock()
    apply_proxy(opts, "http://host.example:3128")
    assert "--proxy-server=http://host.example:3128" in _args(opts)


def test_forwarder_on_an_unmappable_user_fails_closed_never_unproxied(monkeypatch):
    monkeypatch.setenv("PROXY_FORWARDER_HOST", "proxy-forwarder")
    opts = MagicMock()
    apply_proxy(opts, "http://user:secret@host.example:3128", user_id=99999)
    assert [a for a in _args(opts) if a.startswith("--proxy-server")] == \
        ["--proxy-server=http://proxy-forwarder:20000"]
    opts.add_encoded_extension.assert_not_called()
