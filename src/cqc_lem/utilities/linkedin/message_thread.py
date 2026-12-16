"""The ONE way LEM opens (and reads) a 1:1 LinkedIn message thread — issue #731.

LinkedIn deliberately VARIES how the messaging entry point is exposed, and it rotates: by time, by
profile, and by connection state. The 2026-07-27 live probe found an ``<a href='/messaging/compose/…'>``
on a 1st-degree profile where `check_dm_replied` was still looking for a ``<button aria-label='Message'>``
— so the reply detector returned "no reply" for everybody and the follow-up sequencer kept messaging
people who had already answered. Hardcoding the anchor instead would just move that breakage to the
next rotation, so this module is a RESOLUTION LADDER: five independent routes, tried in order, each one
verified before it counts.

A route only succeeds when the thread is PROVABLY open: message events readable, or — on the chat
overlay alone — a compose form (`thread_reading`, judged by `is_open_thread`). A full-page compose
screen with zero message events is NOT a thread, and counting it as one let an earlier route suppress
`messaging_search`, the one route that can still find real history (issue #1851). Anything less
continues to the next route, and a ladder that exhausts every route is UNKNOWN, never "no reply": the
caller must treat unknown as *skip*, because a missed follow-up is recoverable and a follow-up sent to
someone who already replied is not.

The winning route is logged (`action_type='followup'`) so telemetry shows the rotation over time and
which fallbacks are actually carrying traffic — that is the early warning for the NEXT rotation.

Both messaging surfaces are handled: opening from a profile may yield the bottom-right chat OVERLAY
(``msg-overlay-*`` containers) rather than the full ``/messaging/`` page. The message events themselves
carry the same ``msg-s-*`` classes in both, so the reader is surface-agnostic and only the container
detection distinguishes them.

Grounding, 2026-09-01 (issue #1796, two independent read-only passes on two 1st-degree profiles):

* **The legacy ``button`` route is RETIRED.** ``button[aria-label^='Message']`` and
  ``//button[normalize-space()='Message']`` matched ZERO elements in both passes; the messaging
  affordance is an ``<a href="/messaging/compose/…">`` (attributes: ``class``, ``aria-disabled``,
  ``href``, ``componentkey`` — no ``aria-label``, no ``data-testid``, no ``data-view-name``). Route 2
  had silently been a no-op paying its full poll budget on every walk, so it is gone rather than
  emptied — nothing persists route ids (they are log vocabulary only).
* **The target's own Message anchor carries NO ``aria-label`` at all** — absent from
  ``getAttributeNames()``, not present-and-empty — while every "People also viewed" rail anchor
  carries ``aria-label="Message <Other Person>"``. That absence is the discriminator
  (`_control_belongs_to_target`): the rule is *select the control that provably belongs to the
  target*, never *exclude the ones that name somebody else*, the same shape as
  `_click_own_custom_invite_anchor` in `app/engagement/invites.py`. The rail's composition varies by
  profile (one pass saw four stranger anchors, the other none), so a positional ``[0]`` rule is
  wrong in both directions and document order is never trusted.
* **A ``0x0`` sticky-header duplicate of the target's anchor sits FIRST in document order**
  (``visibility: visible``, ``opacity: 1``, only ``offsetParent === null`` and a zero-size rect tell
  it apart), and the first text-node XPath hit read ``displayed: false``. Every clickable candidate
  is therefore filtered on `is_displayed()` AND a non-zero size (`_is_shown`) before anything else.
* **The ladder OWNS its windows.** A `CQC_LEM (Follow-ups)` session was watched opening six
  duplicate tabs (2026-08-31) while grading every route as a miss: the driver kept reading the tab
  it was already on. Every action now records `driver.window_handles` first (`_WindowLedger`),
  grades the outcome on the NEWEST window, and — success or failure — closes every window it opened
  and returns to the original before the next route or the next person. A thread that verified in a
  new tab is re-homed onto the original tab by URL and verified AGAIN there, because the caller
  (`check_dm_replied`) reads the sender from whichever window the driver is left on. Tidying is
  fail-open: a `WebDriverException` while closing never changes the route's verdict.
"""

import random
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Collection, Optional
from urllib.parse import quote, unquote, urlparse

from bs4 import BeautifulSoup
from selenium.common import NoSuchElementException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.wait import WebDriverWait

from cqc_lem.utilities.linkedin.helper import can_open_dm_thread, connection_degree
from cqc_lem.utilities.linkedin.scrapper import _degree_from_source
from cqc_lem.utilities.logger import log_debug, log_info, log_warning
from cqc_lem.utilities.selenium_util import find_first, is_proxy_tunnel_failure, is_tab_crashed

MESSAGING_URL = "https://www.linkedin.com/messaging/"
COMPOSE_URL = "https://www.linkedin.com/messaging/compose/"

# Route ids — these are the telemetry vocabulary, so they are stable strings, not incidental labels.
# `button` was retired 2026-09-01 (module docstring): it is not a valid `skip_routes` name any more.
ROUTE_ANCHOR = "anchor"
ROUTE_TEXT_NODE = "text_node"
ROUTE_OVERFLOW = "overflow"
ROUTE_DIRECT_URL = "direct_url"
ROUTE_MESSAGING_SEARCH = "messaging_search"

ROUTES = (ROUTE_ANCHOR, ROUTE_TEXT_NODE, ROUTE_OVERFLOW, ROUTE_DIRECT_URL, ROUTE_MESSAGING_SEARCH)

# How long one route's post-click render is given before it is declared a miss. The ladder walks up
# to five routes per person, so this is a POLL budget, not a WebDriverWait per locator: the DOM scan
# itself is instant and only the verification waits.
THREAD_RENDER_TIMEOUT_SECONDS = 8.0
# A caller that KNOWS the thread has history (a follow-up row exists only after a sent DM or a reply)
# polls a composer-only overlay this long before rejecting the route: LinkedIn paints the compose
# form well before the message list, and 8s is not always enough (#2622).
EXPECTED_HISTORY_RENDER_TIMEOUT_SECONDS = 15.0
_POLL_SECONDS = 0.5

SURFACE_OVERLAY = "overlay"
SURFACE_PAGE = "page"

# The visible label is nested in obfuscated-class span/div nodes under the control, so every locator
# here keys on href / aria-label / TEXT — never on a class name. None of these is scoped to the
# target by itself — `main` also holds the "People also viewed" rail — so every candidate they yield
# is attributed in Python by `_control_belongs_to_target` before it may be clicked.
_ANCHOR_LOCATORS: list[tuple[str, str]] = [
    (By.CSS_SELECTOR, "main a[href*='/messaging/compose/']"),
    (By.CSS_SELECTOR, "a[href*='/messaging/compose/']"),
    (By.CSS_SELECTOR, "a[href*='/messaging/thread/']"),
    (By.XPATH, "//a[normalize-space()='Message']"),
]

# Tag-agnostic: the clickable ancestor of a node whose trimmed text is exactly 'Message'.
# ancestor-or-self is a REVERSE axis, so [1] is the NEAREST clickable ancestor, not the outermost.
# Measured 2026-09-01: 7 hits on one profile — the target's own (some hidden) AND four rail
# strangers' — so this route is attributed and visibility-filtered exactly like the anchor route.
_TEXT_NODE_LOCATORS: list[tuple[str, str]] = [
    (By.XPATH, "//*[normalize-space(text())='Message']"
               "/ancestor-or-self::*[self::a or self::button or @role='button'][1]"),
]

# The ONLY labelled shape measured on a Message control: the rail's `aria-label="Message <Name>"`.
# The target's own control carries no aria-label at all. A label that names nobody ("Message") is
# treated as bare; a label of any OTHER phrasing names something this module cannot attribute.
_MESSAGE_LABEL_RE = re.compile(r"^message(?:\s+(?P<name>.+))?$", re.IGNORECASE)

# The compose link LinkedIn's own top card renders carries TWO params, and both matter:
# `profileUrn` selects the thread, `recipient` is what actually ADDS the person to it. Built with
# `profileUrn` alone the page opens on an empty "Enter message recipients" field — a composer that is
# open but addressed to NOBODY (2026-08-04 grounding run). That reads as success to `thread_reading`,
# which is harmless for the read path but is the difference between sending and not sending.
_COMPOSE_SCREEN_CONTEXT = "NON_SELF_PROFILE_VIEW"

