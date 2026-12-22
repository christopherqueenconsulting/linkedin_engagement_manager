"""Regression tests for scripts/ops/vps_maintenance.sh (issue #3066).

The script runs against stubbed ``apt``, ``apt-get``, ``apt-mark``, ``docker``, ``systemctl``,
``curl``, ``tailscale``, ``dpkg-query`` and ``id`` on a PATH that holds ONLY those stubs plus
symlinks to the few real tools the script needs, so a test can never reach the real host's
packages. Every stub appends one line to a call log; the tests read that log to prove what the
script did and, above all, did not do.
"""

import gzip
import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ops" / "vps_maintenance.sh"

REAL_TOOLS = (
    "bash cat cut sort uniq tr sed awk grep mktemp diff comm find date ls wc df head tail rm "
    "mkdir touch env basename dirname sleep gzip sha256sum git stat chmod tee readlink"
).split()

INSTALL = "apt-get install --only-upgrade -y --no-remove -o Dpkg::Options::=--force-confold"

# name -> shell body (after the call-log prelude). State lives in files under $STUB_STATE.
STUBS = {
    "apt": """
        if [ "$1" = "list" ]; then
          echo "Listing..."
          cat "$STUB_STATE/upgradable" 2>/dev/null || true
        fi
    """,
    "apt-mark": """
        if [ "$1" = "showhold" ]; then cat "$STUB_STATE/held" 2>/dev/null || true; fi
    """,
    "apt-get": """
        if [ "$1" = "-s" ]; then
          echo "Inst docker-ce [5:29.9.2] (5:29.10.2 stable [amd64])"
          exit 0
        fi
        if [ "$1" = "install" ]; then
          echo "STUB-APT-OUTPUT"
          awk '/^SigIgn/ {print $2}' /proc/self/status > "$STUB_STATE/sigign"
          readlink "/proc/$$/fd/0" > "$STUB_STATE/apt_stdin_target"
          if [ -e "$STUB_STATE/apt_reads_stdin" ]; then
            cat | wc -c > "$STUB_STATE/apt_stdin_bytes"
          fi
          case " $* " in *" ${STUB_APT_FAIL:-NOPE} "*) echo "E: boom" >&2; exit 100 ;; esac
          touch "$STUB_STATE/installed"
        fi
    """,
    "dpkg-query": """
        fmt=""
        pkg=""
        while [ $# -gt 0 ]; do
          case "$1" in
            -W) ;;
            -f=*) fmt="${1#-f=}" ;;
            *) pkg="$1" ;;
          esac
          shift
        done
        case "$fmt" in
          *Status*)
            if grep -qx -- "$pkg" "$STUB_STATE/installed_pkgs" 2>/dev/null; then
              echo "install ok installed"
            else
              exit 1
            fi ;;
          *Version*Package*|*Package*Version*)
            awk '{print $1 "\\t" $2}' "$STUB_STATE/versions" ;;
          *Version*) awk -v p="$pkg" '$1 == p {print $2}' "$STUB_STATE/versions" ;;
        esac
    """,
    "docker": """
        case "$1" in
          ps)
            if [ -e "$STUB_STATE/installed" ] && [ -e "$STUB_STATE/ps_after" ]; then
              cat "$STUB_STATE/ps_after"
            else
              cat "$STUB_STATE/ps" 2>/dev/null || true
            fi ;;
          info)
            if [ -e "$STUB_STATE/live_restore_off" ]; then echo false; else echo true; fi ;;
          exec) [ -e "$STUB_STATE/health_fail" ] && exit 22; exit 0 ;;
        esac
    """,
    "curl": """
        [ -e "$STUB_STATE/health_fail" ] && exit 22; exit 0
    """,
    "systemctl": """
        case "$1" in
          is-active)
            if [ -e "$STUB_STATE/cf_fail_after" ] && [ -e "$STUB_STATE/installed" ]; then exit 3; fi
            [ -e "$STUB_STATE/cf_inactive" ] && exit 3
            exit 0 ;;
          --failed) cat "$STUB_STATE/failed_units" 2>/dev/null || true ;;
        esac
    """,
    "tailscale": """
        [ -e "$STUB_STATE/ts_down" ] && exit 1; exit 0
    """,
    "id": """
        echo "${STUB_UID:-1000}"
    """,
    "gh": """
        echo "gh version 0.0.0"
    """,
    "ssh": """
        cat > "$STUB_STATE/ssh_stdin"
    """,
}


