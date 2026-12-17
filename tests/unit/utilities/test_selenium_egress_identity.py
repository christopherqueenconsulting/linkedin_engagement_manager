"""Regression guards for the LinkedIn 429 root causes: unproxied Selenium sessions
and a pinned User-Agent that contradicts Chrome's User-Agent Client Hints.
"""

import ast
import contextlib
import pathlib
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_MOD = "cqc_lem.utilities.selenium_util"
_SRC = pathlib.Path(__file__).resolve().parents[3] / "src" / "cqc_lem"


def _proxy_url(user: str, password: str, host: str, port: int) -> str:
    """Assemble a credentialed proxy URL from parts so no literal user:pass@host
    string lives in the source — secret scanners flag that as a Basic Auth String.
    """
    return f"http://{user}:{password}@{host}:{port}"


class TestNoUserAgentOverride:
    """A hardcoded UA cannot be kept truthful: --user-agent does not update
    navigator.userAgentData / Sec-CH-UA, so any pinned string eventually contradicts the
    real Chrome build and OS. Chrome's own UA is the only self-consistent option.
    """

    def test_base_options_set_no_user_agent(self):
        from cqc_lem.utilities.selenium_util import getBaseOptions
        args = getBaseOptions().arguments
        assert not any("user-agent" in a.lower() for a in args), (
            f"a --user-agent override was reintroduced: {args}")

    def test_docker_driver_sets_no_user_agent(self):
        args = _capture_options(user_id=None).arguments
        assert not any("user-agent" in a.lower() for a in args)


class TestProxyLabel:
    def test_direct_when_no_proxy(self):
        from cqc_lem.utilities.selenium_util import _proxy_label
        assert _proxy_label(None) == "DIRECT"
        assert _proxy_label("") == "DIRECT"

    def test_host_and_port_without_credentials(self):
        from cqc_lem.utilities.selenium_util import _proxy_label
        label = _proxy_label(_proxy_url("someuser", "s3cret", "host.example", 12323))
        assert label == "host.example:12323"
        assert "s3cret" not in label and "someuser" not in label

    def test_host_only_when_no_port(self):
        from cqc_lem.utilities.selenium_util import _proxy_label
        assert _proxy_label("http://proxy.internal") == "proxy.internal"

    def test_invalid_url_does_not_raise(self):
        from cqc_lem.utilities.selenium_util import _proxy_label
        assert _proxy_label("not a url") == "invalid"


class TestMissingUserIdIsLoud:
    """A session without user_id gets no proxy, timezone, locale or geo — it egresses from
    the host's datacenter IP. That must never happen silently again.
    """

    def test_warns_when_user_id_missing(self):
        with patch(f"{_MOD}.log_warning") as warn:
            _capture_options(user_id=None)
        messages = " ".join(str(c.args[0]) for c in warn.call_args_list)
        assert "WITHOUT user_id" in messages

    def test_no_missing_user_id_warning_when_provided(self):
        geo = {"latitude": 28.5, "longitude": -81.4, "timezone": "America/New_York",
               "locale": "en-US", "country": "US"}
        with patch(f"{_MOD}.log_warning") as warn:
            _capture_options(user_id=1, geo=geo, proxy=_proxy_url("u", "p", "host.example", 9000))
        messages = " ".join(str(c.args[0]) for c in warn.call_args_list)
        assert "WITHOUT user_id" not in messages

    def test_warns_when_falling_back_to_default_coordinates(self):
        with patch(f"{_MOD}.log_warning") as warn:
            _capture_options(user_id=None)
        messages = " ".join(str(c.args[0]) for c in warn.call_args_list)
        assert "no resolved geolocation" in messages


class TestEgressLogging:
    def test_logs_proxy_host_without_credentials(self):
        geo = {"latitude": 28.5, "longitude": -81.4, "timezone": "America/New_York",
               "locale": "en-US", "country": "US"}
        with patch(f"{_MOD}.log_info") as info:
            _capture_options(user_id=1, geo=geo, proxy=_proxy_url("user", "s3cret", "host.example", 9000))
        messages = " ".join(str(c.args[0]) for c in info.call_args_list)
        assert "egress=host.example:9000" in messages
        assert "s3cret" not in messages

    def test_logs_direct_when_unproxied(self):
        with patch(f"{_MOD}.log_info") as info:
            _capture_options(user_id=None)
        messages = " ".join(str(c.args[0]) for c in info.call_args_list)
        assert "egress=DIRECT" in messages


