"""Regression tests for scripts/ops/update_health_check.sh (issue #3070).

The script runs against stubbed ``apt`` and ``apt-mark`` on a PATH that holds ONLY those stubs plus
symlinks to the few real tools it needs, so a test can never read the real host's packages. Tools
the script must never call (``sudo``, ``apt-get``, ``dpkg``, ``systemctl``, ``reboot``) are stubs
too: they only write a line to the call log, and the tests assert that log never names them.
Time is fixed with ``UPDATE_HEALTH_NOW`` and every evidence file is a path under ``tmp_path``.
"""

import os
import shutil
import subprocess
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "ops" / "update_health_check.sh"
DOC = REPO / "docs" / "vps-maintenance.md"

REAL_TOOLS = "bash cat awk sed grep stat date mktemp mv mkdir rm dirname basename id tr chmod head".split()

# Tools the script has no business calling. A call is recorded; the tests assert there are none.
FORBIDDEN = ("sudo", "apt-get", "dpkg", "dpkg-query", "systemctl", "reboot", "shutdown", "docker")

NOW = 1_800_000_000
DAY = 86400
HOUR = 3600

STUBS = {
    "apt": """
        if [ -e "$STUB_STATE/apt_fail" ]; then echo "E: boom" >&2; exit 100; fi
        if [ "$1" = "list" ]; then
          echo "WARNING: apt does not have a stable CLI interface." >&2
          echo "Listing..."
          cat "$STUB_STATE/upgradable" 2>/dev/null || true
        fi
    """,
    "apt-mark": """
        if [ "$1" = "showhold" ]; then cat "$STUB_STATE/held" 2>/dev/null || true; fi
    """,
}


def stamp(epoch: int) -> str:
    """The date field of an unattended-upgrades log line for this moment."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S,123")


class Box:
    """A hermetic sandbox: stub PATH, state dir, evidence files, call log and a runner."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.state = root / "stubstate"
        self.calls = root / "calls.log"
        self.reboot_file = root / "reboot-required"
        self.uu_log = root / "unattended-upgrades.log"
        self.periodic = root / "periodic"
        self.first_seen = root / "own-state" / "pending-first-seen"
        for d in (self.bin, self.state, self.periodic):
            d.mkdir()
        self.calls.write_text("")
        for tool in REAL_TOOLS:
            real = shutil.which(tool)
            assert real, f"test host lacks {tool}"
            (self.bin / tool).symlink_to(real)
        for name, body in STUBS.items():
            self._stub(name, body)
        for name in FORBIDDEN:
            self._stub(name, "")
        self.set_pending([])
        self.write_uu_log([(NOW - 3 * HOUR, "INFO", "All upgrades installed")])

    def _stub(self, name: str, body: str) -> None:
        path = self.bin / name
        prelude = '#!/bin/sh\necho "$(basename "$0") $*" >> "$STUB_CALLS"\n'
        path.write_text(prelude + textwrap.dedent(body) + "\nexit 0\n")
        path.chmod(0o755)

    def set_pending(self, names: list, held: list | None = None) -> None:
        (self.state / "upgradable").write_text("".join(f"{n}/stable 2.0 amd64 [upgradable from: 1.0]\n" for n in names))
        (self.state / "held").write_text("".join(f"{n}\n" for n in (held or [])))

    def write_first_seen(self, records: dict, recorded: int) -> None:
        self.first_seen.parent.mkdir(exist_ok=True)
        body = f"# lem-update-health state v1\n# recorded {recorded}\n"
        body += "".join(f"{pkg}\t{epoch}\n" for pkg, epoch in records.items())
        self.first_seen.write_text(body)

    def set_reboot(self, age_seconds: int, pkgs: str = "linux-image-virtual") -> None:
        self.reboot_file.write_text("*** System restart required ***\n")
        Path(f"{self.reboot_file}.pkgs").write_text(pkgs + "\n")
        mtime = NOW - age_seconds
        os.utime(self.reboot_file, (mtime, mtime))

    def write_uu_log(self, entries: list) -> None:
        """entries: (epoch, level, message). A message may carry extra undated lines after a newline."""
        self.uu_log.write_text("".join(f"{stamp(e)} {lvl} {msg}\n" for e, lvl, msg in entries))

    def flag(self, name: str) -> None:
        (self.state / name).write_text("")

    def env(self, extra: dict) -> dict:
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.root / "home"),
            "STUB_CALLS": str(self.calls),
            "STUB_STATE": str(self.state),
            "UPDATE_HEALTH_NOW": str(NOW),
            "REBOOT_REQUIRED_FILE": str(self.reboot_file),
            "UU_LOG": str(self.uu_log),
            "APT_PERIODIC_DIR": str(self.periodic),
            "UPDATE_HEALTH_STATE_FILE": str(self.first_seen),
        }
        env.update(extra)
        return env

    def run(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.bin / "bash"), str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=self.env(extra_env),
            timeout=60,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def calls_text(self) -> str:
        return self.calls.read_text()


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


