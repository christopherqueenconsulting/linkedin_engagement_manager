"""Unit tests for the message-thread resolution ladder (issue #731).

Every route gets a stubbed driver: the point of the ladder is that a route which finds nothing (or
raises) hands off to the next one, and that NO route counts until the thread is provably open.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import NoSuchWindowException, WebDriverException
from selenium.webdriver.common.by import By

from cqc_lem.utilities.linkedin import message_thread as mt

pytestmark = pytest.mark.unit

PROFILE = "https://www.linkedin.com/in/jane-doe-8a4b21/"
URN = "urn:li:fsd_profile:ACoAAABCDEF"
# What a real profile page carries: the VIEWER's own URN (the Me menu) lands in the document before
# the person being viewed, so "first URN in the page" is routinely somebody else.
VIEWER_URN = "urn:li:fsd_profile:ACoAAAVIEWER"
PAGE_MODEL = ('{"me":{"entityUrn":"' + VIEWER_URN + '"},'
              '"included":[{"publicIdentifier":"jane-doe-8a4b21","entityUrn":"' + URN + '"}]}')

MAIN_ANCHOR = (By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")
ANY_ANCHOR = (By.CSS_SELECTOR, "a[href*='/messaging/compose/']")
TEXT_NODE = (By.XPATH, mt._TEXT_NODE_LOCATORS[0][1])
COMPOSE_HREF = "/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AACoAAABCDEF"
ORIGIN = "origin-window"


class FakeElement:
    def __init__(self, attrs: dict = None, text: str = "", displayed: bool = True,
                 children: dict = None, on_click=None, size: dict = None):
        self._attrs = attrs or {}
        self.text = text
        self._displayed = displayed
        self._children = children or {}
        self._on_click = on_click
        self.clicked = 0
        # A rendered control by default; the `0x0` sticky-header duplicate passes `size=` explicitly.
        self.size = {"width": 120, "height": 32} if size is None else size

    def is_displayed(self):
        return self._displayed

    def get_attribute(self, name):
        return self._attrs.get(name)

    def find_elements(self, by, value):
        return self._children.get((by, value), [])

    def click(self):
        self.clicked += 1
        if self._on_click:
            self._on_click()

    def clear(self):
        self.text = ""

    def send_keys(self, *_keys):
        return None


class _FakeSwitchTo:
    def __init__(self, driver):
        self._driver = driver

    def window(self, handle):
        if handle not in self._driver.window_handles:
            raise NoSuchWindowException(f"no such window: {handle}")
        self._driver.current_window_handle = handle
        self._driver.switched.append(handle)


class FakeDriver:
    """A driver whose DOM is a dict of locator -> elements, mutated by whatever a click does.

    Windows are modelled too (issue #1796): `window_handles` starts as the one ORIGIN window, a click
    handler may append a handle, and `_THREAD_STATE_JS` / `current_url` answer for whichever window
    the driver is currently switched to (`window_threads` / `window_urls`), falling back to the
    origin's `thread` / last `get`.
    """

    def __init__(self, dom: dict = None, thread=None, page_source: str = ""):
        self.dom = dom or {}
        # `thread` is the reading _THREAD_STATE_JS should return; None means "nothing open yet".
        self.thread = thread
        self.page_source = page_source
        self.urls = []
        self.queries = []
        self.sender = None
        self.body = None
        # What the recipient chain reads, per source; None means the script found nothing at all.
        self.recipient = None
        self.recipient_args = None
        # What the page-native editor signal reads; None means the script found nothing (#2463).
        self.editors = None
        self.window_handles = [ORIGIN]
        self.current_window_handle = ORIGIN
        self.window_threads = {}
        self.window_urls = {}
        self.switched = []
        self.closed = []
        self.switch_to = _FakeSwitchTo(self)

    def get(self, url):
        self.urls.append(url)

    @property
    def current_url(self):
        if self.current_window_handle in self.window_urls:
            return self.window_urls[self.current_window_handle]
        return self.urls[-1] if self.urls else ""

    def close(self):
        handle = self.current_window_handle
        if handle not in self.window_handles:
            raise NoSuchWindowException("target window already closed")
        self.window_handles.remove(handle)
        self.closed.append(handle)
        self.current_window_handle = None

    def find_elements(self, by, value):
        self.queries.append((by, value))
        return self.dom.get((by, value), [])

    def execute_script(self, script, *args):
        if script is mt._THREAD_STATE_JS:
            if self.current_window_handle in self.window_threads:
                return self.window_threads[self.current_window_handle]
            return self.thread or {"events": 0, "composer": False, "overlay": False}
        if script is mt._LAST_SENDER_JS:
            return self.sender
        if script is mt._LAST_MESSAGE_JS:
            return self.body
        if script is mt._RECIPIENT_PILL_JS:
            self.recipient_args = args
            return self.recipient
        if script is mt._MESSAGE_EDITOR_JS:
            return self.editors
        if "arguments[0].click()" in script:
            args[0].click()
            return None
        return None


def _opens(driver, events=4, overlay=False):
    """A click handler that makes the thread render."""
    def _handler():
        driver.thread = {"events": events, "composer": True, "overlay": overlay}
    return _handler


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mt.time, "sleep", lambda *_a, **_k: None)


class TestSlugAndName:
    def test_slug_is_lowercased_and_query_stripped(self):
        assert mt.profile_slug("https://x/in/Jane-Doe-8a4b21/?x=1") == "jane-doe-8a4b21"

    def test_no_slug_is_empty_not_none(self):
        assert mt.profile_slug("https://x/company/acme") == ""
        assert mt.profile_slug(None) == ""

    def test_name_drops_the_trailing_id_segment(self):
        assert mt.name_from_profile_url(PROFILE) == "jane doe"

    def test_name_is_empty_when_there_is_no_slug(self):
        assert mt.name_from_profile_url("https://x/feed/") == ""


class TestThreadReading:
    def test_overlay_and_page_are_both_recognized(self):
        d = FakeDriver(thread={"events": 7, "composer": True, "overlay": True})
        assert mt.thread_reading(d) == {"events": 7, "composer": True, "surface": "overlay"}
        d.thread = {"events": 7, "composer": True, "overlay": False}
        assert mt.thread_reading(d)["surface"] == "page"

    def test_nothing_open_has_no_surface(self):
        assert mt.thread_reading(FakeDriver())["surface"] is None

    def test_a_js_failure_reads_as_closed_rather_than_raising(self):
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("boom")
        assert mt.thread_reading(d) == {"events": 0, "composer": False, "surface": None}

    def test_a_non_numeric_event_count_is_zero(self):
        d = FakeDriver(thread={"events": "lots", "composer": False, "overlay": False})
        assert mt.thread_reading(d)["events"] == 0

    def test_a_crashed_tab_raises_instead_of_reading_as_closed(self):
        # Issue #2421: swallowing a crash let `_wait_thread_open` re-poll the dead tab and warn on
        # every poll, which escalated into a `$exception` within one follow-up run.
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("tab crashed\n  (Session info: chrome=153)")
        with patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.thread_reading(d)
        warn.assert_not_called()

    def test_a_crashed_tab_ends_the_wait_on_the_first_poll(self):
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("tab crashed")
        with pytest.raises(WebDriverException):
            mt._wait_thread_open(d, timeout=60)
        assert d.execute_script.call_count == 1


class TestWaitThreadOpen:
    """A bare composer must not end the wait.

    LinkedIn paints the compose form before the message list, and a thread reported with zero
    events is UNKNOWN — which parks that person's follow-up.
    """

    def test_events_that_arrive_after_the_composer_are_still_read(self, monkeypatch):
        readings = [{"events": 0, "composer": True, "surface": "page"},
                    {"events": 0, "composer": True, "surface": "page"},
                    {"events": 9, "composer": True, "surface": "page"}]
        monkeypatch.setattr(mt, "thread_reading", lambda _d: readings.pop(0))
        assert mt._wait_thread_open(MagicMock(), timeout=5)["events"] == 9

    def test_a_composer_only_thread_is_still_returned_once_the_budget_is_spent(self, monkeypatch):
        monkeypatch.setattr(mt, "thread_reading",
                            lambda _d: {"events": 0, "composer": True, "surface": "page"})
        reading = mt._wait_thread_open(MagicMock(), timeout=0)
        assert reading["composer"] is True and reading["events"] == 0

    def test_nothing_rendered_is_nothing_rendered(self, monkeypatch):
        monkeypatch.setattr(mt, "thread_reading",
                            lambda _d: {"events": 0, "composer": False, "surface": None})
        assert mt._wait_thread_open(MagicMock(), timeout=0) == {"events": 0, "composer": False,
                                                                "surface": None}


class TestNameMatches:
    """Whole-word, both directions of harm.

    A loose match opens a stranger's thread, and a loose SELF match reads their reply as our own
    message and sends the follow-up anyway.
    """

    def test_a_full_name_matches_inside_a_label(self):
        assert mt.name_matches("Jane Doe", "Jane Doe\nthanks!")

    def test_case_and_whitespace_are_ignored(self):
        assert mt.name_matches("  jane   doe ", "JANE\nDOE")

    def test_a_prefix_of_a_longer_name_does_not_match(self):
        assert not mt.name_matches("Jane", "Janet Smithers")
        assert not mt.name_matches("Chris", "Christine Baker")

    def test_a_trailing_suffix_still_matches(self):
        assert mt.name_matches("Christopher Queen", "Christopher Queen, MBA")

    def test_empty_either_side_is_never_a_match(self):
        assert not mt.name_matches("", "Jane Doe")
        assert not mt.name_matches("Jane Doe", "")
        assert not mt.name_matches(None, None)


class TestRoutes:
    def _ladder(self, driver, person_name=None):
        return mt.open_message_thread(driver, MagicMock(), PROFILE, person_name=person_name,
                                      timeout=0)

    def test_anchor_route_wins_on_todays_dom(self):
        d = FakeDriver()
        anchor = FakeElement({"href": "/messaging/compose/?profileUrn=x"}, on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [anchor]
        result = self._ladder(d)
        assert result.opened and result.route == mt.ROUTE_ANCHOR
        assert result.events == 4 and result.surface == "page"
        assert result.tried == [mt.ROUTE_ANCHOR]

    def test_the_button_route_is_retired(self):
        # Issue #1796, grounded 2026-09-01 on two profiles: `button[aria-label^='Message']` and
        # `//button[normalize-space()='Message']` match ZERO elements — the affordance is an <a>.
        # The route is gone, not emptied: nothing persists route ids, and a dead rung was paying
        # its full poll budget on every walk.
        d = FakeDriver()
        btn = FakeElement({"aria-label": "Message Jane"}, on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "button[aria-label^='Message']")] = [btn]
        d.dom[(By.XPATH, "//button[normalize-space()='Message']")] = [btn]
        result = self._ladder(d)
        assert not result.opened and btn.clicked == 0
        assert "button" not in mt.ROUTES and "button" not in result.tried
        assert not hasattr(mt, "ROUTE_BUTTON") and not hasattr(mt, "_BUTTON_LOCATORS")
        assert (By.CSS_SELECTOR, "button[aria-label^='Message']") not in d.queries
        assert (By.XPATH, "//button[normalize-space()='Message']") not in d.queries
        with pytest.raises(ValueError):
            mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0, skip_routes=("button",))

    def test_text_node_route_catches_a_tag_agnostic_control(self):
        d = FakeDriver()
        el = FakeElement(text="Message", on_click=_opens(d, overlay=True))
        d.dom[(By.XPATH, mt._TEXT_NODE_LOCATORS[0][1])] = [el]
        result = self._ladder(d)
        assert result.route == mt.ROUTE_TEXT_NODE
        assert result.surface == "overlay"

    def test_overflow_route_opens_the_more_menu_then_the_control_inside_it(self):
        d = FakeDriver()
        item = FakeElement(text="Message", on_click=_opens(d))

        def _reveal():
            d.dom[(By.XPATH, mt._TEXT_NODE_LOCATORS[0][1])] = [item]

        more = FakeElement({"aria-label": "More actions"}, on_click=_reveal)
        d.dom[(By.CSS_SELECTOR, "main button[aria-label^='More actions']")] = [more]
        result = self._ladder(d)
        assert result.route == mt.ROUTE_OVERFLOW
        assert more.clicked == 1

    def test_direct_url_route_builds_the_compose_url_from_the_profile_urn(self):
        d = FakeDriver(page_source=PAGE_MODEL)

        def _get(url):
            d.urls.append(url)
            if "compose" in url:
                d.thread = {"events": 2, "composer": True, "overlay": False}

        d.get = _get
        result = self._ladder(d)
        assert result.route == mt.ROUTE_DIRECT_URL
        # `recipient` is what ADDS the person; profileUrn alone opens an unaddressed composer.
        assert d.urls[-1] == (f"{mt.COMPOSE_URL}?profileUrn=urn%3Ali%3Afsd_profile%3AACoAAABCDEF"
                              f"&recipient=ACoAAABCDEF"
                              f"&screenContext={mt._COMPOSE_SCREEN_CONTEXT}")

    def test_the_urn_is_captured_before_any_route_navigates_away(self):
        # An earlier route can leave us on a page that no longer carries the person's URN — the
        # direct-URL fallback would then have nothing to build from.
        d = FakeDriver(page_source=PAGE_MODEL)
        dud = FakeElement({"href": "/messaging/compose/?x"})

        def _get(url):
            d.urls.append(url)
            if url != PROFILE:
                d.page_source = ""  # the profile page is gone once a route navigates
            if "compose" in url:
                d.thread = {"events": 1, "composer": True, "overlay": False}

        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [dud]
        d.get = _get
        result = self._ladder(d)
        assert result.route == mt.ROUTE_DIRECT_URL
        assert "profileUrn=urn%3Ali%3Afsd_profile%3AACoAAABCDEF" in d.urls[-1]

    def test_direct_url_route_rejects_a_zero_event_composer(self):
        # Issue #1851: this URL is a COMPOSE surface, not a thread view. With no prior history it
        # renders a blank composer addressed to nobody-yet — indistinguishable from a genuinely
        # empty real thread — so it must not count as opened here.
        d = FakeDriver(page_source=PAGE_MODEL)
        d.thread = {"events": 0, "composer": True, "overlay": False}
        assert mt._try_direct_url(d, 0, None, PROFILE) is None

    def test_direct_url_route_accepts_a_reading_with_events(self):
        d = FakeDriver(page_source=PAGE_MODEL)
        d.thread = {"events": 1, "composer": True, "overlay": False}
        reading = mt._try_direct_url(d, 0, None, PROFILE)
        assert reading is not None and reading["events"] == 1

    def test_a_zero_event_direct_url_composer_falls_through_to_messaging_search(self):
        # The whole point of the fix: route five's false "opened" used to stop the ladder before
        # route six — the one most likely to find real history — ever ran.
        d = FakeDriver(page_source=PAGE_MODEL)
        convo = FakeElement(text="Jane Doe\nthanks!", on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "li.msg-conversation-listitem")] = [convo]

        def _get(url):
            d.urls.append(url)
            if "compose" in url:
                d.thread = {"events": 0, "composer": True, "overlay": False}

        d.get = _get
        with patch.object(mt, "find_first", return_value=FakeElement()):
            result = self._ladder(d, person_name="Jane Doe")
        assert result.route == mt.ROUTE_MESSAGING_SEARCH
        assert result.tried == [mt.ROUTE_ANCHOR, mt.ROUTE_TEXT_NODE, mt.ROUTE_OVERFLOW,
                                mt.ROUTE_DIRECT_URL, mt.ROUTE_MESSAGING_SEARCH]

    def test_direct_url_route_prefers_the_compose_anchors_own_urn(self):
        d = FakeDriver(page_source="<code>urn:li:fsd_profile:WRONGONE</code>")
        d.dom[(By.CSS_SELECTOR, "a[href*='profileUrn=']")] = [
            FakeElement({"href": "https://x/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ARIGHT"})]
        assert mt.profile_urn_from_page(d, PROFILE) == "urn:li:fsd_profile:RIGHT"

    def test_the_page_model_urn_is_the_one_beside_this_persons_slug(self):
        # The viewer's own URN (Me menu) comes FIRST in the document. Taking it would compose to
        # ourselves and then judge this person's follow-up from our own thread.
        assert mt.profile_urn_from_page(FakeDriver(page_source=PAGE_MODEL), PROFILE) == URN

    def test_a_page_with_no_urn_for_this_person_yields_none_rather_than_a_stranger(self):
        d = FakeDriver(page_source='{"me":{"entityUrn":"' + VIEWER_URN + '"}}')
        assert mt.profile_urn_from_page(d, PROFILE) is None
        # …and with nothing to build from, the direct-URL route never navigates.
        assert mt._try_direct_url(d, 0, None, PROFILE) is None
        assert d.urls == []

    def test_a_urn_cannot_be_resolved_without_a_slug_to_scope_it(self):
        d = FakeDriver(page_source=PAGE_MODEL)
        assert mt.profile_urn_from_page(d, "https://x/feed/") is None

    def test_messaging_search_route_opens_the_matching_conversation(self):
        d = FakeDriver()
        convo = FakeElement(text="Jane Doe\nthanks!", on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "li.msg-conversation-listitem")] = [convo]
        box = FakeElement()
        with patch.object(mt, "find_first", return_value=box):
            result = self._ladder(d, person_name="Jane Doe")
        assert result.route == mt.ROUTE_MESSAGING_SEARCH
        assert mt.MESSAGING_URL in d.urls

    def test_messaging_search_skips_a_conversation_with_somebody_else(self):
        d = FakeDriver()
        other = FakeElement(text="Bob Smith\nhello", on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "li.msg-conversation-listitem")] = [other]
        with patch.object(mt, "find_first", return_value=FakeElement()):
            result = self._ladder(d, person_name="Jane Doe")
        assert not result.opened
        assert other.clicked == 0

    def test_messaging_search_does_not_match_a_name_that_merely_starts_the_same(self):
        # 'Jane' is a substring of 'Janet' — opening her thread would judge Jane's follow-up from a
        # stranger's conversation, which is the spam this whole issue is about.
        d = FakeDriver()
        janet = FakeElement(text="Janet Smithers\nsure thing", on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "li.msg-conversation-listitem")] = [janet]
        with patch.object(mt, "find_first", return_value=FakeElement()):
            result = self._ladder(d, person_name="Jane")
        assert not result.opened and janet.clicked == 0

    def test_messaging_search_rejects_a_row_that_links_to_a_different_profile(self):
        # The label may read right and the link still name somebody else — the link wins.
        d = FakeDriver()
        link = FakeElement({"href": "https://www.linkedin.com/in/jane-doe-other-99/"})
        convo = FakeElement(text="Jane Doe", children={(By.TAG_NAME, "a"): [link]},
                            on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "li.msg-conversation-listitem")] = [convo]
        with patch.object(mt, "find_first", return_value=FakeElement()):
            result = self._ladder(d, person_name="Jane Doe")
        assert not result.opened and convo.clicked == 0

    def test_messaging_search_matches_on_the_profile_slug_when_the_name_does_not(self):
        d = FakeDriver()
        link = FakeElement({"href": "https://www.linkedin.com/in/JANE-DOE-8a4b21/"})
        convo = FakeElement(text="J. Doe", children={(By.TAG_NAME, "a"): [link]},
                            on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "li.msg-conversation-listitem")] = [convo]
        with patch.object(mt, "find_first", return_value=FakeElement()):
            result = self._ladder(d, person_name="Jane Doe")
        assert result.route == mt.ROUTE_MESSAGING_SEARCH

    def test_missing_search_box_is_not_a_warning(self):
        """Messaging search is the LAST route in the ladder — reached only once every earlier route has already failed.

        A missing search box there is the expected shape of "this account cannot message this
        person at all" (or the messaging SPA didn't boot, issue #1774), not selector rot, so it
        must not WARN — a WARNING here recurred into `RecurringWarning: Selector miss: Messaging
        search box` for working refusal-to-follow-up-blind behavior (issue #1783), the same
        reasoning `open_message_thread` already applies to the ladder as a whole (issue #1752).
        """
        d = FakeDriver()
        with patch.object(mt, "find_first", return_value=None) as find_first:
            result = mt._try_messaging_search(d, MagicMock(), "Jane Doe", PROFILE, timeout=0)
        assert result is None
        find_first.assert_called_once()
        assert find_first.call_args.kwargs.get("warn_on_miss") is False


class TestLadderContract:
    def test_a_control_that_clicks_but_opens_nothing_is_not_a_success(self):
        # The whole failure mode of the old code: the click "worked" and nothing was verified.
        d = FakeDriver()
        dud = FakeElement({"href": "/messaging/compose/?x"})
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [dud]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert dud.clicked == 1  # it WAS clicked — it just never produced a readable thread
        assert not result.opened and result.route is None
        assert result.tried == list(mt.ROUTES)

    def test_no_route_opening_logs_debug_not_warning(self):
        # issue #1752: exhausting every route is the expected outcome for anyone this account
        # cannot message this way (not connected, InMail-only, messaging restricted) — not selector
        # rot. `check_dm_replied` already turns this into ThreadState.UNKNOWN and skips the
        # follow-up, so a WARNING here recurred and filed a RecurringWarning for working
        # skip-rather-than-guess behavior. This must stay DEBUG and never reach `log_escalation`.
        d = FakeDriver()
        dud = FakeElement({"href": "/messaging/compose/?x"})
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [dud]
        with patch.object(mt, "log_warning") as warn, patch.object(mt, "log_debug") as debug:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened
        warn.assert_not_called()
        assert any("No route opened a message thread" in call.args[0]
                   for call in debug.call_args_list)

    def test_a_raising_route_does_not_end_the_ladder(self):
        d = FakeDriver()
        with patch.object(mt, "_try_control",
                          side_effect=[RuntimeError("route 1 exploded"),
                                       {"events": 3, "composer": True, "surface": "page"}]):
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.route == mt.ROUTE_TEXT_NODE
        assert result.tried == [mt.ROUTE_ANCHOR, mt.ROUTE_TEXT_NODE]

    def test_a_hidden_control_is_never_clicked(self):
        d = FakeDriver()
        hidden = FakeElement({"href": "/messaging/compose/?x"}, displayed=False, on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [hidden]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened

    def test_a_crashed_tab_ends_the_ladder_without_a_warning_per_route(self):
        # Issue #2421: every later route fails on the same dead tab, so walking on only warned once
        # per route. The crash re-raises for the lane to end its run on ONE warning.
        d = FakeDriver()
        with patch.object(mt, "_try_control",
                          side_effect=WebDriverException("tab crashed")) as route, \
             patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert route.call_count == 1
        warn.assert_not_called()

    def test_a_crashed_tab_on_the_profile_navigation_raises(self):
        d = FakeDriver()
        d.get = MagicMock(side_effect=WebDriverException("tab crashed"))
        with patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        warn.assert_not_called()

    def test_a_proxy_fault_on_the_profile_navigation_raises_unwarned(self):
        # #2998: warning per thread escalated into a grouped `$exception`; the lane ends the run.
        d = FakeDriver()
        d.get = MagicMock(side_effect=WebDriverException(
            "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED"))
        with patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        warn.assert_not_called()

    def test_a_proxy_fault_in_a_route_ends_the_ladder_without_a_warning_per_route(self):
        # #3020 (regression of #2998): a route's own navigation hit the proxy fault and each route
        # warned, escalating into a grouped `$exception`. It re-raises for the lane's ONE warning.
        d = FakeDriver()
        with patch.object(mt, "_try_control", side_effect=WebDriverException(
                "unknown error: net::ERR_PROXY_AUTH_UNSUPPORTED")) as route, \
             patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert route.call_count == 1
        warn.assert_not_called()

    def test_a_navigation_failure_returns_closed_rather_than_raising(self):
        d = FakeDriver()
        d.get = MagicMock(side_effect=WebDriverException("no session"))
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened and result.tried == []

    def test_skip_routes_stops_before_the_named_route(self):
        # The read-only live probe skips messaging-search so the ladder never types into its search
        # box (issue #1857). The route function must not run at all, and the walk records it skipped.
        d = FakeDriver()
        with patch.object(mt, "_try_messaging_search") as search:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0,
                                            skip_routes=(mt.ROUTE_MESSAGING_SEARCH,))
        search.assert_not_called()
        assert mt.ROUTE_MESSAGING_SEARCH not in result.tried
        assert result.skipped == [mt.ROUTE_MESSAGING_SEARCH]
        assert not result.opened

    def test_skip_routes_defaults_to_walking_every_route(self):
        # No skip list → the full ladder still runs, unchanged for production callers.
        d = FakeDriver()
        with patch.object(mt, "_try_messaging_search", return_value=None) as search:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        search.assert_called_once()
        assert result.tried == list(mt.ROUTES) and result.skipped == []

    def test_an_unknown_skip_route_name_is_a_caller_typo_that_raises(self):
        # A typo would silently skip nothing and let the ladder reach the route it meant to stop —
        # exactly the #1857 hazard. It must fail loudly instead.
        d = FakeDriver()
        with pytest.raises(ValueError):
            mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0,
                                   skip_routes=("messaging-search",))

    def test_a_base_exception_from_a_route_is_never_swallowed(self):
        # The read-only guard's refusal is a BaseException so the ladder's broad `except Exception`
        # cannot turn a refused write into an ordinary failed walk (the #1857 root cause). Any
        # BaseException from a route must propagate, not be logged and walked past.
        class _Refusal(BaseException):
            pass

        d = FakeDriver()
        with patch.object(mt, "_try_control", side_effect=_Refusal("refused")):
            with pytest.raises(_Refusal):
                mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)

    def test_thread_open_is_falsy_when_nothing_opened(self):
        assert not mt.ThreadOpen()
        assert mt.ThreadOpen(opened=True, route=mt.ROUTE_ANCHOR)

    def test_the_winning_route_log_carries_profile_url(self):
        # #1857's log-attribution step needs to join a winning-route log line back to a
        # dm_followups row; the route name alone can't do that without the profile it ran against.
        d = FakeDriver()
        anchor = FakeElement({"href": "/messaging/compose/?x"}, on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [anchor]
        with patch.object(mt, "log_info") as info:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened
        assert info.call_args.kwargs.get("profile_url") == PROFILE


class TestProfileSideSkip:
    """Issue #1857.

    Routes 1-4 only ever reach a control the top card renders for a 1st-degree connection, so a
    profile the badge confidently reads as 2nd/3rd degree skips straight to `direct_url` /
    `messaging_search` instead of walking four guaranteed misses first.
    """

    SECOND_DEGREE_SOURCE = "<main><span>2nd degree connection</span></main>"
    FIRST_DEGREE_SOURCE = "<main><span>1st</span></main>"

    def test_worth_trying_is_false_on_a_confidently_2nd_degree_page(self):
        d = FakeDriver(page_source=self.SECOND_DEGREE_SOURCE)
        assert mt._profile_side_routes_worth_trying(d, PROFILE) is False

    def test_worth_trying_is_true_on_a_1st_degree_page(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        assert mt._profile_side_routes_worth_trying(d, PROFILE) is True

    def test_worth_trying_fails_open_when_no_badge_renders(self):
        # Unreadable is unknown, never "not connectable" — `can_open_dm_thread` fails open.
        d = FakeDriver(page_source="<main><span>Some other text</span></main>")
        assert mt._profile_side_routes_worth_trying(d, PROFILE) is True

    def test_worth_trying_fails_open_when_the_read_itself_raises(self):
        d = FakeDriver()

        class _Boom:
            def __get__(self, *_a):
                raise WebDriverException("no session")

        type(d).page_source = _Boom()
        assert mt._profile_side_routes_worth_trying(d, PROFILE) is True

    def test_a_2nd_degree_profile_skips_the_profile_side_routes(self):
        d = FakeDriver(page_source=self.SECOND_DEGREE_SOURCE)
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.skipped == [mt.ROUTE_ANCHOR, mt.ROUTE_TEXT_NODE, mt.ROUTE_OVERFLOW]
        assert result.tried == [mt.ROUTE_DIRECT_URL, mt.ROUTE_MESSAGING_SEARCH]
        assert not result.opened

    def test_a_1st_degree_profile_still_walks_every_route(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        anchor = FakeElement({"href": "/messaging/compose/?profileUrn=x"}, on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [anchor]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened and result.route == mt.ROUTE_ANCHOR
        assert result.skipped == []

    def test_an_unreadable_badge_still_walks_every_route(self):
        d = FakeDriver(page_source="")
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.skipped == []
        assert result.tried == list(mt.ROUTES)

    def test_caller_skip_routes_and_the_degree_skip_do_not_double_record(self):
        d = FakeDriver(page_source=self.SECOND_DEGREE_SOURCE)
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0,
                                        skip_routes=(mt.ROUTE_ANCHOR,))
        assert result.skipped == [mt.ROUTE_ANCHOR, mt.ROUTE_TEXT_NODE, mt.ROUTE_OVERFLOW]


class TestEmptyComposePageIsNotAThread:
    """The #1851 verdict belongs to the READING, not to one route id.

    #1853 fixed `_try_direct_url`, the route production caught. But the profile's own Message
    control is an ``<a href='/messaging/compose/…'>`` (`_ANCHOR_LOCATORS[0]`), so route ONE lands on
    the identical compose screen and could claim the ladder the same way, four routes earlier. The
    rule is therefore applied wherever a reading is judged.
    """

    def _ladder(self, driver, person_name=None):
        return mt.open_message_thread(driver, MagicMock(), PROFILE, person_name=person_name,
                                      timeout=0)

    def test_a_compose_page_with_no_messages_is_not_an_open_thread(self):
        assert not mt.is_open_thread({"events": 0, "composer": True, "surface": mt.SURFACE_PAGE})

    def test_message_events_prove_a_thread_on_either_surface(self):
        assert mt.is_open_thread({"events": 1, "composer": True, "surface": mt.SURFACE_PAGE})
        assert mt.is_open_thread({"events": 1, "composer": False, "surface": mt.SURFACE_OVERLAY})

    def test_an_empty_overlay_bubble_still_counts(self):
        # The bubble is anchored to the person whose control we clicked, so an empty one is a real
        # thread with no history yet. The full-page compose screen affords no such guarantee, which
        # is the whole reason the two surfaces are judged differently.
        assert mt.is_open_thread({"events": 0, "composer": True, "surface": mt.SURFACE_OVERLAY})

    def test_nothing_rendered_is_never_a_thread(self):
        assert not mt.is_open_thread({"events": 0, "composer": False, "surface": None})
        assert not mt.is_open_thread(None)

    def test_an_anchor_that_lands_on_an_empty_compose_page_keeps_walking(self):
        # Route ONE reproducing the #1851 shape: the anchor navigates to /messaging/compose/, which
        # renders a composer and no events. It must not claim the ladder either.
        d = FakeDriver()
        anchor = FakeElement({"href": "/messaging/compose/?profileUrn=x"},
                             on_click=_opens(d, events=0))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [anchor]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert anchor.clicked == 1  # it WAS clicked — it just never produced a thread
        assert result.route != mt.ROUTE_ANCHOR
        assert mt.ROUTE_MESSAGING_SEARCH in result.tried

    def test_an_empty_overlay_route_is_unchanged(self):
        # NO-REGRESSION: the overlay half must keep counting, or a real thread we have not spoken
        # in yet would stop being reachable at all.
        d = FakeDriver()
        el = FakeElement(text="Message", on_click=_opens(d, events=0, overlay=True))
        d.dom[(By.XPATH, mt._TEXT_NODE_LOCATORS[0][1])] = [el]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened and result.route == mt.ROUTE_TEXT_NODE
        assert result.surface == mt.SURFACE_OVERLAY and result.events == 0

    def test_a_route_with_message_events_is_unchanged(self):
        # NO-REGRESSION: events > 0 still wins on the first route that has them.
        d = FakeDriver()
        anchor = FakeElement({"href": "/messaging/compose/?profileUrn=x"}, on_click=_opens(d))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [anchor]
        result = self._ladder(d)
        assert result.route == mt.ROUTE_ANCHOR and result.events == 4
        assert result.tried == [mt.ROUTE_ANCHOR]

    def test_walking_past_a_compose_page_is_debug_not_a_warning(self):
        # A compose screen instead of a thread is an ordinary ladder step, not selector rot — a
        # warning here would recur into a RecurringWarning for working behaviour (#1752).
        d = FakeDriver()
        anchor = FakeElement({"href": "/messaging/compose/?profileUrn=x"},
                             on_click=_opens(d, events=0))
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [anchor]
        with patch.object(mt, "find_first", return_value=None), \
                patch.object(mt, "log_warning") as warn, patch.object(mt, "log_debug") as debug:
            mt.open_message_thread(d, MagicMock(), PROFILE, person_name="Jane Doe", timeout=0)
        warn.assert_not_called()
        assert any("not an open thread" in call.args[0] for call in debug.call_args_list)

    def test_the_send_path_still_accepts_the_full_page_composer(self):
        # NO-REGRESSION: `open_addressed_composer` WANTS the compose page the read ladder rejects;
        # its proof is the recipient pill, not message history (issue #1030).
        d = FakeDriver(page_source=PAGE_MODEL)
        d.thread = {"events": 0, "composer": True, "overlay": False}
        d.recipient = _pill("Jane Doe")
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, timeout=0)
        assert result.addressed and result.recipient == "Jane Doe"


class TestExpectHistory:
    """#2622: a caller that knows the thread has messages never accepts a bare composer."""

    OVERLAY_EMPTY = {"events": 0, "composer": True, "surface": mt.SURFACE_OVERLAY}

    @pytest.fixture(autouse=True)
    def _short_poll(self, monkeypatch):
        monkeypatch.setattr(mt, "EXPECTED_HISTORY_RENDER_TIMEOUT_SECONDS", 0.0)

    def _driver_with_empty_text_node_and_history_on_compose_url(self):
        d = FakeDriver(page_source=PAGE_MODEL)
        el = FakeElement(text="Message", on_click=_opens(d, events=0, overlay=True))
        d.dom[(By.XPATH, mt._TEXT_NODE_LOCATORS[0][1])] = [el]
        real_get = d.get

        def _get(url):
            real_get(url)
            if "compose" in url:
                d.thread = {"events": 3, "composer": True, "overlay": False}
        d.get = _get
        return d

    def test_is_open_thread_rejects_an_empty_overlay_only_when_history_is_expected(self):
        assert mt.is_open_thread(self.OVERLAY_EMPTY)
        assert not mt.is_open_thread(self.OVERLAY_EMPTY, expect_history=True)
        assert mt.is_open_thread({"events": 2, "composer": True, "surface": mt.SURFACE_PAGE},
                                 expect_history=True)

    def test_verified_reading_threads_the_flag(self):
        assert mt._verified_reading(self.OVERLAY_EMPTY) == self.OVERLAY_EMPTY
        assert mt._verified_reading(self.OVERLAY_EMPTY, expect_history=True) is None

    def test_default_walk_stops_on_the_empty_overlay(self):
        d = self._driver_with_empty_text_node_and_history_on_compose_url()
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.route == mt.ROUTE_TEXT_NODE and result.events == 0

    def test_expect_history_walks_past_the_empty_overlay_to_direct_url(self):
        d = self._driver_with_empty_text_node_and_history_on_compose_url()
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0, expect_history=True)
        assert result.route == mt.ROUTE_DIRECT_URL and result.events == 3
        assert mt.ROUTE_TEXT_NODE in result.composer_only_routes

    def test_every_route_composer_only_logs_debug_not_warning(self):
        d = FakeDriver(page_source=PAGE_MODEL)
        d.dom[(By.XPATH, mt._TEXT_NODE_LOCATORS[0][1])] = [
            FakeElement(text="Message", on_click=_opens(d, events=0, overlay=True))]
        real_get = d.get

        def _get(url):
            real_get(url)
            if "compose" in url:
                d.thread = {"events": 0, "composer": True, "overlay": True}
        d.get = _get
        with patch.object(mt, "log_warning") as warn, patch.object(mt, "log_debug") as dbg:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0,
                                            expect_history=True)
        assert not result.opened and result.composer_only_routes
        warn.assert_not_called()
        assert any("empty composer" in c.args[0] for c in dbg.call_args_list)

    def test_nothing_rendered_is_not_composer_only_and_does_not_warn(self):
        d = FakeDriver()
        with patch.object(mt, "log_warning") as warn:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0,
                                            expect_history=True)
        assert not result.opened and not result.composer_only_routes
        warn.assert_not_called()

    def test_grading_waits_the_longer_budget_under_expect_history(self, monkeypatch):
        monkeypatch.setattr(mt, "EXPECTED_HISTORY_RENDER_TIMEOUT_SECONDS", 15.0)
        seen = []
        monkeypatch.setattr(mt, "_wait_thread_open",
                            lambda driver, timeout: seen.append(timeout) or self.OVERLAY_EMPTY)
        d = FakeDriver()
        mt._grade_after_action(d, mt._window_ledger(d), 8.0, expect_history=True)
        mt._grade_after_action(d, mt._window_ledger(d), 8.0)
        assert seen == [15.0, 8.0]