# Chrome that shares the recipient container with the pills. 'Enter message recipients' is the EMPTY
# state's placeholder — reading it as a name is exactly how an unaddressed composer would pass for an
# addressed one.
_RECIPIENT_CHROME_RE = re.compile(
    r"^(?:enter message recipients?|show suggested recipients.*|add a recipient.*|type a name.*)$",
    re.IGNORECASE)

# Every reader below queries the document AND every open shadow root under it (issue #2463). The
# 2026-10 sweep clicked the target's own Message anchor on a 1st-degree profile and read NOTHING:
# same URL, no new window, zero events, no composer. That is the exact reading a surface mounted in
# a shadow root gives a light-DOM `querySelectorAll` — the #1621 share box and the #1733 Connect
# dialog both rendered fine where no reader could see them. So the walk is a chain, not a
# replacement: light-DOM hits still come first, a shadow-mounted surface is simply no longer blind.
_DEEP_ALL_JS = (
    "const deepAll=(css)=>{const out=[];const seen=new Set();"
    "const scan=(root,depth)=>{if(!root||depth>6)return;let hits=[];"
    "try{hits=root.querySelectorAll(css);}catch(e){return;}"
    "for(const el of hits){if(!seen.has(el)){seen.add(el);out.push(el);}}"
    "let all=[];try{all=root.querySelectorAll('*');}catch(e){return;}"
    "for(const el of all){if(el.shadowRoot)scan(el.shadowRoot,depth+1);}};"
    "scan(document,0);return out;};")

# The recipient read is a CHAIN, exhausted before "names nobody" (#2020). The two container classes
# were the only read from #1048 until a day of refusals (2026-11-25) showed they can miss on a
# composer that rendered. Each later source is safe ON ITS OWN, because a wrong name sends a stranger
# our DM: a dismissible pill counts only inside the recipient typeahead, and a profile link
# counts only when its href is the TARGET's own slug or URN id. Nothing inside a suggestion list is
# ever read — the unaddressed composer offers the target there before anybody is added.
RECIPIENT_SOURCES = ("container", "pill", "profile_link")
_RECIPIENT_PILL_JS = _DEEP_ALL_JS + (
    "const slug=String(arguments[0]||'').toLowerCase(),ident=String(arguments[1]||'').toLowerCase();"
    "const text=(els)=>els.map(el=>el.innerText||'');"
    "const suggested=(el)=>!!el.closest("
    "\"[role='listbox'], [role='option'], [class*='suggest'], [class*='search-result']\");"
    "const container=text(deepAll("
    "\"[class*='msg-connections-typeahead__added-recipients'], [class*='msg-compose__recipients']\"));"
    "const pill=text(deepAll(\"[class*='artdeco-pill--dismiss']\").filter(el=>!suggested(el)&&"
    "el.closest(\"[class*='typeahead'], [class*='recipient']\")));"
    "const own=(a)=>{const m=(a.getAttribute('href')||'').match(/\\/in\\/([^\\/?#]+)/i);"
    "if(!m)return false;let s=m[1];try{s=decodeURIComponent(s);}catch(e){}s=s.toLowerCase();"
    "return (!!slug&&s===slug)||(!!ident&&s===ident);};"
    "const link=text(deepAll(\"a[href*='/in/']\").filter(el=>own(el)&&!suggested(el)));"
    "return {container: container, pill: pill, profile_link: link};")

_MORE_LOCATORS: list[tuple[str, str]] = [
    (By.CSS_SELECTOR, "main button[aria-label^='More actions']"),
    (By.CSS_SELECTOR, "button[aria-label^='More actions']"),
    (By.XPATH, "//button[normalize-space()='More']"),
]

_SEARCH_LOCATORS: list[tuple[str, str]] = [
    (By.CSS_SELECTOR, "input[placeholder*='Search messages']"),
    (By.CSS_SELECTOR, "input[aria-label*='Search messages']"),
    (By.CSS_SELECTOR, "#search-conversations"),
    (By.CSS_SELECTOR, "input[type='search']"),
]

_CONVERSATION_LOCATORS: list[tuple[str, str]] = [
    (By.CSS_SELECTOR, "li.msg-conversation-listitem"),
    (By.CSS_SELECTOR, "[class*='msg-conversations-container'] li"),
    (By.CSS_SELECTOR, "li[class*='msg-conversation']"),
]

# Is a thread actually on screen? Message events carry the same msg-s-* classes on the full messaging
# page and inside the bottom-right overlay, so they are counted document-wide; only the CONTAINER
# tells the two surfaces apart. Whether a composer with zero events counts as an open THREAD is a
# per-surface question — see `is_open_thread`.
_THREAD_STATE_JS = _DEEP_ALL_JS + (
    "const events=deepAll('li.msg-s-message-list__event, .msg-s-event-listitem').length;"
    "const composer=deepAll("
    "\"div.msg-form__contenteditable, form.msg-form, [aria-label*='Write a message']\").length>0;"
    "const overlay=deepAll("
    "\"[class*='msg-overlay-conversation-bubble'], [class*='msg-overlay-container'], "
    "[class*='msg-overlay-list-bubble']\").length>0;"
    "return {events: events, composer: composer, overlay: overlay};")

# The PAGE-NATIVE cross-check (issue #2463): a visible message editor, named by its own label — no
# class name, so it does not rot with the `msg-*` chain above. The thread readers key on classes; a
# reading of zero events and no composer is only "nothing rendered" when this agrees. The minimized
# "Messaging" bar sits on every page, so containers are never counted — only an editor whose label
# says message, and never the messaging SEARCH box.
_MESSAGE_EDITOR_JS = _DEEP_ALL_JS + (
    "let editors=0, shadow=0;"
    "for(const el of deepAll(\"[contenteditable='true'], textarea, [role='textbox']\")){"
    "const r=el.getBoundingClientRect();if(!(r.width&&r.height))continue;"
    "const label=[el.getAttribute('aria-label'),el.getAttribute('aria-placeholder'),"
    "el.getAttribute('placeholder'),el.getAttribute('data-placeholder')].join(' ');"
    "if(!/\\bmessage\\b/i.test(label)||/search/i.test(label))continue;"
    "editors++;if(el.getRootNode()!==document)shadow++;}"
    "return {editors: editors, shadow: shadow};")

# Walk the message list backwards for the most recent group's sender name. LinkedIn tags each message
# *group* with .msg-s-message-group__name; the outer li carries no inbound/outbound marker, so the
# sender name is the reliable signal. Continuation bubbles have no name → scan back to the last named.
_LAST_SENDER_JS = _DEEP_ALL_JS + (
    "const ev=deepAll('li.msg-s-message-list__event, .msg-s-event-listitem');"
    "for(let i=ev.length-1;i>=0;i--){const n=ev[i].querySelector('.msg-s-message-group__name');"
    "if(n&&n.innerText.trim())return n.innerText.trim();}return null;")

# The BODY of the most recent message bubble in the open thread — the same DOM the reply detector
# reads. Inbound-intent detection (#483) and the #485 nurture draft both ride that one read.
_LAST_MESSAGE_JS = _DEEP_ALL_JS + (
    "const ev=deepAll('li.msg-s-message-list__event, .msg-s-event-listitem');"
    "for(let i=ev.length-1;i>=0;i--){const b=ev[i].querySelector('.msg-s-event-listitem__body, "
    ".msg-s-event__content');if(b&&b.innerText.trim())return b.innerText.trim();}return null;")

# How far from the person's slug an embedded URN may sit and still be treated as theirs.
_URN_SLUG_WINDOW = 600

_PROFILE_URN_RE = re.compile(r"urn:li:fsd_profile:[A-Za-z0-9_-]+")
_SLUG_RE = re.compile(r"/in/([^/?#]+)")
_TRAILING_ID_RE = re.compile(r"-[0-9a-f]{4,}$", re.IGNORECASE)


class ThreadState(str, Enum):
    """What one reply check could actually establish.

    UNKNOWN is NOT 'no reply' — it means the thread could not be read, and the caller must skip
    rather than send blind.
    """
    REPLIED = "replied"
    NOT_REPLIED = "not_replied"
    UNKNOWN = "unknown"


@dataclass
class ThreadOpen:
    """The outcome of one ladder walk: whether a thread is verifiably open, and which route won."""
    opened: bool = False
    route: Optional[str] = None
    events: int = 0
    composer: bool = False
    surface: Optional[str] = None
    tried: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # The top card's degree badge ('1st' / '2nd' / '3rd+'), None when it was absent or unreadable.
    degree: Optional[str] = None
    # Per-route evidence, filled only when the walk is asked to `trace` (the live probe, #2325).
    route_trace: list[dict] = field(default_factory=list)
    # Routes after which a message editor was on screen that the thread readers could not see
    # (`_readers_blind`, issue #2463) — selector drift, not "nobody to message".
    blind_routes: list[str] = field(default_factory=list)
    # Routes that rendered a composer with no messages and were rejected because the caller passed
    # `expect_history` (#2622) — the per-thread "unreadable" evidence, distinct from a route that
    # rendered nothing at all (egress/429/drift).
    composer_only_routes: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        """True when the ladder verified an open thread."""
        return self.opened


