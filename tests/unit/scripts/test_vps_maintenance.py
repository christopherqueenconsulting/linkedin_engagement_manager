"""Regression tests for scripts/ops/vps_maintenance.sh (issue #3066).

The script runs against stubbed ``apt``, ``apt-get``, ``apt-mark``, ``docker``, ``systemctl``,
``curl``, ``tailscale``, ``dpkg-query`` and ``id`` on a PATH that holds ONLY those stubs plus
symlinks to the few real tools the script needs, so a test can never reach the real host's
packages. Every stub appends one line to a call log; the tests read that log to prove what the
script did and, above all, did not do.
"""

import os
import shlex
import shutil
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ops" / "vps_maintenance.sh"

REAL_TOOLS = (
    "bash cat cut sort uniq tr sed awk grep mktemp diff comm find date ls wc df head tail rm "
    "mkdir touch env basename dirname sleep"
).split()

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
        if [ "$1" = "install" ]; then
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
        self.bin.mkdir()
        self.state.mkdir()
        self.calls.write_text("")
        self.daemon_json.write_text('{"live-restore": true}')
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

    def make_backup(self, age_hours: float = 1.0, empty: bool = False) -> Path:
        backup = self.root / "backup.sql.gz"
        backup.write_text("" if empty else "dump")
        stamp = time.time() - age_hours * 3600
        os.utime(backup, (stamp, stamp))
        return backup

    def run(self, *args: str, uid: int = 1000, **extra_env: str) -> subprocess.CompletedProcess:
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.root),
            "STUB_CALLS": str(self.calls),
            "STUB_STATE": str(self.state),
            "STUB_UID": str(uid),
            "LOG_DIR": str(self.log_dir),
            "REBOOT_REQUIRED_FILE": str(self.reboot_file),
            "DOCKER_DAEMON_JSON": str(self.daemon_json),
            "UU_CONF": str(self.root / "no-such-52lem.conf"),
            "UU_LOG": str(self.root / "no-such-uu.log"),
            "LEM_HEALTH_INTERVAL": "0",
            "LEM_HEALTH_TIMEOUT": "1",
            "MIN_FREE_ROOT_MB": "1",
            "MIN_FREE_BOOT_MB": "1",
        }
        env.update(extra_env)
        return subprocess.run(
            [str(self.bin / "bash"), str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            # No controlling terminal, so the P2 "type yes" prompt cannot be answered.
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def calls_text(self) -> str:
        return self.calls.read_text()

    def calls_matching(self, needle: str) -> list:
        return [ln for ln in self.calls_text().splitlines() if needle in ln]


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
    assert not box.calls_matching("apt-get"), box.calls_text()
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


# ---------------------------------------------------------------------------------------------
# --apply guard
# ---------------------------------------------------------------------------------------------


def test_apply_without_root_is_refused_with_exit_3(box: Box) -> None:
    proc = box.run("--apply", uid=1000)
    assert proc.returncode == 3, out(proc)
    assert "must run as root" in out(proc)
    assert not box.calls_matching("apt-get")
    assert not box.log_dir.exists()


def test_apply_as_root_writes_snapshot_and_run_log(box: Box) -> None:
    proc = box.run("--apply", "--phase", "0", uid=0)
    assert proc.returncode == 0, out(proc)
    names = sorted(p.name for p in box.log_dir.iterdir())
    assert any(n.endswith("-before.txt") for n in names), names
    assert any(n.endswith("-run.log") for n in names), names
    before = next(box.log_dir.glob("*-before.txt")).read_text()
    assert "cloudflared\t2026.10.3" in before


# ---------------------------------------------------------------------------------------------
# P1
# ---------------------------------------------------------------------------------------------


def test_p1_upgrades_one_package_at_a_time_in_order(box: Box) -> None:
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 0, out(proc)
    installs = box.calls_matching("apt-get install")
    assert installs == [
        "apt-get install --only-upgrade -y cloudflared",
        "apt-get install --only-upgrade -y gh",
    ]


def test_p1_failed_post_check_stops_and_prints_rollback(box: Box) -> None:
    box.flag("cf_fail_after")
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 1, out(proc)
    assert "ROLLBACK: apt-get install -y --allow-downgrades cloudflared=2026.10.3" in out(proc)
    # The run stopped: gh (next in line) was never upgraded.
    assert not box.calls_matching("-y gh")


def test_p1_failed_post_check_blocks_later_phases(box: Box) -> None:
    box.flag("cf_fail_after")
    proc = box.run("--apply", "--phase", "1,2,3", "--confirm-backup", str(box.make_backup()), "--yes", uid=0)
    assert proc.returncode == 1, out(proc)
    assert "== P2" not in out(proc)
    assert not box.calls_matching("docker-ce")


def test_p1_install_command_failure_prints_rollback(box: Box) -> None:
    proc = box.run("--apply", "--phase", "1", uid=0, STUB_APT_FAIL="cloudflared")
    assert proc.returncode == 1, out(proc)
    assert "ROLLBACK: apt-get install -y --allow-downgrades cloudflared=2026.10.3" in out(proc)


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


def test_p2_refuses_without_backup(box: Box) -> None:
    proc = box.run("--apply", "--phase", "2", "--yes", uid=0)
    assert proc.returncode == 3, out(proc)
    assert "--confirm-backup" in out(proc)
    assert not box.calls_matching("apt-get install")


@pytest.mark.parametrize("kind", ["missing", "empty", "stale"])
def test_p2_refuses_a_bad_backup(box: Box, kind: str) -> None:
    if kind == "missing":
        backup = box.root / "nope"
    elif kind == "empty":
        backup = box.make_backup(empty=True)
    else:
        backup = box.make_backup(age_hours=48)
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(backup), "--yes", uid=0)
    assert proc.returncode == 3, out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_an_empty_backup_directory(box: Box) -> None:
    folder = box.root / "bk"
    folder.mkdir()
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(folder), "--yes", uid=0)
    assert proc.returncode == 3, out(proc)