class TestReaders:
    def test_last_sender_and_body_are_trimmed(self):
        d = FakeDriver()
        d.sender = "  Jane Doe \n"
        d.body = " how much? "
        assert mt.read_last_sender(d) == "Jane Doe"
        assert mt.read_last_message(d) == "how much?"

    def test_unreadable_dom_is_empty_string_not_an_exception(self):
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("gone")
        assert mt.read_last_sender(d) == ""
        assert mt.read_last_message(d) == ""

    def test_sender_retries_through_a_transient_empty_read(self):
        # issue #1864: the name attach lands async, so the first read(s) after the thread opens
        # can be empty even though the thread is genuinely readable — a bare retry recovers it
        # without ever reaching the "no sender could be read" warning.
        d = MagicMock()
        d.execute_script.side_effect = ["", "", "Jane Doe"]
        assert mt.read_last_sender(d) == "Jane Doe"
        assert d.execute_script.call_count == 3

    def test_sender_still_empty_after_every_retry_is_unreadable(self):
        # A genuinely rotated selector (or a sender that never arrives) must still end up '' once
        # the retry budget is spent — the caller's warning is the correct outcome here.
        d = MagicMock()
        d.execute_script.return_value = ""
        assert mt.read_last_sender(d) == ""
        assert d.execute_script.call_count == mt._SENDER_READ_RETRIES

    def test_a_crashed_tab_raises_instead_of_reading_as_no_sender(self):
        # Issue #2490: '' sent `check_dm_replied` down its "no sender" path — a second warning and an
        # unreadable read counted against a thread on a dead tab.
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("tab crashed\n  (Session info: chrome=155)")
        with patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.read_last_sender(d)
        warn.assert_not_called()
        assert d.execute_script.call_count == 1

    def test_read_last_message_raises_on_a_crashed_tab(self):
        # Issue #2828: the reply branch's body read swallowed the crash as its own warning.
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("tab crashed\n  (Session info: chrome=155)")
        with patch.object(mt, "log_warning") as warn, pytest.raises(WebDriverException):
            mt.read_last_message(d)
        warn.assert_not_called()

    def test_read_last_message_still_swallows_other_failures(self):
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("javascript error")
        with patch.object(mt, "log_warning") as warn:
            assert mt.read_last_message(d) == ""
        warn.assert_called_once()