# ---------------------------------------------------------------------------------------------
# the script itself
# ---------------------------------------------------------------------------------------------


def test_script_exists_parses_and_is_executable() -> None:
    assert SCRIPT.is_file() and os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_script_is_shellcheck_clean() -> None:
    assert subprocess.run(["shellcheck", str(SCRIPT)], check=False).returncode == 0


def test_everything_healthy_exits_zero_and_says_ok(box: Box) -> None:
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "RESULT: OK" in proc.stdout
    assert proc.stderr == ""
    assert "pending updates: none" in proc.stdout
    assert "reboot: none required" in proc.stdout
    assert "no ERROR lines" in proc.stdout


def test_help_and_usage_errors(box: Box) -> None:
    helped = box.run("--help")
    assert helped.returncode == 0 and "Exit codes" in helped.stdout
    for args in (["--bogus"], ["positional"]):
        proc = box.run(*args)
        assert proc.returncode == 2, out(proc)
    for var in ("PENDING_MAX_DAYS", "REBOOT_MAX_DAYS", "UU_ERROR_DAYS"):
        for bad in ("abc", "0", "-3", "1.5"):
            proc = box.run(**{var: bad})
            assert proc.returncode == 2, (var, bad, out(proc))


def test_it_never_calls_a_changing_or_privileged_tool(box: Box) -> None:
    box.set_pending(["gh", "cloudflared"], held=["cloud-init"])
    box.set_reboot(5 * DAY)
    box.run()
    box.run("--record")
    calls = box.calls_text()
    for name in FORBIDDEN:
        assert f"{name} " not in calls, calls
    # What it did call is read-only: apt list and apt-mark showhold, nothing else.
    for line in calls.splitlines():
        assert line.startswith(("apt list --upgradable", "apt-mark showhold")), line


# ---------------------------------------------------------------------------------------------
# pending updates
# ---------------------------------------------------------------------------------------------


def test_pending_longer_than_seven_days_warns_on_stderr_with_exit_1(box: Box) -> None:
    box.set_pending(["gh", "cloudflared"])
    box.write_first_seen({"gh": NOW - 9 * DAY, "cloudflared": NOW - 2 * DAY}, recorded=NOW - DAY)
    proc = box.run()
    assert proc.returncode == 1, out(proc)
    assert "WARN" in proc.stderr
    assert "pending more than 7 days" in proc.stderr
    assert "gh(9d)" in proc.stderr
    assert "cloudflared" not in proc.stderr  # only the old one is named
    assert "RESULT: WARN" in proc.stdout


def test_pending_exactly_at_the_limit_does_not_warn(box: Box) -> None:
    box.set_pending(["gh"])
    box.write_first_seen({"gh": NOW - 7 * DAY}, recorded=NOW - DAY)
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "none pending more than 7 days" in proc.stdout


def test_pending_threshold_is_configurable(box: Box) -> None:
    box.set_pending(["gh"])
    box.write_first_seen({"gh": NOW - 3 * DAY}, recorded=NOW - DAY)
    assert box.run().returncode == 0
    proc = box.run(PENDING_MAX_DAYS="2")
    assert proc.returncode == 1, out(proc)
    assert "more than 2 days" in proc.stderr


def test_pending_with_no_record_is_unknown_never_ok(box: Box) -> None:
    box.set_pending(["gh"])
    assert not box.first_seen.exists()
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "UNKNOWN" in proc.stderr and "gh" in proc.stderr
    assert "RESULT: UNKNOWN" in proc.stdout
    assert "RESULT: OK" not in proc.stdout
    assert "OK      pending" not in proc.stdout


def test_new_package_since_a_recent_record_is_provably_young(box: Box) -> None:
    box.set_pending(["gh", "fresh-pkg"])
    box.write_first_seen({"gh": NOW - 3 * DAY}, recorded=NOW - 2 * DAY)
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "2 package(s), none pending more than 7 days" in proc.stdout


def test_weekly_timer_jitter_does_not_turn_a_new_package_unknown(box: Box) -> None:
    # The weekly timer records almost exactly 7 days apart, so the record is 7 days + 5 minutes old.
    box.set_pending(["gh", "fresh-pkg"])
    box.write_first_seen({"gh": NOW - 7 * DAY}, recorded=NOW - 7 * DAY - 5 * 60)
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "UNKNOWN" not in proc.stderr
    assert "2 package(s), none pending more than 7 days" in proc.stdout


