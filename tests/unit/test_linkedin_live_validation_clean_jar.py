"""Unit tests for the `--clean-jar` attribution probe in scripts/linkedin_live_validation.py.

The probe answers one question — does LinkedIn's 429 follow the stored cookie JAR or the Selenium
CLIENT — in a single read-only run. Every browser and database touch is a stand-in here: no
Chrome, no MySQL, no Redis, no network.
"""

import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from selenium.common.exceptions import WebDriverException

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "linkedin_live_validation.py"
_spec = importlib.util.spec_from_file_location("linkedin_live_validation_clean_jar", SCRIPT)
llv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(llv)

LI_AT = "AQEDAR-fake-li-at-value-0123456789abcdef"
JSESSION = "ajax:0123456789012345678"
BCOOKIE = "v=2&fake-bcookie-value-abcdef"

BODY_429 = "This page isn’t working\nwww.linkedin.com is currently unable to handle this request.\nHTTP ERROR 429"
BODY_LOOP = "This page isn’t working\nwww.linkedin.com redirected you too many times.\nERR_TOO_MANY_REDIRECTS"
BODY_TRANSPORT = "This site can’t be reached\nERR_CONNECTION_RESET"
BODY_LOGIN = "Sign in\nStay updated on your professional world"
BODY_FEED = "Start a post\nSort by: Top\nA post from somebody about something"


def _stored_cookies() -> list:
    """What `get_cookies` hands back: the two wanted cookies plus the older ones the probe must NOT install."""
    def row(name, value):
        return {"name": name, "value": value, "domain": ".linkedin.com", "path": "/",
                "expiry": 1893456000, "secure": True, "http_only": True}
    return [row("li_at", LI_AT), row("JSESSIONID", JSESSION), row("bcookie", BCOOKIE),
            row("bscookie", "fake-bscookie"), row("lidc", "fake-lidc")]


class FakeBrowser:
    """A scripted Selenium driver: each URL maps to (final_url, body, login_form_present)."""

    def __init__(self, pages: dict, raise_on: tuple = ()):
        self.pages = pages
        self.raise_on = raise_on
        self.visited: list = []
        self.added: list = []
        self.cdp: list = []
        self.current_url = ""
        self._body = ""
        self._form = False

    def get(self, url):
        self.visited.append(url)
        if url in self.raise_on:
            raise WebDriverException("net::ERR_PROXY_CONNECTION_FAILED proxy.example:1234")
        self.current_url, self._body, self._form = self.pages[url]

    def find_element(self, *_a, **_k):
        element = MagicMock()
        element.text = self._body
        return element

    def find_elements(self, *_a, **_k):
        return [MagicMock()] if self._form else []

    def add_cookie(self, cookie):
        self.added.append(cookie)

    def get_cookies(self):
        return [{"name": c["name"]} for c in self.added]

    def execute_cdp_cmd(self, cmd, params):
        self.cdp.append(cmd)

    def delete_all_cookies(self):
        self.cdp.append("delete_all_cookies")


LOGIN = llv.CLEAN_JAR_LOGIN_URL
FEED = llv.FEED_URL
ORIGIN = llv.CLEAN_JAR_ORIGIN
LOGIN_OK = (LOGIN, BODY_LOGIN, True)
# What the live public sign-in page rendered when no locator in the chain matched it.
BODY_LIVE_SIGN_IN = ("0 notifications Sign in New to LinkedIn? Join now Sign in with Apple By continuing, "
                     "you agree to LinkedIn's User Agreement, Privacy Policy, and Cookie Policy. "
                     "or Email or phone Password Forgot password?")
LOGIN_TEXT_ONLY = (LOGIN, BODY_LIVE_SIGN_IN, False)


def _run(browser, cookies=None):
    return llv.probe_clean_jar(browser, _stored_cookies() if cookies is None else cookies,
                               sleep=lambda _s: None)


@pytest.fixture(autouse=True)
def _nothing_may_write(monkeypatch):
    """The probe's whole contract: it persists no cookie and touches no breaker state."""
    def _boom(name):
        def _raise(*_a, **_k):
            raise AssertionError(f"{name} must never be called by --clean-jar")
        return _raise

    targets = {
        "cqc_lem.utilities.linkedin.helper": ("_persist_session_cookies", "store_cookies",
                                              "mark_rate_limited", "clear_rate_limit",
                                              "login_to_linkedin", "mark_signed_in"),
        "cqc_lem.utilities.linkedin.rate_limit": ("mark_rate_limited", "clear_rate_limit"),
        "cqc_lem.platform.db.repositories.users": ("store_cookies",),
        "cqc_lem.utilities.linkedin.session": ("get_current_profile",),
    }
    for module, names in targets.items():
        for name in names:
            monkeypatch.setattr(f"{module}.{name}", _boom(name), raising=False)