class TestEverySessionPassesUserId:
    """AST guard: every get_driver_wait_pair() call in the app must pass user_id, or that
    task silently loses its proxy and geo. This is the bug that caused the 429s.
    """

    def test_all_call_sites_pass_user_id(self):
        offenders = []
        for path in _SRC.rglob("*.py"):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name != "get_driver_wait_pair":
                    continue
                if not any(kw.arg == "user_id" for kw in node.keywords):
                    offenders.append(f"{path.relative_to(_SRC)}:{node.lineno}")
        assert not offenders, (
            "get_driver_wait_pair() called without user_id — these sessions egress from the "
            f"host IP with no proxy/geo: {offenders}")


class TestNeedsImagesExemptionIsScoped:
    """AST guard for issue #1774, widened by #1778, #1979 and #2020: scoped, not a global flip.

    `needs_images=True` must appear at exactly the session-open call sites the exemption was
    granted to, one live-grounded surface at a time — #1774 for `/messaging/*`, #1778 for
    `/groups/*`, #1979 for a profile's `/recent-activity/*`, #2020 for a post permalink
    (`/feed/update/*`). All four fastboot the SPA through `<img>` load events the same way, so a
    bandwidth-saver session never mounts them at all. Any OTHER call site widening the exemption is
    the regression #1774 explicitly warned against, and this list is the brake: adding a row means
    naming the surface and the probe run that grounded it.

    #2020's evidence: one post, both ways in a single live probe run. Images blocked — every detail
    signal read 0, `detail_lines` empty, no comment-sort control. Images on, same URL — 4 comments
    off the detail page and the sort control found. Every reader below opens a post permalink.
    """

    _ALLOWED = {
        ("app/engagement/outreach.py", "send_dm_now"),
        ("app/engagement/outreach.py", "send_dms_in_one_session"),
        ("app/engagement/outreach.py", "process_user_followups"),
        # #2096 — recommendation/mention readers on SDUI profile + notifications surfaces.
        ("app/engagement/outreach.py", "automate_appreciation_dms_for_user"),
        # #2456 — adjacent-author harvest: `/recent-activity/*` (#1979) then permalinks (#2020).
        ("app/engagement/outreach.py", "scan_connection_candidates"),
        # #2655 — held ICP candidates: profile pages read with images on (same fastboot hazard).
        ("app/engagement/outreach.py", "scrape_held_icp_candidates"),
        ("app/engagement/feed.py", "auto_sync_user_groups"),
        ("app/engagement/feed.py", "auto_comment_in_groups"),
        ("app/engagement/feed.py", "auto_post_to_group"),
        ("app/engagement/feed.py", "automate_commenting"),
        # #2647 — roster crawl reads post permalinks for candidate harvesting.
        ("app/engagement/feed.py", "crawl_comment_candidates"),
        # #2020 — post permalink (`/feed/update/*`) readers.
        ("app/engagement/posting.py", "auto_scrape_post_stats"),
        ("app/engagement/posting.py", "_swap_post_stats_session"),  # #2112 — the same sweep's reopen.
        ("app/engagement/posting.py", "sweep_reply_comments"),
        ("app/engagement/posting.py", "_run_comment_followups_sweep"),
        ("app/engagement/posting.py", "_run_single_post_followup"),
        ("app/engagement/posting.py", "_run_reconcile_comment_urns"),
        ("app/engagement/posting.py", "_run_comment_outcomes_sweep"),
        ("app/engagement/posting.py", "automate_reply_commenting"),
        # #2095 — the company-page invite modal renders its credit counter only with images on.
        ("app/engagement/invites.py", "automate_invites_to_company_page_for_user"),
        # #2094 — `/article/new/` rendered zero buttons images-blocked, every route resolved with them.
        ("app/engagement/newsletter.py", "auto_publish_newsletter_edition"),
        ("app/engagement/newsletter.py", "auto_publish_edition"),
    }

    def test_only_the_grounded_fastboot_call_sites_request_images(self):
        offenders = []
        for path in _SRC.rglob("*.py"):
            text = path.read_text()
            tree = ast.parse(text, filename=str(path))
            functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name not in ("get_driver_wait_pair", "get_current_profile", "get_docker_driver"):
                    continue
                needs_images_kw = next((kw for kw in node.keywords if kw.arg == "needs_images"), None)
                if needs_images_kw is None:
                    continue
                if not (isinstance(needs_images_kw.value, ast.Constant) and needs_images_kw.value.value is True):
                    continue
                enclosing = [f for f in functions
                            if f.lineno <= node.lineno <= getattr(f, "end_lineno", f.lineno)]
                # Innermost enclosing function (the one with the latest start line among matches).
                func_name = max(enclosing, key=lambda f: f.lineno).name if enclosing else "<module>"
                offenders.append((str(path.relative_to(_SRC)), func_name, node.lineno))

        found = {(rel, func) for rel, func, _lineno in offenders}
        assert found == self._ALLOWED, (
            f"needs_images=True call sites drifted from the scoped exemption. "
            f"Found: {sorted(offenders)}; expected exactly: {sorted(self._ALLOWED)}")