def test_the_record_slack_is_one_day_and_no_more(box: Box) -> None:
    box.set_pending(["fresh-pkg"])
    box.write_first_seen({}, recorded=NOW - 8 * DAY)
    assert box.run().returncode == 0
    box.write_first_seen({}, recorded=NOW - 8 * DAY - 1)
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "fresh-pkg" in proc.stderr


def test_new_package_since_a_stale_record_is_unknown(box: Box) -> None:
    box.set_pending(["gh", "mystery"])
    box.write_first_seen({"gh": NOW - 20 * DAY}, recorded=NOW - 15 * DAY)
    proc = box.run()
    assert proc.returncode == 1, out(proc)  # gh is provably old
    assert "gh(20d)" in proc.stderr
    assert "UNKNOWN" in proc.stderr and "mystery" in proc.stderr


def test_a_warning_outranks_an_unknown_in_the_exit_code(box: Box) -> None:
    box.set_pending(["gh"])
    box.write_first_seen({"gh": NOW - 10 * DAY}, recorded=NOW - DAY)
    box.uu_log.unlink()  # makes the unattended-upgrades fact UNKNOWN as well
    proc = box.run()
    assert proc.returncode == 1, out(proc)
    assert "RESULT: WARN (1 warning(s), 1 unknown)" in proc.stdout


def test_held_packages_are_listed_but_not_counted(box: Box) -> None:
    box.set_pending(["cloud-init"], held=["cloud-init"])
    box.write_first_seen({"cloud-init": NOW - 90 * DAY}, recorded=NOW - DAY)
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "held packages with an update, not counted: cloud-init" in proc.stdout
    assert "pending updates: none" in proc.stdout


def test_held_match_is_exact_not_a_regex(box: Box) -> None:
    # "libfoo1.2" as a regex would match the held name "libfoo1x2"; a fixed-string match must not.
    box.set_pending(["libfoo1.2"], held=["libfoo1x2"])
    box.write_first_seen({"libfoo1.2": NOW - 20 * DAY}, recorded=NOW - DAY)
    proc = box.run()
    assert proc.returncode == 1, out(proc)
    assert "libfoo1.2(20d)" in proc.stderr
    assert "held packages" not in proc.stdout


def test_held_match_still_finds_a_dotted_name(box: Box) -> None:
    box.set_pending(["libfoo1.2"], held=["libfoo1.2"])
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "not counted: libfoo1.2" in proc.stdout


def test_apt_failure_is_unknown(box: Box) -> None:
    box.flag("apt_fail")
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "'apt list --upgradable' failed" in proc.stderr


def test_missing_apt_is_unknown(box: Box) -> None:
    (box.bin / "apt").unlink()
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "apt is not installed" in proc.stderr


# ---------------------------------------------------------------------------------------------
# --record, the only write
# ---------------------------------------------------------------------------------------------


def test_without_record_nothing_is_written(box: Box) -> None:
    box.set_pending(["gh"])
    before = sorted(p.name for p in box.root.rglob("*"))
    box.run()
    assert sorted(p.name for p in box.root.rglob("*")) == before
    assert not box.first_seen.exists()


def test_record_creates_the_file_and_keeps_first_seen_times(box: Box) -> None:
    box.set_pending(["gh", "new-one"])
    box.write_first_seen({"gh": NOW - 3 * DAY, "gone": NOW - 4 * DAY}, recorded=NOW - 2 * DAY)
    proc = box.run("--record")
    assert proc.returncode == 0, out(proc)
    lines = box.first_seen.read_text().splitlines()
    assert f"# recorded {NOW}" in lines
    assert f"gh\t{NOW - 3 * DAY}" in lines  # the original first-seen survives
    assert f"new-one\t{NOW}" in lines
    assert not any(line.startswith("gone") for line in lines)  # no longer pending: dropped
    assert not list(box.first_seen.parent.glob(".pending.*"))  # no temp file left behind


def test_record_on_a_first_run_stays_unknown_then_warns_a_week_later(box: Box) -> None:
    box.set_pending(["gh"])
    first = box.run("--record")
    assert first.returncode == 4, out(first)  # age cannot be known on the first sighting
    # The next weekly run, just over seven days later, can prove it. (The log then has no recent
    # entries, so that fact is UNKNOWN too; the warning still decides the exit code.)
    later = box.run("--record", UPDATE_HEALTH_NOW=str(NOW + 7 * DAY + HOUR))
    assert later.returncode == 1, out(later)
    assert "gh(7d)" in later.stderr