@pytest.mark.unit
class TestMaskPageSample:
    def test_masks_email_like_and_long_token_like_strings(self):
        text = "Hi jane.doe+x@example.org token abcdefghijklmnopqrstuvwxyz0123456789 ok"
        out = llv.mask_page_sample(text)
        assert "@" not in out and "abcdefghijkl" not in out
        assert "[email]" in out and "[token]" in out and out.endswith("ok")

    def test_is_cut_to_200_characters_after_masking(self):
        assert len(llv.mask_page_sample("word " * 200)) == 200

    def test_a_token_straddling_the_cut_cannot_survive_as_a_prefix(self):
        text = ("x " * 95) + "A" * 60  # the token begins before character 200 and runs past it
        out = llv.mask_page_sample(text)
        assert "AAAA" not in out and out.endswith("[token]")

    def test_a_stored_cookie_value_is_scrubbed_even_when_short(self):
        assert LI_AT not in llv.mask_page_sample(f"echo {JSESSION} back", secrets=[JSESSION])
        assert "[cookie]" in llv.mask_page_sample(f"echo {JSESSION} back", secrets=[JSESSION])

    def test_a_look_alike_host_is_masked_but_linkedin_and_its_subdomains_are_not(self):
        text = "see www.linkedin.com and linkedin.com but not notlinkedin.com or linkedin.com.evil.test"
        out = llv.mask_page_sample(text)
        assert "www.linkedin.com" in out and " linkedin.com " in out
        assert "notlinkedin" not in out and "evil.test" not in out

    def test_blank_input_is_empty(self):
        assert llv.mask_page_sample(None) == ""


@pytest.mark.unit
class TestClassification:
    @pytest.mark.parametrize("body, expected", [
        (BODY_429, "rate_limited_429"),
        (BODY_LOOP, "redirect_loop"),
        (BODY_TRANSPORT, "transport_error"),
    ])
    def test_control_failure_classes(self, body, expected):
        assert llv.classify_control_page(LOGIN, body, form_present=False) == expected

    def test_control_login_form_and_unknown(self):
        assert llv.classify_control_page(LOGIN, BODY_LOGIN, form_present=True) == "login_form_rendered"
        assert llv.classify_control_page(LOGIN, "", form_present=False) == "unknown"

    def test_a_failed_navigation_is_a_transport_error(self):
        assert llv.classify_control_page("", "", False, navigation_failed=True) == "transport_error"
        assert llv.classify_feed_page("", "", navigation_failed=True) == "transport_error"

    @pytest.mark.parametrize("url, body, expected", [
        (FEED, BODY_FEED, "signed_in"),
        (FEED, BODY_429, "rate_limited_429"),
        (FEED, BODY_LOOP, "redirect_loop"),
        (FEED, BODY_TRANSPORT, "transport_error"),
        ("https://www.linkedin.com/checkpoint/challenge/abc?x=1", "Let's do a quick security check",
         "challenge"),
        ("https://www.linkedin.com/authwall", "Join to view", "challenge"),
        (LOGIN, BODY_LOGIN, "signed_out"),
        (FEED, "", "unknown"),
        ("https://www.linkedin.com/somewhere-else", "text", "unknown"),
    ])
    def test_feed_classes(self, url, body, expected):
        assert llv.classify_feed_page(url, body) == expected

    def test_a_429_body_at_the_feed_path_is_never_signed_in(self):
        """Being signed in is never decided from the URL alone."""
        assert llv.classify_feed_page(FEED, BODY_429) != "signed_in"

    def test_the_redirect_loop_is_not_claimed_by_the_transport_test(self):
        """The loop page carries an ERR_ code too — it must keep its own class."""
        assert llv.classify_feed_page(FEED, BODY_LOOP) == "redirect_loop"