class TestBandwidthSaver:
    """Image-blocking on proxied sessions (issue #1728).

    A metered proxy (IPRoyal et al.) bills per GB; LEM's selectors never read pixels, so a
    proxied session blocks image loads by default. Direct/unproxied egress — the common case
    in dev and the tutorial-capture session — must never be touched by this.
    """

    _GEO = {"latitude": 28.5, "longitude": -81.4, "timezone": "America/New_York",
            "locale": "en-US", "country": "US"}
    _BLINK_ARG = "--blink-settings=imagesEnabled=false"

    def test_base_options_block_images_when_requested(self):
        from cqc_lem.utilities.selenium_util import getBaseOptions
        assert self._BLINK_ARG in getBaseOptions(block_images=True).arguments

    def test_base_options_do_not_block_images_by_default(self):
        from cqc_lem.utilities.selenium_util import getBaseOptions
        assert self._BLINK_ARG not in getBaseOptions().arguments

    def test_proxied_session_blocks_images(self):
        args = _capture_options(
            user_id=1, geo=self._GEO, proxy=_proxy_url("u", "p", "host.example", 9000)).arguments
        assert self._BLINK_ARG in args

    def test_unproxied_session_does_not_block_images(self):
        args = _capture_options(user_id=None).arguments
        assert self._BLINK_ARG not in args

    def test_env_var_disables_bandwidth_saver_even_when_proxied(self, monkeypatch):
        monkeypatch.setenv("PROXY_BANDWIDTH_SAVER_ENABLED", "false")
        args = _capture_options(
            user_id=1, geo=self._GEO, proxy=_proxy_url("u", "p", "host.example", 9000)).arguments
        assert self._BLINK_ARG not in args

    def test_egress_log_reports_images_state(self):
        with patch(f"{_MOD}.log_info") as info:
            _capture_options(user_id=1, geo=self._GEO,
                              proxy=_proxy_url("u", "p", "host.example", 9000))
        messages = " ".join(str(c.args[0]) for c in info.call_args_list)
        assert "images=blocked" in messages

        with patch(f"{_MOD}.log_info") as info:
            _capture_options(user_id=None)
        messages = " ".join(str(c.args[0]) for c in info.call_args_list)
        assert "images=on" in messages


class TestNeedsImagesExemption:
    """Issue #1774: a session reading a messaging surface must be exempt from the bandwidth saver.

    `--blink-settings=imagesEnabled=false` stops LinkedIn's `/messaging/*` fastboot app from ever
    mounting, so a session that has to read a messaging surface must be exempt from the bandwidth
    saver — a SCOPED exemption, never a default flip.
    """

    _GEO = {"latitude": 28.5, "longitude": -81.4, "timezone": "America/New_York",
            "locale": "en-US", "country": "US"}
    _BLINK_ARG = "--blink-settings=imagesEnabled=false"

    def test_needs_images_forces_images_on_even_when_proxied(self):
        args = _capture_options(
            user_id=1, geo=self._GEO, proxy=_proxy_url("u", "p", "host.example", 9000),
            needs_images=True).arguments
        assert self._BLINK_ARG not in args

    def test_needs_images_overrides_env_var_default(self, monkeypatch):
        # PROXY_BANDWIDTH_SAVER_ENABLED keeps its True default; needs_images must win regardless
        # of what the env var says.
        monkeypatch.setenv("PROXY_BANDWIDTH_SAVER_ENABLED", "True")
        args = _capture_options(
            user_id=1, geo=self._GEO, proxy=_proxy_url("u", "p", "host.example", 9000),
            needs_images=True).arguments
        assert self._BLINK_ARG not in args

    def test_needs_images_default_false_leaves_bandwidth_saver_unchanged(self):
        """Regression guard: every OTHER lane must keep today's behavior.

        Feed, posting and every other lane needs_images defaulting False must not silently
        widen the exemption.
        """
        args = _capture_options(
            user_id=1, geo=self._GEO, proxy=_proxy_url("u", "p", "host.example", 9000)).arguments
        assert self._BLINK_ARG in args

    def test_needs_images_false_explicit_still_blocks(self):
        args = _capture_options(
            user_id=1, geo=self._GEO, proxy=_proxy_url("u", "p", "host.example", 9000),
            needs_images=False).arguments
        assert self._BLINK_ARG in args