def resolve_self_name(user_id: Optional[int], my_profile=None) -> str:
    """The name to compare a thread's last sender against — '' when we genuinely don't know it.

    The SAVED display name wins over the scraped profile: it is the user's own declaration of what
    LinkedIn renders on their messages (Settings → Setup & Connection, required), while the scrape
    can be stale, cached from a failed refresh, or a placeholder. Falling back to the scrape keeps
    every account that never fills the field working exactly as it did.

    An empty result is NOT a name mismatch — `check_dm_replied` turns it into UNKNOWN, which skips
    the follow-up rather than sending one on a guess.
    """
    if user_id is not None:
        try:
            from cqc_lem.utilities.db import get_user_linkedin_display_name
            saved = (get_user_linkedin_display_name(user_id) or "").strip()
        except Exception as e:
            log_warning("Could not read the saved LinkedIn display name", exc=e, user_id=user_id,
                        action_type="followup")
            saved = ""
        if saved:
            return saved
    return (getattr(my_profile, "full_name", "") or "").strip()


def profile_slug(profile_url: str) -> str:
    """The /in/<slug> identity from a profile URL (lowercased, empty when there isn't one)."""
    m = _SLUG_RE.search(profile_url or "")
    return m.group(1).lower() if m else ""


def name_from_profile_url(profile_url: str) -> str:
    """A best-effort human name from a profile slug ('jane-doe-8a4b21' -> 'jane doe').

    Used only to seed the messaging SEARCH box when the caller has no stored name.
    """
    slug = profile_slug(profile_url)
    if not slug:
        return ""
    slug = _TRAILING_ID_RE.sub("", slug)
    return slug.replace("-", " ").strip()


def name_matches(needle: str, haystack: str) -> bool:
    """Whole-word containment, case- and whitespace-insensitive.

    Plain substring matching is wrong for names in BOTH places it is used: 'Jane' is a substring of
    'Janet Smith' (a stranger's conversation) and 'Chris' is a substring of 'Christine Baker' (their
    reply read as our own message, so the follow-up goes out anyway — the exact spam #731 exists to
    stop). A name must appear as its own word sequence to count.
    """
    needle = " ".join((needle or "").split()).lower()
    hay = " ".join((haystack or "").split()).lower()
    if not needle or not hay:
        return False
    return re.search(rf"(?<![^\W\d_]){re.escape(needle)}(?![^\W\d_])", hay) is not None


def _urn_near_slug(source: str, slug: str) -> Optional[str]:
    """The profile URN sitting NEAREST this person's slug in the embedded page model.

    LinkedIn's model puts a person's ``publicIdentifier`` beside their ``entityUrn``, so proximity to
    the slug is what identifies the URN as theirs.
    """
    best: Optional[tuple[int, str]] = None
    for hit in re.finditer(re.escape(slug), source, re.IGNORECASE):
        start = max(0, hit.start() - _URN_SLUG_WINDOW)
        window = source[start:hit.end() + _URN_SLUG_WINDOW]
        anchor = hit.start() - start
        for m in _PROFILE_URN_RE.finditer(window):
            distance = 0 if m.start() <= anchor <= m.end() else min(abs(m.start() - anchor),
                                                                    abs(m.end() - anchor))
            if best is None or distance < best[0]:
                best = (distance, m.group(0))
    return best[1] if best else None


def profile_urn_from_page(driver: WebDriver, profile_url: str = "") -> Optional[str]:
    """The person's ``urn:li:fsd_profile:*`` URN, for the direct-URL route.

    Prefer the compose anchor's own ``profileUrn`` query value — that is LinkedIn's own answer for
    THIS person. The page-model fallback is deliberately SLUG-SCOPED rather than "first URN in the
    document": a profile page also carries the viewer's own URN (the Me menu) and every 'People also
    viewed' card, so the first URN is routinely somebody else — and composing to it would open a
    stranger's thread whose last sender then decides THIS person's follow-up. Returns None rather
    than guessing, which drops the ladder to the messaging-search route.
    """
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, "a[href*='profileUrn=']"):
            href = unquote(str(el.get_attribute("href") or ""))
            m = _PROFILE_URN_RE.search(href)
            if m:
                return m.group(0)
    except (WebDriverException, StaleElementReferenceException, NoSuchElementException) as e:
        log_debug("Could not extract profile URN from page links", exc=e, profile_url=profile_url)
    slug = profile_slug(profile_url)
    if not slug:
        return None
    try:
        return _urn_near_slug(unquote(driver.page_source or ""), slug)
    except (WebDriverException, AttributeError):
        return None


def compose_url_for(urn: str) -> str:
    """LinkedIn's OWN compose URL for a person, rebuilt from their profile URN.

    The `recipient` half is the URN's trailing id and is not optional — see `_COMPOSE_SCREEN_CONTEXT`.
    """
    ident = (urn or "").split(":")[-1]
    return (f"{COMPOSE_URL}?profileUrn={quote(urn, safe='')}"
            f"&recipient={quote(ident, safe='')}"
            f"&screenContext={_COMPOSE_SCREEN_CONTEXT}")


@dataclass
class RecipientRead:
    """One read of the open composer's recipient, and which source in the chain named them."""
    name: str = ""
    source: Optional[str] = None
    # Elements each source matched, named or not — a miss with hits is chrome-only, without is drift.
    hits: dict[str, int] = field(default_factory=dict)


def _first_name_line(text: str) -> str:
    """The first line of an element's text that is not composer chrome — '' when there is none."""
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line and not _RECIPIENT_CHROME_RE.match(line):
            return line
    return ""


def composer_recipient(driver: WebDriver, profile_url: str = "",
                       urn: Optional[str] = None) -> RecipientRead:
    """The name the OPEN composer is addressed to — an empty `name` when it is addressed to nobody.

    This is the send path's proof of delivery target. An empty name is never "probably fine": it is
    the unaddressed compose screen, and typing into it sends to whoever a typeahead happens to
    resolve, or to nobody at all. The sources are walked in `RECIPIENT_SOURCES` order and the first
    that names somebody wins. A class-matched source cannot say WHOSE composer it read, so two
    different names there mean two composers and that source does not count; a profile link is
    attributed by its href, so it never can name a stranger.
    """
    read = RecipientRead()
    ident = (urn or "").split(":")[-1]
    try:
        raw = driver.execute_script(_RECIPIENT_PILL_JS, profile_slug(profile_url), ident)
    except Exception as e:
        log_warning("Could not read the message composer's recipient", exc=e, action_type="dm")
        return read
    raw = raw if isinstance(raw, dict) else {}
    for source in RECIPIENT_SOURCES:
        texts = raw.get(source) or []
        read.hits[source] = len(texts)
        if read.name:
            continue
        names = list(dict.fromkeys(n for n in map(_first_name_line, texts) if n))
        if names and (source == "profile_link" or len(names) == 1):
            read.name, read.source = names[0], source
    return read


@dataclass
class ComposerOpen:
    """The outcome of opening a composer for SENDING: open is not enough, it must be addressed."""
    opened: bool = False
    recipient: str = ""
    urn: Optional[str] = None
    surface: Optional[str] = None
    reason: Optional[str] = None
    recipient_source: Optional[str] = None

    @property
    def addressed(self) -> bool:
        """The only reading a sender may act on: the composer is open AND names somebody.

        `__bool__` delegates here, so `if open_addressed_composer(...)` is already the send gate —
        an open-but-unaddressed composer is falsy, because typing into it sends to whoever a
        typeahead resolves, or to nobody (issue #1030).
        """
        return self.opened and bool(self.recipient)

    def __bool__(self) -> bool:
        """Delegates to `addressed` — falsy on an open-but-unaddressed composer."""
        return self.addressed