def test_p2_refuses_without_confirmation(box: Box) -> None:
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(backup), uid=0)
    assert proc.returncode == 3, out(proc)
    assert "no confirmation" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_when_a_container_is_unhealthy(box: Box) -> None:
    box.set_ps(["web_api_blue|Restarting (1) 3 seconds ago"])
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(backup), "--yes", uid=0)
    assert proc.returncode == 3, out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_refuses_when_live_restore_is_off(box: Box) -> None:
    box.daemon_json.write_text('{"live-restore": false}')
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(backup), "--yes", uid=0)
    assert proc.returncode == 3, out(proc)
    assert "live-restore" in out(proc)
    assert not box.calls_matching("apt-get install")


def test_p2_runs_with_backup_and_yes_and_prints_pinned_rollback(box: Box) -> None:
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(backup), "--yes", uid=0)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching("apt-get install --only-upgrade -y docker-ce")
    assert "apt-get install -y --allow-downgrades docker-ce=5:29.9.2" in out(proc)
    assert "P2 post-check passed" in out(proc)


def test_p2_post_check_fails_when_a_container_does_not_come_back(box: Box) -> None:
    (box.state / "ps_after").write_text("cloudflared|Up 1 second\n")
    backup = box.make_backup()
    proc = box.run("--apply", "--phase", "2", "--confirm-backup", str(backup), "--yes", uid=0)
    assert proc.returncode == 1, out(proc)
    assert "web_api_blue" in out(proc)
    assert "ROLLBACK: apt-get install -y --allow-downgrades docker-ce=5:29.9.2" in out(proc)


def test_p2_dry_run_reports_it_would_refuse_but_exits_zero(box: Box) -> None:
    proc = box.run("--phase", "2")
    assert proc.returncode == 0, out(proc)
    assert "WOULD REFUSE" in out(proc)
    assert not box.calls_matching("apt-get")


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
    assert not box.calls_matching("apt-get")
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


def test_p3_reboots_only_when_required_and_asked(box: Box) -> None:
    box.reboot_file.write_text("*** System restart required ***")
    proc = box.run("--apply", "--phase", "3", "--reboot", uid=0)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching("systemctl reboot")
    assert "--phase post" in out(proc)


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
    assert not box.calls_matching("apt-get")


def test_help_exits_zero(box: Box) -> None:
    proc = box.run("--help")
    assert proc.returncode == 0
    assert "Exit codes" in proc.stdout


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
    assert not box.calls_matching("apt-get")


def test_p1_cloudflared_container_tunnel_without_host_unit_passes(box: Box) -> None:
    # The documented deploy runs the tunnel as a container; an inactive host unit is not a failure
    # when it was inactive before the upgrade too.
    box.flag("cf_inactive")
    proc = box.run("--apply", "--phase", "1", uid=0)
    assert proc.returncode == 0, out(proc)
    assert box.calls_matching("apt-get install --only-upgrade -y cloudflared")