@pytest.mark.unit
class TestProbeCleanJar:
    def test_both_steps_run_in_order_and_signed_in_is_ok(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)})
        out = _run(browser)
        assert browser.visited == [LOGIN, FEED]
        assert out["control"]["class"] == "login_form_rendered"
        assert out["clean_jar"]["class"] == "signed_in"
        assert out["state"] == llv.STATE_OK
        assert out["attribution"] == "other_stored_cookies"
        assert out["verdict"]

    def test_only_li_at_and_jsessionid_are_installed(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)})
        out = _run(browser)
        assert sorted(c["name"] for c in browser.added) == ["JSESSIONID", "li_at"]
        assert out["clean_jar"]["installed_cookie_names"] == ["JSESSIONID", "li_at"]
        assert "bcookie" in out["clean_jar"]["stored_cookie_names"]

    def test_the_browser_is_cleared_between_the_steps(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)})
        _run(browser)
        assert browser.cdp == ["Network.clearBrowserCookies"]

    def test_a_429_on_the_clean_jar_with_a_rendered_control_is_drift(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_429, False)})
        out = _run(browser)
        assert out["clean_jar"]["class"] == "rate_limited_429"
        assert out["state"] == llv.STATE_DRIFT
        assert out["attribution"] == "li_at_or_client"

    def test_a_redirect_loop_on_the_clean_jar_is_drift(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_LOOP, False)})
        out = _run(browser)
        assert out["clean_jar"]["class"] == "redirect_loop" and out["state"] == llv.STATE_DRIFT

    def test_a_challenge_on_the_clean_jar_is_drift(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK,
                               FEED: ("https://www.linkedin.com/checkpoint/lg/login?x=1", "Verify", False)})
        out = _run(browser)
        assert out["clean_jar"]["class"] == "challenge" and out["state"] == llv.STATE_DRIFT

    def test_a_transport_error_on_the_clean_jar_is_unknown_never_drift(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_TRANSPORT, False)})
        out = _run(browser)
        assert out["clean_jar"]["class"] == "transport_error"
        assert out["state"] == llv.STATE_UNKNOWN

    def test_a_failed_feed_navigation_is_a_transport_error_without_the_message(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, "", False)}, raise_on=(FEED,))
        out = _run(browser)
        assert out["clean_jar"]["class"] == "transport_error"
        assert "proxy.example" not in json.dumps(out)

    def test_a_blocked_control_means_client_or_egress_and_spends_no_second_request(self):
        browser = FakeBrowser({LOGIN: (LOGIN, BODY_429, False)})
        out = _run(browser)
        assert out["control"]["class"] == "rate_limited_429"
        assert browser.visited == [LOGIN]
        assert out["clean_jar"]["class"] == "not_run_control_blocked"
        assert out["state"] == llv.STATE_UNKNOWN and out["attribution"] == "client_or_egress"

    def test_a_looping_control_also_stops_after_one_request(self):
        browser = FakeBrowser({LOGIN: (LOGIN, BODY_LOOP, False)})
        out = _run(browser)
        assert out["control"]["class"] == "redirect_loop" and browser.visited == [LOGIN]

    def test_a_rendered_page_with_no_login_form_is_undetermined_not_the_client(self):
        browser = FakeBrowser({LOGIN: (LOGIN, "Something unfamiliar rendered", False),
                               FEED: (FEED, BODY_FEED, False)})
        out = _run(browser)
        assert out["control"]["class"] == "unknown"
        assert out["state"] == llv.STATE_UNKNOWN and out["attribution"] == "undetermined"
        assert "login-form locators" in out["verdict"]

    def test_a_transport_error_control_is_unknown(self):
        browser = FakeBrowser({LOGIN: (LOGIN, BODY_TRANSPORT, False), ORIGIN: (ORIGIN, BODY_LOGIN, False),
                               FEED: (FEED, BODY_FEED, False)})
        out = _run(browser)
        assert out["control"]["class"] == "transport_error" and out["state"] == llv.STATE_UNKNOWN

    def test_no_stored_li_at_skips_the_feed_and_is_unknown(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK})
        out = _run(browser, cookies=[c for c in _stored_cookies() if c["name"] != "li_at"])
        assert browser.visited == [LOGIN] and browser.added == []
        assert out["clean_jar"]["class"] == "no_stored_li_at" and out["state"] == llv.STATE_UNKNOWN

    def test_unreadable_cookie_table_is_distinct_from_nothing_stored(self):
        out = llv.probe_clean_jar(FakeBrowser({LOGIN: LOGIN_OK}), None, sleep=lambda _s: None)
        assert out["clean_jar"]["class"] == "stored_cookies_unreadable"
        assert out["clean_jar"]["stored_cookies_readable"] is False

    def test_final_path_drops_the_query_string(self):
        browser = FakeBrowser({LOGIN: LOGIN_OK,
                               FEED: ("https://www.linkedin.com/feed/?trk=abc&session=SECRET",
                                      BODY_FEED, False)})
        out = _run(browser)
        assert out["clean_jar"]["final_path"] == "/feed"
        assert "SECRET" not in json.dumps(out) and "trk" not in json.dumps(out)

    def test_a_signed_in_page_withholds_its_text(self):
        """The feed is the user's own nav plus other people's posts: none of it may reach the report."""
        body = "Welcome, Jane Doe\nJohn Smith posted about his quarterly results"
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, body, False)})
        out = _run(browser)
        dumped = json.dumps(out)
        assert "Jane" not in dumped and "John Smith" not in dumped
        assert out["clean_jar"]["body_sample"].startswith("[withheld")

    @pytest.mark.parametrize("url, body", [
        ("https://www.linkedin.com/checkpoint/lg/login", "Jane Doe, verify it is you"),
        (LOGIN, "Jane Doe, welcome back"),
        ("https://www.linkedin.com/somewhere-else", "Jane Doe"),
    ])
    def test_challenge_signed_out_and_unknown_pages_withhold_their_text_too(self, url, body):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (url, body, False)})
        assert "Jane" not in json.dumps(_run(browser))

    def test_the_error_pages_and_the_control_keep_a_masked_sample(self):
        out = _run(FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_429, False)}))
        assert "HTTP ERROR 429" in out["clean_jar"]["body_sample"]
        assert "Sign in" in out["control"]["body_sample"]

    def test_a_long_feed_quoting_an_error_string_is_neither_an_error_nor_sampled(self):
        """A bare 'err_' or 'http error 429' anywhere in a body fires the matchers; a long page is no error page."""
        body = ("Welcome, Jane Doe\nJohn Smith posted about ERR_CONNECTION_RESET and HTTP ERROR 429 "
                "handling\n" + "padding text " * 80)
        out = _run(FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, body, False)}))
        dumped = json.dumps(out)
        assert out["clean_jar"]["class"] == "signed_in"
        assert out["state"] == llv.STATE_OK
        assert "Jane" not in dumped and "John Smith" not in dumped
        assert out["clean_jar"]["body_sample"].startswith("[withheld")

    def test_the_control_page_is_public_so_it_is_always_sampled(self):
        out = _run(FakeBrowser({LOGIN: (LOGIN, "Unfamiliar public page text", False),
                                FEED: (FEED, BODY_FEED, False)}))
        assert out["control"]["class"] == "unknown"
        assert "Unfamiliar" in out["control"]["body_sample"]

    def test_a_chrome_error_page_cannot_leak_egress_details(self):
        body = ("This site can’t be reached\nproxy.example:1234 refused to connect\n"
                "127.0.0.1:18080 2001:db8:0:1::7 ERR_PROXY_CONNECTION_FAILED")
        out = _run(FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, body, False)}))
        sample = out["clean_jar"]["body_sample"]
        for leaked in ("proxy.example", "1234", "127.0.0.1", "18080", "2001:db8"):
            assert leaked not in sample

    def test_a_challenge_id_and_a_profile_slug_never_reach_the_path(self):
        for url, expected in [
            ("https://www.linkedin.com/checkpoint/challenge/AgEabcdefghijklmnopqrstuvwxyz0123456789/x",
             "/checkpoint/challenge/..."),
            ("https://www.linkedin.com/in/jane-doe-123/", "/in/[redacted]"),
            ("https://www.linkedin.com/checkpoint/AgEabcdefghijklmnopqrstuvwxyz0123456789", "/checkpoint/[token]"),
        ]:
            assert llv.mask_page_path(url) == expected
        out = _run(FakeBrowser({LOGIN: LOGIN_OK, FEED: ("https://www.linkedin.com/in/jane-doe-123/",
                                                       "x", False)}))
        assert "jane-doe" not in json.dumps(out)

    def test_a_refused_li_at_is_not_reported_as_installed(self, monkeypatch):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)})
        browser.get_cookies = lambda: [{"name": "JSESSIONID"}]
        monkeypatch.setattr("cqc_lem.utilities.selenium_util.load_cookies", lambda d, c: None)
        out = _run(browser)
        assert out["clean_jar"]["class"] == "cookie_install_failed"
        assert out["clean_jar"]["installed_cookie_names"] == ["JSESSIONID"]
        assert browser.visited == [LOGIN]

    def test_no_cookie_value_appears_anywhere_in_the_result(self):
        """Names only — even when the page itself echoes a value back."""
        echoing = f"debug {LI_AT} {JSESSION} {BCOOKIE}"
        browser = FakeBrowser({LOGIN: (LOGIN, BODY_LOGIN + " " + JSESSION, True),
                               FEED: (FEED, echoing, False)})
        dumped = json.dumps(_run(browser))
        for value in (LI_AT, JSESSION, BCOOKIE, "fake-bscookie", "fake-lidc"):
            assert value not in dumped

    def test_it_never_writes_cookies_or_breaker_state(self):
        """The autouse fixture makes every writer raise; reaching here without it firing is the proof."""
        _run(FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_429, False)}))
        _run(FakeBrowser({LOGIN: (LOGIN, BODY_429, False)}))

    def test_a_cookie_chrome_refuses_is_reported_not_raised(self, monkeypatch):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)})
        monkeypatch.setattr("cqc_lem.utilities.selenium_util.load_cookies",
                            MagicMock(side_effect=ValueError("bad")))
        out = _run(browser)
        assert out["clean_jar"]["class"] == "cookie_install_failed"
        assert out["clean_jar"]["error"] == "ValueError"
        assert browser.visited == [LOGIN]


