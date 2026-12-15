"""Unit tests for per-user proxy DB helpers.

Since the per-user proxy plan (PR 1) `users.proxy_url` is sealed at rest under
`SECRET_FIELD_PROXY_URL`: every write hands MySQL an envelope, and every reader — including the two
the proxy forwarder routes from — unseals it. Legacy plaintext stays readable, even under
`ENCRYPTION_REQUIRED`, until the nightly backfill seals it.
"""

import base64
from datetime import datetime
from unittest.mock import patch

import mysql.connector
import pytest

from cqc_lem.utilities.crypto import decrypt_secret, encrypt_secret, is_encrypted

pytestmark = pytest.mark.unit

_CONN = "cqc_lem.platform.db.connection.get_db_connection"
KEY = base64.urlsafe_b64encode(b"P" * 32).decode()
URL = "http://alice:s3cret@proxy.example.net:8080"
FIELD = "users.proxy_url"


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setenv("LEM_SECRET_KEY", KEY)
    monkeypatch.setenv("LEM_SECRET_KEY_VERSION", "1")
    monkeypatch.delenv("LEM_SECRET_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("ENCRYPTION_REQUIRED", raising=False)


@pytest.fixture
def required(keyed, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_REQUIRED", "true")


def test_field_name_is_the_aad_contract():
    # Renaming it orphans every sealed row, so the literal is pinned here.
    from cqc_lem.utilities.db import SECRET_FIELD_PROXY_URL
    assert SECRET_FIELD_PROXY_URL == FIELD


class TestGetUserProxy:
    def test_returns_url_when_set(self, fake_cursor):
        conn, cursor = fake_cursor(fetch_one=("http://10.0.0.5:8080",))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_user_proxy
            assert get_user_proxy(7) == "http://10.0.0.5:8080"
        args = cursor.execute.call_args[0]
        assert "proxy_url" in args[0] and args[1] == (7,)

    def test_returns_none_when_null(self, fake_cursor):
        conn, _ = fake_cursor(fetch_one=(None,))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_user_proxy
            assert get_user_proxy(7) is None

    def test_returns_none_when_no_row(self, fake_cursor):
        conn, _ = fake_cursor(fetch_one=None)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_user_proxy
            assert get_user_proxy(99) is None

    def test_decrypts_a_sealed_url(self, keyed, fake_cursor):
        conn, _ = fake_cursor(fetch_one=(encrypt_secret(URL, 7, FIELD),))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_user_proxy
            assert get_user_proxy(7) == URL

    def test_legacy_plaintext_still_reads_under_encryption_required(self, required, fake_cursor):
        # proxy_url joined the registry after prod flipped ENCRYPTION_REQUIRED: refusing the
        # existing plaintext row would drop that user's proxy route before the backfill seals it.
        conn, _ = fake_cursor(fetch_one=(URL,))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_user_proxy
            assert get_user_proxy(7) == URL

    def test_undecryptable_url_raises_never_none_or_the_envelope(self, keyed, fake_cursor):
        # Reading a saved-but-unreadable proxy as None would let the session resolve a shared or
        # direct egress instead of the user's own: it must be a distinct, refusing answer.
        envelope = encrypt_secret(URL, 999, FIELD)
        conn, _ = fake_cursor(fetch_one=(envelope,))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import ProxyUnreadable, get_user_proxy
            with pytest.raises(ProxyUnreadable) as err:
                get_user_proxy(7)
        assert envelope not in str(err.value) and "s3cret" not in str(err.value)

    def test_missing_key_raises(self, monkeypatch, fake_cursor):
        monkeypatch.setenv("LEM_SECRET_KEY", KEY)
        monkeypatch.setenv("LEM_SECRET_KEY_VERSION", "1")
        envelope = encrypt_secret(URL, 7, FIELD)
        monkeypatch.delenv("LEM_SECRET_KEY")
        conn, _ = fake_cursor(fetch_one=(envelope,))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import ProxyUnreadable, get_user_proxy
            with pytest.raises(ProxyUnreadable):
                get_user_proxy(7)

    def test_db_error_reads_none(self, fake_cursor):
        conn, _ = fake_cursor(execute_error=mysql.connector.Error("boom"))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_user_proxy
            assert get_user_proxy(7) is None


class TestReadUserProxy:
    def _read(self, fake_cursor, **kw):
        conn, cursor = fake_cursor(**kw)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import read_user_proxy
            return read_user_proxy(7), cursor

    def test_set_carries_the_url_and_last_check(self, keyed, fake_cursor):
        when = datetime(2026, 11, 30, 12, 0, 0)
        read, cursor = self._read(fake_cursor, fetch_one={
            "proxy_url": encrypt_secret(URL, 7, FIELD), "proxy_verified_at": when,
            "proxy_last_check": "ok"})
        assert (read.state, read.url, read.verified_at, read.last_check) == ("set", URL, when, "ok")
        assert cursor.execute.call_args[0][1] == (7,)

    def test_set_carries_the_last_located_exit(self, keyed, fake_cursor):
        when = datetime(2026, 12, 1, 8, 40, 0)
        read, _ = self._read(fake_cursor, fetch_one={
            "proxy_url": encrypt_secret(URL, 7, FIELD), "proxy_geo_state": "far",
            "proxy_exit_city": "Boston", "proxy_exit_km": 1783, "proxy_geo_checked_at": when})
        assert (read.geo_state, read.exit_city, read.exit_km, read.geo_checked_at) == (
            "far", "Boston", 1783, when)
        assert read.stored.startswith("lemv1:") and "stored" not in repr(read)

    @pytest.mark.parametrize("row", [None, {"proxy_url": None}, {"proxy_url": ""}])
    def test_missing(self, fake_cursor, row):
        read, _ = self._read(fake_cursor, fetch_one=row)
        assert read.state == "missing" and read.url is None

    def test_db_error_is_unreadable_not_missing(self, fake_cursor):
        read, _ = self._read(fake_cursor, execute_error=mysql.connector.Error("boom"))
        assert read.state == "unreadable" and read.url is None

    def test_undecryptable_is_unreadable_not_missing(self, keyed, fake_cursor):
        read, _ = self._read(fake_cursor, fetch_one={"proxy_url": encrypt_secret(URL, 999, FIELD)})
        assert read.state == "unreadable" and read.url is None

    def test_legacy_plaintext_reads_as_set(self, required, fake_cursor):
        read, _ = self._read(fake_cursor, fetch_one={"proxy_url": URL})
        assert read.state == "set" and read.url == URL


class TestUpdateUserProxy:
    def test_sets_url(self, fake_cursor):
        conn, cursor = fake_cursor(rowcount=1)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import update_user_proxy
            assert update_user_proxy(7, "socks5://host:1080") is True
        conn.commit.assert_called_once()
        sql, params = cursor.execute.call_args[0]
        assert params == ("socks5://host:1080", 7)
        # A new proxy is never paused for where the old one exited.
        for column in ("proxy_geo_state", "proxy_exit_city", "proxy_exit_km", "proxy_geo_checked_at"):
            assert f"{column} = NULL" in sql

    def test_empty_string_clears_to_none(self, fake_cursor):
        conn, cursor = fake_cursor(rowcount=1)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import update_user_proxy
            update_user_proxy(7, "")
        assert cursor.execute.call_args[0][1] == (None, 7)

    def test_url_is_sealed_before_it_reaches_mysql(self, keyed, fake_cursor):
        conn, cursor = fake_cursor(rowcount=1)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import update_user_proxy
            assert update_user_proxy(7, URL) is True
        sql, params = cursor.execute.call_args[0]
        assert is_encrypted(params[0]) and "s3cret" not in str(params)
        assert decrypt_secret(params[0], 7, FIELD) == URL
        # A new proxy has never been tested, so the old verification cannot carry over.
        assert "proxy_verified_at = NULL" in sql and "proxy_last_check = NULL" in sql

    def test_longest_accepted_url_still_fits_the_column(self, keyed):
        from cqc_lem.utilities.proxy_settings import MAX_PROXY_URL_CHARS
        envelope = encrypt_secret("h" * MAX_PROXY_URL_CHARS, 2 ** 40, FIELD)
        assert len(envelope) <= 500  # users.proxy_url VARCHAR(500)

    def test_db_error_returns_false(self, fake_cursor):
        conn, _ = fake_cursor(execute_error=mysql.connector.Error("boom"))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import update_user_proxy
            assert update_user_proxy(7, URL) is False


class TestRecordProxyCheck:
    def test_pass_stamps_verified_at(self, fake_cursor):
        conn, cursor = fake_cursor(rowcount=1)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_check
            assert record_proxy_check(7, "ok", verified=True) is True
        sql, params = cursor.execute.call_args[0]
        assert "proxy_verified_at" in sql and params == ("ok", 7)

    def test_failure_keeps_the_last_verification(self, fake_cursor):
        conn, cursor = fake_cursor(rowcount=1)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_check
            record_proxy_check(7, "auth_failed", verified=False)
        sql, params = cursor.execute.call_args[0]
        assert "proxy_verified_at" not in sql and params == ("auth_failed", 7)

    def test_db_error_returns_false(self, fake_cursor):
        conn, _ = fake_cursor(execute_error=mysql.connector.Error("boom"))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_check
            assert record_proxy_check(7, "ok", verified=True) is False


class TestRecordProxyGeo:
    def _record(self, fake_cursor, stored="sealed-A", tested="sealed-A", **kw):
        conn, cursor = fake_cursor(fetch_one={"proxy_url": stored} if stored is not None else None,
                                   rowcount=1, **kw)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_geo
            written = record_proxy_geo(7, "far", "Boston", 1783, tested)
        return written, conn, cursor

    def test_stores_state_city_and_km_under_a_row_lock(self, fake_cursor):
        written, conn, cursor = self._record(fake_cursor)
        assert written is True
        conn.commit.assert_called_once()
        lock, update = cursor.execute.call_args_list
        assert "FOR UPDATE" in lock[0][0] and lock[0][1] == (7,)
        assert "proxy_geo_checked_at = UTC_TIMESTAMP()" in update[0][0]
        assert update[0][1] == ("far", "Boston", 1783, 7)

    @pytest.mark.parametrize("stored, tested", [("sealed-B", "sealed-A"), (None, "sealed-A"),
                                                ("sealed-A", None)])
    def test_a_proxy_changed_during_the_check_is_never_stamped(self, fake_cursor, stored, tested):
        written, _, cursor = self._record(fake_cursor, stored=stored, tested=tested)
        assert written is False
        assert cursor.execute.call_count == 1  # the lock read only, no UPDATE

    def test_a_long_city_is_cut_to_the_column_and_an_empty_one_is_null(self, fake_cursor):
        conn, cursor = fake_cursor(fetch_one={"proxy_url": "s"}, rowcount=1)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_geo
            record_proxy_geo(7, "near", "x" * 300, None, "s")
            assert len(cursor.execute.call_args[0][1][1]) == 100
            record_proxy_geo(7, "near", "", None, "s")
            assert cursor.execute.call_args[0][1][1] is None

    def test_db_error_returns_false(self, fake_cursor):
        conn, _ = fake_cursor(execute_error=mysql.connector.Error("boom"))
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_geo
            assert record_proxy_geo(7, "far", "Boston", 1783, "s") is False


class TestRecordProxyProbe:
    def _record(self, fake_cursor, stored="sealed-A", tested="sealed-A", **kw):
        conn, cursor = fake_cursor(fetch_one={"proxy_url": stored}, rowcount=1, **kw)
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import record_proxy_probe
            return record_proxy_probe(7, "auth_failed", tested), cursor

    def test_stores_outcome_and_time_and_never_the_geo_state(self, fake_cursor):
        written, cursor = self._record(fake_cursor)
        assert written is True
        _, update = cursor.execute.call_args_list
        assert "proxy_last_check = %s" in update[0][0]
        assert "proxy_geo_checked_at = UTC_TIMESTAMP()" in update[0][0]
        assert "proxy_geo_state" not in update[0][0]
        assert update[0][1] == ("auth_failed", 7)

    def test_a_proxy_changed_during_the_check_is_never_stamped(self, fake_cursor):
        written, cursor = self._record(fake_cursor, stored="sealed-B")
        assert written is False
        assert cursor.execute.call_count == 1

    def test_db_error_returns_false(self, fake_cursor):
        written, _ = self._record(fake_cursor, execute_error=mysql.connector.Error("boom"))
        assert written is False


class TestProxyConfigReadersDecrypt:
    """The forwarder's route table and the cost accrual read through these two."""

    def _rows(self):
        return [{"id": 7, "proxy_url": encrypt_secret(URL, 7, FIELD), "country": "US"},
                {"id": 8, "proxy_url": "http://legacy.example.net:3128", "country": "GB"},
                {"id": 9, "proxy_url": encrypt_secret(URL, 999, FIELD), "country": None},
                {"id": 10, "proxy_url": None, "country": "US"}]

    def _expected(self):
        # Only user 9 HAS a proxy that will not decrypt; user 10 simply has none.
        return [{"user_id": 7, "proxy_url": URL, "country": "US", "proxy_unreadable": False},
                {"user_id": 8, "proxy_url": "http://legacy.example.net:3128", "country": "GB",
                 "proxy_unreadable": False},
                {"user_id": 9, "proxy_url": None, "country": None, "proxy_unreadable": True},
                {"user_id": 10, "proxy_url": None, "country": "US", "proxy_unreadable": False}]

    def test_users_proxy_config(self, required, fake_cursor):
        conn, _ = fake_cursor(fetch_all=self._rows())
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_users_proxy_config
            assert get_users_proxy_config([7, 8, 9, 10]) == self._expected()

    def test_all_users_proxy_config(self, required, fake_cursor):
        conn, _ = fake_cursor(fetch_all=self._rows())
        with patch(_CONN, return_value=conn):
            from cqc_lem.utilities.db import get_all_users_proxy_config
            assert get_all_users_proxy_config() == self._expected()
