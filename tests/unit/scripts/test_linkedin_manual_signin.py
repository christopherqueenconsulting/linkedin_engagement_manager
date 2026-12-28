"""Unit tests for the person-driven LinkedIn sign-in helper (scripts/linkedin_manual_signin.py)."""

import importlib.util
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchWindowException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "linkedin_manual_signin.py"
_spec = importlib.util.spec_from_file_location("linkedin_manual_signin", SCRIPT)
lms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lms)

SECRET = "AQEDsecret-cookie-value"
FEED = "https://www.linkedin.com/feed/"
LOGIN = "https://www.linkedin.com/login"
CHECKPOINT = "https://www.linkedin.com/checkpoint/challenge/abc"


class FakeDriver:
    """A browser that steps through pages: `(url, body text, feed rendered, li_at present)`."""

    def __init__(self, *pages):
        self.pages = list(pages)
        self.get = MagicMock()
        self.quit = MagicMock()

    @property
    def current_url(self):
        page = self.pages[0]
        if len(self.pages) > 1:
            self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        self.url, self.body, self.feed, self.cookie = page
        return self.url

    def find_elements(self, by, selector):
        if (by, selector) == (By.TAG_NAME, "body"):
            return [MagicMock(text=self.body)]
        return [MagicMock()] if self.feed else []

    def get_cookie(self, name):
        return {"name": name, "value": SECRET} if self.cookie else None

    def get_cookies(self):
        return [{"name": "li_at", "value": SECRET}]


SIGNED_IN = (FEED, "Start a post", True, True)
SIGNIN_PAGE = (LOGIN, "Sign in", False, False)
CHALLENGE = (CHECKPOINT, "Let's do a quick security check", False, False)


@pytest.fixture
def env(monkeypatch):
    """Every gate open and every dependency faked; tests change the one thing they are about."""
    e = MagicMock()
    e.redis.exists.return_value = 0
    e.now = 0.0

    def sleep(seconds):
        e.now += seconds

    real_wait = lms.wait_for_person
    monkeypatch.setattr(lms, "wait_for_person", lambda driver, seconds: real_wait(
        driver, seconds, sleep=sleep, clock=lambda: e.now))
    monkeypatch.setattr(lms.rate_limit, "shared_redis_client", lambda: e.redis)
    monkeypatch.setattr(lms.rate_limit, "automation_pause_remaining", lambda: 7200)
    monkeypatch.setattr(lms.selenium_util, "SELENIUM_DEBUG_NODE_HOST", "selenium-node-debug")
    e.nodes = [{"uri": "http://pool:5555", "slots": [{"session": {"sessionId": "lane"}}]},
               {"uri": "http://selenium-node-debug:5555", "slots": [{"session": None}, {}]}]
    monkeypatch.setattr(lms.requests, "get", e.http)
    e.http.return_value.json.side_effect = lambda: {"value": {"nodes": e.nodes}}
    monkeypatch.setattr(lms, "get_user_email", e.email)
    e.email.return_value = "person@example.com"
    monkeypatch.setattr(lms.selenium_util, "_take_account_session_lock", e.take_lock)
    e.take_lock.return_value = ("account-session:1", "token")
    monkeypatch.setattr(lms.selenium_util, "_release_account_session_lock", e.release_lock)
    e.open.__signature__ = inspect.signature(lms.selenium_util.get_docker_driver)
    monkeypatch.setattr(lms.selenium_util, "get_docker_driver", e.open)
    e.persist.return_value = True
    monkeypatch.setattr(lms, "_persist_session_cookies", e.persist)
    return e


def run(env, capsys, *pages, argv=("--user-id", "1")):
    """Run main() over `pages`; returns (exit code, report, full output)."""
    if pages:
        env.driver = FakeDriver(*pages)
        env.open.return_value = env.driver
    code = lms.main(list(argv))
    out = capsys.readouterr().out
    report = json.loads(out.split(lms.REPORT_JSON_BEGIN)[1].split(lms.REPORT_JSON_END)[0])
    return code, report, out


def test_success_saves_once_and_closes_the_browser(env, capsys):
    code, report, out = run(env, capsys, SIGNIN_PAGE, CHALLENGE, SIGNED_IN)
    assert code == 0
    assert report == {"user_id": 1, "saved": True, "refused": False, "reason": None}
    assert "\nsaved\n" in out
    env.persist.assert_called_once_with(env.driver, "person@example.com")
    env.driver.get.assert_called_once_with(LOGIN)
    env.driver.quit.assert_called_once()
    env.release_lock.assert_called_once_with(("account-session:1", "token"))