class TestResolveSelfName:
    """The name reply detection compares the last sender against (issue #731).

    The SAVED settings value is the user's own declaration of what LinkedIn renders; the scraped
    profile is only the fallback, and '' means UNKNOWN — never 'they replied'.
    """

    def _saved(self, value):
        return patch("cqc_lem.utilities.db.get_user_linkedin_display_name", return_value=value)

    def test_saved_name_wins_over_the_scraped_profile(self):
        profile = MagicMock(full_name="C. Queen (Consultant)")
        with self._saved("Christopher Queen"):
            assert mt.resolve_self_name(1, profile) == "Christopher Queen"

    def test_falls_back_to_the_scraped_profile(self):
        profile = MagicMock(full_name="  Jordan Alvarez ")
        with self._saved(None):
            assert mt.resolve_self_name(1, profile) == "Jordan Alvarez"

    def test_blank_saved_name_falls_back_too(self):
        profile = MagicMock(full_name="Jordan Alvarez")
        with self._saved("   "):
            assert mt.resolve_self_name(1, profile) == "Jordan Alvarez"

    def test_nothing_anywhere_is_empty_not_a_guess(self):
        with self._saved(None):
            assert mt.resolve_self_name(1, None) == ""

    def test_a_db_failure_still_falls_back_to_the_profile(self):
        profile = MagicMock(full_name="Jordan Alvarez")
        with patch("cqc_lem.utilities.db.get_user_linkedin_display_name",
                   side_effect=RuntimeError("db down")):
            assert mt.resolve_self_name(1, profile) == "Jordan Alvarez"

    def test_no_user_id_never_queries_the_db(self):
        profile = MagicMock(full_name="Jordan Alvarez")
        with patch("cqc_lem.utilities.db.get_user_linkedin_display_name") as lookup:
            assert mt.resolve_self_name(None, profile) == "Jordan Alvarez"
        lookup.assert_not_called()


