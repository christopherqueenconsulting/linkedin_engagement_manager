"""Integration-lane isolation: one MySQL database, one Redis logical DB, and no live LLM.

The DB-touching tests in this lane key their state on a per-file email constant and clear it either
side of the test (`DELETE FROM users WHERE email=%s`, add, then delete again). That is enough while
ONE process owns the server. It stops being enough the moment `-n` is greater than 1: two workers
running two files share `users`, `logs`, `sessions` and `auth_audit_log`, so anything that counts,
sweeps, or asserts the absence of rows it did not itself write starts answering differently
depending on what the other worker happens to be doing at that instant.

**Why a whole database per worker and not a transaction per test.** A rollback fixture has to own
every statement the test causes, and nothing here routes through a single connection: `db_cursor`
checks out its own connection per call and commits explicitly, and the API tests go through a
FastAPI `TestClient` that does the same several times per request. Wrapping that in one transaction
would mean pinning the whole process to one connection and neutering `commit()` — and committing is
precisely what several of these tests exist to prove: the ON DELETE CASCADE in
`test_comment_outcomes_db`, the UNIQUE claim that makes a challenge single-use in `test_strong_auth`,
the pool's `pool_reset_session` round trip in `test_db_pooling`. A per-worker database leaves every
one of those exactly as real as it is today and puts the isolation boundary where the workers
actually collide, which is the server's row space rather than any one test's control flow.

The clone is structural, not a re-migration: `SHOW CREATE TABLE` off the migrated template preserves
the foreign keys that `CREATE TABLE ... LIKE` would silently drop, and the template's rows come
across too, so seed data a migration wrote (`early_adopter_slots`' P0/P1 cohorts) is present.

Serial runs are untouched. Without `PYTEST_XDIST_WORKER` this yields immediately and the suite talks
to the configured database exactly as it did before.

The other two things this file owns are the lane's guards, and they exist for the same reason: an
integration test that reaches real infrastructure nobody mocked does not fail, it *waits*, and a
slow test is the kind of wrong nobody reads. `_no_live_llm_calls` (issue #1188) covers the LLM,
`_no_contended_once_lock` (issue #1197) the celery-once Redis lock. The reasoning is in each
fixture's docstring.
"""

import inspect
import os
import re
import sys
from collections.abc import Iterator
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

import mysql.connector
import pytest
from celery_once.backends import redis as celery_once_redis
from openai import OpenAI

from cqc_lem.platform.db import connection as db_connection
from tests import hermetic

# Redis' default `databases` setting. A wider `-n` than this wraps back onto db 0 and shares a
# window with gw0 — the same sharing every worker has today, not a new failure mode.
_REDIS_LOGICAL_DATABASES = 16

# Database and table names are interpolated into DDL that takes no placeholders. They come from the
# environment and from information_schema, so they are ours either way — but validating them is what
# makes that true rather than assumed, and keeps the intent legible to a reader and to CodeQL.
_IDENTIFIER = re.compile(r"\A[A-Za-z0-9_]+\Z")


def _worker_id() -> Optional[str]:
    """This xdist worker's id (`gw0`, `gw1`, …), or None when pytest is running single-process."""
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    return worker if worker and worker != "master" else None


def _checked(identifier: str) -> str:
    """Returns the identifier, or raises if it is not a bare name safe to quote into DDL."""
    if not _IDENTIFIER.match(identifier):
        raise RuntimeError(f"refusing to build SQL around the identifier {identifier!r}")
    return identifier


def _server_reachable(config: dict[str, Any]) -> bool:
    """True when the configured MySQL answers. False is a box without one, not a failure."""
    try:
        connection = mysql.connector.connect(connect_timeout=5, **config)
    except Exception:  # noqa: BLE001 - unset or unreachable both mean "no server here"
        return False
    connection.close()
    return True