def test_browser_opens_as_a_lane_would_but_pinned_to_the_debug_node(env, capsys):
    run(env, capsys, SIGNED_IN)
    env.open.assert_called_once_with(user_id=1, session_name="Manual Sign-in", debug_required=True,
                                     user_started=True, needs_images=True, headless=False,
                                     verify_tls=True)


def test_an_image_without_the_certificate_check_opens_no_browser(env, capsys, monkeypatch):
    monkeypatch.setattr(lms.selenium_util, "get_docker_driver", lambda user_id=None: None)
    code, report, _ = run(env, capsys, SIGNED_IN)
    assert (code, report["reason"]) == (75, "tls_verify_unsupported")
    env.persist.assert_not_called()


def test_chrome_has_a_window_for_the_person_to_use(env, capsys):
    # get_docker_driver defaults to headless, which left the viewer blank on the first live run.
    run(env, capsys, SIGNED_IN)
    assert env.open.call_args.kwargs["headless"] is False


@pytest.mark.parametrize("pages, reason", [
    ([SIGNIN_PAGE], "timeout"),
    ([CHALLENGE], "challenge_not_cleared"),
    ([(FEED, "", False, True)], "timeout"),            # feed address, nothing rendered
    ([(FEED, "Start a post", True, False)], "timeout"),  # feed rendered, no session cookie
    ([("https://evil.example/feed/", "", True, True)], "timeout"),
    ([(CHECKPOINT, "", True, True)], "challenge_not_cleared"),
    ([(FEED, "HTTP ERROR 429", False, True)], "rate_limited"),
    ([(LOGIN, "HTTP ERROR 429", False, False)], "rate_limited"),
    ([(FEED, "ERR_TOO_MANY_REDIRECTS", False, True)], "redirect_loop"),
    ([SIGNIN_PAGE, NoSuchWindowException("gone")], "browser_closed"),
    ([SIGNIN_PAGE, InvalidSessionIdException("gone")], "browser_closed"),
    ([WebDriverException("chrome not reachable")], "browser_unreadable"),
])
def test_anything_but_a_rendered_signed_in_feed_saves_nothing(env, capsys, pages, reason):
    code, report, out = run(env, capsys, *pages)
    assert (code, report["saved"], report["reason"]) == (1, False, reason)
    assert f"not saved: {reason}" in out
    env.persist.assert_not_called()
    env.driver.quit.assert_called_once()
    env.release_lock.assert_called_once()


def test_a_page_that_is_briefly_unreadable_does_not_end_the_wait(env, capsys):
    code, _, _ = run(env, capsys, WebDriverException("mid-navigation"), SIGNED_IN)
    assert code == 0


def test_a_second_session_on_the_debug_node_ends_the_wait_unsaved(env, capsys):
    busy = [{"uri": "http://selenium-node-debug:5555", "slots": [{"session": {"id": 1}}, {"session": {"id": 2}}]}]
    env.http.return_value.json.side_effect = [{"value": {"nodes": env.nodes}}, {"value": {"nodes": busy}}]
    code, report, _ = run(env, capsys, SIGNED_IN)
    assert (code, report["reason"]) == (1, "debug_node_shared")
    env.persist.assert_not_called()
    env.driver.quit.assert_called_once()


def test_a_grid_that_stops_answering_ends_the_wait_unsaved(env, capsys):
    good = MagicMock()
    good.json.return_value = {"value": {"nodes": env.nodes}}
    env.http.side_effect = [good] + [ConnectionError("hub")] * lms.MAX_UNREADABLE_POLLS
    code, report, _ = run(env, capsys, SIGNED_IN)
    assert (code, report["reason"]) == (1, "browser_unreadable")
    env.persist.assert_not_called()


def test_the_wait_ends_at_the_requested_minute(env, capsys):
    run(env, capsys, SIGNIN_PAGE, argv=("--user-id", "1", "--wait-minutes", "2"))
    assert 120 <= env.now < 120 + lms.POLL_SECONDS


def _breaker_open(env):
    env.redis.exists.return_value = 1


def _breaker_read_fails(env):
    env.redis.exists.side_effect = ConnectionError("redis://secret-host")


def _debug_node_in_use(env):
    env.nodes[1]["slots"][1]["session"] = {"sessionId": "probe"}


def _debug_node_missing(env):
    env.nodes.pop()


def _hub_down(env):
    env.http.side_effect = ConnectionError("hub")


def _account_in_use(env):
    env.take_lock.side_effect = lms.SessionDeferred(
        1, "x", "account_session_busy", datetime.now(timezone.utc))


def _lock_failed_open(env):
    env.take_lock.return_value = ("account-session:1", "no-redis")