class TestProxyLeanNetwork:
    """Video block + Chrome background-traffic cut on EVERY proxied session.

    `blink-settings=imagesEnabled=false` stops `<img>` only; feed video and Chrome's own update and
    telemetry calls still rode the metered proxy. Unlike the image block these apply to the
    `needs_images` fastboot lanes too — the fastboot app needs image load events, not video.
    """

    _GEO = {"latitude": 28.5, "longitude": -81.4, "timezone": "America/New_York",
            "locale": "en-US", "country": "US"}
    _ARG = "--disable-background-networking"

    def _proxied(self, **kw):
        return _capture_driver(user_id=1, geo=self._GEO,
                               proxy=_proxy_url("u", "p", "host.example", 9000), **kw)

    @staticmethod
    def _blocked_urls(driver):
        calls = [c for c in driver.execute_cdp_cmd.call_args_list
                 if c.args[0] == "Network.setBlockedURLs"]
        return calls[0].args[1]["urls"] if calls else None

    def test_base_options_lean_only_when_requested(self):
        from cqc_lem.utilities.selenium_util import getBaseOptions
        assert self._ARG in getBaseOptions(lean_network=True).arguments
        assert self._ARG not in getBaseOptions().arguments

    def test_lean_args_never_pass_a_second_disable_features(self):
        from cqc_lem.utilities.selenium_util import _LEAN_NETWORK_ARGS
        assert not any(a.startswith("--disable-features") for a in _LEAN_NETWORK_ARGS)

    def test_proxied_session_is_lean_and_blocks_video(self):
        options, driver = self._proxied()
        assert self._ARG in options.arguments
        assert "*dms.licdn.com/playlist/*" in self._blocked_urls(driver)

    def test_needs_images_session_still_blocks_video(self):
        options, driver = self._proxied(needs_images=True)
        assert "--blink-settings=imagesEnabled=false" not in options.arguments
        assert self._ARG in options.arguments
        assert self._blocked_urls(driver)

    def test_unproxied_session_untouched(self):
        options, driver = _capture_driver(user_id=None)
        assert self._ARG not in options.arguments
        assert self._blocked_urls(driver) is None

    def test_env_var_disables_lean_network(self, monkeypatch):
        monkeypatch.setenv("PROXY_BANDWIDTH_SAVER_ENABLED", "false")
        options, driver = self._proxied()
        assert self._ARG not in options.arguments
        assert self._blocked_urls(driver) is None

    def test_cdp_failure_fails_open_with_warning(self):
        driver = MagicMock()
        driver.execute_cdp_cmd.side_effect = RuntimeError("cdp down")
        from cqc_lem.utilities.selenium_util import _block_proxy_media
        with patch(f"{_MOD}.log_warning") as warn:
            _block_proxy_media(driver, 1)
        warn.assert_called_once()

    def test_egress_log_reports_video_state(self):
        with patch(f"{_MOD}.log_info") as info:
            self._proxied()
        assert "video=blocked" in " ".join(str(c.args[0]) for c in info.call_args_list)


def _own_proxy(url):
    """The account's own saved proxy is `url`; None keeps the unit lane's default saved proxy."""
    if url is None:
        return contextlib.nullcontext()
    from cqc_lem.utilities.db import PROXY_STATE_SET, ProxyRead
    return patch("cqc_lem.utilities.proxy.read_user_proxy",
                 return_value=ProxyRead(state=PROXY_STATE_SET, url=url))


def _capture_driver(user_id=None, geo=None, proxy=None, needs_images=False):
    """Like `_capture_options`, but also return the mocked driver so CDP calls can be read."""
    captured = {}
    driver = MagicMock()

    def _remote(command_executor=None, options=None):
        captured["options"] = options
        return driver

    with patch(f"{_MOD}._wait_for_selenium_ready"), \
         patch(f"{_MOD}.DEVICE_FARM_PROJECT_ARN", None), \
         patch(f"{_MOD}.TEST_GRID_PROJECT_ARN", None), \
         patch(f"{_MOD}.webdriver.Remote", side_effect=_remote), \
         patch("cqc_lem.utilities.db.get_user_geo", return_value=geo), \
         _own_proxy(proxy):
        from cqc_lem.utilities.selenium_util import get_docker_driver
        get_docker_driver(headless=False, user_id=user_id, needs_images=needs_images)
    return captured["options"], driver