class TestComposeUrl:
    """LinkedIn's own top-card link carries profileUrn AND recipient.

    The 2026-08-04 grounding run found that dropping the second one opens a composer addressed to
    nobody.
    """

    def test_the_url_addresses_the_person_not_just_the_thread(self):
        url = mt.compose_url_for(URN)
        assert "profileUrn=urn%3Ali%3Afsd_profile%3AACoAAABCDEF" in url
        assert "recipient=ACoAAABCDEF" in url

    def test_the_recipient_is_the_urns_trailing_id(self):
        assert "recipient=ACoAAABCDEF" in mt.compose_url_for(URN)


def _pill(*texts, source="container"):
    """A recipient-chain reading where only `source` matched, rendering `texts`."""
    return {source: list(texts)}


class TestComposerRecipient:
    def test_the_pill_name_is_the_recipient(self):
        d = FakeDriver()
        d.recipient = _pill("Jay Bailey\nShow suggested recipients for your message")
        read = mt.composer_recipient(d)
        assert (read.name, read.source) == ("Jay Bailey", "container")

    def test_the_empty_state_placeholder_is_not_a_recipient(self):
        # This is the whole hazard: 'Enter message recipients' is long enough to read as a name.
        d = FakeDriver()
        d.recipient = _pill("Enter message recipients")
        read = mt.composer_recipient(d)
        assert read.name == "" and read.source is None
        assert read.hits == {"container": 1, "pill": 0, "profile_link": 0}

    def test_no_recipient_container_at_all_is_empty(self):
        read = mt.composer_recipient(FakeDriver())
        assert read.name == ""
        assert read.hits == {"container": 0, "pill": 0, "profile_link": 0}

    def test_a_js_failure_reads_as_unaddressed_rather_than_raising(self):
        d = FakeDriver()
        d.execute_script = MagicMock(side_effect=WebDriverException("boom"))
        assert mt.composer_recipient(d).name == ""

    def test_the_reader_is_scoped_to_the_target_slug_and_urn_id(self):
        d = FakeDriver()
        mt.composer_recipient(d, PROFILE, URN)
        assert d.recipient_args == ("jane-doe-8a4b21", "ACoAAABCDEF")