def _clone_database(config: dict[str, Any], template: str, target: str) -> None:
    """Rebuilds `template`'s tables and rows in a fresh `target` database.

    Raises:
        RuntimeError: the server is up but would not give us the database — almost always a test
            user without rights outside the one schema. Failing here is deliberate: quietly falling
            back to the shared database under `-n 4` is the flaky suite this fixture exists to
            prevent.
    """
    template = _checked(template)
    target = _checked(target)
    connection = mysql.connector.connect(**config)
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %s AND table_type = 'BASE TABLE'",
            (template,),
        )
        tables = [_checked(row[0]) for row in cursor.fetchall()]
        # Read every CREATE while the connection is still pointed at the template, then switch once.
        ddl = []
        for table in tables:
            cursor.execute(f"SHOW CREATE TABLE `{table}`")
            ddl.append(cursor.fetchone()[1])

        cursor.execute(f"DROP DATABASE IF EXISTS `{target}`")
        cursor.execute(f"CREATE DATABASE `{target}`")
        cursor.execute(f"USE `{target}`")
        # The CREATEs are replayed in information_schema order, which is not dependency order, and
        # the row copy would trip every foreign key it re-creates. Both are safe to defer: the
        # source rows already satisfy the constraints.
        cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
        for statement in ddl:
            cursor.execute(statement)
        for table in tables:
            cursor.execute(f"INSERT INTO `{table}` SELECT * FROM `{template}`.`{table}`")
        cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
        connection.commit()
        cursor.close()
    except mysql.connector.Error as e:
        raise RuntimeError(
            f"could not build the per-worker database `{target}`: {e}\n"
            f"Running this lane under pytest-xdist needs the test user to own its own databases:\n"
            f"    GRANT ALL PRIVILEGES ON `{template}\\_%`.* TO '<user>'@'%';"
        ) from e
    finally:
        connection.close()


def _drop_database(config: dict[str, Any], target: str) -> None:
    """Best-effort teardown. A drop that fails must never mask the test result that preceded it.

    `config` is the one captured before the fixture repointed the process, so this connects to the
    template — the one database still guaranteed to be there once the clone goes away.
    """
    try:
        connection = mysql.connector.connect(**config)
        try:
            cursor = connection.cursor()
            cursor.execute(f"DROP DATABASE IF EXISTS `{_checked(target)}`")
            cursor.close()
        finally:
            connection.close()
    except Exception:  # noqa: BLE001 - teardown of a throwaway schema; CI drops the whole server
        pass


def _redis_url_for_worker(url: str, worker: str) -> str:
    """Points a `redis://` URL at this worker's own logical database; anything else is returned as is.

    Every Redis handle this lane reaches for is patched with a fake today, so nothing currently
    depends on it. It is here because the moment one of them is not — an auth window, a pacing draw,
    a 429 breaker key — two workers on db 0 would be reading each other's counters, and that failure
    presents as a heisenbug rather than as an error.
    """
    if not url.startswith("redis"):
        return url
    digits = "".join(character for character in worker if character.isdigit())
    index = (int(digits) if digits else 0) % _REDIS_LOGICAL_DATABASES
    return urlunsplit(urlsplit(url)._replace(path=f"/{index}"))