def _capture_options(user_id=None, geo=None, proxy=None, needs_images=False):
    """Build a driver with all I/O mocked and return the ChromeOptions actually used."""
    captured = {}

    def _remote(command_executor=None, options=None):
        captured["options"] = options
        return MagicMock()

    with patch(f"{_MOD}._wait_for_selenium_ready"), \
         patch(f"{_MOD}.DEVICE_FARM_PROJECT_ARN", None), \
         patch(f"{_MOD}.TEST_GRID_PROJECT_ARN", None), \
         patch(f"{_MOD}.webdriver.Remote", side_effect=_remote), \
         patch("cqc_lem.utilities.db.get_user_geo", return_value=geo), \
         _own_proxy(proxy):
        from cqc_lem.utilities.selenium_util import get_docker_driver
        get_docker_driver(headless=False, user_id=user_id, needs_images=needs_images)
    return captured["options"]


class TestTheSessionNeedsTheAccountsOwnProxy:
    """The seam half of the per-user proxy gate (plan PR 3): own proxy or no session, ever."""

    @staticmethod
    def _refused(state, monkeypatch=None):
        from cqc_lem.utilities.db import ProxyRead
        from cqc_lem.utilities.proxy import ProxyRequired
        with patch(f"{_MOD}._wait_for_selenium_ready") as ready, \
             patch(f"{_MOD}.DEVICE_FARM_PROJECT_ARN", None), \
             patch(f"{_MOD}.TEST_GRID_PROJECT_ARN", None), \
             patch(f"{_MOD}.webdriver.Remote") as remote, \
             patch(f"{_MOD}.apply_proxy") as apply, \
             patch("cqc_lem.utilities.engagement_window.observe_session_window") as window, \
             patch("cqc_lem.utilities.db.get_user_geo", return_value=None), \
             patch("cqc_lem.utilities.proxy.read_user_proxy", return_value=ProxyRead(state=state)):
            from cqc_lem.utilities.selenium_util import get_docker_driver
            with pytest.raises(ProxyRequired) as refused:
                get_docker_driver(headless=False, session_name="Post Comment", user_id=7)
        return refused.value, ready, remote, apply, window

    @pytest.mark.parametrize("state", ["missing", "unreadable"])
    def test_no_usable_proxy_is_refused_before_the_pool_is_touched(self, state, monkeypatch):
        # The retired fallbacks are configured, which is exactly what must NOT be used.
        monkeypatch.setenv("PROXY_URL", "http://shared.example.net:3128")
        monkeypatch.setenv("REGION_PROXIES", '{"DEFAULT":"http://region.example.net:3128"}')
        refused, ready, remote, apply, window = self._refused(state)
        assert refused.state == state and refused.user_id == 7
        assert refused.session_name == "Post Comment"
        ready.assert_not_called()
        remote.assert_not_called()
        apply.assert_not_called()
        # Before the session window, so a proxy-less run ends as a no-op instead of re-queueing.
        window.assert_not_called()

    def test_the_accounts_own_proxy_is_the_one_applied(self):
        options = _capture_options(user_id=3, proxy="http://home.example:3128")
        assert "--proxy-server=http://home.example:3128" in options.arguments

    def test_a_suggest_account_is_refused_by_its_mode_before_the_proxy_is_read(self):
        from cqc_lem.utilities.engagement_mode import SuggestOnlyEngagement
        with patch("cqc_lem.utilities.engagement_mode.get_user_engagement_state",
                   return_value={"engagement_mode": "suggest", "subscription_status": "active",
                                 "subscription_tier": "professional", "account_kind": "standard"}), \
             patch("cqc_lem.utilities.proxy.read_user_proxy") as read, \
             patch(f"{_MOD}._wait_for_selenium_ready"):
            from cqc_lem.utilities.selenium_util import get_docker_driver
            with pytest.raises(SuggestOnlyEngagement):
                get_docker_driver(headless=False, user_id=7)
        read.assert_not_called()

    def test_a_session_with_no_user_egresses_direct_whatever_the_env_says(self, monkeypatch):
        """`user_id=None` is internal tooling that never signs in to LinkedIn: no proxy at all."""
        monkeypatch.setenv("PROXY_URL", "http://shared.example.net:3128")
        monkeypatch.setenv("REGION_PROXIES", '{"DEFAULT":"http://region.example.net:3128"}')
        with patch("cqc_lem.utilities.proxy.read_user_proxy") as read:
            options = _capture_options(user_id=None)
        read.assert_not_called()
        assert not any(a.startswith("--proxy-server") for a in options.arguments)
