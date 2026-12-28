"""Additive fallback locators for the two LinkedIn send paths that broke in December 2026.

Invite: `_submit_connect_invite` found no Send control on an OPEN Connect dialog (aria-label XPaths
plus an exact-label shadow scan all missed). DM: `_DM_COMPOSER_XPATH` (class-name based) timed out on
an addressed composer. The fix only ADDS rungs after the existing ones, so these tests pin both
halves: the new DOM shapes resolve, and the old shapes still answer first, untouched.

The locators are unverified against the live DOM (the stored `li_at` was rejected, so no probe could
run); these tests grade the chain's logic against stub elements, not LinkedIn.
"""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common import (
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)

pytestmark = pytest.mark.unit

_INV = "cqc_lem.app.engagement.invites"
_OUT = "cqc_lem.app.engagement.outreach"


def _control(label: str, displayed: bool = True) -> MagicMock:
    control = MagicMock()
    control.get_attribute.side_effect = lambda name: label if name == "aria-label" else None
    control.text = label
    control.is_displayed.return_value = displayed
    return control


def _miss(*_a, **_k):
    raise Exception("no element")


class TestInviteSendFallbackXPath:
    def test_a_role_button_labelled_send_is_clicked_when_every_old_rung_misses(self):
        from cqc_lem.app.engagement import invites as inv
        send = _control("Send")
        driver = MagicMock()
        driver.find_elements.side_effect = lambda by, xpath: [send] if "(.)='Send'" in xpath else []
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", return_value=[]), \
             patch(f"{_INV}.log_warning") as warn:
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is True
        send.click.assert_called_once()
        warn.assert_not_called()

    def test_send_now_is_reached_by_whole_text(self):
        from cqc_lem.app.engagement import invites as inv
        send_now = _control("Send now")
        driver = MagicMock()
        driver.find_elements.side_effect = lambda by, xpath: [send_now] if "'Send now'" in xpath else []
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", return_value=[]):
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=False) is True
        send_now.click.assert_called_once()

    def test_a_hidden_candidate_is_skipped_and_the_next_is_pressed(self):
        from cqc_lem.app.engagement import invites as inv
        hidden, shown = _control("Send", displayed=False), _control("Send")
        driver = MagicMock()
        driver.find_elements.side_effect = lambda by, xpath: [hidden, shown] if "'Send'" in xpath else []
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", return_value=[]):
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is True
        hidden.click.assert_not_called()
        shown.click.assert_called_once()

    def test_a_shadow_mounted_plain_send_is_pressed_inside_the_dialog_only(self):
        from cqc_lem.app.engagement import invites as inv
        container, send = MagicMock(), _control("Send")

        def deep(driver, css, **kwargs):
            if kwargs.get("root") is container:
                return [_control("Dismiss"), send]
            return [container] if "dialog" in css else []

        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", side_effect=deep):
            assert inv._submit_connect_invite(MagicMock(find_elements=MagicMock(return_value=[])),
                                              MagicMock(), 1, with_note=True) is True
        send.click.assert_called_once()

    def test_a_bare_send_outside_the_dialog_is_never_pressed(self):
        # The #1012 rule: a feed card's "Send" lives outside the dialog, so a document-wide hit
        # must not answer.
        from cqc_lem.app.engagement import invites as inv
        stray = _control("Send")

        def deep(driver, css, **kwargs):
            return [stray] if kwargs.get("root") is None and "dialog" not in css else []

        driver = MagicMock()
        driver.find_elements.return_value = []
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", side_effect=deep), \
             patch(f"{_INV}.log_warning") as warn:
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is False
        stray.click.assert_not_called()
        warn.assert_called_once()

    def test_a_control_naming_another_action_is_never_pressed(self):
        from cqc_lem.app.engagement import invites as inv
        driver = MagicMock()
        driver.find_elements.return_value = []
        container = MagicMock()
        decoys = [_control("Send message to Jane"), _control("Dismiss"), _control("Sending...")]

        def deep(drv, css, **kwargs):
            return decoys if kwargs.get("root") is container else ([container] if "dialog" in css else [])

        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", side_effect=deep), \
             patch(f"{_INV}.log_warning"):
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is False
        for decoy in decoys:
            decoy.click.assert_not_called()

    def test_every_rung_is_scoped_to_the_open_dialog(self):
        from cqc_lem.app.engagement import invites as inv
        for label in ("Send", "Send now", "Send invitation", "Send without a note"):
            xpath = inv._send_fallback_xpath(label)
            assert xpath.startswith("//*[(@role='dialog'")
            # Scoped to the INVITE dialog, not any open dialog (#1012).
            assert "contains(normalize-space(.),'invitation')" in xpath
            assert ".//textarea" in xpath
            assert f"normalize-space(.)='{label}'" in xpath

    def test_only_the_long_labels_allow_an_aria_prefix(self):
        from cqc_lem.app.engagement import invites as inv
        assert "starts-with" in inv._send_fallback_xpath("Send invitation")
        assert "starts-with" not in inv._send_fallback_xpath("Send")
        assert "starts-with" not in inv._send_fallback_xpath("Send now")

    def test_label_preference_follows_whether_a_note_was_attached(self):
        from cqc_lem.app.engagement import invites as inv
        assert inv._send_fallback_labels(True)[0] == "Send invitation"
        assert inv._send_fallback_labels(False)[0] == "Send without a note"
        assert set(inv._send_fallback_labels(True)) == set(inv._send_fallback_labels(False))

    def test_a_find_error_on_one_label_does_not_stop_the_chain(self):
        from cqc_lem.app.engagement import invites as inv
        send = _control("Send now")

        def find(by, xpath):
            if "'Send invitation'" in xpath:
                raise WebDriverException("renderer hiccup")
            return [send] if "'Send now'" in xpath else []

        driver = MagicMock()
        driver.find_elements.side_effect = find
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", return_value=[]):
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is True

    def test_a_stale_shadow_send_is_retried_once(self):
        from cqc_lem.app.engagement import invites as inv
        container = MagicMock()
        send = _control("Send")
        send.click.side_effect = [StaleElementReferenceException("stale"), None]
        driver = MagicMock()
        driver.find_elements.return_value = []

        def deep(drv, css, **kwargs):
            return [send] if kwargs.get("root") is container else ([container] if "dialog" in css else [])

        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", side_effect=deep):
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is True
        assert send.click.call_count == 2

    def test_a_non_stale_shadow_click_error_stops_that_rung_and_warns(self):
        from cqc_lem.app.engagement import invites as inv
        container = MagicMock()
        send = _control("Send")
        send.click.side_effect = WebDriverException("element click intercepted")
        driver = MagicMock()
        driver.find_elements.return_value = []

        def deep(drv, css, **kwargs):
            return [send] if kwargs.get("root") is container else ([container] if "dialog" in css else [])

        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", side_effect=deep), \
             patch(f"{_INV}.log_warning") as warn:
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is False
        send.click.assert_called_once()
        warn.assert_called_once()

    def test_an_unclickable_candidate_falls_through_to_the_miss_warning(self):
        from cqc_lem.app.engagement import invites as inv
        blocked = _control("Send")
        blocked.click.side_effect = WebDriverException("element click intercepted")
        driver = MagicMock()
        driver.find_elements.side_effect = lambda by, xpath: [blocked] if "'Send'" in xpath else []
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", return_value=[]), \
             patch(f"{_INV}.log_warning") as warn:
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is False
        warn.assert_called_once()
        assert isinstance(warn.call_args.kwargs["exc"], WebDriverException)

    def test_the_miss_warning_carries_the_dialog_labels_as_context_not_message(self):
        from cqc_lem.app.engagement import invites as inv
        container = MagicMock()
        decoys = [_control("Dismiss"), _control("Add a note")]
        driver = MagicMock()
        driver.find_elements.return_value = []

        def deep(drv, css, **kwargs):
            return decoys if kwargs.get("root") is container else ([container] if "dialog" in css else [])

        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", side_effect=deep), \
             patch(f"{_INV}.log_warning") as warn:
            inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True)
        assert warn.call_args.args[0].startswith("Failed to send the connection request")
        assert warn.call_args.kwargs["dialog_controls"] == ["dismiss", "add a note"]

    def test_a_members_name_never_reaches_the_dialog_labels_in_the_log(self):
        from cqc_lem.app.engagement import invites as inv
        with patch(f"{_INV}._dialog_control_candidates",
                   return_value=[_control("Send invitation to Jane Q. Public"),
                                 _control("Invite Jane for coffee"), _control("Dismiss")]):
            labels = inv._dialog_control_labels(MagicMock())
        assert labels == ["send invitation to …", "invite jane for …", "dismiss"]

    def test_the_label_dump_never_raises(self):
        from cqc_lem.app.engagement import invites as inv
        with patch(f"{_INV}._dialog_control_candidates", side_effect=RuntimeError("boom")):
            assert inv._dialog_control_labels(MagicMock()) == []