@pytest.mark.unit
class TestLoginFormDetection:
    """The control step must call the public sign-in page a login form by a locator OR its visible text."""

    def test_a_locator_hit_is_reported_as_the_locator_signal(self):
        out = _run(FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)}))
        assert out["control"]["class"] == "login_form_rendered"
        assert out["control"]["login_form_found"] is True
        assert out["control"]["login_form_signal"] == "locator"

    def test_the_live_sign_in_page_is_caught_by_its_text_when_no_locator_matches(self):
        out = _run(FakeBrowser({LOGIN: LOGIN_TEXT_ONLY, FEED: (FEED, BODY_FEED, False)}))
        assert out["control"]["class"] == "login_form_rendered"
        assert out["control"]["login_form_found"] is False  # the locator result only
        assert out["control"]["login_form_signal"] == "body_text"
        assert out["state"] == llv.STATE_OK and out["attribution"] == "other_stored_cookies"

    def test_neither_signal_is_still_unknown(self):
        out = _run(FakeBrowser({LOGIN: (LOGIN, "Welcome to a page about something else", False),
                                FEED: (FEED, BODY_FEED, False)}))
        assert out["control"]["class"] == "unknown"
        assert out["control"]["login_form_signal"] == "none"
        assert out["state"] == llv.STATE_UNKNOWN and out["attribution"] == "undetermined"

    def test_sign_in_wording_alone_is_not_enough(self):
        assert not llv.login_text_present("Sign in to see more")
        assert not llv.login_text_present("Email or phone and password, nothing else here")
        assert llv.login_text_present(BODY_LIVE_SIGN_IN)
        assert not llv.login_text_present(None)

    def test_a_form_that_mounts_after_load_is_waited_for_within_a_bound(self):
        sleeps: list = []

        class SlowForm(FakeBrowser):
            def find_elements(self, *_a, **_k):
                return [MagicMock()] if len(sleeps) >= 3 else []

        browser = SlowForm({LOGIN: (LOGIN, "Loading", False), FEED: (FEED, BODY_FEED, False)})
        out = llv.probe_clean_jar(browser, _stored_cookies(), sleep=lambda s: sleeps.append(s))
        assert out["control"]["login_form_signal"] == "locator"
        assert len(sleeps) <= 3 + 3  # the settle sleeps, then at most the bounded form polls

    def test_the_wait_is_bounded_when_nothing_ever_mounts(self):
        sleeps: list = []
        browser = FakeBrowser({LOGIN: (LOGIN, "Loading", False), FEED: (FEED, BODY_FEED, False)})
        llv.probe_clean_jar(browser, _stored_cookies(), sleep=lambda s: sleeps.append(s))
        assert len(sleeps) <= 3 + llv._CLEAN_JAR_FORM_POLLS

    def test_an_error_page_is_not_waited_on(self):
        sleeps: list = []
        browser = FakeBrowser({LOGIN: (LOGIN, BODY_429, False)})
        llv.probe_clean_jar(browser, _stored_cookies(), sleep=lambda s: sleeps.append(s))
        assert len(sleeps) == 1  # the page-settle sleep only

    def test_the_locator_chain_is_the_one_production_used(self):
        usernames = [v for _by, v in llv._CLEAN_JAR_USERNAME_LOCATORS]
        passwords = [v for _by, v in llv._CLEAN_JAR_PASSWORD_LOCATORS]
        assert "input[autocomplete~='username']" in usernames and "input[name='session_key']" in usernames
        assert "username" in usernames and "input[type='email']" in usernames
        assert "input[autocomplete~='current-password']" in passwords
        assert "input[name='session_password']" in passwords and "input[type='password']" in passwords