@pytest.mark.parametrize("arrange, reason", [
    (_breaker_open, "breaker_open"),
    (_breaker_read_fails, "breaker_unreadable"),
    (_debug_node_in_use, "debug_node_busy"),
    (_debug_node_missing, "debug_node_unavailable"),
    (_hub_down, "debug_node_unreadable"),
    (_account_in_use, "account_busy"),
    (_lock_failed_open, "account_lock_unavailable"),
])
def test_a_closed_gate_refuses_with_75_and_opens_no_browser(env, capsys, arrange, reason):
    arrange(env)
    code, report, _ = run(env, capsys)
    assert (code, report["refused"], report["reason"]) == (75, True, reason)
    env.open.assert_not_called()
    env.persist.assert_not_called()


def test_no_redis_refuses(env, capsys, monkeypatch):
    monkeypatch.setattr(lms.rate_limit, "shared_redis_client", lambda: None)
    code, report, _ = run(env, capsys)
    assert (code, report["reason"]) == (75, "breaker_unreadable")
    env.open.assert_not_called()


def test_debug_node_taken_between_the_check_and_the_open_refuses(env, capsys):
    env.open.side_effect = lms.selenium_util.DebugNodeUnavailable("busy")
    code, report, _ = run(env, capsys)
    assert (code, report["reason"]) == (75, "debug_node_unavailable")
    env.release_lock.assert_called_once()


def test_unknown_user_opens_no_browser(env, capsys):
    env.email.return_value = None
    code, report, _ = run(env, capsys)
    assert (code, report["reason"]) == (1, "unknown_user")
    env.open.assert_not_called()


def test_signin_page_that_does_not_load(env, capsys):
    env.driver = FakeDriver(SIGNIN_PAGE)
    env.driver.get.side_effect = WebDriverException("ERR_PROXY_CONNECTION_FAILED")
    env.open.return_value = env.driver
    code, report, _ = run(env, capsys)
    assert (code, report["reason"]) == (1, "signin_page_failed")
    env.driver.quit.assert_called_once()


def test_a_save_that_does_not_land_is_reported_and_not_retried(env, capsys):
    env.persist.return_value = False
    code, report, _ = run(env, capsys, SIGNED_IN)
    assert (code, report["reason"]) == (1, "store_failed")
    env.persist.assert_called_once()


@pytest.mark.parametrize("first_result", [True, False])
def test_second_save_in_one_run_is_refused(env, first_result):
    env.persist.return_value = first_result
    saver = lms.SessionSaver("person@example.com")
    try:
        saver.save(MagicMock())
    except lms.NotSaved:
        pass
    with pytest.raises(lms.NotSaved, match="already_attempted"):
        saver.save(MagicMock())
    env.persist.assert_called_once()


def test_output_and_log_never_carry_a_cookie_an_email_or_error_text(env, capsys, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(lms, "log_error", log)
    _, _, saved = run(env, capsys, SIGNED_IN)
    env.persist.side_effect = RuntimeError(f"{SECRET} http://user:pw@proxy-host:1234")
    code, report, failed = run(env, capsys, SIGNED_IN)
    assert (code, report["reason"]) == (1, "error_RuntimeError")
    for text in (SECRET, "proxy-host", "person@example.com"):
        assert text not in saved + failed + str(log.call_args_list)
    log.assert_called_once()
    assert "RuntimeError in " in log.call_args.args[0]


@pytest.mark.parametrize("remaining, expected", [
    (7200, "still ON (120 min left) and must stay on"), (0, "WARNING: the automation pause is OFF")])
def test_the_pause_is_reported_truthfully_and_never_gates(env, capsys, monkeypatch, remaining, expected):
    monkeypatch.setattr(lms.rate_limit, "automation_pause_remaining", lambda: remaining)
    code, _, out = run(env, capsys, SIGNED_IN)
    assert code == 0
    assert expected in out


@pytest.mark.parametrize("argv", [
    [], ["--user-id", "1", "--wait-minutes", "0"], ["--user-id", "1", "--wait-minutes", "31"],
    ["--user-id", "1", "--wait-minutes", "x"]])
def test_bad_arguments_never_start(env, argv):
    with pytest.raises(SystemExit) as e:
        lms.main(argv)
    assert e.value.code == 2
    env.open.assert_not_called()


def test_the_script_has_no_way_to_act_on_the_page():
    source = SCRIPT.read_text(encoding="utf-8")
    for call in ("send_keys", ".click(", "execute_script", "ActionChains", "pause_automation(",
                 "resume_automation(", "clear_rate_limit("):
        assert call not in source