def test_record_with_nothing_pending_clears_the_record(box: Box) -> None:
    box.write_first_seen({"gh": NOW - 3 * DAY}, recorded=NOW - 2 * DAY)
    assert box.run("--record").returncode == 0
    lines = box.first_seen.read_text().splitlines()
    assert f"# recorded {NOW}" in lines
    assert not any(line.startswith("gh") for line in lines)


def test_record_keeps_the_old_file_when_apt_fails(box: Box) -> None:
    box.write_first_seen({"gh": NOW - 3 * DAY}, recorded=NOW - 2 * DAY)
    original = box.first_seen.read_text()
    box.flag("apt_fail")
    proc = box.run("--record")
    assert proc.returncode == 4, out(proc)
    assert box.first_seen.read_text() == original


def test_record_reports_unknown_when_it_cannot_write(box: Box) -> None:
    box.set_pending(["gh"])
    blocker = box.root / "blocker"
    blocker.write_text("a file, not a directory")
    proc = box.run("--record", UPDATE_HEALTH_STATE_FILE=str(blocker / "sub" / "pending-first-seen"))
    assert proc.returncode == 4, out(proc)
    assert "cannot write" in proc.stderr


# ---------------------------------------------------------------------------------------------
# reboot
# ---------------------------------------------------------------------------------------------


def test_reboot_older_than_two_days_warns(box: Box) -> None:
    box.set_reboot(3 * DAY, pkgs="linux-image-6.8")
    proc = box.run()
    assert proc.returncode == 1, out(proc)
    assert "reboot: required for 3 days" in proc.stderr
    assert "linux-image-6.8" in proc.stderr


def test_reboot_pending_under_two_days_is_ok(box: Box) -> None:
    box.set_reboot(20 * HOUR)
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "required for 20 hours" in proc.stdout


def test_reboot_boundary_is_strictly_more_than_two_days(box: Box) -> None:
    box.set_reboot(2 * DAY)
    assert box.run().returncode == 0
    box.set_reboot(2 * DAY + 1)
    assert box.run().returncode == 1


def test_reboot_file_absent_is_ok(box: Box) -> None:
    assert not box.reboot_file.exists()
    proc = box.run()
    assert "reboot: none required" in proc.stdout


# ---------------------------------------------------------------------------------------------
# unattended-upgrades log
# ---------------------------------------------------------------------------------------------


def test_recent_error_line_warns_with_the_latest_error(box: Box) -> None:
    box.write_uu_log(
        [
            (NOW - 3 * DAY, "ERROR", "Cache has broken packages, exiting"),
            (NOW - 2 * HOUR, "INFO", "Starting unattended upgrades script"),
        ]
    )
    proc = box.run()
    assert proc.returncode == 1, out(proc)
    assert "1 ERROR line(s)" in proc.stderr
    assert "Cache has broken packages" in proc.stderr


def test_critical_counts_as_an_error_but_warning_does_not(box: Box) -> None:
    box.write_uu_log([(NOW - HOUR, "WARNING", "Packages that were upgraded: none")])
    assert box.run().returncode == 0
    box.write_uu_log([(NOW - HOUR, "CRITICAL", "something fatal")])
    assert box.run().returncode == 1


def test_an_old_error_outside_the_window_is_ignored(box: Box) -> None:
    box.write_uu_log(
        [
            (NOW - 30 * DAY, "ERROR", "long ago"),
            (NOW - HOUR, "INFO", "All upgrades installed"),
        ]
    )
    proc = box.run()
    assert proc.returncode == 0, out(proc)
    assert "no ERROR lines" in proc.stdout


def test_traceback_continuation_lines_are_not_miscounted(box: Box) -> None:
    box.uu_log.write_text(
        f"{stamp(NOW - HOUR)} INFO All upgrades installed\n"
        "Traceback (most recent call last):\n"
        '  File "/usr/bin/unattended-upgrade", line 1, in <module>\n'
        "ERROR: continuation text without a date\n"
    )
    assert box.run().returncode == 0


def test_missing_log_is_unknown_never_ok(box: Box) -> None:
    box.uu_log.unlink()
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "UNKNOWN unattended-upgrades" in proc.stderr
    assert "RESULT: OK" not in proc.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode 000 file")
def test_unreadable_log_is_unknown_never_ok(box: Box) -> None:
    box.uu_log.chmod(0o000)
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "not readable" in proc.stderr
    assert "no ERROR lines" not in proc.stdout