class TestRecipientChain:
    """2026-11-25: the two container classes missed on a rendered composer and refused every DM.

    The read is a chain now (#2020), and every later source must be safe ON ITS OWN — a wrong name
    sends a stranger our message, a missing one only holds the DM.
    """

    def test_the_container_still_wins_when_it_names_somebody(self):
        d = FakeDriver()
        d.recipient = {"container": ["Jane Doe"], "pill": ["Jane D."], "profile_link": ["Jane Doe"]}
        assert mt.composer_recipient(d).source == "container"

    def test_a_pill_names_the_recipient_when_the_containers_miss(self):
        d = FakeDriver()
        d.recipient = {"container": [], "pill": ["Jane Doe"]}
        read = mt.composer_recipient(d)
        assert (read.name, read.source) == ("Jane Doe", "pill")

    def test_a_chrome_only_container_falls_through_to_the_next_source(self):
        d = FakeDriver()
        d.recipient = {"container": ["Enter message recipients"], "profile_link": ["Jane Doe"]}
        read = mt.composer_recipient(d)
        assert (read.name, read.source) == ("Jane Doe", "profile_link")

    @pytest.mark.parametrize("source", ["container", "pill"])
    def test_two_names_from_a_class_matched_source_never_count(self, source):
        # A class match cannot say WHOSE composer it read: two names is two composers, or a group.
        d = FakeDriver()
        d.recipient = _pill("Jane Doe", "Someone Else", source=source)
        assert mt.composer_recipient(d).name == ""

    def test_one_name_rendered_twice_is_still_one_recipient(self):
        d = FakeDriver()
        d.recipient = _pill("Jane Doe", "Jane Doe\nRemove")
        assert mt.composer_recipient(d).name == "Jane Doe"

    def test_target_links_are_attributed_so_any_of_them_names_the_target(self):
        d = FakeDriver()
        d.recipient = _pill("", "Jane Doe", "Jane Doe, MBA", source="profile_link")
        read = mt.composer_recipient(d)
        assert (read.name, read.source) == ("Jane Doe", "profile_link")

    def test_the_chain_order_is_most_specific_first(self):
        assert mt.RECIPIENT_SOURCES == ("container", "pill", "profile_link")

    def test_a_profile_link_counts_only_for_the_targets_own_slug_or_urn_id(self):
        body = mt._RECIPIENT_PILL_JS[len(mt._DEEP_ALL_JS):]
        assert "s===slug" in body and "s===ident" in body
        assert "a[href*='/in/']" in body

    def test_nothing_inside_a_suggestion_list_is_ever_read(self):
        # The unaddressed composer offers the target as a SUGGESTION before anybody is added.
        body = mt._RECIPIENT_PILL_JS[len(mt._DEEP_ALL_JS):]
        assert "[role='listbox']" in body and "[class*='suggest']" in body
        assert body.count("!suggested(el)") == 2  # the pill AND the profile-link source

    def test_a_pill_counts_only_inside_the_recipient_typeahead(self):
        # A dismissible pill in the message form is an ATTACHMENT, and its file name is not a person.
        body = mt._RECIPIENT_PILL_JS[len(mt._DEEP_ALL_JS):]
        assert "el.closest(\"[class*='typeahead'], [class*='recipient']\")" in body
        assert "form" not in body