@pytest.mark.unit
class TestVerdictTable:
    """With the control rendered (by either signal), a conclusive clean-jar read never grades unknown."""

    @pytest.mark.parametrize("login_page", [LOGIN_OK, LOGIN_TEXT_ONLY], ids=["locator", "body_text"])
    @pytest.mark.parametrize("feed_page, state, attribution, clean_class", [
        ((FEED, BODY_FEED, False), llv.STATE_OK, "other_stored_cookies", "signed_in"),
        ((FEED, BODY_429, False), llv.STATE_DRIFT, "li_at_or_client", "rate_limited_429"),
        ((FEED, BODY_LOOP, False), llv.STATE_DRIFT, "li_at_or_client", "redirect_loop"),
        ((LOGIN, BODY_LOGIN, False), llv.STATE_DRIFT, "li_at_or_client", "signed_out"),
    ])
    def test_conclusive_reads_are_never_unknown(self, login_page, feed_page, state, attribution,
                                                clean_class):
        out = _run(FakeBrowser({LOGIN: login_page, FEED: feed_page}))
        assert out["control"]["class"] == "login_form_rendered"
        assert out["clean_jar"]["class"] == clean_class
        assert out["state"] == state and out["attribution"] == attribution

    def test_a_stale_li_at_and_a_429_read_differently_in_the_verdict(self):
        stale = llv.clean_jar_verdict("login_form_rendered", "signed_out", True)[2]
        throttled = llv.clean_jar_verdict("login_form_rendered", "rate_limited_429", True)[2]
        assert "stale or rejected" in stale and "stale or rejected" not in throttled

    def test_a_transport_error_on_the_clean_jar_stays_unknown(self):
        assert llv.clean_jar_verdict("login_form_rendered", "transport_error", True)[0] == llv.STATE_UNKNOWN