def open_addressed_composer(driver: WebDriver, wait: WebDriverWait, profile_url: str,
                            person_name: Optional[str] = None, user_id: Optional[int] = None,
                            timeout: float = THREAD_RENDER_TIMEOUT_SECONDS) -> ComposerOpen:
    """Open a composer that is PROVABLY addressed to this person (issue #1030).

    The one way LEM reaches a DM it is about to send. Deliberately NOT `open_message_thread`. That
    ladder answers "can I read this thread", and its
    routes click whichever matching control the DOM offers first; for a READ a wrong thread yields a
    wrong verdict, but for a SEND it puts our message in a stranger's inbox — the #1012 hazard class.
    So this navigates instead of clicking: the person's URN is resolved from their OWN profile page
    (slug-scoped, `profile_urn_from_page`), the compose URL is rebuilt from it, and the composer's
    recipient pill is then read back as the outcome. Both halves have to hold. No URN, or a composer
    that names nobody, returns not-addressed and the caller must NOT send — refusing to congratulate
    someone is recoverable, messaging the wrong person is not.
    """
    result = ComposerOpen()
    try:
        driver.get(profile_url)
    except WebDriverException as e:
        log_warning("Could not open the profile to reach its message composer", exc=e,
                    user_id=user_id, action_type="dm")
        result.reason = "profile_unreachable"
        return result
    time.sleep(random.uniform(2, 4))

    urn = profile_urn_from_page(driver, profile_url)
    if not urn:
        log_warning(f"No profile URN on {profile_url} — cannot address a message to them",
                    user_id=user_id, action_type="dm")
        result.reason = "no_urn"
        return result
    result.urn = urn

    try:
        driver.get(compose_url_for(urn))
    except WebDriverException as e:
        log_warning("Could not open the message composer", exc=e, user_id=user_id, action_type="dm")
        result.reason = "compose_unreachable"
        return result

    reading = _wait_thread_open(driver, timeout)
    # Deliberately NOT `is_open_thread`: the SEND path wants exactly the full-page compose screen
    # that the read ladder rejects (issue #1851). It is not trusted on being open — the recipient
    # pill below is what proves it is addressed, which is a stronger check than message history.
    result.opened = bool(reading["events"] or reading["composer"])
    result.surface = reading.get("surface")
    if not result.opened:
        # DEBUG, not a warning: navigating straight to a person's compose URL is a best-effort
        # probe, and a composer that never renders is the expected outcome for anyone we can't
        # message this way (not a 1st-degree connection, InMail-only, messaging restricted) — not
        # evidence the selectors in `_THREAD_STATE_JS` rotted. `send_dm_now` already treats
        # `composer_missing` as a graceful non-send (issue #1710: this recurred 3x/24h and filed a
        # code defect for working refusal-to-send behavior, the #917/#1071 pattern).
        log_debug(f"The message composer never rendered for {profile_url}", user_id=user_id,
                  action_type="dm")
        result.reason = "composer_missing"
        return result

    read = composer_recipient(driver, profile_url, urn)
    result.recipient, result.recipient_source = read.name, read.source
    if not result.recipient:
        hits = ", ".join(f"{k}={v}" for k, v in read.hits.items())
        # DEBUG, not a warning: same reasoning as `composer_missing` above. A composer that opens
        # but never adds the person is the expected outcome for someone we can't message directly
        # (InMail-only, messaging restricted), and `send_dm_now` already refuses to send on
        # `unaddressed` — the fail-closed refusal is the safety, a warning adds only a defect filed
        # for working behavior (issue #2841).
        log_debug(f"The message composer for {profile_url} names no recipient ({hits})",
                  user_id=user_id, action_type="dm")
        result.reason = "unaddressed"
        return result

    log_info(f"Message composer addressed to '{result.recipient}' via {result.recipient_source} "
             f"({result.surface})", user_id=user_id, action_type="dm")
    return result


def thread_reading(driver: WebDriver) -> dict:
    """Raw verification read: message-event count, compose-form presence, and which surface rendered."""
    try:
        raw = driver.execute_script(_THREAD_STATE_JS) or {}
    except Exception as e:  # a JS failure is a failed READ, never a failed run
        if is_tab_crashed(e):
            # A crashed tab is not a failed read — it is the end of the session. Swallowing it here
            # made `_wait_thread_open` re-poll the dead tab and warn on every poll, which escalated
            # into a `$exception` within one run (issue #2421). The lane ends the run instead.
            raise
        log_warning("Could not read message-thread state", exc=e, action_type="followup")
        return {"events": 0, "composer": False, "surface": None}
    try:
        events = int(raw.get("events") or 0)
    except (TypeError, ValueError):
        events = 0
    composer = bool(raw.get("composer"))
    surface = None
    if events or composer:
        surface = SURFACE_OVERLAY if raw.get("overlay") else SURFACE_PAGE
    return {"events": events, "composer": composer, "surface": surface}


def message_editor_signal(driver: WebDriver) -> dict:
    """The page-native cross-check: visible message editors on screen, and how many are shadow-mounted.

    `{"editors": n, "shadow": k}`. Independent of every class the thread readers key on, so it is
    what tells "nothing rendered" apart from "something rendered that the readers cannot see"
    (issue #2463). Unreadable reads as zero editors — the cross-check fails toward the ladder's own
    verdict, never toward a warning.
    """
    try:
        raw = driver.execute_script(_MESSAGE_EDITOR_JS) or {}
    except Exception as e:
        if is_tab_crashed(e):
            raise
        log_debug("Could not read the page-native message-editor signal", exc=e,
                  action_type="followup")
        return {"editors": 0, "shadow": 0}
    if not isinstance(raw, dict):
        return {"editors": 0, "shadow": 0}
    try:
        return {"editors": int(raw.get("editors") or 0), "shadow": int(raw.get("shadow") or 0)}
    except (TypeError, ValueError):
        return {"editors": 0, "shadow": 0}


def _readers_blind(driver: WebDriver, signal: dict) -> bool:
    """Does the editor signal disagree with the thread readers?

    A disagreement is a message editor on screen while `thread_reading` sees neither events nor a
    composer: the `msg-*` chain has rotated out from under a surface that DID render. Read on the
    window the driver is back on after a route, which is where a profile's chat overlay lives.
    """
    if not signal.get("editors"):
        return False
    reading = thread_reading(driver)
    return not (reading["events"] or reading["composer"])