class Box:
    """A hermetic sandbox: stub PATH, state dir, call log and a runner."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.state = root / "state"
        self.log_dir = root / "logs"
        self.calls = root / "calls.log"
        self.reboot_file = root / "reboot-required"
        self.daemon_json = root / "daemon.json"
        self.uu_conf = root / "52lem-unattended.conf"
        self.bin.mkdir()
        self.state.mkdir()
        self.calls.write_text("")
        self.daemon_json.write_text('{"live-restore": true}')
        self.uu_conf.write_text('Unattended-Upgrade::Automatic-Reboot-Time "08:00";\n')
        for tool in REAL_TOOLS:
            real = shutil.which(tool)
            assert real, f"test host lacks {tool}"
            (self.bin / tool).symlink_to(real)
        for name, body in STUBS.items():
            path = self.bin / name
            path.write_text(
                '#!/bin/sh\necho "$(basename "$0") $*" >> "$STUB_CALLS"\n' + textwrap.dedent(body) + "\nexit 0\n"
            )
            # The body's own exit codes win because they run before the trailing `exit 0`.
            path.chmod(0o755)
        self.set_packages(
            installed={
                "cloudflared": "2026.10.3",
                "gh": "2.103.0",
                "docker-ce": "5:29.9.2",
                "cloud-init": "25.1",
            },
            upgradable={
                "cloudflared": "2026.12.2",
                "gh": "2.108.0",
                "docker-ce": "5:29.10.2",
                "cloud-init": "26.2",
            },
            held=["cloud-init"],
        )
        self.set_ps(["web_api_blue|Up 2 hours (healthy)", "cloudflared|Up 2 hours"])

    def set_packages(self, installed: dict, upgradable: dict, held: list) -> None:
        (self.state / "installed_pkgs").write_text("\n".join(installed) + "\n")
        (self.state / "versions").write_text("".join(f"{p} {v}\n" for p, v in installed.items()))
        (self.state / "upgradable").write_text(
            "".join(f"{p}/stable {v} amd64 [upgradable from: {installed.get(p, '0')}]\n" for p, v in upgradable.items())
        )
        (self.state / "held").write_text("".join(f"{p}\n" for p in held))

    def set_ps(self, lines: list) -> None:
        (self.state / "ps").write_text("".join(f"{line}\n" for line in lines))

    def flag(self, name: str) -> None:
        (self.state / name).write_text("")

    def make_backup(
        self,
        age_hours: float = 1.0,
        empty: bool = False,
        corrupt: bool = False,
        name: str = "db-20261222T000000Z.sql.gz",
        where: Path | None = None,
    ) -> Path:
        """Write a database dump stand-in: valid gzip unless told otherwise."""
        backup = (where or self.root) / name
        if empty:
            backup.write_bytes(b"")
        elif corrupt:
            backup.write_bytes(b"this is not gzip data")
        else:
            backup.write_bytes(gzip.compress(b"CREATE TABLE t (id INT);\n"))
        stamp = time.time() - age_hours * 3600
        os.utime(backup, (stamp, stamp))
        return backup

    def env(self, uid: int, extra: dict) -> dict:
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.root),
            "STUB_CALLS": str(self.calls),
            "STUB_STATE": str(self.state),
            "STUB_UID": str(uid),
            "LOG_DIR": str(self.log_dir),
            "REBOOT_REQUIRED_FILE": str(self.reboot_file),
            "DOCKER_DAEMON_JSON": str(self.daemon_json),
            "UU_CONF": str(self.uu_conf),
            "UU_LOG": str(self.root / "no-such-uu.log"),
            "LEM_HEALTH_INTERVAL": "0",
            "LEM_HEALTH_TIMEOUT": "1",
            "MIN_FREE_ROOT_MB": "1",
            "MIN_FREE_BOOT_MB": "1",
            # The test seam: without it --apply drops the gate-related overrides above.
            "LEM_MAINT_TEST_OVERRIDES": "1",
            "LEM_MAINT_EXPECT_UID": str(os.getuid()),
        }
        env.update(extra)
        return env

    def run(self, *args: str, uid: int = 1000, **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.bin / "bash"), str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=self.env(uid, extra_env),
            timeout=60,
            # No controlling terminal, so the P2 "type yes" prompt cannot be answered.
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def run_piped(self, *args: str, uid: int = 0, **extra_env: str) -> subprocess.CompletedProcess:
        """Run the way --ssh does: the script text arrives on stdin of `bash -s`."""
        return subprocess.run(
            [str(self.bin / "bash"), "-s", "--", *args],
            # Trailing bytes after the script: a child that inherits stdin would read them.
            input=SCRIPT.read_text() + "\nTRAILING-STDIN-BYTES\n",
            capture_output=True,
            text=True,
            env=self.env(uid, extra_env),
            timeout=60,
            start_new_session=True,
            check=False,
        )

    def calls_text(self) -> str:
        return self.calls.read_text()

    def calls_matching(self, needle: str) -> list:
        return [ln for ln in self.calls_text().splitlines() if needle in ln]

    def real_apt_calls(self) -> list:
        """apt-get calls that can change the box: everything except the read-only `-s` simulation."""
        return [
            ln for ln in self.calls_text().splitlines() if ln.startswith("apt-get") and not ln.startswith("apt-get -s")
        ]

    def run_logs(self) -> list:
        return sorted(self.log_dir.glob("*-run.log"))


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


# ---------------------------------------------------------------------------------------------
# dry-run
# ---------------------------------------------------------------------------------------------


def test_script_exists_and_parses() -> None:
    assert SCRIPT.is_file() and os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0


@pytest.mark.parametrize("uid", [1000, 0])
def test_dry_run_changes_nothing(box: Box, uid: int) -> None:
    proc = box.run(uid=uid)
    assert proc.returncode == 0, out(proc)
    assert "DRY" in out(proc)
    assert "would run" in out(proc)
    assert not box.real_apt_calls(), box.calls_text()
    assert not box.calls_matching("apt-mark hold")
    assert not box.calls_matching("apt-mark unhold")
    assert not box.calls_matching("systemctl reboot")
    assert not box.log_dir.exists()


def test_dry_run_is_the_default_and_flag_is_accepted(box: Box) -> None:
    default = box.run()
    explicit = box.run("--dry-run")
    assert default.returncode == explicit.returncode == 0
    assert "DRY-RUN" in default.stdout and "DRY-RUN" in explicit.stdout


def test_dry_run_groups_the_upgradable_list(box: Box) -> None:
    proc = box.run("--phase", "0")
    text = out(proc)
    assert "upgradable, Ubuntu" in text
    assert "upgradable, third-party" in text
    assert "upgradable, held" in text
    assert "cloudflared -> 2026.12.2" in text
    assert "cloud-init -> 26.2" in text


def test_dry_run_continues_past_a_failed_check_but_apply_stops(box: Box) -> None:
    box.set_ps(["web_api_blue|Up 2 hours (unhealthy)"])
    dry = box.run()
    assert dry.returncode == 1, out(dry)
    assert "== P1" in out(dry) and "== P3" in out(dry)
    applied = box.run("--apply", uid=0)
    assert applied.returncode == 1, out(applied)
    assert "== P1" not in out(applied)


# ---------------------------------------------------------------------------------------------
# --apply guard, log directory, signals
# ---------------------------------------------------------------------------------------------


def test_apply_without_root_is_refused_with_exit_3(box: Box) -> None:
    proc = box.run("--apply", uid=1000)
    assert proc.returncode == 3, out(proc)
    assert "must run as root" in out(proc)
    assert not box.real_apt_calls()
    assert not box.log_dir.exists()


def test_apply_as_root_writes_snapshot_and_run_log(box: Box) -> None:
    proc = box.run("--apply", "--phase", "0", uid=0)
    assert proc.returncode == 0, out(proc)
    names = sorted(p.name for p in box.log_dir.iterdir())
    assert any(n.endswith("-before.txt") for n in names), names
    assert any(n.endswith("-run.log") for n in names), names
    before = next(box.log_dir.glob("*-before.txt")).read_text()
    assert "cloudflared\t2026.10.3" in before


def test_log_dir_is_0750_and_files_are_0600(box: Box) -> None:
    proc = box.run("--apply", "--phase", "0", uid=0)
    assert proc.returncode == 0, out(proc)
    assert stat.S_IMODE(box.log_dir.stat().st_mode) == 0o750
    files = list(box.log_dir.iterdir())
    assert files
    for f in files:
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f


def test_existing_log_dir_with_loose_mode_is_tightened(box: Box) -> None:
    box.log_dir.mkdir(mode=0o777)
    box.log_dir.chmod(0o777)
    proc = box.run("--apply", "--phase", "0", uid=0)
    assert proc.returncode == 0, out(proc)
    assert stat.S_IMODE(box.log_dir.stat().st_mode) == 0o750


def test_log_dir_owned_by_someone_else_is_refused(box: Box) -> None:
    box.log_dir.mkdir()
    # The expected owner is root (uid 0) in production; here say it is a uid that is not ours.
    proc = box.run("--apply", "--phase", "0", uid=0, LEM_MAINT_EXPECT_UID=str(os.getuid() + 1))
    assert proc.returncode == 3, out(proc)
    assert "owned by uid" in out(proc)
    assert not box.real_apt_calls()
    assert not list(box.log_dir.iterdir())


def test_log_dir_symlink_is_refused(box: Box) -> None:
    target = box.root / "elsewhere"
    target.mkdir()
    box.log_dir.symlink_to(target)
    proc = box.run("--apply", "--phase", "0", uid=0)
    assert proc.returncode == 3, out(proc)
    assert "symlink" in out(proc)
    assert not list(target.iterdir())


def test_log_dir_that_is_a_file_is_refused(box: Box) -> None:
    box.log_dir.write_text("not a directory")
    proc = box.run("--apply", "--phase", "0", uid=0)
    assert proc.returncode == 3, out(proc)
    assert "not a directory" in out(proc)


@pytest.mark.skipif(os.geteuid() == 0, reason="would create the real log directory as root")
def test_apply_ignores_gate_overrides_without_the_test_seam(box: Box) -> None:
    proc = box.run("--apply", "--phase", "3", uid=0, LEM_MAINT_TEST_OVERRIDES="0")
    assert "ignoring environment override LOG_DIR in --apply mode" in out(proc)
    assert "ignoring environment override REBOOT_REQUIRED_FILE in --apply mode" in out(proc)
    # The override was dropped, so nothing was written under the test's LOG_DIR.
    assert not box.log_dir.exists()


def test_dry_run_still_honours_overrides(box: Box) -> None:
    proc = box.run("--phase", "0")
    assert "ignoring environment override" not in out(proc)


def test_apply_installs_hup_and_pipe_traps(box: Box) -> None:
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 0, out(proc)
    mask = int((box.state / "sigign").read_text().strip(), 16)
    # SIGHUP is signal 1 (bit 0) and SIGPIPE is signal 13 (bit 12): both inherited as ignored.
    assert mask & 0x1, hex(mask)
    assert mask & (1 << 12), hex(mask)


def test_apply_writes_child_output_to_the_run_log(box: Box) -> None:
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 0, out(proc)
    assert "STUB-APT-OUTPUT" in proc.stdout
    (log,) = box.run_logs()
    text = log.read_text()
    assert "STUB-APT-OUTPUT" in text
    assert INSTALL in text
    assert "exit code: 0" in text


def test_a_child_that_reads_stdin_cannot_swallow_the_script(box: Box) -> None:
    box.flag("apt_reads_stdin")
    proc = box.run_piped("--apply", "--phase", "1")
    assert proc.returncode == 0, out(proc)
    assert "== summary (apply)" in proc.stdout
    assert proc.stdout.rstrip().endswith("exit code: 0")
    # bash may already have buffered the whole script, so the proof is what apt-get was handed:
    # /dev/null, never the pipe the script text arrived on.
    assert (box.state / "apt_stdin_target").read_text().strip() == "/dev/null"
    assert (box.state / "apt_stdin_bytes").read_text().strip() == "0"


def test_piped_failure_still_reports_the_failure(box: Box) -> None:
    box.flag("apt_reads_stdin")
    proc = box.run_piped("--apply", "--phase", "1", STUB_APT_FAIL="cloudflared")
    assert proc.returncode == 1, out(proc)
    assert proc.stdout.rstrip().endswith("exit code: 1")


# ---------------------------------------------------------------------------------------------
# P1
# ---------------------------------------------------------------------------------------------


def test_p1_upgrades_one_package_at_a_time_in_order(box: Box) -> None:
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching("apt-get install") == [
        f"{INSTALL} cloudflared",
        f"{INSTALL} gh",
    ]


def test_install_commands_carry_no_remove_and_force_confold(box: Box) -> None:
    box.run("--apply", "--phase", "1", uid=0)
    installs = box.calls_matching("apt-get install")
    assert installs
    for call in installs:
        assert "--no-remove" in call
        assert "-o Dpkg::Options::=--force-confold" in call


def test_p1_failed_post_check_stops_and_prints_rollback(box: Box) -> None:
    box.flag("cf_fail_after")
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 1, out(proc)
    assert "ROLLBACK: apt-get install -y --allow-downgrades cloudflared=2026.10.3" in out(proc)
    # The run stopped: gh (next in line) was never upgraded.
    assert not box.calls_matching("force-confold gh")


def test_p1_failed_post_check_blocks_later_phases(box: Box) -> None:
    box.flag("cf_fail_after")
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "1,2,3", "--confirm-backup", str(backup), "--yes", uid=0)
    assert proc.returncode == 1, out(proc)
    assert "== P2" not in out(proc)
    assert not box.calls_matching("docker-ce")


def test_p1_install_command_failure_prints_rollback(box: Box) -> None:
    proc = box.run("--apply", "--phase", "1", uid=0, STUB_APT_FAIL="cloudflared")
    assert proc.returncode == 1, out(proc)
    assert "ROLLBACK: apt-get install -y --allow-downgrades cloudflared=2026.10.3" in out(proc)


def test_p1_cloudflared_container_tunnel_without_host_unit_passes(box: Box) -> None:
    # The documented deploy runs the tunnel as a container; an inactive host unit is not a failure
    # when it was inactive before the upgrade too.
    box.flag("cf_inactive")
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching(f"{INSTALL} cloudflared")


# ---------------------------------------------------------------------------------------------
# P0 stops the run
# ---------------------------------------------------------------------------------------------


def test_p0_unhealthy_container_stops_an_apply_run(box: Box) -> None:
    box.set_ps(["web_api_blue|Up 2 hours (unhealthy)"])
    proc = box.run("--apply", "--phase", "0,1", uid=0)
    assert proc.returncode == 1, out(proc)
    assert "== P1" not in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p0_health_url_failure_is_a_failed_check(box: Box) -> None:
    box.flag("health_fail")
    proc = box.run("--phase", "0")
    assert proc.returncode == 1, out(proc)
    assert "app health did not answer 200" in out(proc)


# ---------------------------------------------------------------------------------------------
# P2 gates
# ---------------------------------------------------------------------------------------------


def p2(box: Box, *extra: str, backup: Path | None = None, yes: bool = True, **env: str):
    args = ["--apply", "--phase", "2"]
    if backup is not None:
        args += ["--confirm-backup", str(backup)]
    if yes:
        args.append("--yes")
    return box.run(*args, *extra, uid=0, **env)


def test_p2_refuses_without_backup(box: Box) -> None:
    proc = p2(box)
    assert proc.returncode == 3, out(proc)
    assert "--confirm-backup" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_a_missing_backup_path(box: Box) -> None:
    proc = p2(box, backup=box.root / "nope")
    assert proc.returncode == 3, out(proc)
    assert not box.calls_matching("apt-get install")


@pytest.mark.parametrize(
    "case",
    [
        "file_empty",
        "file_stale",
        "file_corrupt",
        "dir_empty",
        "dir_only_chrome_archive",
        "dir_fresh_empty_dump",
        "dir_old_valid_dump",
        "dir_fresh_corrupt_dump",
    ],
)
def test_p2_refuses_every_weak_backup(box: Box, case: str) -> None:
    folder = box.root / "bk"
    folder.mkdir()
    if case == "file_empty":
        backup = box.make_backup(empty=True)
    elif case == "file_stale":
        backup = box.make_backup(age_hours=48)
    elif case == "file_corrupt":
        backup = box.make_backup(corrupt=True)
    elif case == "dir_empty":
        backup = folder
    elif case == "dir_only_chrome_archive":
        box.make_backup(name="chrome-profile-20261222.tar.gz", where=folder)
        backup = folder
    elif case == "dir_fresh_empty_dump":
        box.make_backup(empty=True, where=folder)
        backup = folder
    elif case == "dir_old_valid_dump":
        box.make_backup(age_hours=72, where=folder)
        backup = folder
    else:
        box.make_backup(corrupt=True, where=folder)
        backup = folder
    proc = p2(box, backup=backup)
    assert proc.returncode == 3, out(proc)
    assert "gate 3" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_accepts_a_directory_holding_a_fresh_valid_dump(box: Box) -> None:
    folder = box.root / "bk"
    folder.mkdir()
    box.make_backup(where=folder)
    box.make_backup(name="chrome-profile-1.tar.gz", corrupt=True, where=folder)
    proc = p2(box, backup=folder)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching("apt-get install")


def test_p2_refuses_without_confirmation(box: Box) -> None:
    backup = box.make_backup()
    proc = p2(box, backup=backup, yes=False)
    assert proc.returncode == 3, out(proc)
    assert "no confirmation" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_when_a_container_is_unhealthy(box: Box) -> None:
    box.set_ps(["web_api_blue|Restarting (1) 3 seconds ago"])
    proc = p2(box, backup=box.make_backup())
    assert proc.returncode == 3, out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_when_the_running_daemon_has_no_live_restore(box: Box) -> None:
    # daemon.json says true, but the daemon was never reloaded: docker info is the gate.
    box.flag("live_restore_off")
    assert "true" in box.daemon_json.read_text()
    proc = p2(box, backup=box.make_backup())
    assert proc.returncode == 3, out(proc)
    assert "LiveRestoreEnabled=false" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_a_docker_ce_major_version_change(box: Box) -> None:
    box.set_packages(
        installed={"docker-ce": "5:29.9.2"},
        upgradable={"docker-ce": "5:30.0.1"},
        held=[],
    )
    proc = p2(box, backup=box.make_backup())
    assert proc.returncode == 3, out(proc)
    assert "major version changes (29 -> 30)" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_runs_with_backup_and_yes_and_prints_pinned_rollback(box: Box) -> None:
    proc = p2(box, backup=box.make_backup())
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching(f"{INSTALL} docker-ce")
    assert "apt-get install -y --allow-downgrades docker-ce=5:29.9.2" in out(proc)
    assert "P2 post-check passed" in out(proc)
    assert "Inst docker-ce" in out(proc)


def test_p2_post_check_fails_when_a_container_does_not_come_back(box: Box) -> None:
    (box.state / "ps_after").write_text("cloudflared|Up 1 second\n")
    proc = p2(box, backup=box.make_backup())
    assert proc.returncode == 1, out(proc)
    assert "web_api_blue" in out(proc)
    assert "ROLLBACK: apt-get install -y --allow-downgrades docker-ce=5:29.9.2" in out(proc)
    # A package downgrade does not restart a missing container: the recovery command is printed
    # in the failure output and again in the closing summary.
    assert out(proc).count("cd /opt/lem && sudo ./scripts/compose.sh up -d") >= 2


def test_p2_dry_run_checks_the_gates_and_exits_zero(box: Box) -> None:
    proc = box.run("--phase", "2")
    assert proc.returncode == 0, out(proc)
    assert "WOULD REFUSE" in out(proc)
    assert "four gates" in out(proc)
    assert "three gates" not in out(proc)
    assert "gate 1: docker info reports LiveRestoreEnabled=true" in out(proc)
    assert "simulation (apt-get -s)" in out(proc)
    assert "Inst docker-ce" in out(proc)
    assert not box.real_apt_calls()


def test_p2_dry_run_reports_a_live_restore_refusal(box: Box) -> None:
    box.flag("live_restore_off")
    proc = box.run("--phase", "2", "--confirm-backup", str(box.make_backup()))
    assert proc.returncode == 0, out(proc)
    assert "WOULD REFUSE gate 1" in out(proc)
    assert "gate 3" in out(proc)
    assert not box.real_apt_calls()


# ---------------------------------------------------------------------------------------------
# cloud-init
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", [[], ["--include-cloud-init"]])
def test_cloud_init_is_reported_and_never_touched(box: Box, flag: list) -> None:
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "0,1,2", "--confirm-backup", str(backup), "--yes", *flag, uid=0)
    assert proc.returncode == 0, out(proc)
    assert "cloud-init: held, candidate 26.2" in out(proc)
    assert "docs/vps-maintenance.md" in out(proc)
    assert not box.calls_matching("cloud-init"), box.calls_text()
    assert not box.calls_matching("apt-mark hold")
    assert not box.calls_matching("apt-mark unhold")
    if flag:
        assert "MANUAL steps" in out(proc)
        assert "runs none of them" in out(proc)


def test_cloud_init_flag_in_dry_run_changes_nothing(box: Box) -> None:
    proc = box.run("--include-cloud-init")
    assert proc.returncode == 0, out(proc)
    assert "MANUAL steps" in out(proc)
    assert not box.real_apt_calls()
    assert not box.calls_matching("apt-mark hold")
    assert not box.calls_matching("apt-mark unhold")


# ---------------------------------------------------------------------------------------------
# P3 and post
# ---------------------------------------------------------------------------------------------


def test_p3_reports_only_without_the_reboot_flag(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    proc = box.run("--apply", "--phase", "3", uid=0)
    assert proc.returncode == 0, out(proc)
    assert "reboot required" in out(proc)
    assert "08:00 UTC" in out(proc)
    assert not box.calls_matching("systemctl reboot")


def test_p3_window_is_unknown_when_the_config_is_unreadable(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    proc = box.run("--phase", "3", UU_CONF=str(box.root / "missing.conf"))
    assert proc.returncode == 0, out(proc)
    assert "window: unknown" in out(proc)
    assert "grep -H Automatic-Reboot /etc/apt/apt.conf.d/*" in out(proc)
    assert "08:00" not in out(proc)


def test_p3_reboots_only_when_required_and_asked(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    proc = box.run("--apply", "--phase", "3", "--reboot", uid=0)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching("systemctl reboot")
    assert "--phase post" in out(proc)


def test_p3_follow_up_command_names_the_script_not_dollar_zero(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    proc = box.run_piped("--apply", "--phase", "3", "--reboot")
    assert proc.returncode == 0, out(proc)
    assert "scripts/ops/vps_maintenance.sh --apply --phase post" in out(proc)
    assert "scripts/ops/vps_maintenance.sh --ssh <host> --apply --phase post" in out(proc)
    assert "bash --apply" not in out(proc)


def test_p3_never_reboots_when_nothing_requires_it(box: Box) -> None:
    proc = box.run("--apply", "--phase", "3", "--reboot", uid=0)
    assert proc.returncode == 0, out(proc)
    assert not box.calls_matching("systemctl reboot")


def test_p3_never_reboots_after_a_failed_phase(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    box.flag("cf_fail_after")
    proc = box.run("--apply", "--phase", "1,3", "--reboot", uid=0)
    assert proc.returncode == 1, out(proc)
    assert not box.calls_matching("systemctl reboot")


def test_p3_dry_run_never_reboots(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    proc = box.run("--phase", "3", "--reboot")
    assert proc.returncode == 0, out(proc)
    assert not box.calls_matching("systemctl reboot")


def test_post_check_pass_and_fail(box: Box) -> None:
    ok = box.run("--phase", "post")
    assert ok.returncode == 0, out(ok)
    assert "POST-REBOOT CHECK: PASS" in out(ok)
    box.flag("health_fail")
    bad = box.run("--phase", "post")
    assert bad.returncode == 1, out(bad)
    assert "POST-REBOOT CHECK: FAIL" in out(bad)


def test_post_check_fails_on_failed_systemd_units(box: Box) -> None:
    (box.state / "failed_units").write_text("foo.service loaded failed failed Foo\n")
    proc = box.run("--phase", "post")
    assert proc.returncode == 1, out(proc)
    assert "failed systemd units" in out(proc)


# ---------------------------------------------------------------------------------------------
# phase selection
# ---------------------------------------------------------------------------------------------


def test_phase_selects_only_the_named_phase(box: Box) -> None:
    proc = box.run("--phase", "0")
    text = out(proc)
    assert "== P0" in text
    assert "== P1" not in text and "== P2" not in text and "== P3" not in text


def test_default_runs_p0_to_p3_in_order_and_skips_post(box: Box) -> None:
    text = out(box.run())
    positions = [text.index(f"== {p}") for p in ("P0", "P1", "P2", "P3")]
    assert positions == sorted(positions)
    assert "== post" not in text


def test_phases_run_in_order_whatever_the_flag_order(box: Box) -> None:
    text = out(box.run("--phase", "3", "--phase", "0"))
    assert text.index("== P0") < text.index("== P3")
    assert "== P1" not in text


# ---------------------------------------------------------------------------------------------
# usage errors
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--bogus"],
        ["--phase"],
        ["--phase", "9"],
        ["--phase", "0,x"],
        ["--confirm-backup"],
        ["--apply", "--dry-run"],
        ["--ssh"],
        ["--ssh", "-oProxyCommand=evil"],
        ["positional"],
    ],
)
def test_usage_errors_exit_2(box: Box, args: list) -> None:
    proc = box.run(*args)
    assert proc.returncode == 2, out(proc)
    assert not box.real_apt_calls()


def test_help_exits_zero(box: Box) -> None:
    proc = box.run("--help")
    assert proc.returncode == 0
    assert "Exit codes" in proc.stdout
    assert "LEM_HEALTH_INTERVAL" in proc.stdout


# ---------------------------------------------------------------------------------------------
# --ssh launcher
# ---------------------------------------------------------------------------------------------


def test_ssh_pipes_the_script_and_passes_args_through(box: Box) -> None:
    proc = box.run("--ssh", "ops@example.invalid", "--apply", "--phase", "0,1", "--confirm-backup", "/b k/x")
    assert proc.returncode == 0, out(proc)
    (call,) = box.calls_matching("ssh ")
    assert call.startswith("ssh -o BatchMode=yes -- ops@example.invalid sudo bash -s --")
    # The remote shell re-parses the string, so compare the tokens it will see, not the quoting.
    remote_args = shlex.split(call.split("sudo bash -s --", 1)[1])
    assert remote_args == ["--apply", "--phase", "0,1", "--confirm-backup", "/b k/x"]
    assert (box.state / "ssh_stdin").read_text() == SCRIPT.read_text()
    # The launcher ran nothing locally.
    assert not box.real_apt_calls()


def test_ssh_launcher_prints_the_sha256_of_what_it_sends(box: Box) -> None:
    proc = box.run("--ssh", "ops@example.invalid", "--phase", "0")
    assert proc.returncode == 0, out(proc)
    digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    assert f"sha256={digest}" in proc.stderr
    assert "git=" in proc.stderr
    assert "ops@example.invalid" in proc.stderr