@pytest.mark.unit
class TestVerdict:
    def test_every_state_is_one_of_the_three(self):
        for control in ("login_form_rendered", "rate_limited_429", "unknown"):
            for clean in ("signed_in", "rate_limited_429", "unknown", "not_run"):
                state, _attribution, verdict = llv.clean_jar_verdict(control, clean, True)
                assert state in (llv.STATE_OK, llv.STATE_DRIFT, llv.STATE_UNKNOWN) and verdict

    def test_drift_needs_a_rendered_control(self):
        assert llv.clean_jar_verdict("rate_limited_429", "rate_limited_429", True)[0] == llv.STATE_UNKNOWN
        assert llv.clean_jar_verdict("login_form_rendered", "rate_limited_429", True)[0] == llv.STATE_DRIFT

    def test_a_failed_cookie_install_points_at_the_cookie_not_a_rerun(self):
        state, attribution, verdict = llv.clean_jar_verdict(
            "login_form_rendered", "cookie_install_failed", True)
        assert (state, attribution) == (llv.STATE_UNKNOWN, "undetermined")
        assert "re-run" not in verdict and "li_at" in verdict


@pytest.mark.unit
class TestOpenCleanJarSession:
    def test_requires_the_debug_node_and_never_logs_in(self):
        seen = {}

        def pair(session_name, user_id, debug, debug_required=False):
            seen.update(session_name=session_name, user_id=user_id, debug=debug,
                        debug_required=debug_required)
            return MagicMock(), MagicMock()

        _driver, reading = llv.open_clean_jar_session(pair, 7, require_debug_node=True)
        assert seen["debug_required"] is True and seen["debug"] is True and seen["user_id"] == 7
        assert reading["debug_node_pin"] == "required"
        assert reading["login"].startswith("none")

    def test_an_image_without_the_pin_is_a_refusal_not_a_downgrade(self):
        def old_pair(session_name, user_id, debug):
            return MagicMock(), MagicMock()

        with pytest.raises(llv.ProbeRefused) as refused:
            llv.open_clean_jar_session(old_pair, 1, require_debug_node=True)
        assert refused.value.refusal["reason"] == "debug_node_pin_unsupported"

    def test_a_busy_debug_node_is_a_refusal(self):
        class DebugNodeUnavailable(RuntimeError):
            pass

        def pair(session_name, user_id, debug, debug_required=False):
            raise DebugNodeUnavailable("busy")

        with pytest.raises(llv.ProbeRefused) as refused:
            llv.open_clean_jar_session(pair, 1, require_debug_node=True)
        assert refused.value.refusal["reason"] == "debug_node_unavailable"

    @pytest.mark.parametrize("name,reason", [("SessionDeferred", "session_deferred"),
                                             ("ProxyRequired", "proxy_required")])
    def test_a_deferred_or_proxyless_open_is_a_refusal(self, name, reason):
        error = type(name, (BaseException,), {})

        def pair(session_name, user_id, debug, debug_required=False):
            raise error("proxy.internal:8080")

        with pytest.raises(llv.ProbeRefused) as refused:
            llv.open_clean_jar_session(pair, 1, require_debug_node=True)
        assert refused.value.refusal["reason"] == reason
        assert "proxy.internal" not in str(refused.value.refusal)

    def test_a_long_numeric_id_in_the_path_is_masked(self):
        url = "https://www.linkedin.com/posts/7212345678901234567"
        assert llv.mask_page_path(url) == "/posts/[id]"

    def test_any_other_driver_failure_surfaces(self):
        def pair(session_name, user_id, debug, debug_required=False):
            raise RuntimeError("grid down")

        with pytest.raises(RuntimeError):
            llv.open_clean_jar_session(pair, 1, require_debug_node=True)