class TestOpenAddressedComposer:
    """The send path's contract: open is not enough, it has to be addressed to the right person."""

    @staticmethod
    def _driver(recipient="Jane Doe", thread=None):
        d = FakeDriver(page_source=PAGE_MODEL)
        d.recipient = _pill(recipient)

        def _get(url):
            d.urls.append(url)
            if "compose" in url:
                d.thread = thread or {"events": 0, "composer": True, "overlay": False}

        d.get = _get
        return d

    def test_an_addressed_composer_is_the_success_case(self):
        d = self._driver()
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert result.addressed and bool(result) is True
        assert result.recipient == "Jane Doe"
        assert result.urn == URN
        assert "recipient=ACoAAABCDEF" in d.urls[-1]

    def test_a_composer_naming_nobody_is_refused(self):
        d = self._driver(recipient="Enter message recipients")
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert not result.addressed
        assert result.reason == "unaddressed"

    def test_a_refusal_is_debug_not_a_warning_and_says_which_sources_matched(self):
        # Still fails CLOSED (reason="unaddressed"), but an unmessageable person is an expected
        # no-op, so it must not file a defect (issue #2841).
        d = self._driver(recipient="Enter message recipients")
        with patch.object(mt, "log_warning") as warn, patch.object(mt, "log_debug") as debug:
            result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        warn.assert_not_called()
        assert result.reason == "unaddressed" and not result.addressed
        debug.assert_called_once()
        assert "(container=1, pill=0, profile_link=0)" in debug.call_args.args[0]

    def test_the_winning_source_is_recorded(self):
        d = self._driver()
        d.recipient = _pill("Jane Doe", source="profile_link")
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert result.addressed and result.recipient_source == "profile_link"
        assert d.recipient_args == ("jane-doe-8a4b21", "ACoAAABCDEF")

    def test_no_urn_never_guesses_a_recipient(self):
        d = self._driver()
        d.page_source = ""  # nothing on the page identifies this person
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert not result.addressed
        assert result.reason == "no_urn"
        assert not any("compose" in u for u in d.urls)  # and never opened a composer to find out

    def test_a_composer_that_never_renders_is_not_addressed(self):
        d = self._driver()
        d.get = lambda url: d.urls.append(url)  # nothing ever opens
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert not result.addressed
        assert result.reason == "composer_missing"

    def test_a_composer_that_never_renders_logs_debug_not_warning(self):
        # issue #1710: a composer that never renders is the expected outcome for anyone we can't
        # message this way (not connected, InMail-only) — not selector rot. A WARNING here recurred
        # 3x/24h and filed a code defect (RecurringWarning) for working refusal-to-send behavior, so
        # this must stay DEBUG and never reach `log_escalation`.
        d = self._driver()
        d.get = lambda url: d.urls.append(url)  # nothing ever opens
        with patch.object(mt, "log_warning") as warn, patch.object(mt, "log_debug") as debug:
            result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert result.reason == "composer_missing"
        warn.assert_not_called()
        assert any("never rendered" in call.args[0] for call in debug.call_args_list)

    def test_an_unreachable_profile_stops_before_composing(self):
        d = self._driver()
        d.get = MagicMock(side_effect=WebDriverException("no route"))
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert not result.addressed
        assert result.reason == "profile_unreachable"

    def test_it_never_clicks_a_message_control(self):
        # Clicking whichever control the DOM offers first is how a send reaches a stranger; this
        # path navigates to the person's OWN compose URL instead.
        d = self._driver()
        stranger = FakeElement({"href": "/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ASTRANGER"})
        d.dom[(By.CSS_SELECTOR, "main a[href*='/messaging/compose/']")] = [stranger]
        result = mt.open_addressed_composer(d, MagicMock(), PROFILE, user_id=1, timeout=0)
        assert result.addressed
        assert stranger.clicked == 0


class TestWindowOwnership:
    """Issue #1796 §1: the ladder owns every window a route opens.

    A Follow-ups session was watched leaving six duplicate tabs while every route graded as a miss,
    because the driver kept reading the tab it was already on. Whatever a route opens is graded on
    the NEWEST window, then closed, and the driver is back on the original window before the next
    route — or the next person — on success AND on failure.
    """

    THREAD = {"events": 3, "composer": True, "overlay": False}
    THREAD_URL = "https://www.linkedin.com/messaging/thread/2-abc/"

    @staticmethod
    def _opens_a_tab(driver, thread, url=THREAD_URL, handle="tab-1"):
        """A click handler that renders the outcome in a NEW window, not the one the driver is on."""
        def _handler():
            driver.window_handles.append(handle)
            driver.window_threads[handle] = thread
            driver.window_urls[handle] = url
        return _handler

    def _driver_whose_origin_can_render(self, url=THREAD_URL):
        d = FakeDriver()

        def _get(target):
            d.urls.append(target)
            if target == url:
                d.thread = self.THREAD
        d.get = _get
        return d

    def test_a_thread_that_opened_in_a_new_tab_is_graded_there_and_rehomed(self):
        d = self._driver_whose_origin_can_render()
        anchor = FakeElement({"href": COMPOSE_HREF}, on_click=self._opens_a_tab(d, self.THREAD))
        d.dom[MAIN_ANCHOR] = [anchor]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened and result.route == mt.ROUTE_ANCHOR and result.events == 3
        assert "tab-1" in d.switched  # the outcome was graded on the window it rendered in
        # …and NOTHING outlives the route: same handle set, driver on the original window, the
        # thread re-opened there by URL so the caller's sender read lands on it.
        assert d.window_handles == [ORIGIN] and d.current_window_handle == ORIGIN
        assert d.closed == ["tab-1"]
        assert d.urls[-1] == self.THREAD_URL
        assert d.thread == self.THREAD

    def test_a_failed_route_that_opened_a_tab_leaves_no_tab_behind(self):
        d = FakeDriver()
        nothing = {"events": 0, "composer": False, "overlay": False}
        anchor = FakeElement({"href": COMPOSE_HREF}, on_click=self._opens_a_tab(d, nothing))
        d.dom[MAIN_ANCHOR] = [anchor]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened
        assert d.window_handles == [ORIGIN] and d.current_window_handle == ORIGIN
        assert d.closed == ["tab-1"]

    def test_a_thread_the_original_window_cannot_reproduce_is_a_miss_not_a_success(self):
        # The tab proved a thread, but the ladder must leave the driver on the origin and the
        # caller reads the sender THERE — so a URL the origin cannot render is an honest miss and
        # the walk continues, never "opened" on a tab that was then closed.
        d = FakeDriver()  # its `get` never renders anything
        anchor = FakeElement({"href": COMPOSE_HREF}, on_click=self._opens_a_tab(d, self.THREAD))
        d.dom[MAIN_ANCHOR] = [anchor]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.route != mt.ROUTE_ANCHOR and mt.ROUTE_TEXT_NODE in result.tried
        assert self.THREAD_URL in d.urls  # it did try to re-home it (later routes navigate on)
        assert d.window_handles == [ORIGIN] and d.current_window_handle == ORIGIN

    def test_a_tab_opened_by_a_route_that_then_raised_is_still_closed(self):
        d = FakeDriver()
        calls = []

        def _route(*_a, **_k):
            calls.append(1)
            if len(calls) == 1:
                d.window_handles.append("tab-1")
                raise RuntimeError("route 1 exploded after opening a tab")
            return None

        with patch.object(mt, "_try_control", side_effect=_route):
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened
        assert d.window_handles == [ORIGIN] and d.current_window_handle == ORIGIN
        assert d.closed == ["tab-1"]

    def test_a_tab_left_by_the_more_menu_click_is_closed_before_the_next_route(self):
        d = FakeDriver()
        more = FakeElement({"aria-label": "More actions"}, on_click=self._opens_a_tab(
            d, {"events": 0, "composer": False, "overlay": False}))
        d.dom[(By.CSS_SELECTOR, "main button[aria-label^='More actions']")] = [more]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened and more.clicked == 1
        assert d.window_handles == [ORIGIN] and d.current_window_handle == ORIGIN

    def test_a_close_failure_never_masks_a_success(self):
        d = self._driver_whose_origin_can_render()
        anchor = FakeElement({"href": COMPOSE_HREF}, on_click=self._opens_a_tab(d, self.THREAD))
        d.dom[MAIN_ANCHOR] = [anchor]
        d.close = MagicMock(side_effect=WebDriverException("window vanished"))
        with patch.object(mt, "log_warning") as warn:
            result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened and result.route == mt.ROUTE_ANCHOR
        assert d.current_window_handle == ORIGIN  # still switched back
        warn.assert_not_called()  # tidying is DEBUG, never a warning

    def test_a_close_failure_never_masks_a_miss(self):
        d = FakeDriver()
        nothing = {"events": 0, "composer": False, "overlay": False}
        anchor = FakeElement({"href": COMPOSE_HREF}, on_click=self._opens_a_tab(d, nothing))
        d.dom[MAIN_ANCHOR] = [anchor]
        d.close = MagicMock(side_effect=WebDriverException("window vanished"))
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert not result.opened and result.tried == list(mt.ROUTES)
        assert d.current_window_handle == ORIGIN

    def test_an_unreadable_window_set_changes_nothing(self):
        class _Blind(FakeDriver):
            @property
            def window_handles(self):
                raise WebDriverException("no session")

            @window_handles.setter
            def window_handles(self, _value):
                pass

        d = _Blind()
        anchor = FakeElement({"href": COMPOSE_HREF}, on_click=_opens(d))
        d.dom[MAIN_ANCHOR] = [anchor]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened and result.route == mt.ROUTE_ANCHOR
        assert d.closed == []

    def test_the_direct_url_route_is_graded_on_a_window_it_opened(self):
        d = FakeDriver(page_source=PAGE_MODEL)

        def _get(url):
            d.urls.append(url)
            if "compose" in url:
                # A navigation that lands in a new window: the verdict must come from THAT window.
                d.window_handles.append("tab-1")
                d.window_threads["tab-1"] = self.THREAD
                d.window_urls["tab-1"] = self.THREAD_URL
            if url == self.THREAD_URL:
                d.thread = self.THREAD
        d.get = _get
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.route == mt.ROUTE_DIRECT_URL and result.events == 3
        assert d.window_handles == [ORIGIN] and d.current_window_handle == ORIGIN


