"""The weekly nudge for accounts whose browser lanes are blocked for want of a proxy (per-user proxy PR 4).

Three layers: the email body (provider + Settings links, never a credential), the notifier's
throttle and suggest-only skip, and the daily beat that decides who is blocked.
"""

from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.utilities.db import PROXY_STATE_MISSING, PROXY_STATE_UNREADABLE, ProxyRead

pytestmark = pytest.mark.unit

_NOTIFY = "cqc_lem.utilities.notifications"
_EMAIL = "cqc_lem.utilities.email"
_REDIS = "cqc_lem.utilities.linkedin.rate_limit.shared_redis_client"
_READER = "cqc_lem.utilities.proxy.read_user_proxy"


def _released(client: MagicMock) -> bool:
    """The weekly throttle claim was given back (`missing` also clears the unreadable marker)."""
    return [c.args for c in client.delete.call_args_list].count(("lem:proxy_required_email:7",)) == 1


class TestProxyRequiredEmail:
    def _send(self, **kwargs: object) -> tuple[str, str]:
        from cqc_lem.utilities.email import send_proxy_required_email
        with patch(f"{_EMAIL}._dispatch_email", return_value=True) as dispatch:
            assert send_proxy_required_email("u@e.com", "https://bestproxy.com/", "BestProxy",
                                             **kwargs) is True
        args = dispatch.call_args[0]
        return args[1], args[2]

    def test_links_the_provider_and_the_settings_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LEM_APP_URL", "https://app.example.test/")
        subject, html = self._send()
        assert "add your proxy" in subject
        assert 'href="https://bestproxy.com/"' in html
        assert ">BestProxy</a>" in html
        assert 'href="https://app.example.test/account?section=setup"' in html
        assert "static residential" in html

    def test_an_unreadable_proxy_asks_for_it_again_rather_than_a_purchase(self) -> None:
        subject, html = self._send(unreadable=True)
        assert "save your proxy again" in subject
        assert "could not be read" in html

    def test_provider_values_are_escaped(self) -> None:
        from cqc_lem.utilities.email import send_proxy_required_email
        with patch(f"{_EMAIL}._dispatch_email", return_value=True) as dispatch:
            send_proxy_required_email("u@e.com", 'https://x.test/?a="b"', "<b>Evil</b>",
                                      settings_url="https://s.test/")
        html = dispatch.call_args[0][2]
        assert "<b>Evil</b>" not in html
        assert "&lt;b&gt;Evil&lt;/b&gt;" in html
        assert '"b"' not in html