@pytest.mark.unit
class TestMainCleanJar:
    @staticmethod
    def _report(capsys) -> dict:
        out = capsys.readouterr().out
        return json.loads(out.split(llv.REPORT_JSON_BEGIN)[1].split(llv.REPORT_JSON_END)[0])

    @staticmethod
    def _wire(monkeypatch, browser, calls=None):
        calls = calls if calls is not None else {}
        monkeypatch.setattr(llv, "breaker_reading",
                            lambda: {"readable": True, "open": False, "wait_seconds": 0, "reason": "clear"})

        def pair(session_name, user_id, debug, debug_required=False):
            calls["pair"] = {"debug_required": debug_required, "debug": debug}
            return browser, MagicMock()

        monkeypatch.setattr("cqc_lem.utilities.selenium_util.get_driver_wait_pair", pair)
        monkeypatch.setattr("cqc_lem.utilities.selenium_util.quit_gracefully",
                            lambda d: calls.setdefault("quit", True))
        monkeypatch.setattr("cqc_lem.utilities.db.get_user_email", lambda uid: "owner@example.test")
        monkeypatch.setattr("cqc_lem.utilities.db.get_cookies", lambda url, email: _stored_cookies())
        monkeypatch.setattr(llv, "install_read_only_guard",
                            lambda: calls.setdefault("guard", True) or {})
        real = llv.probe_clean_jar
        monkeypatch.setattr(llv, "probe_clean_jar",
                            lambda driver, cookies: real(driver, cookies, sleep=lambda _s: None))
        return calls

    def test_the_flag_alone_is_enough_to_probe(self, monkeypatch, capsys):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, BODY_FEED, False)})
        calls = self._wire(monkeypatch, browser)
        assert llv.main(["--clean-jar", "--require-debug-node"]) == 0
        report = self._report(capsys)
        assert report["clean_jar"]["state"] == "ok"
        assert report["clean_jar"]["control"]["class"] == "login_form_rendered"
        assert calls["pair"]["debug_required"] is True and calls["quit"] and calls["guard"]
        assert "clean_jar" in report["probe_script"]["capabilities"]
        assert "read_only_guard" in report and report["breaker"]["open"] is False

    def test_the_printed_report_carries_no_cookie_value(self, monkeypatch, capsys):
        browser = FakeBrowser({LOGIN: LOGIN_OK, FEED: (FEED, f"echo {LI_AT} {JSESSION}", False)})
        self._wire(monkeypatch, browser)
        llv.main(["--clean-jar"])
        printed = capsys.readouterr().out
        for value in (LI_AT, JSESSION, BCOOKIE):
            assert value not in printed

    def test_an_open_breaker_refuses_before_any_browser_or_db_read(self, monkeypatch, capsys):
        monkeypatch.setattr(llv, "breaker_reading",
                            lambda: {"readable": True, "open": True, "wait_seconds": 120,
                                     "reason": "the 429 circuit breaker is OPEN for another 120s"})
        monkeypatch.setattr("cqc_lem.utilities.selenium_util.get_driver_wait_pair",
                            MagicMock(side_effect=AssertionError("opened Chrome behind an open breaker")))
        monkeypatch.setattr("cqc_lem.utilities.db.get_cookies",
                            MagicMock(side_effect=AssertionError("read cookies behind an open breaker")))
        assert llv.main(["--clean-jar"]) == llv.BREAKER_REFUSAL_EXIT_CODE
        assert self._report(capsys)["refusal"]["reason"] == "rate_limit_breaker_open"

    def test_an_unreadable_breaker_fails_closed(self, monkeypatch, capsys):
        monkeypatch.setattr(llv, "breaker_reading",
                            lambda: {"readable": False, "open": False, "wait_seconds": 0,
                                     "reason": "Redis is unavailable"})
        monkeypatch.setattr("cqc_lem.utilities.selenium_util.get_driver_wait_pair",
                            MagicMock(side_effect=AssertionError("opened Chrome with no breaker read")))
        assert llv.main(["--clean-jar"]) == llv.BREAKER_REFUSAL_EXIT_CODE
        assert self._report(capsys)["refusal"]["reason"] == "rate_limit_breaker_unreadable"

    def test_a_busy_debug_node_exits_75(self, monkeypatch, capsys):
        class DebugNodeUnavailable(RuntimeError):
            pass

        monkeypatch.setattr(llv, "breaker_reading",
                            lambda: {"readable": True, "open": False, "wait_seconds": 0, "reason": "clear"})
        monkeypatch.setattr("cqc_lem.utilities.db.get_user_email", lambda uid: "owner@example.test")
        monkeypatch.setattr("cqc_lem.utilities.db.get_cookies", lambda url, email: _stored_cookies())

        def pair(session_name, user_id, debug, debug_required=False):
            raise DebugNodeUnavailable("busy")

        monkeypatch.setattr("cqc_lem.utilities.selenium_util.get_driver_wait_pair", pair)
        assert llv.main(["--clean-jar", "--require-debug-node"]) == llv.BREAKER_REFUSAL_EXIT_CODE
        assert self._report(capsys)["refusal"]["reason"] == "debug_node_unavailable"

    def test_a_guard_that_raises_still_quits_the_browser(self, monkeypatch):
        browser = FakeBrowser({LOGIN: LOGIN_OK})
        calls = self._wire(monkeypatch, browser)
        monkeypatch.setattr(llv, "install_read_only_guard",
                            MagicMock(side_effect=RuntimeError("guard failed")))
        with pytest.raises(RuntimeError):
            llv.main(["--clean-jar"])
        assert calls.get("quit") is True
        assert browser.visited == []

    def test_a_cookie_read_fault_reports_the_class_only(self, monkeypatch, capsys):
        browser = FakeBrowser({LOGIN: LOGIN_OK})
        self._wire(monkeypatch, browser)

        def boom(*_a):
            raise ValueError("decrypt failed for secret-ish detail")

        monkeypatch.setattr("cqc_lem.utilities.db.get_cookies", boom)
        assert llv.main(["--clean-jar"]) == 0
        printed = capsys.readouterr().out
        assert "secret-ish" not in printed and "stored_cookies_unreadable" in printed

    def test_a_refusal_never_prints_the_node_or_broker_address(self, monkeypatch, capsys):
        monkeypatch.setattr(llv, "breaker_reading",
                            lambda: {"readable": False, "open": False, "wait_seconds": 0,
                                     "reason": "the breaker state could not be read "
                                               "(ConnectionError: Error 111 connecting to "
                                               "redis.internal:6379. Connection refused.)"})
        assert llv.main(["--clean-jar"]) == llv.BREAKER_REFUSAL_EXIT_CODE
        out = capsys.readouterr().out
        assert "redis.internal" not in out and "6379" not in out
        assert "rate_limit_breaker_unreadable" in out

    def test_a_busy_node_refusal_carries_fixed_text_not_the_exception(self):
        class DebugNodeUnavailable(RuntimeError):
            pass

        def pair(session_name, user_id, debug, debug_required=False):
            raise DebugNodeUnavailable("debug node 10.0.0.5:4444 unavailable (registered=True)")

        with pytest.raises(llv.ProbeRefused) as refused:
            llv.open_clean_jar_session(pair, 1, require_debug_node=True)
        assert "10.0.0.5" not in json.dumps(refused.value.refusal)
        assert "4444" not in json.dumps(refused.value.refusal)

    def test_it_runs_alone(self):
        with pytest.raises(SystemExit):
            llv.main(["--clean-jar", "--feed-sort"])
        with pytest.raises(SystemExit):
            llv.main(["--clean-jar", "--sweep"])

    def test_there_is_no_override_flag(self):
        assert not [a for a in llv.build_parser()._actions
                    if any("force" in o or "override" in o or "ignore-breaker" in o
                           for o in a.option_strings)]

    def test_an_unreadable_user_does_not_stop_the_control(self, monkeypatch, capsys):
        browser = FakeBrowser({LOGIN: LOGIN_OK})
        self._wire(monkeypatch, browser)
        monkeypatch.setattr("cqc_lem.utilities.db.get_user_email", lambda uid: None)
        assert llv.main(["--clean-jar"]) == 0
        assert self._report(capsys)["clean_jar"]["clean_jar"]["class"] == "stored_cookies_unreadable"


@pytest.mark.unit
class TestRegistration:
    def test_the_capability_is_declared(self):
        assert "clean_jar" in llv.probe_script_reading()["capabilities"]

    def test_it_is_not_a_surface_so_no_sweep_ever_lists_it_as_skipped(self):
        """A diagnostic, not a production touchpoint: a `SURFACES` row would read as 'skipped' weekly."""
        assert "clean_jar" not in [s["key"] for s in llv.SURFACES]
        assert "--clean-jar" in llv.build_parser().format_help()