def test_a_log_with_no_recent_entries_is_unknown(box: Box) -> None:
    box.write_uu_log([(NOW - 40 * DAY, "INFO", "All upgrades installed")])
    proc = box.run()
    assert proc.returncode == 4, out(proc)
    assert "no entries since" in proc.stderr


# ---------------------------------------------------------------------------------------------
# context lines
# ---------------------------------------------------------------------------------------------


def test_apt_stamp_ages_are_printed_as_info(box: Box) -> None:
    stamp_file = box.periodic / "update-success-stamp"
    stamp_file.write_text("")
    os.utime(stamp_file, (NOW - 5 * HOUR, NOW - 5 * HOUR))
    proc = box.run()
    assert "apt stamp update-success-stamp: 5 hours ago" in proc.stdout
    assert "apt stamp unattended-upgrades-stamp: not present or unreadable" in proc.stdout


# ---------------------------------------------------------------------------------------------
# the runbook documents the install and the two-VPS order
# ---------------------------------------------------------------------------------------------


def doc_text() -> str:
    return DOC.read_text()


def test_runbook_documents_the_install_step_and_leaves_the_host_alone() -> None:
    text = doc_text()
    assert "update_health_check.sh" in text
    assert "lem-update-report" in text
    assert "/usr/local/sbin/lem-update-health-check" in text
    assert "--record" in text
    assert 'APT::Periodic::AutocleanInterval "7"' in text
    assert "not applied" in text.lower() or "does not apply" in text.lower()


def test_runbook_default_install_ignores_the_exit_code_and_explains_the_failing_variant() -> None:
    text = doc_text()
    assert "ExecStartPost=-/usr/local/sbin/lem-update-health-check --record" in text
    assert "ExecStartPost=/usr/local/sbin/lem-update-health-check --record" in text  # the optional variant
    assert "systemctl --failed" in text
    assert "journalctl -u lem-update-report.service -n 40" in text
    assert "exit 4" in text


def test_runbook_checks_the_unit_sandbox_before_install() -> None:
    text = doc_text()
    assert "systemctl show -p User,ProtectSystem,ReadWritePaths,PrivateTmp lem-update-report.service" in text
    assert "/var/lib/lem-update-health" in text
    assert "runs as root, so" not in text


def test_runbook_rollback_removes_only_its_own_drop_in() -> None:
    text = doc_text()
    unit_dir = "/etc/systemd/system/lem-update-report.service.d"
    rm_line = f"sudo rm {unit_dir}/lem-health-check.conf && sudo systemctl daemon-reload"
    assert rm_line in text
    assert "systemctl edit --drop-in=lem-health-check lem-update-report.service" in text
    assert "systemctl cat lem-update-report.service`. Each" in text  # list existing drop-ins first
    # `systemctl revert` appears only as a warning, never as the rollback step.
    assert "Roll back: `sudo systemctl revert" not in text
    assert "Do not use `systemctl revert`" in text


def test_runbook_says_docker_family_pending_warnings_are_routine() -> None:
    text = doc_text()
    assert "routinely" in text
    assert "docker-ce-cli" in text and "monthly" in text


def test_runbook_labels_observed_facts_with_a_confirming_command() -> None:
    text = doc_text()
    repo = "https://github.com/christopherqueenconsulting/linkedin_engagement_manager"
    comment = f"{repo}/issues/3070#issuecomment-7960491730"
    assert "operator-observed" not in text.lower()  # no unnamed observer
    assert "The production VPS and the dev checkout host are the same machine." in text
    # Every observation block (host facts, timer, sandbox, autoclean, cloud-init) names the date,
    # the host and the raw-output artifact.
    assert text.lower().count("read-only observation on 2026-12-22 on the production vps") == 5
    assert text.count(comment) == 5
    assert "systemctl cat lem-update-report.timer" in text
    assert "RandomizedDelaySec" in text
    assert "few minutes of jitter" not in text


def test_runbook_two_vps_order_has_the_confirming_commands() -> None:
    text = doc_text()
    assert "canary" in text
    assert "grep -H Automatic-Reboot /etc/apt/apt.conf.d/*" in text
    assert "apt-mark showhold" in text
    assert "--phase post" in text
    assert "systemctl list-timers" in text


def test_runbook_carries_no_ip_address_or_secret_shaped_text() -> None:
    import re

    # Loopback (the documented default health URL) is not a host address.
    text = doc_text().replace("127.0.0.1", "")
    assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text)
    assert not re.search(r"(?i)(password|token|secret)\s*[:=]\s*\S+", text)
