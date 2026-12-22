"""Guard the Flower start scripts against CLI options that crash-loop the container.

flower 2.2.0 (#2227) started exiting 1 on any ``--broker-api`` whose scheme is not http(s). The
scripts passed the ``redis://`` broker URL there, so ``celery_flower`` restarted every minute on
0.181.x while every other service stayed green. ``--broker-api`` is the RabbitMQ management-API
URL and does nothing on Redis, so neither script may pass it a non-http value.
"""

import re
import shlex
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOWER_DIR = REPO_ROOT / "compose" / "local" / "celery" / "flower"
SCRIPTS = ("start", "start-no-wait")


def _celery_argv(script: str) -> list[str]:
    """Return the argv of the script's ``celery ... flower ...`` command, comments dropped."""
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    command = next(
        line for line in joined.splitlines()
        if line.lstrip().startswith("celery ") and " flower " in line
    )
    return shlex.split(command, comments=True)


@pytest.mark.parametrize("name", SCRIPTS)
class TestFlowerStartScripts:
    def test_broker_api_is_absent_or_http(self, name: str) -> None:
        argv = _celery_argv((FLOWER_DIR / name).read_text())
        for arg in argv:
            if arg.startswith("--broker-api") or arg.startswith("--broker_api"):
                value = arg.partition("=")[2]
                assert value.startswith(("http://", "https://")), arg

    def test_task_history_is_bounded_below_flowers_default(self, name: str) -> None:
        """Flower keeps 100000 task events by default, which filled a 512m container (2026-12-22).

        The cap is a ``flower`` option, so it goes after ``flower``, and its default must stay a
        number under Flower's own so an unset ``CELERY_FLOWER_MAX_TASKS`` still bounds memory.
        """
        argv = _celery_argv((FLOWER_DIR / name).read_text())
        flower_at = argv.index("flower")
        caps = [(i, arg) for i, arg in enumerate(argv) if arg.startswith("--max_tasks=")]
        assert len(caps) == 1, argv
        at, arg = caps[0]
        assert at > flower_at, argv
        match = re.fullmatch(r"--max_tasks=\$\{CELERY_FLOWER_MAX_TASKS:-(\d+)\}", arg)
        assert match, arg
        assert 0 < int(match.group(1)) < 100000, arg

    def test_broker_is_a_celery_option_before_flower(self, name: str) -> None:
        argv = _celery_argv((FLOWER_DIR / name).read_text())
        flower_at = argv.index("flower")
        broker_at = [i for i, arg in enumerate(argv) if arg.startswith("--broker=")]
        assert broker_at, argv
        assert all(i < flower_at for i in broker_at), argv