@pytest.fixture(autouse=True)
def _no_live_llm_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Refuses, loudly, any LLM request a test in this lane did not mock (issue #1188).

    Three tests here were 281s of a 354s lane while doing no work at all: each fell through to a
    real request, and with no LiteLLM proxy on the runner every one of them paid the PRODUCTION
    connect-retry ride-out (#986, ~24s) for a response the test never asserted on. That is a
    *slow* failure, which is the kind nobody reads — the lane got faster and the tests stayed
    wrong. The fix is to make it a failure at all.

    `OpenAI.post` is the seam, not the three endpoint methods the unit lane's #480 guard patches:
    every endpoint the SDK exposes (chat, embeddings, images, speech) funnels through it, so a new
    call shape inherits the guard, and it catches the raw `openai.OpenAI()` fallback in
    `ai_helper.choose_post_reaction` as well as the shared `AttributedOpenAI` singleton. Setting it
    on the base class covers the subclass too, because `AttributedOpenAI.post` reaches it via
    `super()` — and the retry loop there passes a refusal straight through, since only a real
    `httpx.ConnectError` is retryable.

    Refusing with pytest's own `Failed` (a BaseException) rather than the `APIConnectionError` the
    unit-lane guard raises is the deliberate part, and it is what makes this LOUD rather than
    merely fast: LEM's LLM helpers are full of `except Exception` fallbacks — that is exactly how
    an unmocked call sits here for months looking like a passing test — and `Failed` is not
    catchable by any of them. Every `except BaseException` in `src/` re-raises, so there is nowhere
    for a refusal to be quietly absorbed.

    A test that CONSTRUCTS a client and never calls it is untouched — the guard is on the request,
    not the constructor. A test that wants a failing call still gets one by mocking the failure it
    means to assert on, which is a clearer test than borrowing this one.
    """
    def _refuse(self: OpenAI, *args: Any, **kwargs: Any) -> Any:
        path = args[0] if args else kwargs.get("path", "<unknown>")
        pytest.fail(
            f"An integration test made a live LLM request to {path!r}. Mock it: patch the "
            f"`client` the module under test imported (the `mock_openai_client` fixture is the "
            f"house shape), or patch the helper that wraps it. See issue #1188."
        )  # The traceback is kept: which helper reached the network is the whole question here.

    monkeypatch.setattr(OpenAI, "post", _refuse)
    yield


@pytest.fixture(autouse=True)
def _no_contended_once_lock(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Refuses, immediately, a celery-once lock this lane would otherwise BLOCK on (issue #1197).

    `QueueOnce.apply_async` takes its dedup lock on the producer side, and LEM configures that lock
    `blocking=True, blocking_timeout=30` (`my_celery.py`). A worker releasing it is what normally
    makes that harmless — but no worker runs in this lane, so an unmocked `apply_async` leaves a
    lock behind that nothing will ever clear. The next dispatch of the same task with the same
    `once['keys']` then sleeps the full thirty seconds, gets `AlreadyQueued`, and — because every
    LEM task sets `graceful: True` — is silently dropped. The test passes. It just took 30s and
    queued nothing.

    That is exactly the shape `_no_live_llm_calls` exists for one layer up: real infrastructure a
    test never mocked, which manifests as *slowness* rather than as a failure. It cost this lane 30
    of its 45 seconds, and it gets worse as the suite grows, because the collision only needs two
    tests anywhere in one worker to agree on a task and its key.

    The guard fires on the CONTENDED acquire, not on the first one. A single uncontended lock costs
    ~3ms and breaks nothing, so refusing it would be a rule people delete; blocking on a lock in a
    lane with no consumer is never anything but a bug. Asking Redis whether the key is already there
    is what makes the refusal immediate instead of arriving 30 seconds later, and it needs no
    timing threshold, so there is nothing here to go flaky on a loaded runner.

    Locally the same message covers the other way this bites — a lock LEAKED by a previous run
    survives into the next one, which silently moves any before/after measurement by 30s.
    """
    original: Callable[..., Any] = celery_once_redis.Redis.raise_or_lock

    def _guarded(self: Any, key: str, timeout: Any) -> Any:
        try:
            held = bool(self.redis.exists(key))
        except Exception:  # noqa: BLE001 - an unreachable Redis is the original call's problem
            held = False
        if held:
            pytest.fail(
                f"An integration test blocked on the celery-once lock {key!r}, which was already "
                f"held. Nothing in this lane runs the task that would release it, so this waits "
                f"the full 30s blocking_timeout and then drops the dispatch gracefully — 30 "
                f"seconds that assert nothing. Patch the dispatch the test does not care about "
                f"(`patch('<module the caller imported it into>.<task>')`). If you are running "
                f"locally, a lock leaked by an EARLIER run looks identical: flush the test Redis "
                f"and re-run. See issue #1197."
            )
        return original(self, key, timeout=timeout)

    monkeypatch.setattr(celery_once_redis.Redis, "raise_or_lock", _guarded)
    yield


@pytest.fixture(scope="session", autouse=True)
def _worker_isolated_state() -> Iterator[None]:
    """Gives this xdist worker its own database and Redis logical DB for the length of the session."""
    worker = _worker_id()
    template = db_connection.MYSQL_DATABASE
    if worker is None or not template:
        yield
        return

    config = db_connection._get_mysql_config()
    if not _server_reachable(config):
        # No migrated server on this box. Every DB-touching test already skips itself for that, and
        # a hard failure here would turn a skip into a red lane.
        yield
        return

    target = f"{template}_{worker}"
    _clone_database(config, template, target)

    patcher = pytest.MonkeyPatch()
    # `_get_mysql_config()` reads this module global, so this is the one binding that decides which
    # database the whole process talks to. The env var follows it for anything that re-reads os.environ.
    patcher.setattr(db_connection, "MYSQL_DATABASE", target)
    patcher.setenv("MYSQL_DATABASE", target)
    for variable in ("CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"):
        current = os.environ.get(variable, "")
        if current:
            patcher.setenv(variable, _redis_url_for_worker(current, worker))
    db_connection.reset_connection_pool()
    try:
        yield
    finally:
        db_connection.reset_connection_pool()
        patcher.undo()
        _drop_database(config, target)


# The resolvers that decide WHO a request acts as. A stand-in for one left behind changes the
# account every later test on the worker reads and writes, without failing anything (#2823).
_SESSION_RESOLVERS = ("get_session_user_id", "require_session_user_id")
_REAL_RESOLVERS: dict[str, Any] = {}


def _is_real_resolver(main: Any, name: str, value: Any) -> bool:
    """Tells whether `value` is the resolver `cqc_lem.api.main` itself defines as `name`.

    A plain `Mock`, a `patch(..., new=<function>)` stand-in and a `patch(..., autospec=True)` copy
    all fail it: the first is not a function, the second is defined somewhere else, and the third
    is a function that carries its mock on `.mock`.
    """
    return (inspect.isfunction(value) and not hasattr(value, "mock")
            and value.__module__ == main.__name__ and value.__qualname__ == name)


def _remember_real_resolvers(main: Any) -> None:
    """Records each resolver on `cqc_lem.api.main` the first time it is seen unpatched."""
    for name in _SESSION_RESOLVERS:
        current = getattr(main, name, None)
        if name not in _REAL_RESOLVERS and _is_real_resolver(main, name, current):
            _REAL_RESOLVERS[name] = current


def _leaked_resolvers(main: Any) -> list[str]:
    """Names the resolvers on `cqc_lem.api.main` that are not the real function right now.

    Once the real function has been seen, the check is identity, so any replacement counts. Before
    that, it falls back to `_is_real_resolver`.
    """
    leaked = []
    for name in _SESSION_RESOLVERS:
        current = getattr(main, name, None)
        real = _REAL_RESOLVERS.get(name)
        if (current is not real) if real is not None else not _is_real_resolver(main, name, current):
            leaked.append(name)
    return leaked


@pytest.fixture(autouse=True)
def _no_leaked_session_resolver() -> Iterator[None]:
    """Fails the test that leaves a session resolver on `cqc_lem.api.main` replaced (issue #2823).

    `patch` restores whatever was installed when it was ENTERED, so patching the same attribute
    from several threads at once can restore the patches out of order and leave a mock behind.
    That is how `test_early_adopter_trial` left `get_session_user_id` returning a fixed user id: the
    test passed, and every later file on that xdist worker that used a REAL session (the MCP write
    and read tests) acted as user 1-8 instead, reading `[]` and writing to the wrong account.

    Any replacement counts, not only a `Mock`: once the real function has been seen, it is compared
    by identity, so an `autospec` copy or a `new=` function is caught too. The failure lands on the
    test that leaked, not on whichever file runs next, and the real function is put back so the
    leak cannot spread (once it has been seen). `api.main` is never imported here: a test that
    never loaded it cannot have patched it.
    """
    main = sys.modules.get("cqc_lem.api.main")
    if main is not None:
        _remember_real_resolvers(main)
    yield
    main = sys.modules.get("cqc_lem.api.main")
    if main is None:
        return
    leaked = _leaked_resolvers(main)
    for name in leaked:
        if name in _REAL_RESOLVERS:
            setattr(main, name, _REAL_RESOLVERS[name])
    _remember_real_resolvers(main)
    if leaked:
        pytest.fail(f"This test left cqc_lem.api.main.{', '.join(leaked)} replaced after it "
                    f"finished. Every later test on this worker would resolve its session to the "
                    f"stand-in's user (#2823). Patch it once, on one thread, for the whole test.")


@pytest.fixture(autouse=True)
def _no_live_parallel_search() -> Iterator[None]:
    """Keep content generation integration tests from issuing live anonymous searches."""
    with hermetic.block_parallel_search():
        yield