class TestTargetScopedControls:
    """Issue #1796 §3: a Message control is clicked only when it provably belongs to the TARGET.

    Measured 2026-09-01: the target's own compose anchor carries NO `aria-label` (absent, not empty);
    every "People also viewed" rail anchor carries `aria-label="Message <Other Person>"`; the first
    match in document order can be a `0x0` sticky-header duplicate; and the first text-node XPath hit
    was `displayed: false`. The rule is the positive one — select what belongs to the target —
    mirroring `_click_own_custom_invite_anchor`.
    """

    # The real rail labels from the issue's probe.
    RAIL = ("Message SATHISH N", "Message Harun Reşit Zafer", "Message Ali Raza",
            "Message Emmanuval Siby")

    def _ladder(self, driver, person_name="Jane Doe", profile=PROFILE):
        return mt.open_message_thread(driver, MagicMock(), profile, person_name=person_name,
                                      timeout=0)

    def _rail(self, driver):
        return [FakeElement({"href": COMPOSE_HREF, "aria-label": label}, on_click=_opens(driver))
                for label in self.RAIL]

    def test_the_anchor_route_skips_the_hidden_duplicate_and_the_rail_and_clicks_the_targets_own(self):
        d = FakeDriver()
        duplicate = FakeElement({"href": COMPOSE_HREF}, size={"width": 0, "height": 0},
                                on_click=_opens(d))
        own = FakeElement({"href": COMPOSE_HREF}, on_click=_opens(d))
        rail = self._rail(d)
        d.dom[MAIN_ANCHOR] = [duplicate, own, *rail]  # measured document order: duplicate FIRST
        result = self._ladder(d)
        assert result.opened and result.route == mt.ROUTE_ANCHOR
        assert own.clicked == 1 and duplicate.clicked == 0
        assert all(el.clicked == 0 for el in rail)

    def test_a_rail_anchor_is_never_clicked_even_when_it_is_the_only_one(self):
        # The case this ladder exists to survive — the target's own anchor absent — must NOT
        # degrade into opening a stranger's thread and judging this person's follow-up from it.
        d = FakeDriver()
        rail = self._rail(d)
        d.dom[MAIN_ANCHOR] = rail
        d.dom[ANY_ANCHOR] = rail
        result = self._ladder(d)
        assert result.route != mt.ROUTE_ANCHOR
        assert all(el.clicked == 0 for el in rail)
        assert mt.ROUTE_TEXT_NODE in result.tried  # the ladder walked on rather than guessing

    def test_a_lone_stranger_anchor_is_refused_without_a_stored_name_too(self):
        d = FakeDriver()
        stranger = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Ali Raza"},
                               on_click=_opens(d))
        d.dom[MAIN_ANCHOR] = [stranger]
        result = self._ladder(d, person_name=None)
        assert not result.opened and stranger.clicked == 0

    def test_an_anchor_naming_the_target_belongs_to_the_target(self):
        d = FakeDriver()
        named = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Jane Doe"},
                            on_click=_opens(d))
        d.dom[MAIN_ANCHOR] = [named]
        assert self._ladder(d).route == mt.ROUTE_ANCHOR and named.clicked == 1

    def test_the_slug_derived_name_attributes_an_anchor_when_no_name_is_stored(self):
        d = FakeDriver()
        named = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Jane Doe"},
                            on_click=_opens(d))
        d.dom[MAIN_ANCHOR] = [named]
        assert self._ladder(d, person_name=None).route == mt.ROUTE_ANCHOR

    def test_a_named_anchor_with_nothing_known_about_the_target_is_refused(self):
        d = FakeDriver()
        named = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Jane Doe"},
                            on_click=_opens(d))
        d.dom[MAIN_ANCHOR] = [named]
        result = self._ladder(d, person_name=None, profile="https://www.linkedin.com/feed/")
        assert not result.opened and named.clicked == 0

    def test_a_name_that_merely_starts_the_same_is_somebody_else(self):
        d = FakeDriver()
        janet = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Janet Smithers"},
                            on_click=_opens(d))
        d.dom[MAIN_ANCHOR] = [janet]
        assert not self._ladder(d, person_name="Jane").opened and janet.clicked == 0

    def test_the_text_node_route_skips_a_hidden_hit(self):
        # Measured: hit #1 of 7 was `displayed: false`. Taking "the first element the XPath
        # yields" clicked a hidden node and missed the plainly visible affordance beside it.
        d = FakeDriver()
        hidden = FakeElement(text="Message", displayed=False, on_click=_opens(d))
        shown = FakeElement(text="Message", on_click=_opens(d, overlay=True))
        d.dom[TEXT_NODE] = [hidden, shown]
        result = self._ladder(d)
        assert result.route == mt.ROUTE_TEXT_NODE
        assert hidden.clicked == 0 and shown.clicked == 1

    def test_the_text_node_route_refuses_the_rail_as_well(self):
        # Rows 4-7 of the same measurement were rail strangers reached by this very XPath.
        d = FakeDriver()
        rail = [FakeElement(text="Message", attrs={"aria-label": label}, on_click=_opens(d))
                for label in self.RAIL]
        d.dom[TEXT_NODE] = rail
        result = self._ladder(d)
        assert result.route != mt.ROUTE_TEXT_NODE and all(el.clicked == 0 for el in rail)

    def test_the_overflow_route_is_scoped_too(self):
        d = FakeDriver()
        stranger = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Ali Raza"},
                               on_click=_opens(d))

        def _reveal():
            d.dom[MAIN_ANCHOR] = [stranger]

        more = FakeElement({"aria-label": "More actions"}, on_click=_reveal)
        d.dom[(By.CSS_SELECTOR, "main button[aria-label^='More actions']")] = [more]
        result = self._ladder(d)
        assert more.clicked == 1 and stranger.clicked == 0
        assert result.route != mt.ROUTE_OVERFLOW

    def test_an_unreadable_label_is_precisely_the_control_never_to_click(self):
        el = FakeElement({"href": COMPOSE_HREF})
        el.get_attribute = MagicMock(side_effect=WebDriverException("stale"))
        assert mt._control_belongs_to_target(el, "Jane Doe", PROFILE) is False

    def test_a_label_that_names_nobody_is_bare(self):
        assert mt._control_belongs_to_target(FakeElement({"aria-label": "Message"}), "Jane Doe",
                                             PROFILE) is True
        assert mt._control_belongs_to_target(FakeElement({"aria-label": "  "}), None,
                                             PROFILE) is True

    def test_a_label_of_another_phrasing_cannot_be_attributed(self):
        el = FakeElement({"aria-label": "Send InMail to Jane Doe"})
        assert mt._control_belongs_to_target(el, "Jane Doe", PROFILE) is False

    def test_zero_size_is_not_shown_whatever_is_displayed_says(self):
        assert mt._is_shown(FakeElement(size={"width": 0, "height": 0})) is False
        assert mt._is_shown(FakeElement(displayed=False)) is False
        assert mt._is_shown(FakeElement()) is True

    def test_an_unparseable_size_is_left_to_is_displayed(self):
        assert mt._is_shown(FakeElement(size={"width": "wide", "height": None})) is True


