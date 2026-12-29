#!/usr/bin/env python3
"""Live LinkedIn validation probe — R1 spike (issue #404).

Answers, against a REAL logged-in session, the two questions
``docs/LIVE_VALIDATION_FORMAT_AND_STATS.md`` cannot settle from the desk:

  1. Does a published native document post render as a DOCUMENT card (and what DOM tokens
     identify it), or as a multi-image share? — grounds C1 (#390).
  2. Which of reactions/comments/reposts/impressions/saves are actually scrapeable, and from
     which page — the post detail view or ``/analytics/post-summary/``? — grounds B2 (#387).
  3. On a post we already commented on: does the comment sort control exist, is our comment present
     under the default 'Most relevant' view, and does flipping to 'Most recent' surface it? —
     grounds the demotion signal in D4 (#628) before it is trusted to hold commenting.
  4. On a profile we have DM'd: WHICH route of the #731 message-thread ladder actually opens the
     thread today (anchor / button / text node / More menu / direct compose URL / messaging search),
     on which surface, and what the reply reader sees once it is open — the early warning for the
     next entry-point rotation, which is what silently disabled reply detection in the first place.
  5. On the home feed: does the "Sort by -> Recent" control resolve, and does the flip stick? —
     grounds #817. #622 made feed scoring recency-dominant, so a missing control means the whole
     matrix ranks LinkedIn's algorithmic feed instead of a fresh one.
  6. On a profile's /details/experience/ page: what does the rebuilt experience parser actually
     read, and from which entity selector? — grounds #970. The whole profile is dumped into the
     voice-synthesis prompt, so a misparse here is not inert: it grounds every comment and DM.

**Read-only, and since #1301 that is ENFORCED rather than intended.** `install_read_only_guard`
patches Selenium the moment the session is established (signing in is the one step that
legitimately types — credentials, and the emailed PIN — and it is production's own shared login
path), so for every probe that follows this script cannot type a
printable character anywhere (every LinkedIn write starts with typed content) and cannot press a
control whose own label says it commits something — Post, Send, Publish, Connect, Invite,
Withdraw, Follow, Like, Join — whether through `WebElement.click`, `ActionChains` or
`arguments[0].click()`. A violation raises `ReadOnlyViolation` and is reported. There is no
override flag: a write is a human escalation. Two more gates run BEFORE the browser opens — the
429 breaker / automation pause (fail CLOSED; an unreadable breaker refuses) and the Grid debug-node
pin, so a probe never spends a Chrome slot the engagement lanes are sized for. A refusal exits
``75`` and means WAIT, not FAIL.

It navigates and reads: it publishes nothing, comments on nothing, sends no
invites or DMs and changes no settings. ``--probe-composer`` additionally OPENS the post
composer to capture the "add a document" affordance's anchors and closes it with Escape without
attaching or posting anything; ``--permalink-comment`` does the same for a POST's comment composer
(#966), ``--home-feed-composer`` for the home feed (#2467), and
``--group-feed-composer`` for every sampled card of a GROUP feed (#928) — each clicks
Comment so the box mounts, describes it, and Escapes, typing and submitting nothing;
``--comment-outcome-url`` and ``--feed-sort`` flip a sort control, exactly as the production readers
they are grounding do.

Run it from inside a Selenium worker so the login/cookie/proxy stack is the production one
(``scripts/`` is not baked into the image, so pipe the file in on stdin, the same way
``weekly_linkedin_version_check.sh`` runs the version probe)::

    sudo docker exec -i celery_worker_selenium python - \
        --user-id 1 --post-url 'https://www.linkedin.com/feed/update/urn:li:activity:123/' \
        < scripts/linkedin_live_validation.py

The report is JSON on stdout — paste it into the issue. The parsing/verdict logic is pure and
unit-tested; the browser steps take injected callables so they are mocked in tests.

``--feed-sort`` deliberately runs against an image that PREDATES the chain it grounds: the only
grounding pass that can stop an unvalidated selector chain from shipping happens before the merge
that ships it. It carries the chain itself when the running image has none, and says so in the
report (``chain_source``).

Since issue #1013 every probe grades itself ``ok`` / ``drift`` / ``unknown`` (``state``) beside its
prose ``verdict``, ``--surfaces`` prints the Selenium surface → probe coverage matrix
(``docs/sdui-probe-coverage.md``), and ``--sweep`` runs every target-free probe in ONE session —
which is what ``scripts/weekly_sdui_drift_check.sh`` runs, filing ONE deduped ``agent:ready`` issue
per ``drift`` verdict. ``drift`` is claimed only against a page-native cross-check (a headline
count, the page's own empty-state copy, an anchor the chain should have matched); a page that did
not render is ``unknown`` and is never filed as a defect.
"""

import argparse
import inspect
import json
import re
import sys
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from cqc_lem.utilities.linkedin.cards import _COMMENT_ACTION_JS
from cqc_lem.utilities.logger import log_debug

SIGNALS = ("reactions", "comments", "reposts", "impressions", "saves")
ANALYTICS_URL = "https://www.linkedin.com/analytics/post-summary/{urn}/"
FEED_URL = "https://www.linkedin.com/feed/"

# The report is fenced because this script's stdout is NOT only this script's: it runs inside the
# worker, and `cqc_lem.utilities.logger` writes to stdout too (`get_current_profile` alone emits
# "Getting Updated Profile" before the first probe). A human reading one report skims past those
# lines; the weekly cron pipes stdout into `json.loads`, which does not. Everything between the
# fences is the report and nothing else — see `scripts/sdui_drift_issues.py:load_sweep`.
REPORT_JSON_BEGIN = "===LEM-PROBE-JSON-BEGIN==="
REPORT_JSON_END = "===LEM-PROBE-JSON-END==="

# ─────────────────────────── the three-state verdict (issue #1013) ───────────────────────────
# Every probe grades itself into exactly one of these, next to its prose `verdict`. The prose is
# for a human reading one report; the state is what the weekly sweep files issues from, so the
# three have to stay decision-shaped and NOT interchangeable:
#
#   ok      — the locator chain resolved what production needs on this surface.
#   drift   — the PAGE shows content the locator cannot see. This is the only state that files an
#             issue, and it is only ever claimed against a page-native cross-check (a headline
#             count, the page's own empty-state copy, an anchor the chain should have matched).
#   unknown — the page did not render (auth wall, redirect, read raced the load) or the surface is
#             legitimately absent. Grounds nothing; re-run it. NEVER filed as a defect — three
#             separate lanes died silently because "nothing found" was read as "nothing there",
#             and reading "did not render" as drift is the same mistake pointed the other way.
STATE_OK = "ok"
STATE_DRIFT = "drift"
STATE_UNKNOWN = "unknown"
# Worst-wins ordering when the sweep summarizes many UNRELATED probes, or a probe's sections all
# need to render off the SAME page: a drift anywhere is the report's state.
_STATE_RANK = {STATE_OK: 0, STATE_UNKNOWN: 1, STATE_DRIFT: 2}


def worst_state(states) -> str:
    """The most severe of several states — drift beats unknown beats ok. Empty grades `unknown`:
    a sweep that measured nothing must not read as a clean bill of health.
    """
    ranked = [s for s in (states or []) if s in _STATE_RANK]
    if not ranked:
        return STATE_UNKNOWN
    return max(ranked, key=lambda s: _STATE_RANK[s])


def independent_surfaces_state(states) -> str:
    """Combine states across surfaces that are standing lists in their own right (issue #1980).

    Unlike `worst_state`, appreciation-sources' recommendations-received and mentions feeds are
    independent, so one of them being a legitimately-empty account forever (`unknown`) must not
    mask the other having just proven its locator chain resolves real, dated cards (`ok`). Under
    `worst_state`'s drift-beats-unknown-beats-ok ranking, an eternally-empty sibling pins the WHOLE
    probe to `unknown` even on a run where the other half is grounded — the exact blind spot #1980
    filed. `drift` still wins over everything: a page-native cross-check proving the chain missed
    something real is never masked by a healthy sibling.
    """
    ranked = [s for s in (states or []) if s in _STATE_RANK]
    if STATE_DRIFT in ranked:
        return STATE_DRIFT
    if STATE_OK in ranked:
        return STATE_OK
    return STATE_UNKNOWN


def graded(reading: dict, state: str, verdict: str) -> dict:
    """Stamp a probe reading with its three-state grade and its prose verdict, in that order."""
    reading["state"] = state
    reading["verdict"] = verdict
    return reading


# ───────────────────────── read-only enforcement (issue #1301) ─────────────────────────
# Until #1301 "read-only" was a PROPERTY of this file: every probe was written not to submit
# anything, and a reviewer checked that by reading it. That is what kept autonomous agents out —
# a headless lane then launched with `--dangerously-skip-permissions` (its dontAsk profile is guard
# rails, not a sandbox, and has an emergency off switch), so nothing but the code itself stands
# between a probe and a post on the owner's real account.
#
# So it is a MECHANISM now. Every LinkedIn write needs one of exactly two things:
#
#   1. typed content  — a comment, a DM, a post, an invite note. `_guard_send_keys` refuses every
#      printable character, everywhere, with no exception and no flag. Selenium's control keys live
#      in the Unicode private-use area (U+E000–U+F8FF), so Escape/Tab/arrows still work and no
#      sentence can be typed.
#   2. a commit CLICK — Like, Follow, Connect, Invite, Send, Withdraw, Post, Publish, Join. Those
#      need no typing at all, so `_guard_click` reads the control's own label and refuses the
#      submit vocabulary. It is deliberately NOT an allow-list of labels: an allow-list breaks the
#      moment LinkedIn renames a control, and refusing to click the control this probe exists to
#      measure would make the probe useless exactly when it matters.
#
# Both guards are installed by monkeypatching Selenium itself, not by discipline at the call site,
# so they also cover the shipped `cqc_lem` helpers the probes call (`click_first` and friends) and
# any probe added later. `execute_script` goes through the same label gate, because
# `arguments[0].click()` is the other way to press a button.
#
# Escalation to a human remains the ONLY path to a write. There is no override flag.

class ReadOnlyViolation(BaseException):
    """A probe tried to do something that could change LinkedIn state.

    A `BaseException`, not an `Exception`, on purpose: the probe drives the shipped `cqc_lem`
    helpers, and those are full of broad ``except Exception`` blocks (the message-thread ladder's
    per-route handler is one). An `Exception` refusal would be swallowed there and mis-reported as an
    ordinary failure — the #1857 defect. As a `BaseException` no broad handler can catch it, so a
    refusal always reaches an explicit ``except ReadOnlyViolation`` or aborts the run; escalation to a
    human stays the only path to a write.
    """


# Selenium's Keys.* constants are private-use-area code points; anything outside that range is a
# character a human could have typed.
_PRIVATE_USE = ("\ue000", "\uf8ff")

# The submit vocabulary. Each entry is (regex over the normalised label, what it would have done).
# Anchored on purpose: "Start a post" is how the composer OPENS and must stay clickable, while a
# bare "Post" is how it commits.
_SUBMIT_LABEL_PATTERNS = (
    (r"^post$", "publish a post"),
    (r"^post comment\b", "publish a comment"),
    (r"^publish\b", "publish"),
    (r"^send\b", "send a message or invitation"),
    (r"^submit\b", "submit a form"),
    (r"^reply$", "publish a reply"),
    (r"^connect$", "send a connection invite"),
    (r"^invite\b", "send an invite"),
    (r"\binvite\b.*\bto connect\b", "send a connection invite"),
    (r"^withdraw\b", "withdraw an invite (one-way, ~3 weeks before a re-invite)"),
    (r"^(un)?follow(ing)?\b", "follow or unfollow someone"),
    (r"^like$", "leave a reaction"),
    (r"^react\b", "leave a reaction"),
    (r"^(celebrate|support|love|insightful|funny|curious)$", "leave a reaction"),
    (r"^repost\b", "repost"),
    (r"^share\b", "share a post"),
    (r"^accept\b", "accept an invitation"),
    (r"^(join|leave)\b", "join or leave a group"),
    (r"^subscribe\b", "subscribe to a newsletter"),
    (r"^endorse\b", "endorse a skill"),
    (r"^add a note\b", "add a note to an invite"),
    (r"^(save|done|next|delete|remove)$", "commit a form step"),
)

# What the guard actually stopped (and what it let through but could not attribute), so the report
# says so instead of the run merely not crashing.
_GUARD_LEDGER = {"installed": False, "refusals": [], "unlabelled_clicks": 0}


def guard_ledger() -> dict:
    """The read-only guard's own report section: what it refused, and what it could not attribute."""
    return {"installed": _GUARD_LEDGER["installed"],
            "refusals": list(_GUARD_LEDGER["refusals"]),
            # A click on a control with no readable label is allowed (a stale element reads the
            # same way, and refusing would break probes on a non-write) but it is the one gap in
            # the click half, so it is COUNTED rather than left invisible.
            "unlabelled_clicks": _GUARD_LEDGER["unlabelled_clicks"]}


def normalise_label(text: Optional[str]) -> str:
    """Lowercase, whitespace-collapsed label text for vocabulary matching."""
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def submit_control_reason(label: Optional[str]) -> Optional[str]:
    """What clicking a control with this label would COMMIT, or None if it commits nothing."""
    normalised = normalise_label(label)
    if not normalised:
        return None
    for pattern, consequence in _SUBMIT_LABEL_PATTERNS:
        if re.search(pattern, normalised):
            return consequence
    return None


def element_labels(element) -> list:
    """Every label an element answers to — aria-label, its text, value, title.

    Read defensively: a stale or detached element raises on every one of these, and an unreadable
    element must not crash a probe whose whole job is to describe broken DOM.
    """
    labels = []
    for source in ("aria-label", "value", "title"):
        try:
            labels.append(element.get_attribute(source))
        except Exception:
            continue
    try:
        labels.append(element.text)
    except Exception:
        # Same reason as the attribute loop above: an element that went stale between the find and
        # this read has no text to offer, and the labels already collected still classify it.
        pass
    return [label for label in labels if normalise_label(label)]


def typed_characters(keys) -> str:
    """The printable characters in a send_keys payload — i.e. what a human would have typed.

    Selenium's Keys.* are private-use code points, so Escape and friends contribute nothing here.
    """
    typed = []
    for item in keys:
        if isinstance(item, (list, tuple)):
            typed.append(typed_characters(item))
            continue
        for char in str(item):
            if not (_PRIVATE_USE[0] <= char <= _PRIVATE_USE[1]):
                typed.append(char)
    return "".join(typed)


def script_is_interactive(script: Optional[str]) -> bool:
    """True if this JS could press or fill something, rather than only read/scroll the page."""
    body = normalise_label(script).replace(" ", "")
    return any(token in body for token in
               (".click(", ".submit(", "dispatchevent(", "innerhtml=", ".value=", ".focus("))


def _refuse(action: str, detail: str) -> None:
    _GUARD_LEDGER["refusals"].append({"action": action, "detail": detail})
    raise ReadOnlyViolation(
        f"read-only probe refused to {action}: {detail}. Nothing may be posted to a live LinkedIn "
        "account from this script — a write is a human escalation, not a flag.")


def _guard_element(element, action: str) -> None:
    """Refuse a press on a control whose own label says it commits something."""
    labels = element_labels(element)
    if not labels:
        _GUARD_LEDGER["unlabelled_clicks"] += 1
        return
    for label in labels:
        reason = submit_control_reason(label)
        if reason:
            _refuse(action, f"control labelled {normalise_label(label)!r} would {reason}")


def install_read_only_guard() -> dict:
    """Monkeypatch Selenium so this process cannot type text or press a commit control.

    Installed once, before the browser opens, and never uninstalled. Returns the ledger so a caller
    can report on it.
    """
    if _GUARD_LEDGER["installed"]:
        return guard_ledger()

    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.remote.webdriver import WebDriver
    from selenium.webdriver.remote.webelement import WebElement

    # `submit` and `clear` are deliberately NOT captured: their replacements always refuse, so
    # there is no original left to call.
    element_click, element_send_keys = WebElement.click, WebElement.send_keys
    driver_script = WebDriver.execute_script
    chain_click, chain_send_keys = ActionChains.click, ActionChains.send_keys
    chain_send_to = ActionChains.send_keys_to_element

    def click(self, *args, **kwargs):
        _guard_element(self, "click a control")
        return element_click(self, *args, **kwargs)

    def send_keys(self, *value):
        typed = typed_characters(value)
        if typed:
            _refuse("type text", f"{len(typed)} printable character(s) into the page — every "
                                 "LinkedIn write starts here")
        return element_send_keys(self, *value)

    def submit(self, *args, **kwargs):
        _refuse("submit a form", "WebElement.submit() commits whatever form it is in")

    def clear(self, *args, **kwargs):
        _refuse("clear a field", "clearing an input edits page state the probe only reads")

    def execute_script(self, script=None, *args):
        if script_is_interactive(script):
            elements = [arg for arg in args if isinstance(arg, WebElement)]
            if not elements:
                # An interactive script with no element argument names no target, so there is
                # nothing to check — and an unattributable press is exactly what must not happen.
                _refuse("run interactive JavaScript",
                        "the script presses or fills something but names no element to check")
            for element in elements:
                _guard_element(element, "click a control via JavaScript")
        return driver_script(self, script, *args)

    def chained_click(self, on_element=None):
        if on_element is not None:
            _guard_element(on_element, "click a control via ActionChains")
        return chain_click(self, on_element)

    def chained_send_keys(self, *keys_to_send):
        typed = typed_characters(keys_to_send)
        if typed:
            _refuse("type text", f"{len(typed)} printable character(s) via ActionChains")
        return chain_send_keys(self, *keys_to_send)

    def chained_send_keys_to_element(self, element, *keys_to_send):
        typed = typed_characters(keys_to_send)
        if typed:
            _refuse("type text", f"{len(typed)} printable character(s) via ActionChains")
        return chain_send_to(self, element, *keys_to_send)

    WebElement.click, WebElement.send_keys = click, send_keys
    WebElement.submit, WebElement.clear = submit, clear
    WebDriver.execute_script = execute_script
    ActionChains.click, ActionChains.send_keys = chained_click, chained_send_keys
    ActionChains.send_keys_to_element = chained_send_keys_to_element
    _GUARD_LEDGER["installed"] = True
    return guard_ledger()


# ───────────────────────── the 429 breaker gate (issue #1301) ─────────────────────────
# The probe drives the owner's REAL session through the production cookie/proxy stack, on an
# account with a 429-lockout history that once cost days of engagement. Read-only still spends
# rate budget, so a probe run while the breaker is open is the doom loop's fuel.
#
# The app's own `rate_limit_cooldown_remaining()` fails OPEN (no Redis → 0 seconds) because a
# broken Redis must never stop production work. A probe is not production work: unreadable state
# means the probe cannot prove it is safe to run, and it REFUSES. That is why the read is done
# here against the shared client rather than through that helper.
BREAKER_REFUSAL_EXIT_CODE = 75  # EX_TEMPFAIL — "wait and retry", never "this task failed"
_COOLDOWN_KEY_FALLBACK = "linkedin:429_cooldown"
_PAUSE_KEY_FALLBACK = "linkedin:automation_paused"


def breaker_reading() -> dict:
    """Read the 429 breaker and the manual automation pause, failing CLOSED.

    Returns `{"readable": bool, "open": bool, "wait_seconds": int, "reason": str}`. `readable` is
    False whenever Redis (or the module that owns the keys) could not be consulted at all — the
    caller must treat that as "do not run", not as "not paused".
    """
    reading = {"readable": False, "open": False, "wait_seconds": 0, "reason": ""}
    try:
        from cqc_lem.utilities.linkedin import rate_limit
        client = rate_limit.shared_redis_client()
    except Exception as e:
        reading["reason"] = f"could not load the rate-limit breaker ({type(e).__name__}: {e})"
        return reading
    if client is None:
        reading["reason"] = "Redis is unavailable, so the 429 breaker cannot be read"
        return reading

    # Read the keys the breaker actually uses. `getattr` with a literal default because the probe
    # is piped into whatever image is deployed, which may predate any rename.
    keys = {"429 circuit breaker": getattr(rate_limit, "_COOLDOWN_KEY", _COOLDOWN_KEY_FALLBACK),
            "manual automation pause": getattr(rate_limit, "_PAUSE_KEY", _PAUSE_KEY_FALLBACK)}
    try:
        for label, key in keys.items():
            ttl = client.ttl(key)
            if ttl and ttl > 0:
                reading.update(readable=True, open=True, wait_seconds=int(ttl),
                               reason=f"the {label} is OPEN for another {int(ttl)}s")
                return reading
    except Exception as e:
        reading["reason"] = f"the breaker state could not be read ({type(e).__name__}: {e})"
        return reading

    reading.update(readable=True, reason="the 429 breaker and the automation pause are both clear")
    return reading


class ProbeRefused(RuntimeError):
    """The probe declined to start. Carries the machine-readable refusal for the report."""

    def __init__(self, refusal: dict):
        super().__init__(refusal.get("detail") or refusal.get("reason", "refused"))
        self.refusal = refusal


def open_probe_session(get_current_profile: Callable, user_id: int, require_debug_node: bool,
                       needs_images: bool = False):
    """Open the probe's session, pinned to the watchable Grid node.

    The pin is the default now (#1301): an ad-hoc probe has no business taking one of the eight
    Chrome slots the engagement lanes are sized for, and the ninth node exists for exactly this.
    `require_debug_node` turns "best-effort pin" into "refuse rather than borrow a lane slot",
    which is what an autonomous agent must run with.

    A deployed image that predates `debug_required` cannot make that guarantee, so requiring the
    pin against one is a REFUSAL, not a silent downgrade — the probe is piped into whatever image
    is live, so this is the ordinary case for a few hours after a merge, and "wait for the release"
    is the honest answer.

    `needs_images` (#1778) mirrors production's own `get_current_profile(needs_images=...)` — set
    it whenever this run touches `/groups/*` (or `/messaging/*`), or the probe reproduces exactly
    the empty-`<main>` misread #1778 root-caused rather than grounding the surface it was asked to
    check.
    """
    import inspect

    kwargs = {"user_id": user_id, "session_name": "Live Validation", "debug": True}
    sig_params = inspect.signature(get_current_profile).parameters
    accepts_needs_images = "needs_images" in sig_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    if needs_images and accepts_needs_images:
        kwargs["needs_images"] = True
    supported = "debug_required" in inspect.signature(get_current_profile).parameters
    if require_debug_node:
        if not supported:
            raise ProbeRefused({
                "refused": True, "reason": "debug_node_pin_unsupported", "wait_seconds": 0,
                "detail": "the deployed image predates the debug-node pin (#1301), so this run "
                          "cannot be kept off the production Chrome slots",
                "action": "wait for the release that ships it, then re-run"})
        kwargs["debug_required"] = True

    try:
        driver, _wait, _email, profile = get_current_profile(**kwargs)
    except Exception as e:
        # Matched by NAME so this still works against an image whose selenium_util predates the
        # exception class — the probe is piped into whatever is deployed.
        if type(e).__name__ != "DebugNodeUnavailable":
            raise
        raise ProbeRefused({
            "refused": True, "reason": "debug_node_unavailable", "wait_seconds": 0,
            "detail": str(e),
            "action": "the watchable node is busy or absent; re-run later rather than spending a "
                      "slot the engagement lanes need"}) from e

    return driver, profile, {"debug_node_pin": "required" if require_debug_node else "best-effort",
                             "debug_node_pin_supported": supported}


# The optional captures a copy of this script carries, keyed to the symbol that implements each.
# This file is PIPED IN over stdin (`docker exec -i … python - < scripts/linkedin_live_validation.py`),
# so the code that runs is whichever checkout the shell happened to sit in — and the box's working
# checkout tracks `main`, not the branch under review. Two live #1270 runs came back with no
# `feed_sort.selector_evidence` key at all, which reads as "the capture found nothing" when it
# meant "the script you piped has no capture". A report that names its own captures tells those two
# apart from the JSON alone, which is the same distinction the capture itself exists to make.
_PROBE_CAPABILITY_SYMBOLS = {
    "connect_dialog.page_copy": "page_copy_sections",
    "connect_dialog.top_card_controls": "top_card_controls",
    "connect_dialog.menu_items": "probe_more_menu_items",
    "connect_dialog.restriction": "invite_limit_signal",
    "comment_list.dom_evidence": "comment_list_dom_evidence",
    "comment_list.ladder": "comment_ladder_reading",
    "appreciation_sources.mention_dom": "mention_card_dom_evidence",
    "feed_sort.selector_evidence": "_feed_sort_evidence_scan",
    "group_feed_composer.urn_evidence": "card_urn_evidence",
    "roster_follow.urn_evidence": "roster_card_urn_evidence",
    "roster_follow.activity_locators": "recent_activity_locator_counts",
    "composer.share_box_dom": "share_box_dom_evidence",
    "composer.share_box_activation": "share_box_activation_ladder",
    "composer.drift_verdict": "composer_drift_verdict",
    "occasion_composer.share_box_dom": "share_box_dom_evidence",
    "occasion_composer.share_box_activation": "share_box_activation_ladder",
    "occasion_composer.deep_overlay": "deep_overlay_evidence",
    "occasion_composer.composer_host": "composer_host_evidence",
    "occasion_composer.occasion_word_scan": "_occasion_word_scan",
    "occasion_composer.occasion_screen": "_occasion_screen_evidence",
    "article_editor.cover_controls": "article_cover_evidence",
    "clean_jar": "probe_clean_jar",
}


def probe_script_reading() -> dict:
    """Which optional captures the running copy of this script carries.

    Derived from the running module, never hand-declared, so a stale pipe cannot claim a capture it
    does not have. A capability listed here missing from the report means the PAGE had nothing; a
    capability absent from this list means the SCRIPT had nothing.
    """
    return {"capabilities": sorted(name for name, symbol in _PROBE_CAPABILITY_SYMBOLS.items()
                                   if symbol in globals())}


def emit_refusal(user_id: int, refusal: dict, breaker: dict, guard: dict) -> int:
    """Print a refusal inside the report fences and return the exit code callers key on.

    Fenced like any other report so the weekly cron's parser and an agent read the SAME shape, and
    non-zero so a caller that only checks the exit status never mistakes a refusal for a clean run.
    """
    print(REPORT_JSON_BEGIN)
    print(json.dumps({"user_id": user_id, "probe_script": probe_script_reading(),
                      "refusal": refusal, "breaker": breaker,
                      "read_only_guard": guard}, indent=2))
    print(REPORT_JSON_END)
    print(f"REFUSED: {refusal.get('detail', '')} — {refusal.get('action', '')}", file=sys.stderr)
    return BREAKER_REFUSAL_EXIT_CODE


def breaker_refusal(reading: dict) -> Optional[dict]:
    """The refusal a caller should print and exit on, or None when the probe may run.

    Both refusals mean WAIT, never FAIL: an open breaker clears on its own, and unreadable state
    is a stack problem, not a defect in whatever the probe was going to ground.
    """
    if reading.get("open"):
        return {"refused": True, "reason": "rate_limit_breaker_open",
                "wait_seconds": int(reading.get("wait_seconds") or 0),
                "detail": reading.get("reason", ""),
                "action": "wait for the cooldown to expire and re-run; do not escalate yet"}
    if not reading.get("readable"):
        return {"refused": True, "reason": "rate_limit_breaker_unreadable",
                "wait_seconds": 0,
                "detail": reading.get("reason", ""),
                "action": "the breaker could not be read, so the probe cannot prove it is safe to "
                          "run — treat as blocked and escalate if it persists"}
    return None


# ─────────────────────── surface inventory / probe coverage matrix (#1013) ───────────────────
# Every Selenium touchpoint in app/engagement/* + utilities/linkedin/*, and
# the probe flag that
# grounds it. This is the machine-readable half of docs/sdui-probe-coverage.md — `--surfaces`
# prints it, a unit test asserts every `flag` is a real CLI argument and every `sweep` entry runs
# in the sweep, and another asserts the doc names every surface. A touchpoint with no probe row is
# a surface that can rot silently, which is exactly what this issue exists to end.
#
# `sweep`: runs in the weekly unattended sweep, which means it needs NO caller-supplied target
# (or resolves one itself from the user's own profile / DB) and is read-only enough to run
# unattended. Everything else needs a URL a human picks.
#
# `arg`: the value the flag takes, when it takes one. It rides into the sweep JSON so the drift
# filer can print a reproduce command that actually RUNS — a `--profile-scrape` with no URL after
# it is an argparse error, and an issue whose repro line does not run is an issue nobody reproduces.
SURFACES = (
    {"key": "feed_sort", "surface": "Home feed 'Sort by → Recent' control",
     "code": "engagement.feed._switch_feed_to_recent", "flag": "--feed-sort", "sweep": True},
    {"key": "feed_reactions", "surface": "Feed card walk + reaction controls",
     "code": "linkedin.cards._card_for_textbox / engagement.feed.react_to_post_inline",
     "flag": "--reaction-probe", "sweep": True},
    {"key": "composer", "surface": "Feed share-box composer",
     "code": "engagement.feed.auto_post_to_group (share box) / _post_composer_for_card",
     "flag": "--probe-composer", "sweep": True},
    {"key": "profile_views", "surface": "Profile-views analytics viewer list",
     "code": "engagement.outreach._PROFILE_VIEWER_ROWS_JS", "flag": "--profile-views", "sweep": True},
    {"key": "profile_scrape", "surface": "Profile header scrape (name / headline / degree badge)",
     "code": "scrapper.parse_profile_header + engagement.invites._profile_is_first_degree",
     "flag": "--profile-scrape", "arg": "<profile-url>", "sweep": True},
    {"key": "profile_experiences", "surface": "Profile experience rows (/details/experience/)",
     "code": "scrapper.parse_profile_experiences", "flag": "--profile-experiences",
     "arg": "<profile-url>", "sweep": True},
    {"key": "profile_audit_fields",
     "surface": "Own-profile audit fields (headline / About / Featured / banner / custom URL)",
     "code": "scrapper.parse_profile_header(is_main_user=True)",
     "flag": "--profile-audit-fields", "sweep": True},
    {"key": "connect_dialog",
     "surface": "Connect invite entry points (top-card Connect / More menu / custom-invite anchor)",
     "code": "engagement.invites._open_connect_invite_dialog", "flag": "--connect-dialog",
     "arg": "<profile-url>", "sweep": True,
     "resolver": "_resolve_connect_dialog_target (engagement_targets, connected/pending first, "
                 "then any active roster target)"},
    {"key": "catchup_cards", "surface": "Catch-up moment cards",
     "code": "engagement.outreach._CATCHUP_CARD_LOCATORS + "
             "_CATCHUP_SUGGESTED_TEXT_LOCATORS/_CATCHUP_MESSAGE_TRIGGER_LOCATORS (#1774)",
     "flag": "--catchup-cards", "sweep": True},
    {"key": "group_composer", "surface": "Group share box / post editor",
     "code": "engagement.feed.auto_post_to_group", "flag": "--group-composer",
     "arg": "<group-id>", "sweep": True,
     "resolver": "_resolve_group_target (user_groups, enabled)"},
    {"key": "occasion_composer",
     "surface": "Share box → More → Celebrate an occasion → occasion type",
     "code": "linkedin.share_composer.publish_occasion_natively / "
             "engagement.posting.auto_publish_occasion_post",
     "flag": "--occasion-composer", "arg": "[archetype]", "sweep": True},
    {"key": "group_membership", "surface": "Groups directory + a group page's membership controls",
     "code": "engagement.feed._enumerate_joined_groups / auto_comment_in_groups",
     "flag": "--group-membership", "sweep": True},
    {"key": "group_feed_composer", "surface": "Group feed post card → Comment → inline composer",
     "code": "engagement.feed._post_composer_for_card / _single_post_scope / auto_comment_in_groups",
     "flag": "--group-feed-composer", "sweep": True},
    {"key": "home_feed_composer", "surface": "Home feed post card → Comment → inline composer",
     "code": "engagement.feed._post_composer_for_card / _single_post_scope",
     "flag": "--home-feed-composer", "sweep": True},
    {"key": "company_invite", "surface": "Company-page invite modal (credits / invitees / Invite)",
     "code": "company_page_inviter.automate_invitations", "flag": "--company-invite",
     "sweep": True},
    {"key": "sent_invites", "surface": "Invitation manager → Sent (withdraw controls)",
     "code": "stale_invites.read_pending_invites", "flag": "--sent-invites", "sweep": True},
    {"key": "roster_follow", "surface": "Roster target's activity page Follow control",
     "code": "engagement.feed._resolve_follow_control", "flag": "--roster-follow",
     "arg": "<profile-url>", "sweep": True,
     "resolver": "_resolve_roster_target (engagement_targets, active)"},
    {"key": "roster_connect", "surface": "Roster target's activity page connection state",
     "code": "engagement.feed._resolve_connect_state", "flag": "--roster-connect",
     "arg": "<profile-url>", "sweep": True,
     "resolver": "_resolve_roster_target (engagement_targets, active)"},
    {"key": "appreciation_sources", "surface": "Recommendations received + mentions feed",
     "code": "engagement.outreach._recommendation_reading / _mention_cards",
     "flag": "--appreciation-sources", "sweep": True},
    {"key": "article_editor", "surface": "Newsletter/article editor publish steps",
     "code": "article_editor.find_article_editor_elements", "flag": "--article-editor-url",
     "arg": "<editor-url>", "sweep": True},
    {"key": "newsletter_page", "surface": "Newsletter page (subscriber label + edition list)",
     "code": "engagement.newsletter._read_newsletter_subscriber_count", "flag": "--newsletter-url",
     "arg": "<newsletter-url>", "sweep": True,
     "resolver": "_resolve_newsletter_page_target (newsletter_settings.newsletter_url)"},
    {"key": "newsletter_edition", "surface": "Published newsletter edition (article body)",
     "code": "n/a — editorial exemplar evidence for docs/content-quality-audits/newsletter.md",
     "flag": "--newsletter-edition", "arg": "<edition-url>", "sweep": True,
     "resolver": "_resolve_newsletter_edition_target (newsletter_editions, freshest published)"},
    {"key": "post_stats", "surface": "Own post detail + analytics counts",
     "code": "engagement.posting.auto_scrape_post_stats / cards._post_social_counts",
     "flag": "--post-url", "arg": "<post-url>",
     "sweep": True, "resolver": "_resolve_own_post_target (posts, freshest published)"},
    {"key": "document_render", "surface": "Published post media render (document vs image)",
     "code": "engagement.posting (media anchors)", "flag": "--post-url", "arg": "<post-url>",
     "sweep": True, "resolver": "_resolve_own_post_target (posts, freshest published)"},
    {"key": "commenter_read", "surface": "Comment card author identity (name / URL / degree)",
     "code": "composer.comment_author_identity → posting._reply_to_comments_on_open_post "
             "(upsert_engager) / outreach._harvest_post_commenters",
     "flag": "--commenter-read", "arg": "<post-url>", "sweep": True},
    {"key": "comment_outcome", "surface": "Comment thread + sort (demotion read)",
     "code": "engagement.posting._switch_comment_sort / composer._comment_items",
     "flag": "--comment-outcome-url", "arg": "<post-url>", "sweep": True,
     "resolver": "_resolve_own_post_target (posts, freshest published)"},
    {"key": "message_thread", "surface": "Message-thread resolution ladder",
     "code": "message_thread.open_message_thread", "flag": "--dm-thread-url",
     "arg": "<profile-url>", "sweep": True,
     "resolver": "_resolve_message_thread_target (dm_followups, most recent)"},
    {"key": "permalink_comment", "surface": "Post permalink card → Comment → composer",
     "code": "engagement.feed._permalink_post_card / _post_composer_for_card",
     "flag": "--permalink-comment", "arg": "<post-url>", "sweep": True,
     "resolver": "_resolve_own_post_target (posts, freshest published)"},
)

# The sweep runs these in ONE Chrome session, cheapest/safest first so a session that dies part-way
# still grounds the surfaces most likely to have rotted.
SWEEP_ORDER = tuple(s["key"] for s in SURFACES if s["sweep"])

# Whole-line labels worth echoing back with their neighbours. The analytics page renders each
# label and its value in separate elements, so seeing the neighbouring lines is what tells us
# whether the layout is still value-first ("72 / Impressions") or label-first ("Reposts / 0")
# — i.e. whether _stacked_counts still matches reality.
_LABELS = frozenset({"reactions", "comments", "reposts", "shares", "saves", "impressions"})

# A media container's identity lives in its data-testid / class / aria-label. Documents and
# image shares are DIFFERENT feed objects, so the token that appears here is the answer to "did
# this publish as a native document?".
_DOC_TOKENS = ("document",)
_IMAGE_TOKENS = ("image", "carousel")
_MEDIA_TOKENS = _DOC_TOKENS + _IMAGE_TOKENS

# Collect the media-bearing nodes under <main> without asserting any selector we have not seen
# live: match on the tokens above across the attributes SDUI actually keys off.
_MEDIA_JS = """
const out = [];
const root = document.querySelector('main') || document.body;
for (const el of root.querySelectorAll('[data-testid],[class],[aria-label]')) {
  const attrs = {
    tag: el.tagName.toLowerCase(),
    testid: el.getAttribute('data-testid') || '',
    cls: el.getAttribute('class') || '',
    aria: el.getAttribute('aria-label') || '',
  };
  const blob = (attrs.testid + ' ' + attrs.cls + ' ' + attrs.aria).toLowerCase();
  if (arguments[0].some(t => blob.includes(t))) { out.push(attrs); }
  if (out.length >= 40) { break; }
}
return out;
"""


def label_lines(text: Optional[str]) -> list[str]:
    """Every recognized count label with its neighbouring lines, as 'prev | line | next'.

    This is the drift check: the parser pairs a label with an adjacent bare count, so the raw
    neighbourhood is exactly what a reviewer needs to see when a signal comes back 0.
    """
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    out = []
    for i, line in enumerate(lines):
        if line.lower().rstrip(":") in _LABELS:
            prev = lines[i - 1] if i else ""
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            out.append(f"{prev} | {line} | {nxt}")
    return out


def signal_sources(detail: dict, analytics: dict) -> dict:
    """Per signal, which page actually yielded a non-zero value.

    'none' is a real finding, not a failure: it means that signal is not scrapeable from either
    page for this post (or the post genuinely has none of it — the raw lines disambiguate).
    """
    out = {}
    for signal in SIGNALS:
        detail_value = int(detail.get(signal) or 0)
        analytics_value = int(analytics.get(signal) or 0)
        if detail_value and analytics_value:
            source = "both"
        elif detail_value:
            source = "detail"
        elif analytics_value:
            source = "analytics"
        else:
            source = "none"
        out[signal] = {"detail": detail_value, "analytics": analytics_value,
                       "source": source, "value": max(detail_value, analytics_value)}
    return out


def classify_media_anchor(anchor: dict) -> str:
    """'document' / 'image' / 'unknown' for one captured media node."""
    blob = " ".join(str(v) for v in anchor.values()).lower()
    if any(token in blob for token in _DOC_TOKENS):
        return "document"
    if any(token in blob for token in _IMAGE_TOKENS):
        return "image"
    return "unknown"


def media_verdict(anchors: Optional[list[dict]]) -> str:
    """Overall render kind. A document post also carries image nodes (the rendered page
    thumbnails), so a single document token decides it; only the absence of one makes it an
    image share.
    """
    kinds = {classify_media_anchor(a) for a in anchors or []}
    if "document" in kinds:
        return "document"
    if "image" in kinds:
        return "image"
    return "unknown"


def find_document_affordance(labels: Optional[list[Optional[str]]]) -> Optional[str]:
    """The composer control that starts a document upload, by its visible/aria label."""
    for label in labels or []:
        if "document" in (label or "").lower():
            return label
    return None


def _social_counts(container) -> dict:
    # Imported lazily: the probe must exercise the SAME parser the scraper ships (#387), but
    # importing the Celery module at load time would drag the whole task graph into the tests.
    from cqc_lem.utilities.linkedin.cards import _post_social_counts
    return _post_social_counts(container)


def _activity_urn(driver, post_url: str) -> Optional[str]:
    from cqc_lem.utilities.linkedin.poster import object_urn_from_post_url
    current = getattr(driver, "current_url", None)
    return (object_urn_from_post_url(current if isinstance(current, str) else "")
            or object_urn_from_post_url(post_url or ""))


def _read_main(driver, counts_fn) -> tuple:
    try:
        container = driver.find_element(By.TAG_NAME, "main")
    except Exception:
        return "", {}
    try:
        text = container.text or ""
    except Exception:
        text = ""
    return text, counts_fn(container)


def post_stats_state(reading: Optional[dict]) -> str:
    """Three-state grade for one stats read. The label LINES are the page-native cross-check: a
    signal the parser scored zero while the page renders its label is the parser reading a layout
    it no longer matches — drift. Neither counts nor labels means the page never rendered.
    """
    reading = dict(reading or {})
    signals = (reading.get("signals") or {}).values()
    lines = (reading.get("detail_lines") or []) + (reading.get("analytics_lines") or [])
    if any((s or {}).get("value") for s in signals):
        return STATE_OK
    if lines:
        return STATE_DRIFT
    return STATE_UNKNOWN


def post_stats_verdict(reading: Optional[dict]) -> str:
    state = post_stats_state(reading)
    if state == STATE_OK:
        return "counts read"
    if state == STATE_DRIFT:
        return ("the page renders count labels but the parser scored every signal 0 — layout drift; "
                "rewrite _post_social_counts from `detail_lines` / `analytics_lines`")
    return "no counts and no count labels — the post/analytics page did not render; re-run"


def probe_post_stats(driver, post_url: str, counts_fn=_social_counts, sleep=time.sleep) -> dict:
    """B2: read the counts off the post detail page, then off the author's analytics page."""
    driver.get(post_url)
    sleep(5)
    detail_text, detail_counts = _read_main(driver, counts_fn)

    urn = _activity_urn(driver, post_url)
    analytics_text, analytics_counts = "", {}
    if urn:
        driver.get(ANALYTICS_URL.format(urn=urn))
        sleep(5)
        analytics_text, analytics_counts = _read_main(driver, counts_fn)

    reading = {"post_url": post_url, "activity_urn": urn,
               "signals": signal_sources(detail_counts, analytics_counts),
               "detail_lines": label_lines(detail_text),
               "analytics_lines": label_lines(analytics_text)}
    return graded(reading, post_stats_state(reading), post_stats_verdict(reading))


def probe_document_render(driver, post_url: str, sleep=time.sleep) -> dict:
    """C1: capture the media anchors a published post renders, so 'native document vs
    multi-image share' stops being an assumption.
    """
    driver.get(post_url)
    sleep(5)
    try:
        anchors = driver.execute_script(_MEDIA_JS, list(_MEDIA_TOKENS)) or []
    except Exception as e:
        return {"post_url": post_url, "verdict": "unknown", "state": STATE_UNKNOWN,
                "error": str(e), "anchors": []}
    verdict = media_verdict(anchors)
    # `verdict` stays the MEDIA KIND here (document/image/unknown) — callers and tests read it as
    # that. The three-state grade rides alongside: a post whose media nodes carry no recognizable
    # token is a render this probe cannot classify, never a proven drift.
    return {"post_url": post_url, "verdict": verdict,
            "state": STATE_OK if verdict != "unknown" else STATE_UNKNOWN,
            "anchors": [dict(a, kind=classify_media_anchor(a)) for a in anchors]}


def _share_box_chains() -> tuple:
    """The share-box trigger chain from the running image when it exists, otherwise a carried copy.

    The probe is piped into the DEPLOYED image, so a pre-merge pass cannot import a chain that has
    not shipped yet. Carrying a copy here is the same posture as `feed_sort_chains` (#817) and
    `_recommendation_reading` (#1007): the running image wins when it has one, and the reading names
    the source so a pre-merge pass is never mistaken for a deployed one. A copy that drifts from
    `engagement.feed._GROUP_SHARE_BOX_LOCATORS` grounds a chain nothing ships.
    """
    try:
        from cqc_lem.app.engagement.feed import _GROUP_SHARE_BOX_LOCATORS
        return list(_GROUP_SHARE_BOX_LOCATORS), "image"
    except Exception:
        return _CARRIED_GROUP_SHARE_BOX_LOCATORS, "script"


def composer_drift_verdict(reading: dict) -> str:
    """Which fix a share-box press that opened no container needs, in the page's own terms.

    Three different findings used to share one sentence ("re-ground the container from
    `deep_overlay`"), and only one of them was ever that. They are told apart by evidence the
    reading already carries: a composer the deep read FOUND somewhere the shipped container CSS
    does not key on, a press that opened nothing the shipped click makes but another rung does,
    and a press that opens nothing at all.
    """
    overlay = reading.get("deep_overlay") or {}
    frames = overlay.get("frame_overlays") or []
    shadow = overlay.get("shadow_overlays") or []
    opened_by = (reading.get("share_box_activation") or {}).get("opened_by")
    if frames:
        return ("the composer mounted inside a same-origin IFRAME — re-ground the container to "
                f"switch into {frames[0].get('src')!r} before looking for it; a document-level "
                "query cannot reach another document at all")
    if shadow:
        return ("the composer mounted in a shadow root the container CSS does not key on — "
                f"re-ground it from `deep_overlay.shadow_overlays` (host {shadow[0].get('host')})")
    if overlay.get("visible_textboxes") and not overlay.get("visible_aria_modals") \
            and not overlay.get("visible_dialogs"):
        return ("the composer's EDITOR is on screen with no dialog and no `aria-modal` around it "
                f"(url {reading.get('url_after_open')!r}) — this is the full-page compose ROUTE, "
                "so the container has to be named by what it contains, not by a role")
    if overlay.get("visible_textboxes") or overlay.get("visible_aria_modals") \
            or overlay.get("visible_dialogs"):
        return ("a composer-shaped surface is open but the container CSS does not match it — "
                "re-ground `COMPOSER_CONTAINER_CSS` from `deep_overlay.containers`")
    if opened_by:
        return (f"the shipped click opens nothing and {opened_by!r} does — the trigger is fine and "
                "the way production presses it is not; re-ground the press, not the locator")
    return ("the share-box control was clicked and NO composer container resolved — re-ground the "
            "trigger from `share_box_dom`; the control labels this probe reports are the "
            "composer's own, never the feed's")


def probe_composer(driver, sleep=time.sleep) -> dict:
    """Open the feed composer, capture its attach-control labels (the document-upload anchors
    LEM has never needed, because documents publish through the API), then close it.

    Every label reported here comes from the COMPOSER's own container. It used to fall back to a
    page-wide `<button>` scan when the container lookup missed, which is how this probe graded `ok`
    against a composer that never opened — it was describing the feed's 84 controls (#1621). A run
    that resolves no container is drift now, and says so.

    The drift evidence is read BEFORE the Escape (#2066). It used to be read after, so the
    `deep_overlay` the verdict told the next agent to re-ground the container from was describing
    a composer this probe had already dismissed — every run of that shape reported an empty
    overlay no matter where the composer had mounted.
    """
    from selenium.webdriver import ActionChains
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.selenium_util import click_first

    def close_composer():
        try:
            ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        except Exception:
            # Closing the composer is courtesy only — the driver is quit right after in main(),
            # and a failed Escape must not mask the anchors this probe exists to report.
            pass

    wait = WebDriverWait(driver, 10)
    driver.get(FEED_URL)
    sleep(5)
    # Same locator chain auto_post_to_group uses for the share box — one composer, one map.
    share_box_locators, chain_source = _share_box_chains()
    # Read BEFORE the click, and independent of the shipped chain: once the composer is over the
    # feed the "Start a post" nest this re-grounds the trigger from is gone.
    share_box_dom = share_box_dom_evidence(driver)
    opened = click_first(driver, wait, share_box_locators, "Composer share box",
                         required=False, warn_on_miss=False)
    if opened is None:
        # A share box that did not resolve is only DRIFT if the feed itself rendered — otherwise
        # this run was signed out or redirected and grounds nothing.
        reading = {"opened": False, "controls": [], "document_affordance": None,
                   "page_text": page_text_sample(driver),
                   "visible_controls": visible_button_labels(driver),
                   "share_box_dom": share_box_dom,
                   "chain_source": chain_source}
        if reading["page_text"]:
            return graded(reading, STATE_DRIFT,
                          "the feed rendered but no share-box control resolved — re-ground the "
                          "'Start a post' locator from `visible_controls`")
        return graded(reading, STATE_UNKNOWN,
                      "the feed did not render at all (signed out, redirected, or the read raced "
                      "the load) — this reading grounds nothing; re-run it")
    sleep(3)

    dialog, container_source = _composer_container(driver)
    controls = composer_affordance_labels(dialog) if dialog is not None else []
    reading = {"opened": True, "container_present": dialog is not None,
               "container_source": container_source, "controls": controls,
               "document_affordance": find_document_affordance(controls),
               "chain_source": chain_source}
    if dialog is None:
        # The trigger was pressed and no composer container resolved anywhere — shadow roots and
        # same-origin iframes included. Two findings wear this one miss, and they need different
        # fixes: the composer opened where this reader does not key on (re-ground the container),
        # or the press never opened one (re-ground the trigger, or the way it is pressed). All of
        # it is read while the composer is still up.
        reading["deep_overlay"] = deep_overlay_evidence(driver)
        reading["page_controls"] = visible_button_labels(driver)
        reading["url_after_open"] = getattr(driver, "current_url", "")
        reading["modal_containers"] = _modal_container_evidence(driver)
        reading["share_box_dom"] = share_box_dom
        close_composer()
        # And WHICH press opens it, when the shipped one did not — the ladder presses the same
        # trigger one way at a time and stops at the first rung that mounts a container. From a
        # RELOADED feed: the full-page route does not answer Escape (it is a navigation, not a
        # modal), so the ladder would otherwise grade the composer this probe already opened as
        # `wait_longer` and name no rung at all — the same defect the visible-only counters just
        # fixed, arriving by the other road.
        try:
            driver.get(FEED_URL)
            sleep(5)
        except Exception:
            # A driver that cannot navigate cannot run the ladder either; the rungs below report
            # "no element to press" and the evidence above is already captured.
            pass
        reading["share_box_activation"] = share_box_activation_ladder(driver, sleep=sleep)
        close_composer()
        return graded(reading, STATE_DRIFT, composer_drift_verdict(reading))
    close_composer()
    if not controls:
        return graded(reading, STATE_DRIFT,
                      "the composer opened but carries no readable control labels — its dialog "
                      "anchors have rotated")
    return graded(reading, STATE_OK, f"composer opened with {len(controls)} control(s)")


def comment_outcome_verdict(reading: Optional[dict]) -> str:
    """What one comment-outcome read proves about the 'Most relevant' demotion signal.

    'visible' / 'demoted' are the two real answers. Everything else is 'ambiguous', which is what
    the sweep persists as NULL — the point of this probe is to find out how often that happens
    BEFORE the demotion rate is trusted to hold a user's commenting.
    """
    reading = dict(reading or {})
    if not reading.get("sort_control_found"):
        return "ambiguous: no sort control"
    if reading.get("found_most_relevant"):
        return "visible"
    if not reading.get("switched_to_recent"):
        return "ambiguous: could not switch sort"
    if reading.get("found_most_recent"):
        return "demoted"
    return "ambiguous: comment not found in either sort"


def comment_outcome_state(reading: Optional[dict]) -> str:
    """Three-state grade for one comment-outcome read. The rendered comment count is the
    page-native cross-check: a thread that rendered comments but yielded no sort control (or none
    of our own) is a reader that has lost the surface, while a thread that rendered NOTHING never
    grounded anything.
    """
    reading = dict(reading or {})
    rendered = int(reading.get("rendered_comments") or 0)
    if not rendered:
        return STATE_UNKNOWN
    if not reading.get("sort_control_found"):
        return STATE_DRIFT
    return STATE_OK


# Bounded on purpose — this ships as an event and a handful of rows is enough to rewrite a locator.
_COMMENT_DOM_SCAN_CAP = 10

# What a comment CARD looks like without naming any of the anchors under suspicion: an element that
# carries a profile link and a paragraph's worth of its own text. Both current readers key off the
# comment list (`_comment_items` on `[data-testid*='commentList']`, `_comment_items_from_thread`
# walking up from `button[aria-label='Reply']`), so neither can be used to find the thing they have
# both stopped finding.
_COMMENT_LIST_DOM_SCAN_JS = r"""
const CAP = arguments[0];
const own = (el) => {
  let s = '';
  for (const n of el.childNodes) if (n.nodeType === 3) s += n.textContent;
  return s.trim();
};
const describe = (el) => ({
  tag: el.tagName.toLowerCase(),
  testid: el.getAttribute('data-testid') || '',
  role: el.getAttribute('role') || '',
  aria: (el.getAttribute('aria-label') || '').slice(0, 60),
});
const out = {locator_hits: {}, testids: [], action_labels: [], candidates: []};

// What the shipped locators see right now.
const probes = {
  "commentList container": "[data-testid*='commentList']",
  "expandable-text-box (any)": "[data-testid='expandable-text-box']",
  "commentList + expandable-text-box": "[data-testid*='commentList'] [data-testid='expandable-text-box']",
  "button[aria-label='Reply'] (exact)": "button[aria-label='Reply']",
  "button[aria-label^='Reply'] (prefix)": "button[aria-label^='Reply']",
  "profile links in main": "main a[href*='/in/']",
};
for (const [name, sel] of Object.entries(probes)) {
  try { out.locator_hits[name] = document.querySelectorAll(sel).length; }
  catch (e) { out.locator_hits[name] = 'selector error'; }
}

// Every data-testid the page renders, with counts — the vocabulary a new locator is written from.
const tally = {};
for (const el of document.querySelectorAll('main [data-testid]')) {
  const id = el.getAttribute('data-testid');
  tally[id] = (tally[id] || 0) + 1;
}
out.testids = Object.entries(tally).sort((a, b) => b[1] - a[1])
  .slice(0, 40).map(([id, n]) => id + ' x' + n);

// The action controls on a comment, whatever they are called now.
const seen = new Set();
for (const el of document.querySelectorAll('main button, main [role="button"]')) {
  const label = (el.getAttribute('aria-label') || own(el) || '').trim();
  if (!label || label.length > 60) continue;
  if (!/repl|react|like|comment|more|load/i.test(label)) continue;
  if (seen.has(label)) continue;
  seen.add(label);
  if (seen.size > 25) break;
}
out.action_labels = [...seen];

// The comment CONTAINER, anchored on the one control the page still renders per comment. Walking
// up from the reply control is how `_comment_items_from_thread` already works, so this describes
// exactly the levels a rewritten locator has to choose between: for each ancestor, whether it holds
// the author link and how much text it carries.
const replies = document.querySelectorAll("main button[aria-label^='Reply'], main [role='button'][aria-label^='Reply']");
for (const rb of replies) {
  if (out.candidates.length >= CAP) break;
  const chain = [];
  let up = rb.parentElement;
  for (let d = 0; up && d < 8; d++, up = up.parentElement) {
    const links = up.querySelectorAll("a[href*='/in/']");
    chain.push({
      depth: d,
      ...describe(up),
      cls: (up.getAttribute('class') || '').slice(0, 80),
      profile_links: links.length,
      inner_len: (up.innerText || '').trim().length,
      own_len: own(up).length,
    });
  }
  out.candidates.push({
    reply_label: (rb.getAttribute('aria-label') || '').slice(0, 80),
    chain: chain,
  });
}

// Where the comment BODY text actually lives: the deepest element carrying a run of its own text,
// under the smallest ancestor of a reply control that holds a profile link.
out.body_hosts = [];
for (const rb of replies) {
  if (out.body_hosts.length >= 4) break;
  let box = rb.parentElement;
  for (let d = 0; box && d < 8; d++, box = box.parentElement) {
    if (box.querySelector("a[href*='/in/']")) break;
  }
  if (!box) continue;
  let best = null;
  for (const el of box.querySelectorAll('*')) {
    const len = own(el).length;
    if (len >= 15 && (!best || len > own(best).length)) best = el;
  }
  if (!best) continue;
  const chain = [];
  let up = best;
  for (let d = 0; up && d < 4; d++, up = up.parentElement) {
    chain.push({...describe(up), cls: (up.getAttribute('class') || '').slice(0, 80)});
  }
  out.body_hosts.push({excerpt: own(best).slice(0, 100), chain: chain});
}
return out;
"""


# Carried copy of the #2020 anchor ladder, so it can be graded on a live page BEFORE it ships.
# Same posture as `_CARRIED_COMMENT_AUTHOR_ANCHORS_JS`: the probe is piped into the DEPLOYED image,
# which cannot import a reader that is still on a branch. `TestCommentLadderCopy` fails the build if
# this drifts from the shipped one.
_CARRIED_COMMENT_LADDER = (
    ("reply_prefix", "main button[aria-label^='Reply'], main [role='button'][aria-label^='Reply'], "
                     "button[aria-label^='Reply'], [role='button'][aria-label^='Reply']"),
    ("reply_exact", "button[aria-label='Reply'], [role='button'][aria-label='Reply']"),
    ("commentlist_testid", "[data-testid*='commentList'] [data-testid='expandable-text-box']"),
    ("article", "main article"),
)

_CARRIED_COMMENT_FROM_ANCHOR_JS = (
    "let el=arguments[0].parentElement,d=0;"
    "while(el&&d<10){"
    " if(el.querySelector&&el.querySelector(\"a[href*='/in/']\")){"
    "   const post=[...el.querySelectorAll('button')].some("
    "     b=>/GIF|Repost|Emoji Picker/.test(b.getAttribute('aria-label')||''));"
    "   if(!post) return el;"
    " }"
    " el=el.parentElement;d++;}"
    "return null;")

_CARRIED_COMMENT_AUTHOR_JS = (
    "const c=arguments[0];"
    "const own=(el)=>{let s='';for(const n of el.childNodes) if(n.nodeType===3) s+=n.textContent;"
    "                 return s.trim();};"
    "let body=null,bestLen=0;"
    "for(const el of c.querySelectorAll('*')){const len=own(el).length;"
    " if(len>bestLen){body=el;bestLen=len;}}"
    "let fallback='';"
    "for(const a of c.querySelectorAll(\"a[href*='/in/']\")){"
    "  if(a.closest(\"[data-testid='expandable-text-box']\")) continue;"
    "  if(body&&body.contains(a)&&body!==a) continue;"
    "  const href=(a.href||'').split('?')[0];"
    "  if(((a.innerText||a.textContent||'')+'').trim()) return href;"
    "  if(!fallback) fallback=href;"
    "}return fallback;")


def comment_ladder_reading(driver) -> dict:
    """What the #2020 ladder resolves on THIS page, rung by rung.

    Reports every rung rather than stopping at the first that answers, because the point of the
    ladder is knowing which strategies are alive — a rung that has gone quiet is the early warning
    that the shipped order needs revisiting, weeks before the day none of them answer.
    """
    out = {"rungs": [], "winning_rung": "", "authors": []}
    for name, selector in _CARRIED_COMMENT_LADDER:
        row = {"rung": name, "anchors": 0, "containers": 0}
        try:
            anchors = driver.find_elements("css selector", selector)
        except Exception as e:  # noqa: BLE001 - a diagnostic never breaks its host run
            row["error"] = f"{type(e).__name__}: {e}"
            out["rungs"].append(row)
            continue
        row["anchors"] = len(anchors)
        seen = []
        for a in anchors:
            try:
                cont = driver.execute_script(_CARRIED_COMMENT_FROM_ANCHOR_JS, a)
            except Exception:
                continue
            if cont is not None and not any(cont == s for s in seen):
                seen.append(cont)
        row["containers"] = len(seen)
        out["rungs"].append(row)
        if seen and not out["winning_rung"]:
            out["winning_rung"] = name
            for cont in seen[:10]:
                try:
                    out["authors"].append(driver.execute_script(_CARRIED_COMMENT_AUTHOR_JS, cont))
                except Exception:
                    out["authors"].append({"href": "", "body": ""})
    return out


def comment_list_dom_evidence(driver) -> dict:
    """A bounded description of what the post page renders where the comment readers look (#2020).

    Written because the readers went blind and there was nothing to rewrite them FROM: on
    2026-09-10 a post whose own analytics page reported 4 comments returned zero items from BOTH
    `_comment_items` and `_comment_items_from_thread`, with images on and the thread loaded.

    Deliberately anchored on neither of them. A scan that looks for comments via the comment list
    can only report that the comment list is missing, which is the thing already known — so this
    finds "an element carrying a profile link and a paragraph of its own text" and describes what it
    is nested in. Same posture as the sort-control scan (#1117/#1270): read-only, bounded, and it
    swallows its own failure so a diagnostic can never cost the reading it rode in on.
    """
    try:
        return driver.execute_script(_COMMENT_LIST_DOM_SCAN_JS, _COMMENT_DOM_SCAN_CAP) or {}
    except Exception as e:  # noqa: BLE001 - a diagnostic must never break the run it rode in on
        return {"error": f"{type(e).__name__}: {e}"}


def probe_comment_outcome(driver, post_url: str, our_slug: str, comment_text: str = "",
                          sleep=time.sleep) -> dict:
    """D4 (#628): on a post the user has ALREADY commented on, report what the outcome reader sees
    under each comment sort — so the demotion signal is grounded live before anything relies on it.

    Read-only: it navigates, scrolls, expands and flips the sort control. It posts nothing.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.app.engagement.posting import (
        _SORT_MOST_RECENT,
        _comment_like_count,
        _comment_sort_label,
        _find_our_comment,
        _load_comment_thread,
        _post_author_href,
        _switch_comment_sort,
        _thread_replies,
    )
    from cqc_lem.utilities.linkedin.composer import _comment_items

    wait = WebDriverWait(driver, 10)
    driver.get(post_url)
    sleep(5)
    _load_comment_thread(driver)

    items = _comment_items(driver)
    # SILENT: the probe's product is this report, so a miss here must not write
    # `Selector miss: Comment sort control` into production's error tracking. Four grounding runs on
    # 2026-08-14 did exactly that (#1117) — a diagnostic that files defects is a diagnostic nobody
    # can run. Tolerated positionally for an image that predates the keyword.
    try:
        sort_label = _comment_sort_label(driver, wait, warn_on_miss=False)
    except TypeError:
        sort_label = _comment_sort_label(driver, wait)
    reading = {"post_url": post_url, "our_slug": our_slug,
               "rendered_comments": len(items),
               "authors": [a for (_tb, _c, a) in items][:20],
               "sort_label": sort_label}
    reading["sort_control_found"] = bool(reading["sort_label"])
    ours = _find_our_comment(items, our_slug, comment_text)
    reading["found_most_relevant"] = ours is not None and reading["sort_label"] == "most relevant"

    if ours is None and reading["sort_label"] == "most relevant":
        reading["switched_to_recent"] = _switch_comment_sort(driver, wait, _SORT_MOST_RECENT)
        if reading["switched_to_recent"]:
            _load_comment_thread(driver)
            items = _comment_items(driver)
            ours = _find_our_comment(items, our_slug, comment_text)
        reading["found_most_recent"] = ours is not None
    else:
        reading["switched_to_recent"] = False
        reading["found_most_recent"] = None

    if ours is not None:
        replies = _thread_replies(driver, ours, items)
        reading["like_count"] = _comment_like_count(driver, ours)
        reading["reply_authors"] = [a for (_c, a) in replies][:20]
        reading["post_author_href"] = _post_author_href(driver)
    # Capture candidate elements whenever the thread rendered but the sort control did not, so a
    # manual run can paste the actual DOM evidence back into the issue.
    if not reading["sort_control_found"] and items:
        from cqc_lem.app.engagement.posting import _diagnose_sort_control_miss
        reading["sort_control_candidates"] = _diagnose_sort_control_miss(driver)
    # The reason this probe exists after #2020: a walk that read nothing has to say what the page
    # rendered instead, or the next locator is a guess. Only on the empty case — on a healthy thread
    # the reading above already IS the evidence.
    if not items:
        reading["dom_evidence"] = comment_list_dom_evidence(driver)
        # And what the #2020 ladder WOULD resolve here — the half that says whether a fix works,
        # rather than only why the old reader failed.
        reading["comment_ladder"] = comment_ladder_reading(driver)
    return graded(reading, comment_outcome_state(reading), comment_outcome_verdict(reading))


# Carried copy of `composer._COMMENT_AUTHOR_ANCHORS_JS` for images that predate #1091.
# `TestCommentAuthorChainCopy` fails the build if this drifts from the shipped reader.
_CARRIED_COMMENT_AUTHOR_ANCHORS_JS = (
    "const c=arguments[0],out=[];"
    "for(const a of c.querySelectorAll(\"a[href*='/in/']\")){"
    "  if(a.closest(\"[data-testid='expandable-text-box']\")) continue;"
    "  out.push({href:(a.href||'').split('?')[0],"
    "            text:((a.innerText||a.textContent||'')+'').trim(),"
    "            aria:(a.getAttribute('aria-label')||'').trim()});"
    "}return out;")


def _comment_author_reader() -> tuple:
    """`(reader, source)` for a comment card's author — the running image's when it has one.

    Same posture as `_share_box_chains`: the probe is piped into the DEPLOYED image, so a pre-merge
    pass cannot import the reader it is grounding. The carried copy exists precisely so #1091 can be
    grounded BEFORE its fix ships, and the reading names which one answered.
    """
    try:
        from cqc_lem.utilities.linkedin.composer import comment_author_identity
        return comment_author_identity, "image"
    except Exception:
        from cqc_lem.utilities.linkedin.helper import clean_person_name, connection_degree

        def carried(driver, container):
            try:
                anchors = driver.execute_script(_CARRIED_COMMENT_AUTHOR_ANCHORS_JS, container) or []
            except Exception:
                anchors = []
            fallback_href = ""
            for anchor in anchors:
                if not isinstance(anchor, dict):
                    continue
                href = str(anchor.get("href") or "")
                raw = str(anchor.get("text") or "") or str(anchor.get("aria") or "")
                fallback_href = fallback_href or href
                name = clean_person_name(raw)
                if name:
                    return (name, href or fallback_href, connection_degree(raw))
            return ("", fallback_href, None)

        return carried, "script"


def commenter_read_verdict(reading: Optional[dict]) -> str:
    """What a commenter read proves about reciprocity capture (`post_engagers`, #1091)."""
    reading = dict(reading or {})
    if not int(reading.get("posts_read") or 0):
        return "ambiguous: no published post to read comments on"
    cards = int(reading.get("cards") or 0)
    if not cards:
        return "ambiguous: no comment cards rendered on any post read"
    others = int(reading.get("third_party_cards") or 0)
    if not others:
        return (f"every one of the {cards} rendered comment(s) is the user's own (seed / second "
                f"wave) — there was no engager to record, so an empty post_engagers is the CORRECT "
                f"reading of these posts, not a broken reader")
    header = int(reading.get("named_by_header") or 0)
    first = int(reading.get("named_by_first_anchor") or 0)
    if not header:
        return ("no third-party commenter carries a readable name — the header read has rotated and "
                "reciprocity capture is dead")
    if first < header:
        gap = (f"the first-/in/-anchor read names {first} of {others} third-party commenter(s) "
               f"where the header read names {header}")
        if reading.get("reader_source") == "script":
            return (f"{gap} — this image still ships the naive read, so that gap IS the silently "
                    f"skipped engager capture")
        return (f"{gap} — the shipped header reader (#1091) closes that gap, which is the fix "
                f"working, not drift")
    return f"header read names {header} of {others} third-party commenter(s)"


def commenter_read_state(reading: Optional[dict]) -> str:
    """Three-state grade for the commenter read behind `post_engagers` (#1091).

    Two page-native cross-checks stand before any grade, because both look like "no engagers" in the
    DB and neither is a reader fault: a post whose thread rendered nothing grounded nothing, and a
    thread carrying only the user's OWN comments has nobody to capture (the sweep skips those by
    design). Where a third-party card DID render, drift is the SHIPPED read naming nobody.

    The gap against the naive first-anchor read is drift only on an image that still ships that read
    (`reader_source == 'script'`, i.e. one predating #1091). Once the header reader ships, an
    avatar-first card produces that gap on every healthy sweep, and this surface is sweepable — so
    grading it `drift` would have `sdui_drift_issues.py` file the same non-finding every Monday,
    which is the exact noise that filer exists to refuse. The gap stays in the reading and the
    verdict as evidence either way; it just stops being a grade.
    """
    reading = dict(reading or {})
    if not int(reading.get("posts_read") or 0) or not int(reading.get("cards") or 0):
        return STATE_UNKNOWN
    others = int(reading.get("third_party_cards") or 0)
    if not others:
        return STATE_UNKNOWN
    header = int(reading.get("named_by_header") or 0)
    if not header:
        return STATE_DRIFT
    if reading.get("reader_source") == "script" \
            and int(reading.get("named_by_first_anchor") or 0) < header:
        return STATE_DRIFT
    return STATE_OK


def _recent_own_post_urls(user_id: int, count: int = 3) -> list:
    """The freshest published posts of `user_id`, read the way the reply sweep picks its targets.

    Lets `--commenter-read` run with no URL. Several posts, not one: this surface only renders where
    somebody ELSE commented, and one quiet post says nothing about the reader — the sweep itself
    walks the recent set for the same reason.
    """
    urls = []
    try:
        from cqc_lem.utilities.db import get_post_url_from_log_for_user, get_recent_posted_post_ids
        for post_id in (get_recent_posted_post_ids(user_id, days=21) or []):
            url = get_post_url_from_log_for_user(user_id, post_id)
            if url and url not in urls:
                urls.append(url)
            if len(urls) >= count:
                break
    except Exception:
        return urls
    return urls


def _commenter_read_one_post(driver, post_url: str, our_slug: str, read_author, limit: int,
                             sleep) -> list:
    """Every rendered comment card on ONE post, read both ways. Raises nothing the caller can't see:
    a post that fails to render simply yields no rows.
    """
    from cqc_lem.app.engagement.posting import _load_comment_thread
    from cqc_lem.utilities.lead_scoring import profile_slug
    from cqc_lem.utilities.linkedin.composer import _comment_items_from_thread
    from cqc_lem.utilities.linkedin.helper import clean_person_name

    driver.get(post_url)
    sleep(5)
    _load_comment_thread(driver)

    rows = []
    for card in _comment_items_from_thread(driver)[:limit]:
        row = {"post_url": post_url, "first_anchor_name": "", "first_anchor_href": ""}
        try:
            link = card.find_element(By.CSS_SELECTOR, "a[href*='/in/']")
            raw = (link.text or "") or (link.get_attribute("aria-label") or "")
            row["first_anchor_name"] = clean_person_name(raw)
            row["first_anchor_href"] = (link.get_attribute("href") or "").split("?")[0]
        except Exception as e:
            # The old read's own failure mode is part of the reading, not a lost card.
            row["first_anchor_error"] = type(e).__name__
        name, href, degree = tuple(read_author(driver, card))
        row["header_name"], row["header_href"], row["connection_degree"] = name, href, degree
        # Our own seed / second-wave comments are skipped by the sweep before any capture, so they
        # are never evidence either way about whether a commenter can be named.
        row["ours"] = bool(our_slug) and profile_slug(href or "") == our_slug
        rows.append(row)
    return rows


def probe_commenter_read(driver, post_urls, our_slug: str = "", limit: int = 20,
                         sleep=time.sleep) -> dict:
    """#1091: report who the reply sweep's commenter read actually names on the user's own posts.

    Reads each rendered comment card BOTH ways — the naive first `a[href*='/in/']` the sweep used
    until #1091, and the header-anchor reader it uses now — so the gap between them is the evidence
    for `post_engagers` recording nothing while replies on the same cards kept landing. Our own
    comments are counted separately: a thread of nothing but seed comments has no engager to record,
    and reading that as a broken reader would send the next fix at the wrong half.

    Read-only: it navigates, scrolls and expands. It types nothing and presses no commit control.
    """
    urls = [u for u in ([post_urls] if isinstance(post_urls, str) else list(post_urls or [])) if u]
    read_author, reader_source = _comment_author_reader()
    rows = []
    for url in urls:
        rows.extend(_commenter_read_one_post(driver, url, our_slug, read_author, limit, sleep))

    others = [r for r in rows if not r["ours"]]
    reading = {"posts": urls, "posts_read": len(urls), "our_slug": our_slug,
               "reader_source": reader_source, "cards": len(rows), "comments": rows,
               "own_cards": len(rows) - len(others), "third_party_cards": len(others),
               "named_by_first_anchor": sum(1 for r in others if r["first_anchor_name"]),
               "named_by_header": sum(1 for r in others if r["header_name"])}
    return graded(reading, commenter_read_state(reading), commenter_read_verdict(reading))


# This probe is piped into a RUNNING Selenium worker, so the `cqc_lem` it imports is the code baked
# into the DEPLOYED image — not this branch. That is exactly backwards for the only grounding pass
# that can stop an unvalidated chain from shipping: a PRE-merge run cannot import the chain it is
# grounding, because that image predates it. So the chain is taken from the running image when it
# HAS one and carried here when it does not, and the report names which — a reading against the
# deployed chain and one against this branch's answer different questions. `TestFeedSortChainCopy`
# fails the build if the carried copy drifts from `engagement.feed`'s.
_X_AZ_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_X_AZ_LOWER = "abcdefghijklmnopqrstuvwxyz"


def _x_lower(expression: str) -> str:
    return f"translate({expression},'{_X_AZ_UPPER}','{_X_AZ_LOWER}')"


_X_LOWER_TEXT = _x_lower("normalize-space()")
_X_LOWER_ARIA = _x_lower("@aria-label")
_X_LOWER_TESTID = _x_lower("@data-testid")

SORT_RECENT = "recent"
SORT_TOP = "top"
SORT_MISSING = "missing"
SORT_UNKNOWN = "unknown"

_X_SORT_AFFORDANCE = ("self::button or self::a or @role='button' or @role='combobox' "
                      "or @role='listbox' or @aria-haspopup")

# Carried copy of `engagement.feed._GROUP_SHARE_BOX_LOCATORS` for images that predate #1107.
# `TestGroupShareBoxChainCopy` fails the build if this drifts from the shipped chain.
_CARRIED_GROUP_SHARE_BOX_LOCATORS = [
    (By.XPATH,
     "//*[self::button or @role='button']["
     "contains(translate(normalize-space(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
     "'abcdefghijklmnopqrstuvwxyz'),'start a post') "
     "or contains(translate(normalize-space(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
     "'abcdefghijklmnopqrstuvwxyz'),'start a public post') "
     "or contains(translate(@aria-label,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
     "'abcdefghijklmnopqrstuvwxyz'),'start a post') "
     "or contains(translate(@aria-label,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
     "'abcdefghijklmnopqrstuvwxyz'),'create a post') "
     "or (contains(translate(normalize-space(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
     "'abcdefghijklmnopqrstuvwxyz'),'start a') and "
     "contains(translate(normalize-space(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
     "'abcdefghijklmnopqrstuvwxyz'),'post'))"
     "]"),
]

FALLBACK_SORT_LOCATORS = [
    (By.XPATH, f"//*[{_X_SORT_AFFORDANCE}][contains({_X_LOWER_ARIA},'sort')]"),
    (By.XPATH, f"//*[{_X_SORT_AFFORDANCE}][contains({_X_LOWER_TESTID},'sort')]"),
    (By.XPATH, f"//*[{_X_SORT_AFFORDANCE}][contains({_X_LOWER_TEXT},'sort by')]"),
    (By.XPATH, f"//*[@aria-haspopup or @role='combobox'][{_X_LOWER_TEXT}='{SORT_TOP}' or "
               f"{_X_LOWER_TEXT}='{SORT_RECENT}']"),
    (By.XPATH, f"//main//a[contains({_x_lower('@href')},'/feed') and "
               f"(contains({_x_lower('@href')},'sortby=') or "
               f"contains({_x_lower('@href')},'sorttype='))]"),
]

FALLBACK_RECENT_OPTION_LOCATORS = [
    (By.XPATH, "//*[self::button or self::a or self::li or @role='menuitem' "
               "or @role='menuitemradio' or @role='radio' or @role='option']"
               f"[{_X_LOWER_TEXT}='{SORT_RECENT}']"),
    (By.XPATH, "//*[self::button or self::a or @role='menuitem' or @role='menuitemradio' "
               f"or @role='radio' or @role='option'][contains({_X_LOWER_TEXT},'{SORT_RECENT}')]"),
    (By.XPATH, f"//*[{_X_LOWER_TEXT}='{SORT_RECENT}']"),
]

# Everything that could BE a sort trigger, as a CSS selector list so `querySelectorAll` hands them
# back in DOCUMENT order. Scoped to `main`: the global nav is not where the control lives, and on
# the #1108 capture it spent three of the forty label slots.
SORT_CANDIDATE_SELECTOR = ("main button, main a[href], main select, main [role='button'], "
                           "main [role='combobox'], main [role='listbox'], main [aria-haspopup]")


def feed_sort_chains() -> tuple:
    """(trigger locators, 'Recent' option locators, where they came from)."""
    try:
        from cqc_lem.app.engagement.feed import _FEED_RECENT_OPTION_LOCATORS, _FEED_SORT_LOCATORS
    except ImportError:
        return list(FALLBACK_SORT_LOCATORS), list(FALLBACK_RECENT_OPTION_LOCATORS), "script"
    return list(_FEED_SORT_LOCATORS), list(_FEED_RECENT_OPTION_LOCATORS), "image"


# The evidence scan is NEW in #1270, so the DEPLOYED image this probe is piped into has no
# `sort_evidence` module to drive — and an import-guarded scan that silently returns [] on that
# image is worse than no probe: the run the OWNER asked for came back with the key absent, which
# reads exactly like "the scan found nothing" (the very confusion #1255 exists to prevent). Same
# posture as `feed_sort_chains` / `recommendation_read` above: drive the SHIPPED scan when the
# running image has one, carry an identical copy when it does not, and name which in the reading.
# `TestFeedSortEvidenceScanCopy` fails the build if either half of the copy drifts.
FALLBACK_FEED_POST_TEXT_SEL = ("[data-testid='expandable-text-box'], "
                               ".feed-shared-update-v2 .update-components-text")

FALLBACK_SORT_EVIDENCE_SCAN_JS = (
    "const root=document.querySelector('main')||document.body;"
    f'const first=document.querySelector("{FALLBACK_FEED_POST_TEXT_SEL}");'
    "const CAP=8;const TEXT_MAX=40;"
    "const out=[];const seen=new Set();"
    "const own=el=>(el.innerText||'').replace(/\\s+/g,' ').trim();"
    "const push=(el,reason)=>{"
    "  if(out.length>=CAP||seen.has(el)) return;"
    "  seen.add(el);"
    "  const aria=(el.getAttribute('aria-label')||'');"
    "  out.push({"
    "    tag:el.tagName.toLowerCase(),"
    "    data_testid:el.getAttribute('data-testid')||'',"
    "    aria_label:aria.slice(0,120),"
    "    role:el.getAttribute('role')||'',"
    "    text:own(el).slice(0,80),"
    "    has_popup:el.getAttribute('aria-haspopup')||'',"
    "    classes:(el.getAttribute('class')||'').split(/\\s+/).filter(c=>c.length>3).slice(0,6).join(' '),"
    "    reason:reason"
    "  });"
    "};"
    "const KW=/sort|most relevant|most recent|\\btop\\b|\\bnewest\\b/;"
    "for(const el of root.querySelectorAll('button,[role=\"button\"],select,[aria-haspopup],div')){"
    "  const text=own(el);"
    "  if(text.length>TEXT_MAX) continue;"
    "  const label=((el.getAttribute('aria-label')||'')+' '+(el.getAttribute('data-testid')||'')"
    "    +' '+(el.getAttribute('class')||'')).toLowerCase();"
    f'  const inList=(el.closest&&el.closest("{FALLBACK_FEED_POST_TEXT_SEL}"))'
    f'||(el.querySelector&&el.querySelector("{FALLBACK_FEED_POST_TEXT_SEL}"));'
    "  if(KW.test(inList?label:label+' '+text.toLowerCase())) push(el,'keyword');"
    "  if(out.length>=CAP) break;"
    "}"
    "if(!out.length){"
    "  for(const el of root.querySelectorAll('button,[role=\"button\"],select,[aria-haspopup]')){"
    "    if(first){const pos=first.compareDocumentPosition(el);"
    "      if(!(pos&Node.DOCUMENT_POSITION_PRECEDING)||(pos&Node.DOCUMENT_POSITION_CONTAINS)) continue;}"
    "    if(own(el).length>TEXT_MAX) continue;"
    "    push(el,first?'header':'unanchored');"
    "    if(out.length>=CAP) break;"
    "  }"
    "}"
    "return out;")


def feed_sort_evidence_scan_js() -> tuple:
    """(the two-pass evidence scan JS to run, where it came from)."""
    try:
        from cqc_lem.utilities.linkedin.cards import _FEED_POST_TEXT_SEL
        from cqc_lem.utilities.linkedin.sort_evidence import build_sort_control_scan_js
    except ImportError:
        return FALLBACK_SORT_EVIDENCE_SCAN_JS, "script"
    return build_sort_control_scan_js(item_selectors=[_FEED_POST_TEXT_SEL],
                                      prose_container=_FEED_POST_TEXT_SEL), "image"


def _feed_sort_evidence_scan(driver) -> tuple:
    """Run the same two-pass DOM scan production ships as an event, and say where it came from.

    Read-only, and it does NOT call ``track_selector_evidence`` — a live probe never writes to
    PostHog. Returns ``(candidates, source)`` so a live ``--feed-sort`` run validates the new
    capture alongside the locator chain, on the CURRENT image as well as on a rebuilt one.

    ``[]`` is a real reading here ("nothing describable above the first card"), which is why the
    source travels with it: only ``source`` tells a reader whether an empty sample describes the
    page or describes a probe that could not scan.
    """
    scan_js, source = feed_sort_evidence_scan_js()
    try:
        result = driver.execute_script(scan_js)
    except Exception:
        # A dead scan must never cost the locator grading this probe rode in on.
        return [], source
    return [dict(row) for row in (result or []) if isinstance(row, dict)], source


def control_sort_state(control) -> str:
    """Which sort a found control reports, or '' when its label is unreadable. '' is load-bearing:
    'we could not tell' must never be recorded as 'recent' — that is the lie #817 exists to stop.
    A label naming BOTH sorts is unreadable too, exactly as `_feed_sort_state` treats it, or the
    probe would report a control healthy that production reads as unknown.
    """
    if control is None:
        return ""
    try:
        label = f"{control.get_attribute('aria-label') or ''} {control.text or ''}".lower()
    except Exception:
        return ""
    has_recent, has_top = SORT_RECENT in label, SORT_TOP in label
    if has_recent and not has_top:
        return SORT_RECENT
    if has_top and not has_recent:
        return SORT_TOP
    return ""


def feed_sort_verdict(reading: Optional[dict]) -> str:
    """What one feed-sort probe proves about #817.

    'recent' is the only healthy answer: it is the state in which `_score_feed_post`'s recency term
    is ranking a recency-ordered feed. Everything else names WHICH half broke — no control at all
    (the selectors have rotated) versus a control that would not flip (the menu has) — because those
    have different fixes and the log line `Selector miss: Feed sort control` cannot tell them apart.
    """
    reading = dict(reading or {})
    state = reading.get("sort_after")
    note = (" [chain carried by this script — the running image predates #817]"
            if reading.get("chain_source") == "script" else "")
    if state == SORT_RECENT:
        route = ("already on Recent" if reading.get("sort_before") == SORT_RECENT
                 else "flipped to Recent")
        return f"sort control OK — {route}{note}"
    if not reading.get("control_found"):
        return ("NO sort control resolved — every feed scan is ranking LinkedIn's algorithmic feed; "
                f"re-ground _FEED_SORT_LOCATORS from `sort_candidates` below{note}")
    if state == SORT_TOP or reading.get("option_found") is False:
        return ("control resolved but the 'Recent' option did not — re-ground "
                f"_FEED_RECENT_OPTION_LOCATORS from `visible_controls` below{note}")
    return f"control resolved, sort state unreadable after the flip ({state}){note}"


def feed_sort_state(reading: Optional[dict]) -> str:
    """Three-state grade for one feed-sort read.

    The captured controls are the page-native cross-check: a feed that rendered controls but
    yielded no sort control among them is drift, while a screen with no controls at all is a feed
    that never rendered.

    EITHER capture counts as "the feed rendered" (#1108). `sort_candidates` sees affordances
    `visible_controls` cannot — a feed whose header is entirely non-<button> reads as blank to the
    older capture, and grading that `unknown` would excuse the exact drift this probe exists for.
    """
    reading = dict(reading or {})
    if reading.get("sort_after") == SORT_RECENT:
        return STATE_OK
    if not reading.get("visible_controls") and not reading.get("sort_candidates"):
        return STATE_UNKNOWN
    if not reading.get("control_found") or reading.get("option_found") is False:
        return STATE_DRIFT
    return STATE_UNKNOWN


def menu_item_labels(driver, limit: int = 40) -> list:
    """Every visible menu-role label on screen. LinkedIn's sort options are not always <button>s, so
    `visible_button_labels` alone can report an empty menu that is actually rendered as list items —
    which would send the next re-grounding pass after the wrong half of the control.

    Menu ROLES are enumerated before bare <li>s, and the two are separate queries on purpose: one
    comma-joined selector returns DOCUMENT order, and a feed page is full of <li>s (global nav, the
    left rail, every post's action row) that come before an overlay dropdown — so the cap would be
    spent on page furniture and the menu this probe exists to capture could be missing from its own
    capture.
    """
    labels = []
    for selector in ("[role='menuitem'],[role='menuitemradio'],[role='option']", "li"):
        if len(labels) >= limit:
            break
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
        except Exception as e:
            labels.append(f"<enumeration stopped: {type(e).__name__}>")
            break
        for element in elements:
            try:
                if not element.is_displayed():
                    continue
                label = (element.get_attribute("aria-label") or element.text or "").strip()
            except Exception:
                continue
            label = " ".join(label.split())[:80]
            if label and label not in labels:
                labels.append(label)
            if len(labels) >= limit:
                break
    return labels


def _is_off_feed_link(element) -> bool:
    """True for a link that navigates AWAY from the feed — never the home-feed sort trigger.

    The 2026-08-16 grounding run measured why this filter has to exist: `main` does NOT open at the
    share box the way the docstring below assumed. It opens at the LEFT RAIL, and its links
    (`/in/<me>/`, two `/company/<id>/admin/`s, Premium, Saved items, Groups, Newsletters, Events,
    Sales Navigator) took 17 of the 20 slots, the share box took the last 3, and the sort control —
    a `div[role='button']` reading `Sort by: Top`, sitting immediately below the share box — never
    made the capture at all. So on the very run that proved the chain works, the capture written to
    re-ground the chain was still blind.

    Keying on the href's own destination rather than on position keeps the same rule the shipped
    chain's link route already enforces: a trigger that navigates has to stay on `/feed`, because a
    link pointing anywhere else cannot be the control and clicking it walks the session off the page
    the scan is about to read (#1030, and the #1012 wrong-entity hazard by URL). An unreadable href
    is kept — dropping a row we could not read would hide exactly the element a re-grounding pass is
    looking for.
    """
    try:
        href = element.get_attribute("href")
    except Exception:
        return False
    if not href:
        return False
    return "/feed" not in str(href).lower()


def feed_sort_candidates(driver, limit: int = 20, scan_limit: int = 200) -> list:
    """Every interactive affordance in `main`, in DOCUMENT order, with its usable anchors.

    `visible_controls` could not re-ground #1108 and that is the whole reason this exists: it
    enumerates `<button>` labels only, so when the live feed rendered no button between the global
    nav and the first post, the capture proved the shipped chain was dead without showing what had
    replaced it — "re-ground from the evidence below" with nothing sort-shaped in the evidence.
    Document order is the point: wherever the control moved it is near the top of the main column,
    and the cap is spent on the header instead of on post furniture — but only once the rail's
    off-feed links are out of the way (`_is_off_feed_link`, measured 2026-08-16).

    `scan_limit` bounds the walk, not the capture: filtering means the cap can no longer be reached
    by reading `limit` elements, and a feed with thousands of links must not turn one capture into
    thousands of round trips.
    """
    out = []
    try:
        elements = driver.find_elements(By.CSS_SELECTOR, SORT_CANDIDATE_SELECTOR)
    except Exception as e:
        return [{"error": f"{type(e).__name__}: {e}"}]
    for element in elements[:scan_limit]:
        if len(out) >= limit:
            break
        try:
            if not element.is_displayed():
                continue
        except Exception:
            continue
        if _is_off_feed_link(element):
            continue
        evidence = element_evidence(element)
        for key, attr in (("data_testid", "data-testid"), ("aria_haspopup", "aria-haspopup"),
                          ("href", "href")):
            try:
                value = element.get_attribute(attr)
            except Exception:
                value = None
            if value:
                evidence[key] = str(value)[:120]
        if evidence:
            out.append(evidence)
    return out


def _flip_feed_sort(driver, wait, control, option_locators, sort_locators, sleep) -> dict:
    """The steps `_switch_feed_to_recent` takes, run from the probe so a pre-merge pass can take
    them against an image that does not have that function yet.

    It reports `option_found` separately, which the production return value has to collapse: 'top'
    covers both "the menu never opened" and "it opened without a Recent row", and those are re-ground
    from different halves of the capture below.
    """
    from cqc_lem.utilities.selenium_util import find_first

    if control is None:
        return {"option_found": None, "sort_after": SORT_MISSING}
    if control_sort_state(control) == SORT_RECENT:
        return {"option_found": None, "sort_after": SORT_RECENT}
    driver.execute_script("arguments[0].click();", control)
    sleep(1.5)
    option = find_first(driver, wait, option_locators, "Recent sort option", required=False,
                        visible_only=True, max_try=1)
    if option is None:
        # Returning here leaves the dropdown OPEN, which is what `visible_controls` needs to capture.
        return {"option_found": False, "sort_after": SORT_TOP}
    driver.execute_script("arguments[0].click();", option)
    sleep(3)
    after = find_first(driver, wait, sort_locators, "Feed sort control", required=False,
                       visible_only=True, max_try=1)
    return {"option_found": True, "sort_after": control_sort_state(after) or SORT_UNKNOWN}


def probe_feed_sort(driver, sleep=time.sleep) -> dict:
    """#817: on the real home feed, report whether the sort control resolves, what it reads before
    and after the flip, and every visible control that could plausibly BE it.

    The capture is the point: a bare "not found" is not re-groundable, but the live controls are
    exactly what the next locator chain gets written from. They are taken AFTER the flip attempt on
    purpose — when the trigger resolved and the 'Recent' option did not, the dropdown is still open
    at that moment, so the capture holds the menu this probe exists to re-ground.

    Two captures, answering different halves (#1108). `sort_candidates` carries the header's
    interactive elements with their anchors, which is what a TRIGGER chain is written from;
    `visible_controls` carries button and menu-item LABELS, which is what an OPTION chain is
    written from once the dropdown is open.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.selenium_util import find_first

    sort_locators, option_locators, chain_source = feed_sort_chains()
    wait = WebDriverWait(driver, 10)
    driver.get(FEED_URL)
    sleep(5)
    control = find_first(driver, wait, sort_locators, "Feed sort control", required=False,
                         visible_only=True, max_try=1)
    reading = {"url": getattr(driver, "current_url", FEED_URL),
               "chain_source": chain_source,
               "control_found": control is not None,
               "control": element_evidence(control) if control is not None else None,
               "sort_before": control_sort_state(control),
               "locators": [f"{by}={val}" for by, val in sort_locators]}
    try:
        reading.update(_flip_feed_sort(driver, wait, control, option_locators, sort_locators, sleep))
    except Exception as e:
        # The production path logs a warning and reports 'unknown'; a probe that swallowed the cause
        # would send the re-grounding pass looking at selectors when the session was the problem.
        reading.update({"option_found": None, "sort_after": SORT_UNKNOWN,
                        "flip_error": f"{type(e).__name__}: {e}"})
    # Before `visible_controls`, not after: the issue body truncates the evidence blob, and the
    # half a re-grounding pass reads must be the half that survives the cut (#1108).
    reading["sort_candidates"] = feed_sort_candidates(driver)
    reading["selector_evidence"], reading["selector_evidence_source"] = \
        _feed_sort_evidence_scan(driver)
    reading["visible_controls"] = visible_button_labels(driver) + menu_item_labels(driver)
    return graded(reading, feed_sort_state(reading), feed_sort_verdict(reading))


def probe_profile_viewers(driver, sleep=time.sleep) -> dict:
    """Profile-views analytics page: report how many viewer rows the production locator matches,
    the caption forms in play, and the page's own headline count so a locator miss cannot read as
    an empty page. Read-only — nothing is clicked and nobody is engaged.

    The production locator is a TEXT discriminator (an /in/ anchor carrying a "Viewed …" line);
    `sample_rows` holds each row's text lines, which is exactly what the next locator gets
    re-grounded from when this rotates again.
    """
    from cqc_lem.app.engagement.outreach import (
        _PROFILE_VIEWER_ROWS_JS,
        _PROFILE_VIEWER_SCROLL_JS,
        _PROFILE_VIEWER_STAT_JS,
    )

    driver.get("https://www.linkedin.com/analytics/profile-views/")
    sleep(8)
    rows = driver.execute_script(_PROFILE_VIEWER_ROWS_JS) or []
    stat = driver.execute_script(_PROFILE_VIEWER_STAT_JS)
    driver.execute_script(_PROFILE_VIEWER_SCROLL_JS)
    sleep(3)
    rows_after_scroll = driver.execute_script(_PROFILE_VIEWER_ROWS_JS) or []
    reading = {
        "url": getattr(driver, "current_url", ""),
        "row_count": len(rows),
        "row_count_after_scroll": len(rows_after_scroll),
        "headline_stat": stat,
        "caption_forms": sorted({(r.get("viewed") or "").split(" ", 2)[-1] for r in rows if r.get("viewed")}),
        "sample_rows": [{"href": r.get("href"), "viewed": r.get("viewed")} for r in rows[:5]],
    }
    if stat and not rows:
        return graded(reading, STATE_DRIFT,
                      f"headline reports {stat} viewers but the row locator matched none — "
                      f"selector drift")
    if not rows:
        return graded(reading, STATE_UNKNOWN,
                      "no viewers listed and no headline stat — page empty or not rendered")
    if len(rows_after_scroll) <= len(rows) and stat and len(rows_after_scroll) < int(stat):
        # A scroll that grew nothing is only drift when the page's OWN headline says there is more
        # to load. An account with eight viewers really does have one page of them, and grading
        # that as drift would file the same issue every week for a healthy surface.
        return graded(reading, STATE_DRIFT,
                      f"{len(rows)} rows matched and the scroll did not grow the list, but the "
                      f"headline reports {stat} viewers — lazy-load drift")
    return graded(reading, STATE_OK,
                  f"{len(rows)} rows matched, scroll grew the list to {len(rows_after_scroll)}")


def message_thread_verdict(reading: Optional[dict]) -> str:
    """What one thread-open probe proves about the #731 resolution ladder.

    The route that WON is the finding: 'anchor' is today's presentation, and a walk that only lands
    on 'direct_url' or 'messaging_search' means the profile-page controls have rotated again — the
    early warning this probe exists to give, one rotation BEFORE reply detection goes quiet.
    """
    reading = dict(reading or {})
    if not reading.get("opened"):
        if compose_screen_only(reading):
            return ("every route that clicked landed on the empty full-page compose screen — the "
                    "shape a person with NO prior thread renders, which the ladder rejects by "
                    "design (#1851); re-probe a person with a thread before calling this drift")
        if reading.get("blind_routes"):
            return (f"a message editor was on screen after {', '.join(reading['blind_routes'])} "
                    f"that the thread readers could not see (#2463) — re-ground the msg-* chain "
                    f"from each route's `editor_signal`, not the profile-side controls")
        if reading.get("routes_skipped"):
            return ("no direct route opened a thread — the profile-side routes are the finding; the "
                    "last-resort messaging-search route was skipped (it types a name into a box)")
        return "no route opened a thread"
    route = reading.get("route")
    if not reading.get("events"):
        return f"opened via {route}, but no message events are readable (reply state = unknown)"
    if not (reading.get("self_name") or "").strip():
        return (f"opened via {route}, but no LinkedIn display name is saved for this user "
                f"(reply state = unknown — set it under Settings > Setup & Connection)")
    return f"opened via {route}"


def compose_screen_only(reading: Optional[dict]) -> bool:
    """Did every traced click land on the empty full-page compose screen (issue #2325)?

    That is the one reading the ladder rejects by design — a person with no prior thread — so a walk
    made only of it is named as such instead of being read as selector drift. False when nothing was
    clicked, or when any click rendered something else.
    """
    surfaces = [click.get("surface") or {}
                for route in (reading or {}).get("route_trace") or []
                for click in route.get("clicks") or [] if click.get("clicked")]
    return bool(surfaces) and all(s.get("reason") == "compose_screen_without_messages"
                                  for s in surfaces)


def message_thread_state(reading: Optional[dict]) -> str:
    """Three-state grade for one ladder walk. A walk that tried routes and opened NOTHING is drift —
    the profile-side routes failed, which is exactly the #1857 signal, and skipping the last-resort
    search does not erase it. A walk that never reached a route (navigation failed, signed out) is
    unknown. A thread that opened but reads no message events is drift too — that is exactly the
    reply detection going quiet.
    """
    reading = dict(reading or {})
    if not reading.get("opened"):
        return STATE_DRIFT if reading.get("routes_tried") else STATE_UNKNOWN
    return STATE_OK if reading.get("events") else STATE_DRIFT


def element_evidence(element) -> dict:
    """The attributes that prove WHICH control a route resolved to — the provenance a selector row
    needs. Every read is best-effort: an element that goes stale mid-capture must not lose the run.
    """
    out = {}
    for key, attr in (("tag", None), ("aria_label", "aria-label"), ("placeholder", "placeholder"),
                      ("role", "role"), ("type", "type")):
        try:
            value = element.tag_name if attr is None else element.get_attribute(attr)
        except Exception:
            value = None
        if value:
            out[key] = str(value)[:120]
    try:
        text = (element.text or "").strip()
    except Exception:
        text = ""
    if text:
        out["text"] = text[:80]
    return out


def visible_button_labels(driver, limit: int = 40, css: Optional[str] = None) -> list:
    """Every visible button's label on the current screen.

    This is the EVIDENCE half of the publish verdict: 'Publish is UNKNOWN' is only believable
    alongside the list of controls that ARE on the editor screen. If a future run shows a publish
    control here, the two-screen assumption has changed and the ladder should gate on it again.

    `css` widens the scan past `<button>` for a cross-check that must see the same controls a
    resolver's own selector does (#2464).
    """
    labels = []
    try:
        found = (driver.find_elements(By.CSS_SELECTOR, css) if css
                 else driver.find_elements(By.TAG_NAME, "button"))
        for button in found:
            try:
                if not button.is_displayed():
                    continue
                label = (button.get_attribute("aria-label") or button.text or "").strip()
            except Exception:
                continue
            if label and label not in labels:
                labels.append(label)
            if len(labels) >= limit:
                break
    except Exception as e:
        labels.append(f"<enumeration stopped: {type(e).__name__}>")
    return labels


def page_text_sample(driver, limit: int = 600) -> str:
    """The screen's own words — what the page SAYS, next to what the probe could resolve on it.

    Control labels alone cannot tell a rendered-but-empty surface apart from one whose anchors
    rotated: both hand back nothing. A page that rendered says so in prose ("No pending
    invitations"), and a page that did not render says nothing at all. Best-effort by design — a
    probe must not lose its reading because one text read went stale.
    """
    for selector in ("main", "body"):
        try:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                text = " ".join((element.text or "").split())
                if text:
                    return text[:limit]
        except Exception:
            continue
    return ""


def page_copy_sections(driver, limit: int = 4000) -> dict:
    """The screen's words per SECTION, rather than the first section that had any.

    `page_text_sample` returns the first non-empty of `main`/`body` at 600 chars, which is the top
    card of a profile and nothing else. Copy that decides a verdict routinely renders somewhere that
    read cannot reach: an interstitial or a modal lives OUTSIDE `main`, and a dialog's own words are
    the only place LinkedIn names an account-level limit. So each section is read separately and
    returned under its own key — a reading that says which surface the words came from can be
    argued with, one that merges them cannot.

    Best-effort per section, matching `page_text_sample`: an unreadable section contributes `""` and
    never costs the run the sections that did read.
    """
    sections = {"main": "", "body": "", "dialog": ""}
    for key, selector in (("main", "main"), ("body", "body"),
                          ("dialog", "[role='dialog'], [role='alertdialog'], dialog")):
        chunks = []
        try:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                try:
                    text = " ".join((element.text or "").split())
                except Exception:
                    continue
                if text and text not in chunks:
                    chunks.append(text)
        except Exception:
            continue
        sections[key] = " | ".join(chunks)[:limit]
    return sections


# Candidate routes to a feed post's card root / text node. LinkedIn commonly keeps SEVERAL of
# these alive at once and rotates which is canonical, so the probe counts them all and the fix
# builds an ordered chain from whatever currently resolves. Ordered most-stable-first by kind:
# data-testid, then semantic/role, then the legacy hashed-class anchors that CLAUDE.md records as
# largely gone (kept precisely so a run can prove whether they are).
_CARD_ROOT_CANDIDATES = [
    ("testid_expandable_text", "[data-testid='expandable-text-box']"),
    ("testid_any_text_box", "[data-testid*='text-box']"),
    ("testid_update", "[data-testid*='update']"),
    ("legacy_update_v2_text", ".feed-shared-update-v2 .update-components-text"),
    ("legacy_update_v2", ".feed-shared-update-v2"),
    ("update_components_text", ".update-components-text"),
    ("data_urn", "[data-urn]"),
    ("data_id", "[data-id]"),
    ("article", "article"),
    ("comment_button", "button[aria-label='Comment']"),
    ("reaction_state_button", "button[aria-label^='Reaction button state']"),
    ("composer_textbox", "div[role='textbox']"),
]


def reaction_anchor_kind(evidence: dict) -> str:
    """Which of the three anchors `react_to_post_inline` needs this control could serve as.

    Names the ROLE rather than dumping raw attributes, so a run's output is directly comparable to
    the locator chain it is meant to re-ground (issue #816).
    """
    blob = " ".join(str(evidence.get(k, "")) for k in ("aria_label", "text", "testid")).lower()
    if "reaction button state" in blob or "no reaction" in blob:
        return "state"                     # the pre/post-click 'Reaction state' read
    if "open reactions" in blob or "reactions menu" in blob:
        return "opener"                    # the fly-out opener
    if blob.strip() in {"like", "react like"} or blob.startswith("react "):
        return "toggle"                    # the default-Like toggle
    if any(r in blob for r in ("celebrate", "support", "love", "insightful", "funny")):
        return "flyout_option"             # a reaction inside the open fly-out
    if "like" in blob:
        return "like_like"                 # mentions like, but not one of the shapes above
    return "other"


def probe_feed_reactions(driver, max_cards: int = 3, open_menu: bool = False,
                         sleep=time.sleep) -> dict:
    """READ-ONLY capture of the feed cards' reaction controls (issue #816).

    All three anchors `react_to_post_inline` keys on are single locators with no fallback chain,
    and LinkedIn's SDUI has drifted away from every one of them (63 selector misses in 48h). This
    reports what is ACTUALLY on a card so the chain can be rebuilt against evidence instead of
    against a docstring that says 'verified live' about a long-gone DOM.

    It never leaves a reaction: it enumerates controls, and with --reaction-open-menu it will hover
    and open the fly-out (which changes no persisted state) to capture the option labels. The
    reaction buttons themselves are never clicked.
    """
    from selenium.webdriver.common.action_chains import ActionChains

    out: dict = {"cards": [], "opened_flyout": False, "note": "read-only; no reaction was left"}
    try:
        driver.get("https://www.linkedin.com/feed/")
        sleep(5)
        # The feed lazy-loads: without a scroll the first paint can carry no post cards at all, and
        # "found nothing" would then be indistinguishable from "the anchors are gone".
        for _ in range(3):
            driver.execute_script("window.scrollBy(0, 900);")
            sleep(2)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return graded(out, STATE_UNKNOWN, f"the feed could not be loaded ({out['error']}) — re-run")

    # Always record WHICH screen we landed on. A zero-card result is only actionable next to the
    # evidence of what was actually rendered — an auth wall and a drifted card selector look
    # identical in a bare `cards_found: 0`.
    try:
        out["url"] = str(driver.current_url or "")[:200]
        out["title"] = str(driver.title or "")[:120]
    except Exception:
        # Diagnostic metadata only — a session too dead to report its own URL still has
        # useful card evidence below, so losing this must not lose the run.
        pass

    # Count EVERY candidate, not just the one production happens to use. LinkedIn rotates these
    # anchors and often keeps several routes to the same control alive at once, so the useful
    # output is a ranked menu of what currently resolves — that is what a fallback chain is built
    # from. Reporting only the production selector's count answers "is it broken?" and nothing
    # about what to replace it with.
    for name, sel in _CARD_ROOT_CANDIDATES:
        try:
            out.setdefault("candidate_counts", {})[name] = len(
                driver.find_elements(By.CSS_SELECTOR, sel))
        except Exception as e:
            out.setdefault("candidate_counts", {})[name] = f"<{type(e).__name__}>"

    # Then walk the production path itself: post text node -> nearest ancestor carrying a Comment
    # button. Uses the SHIPPED constant when the running image has it, so the probe can never drift
    # from the code it is grounding (and says which it used).
    try:
        from cqc_lem.utilities.linkedin.cards import _FEED_POST_TEXT_SEL as prod_sel
        out["text_sel_source"] = "image"
    except Exception:
        prod_sel = ("[data-testid='expandable-text-box'], "
                    ".feed-shared-update-v2 .update-components-text")
        out["text_sel_source"] = "probe-carried"
    out["text_sel"] = prod_sel

    # Call the SHIPPED card walk, not a copy of it. An inlined duplicate silently grounds whatever
    # the probe's author last pasted — this probe reported cards_found: 0 against a build that had
    # already fixed the walk, because the copy still carried the old aria-label-only JS.
    try:
        from cqc_lem.utilities.linkedin.cards import (
            _card_for_textbox as prod_card_for_textbox,
        )
        out["card_walk_source"] = "image"
    except Exception:
        prod_card_for_textbox = None
        out["card_walk_source"] = "probe-carried"

    def _walk(box):
        if prod_card_for_textbox is not None:
            return prod_card_for_textbox(driver, box)
        return driver.execute_script(
            "let el=arguments[0],d=0;while(el&&d<15){"
            "if(el.querySelector&&el.querySelector(\"button[aria-label='Comment']\"))return el;"
            "el=el.parentElement;d++;}return null;", box)

    try:
        boxes = driver.find_elements(By.CSS_SELECTOR, prod_sel)
        out["textboxes_found"] = len(boxes)
        cards = []
        for box in boxes:
            if len(cards) >= max_cards:
                break
            try:
                card = _walk(box)
            except Exception:
                card = None
            if card is not None:
                cards.append(card)
    except Exception as e:
        out["error"] = f"card enumeration failed: {type(e).__name__}: {e}"
        return graded(out, STATE_UNKNOWN, f"{out['error']} — re-run")
    out["cards_found"] = len(cards)

    # The card walk climbs to the nearest ancestor carrying a comment affordance, so when it fails
    # the decisive evidence is what that affordance ACTUALLY looks like now. Capture every control
    # that mentions "comment" on any of its three identity attributes, so the replacement chain is
    # built from observed anchors rather than from another guess.
    controls = []
    try:
        for button in driver.find_elements(By.CSS_SELECTOR, "button, [role='button']"):
            if not _safe_displayed(button):
                continue
            ev = element_evidence(button)
            try:
                testid = button.get_attribute("data-testid")
                if testid:
                    ev["testid"] = str(testid)[:120]
            except Exception:
                # data-testid is optional provenance; a stale element must not drop the control
                # from the report, since its aria-label/text are the anchors we came for.
                pass
            blob = " ".join(str(v) for v in ev.values()).lower()
            if "comment" in blob:
                if ev not in controls:
                    controls.append(ev)
            if len(controls) >= 8:
                break
    except Exception as e:
        controls.append({"error": f"{type(e).__name__}: {e}"})
    out["comment_controls"] = controls

    if not cards:
        # Nothing to sample: hand back the screen's own controls so the next run knows whether this
        # was an auth wall, an empty feed, or a card selector that has itself drifted.
        out["visible_buttons"] = visible_button_labels(driver, limit=30)
        try:
            out["body_text_head"] = (driver.find_element(By.TAG_NAME, "body").text or "")[:400]
        except Exception:
            # Best-effort context for a zero-card result. `visible_buttons` above is the
            # primary evidence; body text is a nice-to-have.
            pass

    for index, card in enumerate(cards):
        entry: dict = {"index": index, "controls": []}
        try:
            for button in card.find_elements(By.CSS_SELECTOR, "button, [role='button']"):
                try:
                    if not button.is_displayed():
                        continue
                except Exception:
                    continue
                evidence = element_evidence(button)
                try:
                    testid = button.get_attribute("data-testid")
                    if testid:
                        evidence["testid"] = str(testid)[:120]
                except Exception:
                    # Same as above: testid is extra provenance, never the reason to drop a control.
                    pass
                blob = " ".join(str(v) for v in evidence.values()).lower()
                # Only reaction-ish controls: a whole card's buttons is mostly noise.
                if not any(t in blob for t in ("react", "like", "celebrate", "support", "love",
                                               "insightful", "funny")):
                    continue
                evidence["kind"] = reaction_anchor_kind(evidence)
                entry["controls"].append(evidence)
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
        entry["kinds"] = sorted({c.get("kind", "other") for c in entry["controls"]})
        out["cards"].append(entry)

    if open_menu:
        # Hovering reveals the opener; opening the fly-out reveals the per-reaction buttons. Neither
        # persists anything on LinkedIn — only a click on a reaction would, and we never do that.
        #
        # Falls back to a DOCUMENT-level search when card enumeration found nothing. That is the
        # case worth capturing: the reaction anchors can be perfectly healthy while the card walk
        # that scopes `parent_element=card` is what actually broke, and a probe that gives up with
        # the cards cannot tell those two apart.
        try:
            scope = cards[0] if cards else driver
            out["flyout_scope"] = "card" if cards else "document"
            trigger = None
            for candidate in scope.find_elements(By.CSS_SELECTOR, "button, [role='button']"):
                if not _safe_displayed(candidate):
                    continue
                ev = element_evidence(candidate)
                if reaction_anchor_kind(ev) in {"toggle", "opener", "state"}:
                    trigger = candidate
                    out["flyout_trigger"] = ev
                    break
            if trigger is not None:
                ActionChains(driver).move_to_element(trigger).perform()
                sleep(2)
                out["flyout_candidates"] = [
                    element_evidence(b) for b in driver.find_elements(By.CSS_SELECTOR, "button")
                    if _safe_displayed(b) and reaction_anchor_kind(element_evidence(b)) in
                    {"flyout_option", "opener"}
                ][:15]
                out["opened_flyout"] = True
        except Exception as e:
            out["flyout_error"] = f"{type(e).__name__}: {e}"

    # The verdict the fix needs: which of the three anchors exist ANYWHERE on the sampled cards.
    seen = {k for card in out["cards"] for k in card.get("kinds", [])}
    out["anchors_present"] = {
        "state": "state" in seen,
        "opener": "opener" in seen,
        "toggle": "toggle" in seen,
    }
    return graded(out, feed_reactions_state(out), feed_reactions_verdict(out))


def feed_reactions_state(reading: Optional[dict]) -> str:
    """Three-state grade for one feed-card capture. The page's own controls are the cross-check:
    text boxes that resolved but walked to no card is the #964/#1012 shape (the DOM is there, the
    walk cannot see it), while a feed with no text boxes AND no buttons never rendered.
    """
    reading = dict(reading or {})
    if reading.get("error"):
        return STATE_UNKNOWN
    if reading.get("cards_found"):
        return STATE_OK if any((reading.get("anchors_present") or {}).values()) else STATE_DRIFT
    if reading.get("textboxes_found") or reading.get("comment_controls"):
        return STATE_DRIFT
    if reading.get("visible_buttons"):
        return STATE_DRIFT
    return STATE_UNKNOWN


def feed_reactions_verdict(reading: Optional[dict]) -> str:
    state = feed_reactions_state(reading)
    reading = dict(reading or {})
    if state == STATE_OK:
        return (f"{reading.get('cards_found')} card(s) walked, reaction anchors present: "
                f"{sorted(k for k, v in (reading.get('anchors_present') or {}).items() if v)}")
    if state == STATE_UNKNOWN:
        return ("the feed did not render (no post text nodes and no controls) — this reading "
                "grounds nothing; re-run it")
    if not reading.get("cards_found"):
        return (f"{reading.get('textboxes_found') or 0} post text node(s) resolved but the card "
                f"walk reached none of them — re-ground _card_for_textbox from `comment_controls`")
    return ("cards walked but not one carried a reaction anchor — re-ground react_to_post_inline "
            "from the per-card `controls`")


def _safe_displayed(element) -> bool:
    try:
        return bool(element.is_displayed())
    except Exception:
        return False


def article_editor_reading(verdict: dict) -> str:
    """One sentence a human can act on, so the JSON does not have to be interpreted."""
    if not verdict.get("editor_ready"):
        return (f"editor screen NOT usable — {verdict.get('first_missing')} resolved by no route; "
                "newsletter publishing cannot start until that step has a working route")
    publish = (verdict.get("publish") or {}).get("verdict")
    if publish == "OK":
        return "editor screen usable, and a publish control is present on it too"
    return ("editor screen usable (title, body and Next all resolved); publish is UNKNOWN by design "
            "— it lives in the dialog Next opens and this probe never clicks Next")


# Walks the light DOM AND every open shadow root, because the cover upload control has never been
# grounded (#2094 follow-up): the shipped chain in article_editor.py searches the light DOM only, so
# an input mounted inside a shadow root would read as "not found" exactly as production logs it.
_ARTICLE_COVER_SCAN_JS = r"""
const want = /cover|image|photo|upload|media|banner/i;
const out = {file_inputs: [], cover_controls: [], shadow_roots: 0};
const seen = new Set();
function attrs(el) {
  const keep = ['id', 'name', 'type', 'accept', 'aria-label', 'role', 'data-testid', 'title'];
  const o = {tag: el.tagName.toLowerCase()};
  for (const k of keep) { const v = el.getAttribute && el.getAttribute(k); if (v) o[k] = v.slice(0, 120); }
  const txt = (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ');
  if (txt) o.text = txt.slice(0, 120);
  o.displayed = !!(el.offsetWidth || el.offsetHeight || (el.getClientRects && el.getClientRects().length));
  return o;
}
function walk(root, inShadow) {
  const all = root.querySelectorAll('*');
  for (const el of all) {
    if (el.shadowRoot) { out.shadow_roots += 1; walk(el.shadowRoot, true); }
    if (seen.has(el)) continue;
    seen.add(el);
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'file') {
      const o = attrs(el); o.in_shadow = inShadow; out.file_inputs.push(o); continue;
    }
    const clickable = tag === 'button' || tag === 'label' || el.getAttribute('role') === 'button';
    if (!clickable) continue;
    const label = [el.getAttribute('aria-label'), el.getAttribute('title'),
                   (el.innerText || el.textContent || '')].join(' ');
    if (want.test(label)) { const o = attrs(el); o.in_shadow = inShadow; out.cover_controls.push(o); }
  }
}
walk(document, false);
out.file_inputs = out.file_inputs.slice(0, 20);
out.cover_controls = out.cover_controls.slice(0, 30);
return out;
"""


def article_cover_evidence(driver) -> dict:
    """What the editor offers for a cover image, read without clicking anything.

    Reports every file input and every button/label whose own text names a cover, image, photo,
    upload, media or banner, each flagged `in_shadow` when it lives inside a shadow root, plus
    whether the shipped `attach_article_cover` chains resolve on the same page. A cover control the
    page shows but the shipped chains cannot see is the drift behind "Article cover upload control
    not found".
    """
    try:
        scan = driver.execute_script(_ARTICLE_COVER_SCAN_JS) or {}
    except Exception as e:
        scan = {"scan_error": f"{type(e).__name__}: {e}"[:200]}
    shipped = {}
    try:
        from cqc_lem.utilities.linkedin.article_editor import (
            _COVER_INPUT_LOCATORS,
            _COVER_TRIGGER_LOCATORS,
        )

        for key, chain in (("cover_input", _COVER_INPUT_LOCATORS),
                           ("cover_trigger", _COVER_TRIGGER_LOCATORS)):
            hits = []
            for _route, strategies in chain:
                for by, value in strategies:
                    try:
                        hits.append(len(driver.find_elements(by, value)))
                    except Exception:
                        hits.append(None)
            shipped[key] = hits
    except Exception as e:
        shipped["import_error"] = f"{type(e).__name__}: {e}"[:200]
    scan["shipped_chain_hits"] = shipped
    return scan


def probe_article_editor(driver, editor_url: str = "https://www.linkedin.com/article/new/",
                         sleep=time.sleep) -> dict:
    """#771/#804: open LinkedIn's article editor (read-only) and report which selector routes resolve
    for each publish step: title, body, next, publish. The editor is left untouched; nothing is typed,
    no control is clicked and nothing is published.

    Because nothing is clicked, only the EDITOR screen is ever rendered — so publish is graded
    UNKNOWN rather than MISSING (`on_editor_screen=True`). `buttons` records what WAS on the screen,
    which is what makes that grading checkable rather than assumed.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.linkedin.article_editor import article_editor_verdict, find_article_editor_elements

    wait = WebDriverWait(driver, 10)
    driver.get(editor_url)
    sleep(6)
    editor_map = find_article_editor_elements(driver, wait)
    verdict = article_editor_verdict(editor_map, on_editor_screen=True)
    for key, resolved in (("title", editor_map.title), ("body", editor_map.body),
                          ("next", editor_map.next_button), ("publish", editor_map.publish_button)):
        if resolved.element is not None:
            verdict[key]["element"] = element_evidence(resolved.element)
    verdict["url"] = getattr(driver, "current_url", editor_url)
    verdict["buttons"] = visible_button_labels(driver)
    verdict["cover_controls"] = article_cover_evidence(driver)
    return graded(verdict, article_editor_state(verdict), article_editor_reading(verdict))


def article_editor_state(verdict: Optional[dict]) -> str:
    """Three-state grade for one editor read. The screen's own buttons are the cross-check: an
    editor that rendered controls but resolved none of the publish steps is drift; a screen with no
    controls at all never rendered.
    """
    verdict = dict(verdict or {})
    if verdict.get("editor_ready"):
        return STATE_OK
    if not verdict.get("buttons"):
        return STATE_UNKNOWN
    return STATE_DRIFT


# The page's own subscriber label, matched the same way `_parse_subscriber_count` reads it — this
# is the cross-check, so it must see what the reader sees and nothing narrower.
_SUBSCRIBER_TEXT_RE = re.compile(r"[\d.,]+\s*[KkMm]?\s*subscriber", re.IGNORECASE)


def newsletter_page_state(reading: Optional[dict]) -> str:
    """Three-state grade for one newsletter-page read.

    The page's own "N subscribers" TEXT is the cross-check: `_read_newsletter_subscriber_count` is
    what `track_newsletter_subscribers` records growth from, so a page that visibly states a count
    the reader returns None for is the drift that turns the whole subscriber series into NULLs.
    """
    reading = dict(reading or {})
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if reading.get("page_subscriber_token") and reading.get("subscriber_count") is None:
        return STATE_DRIFT
    if reading.get("subscriber_count") is None and not reading.get("edition_titles"):
        return STATE_UNKNOWN
    return STATE_OK


def newsletter_page_verdict(reading: Optional[dict]) -> str:
    """One sentence naming what this newsletter read proves about the subscriber-count reader."""
    reading = dict(reading or {})
    state = newsletter_page_state(reading)
    if state == STATE_UNKNOWN and not str(reading.get("page_text") or "").strip():
        return "the newsletter page did not render (auth wall, challenge, or redirect) — re-run"
    if state == STATE_DRIFT:
        return (f"the page states '{reading.get('page_subscriber_token')}' but "
                f"_read_newsletter_subscriber_count returned None — every "
                f"track_newsletter_subscribers snapshot records NULL and the growth series flatlines")
    if state == STATE_UNKNOWN:
        return ("the page rendered but carries neither a subscriber label nor an edition list — "
                "nothing to ground; re-run against a newsletter URL")
    return (f"subscriber count {reading.get('subscriber_count')} and "
            f"{len(reading.get('edition_titles') or [])} edition title(s) read")


def probe_newsletter_page(driver, newsletter_url: str, sleep=time.sleep) -> dict:
    """Read a LinkedIn NEWSLETTER page — ours or a third party's — read-only (#1284).

    It runs the shipped subscriber reader and hands back the exemplar material an editorial audit
    needs: the newsletter's title, description, cadence label and its recent edition titles.

    Two jobs in one navigation. It grounds `_read_newsletter_subscriber_count`, the reader behind
    every `newsletter_subscriber_stats` row, against a page whose count is stated in the text. And
    it is how `docs/content-quality-audits/newsletter.md` names a REAL reference exemplar instead
    of falling back to a rubric — a third-party newsletter page is a public read, so nothing here
    touches the account beyond navigating to it.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.app.engagement.newsletter import _read_newsletter_subscriber_count

    wait = WebDriverWait(driver, 10)
    driver.get(newsletter_url)
    sleep(6)
    # The cross-check is only as good as the text it searches: LinkedIn renders the subscriber label
    # below the header on a narrow viewport, so a 1,200-char sample can miss a count the reader also
    # missed and grade the drift OK. Search wide, report narrow.
    full_text = page_text_sample(driver, limit=20000)
    reading = {"newsletter_url": newsletter_url,
               "url": getattr(driver, "current_url", newsletter_url),
               "page_text": full_text[:1200]}

    try:
        reading["subscriber_count"] = _read_newsletter_subscriber_count(driver, wait, newsletter_url)
    except Exception as e:
        reading["subscriber_count"] = None
        reading["reader_error"] = f"{type(e).__name__}: {e}"[:200]

    token = _SUBSCRIBER_TEXT_RE.search(full_text)
    reading["page_subscriber_token"] = token.group(0).strip() if token else None

    for key, locator in (("title", (By.TAG_NAME, "h1")),
                         ("description", (By.CSS_SELECTOR, "p"))):
        try:
            elements = driver.find_elements(*locator)
            reading[key] = next(((e.text or "").strip() for e in elements
                                 if (e.text or "").strip()), "")
        except Exception:
            reading[key] = ""

    try:
        anchors = driver.find_elements(By.CSS_SELECTOR, "a[href*='/pulse/']")
        titles, links, seen = [], [], set()
        for anchor in anchors:
            text = " ".join(((anchor.text or "").strip()).split())
            if not text or text in seen:
                continue
            seen.add(text)
            titles.append(text[:200])
            href = (anchor.get_attribute("href") or "").split("?")[0]
            if href and href not in links:
                links.append(href)
            if len(titles) >= 12:
                break
        reading["edition_titles"] = titles
        reading["edition_links"] = links[:12]
    except Exception as e:
        reading["edition_titles"] = []
        reading["edition_links"] = []
        reading["edition_error"] = f"{type(e).__name__}: {e}"[:200]

    return graded(reading, newsletter_page_state(reading), newsletter_page_verdict(reading))


def newsletter_edition_state(reading: Optional[dict]) -> str:
    """Two-state grade: the edition either rendered its article body or it did not.

    There is no production reader to disagree with here, so this surface is never `drift` — it is
    evidence for an editorial audit, and claiming drift against a page nobody's locator chain reads
    would be noise in the sweep.
    """
    reading = dict(reading or {})
    return STATE_OK if str(reading.get("body_sample") or "").strip() else STATE_UNKNOWN


def probe_newsletter_edition(driver, edition_url: str, sleep=time.sleep) -> dict:
    """Read ONE published newsletter edition (an article/pulse page), read-only (#1284).

    An audit scores a real exemplar's hook, structure and closing CTA against LEM's own editions.

    Read-only and deliberately shallow — it samples the rendered article text and counts its
    structural blocks. It grounds no production locator chain (LEM publishes editions, it does not
    read other people's), so it is not part of the sweep and never files a drift issue.
    """
    driver.get(edition_url)
    sleep(6)
    reading = {"edition_url": edition_url, "url": getattr(driver, "current_url", edition_url)}
    try:
        reading["title"] = next((((e.text or "").strip()) for e in
                                 driver.find_elements(By.TAG_NAME, "h1")
                                 if (e.text or "").strip()), "")
    except Exception:
        reading["title"] = ""
    try:
        article = driver.find_elements(By.TAG_NAME, "article")
        body = (article[0].text if article else
                driver.find_element(By.TAG_NAME, "body").text) or ""
    except Exception as e:
        body = ""
        reading["body_error"] = f"{type(e).__name__}: {e}"[:200]
    paragraphs = [p.strip() for p in body.split("\n") if p.strip()]
    reading.update({
        "body_chars": len(body),
        "body_words": len(re.findall(r"[A-Za-z][A-Za-z'-]*", body)),
        "paragraphs": len(paragraphs),
        "longest_paragraph_chars": max((len(p) for p in paragraphs), default=0),
        "body_sample": body[:1500],
        "closing_sample": body[-600:],
    })
    verdict = ("edition body read: "
               f"{reading['body_words']} words across {reading['paragraphs']} block(s)"
               if reading["body_sample"].strip() else
               "the edition did not render (auth wall, challenge, or redirect) — re-run")
    return graded(reading, newsletter_edition_state(reading), verdict)


# A post's own Comment action, by its visible label — "Comment" or "Comment on <name>'s post", never
# the "5 comments" count. The page-native half of the no-card cross-check below.
_COMMENT_CONTROL_LABEL_RE = re.compile(r"^comment(?:$|\s+on\b)", re.I)


def permalink_comment_state(reading: Optional[dict]) -> str:
    """Three-state grade for one permalink reading.

    The probe shipped without one, so every sweep summarised it as `unknown` while it was resolving
    a composer (#2400). `ok` is exactly what production needs: a card it would pick, a Comment action on it, and a
    composer that mounts. A card that rendered with a Comment action but no composer is the #966
    regression, so `drift`. No card at all is `drift` only when the page itself shows a Comment
    control the card walk missed — otherwise the page never rendered (or comments are off) and it
    grounds nothing.
    """
    reading = dict(reading or {})
    if not reading.get("cards_found"):
        shown = any(_COMMENT_CONTROL_LABEL_RE.match(str(label).strip())
                    for label in reading.get("visible_controls") or [])
        return STATE_DRIFT if shown else STATE_UNKNOWN
    if not reading.get("card_resolved"):
        # Only reachable when the top card provably belongs to another post. On the post's own
        # permalink that is a URN reader that lost the post — unless LinkedIn redirected elsewhere.
        wanted = str(reading.get("permalink_urn") or "").lower()
        landed = str(reading.get("url") or "").lower()
        return STATE_DRIFT if wanted and wanted in landed else STATE_UNKNOWN
    if not reading.get("comment_action") or not reading.get("composer"):
        return STATE_DRIFT
    return STATE_OK


def permalink_comment_verdict(reading: dict) -> str:
    """What one permalink reading proves about the #966 comment path.

    The failure this exists to catch is SILENT: the pre-SDUI composer XPaths could only time out, so
    profile-viewer and outreach-funnel comments died with a log line saying they "might not have
    worked". Anything short of a resolved composer here means production posts nothing.
    """
    reading = dict(reading or {})
    if not reading.get("cards_found"):
        return ("no card carrying a comment action rendered — production logs a FAILURE and posts "
                "nothing (comments may be restricted on this post, or the card walk has drifted)")
    if not reading.get("card_resolved"):
        return ("the top card belongs to a DIFFERENT post than the permalink — production "
                "refuses to comment rather than comment on a recommendation")
    # The top-card fallback is a working path, not a failure — say so, then grade what it reached.
    fallback = ("no card claimed the permalink's URN and the top card's URN is unreadable, so "
                "production falls back to the top card; "
                if reading.get("permalink_urn") and not reading.get("card_matched_urn") else "")
    if not reading.get("comment_action"):
        return fallback + "no Comment action on the resolved card — production cannot open a composer"
    if not reading.get("composer"):
        return (fallback + "Comment action clicked but no composer resolved for this card — "
                "production skips the post; this is the #966 failure mode returning")
    return fallback + "composer resolved on the permalink card — production would type and submit here"


def probe_permalink_comment(driver, post_url: str,
                            sleep: Callable[[float], None] = time.sleep) -> dict:
    """#966: open a post PERMALINK and report whether the comment path's card → comment action →
    composer chain resolves there — the surface `comment_on_post` runs on (profile-viewer engagement
    and the outreach funnel's COMMENT stage).

    Read-only in the sense `--probe-composer` already is: it clicks the post's own Comment button to
    make the composer mount, describes it, then presses Escape. Nothing is typed and nothing is
    submitted, so no comment is left. It never touches the reaction controls — `--reaction-probe`
    covers those.
    """
    from selenium.webdriver import ActionChains
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.app.engagement.feed import _COMMENT_ACTION_LOCATORS, _permalink_post_card, _post_composer_for_card
    from cqc_lem.utilities.linkedin.cards import (
        _FEED_POST_TEXT_SEL,
        _URN_RE,
        _card_for_textbox,
        _feed_post_urn_from_card,
    )
    from cqc_lem.utilities.selenium_util import click_first, find_first

    wait = WebDriverWait(driver, 10)
    driver.get(post_url)
    sleep(5)

    cards = []
    for box in driver.find_elements(By.CSS_SELECTOR, _FEED_POST_TEXT_SEL):
        try:
            card = _card_for_textbox(driver, box)
        except Exception:
            continue
        if card is not None:
            cards.append(card)

    m = _URN_RE.search(post_url or "")
    wanted = m.group(0).lower() if m else None
    chosen = _permalink_post_card(driver, post_url)
    reading = {"post_url": post_url,
               "url": getattr(driver, "current_url", post_url),
               "permalink_urn": wanted,
               # More than one is EXPECTED on a permalink page — LinkedIn stacks recommendations
               # under the post. This count is what makes the URN match worth having.
               "cards_found": len(cards),
               "top_card_urn": _feed_post_urn_from_card(cards[0], driver=driver) if cards else None,
               "card_resolved": chosen is not None,
               "card_matched_urn": bool(chosen is not None and wanted
                                        and _feed_post_urn_from_card(chosen, driver=driver) == wanted),
               "comment_action": None,
               "composer": None,
               # The live labels a re-grounding pass would be written from — a bare "not found" is
               # not re-groundable.
               "visible_controls": visible_button_labels(driver)}

    if chosen is not None:
        action = find_first(driver, wait, _COMMENT_ACTION_LOCATORS, "Comment action",
                            parent_element=chosen, required=False, visible_only=True, max_try=1)
        reading["comment_action"] = element_evidence(action) if action is not None else None
        if action is not None:
            click_first(driver, wait, _COMMENT_ACTION_LOCATORS, "Open comment composer",
                        parent_element=chosen, required=False, max_try=1)
            sleep(2)
            composer = _post_composer_for_card(driver, chosen)
            reading["composer"] = element_evidence(composer) if composer is not None else None
            try:
                ActionChains(driver).send_keys(Keys.ESCAPE).perform()
            except Exception:
                # Closing is courtesy only — nothing was typed, the driver is quit in main(), and a
                # failed Escape must not mask the evidence this probe exists to report.
                pass

    return graded(reading, permalink_comment_state(reading), permalink_comment_verdict(reading))


def roster_follow_verdict(reading: dict) -> str:
    """What one activity-page reading proves about the #962 follow lane.

    'unknown' is the finding that matters: production treats it as "do nothing", so a run that keeps
    reporting unknown on accounts you know you do not follow means the owner-named control has
    rotated and the lane has gone quiet — not that the roster is fully followed.
    """
    reading = dict(reading or {})
    state = reading.get("follow_state")
    if state == "following":
        return "already following — production would record this WITHOUT a click"
    if state == "not_following":
        label = (reading.get("control") or {}).get("aria_label") or (reading.get("control") or {}).get("text")
        return f"Follow control resolved ({label or '?'}) — a click would be attempted"
    if not reading.get("owner_name"):
        return ("page owner's name unreadable from the <title>, so there is nothing to anchor the "
                "label match on — production returns unknown and clicks nothing")
    if not reading.get("posts_on_page"):
        return ("no posts rendered — the page may not have loaded — production returns unknown "
                "and clicks nothing")
    return ("no control naming the page owner resolved — production returns unknown and clicks "
            "nothing")


def roster_follow_state(reading: Optional[dict]) -> str:
    """Three-state grade for one activity-page read. The posts on the page are the cross-check: a
    page that rendered the owner's activity but yielded no follow control is drift, while a page
    that rendered neither posts nor an owner name never loaded.
    """
    reading = dict(reading or {})
    if reading.get("follow_state") in ("following", "not_following"):
        return STATE_OK
    if not reading.get("owner_name") and not reading.get("posts_on_page"):
        return STATE_UNKNOWN
    if not reading.get("posts_on_page"):
        return STATE_UNKNOWN
    return STATE_DRIFT


def probe_roster_follow(driver, profile_url: str,
                        sleep: Callable[[float], None] = time.sleep) -> dict:
    """#962: open a roster target's recent-activity page and report whether the top-card follow
    control resolves, and which state it reads.

    STRICTLY read-only — it resolves the control and describes it. Nothing is clicked, so no account
    is followed by running this. That is the point: the clicker must not ship before a live run has
    shown that this resolver finds the right button on the real page.

    Each run also reports `urn_evidence` for the page's first post cards: the roster pass comments
    off this same page, and since 2026-10-07 every roster comment has keyed on the content hash
    (#2422), so this is the reading a new key-chain rung is grounded from.
    """
    from cqc_lem.app.engagement.feed import _activity_page_owner_name, _resolve_follow_control, _roster_activity_url
    from cqc_lem.utilities.linkedin.cards import _FEED_POST_TEXT_SEL

    url = _roster_activity_url(profile_url)
    driver.get(url)
    sleep(5)
    state, control = _resolve_follow_control(driver, profile_url)
    try:
        posts = len([b for b in driver.find_elements(By.CSS_SELECTOR, _FEED_POST_TEXT_SEL)
                     if b.is_displayed()])
    except Exception:
        posts = 0
    reading = {"profile_url": profile_url,
               "activity_url": url,
               "url": getattr(driver, "current_url", url),
               # `follow_state`, not `state`: every probe's `state` is now the three-state drift
               # grade (#1013), and the resolver's own following/not_following/unknown is a
               # different question that must not be collapsed into it.
               "follow_state": str(state),
               # The name the label match anchored on — the resolver only accepts controls that
               # carry it, so a wrong or empty name here explains an unknown above.
               "owner_name": _activity_page_owner_name(driver),
               "control": element_evidence(control) if control is not None else None,
               "posts_on_page": posts,
               # The live labels the next locator pass would be written from — a bare "not found"
               # is not re-groundable.
               "visible_controls": visible_button_labels(driver),
               "urn_evidence": roster_card_urn_evidence(driver),
               "activity_locators": recent_activity_locator_counts(driver)}
    return graded(reading, roster_follow_state(reading), roster_follow_verdict(reading))


# #2551: the candidate post-card locators on a `/recent-activity/` page. Declared HERE, not imported
# from the scrapper, because this script runs against the DEPLOYED image's `cqc_lem`: a reading must
# be possible before the chain it grounds has shipped. The first two are the scrapper's chain rungs.
_RECENT_ACTIVITY_CANDIDATES = (
    ("sdui_expandable_text", "[data-testid='expandable-text-box']"),
    ("legacy_update_text", ".update-components-text"),
    ("legacy_data_urn_container", "div[data-urn*='activity']"),
    ("feed_update_anchor", "a[href*='/feed/update/']"),
    ("urn_attr_activity", "[data-urn*='urn:li:activity'], [data-id*='urn:li:activity']"),
    ("listitem", "[role='listitem']"),
    ("article", "article"),
)
# Per card, AFTER `_strip_svg_path_data`. The 6000 this replaced cut a card off mid-SVG, inside its
# header (#2551): icon path data is most of a card's bytes and says nothing a fixture needs.
_RECENT_ACTIVITY_SAMPLE_CHARS = 30000
_RECENT_ACTIVITY_SAMPLE_CARDS = 3
_SVG_PATH_D_RE = re.compile(r'(<path\b[^>]*?)\sd="[^"]*"', re.IGNORECASE)
_FEED_UPDATE_ANCHOR_RE = re.compile(r"/feed/update/", re.IGNORECASE)
_ACTIVITY_URN_RE = re.compile(r"urn:li:(?:activity|ugcPost|share):\d+", re.IGNORECASE)


def _strip_svg_path_data(html: str) -> str:
    """Drop the `d="…"` geometry from every `<path>`: bytes with no selector value."""
    return _SVG_PATH_D_RE.sub(r"\1", html)


def _select_activity_samples(cards: list, limit: int = _RECENT_ACTIVITY_SAMPLE_CARDS) -> list:
    """Up to `limit` card sample strings: the first card, then one with NO `/feed/update/` anchor and
    no activity URN anywhere (#2574 is grounded from that shape), then the rest in page order.

    Each is path-stripped and capped at `_RECENT_ACTIVITY_SAMPLE_CHARS`. Never fabricates a card: a
    page whose cards all carry a URN simply has no bare sample.
    """
    cards = [c for c in cards if isinstance(c, str) and c]
    if not cards or limit < 1:
        return []
    bare = next((c for c in cards[1:]
                 if not _FEED_UPDATE_ANCHOR_RE.search(c) and not _ACTIVITY_URN_RE.search(c)), None)
    picked = [cards[0]]
    if bare is not None:
        picked.append(bare)
    picked.extend(c for c in cards[1:] if c is not bare)
    return [_strip_svg_path_data(c)[:_RECENT_ACTIVITY_SAMPLE_CHARS] for c in picked[:limit]]


# Every SDUI text box's card, climbed the way the scrapper climbs it: up while the ancestor
# still holds ONE post (Comment buttons when the page has any, else text boxes). Returns the distinct
# cards' outerHTML, in page order, so the next chain rung has fixtures.
_RECENT_ACTIVITY_SAMPLE_JS = r"""
const sel = arguments[0];
const boxes = Array.from(document.querySelectorAll(sel));
if (!boxes.length) return null;
const isComment = (b) => {
  const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
  return aria === 'comment' || aria.startsWith('comment on')
    || (b.textContent || '').trim().toLowerCase() === 'comment';
};
const comments = (root) =>
  Array.from(root.querySelectorAll("button, [role='button']")).filter(isComment).length;
const byComment = comments(document) > 0;
const out = [], seen = new Set();
for (const box of boxes) {
  let scope = box, el = box.parentElement, d = 0;
  while (el && el !== document.body && d < 15) {
    if ((byComment ? comments(el) : el.querySelectorAll(sel).length) > 1) break;
    scope = el; el = el.parentElement; d++;
  }
  if (seen.has(scope)) continue;
  seen.add(scope);
  out.push(scope.outerHTML);
}
return out;
"""


def recent_activity_locator_counts(driver) -> dict:
    """#2551: per-locator match counts for post cards on the open `/recent-activity/` page.

    Reads only. Each count is None when the lookup itself failed, never 0 — "could not ask" must not
    read as "the page has none". Also reports the distinct activity URNs anywhere in element
    attributes, the deployed scrapper's own parse when it carries `parse_recent_activity`, and one
    bounded card sample to write the unit fixture from.
    """
    counts: dict = {}
    for name, selector in _RECENT_ACTIVITY_CANDIDATES:
        try:
            counts[name] = len(driver.find_elements(By.CSS_SELECTOR, selector))
        except Exception:
            counts[name] = None
    reading: dict = {"locator_counts": counts}
    try:
        urns = driver.execute_script(
            "const re=/urn:li:(?:activity|ugcPost|share):\\d+/gi, s=new Set();"
            "for(const el of document.querySelectorAll('body *')){"
            "  for(const a of el.attributes){ for(const m of (a.value||'').matchAll(re)) s.add(m[0].toLowerCase()); }"
            "}return Array.from(s).length;")
        reading["distinct_attr_urns"] = urns if isinstance(urns, int) else None
    except Exception:
        reading["distinct_attr_urns"] = None
    try:
        sample = driver.execute_script(_RECENT_ACTIVITY_SAMPLE_JS, _RECENT_ACTIVITY_CANDIDATES[0][1])
        cards = _select_activity_samples(sample if isinstance(sample, list) else [])
        # `sample_card_html` stays the first card: the sweep and the #2551 notes read it by name.
        reading["sample_card_html"] = cards[0] if cards else None
        reading["sample_cards_html"] = cards
    except Exception:
        reading["sample_card_html"] = None
        reading["sample_cards_html"] = []
    try:
        from bs4 import BeautifulSoup

        from cqc_lem.utilities.linkedin import scrapper
        parse = getattr(scrapper, "parse_recent_activity", None)
        if parse is None:
            reading["deployed_chain"] = "absent — the deployed image predates #2551"
        else:
            posts, rung = parse(BeautifulSoup(driver.page_source, "html.parser"))
            reading["deployed_chain"] = {"rung": rung, "posts": len(posts),
                                         "dated": sum(1 for p in posts if p.get("posted"))}
    except Exception as e:
        reading["deployed_chain"] = f"error: {type(e).__name__}: {e}"[:200]
    return reading


# Enough cards to tell "this page carries no URN" from "one card did not"; each reading is bounded
# by `_CARD_URN_EVIDENCE_JS`'s own cap.
_ROSTER_URN_EVIDENCE_CARDS = 3


def roster_card_urn_evidence(driver, max_cards: int = _ROSTER_URN_EVIDENCE_CARDS) -> list:
    """#2422: `card_urn_evidence` for the first post cards on a roster target's activity page.

    Cards are resolved the way `comment_on_roster_posts` resolves them (`_card_for_textbox` over
    `_FEED_POST_TEXT_SEL`, skipping text boxes under 20 chars), so `key_source` is the key that pass
    would write. A card reached from a second text box (a reshare renders two) is read once, or one
    post could fill every slot. Reads attributes only.
    """
    from cqc_lem.utilities.linkedin.cards import _FEED_POST_TEXT_SEL, _card_for_textbox

    readings: list = []
    cards: list = []
    try:
        boxes = list(driver.find_elements(By.CSS_SELECTOR, _FEED_POST_TEXT_SEL))
    except Exception as e:
        return [{"error": f"card enumeration failed: {type(e).__name__}: {e}"[:200]}]
    for box in boxes:
        if len(readings) >= max_cards:
            break
        try:
            if len((box.text or "").strip()) < 20:
                continue
            card = _card_for_textbox(driver, box)
        except Exception:
            card = None
        if card is not None and card not in cards:
            cards.append(card)
            readings.append(card_urn_evidence(driver, card))
    return readings


# The recommendations read is NEW in #1007, so the DEPLOYED image this probe is piped into has no
# `_recommendation_reading` to drive — and a rebuilt reader that can only be grounded AFTER it merges
# is exactly how the dead ladder #1007 replaces survived a merge in the first place. Same posture as
# `feed_sort_chains` above: drive the SHIPPED read when the running image has one, carry an identical
# copy when it does not, and name which in the reading so a pre-merge pass is never mistaken for a
# reading against deployed code. `TestRecommendationReadCopy` fails the build if the copy drifts.
FALLBACK_RECOMMENDATION_ROWS_JS = r"""
const DATE = /(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s*\d{4}\b/;
const RAIL = /Who your viewers also viewed|People also viewed|Private to you/i;
const MAX_CLIMB = 15;
const root = document.querySelector('main') || document.body;
const slug = (a) => {
  const m = ((a.getAttribute('href') || '') || (a.href || '')).match(/\/in\/[^/?#]+/);
  return m ? decodeURIComponent(m[0]).toLowerCase() : '';
};
const anchors = [...root.querySelectorAll('a[href*="/in/"]')];
const rows = [];
const seen = new Set();
for (const anchor of anchors) {
  if (!slug(anchor)) continue;
  let block = anchor, hops = 0;
  while (block.parentElement && hops < MAX_CLIMB) {
    const parent = block.parentElement;
    if (parent === root || parent.tagName === 'BODY') break;
    const people = new Set([...parent.querySelectorAll('a[href*="/in/"]')].map(slug).filter(Boolean));
    if (people.size > 1) break;
    block = parent; hops++;
  }
  if (seen.has(block)) continue;
  seen.add(block);
  const text = block.innerText || '';
  if (!DATE.test(text) || RAIL.test(text)) continue;
  let name = '';
  for (const link of [anchor, ...block.querySelectorAll('a[href*="/in/"]')]) {
    const first = (link.innerText || '').split('\n').map(t => t.trim()).filter(Boolean)[0];
    if (first) { name = first; break; }
  }
  rows.push({href: anchor.href, name: name, text: text});
}
return {rows: rows,
        anchors: new Set(anchors.map(slug).filter(Boolean)).size,
        page_dated: DATE.test(root.innerText || '')};
"""

FALLBACK_RECOMMENDATION_RENDER_ATTEMPTS = 5


def _carried_recommendation_reading(driver) -> dict:
    """`_recommendation_reading`'s answer on an image that predates #1007 — same JS, same shape, and
    the same posture that a read which blows up is an EMPTY read, never a crashed probe.
    """
    empty = {"rows": [], "anchors": 0, "page_dated": False}
    try:
        reading = driver.execute_script(FALLBACK_RECOMMENDATION_ROWS_JS)
    except Exception:
        return empty
    if not isinstance(reading, dict):
        return empty
    return {"rows": [row for row in (reading.get("rows") or []) if isinstance(row, dict)],
            "anchors": int(reading.get("anchors") or 0),
            "page_dated": bool(reading.get("page_dated"))}


def recommendation_read() -> tuple:
    """(the read to drive, how many times to re-read an empty page, where both came from)."""
    try:
        from cqc_lem.app.engagement.outreach import _RECOMMENDATION_RENDER_ATTEMPTS, _recommendation_reading
    except ImportError:
        return (_carried_recommendation_reading, FALLBACK_RECOMMENDATION_RENDER_ATTEMPTS, "script")
    return (_recommendation_reading, _RECOMMENDATION_RENDER_ATTEMPTS, "image")


# The mentions cross-check (#1374), carried so a run against an image that predates it still grades
# the zero reading instead of reporting the same "empty or rotated, no way to tell" it did before.
FALLBACK_MENTION_TEXT_RE = re.compile(r"\b(mentioned|tagged)\s+you\b", re.IGNORECASE)


def _carried_mentions_page_native_count(driver) -> Optional[int]:
    """`_mentions_page_native_count`'s answer without the image.

    How many mention sentences the page renders itself, counted through no part of the card locator
    chain. None = unreadable.
    """
    for tag in ("main", "body"):
        try:
            root = driver.find_element(By.TAG_NAME, tag)
        except Exception:
            continue
        try:
            text = root.text
        except Exception:
            return None
        return len(FALLBACK_MENTION_TEXT_RE.findall(text)) if isinstance(text, str) else None
    return None


# Bounded on purpose — a handful of rows is enough to rewrite a locator, and this ships inside a
# report a human reads.
_MENTION_DOM_SCAN_CAP = 6

# What a mention notification CARD looks like without naming any of the anchors under suspicion.
# `_MENTION_CARD_LOCATORS` is the thing that has stopped matching, so a scan written in terms of it
# could only report that it does not match — which is already known. The one thing the page still
# provably renders is the sentence production requires of a card ("X mentioned you in …"), counted
# by `_mentions_page_native_count` through no part of the card chain, so that sentence is the
# anchor: find the deepest element carrying it and describe what it is nested in.
_MENTION_CARD_DOM_SCAN_JS = r"""
const CAP = arguments[0];
const SENTENCE = /\b(mentioned|tagged)\s+you\b/i;
const own = (el) => {
  let s = '';
  for (const n of el.childNodes) if (n.nodeType === 3) s += n.textContent;
  return s.trim();
};
const describe = (el) => ({
  tag: el.tagName.toLowerCase(),
  viewname: el.getAttribute('data-view-name') || '',
  testid: el.getAttribute('data-testid') || '',
  role: el.getAttribute('role') || '',
  aria: (el.getAttribute('aria-label') || '').slice(0, 60),
  componentkey: el.getAttribute('componentkey') ? 'yes' : '',
});
const out = {locator_hits: {}, view_names: [], testids: [], candidates: []};

// What the shipped rungs — and the obvious neighbours a rewrite would reach for — see right now.
const probes = {
  "main article[data-view-name='notification-card']": "main article[data-view-name='notification-card']",
  "main div[data-view-name='notification-card']": "main div[data-view-name='notification-card']",
  "body article[data-view-name='notification-card']": "body article[data-view-name='notification-card']",
  "body div[data-view-name='notification-card']": "body div[data-view-name='notification-card']",
  "main article": "main article",
  "main li": "main li",
  "main [data-view-name]": "main [data-view-name]",
  "body [data-view-name]": "body [data-view-name]",
  "main [data-testid]": "main [data-testid]",
  "main a[href*='/in/']": "main a[href*='/in/']",
  "body a[href*='/in/']": "body a[href*='/in/']",
  "main (landmark)": "main",
};
for (const [name, sel] of Object.entries(probes)) {
  try { out.locator_hits[name] = document.querySelectorAll(sel).length; }
  catch (e) { out.locator_hits[name] = 'selector error'; }
}

// The page's own vocabulary — the attribute values a new rung can be written from.
const tallyOf = (attr) => {
  const tally = {};
  for (const el of document.querySelectorAll('[' + attr + ']')) {
    const value = el.getAttribute(attr);
    if (!value) continue;
    tally[value] = (tally[value] || 0) + 1;
  }
  return Object.entries(tally).sort((a, b) => b[1] - a[1]).slice(0, 30)
    .map(([value, n]) => value + ' x' + n);
};
out.view_names = tallyOf('data-view-name');
out.testids = tallyOf('data-testid');

// The CONTAINER, anchored on the sentence rather than on the chain being graded: the deepest
// element whose own text says it, then every ancestor a rewritten rung could name.
const hosts = [];
for (const el of document.querySelectorAll('body *')) {
  if (hosts.length >= CAP) break;
  if (!SENTENCE.test(own(el))) continue;
  if (el.querySelector && [...el.querySelectorAll('*')].some(child => SENTENCE.test(own(child)))) continue;
  hosts.push(el);
}
for (const host of hosts) {
  const chain = [];
  let up = host;
  for (let d = 0; up && d < 10; d++, up = up.parentElement) {
    chain.push({
      depth: d,
      ...describe(up),
      profile_links: up.querySelectorAll("a[href*='/in/']").length,
      inner_len: (up.innerText || '').trim().length,
    });
  }
  out.candidates.push({sentence: own(host).slice(0, 120), chain: chain});
}
return out;
"""


def mention_card_dom_evidence(driver) -> dict:
    """A bounded description of what the mentions feed renders where the card chain looks (#2065).

    The weekly sweep graded this surface `drift` twice from the same reading — zero cards resolved
    while the page itself rendered mention sentences — and #1985's body fallback did not move it,
    so the chain has to be rewritten from the markup rather than guessed at again.

    Same posture as the comment-list and sort-control scans: read-only, bounded, and it swallows its
    own failure so a diagnostic can never cost the reading it rode in on.
    """
    try:
        return driver.execute_script(_MENTION_CARD_DOM_SCAN_JS, _MENTION_DOM_SCAN_CAP) or {}
    except Exception as e:  # noqa: BLE001 - a diagnostic must never break the run it rode in on
        return {"error": f"{type(e).__name__}: {e}"}


# `_mention_cards`' climb, carried so this branch's rebuilt card read can be graded against the live
# DOM BEFORE it merges — the running image predates it, and a reader that can only be grounded after
# it ships is exactly how the ladder it replaces shipped dead (#1007, now #2065).
FALLBACK_MENTION_CARDS_JS = r"""
const SENTENCE = /\b(mentioned|tagged)\s+you\b/i;
const SENTENCES = /\b(mentioned|tagged)\s+you\b/gi;
const MAX_CLIMB = 15;
const OWN = String(arguments[0] || '').toLowerCase();
const root = document.querySelector('main') || document.body;
if (!root) return [];
const slug = (a) => {
  const m = ((a.getAttribute('href') || '') || (a.href || '')).match(/\/in\/[^/?#]+/);
  const s = m ? decodeURIComponent(m[0]).toLowerCase() : '';
  return s === OWN ? '' : s;
};
const cards = [];
const seen = new Set();
for (const anchor of root.querySelectorAll('a[href*="/in/"]')) {
  if (!slug(anchor)) continue;
  let block = anchor, hops = 0;
  while (block.parentElement && hops < MAX_CLIMB) {
    const parent = block.parentElement;
    if (parent === root || parent.tagName === 'BODY') break;
    const people = new Set([...parent.querySelectorAll('a[href*="/in/"]')].map(slug).filter(Boolean));
    if (people.size > 1) break;
    if (((parent.innerText || '').match(SENTENCES) || []).length > 1) break;
    block = parent; hops++;
  }
  if (seen.has(block)) continue;
  seen.add(block);
  if (!SENTENCE.test(block.innerText || '')) continue;
  cards.push(block);
}
return cards;
"""


def _carried_mention_cards(driver, own_url: str = "") -> list:
    """`_mention_cards`' answer without the image.

    The shipped locator chain first, the carried climb after it, and a read that blows up is an
    EMPTY read rather than a crashed probe. `own_url` is the account's own profile, which the climb
    must not count as a second person on a card (#2426).
    """
    from cqc_lem.app.engagement.outreach import _MENTION_CARD_LOCATORS, _normalize_profile_url
    from cqc_lem.utilities.selenium_util import find_all_first

    cards = find_all_first(driver, _MENTION_CARD_LOCATORS)
    if cards:
        return cards
    match = re.search(r"/in/[^/?#]+", _normalize_profile_url(own_url or ""))
    try:
        found = driver.execute_script(FALLBACK_MENTION_CARDS_JS, match.group(0).lower() if match else "")
    except Exception:
        return []
    # `execute_script` answers whatever the page handed back; only a list of elements is a reading.
    return [card for card in found if card is not None] if isinstance(found, list) else []


def mention_cards_read() -> tuple:
    """(the card read to drive, where it came from).

    Both take `(driver, own_url=...)`. An image whose read predates #2426 has no `own_url`, so it
    would count the account's own link as a second person: the carried copy grades this branch.
    """
    try:
        from cqc_lem.app.engagement.outreach import _mention_cards
    except ImportError:
        return (_carried_mention_cards, "script")
    if "own_url" not in inspect.signature(_mention_cards).parameters:
        return (_carried_mention_cards, "script")
    return (_mention_cards, "image")


# `_MENTION_STAMP_RE`, carried for the same reason as the climb above: the running image dates a
# mention off the WHOLE card, so grading this branch's stamp-only read (#2142) before it ships needs
# the pattern here. Byte-identical to the shipped one, or it grounds a read nothing ships.
FALLBACK_MENTION_STAMP_PATTERN = (
    r"(?:^|[•·|])[ \t]*(\d{1,3}[ \t]*"
    r"(?:mo(?:nths?)?|min(?:utes?)?|h(?:ours?)?|d(?:ays?)?|w(?:eeks?)?|y(?:ears?)?|m))\s*\Z")
FALLBACK_MENTION_STAMP_FLAGS = re.IGNORECASE | re.MULTILINE


def _carried_mention_stamp(text: str) -> str:
    """`_mention_stamp`'s answer without the image: the card's own stamp, or '' to skip it."""
    match = re.search(FALLBACK_MENTION_STAMP_PATTERN, text or "", FALLBACK_MENTION_STAMP_FLAGS)
    return match.group(1) if match else ""


def mention_stamp_read() -> tuple:
    """(the mention stamp read to drive, where it came from)."""
    try:
        from cqc_lem.app.engagement.outreach import _mention_stamp
    except ImportError:
        return (_carried_mention_stamp, "script")
    return (_mention_stamp, "image")


def mentions_page_read() -> tuple:
    """(the mentions cross-check to drive, where it came from)."""
    try:
        from cqc_lem.app.engagement.outreach import _mentions_page_native_count
    except ImportError:
        return (_carried_mentions_page_native_count, "script")
    return (_mentions_page_native_count, "image")


def appreciation_verdict(reading: dict) -> str:
    """What one reading proves about an appreciation source (#968, rebuilt for #1007).

    'cards but nothing dated' is the finding that matters: production skips an undated card rather
    than thank a five-year-old recommendation, so a section that renders and never dates reads as
    "no recent recommendations" forever — a silently dead trigger, not an empty one.

    `page_dated` (recommendations only) is what finally separates the two zero readings the #1007
    grounding could not tell apart: a page that plainly renders "Month D, YYYY" while nothing
    resolves around it is drift, not an account nobody has recommended.
    """
    reading = dict(reading or {})
    cards = int(reading.get("cards") or 0)
    # Which code answered is part of the finding: a green pass driven by the carried copy grounds
    # THIS BRANCH's read against the live DOM (which is the point of running it before the merge),
    # not the reader currently deployed.
    note = (" [read carried by this script — the running image predates it]"
            if "script" in (reading.get("read_source"), reading.get("card_source"),
                            reading.get("stamp_source")) else "")
    if not cards and reading.get("page_dated"):
        return (f"ZERO cards resolved on a page that renders dated recommendations "
                f"({reading.get('profile_anchors') or 0} profile link(s) on it) — the card read has "
                f"rotated again and production is silently dead{note}")
    # The mentions half's own cross-check (#1374): the page's sentences, read through none of the
    # card locators, which is what finally splits its zero reading in two.
    lines = reading.get("page_mentions")
    if not cards:
        if lines:
            return (f"ZERO cards resolved while the page itself renders {lines} 'mentioned/tagged "
                    f"you' line(s) — the card locator chain has rotated and production is silently "
                    f"dead{note}")
        # An unreadable cross-check (None) grounds nothing, so it keeps the old two-way answer; a
        # page that read cleanly and rendered no sentence is the surface agreeing it is empty.
        if lines is None:
            return ("no cards resolved — either the surface is genuinely empty or the card locator "
                    f"chain has rotated; production sends nothing either way{note}")
        return ("no cards resolved and the page renders no 'mentioned/tagged you' line either — the "
                f"surface is genuinely empty, so production correctly sends nothing{note}")
    if not reading.get("dated"):
        return (f"{cards} card(s) resolved but none carried a readable date — production skips "
                f"every one of them, so this trigger is silently dead{note}")
    people = reading.get("people") or []
    return (f"{cards} card(s), {reading.get('dated')} dated, {len(people)} inside the "
            f"{reading.get('lookback_days')}-day window — production would thank those{note}")


def appreciation_page_evidence(reading: Optional[dict]) -> Optional[bool]:
    """Does the PAGE itself still show what the card read should have resolved?

    True = drift is provable, False = the page agrees the surface is empty, None = no independent
    cross-check was taken or it could not be read. Each surface answers through its own anchor —
    `page_dated` for recommendations (#1007), the page's mention sentences for mentions (#1374) —
    and neither is any part of the card chain it grades, which is the whole point.
    """
    reading = dict(reading or {})
    if "page_mentions" in reading:
        lines = reading.get("page_mentions")
        return None if lines is None else bool(lines)
    if "page_dated" in reading:
        return bool(reading.get("page_dated"))
    return None


def appreciation_state(reading: Optional[dict]) -> str:
    """Three-state grade for ONE appreciation surface. Cards that resolved but never date is the
    silently-dead trigger this probe exists to catch — drift.

    No cards at all is graded by the page-native cross-check, never by the card read alone: the page
    still showing what the chain missed is drift, the page agreeing it is empty is unknown (nothing
    was proved about the chain, so it is never filed as a defect), and an unreadable cross-check is
    unknown for the same reason it always was.
    """
    reading = dict(reading or {})
    if not int(reading.get("cards") or 0):
        return STATE_DRIFT if appreciation_page_evidence(reading) else STATE_UNKNOWN
    return STATE_OK if reading.get("dated") else STATE_DRIFT


def probe_appreciation_sources(driver, user_id: int, profile_url: str = "",
                               sleep: Callable[[float], None] = time.sleep) -> dict:
    """#968: read the two standing surfaces the recommendation + collaboration appreciation DMs are
    scraped from, and report what production would make of them.

    STRICTLY read-only, and it deliberately does NOT call the production scrapers — those are gated
    OFF by `APPRECIATION_SOURCES_ENABLED` precisely until this probe has grounded them, so the probe
    drives the same card reads (`_recommendation_reading` since #1007, `_mention_cards` since #2065
    — image copy when the running one has it, carried copy otherwise) and the same date parsers. Nothing is messaged:
    the ledger is only READ (`has_appreciation_touch`), never claimed.
    """
    from cqc_lem.app.engagement.outreach import (
        _MENTION_ACTOR_LOCATORS,
        _MENTION_TEXT_RE,
        _MENTIONS_URL,
        _card_person,
        _card_text,
        _mention_actor_name,
        _normalize_profile_url,
        _own_profile_url,
        _parse_recommendation_date,
        _parse_relative_age_days,
        appreciation_lookback_days,
    )
    from cqc_lem.utilities.db import has_appreciation_touch
    from cqc_lem.utilities.linkedin.helper import clean_person_name

    lookback = appreciation_lookback_days()
    # A mention card carries the whole quoted comment, so "2h" (the stamp) and "5m" (somebody's ARR)
    # are both in it, and an age read off the wrong one is how a two-year-old mention gets DMed as
    # today's. Production reads only the stamp (#2142); the probe drives that same read and reports
    # the exact token it returned as `age_read_from` — '' means the card was skipped as undated.
    mention_stamp, stamp_source = mention_stamp_read()

    def _read(url: str, read_cards, person_locators, age_of, event_type: str,
              require=None, name_of=None, page_native=None) -> dict:
        driver.get(url)
        sleep(5)
        read, card_source = read_cards
        own_norm = _normalize_profile_url(own or "")
        own_match = re.search(r"/in/[^/?#]+", own_norm)
        own_slug = own_match.group(0).lower() if own_match else ""
        # Production skips the account's own link and thanks the next one (#2426). An image whose
        # `_card_person` predates that would name the account itself, so it is only asked to when
        # it can.
        person_kwargs = ({"exclude": own_norm}
                         if "exclude" in inspect.signature(_card_person).parameters else {})
        cards = read(driver, own_url=own_norm)
        rows, dated = [], 0
        for card in cards:
            text = _card_text(card)
            if require is not None and not require(text):
                continue
            age_days = age_of(text)
            if age_days is not None:
                dated += 1
            person_url, name = _card_person(card, person_locators, **person_kwargs)
            # A mention card links the account it mentions (#2426), and production never thanks
            # the account itself.
            person_match = re.search(r"/in/[^/?#]+", person_url or "")
            is_self = bool(own_slug) and bool(person_match) and \
                person_match.group(0).lower() == own_slug
            # Same fallback production uses, so a blank `name` here means the DM really would say
            # "Hi there" — not that the probe read the card differently.
            if not name and name_of is not None:
                name = name_of(text)
            rows.append({"profile_url": person_url, "name": name,
                         "age_days": None if age_days is None else round(age_days, 2),
                         "is_self": is_self,
                         "age_read_from": mention_stamp(text),
                         "in_window": age_days is not None and age_days <= lookback,
                         # Already thanked = production skips it even when everything else resolves.
                         "already_thanked": bool(person_url) and has_appreciation_touch(
                             user_id, person_url, event_type),
                         "text": (text or "")[:160]})
        reading = {"url": url, "current_url": getattr(driver, "current_url", url),
                   "lookback_days": lookback, "cards": len(rows), "dated": dated,
                   # Which code resolved the cards, for the same reason the recommendations half
                   # names its own read: a green pass driven by the carried copy grounds THIS
                   # BRANCH, not the reader currently deployed.
                   "card_source": card_source,
                   "stamp_source": stamp_source,
                   "people": [r for r in rows if r["in_window"] and r["profile_url"]
                              and not r["already_thanked"] and not r["is_self"]],
                   "rows": rows[:10]}
        if page_native is not None:
            # Taken on EVERY run, not only a zero one: the count is what makes a green reading
            # evidence that the chain sees what the page shows, rather than that it saw something.
            read, source = page_native
            reading["page_mentions"] = read(driver)
            reading["crosscheck_source"] = source
        return graded(reading, appreciation_state(reading), appreciation_verdict(reading))

    def _read_recommendations(own: str) -> dict:
        """The recommendations half reads its OWN way since #1007: the page has no list items, no
        `<time>` and no `data-view-name`, so production resolves a card by climbing from each `/in/`
        anchor to the block that carries its date line. Drive that same read here — from the running
        image when it has one, from the carried copy when it predates the rebuild.
        """
        url = f"{own}/details/recommendations/"
        driver.get(url)
        sleep(5)
        read, attempts, read_source = recommendation_read()
        # Mirror production's render poll: an SDUI page still painting reads exactly like an account
        # nobody has recommended, which is the confusion this whole probe exists to end.
        reading = {"rows": [], "anchors": 0, "page_dated": False}
        for attempt in range(max(1, attempts)):
            reading = read(driver)
            if reading["rows"] or reading["page_dated"]:
                break
            if attempt + 1 < attempts:
                sleep(2)
        # Production never thanks the account itself, so a block that resolved around one of the
        # page's OWN /in/ links is not a person the probe may report as thankable either.
        own_norm = _normalize_profile_url(own)
        rows = []
        for row in reading["rows"]:
            text = row.get("text") or ""
            age_days = _parse_recommendation_date(text)
            person_url = _normalize_profile_url(row.get("href") or "")
            rows.append({"profile_url": person_url,
                         "is_self": bool(own_norm) and person_url == own_norm,
                         "name": clean_person_name(row.get("name") or ""),
                         "age_days": None if age_days is None else round(age_days, 2),
                         "in_window": age_days is not None and age_days <= lookback,
                         "already_thanked": bool(person_url) and has_appreciation_touch(
                             user_id, person_url, "recommendation_received"),
                         "text": text[:160]})
        out = {"url": url, "current_url": getattr(driver, "current_url", url),
               "lookback_days": lookback, "cards": len(rows),
               "dated": sum(1 for r in rows if r["age_days"] is not None),
               # The two numbers that tell an empty section apart from a rotated read.
               "profile_anchors": reading["anchors"], "page_dated": reading["page_dated"],
               "read_source": read_source,
               "people": [r for r in rows if r["in_window"] and r["profile_url"]
                          and not r["already_thanked"] and not r["is_self"]],
               "rows": rows[:10]}
        # Stamped through `graded` like every other probe reading: this half printed a verdict but
        # never a `state`, so `worst_state` below dropped it (a None is not in `_STATE_RANK`) and a
        # recommendations chain whose own verdict says "production is silently dead" left the report
        # reading `unknown` — invisible to the sweep, which files from the state.
        return graded(out, appreciation_state(out), appreciation_verdict(out))

    own = _own_profile_url(driver, user_id) if not profile_url else profile_url.rstrip("/")
    report = {"own_profile_url": own}
    if own:
        report["recommendations_received"] = _read_recommendations(own)
    else:
        report["recommendations_received"] = {
            "state": STATE_UNKNOWN,
            "verdict": "own profile URL unresolved — production skips the recommendations scan"}
    report["mentions"] = _read(_MENTIONS_URL, mention_cards_read(), _MENTION_ACTOR_LOCATORS,
                               lambda t: _parse_relative_age_days(mention_stamp(t)), "collaboration",
                               require=lambda t: bool(_MENTION_TEXT_RE.search(t or "")),
                               name_of=_mention_actor_name, page_native=mentions_page_read())
    # Taken while the driver is still ON the mentions page, and only when the walk came back empty:
    # a chain that resolved needs no rewriting, and the scan is the only thing in this report a
    # rewrite can be written FROM (#2065).
    if not report["mentions"].get("cards"):
        report["mentions"]["dom_evidence"] = mention_card_dom_evidence(driver)
    # Two INDEPENDENT surfaces, one report (#1980): a dead recommendations trigger is never hidden
    # by a healthy mentions feed (drift still wins), but a mentions feed that is legitimately empty
    # forever must not pin the whole probe to `unknown` when recommendations just proved itself ok.
    sections = (report["recommendations_received"], report["mentions"])
    return graded(report, independent_surfaces_state([s.get("state") for s in sections]),
                  " | ".join(f"{name}: {section.get('verdict')}"
                             for name, section in (("recommendations", sections[0]),
                                                   ("mentions", sections[1]))))


# LinkedIn's own "there is nothing here" copy on the sent-invitation manager. Matching one of these
# is what tells an EMPTY account apart from rotated row anchors: both resolve zero rows, so without
# the page's own words a clean account and a dead selector produce the same report — which is the
# reading the first live run of this probe came back with (PR #983).
#
# Every alternative carries its OWN negation, deliberately: a pattern loose enough to match "You have
# 3 pending invitations" would report an empty state on a page that is full of rows the anchors
# missed — a false clean bill of health on exactly the drift this probe exists to catch.
_SENT_EMPTY_STATE_RE = re.compile(
    r"\bno (?:pending |sent |new )?invitations?\b"
    r"|\bhaven'?t sent any (?:pending )?invitations?\b"
    r"|\bnothing to see here\b", re.IGNORECASE)


def sent_invite_empty_state(page_text: Optional[str]) -> Optional[str]:
    """The empty-state phrase the page rendered, or `None`.

    `None` is not "the account has invites" — it is "the page never said it was empty", which is
    exactly the case that must NOT be read as a clean account.
    """
    match = _SENT_EMPTY_STATE_RE.search(str(page_text or ""))
    return match.group(0).strip() if match else None


def sent_invites_verdict(reading: dict) -> str:
    """What one invitation-manager reading proves about the #969 withdrawal lane.

    The lane ships OFF and cannot be turned on honestly until this says rows resolved AND their sent
    dates parsed: production skips every row it cannot age, so "0 rows" and "rows, none dated" both
    mean the lane would run every night and withdraw nothing — which is the stub it replaced.

    Zero rows has THREE readings and they are not interchangeable — an empty account, rotated
    anchors, and a page that never rendered. The page's own text is what separates them; a report
    that cannot tell them apart grounds nothing.
    """
    reading = dict(reading or {})
    rows = int(reading.get("rows_seen") or 0)
    if not rows:
        empty_state = reading.get("empty_state")
        if empty_state:
            return (f"no rows, and the page rendered its own empty state ({empty_state!r}) — this "
                    f"account has nothing outstanding. The row anchors are UNTESTED, not proven "
                    f"broken: re-probe once an invite is actually pending, before enabling the lane")
        if not str(reading.get("page_text") or "").strip():
            return ("no rows AND no page text — the invitation manager did not render at all "
                    "(signed out, redirected, or the read raced the load). This reading grounds "
                    "nothing; re-run it")
        return ("no pending-invite rows resolved and no empty-state copy on the page — either this "
                "account has none outstanding, or the row anchors (a Withdraw control above an "
                "/in/ link) have moved. Check `page_text` / `visible_controls` against the page")
    dated = int(reading.get("dated") or 0)
    if not dated:
        return (f"{rows} row(s) resolved but NOT ONE carried a readable 'Sent ... ago' stamp — "
                f"production ages nothing and withdraws nothing. `sample_text` is what the next "
                f"parser pass should be written from")
    mismatch = int(reading.get("entity_mismatch") or 0)
    if mismatch >= rows:
        return (f"{rows} row(s) resolved but EVERY Withdraw control names a person its own row does "
                f"not — production refuses all of them, so nothing is withdrawn. The label wording "
                f"moved; re-ground it from `rows[].label_name` before enabling the lane")
    stale = int(reading.get("stale_at_threshold") or 0)
    suffix = (f"; {mismatch} row(s) refused because the control named someone else"
              if mismatch else "")
    return (f"{rows} row(s) resolved, {dated} dated, {stale} at/over the {reading.get('threshold_days')}"
            f"-day threshold — production would attempt that many (bounded by the daily budget)"
            f"{suffix}")


def sent_invites_state(reading: Optional[dict]) -> str:
    """Three-state grade for one invitation-manager read. Zero rows has THREE readings and the
    page's own words are what separate them: its rendered empty state means the account really has
    nothing outstanding (ok), no text at all means the page never rendered (unknown), and a page
    full of prose that yielded no rows is the anchors having moved (drift).
    """
    reading = dict(reading or {})
    rows = int(reading.get("rows_seen") or 0)
    if rows:
        if not int(reading.get("dated") or 0):
            return STATE_DRIFT
        # Rows that resolve and date but whose control names the wrong person are refused by
        # production — the lane withdraws nothing, which is drift, not a healthy read.
        return STATE_DRIFT if int(reading.get("entity_mismatch") or 0) >= rows else STATE_OK
    if reading.get("empty_state"):
        return STATE_OK
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    return STATE_DRIFT


def probe_sent_invites(driver, threshold_days: Optional[int] = None,
                       sleep: Callable[[float], None] = time.sleep) -> dict:
    """#969: open the sent-invitation manager and report which pending rows resolve, what their
    "Sent ... ago" stamps parse to, and how many the threshold would call stale.

    STRICTLY read-only — it resolves rows and describes them. **Nothing is withdrawn by running
    this**, which is the point: withdrawing is one-way (LinkedIn blocks re-inviting the same person
    for weeks), so the clicker must not be switched on before a live run has shown that these
    anchors find the real rows and that their dates parse.

    It also samples the page's own text, because zero rows is otherwise undecidable: an account with
    nothing outstanding and a rotated row anchor report the same zero, and only the rendered empty
    state says which one this run looked at.
    """
    from cqc_lem.utilities.linkedin.stale_invites import (
        SENT_INVITATIONS_URL,
        _load_more_rows,
        read_pending_invites,
        stale_after_days,
    )

    threshold = int(threshold_days if threshold_days is not None else stale_after_days())
    driver.get(SENT_INVITATIONS_URL)
    sleep(4)
    expansions = _load_more_rows(driver, sleep=sleep)
    invites = read_pending_invites(driver)
    dated = [i for i in invites if i["age_days"] is not None]
    reading = {"url": getattr(driver, "current_url", SENT_INVITATIONS_URL),
               "threshold_days": threshold,
               "expansions": expansions,
               "rows_seen": len(invites),
               "dated": len(dated),
               "unreadable": len(invites) - len(dated),
               "stale_at_threshold": len([i for i in dated if i["age_days"] >= threshold]),
               "oldest_days": max((i["age_days"] for i in dated), default=None),
               # A control whose label names someone its own row does not is refused by production
               # (#1006). Reported because it is the one reading that says the LABEL moved rather
               # than the row anchor — the two look identical from a row count alone.
               "entity_mismatch": sum(1 for i in invites if not i.get("entity_ok", True)),
               "labelled_controls": sum(1 for i in invites if i.get("label_name")),
               # The rows as production read them, plus the raw card text a re-grounding pass would
               # rewrite the parser from. A bare "not found" is not re-groundable.
               "rows": [{"name": i["name"], "profile_url": i["profile_url"],
                         "age_days": i["age_days"],
                         "label_name": i.get("label_name", ""),
                         "entity_ok": i.get("entity_ok", True),
                         "control": element_evidence(i["control"]) if i["control"] is not None
                         else None}
                        for i in invites[:10]],
               "sample_text": [i["text"][:240] for i in invites[:3]],
               # The page's own words. Zero rows is ambiguous without them — an account with nothing
               # outstanding and a rotated row anchor both report zero — and the empty state is the
               # only thing on the page that says which one this run is looking at.
               "page_text": page_text_sample(driver),
               "visible_controls": visible_button_labels(driver)}
    reading["empty_state"] = sent_invite_empty_state(reading["page_text"])
    return graded(reading, sent_invites_state(reading), sent_invites_verdict(reading))


# ─────────────────────────── connect invite dialog (#1012 / #1013) ───────────────────────────
# The rail hazard, as a pure function. Every "Invite <someone> to connect" control on a profile
# page is enumerated and attributed: the ones naming somebody other than the target are the
# "More profiles for you" rail, and clicking one sends a connection request to a stranger.
_INVITE_LABEL_RE = re.compile(r"invite\s+(.+?)\s+to\s+connect", re.IGNORECASE)
# What the profile says when there is already an invite outstanding — no dialog renders for those,
# which is an EXPECTED outcome and must not be graded as the locators having rotated.
_CONNECT_PENDING_RE = re.compile(r"\bpending\b|\binvitation sent\b|\bwithdraw invitation\b",
                                 re.IGNORECASE)

# What the page says when the ACCOUNT, not the profile, is why no dialog rendered. Kept deliberately
# separate from `_CONNECT_PENDING_RE`: "pending" is a per-profile fact and the operator's next move
# is to probe a different profile, while a limit is an account fact and probing another profile will
# say exactly the same thing forever. Folding the two together would make one restricted account read
# as twenty profiles with outstanding invites.
_INVITE_LIMIT_RE = re.compile(
    r"weekly invitation limit"
    r"|reached the (?:weekly )?limit"
    r"|maximum number of invitations"
    r"|you(?:'|’)?ve (?:used all|reached) your invitation"
    r"|no invitations? (?:left|remaining)"
    r"|try again (?:in|next week)",
    re.IGNORECASE)
_ACCOUNT_RESTRICTED_RE = re.compile(
    r"we(?:'|’)?ve restricted your account"
    r"|your account has been (?:temporarily )?restricted"
    r"|temporarily restricted",
    re.IGNORECASE)


def invite_limit_signal(text: Optional[str]) -> str:
    """`""` | `"weekly_limit"` | `"restricted"` — which account-level wall the page names, if any.

    Order matters: a restriction notice frequently also mentions invitations, and "restricted" is the
    heavier operator action, so it is asked first.
    """
    body = str(text or "")
    if _ACCOUNT_RESTRICTED_RE.search(body):
        return "restricted"
    if _INVITE_LIMIT_RE.search(body):
        return "weekly_limit"
    return ""


# Every interactive control in the profile's TOP CARD, and every one in `main` outside it. Two
# reasons this cannot be `visible_button_labels`: that helper enumerates `By.TAG_NAME, "button"`
# only — a `div[role="button"]` Connect is invisible to it, the same blind spot already recorded for
# the feed sort control — and it flattens the page, so it cannot say whether a control belongs to the
# target or to the "More profiles for you" rail. The in/out split IS the #1012 attribution evidence.
#
# Read-only: no `.click(`, no `.value=`, so `script_is_interactive` lets it through unchanged.
_TOP_CARD_CONTROLS_JS = r"""
const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
const shown = (el) => !!(el.offsetParent || el.getClientRects().length);
const root = document.querySelector('main') || document.body;
const h1 = root.querySelector('h1');
// The top card is the nearest ancestor of the name that also carries an action control — the same
// climb `_card_for_textbox` makes, capped so a miss can never walk out to <body>.
let card = null;
if (h1) {
  let node = h1;
  for (let i = 0; i < 8 && node && node !== root; i++) {
    node = node.parentElement;
    if (!node) { break; }
    if (node.querySelector("button, a[href], [role='button'], [role='link']")) { card = node; break; }
  }
}
const describe = (el, inCard) => ({
  tag: el.tagName.toLowerCase(),
  role: el.getAttribute('role') || '',
  aria: norm(el.getAttribute('aria-label')).slice(0, 120),
  text: norm(el.textContent).slice(0, 80),
  href: (el.getAttribute('href') || '').slice(0, 160),
  testid: el.getAttribute('data-testid') || '',
  in_top_card: inCard,
});
const SEL = "button, a, [role='button'], [role='link']";
const out = [];
const inCard = new Set();
if (card) {
  for (const el of card.querySelectorAll(SEL)) {
    if (!shown(el)) { continue; }
    inCard.add(el);
    out.push(describe(el, true));
    if (out.length >= 40) { break; }
  }
}
let outside = 0;
for (const el of root.querySelectorAll(SEL)) {
  if (inCard.has(el) || !shown(el)) { continue; }
  const d = describe(el, false);
  if (!d.aria && !d.text) { continue; }
  out.push(d);
  if (++outside >= 30) { break; }
}
return {found_top_card: !!card, owner_name: h1 ? norm(h1.textContent).slice(0, 120) : '',
        controls: out};
"""


def top_card_controls(driver) -> dict:
    """The profile's controls, attributed to the top card or to the rest of `main`.

    `{found_top_card, owner_name, controls[]}`. Best-effort: an empty reading claims nothing.
    """
    try:
        reading = driver.execute_script(_TOP_CARD_CONTROLS_JS) or {}
    except Exception as e:
        return {"found_top_card": False, "owner_name": "", "controls": [],
                "error": f"{type(e).__name__}: {e}"}
    reading.setdefault("found_top_card", False)
    reading.setdefault("owner_name", "")
    reading.setdefault("controls", [])
    return reading


def _norm_person(name: Optional[str]) -> str:
    return " ".join(re.sub(r"[^a-z ]+", " ", str(name or "").lower()).split())


def invite_control_names(labels) -> list:
    """The person each 'Invite … to connect' control names, in order."""
    out = []
    for label in labels or []:
        match = _INVITE_LABEL_RE.search(str(label or ""))
        if match:
            out.append(match.group(1).strip())
    return out


def rail_invite_hazards(labels, target_name: str = "") -> list:
    """The invite controls that name someone OTHER than the target — the #1012 wrong-person hazard.

    With no target name, EVERY invite control is a hazard: a control we cannot attribute is
    precisely the one production must never click.
    """
    target = _norm_person(target_name)
    hazards = []
    for named in invite_control_names(labels):
        person = _norm_person(named)
        if not target or not (person in target or target in person):
            hazards.append(named)
    return hazards


def classify_connect_controls(controls, owner_name: str = "") -> dict:
    """Split the top-card capture into `{owner, hazard, unattributed}`.

    The richer superset of `rail_invite_hazards`, which stays exactly as it is — that function is the
    existing tested contract and production's third route is built against THIS one. Rules, and the
    reason each is what it is:

    * a control whose label is exactly `Connect` names nobody, so inside the top card it can only be
      the page owner's — `owner`;
    * `Invite <X> to connect` where `<X>` matches the owner — `owner`;
    * a label naming anyone else — `hazard`. That is the #1012 control, and it is on the page today;
    * a label naming somebody while the owner name is UNREADABLE, or a bare `Connect` outside the top
      card — `unattributed`. Neither can be attributed, and a control we cannot attribute is
      precisely the one production must never click.

    `controls` are the dicts `top_card_controls` returns; plain label strings are accepted too and
    read as having no card scope.
    """
    owner = _norm_person(owner_name)
    out = {"owner": [], "hazard": [], "unattributed": []}
    for control in controls or []:
        if isinstance(control, dict):
            label = str(control.get("aria") or control.get("text") or "").strip()
            in_card = bool(control.get("in_top_card"))
        else:
            label, in_card = str(control or "").strip(), False
        if not label:
            continue
        match = _INVITE_LABEL_RE.search(label)
        if match:
            named = _norm_person(match.group(1))
            if not owner:
                out["unattributed"].append(label)
            elif named and (named in owner or owner in named):
                out["owner"].append(label)
            else:
                out["hazard"].append(label)
            continue
        if normalise_label(label) == "connect":
            out["owner" if in_card else "unattributed"].append(label)
    return out


# The More menu, dumped rather than driven. Opening it is PERMITTED by the read-only guard — `more`
# matches none of `_SUBMIT_LABEL_PATTERNS` — but clicking what is inside is not: `^connect$` and
# `\binvite\b.*\bto connect\b` both match, `_refuse` raises `ReadOnlyViolation`, and that is never
# caught internally, so a single click on the menu item would kill the run and report nothing. The
# items are therefore ENUMERATED, never pressed.
_MENU_ITEMS_JS = r"""
const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
const shown = (el) => !!(el.offsetParent || el.getClientRects().length);
const seen = new Set();
const out = [];
const SEL = "[role='menuitem'], [role='menu'] a, [role='menu'] button, [role='menu'] [role='button']";
for (const el of document.querySelectorAll(SEL)) {
  if (seen.has(el) || !shown(el)) { continue; }
  seen.add(el);
  out.push({tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || '',
            aria: norm(el.getAttribute('aria-label')).slice(0, 120),
            text: norm(el.textContent).slice(0, 80),
            href: (el.getAttribute('href') || '').slice(0, 200)});
  if (out.length >= 25) { break; }
}
return out;
"""


def _custom_invite_anchors(driver) -> list:
    """Every `custom-invite` href already in the DOM, without opening anything.

    The free half of the menu reading: a non-zero answer says the menu route's target still exists,
    which the shipped `_CONNECT_MENU_ITEM_LOCATORS` may nonetheless be missing. Menus render lazily,
    so zero here is not evidence of absence — that is what opening the menu is for.
    """
    try:
        return [str(href)[:200] for href in driver.execute_script(
            "return Array.from(document.querySelectorAll('a[href*=\"custom-invite\"]'))"
            ".map((a) => a.getAttribute('href'));") or []]
    except Exception:
        return []


def probe_more_menu_items(driver, wait, sleep=time.sleep) -> dict:
    """Open the profile top card's More menu and describe every item in it.

    Nothing is clicked except the menu TRIGGER, and the menu is closed with Escape.
    """
    from cqc_lem.app.engagement.invites import _PROFILE_MORE_MENU_LOCATORS
    from cqc_lem.utilities.selenium_util import click_first

    reading = {"opened_more_menu": False, "menu_items": [], "trigger": None}
    trigger = click_first(driver, wait, _PROFILE_MORE_MENU_LOCATORS, "Profile More menu",
                          required=False, warn_on_miss=False, max_try=1, use_action_chain=True)
    if trigger is None:
        # The SHIPPED locators missed the trigger — that IS the finding, so it is recorded rather
        # than worked around with a locator this probe invented.
        return reading
    reading["trigger"] = element_evidence(trigger)
    reading["opened_more_menu"] = True
    sleep(2)
    try:
        reading["menu_items"] = driver.execute_script(_MENU_ITEMS_JS) or []
    except Exception as e:
        reading["menu_items_error"] = f"{type(e).__name__}: {e}"
    reading["menu_open_controls"] = visible_button_labels(driver)
    reading["menu_open_copy"] = page_copy_sections(driver)
    reading["custom_invite_anchors_menu_open"] = _custom_invite_anchors(driver)
    try:
        from selenium.webdriver.common.keys import Keys

        # Escape is the one keystroke the guard allows: `typed_characters` reads private-use code
        # points as no typed text at all.
        trigger.send_keys(Keys.ESCAPE)
    except Exception:
        # Closing the menu is courtesy only — the driver is quit right after in main(), and a
        # failed Escape must not mask the menu items this probe exists to report.
        pass
    return reading


def connect_entry_points(reading: Optional[dict]) -> list:
    """Which of production's own entry points into the Connect dialog resolved on the profile page.

    Resolved, never clicked: the direct top-card Connect control (#1734), the More menu (production's
    fallback, routes 2-3), and any `custom-invite` anchor already in the DOM. These are the controls
    the invite lane actually clicks, so they are what a read-only sweep can grade (#2224).
    """
    reading = dict(reading or {})
    found = []
    if reading.get("direct_connect_present"):
        found.append("direct_connect")
    if reading.get("more_menu_present"):
        found.append("more_menu")
    if reading.get("custom_invite_anchors") or reading.get("custom_invite_anchors_menu_open"):
        found.append("custom_invite_anchor")
    return found


def _profile_rendered_owner(reading: dict) -> bool:
    owner = _norm_person(reading.get("owner_name"))
    return bool(owner) and owner != "linkedin"


def connect_dialog_state(reading: Optional[dict]) -> str:
    """Three-state grade for one connect-dialog read (#2224).

    `ok` when the dialog itself rendered (a manual `--connect-dialog` run can still see that) or when
    any of production's entry points into it resolved on the profile page (`connect_entry_points`).
    The custom-invite URL's own render (`invite_page_text`) is evidence only: that `driver.get` is the
    known-dead route-4 fallback (#1807, `docs/sdui-selenium-notes.md`) and renders nothing, and every
    route production actually uses is a CLICK the read-only guard refuses — so grading the URL route
    left this surface `unknown` every week.

    `drift` only when the profile rendered its owner and none of the entry points resolved. A profile
    that never rendered, an invite already pending, a 1st-degree connection (no Connect on offer) or
    an account-level wall grounds nothing about selectors and stays `unknown`.

    Deliberately still THREE states. `scripts/sdui_drift_issues.py` files only on `drift`, so the
    grade is a contract with the weekly sweep, not a description.
    """
    reading = dict(reading or {})
    if reading.get("dialog_present") or connect_entry_points(reading):
        return STATE_OK
    if not _profile_rendered_owner(reading):
        return STATE_UNKNOWN
    if reading.get("invite_pending") or reading.get("first_degree"):
        return STATE_UNKNOWN
    if reading.get("restriction"):
        # An account LinkedIn has walled grounds nothing about selectors: every profile reads the
        # same, and grading it `drift` files a code defect against working locators. `unknown` is the
        # honest answer and `sdui_drift_issues.py` correctly files nothing on it.
        return STATE_UNKNOWN
    return STATE_DRIFT


def connect_dialog_verdict(reading: Optional[dict]) -> str:
    reading = dict(reading or {})
    hazards = reading.get("rail_hazards") or []
    tail = (f" WARNING: {len(hazards)} 'Invite … to connect' control(s) on this page name someone "
            f"else ({hazards[:3]}) — never click one." if hazards else "")
    state = connect_dialog_state(reading)
    if state == STATE_OK and reading.get("dialog_present"):
        # An absent note affordance is NOT drift on its own — a spent personalized-invite quota
        # hides it, and production treats that as the expected bare-invite fallback (#1039). It is
        # reported here because this probe is the only place the two readings can be told apart.
        # `is False` deliberately: a reading that never looked (None) must claim nothing.
        note = (" NOTE: no Add-a-note control on this dialog — production sends the invite bare and "
                "logs that at DEBUG (#1039); read it as selector rot only if this account still has "
                "personalized invites left."
                if reading.get("note_affordance_present") is False else "")
        return f"the custom-invite URL rendered the Connect dialog's own controls.{note}{tail}"
    if state == STATE_OK:
        return (f"production's entry point(s) into the Connect dialog resolved on the profile page "
                f"({', '.join(connect_entry_points(reading))}) — resolved, never clicked; the dialog "
                f"itself stays unit-tested (#2224).{tail}")
    if not _profile_rendered_owner(reading):
        return (f"the profile page never rendered its owner, so no entry point can be graded — "
                f"re-run against a profile that loads.{tail}")
    if reading.get("invite_pending"):
        return (f"an invite is already pending for this profile, so no Connect is on offer — this "
                f"reading grounds nothing; probe a profile with no outstanding invite.{tail}")
    if reading.get("first_degree"):
        return (f"this profile is already a 1st-degree connection, so no Connect is on offer — this "
                f"reading grounds nothing.{tail}")
    if reading.get("restriction"):
        return (f"the page names an ACCOUNT-level wall ({reading['restriction']}): "
                f"{str(reading.get('restriction_copy') or '')[:200]!r}. This is not selector rot and "
                f"no locator should be changed on this reading — the invite lane should HOLD until "
                f"it clears.{tail}")
    return (f"the profile rendered its owner but none of the direct Connect control, the More menu "
            f"or a custom-invite anchor resolved — re-ground _PROFILE_CONNECT_BUTTON_XPATH / "
            f"_PROFILE_MORE_MENU_LOCATORS from `top_card_controls`.{tail}")


def probe_connect_dialog(driver, profile_url: str, sleep=time.sleep,
                         open_more_menu: bool = False) -> dict:
    """#1012/#1013: navigate the custom-invite URL for `profile_url` and report whether the Connect
    dialog's own controls render, plus every 'Invite … to connect' control the PROFILE page carries
    and which of them name somebody else. The grade comes from production's entry points on the
    profile page (`connect_entry_points`, #2224); the URL render is evidence only.

    STRICTLY read-only — it never clicks Send, never clicks an Invite control, and never opens the
    More menu. That is the whole point: this surface's last drift sent ~20 connection requests to
    strangers, so the probe that grounds it must be incapable of sending one.
    """
    # The connect rail moved to `app.engagement.invites` (#1154). The probe deliberately imports the
    # SHIPPED locators rather than restating them, so it reports drift in what production actually
    # uses; importing them from the old module would have made it grade a copy.
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.app.engagement.invites import (
        _CONNECT_BARE_SEND_LOCATORS,
        _CONNECT_DIALOG_LOCATORS,
        _CONNECT_INVITE_URL,
        _CONNECT_NOTE_BUTTON_LOCATORS,
        _PROFILE_CONNECT_BUTTON_XPATH,
        _PROFILE_MORE_MENU_LOCATORS,
    )
    from cqc_lem.utilities.lead_scoring import profile_slug as _profile_slug
    from cqc_lem.utilities.selenium_util import find_first

    wait = WebDriverWait(driver, 10)
    slug = _profile_slug(profile_url)
    reading = {"profile_url": profile_url, "slug": slug,
               "invite_url": _CONNECT_INVITE_URL.format(slug=slug) if slug else None}
    if not slug:
        return graded(reading, STATE_UNKNOWN,
                      "no /in/<slug> in the profile URL — production skips the URL route entirely")

    driver.get(reading["invite_url"])
    sleep(5)
    dialog = find_first(driver, wait, _CONNECT_DIALOG_LOCATORS, "Connect invite dialog",
                        required=False, warn_on_miss=False, max_try=1, visible_only=True)
    # Which of the dialog's two controls rendered is what tells a spent personalized-invite quota
    # apart from a rotated note selector — the distinction production cannot make (#1039). Only
    # asked when a dialog actually rendered: on a page with no dialog at all both would come back
    # absent, and "no Add-a-note control" is then a note-affordance reading nobody took. None, not
    # False — and two waits this probe does not have to sit through.
    note_present = bare_send_present = None
    if dialog is not None:
        note_present = find_first(driver, wait, _CONNECT_NOTE_BUTTON_LOCATORS, "Add a note button",
                                  required=False, warn_on_miss=False, max_try=1,
                                  visible_only=True) is not None
        bare_send_present = find_first(driver, wait, _CONNECT_BARE_SEND_LOCATORS,
                                       "Send without a note", required=False, warn_on_miss=False,
                                       max_try=1, visible_only=True) is not None
    invite_page_copy = page_copy_sections(driver)
    invite_page_text = page_text_sample(driver)
    reading.update({"url": getattr(driver, "current_url", ""),
                    "dialog_present": dialog is not None,
                    "dialog_control": element_evidence(dialog) if dialog is not None else None,
                    "note_affordance_present": note_present,
                    "bare_send_present": bare_send_present,
                    "page_text": invite_page_text,
                    # The URL route's OWN render, kept separate from `page_text` below (which gets
                    # backfilled from the profile page): `connect_dialog_state` grades against THIS
                    # one, never the backfilled value (issue #1807).
                    "invite_page_text": invite_page_text,
                    "invite_page_copy": invite_page_copy,
                    "visible_controls": visible_button_labels(driver)})

    # Then the profile page itself — the rail hazard only exists there, and the More-menu route is
    # production's fallback, so its trigger is RESOLVED (never clicked) as evidence it still exists.
    driver.get(profile_url)
    sleep(5)
    profile_controls = visible_button_labels(driver)
    # The direct top-card Connect route (#1734) is the one production actually added after the
    # 2026-08-03 grounding, so it is the one a drift reading most needs to report on. RESOLVED, never
    # clicked: the guard would refuse the click anyway, and the whole point of this probe is that it
    # cannot send what the last drift on this surface sent by accident.
    direct_connect = find_first(driver, wait, [(By.XPATH, _PROFILE_CONNECT_BUTTON_XPATH)],
                                "Profile Connect button", required=False, warn_on_miss=False,
                                max_try=1, visible_only=True)
    more_menu = find_first(driver, wait, _PROFILE_MORE_MENU_LOCATORS, "Profile More menu",
                           required=False, warn_on_miss=False, max_try=1, visible_only=True)
    profile_text = page_text_sample(driver)
    profile_copy = page_copy_sections(driver)
    top_card = top_card_controls(driver)
    owner_name = top_card.get("owner_name") or _page_owner_name(driver)
    reading.update({"profile_controls": profile_controls,
                    "profile_copy": profile_copy,
                    "owner_name": owner_name,
                    "top_card_found": bool(top_card.get("found_top_card")),
                    "top_card_controls": top_card.get("controls") or [],
                    "top_card_error": top_card.get("error"),
                    "connect_controls": classify_connect_controls(top_card.get("controls") or [],
                                                                  owner_name),
                    "direct_connect_present": direct_connect is not None,
                    "direct_connect_control": (element_evidence(direct_connect)
                                               if direct_connect is not None else None),
                    "custom_invite_anchors": _custom_invite_anchors(driver),
                    "more_menu_present": more_menu is not None,
                    "invite_controls": invite_control_names(profile_controls),
                    "rail_hazards": rail_invite_hazards(profile_controls, owner_name),
                    "invite_pending": bool(_CONNECT_PENDING_RE.search(profile_text or "")),
                    "first_degree": _first_degree_reading(driver)})
    # `page_text` is backfilled from the profile page for the general "did SOMETHING render" checks
    # (`invite_pending`, `restriction`) other callers read off it. `invite_page_text` above is left
    # untouched by this backfill — it is the ONLY field that can tell "the custom-invite URL itself
    # rendered nothing" (the known-dead legacy route 4, docs/sdui-selenium-notes.md) apart from
    # genuine selector drift, and a page_text-based check that never sees an empty string can never
    # grade that case anything but `drift` (issue #1807).
    reading["page_text"] = reading["page_text"] or profile_text
    if open_more_menu:
        reading.update(probe_more_menu_items(driver, wait, sleep=sleep))
    # Every surface's words, in one pass: the interstitial that explains a total miss renders on the
    # custom-invite page as often as on the profile, and outside `main` as often as in it.
    merged_copy = " ".join(str(value) for section in (invite_page_copy, profile_copy,
                                                      reading.get("menu_open_copy") or {})
                           for value in (section or {}).values())
    reading["restriction"] = invite_limit_signal(merged_copy)
    if reading["restriction"]:
        hit = (_ACCOUNT_RESTRICTED_RE.search(merged_copy)
               or _INVITE_LIMIT_RE.search(merged_copy))
        start = max(0, hit.start() - 80)
        reading["restriction_copy"] = merged_copy[start:hit.end() + 120]
    return graded(reading, connect_dialog_state(reading), connect_dialog_verdict(reading))


def _first_degree_reading(driver) -> bool:
    """Production's own 1st-degree read (`_profile_is_first_degree`), failing to False like it does."""
    try:
        from cqc_lem.app.engagement.invites import _profile_is_first_degree
        return bool(_profile_is_first_degree(driver))
    except Exception:
        return False


def _page_owner_name(driver) -> str:
    """The profile's own display name from the <title> — the only thing an Invite control's label
    can honestly be attributed against.
    """
    try:
        title = str(driver.title or "")
    except Exception:
        return ""
    title = re.sub(r"^\(\d+\+?\)\s*", "", title)
    return re.sub(r"\s*[|\-–—]\s*LinkedIn.*$", "", title, flags=re.IGNORECASE).strip()


# ─────────────────────────────── profile header scrape (#1013) ───────────────────────────────
# The degree badge, page-natively. The class half of `_PROFILE_DEGREE_LOCATORS` (`span.dist-value` /
# `span.distance-badge`) was confirmed dead on 2026-08-03 and the chain now leads with the badge's
# TEXT (#1021) — but the cross-check must stay independent of whatever the chain currently does, so
# it keeps coming from the page's own words rather than from a locator.
_DEGREE_TEXT_RE = re.compile(r"\b(1st|2nd|3rd)\b", re.IGNORECASE)

# Candidate re-grounding anchors: leaf nodes under <main> whose whole text IS a degree badge.
# The dump must be able to report EVERY shape the shipped chain leads with, or a re-grounding run
# comes back empty on exactly the profile it was pointed at: the separator is optional because the
# SDUI top card writes the badge as "· 2nd", and the `+` is matched on its own because a 3rd-degree
# badge renders as the bare token "3rd+" (`_DEGREE_TOKENS`). Keeping `+` inside the `degree` group
# made a 3rd-degree profile — one of the two this probe is meant to be run against — dump nothing.
# `tests/unit/test_linkedin_live_validation.py` holds this pattern against `_DEGREE_TOKENS`.
_DEGREE_ANCHOR_JS = """
const out = [];
const root = document.querySelector('main') || document.body;
for (const el of root.querySelectorAll('span,div,p,li')) {
  if (el.children.length) { continue; }
  const t = (el.textContent || '').trim();
  if (/^[·•]?\\s*(1st|2nd|3rd)\\s*\\+?(\\s*degree.*)?$/i.test(t)) {
    out.push({tag: el.tagName.toLowerCase(), cls: el.getAttribute('class') || '',
              testid: el.getAttribute('data-testid') || '',
              aria: el.getAttribute('aria-label') || '', text: t});
  }
  if (out.length >= 8) { break; }
}
return out;
"""


def profile_scrape_state(reading: Optional[dict]) -> str:
    """Three-state grade for one profile-header read. The page's own degree TEXT is the
    cross-check: a badge the page writes and the locator chain cannot see is exactly the drift that
    made `_profile_is_first_degree` blind (and, through `profile.is_1st_connection`, made every
    profile viewer look like a non-connection).
    """
    reading = dict(reading or {})
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if not reading.get("full_name"):
        return STATE_DRIFT
    if reading.get("page_degree_token") and not reading.get("degree_locator_matches"):
        return STATE_DRIFT
    return STATE_OK


def profile_scrape_verdict(reading: Optional[dict]) -> str:
    reading = dict(reading or {})
    state = profile_scrape_state(reading)
    if state == STATE_UNKNOWN:
        return "the profile page did not render (auth wall, challenge, or redirect) — re-run"
    if not reading.get("full_name"):
        return (f"the page rendered but parse_profile_header found no name "
                f"({reading.get('parse_error') or 'no <h1> and no usable <title>'}) — every "
                f"profile-driven lane is blind here")
    if reading.get("page_degree_token") and not reading.get("degree_locator_matches"):
        return (f"name reads OK but the page shows a '{reading.get('page_degree_token')}' degree "
                f"badge that _PROFILE_DEGREE_LOCATORS matched none of — invites run against "
                f"existing connections and every profile viewer reads as a non-connection. "
                f"Re-ground from `degree_anchors`")
    if not reading.get("degree_grounded"):
        return (f"name '{reading.get('full_name')}' reads OK, but this profile carries no degree "
                f"badge at all (your own profile, or a page that renders none) — the degree half "
                f"is UNGROUNDED by this run; re-probe with a 2nd/3rd-degree profile URL")
    return (f"name '{reading.get('full_name')}' and degree "
            f"'{reading.get('connection') or reading.get('page_degree_token') or 'n/a'}' both read")


def probe_profile_scrape(driver, profile_url: str, sleep=time.sleep) -> dict:
    """#1013 (+ the owner's #1013 comment): run the SHIPPED profile-header parser and the SHIPPED
    degree-badge locator chain against a real profile, and cross-check both against what the page
    itself says. Read-only — it navigates and reads.

    `degree_anchors` is the point: class anchors are gone from the SDUI profile, so this hands back
    the leaf nodes that DO carry the badge today. #1021's chain was written from that reading, and
    the next rotation gets re-grounded from it the same way.
    """
    from bs4 import BeautifulSoup

    from cqc_lem.app.engagement.invites import _PROFILE_DEGREE_LOCATORS
    from cqc_lem.utilities.linkedin.scrapper import ProfileUnavailableError, parse_profile_header

    driver.get(profile_url)
    sleep(6)
    reading = {"profile_url": profile_url, "url": getattr(driver, "current_url", profile_url),
               "page_text": page_text_sample(driver)}

    try:
        parsed = parse_profile_header(BeautifulSoup(driver.page_source, "html.parser"), profile_url)
    except ProfileUnavailableError as e:
        parsed, reading["parse_error"] = {}, str(e)[:200]
    except Exception as e:
        parsed, reading["parse_error"] = {}, f"{type(e).__name__}: {e}"[:200]
    reading.update({"full_name": parsed.get("full_name") or "",
                    "job_title": parsed.get("job_title") or "",
                    "connection": parsed.get("connection") or ""})

    matches = []
    for by, selector in _PROFILE_DEGREE_LOCATORS:
        try:
            texts = [(e.text or "").strip() for e in driver.find_elements(by, selector)]
        except Exception as e:
            texts = [f"<{type(e).__name__}>"]
        if texts:
            matches.append({"locator": f"{by}={selector}", "texts": texts[:5]})
    reading["degree_locator_matches"] = matches

    token = _DEGREE_TEXT_RE.search(reading["page_text"] or "")
    reading["page_degree_token"] = token.group(1) if token else None
    # Neither the page nor the locators showed a badge: this run says NOTHING about the degree
    # read. Reported explicitly so a sweep against the user's own profile (which carries no badge)
    # cannot be mistaken for a clean bill of health on the read that #1012 found blind.
    reading["degree_grounded"] = bool(reading["page_degree_token"] or matches)
    try:
        reading["degree_anchors"] = driver.execute_script(_DEGREE_ANCHOR_JS) or []
    except Exception as e:
        reading["degree_anchors"] = [{"error": f"{type(e).__name__}: {e}"}]
    try:
        reading["activity_links"] = len(driver.find_elements(
            By.CSS_SELECTOR, "a[href*='/recent-activity/']"))
    except Exception:
        # Provenance only — the name/degree reads above are what this probe grades on.
        reading["activity_links"] = 0
    return graded(reading, profile_scrape_state(reading), profile_scrape_verdict(reading))


# ───────────────────────────────── catch-up moment cards (#964) ──────────────────────────────
def catchup_state(reading: Optional[dict]) -> str:
    """Three-state grade for one catch-up read. The page's own `/in/` anchor count is the
    cross-check, and it is exactly the reading #964 lacked: the chain matched zero cards on a feed
    visibly showing ten, and `no_moments` was logged daily as if the feed were empty.
    """
    reading = dict(reading or {})
    if reading.get("cards_matched"):
        return STATE_OK
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if reading.get("profile_anchors"):
        return STATE_DRIFT
    return STATE_UNKNOWN


def catchup_verdict(reading: Optional[dict]) -> str:
    reading = dict(reading or {})
    state = catchup_state(reading)
    if state == STATE_OK:
        return (f"{reading.get('cards_matched')} card(s) matched via "
                f"{reading.get('winning_locator')}, {reading.get('classified')} classified into a "
                f"milestone type")
    if state == STATE_DRIFT:
        return (f"the page renders {reading.get('profile_anchors')} profile anchor(s) but "
                f"_CATCHUP_CARD_LOCATORS matched NO cards — the #964 shape; re-ground from "
                f"`candidate_counts`")
    return ("the catch-up feed rendered nothing to read — an empty day or a page that did not "
            "load; grounds nothing")


def probe_catchup_cards(driver, sleep=time.sleep) -> dict:
    """#964/#1013: run the SHIPPED `_CATCHUP_CARD_LOCATORS` chain against the real catch-up feed and
    report which locator wins, how many cards each candidate matches, how many classify into a
    milestone, and the page's own profile-anchor count. Read-only — no card is clicked, no
    composer opened, nothing is sent.

    #1774: also reports, per classified card, whether LinkedIn's own "default response" affordance
    is still findable — the on-card suggestion chip `_CATCHUP_SUGGESTED_TEXT_LOCATORS` grounds, and
    the "Say congrats" / "Send message" trigger `_CATCHUP_MESSAGE_TRIGGER_LOCATORS` opens to read
    one. Both stay strict `find_elements` counts scoped to the card — never a click — so a
    classified card matching NEITHER is exactly the shape a "the default response failed" report
    would leave behind: `_draft_catchup_message` falls back to the plain one-liner, or (if the
    trigger it clicks in production stops resolving) `_harvest_linkedin_draft` returns ''.
    """
    # The production URL, not a copy of it — a probe that reads a different screen than the lane
    # does grounds nothing about the lane (the same reason the card walk is imported, not inlined).
    from cqc_lem.app.engagement.outreach import (
        _CATCHUP_CARD_LOCATORS,
        _CATCHUP_MESSAGE_LINK_LOCATORS,
        _CATCHUP_MESSAGE_TRIGGER_LOCATORS,
        _CATCHUP_SUGGESTED_TEXT_LOCATORS,
        CATCHUP_URL,
        _classify_catchup_moment,
        _first_in_card,
    )
    from cqc_lem.utilities.selenium_util import find_all_first

    driver.get(CATCHUP_URL)
    sleep(6)
    for _ in range(2):  # the feed lazy-loads, exactly as the production scan does
        try:
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        except Exception:
            break
        sleep(2)

    counts, winner = {}, None
    for by, selector in _CATCHUP_CARD_LOCATORS:
        try:
            found = len(driver.find_elements(by, selector))
        except Exception as e:
            found = f"<{type(e).__name__}>"
        counts[f"{by}={selector}"] = found
        if winner is None and isinstance(found, int) and found:
            winner = f"{by}={selector}"

    cards = find_all_first(driver, _CATCHUP_CARD_LOCATORS)
    texts, classified = [], 0
    suggested_locator_counts = {f"{by}={sel}": 0 for by, sel in _CATCHUP_SUGGESTED_TEXT_LOCATORS}
    trigger_locator_counts = {f"{by}={sel}": 0 for by, sel in _CATCHUP_MESSAGE_TRIGGER_LOCATORS}
    classified_with_suggested = classified_with_trigger = classified_with_neither = 0
    # One raw DOM sample of a classified card matching NEITHER affordance — a locator can never be
    # re-grounded from a `find_elements` count alone. Only the first is kept: enough to design a
    # fix, cheap enough that a drifted feed doesn't spend the report repeating the same blob.
    neither_html = ""
    message_link_bodies: list = []
    for card in cards[:20]:
        try:
            text = " ".join((card.text or "").split())
        except Exception:
            continue
        is_moment = bool(_classify_catchup_moment(text))
        if is_moment:
            classified += 1
        if len(texts) < 5:
            texts.append(text[:200])
        if not is_moment:
            continue
        # Only classified cards matter here: those are the only ones production ever tries to
        # harvest a default response for (`_scrape_catchup_moments`'s `enabled_event_types` gate).
        has_suggested = has_trigger = False
        for by, sel in _CATCHUP_SUGGESTED_TEXT_LOCATORS:
            try:
                if card.find_elements(by, sel):
                    suggested_locator_counts[f"{by}={sel}"] += 1
                    has_suggested = True
            except Exception:
                continue
        for by, sel in _CATCHUP_MESSAGE_TRIGGER_LOCATORS:
            try:
                if card.find_elements(by, sel):
                    trigger_locator_counts[f"{by}={sel}"] += 1
                    has_trigger = True
            except Exception:
                continue
        classified_with_suggested += int(has_suggested)
        classified_with_trigger += int(has_trigger)
        if not has_suggested and not has_trigger:
            classified_with_neither += 1
            if not neither_html:
                try:
                    neither_html = (card.get_attribute("outerHTML") or "")[:16000]
                except Exception:
                    neither_html = ""
        # #1774 grounding: on the live 2026-08-31 render, LinkedIn's default response is carried on
        # the card's OWN "Message" anchor (`a[href*='/messaging/compose/']`) — its `body` query
        # param holds the full congratulations text, no click and no dialog required to read it.
        # Neither `_CATCHUP_SUGGESTED_TEXT_LOCATORS` nor `_CATCHUP_MESSAGE_TRIGGER_LOCATORS` looked
        # for this anchor shape at all, which is exactly why every classified card above reads as
        # "neither" while still carrying a real suggestion.
        try:
            link = _first_in_card(card, _CATCHUP_MESSAGE_LINK_LOCATORS)
        except Exception:
            link = None
        if link is not None:
            try:
                body = parse_qs(urlparse(link.get_attribute("href") or "").query).get("body", [""])[0]
            except Exception:
                body = ""
            if len(message_link_bodies) < 10:
                message_link_bodies.append(body[:200])

    try:
        anchors = len(driver.find_elements(By.CSS_SELECTOR, "main a[href*='/in/']"))
    except Exception:
        anchors = 0
    reading = {"url": getattr(driver, "current_url", CATCHUP_URL),
               "cards_matched": len(cards), "winning_locator": winner,
               "candidate_counts": counts, "classified": classified,
               "profile_anchors": anchors, "sample_cards": texts,
               "page_text": page_text_sample(driver),
               "default_response": {
                   "classified_cards_checked": min(classified, 20),
                   "classified_with_suggested_reply_chip": classified_with_suggested,
                   "classified_with_message_trigger": classified_with_trigger,
                   "classified_with_neither": classified_with_neither,
                   "suggested_reply_locator_counts": suggested_locator_counts,
                   "message_trigger_locator_counts": trigger_locator_counts,
                   "sample_card_html_no_default_response": neither_html,
                   "message_compose_link_bodies": message_link_bodies}}
    return graded(reading, catchup_state(reading), catchup_verdict(reading))


# ──────────────────────── native occasion composer (#1074 Phase 2 / #1088) ───────────────────
# The composer route "Start a post → More → Celebrate an occasion → <occasion type>", which is the
# only place LinkedIn's occasion entity exists. Grounding it is a PRECONDITION of flipping
# `occasion-native-publish-enabled` on: with the flag off nothing drives these anchors, so a live
# reading is the only evidence the chain is real.
#
# Read-only, and structurally so: the run cannot type (`_guard_send_keys` refuses every printable
# character) and cannot press the composer's `Post` button (`_guard_click` refuses `^post$`). What
# it DOES click are navigation controls — the share box, the composer's overflow, the occasion
# affordance and one occasion type — none of which commit anything. "Celebrate an occasion" is not
# the reaction the guard's `^celebrate$` pattern refuses; that one is a bare label on a feed card.
#
# Every anchor below the trigger is a LABEL matched inside the resolved composer container, not an
# XPath (#1621): the composer mounts in `div#interop-outlet`'s open shadow root, where no XPath can
# reach and `driver.find_elements` sees nothing at all.
_CARRIED_COMPOSER_CONTAINER_CSS = "div[role='dialog'], [aria-modal='true'], dialog"
_CARRIED_COMPOSER_AFFORDANCE_CSS = ("button, [role='button'], [role='menuitem'], [role='radio'], "
                                    "[role='option'], li")
_CARRIED_COMPOSER_EDITOR_CSS = "[role='textbox']"
_CARRIED_OCCASION_ENTRY_LABELS = ("celebrate an occasion", "celebration", "celebrate")
_CARRIED_OCCASION_MORE_LABELS = ("more", "expand content types")
_CARRIED_POST_BUTTON_LABELS = ("post",)
_CARRIED_OCCASION_TYPE_LABELS = {"project_launch": ("project launch",),
                                 "educational_milestone": ("educational milestone",),
                                 "new_certification": ("new certification",),
                                 "new_position": ("new position",),
                                 "work_anniversary": ("work anniversary",)}
_CARRIED_TEMPLATE_CHOOSER_NEXT_LABELS = ("next", "done")


# Containers a LinkedIn overlay is PLAUSIBLY mounted in, none of them `role='dialog'`. The point is
# not to add these to any shipped chain — it is to say, when the dialog lookup misses, whether an
# overlay opened somewhere else or nothing opened at all.
_MODAL_CANDIDATE_SEL = ("[aria-modal='true'], .artdeco-modal, [class*='share-box'], "
                        "[class*='share-creation'], [data-testid*='modal'], "
                        "[data-testid*='share'], [data-testid*='composer']")


def _modal_container_evidence(driver, limit: int = 8) -> list:
    """Visible overlay-ish containers on the page, described by their own attributes.

    Read only when the `role='dialog'` lookup missed: it is the difference between "the composer
    opened in a container this chain does not key on" (re-ground the container) and "the click
    opened nothing" (re-ground the trigger) — two findings with two different fixes.
    """
    out = []
    try:
        found = driver.find_elements(By.CSS_SELECTOR, _MODAL_CANDIDATE_SEL)
    except Exception as e:
        return [f"<enumeration stopped: {type(e).__name__}>"]
    for element in found:
        try:
            if not element.is_displayed():
                continue
            out.append({"tag": element.tag_name,
                        "class": (element.get_attribute("class") or "")[:120],
                        "data_testid": element.get_attribute("data-testid"),
                        "role": element.get_attribute("role"),
                        "aria_label": element.get_attribute("aria-label")})
        except Exception:
            continue
        if len(out) >= limit:
            break
    return out


# Every element on the feed whose own text or aria-label says "start a post", described with the
# ancestors around it. The shipped chain matches on `self::button or @role='button'` plus that text,
# and the 2026-08-17 reading proved that resolves SOMETHING while clicking it opens nothing — which
# is the one question control labels cannot answer, because the label sits on a wrapper and the
# handler sits somewhere else. This reports the whole nest so the trigger can be re-grounded from
# the page rather than guessed at.
#
# The signals are carried, not imported, for the same reason the chains are: this file is piped into
# whatever image is deployed.
_SHARE_BOX_TEXT_SIGNALS = ("start a post", "start a public post", "create a post")

# The two nodes the 2026-08-17 nest offers, asked for separately: the `div[role='button']` wrapper
# the shipped chain resolves, and the `[aria-label='Start a post']` node inside it. Which of them
# the handler is on is exactly what the activation ladder is measuring.
_SHARE_BOX_ROLE_BUTTON_LOCATORS = [
    (By.XPATH, "//*[self::button or @role='button']"
               "[contains(translate(@aria-label,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
               "'abcdefghijklmnopqrstuvwxyz'),'start a post') "
               "or contains(translate(normalize-space(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
               "'abcdefghijklmnopqrstuvwxyz'),'start a post')]"),
]
_SHARE_BOX_LABELLED_LOCATORS = [
    (By.XPATH, "//*[contains(translate(@aria-label,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
               "'abcdefghijklmnopqrstuvwxyz'),'start a post')]"),
]

_SHARE_BOX_DOM_JS = """
const signals = arguments[0];
const limit = arguments[1];
function describe(el) {
  if (!el || !el.tagName) return null;
  let cls = el.className;
  if (cls && cls.baseVal !== undefined) cls = cls.baseVal;
  const rect = el.getBoundingClientRect();
  return {
    tag: el.tagName.toLowerCase(),
    role: el.getAttribute('role'),
    aria_label: el.getAttribute('aria-label'),
    testid: el.getAttribute('data-testid') || el.getAttribute('data-test-id'),
    id: el.id || null,
    class: String(cls || '').slice(0, 140),
    tabindex: el.getAttribute('tabindex'),
    displayed: !!(el.offsetParent || rect.width || rect.height),
    width: Math.round(rect.width),
    height: Math.round(rect.height),
    text: (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 60)
  };
}
function matches(value) {
  const text = (value || '').toLowerCase();
  return signals.some(s => text.indexOf(s) !== -1);
}
function hitTest(el) {
  const rect = el.getBoundingClientRect();
  if (!rect.width || !rect.height) return null;
  const cx = Math.round(rect.left + rect.width / 2);
  const cy = Math.round(rect.top + rect.height / 2);
  const hit = document.elementFromPoint(cx, cy);
  return {x: cx, y: cy, in_viewport: cy >= 0 && cy <= window.innerHeight,
          at_point: describe(hit),
          covered: !!(hit && hit !== el && !el.contains(hit))};
}
const seen = [];
const out = [];
const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
let node;
while ((node = walker.nextNode())) {
  if (!matches(node.nodeValue)) continue;
  const el = node.parentElement;
  if (!el || seen.indexOf(el) !== -1) continue;
  seen.push(el);
  const chain = [];
  let cur = el;
  for (let i = 0; i < 6 && cur && cur.tagName !== 'BODY'; i++) {
    chain.push(describe(cur));
    cur = cur.parentElement;
  }
  const clickable = [];
  const nested = el.querySelectorAll('button, [role="button"], [role="textbox"], input, textarea');
  for (let i = 0; i < nested.length && i < 5; i++) clickable.push(describe(nested[i]));
  out.push({source: 'text', chain: chain, nested_clickables: clickable,
            hit_test: hitTest(el)});
  if (out.length >= limit) break;
}
if (out.length < limit) {
  const labelled = document.querySelectorAll('[aria-label]');
  for (let i = 0; i < labelled.length && out.length < limit; i++) {
    const el = labelled[i];
    if (!matches(el.getAttribute('aria-label')) || seen.indexOf(el) !== -1) continue;
    seen.push(el);
    out.push({source: 'aria', chain: [describe(el), describe(el.parentElement)],
              nested_clickables: [], hit_test: hitTest(el)});
  }
}
return out;
"""


def share_box_dom_evidence(driver, limit: int = 6) -> list:
    """The DOM nest around every "Start a post" label on the page.

    Read BEFORE the trigger is clicked, and independent of the shipped chain — asking a chain that
    resolves the wrong node to describe itself answers with the wrong node (#1013). Each entry is
    the matching element and up to five ancestors, plus any clickable it CONTAINS, which is what
    separates "the chain grabbed a wrapper" from "the click was stolen".
    """
    try:
        found = driver.execute_script(_SHARE_BOX_DOM_JS, list(_SHARE_BOX_TEXT_SIGNALS), int(limit))
    except Exception as e:
        return [f"<enumeration stopped: {type(e).__name__}>"]
    return found or []


# The composer container, asked of the WHOLE document — shadow roots and same-origin iframes
# included. `driver.find_elements` sees neither, so "no dialog on the page" and "a dialog this
# reader cannot reach" answer identically without this (#1621).
_DEEP_OVERLAY_JS = """
const out = {dialogs: 0, textboxes: 0, aria_modals: 0, shadow_hosts: 0, iframes: [],
             shadow_overlays: [], containers: [], frame_overlays: [],
             visible_dialogs: 0, visible_textboxes: 0, visible_aria_modals: 0};
function describe(el) {
  if (!el || !el.tagName) return null;
  let cls = el.className;
  if (cls && cls.baseVal !== undefined) cls = cls.baseVal;
  const rect = el.getBoundingClientRect();
  return {tag: el.tagName.toLowerCase(), role: el.getAttribute('role'),
          aria_label: el.getAttribute('aria-label'),
          aria_modal: el.getAttribute('aria-modal'),
          testid: el.getAttribute('data-testid') || el.getAttribute('data-test-id'),
          id: el.id || null, class: String(cls || '').slice(0, 140),
          displayed: !!(rect.width || rect.height),
          width: Math.round(rect.width), height: Math.round(rect.height)};
}
function affordances(root) {
  const labels = [];
  let nodes;
  try {
    nodes = root.querySelectorAll('button, [role="button"], [role="menuitem"], [role="textbox"], li');
  } catch (e) { return labels; }
  for (const el of nodes) {
    const label = (el.getAttribute('aria-label') || el.innerText || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 60);
    if (label && labels.indexOf(label) === -1) labels.push(label);
    if (labels.length >= 40) break;
  }
  return labels;
}
function scan(root, depth, path) {
  if (!root || depth > 6) return;
  let nodes;
  try { nodes = root.querySelectorAll('*'); } catch (e) { return; }
  for (const el of nodes) {
    const role = el.getAttribute && el.getAttribute('role');
    const modal = el.getAttribute && el.getAttribute('aria-modal') === 'true';
    // Counted twice, visible and not: a LinkedIn feed page ships two HIDDEN `role='dialog'`
    // surfaces of its own (the video player's error and caption dialogs), so the raw count is
    // never zero and anything keyed on it answers "a composer is open" on every page (#2066).
    const box = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const shown = !!(box && (box.width || box.height));
    if (role === 'dialog') { out.dialogs++; if (shown) out.visible_dialogs++; }
    if (role === 'textbox') { out.textboxes++; if (shown) out.visible_textboxes++; }
    if (modal) { out.aria_modals++; if (shown) out.visible_aria_modals++; }
    if ((role === 'dialog' || modal) && out.containers.length < 5) {
      const entry = describe(el);
      entry.shadow_path = path;
      entry.affordances = affordances(el);
      entry.editors = el.querySelectorAll('[role="textbox"]').length;
      out.containers.push(entry);
    }
    if (el.shadowRoot) {
      out.shadow_hosts++;
      const inner = el.shadowRoot.querySelector('[role="dialog"], [role="textbox"]');
      if (inner && out.shadow_overlays.length < 5) {
        out.shadow_overlays.push({host: el.tagName.toLowerCase(),
                                  host_class: String(el.className || '').slice(0, 120),
                                  host_id: el.id || null,
                                  role: inner.getAttribute('role')});
      }
      scan(el.shadowRoot, depth + 1, path.concat([el.tagName.toLowerCase()]));
    }
    if (el.tagName === 'IFRAME') {
      // Same-origin only: a cross-origin `contentDocument` throws, and that throw is the answer
      // ("cannot look"), never "nothing there".
      let doc = null;
      try { doc = el.contentDocument; } catch (e) { doc = null; }
      if (doc) {
        const frameRef = 'iframe[' + String(el.getAttribute('src') || '').slice(0, 60) + ']';
        const before = out.dialogs + out.textboxes + out.aria_modals;
        scan(doc, depth + 1, path.concat([frameRef]));
        if (out.dialogs + out.textboxes + out.aria_modals > before &&
            out.frame_overlays.length < 5) {
          out.frame_overlays.push({src: String(el.getAttribute('src') || '').slice(0, 120),
                                   title: el.getAttribute('title'),
                                   name: el.getAttribute('name')});
        }
      }
    }
  }
}
scan(document, 0, []);
for (const frame of document.querySelectorAll('iframe')) {
  if (out.iframes.length >= 5) break;
  let reachable = false;
  try { reachable = !!frame.contentDocument; } catch (e) { reachable = false; }
  out.iframes.push({src: (frame.getAttribute('src') || '').slice(0, 120),
                    title: frame.getAttribute('title'),
                    same_origin: reachable,
                    displayed: !!(frame.offsetParent)});
}
return out;
"""


def deep_overlay_evidence(driver) -> dict:
    """Composer containers anywhere in the document, including shadow roots and iframes."""
    try:
        return driver.execute_script(_DEEP_OVERLAY_JS) or {}
    except Exception as e:
        return {"error": type(e).__name__}


# The carried half of `selenium_util.find_deep_elements` — a shadow-aware element query, for images
# that predate it. Same rule, written twice on purpose: without it a pre-merge pass cannot ground
# the fix it is checking.
_CARRIED_DEEP_QUERY_JS = """
const css = arguments[0];
const limit = arguments[1];
const out = [];
function visible(el) {
  const rect = el.getBoundingClientRect();
  return !!(rect.width || rect.height);
}
function scan(node, depth) {
  if (!node || depth > 6 || out.length >= limit) return;
  let found;
  try { found = node.querySelectorAll(css); } catch (e) { return; }
  for (const el of found) {
    if (!visible(el)) continue;
    if (out.indexOf(el) === -1) out.push(el);
    if (out.length >= limit) return;
  }
  let all;
  try { all = node.querySelectorAll('*'); } catch (e) { return; }
  for (const el of all) {
    if (el.shadowRoot) scan(el.shadowRoot, depth + 1);
    if (out.length >= limit) return;
  }
}
scan(document, 0);
return out;
"""


def carried_deep_elements(driver, css: str, limit: int = 20) -> list:
    """Visible elements matching `css`, shadow roots included — the script's own copy."""
    try:
        return [el for el in (driver.execute_script(_CARRIED_DEEP_QUERY_JS, css, int(limit)) or [])
                if el is not None]
    except Exception:
        return []


# The DOM nest AROUND the composer's own editor, walked upwards. Read only when the container
# lookup missed: `deep_overlay` says a composer-shaped thing is on the page, `modal_containers` says
# it is not overlay-shaped, and neither says WHERE it mounted. This does — every ancestor of the
# editor, with the two facts a container rung is chosen on: does this ancestor also hold the
# composer's own commit control, and how many editors does it contain. Class names are reported as
# evidence and are never a locator (`docs/sdui-selenium-notes.md`).
_COMPOSER_HOST_JS = """
const limit = arguments[0];
const depth = arguments[1];
const out = [];
function label(el) {
  const aria = el.getAttribute('aria-label');
  const text = (el.innerText || el.textContent || '').trim();
  return (aria && aria.trim() ? aria : text).trim().toLowerCase();
}
function describe(el) {
  let cls = el.className;
  if (cls && cls.baseVal !== undefined) cls = cls.baseVal;
  const rect = el.getBoundingClientRect();
  let commit = 0;
  let editors = 0;
  try {
    editors = el.querySelectorAll('[role="textbox"]').length;
    for (const c of el.querySelectorAll('button, [role="button"]')) {
      if (label(c) === 'post') commit++;
    }
  } catch (e) {}
  return {tag: el.tagName.toLowerCase(), role: el.getAttribute('role'),
          aria_label: el.getAttribute('aria-label'),
          aria_modal: el.getAttribute('aria-modal'),
          testid: el.getAttribute('data-testid') || el.getAttribute('data-test-id'),
          id: el.id || null, class: String(cls || '').slice(0, 140),
          width: Math.round(rect.width), height: Math.round(rect.height),
          commit_controls: commit, editors: editors};
}
function editors(root, found) {
  let nodes;
  try { nodes = root.querySelectorAll('[role="textbox"]'); } catch (e) { return; }
  for (const el of nodes) {
    const rect = el.getBoundingClientRect();
    if (!(rect.width || rect.height)) continue;
    if (found.length < limit) found.push(el);
  }
  let all;
  try { all = root.querySelectorAll('*'); } catch (e) { return; }
  for (const el of all) {
    if (el.shadowRoot) editors(el.shadowRoot, found);
  }
}
const found = [];
editors(document, found);
for (const editor of found) {
  const chain = [describe(editor)];
  let node = editor.parentNode;
  while (node && chain.length <= depth) {
    if (node.host) node = node.host;
    if (!node || !node.tagName) break;
    chain.push(describe(node));
    if (node.tagName.toLowerCase() === 'body') break;
    node = node.parentNode;
  }
  out.push({chain: chain});
}
return out;
"""


def composer_host_evidence(driver, limit: int = 3, depth: int = 10) -> list:
    """Every visible editor on the page and the ancestors above it, shadow hosts crossed."""
    try:
        return driver.execute_script(_COMPOSER_HOST_JS, int(limit), int(depth)) or []
    except Exception as e:
        return [{"error": type(e).__name__}]


def _composer_container_open(driver) -> bool:
    """Did SOMETHING composer-shaped open — a dialog, an editor, or a modal — anywhere on the page?

    VISIBLE surfaces only (#2066). The raw counts include the two hidden `role='dialog'` surfaces
    LinkedIn's video player ships on every feed page, so keying on those graded the ladder's first
    rung `opened` before it had pressed anything — and a ladder that always succeeds names no rung.
    """
    reading = deep_overlay_evidence(driver)
    return bool(reading.get("visible_dialogs") or reading.get("visible_textboxes")
                or reading.get("visible_aria_modals"))


def share_box_activation_ladder(driver, sleep=time.sleep) -> dict:
    """Which way of pressing the share box actually opens the composer — asked one way at a time.

    Read only when the shipped chain's own click opened nothing. Every rung presses the SAME
    trigger the chain resolved; the differences are how (a longer wait, a hovered click, keyboard
    activation, the inner labelled node, a scripted click), because those are the five ways a
    live SDUI trigger has been seen to differ from `WebElement.click()`. Nothing is typed — the
    read-only guard refuses printable characters — and the ladder stops at the first rung that
    opens a container, so a working route is never pressed twice.
    """
    from selenium.webdriver import ActionChains
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.selenium_util import find_first

    wait = WebDriverWait(driver, 10)
    attempts = []
    outer = find_first(driver, wait, _SHARE_BOX_ROLE_BUTTON_LOCATORS, "Share box (role=button)",
                       visible_only=True, required=False, warn_on_miss=False, max_try=1)
    inner = find_first(driver, wait, _SHARE_BOX_LABELLED_LOCATORS, "Share box (aria-label)",
                       visible_only=True, required=False, warn_on_miss=False, max_try=1)

    def rung(name, action, target):
        if target is None:
            attempts.append({"method": name, "attempted": False, "opened": False,
                             "detail": "no element to press"})
            return False
        try:
            action(target)
        except Exception as e:
            attempts.append({"method": name, "attempted": True, "opened": False,
                             "detail": f"{type(e).__name__}"})
            return False
        sleep(3)
        opened = _composer_container_open(driver)
        attempts.append({"method": name, "attempted": True, "opened": opened,
                         "url": getattr(driver, "current_url", "")})
        return opened

    # A composer that is merely SLOW is not a rotated trigger, so the wait is asked first.
    sleep(5)
    if _composer_container_open(driver):
        attempts.append({"method": "wait_longer", "attempted": True, "opened": True,
                         "url": getattr(driver, "current_url", "")})
        return {"attempts": attempts, "opened_by": "wait_longer"}
    attempts.append({"method": "wait_longer", "attempted": True, "opened": False})

    ladder = (
        ("action_chain_click", lambda el: ActionChains(driver).move_to_element(el).click().perform(),
         outer),
        ("keyboard_enter", lambda el: el.send_keys(Keys.ENTER), outer),
        ("inner_label_click", lambda el: el.click(), inner),
        ("js_click", lambda el: driver.execute_script("arguments[0].click();", el), outer),
    )
    for name, action, target in ladder:
        if rung(name, action, target):
            return {"attempts": attempts, "opened_by": name}
    return {"attempts": attempts, "opened_by": None}


def composer_affordance_labels(root, limit: int = 60) -> list:
    """Every clickable label under `root`, `<button>` or not.

    `visible_button_labels` reads `<button>` only, and LinkedIn's composer files several of its
    affordances on `div[role='button']` / `li` — which is exactly the set this probe is trying to
    re-ground, so a button-only scan would report them missing from the evidence as well as from the
    chain.
    """
    labels = []
    try:
        found = root.find_elements(By.CSS_SELECTOR, "button, [role='button'], [role='menuitem'], li")
    except Exception as e:
        return [f"<enumeration stopped: {type(e).__name__}>"]
    for element in found:
        try:
            if not element.is_displayed():
                continue
            label = (element.get_attribute("aria-label") or element.text or "").strip()
        except Exception:
            continue
        label = re.sub(r"\s+", " ", label)[:80]
        if label and label not in labels:
            labels.append(label)
        if len(labels) >= limit:
            break
    return labels


_OCCASION_WORD_SCAN_JS = """
const words = arguments[0];
const limit = arguments[1];
const out = [];
function label(el) {
  const aria = el.getAttribute('aria-label');
  const text = (el.innerText || el.textContent || '').trim();
  return (aria && aria.trim() ? aria : text).trim();
}
function scan(root, depth) {
  if (!root || depth > 6 || out.length >= limit) return;
  let nodes;
  try { nodes = root.querySelectorAll('*'); } catch (e) { return; }
  for (const el of nodes) {
    const value = label(el);
    if (!value || value.length > 80) continue;
    const lower = value.toLowerCase();
    if (!words.some(w => lower.indexOf(w) !== -1)) continue;
    const rect = el.getBoundingClientRect();
    const entry = {tag: el.tagName.toLowerCase(), role: el.getAttribute('role'),
                   href: el.getAttribute('href'),
                   testid: el.getAttribute('data-testid') || el.getAttribute('data-test-id'),
                   label: value, displayed: !!(rect.width || rect.height)};
    if (!out.some(e => e.label === entry.label && e.tag === entry.tag)) out.push(entry);
    if (out.length >= limit) return;
  }
  for (const el of nodes) {
    if (el.shadowRoot) scan(el.shadowRoot, depth + 1);
    if (out.length >= limit) return;
  }
}
scan(document, 0);
return out;
"""


_OCCASION_SCREEN_JS = r"""
const heading = arguments[0];
const out = {heading_found: false, panels: []};
function label(el) {
  const aria = el.getAttribute('aria-label');
  const text = (el.innerText || el.textContent || '').trim();
  return (aria && aria.trim() ? aria : text).trim();
}
function describe(el) {
  let cls = el.className;
  if (cls && cls.baseVal !== undefined) cls = cls.baseVal;
  const rect = el.getBoundingClientRect();
  return {tag: el.tagName.toLowerCase(), role: el.getAttribute('role'),
          aria_label: el.getAttribute('aria-label'),
          testid: el.getAttribute('data-testid') || el.getAttribute('data-test-id'),
          id: el.id || null, class: String(cls || '').slice(0, 140),
          width: Math.round(rect.width), height: Math.round(rect.height)};
}
let node = null;
for (const el of document.querySelectorAll('h1, h2, h3, header, [role="heading"]')) {
  if (label(el).toLowerCase() === heading) { node = el; break; }
}
if (!node) return out;
out.heading_found = true;
out.heading = describe(node);
let current = node.parentNode;
let depth = 0;
while (current && current.tagName && depth < 10) {
  const options = current.querySelectorAll('button, [role="button"], [role="option"], li, a[href]');
  const labels = [];
  for (const option of options) {
    const value = label(option).replace(/\s+/g, ' ').slice(0, 90);
    if (value && labels.indexOf(value) === -1) labels.push(value);
  }
  const entry = describe(current);
  entry.option_labels = labels.slice(0, 25);
  out.panels.push(entry);
  if (current.tagName.toLowerCase() === 'body') break;
  current = current.parentNode;
  depth++;
}
return out;
"""


def _occasion_screen_evidence(driver, heading: str = "select occasion") -> dict:
    """The occasion PICKER screen, named by its own heading, with each ancestor's option labels.

    The picker carries no editor at all, so the container rung that keys on one cannot reach it and
    the walk falls through to the `<dialog>` tag (#2067). This is the reading `OCCASION_TYPE_LABELS`
    and the picker's own container are re-grounded from when even that misses.
    """
    try:
        return driver.execute_script(_OCCASION_SCREEN_JS, heading) or {}
    except Exception as e:
        return {"error": type(e).__name__}


def _occasion_word_scan(driver, limit: int = 12) -> list:
    """Everything on the page whose own label says "celebrate" or "occasion", shadow roots included.

    A rotated affordance still carries one of those words somewhere; a route LinkedIn withdrew
    carries neither. Reported, never graded — what to DO about an absent route is not a selector
    question (#2067).
    """
    try:
        return driver.execute_script(_OCCASION_WORD_SCAN_JS,
                                     ["celebrat", "occasion"], int(limit)) or []
    except Exception as e:
        return [{"error": type(e).__name__}]


def _occasion_entry_css(affordance_css: str) -> str:
    """The candidate set the occasion ENTRY is looked for in — the image's, else the carried rule.

    Its own set because the entry is an `<a href>` on the `/sharing/compose` composer (#2067) while
    every other lookup on this surface commits something and must stay narrow.
    """
    try:
        from cqc_lem.utilities.linkedin import share_composer as sc
        return sc.OCCASION_ENTRY_CSS
    except Exception:
        return f"{affordance_css}, a[href]"


def _occasion_composer_chains() -> tuple:
    """The occasion composer's anchors from the running image when it has them, else a carried copy.

    Same posture as `_share_box_chains` (#817/#1007): the probe is piped into the DEPLOYED image, so
    a pre-merge pass cannot import a module that has not shipped yet — and the reading NAMES its
    source, so a pre-merge grounding is never mistaken for a deployed one.

    Returns:
        `(entry_labels, more_labels, post_labels, type_labels, affordance_css, editor_css,
        template_next_labels, source)`.
    """
    try:
        from cqc_lem.utilities.linkedin import share_composer as sc
        added = []

        def chain(shipped, carried):
            """The image's chain, extended with any carried label it does not have yet."""
            out = list(shipped)
            for label in carried:
                if label not in out:
                    out.append(label)
                    added.append(label)
            return tuple(out)

        # UNION, not "image wins" (#2067): a label this branch added is exactly what a pre-merge
        # pass has to be able to ask the live page about, and asking only the image's copy grades
        # the fix against the code it replaces. `chain_source` says when that happened.
        entry = chain(sc.OCCASION_ENTRY_LABELS, _CARRIED_OCCASION_ENTRY_LABELS)
        more = chain(sc.OCCASION_MORE_LABELS, _CARRIED_OCCASION_MORE_LABELS)
        post = chain(sc.POST_BUTTON_LABELS, _CARRIED_POST_BUTTON_LABELS)
        template_next = chain(sc.TEMPLATE_CHOOSER_NEXT_LABELS,
                              _CARRIED_TEMPLATE_CHOOSER_NEXT_LABELS)
        # The type map is unioned PER ARCHETYPE, never per label: an archetype this branch adds
        # (#2140) has to reach `type_hits` before it ships, but a carried label is never appended to
        # a row the image already maps — that would widen a shipped row to a neighbour (#1012).
        types = dict(sc.OCCASION_TYPE_LABELS)
        for key, labels in _CARRIED_OCCASION_TYPE_LABELS.items():
            if key not in types:
                types[key] = labels
                added.append(key)
        return (entry, more, post, types,
                sc.COMPOSER_AFFORDANCE_CSS, sc.COMPOSER_EDITOR_CSS,
                template_next, "image+script" if added else "image")
    except Exception:
        return (_CARRIED_OCCASION_ENTRY_LABELS, _CARRIED_OCCASION_MORE_LABELS,
                _CARRIED_POST_BUTTON_LABELS, dict(_CARRIED_OCCASION_TYPE_LABELS),
                _CARRIED_COMPOSER_AFFORDANCE_CSS, _CARRIED_COMPOSER_EDITOR_CSS,
                _CARRIED_TEMPLATE_CHOOSER_NEXT_LABELS, "script")


def _composer_container(driver) -> tuple:
    """The open composer container the shipped code would resolve, and where it came from.

    The image's own `find_composer_container` when it has one, so the probe grades what production
    does; otherwise the carried shadow-aware query, which is the same rule written twice on purpose
    (a pre-merge pass has to be able to ground the fix that has not shipped yet).

    An image that resolves NOTHING falls through to the carried chain (#2066). It used to stop at
    the image's answer, which meant the one run that matters most — the branch fixing a container
    the deployed image cannot see — could never grade anything but drift. `container_source` is
    what keeps the two apart: `script` says this reading grounds the BRANCH's chain, not a
    deployed one.

    Returns:
        `(element_or_None, source)` — source is `image`, `script`, or `none` when nothing opened.
    """
    try:
        from cqc_lem.utilities.linkedin.share_composer import find_composer_container
        container = find_composer_container(driver)
        if container is not None:
            return container, "image"
    except Exception:
        # Deliberate: an image without the symbol, or one whose resolver raises, is the case this
        # probe exists to grade. Falling through to the carried chain below IS the handling.
        pass
    # The image MISSING it is exactly when the carried copy has to be asked (#2067): returning
    # "none" here graded a pre-merge fix against the code it replaces, so the probe could never
    # ground a container rung until it had already shipped.
    containers = carried_deep_elements(driver, _CARRIED_COMPOSER_CONTAINER_CSS, limit=8)
    for container in containers:
        try:
            if container.find_elements(By.CSS_SELECTOR, _CARRIED_COMPOSER_EDITOR_CSS):
                return container, "script"
        except Exception:
            continue
    full_page = _carried_full_page_composer(driver)
    if full_page is not None:
        return full_page, "script"
    if containers:
        return containers[0], "script"
    return None, "none"


# The carried half of `share_composer._full_page_composer` (#2066). LinkedIn's "Start a post" now
# navigates to `/sharing/compose` and mounts the composer over the still-rendered feed with no
# `role='dialog'` and no `aria-modal` anywhere on it, so the container is named by what it CONTAINS
# — the editor, plus a control whose whole label is "Post".
_CARRIED_ENCLOSING_CONTAINER_JS = """
const start = arguments[0];
const css = arguments[1];
const labels = arguments[2];
const maxDepth = arguments[3];
const stopTags = ['BODY', 'HTML', 'MAIN'];
function labelOf(el) {
  const value = el.getAttribute('aria-label') || el.innerText || '';
  return value.replace(/\\s+/g, ' ').trim().toLowerCase();
}
function up(node) {
  if (node.parentElement) return node.parentElement;
  const root = node.getRootNode ? node.getRootNode() : null;
  return (root && root.host) ? root.host : null;
}
if (!start) return null;
let node = up(start);
for (let depth = 0; node && depth < maxDepth; depth++) {
  if (stopTags.indexOf(node.tagName) !== -1) return null;
  let found;
  try { found = node.querySelectorAll(css); } catch (e) { found = []; }
  for (const el of found) {
    if (el === start || start.contains(el)) continue;
    const rect = el.getBoundingClientRect();
    if (!(rect.width || rect.height)) continue;
    if (labels.indexOf(labelOf(el)) !== -1) return node;
  }
  node = up(node);
}
return null;
"""


# A feed CARD's comment box answers "an editor with a Post control above it" exactly — LinkedIn
# labels the comment SUBMIT control "Post" too — so the walk has to be able to tell the two apart or
# this probe grades a card's controls as the composer's and reports `ok` on a drifted one. The
# card's own comment ACTION is the discriminator, the same walk `linkedin/cards._card_for_textbox`
# ships in the image.
_CARRIED_CARD_FOR_ELEMENT_JS = r"""
const isCommentAction = (b) => {
  if (!b || !b.getAttribute) return false;
  const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
  if (aria === 'comment' || aria.startsWith('comment on')) return true;
  return (b.textContent || '').trim().toLowerCase() === 'comment';
};
let el = arguments[0], d = 0;
while (el && d < 15) {
  for (const b of el.querySelectorAll("button, [role='button']")) {
    if (isCommentAction(b)) return el;
  }
  el = el.parentElement; d++;
}
return null;
"""


def _carried_is_card_comment_box(driver, editor) -> bool:
    """Is this editor a feed card's comment box rather than the composer's own? Unreadable = yes."""
    try:
        return driver.execute_script(_CARRIED_CARD_FOR_ELEMENT_JS, editor) is not None
    except Exception:
        return True


def _carried_full_page_composer(driver):
    """The full-page composer's own container, read without the image's help."""
    for editor in carried_deep_elements(driver, _CARRIED_COMPOSER_EDITOR_CSS, limit=4):
        if _carried_is_card_comment_box(driver, editor):
            continue
        try:
            container = driver.execute_script(
                _CARRIED_ENCLOSING_CONTAINER_JS, editor, _CARRIED_COMPOSER_AFFORDANCE_CSS,
                [label.lower() for label in _CARRIED_POST_BUTTON_LABELS], 12)
        except Exception:
            continue
        if container is not None:
            return container
    return None


def _composer_editor(container, css: str = None):
    """The composer's own text editor, scoped to the container it mounted in."""
    if container is None:
        return None
    try:
        for element in container.find_elements(By.CSS_SELECTOR,
                                               css or _CARRIED_COMPOSER_EDITOR_CSS):
            if element.is_displayed():
                return element
    except Exception:
        return None
    return None


def _composer_control(container, labels, exact: bool = False, css: str = None):
    """One labelled control inside the composer — the image's matcher when it has one."""
    if container is None:
        return None
    css = css or _CARRIED_COMPOSER_AFFORDANCE_CSS
    try:
        from cqc_lem.utilities.selenium_util import find_labelled
        return find_labelled(container, css, labels, exact=exact)
    except Exception:
        pass
    wanted = [str(label).strip().lower() for label in (labels or ()) if str(label).strip()]
    try:
        candidates = container.find_elements(By.CSS_SELECTOR, css)
    except Exception:
        return None
    readable = []
    for element in candidates:
        try:
            if not element.is_displayed():
                continue
            label = (element.get_attribute("aria-label") or element.text or "").strip()
        except Exception:
            continue
        label = re.sub(r"\s+", " ", label).lower()
        if label:
            readable.append((label, element))
    for want in wanted:
        for label, element in readable:
            if label == want or (not exact and want in label):
                return element
    return None


def _composer_type_control(container, labels, css: str = None):
    """One occasion TYPE option — exact first, then the word-bounded fallback the walk uses.

    Both questions this probe asks about the type menu (which archetype is present, and which one
    to click) go through here, so `type_hits` can never disagree with `occasion_type_present`.
    """
    wanted = [str(label).strip().lower() for label in (labels or ()) if str(label).strip()]
    if not wanted:
        return None
    return (_composer_control(container, wanted, exact=True, css=css)
            or _composer_control(container, wanted, css=css))


def occasion_composer_state(reading: Optional[dict]) -> str:
    """Three-state grade for one occasion-composer read.

    Unlike the group composer, a missing affordance here is never "this surface legitimately has
    none": every LinkedIn member's composer carries the occasion route, so a feed that rendered and
    a share box that opened make every later miss DRIFT. Only a page that never rendered — or a
    share box that never resolved on it — grounds nothing.

    #1713: some archetypes interpose a TEMPLATE CHOOSER between the occasion type and the editor
    ("Template 1"…"Template N", "Back", "Next" — no editor of its own). `publish_occasion_natively`
    already clicks past it (`TEMPLATE_CHOOSER_NEXT_LABELS`), but the read-only guard refuses ANY
    control labelled "next" on principle (`_SUBMIT_LABEL_PATTERNS`, "commit a form step" — there is
    no override flag), so this probe can verify the chooser resolved and can never verify what is
    past it. That is a permanent GUARD BOUNDARY, not drift: grading it DRIFT filed this exact issue
    once already and would keep re-filing the same unchanged, already-handled gap every week. So a
    resolved template chooser carrying the SAME "Next" anchor the shipped code clicks is graded OK
    same as a direct editor + Post — the chain resolves as far as a read-only read is ever able to
    confirm.
    """
    reading = dict(reading or {})
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if not reading.get("share_box_present"):
        return STATE_DRIFT
    if not reading.get("dialog_present"):
        return STATE_DRIFT
    if not (reading.get("occasion_entry_present") and reading.get("occasion_type_present")):
        return STATE_DRIFT
    if reading.get("editor_present") and reading.get("post_button_present"):
        return STATE_OK
    if reading.get("template_chooser_next_present"):
        return STATE_OK
    return STATE_DRIFT


def occasion_composer_verdict(reading: Optional[dict]) -> str:
    """Prose for one occasion-composer read — what it proves, or what to re-ground and from where."""
    reading = dict(reading or {})
    if occasion_composer_state(reading) == STATE_OK:
        if reading.get("editor_present") and reading.get("post_button_present"):
            return ("the whole occasion route resolved (share box → occasion → "
                    f"{reading.get('archetype')} → editor + Post) — the publish chain is grounded")
        return ("the route resolved through the template chooser (share box → occasion → "
                f"{reading.get('archetype')} → template chooser's own \"Next\") — the editor and "
                "Post button sit past a control the read-only guard refuses to click, so this is as "
                "far as a live read can confirm; `publish_occasion_natively` takes that same click "
                "unguarded")
    if not str(reading.get("page_text") or "").strip():
        return "the feed did not render at all — this reading grounds nothing; re-run it"
    if not reading.get("share_box_present"):
        return "the feed rendered but no share box resolved — re-ground from `visible_controls`"
    if not reading.get("dialog_present"):
        deep = reading.get("deep_overlay") or {}
        if deep.get("dialogs") or deep.get("textboxes") or deep.get("aria_modals"):
            return ("the composer opened somewhere the container lookup cannot reach — "
                    "`deep_overlay` found it (shadow roots and iframes included) while the shipped "
                    "lookup did not, so re-ground the CONTAINER, not the trigger")
        if reading.get("modal_containers") or reading.get("editor_page_wide"):
            return ("the composer opened, but NOT in a `div[role=dialog]` — every occasion lookup "
                    "is scoped to that container, so re-ground the container from "
                    "`modal_containers` before touching the occasion labels")
        return ("the share-box control resolved and was clicked, and NOTHING opened — no dialog, "
                "no overlay container, no editor. The trigger is what to re-ground (`share_box` "
                "names the element that was clicked); the occasion anchors below it were never "
                "reached and this run says nothing about them")
    if not reading.get("occasion_entry_present"):
        return ("the composer opened but 'Celebrate an occasion' did not resolve, on its first row "
                "or behind the overflow — re-ground from `composer_controls`")
    if not reading.get("occasion_type_present"):
        return (f"the occasion menu opened but no option matched {reading.get('archetype')} — "
                "re-ground OCCASION_TYPE_LABELS from `occasion_options`, and never widen it to a "
                "neighbouring occasion")
    return (f"the occasion form opened but "
            f"{'the editor' if not reading.get('editor_present') else 'the Post button'} did not "
            f"resolve — re-ground from `form_controls`")


def probe_occasion_composer(driver, archetype: str = "project_launch", sleep=time.sleep) -> dict:
    """#1088: walk the native occasion composer and report a hit count for every locator on the way.

    Nothing is typed and the Post button is never clicked — the guards make both impossible — so no
    post can result from running this. What it produces is the evidence the flag flip needs: which
    step of the route resolves, and the page's own control labels at the step that did not.
    """
    from selenium.webdriver import ActionChains
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.selenium_util import click_first

    (entry_labels, more_labels, post_labels, type_labels, affordance_css, editor_css,
     template_next_labels, chain_source) = _occasion_composer_chains()
    share_box_locators, share_source = _share_box_chains()
    wait = WebDriverWait(driver, 10)
    driver.get(FEED_URL)
    sleep(5)

    reading = {"archetype": archetype, "chain_source": chain_source,
               "share_chain_source": share_source,
               "known_archetypes": sorted(type_labels),
               "page_text": page_text_sample(driver),
               # Read BEFORE the click: what the page's own "Start a post" nest looks like is the
               # only thing that re-grounds a trigger which resolves and then opens nothing (#1621).
               "share_box_dom": share_box_dom_evidence(driver)}

    share_box = click_first(driver, wait, share_box_locators, "Share box", required=False,
                            warn_on_miss=False, max_try=1)
    reading["share_box_present"] = share_box is not None
    reading["share_box"] = element_evidence(share_box) if share_box is not None else None
    if share_box is None:
        reading["visible_controls"] = visible_button_labels(driver)
        return graded(reading, occasion_composer_state(reading), occasion_composer_verdict(reading))
    sleep(3)
    # Whether a composer container actually opened is a DIFFERENT question from whether the occasion
    # affordance is on it, and the first live pass (2026-08-17) could not tell them apart: every
    # locator below is scoped to the composer, so a share-box click that opened nothing reports the
    # same "occasion missing" as a rotated occasion label. The container's OWN controls are what
    # re-grounds either one — a page-wide label scan on the feed answers with the feed's cards.
    #
    # The lookup is shadow-aware because the composer is shadow-mounted (#1621): the light-DOM
    # `div[role='dialog']` read that used to sit here reported "nothing opened" against a composer
    # that was on screen, which is the whole defect.
    dialog, container_source = _composer_container(driver)
    reading["dialog_present"] = dialog is not None
    reading["container_source"] = container_source
    reading["container"] = element_evidence(dialog) if dialog is not None else None
    reading["composer_controls"] = composer_affordance_labels(
        dialog if dialog is not None else driver)
    if dialog is None:
        # Which of the two failures it is, in the page's own terms: a modal-ish container that is
        # NOT `role='dialog'` says the composer opened somewhere this chain does not key on, while
        # nothing at all says the click never opened one. `editor_page_wide` is the same question
        # asked of the thing the composer exists to render.
        reading["page_controls"] = visible_button_labels(driver)
        reading["url_after_open"] = getattr(driver, "current_url", "")
        reading["modal_containers"] = _modal_container_evidence(driver)
        reading["editor_page_wide"] = bool(driver.find_elements(By.CSS_SELECTOR,
                                                                "div[role='textbox']"))
        # `find_elements` cannot see into a shadow root or an iframe, so "nothing opened" and "the
        # composer opened where this reader cannot look" are the same answer without this.
        reading["deep_overlay"] = deep_overlay_evidence(driver)
        reading["composer_host"] = composer_host_evidence(driver)
        # And WHICH press opens it, when the shipped one does not (#1621).
        reading["share_box_activation"] = share_box_activation_ladder(driver, sleep=sleep)
        return graded(reading, occasion_composer_state(reading), occasion_composer_verdict(reading))

    entry_css = _occasion_entry_css(affordance_css)
    reading["entry_css_source"] = "image" if entry_css != f"{affordance_css}, a[href]" else "script"
    entry = _composer_control(dialog, entry_labels, css=entry_css)
    reading["occasion_on_first_row"] = entry is not None
    if entry is None:
        # Expected on some variants — the affordance is filed behind the composer's overflow.
        overflow = _composer_control(dialog, more_labels, exact=True, css=affordance_css)
        reading["overflow_present"] = overflow is not None
        if overflow is not None:
            overflow.click()
        sleep(2)
        # The expanded row can mount in its OWN container, so the container is re-read the same way
        # the type menu is — and whichever one answers, its labels are the evidence a rotated
        # occasion entry is re-grounded from (#2067).
        expanded, expanded_source = _composer_container(driver)
        expanded = expanded if expanded is not None else dialog
        reading["overflow_container_source"] = expanded_source
        reading["overflow_controls"] = composer_affordance_labels(expanded)
        entry = (_composer_control(dialog, entry_labels, css=entry_css)
                 or _composer_control(expanded, entry_labels, css=entry_css))
    reading["occasion_entry_present"] = entry is not None
    if entry is None:
        reading["page_controls_after_overflow"] = visible_button_labels(driver)
        # The decisive negative: does the WORD appear anywhere on the page at all? A rotated label
        # still says "celebrate" or "occasion" somewhere; a route LinkedIn removed says neither, and
        # those are different findings with different fixes (#2067).
        reading["occasion_word_scan"] = _occasion_word_scan(driver)
        return graded(reading, occasion_composer_state(reading), occasion_composer_verdict(reading))
    entry.click()
    # Longer than the other steps on purpose: the entry NAVIGATES on the `/sharing/compose` variant
    # (#2067), so this waits on a page load, not a menu animation.
    sleep(6)

    # The type menu can mount in its own container over the composer, so the container is re-read
    # before the option is asked for — the same thing the shipped walk does.
    menu, menu_source = _composer_container(driver)
    reading["menu_source"] = menu_source
    reading["url_after_entry"] = getattr(driver, "current_url", "")
    if menu is None:
        # The entry is a LINK on this variant (#2067), so the click navigates and the container the
        # composer opened in is stale — falling back to it reads a dead element, which is what
        # `<enumeration stopped: StaleElementReferenceException>` was. The page's own controls are
        # what the occasion screen is re-grounded from instead.
        reading["page_controls_after_entry"] = visible_button_labels(driver)
        reading["occasion_word_scan_after_entry"] = _occasion_word_scan(driver, limit=30)
        reading["composer_host_after_entry"] = composer_host_evidence(driver)
        reading["occasion_screen"] = _occasion_screen_evidence(driver)
    menu = menu if menu is not None else dialog
    reading["menu_source"] = menu_source
    # The menu's own options, before anything is picked: this is the list OCCASION_TYPE_LABELS is
    # re-grounded from, and the reason a miss must never be widened to a neighbour (#1012).
    reading["occasion_options"] = composer_affordance_labels(menu)
    # Per-archetype hits — every mapped archetype is asked, not just the one being walked, so one
    # pass grounds the whole map. Asked the SAME way the walk picks (exact, then the word-bounded
    # fallback): exact alone answers False for every archetype on the live menu, whose options carry
    # title and description in one node ("Project Launch Share a new project milestone"), while the
    # same run clicks one of them — a reading that contradicts the walk grounds nothing.
    reading["type_hits"] = {
        key: bool(_composer_type_control(menu, labels, affordance_css))
        for key, labels in sorted(type_labels.items())
    }

    picked = _composer_type_control(menu, type_labels.get(archetype) or (), affordance_css)
    reading["occasion_type_present"] = picked is not None
    if picked is None:
        return graded(reading, occasion_composer_state(reading), occasion_composer_verdict(reading))
    picked.click()
    sleep(3)

    form, form_source = _composer_container(driver)
    form = form if form is not None else dialog
    reading["form_source"] = form_source
    editor = _composer_editor(form, editor_css)
    post_button = _composer_control(form, post_labels, exact=True, css=affordance_css)
    # The template chooser (#1621): picking the occasion type does not open the editor directly on
    # every archetype — LinkedIn interposes a template-picker screen ("Template 1"…"Template N",
    # "Back", "Next") with no editor of its own. `publish_occasion_natively` already clicks past it
    # (`TEMPLATE_CHOOSER_NEXT_LABELS`), but the read-only guard refuses ANY control labelled "next"
    # (`_SUBMIT_LABEL_PATTERNS`, "commit a form step") on principle — there is no override flag — so
    # this probe can verify the chooser resolved and never verify what is beyond it. That is a guard
    # boundary, not drift: grading it DRIFT would auto-file the same "known, already-handled" gap
    # every week forever. `chooser_next_present` names the anchor the shipped code itself clicks.
    reading["template_chooser_next_present"] = _composer_control(
        form, template_next_labels, exact=True, css=affordance_css) is not None
    reading.update({"editor_present": editor is not None,
                    "editor": element_evidence(editor) if editor is not None else None,
                    "post_button_present": post_button is not None,
                    "post_button": element_evidence(post_button) if post_button is not None
                    else None,
                    # Scoped to the FORM, never the page: a page-wide scan here answers with the
                    # feed behind the modal, which is what a re-grounding pass must never be handed
                    # (#1621).
                    "form_controls": composer_affordance_labels(form),
                    "form_container": element_evidence(form) if form is not None else None,
                    "deep_overlay_after_type": deep_overlay_evidence(driver)})
    try:
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
    except Exception:
        # Courtesy only — the driver is quit right after, and a failed Escape must not lose the
        # anchors this probe exists to report.
        pass
    return graded(reading, occasion_composer_state(reading), occasion_composer_verdict(reading))


# ────────────────────────────────── group share box (#932) ───────────────────────────────────
def group_composer_state(reading: Optional[dict]) -> str:
    """Three-state grade for one group-composer read. A share box that opened an editor with a Post
    button is ok. A share box that resolved but produced neither is drift. NO share box at all is
    unknown, deliberately: an announcement / admin-only group legitimately renders none, and
    production already treats that as 'rotate past this group', not a failure.
    """
    reading = dict(reading or {})
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if not reading.get("share_box_present"):
        return STATE_UNKNOWN
    return STATE_OK if (reading.get("editor_present") and reading.get("post_button_present")) \
        else STATE_DRIFT


def group_composer_verdict(reading: Optional[dict]) -> str:
    reading = dict(reading or {})
    state = group_composer_state(reading)
    if state == STATE_OK:
        return "share box, editor and Post button all resolved — a draft would publish here"
    if not str(reading.get("page_text") or "").strip():
        return "the group page did not render — re-run"
    if not reading.get("share_box_present"):
        return ("no share box on this group — production records it unpostable and rotates past "
                "it, which is correct for an announcement/admin-only group. Probe a group you can "
                "post in to ground the chain")
    if reading.get("dialog_present") is False:
        # The trigger was pressed and no composer container resolved anywhere, shadow roots
        # included — so the editor and the Post button were never asked a real question. Naming
        # them here is the mislabelling #1621 is about; `dialog_controls` is empty on purpose in
        # this case, because a page-wide list would describe the GROUP PAGE behind the composer.
        return ("the group share box was clicked and NO composer container resolved — re-ground "
                "the CONTAINER from `deep_overlay`; nothing below it was asked a real question")
    return (f"the share box opened but "
            f"{'the editor' if not reading.get('editor_present') else 'the Post button'} did not "
            f"resolve — re-ground from `dialog_controls`")


def probe_group_composer(driver, group_id: str, sleep=time.sleep) -> dict:
    """#932/#1013: open a group's share box and report whether the editor and Post button resolve.

    Read-only in the way that matters: it OPENS the composer (like `--probe-composer` does on the
    feed) because the editor and Post button do not exist until it is open, then closes it with
    Escape. **Nothing is typed and the Post button is never clicked**, so no group post can result
    from running this.
    """
    from selenium.webdriver import ActionChains
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.selenium_util import click_first

    (_entry_labels, _more_labels, post_labels, _type_labels, affordance_css, editor_css,
     _template_next_labels, chain_source) = _occasion_composer_chains()
    share_box_locators, share_source = _share_box_chains()
    wait = WebDriverWait(driver, 10)
    url = f"https://www.linkedin.com/groups/{group_id}/"
    driver.get(url)
    sleep(6)
    reading = {"group_id": str(group_id), "url": getattr(driver, "current_url", url),
               "chain_source": chain_source, "share_chain_source": share_source,
               "page_text": page_text_sample(driver)}

    share_box = click_first(driver, wait, share_box_locators, "Group share box",
                            required=False, warn_on_miss=False, max_try=1)
    reading["share_box_present"] = share_box is not None
    if share_box is None:
        reading["visible_controls"] = visible_button_labels(driver)
        return graded(reading, group_composer_state(reading), group_composer_verdict(reading))

    sleep(3)
    # Same container question as the occasion route, and the same answer: the group's composer is
    # the SAME share box, so it mounts in the same shadow root and a light-DOM editor lookup reads
    # a working composer as a group that refuses member posts (#1621).
    container, container_source = _composer_container(driver)
    editor = _composer_editor(container, editor_css)
    post_button = _composer_control(container, post_labels, exact=True, css=affordance_css)
    reading.update({"dialog_present": container is not None,
                    "container_source": container_source,
                    "container": element_evidence(container) if container is not None else None,
                    "editor_present": editor is not None,
                    "editor": element_evidence(editor) if editor is not None else None,
                    "post_button_present": post_button is not None,
                    "post_button": element_evidence(post_button) if post_button is not None
                    else None,
                    "deep_overlay": deep_overlay_evidence(driver),
                    # The COMPOSER's own controls, never the page's: falling back page-wide when
                    # nothing opened is what let a closed composer be described by the surface
                    # behind it (#1621). The group page's own controls still ship — under a name
                    # that says what they are.
                    "dialog_controls": composer_affordance_labels(container)
                    if container is not None else [],
                    **({} if container is not None
                       else {"page_controls": visible_button_labels(driver)})})
    try:
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
    except Exception:
        # Courtesy only — the driver is quit right after, and a failed Escape must not lose the
        # anchors this probe exists to report.
        pass
    return graded(reading, group_composer_state(reading), group_composer_verdict(reading))


# ──────────────────────────── group membership (issue #1052) ─────────────────────────────────
# The page's OWN words for whether we are in this group. Text and aria-label only, never class
# names. This is the reading the reporter's bug is about: production walked onto a group feed that
# was offering to let it JOIN and commented anyway, because nothing ever asked the page.
_GROUP_JOIN_MARKERS = ("join", "request to join")
_GROUP_PENDING_MARKERS = ("requested", "pending", "withdraw")
_GROUP_MEMBER_MARKERS = ("leave",)
# Headings under which a group anchor is an OFFER, not a membership. The 2026-08-07 live directory
# rendered "Groups you might be interested in" on the same page as the joined list, and the sync
# reads both.
_GROUP_RECOMMENDATION_MARKERS = ("might be interested", "may like", "you might like", "recommend",
                                 "suggested", "discover")

# Controls scoped to the group's OWN header, plus every control on the page for comparison.
# The scoping is the point: LinkedIn renders a "Join" button per card in the groups-you-may-like
# rail, so keying membership off any Join on the page is exactly the #1012 hazard — a control whose
# label names a different entity than the target. The probe reports both so the live run says
# whether the scope is doing any work.
_GROUP_HEADER_JS = """
const out = {h1: '', levels: 0, header_controls: [], all_controls: []};
const label = (b) => ((b.getAttribute('aria-label') || b.innerText || '').trim()).slice(0, 80);
const seen = new Set();
for (const b of document.querySelectorAll('button')) {
  const l = label(b);
  if (l && !seen.has(l)) { seen.add(l); out.all_controls.push(l); }
  if (out.all_controls.length >= 40) break;
}
const h1 = document.querySelector('main h1') || document.querySelector('h1');
if (h1) {
  out.h1 = (h1.innerText || '').trim().slice(0, 120);
  let node = h1;
  for (let i = 0; i < 6 && node.parentElement; i++) {
    node = node.parentElement;
    out.levels = i + 1;
    if (node.querySelectorAll('button').length) break;
  }
  const hseen = new Set();
  for (const b of node.querySelectorAll('button')) {
    const l = label(b);
    if (l && !hseen.has(l)) { hseen.add(l); out.header_controls.push(l); }
    if (out.header_controls.length >= 20) break;
  }
}
return out;
"""

# Every /groups/<id> anchor on the directory with the heading it sits under. `_enumerate_joined_groups`
# takes every one of these as a JOINED group, so the headings are the evidence for whether that is
# true — a "Groups you may like" anchor is a recommendation, not a membership.
#
# The section is the NEAREST PRECEDING heading in document order, not a heading found by walking the
# anchor's ancestors: the 2026-08-07 live run attributed a section to none of its 40 anchors because
# the directory's own section headings ("Your groups", "Requested") are neither h1–h3 nor ancestors
# of the cards beneath them. A probe whose one discriminating reading comes back empty everywhere is
# not reporting "no recommendations", it is reporting nothing.
#
# The anchor cap matches `_enumerate_joined_groups`' own `slice(0,60)` for the same reason: that run
# capped anchors at 40 against 55 enumerated ids, which reads as 15 ids the sync invented when it is
# only the probe's own ceiling. `anchor_total` keeps the truncation visible either way.
#
# `controls` carries the directory's own per-row controls WITH the section each sits under, because
# that is the evidence for the production zero-walk cross-check (#1316): on 2026-08-14 the joined
# list rendered one `More options for <group>` button per row and the recommendation rail rendered
# none, which is what makes that control able to say "your groups are on the page" when the walk
# returns nothing. `crosscheck` counts the selector production actually ships, so a rotated label
# shows up here rather than as a tripwire that silently answers zero.
_GROUP_DIRECTORY_JS = """
const out = {headings: [], anchors: [], anchor_total: 0, controls: [], crosscheck: null};
const headingNodes = [];
for (const h of document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')) {
  const t = (h.innerText || '').trim();
  if (!t) continue;
  headingNodes.push([h, t.slice(0, 80)]);
  if (out.headings.length < 12) out.headings.push(t.slice(0, 80));
}
const seen = new Set();
for (const a of document.querySelectorAll("a[href*='/groups/']")) {
  const m = (a.getAttribute('href') || '').match(/\\/groups\\/(\\d+)/);
  if (!m) continue;
  const id = m[1];
  if (seen.has(id)) continue;
  seen.add(id);
  out.anchor_total += 1;
  if (out.anchors.length >= 60) continue;
  let section = '';
  for (const [node, text] of headingNodes) {
    if (node.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING) section = text;
    else break;
  }
  out.anchors.push({id: id, text: (a.innerText || '').trim().split('\\n')[0].slice(0, 80),
                    section: section});
}
const cseen = new Set();
for (const b of document.querySelectorAll('main button')) {
  const l = ((b.getAttribute('aria-label') || b.innerText || '').trim()).slice(0, 80);
  if (!l || cseen.has(l)) continue;
  cseen.add(l);
  let section = '';
  for (const [node, text] of headingNodes) {
    if (node.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) section = text;
    else break;
  }
  out.controls.push({label: l, section: section});
  if (out.controls.length >= 120) break;
}
try { out.crosscheck = document.querySelectorAll(arguments[0]).length; }
catch (e) { out.crosscheck = null; }
return out;
"""


# Carried copy of `engagement.feed._GROUPS_DIRECTORY_CROSSCHECK_SEL` for images that predate #1316,
# same posture as `_share_box_chains`. `TestGroupsCrosscheckSelectorCopy` fails the build if it
# drifts from the shipped selector — a probe grading a tripwire nothing ships grounds nothing.
_CARRIED_GROUPS_DIRECTORY_CROSSCHECK_SEL = "button[aria-label^='More options for ']"


def _groups_directory_crosscheck() -> tuple:
    """The directory zero-walk tripwire production ships, and where this run read it from."""
    try:
        from cqc_lem.app.engagement.feed import _GROUPS_DIRECTORY_CROSSCHECK_SEL
        return str(_GROUPS_DIRECTORY_CROSSCHECK_SEL), "image"
    except Exception:
        return _CARRIED_GROUPS_DIRECTORY_CROSSCHECK_SEL, "script"


def _first_few(values: Optional[list], limit: int = 5) -> str:
    """A verdict lists evidence, so a list it cut short has to say so — the 2026-08-07 run's verdict
    named 5 of 6 stale ids and read like the whole set.
    """
    values = [str(v) for v in (values or [])]
    shown = ", ".join(values[:limit])
    return f"{shown}, +{len(values) - limit} more" if len(values) > limit else shown


def _labels_matching(labels: Optional[list], markers: tuple) -> list:
    """Every label whose own text carries one of these markers, kept verbatim as evidence."""
    out = []
    for label in labels or []:
        text = str(label or "")
        if any(marker in text.lower() for marker in markers):
            out.append(text[:80])
    return out


def _control_labels_matching(labels: Optional[list], markers: tuple) -> list:
    """Controls whose label LEADS with one of these action words, not merely contains it.

    A control label often carries the group's own NAME — the 2026-08-07 header rendered
    `More options for <group>` — so a substring match makes the membership answer depend on what the
    group is called: a group named "Join the Data Guild" would read `not_member` while its share box
    was sitting right there. That is the #1012 hazard one layer down, in the reading rather than the
    click, and it flips the answer to the one direction that must never be wrong. LinkedIn's real
    membership controls all lead with the verb ("Join", "Request to join", "Leave", "Requested",
    "Withdraw request"), so anchoring at the start keeps every live reading and fails to `unknown`
    (re-ground it) instead of to a confident wrong answer.
    """
    out = []
    for label in labels or []:
        text = str(label or "")
        stripped = text.strip().lower()
        if any(stripped.startswith(marker) for marker in markers):
            out.append(text[:80])
    return out


def group_membership_signal(header_controls: Optional[list], share_box_present: bool = False) -> str:
    """WHICH reading decided the answer — the fix is written against the signal, not the word.

    The 2026-08-07 live run answered `member` for a group whose header carried no membership control
    at all: every marker missed and the share box carried it. Reporting only the word made that read
    as "the header says member", which would have sent the fix looking for a Leave button that this
    surface does not render.
    """
    if _control_labels_matching(header_controls, _GROUP_PENDING_MARKERS):
        return "pending_control"
    if _control_labels_matching(header_controls, _GROUP_MEMBER_MARKERS):
        return "leave_control"
    if _control_labels_matching(header_controls, _GROUP_JOIN_MARKERS):
        return "join_control"
    return "share_box" if share_box_present else "none"


_MEMBERSHIP_BY_SIGNAL = {"pending_control": "pending", "leave_control": "member",
                         "join_control": "not_member", "share_box": "member", "none": "unknown"}


def group_membership_answer(header_controls: Optional[list], share_box_present: bool = False) -> str:
    """The three-valued answer a membership check would key on, read from the group HEADER only.

    `unknown` is a real answer and the one that must never be actioned: a page that will not say
    whether we belong is not evidence that we left, so a fix reading `unknown` has to leave the
    stored membership exactly as it was.
    """
    return _MEMBERSHIP_BY_SIGNAL[group_membership_signal(header_controls, share_box_present)]


def group_enumeration_findings(directory: Optional[dict]) -> dict:
    """What the directory read says about `_enumerate_joined_groups` ITSELF, rather than about any
    one membership.

    The sync takes every `/groups/<id>` anchor on the page as a joined group, so an id it returned
    that sits under "Groups you might be interested in" is a membership the DB will invent — and
    LEM will then comment in a group the user never joined, which is #1052 pointing the other way.
    `sections_readable` is what keeps that honest: no attributed section means the question was not
    answered, never that the answer was no.
    """
    directory = dict(directory or {})
    anchors = [dict(a or {}) for a in (directory.get("anchors") or [])]
    enumerated = [str(row[0]) for row in (directory.get("enumerated") or []) if row]
    by_id = {str(a.get("id")): str(a.get("section") or "") for a in anchors}
    anchor_total = directory.get("anchor_total")
    anchor_total = len(anchors) if anchor_total in (None, "") else int(anchor_total)
    recommended = [gid for gid in enumerated
                   if _labels_matching([by_id.get(gid)], _GROUP_RECOMMENDATION_MARKERS)]
    crosscheck = directory.get("crosscheck_count")
    # The tripwire counts a per-JOINED-row control, so only anchors the walk would KEEP can make a
    # zero read of it evidence of anything. A directory carrying nothing but the recommendation rail
    # is a genuinely group-less account: production enumerates zero, counts zero controls, and grades
    # it the quiet day it is — so measuring the tripwire against the rail's own anchors would file a
    # drift finding against a walk that is working.
    joined_anchors = [a for a in anchors
                      if not _labels_matching([a.get("section")], _GROUP_RECOMMENDATION_MARKERS)]
    return {"anchor_total": anchor_total,
            "anchors_truncated": anchor_total > len(anchors),
            "sections_readable": any(by_id.values()),
            "joined_anchors": len(joined_anchors),
            "enumerated_under_recommendation": recommended,
            # The tripwire that decides whether a zero enumeration is graded a defect or a quiet day
            # (#1316). Zero rows for it while the page carries group anchors means production's zero
            # read would come back `empty` — silent — and this is the only place that shows.
            "crosscheck_blind": bool(directory.get("crosscheck_selector")) and crosscheck == 0
                                and bool(joined_anchors),
            # Only meaningful when the anchor list was not cut short — otherwise every id past the
            # cap looks invented.
            "enumerated_not_anchored": ([gid for gid in enumerated if gid not in by_id]
                                        if anchor_total <= len(anchors) else [])}


def stale_set_grounded(reading: Optional[dict]) -> bool:
    """Whether `stored_not_live` is evidence of anything at all.

    It is a set difference, so it inherits the enumeration's blind spots: if the sync matched none of
    the page's anchors, EVERY enabled group lands in it and the list says the probe couldn't see the
    directory, not that the user left six groups. Same when the DB list was unreadable — an empty
    enabled set makes an empty difference, which would otherwise read as a clean bill of health.
    """
    reading = dict(reading or {})
    directory = dict(reading.get("directory") or {})
    if not reading.get("enabled_ids_readable", True):
        return False
    if not str(directory.get("page_text") or "").strip():
        return False
    return not (directory.get("anchors") and not directory.get("enumerated"))


def group_membership_state(reading: Optional[dict]) -> str:
    """`drift` is reserved for the finding that blocks the fix: the group page RENDERED and still
    said nothing either way. `not_member` is not drift — it is the probe working, and it is the
    reporter's own symptom showing up in the report.

    A directory whose anchors could be attributed to NO section is drift for the same reason: this
    surface is swept weekly, and the sweep only ever looks at `drift`, so grading an unanswerable
    reading `ok` is how the enumeration question stays open forever with a green report over it.
    """
    reading = dict(reading or {})
    group = dict(reading.get("group_page") or {})
    directory = dict(reading.get("directory") or {})
    findings = group_enumeration_findings(directory)
    states = []
    if str(directory.get("page_text") or "").strip():
        # Since #1316 the walk returns a SUBSET of the page's `/groups/` anchors by design, so the
        # blind question is about the anchors it would keep: a page carrying only the recommendation
        # rail is an account in no groups, and the sync returning nothing there is it working.
        blind = findings["joined_anchors"] and not directory.get("enumerated")
        unattributed = directory.get("anchors") and not findings["sections_readable"]
        states.append(STATE_DRIFT if (blind or unattributed
                                      or findings["enumerated_under_recommendation"]
                                      or findings["crosscheck_blind"]
                                      or findings["enumerated_not_anchored"]) else STATE_OK)
    else:
        states.append(STATE_UNKNOWN)
    if not group.get("group_id"):
        states.append(STATE_UNKNOWN)
    elif not str(group.get("page_text") or "").strip():
        states.append(STATE_UNKNOWN)
    else:
        states.append(STATE_OK if group.get("membership") != "unknown" else STATE_DRIFT)
    return worst_state(states)


def group_membership_verdict(reading: Optional[dict]) -> str:
    """The prose half of the grade: what each half of the read established, and what it did NOT."""
    reading = dict(reading or {})
    group = dict(reading.get("group_page") or {})
    directory = dict(reading.get("directory") or {})
    stale = [str(g) for g in (reading.get("stored_not_live") or [])]
    findings = group_enumeration_findings(directory)
    parts = []
    if not str(directory.get("page_text") or "").strip():
        parts.append("the groups directory did not render — re-run")
    elif findings["joined_anchors"] and not directory.get("enumerated"):
        parts.append("the directory rendered group anchors that `_enumerate_joined_groups` matched "
                     "none of — the sync is blind and every stored membership is unverifiable")
    else:
        parts.append(f"the directory enumerated {len(directory.get('enumerated') or [])} group(s) "
                     f"from {findings['anchor_total']} anchor(s)")
        if findings["enumerated_under_recommendation"]:
            parts.append(f"{len(findings['enumerated_under_recommendation'])} enumerated id(s) sit "
                         f"under a recommendation heading "
                         f"({_first_few(findings['enumerated_under_recommendation'])}) — the sync "
                         f"stores groups the user never joined")
        elif not findings["sections_readable"]:
            parts.append("no anchor could be attributed to a section heading, so whether the sync "
                         "counts recommendation cards as joins is UNANSWERED — re-ground "
                         "`_GROUP_DIRECTORY_JS`'s heading walk before trusting the enumeration")
        if findings["enumerated_not_anchored"]:
            parts.append(f"{len(findings['enumerated_not_anchored'])} enumerated id(s) are on no "
                         f"anchor the probe read ({_first_few(findings['enumerated_not_anchored'])})")
        if findings["crosscheck_blind"]:
            parts.append(f"the zero-walk tripwire `{directory.get('crosscheck_selector')}` matched "
                         f"NOTHING on a directory that rendered group anchors — a sync that "
                         f"enumerates zero would be graded a quiet day and stay silent; re-ground "
                         f"`_GROUPS_DIRECTORY_CROSSCHECK_SEL` from `controls`")
    if not group.get("group_id"):
        parts.append("no group to probe — pass a group id")
    elif not str(group.get("page_text") or "").strip():
        parts.append("the group page did not render — re-run")
    elif group.get("membership") == "unknown":
        parts.append("the group page rendered but its header carried no join/leave control — "
                     "membership is unreadable, so a membership check would have nothing to key on "
                     "and must change nothing; re-ground from `header_controls`")
    elif group.get("membership_signal") == "share_box":
        parts.append("the group header carried NO membership control — `member` comes only from the "
                     f"share box resolving, next to {group.get('header_controls') or []}; a fix must "
                     "read presence-of-share-box + absence-of-Join, not a Leave button")
    else:
        parts.append(f"the group header reads `{group.get('membership')}` from "
                     f"`{group.get('membership_signal')}` in {group.get('header_controls') or []}")
    if group.get("group_id") and reading.get("target_source") == "directory":
        parts.append("that group came from the live directory, NOT from the DB — its membership is "
                     "not the #1052 symptom whatever it says")
    if not reading.get("enabled_ids_readable", True):
        parts.append("the enabled-group list could not be read from the DB, so nothing here says "
                     "which groups production actually comments in")
    elif stale and stale_set_grounded(reading):
        parts.append(f"{len(stale)} group(s) enabled in the DB were not enumerated live "
                     f"({_first_few(stale)}) — the #1052 symptom")
    elif stale:
        parts.append(f"the {len(stale)} enabled group(s) the directory did not list "
                     f"({_first_few(stale)}) are UNVERIFIABLE, not stale — the enumeration this set "
                     f"is differenced against saw nothing")
    return "; ".join(parts)


def probe_group_membership(driver, user_id: int = 1, group_id: Optional[str] = None,
                           enabled_ids: Optional[list] = None,
                           enumerate_groups: Optional[Callable] = None,
                           sleep: Callable[[float], None] = time.sleep) -> dict:
    """#1052: report whether LinkedIn will tell us that a user has LEFT a group we still comment in.

    Two reads, because the bug has two halves. The directory read runs the SHIPPED
    `_enumerate_joined_groups` against `/groups/` and puts its output next to the page's own anchors
    and section headings — that is what says whether the weekly sync can see a membership ending, or
    is picking up recommendation cards as joins. The group read opens ONE group the DB has enabled
    and reports what its header says about us.

    STRICTLY read-only: it navigates and reads. No control is clicked, so nothing is joined, left or
    posted, and no stored membership is changed.
    """
    if enumerate_groups is None:
        from cqc_lem.app.engagement.feed import _enumerate_joined_groups as enumerate_groups
    # An unreadable DB list is not an empty one: it makes `stored_not_live` empty, which is the exact
    # shape of "nothing is stale". Say which happened.
    enabled_ids_readable = True
    enabled_ids_error = ""
    if enabled_ids is None:
        try:
            from cqc_lem.utilities.db import get_enabled_group_ids
            enabled_ids = [str(g) for g in (get_enabled_group_ids(user_id) or [])]
        except Exception as e:
            enabled_ids, enabled_ids_readable = [], False
            enabled_ids_error = f"{type(e).__name__}: {e}"[:200]
    enabled_ids = [str(g) for g in (enabled_ids or [])]

    crosscheck_sel, crosscheck_source = _groups_directory_crosscheck()
    enumerated = [(str(gid), name) for gid, name in (enumerate_groups(driver) or [])]
    directory = driver.execute_script(_GROUP_DIRECTORY_JS, crosscheck_sel) or {}
    directory = {"url": "https://www.linkedin.com/groups/",
                 "page_text": page_text_sample(driver),
                 "enumerated": [list(row) for row in enumerated],
                 "headings": list(directory.get("headings") or []),
                 "anchors": list(directory.get("anchors") or []),
                 "anchor_total": directory.get("anchor_total"),
                 "controls": list(directory.get("controls") or []),
                 "crosscheck_selector": crosscheck_sel,
                 "crosscheck_source": crosscheck_source,
                 "crosscheck_count": directory.get("crosscheck")}
    directory.update(group_enumeration_findings(directory))

    live_ids = {gid for gid, _ in enumerated}
    reading = {"user_id": user_id,
               "enabled_group_ids": enabled_ids,
               "enabled_ids_readable": enabled_ids_readable,
               # The reporter's symptom, as a set difference: production comments in these, the
               # directory does not list them.
               "stored_not_live": [gid for gid in enabled_ids if gid not in live_ids],
               "directory": directory}
    if enabled_ids_error:
        reading["enabled_ids_error"] = enabled_ids_error
    reading["stored_not_live_grounded"] = stale_set_grounded(reading)

    target = str(group_id) if group_id else (enabled_ids[0] if enabled_ids
                                             else (sorted(live_ids)[0] if live_ids else ""))
    reading["target_source"] = ("argument" if group_id else
                                "db_enabled" if enabled_ids else
                                "directory" if live_ids else "none")
    group_page = {"group_id": target}
    if target:
        from selenium.webdriver.support.ui import WebDriverWait

        from cqc_lem.app.engagement.feed import _GROUP_SHARE_BOX_LOCATORS
        from cqc_lem.utilities.selenium_util import find_first

        url = f"https://www.linkedin.com/groups/{target}/"
        driver.get(url)
        sleep(6)
        header = driver.execute_script(_GROUP_HEADER_JS) or {}
        share_box = find_first(driver, WebDriverWait(driver, 10), _GROUP_SHARE_BOX_LOCATORS,
                               "Group share box", required=False, warn_on_miss=False, max_try=1,
                               visible_only=True)
        group_page.update({
            "url": getattr(driver, "current_url", url),
            "page_text": page_text_sample(driver),
            "group_name": str(header.get("h1") or ""),
            "header_scope_levels": header.get("levels") or 0,
            "header_controls": list(header.get("header_controls") or []),
            "page_controls": list(header.get("all_controls") or []),
            "share_box_present": share_box is not None,
        })
        group_page["join_controls_in_header"] = _control_labels_matching(
            group_page["header_controls"], _GROUP_JOIN_MARKERS)
        group_page["join_controls_on_page"] = _control_labels_matching(
            group_page["page_controls"], _GROUP_JOIN_MARKERS)
        group_page["membership_signal"] = group_membership_signal(group_page["header_controls"],
                                                                   group_page["share_box_present"])
        group_page["membership"] = group_membership_answer(group_page["header_controls"],
                                                           group_page["share_box_present"])
    reading["group_page"] = group_page
    return graded(reading, group_membership_state(reading), group_membership_verdict(reading))


# ──────────────────── group-feed comment composer (issues #916 / #928) ────────────────────────
# #916 widened the composer lookup from the post CARD to `_single_post_scope`, because the
# card-scoped one missed on every post of every run — 408 misses in 18h, every one on a `/groups/`
# URL — and it downgraded that miss to DEBUG, because a miss is a skip production already handles.
# Both are right, and together they made the lane SILENT whether or not the widening works: the
# three days before #916 examined 2,515 group posts and landed ONE comment.
#
# Nothing grounded this surface. `--group-composer` grounds the group SHARE BOX (posting INTO a
# group, #932) and `--probe-composer` the home feed's; neither touches the per-post COMMENT composer
# on a group feed, which is what `auto_comment_in_groups` reaches through `comment_on_feed_inline`.
#
# The home feed rides along as the CONTROL on every run. "No composer in the group" is only a
# statement about groups next to a feed where the SAME chain, in the SAME session, resolves one.
_GROUP_FEED_URL = "https://www.linkedin.com/groups/{group_id}/"


def _locator_hits(scope, locators) -> dict:
    """How many elements each rung of a shipped locator chain matches inside ONE scope.

    Every rung is a different route to the same control and LinkedIn keeps several alive at once, so
    WHICH rung is carrying the surface is the reading a re-grounding pass is written from — that is
    what the `live count:` comments beside `_COMMENT_ACTION_LOCATORS` record, and they were taken on
    the HOME feed (#816). A rung that raises is reported as its exception rather than as a zero: a
    zero is evidence, an unreadable rung is not.
    """
    hits = {}
    for by, selector in locators or []:
        key = f"{by}={selector}"
        try:
            hits[key] = len(scope.find_elements(by, selector))
        except Exception as e:
            hits[key] = f"<{type(e).__name__}>"
    return hits


def merge_locator_hits(per_card) -> dict:
    """Sum per-card locator hits into one chain-wide tally, keeping the chain's own order.

    A rung that raised on some card contributes nothing to the sum but keeps its own count of
    unreadable cards, so a chain that looks like a clean zero can still say it was never read.
    """
    totals: dict = {}
    errors: dict = {}
    for hits in per_card or []:
        for key, value in (hits or {}).items():
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
            else:
                totals.setdefault(key, 0)
                errors[key] = errors.get(key, 0) + 1
    for key, count in errors.items():
        totals[f"{key} (unreadable on {count} card(s))"] = totals.pop(key)
    return totals


# Every URN-shaped string near ONE card, and where it sits — the evidence the #2151 key chain is
# grounded from. Deliberately BROADER than production's `_URN_RE`: a group card that keys on the
# content hash may still carry its identity under an entity type or an encoding production does not
# read (a groupPost URN, a percent-encoded href, a tracking blob), and "the card carries no URN" is
# only a finding once every attribute on the card, its single-post ancestors and its descendants
# has been read. Values are truncated; nothing is clicked.
_CARD_URN_EVIDENCE_JS = r"""
const card = arguments[0];
const cap = arguments[1] || 40;
const RE = /urn(?::|%3A)li(?::|%3A)[A-Za-z_]+(?::|%3A)[^\s"'&,)<>]{1,80}/ig;
const out = [];
const seen = new Set();
const read = (el, rel) => {
  if (!el || !el.attributes) return;
  for (const a of el.attributes) {
    const v = a.value || '';
    RE.lastIndex = 0;
    let m;
    while ((m = RE.exec(v)) && out.length < cap) {
      const key = rel + '|' + a.name + '|' + m[0];
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({rel: rel, tag: el.tagName.toLowerCase(), attr: a.name, urn: m[0].slice(0, 120)});
    }
  }
};
read(card, 'self');
let p = card.parentElement, depth = 0;
while (p && depth < 12) {
  read(p, 'ancestor:' + (depth + 1));
  p = p.parentElement; depth++;
}
if (card.querySelectorAll) {
  for (const d of card.querySelectorAll('*')) { if (out.length >= cap) break; read(d, 'descendant'); }
}
const hrefs = [];
if (card.querySelectorAll) {
  for (const a of card.querySelectorAll('a[href]')) {
    const h = a.getAttribute('href') || '';
    if (/\/feed\/update\/|\/posts\/|\/groups\/|activity|ugcPost|groupPost/i.test(h)) {
      hrefs.push(h.split('?')[0].slice(0, 160));
      if (hrefs.length >= 12) break;
    }
  }
}
return {hits: out, post_hrefs: hrefs};
"""


# #2593: a hash-keyed home card may still carry its URN where `_CARD_URN_EVIDENCE_JS` never looks —
# in a SIBLING subtree under an ancestor (the scope below, bounded exactly like production's
# `_URN_SCAN_JS`: it stops before the first ancestor spanning more than one comment action), in an
# attribute that hydrates late, or encoded inside an identity-shaped non-URN attribute. Read-only:
# attributes and text only, nothing is clicked or opened.
_CARD_DEEP_EVIDENCE_JS = _COMMENT_ACTION_JS + r"""
const card = arguments[0];
const cap = arguments[1] || 40;
const RE = /urn(?::|%3A)li(?::|%3A)[A-Za-z_]+(?::|%3A)[^\s"'&,)<>]{1,80}/ig;
const count = (root) => {
  let n = 0;
  for (const b of root.querySelectorAll("button, [role='button']")) { if (isCommentAction(b)) n++; }
  return n;
};
let scope = card, p = card.parentElement, depth = 0;
while (p && depth < 12) {
  if (count(p) > 1) break;
  scope = p; p = p.parentElement; depth++;
}
const scope_hits = [];
const seen = new Set();
const nodes = [scope].concat(Array.from(scope.querySelectorAll('*')));
for (const el of nodes) {
  if (scope_hits.length >= cap) break;
  if (!el.attributes) continue;
  for (const a of el.attributes) {
    RE.lastIndex = 0;
    const m = RE.exec(a.value || '');
    if (!m) continue;
    const rel = el === card ? 'card' : card.contains(el) ? 'card_descendant'
      : el.contains(card) ? 'ancestor' : 'sibling';
    const k = rel + '|' + a.name + '|' + m[0];
    if (seen.has(k)) continue;
    seen.add(k);
    scope_hits.push({rel: rel, tag: el.tagName.toLowerCase(), attr: a.name, urn: m[0].slice(0, 120)});
    if (scope_hits.length >= cap) break;
  }
}
const ident = [];
const IDENT = /^(componentkey|data-view-tracking-scope|data-id|data-[a-z0-9-]+)$/i;
for (const a of (card.attributes || [])) {
  if (IDENT.test(a.name)) ident.push({attr: a.name, value: (a.value || '').slice(0, 200)});
  if (ident.length >= 20) break;
}
const txt = (card.innerText || '').slice(0, 600).toLowerCase();
return {scope_hits: scope_hits, scope_nodes: nodes.length, identity_attrs: ident,
        card_text_head: txt};
"""

_URN_IN_TEXT_RE = re.compile(r"urn(?::|%3A)li(?::|%3A)[A-Za-z_]+(?::|%3A)[^\s\"'&,)<>]{1,80}", re.I)
_B64_CHUNK_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")


def decode_embedded_urns(value: str) -> list:
    """#2593: every `urn:li:` string hiding in one attribute value, plain, percent- or base64-encoded.

    Purely a reading aid for the probe report; nothing here feeds production's key chain.
    """
    import base64
    from urllib.parse import unquote

    found: list = []

    def _add(text: str) -> None:
        for m in _URN_IN_TEXT_RE.finditer(text or ""):
            urn = unquote(m.group(0))[:120]
            if urn not in found:
                found.append(urn)

    value = value or ""
    _add(value)
    _add(unquote(value))
    for chunk in _B64_CHUNK_RE.findall(value):
        padded = chunk + "=" * (-len(chunk) % 4)
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                _add(decoder(padded).decode("utf-8", "ignore"))
            except Exception:
                continue
    return found


def classify_card_kind(text: str) -> Optional[str]:
    """#2593: promoted / suggested / reshare when the card's own text head says so, else None."""
    head = (text or "").lower()
    if re.search(r"\bpromoted\b", head):
        return "promoted"
    if re.search(r"\bsuggested\b", head):
        return "suggested"
    if re.search(r"\b(reposted|reshared|shared this)\b", head):
        return "reshare"
    return None


def _scope_hit_keys(reading: Any) -> set:
    hits = (reading or {}).get("scope_hits") or []
    return {(h.get("rel"), h.get("attr"), h.get("urn")) for h in hits if isinstance(h, dict)}


def card_deep_evidence(driver, card, sleep: Callable[[float], None] = time.sleep) -> dict:
    """#2593: the wider read for ONE hash-keyed home card — scope subtree, late hydration, encoded ids.

    Two reads of the single-post scope, the second after `scrollIntoView` plus a bounded wait, so a
    URN that only hydrates once the card is on screen shows up in `hydrated_hits`.
    """
    out: dict = {}
    try:
        first = driver.execute_script(_CARD_DEEP_EVIDENCE_JS, card, 40) or {}
        first = first if isinstance(first, dict) else {}
        out["scope_hits"] = first.get("scope_hits") or []
        out["scope_nodes"] = first.get("scope_nodes")
        identity = []
        for item in first.get("identity_attrs") or []:
            if not isinstance(item, dict):
                continue
            entry = {"attr": item.get("attr"), "value": str(item.get("value") or "")[:200]}
            decoded = decode_embedded_urns(entry["value"])
            if decoded:
                entry["decoded_urns"] = decoded
            identity.append(entry)
        out["identity_attrs"] = identity
        out["card_kind"] = classify_card_kind(first.get("card_text_head") or "")
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center'});", card)
        sleep(1.5)
        second = driver.execute_script(_CARD_DEEP_EVIDENCE_JS, card, 40) or {}
        before = _scope_hit_keys(first)
        out["hydrated_hits"] = [
            h for h in (second.get("scope_hits") or [])
            if isinstance(h, dict) and (h.get("rel"), h.get("attr"), h.get("urn")) not in before]
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def card_urn_evidence(driver, card, sleep: Callable[[float], None] = time.sleep) -> dict:
    """#2151: what the shipped key chain reads off ONE card, beside every URN the card carries.

    `key_source` is production's own answer (`_feed_post_identity`); `hits` is the broad scan it is
    graded against. A `hash` key beside a non-empty `hits` is the drift this capture exists for.
    A `hash` card also gets `deep` (#2593): the single-post scope, a post-hydration re-read and the
    card's identity-shaped attributes.
    """
    from cqc_lem.app.engagement.feed import _feed_post_identity

    reading: dict = {}
    try:
        key, source = _feed_post_identity(card, "", "", driver=driver)
        reading["key_source"] = source
        reading["key"] = key if source != "hash" else None
    except Exception as e:
        reading["key_source"] = f"<{type(e).__name__}>"
    try:
        found = driver.execute_script(_CARD_URN_EVIDENCE_JS, card, 40) or {}
    except Exception as e:
        found = {"error": f"{type(e).__name__}: {e}"[:200]}
    reading.update(found if isinstance(found, dict) else {})
    if reading.get("key_source") == "hash":
        reading["deep"] = card_deep_evidence(driver, card, sleep=sleep)
    return reading


def _visible_editable_candidates(
    driver: Any, scope: Optional[Any] = None,
) -> Optional[list[dict[str, Any]]]:
    """Read editable DOM candidates without returning labels or user-entered values."""
    script = """
const start = arguments[0] || document;
const selector = 'div[role="textbox"], [contenteditable="true"], textarea, input:not([type="hidden"])';
const seen = new Set();
const out = [];
function visit(root, depth) {
  if (!root || depth > 6) return;
  let nodes = [];
  try { nodes = root.querySelectorAll(selector); } catch (e) { return; }
  for (const node of nodes) {
    if (seen.has(node)) continue;
    seen.add(node);
    const rect = node.getBoundingClientRect();
    if (!(rect.width && rect.height)) continue;
    const labels = [node.getAttribute('aria-label'), node.getAttribute('title'),
      node.getAttribute('placeholder'), node.getAttribute('data-placeholder')].filter(Boolean);
    const hasComment = labels.some(s => /comment/i.test(s));
    const hasReply = labels.some(s => /reply/i.test(s));
    out.push({tag: node.tagName.toLowerCase(), role: node.getAttribute('role') || '',
      contenteditable: node.getAttribute('contenteditable') || '',
      testid_present: !!(node.getAttribute('data-testid') || node.getAttribute('data-test-id')),
      comment_labelled: hasComment && !hasReply, reply_labelled: hasReply});
    if (node.shadowRoot) visit(node.shadowRoot, depth + 1);
  }
  let all = [];
  try { all = root.querySelectorAll('*'); } catch (e) { return; }
  for (const node of all) if (node.shadowRoot) visit(node.shadowRoot, depth + 1);
}
visit(start, 0);
return out;
"""
    try:
        return driver.execute_script(script, scope if scope is not None else None) or []
    except Exception as error:
        log_debug("Editable candidate census failed", error_type=type(error).__name__)
        return None


def _is_post_comment_editable_candidate(candidate: dict[str, Any]) -> bool:
    """True for a comment composer label, never a reply box beneath an existing comment."""
    return bool(candidate.get("comment_labelled")) and not bool(candidate.get("reply_labelled"))


def _walk_feed_composers(driver, feed: str, url: str, max_cards: int = 3,
                         sleep: Callable[[float], None] = time.sleep) -> dict:
    """Walk ONE feed and report, per card, whether a comment composer resolves — and from WHERE.

    Read-only in the sense `--permalink-comment` already is: it clicks each card's own Comment
    button so the composer mounts, describes what mounted, and presses Escape. Nothing is typed and
    nothing is submitted, so no comment can be left.

    The read-only editable census records page candidates before, while, and after clicks using
    `page_editable_candidates_before`, `page_comment_editables_before`, per-card
    `page_editable_candidate_shapes`, and `editable_candidate_scan_readable`. This distinguishes a
    mounted but unresolved comment editor from a surface where no editor appeared.

    It calls the SHIPPED chain (`_card_for_textbox` → `_COMMENT_ACTION_LOCATORS` →
    `_post_composer_for_card`), never a copy of it: an inlined duplicate grounds whatever the
    probe's author last pasted, which is how the reaction probe once reported `cards_found: 0`
    against a build whose walk was already fixed.
    """
    from selenium.webdriver import ActionChains
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.app.engagement.feed import (
        _COMMENT_ACTION_LOCATORS,
        _FEED_CARD_CROSSCHECK_SEL,
        _is_post_comment_box,
        _post_composer_for_card,
        _single_post_scope,
    )
    from cqc_lem.utilities.linkedin.cards import _FEED_POST_TEXT_SEL, _card_for_textbox
    from cqc_lem.utilities.linkedin.composer import _visible_composers
    from cqc_lem.utilities.selenium_util import click_first, find_first

    wait = WebDriverWait(driver, 10)
    reading: dict = {"feed": feed, "url": url, "cards": []}
    try:
        driver.get(url)
        sleep(5)
        # Both feeds lazy-load: on the first paint a group feed can carry no post cards at all, and
        # "found nothing" would be indistinguishable from "the anchors are gone".
        for _ in range(2):
            driver.execute_script("window.scrollBy(0, 900);")
            sleep(2)
    except Exception as e:
        reading["error"] = f"{type(e).__name__}: {e}"[:200]
        return reading
    reading["url"] = str(getattr(driver, "current_url", url) or url)[:200]
    reading["page_text"] = page_text_sample(driver)

    try:
        boxes = list(driver.find_elements(By.CSS_SELECTOR, _FEED_POST_TEXT_SEL))
    except Exception as e:
        reading["error"] = f"card enumeration failed: {type(e).__name__}: {e}"[:200]
        return reading
    reading["post_text_nodes"] = len(boxes)
    # The page's OWN count of posts, on an anchor the walk does not use — the zero-walk cross-check
    # (#1013/#1021). Without it, a group feed the walk is blind to and a group feed with nothing in
    # it are the same `cards_found: 0`.
    try:
        reading["page_post_markers"] = len(
            driver.find_elements(By.CSS_SELECTOR, _FEED_CARD_CROSSCHECK_SEL))
    except Exception:
        reading["page_post_markers"] = 0

    cards = []
    for box in boxes:
        if len(cards) >= max_cards:
            break
        try:
            card = _card_for_textbox(driver, box)
        except Exception:
            card = None
        if card is not None:
            cards.append(card)
    reading["cards_found"] = len(cards)
    initial_editables = _visible_editable_candidates(driver)
    editable_scans_readable = initial_editables is not None
    initial_editables = initial_editables or []
    reading["page_editable_candidates_before"] = len(initial_editables)
    reading["page_comment_editables_before"] = sum(
        _is_post_comment_editable_candidate(candidate) for candidate in initial_editables)

    for index, card in enumerate(cards):
        entry: dict = {"index": index, "locator_hits": _locator_hits(card, _COMMENT_ACTION_LOCATORS)}
        # Read BEFORE the Comment click: an open composer re-renders the card.
        entry["urn_evidence"] = card_urn_evidence(driver, card, sleep=sleep)
        action = find_first(driver, wait, _COMMENT_ACTION_LOCATORS, "Comment action",
                            parent_element=card, required=False, visible_only=True, max_try=1,
                            warn_on_miss=False)
        entry["comment_action"] = element_evidence(action) if action is not None else None
        composer = None
        if action is not None:
            clicked = click_first(driver, wait, _COMMENT_ACTION_LOCATORS, "Open comment composer",
                                  parent_element=card, required=False, max_try=1,
                                  warn_on_miss=False)
            entry["comment_click_succeeded"] = clicked is not None
            sleep(2)
            composer = _post_composer_for_card(driver, card)
        in_card = [box for box, _rect in _visible_composers(card)]
        entry["textboxes_in_card"] = len(in_card)
        # The #916 question itself: the card is only the NEAREST ancestor carrying the comment
        # action, so whether the scope widened at all — and whether the box lives in the widened
        # part — is what says if the fix reaches this surface or merely could.
        scope = _single_post_scope(driver, card)
        entry["scope_widened"] = bool(scope is not None and scope != card)
        entry["textboxes_in_scope"] = len(_visible_composers(scope)) if scope is not None else 0
        scoped_editables = _visible_editable_candidates(driver, scope)
        entry["editable_candidates_in_scope"] = (
            len(scoped_editables) if scoped_editables is not None else None)
        editable_scans_readable = editable_scans_readable and scoped_editables is not None
        entry["composer"] = element_evidence(composer) if composer is not None else None
        entry["composer_source"] = ("none" if composer is None else
                                    "in_card" if any(composer == box for box in in_card) else
                                    "widened_scope")
        entry["composer_labelled"] = bool(composer is not None and _is_post_comment_box(composer))
        if action is not None:
            # Counted HERE, before the Escape below, because Escape closes the very box this number
            # exists to see. Read once after the walk instead, a successful Escape zeroes it, and the
            # two zero-shapes that need OPPOSITE fixes — "a composer mounted that the card-scoped
            # resolver claimed for no card" (re-ground the resolver) and "nothing mounts anywhere"
            # (the surface has no inline composer, #1084) — collapse into the second one.
            try:
                entry["page_textboxes_open"] = len(_visible_composers(driver))
                editables = _visible_editable_candidates(driver)
                editable_scans_readable = editable_scans_readable and editables is not None
                entry["page_editable_candidates_open"] = len(editables or [])
                entry["page_editable_candidate_shapes"] = editables or []
            except Exception:
                entry["page_textboxes_open"] = 0
                entry["page_editable_candidates_open"] = 0
                entry["page_editable_candidate_shapes"] = []
                editable_scans_readable = False
        try:
            ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        except Exception:
            # Closing is courtesy only — nothing was typed, and a failed Escape must not cost the
            # evidence this probe exists to report.
            pass
        reading["cards"].append(entry)

    reading["composers_resolved"] = sum(1 for c in reading["cards"] if c.get("composer"))
    reading["composers_from_widening"] = sum(1 for c in reading["cards"]
                                             if c.get("composer_source") == "widened_scope")
    reading["locator_hits"] = merge_locator_hits(c.get("locator_hits") for c in reading["cards"])
    # Page-native cross-check for the case that matters: a composer DID mount and the card-scoped
    # resolver claimed none of them. That is drift; nothing mounting at all is a surface with no
    # inline composer, which is a different finding and needs the opposite fix. The MOST any card's
    # click had open at once, so one card's evidence survives the next card's Escape; the trailing
    # page read only ever adds a box the Escapes left behind.
    try:
        page_after = len(_visible_composers(driver))
    except Exception:
        page_after = 0
    reading["page_textboxes_after_click"] = max(
        [page_after] + [c.get("page_textboxes_open") or 0 for c in reading["cards"]])
    trailing_editables = _visible_editable_candidates(driver)
    editable_scans_readable = editable_scans_readable and trailing_editables is not None
    reading["page_editable_candidates_after_click"] = max(
        [len(trailing_editables or [])]
        + [c.get("page_editable_candidates_open") or 0 for c in reading["cards"]])
    reading["editable_candidate_scan_readable"] = editable_scans_readable
    reading["new_page_editable_candidates"] = max(
        0, reading["page_editable_candidates_after_click"]
        - reading["page_editable_candidates_before"])
    reading["new_page_comment_editable_candidates"] = max(
        [0] + [sum(_is_post_comment_editable_candidate(candidate)
                for candidate in (c.get("page_editable_candidate_shapes") or []))
               - reading["page_comment_editables_before"] for c in reading["cards"]])
    reading["visible_controls"] = visible_button_labels(driver, limit=30)
    return graded(reading, feed_composer_state(reading), feed_composer_verdict(reading))


def feed_composer_state(feed: Optional[dict]) -> str:
    """Three-state grade for ONE feed's composer walk.

    `drift` needs the page's own evidence, never an empty result: posts the page renders that the
    card walk reached none of, or cards whose Comment action mounted a composer the card-scoped
    resolver would not claim. A feed carrying no posts at all is `unknown` — a quiet group is not a
    defect, and filing it weekly would bury the run where the composer really is gone.
    """
    feed = dict(feed or {})
    if feed.get("error") or not str(feed.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if not feed.get("cards_found"):
        return STATE_DRIFT if (feed.get("post_text_nodes") or feed.get("page_post_markers")) \
            else STATE_UNKNOWN
    return STATE_OK if feed.get("composers_resolved") else STATE_DRIFT


def feed_composer_verdict(feed: Optional[dict]) -> str:
    """What one feed's walk proves about `auto_comment_in_groups`' ability to post anything.

    The three ways a walk can end at zero comments need three different fixes, and a bare
    `composers_resolved: 0` reads the same for all of them: no Comment action at all (re-ground the
    chain), a composer that mounted somewhere the card-scoped resolver would not claim (widen /
    re-ground the resolver), and no composer mounting anywhere (the surface has none, so stop
    generating a comment for it).
    """
    state = feed_composer_state(feed)
    feed = dict(feed or {})
    name = feed.get("feed") or "feed"
    if feed.get("error"):
        return f"the {name} feed could not be read ({feed['error']}) — re-run"
    if not str(feed.get("page_text") or "").strip():
        return f"the {name} feed did not render — this reading grounds nothing; re-run it"
    if not feed.get("cards_found"):
        if state == STATE_UNKNOWN:
            return (f"the {name} feed rendered no posts at all — there was nothing to resolve a "
                    f"composer on")
        return (f"{feed.get('post_text_nodes') or 0} post text node(s) and "
                f"{feed.get('page_post_markers') or 0} post marker(s) rendered on the {name} feed "
                f"and the card walk reached NONE of them — production comments on nothing here")
    if state == STATE_OK:
        head = (f"{feed.get('composers_resolved')} of {feed.get('cards_found')} card(s) on the "
                f"{name} feed resolved a comment composer")
        widened = feed.get("composers_from_widening") or 0
        if widened:
            return (f"{head}, {widened} of them ONLY after `_single_post_scope` widened past the "
                    f"card — the #916 widening is what carries this surface")
        return f"{head}, every one from inside the card itself"
    if not any(c.get("comment_action") for c in (feed.get("cards") or [])):
        return (f"{feed.get('cards_found')} card(s) walked on the {name} feed and not one carried a "
                f"Comment action — re-ground `_COMMENT_ACTION_LOCATORS` from `locator_hits`")
    if feed.get("page_textboxes_after_click"):
        return (f"Comment was clicked on {feed.get('cards_found')} card(s) of the {name} feed and "
                f"{feed.get('page_textboxes_after_click')} composer(s) are mounted on the page, but "
                f"`_post_composer_for_card` claimed none of them for their card — the #916 widening "
                f"does not reach this surface")
    if any(c.get("comment_click_succeeded") is False for c in (feed.get("cards") or [])):
        return (f"Comment action was found on the {name} feed, but its click did not complete on at "
                f"least one card — re-ground the click path before changing composer selectors")
    if feed.get("new_page_comment_editable_candidates"):
        return (f"an editable candidate appeared after Comment on the {name} feed but no "
                f"role=textbox composer resolved — re-ground candidate role/label within the card")
    if feed.get("editable_candidate_scan_readable") is False:
        return (f"the {name} feed's editable-candidate census failed; this run cannot distinguish "
                f"a missing composer from a rotated element; re-run")
    return (f"Comment was clicked on {feed.get('cards_found')} card(s) of the {name} feed and NO "
            f"composer mounted anywhere on the page — this surface has no inline composer, so "
            f"production can never post here and must stop generating a comment per post (#1084)")


def group_feed_composer_state(reading: Optional[dict]) -> str:
    """The GROUP half's grade; the home-feed control explains it and never sets it.

    The control exists to say whether a group drift is about groups or about the chain (see the
    verdict). It was graded worst-wins until #2462: a group feed whose cards resolved their
    composers filed as group drift because the HOME feed mounted none, while the verdict in the
    same report said the group reading stood on its own. A home-feed finding is not this surface's.

    With no group to probe the whole reading is `unknown` on purpose: the home half alone says
    nothing about this surface, and grading it would let a home-feed finding file as a group one.
    """
    reading = dict(reading or {})
    if not reading.get("group_id"):
        return STATE_UNKNOWN
    return feed_composer_state(reading.get("group"))


def group_feed_composer_verdict(reading: Optional[dict]) -> str:
    """Both halves, plus the comparison that makes the group half mean something."""
    reading = dict(reading or {})
    if not reading.get("group_id"):
        return ("no group to probe — pass a group id, or enable one for this user; nothing here "
                "grounds the group comment composer")
    group_state = feed_composer_state(reading.get("group"))
    home_state = feed_composer_state(reading.get("home"))
    parts = [f"group {reading['group_id']}: {feed_composer_verdict(reading.get('group'))}",
             f"home feed (control): {feed_composer_verdict(reading.get('home'))}"]
    if group_state == STATE_DRIFT and home_state == STATE_OK:
        parts.append("the SAME chain resolved a composer on the home feed in this session, so the "
                     "group surface is what differs — not the chain")
    elif group_state == STATE_DRIFT and home_state == STATE_DRIFT:
        parts.append("the home-feed control failed the same way, so this is the comment chain "
                     "itself and nothing to do with groups")
    elif group_state == STATE_OK and home_state != STATE_OK:
        parts.append("the group half resolved and the control did not, so the control grounds "
                     "nothing this run — the group reading stands on its own")
    return "; ".join(parts)


def probe_group_feed_composer(driver, user_id: int = 1, group_id: Optional[str] = None,
                              max_cards: int = 3, enabled_ids: Optional[list] = None,
                              sleep: Callable[[float], None] = time.sleep) -> dict:
    """#928: does the composer `auto_comment_in_groups` needs resolve on a GROUP feed?

    And is #916's widening what resolves it? Walks a group feed and then the home feed as a
    control, running the SHIPPED card → Comment-action → composer chain on each card and reporting
    per-locator hit counts, whether the box lived inside the card or only inside the widened
    `_single_post_scope`, and the page's own post/composer counts to grade the zeros against.

    Read-only: it clicks each card's own Comment button so the composer mounts, then Escapes.
    Nothing is typed, no submit control is ever clicked, and no comment can be left.
    """
    enabled_ids_readable = True
    enabled_ids_error = ""
    if enabled_ids is None:
        try:
            from cqc_lem.utilities.db import get_enabled_group_ids
            enabled_ids = [str(g) for g in (get_enabled_group_ids(user_id) or [])]
        except Exception as e:
            enabled_ids, enabled_ids_readable = [], False
            enabled_ids_error = f"{type(e).__name__}: {e}"[:200]
    enabled_ids = [str(g) for g in (enabled_ids or [])]

    target = str(group_id) if group_id else (enabled_ids[0] if enabled_ids else "")
    reading: dict = {"user_id": user_id, "group_id": target, "max_cards": max_cards,
                     "enabled_group_ids": enabled_ids,
                     "enabled_ids_readable": enabled_ids_readable,
                     "target_source": ("argument" if group_id else
                                       "db_enabled" if enabled_ids else "none")}
    if enabled_ids_error:
        reading["enabled_ids_error"] = enabled_ids_error
    if target:
        reading["group"] = _walk_feed_composers(driver, "group",
                                                _GROUP_FEED_URL.format(group_id=target),
                                                max_cards=max_cards, sleep=sleep)
        reading["home"] = _walk_feed_composers(driver, "home", FEED_URL, max_cards=max_cards,
                                               sleep=sleep)
    return graded(reading, group_feed_composer_state(reading), group_feed_composer_verdict(reading))


def probe_home_feed_composer(driver: Any, user_id: int = 1, max_cards: int = 8,
                             sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Grade home-feed Comment → composer independently (#2467)."""
    return _walk_feed_composers(driver, "home", FEED_URL, max_cards=max_cards, sleep=sleep)


# ─────────────────────────── company-page invite modal (#732) ────────────────────────────────
_CREDITS_TEXT_RE = re.compile(r"credits? available", re.IGNORECASE)
# The invite affordance's own copy, as a CHAIN (#2020) — exhausted before "no invite panel here".
# `credits available` is the string `get_available_credits` parses, but it lives INSIDE the modal,
# and `page_text_sample` reads `<main>` first, where the modal does not mount; the admin dashboard's
# own callout says "You have N invitations remaining" instead. A single pattern over `<main>` is why
# this surface graded `unknown` for three consecutive sweeps while the readers underneath it were
# resolving 50/50 credits and 20 invitee rows (#2068).
_CREDIT_COPY_PATTERNS = (
    ("credits_available", _CREDITS_TEXT_RE),
    ("invitations_remaining", re.compile(r"invitations? remaining", re.IGNORECASE)),
    ("credits_remaining", re.compile(r"credits? remaining", re.IGNORECASE)),
    ("invite_credits", re.compile(r"invite credits?", re.IGNORECASE)),
)
# Last rung: the panel's OWN controls name the affordance when neither string is in the sampled
# text. Deliberately independent of `get_available_credits` — deriving the cross-check from the
# parser it cross-checks would turn every drift (copy present, counter unread) into `unknown`.
_CREDIT_CONTROL_LABELS = ("learn more about credits", "unselect all")


def company_invite_credit_copy(reading: Optional[dict]) -> str:
    """Which page-native evidence says this page HAS an invite affordance; `''` when none does."""
    reading = dict(reading or {})
    haystack = " ".join(str(reading.get(key) or "") for key in ("page_text", "panel_text"))
    for name, pattern in _CREDIT_COPY_PATTERNS:
        if pattern.search(haystack):
            return name
    for label in (reading.get("visible_controls") or []):
        lowered = str(label or "").strip().lower()
        for wanted in _CREDIT_CONTROL_LABELS:
            if wanted in lowered:
                return f"control:{wanted}"
    return ""


def company_invite_state(reading: Optional[dict]) -> str:
    """Three-state grade for one company-invite read. The page's own credit copy is the
    cross-check: credit text the parser could not read, or an invitee list the row locator
    missed on a page that renders one, is drift. A page that never rendered is unknown, and so is
    a genuinely exhausted credit pool — production stands down for that by design.
    """
    reading = dict(reading or {})
    if not str(reading.get("page_text") or "").strip():
        return STATE_UNKNOWN
    if not (reading.get("credits_text_on_page") or company_invite_credit_copy(reading)):
        return STATE_UNKNOWN
    if reading.get("total_credits") in (None, 0):
        return STATE_DRIFT
    if reading.get("credits_remaining") and not reading.get("invitee_rows"):
        return STATE_DRIFT
    return STATE_OK


def company_invite_verdict(reading: Optional[dict]) -> str:
    reading = dict(reading or {})
    state = company_invite_state(reading)
    if state == STATE_OK:
        return (f"credits {reading.get('credits_remaining')}/{reading.get('total_credits')} read, "
                f"{reading.get('invitee_rows')} invitee row(s) and "
                f"{reading.get('checkboxes')} checkbox(es) resolved")
    if not str(reading.get("page_text") or "").strip():
        return "the invite page did not render — re-run"
    if not (reading.get("credits_text_on_page") or company_invite_credit_copy(reading)):
        return ("no invite-credit copy or panel control on the page (whole chain exhausted) — "
                "either this page has no invite affordance for this account, or the invite panel "
                "never opened; grounds nothing")
    if reading.get("total_credits") in (None, 0):
        if not panel_names_the_invite(reading.get("panel_text")):
            return ("the page's own copy says invitations remain, but the invite PANEL never "
                    "rendered on this navigation — production reads 0/0 here and stands down as "
                    "`credits_unknown` (#2095) with credits left; re-ground how the panel opens")
        return ("the panel says credits are available but get_available_credits parsed nothing — "
                "re-ground its '<span>N/M</span>' locator from `panel_text`/`page_text`")
    return (f"credits remain ({reading.get('credits_remaining')}) but the invitee-row locator "
            f"matched none — re-ground select_connection_checkboxes' list/checkbox XPaths")


_INVITE_PANEL_SELECTORS = ("div[role='dialog']", ".artdeco-modal", ".invitee-picker")


def panel_names_the_invite(panel_text: str) -> bool:
    """Whether text read off a dialog is the INVITE panel's own, or some other overlay's.

    A company admin dashboard renders other dialogs (onboarding callouts, consent prompts), and the
    first visible one is not necessarily the invite modal. Taking any dialog as "the panel opened"
    would suppress the one re-navigation that opens it and would misname the drift verdict
    afterwards (#2068), so the panel has to say something about invites to count as one.
    """
    lowered = " ".join(str(panel_text or "").split()).lower()
    if not lowered:
        return False
    if any(pattern.search(lowered) for _name, pattern in _CREDIT_COPY_PATTERNS):
        return True
    return any(label in lowered for label in _CREDIT_CONTROL_LABELS)


def _invite_panel_text(driver, limit: int = 1200) -> str:
    """The invite panel's OWN words.

    Best-effort, and a chain: the modal is not inside `<main>`, which is the first thing
    `page_text_sample` returns, so the page sample alone can be a full dashboard of prose with
    nothing about invites in it (#2068). Every candidate dialog is read before the first non-empty
    one is settled for — the invite modal is preferred over whatever else is on screen, and an
    unrelated overlay is only reported when nothing on the page names invites at all.
    """
    fallback = ""
    for selector in _INVITE_PANEL_SELECTORS:
        try:
            elements = list(driver.find_elements(By.CSS_SELECTOR, selector))
        except Exception:
            continue
        for element in elements:
            try:
                text = " ".join((element.text or "").split())
            except Exception:
                continue
            if not text:
                continue
            if panel_names_the_invite(text):
                return text[:limit]
            fallback = fallback or text[:limit]
    return fallback


def probe_company_invite(driver, user_id: int, company_url: str = "", sleep=time.sleep) -> dict:
    """#732/#1013: open the company page's invite panel and report what the invite lane's own
    readers see — the credit counter, the invitee rows, the checkboxes and the modal's Invite
    button. Read-only: **no checkbox is ticked and the Invite button is never clicked**, so no
    invitation can be sent by running this.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.db import get_company_linked_in_url_for_user
    from cqc_lem.utilities.linkedin.company_page_inviter import get_available_credits

    wait = WebDriverWait(driver, 10)
    page = (company_url or get_company_linked_in_url_for_user(user_id) or "").rstrip("/")
    reading = {"user_id": user_id, "company_url": page}
    if not page:
        return graded(reading, STATE_UNKNOWN,
                      "no company page is configured for this user — the lane never opens a "
                      "browser, so there is nothing to ground")

    invite_url = f"{page}?invite=true"
    reading["invite_url"] = invite_url
    driver.get(invite_url)
    sleep(6)
    landed = str(getattr(driver, "current_url", "") or invite_url)
    reading["landed_url"] = landed
    panel = _invite_panel_text(driver)
    # LinkedIn redirects a vanity company URL to the numeric `/admin/dashboard/` one and DROPS the
    # query that opens the panel (measured 2026-09-07 against 2026-09-14, where the same account's
    # landed URL KEPT it and the panel rendered). Re-issue the same navigation once against where we
    # landed: the panel opens from the URL alone, so this stays read-only — no control is clicked.
    if not panel_names_the_invite(panel) and "invite=true" not in landed.lower():
        reopen_url = f"{landed.split('?')[0].rstrip('/')}/?invite=true"
        reading["reopen_url"] = reopen_url
        driver.get(reopen_url)
        sleep(6)
        panel = _invite_panel_text(driver)
    current, total = get_available_credits(driver, wait)
    text = page_text_sample(driver, limit=1200)

    def _count(selector: str) -> int:
        try:
            return len(driver.find_elements(By.XPATH, selector))
        except Exception:
            return 0

    reading.update({
        "url": getattr(driver, "current_url", invite_url),
        "page_text": text,
        # The modal mounts OUTSIDE `<main>`, so its copy never reaches `page_text` — read it
        # separately or the cross-check below has nothing to match (#2068).
        "panel_text": panel,
        "credits_remaining": current,
        "total_credits": total,
        # The SAME XPaths select_connection_checkboxes drives, counted rather than clicked.
        "invitee_rows": _count("//div[contains(@class,'scaffold-finite-scroll__content')]//li"),
        "checkboxes": _count("//input[@type='checkbox' and contains(@id, 'invitee')]"),
        "invite_button_present": bool(_count(
            "//div[contains(@class,'modal')]//button[contains(@class,'artdeco-button--primary')]")),
        "visible_controls": visible_button_labels(driver)})
    reading["credits_copy_source"] = company_invite_credit_copy(reading)
    reading["credits_text_on_page"] = bool(reading["credits_copy_source"])
    return graded(reading, company_invite_state(reading), company_invite_verdict(reading))


def roster_connect_verdict(reading: dict) -> str:
    """What one activity-page reading proves about the #979 connect rung.

    'unknown' is the finding that matters here too, but it fails SAFE in the opposite direction from
    the follow lane: production treats it as "change nothing", so a rotated Pending/Message label
    does not send a duplicate invite — it just leaves the badge saying "connect with this account"
    after the user already has.
    """
    reading = dict(reading or {})
    state = reading.get("connect_state")
    if state == "requested":
        return ("a Pending control resolved — production would advance this target to 'requested' "
                "for free, and never invite them again")
    if state == "connected":
        return ("a 1st-degree marker (or a Message control naming the owner — full name anywhere on "
                "the page, first name only inside their own card — with no Connect offered) "
                "resolved — production would finish the ladder at 'connected'")
    if not reading.get("owner_name"):
        return ("page owner's name unreadable from the <title>, so there is nothing to anchor the "
                "label match on — production returns unknown and changes nothing")
    if reading.get("state") == STATE_DRIFT:
        return ("the page shows an owner-named Pending or Message control the resolver did not read "
                "— production returns unknown and leaves the stored state exactly as it was")
    if reading.get("state") == STATE_OK:
        return ("the owner's card rendered with no Pending/Message reading to contradict it — "
                "not connected and nothing pending, so production's unknown is the right answer")
    return ("no owner-named Pending/Message control and no 1st-degree marker resolved — production "
            "returns unknown and leaves the stored state exactly as it was")


_CONNECT_CONTROL_CSS = "button, [role='button'], a[role='link']"


def roster_connect_state(reading: Optional[dict]) -> str:
    """Three-state grade for one activity-page connection read (#2464).

    The resolver's own `requested`/`connected`/`unknown` is a different question and rides as
    `connect_state` — until #2464 it was written into `state`, so this surface never graded `ok` or
    `drift` at all. The cross-check is the owner-named controls the page itself rendered: one saying
    Pending (or Message with no Connect offered) that the resolver missed is drift; the owner's card
    rendering with neither is a page that agrees with `unknown` — not connected, nothing pending.
    """
    reading = dict(reading or {})
    if reading.get("connect_state") in ("requested", "connected"):
        return STATE_OK
    if not reading.get("owner_name"):
        return STATE_UNKNOWN
    labels = [str(c).lower() for c in (reading.get("owner_controls") or [])]
    if not labels:
        return STATE_UNKNOWN
    # The resolver also counts a bare, nameless "Connect" inside the owner's card, which this
    # label-only read cannot place — so any bare one on the page means Connect may be offered.
    bare_connect = any(" ".join(str(c).split()).lower() == "connect"
                       for c in (reading.get("visible_controls") or []))
    connect = bare_connect or any(t.startswith("connect") or "to connect" in t for t in labels)
    if any(t.startswith("pending") or "awaiting response" in t for t in labels):
        return STATE_DRIFT
    if not connect and any(t.startswith("message") for t in labels):
        return STATE_DRIFT
    return STATE_OK


def probe_roster_connect(driver, profile_url: str,
                         sleep: Callable[[float], None] = time.sleep) -> dict:
    """#979: open a roster target's recent-activity page and report what the top card says about our
    CONNECTION to them — Pending, 1st-degree/Message, or nothing readable.

    STRICTLY read-only, and unlike the follow rung there is no clicker here at all: the invite goes
    out through the existing `invite_to_connect_now` rail on the profile page. This grounds the
    READING that decides whether a target is still waiting for one.
    """
    from cqc_lem.app.engagement.feed import _activity_page_owner_name, _resolve_connect_state, _roster_activity_url

    url = _roster_activity_url(profile_url)
    driver.get(url)
    sleep(5)
    state = _resolve_connect_state(driver, profile_url)
    owner = _activity_page_owner_name(driver)
    # The resolver's own selector: a Connect rendered as a link is invisible to a `<button>`-only
    # scan, and a Message beside it would then read as a drift that is not there.
    controls = visible_button_labels(driver, css=_CONNECT_CONTROL_CSS)
    owner_key = " ".join(str(owner or "").split()).lower()
    reading = {"profile_url": profile_url,
               "activity_url": url,
               "url": getattr(driver, "current_url", url),
               # `connect_state`, not `state`: `state` is the three-state drift grade every probe
               # carries, and the resolver's requested/connected/unknown is a different question.
               "connect_state": str(state),
               "owner_name": owner,
               # The labels the cross-check reads: only the ones naming the owner, for the same
               # reason the resolver anchors on the name — a rail is full of other people's Connect.
               "owner_controls": [c for c in controls
                                  if owner_key and owner_key in " ".join(str(c).split()).lower()],
               # The live labels the next locator pass would be written from — a bare "not found"
               # is not re-groundable.
               "visible_controls": controls}
    # The verdict explains the grade, so the grade is stamped first.
    reading["state"] = roster_connect_state(reading)
    return graded(reading, reading["state"], roster_connect_verdict(reading))


def profile_experiences_verdict(reading: dict) -> str:
    """What one /details/experience/ reading proves about the #970 rebuild.

    The number that matters is `entities_with_dates`: an experience row is identified by its date
    range, so entities rendered but none dated means the page did not load (or the entity selector
    is gone), while dated entities that parse to nothing means the line grammar has moved.
    """
    reading = dict(reading or {})
    parsed = reading.get("experiences") or []
    dated = reading.get("entities_with_dates") or 0
    page_dated = reading.get("page_dated_lines") or 0
    if not reading.get("entity_count"):
        return (f"no entity nodes resolved at all while the page itself renders {page_dated} dated "
                "lines — every selector in the ladder is gone; production returns []" if page_dated
                else "no entity nodes resolved at all and the page renders no dated line either — "
                     "it did not load (auth-wall / rate limit) or lists no experience")
    if not dated:
        return (f"{reading['entity_count']} entity nodes, none carrying a date range, while the "
                f"page itself renders {page_dated} dated lines — the rung that won is not the one "
                "holding the experience; `selector_counts` says which rungs matched at all"
                if page_dated else
                f"{reading['entity_count']} entity nodes, none carrying a date range, and no dated "
                "line anywhere on the page — this profile lists no experience, or it never rendered")
    if not parsed:
        return (f"{dated} dated entities and ZERO parsed — selector rot: production would return [] "
                "and warn. The `entities` sample below is what the next parser pass rewrites from")
    positions = sum(len(e.get("positions") or []) for e in parsed)
    # #1096 shipped with 7 of 8 entities parsed and companyless, and that read as a clean run
    # because the count was nowhere in the JSON. Every role on a profile belongs to a company, so
    # the blank count IS the attribution grade.
    blank = reading.get("experiences_without_company")
    if blank is None:
        blank = sum(1 for e in parsed if not (e.get("company_name") or "").strip())
    attribution = (f"; {blank} of {len(parsed)} carry an empty company_name — the grouping above the "
                   "roles is not reaching them (#1096)" if blank else
                   f"; all {len(parsed)} carry a company_name")
    return (f"{len(parsed)} experiences / {positions} positions parsed from {dated} dated entities "
            "— compare company/title/dates against the profile as rendered before trusting it"
            + attribution)


def profile_experiences_state(reading: dict) -> str:
    """Grade one /details/experience/ reading (#1013's three states).

    The page's OWN dated lines are the discriminator, not the entity ladder: a page that plainly
    renders `Mar 2019 - Present · 7 yrs` lines while the parser reads no experience is drift —
    that is exactly the 2026-08-03 footer-rung failure, and it graded itself as "no experience
    here" for as long as nobody looked. A page with no dated line anywhere never rendered the
    section (auth wall) or the profile genuinely lists no experience: `unknown`, never filed.

    Parsing every role and attributing NONE of them is drift too (#1096): the roles are there, the
    company grouping above them is not being read. SOME blank is not — one unresolvable entry is the
    honest-blank contract working, and filing that weekly would be noise.
    """
    reading = dict(reading or {})
    parsed = reading.get("experiences") or []
    if parsed:
        attributed = any((e.get("company_name") or "").strip() for e in parsed)
        return STATE_OK if attributed else STATE_DRIFT
    return STATE_DRIFT if (reading.get("page_dated_lines") or 0) else STATE_UNKNOWN


def _dated_line_containers(source, max_lines: int = 4, max_depth: int = 6) -> list:
    """For each dated line the page renders, the ancestor chain that holds it.

    When no rung of the ladder carries a date range the report says which rungs matched but not what
    the roles are actually wrapped in, so designing the next rung needed a second, hand-written pass
    (#1465). This is that pass, shipped: the DEEPEST element rendering each date line, then its
    ancestors described by tag + the attributes a locator may key on (role / data-* / aria-label),
    never class names.
    """
    from cqc_lem.utilities.linkedin.scrapper import _DATE_RANGE_RE, _rendered_lines

    def describe(el) -> dict:
        attrs = el.attrs or {}
        keyed = {name: value for name, value in attrs.items()
                 if name in ("role", "href") or name.startswith("data-") or name.startswith("aria-")}
        return {"tag": el.name, "attrs": keyed,
                "lines": _rendered_lines(el)[:8],
                "child_tags": sorted(
                    {child.name for child in el.find_all(recursive=False) if child.name})}

    def dated(el) -> bool:
        return any(_DATE_RANGE_RE.match(line) for line in _rendered_lines(el))

    found: list = []
    for el in (source.find("main") or source).find_all(True):
        if len(found) >= max_lines:
            break
        if not dated(el) or any(dated(child) for child in el.find_all(True)):
            continue
        found.append({
            "line": next((line for line in _rendered_lines(el) if _DATE_RANGE_RE.match(line)), ""),
            "chain": [describe(el)] + [describe(parent) for parent in list(el.parents)[:max_depth]
                                       if getattr(parent, "attrs", None) is not None],
        })
    return found


def probe_profile_experiences(driver, profile_url: str, max_entities: int = 6,
                              sleep: Callable[[float], None] = time.sleep) -> dict:
    """#970: open a profile's /details/experience/ page and report what the REBUILT parser reads,
    beside the raw evidence it read it from.

    Strictly read-only — it navigates and parses. `legacy_start_identifier` is the number the OLD
    positional parser branched on (`start_identifier_map`: 20/16/7/22 meant company/title/description
    /dates); anything else meant that entity was silently dropped or misread, which is what this
    issue is about. Reporting it is how a live run PROVES the old parser was dead rather than
    assuming it.

    `experiences_without_company` is the #1096 half: a run can parse every role and still attach the
    company to only one of them, and without the count that reads as a clean run.
    """
    from bs4 import BeautifulSoup

    from cqc_lem.utilities.linkedin.scrapper import (
        _DATE_RANGE_RE,
        _EXPERIENCE_ENTITY_SELECTORS,
        experience_entity_nodes,
        get_start_identifier,
        parse_experience_entity,
        parse_profile_experiences,
        source_as_row,
        visible_lines,
    )

    if not (profile_url or "").strip():
        # The sweep resolves its own target; when it cannot, probing a relative URL would grade the
        # surface off a page nobody asked for.
        return graded({"profile_url": "", "entity_count": 0, "entities": [], "experiences": []},
                      STATE_UNKNOWN,
                      "no profile URL to probe — the user's own profile URL did not resolve, so "
                      "nothing was navigated and nothing is graded")

    url = profile_url.rstrip("/") + "/details/experience/"
    driver.get(url)
    sleep(5)
    source = BeautifulSoup(driver.page_source, "html.parser")
    nodes, selector = experience_entity_nodes(source)
    # The 2026-08-03 run had to be followed by a hand-written hit-count pass to explain WHY the
    # wrong rung won (`data-view-name` absent, footer listitems matching). One probe run should
    # answer that, so the counts ship with the reading.
    counts = {css: len(source.select(css)) for css in _EXPERIENCE_ENTITY_SELECTORS}
    counts.update({css: len(source.select(css)) for css in
                   ("main", "[data-view-name]", "div[data-sdui-screen]", "div[role='list']",
                    "main div[role='list']")})

    entities = []
    dated = 0
    for node in nodes:
        lines = visible_lines(node)
        has_dates = any(_DATE_RANGE_RE.match(line) for line in lines)
        dated += 1 if has_dates else 0
        if len(entities) < max_entities:
            entities.append({"lines": lines,
                             "has_date_range": has_dates,
                             "legacy_start_identifier": get_start_identifier(source_as_row(node)),
                             "parsed": parse_experience_entity(lines) is not None})

    # What the PAGE itself shows, independent of the entity ladder — the only way to tell "this
    # profile lists no experience" from "the rung that won cannot see the experience it lists".
    page_dated = sum(1 for line in visible_lines(source.find("main") or source)
                     if _DATE_RANGE_RE.match(line))

    experiences = parse_profile_experiences(source)
    # Company attribution is graded on its own count: the #1096 run parsed 8 entities and named the
    # company on ONE, and the JSON said nothing about it. `companyless_titles` is what a reader needs
    # to see WHICH roles lost their grouping without re-running the probe.
    companyless = [e for e in experiences if not (e.get("company_name") or "").strip()]

    reading = {"profile_url": profile_url,
               "experience_url": url,
               "url": getattr(driver, "current_url", url),
               "entity_selector": selector,
               "entity_count": len(nodes),
               "entities_with_dates": dated,
               "page_dated_lines": page_dated,
               "selector_counts": counts,
               "dated_line_containers": _dated_line_containers(source),
               "entities": entities,
               "experiences_without_company": len(companyless),
               "companyless_titles": [(e.get("positions") or [{}])[0].get("title", "")
                                      for e in companyless][:max_entities],
               "experiences": experiences}
    return graded(reading, profile_experiences_state(reading),
                  profile_experiences_verdict(reading))


# ───────────────────────── own-profile audit fields (#2755, parser from #2631) ─────────────────────
# The five fields `parse_profile_header(..., is_main_user=True)` reads for the profile audit. The
# About / Featured / banner selectors shipped in #2745 ungrounded, and PROFILE_AUDIT_ENABLED stays
# off until a live reading says they resolve — this probe is that reading.
_PROFILE_AUDIT_FIELDS = ("headline", "about", "featured_count", "banner_state", "custom_url")
_AUDIT_BANNER_CSS = '[class*="background-image"], [class*="cover-photo"]'
_AUDIT_SNIPPET_LIMIT = 1200
_AUDIT_ATTR_VALUE_LIMIT = 40


def _audit_field_value(parsed: dict, field: str):
    """The parsed value for `field`, or None when the parser read nothing (`unknown` included)."""
    value = (parsed or {}).get(field)
    return None if value is None or value == "" or value == "unknown" else value


def _audit_deepest_text_match(source, wanted: str):
    """The deepest element whose whole visible text is `wanted` (case-insensitive), or None."""
    def matches(el) -> bool:
        return el.get_text(" ", strip=True).lower() == wanted

    node = next((el for el in source.find_all(True) if matches(el)), None)
    while node is not None:
        child = next((c for c in node.find_all(True, recursive=False) if matches(c)), None)
        if child is None:
            return node
        node = child
    return None


def _audit_sanitised_snippet(node, limit: int = _AUDIT_SNIPPET_LIMIT) -> str:
    """A short copy of `node`'s HTML that is safe to paste into an issue.

    Keeps tags and the structural attributes a locator keys on (class / role / data-* / aria-*,
    each value short); drops scripts, SVG, every URL and id, and truncates long text.
    """
    import copy

    clone = copy.copy(node)
    for tag in clone.find_all(["script", "style", "svg", "noscript"]):
        tag.decompose()
    for el in [clone] + clone.find_all(True):
        el.attrs = {
            name: value for name, value in (el.attrs or {}).items()
            if (name in ("class", "role") or name.startswith("data-") or name.startswith("aria-"))
            and len(" ".join(value) if isinstance(value, list) else str(value))
            <= _AUDIT_ATTR_VALUE_LIMIT * (3 if name == "class" else 1)
        }
    for text in clone.find_all(string=True):
        if len(text) > 80:
            text.replace_with(text[:80] + "…")
    return str(clone)[:limit]


_AUDIT_TARGETED_LIMIT = 6000
_AUDIT_TARGETED_ATTR_LIMIT = 120


def _audit_targeted_html(node, limit: int = _AUDIT_TARGETED_LIMIT) -> str:
    """Outer HTML of `node` for a locator-chain fix.

    Every attribute is kept (value truncated, URL query strings dropped); script/style are removed,
    SVG `<path>` data is stripped and text is truncated.
    """
    import copy

    clone = copy.copy(node)
    for tag in clone.find_all(["script", "style", "noscript"]):
        tag.decompose()
    for path in clone.find_all("path"):
        path.attrs.pop("d", None)
    for el in [clone] + clone.find_all(True):
        cleaned = {}
        for name, value in (el.attrs or {}).items():
            text = " ".join(value) if isinstance(value, list) else str(value)
            if name in ("src", "href", "data-delayed-url"):
                text = text.split("?")[0]
            cleaned[name] = text[:_AUDIT_TARGETED_ATTR_LIMIT]
        el.attrs = cleaned
    for text in clone.find_all(string=True):
        if len(text) > 160:
            text.replace_with(text[:160] + "…")
    return str(clone)[:limit]


def _audit_chain_entry(el) -> dict:
    """Tag, attributes and class tokens only — no text — for one ancestor."""
    attrs = {k: (" ".join(v) if isinstance(v, list) else str(v))[:_AUDIT_TARGETED_ATTR_LIMIT]
             for k, v in (el.attrs or {}).items() if k != "class"}
    return {"tag": el.name, "attrs": attrs, "classes": list(el.get("class") or [])}


def _audit_headline_reading(source) -> dict:
    """The headline line (the first text after the full name in the top card) and 4 ancestors."""
    from cqc_lem.utilities.linkedin.scrapper import (
        _name_anchor,
        _name_from_title,
    )

    h1 = source.find("h1")
    name = h1.get_text(" ", strip=True) if h1 is not None else (_name_from_title(source) or "")
    anchor = _name_anchor(source, name)
    root = source.find("main")
    if anchor is None or root is None:
        return {"found": False, "name_anchor": False}
    for text in anchor.find_all_next(string=True):
        if root not in text.parents:
            break
        if anchor in text.parents or not text.strip():
            continue
        if text.parent.name in ("script", "style", "noscript"):
            continue
        el = text.parent
        chain, parent = [], el.parent
        while parent is not None and parent is not root and len(chain) < 4:
            chain.append(_audit_chain_entry(parent))
            parent = parent.parent
        return {"found": True, "name_anchor": True, "text": text.strip()[:200],
                "html": _audit_targeted_html(el), "ancestors": chain}
    return {"found": False, "name_anchor": True}


def _audit_banner_reading(source) -> dict:
    """Every <img> and inline background-image above the name in the top card, plus whether a
    default/placeholder marker is present."""
    from cqc_lem.utilities.linkedin.scrapper import _BANNER_DEFAULT_MARKER_RE, _name_anchor, _name_from_title

    h1 = source.find("h1")
    name = h1.get_text(" ", strip=True) if h1 is not None else (_name_from_title(source) or "")
    anchor = _name_anchor(source, name)
    root = source.find("main")
    if anchor is None or root is None:
        return {"found": False, "name_anchor": False, "elements": [], "default_marker": False}
    elements = []
    for el in root.descendants:
        if el is anchor:
            break
        if el.name is None:
            continue
        style = el.get("style") or ""
        if el.name == "img" or re.search(r"background(?:-image)?\s*:[^;]*url\(", style, re.I):
            elements.append(_audit_targeted_html(el, 1500))
    blob = " ".join(elements)
    return {"found": bool(elements), "name_anchor": True, "elements": elements[:12],
            "default_marker": bool(_BANNER_DEFAULT_MARKER_RE.search(blob))}


def _audit_dom_reading(source, field: str) -> dict:
    """What the page renders around an unresolved field: the nearest section, its heading text and
    a short sanitised HTML snippet — the input a locator-chain fix is written from.

    `headline` and `banner_state` get a targeted capture instead (#2755): the shallow `<main>` head
    never reached the nodes that carry them on the SDUI page.
    """
    if field == "headline":
        return {"section": None, "heading": None, **_audit_headline_reading(source)}
    if field == "banner_state":
        return {"section": None, "heading": None, **_audit_banner_reading(source)}
    anchor = None
    heading = None
    if field in ("about", "featured_count"):
        heading = "About" if field == "about" else "Featured"
        anchor = _audit_deepest_text_match(source, heading.lower())
    if anchor is None:
        main = source.find("main") or source
        return {"section": None, "heading": heading,
                "html": _audit_sanitised_snippet(main, 800)}
    section = anchor.find_parent("section")
    container = section if section is not None else (
        anchor.parent.parent if anchor.parent is not None and anchor.parent.parent is not None
        else anchor.parent or anchor)
    section_heading = section.find(["h2", "h3"]) if section is not None else None
    return {"section": container.name,
            "heading": (section_heading.get_text(" ", strip=True) if section_heading is not None
                        else heading),
            "html": _audit_sanitised_snippet(container)}


def _audit_page_shows(source, field: str, rendered: bool) -> bool:
    """Whether the page itself renders `field`'s section, independent of the parser that missed it.

    Without this an unresolved field cannot be told from a profile that simply has no such section.
    `custom_url` is read off the URL, never the page, so the page can never show it.
    """
    if field == "custom_url" or not rendered:
        return False
    if field == "headline":
        return True
    if field == "banner_state":
        return bool(source.select(_AUDIT_BANNER_CSS)) or any(
            re.search(r"background|cover", img.get("alt") or "", re.I)
            for img in source.find_all("img"))
    return _audit_deepest_text_match(source, "about" if field == "about" else "featured") is not None


def profile_audit_fields_state(reading: Optional[dict]) -> str:
    """Grade one own-profile audit reading (#1013's three states).

    `ok` — all five fields resolved. `drift` — the page renders the section for a field the parser
    read as `unknown`. `unknown` — the page never rendered, or the misses have no evidence on the
    page (a profile with no About section is not selector rot).
    """
    reading = dict(reading or {})
    if not reading.get("rendered"):
        return STATE_UNKNOWN
    unresolved = reading.get("unresolved") or []
    if not unresolved:
        return STATE_OK
    evidence = reading.get("page_shows") or {}
    return STATE_DRIFT if any(evidence.get(f) for f in unresolved) else STATE_UNKNOWN


def profile_audit_fields_verdict(reading: Optional[dict]) -> str:
    reading = dict(reading or {})
    if reading.get("refused"):
        return reading["refused"]
    if not reading.get("rendered"):
        return ("the own profile did not render (auth wall / rate limit / not loaded) — nothing "
                "is graded")
    unresolved = reading.get("unresolved") or []
    if not unresolved:
        return "all five audit fields resolved — compare each value against the profile as rendered"
    evidence = reading.get("page_shows") or {}
    seen = [f for f in unresolved if evidence.get(f)]
    if seen:
        return (f"drift: the page renders the section but the parser read unknown for "
                f"{', '.join(seen)} — re-ground each as a locator chain from `dom_readings`")
    return (f"{', '.join(unresolved)} read unknown and the page shows no matching section — the "
            "profile may simply lack it; `dom_readings` holds the raw reading")


def probe_profile_audit_fields(driver, user_id: int, profile_url: str = "",
                               sleep: Callable[[float], None] = time.sleep) -> dict:
    """#2755: run the SHIPPED `parse_profile_header(..., is_main_user=True)` against the account's
    OWN profile and report each audit field's value or `unknown`, with the DOM around every unknown.

    Read-only: it navigates and parses — no click, no typing. It only ever opens the account's own
    profile: a `profile_url` that is not that profile is refused before anything is navigated, since
    the audit fields are never read for a third party (#2631).
    """
    from bs4 import BeautifulSoup

    from cqc_lem.utilities.linkedin.scrapper import ProfileUnavailableError, parse_profile_header

    def refused(why: str, own: str = "") -> dict:
        return graded({"own_profile_url": own, "profile_url": profile_url, "refused": why,
                       "rendered": False, "fields": {}, "unresolved": []},
                      STATE_UNKNOWN, why)

    own = (_sweep_own_profile(driver, user_id) or "").rstrip("/")
    if not own:
        return refused("the user's own profile URL did not resolve, so nothing was navigated and "
                       "nothing is graded")
    if profile_url and _own_slug(profile_url) != _own_slug(own):
        return refused("refused: the audit fields are read for the account's OWN profile only, and "
                       "the URL given is a different profile — nothing was navigated", own)

    driver.get(own)
    sleep(6)
    reading = {"own_profile_url": own, "profile_url": own,
               "url": getattr(driver, "current_url", own), "page_text": page_text_sample(driver)}
    source = BeautifulSoup(driver.page_source, "html.parser")
    try:
        parsed = parse_profile_header(source, own, is_main_user=True)
    except ProfileUnavailableError as e:
        parsed, reading["parse_error"] = {}, str(e)[:200]
    except Exception as e:
        parsed, reading["parse_error"] = {}, f"{type(e).__name__}: {e}"[:200]

    rendered = bool(parsed.get("full_name"))
    values = {f: _audit_field_value(parsed, f) for f in _PROFILE_AUDIT_FIELDS}
    unresolved = [f for f, v in values.items() if v is None]
    reading.update({
        "rendered": rendered,
        "fields": {f: ("unknown" if v is None else v) for f, v in values.items()},
        "unresolved": unresolved,
        "page_shows": {f: _audit_page_shows(source, f, rendered) for f in unresolved},
        "dom_readings": {f: _audit_dom_reading(source, f) for f in unresolved} if rendered else {},
    })
    return graded(reading, profile_audit_fields_state(reading), profile_audit_fields_verdict(reading))


def probe_message_thread(driver, profile_url: str, person_name: str = "", self_name: str = "",
                         sleep: Callable[[float], None] = time.sleep) -> dict:
    """#731: walk the message-thread resolution ladder against a REAL profile and report which route
    resolved, which surface rendered (overlay vs full page), and what the reply reader then sees.

    #2325: the walk is TRACED, so `route_trace` carries, per route, every candidate control each scan
    saw (aria-label present or absent, shown, belongs-to-target verdict), every element the route
    chose, and the post-click surface (URL path, composer, event count, and `is_open_thread`'s
    verdict with its reason). `degree` is the top card's badge, `unknown` when none was readable —
    never guessed. `windows` is the tab count before and after the walk; the ladder owns its windows
    (#1796), so anything but one-and-one is a leak.

    `self_name` is the saved LinkedIn display name, so the probe also answers the OTHER half of a
    live reply check: does the name the user typed into Settings actually match what LinkedIn writes
    on their own messages? A mismatch reads as UNKNOWN in production and silently stops follow-ups.

    Read-only: it opens the thread and reads it. It types nothing into the composer and sends nothing.

    One route of the production ladder is NOT probe-able under the #1301 guard: the last-resort
    messaging SEARCH types a name into a box and presses Enter, and the guard refuses every
    printable character precisely because a box that takes text and commits on Enter is
    indistinguishable, from here, from a composer. So the probe SKIPS that route (`skip_routes`)
    rather than letting it type. The direct routes still run, so a walk where they all fail while
    the profile page rendered still grades `drift` — that IS the #1857 finding — with the skipped
    last-resort search named as a caveat.

    `except ReadOnlyViolation` is a belt-and-braces net: the guard's refusal is a `BaseException`, so
    the ladder's broad `except Exception` can no longer swallow it (that was the #1857 defect). Should
    any OTHER route ever provoke the guard, the refusal reaches here and grades `unknown` — grounds
    nothing — instead of aborting the live-validation run mid-lane.
    """
    from selenium.webdriver.support.ui import WebDriverWait

    from cqc_lem.utilities.linkedin.message_thread import (
        ROUTE_MESSAGING_SEARCH,
        open_message_thread,
        profile_urn_from_page,
        read_last_sender,
    )

    wait = WebDriverWait(driver, 10)
    windows_before = _window_count(driver)
    try:
        opened = open_message_thread(driver, wait, profile_url, person_name=person_name or None,
                                     skip_routes=(ROUTE_MESSAGING_SEARCH,), trace=True)
    except ReadOnlyViolation as e:
        return graded({"profile_url": profile_url, "opened": False, "route": None,
                       "read_only_blocked": str(e)}, STATE_UNKNOWN,
                      "a route provoked the read-only guard, so this run grounds nothing; re-run "
                      "with a person whose thread one of the direct routes opens")
    reading = {"profile_url": profile_url,
               "opened": opened.opened,
               "route": opened.route,
               "routes_tried": list(opened.tried),
               "routes_skipped": list(opened.skipped),
               "surface": opened.surface,
               "events": opened.events,
               "composer": opened.composer,
               "degree": opened.degree or "unknown",
               "route_trace": list(opened.route_trace),
               # getattr: the probe imports the DEPLOYED image's ladder, which may predate #2463.
               "blind_routes": list(getattr(opened, "blind_routes", None) or []),
               "windows": {"before": windows_before, "after": _window_count(driver)},
               "self_name": self_name or "",
               "profile_urn": profile_urn_from_page(driver, profile_url)}
    sleep(1)
    reading["last_sender"] = read_last_sender(driver) if opened.opened else ""
    reading["reply_state"] = _reply_state(reading)
    return graded(reading, message_thread_state(reading), message_thread_verdict(reading))


def _window_count(driver) -> Optional[int]:
    """How many tabs the driver holds — None when unreadable, never a guessed number."""
    try:
        return len(driver.window_handles)
    except Exception:
        return None


def _reply_state(reading: dict) -> str:
    """The three-valued verdict `check_dm_replied` would return from this same reading — so the probe
    reports the DECISION, not just the DOM. 'unknown' here is a live warning that the sequencer is
    skipping this person (unreadable thread, or a saved display name that doesn't match).

    It runs the SAME whole-word comparison production uses, or the probe would report a verdict the
    sequencer never reaches.
    """
    from cqc_lem.utilities.linkedin.message_thread import name_matches

    last_sender = (reading.get("last_sender") or "").strip()
    self_name = (reading.get("self_name") or "").strip()
    if not reading.get("opened") or not last_sender or not self_name:
        return "unknown"
    return "not_replied" if name_matches(self_name, last_sender) else "replied"


# ──────────────────────────── the weekly drift sweep (issue #1013) ───────────────────────────
def sweep_summary(probes: Optional[dict]) -> dict:
    """Fold a sweep's per-probe states into the shape the issue filer plans from.

    `drift` is the only list that becomes GitHub issues. `unknown` is reported and NOT filed — a
    surface whose page never rendered grounds nothing, and filing it would bury the real drift
    under a weekly re-run of the same non-finding.
    """
    by_state = {STATE_OK: [], STATE_DRIFT: [], STATE_UNKNOWN: []}
    errors = []
    for key, reading in sorted((probes or {}).items()):
        state = (reading or {}).get("state")
        by_state.setdefault(state if state in by_state else STATE_UNKNOWN, []).append(key)
        if (reading or {}).get("probe_error"):
            errors.append(key)
    return {"probed": len(probes or {}), "ok": by_state[STATE_OK], "drift": by_state[STATE_DRIFT],
            "unknown": by_state[STATE_UNKNOWN], "errors": errors,
            "state": worst_state([(r or {}).get("state") for r in (probes or {}).values()])}


# LinkedIn's guest / challenge screens, by URL and by their own words. A session that has fallen
# out of login renders one of these at EVERY surface, and it renders prose and controls — so a
# per-probe grade reads "the page rendered but our locators found nothing", i.e. `drift`, on nearly
# every surface at once. That is a whole Monday of `priority:high` issues about a cookie.
_SIGNED_OUT_URL_PATHS = ("/authwall", "/checkpoint/", "/uas/login", "/login", "/challenge/",
                         "/captcha/", "/security-verification")


def sweep_session_state(driver, sleep=time.sleep) -> str:
    """`signed_in` / `signed_out` for the session the sweep is about to run on.

    Fails OPEN — only a POSITIVE signed-out signal (a challenge/guest URL, or LinkedIn's own guest
    copy) stands the sweep down. An unreadable page is exactly what `unknown` is for, and the
    per-probe grades handle it; refusing to sweep on an unreadable read would be the same silence
    this issue exists to end, just one level up.
    """
    try:
        driver.get(FEED_URL)
        sleep(4)
    except Exception:
        return "signed_in"
    url = str(getattr(driver, "current_url", "") or "")
    if any(path in url for path in _SIGNED_OUT_URL_PATHS):
        return "signed_out"
    try:
        from cqc_lem.utilities.linkedin.scrapper import _is_linkedin_error_page
    except Exception:
        return "signed_in"
    return "signed_out" if _is_linkedin_error_page(page_text_sample(driver, limit=1200)) \
        else "signed_in"


# ─────────────── automatic target resolution for the weekly sweep (issue #1770) ───────────────
# 11 of the 25 surfaces were skipped by the sweep for want of a target — a post URL, a group, a
# newsletter, a roster profile, a message thread — and the connect dialog was one of them: every
# automated connection request failed for 17 days (#1733) while two clean Monday sweeps went by,
# because the one surface that broke is the one nobody pointed the probe at. Every target below is
# resolvable from data the account already holds, so each resolver returns `(target, note)` — a
# real target plus where it came from, or `(None, reason)` when nothing was found. A resolver that
# finds nothing is graded `unknown`, never `drift`: no target is not evidence of rot, the same rule
# the sweep already applies to a page that never rendered.
def _resolve_own_post_target(user_id: int) -> tuple:
    """The account's own freshest published post — grounds `post_stats`, `document_render`,
    `comment_outcome` and `permalink_comment`, the same target the reply sweep already picks.
    """
    urls = _recent_own_post_urls(user_id, count=1)
    return (urls[0], "posts (own freshest published post)") if urls \
        else (None, "no published post found in the POST log")


def _resolve_newsletter_page_target(user_id: int) -> tuple:
    """The account's own newsletter page, from the publish run that last recorded one.

    Falls back to the freshest published edition, the same fallback `track_newsletter_subscribers`
    reads: an edition page carries the newsletter's "N subscribers" header, and the scheduled publish
    path left `newsletter_url` blank until #2228, so this surface graded `unknown` every sweep.
    """
    try:
        from cqc_lem.utilities.db import get_newsletter_settings
        url = str((get_newsletter_settings(user_id) or {}).get("newsletter_url") or "").strip()
    except Exception:
        url = ""
    if url:
        return url, "newsletter_settings.newsletter_url"
    edition_url, _ = _resolve_newsletter_edition_target(user_id)
    return (edition_url, "newsletter_editions (freshest published, no newsletter_url on file)") \
        if edition_url else (None, "no newsletter URL on file and no published edition to read it from")


def _resolve_newsletter_edition_target(user_id: int) -> tuple:
    """The account's own freshest PUBLISHED edition — editorial evidence only (never `drift`)."""
    try:
        from cqc_lem.utilities.db import get_latest_published_newsletter_edition_url
        url = str(get_latest_published_newsletter_edition_url(user_id) or "").strip()
    except Exception:
        url = ""
    return (url, "newsletter_editions (freshest published)") if url \
        else (None, "no published newsletter edition found")


def _resolve_group_target(user_id: int) -> tuple:
    """One of the account's own enabled groups."""
    try:
        from cqc_lem.utilities.db import get_enabled_group_ids
        ids = [g for g in (get_enabled_group_ids(user_id) or []) if g]
    except Exception:
        ids = []
    return (str(ids[0]), "user_groups (enabled)") if ids else (None, "no enabled group found")


def _resolve_roster_target(user_id: int) -> tuple:
    """An active roster target with a profile URL — for the follow/connect-state readings, which
    never click anything (#962/#979), so any active target is safe here.
    """
    try:
        from cqc_lem.utilities.db import get_engagement_targets
        targets = [t for t in (get_engagement_targets(user_id, active_only=True) or [])
                   if t.get("profile_url")]
    except Exception:
        targets = []
    return (targets[0]["profile_url"], "engagement_targets (active roster)") if targets \
        else (None, "no active roster target with a profile URL")


def _resolve_connect_dialog_target(user_id: int) -> tuple:
    """Prefer a roster target the account is ALREADY connected to or has a pending invite with
    (#1770), then fall back to any active roster target with a profile URL (#2224).

    The fallback is safe because the probe runs under `install_read_only_guard`, which refuses any
    click on a Connect/Invite/Send control and any typing, with no override — the same basis
    `roster_connect` and `roster_follow` already use. Without it the roster never offered a target:
    `connect_status` is only written by the #979 escalation path.
    """
    try:
        from cqc_lem.utilities.db import get_engagement_targets
        targets = [t for t in (get_engagement_targets(user_id, active_only=True) or [])
                   if t.get("profile_url")]
    except Exception:
        targets = []
    safe = [t for t in targets if t.get("connect_status") in ("connected", "requested")]
    if safe:
        return safe[0]["profile_url"], f"engagement_targets (connect_status={safe[0]['connect_status']})"
    if targets:
        return targets[0]["profile_url"], "engagement_targets (active roster, read-only guard)"
    return None, "no active roster target with a profile URL"


def _resolve_message_thread_target(user_id: int) -> tuple:
    """The profile of the most recent DM thread on file (any follow-up status — a thread that went
    cold or got a reply still exists), for the message-thread ladder probe.
    """
    try:
        from cqc_lem.utilities.db import get_most_recent_dm_thread_target
        target = get_most_recent_dm_thread_target(user_id)
    except Exception:
        target = None
    return (target, "dm_followups (most recent)") if target else (None, "no DM thread on file")


# key -> resolver. Every key here is a SURFACES row with `sweep: True` and a resolver named in
# docs/sdui-probe-coverage.md's "In the weekly sweep" column.
_SWEEP_TARGET_RESOLVERS = {
    "post_stats": _resolve_own_post_target,
    "document_render": _resolve_own_post_target,
    "comment_outcome": _resolve_own_post_target,
    "permalink_comment": _resolve_own_post_target,
    "newsletter_page": _resolve_newsletter_page_target,
    "newsletter_edition": _resolve_newsletter_edition_target,
    "group_composer": _resolve_group_target,
    "roster_follow": _resolve_roster_target,
    "roster_connect": _resolve_roster_target,
    "connect_dialog": _resolve_connect_dialog_target,
    "message_thread": _resolve_message_thread_target,
}


def resolve_sweep_targets(user_id: int) -> dict:
    """Resolve every target-needing sweep surface from the account's own data (issue #1770).

    Returns ``{key: {"target": ..., "source": ..., "resolved": bool, "reason": ...}}`` — this rides
    into the sweep JSON verbatim (``report["target_resolution"]``) so a human, or the staleness
    accounting in ``sdui_drift_issues.py``, can see which target was used and where it came from,
    per surface, without re-deriving it from the DB. A resolver that raises is treated exactly like
    one that found nothing: this function must never let one broken query cost the other ten.
    """
    resolution = {}
    for key, resolver in _SWEEP_TARGET_RESOLVERS.items():
        try:
            target, note = resolver(user_id)
        except Exception as e:
            target, note = None, f"resolver raised: {type(e).__name__}: {e}"[:200]
        resolution[key] = {"target": target, "source": note if target else None,
                           "resolved": target is not None,
                           "reason": None if target else note}
    return resolution


def _sweep_target_runner(key: str, resolution: dict, probe_fn: Callable) -> dict:
    """Wrap a target-needing probe so a resolver that found nothing grades `unknown` WITHOUT ever
    calling the probe on an empty target — and so the reading carries which target was used and
    where it came from, whichever way it went (issue #1770).
    """
    entry = resolution.get(key) or {"resolved": False, "reason": "no resolver registered"}
    if not entry.get("resolved"):
        return {"state": STATE_UNKNOWN, "target_resolution": entry,
                "verdict": f"no resolvable target this run ({entry.get('reason') or 'none found'})"
                           " — nothing graded or filed"}
    reading = probe_fn(entry["target"]) or {}
    reading["target_resolution"] = entry
    return reading


def run_sweep(driver, user_id: int, runners: Optional[dict] = None,
              keys: Optional[list] = None, profile_url: str = "",
              session_state: Optional[str] = None) -> dict:
    """Run every sweepable probe in ONE Chrome session and grade the lot.

    A probe that RAISES is recorded as `unknown` with its exception rather than killing the sweep:
    one rotated surface must not cost the reading of the nine that did not rotate — that is how a
    sweep silently covers less than it claims.

    A sweep on a signed-out session probes nothing: every surface would grade `drift` off the SAME
    auth wall, and the filer would open an issue per surface for one expired cookie. `unknown` is
    the honest grade for a page that never rendered, and `unknown` files nothing.
    """
    # Resolved once per sweep, only when the default runners are used — a caller that supplies its
    # own `runners` (every existing unit test does) neither needs nor pays for eleven DB round trips.
    targets = resolve_sweep_targets(user_id) if runners is None else {}
    runners = runners if runners is not None else {
        "feed_sort": lambda: probe_feed_sort(driver),
        "feed_reactions": lambda: probe_feed_reactions(driver),
        "composer": lambda: probe_composer(driver),
        "occasion_composer": lambda: probe_occasion_composer(driver),
        "profile_views": lambda: probe_profile_viewers(driver),
        "profile_scrape": lambda: probe_profile_scrape(
            driver, profile_url or _sweep_own_profile(driver, user_id)),
        "profile_experiences": lambda: probe_profile_experiences(
            driver, profile_url or _sweep_own_profile(driver, user_id)),
        "profile_audit_fields": lambda: probe_profile_audit_fields(driver, user_id, profile_url),
        "catchup_cards": lambda: probe_catchup_cards(driver),
        "group_membership": lambda: probe_group_membership(driver, user_id),
        "group_feed_composer": lambda: probe_group_feed_composer(driver, user_id),
        "home_feed_composer": lambda: probe_home_feed_composer(driver, user_id),
        "company_invite": lambda: probe_company_invite(driver, user_id),
        "sent_invites": lambda: probe_sent_invites(driver),
        "appreciation_sources": lambda: probe_appreciation_sources(driver, user_id),
        "article_editor": lambda: probe_article_editor(driver),
        "commenter_read": lambda: probe_commenter_read(
            driver, _recent_own_post_urls(user_id),
            our_slug=_own_slug(profile_url or _sweep_own_profile(driver, user_id))),
        # Target-resolved surfaces (issue #1770) — each was skipped for want of a caller-supplied
        # target; `_sweep_target_runner` grades `unknown` rather than probing when nothing resolved.
        "post_stats": lambda: _sweep_target_runner(
            "post_stats", targets, lambda t: probe_post_stats(driver, t)),
        "document_render": lambda: _sweep_target_runner(
            "document_render", targets, lambda t: probe_document_render(driver, t)),
        "comment_outcome": lambda: _sweep_target_runner(
            "comment_outcome", targets,
            lambda t: probe_comment_outcome(
                driver, t, _own_slug(profile_url or _sweep_own_profile(driver, user_id)))),
        "permalink_comment": lambda: _sweep_target_runner(
            "permalink_comment", targets, lambda t: probe_permalink_comment(driver, t)),
        "newsletter_page": lambda: _sweep_target_runner(
            "newsletter_page", targets, lambda t: probe_newsletter_page(driver, t)),
        "newsletter_edition": lambda: _sweep_target_runner(
            "newsletter_edition", targets, lambda t: probe_newsletter_edition(driver, t)),
        "group_composer": lambda: _sweep_target_runner(
            "group_composer", targets, lambda t: probe_group_composer(driver, t)),
        "roster_follow": lambda: _sweep_target_runner(
            "roster_follow", targets, lambda t: probe_roster_follow(driver, t)),
        "roster_connect": lambda: _sweep_target_runner(
            "roster_connect", targets, lambda t: probe_roster_connect(driver, t)),
        "connect_dialog": lambda: _sweep_target_runner(
            "connect_dialog", targets, lambda t: probe_connect_dialog(driver, t)),
        "message_thread": lambda: _sweep_target_runner(
            "message_thread", targets,
            lambda t: probe_message_thread(
                driver, t["profile_url"], t.get("first_name", ""),
                self_name=_sweep_self_name(user_id))),
    }
    wanted = [k for k in (keys or SWEEP_ORDER) if k in runners]
    session = session_state or sweep_session_state(driver)
    probes = {}
    for key in wanted:
        if session == "signed_out":
            probes[key] = {"state": STATE_UNKNOWN, "session": session,
                           "verdict": "the session is signed out (auth wall / challenge), so this "
                                      "surface never rendered — nothing is graded or filed; "
                                      "re-authenticate and re-run"}
            continue
        try:
            probes[key] = runners[key]() or {}
        # ReadOnlyViolation is a BaseException, so `except Exception` alone would let a guard refusal
        # abort the whole sweep and lose every other lane's reading. Name it: a refused write is
        # recorded loudly as this lane's probe_error, and the sweep keeps going.
        except (ReadOnlyViolation, Exception) as e:
            probes[key] = {"state": STATE_UNKNOWN, "probe_error": f"{type(e).__name__}: {e}"[:300],
                           "verdict": f"the probe itself raised ({type(e).__name__}) — grounds "
                                      f"nothing; re-run it"}
    # Surfaces the sweep deliberately cannot cover: named, never silently dropped. A coverage
    # matrix that reads as complete while a third of it never ran is the failure this issue is about.
    skipped = [s["key"] for s in SURFACES if not s["sweep"]]
    # The matrix rides along so the issue filer needs nothing from this module (it runs on the cron
    # host, which has neither selenium nor the app env).
    surfaces = {s["key"]: dict({k: s[k] for k in ("surface", "code", "flag")},
                               arg=s.get("arg", ""), resolver=s.get("resolver", ""))
                for s in SURFACES if s["key"] in probes}
    return {"user_id": user_id, "session": session, "probes": probes, "skipped": skipped,
            "surfaces": surfaces, "summary": sweep_summary(probes), "target_resolution": targets}


def _own_slug(raw: str) -> str:
    """The user's `/in/<slug>`, from a full profile URL or a bare slug typed on the command line."""
    from cqc_lem.utilities.lead_scoring import profile_slug
    return profile_slug(raw or "") or str(raw or "").strip().strip("/").lower()


def _sweep_self_name(user_id: int) -> str:
    """The saved LinkedIn display name for the message-thread sweep probe — '' when unreadable,
    which `probe_message_thread` already treats as ungrounded rather than a mismatch.
    """
    try:
        from cqc_lem.utilities.linkedin.message_thread import resolve_self_name
        return resolve_self_name(user_id) or ""
    except Exception:
        return ""


def _sweep_own_profile(driver, user_id: int) -> str:
    """The user's own profile URL — the one profile a sweep may scrape without a human choosing a
    target. It carries a degree badge of its own ('You'/no badge), so the header/name half is what
    it grounds; a stranger's profile is what `--profile-scrape <url>` is for.
    """
    from cqc_lem.app.engagement.outreach import _own_profile_url
    return _own_profile_url(driver, user_id) or ""


# ───────────────────── clean-jar attribution probe (--clean-jar) ─────────────────────
# Question it answers in ONE read-only run: when the feed answers a stored-cookie session with a
# 429, does the 429 follow the stored cookie JAR or the Selenium CLIENT?
#
#   1. CONTROL   — no cookies at all, the public login page. If even this does not render, the
#                  client / egress is what is blocked and the jar is not on trial.
#   2. CLEAN JAR — a fresh browser state holding ONLY the stored `li_at` + `JSESSIONID`, then the
#                  feed. Signed in means the OTHER stored cookies (bcookie / bscookie / lidc / li_rm /
#                  liap, minted by earlier Selenium sessions) were the problem; a 429 here with a
#                  control that rendered points at `li_at` itself or at the client's signals on an
#                  authenticated request.
#
# It deliberately does NOT go through `get_current_profile` / `login_to_linkedin`: those load the
# WHOLE jar, may sign in with the password, and persist cookies back. This path installs two stored
# cookies in the browser and writes nothing anywhere — no `store_cookies`, no breaker write, no
# password. Cookie VALUES are never printed: names only, and any value that surfaces in a page
# sample is scrubbed from it.
CLEAN_JAR_COOKIE_NAMES = ("li_at", "JSESSIONID")
CLEAN_JAR_ORIGIN = "https://www.linkedin.com/"
CLEAN_JAR_LOGIN_URL = "https://www.linkedin.com/login"
CLEAN_JAR_BODY_SAMPLE_CHARS = 200
_CLEAN_JAR_SIGNED_IN_PATHS = ("/feed", "/home", "/mynetwork", "/jobs", "/messaging",
                              "/notifications", "/in/", "/search")
_CLEAN_JAR_CHALLENGE_PATHS = ("/checkpoint", "/authwall", "/challenge", "/captcha",
                              "/security-verification")
_CLEAN_JAR_SIGNED_OUT_PATHS = ("/login", "/uas/")
# The credential-form locator chain production's password login used before #3018 removed that
# path (the redesigned page carries ephemeral React ids, so stable attributes come first and the
# legacy ids stay as fallbacks). The form renders AFTER load, so the probe polls a short, bounded
# time instead of looking once, and the page also renders hidden duplicates, so it needs a DISPLAYED
# match.
_CLEAN_JAR_USERNAME_LOCATORS = (
    (By.CSS_SELECTOR, "input[autocomplete~='username']"),
    (By.CSS_SELECTOR, "input[name='session_key']"),
    (By.ID, "username"),
    (By.CSS_SELECTOR, "input[type='email']"),
)
_CLEAN_JAR_PASSWORD_LOCATORS = (
    (By.CSS_SELECTOR, "input[autocomplete~='current-password']"),
    (By.CSS_SELECTOR, "input[name='session_password']"),
    (By.ID, "password"),
    (By.CSS_SELECTOR, "input[type='password']"),
)
_CLEAN_JAR_FORM_POLLS = 6
_CLEAN_JAR_FORM_POLL_SECONDS = 1
_EMAIL_LIKE = re.compile(r"[\w.+%-]{1,64}@[\w-]{1,255}\.[\w.-]{1,255}")
_LONG_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_\-+/=.:%]{24,}")
_LONG_ID_LIKE = re.compile(r"\d{8,}")
_IPV4_LIKE = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?::\d{1,5})?\b")
_IPV6_LIKE = re.compile(r"\b[0-9A-Fa-f]{0,4}:[0-9A-Fa-f]{0,4}:[0-9A-Fa-f:]{1,35}\b")
_HOST_PORT_LIKE = re.compile(r"\b[\w.-]{1,255}:\d{2,5}\b")
_HOSTNAME_LIKE = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9.-]{0,253}\.[A-Za-z]{2,24}\b")
# Classes whose page text is sampled. Every other class is a page a real, signed-in or unclassified
# render could have produced, so its text (a display name, other people's posts) is withheld.
_CLEAN_JAR_SAMPLED_CLASSES = ("login_form_rendered", "rate_limited_429", "redirect_loop",
                              "transport_error")
_CLEAN_JAR_WITHHELD = "[withheld: page may carry personal content]"
# A Chrome error shell is a few lines. Production's matchers fire on a bare "err_" or "http error
# 429" ANYWHERE in the body, so a long rendered page (a feed post that mentions either) must never
# read as an error page, and so never reach the sample.
_ERROR_PAGE_MAX_CHARS = 600


def _is_linkedin_host(host: str) -> bool:
    """True for linkedin.com itself or a real subdomain of it, never a look-alike such as notlinkedin.com."""
    low = (host or "").lower().rstrip(".")
    return low == "linkedin.com" or low.endswith(".linkedin.com")


def mask_page_sample(text: Optional[str], secrets=(), limit: int = CLEAN_JAR_BODY_SAMPLE_CHARS) -> str:
    """The first `limit` characters of visible page text, safe to paste into a public issue.

    Masking runs over the WHOLE text before the cut, so a token straddling the boundary cannot
    survive as an unmasked prefix. Any `secrets` (the stored cookie values) are scrubbed first.
    """
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    for secret in secrets:
        if secret and len(str(secret)) >= 6:
            cleaned = cleaned.replace(str(secret), "[cookie]")
    cleaned = _EMAIL_LIKE.sub("[email]", cleaned)
    # Egress detail first (an address or host:port a Chrome error page can carry), then every
    # hostname that is not LinkedIn's own, then long tokens.
    cleaned = _IPV4_LIKE.sub("[address]", cleaned)
    cleaned = _IPV6_LIKE.sub("[address]", cleaned)
    cleaned = _HOST_PORT_LIKE.sub("[host]", cleaned)
    cleaned = _HOSTNAME_LIKE.sub(
        lambda m: m.group(0) if _is_linkedin_host(m.group(0)) else "[host]", cleaned)
    cleaned = _LONG_TOKEN_LIKE.sub("[token]", cleaned)
    return cleaned[:limit]


def mask_page_path(url: Optional[str]) -> str:
    """The URL path alone, safe to paste: at most two segments, token-like ones masked.

    A challenge URL carries a session-bound id and a `/in/` URL a profile slug, so nothing after the
    second segment is kept and nothing after `/in/` is ever kept.
    """
    parts = [p for p in (urlparse(url or "").path or "/").split("/") if p]
    if parts and parts[0] == "in":
        parts = ["in", "[redacted]"] if len(parts) > 1 else ["in"]
    kept = [_LONG_ID_LIKE.sub("[id]", _LONG_TOKEN_LIKE.sub("[token]", p)) for p in parts[:2]]
    return "/" + "/".join(kept) + ("/..." if len(parts) > 2 else "")


def _page_error_class(body: str) -> Optional[str]:
    """The error page a body is, using production's own classifiers, or None.

    Redirect loop is tested first: that page also carries an `ERR_` code, so the transport test
    would otherwise claim it (the same ordering `login_to_linkedin` relies on).
    """
    from cqc_lem.utilities.linkedin.helper import (
        _text_is_rate_limited,
        _text_is_redirect_loop,
        _text_is_transport_error,
    )
    if len(body or "") > _ERROR_PAGE_MAX_CHARS:
        return None
    if _text_is_redirect_loop(body):
        return "redirect_loop"
    if _text_is_transport_error(body):
        return "transport_error"
    if _text_is_rate_limited(body):
        return "rate_limited_429"
    return None


def _any_displayed(driver, locators) -> bool:
    """True when any locator in the chain resolves to a displayed element; never raises."""
    for by, value in locators:
        try:
            if any(e.is_displayed() for e in driver.find_elements(by, value)):
                return True
        except Exception:
            continue
    return False


def login_text_present(body: Optional[str]) -> bool:
    """The visible-text signal for LinkedIn's public sign-in page.

    The sign-in wording, the "email or phone" label and the password label together. Weaker than a
    locator hit (any page could say these words), so it is reported as its own signal.
    """
    low = (body or "").lower()
    return "sign in" in low and "email or phone" in low and "password" in low


def _read_body(driver) -> str:
    try:
        return driver.find_element(By.TAG_NAME, "body").text or ""
    except Exception:
        return ""


def read_login_form(driver, body: str, sleep: Callable) -> dict:
    """Decide whether the login page rendered its form, and say WHICH signal decided it.

    `{"found": locator result only, "signal": "locator" | "body_text" | "none", "body": the latest
    body read}`. The locator chain is polled for a short bound because the fields mount after load.
    The poll stops early on a body that is already an error page, so a throttled page is not waited on.
    """
    for attempt in range(_CLEAN_JAR_FORM_POLLS):
        if (_any_displayed(driver, _CLEAN_JAR_USERNAME_LOCATORS)
                and _any_displayed(driver, _CLEAN_JAR_PASSWORD_LOCATORS)):
            return {"found": True, "signal": "locator", "body": _read_body(driver) or body}
        if _page_error_class(body):
            break
        if attempt < _CLEAN_JAR_FORM_POLLS - 1:
            sleep(_CLEAN_JAR_FORM_POLL_SECONDS)
            body = _read_body(driver) or body
    return {"found": False, "signal": "body_text" if login_text_present(body) else "none",
            "body": body}


def classify_control_page(url: str, body: str, form_present: bool,
                          navigation_failed: bool = False) -> str:
    """Grade the cookie-less login-page visit.

    One of login_form_rendered / rate_limited_429 / redirect_loop / transport_error / unknown.
    """
    if navigation_failed:
        return "transport_error"
    error = _page_error_class(body)
    if error:
        return error
    if form_present:
        return "login_form_rendered"
    return "unknown"


def classify_feed_page(url: str, body: str, navigation_failed: bool = False) -> str:
    """Grade the clean-jar feed visit.

    One of signed_in / rate_limited_429 / redirect_loop / transport_error / challenge /
    signed_out / unknown.

    `signed_out` (bounced to the login page) is the one value beyond the original brief: a feed
    that bounces to login means `li_at` was REJECTED, which is neither a 429 nor a challenge and
    would otherwise be lost inside `unknown`. Being signed in is never decided from the URL alone —
    an error body at /feed is an error, not a session.
    """
    if navigation_failed:
        return "transport_error"
    error = _page_error_class(body)
    if error:
        return error
    path = urlparse(url or "").path or "/"
    if any(path.startswith(p) for p in _CLEAN_JAR_CHALLENGE_PATHS):
        return "challenge"
    if any(path.startswith(p) for p in _CLEAN_JAR_SIGNED_OUT_PATHS):
        return "signed_out"
    if any(path.startswith(p) for p in _CLEAN_JAR_SIGNED_IN_PATHS) and (body or "").strip():
        return "signed_in"
    return "unknown"


def clean_jar_verdict(control: str, clean: str, cookies_present: bool) -> tuple:
    """`(state, attribution, verdict)` for the two readings.

    `drift` is claimed only against the control: the page loads cookie-less and does NOT load with
    just `li_at` + `JSESSIONID`. A control that was a 429, a loop or a transport error grounds
    nothing about the jar, so the run is `unknown` / `client_or_egress` (the block needs no cookie,
    which is itself the answer the flag exists for). A control that rendered a page matching
    neither login signal is `unknown` / `undetermined`: the page itself needs a look first.
    """
    if control == "unknown":
        return (STATE_UNKNOWN, "undetermined",
                "control rendered a page but neither the login-form locators nor the sign-in wording "
                "matched, so the page itself needs a look before anything is blamed "
                f"(clean jar: {clean})")
    if control != "login_form_rendered":
        return (STATE_UNKNOWN, "client_or_egress",
                f"control (no cookies, public login page) was {control}, not the login form — the "
                "block does not need any cookie, so it follows the client or its egress, not the "
                "stored jar")
    if not cookies_present:
        return (STATE_UNKNOWN, "undetermined",
                "control rendered the login form, but no stored li_at was readable, so the clean-jar "
                "step did not run")
    if clean == "cookie_install_failed":
        return (STATE_UNKNOWN, "undetermined",
                "control rendered the login form, but li_at was not present in the browser after "
                "install, so the clean-jar step did not run; check the stored li_at cookie, not "
                "the client")
    if clean == "signed_in":
        return (STATE_OK, "other_stored_cookies",
                "control rendered and li_at + JSESSIONID alone sign in — the client is NOT blocked "
                "and li_at is good, so the rest of the stored jar (bcookie / bscookie / lidc / "
                "li_rm / liap) is what draws the 429")
    if clean in ("rate_limited_429", "redirect_loop", "challenge", "signed_out"):
        detail = ("li_at was bounced to the login page, so it is stale or rejected"
                  if clean == "signed_out" else
                  "li_at is answered with a throttle or wall, so it is li_at itself or the client's "
                  "signals on an authenticated request")
        return (STATE_DRIFT, "li_at_or_client",
                f"control rendered the login form but li_at + JSESSIONID alone gave {clean} — the "
                f"extra stored cookies are NOT the cause; {detail}")
    return (STATE_UNKNOWN, "undetermined",
            f"control rendered the login form but the clean-jar feed read was {clean}; re-run")


def _visit_page(driver, url: str, sleep: Callable) -> dict:
    """Navigate to `url` and read what rendered. Never raises on a navigation failure.

    A failed `get` is reported by exception CLASS only: the message of a Chrome network error can
    carry the egress details this report must not.
    """
    failed = False
    try:
        driver.get(url)
    except WebDriverException as e:
        failed = True
        log_debug(f"clean-jar navigation failed ({type(e).__name__})")
    sleep(3)
    try:
        current = str(driver.current_url or "")
    except Exception:
        current = ""
    try:
        body = driver.find_element(By.TAG_NAME, "body").text or ""
    except Exception:
        body = ""
    return {"url": current, "body": body, "failed": failed}


def _step_reading(page: dict, classification: str, secrets, public_page: bool = False) -> dict:
    """One step's report entry: class, masked path, and a masked sample only when it is safe.

    `public_page` is the cookie-less control visit, which cannot carry anything personal. Any other
    page is sampled only when it classified as an error page, and classification already requires a
    short body, so a rendered feed that merely quotes an error string is withheld.
    """
    sample = (mask_page_sample(page["body"], secrets)
              if public_page or classification in _CLEAN_JAR_SAMPLED_CLASSES else _CLEAN_JAR_WITHHELD)
    return {"class": classification, "final_path": mask_page_path(page["url"]),
            "body_sample": sample}


def probe_clean_jar(driver, stored_cookies: Optional[list], sleep: Callable = time.sleep) -> dict:
    """Run the CONTROL then the CLEAN JAR step in this one session and grade both.

    `stored_cookies` is what `get_cookies` returned for the user (None = the read failed). Only
    `CLEAN_JAR_COOKIE_NAMES` are ever installed. Writes nothing: no cookie persistence, no breaker
    write, no password sign-in; cookie values appear nowhere in the result.
    """
    from cqc_lem.utilities.linkedin.helper import hard_clear_cookies
    from cqc_lem.utilities.selenium_util import load_cookies

    wanted = [c for c in (stored_cookies or []) if c.get("name") in CLEAN_JAR_COOKIE_NAMES]
    secrets = [c.get("value") for c in wanted]
    stored_names = sorted({c.get("name") for c in (stored_cookies or []) if c.get("name")})

    page = _visit_page(driver, CLEAN_JAR_LOGIN_URL, sleep)
    form = ({"found": False, "signal": "none", "body": page["body"]} if page["failed"]
            else read_login_form(driver, page["body"], sleep))
    page["body"] = form["body"]
    control_class = classify_control_page(page["url"], page["body"], form["signal"] != "none",
                                          page["failed"])
    control = _step_reading(page, control_class, secrets, public_page=True)
    # `login_form_found` is the locator result only; `login_form_signal` says what decided the class.
    control["login_form_found"] = form["found"]
    control["login_form_signal"] = form["signal"]

    jar = {"stored_cookie_names": stored_names, "stored_cookies_readable": stored_cookies is not None,
           "installed_cookie_names": [], "class": "not_run"}
    have_li_at = any(c.get("name") == "li_at" for c in wanted)
    if control_class in ("rate_limited_429", "redirect_loop"):
        # The cookie-less page is already throttled, so the answer (client or egress) is in and a
        # second request would only deepen the throttle the breaker exists to let decay.
        jar["class"] = "not_run_control_blocked"
    elif have_li_at:
        # Fresh state: the control may have set cookies of its own, and hard_clear_cookies works
        # even from an error page where the scoped delete is a silent no-op.
        hard_clear_cookies(driver)
        if not _is_linkedin_host(urlparse(page["url"] or "").hostname or ""):
            # Chrome only accepts a cookie for the origin it is ON.
            _visit_page(driver, CLEAN_JAR_ORIGIN, sleep)
        try:
            load_cookies(driver, wanted)
            # `load_cookies` skips a cookie Chrome refuses without raising, so ask the browser.
            present = {c.get("name") for c in (driver.get_cookies() or [])}
            jar["installed_cookie_names"] = sorted(c["name"] for c in wanted if c["name"] in present)
            if "li_at" not in jar["installed_cookie_names"]:
                jar["class"] = "cookie_install_failed"
        except Exception as e:
            jar["class"] = "cookie_install_failed"
            jar["error"] = type(e).__name__
        if jar["class"] != "cookie_install_failed":
            feed = _visit_page(driver, FEED_URL, sleep)
            jar.update(_step_reading(
                feed, classify_feed_page(feed["url"], feed["body"], feed["failed"]), secrets))
    elif stored_cookies is None:
        jar["class"] = "stored_cookies_unreadable"
    else:
        jar["class"] = "no_stored_li_at"

    state, attribution, verdict = clean_jar_verdict(control_class, jar["class"], have_li_at)
    return graded({"control": control, "clean_jar": jar, "attribution": attribution}, state, verdict)


# Exception class name -> (reason, detail, action) for a bare-browser open that must not traceback.
_CLEAN_JAR_OPEN_REFUSALS = {
    "DebugNodeUnavailable": (
        "debug_node_unavailable",
        "the watchable debug node is busy, absent or not registered",
        "the watchable node is busy or absent; re-run later rather than spending a slot the "
        "engagement lanes need"),
    "SessionDeferred": (
        "session_deferred",
        "another session holds this account, or the session window is closed",
        "wait for the other session or the next window, then re-run"),
    "ProxyRequired": (
        "proxy_required",
        "no usable per-user proxy, so no browser was opened",
        "fix the user's saved proxy first; re-running alone will not help"),
}


def open_clean_jar_session(get_driver_wait_pair: Callable, user_id: int, require_debug_node: bool):
    """Open a BARE browser for the clean-jar probe, pinned like `open_probe_session` pins its own.

    No login, no cookie load, no profile scrape — `get_current_profile` does all three and the
    first is exactly what this probe must not do. Refusals match `open_probe_session` so a caller
    sees one vocabulary.
    """
    kwargs = {"session_name": "Live Validation Clean Jar", "user_id": user_id, "debug": True}
    supported = "debug_required" in inspect.signature(get_driver_wait_pair).parameters
    if require_debug_node:
        if not supported:
            raise ProbeRefused({
                "refused": True, "reason": "debug_node_pin_unsupported", "wait_seconds": 0,
                "detail": "the deployed image predates the debug-node pin (#1301), so this run "
                          "cannot be kept off the production Chrome slots",
                "action": "wait for the release that ships it, then re-run"})
        kwargs["debug_required"] = True
    try:
        driver, _wait = get_driver_wait_pair(**kwargs)
    except BaseException as e:
        # BaseException: SessionDeferred and ProxyRequired do not derive from Exception.
        refusal = _CLEAN_JAR_OPEN_REFUSALS.get(type(e).__name__)
        if refusal is None:
            raise
        reason, detail, action = refusal
        # Fixed text: the exception's own message can name a node or proxy host and port.
        raise ProbeRefused({"refused": True, "reason": reason, "wait_seconds": 0,
                            "detail": detail, "action": action}) from e
    return driver, {"debug_node_pin": "required" if require_debug_node else "best-effort",
                    "debug_node_pin_supported": supported, "login": "none (bare browser)"}


def read_stored_cookies(user_id: int) -> Optional[list]:
    """Read the user's stored cookie rows (values held in memory only); None when unreadable."""
    from cqc_lem.utilities.db import get_cookies, get_user_email
    try:
        email = get_user_email(user_id)
        if not email:
            return None
        return get_cookies("https://www.linkedin.com", email)
    except Exception as e:
        # The class only: a decrypt or driver error must not put anything but its name in a report.
        log_debug(f"clean-jar could not read the stored cookies ({type(e).__name__})")
        return None


def redact_breaker_reading(reading: dict) -> dict:
    """A copy of the breaker reading whose free-text reason is safe to paste into a public issue.

    `breaker_reading` interpolates a Redis client error verbatim, and that text can carry the
    broker's host and port. The decision fields are untouched, so the refusal logic is unchanged.
    """
    return {**reading, "reason": mask_page_sample(str(reading.get("reason", "")), limit=300)}


def run_clean_jar(user_id: int, require_debug_node: bool, breaker: dict) -> int:
    """The `--clean-jar` run, entered only AFTER `main` has read the breaker and not refused.

    The stored cookies are read before Chrome opens so a DB fault costs no browser session.
    """
    from cqc_lem.utilities.selenium_util import get_driver_wait_pair, quit_gracefully

    stored = read_stored_cookies(user_id)
    try:
        driver, session_reading = open_clean_jar_session(get_driver_wait_pair, user_id,
                                                         require_debug_node)
    except ProbeRefused as refused:
        return emit_refusal(user_id, refused.refusal, breaker, guard_ledger())
    try:
        install_read_only_guard()
        report = {"user_id": user_id, "probe_script": probe_script_reading(),
                  "session": session_reading}
        report["clean_jar"] = probe_clean_jar(driver, stored)
    finally:
        quit_gracefully(driver)
    report["breaker"] = breaker
    report["read_only_guard"] = guard_ledger()
    print(REPORT_JSON_BEGIN)
    print(json.dumps(report, indent=2))
    print(REPORT_JSON_END)
    return 0


def build_parser() -> "argparse.ArgumentParser":
    """The CLI, built apart from `main` so the coverage matrix can be checked against it without
    running a browser: a `SURFACES` row naming a flag that does not exist is a surface nobody can
    actually probe (issue #1013).
    """
    parser = argparse.ArgumentParser(description="Read-only live LinkedIn validation probe (#404)")
    parser.add_argument("--user-id", type=int, default=1, help="user whose session drives the probe")
    parser.add_argument("--post-url", help="permalink of one of that user's OWN published posts")
    parser.add_argument("--probe-composer", action="store_true",
                        help="also open the post composer to capture document-upload anchors")
    parser.add_argument("--comment-outcome-url",
                        help="permalink of someone else's post this user has commented on (#628)")
    parser.add_argument("--our-slug", help="the user's /in/<slug> (defaults to their profile URL)")
    parser.add_argument("--comment-text", default="",
                        help="the comment we left, so the reader can match the right one")
    parser.add_argument("--commenter-read", metavar="POST_URL", nargs="?", const="", default=None,
                        help="report who the reply sweep's commenter read names on POST_URL's "
                             "comment cards — the reciprocity/engager capture behind #1091. With no "
                             "URL, reads the user's few freshest published posts (what the sweep "
                             "walks); own comments are counted apart from third-party ones")
    parser.add_argument("--dm-thread-url",
                        help="profile URL of someone this user has DM'd — reports which message-thread "
                             "route resolves (#731)")
    parser.add_argument("--dm-thread-name", default="",
                        help="that person's name, for the messaging-search fallback route")
    parser.add_argument("--article-editor-url", default=None, const="https://www.linkedin.com/article/new/",
                        nargs="?",
                        help="open LinkedIn's article editor and report each publish step's selector "
                             "state (#771/#804); pass a custom URL or use the default. Read-only: "
                             "nothing is typed and no control is clicked, so publish reads UNKNOWN")
    parser.add_argument("--newsletter-url", metavar="NEWSLETTER_URL", action="append", default=None,
                        help="a LinkedIn newsletter page URL (ours or a third party's) — grounds "
                             "the shipped subscriber-count reader and hands back the title, "
                             "description and recent edition titles an editorial audit needs "
                             "(#1284). Repeatable. Read-only: nothing is subscribed to or clicked.")
    parser.add_argument("--newsletter-edition", metavar="EDITION_URL", action="append", default=None,
                        help="a published newsletter edition URL — samples its rendered article "
                             "text so an audit can score a real exemplar's hook, structure and CTA "
                             "(#1284). Repeatable. Read-only.")
    parser.add_argument("--roster-follow", metavar="PROFILE_URL",
                        help="a roster target's profile URL — reports whether the top-card "
                             "Follow/Following control resolves on their activity page (#962). "
                             "Read-only: nothing is clicked, nobody is followed.")
    parser.add_argument("--roster-connect", metavar="PROFILE_URL",
                        help="a roster target's profile URL — reports what their activity page's "
                             "top card says about our connection to them: Pending, 1st-degree / "
                             "Message, or nothing readable (#979). Read-only: no invite is sent.")
    parser.add_argument("--appreciation-sources", action="store_true",
                        help="read the Recommendations Received section and the mentions "
                             "notification feed and report what the appreciation-DM triggers would "
                             "make of them (#968, recommendations rebuilt in #1007). Read-only: "
                             "nothing is messaged and no ledger row is claimed.")
    parser.add_argument("--sent-invites", action="store_true",
                        help="open Manage invitations -> Sent and report which pending rows resolve "
                             "and how their 'Sent ... ago' stamps parse (#969). Read-only: nothing "
                             "is withdrawn.")
    parser.add_argument("--sent-invite-days", type=int, default=None,
                        help="threshold to grade --sent-invites against (defaults to "
                             "STALE_INVITE_AGE_DAYS)")
    parser.add_argument("--permalink-comment", metavar="POST_URL",
                        help="a post permalink — reports whether the comment path's card -> Comment "
                             "action -> composer chain resolves there (#966). Opens the composer and "
                             "Escapes it; nothing is typed and no comment is left.")
    parser.add_argument("--profile-experiences", metavar="PROFILE_URL",
                        help="any profile URL — reports what the rebuilt experience parser reads "
                             "off /details/experience/, beside the raw lines it read (#970), and "
                             "how many entries lost their company_name (#1096). "
                             "Read-only: it navigates and parses, nothing else.")
    parser.add_argument("--profile-audit-fields", action="store_true",
                        help="run the shipped parse_profile_header(is_main_user=True) against the "
                             "account's OWN profile and report headline / about / featured_count / "
                             "banner_state / custom_url, each a value or unknown, with the DOM "
                             "around every unknown (#2755). Own profile only. Read-only: it "
                             "navigates and parses, nothing else.")
    parser.add_argument("--feed-sort", action="store_true",
                        help="report whether the home feed's 'Sort by -> Recent' control resolves "
                             "and whether the flip sticks (#817)")
    parser.add_argument("--profile-views", action="store_true",
                        help="report the profile-views analytics page's viewer-row locator state: "
                             "rows matched vs the page's own headline count, caption forms, and "
                             "whether the lazy-load scroll grows the list")
    parser.add_argument("--watch", action="store_true",
                        help="request the watchable Grid debug node so the session is visible via "
                             "noVNC; falls back to the pool if the debug node is busy/absent. This "
                             "is the DEFAULT since #1301 — the flag is kept because it is what "
                             "everyone types, and because it says out loud where the session went")
    parser.add_argument("--require-debug-node", action="store_true",
                        help="refuse to run at all unless the session can be pinned to the "
                             "watchable debug node. Pipeline agents MUST pass this: it is what "
                             "guarantees a probe never takes one of the Chrome slots the "
                             "engagement lanes are sized for.")
    parser.add_argument("--reaction-probe", action="store_true",
                        help="capture the feed cards' reaction controls (issue #816). Read-only: "
                             "it never leaves a reaction.")
    parser.add_argument("--reaction-cards", type=int, default=3,
                        help="how many feed cards to sample for --reaction-probe")
    parser.add_argument("--reaction-open-menu", action="store_true",
                        help="also hover and open the reaction fly-out to capture its option "
                             "labels. Changes no persisted state; the options are never clicked.")
    parser.add_argument("--connect-open-more-menu", action="store_true",
                        help="with --connect-dialog, also OPEN the profile's More menu and dump "
                             "every item in it. Opening 'More' commits nothing and the items are "
                             "enumerated, never clicked — a click on 'Connect' would be refused by "
                             "the read-only guard and abort the run with no report.")
    parser.add_argument("--connect-dialog", metavar="PROFILE_URL",
                        help="navigate the custom-invite URL for this profile and report whether "
                             "the Connect dialog renders, plus every 'Invite … to connect' control "
                             "on the profile page that names someone ELSE (#1012). Read-only: no "
                             "Send, no Invite control and no menu is ever clicked.")
    parser.add_argument("--profile-scrape", metavar="PROFILE_URL",
                        help="run the shipped profile-header parser and degree-badge locators "
                             "against a real profile and cross-check both against the page's own "
                             "text (#1013). Read-only.")
    parser.add_argument("--catchup-cards", action="store_true",
                        help="run the shipped _CATCHUP_CARD_LOCATORS chain against the catch-up "
                             "feed and grade it against the page's own profile-anchor count "
                             "(#964). Read-only: no card is clicked, nothing is sent.")
    parser.add_argument("--group-composer", metavar="GROUP_ID",
                        help="open this group's share box and report whether the editor and Post "
                             "button resolve (#932). Types nothing and NEVER clicks Post.")
    parser.add_argument("--occasion-composer", metavar="ARCHETYPE", nargs="?",
                        const="project_launch", default=None,
                        help="walk LinkedIn's native occasion composer (Start a post -> More -> "
                             "Celebrate an occasion -> occasion type) and report a hit count per "
                             "locator (#1088). Grounding this is a precondition of flipping "
                             "OCCASION_NATIVE_PUBLISH_ENABLED on. Types nothing and NEVER clicks "
                             "Post.")
    parser.add_argument("--group-membership", metavar="GROUP_ID", nargs="?", const="", default=None,
                        help="report whether LinkedIn says this user is still IN the groups LEM "
                             "comments in (#1052): the groups directory as the shipped sync reads "
                             "it, plus one group page's own join/leave controls. Defaults to the "
                             "first group enabled in the DB. Read-only: nothing is clicked, no "
                             "group is joined or left.")
    parser.add_argument("--group-feed-composer", metavar="GROUP_ID", nargs="?", const="",
                        default=None,
                        help="walk a GROUP feed and report, per card, whether the comment composer "
                             "`auto_comment_in_groups` needs resolves — and whether #916's widening "
                             "is what resolved it (#928). Runs the home feed as a control. Defaults "
                             "to the first group enabled in the DB. Opens each card's composer and "
                             "Escapes it; nothing is typed and no comment is left.")
    parser.add_argument("--group-feed-cards", type=int, default=3,
                        help="how many cards per feed to sample for --group-feed-composer")
    parser.add_argument("--home-feed-composer", action="store_true",
                        help="walk home-feed cards and grade the Comment → composer path on its "
                             "own key (#2467). Opens each composer and Escapes it; no text is typed.")
    parser.add_argument("--company-invite", action="store_true",
                        help="open the company page's invite panel and report the credit counter, "
                             "invitee rows and checkboxes the invite lane reads (#732). Ticks no "
                             "checkbox and never clicks Invite.")
    parser.add_argument("--company-url", default="",
                        help="company page URL for --company-invite (defaults to the user's "
                             "configured page)")
    parser.add_argument("--sweep", action="store_true",
                        help="run every target-free probe in ONE session and grade each ok/drift/"
                             "unknown (#1013). This is what the weekly drift cron runs.")
    parser.add_argument("--sweep-profile-url", default="",
                        help="profile URL for the sweep's --profile-scrape leg; defaults to the "
                             "user's OWN profile, which carries no degree badge and therefore "
                             "leaves the degree half ungrounded")
    parser.add_argument("--clean-jar", action="store_true",
                        help="attribute the feed 429 in ONE read-only run: a cookie-less visit to "
                             "the public login page (control), then a fresh browser holding ONLY "
                             "the stored li_at + JSESSIONID visiting the feed. Tells a bad stored "
                             "jar from a blocked client. Runs alone (no other probe flag), signs "
                             "in with nothing, persists no cookie, writes no breaker state and "
                             "prints cookie names only.")
    parser.add_argument("--surfaces", action="store_true",
                        help="print the Selenium surface / probe coverage matrix as JSON and exit "
                             "(no browser, no network)")
    return parser


def _probe_requested(args) -> bool:
    """True when any per-surface probe flag was passed.

    Everything except `--sweep`, `--surfaces` and `--clean-jar`.
    """
    return bool(args.post_url or args.probe_composer or args.comment_outcome_url
                or args.commenter_read is not None or args.dm_thread_url
                or args.article_editor_url or args.feed_sort or args.reaction_probe
                or args.roster_follow or args.roster_connect or args.appreciation_sources
                or args.sent_invites or args.profile_views or args.connect_dialog
                or args.profile_scrape or args.profile_experiences or args.catchup_cards
                or args.profile_audit_fields
                or args.group_composer or args.group_membership is not None
                or args.occasion_composer is not None
                or args.group_feed_composer is not None
                or args.home_feed_composer
                or args.company_invite or args.permalink_comment or args.newsletter_url
                or args.newsletter_edition)


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.surfaces:
        print(json.dumps({"surfaces": list(SURFACES), "sweep": list(SWEEP_ORDER)}, indent=2))
        return 0

    if args.clean_jar:
        # Alone on purpose: every other probe signs in through `get_current_profile`, which loads
        # the WHOLE stored jar and persists cookies back — the opposite of what this one measures.
        if _probe_requested(args) or args.sweep:
            parser.error("--clean-jar runs alone: it opens a bare browser and loads no stored "
                         "session, so it cannot share a run with any other probe")
    elif not (_probe_requested(args) or args.sweep):
        parser.error("nothing to probe — pass --sweep, --surfaces, --clean-jar, --post-url, "
                     "--comment-outcome-url, --commenter-read, "
                     "--dm-thread-url, --article-editor-url, --feed-sort, "
                     "--profile-views, --profile-scrape, --profile-experiences, "
                     "--profile-audit-fields, --connect-dialog, --catchup-cards, "
                     "--group-composer, --group-membership, --group-feed-composer, "
                     "--company-invite, --reaction-probe, --home-feed-composer, "
                     "--roster-follow, "
                     "--roster-connect, --appreciation-sources, --sent-invites, "
                     "--permalink-comment, --newsletter-url, --newsletter-edition and/or "
                     "--probe-composer")

    # Decided BEFORE Chrome opens, the same rule `plan_daily_invites` follows — a refusal that has
    # already spent a session is not a refusal.
    # No override flag exists, deliberately. An agent's permission profile is not a sandbox, so
    # a hatch guarded only by "an agent must never pass this" is guarded by nothing. An owner with a
    # genuinely stuck breaker clears the breaker itself — the state this reads — rather than
    # teaching the probe to ignore it.
    breaker = breaker_reading()
    if args.clean_jar:
        breaker = redact_breaker_reading(breaker)
    refusal = breaker_refusal(breaker)
    if refusal:
        return emit_refusal(args.user_id, refusal, breaker, guard_ledger())

    if args.clean_jar:
        return run_clean_jar(args.user_id, args.require_debug_node, breaker)

    from cqc_lem.utilities.linkedin.session import get_current_profile
    from cqc_lem.utilities.selenium_util import quit_gracefully

    # #1778: any group surface (or a sweep, which walks them too) needs images on, the same way a
    # messaging-surface run does — otherwise the session reproduces the empty-<main> misread rather
    # than grounding the surface. #1979 widens this to a roster target's `/recent-activity/*` page
    # (the follow/connect-state readings): live-confirmed 2026-09-07 to be fastboot the same way —
    # without this, `<main>` never mounts and the follow control read is a false `unknown`, not a
    # true miss.
    # #2068 adds the company admin dashboard the invite panel lives on: a standalone
    # `--company-invite` run came back with an EMPTY `page_text` where the (always-images) sweep
    # read 1,200 chars of it — the same empty-render misread, and it grades the surface `unknown`
    # without ever reaching the panel.
    # #2094 adds the article editor, which is what the newsletter publish session now opens: read
    # images-blocked, `/article/new/` rendered ZERO buttons and graded every editor route MISSING
    # (live 2026-09-25) — the same unmounted page, never selector rot.
    needs_images = bool(args.group_composer or args.group_membership is not None
                        or args.group_feed_composer is not None or args.home_feed_composer
                        or args.sweep
                        or args.roster_follow or args.roster_connect or args.company_invite
                        or args.article_editor_url)
    try:
        driver, profile, session_reading = open_probe_session(
            get_current_profile, args.user_id, require_debug_node=args.require_debug_node,
            needs_images=needs_images)
    except ProbeRefused as refused:
        return emit_refusal(args.user_id, refused.refusal, breaker, guard_ledger())

    # Armed HERE, not earlier, and this is the one seam worth stating plainly: signing in is the
    # only thing in this process that legitimately types — the stored credentials, and the emailed
    # PIN when LinkedIn challenges. That is production's shared login path (`login_to_linkedin`),
    # it is identical for every Celery task, and it publishes nothing. From this line to the end of
    # the run — i.e. for every probe — nothing can type a printable character or press a control
    # whose label commits something.
    install_read_only_guard()

    report = {"user_id": args.user_id, "probe_script": probe_script_reading(),
              "session": session_reading}
    try:
        if args.sweep:
            # The sweep IS the report: it replaces the per-probe keys wholesale, so the weekly
            # cron's JSON has exactly one shape for the issue filer to plan from.
            report = run_sweep(driver, args.user_id, profile_url=args.sweep_profile_url)
        if args.post_url:
            report["document_render"] = probe_document_render(driver, args.post_url)
            report["post_stats"] = probe_post_stats(driver, args.post_url)
        if args.comment_outcome_url:
            # `run_automation._profile_slug` was deleted in #1154 as a byte-identical copy of
            # the one below; this import raised ImportError on every real run until then.
            from cqc_lem.utilities.lead_scoring import profile_slug
            # The reader compares slugs EXACTLY, so accept either form here: a full profile URL or
            # a bare slug typed on the command line.
            raw = args.our_slug or str(getattr(profile, "profile_url", "") or "")
            slug = profile_slug(raw) or raw.strip().strip("/").lower()
            report["comment_outcome"] = probe_comment_outcome(driver, args.comment_outcome_url,
                                                              slug, args.comment_text)
        if args.commenter_read is not None:
            report["commenter_read"] = probe_commenter_read(
                driver, [args.commenter_read] if args.commenter_read
                else _recent_own_post_urls(args.user_id),
                our_slug=_own_slug(args.our_slug
                                   or str(getattr(profile, "profile_url", "") or "")))
        if args.dm_thread_url:
            from cqc_lem.utilities.linkedin.message_thread import resolve_self_name
            report["message_thread"] = probe_message_thread(
                driver, args.dm_thread_url, args.dm_thread_name,
                self_name=resolve_self_name(args.user_id, profile))
        if args.feed_sort:
            report["feed_sort"] = probe_feed_sort(driver)
        if args.profile_views:
            report["profile_views"] = probe_profile_viewers(driver)
        if args.roster_follow:
            report["roster_follow"] = probe_roster_follow(driver, args.roster_follow)
        if args.roster_connect:
            report["roster_connect"] = probe_roster_connect(driver, args.roster_connect)
        if args.appreciation_sources:
            report["appreciation_sources"] = probe_appreciation_sources(
                driver, args.user_id, str(getattr(profile, "profile_url", "") or ""))
        if args.sent_invites:
            report["sent_invites"] = probe_sent_invites(driver, args.sent_invite_days)
        if args.connect_dialog:
            report["connect_dialog"] = probe_connect_dialog(
                driver, args.connect_dialog, open_more_menu=args.connect_open_more_menu)
        if args.profile_scrape:
            report["profile_scrape"] = probe_profile_scrape(driver, args.profile_scrape)
        if args.profile_experiences:
            report["profile_experiences"] = probe_profile_experiences(driver,
                                                                      args.profile_experiences)
        if args.profile_audit_fields:
            report["profile_audit_fields"] = probe_profile_audit_fields(driver, args.user_id)
        if args.catchup_cards:
            report["catchup_cards"] = probe_catchup_cards(driver)
        if args.group_composer:
            report["group_composer"] = probe_group_composer(driver, args.group_composer)

        if args.occasion_composer is not None:
            report["occasion_composer"] = probe_occasion_composer(
                driver, args.occasion_composer or "project_launch")
        if args.group_membership is not None:
            report["group_membership"] = probe_group_membership(
                driver, args.user_id, group_id=args.group_membership or None)
        if args.group_feed_composer is not None:
            report["group_feed_composer"] = probe_group_feed_composer(
                driver, args.user_id, group_id=args.group_feed_composer or None,
                max_cards=args.group_feed_cards)
        if args.home_feed_composer:
            report["home_feed_composer"] = probe_home_feed_composer(driver, args.user_id)
        if args.company_invite:
            report["company_invite"] = probe_company_invite(driver, args.user_id, args.company_url)
        if args.permalink_comment:
            report["permalink_comment"] = probe_permalink_comment(driver, args.permalink_comment)
        if args.newsletter_url:
            # Repeatable, and reported as a LIST: an exemplar audit reads several newsletters in
            # one session, and collapsing them onto one key would silently keep only the last.
            report["newsletter_page"] = [probe_newsletter_page(driver, url)
                                         for url in args.newsletter_url]
        if args.newsletter_edition:
            report["newsletter_edition"] = [probe_newsletter_edition(driver, url)
                                            for url in args.newsletter_edition]
        if args.probe_composer:
            report["composer"] = probe_composer(driver)
        if args.article_editor_url:
            report["article_editor"] = probe_article_editor(driver, args.article_editor_url)
        if args.reaction_probe:
            report["feed_reactions"] = probe_feed_reactions(
                driver, max_cards=args.reaction_cards, open_menu=args.reaction_open_menu)
    finally:
        quit_gracefully(driver)

    report["breaker"] = breaker
    # `--sweep` replaces the report wholesale, so re-assert the provenance rather than trusting the
    # copy made before it ran.
    report.setdefault("probe_script", probe_script_reading())
    # Reported at the END so it covers the whole run: "nothing was refused" is a claim about what
    # happened, not about what was configured.
    report["read_only_guard"] = guard_ledger()
    print(REPORT_JSON_BEGIN)
    print(json.dumps(report, indent=2))
    print(REPORT_JSON_END)
    return 0


if __name__ == "__main__":
    sys.exit(main())
