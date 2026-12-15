"""One Selenium session per LinkedIn account at a time (#3007)."""

from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.utilities import selenium_util
from cqc_lem.utilities.engagement_window import SessionDeferred
from cqc_lem.utilities.linkedin import rate_limit


class FakeRedis:
    """Minimal SET NX / GET / DELETE store."""

    def __init__(self):
        self.data = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value.encode()
        return True

    def get(self, key):
        return self.data.get(key)

    def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def redis_store():
    store = FakeRedis()
    with patch.object(rate_limit, "_redis_client", return_value=store):
        yield store


def _pair(user_id=1, driver=None):
    driver = driver or MagicMock()
    driver.window_handles = ["h"]
    with patch.object(selenium_util, "get_docker_driver", return_value=driver), \
            patch.object(selenium_util, "get_driver_wait", return_value=MagicMock(
                until=lambda f: f(driver))):
        return selenium_util.get_driver_wait_pair(session_name="t", user_id=user_id)


def test_second_session_same_user_defers(redis_store):
    _pair(user_id=1)
    with pytest.raises(SessionDeferred) as exc:
        _pair(user_id=1)
    assert exc.value.reason == "account_session_busy"
    assert exc.value.user_id == 1


def test_different_users_run_in_parallel(redis_store):
    _pair(user_id=1)
    _pair(user_id=2)
    assert len(redis_store.data) == 2


def test_quit_releases_lock(redis_store):
    driver, _ = _pair(user_id=1)
    assert redis_store.data
    selenium_util.quit_gracefully(driver)
    assert not redis_store.data
    _pair(user_id=1)  # free again


def test_quit_that_raises_still_releases(redis_store):
    inner = MagicMock()
    inner.quit.side_effect = RuntimeError("boom")
    driver, _ = _pair(user_id=1, driver=inner)
    with pytest.raises(RuntimeError):
        driver.quit()
    assert not redis_store.data


def test_driver_creation_failure_releases_lock(redis_store):
    with patch.object(selenium_util, "get_docker_driver", side_effect=ValueError("x")):
        with pytest.raises(ValueError):
            selenium_util.get_driver_wait_pair(session_name="t", user_id=1)
    assert not redis_store.data


def test_deferral_from_driver_releases_lock(redis_store):
    with patch.object(selenium_util, "get_docker_driver", side_effect=KeyboardInterrupt()):
        with pytest.raises(KeyboardInterrupt):
            selenium_util.get_driver_wait_pair(session_name="t", user_id=1)
    assert not redis_store.data


def test_ttl_expiry_frees_a_dead_workers_lock(redis_store):
    _pair(user_id=1)
    redis_store.data.clear()  # what Redis does when the TTL lapses
    _pair(user_id=1)


def test_lock_ttl_is_passed():
    with patch.object(rate_limit, "acquire_run_lock", return_value="tok") as acquire:
        lock = selenium_util._take_account_session_lock(7, "t")
    assert lock == ("account-session:7", "tok")
    assert acquire.call_args.kwargs["ttl_seconds"] == selenium_util.ACCOUNT_SESSION_LOCK_TTL_SECONDS


def test_redis_down_fails_open():
    with patch.object(rate_limit, "_redis_client", return_value=None):
        _pair(user_id=1)
        _pair(user_id=1)  # no lock, no deferral


def test_redis_error_fails_open():
    broken = MagicMock()
    broken.set.side_effect = ConnectionError("down")
    with patch.object(rate_limit, "_redis_client", return_value=broken):
        _pair(user_id=1)
        _pair(user_id=1)


def test_no_user_id_takes_no_lock(redis_store):
    _pair(user_id=None)
    _pair(user_id=None)
    assert not redis_store.data


def test_release_swallows_errors():
    with patch.object(rate_limit, "release_run_lock", side_effect=RuntimeError("x")):
        selenium_util._release_account_session_lock(("n", "t"))
    selenium_util._release_account_session_lock(None)