class TestNotifyProxyRequired:
    def _notify(self, state: str = "missing", *, allowed: bool = True, email: str | None = "u@e.com",
                sent: bool = True, client: object = None) -> tuple[bool, MagicMock]:
        from cqc_lem.utilities.notifications import notify_proxy_required
        with patch(f"{_NOTIFY}.credential_collection_allowed", return_value=allowed), \
             patch(f"{_NOTIFY}.get_user_email", return_value=email), \
             patch(_REDIS, return_value=client), \
             patch(f"{_EMAIL}.send_proxy_required_email", return_value=sent) as send:
            result = notify_proxy_required(7, state)
        return result, send

    def test_sends_with_the_configured_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PROXY_SIGNUP_URL", "https://provider.test/signup")
        monkeypatch.setenv("PROXY_PROVIDER_NAME", "ProviderCo")
        client = MagicMock()
        client.set.return_value = True
        result, send = self._notify(client=client)
        assert result is True
        send.assert_called_once_with("u@e.com", "https://provider.test/signup", "ProviderCo",
                                     unreadable=False)
        assert client.set.call_args.kwargs == {"nx": True, "ex": 7 * 86400}
        # A definite `missing` forgets any earlier `unreadable` sighting; the claim is kept.
        client.delete.assert_called_once_with("lem:proxy_unreadable_first_seen:7")

    def _unreadable_client(self, first_seen_ago_s: int) -> MagicMock:
        import time
        client = MagicMock()
        client.set.return_value = True
        client.get.return_value = str(int(time.time()) - first_seen_ago_s).encode()
        return client

    def test_a_persisting_unreadable_state_reaches_the_email(self) -> None:
        client = self._unreadable_client(21 * 3600)
        result, send = self._notify("unreadable", client=client)
        assert result is True
        assert send.call_args.kwargs["unreadable"] is True
        marker = client.set.call_args_list[0]
        assert marker.args[0] == "lem:proxy_unreadable_first_seen:7"
        assert marker.kwargs["nx"] is True

    def test_a_first_unreadable_sighting_is_not_emailed(self) -> None:
        # One read cannot tell a DB blip from a proxy that will not decrypt: wait a pass.
        client = self._unreadable_client(0)
        result, send = self._notify("unreadable", client=client)
        assert result is False
        send.assert_not_called()
        assert [c.args[0] for c in client.set.call_args_list] == ["lem:proxy_unreadable_first_seen:7"]

    def test_unreadable_without_redis_is_not_emailed(self) -> None:
        result, send = self._notify("unreadable", client=None)
        assert result is False
        send.assert_not_called()

    def test_unreadable_with_a_redis_fault_is_not_emailed(self) -> None:
        from cqc_lem.utilities.notifications import notify_proxy_required
        with patch(f"{_NOTIFY}.credential_collection_allowed", return_value=True), \
             patch(_REDIS, side_effect=RuntimeError("redis down")), \
             patch(f"{_EMAIL}.send_proxy_required_email", return_value=True) as send:
            assert notify_proxy_required(7, "unreadable") is False
        send.assert_not_called()

    def test_a_lapsed_marker_is_not_emailed(self) -> None:
        client = self._unreadable_client(0)
        client.get.return_value = None
        result, send = self._notify("unreadable", client=client)
        assert result is False
        send.assert_not_called()

    def test_clearing_the_marker_tolerates_a_redis_fault(self) -> None:
        from cqc_lem.utilities.notifications import clear_proxy_unreadable_marker
        with patch(_REDIS, side_effect=RuntimeError("redis down")):
            clear_proxy_unreadable_marker(7)

    def test_a_suggest_only_account_is_never_emailed(self) -> None:
        client = MagicMock()
        result, send = self._notify(allowed=False, client=client)
        assert result is False
        send.assert_not_called()
        client.set.assert_not_called()

    def test_throttled_within_the_week(self) -> None:
        client = MagicMock()
        client.set.return_value = None
        result, send = self._notify(client=client)
        assert result is False
        send.assert_not_called()

    def test_a_failed_send_releases_the_claim(self) -> None:
        client = MagicMock()
        client.set.return_value = True
        result, _ = self._notify(client=client, sent=False)
        assert result is False
        assert _released(client)

    def test_no_email_address_sends_nothing_and_releases(self) -> None:
        client = MagicMock()
        client.set.return_value = True
        result, send = self._notify(client=client, email=None)
        assert result is False
        send.assert_not_called()
        assert _released(client)

    def test_a_redis_fault_fails_open(self) -> None:
        from cqc_lem.utilities.notifications import notify_proxy_required
        with patch(f"{_NOTIFY}.credential_collection_allowed", return_value=True), \
             patch(f"{_NOTIFY}.get_user_email", return_value="u@e.com"), \
             patch(_REDIS, side_effect=RuntimeError("redis down")), \
             patch(f"{_EMAIL}.send_proxy_required_email", return_value=True) as send:
            assert notify_proxy_required(7, "missing") is True
        send.assert_called_once()

    def test_a_send_exception_is_contained_and_releases(self) -> None:
        from cqc_lem.utilities.notifications import notify_proxy_required
        client = MagicMock()
        client.set.return_value = True
        client.delete.side_effect = RuntimeError("redis gone")
        with patch(f"{_NOTIFY}.credential_collection_allowed", return_value=True), \
             patch(f"{_NOTIFY}.get_user_email", return_value="u@e.com"), \
             patch(_REDIS, return_value=client), \
             patch(f"{_EMAIL}.send_proxy_required_email", side_effect=RuntimeError("smtp")):
            assert notify_proxy_required(7, "missing") is False
        assert _released(client)

    def test_throttle_zero_skips_redis(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PROXY_REQUIRED_EMAIL_THROTTLE_DAYS", "0")
        client = MagicMock()
        result, _ = self._notify(client=client)
        assert result is True
        client.set.assert_not_called()


class TestAutoNotifyMissingProxy:
    def _run(self, reads: dict[int, ProxyRead], notify_result: bool = True) -> tuple[str, MagicMock]:
        from cqc_lem.app import run_scheduler
        with patch.object(run_scheduler, "get_active_user_ids", return_value=list(reads)), \
             patch(_READER, side_effect=lambda uid: reads[uid]), \
             patch(f"{_NOTIFY}.clear_proxy_unreadable_marker"), \
             patch(f"{_NOTIFY}.notify_proxy_required", return_value=notify_result) as notify:
            result = run_scheduler.auto_notify_missing_proxy()
        return result, notify

    def _run_sequence(self, reads: list[ProxyRead]) -> tuple[MagicMock, MagicMock, MagicMock]:
        from cqc_lem.app import run_scheduler
        with patch.object(run_scheduler, "get_active_user_ids", return_value=[4]), \
             patch(_READER, side_effect=reads) as reader, \
             patch(f"{_NOTIFY}.clear_proxy_unreadable_marker") as clear, \
             patch(f"{_NOTIFY}.notify_proxy_required", return_value=True) as notify:
            run_scheduler.auto_notify_missing_proxy()
        return reader, clear, notify

    def test_unreadable_that_clears_on_a_second_read_is_not_nudged(self) -> None:
        reader, clear, notify = self._run_sequence([
            ProxyRead(state=PROXY_STATE_UNREADABLE),
            ProxyRead(state="set", url="http://user-proxy.test:3128"),
        ])
        assert reader.call_count == 2
        notify.assert_not_called()
        clear.assert_called_once_with(4)

    def test_unreadable_on_both_reads_goes_to_the_notifier(self) -> None:
        reader, clear, notify = self._run_sequence([ProxyRead(state=PROXY_STATE_UNREADABLE)] * 2)
        assert reader.call_count == 2
        notify.assert_called_once_with(4, "unreadable")
        clear.assert_not_called()

    def test_unreadable_then_missing_is_nudged_as_missing(self) -> None:
        _, _, notify = self._run_sequence([ProxyRead(state=PROXY_STATE_UNREADABLE),
                                           ProxyRead(state=PROXY_STATE_MISSING)])
        notify.assert_called_once_with(4, "missing")

    def test_a_ready_account_is_read_once_and_forgets_any_sighting(self) -> None:
        reader, clear, notify = self._run_sequence([ProxyRead(state="set", url="http://p.test:1")])
        assert reader.call_count == 1
        clear.assert_called_once_with(4)
        notify.assert_not_called()

    def test_only_blocked_accounts_are_nudged(self) -> None:
        reads = {
            1: ProxyRead(state="set", url="http://user-proxy.test:3128"),
            2: ProxyRead(state=PROXY_STATE_MISSING),
            3: ProxyRead(state=PROXY_STATE_UNREADABLE),
        }
        result, notify = self._run(reads)
        assert [c.args for c in notify.call_args_list] == [(2, "missing"), (3, "unreadable")]
        assert result == "Notified 2 of 3 active user(s) missing a usable proxy"

    def test_a_throttled_send_is_not_counted(self) -> None:
        result, notify = self._run({5: ProxyRead(state=PROXY_STATE_MISSING)}, notify_result=False)
        notify.assert_called_once_with(5, "missing")
        assert result.startswith("Notified 0 of 1")

    def test_one_users_fault_does_not_stop_the_pass(self) -> None:
        from cqc_lem.app import run_scheduler
        with patch.object(run_scheduler, "get_active_user_ids", return_value=[1, 2]), \
             patch(_READER, return_value=ProxyRead(state=PROXY_STATE_MISSING)), \
             patch(f"{_NOTIFY}.notify_proxy_required",
                   side_effect=[RuntimeError("boom"), True]) as notify:
            result = run_scheduler.auto_notify_missing_proxy()
        assert notify.call_count == 2
        assert result.startswith("Notified 1 of 2")

    def test_registered_on_the_daily_beat(self) -> None:
        from cqc_lem.app.my_celery import app
        entry = app.conf.beat_schedule["notify-missing-proxy"]
        assert entry["task"] == "cqc_lem.app.run_scheduler.auto_notify_missing_proxy"
        assert entry["schedule"].hour == {9}
        assert entry["schedule"].minute == {5}