class TestTracedWalk:
    """Issue #2325: a traced walk reports what each route saw, chose, and rendered.

    Per route: what each scan saw, what it chose, and what the click rendered — enough to tell the
    #1851 no-prior-thread compose screen apart from drift.
    """

    FIRST_DEGREE_SOURCE = "<main><span>1st</span></main>"
    COMPOSE_URL = "https://www.linkedin.com/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AX"

    def _lands_on_compose(self, driver):
        """A click that navigates to the standalone compose screen: a composer, zero events."""
        def _handler():
            driver.urls.append(self.COMPOSE_URL)
            driver.thread = {"events": 0, "composer": True, "overlay": False}
        return _handler

    def _walk(self, driver, **kwargs):
        return mt.open_message_thread(driver, MagicMock(), PROFILE, person_name="Jane Doe",
                                      timeout=0, skip_routes=(mt.ROUTE_MESSAGING_SEARCH,),
                                      trace=True, **kwargs)

    def test_the_no_prior_thread_compose_screen_is_reported_by_name_on_every_route(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE + PAGE_MODEL)
        own = FakeElement({"href": COMPOSE_HREF}, on_click=self._lands_on_compose(d))
        stranger = FakeElement({"href": COMPOSE_HREF, "aria-label": "Message Ali Raza"},
                               on_click=self._lands_on_compose(d))
        hidden = FakeElement({"href": COMPOSE_HREF}, size={"width": 0, "height": 0})
        d.dom[MAIN_ANCHOR] = [hidden, own, stranger]
        result = self._walk(d)

        assert not result.opened
        assert result.degree == "1st"
        routes = {rt["route"]: rt for rt in result.route_trace}
        assert list(routes) == [mt.ROUTE_ANCHOR, mt.ROUTE_TEXT_NODE, mt.ROUTE_OVERFLOW,
                                mt.ROUTE_DIRECT_URL]

        anchor = routes[mt.ROUTE_ANCHOR]
        seen = anchor["candidates"]
        assert [c["aria_label_present"] for c in seen] == [False, False, True]
        assert [c["shown"] for c in seen] == [False, True, True]
        assert [c["belongs_to_target"] for c in seen] == [True, True, False]
        assert all(c["href_path"] == "/messaging/compose/" for c in seen)
        # Only the target's own, shown anchor was chosen — never the hidden duplicate or the rail.
        assert len(anchor["clicks"]) == 1
        click = anchor["clicks"][0]
        assert click["clicked"] and click["chosen"]["aria_label_present"] is False
        assert click["surface"] == {"url_path": "/messaging/compose/", "new_windows": 0,
                                    "events": 0, "composer": True, "surface": mt.SURFACE_PAGE,
                                    "open_thread": False,
                                    "reason": mt.OPEN_REASON_COMPOSE_SCREEN}

        direct = routes[mt.ROUTE_DIRECT_URL]
        assert direct["urn_found"] is True
        assert direct["clicks"][0]["surface"]["reason"] == mt.OPEN_REASON_COMPOSE_SCREEN
        assert own.clicked == 1 and stranger.clicked == 0 and hidden.clicked == 0

    def test_a_route_that_opens_a_thread_reports_the_events_reason(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF}, on_click=_opens(d, events=3))]
        result = self._walk(d)
        assert result.opened and result.route == mt.ROUTE_ANCHOR
        [anchor] = result.route_trace
        assert anchor["clicks"][0]["surface"]["open_thread"] is True
        assert anchor["clicks"][0]["surface"]["reason"] == mt.OPEN_REASON_EVENTS

    def test_the_overflow_route_records_the_menus_it_saw(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        d.dom[(By.CSS_SELECTOR, "main button[aria-label^='More actions']")] = [
            FakeElement({"aria-label": "More actions"})]
        result = self._walk(d)
        overflow = next(rt for rt in result.route_trace if rt["route"] == mt.ROUTE_OVERFLOW)
        assert overflow["menus"][0]["aria_label"] == "More actions"
        assert overflow["menus"][0]["belongs_to_target"] is None

    def test_a_raising_route_is_traced_with_its_error(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        with patch.object(mt, "_try_overflow", side_effect=RuntimeError("boom")):
            result = self._walk(d)
        overflow = next(rt for rt in result.route_trace if rt["route"] == mt.ROUTE_OVERFLOW)
        assert overflow["error"] == "RuntimeError"

    def test_an_untraced_walk_records_nothing_and_still_reads_the_degree(self):
        # Production leaves `trace` off: no per-candidate attribute reads, same verdicts.
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF}, on_click=_opens(d))]
        result = mt.open_message_thread(d, MagicMock(), PROFILE, timeout=0)
        assert result.opened and result.route_trace == []
        assert result.degree == "1st"

    def test_an_absent_badge_is_none_never_guessed(self):
        d = FakeDriver(page_source="<main><span>Some other text</span></main>")
        assert self._walk(d).degree is None

    def test_open_thread_reason_names_every_branch(self):
        assert mt.open_thread_reason(None) == mt.OPEN_REASON_NOTHING
        assert mt.open_thread_reason({"events": 0, "composer": False}) == mt.OPEN_REASON_NOTHING
        assert mt.open_thread_reason({"events": 2}) == mt.OPEN_REASON_EVENTS
        assert mt.open_thread_reason({"events": 0, "composer": True,
                                      "surface": mt.SURFACE_OVERLAY}) == mt.OPEN_REASON_EMPTY_OVERLAY
        assert mt.open_thread_reason({"events": 0, "composer": True,
                                      "surface": mt.SURFACE_PAGE}) == mt.OPEN_REASON_COMPOSE_SCREEN

    def test_candidate_evidence_survives_a_stale_element(self):
        class _Stale(FakeElement):
            def get_attribute(self, name):
                raise WebDriverException("stale")

        ev = mt.candidate_evidence(_Stale(), "loc", accept=lambda el: el.get_attribute("x"))
        assert ev["aria_label_present"] is False and ev["belongs_to_target"] is False
        assert ev["href_path"] == ""


class TestShadowAwareReaders:
    """Issue #2463: every reader in the chain crosses open shadow roots, not just the one that missed.

    The sweep clicked the target's own anchor and read nothing at all — the reading a shadow-mounted
    surface gives a light-DOM query (#1621, #1733). Fixing one reader and leaving its siblings on
    `document.querySelector` is the asymmetry that bit the Connect dialog three times.
    """

    @pytest.mark.parametrize("script", ["_THREAD_STATE_JS", "_LAST_SENDER_JS", "_LAST_MESSAGE_JS",
                                        "_RECIPIENT_PILL_JS", "_MESSAGE_EDITOR_JS"])
    def test_the_reader_walks_open_shadow_roots(self, script):
        js = getattr(mt, script)
        assert js.startswith(mt._DEEP_ALL_JS)
        assert "el.shadowRoot" in js
        # Nothing queries the light DOM alone after the walk is defined.
        assert "document.querySelector" not in js[len(mt._DEEP_ALL_JS):]

    def test_the_editor_signal_keys_on_labels_never_classes(self):
        body = mt._MESSAGE_EDITOR_JS[len(mt._DEEP_ALL_JS):]
        assert "class" not in body
        assert "aria-label" in body and "search" in body


class TestMessageEditorSignal:
    def test_a_reading_is_parsed(self):
        d = FakeDriver()
        d.editors = {"editors": 1, "shadow": 1}
        assert mt.message_editor_signal(d) == {"editors": 1, "shadow": 1}

    @pytest.mark.parametrize("raw", [None, "nope", 3, {"editors": "lots"}])
    def test_an_unreadable_signal_is_zero_editors(self, raw):
        d = FakeDriver()
        d.editors = raw
        assert mt.message_editor_signal(d) == {"editors": 0, "shadow": 0}

    def test_a_js_failure_is_zero_editors(self):
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("boom")
        assert mt.message_editor_signal(d) == {"editors": 0, "shadow": 0}

    def test_a_crashed_tab_raises(self):
        d = MagicMock()
        d.execute_script.side_effect = WebDriverException("tab crashed")
        with pytest.raises(WebDriverException):
            mt.message_editor_signal(d)


class TestBlindReadersCrossCheck:
    """Zero items is "nothing to do" only when the page agrees (issue #2463, #1013 invariant 3)."""

    FIRST_DEGREE_SOURCE = "<main><span>1st</span></main>"

    def _walk(self, driver, trace=False):
        return mt.open_message_thread(driver, MagicMock(), PROFILE, person_name="Jane Doe",
                                      timeout=0, skip_routes=(mt.ROUTE_MESSAGING_SEARCH,),
                                      trace=trace)

    def _renders_unreadable_editor(self, driver):
        """The live reading: the click lands, the URL stays, and only a labelled editor is on screen."""
        def _handler():
            driver.editors = {"editors": 1, "shadow": 1}
        return _handler

    def test_an_editor_the_readers_cannot_see_warns_once_per_walk(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE + PAGE_MODEL)
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF},
                                          on_click=self._renders_unreadable_editor(d))]
        with patch.object(mt, "log_warning") as warn, patch.object(mt, "log_debug") as debug:
            result = self._walk(d)
        assert not result.opened
        assert result.blind_routes[0] == mt.ROUTE_ANCHOR
        assert warn.call_count == 1
        assert warn.call_args.kwargs["selectors"] == result.blind_routes
        assert not any("No route opened" in c.args[0] for c in debug.call_args_list)

    def test_the_trace_carries_each_routes_editor_signal(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE + PAGE_MODEL)
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF},
                                          on_click=self._renders_unreadable_editor(d))]
        result = self._walk(d, trace=True)
        anchor = next(rt for rt in result.route_trace if rt["route"] == mt.ROUTE_ANCHOR)
        assert anchor["editor_signal"] == {"editors": 1, "shadow": 1, "readers_blind": True}

    def test_the_compose_screen_is_not_blindness(self):
        # The editor on the #1851 compose screen IS the composer the readers already see — the
        # ladder's by-design rejection, never selector drift.
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE + PAGE_MODEL)

        def _compose():
            d.thread = {"events": 0, "composer": True, "overlay": False}
            d.editors = {"editors": 1, "shadow": 0}
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF}, on_click=_compose)]
        with patch.object(mt, "log_warning") as warn:
            result = self._walk(d, trace=True)
        assert not result.opened and result.blind_routes == []
        warn.assert_not_called()
        anchor = next(rt for rt in result.route_trace if rt["route"] == mt.ROUTE_ANCHOR)
        assert anchor["editor_signal"]["readers_blind"] is False

    def test_nothing_on_screen_stays_a_debug_no_op(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE + PAGE_MODEL)
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF})]
        with patch.object(mt, "log_warning") as warn:
            result = self._walk(d)
        assert not result.opened and result.blind_routes == []
        warn.assert_not_called()

    def test_a_readable_thread_never_consults_the_signal(self):
        d = FakeDriver(page_source=self.FIRST_DEGREE_SOURCE)
        d.dom[MAIN_ANCHOR] = [FakeElement({"href": COMPOSE_HREF}, on_click=_opens(d, events=3))]
        with patch.object(mt, "message_editor_signal") as signal:
            result = self._walk(d)
        assert result.opened
        signal.assert_not_called()