class TestInviteOldShapesStillFirst:
    def test_the_original_aria_label_xpath_wins_and_no_fallback_runs(self):
        from cqc_lem.app.engagement import invites as inv
        driver = MagicMock()
        with patch(f"{_INV}.click_element_wait_retry", return_value=MagicMock()) as click, \
             patch(f"{_INV}._click_send_fallback") as fallback:
            assert inv._submit_connect_invite(driver, MagicMock(), 1, with_note=True) is True
        assert click.call_args.args[2] == '//button[contains(@aria-label,"Send invitation")]'
        fallback.assert_not_called()

    def test_the_existing_shadow_scan_still_beats_the_new_rungs(self):
        from cqc_lem.app.engagement import invites as inv
        send = _control("Send without a note")
        with patch(f"{_INV}.click_element_wait_retry", side_effect=_miss), \
             patch(f"{_INV}.find_deep_elements", return_value=[send]), \
             patch(f"{_INV}._click_send_fallback") as fallback:
            assert inv._submit_connect_invite(MagicMock(), MagicMock(), 1, with_note=False) is True
        send.click.assert_called_once()
        fallback.assert_not_called()


class TestDmComposerFallback:
    @staticmethod
    def _editor(**attrs) -> MagicMock:
        editor = MagicMock()
        editor.get_attribute.side_effect = lambda name: attrs.get(name)
        return editor

    def test_the_class_name_xpath_still_answers_first(self):
        from cqc_lem.app.engagement import outreach as out
        box = MagicMock()
        with patch(f"{_OUT}.get_element_wait_retry", return_value=box), \
             patch(f"{_OUT}.find_deep_elements") as deep:
            assert out._find_dm_composer(MagicMock(), MagicMock()) is box
        deep.assert_not_called()

    def test_a_labelled_textbox_is_found_when_the_class_xpath_times_out(self):
        from cqc_lem.app.engagement import outreach as out
        search = self._editor(**{"aria-label": "Search messages"})
        editor = self._editor(**{"aria-label": "Write a message…", "role": "textbox"})
        with patch(f"{_OUT}.get_element_wait_retry", side_effect=TimeoutException("Finding Message Box")), \
             patch(f"{_OUT}.find_deep_elements", return_value=[search, editor]):
            assert out._find_dm_composer(MagicMock(), MagicMock()) is editor

    def test_a_placeholder_only_editor_is_found(self):
        from cqc_lem.app.engagement import outreach as out
        editor = self._editor(**{"data-placeholder": "Write a message"})
        with patch(f"{_OUT}.get_element_wait_retry", return_value=None), \
             patch(f"{_OUT}.find_deep_elements", return_value=[editor]):
            assert out._find_dm_composer(MagicMock(), MagicMock()) is editor

    def test_the_messaging_search_box_is_never_typed_into(self):
        from cqc_lem.app.engagement import outreach as out
        search = self._editor(**{"aria-label": "Search messages", "placeholder": "Search messages"})
        unlabeled = self._editor()
        with patch(f"{_OUT}.get_element_wait_retry", return_value=None), \
             patch(f"{_OUT}.find_deep_elements", return_value=[search, unlabeled]):
            assert out._find_dm_composer(MagicMock(), MagicMock()) is None

    def test_a_fallback_hit_is_logged_at_info_so_prod_can_see_it(self):
        from cqc_lem.app.engagement import outreach as out
        editor = self._editor(**{"aria-label": "Write a message"})
        with patch(f"{_OUT}.get_element_wait_retry", return_value=None), \
             patch(f"{_OUT}.find_deep_elements", return_value=[editor]), \
             patch(f"{_OUT}.log_info") as info:
            out._find_dm_composer(MagicMock(), MagicMock())
        assert "role/label fallback" in info.call_args.args[0]

    def test_two_message_editors_are_never_guessed_between(self):
        # A docked overlay bubble for ANOTHER thread beside the addressed composer: typing into the
        # wrong one is a message to a stranger, so the fallback answers nothing (#1012).
        from cqc_lem.app.engagement import outreach as out
        mine = self._editor(**{"aria-label": "Write a message"})
        other = self._editor(**{"aria-label": "Write a message…"})
        with patch(f"{_OUT}.get_element_wait_retry", return_value=None), \
             patch(f"{_OUT}.find_deep_elements", return_value=[other, mine]), \
             patch(f"{_OUT}.log_info") as info:
            assert out._find_dm_composer(MagicMock(), MagicMock()) is None
        assert "2 message editors" in info.call_args.args[0]

    def test_two_editors_after_a_timeout_still_raise_the_original_timeout(self):
        from cqc_lem.app.engagement import outreach as out
        original = TimeoutException("Finding Message Box")
        both = [self._editor(**{"aria-label": "Write a message"}) for _ in range(2)]
        with patch(f"{_OUT}.get_element_wait_retry", side_effect=original), \
             patch(f"{_OUT}.find_deep_elements", return_value=both):
            with pytest.raises(TimeoutException):
                out._find_dm_composer(MagicMock(), MagicMock())

    def test_the_original_timeout_propagates_when_every_rung_misses(self):
        from cqc_lem.app.engagement import outreach as out
        original = TimeoutException("Finding Message Box")
        with patch(f"{_OUT}.get_element_wait_retry", side_effect=original), \
             patch(f"{_OUT}.find_deep_elements", return_value=[]):
            with pytest.raises(TimeoutException) as raised:
                out._find_dm_composer(MagicMock(), MagicMock())
        assert raised.value is original

    def test_an_unreadable_candidate_is_skipped_not_raised(self):
        from cqc_lem.app.engagement import outreach as out
        broken = MagicMock()
        broken.get_attribute.side_effect = WebDriverException("detached")
        good = self._editor(**{"aria-label": "Write a message"})
        with patch(f"{_OUT}.get_element_wait_retry", return_value=None), \
             patch(f"{_OUT}.find_deep_elements", return_value=[broken, good]):
            assert out._find_dm_composer(MagicMock(), MagicMock()) is good

    def test_typing_goes_into_the_fallback_editor_and_still_clears_first(self):
        from cqc_lem.app.engagement import outreach as out
        editor = self._editor(**{"aria-label": "Write a message"})
        with patch(f"{_OUT}.get_element_wait_retry", side_effect=TimeoutException("x")), \
             patch(f"{_OUT}.find_deep_elements", return_value=[editor]), \
             patch(f"{_OUT}.simulate_typing") as typed, \
             patch(f"{_OUT}.time.sleep"):
            out._type_dm_into_composer(MagicMock(), MagicMock(), "Congrats Jane!")
        assert editor.send_keys.call_count == 2  # select-all then delete, before any typing
        assert typed.call_args[0][1] is editor