def _wait_thread_open(driver: WebDriver, timeout: float = THREAD_RENDER_TIMEOUT_SECONDS) -> dict:
    """Poll `thread_reading` until the thread renders (or the budget runs out).

    Bounded on purpose: the ladder has five more routes to try and cannot spend a WebDriverWait on
    each one.

    Message EVENTS end the wait; a bare composer does not. LinkedIn paints the compose form before
    the message list, so returning on the first composer would report a perfectly readable thread as
    empty — and an empty thread is UNKNOWN, which parks that person's follow-up until the DOM
    changes. A composer-only reading is held and returned only once the budget is spent.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    composer_only = None
    while True:
        reading = thread_reading(driver)
        if reading["events"]:
            return reading
        if reading["composer"] and composer_only is None:
            composer_only = reading
        if time.monotonic() >= deadline:
            return composer_only or reading
        time.sleep(_POLL_SECONDS)


def is_open_thread(reading: Optional[dict], expect_history: bool = False) -> bool:
    """Does this verification reading prove a THREAD is open, or only that a composer rendered?

    Message EVENTS are proof on any surface — there is a conversation on screen. A composer with
    ZERO events is proof only on the OVERLAY surface: the bottom-right bubble is anchored to the
    person whose control we just clicked, so an empty one is a real thread we simply have no
    history in.

    On the full ``page`` surface the same reading is the standalone ``/messaging/compose/`` screen,
    which renders identically whether it is a real empty thread or a blank new-message form
    addressed to nobody — the surface affords no way to tell them apart. #1853 established that for
    `_try_direct_url`; the rule belongs to the READING rather than to one route id, because the
    profile's own Message anchor is an ``<a href='/messaging/compose/…'>`` that lands on the very
    same screen (issue #1851 follow-up).

    Nothing is lost when it genuinely was an empty thread: it carries no reply to detect either way,
    so the caller's UNKNOWN-and-skip is the same outcome it already reached.

    `expect_history` is for a caller that knows the thread cannot be empty (#2622): a zero-event
    reading is then not proof on ANY surface, so the ladder keeps walking to a route that shows the
    messages instead of stopping on a bare overlay composer.
    """
    if not reading:
        return False
    if reading.get("events"):
        return True
    if expect_history:
        return False
    if not reading.get("composer"):
        return False
    return reading.get("surface") == SURFACE_OVERLAY


# Why `is_open_thread` reached its verdict — the probe's vocabulary, so these are stable strings.
OPEN_REASON_EVENTS = "message_events"
OPEN_REASON_EMPTY_OVERLAY = "empty_overlay_thread"
OPEN_REASON_COMPOSE_SCREEN = "compose_screen_without_messages"
OPEN_REASON_NOTHING = "nothing_rendered"


def open_thread_reason(reading: Optional[dict]) -> str:
    """Which branch of `is_open_thread` decided this reading (issue #2325).

    `compose_screen_without_messages` is the #1851 rejection: the full-page compose screen, which a
    person with no prior thread lands on by design. Reporting it by name is what lets a live probe
    tell that case apart from a route that rendered nothing at all.
    """
    if not reading:
        return OPEN_REASON_NOTHING
    if reading.get("events"):
        return OPEN_REASON_EVENTS
    if not reading.get("composer"):
        return OPEN_REASON_NOTHING
    if reading.get("surface") == SURFACE_OVERLAY:
        return OPEN_REASON_EMPTY_OVERLAY
    return OPEN_REASON_COMPOSE_SCREEN


# One entry per composer-only reading a history-expecting ladder rejected, so `open_message_thread`
# can attribute it to a route without threading a sink through every `_try_*`.
_COMPOSER_ONLY_REJECTIONS: ContextVar[Optional[list]] = ContextVar(
    "_COMPOSER_ONLY_REJECTIONS", default=None)


def _verified_reading(reading: Optional[dict], expect_history: bool = False) -> Optional[dict]:
    """The reading a ladder route may report as success — None when only a composer rendered.

    The rejection is DEBUG: reaching a compose screen instead of a thread is an ordinary step in the
    ladder, not selector rot, and the ladder as a whole already reports exhaustion at DEBUG (#1752).
    """
    if is_open_thread(reading, expect_history):
        return reading
    if reading and reading.get("composer"):
        sink = _COMPOSER_ONLY_REJECTIONS.get()
        if expect_history and sink is not None:
            sink.append(1)
        log_debug("A compose screen with no messages is not an open thread — continuing the ladder",
                  action_type="followup")
    return None


# How many times `read_last_sender` re-polls an empty read before giving up. `check_dm_replied`
# calls it the instant `open_message_thread` reports events, but LinkedIn paints the message
# bubbles before the separate call that attaches each group's sender name lands — so the very
# first read can land in that gap even though the thread is genuinely open and readable.
_SENDER_READ_RETRIES = 4


def read_last_sender(driver: WebDriver) -> str:
    """Name on the most recent message group of the ALREADY-OPEN thread ('' when unreadable).

    Retried briefly (issue #1864): a read taken right as the thread opens can catch the name
    field before its async attach finishes, which reads identically to a rotated selector
    (events present, sender empty) — the caller warns either way, so a transient race on every
    reply check was filing a `RecurringWarning` for working behaviour. A read that is STILL empty
    after the budget is spent is unchanged: '' , and the caller's warning stands.

    A crashed tab re-raises (issue #2490), like `thread_reading`: reading it as '' warned here,
    warned again in `check_dm_replied`, and counted an unreadable read against a thread nobody read.
    """
    for attempt in range(_SENDER_READ_RETRIES):
        try:
            sender = (driver.execute_script(_LAST_SENDER_JS) or "").strip()
        except Exception as e:
            if is_tab_crashed(e):
                raise
            log_warning("Could not read the last DM sender", exc=e, action_type="followup")
            return ""
        if sender or attempt == _SENDER_READ_RETRIES - 1:
            return sender
        time.sleep(_POLL_SECONDS)
    return ""


def read_last_message(driver: WebDriver) -> str:
    """Text of the newest message in the ALREADY-OPEN thread ('' when unreadable).

    A crashed tab re-raises (issue #2828), like `read_last_sender`: the follow-up run's reply branch
    reads this after the sender read succeeded, so swallowing the crash here warned a second time
    under a different call site and let the run carry on against a dead tab.
    """
    try:
        return (driver.execute_script(_LAST_MESSAGE_JS) or "").strip()
    except Exception as e:
        if is_tab_crashed(e):
            raise
        log_warning("Could not read the last DM body", exc=e, action_type="dm")
        return ""


@dataclass(frozen=True)
class _WindowLedger:
    """The window set as it stood BEFORE an action, so what the action opened can be told apart.

    `origin` is the handle the driver was on; `handles` every handle that existed. Either may be
    unreadable (`None` / empty) — the ledger then still closes nothing it cannot prove it opened.
    """
    origin: Optional[str]
    handles: tuple[str, ...]


def _window_ledger(driver: WebDriver) -> _WindowLedger:
    """Record the driver's current window and the full handle set (fail-open: unreadable is empty)."""
    try:
        origin = driver.current_window_handle
    except WebDriverException as e:
        log_debug("Could not read the current window handle before a message-thread route", exc=e,
                  action_type="followup")
        origin = None
    try:
        handles = tuple(str(h) for h in (driver.window_handles or ()))
    except WebDriverException as e:
        log_debug("Could not read the window handles before a message-thread route", exc=e,
                  action_type="followup")
        handles = ()
    return _WindowLedger(origin=origin, handles=handles)


def _windows_opened_since(driver: WebDriver, ledger: _WindowLedger) -> list[str]:
    """Handles that exist now and did not when the ledger was taken, oldest first."""
    try:
        now = [str(h) for h in (driver.window_handles or ())]
    except WebDriverException as e:
        log_debug("Could not read the window handles after a message-thread route", exc=e,
                  action_type="followup")
        return []
    known = set(ledger.handles)
    return [h for h in now if h not in known]


def _close_opened_windows(driver: WebDriver, ledger: _WindowLedger) -> None:
    """Close every window opened since the ledger and return to its origin. Never raises.

    No tab may outlive the person it was opened for (issue #1796). This is tidying, not grading: a
    `WebDriverException` here is logged at DEBUG and must never change the verdict the caller
    already holds — hence the blanket guards.
    """
    opened = _windows_opened_since(driver, ledger)
    if not opened:
        return
    for handle in opened:
        try:
            driver.switch_to.window(handle)
            driver.close()
        except WebDriverException as e:
            log_debug(f"Could not close a window the message-thread ladder opened ({handle})",
                      exc=e, action_type="followup")
    home = ledger.origin or (ledger.handles[0] if ledger.handles else None)
    if home is None:
        log_debug("No original window recorded to return to after a message-thread route",
                  action_type="followup")
        return
    try:
        driver.switch_to.window(home)
    except WebDriverException as e:
        log_debug(f"Could not return to the original window ({home}) after a message-thread route",
                  exc=e, action_type="followup")


def _rehome_reading(driver: WebDriver, ledger: _WindowLedger, timeout: float,
                    expect_history: bool = False) -> Optional[dict]:
    """A thread verified in a NEW window is closed and re-opened, by URL, on the original window.

    The caller reads the sender from whichever window the driver is left on, and the ladder promises
    to leave it on the original — so the two are reconciled by navigating the original window to
    the thread the new one had proven, and verifying AGAIN there. A URL the original window cannot
    render is an honest miss for this route (the ladder walks on), never a success on a tab that
    was then closed.
    """
    try:
        url = str(driver.current_url or "")
    except WebDriverException as e:
        log_debug("Could not read the URL of the window a message-thread route opened", exc=e,
                  action_type="followup")
        url = ""
    _close_opened_windows(driver, ledger)
    if not url:
        return None
    log_debug(f"Message thread opened in a new window — re-homing {url} onto the original window",
              action_type="followup")
    try:
        driver.get(url)
    except WebDriverException as e:
        log_debug("Could not re-open the thread on the original window", exc=e,
                  action_type="followup")
        return None
    return _verified_reading(_wait_thread_open(driver, timeout), expect_history)


def _surface_evidence(driver: WebDriver, reading: dict, new_windows: int) -> dict:
    """What one click/navigation rendered, as the live probe reports it (issue #2325).

    Only the URL PATH is kept: the query carries the person's URN, which identifies them and adds
    nothing to telling a thread view from the compose screen.
    """
    try:
        path = urlparse(str(driver.current_url or "")).path
    except WebDriverException:
        path = ""
    return {"url_path": path, "new_windows": new_windows,
            "events": int(reading.get("events") or 0), "composer": bool(reading.get("composer")),
            "surface": reading.get("surface"), "open_thread": is_open_thread(reading),
            "reason": open_thread_reason(reading)}


def _grade_after_action(driver: WebDriver, ledger: _WindowLedger, timeout: float,
                        record: Optional[dict] = None,
                        expect_history: bool = False) -> Optional[dict]:
    """Verify the outcome of ONE click/navigation, on whichever window it rendered in.

    If the action opened windows, the newest is where the outcome is graded — the driver reading the
    tab it was already on is how a thread that opened fine was scored as a miss (#1796). Whatever
    the verdict, the windows the action opened are closed and the driver is back on the original
    before this returns: a verified thread is re-homed there (`_rehome_reading`), a miss just tidied.

    `record`, when given, receives the post-click surface reading under `surface` — the evidence a
    traced walk reports, taken on the window the outcome was graded on.
    """
    if expect_history:
        timeout = max(timeout, EXPECTED_HISTORY_RENDER_TIMEOUT_SECONDS)
    opened = _windows_opened_since(driver, ledger)
    if not opened:
        reading = _wait_thread_open(driver, timeout)
        if record is not None:
            record["surface"] = _surface_evidence(driver, reading, 0)
        return _verified_reading(reading, expect_history)
    try:
        driver.switch_to.window(opened[-1])
    except WebDriverException as e:
        log_debug("Could not switch to the window a message-thread route opened", exc=e,
                  action_type="followup")
    reading = _wait_thread_open(driver, timeout)
    if record is not None:
        record["surface"] = _surface_evidence(driver, reading, len(opened))
    verified = _verified_reading(reading, expect_history)
    if verified:
        return _rehome_reading(driver, ledger, timeout, expect_history)
    _close_opened_windows(driver, ledger)
    return None


def _is_shown(element: WebElement) -> bool:
    """Displayed AND non-zero size — the `0x0` sticky-header duplicate passes neither on purpose.

    Measured 2026-09-01: the duplicate is `visibility: visible`, `opacity: 1`, and only a zero-size
    rect (`offsetParent === null`) distinguishes it, so the rect is checked explicitly rather than
    inherited from whatever `is_displayed()` happens to do with it. An element whose size cannot be
    parsed is not evidence of a zero-size render and is left to `is_displayed()`.
    """
    try:
        if not element.is_displayed():
            return False
        size = element.size or {}
    except (StaleElementReferenceException, WebDriverException):
        return False
    try:
        return float(size.get("width") or 0) > 0 and float(size.get("height") or 0) > 0
    except (AttributeError, TypeError, ValueError):
        return True


def _control_belongs_to_target(element: WebElement, person_name: Optional[str],
                               profile_url: str) -> bool:
    """Is this Message control provably the TARGET's, by its own `aria-label`?

    The positive rule measured 2026-09-01 (module docstring): the target's own control carries NO
    aria-label, every rail stranger's carries `Message <Their Name>`. So a bare control belongs to
    the target; a named one belongs to the target only when the name it carries is the target's —
    matched as a whole name (`name_matches`) against the stored `person_name` or the slug-derived
    name, so `Message Jane` fits `Jane Doe` and `Message Jane Smith` never does. A control whose
    label cannot be read, or names somebody when no name of the target's is known, is precisely the
    one never to click (#1012).
    """
    try:
        label = element.get_attribute("aria-label")
    except (StaleElementReferenceException, WebDriverException):
        return False
    label = " ".join(str(label or "").split())
    if not label:
        return True
    match = _MESSAGE_LABEL_RE.match(label)
    if not match:
        return False
    named = (match.group("name") or "").strip()
    if not named:
        return True
    for known in ((person_name or "").strip(), name_from_profile_url(profile_url)):
        if known and name_matches(named, known):
            return True
    return False


# A traced walk records at most this many candidates per locator rung — the rail can be long.
_TRACE_CANDIDATES_PER_RUNG = 12


def candidate_evidence(element: WebElement, locator: str,
                       accept: Optional[Callable[[WebElement], bool]] = None) -> dict:
    """One candidate control as a traced walk reports it (issue #2325). Every read is best-effort.

    `aria_label_present` is the #1796 discriminator itself: the target's own Message anchor has NO
    aria-label attribute (None), while a rail stranger's carries `Message <Name>`. `belongs_to_target`
    is None when the route applies no attribution gate (the More-menu openers).
    """
    def _attr(name: str) -> Optional[str]:
        try:
            value = element.get_attribute(name)
        except (StaleElementReferenceException, WebDriverException):
            return None
        return None if value is None else str(value)

    label = _attr("aria-label")
    href = _attr("href")
    try:
        tag = str(element.tag_name or "")
    except (StaleElementReferenceException, WebDriverException, AttributeError):
        tag = ""
    try:
        text = " ".join(str(element.text or "").split())[:60]
    except (StaleElementReferenceException, WebDriverException):
        text = ""
    belongs = None
    if accept is not None:
        try:
            belongs = bool(accept(element))
        except (StaleElementReferenceException, WebDriverException):
            belongs = False
    return {"locator": locator, "tag": tag, "text": text,
            "aria_label_present": label is not None, "aria_label": (label or "")[:80],
            "href_path": urlparse(href).path if href else "",
            "shown": _is_shown(element), "belongs_to_target": belongs}


def _visible_elements(root, locators: list[tuple[str, str]], accept=None,
                      seen: Optional[list] = None) -> list[WebElement]:
    """Shown matches (that `accept` allows) from the FIRST locator that yields any, in document order.

    The ladder needs a fail-FAST scan, so this never waits (routes get their patience in the
    post-click verification instead). A rung whose every match is hidden or refused by `accept`
    yields nothing and the next rung is tried — a positional `[0]` never wins by document order.

    `seen`, when given, collects `candidate_evidence` for every match of every rung scanned — the
    hidden and refused ones included, because those are what a traced walk exists to show.
    """
    for find_by, value in locators:
        try:
            found = root.find_elements(find_by, value)
        except (WebDriverException, StaleElementReferenceException, NoSuchElementException):
            continue
        if seen is not None:
            seen.extend(candidate_evidence(el, value, accept)
                        for el in (found or [])[:_TRACE_CANDIDATES_PER_RUNG])
        visible = [el for el in found or []
                   if _is_shown(el) and (accept is None or accept(el))]
        if visible:
            return visible
    return []


def _click(driver: WebDriver, element: WebElement) -> bool:
    """JS click first: the top-card controls sit under sticky headers that intercept native clicks."""
    try:
        driver.execute_script("arguments[0].click();", element)
        return True
    except (WebDriverException, StaleElementReferenceException):
        try:
            element.click()
            return True
        except (WebDriverException, StaleElementReferenceException):
            return False


def _trace_click(trace: Optional[dict], chosen: dict) -> Optional[dict]:
    """Open one click record on a traced route; None (record nothing) on an untraced walk."""
    if trace is None:
        return None
    record = {"chosen": chosen, "clicked": False}
    trace.setdefault("clicks", []).append(record)
    return record


def _try_control(driver: WebDriver, locators: list[tuple[str, str]], root=None,
                 timeout: float = THREAD_RENDER_TIMEOUT_SECONDS, accept=None,
                 trace: Optional[dict] = None, expect_history: bool = False) -> Optional[dict]:
    """Click each accepted, shown control in turn; return the verification reading once one opens.

    `accept` is the attribution gate (`_control_belongs_to_target`): a candidate it refuses is never
    clicked, even when it is the only match. Every click is graded through `_grade_after_action`,
    so a click that opened a window has it closed again before the next candidate is tried.

    `trace` (a traced walk's per-route dict) collects the candidates seen, each element chosen, and
    what its click rendered.
    """
    seen = trace.setdefault("candidates", []) if trace is not None else None
    for element in _visible_elements(root if root is not None else driver, locators, accept, seen):
        record = _trace_click(trace, candidate_evidence(element, "chosen", accept)
                              if trace is not None else {})
        ledger = _window_ledger(driver)
        if not _click(driver, element):
            continue
        if record is not None:
            record["clicked"] = True
        verified = _grade_after_action(driver, ledger, timeout, record, expect_history)
        if verified:
            return verified
    return None


def _try_overflow(driver: WebDriver, timeout: float, accept=None,
                  trace: Optional[dict] = None, expect_history: bool = False) -> Optional[dict]:
    """LinkedIn demotes Message into the top-card **More** menu for some profiles/states.

    Several 'More' controls can share a page, so each is opened in turn and routes 1-2 re-run
    inside it, under the same attribution gate.
    """
    menus_seen = trace.setdefault("menus", []) if trace is not None else None
    for menu in _visible_elements(driver, _MORE_LOCATORS, seen=menus_seen):
        if not _click(driver, menu):
            continue
        time.sleep(_POLL_SECONDS)
        for locators in (_ANCHOR_LOCATORS, _TEXT_NODE_LOCATORS):
            reading = _try_control(driver, locators, timeout=timeout, accept=accept, trace=trace,
                                   expect_history=expect_history)
            if reading:
                return reading
    return None


def _try_direct_url(driver: WebDriver, timeout: float, urn: Optional[str] = None,
                    profile_url: str = "", trace: Optional[dict] = None,
                    expect_history: bool = False) -> Optional[dict]:
    """The strongest fallback: navigate straight to the compose URL built from the person's URN.

    Nothing depends on a rendered control at all.

    The URN is captured from the PROFILE page before any route clicks, because an earlier route may
    have navigated somewhere that no longer carries it; reading it again here is only the fallback.

    A composer with **zero message events does not count as opened here** (issue #1851). This URL is
    LinkedIn's compose surface, not a thread view: with no prior history it renders a blank compose
    form addressed to nobody-yet — a composer, not a thread — and that render is indistinguishable
    from a genuinely empty real thread. Rather than guess, a zero-event reading is treated as this
    route not working, so the ladder falls through to `messaging_search`, which either finds a real
    (possibly empty) conversation or leaves the caller at UNKNOWN — both already-correct outcomes.
    Accepting composer-only here was the bug: it returned `opened=True` with no sender to read,
    reported UNKNOWN, AND stopped the ladder before the one route most likely to find real history.
    That verdict now lives in `is_open_thread`, shared by every route, because the profile's own
    Message anchor lands on this same compose screen and could reproduce it one route earlier.
    """
    urn = urn or profile_urn_from_page(driver, profile_url)
    if trace is not None:
        trace["urn_found"] = bool(urn)
    if not urn:
        return None
    record = _trace_click(trace, {"locator": "compose_url_for(urn)", "href_path":
                                  urlparse(COMPOSE_URL).path})
    ledger = _window_ledger(driver)
    driver.get(compose_url_for(urn))
    if record is not None:
        record["clicked"] = True
    return _grade_after_action(driver, ledger, timeout, record, expect_history)


def _try_messaging_search(driver: WebDriver, wait: WebDriverWait, person_name: Optional[str],
                          profile_url: str, timeout: float,
                          trace: Optional[dict] = None,
                          expect_history: bool = False) -> Optional[dict]:
    """Slowest route, and the only one that works when the profile page offers nothing.

    Opens /messaging/, searches the person by name, and opens the matching conversation.

    Identifying the RIGHT conversation is the whole risk here — an opened thread is trusted, so a
    stranger's thread would decide this person's follow-up. A row that links to a different
    ``/in/<slug>`` is therefore rejected outright rather than falling back to its label, and the
    label itself must match a whole name ('Jane' does not match 'Janet Smith').
    """
    name = (person_name or "").strip() or name_from_profile_url(profile_url)
    if not name:
        return None
    driver.get(MESSAGING_URL)
    # warn_on_miss=False: this is the LAST route in the ladder, reached only once every earlier
    # route has already failed. A missing search box here is the expected shape of "the account
    # cannot message this person at all" (or the messaging SPA didn't boot, issue #1774) — the same
    # reasoning `open_message_thread` already applies to the ladder as a whole (issue #1752). Without
    # this flag the miss recurred into `RecurringWarning: Selector miss: Messaging search box`
    # (issue #1783) for that same working refusal-to-follow-up-blind behavior.
    box = find_first(driver, wait, _SEARCH_LOCATORS, "Messaging search box",
                     required=False, max_try=1, visible_only=True, warn_on_miss=False)
    if box is None:
        return None
    try:
        box.clear()
        box.send_keys(name)
        box.send_keys(Keys.ENTER)
    except (WebDriverException, StaleElementReferenceException):
        return None
    time.sleep(_POLL_SECONDS * 4)

    slug = profile_slug(profile_url)
    # The slug-derived name is usually FULLER than the stored first name, so both are accepted.
    derived = name_from_profile_url(profile_url)
    for item in _visible_elements(driver, _CONVERSATION_LOCATORS)[:10]:
        try:
            text = item.text or ""
            hrefs = " ".join(str(a.get_attribute("href") or "")
                             for a in item.find_elements(By.TAG_NAME, "a")).lower()
        except (WebDriverException, StaleElementReferenceException):
            continue
        if slug and f"/in/{slug}" in hrefs:
            pass  # the row names this person outright
        elif "/in/" in hrefs:
            continue  # it names SOMEBODY ELSE — never guess past that
        elif not (name_matches(name, text) or name_matches(derived, text)):
            continue
        record = _trace_click(trace, {"locator": "conversation row", "text": " ".join(text.split())[:60]})
        ledger = _window_ledger(driver)
        if not _click(driver, item):
            continue
        if record is not None:
            record["clicked"] = True
        verified = _grade_after_action(driver, ledger, timeout, record, expect_history)
        if verified:
            return verified
    return None


def _read_profile_degree(driver: WebDriver, profile_url: str = "") -> Optional[str]:
    """The just-rendered profile's raw top-card degree badge — None when the read itself failed.

    '' (no badge rendered) and None (unreadable) both mean UNKNOWN to every caller; they are kept
    apart only so the failed read is logged.
    """
    try:
        return _degree_from_source(BeautifulSoup(driver.page_source, "html.parser"))
    except Exception as e:
        log_debug("Could not read the profile's connection degree; trying every route", exc=e,
                  profile_url=profile_url, action_type="followup")
        return None


def _profile_side_routes_worth_trying(driver: WebDriver, profile_url: str = "") -> bool:
    """Are routes 1-4 (the profile's OWN Message controls) worth attempting on this profile?

    A live grounding pass (#1857) found the top card renders a Message control on a 1st-degree
    profile and NONE at all on a 2nd/3rd-degree one — routes 1-4 cannot succeed there, so walking
    them anyway is four guaranteed misses plus a full page render before route five even starts.
    Reads the SAME page `driver.get(profile_url)` just rendered, via `_degree_from_source` — the
    grounded top-card read `parse_profile_header` already uses, so this adds no extra navigation
    and no second selector chain to drift out of sync with it.

    Fails OPEN: `can_open_dm_thread` treats an unreadable badge as unknown, never as "not
    connectable", so a selector drift here costs back the four wasted attempts it was meant to
    save, and never a missed follow-up.
    """
    degree = _read_profile_degree(driver, profile_url)
    return True if degree is None else can_open_dm_thread(degree)


def open_message_thread(driver: WebDriver, wait: WebDriverWait, profile_url: str,
                        person_name: Optional[str] = None, user_id: Optional[int] = None,
                        timeout: float = THREAD_RENDER_TIMEOUT_SECONDS,
                        skip_routes: Optional[Collection[str]] = None,
                        trace: bool = False, expect_history: bool = False) -> ThreadOpen:
    """Open this person's 1:1 message thread, walking every known route until one VERIFIABLY works.

    Routes, in order: profile anchor → tag-agnostic 'Message' text node → the top-card More menu →
    the direct compose URL built from the profile URN → messaging search. (The legacy `button`
    route was retired 2026-09-01 — module docstring.) Returns a `ThreadOpen`; `opened` is False
    only when every route failed, and the winning route is logged so the next rotation shows up in
    telemetry rather than in user complaints.

    Every Message control a profile-side route may click is attributed to THIS person first
    (`_control_belongs_to_target`, keyed on `person_name` and the profile slug) and must be shown
    (`_is_shown`): a rail stranger's control is never clicked, even when it is the only one.

    The ladder owns its windows (issue #1796): every route runs against a `_WindowLedger`, and
    whatever the route opened is closed — with the driver back on the original window — before the
    next route runs or this returns, success or failure. The driver is therefore always left on the
    window it started on, which is where `check_dm_replied` reads the sender.

    Routes named in `skip_routes` are not walked and are recorded in `ThreadOpen.skipped`. The
    read-only live probe uses this to stop before `messaging_search`, whose search box takes a typed
    name and commits on Enter — a write the probe must not make. Every name must be a real route id
    (`ROUTES`); an unknown name is a caller typo that would silently skip nothing, so it raises
    `ValueError` rather than letting the walk reach the route it meant to stop.

    Routes 1-3 are ALSO auto-skipped, the same way, whenever `_profile_side_routes_worth_trying`
    reads the just-rendered profile page as confidently not 1st degree (issue #1857): those routes
    only ever reach a control the top card renders for a 1st-degree connection, so walking them on
    anyone else is three guaranteed misses and a full page render for nothing. An unreadable badge
    changes nothing here — every route is still tried, exactly as before this existed.

    The badge itself is returned as `ThreadOpen.degree`. `trace=True` (the live probe, issue #2325)
    also fills `ThreadOpen.route_trace` with one dict per route — the candidates each scan saw, every
    element it chose, and what each click rendered — at the cost of a few extra attribute reads per
    candidate, which is why production walks leave it off.

    Every route exhausted is the EXPECTED outcome for anyone this account cannot message this way
    (not a 1st-degree connection, InMail-only, messaging restricted) — not evidence the selectors
    rotted (same reasoning as `open_addressed_composer`'s `composer_missing`, issue #1710). The
    caller (`check_dm_replied`) already turns this into `ThreadState.UNKNOWN` and skips the
    follow-up, so it is logged at DEBUG, not a WARNING that would recur into a `RecurringWarning`
    for working refusal-to-follow-up-blind behavior (issue #1752). The one exception is a walk the
    page contradicts (issue #2463): a route after which `message_editor_signal` finds a message
    editor on screen that `thread_reading` cannot see is recorded in `ThreadOpen.blind_routes`, and
    that walk warns ONCE — the readers have drifted, which is a defect, not an expected no-op.

    A crashed tab (`is_tab_crashed`) is the one failure the ladder does NOT absorb: it re-raises, so
    the lane ends its run once instead of every later route and poll warning on the same dead tab
    (issue #2421).

    `expect_history=True` (#2622) is for a caller that knows the thread has messages: a composer
    with zero events is not a verified thread on any surface, the ladder keeps walking to
    `direct_url` / `messaging_search`, and a composer-only overlay is polled up to
    `EXPECTED_HISTORY_RENDER_TIMEOUT_SECONDS`. A walk that ends with only composer-only readings
    warns ONCE. Read routes only — sending uses `open_addressed_composer`, which is unchanged.
    """
    rejections: list = []
    token = _COMPOSER_ONLY_REJECTIONS.set(rejections)
    try:
        return _walk_message_thread(driver, wait, profile_url, person_name, user_id, timeout,
                                    skip_routes, trace, expect_history, rejections)
    finally:
        _COMPOSER_ONLY_REJECTIONS.reset(token)


def _walk_message_thread(driver: WebDriver, wait: WebDriverWait, profile_url: str,
                         person_name: Optional[str], user_id: Optional[int], timeout: float,
                         skip_routes: Optional[Collection[str]], trace: bool,
                         expect_history: bool, rejections: list) -> ThreadOpen:
    """The ladder walk `open_message_thread` documents; `rejections` is its composer-only sink."""
    result = ThreadOpen()
    try:
        driver.get(profile_url)
    except WebDriverException as e:
        if is_tab_crashed(e):
            raise  # the session is over, not this person's thread (issue #2421)
        if is_proxy_tunnel_failure(e):
            # The proxy, not this person's profile, failed: every later thread fails the same way,
            # and warning per thread escalated into a grouped `$exception` (#2998, regression of
            # #2986). The lane catches it once and ends the run.
            raise
        log_warning("Could not open the profile to reach its message thread", exc=e,
                    user_id=user_id, action_type="followup", profile_url=profile_url)
        return result
    time.sleep(random.uniform(2, 4))
    urn = profile_urn_from_page(driver)  # captured here: a clicked route may navigate away from it

    def belongs(element: WebElement) -> bool:
        return _control_belongs_to_target(element, person_name, profile_url)

    attempts = (
        (ROUTE_ANCHOR, lambda rt: _try_control(driver, _ANCHOR_LOCATORS, timeout=timeout,
                                               accept=belongs, trace=rt,
                                               expect_history=expect_history)),
        (ROUTE_TEXT_NODE, lambda rt: _try_control(driver, _TEXT_NODE_LOCATORS, timeout=timeout,
                                                  accept=belongs, trace=rt,
                                                  expect_history=expect_history)),
        (ROUTE_OVERFLOW, lambda rt: _try_overflow(driver, timeout, accept=belongs, trace=rt,
                                                  expect_history=expect_history)),
        (ROUTE_DIRECT_URL, lambda rt: _try_direct_url(driver, timeout, urn, profile_url, trace=rt,
                                                      expect_history=expect_history)),
        (ROUTE_MESSAGING_SEARCH, lambda rt: _try_messaging_search(driver, wait, person_name,
                                                                  profile_url, timeout, trace=rt,
                                                                  expect_history=expect_history)),
    )
    skip = set(skip_routes or ())
    unknown = skip - set(ROUTES)
    if unknown:
        raise ValueError(f"skip_routes names unknown route(s): {sorted(unknown)}; valid ids are "
                         f"{list(ROUTES)}")
    raw_degree = _read_profile_degree(driver, profile_url)
    result.degree = connection_degree(raw_degree or "")
    if raw_degree is not None and not can_open_dm_thread(raw_degree):
        profile_side = {ROUTE_ANCHOR, ROUTE_TEXT_NODE, ROUTE_OVERFLOW} - skip
        if profile_side:
            log_debug(f"{profile_url} is not 1st degree — skipping the profile-side Message "
                      f"routes {sorted(profile_side)}", user_id=user_id, action_type="followup")
        skip |= profile_side
    for route, attempt in attempts:
        if route in skip:
            result.skipped.append(route)
            log_debug(f"Skipping message-thread route '{route}'", user_id=user_id,
                      action_type="followup")
            continue
        result.tried.append(route)
        route_trace = {"route": route} if trace else None
        if route_trace is not None:
            result.route_trace.append(route_trace)
        ledger = _window_ledger(driver)
        rejected_before = len(rejections)
        try:
            reading = attempt(route_trace)
        except Exception as e:
            if is_tab_crashed(e):
                # ...but a crashed tab is not a broken route: every later route fails on the same
                # dead tab, so walking on only adds a warning per route (issue #2421).
                raise
            if is_proxy_tunnel_failure(e):
                # The proxy failed a route's navigation, not the route: every later route fails the
                # same way and a warning per route escalated into a grouped `$exception` (#3020,
                # regression of #2998). The lane catches it once and ends the run.
                raise
            # One broken route must never end the ladder — that is the failure this module exists
            # to stop. Record it and keep walking.
            log_warning(f"Message-thread route '{route}' raised", exc=e, user_id=user_id,
                        action_type="followup", profile_url=profile_url)
            if route_trace is not None:
                route_trace["error"] = type(e).__name__
            continue
        finally:
            # Belt and braces over the per-click grading: whatever the route left open — a More
            # menu's tab, a window a raising route never graded — is closed here, before the next
            # route or the next person. Fail-open, and never a change to `reading`.
            _close_opened_windows(driver, ledger)
            if len(rejections) > rejected_before:
                result.composer_only_routes.append(route)
        if reading:
            result.opened = True
            result.route = route
            result.events = int(reading.get("events") or 0)
            result.composer = bool(reading.get("composer"))
            result.surface = reading.get("surface")
            log_info(f"Message thread opened via '{route}' ({result.surface}, "
                     f"{result.events} message event(s))", user_id=user_id, action_type="followup",
                     profile_url=profile_url)
            return result
        signal = message_editor_signal(driver)
        blind = _readers_blind(driver, signal)
        if blind:
            result.blind_routes.append(route)
        if route_trace is not None:
            route_trace["editor_signal"] = {**signal, "readers_blind": blind}

    if result.blind_routes:
        # Zero readable items is "nothing to do" only when the page agrees (#2463). Here it did not:
        # an editor was on screen that no thread reader could see, so this is selector drift, and
        # the follow-up it parks is a symptom. ONE warning per walk, however many routes saw it.
        log_warning("Message-thread readers are blind to a message editor on screen — no route "
                    "could verify the thread", user_id=user_id, action_type="followup",
                    profile_url=profile_url, selectors=list(result.blind_routes))
        return result
    if result.composer_only_routes:
        # The caller knows this thread has messages, yet every route that rendered anything showed a
        # bare composer (#2622). The caller counts this per thread (`thread_unreadable`) and warns
        # ONCE when it stops the row (`process_user_followups`), so a warning here would file a
        # second defect for the same condition on every pass until that ceiling (#2826). DEBUG.
        log_debug("Message-thread routes rendered only an empty composer for a thread that must "
                  "have history - no route could verify it", user_id=user_id,
                  action_type="followup", profile_url=profile_url,
                  selectors=list(result.composer_only_routes))
        return result
    log_debug(f"No route opened a message thread for {profile_url}", user_id=user_id,
              action_type="followup", selectors=list(result.tried), profile_url=profile_url)
    return result
