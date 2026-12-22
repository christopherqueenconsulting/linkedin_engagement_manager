#!/usr/bin/env bash
# Ordered, safe, idempotent maintenance runner for the Ubuntu 24.04 production VPS (issue #3066).
# Runbook: docs/vps-maintenance.md. Read it before using --apply.
#
#   scripts/ops/vps_maintenance.sh                       dry-run of every phase (changes nothing)
#   sudo scripts/ops/vps_maintenance.sh --apply          run P0..P3 for real, stop at the first failure
#   scripts/ops/vps_maintenance.sh --ssh user@host ...   pipe this same script to a host (Mac side)
#
# Phases (always run in this order): 0 preflight, 1 low-risk third-party, 2 docker engine family,
# 3 reboot decision, post (post-reboot health check; never part of the default run).
#
# Exit codes: 0 ok, 1 a check failed, 2 usage error, 3 refused (a precondition was not met).
#
# Portability: the --ssh launcher below runs on macOS (bash 3.2 / BSD userland), so everything
# before the "box side" marker avoids mapfile, ${var,,}, associative arrays and GNU-only flags.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: vps_maintenance.sh [options]

  --dry-run               Default. Print what would be done; change nothing.
  --apply                 Make changes. Refuses unless run as root (use sudo).
  --phase LIST            Run only these phases: 0,1,2,3,post (comma list or repeat the flag).
  --ssh USER@HOST         Pipe this script to the host: ssh HOST 'sudo bash -s -- ARGS' < script.
  --confirm-backup PATH   P2: a gzip-valid db-*.sql.gz dump, or a directory holding one, younger
                          than 24 h. The path is read ON THE BOX, not on the Mac.
  --yes                   P2: skip the typed "yes" prompt (required when there is no terminal).
  --reboot                P3: reboot if /var/run/reboot-required exists (needs --apply).
  --include-cloud-init    Print the manual cloud-init steps. Does nothing else.
  --no-refresh            Apply mode: skip "apt-get update" before the preflight.
  -h, --help              This text.

Environment (all optional): LEM_HEALTH_URL, LEM_HEALTH_PORT, LEM_API_PORT, LEM_HEALTH_CONTAINERS,
LEM_HEALTH_TIMEOUT, LEM_HEALTH_INTERVAL. In a dry-run these also work: LOG_DIR, MIN_FREE_ROOT_MB,
MIN_FREE_BOOT_MB, REBOOT_REQUIRED_FILE, DOCKER_DAEMON_JSON, UU_CONF, UU_LOG. In --apply mode those
seven gate-related overrides are IGNORED (with a warning), so a stray variable cannot defeat a gate.
Exit codes: 0 ok, 1 a check failed, 2 usage error, 3 refused.
EOF
}

die_usage() {
  echo "vps_maintenance.sh: $1" >&2
  echo "Try --help." >&2
  exit 2
}

# ---------------------------------------------------------------------------------------------
# Argument parsing (Mac-safe: no arrays-of-unknown-length expansion under set -u, no bash 4 forms)
# ---------------------------------------------------------------------------------------------
MODE="dry-run"
PHASES=""
SSH_HOST=""
BACKUP_PATH=""
ASSUME_YES=0
DO_REBOOT=0
INCLUDE_CLOUD_INIT=0
REFRESH=1
SEEN_DRY=0
FORWARD=()

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) SEEN_DRY=1; FORWARD+=("$1"); shift ;;
    --apply) MODE="apply"; FORWARD+=("$1"); shift ;;
    --phase)
      [ $# -ge 2 ] || die_usage "--phase needs a value"
      # Each comma-separated token must be exactly 0, 1, 2, 3 or post.
      for tok in $(printf '%s' "$2" | tr ',' ' '); do
        case "$tok" in
          0 | 1 | 2 | 3 | post) ;;
          *) die_usage "--phase takes 0,1,2,3 or post (got: $2)" ;;
        esac
      done
      [ -n "$2" ] || die_usage "--phase needs a value"
      PHASES="${PHASES},$2"
      FORWARD+=("$1" "$2")
      shift 2
      ;;
    --ssh)
      [ $# -ge 2 ] || die_usage "--ssh needs user@host"
      case "$2" in
        -* | "") die_usage "--ssh value must be a host, not an option (got: $2)" ;;
      esac
      SSH_HOST="$2"
      shift 2
      ;;
    --confirm-backup)
      [ $# -ge 2 ] || die_usage "--confirm-backup needs a path"
      BACKUP_PATH="$2"
      FORWARD+=("$1" "$2")
      shift 2
      ;;
    --yes) ASSUME_YES=1; FORWARD+=("$1"); shift ;;
    --reboot) DO_REBOOT=1; FORWARD+=("$1"); shift ;;
    --include-cloud-init) INCLUDE_CLOUD_INIT=1; FORWARD+=("$1"); shift ;;
    --no-refresh) REFRESH=0; FORWARD+=("$1"); shift ;;
    -h | --help) usage; exit 0 ;;
    *) die_usage "unknown argument: $1" ;;
  esac
done

if [ "$SEEN_DRY" -eq 1 ] && [ "$MODE" = "apply" ]; then
  die_usage "--dry-run and --apply together make no sense"
fi

# ---------------------------------------------------------------------------------------------
# SSH launcher (runs on the Mac). Nothing secret travels on the command line: only the flags above.
# ---------------------------------------------------------------------------------------------
if [ -n "$SSH_HOST" ]; then
  if [ ! -r "$0" ]; then
    die_usage "--ssh needs this script to be run from a file (got: $0)"
  fi
  quoted=""
  for a in ${FORWARD[@]+"${FORWARD[@]}"}; do
    quoted="${quoted} $(printf '%q' "$a")"
  done
  sum=""
  if command -v sha256sum >/dev/null 2>&1; then
    sum="$(sha256sum <"$0" | cut -d' ' -f1)"
  elif command -v shasum >/dev/null 2>&1; then
    sum="$(shasum -a 256 <"$0" | cut -d' ' -f1)"
  fi
  commit="unknown"
  if command -v git >/dev/null 2>&1; then
    here="$(cd "$(dirname "$0")" && pwd)"
    commit="$(git -C "$here" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    if [ -n "$(git -C "$here" status --porcelain -- "$0" 2>/dev/null)" ]; then
      commit="${commit}+MODIFIED"
    fi
    branch="$(git -C "$here" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    if [ "$MODE" = "apply" ] && { [ "$branch" != "main" ] || [ "${commit%+MODIFIED}" != "$commit" ]; }; then
      echo "vps_maintenance.sh: WARNING: --apply from branch '${branch}' at ${commit}; run a clean checkout of main." >&2  # preflight: ok
    fi
  fi
  echo "vps_maintenance.sh: sending ${0} sha256=${sum:-unavailable} git=${commit} to ${SSH_HOST}" >&2
  echo "vps_maintenance.sh: remote command: sudo bash -s --${quoted}" >&2
  exec ssh -o BatchMode=yes -- "$SSH_HOST" "sudo bash -s --${quoted}" < "$0"
fi

# ===== box side: from here on the script runs on the Ubuntu host (bash 5) =====================

PHASES="${PHASES#,}"
if [ -z "$PHASES" ]; then
  PHASES="0,1,2,3"
fi

# Gate-related overrides exist for dry-runs and the unit tests. In --apply mode they are dropped so a
# stray `sudo VAR=... script --apply` cannot defeat a gate. LEM_MAINT_TEST_OVERRIDES=1 is the test seam.
if [ "$MODE" = "apply" ] && [ "${LEM_MAINT_TEST_OVERRIDES:-}" != "1" ]; then
  for v in LOG_DIR MIN_FREE_ROOT_MB MIN_FREE_BOOT_MB REBOOT_REQUIRED_FILE DOCKER_DAEMON_JSON \
    UU_CONF UU_LOG LEM_MAINT_EXPECT_UID; do
    if [ -n "${!v:-}" ]; then
      echo "WARN  ignoring environment override ${v} in --apply mode" >&2
      unset "$v"
    fi
  done
fi

LOG_DIR="${LOG_DIR:-/var/log/lem-maintenance}"
LEM_HEALTH_PORT="${LEM_HEALTH_PORT:-8000}"
LEM_HEALTH_URL="${LEM_HEALTH_URL:-http://127.0.0.1:${LEM_HEALTH_PORT}/health}"
# The prod overlay publishes no host port for the edge, so a host curl usually cannot answer. The
# fallback asks the API containers themselves, the way scripts/deploy.sh color_healthy does.
LEM_API_PORT="${LEM_API_PORT:-8000}"
LEM_HEALTH_CONTAINERS="${LEM_HEALTH_CONTAINERS:-web_api_blue web_api_green}"
LEM_HEALTH_TIMEOUT="${LEM_HEALTH_TIMEOUT:-60}"
LEM_HEALTH_INTERVAL="${LEM_HEALTH_INTERVAL:-3}"
MIN_FREE_ROOT_MB="${MIN_FREE_ROOT_MB:-2048}"
MIN_FREE_BOOT_MB="${MIN_FREE_BOOT_MB:-100}"
REBOOT_REQUIRED_FILE="${REBOOT_REQUIRED_FILE:-/var/run/reboot-required}"
DOCKER_DAEMON_JSON="${DOCKER_DAEMON_JSON:-/etc/docker/daemon.json}"
UU_CONF="${UU_CONF:-/etc/apt/apt.conf.d/52lem-unattended.conf}"
UU_LOG="${UU_LOG:-/var/log/unattended-upgrades/unattended-upgrades.log}"

DOCKER_FAMILY="docker-ce docker-ce-cli docker-ce-rootless-extras containerd.io"
DOCKER_FAMILY="${DOCKER_FAMILY} docker-buildx-plugin docker-compose-plugin"
THIRD_PARTY="${DOCKER_FAMILY} cloudflared cloudflare-warp gh tailscale monarx-agent monarx"
LOW_RISK="cloudflared gh cloudflare-warp tailscale monarx-agent"

# NEEDRESTART_MODE=l lists what needs a restart instead of restarting services behind our back.
APT_ENV=(env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l)
# --no-remove: never let a dependency change delete a package. --force-confold: keep local config
# files instead of stopping at a dpkg conffile prompt nobody can answer.
APT_INSTALL=(apt-get install --only-upgrade -y --no-remove -o Dpkg::Options::=--force-confold)

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_LOG=""
SNAPSHOT_DONE=0
EXIT_CODE=0
CHANGED=""
FAILED=""
NEXT=""
UPG_CACHE=""
UPG_LOADED=0
PRE_CF_UNIT=0
PRE_CF_OK=0
TEE_PID=""

have() { command -v "$1" >/dev/null 2>&1; }
is_apply() { [ "$MODE" = "apply" ]; }
has_phase() { case ",${PHASES}," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }
in_list() { case " $2 " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

# In apply mode all stdout and stderr (ours and every child's) is teed into the run log, so say
# only prints.
say() { echo "$*"; }

note_changed() { CHANGED="${CHANGED}${CHANGED:+$'\n'}  - $1"; }
note_failed() { FAILED="${FAILED}${FAILED:+$'\n'}  - $1"; }
note_next() { NEXT="${NEXT}${NEXT:+$'\n'}  - $1"; }

# set_exit CODE: the FIRST non-zero code wins, so the summary names the original problem.
set_exit() {
  if [ "$EXIT_CODE" -eq 0 ]; then
    EXIT_CODE="$1"
  fi
}

# run_change DESCRIPTION CMD...: dry-run prints, apply logs then runs. Returns the command's status.
run_change() {
  local desc="$1"
  shift
  if is_apply; then
    say "RUN   ${desc}: $*"
    "$@" </dev/null
  else
    say "DRY   would run: $*   (${desc})"
  fi
}

pkg_installed() {
  local s
  s="$(dpkg-query -W -f='${Status}' "$1" 2>/dev/null || true)"
  case "$s" in *"install ok installed"*) return 0 ;; *) return 1 ;; esac
}

pkg_version() { dpkg-query -W -f='${Version}' "$1" 2>/dev/null || true; }

# apt list --upgradable lines look like: name/suite VERSION arch [upgradable from: OLD]
load_upgradable() {
  if [ "$UPG_LOADED" -eq 0 ]; then
    UPG_CACHE="$(apt list --upgradable 2>/dev/null | grep '/' || true)"
    UPG_LOADED=1
  fi
}

upgradable_names() {
  load_upgradable
  printf '%s\n' "$UPG_CACHE" | sed -n 's#^\([^/ ][^/ ]*\)/.*#\1#p'
}

candidate_version() {
  load_upgradable
  printf '%s\n' "$UPG_CACHE" | awk -F'[/ ]+' -v p="$1" '$1 == p { print $3; exit }'
}

is_upgradable() { grep -qx -- "$1" <<<"$(upgradable_names)"; }

held_packages() { apt-mark showhold 2>/dev/null || true; }

docker_usable() { have docker && docker ps >/dev/null 2>&1; }

# One call shape everywhere, so the stubs and the parsing stay simple: name|status per line.
docker_ps() { docker ps --format '{{.Names}}|{{.Status}}' 2>/dev/null || true; }
running_names() { docker_ps | cut -d'|' -f1 | sort; }
bad_containers() { docker_ps | grep -E '\(unhealthy\)|Restarting' || true; }

health_once() {
  local c
  if have curl && curl -fsS --max-time 5 -o /dev/null "$LEM_HEALTH_URL" >/dev/null 2>&1; then
    return 0
  fi
  if docker_usable; then
    for c in $LEM_HEALTH_CONTAINERS; do
      if docker exec "$c" curl -fsS --max-time 5 -o /dev/null \
        "http://localhost:${LEM_API_PORT}/health" >/dev/null 2>&1; then
        return 0
      fi
    done
  fi
  return 1
}

wait_health() { # $1 = timeout seconds
  local waited=0
  while true; do
    if health_once; then
      return 0
    fi
    # An interval of 0 (or less) means "try once": the loop could never reach the timeout.
    if [ "$waited" -ge "$1" ] || [ "$LEM_HEALTH_INTERVAL" -le 0 ]; then
      return 1
    fi
    sleep "$LEM_HEALTH_INTERVAL"
    waited=$((waited + LEM_HEALTH_INTERVAL))
  done
}

# The tunnel may run as the host systemd unit or as the compose `cloudflared` container (the
# documented deploy runs it as a container), so either one counts as "the tunnel is running".
cloudflared_unit_active() { have systemctl && systemctl is-active --quiet cloudflared 2>/dev/null; }

cloudflared_ok() {
  if cloudflared_unit_active; then
    return 0
  fi
  if docker_usable && grep -q 'cloudflared' <<<"$(running_names)"; then
    return 0
  fi
  return 1
}

tailscale_ok() { have tailscale && tailscale status >/dev/null 2>&1; }

free_mb() { df -Pm "$1" 2>/dev/null | awk 'NR == 2 { print $4 }'; }

take_snapshot() {
  local file="${LOG_DIR}/${STAMP}-before.txt"
  if [ "$SNAPSHOT_DONE" -eq 1 ]; then
    return 0
  fi
  SNAPSHOT_DONE=1
  if is_apply; then
    # umask 077 only inside this subshell: children such as dpkg must keep their own umask.
    # noclobber (set -C) makes the write fail instead of following a pre-planted file or symlink.
    ( umask 077; set -C; dpkg-query -W -f='${Package}\t${Version}\n' >"$file" ) 2>/dev/null </dev/null || true
    say "INFO  before-snapshot of all package versions written to ${file}"
  else
    say "DRY   would write the before-snapshot of all package versions to ${file}"
  fi
}

# ---------------------------------------------------------------------------------------------
# P0 preflight (read-only)
# ---------------------------------------------------------------------------------------------
phase0() {
  local held bad cand group_ubuntu group_third group_held name uu
  say "== P0 preflight (read-only) =="

  local root_free boot_free
  root_free="$(free_mb /)"
  boot_free="$(free_mb /boot)"
  if [ -n "$root_free" ] && [ "$root_free" -lt "$MIN_FREE_ROOT_MB" ]; then
    say "FAIL  disk: / has ${root_free} MB free (need ${MIN_FREE_ROOT_MB})"
    note_failed "P0 / is nearly full (${root_free} MB free)"
    set_exit 1
  else
    say "OK    disk: / has ${root_free:-unknown} MB free"
  fi
  if [ -n "$boot_free" ] && [ "$boot_free" -lt "$MIN_FREE_BOOT_MB" ]; then
    say "FAIL  disk: /boot has ${boot_free} MB free (need ${MIN_FREE_BOOT_MB})"
    note_failed "P0 /boot is nearly full (${boot_free} MB free)"
    set_exit 1
  else
    say "OK    disk: /boot has ${boot_free:-unknown} MB free"
  fi

  held="$(held_packages)"
  if [ -n "$held" ]; then
    say "INFO  held packages: $(printf '%s' "$held" | tr '\n' ' ')"
  else
    say "INFO  held packages: none"
  fi

  group_ubuntu=""
  group_third=""
  group_held=""
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    cand="$(candidate_version "$name")"
    if in_list "$name" "$(printf '%s' "$held" | tr '\n' ' ')"; then
      group_held="${group_held}  ${name} -> ${cand}"$'\n'
    elif in_list "$name" "$THIRD_PARTY"; then
      group_third="${group_third}  ${name} -> ${cand}"$'\n'
    else
      group_ubuntu="${group_ubuntu}  ${name} -> ${cand}"$'\n'
    fi
  done < <(upgradable_names)
  say "INFO  upgradable, Ubuntu:"
  printf '%s' "${group_ubuntu:-  (none)$'\n'}"
  say "INFO  upgradable, third-party (manual, never unattended):"
  printf '%s' "${group_third:-  (none)$'\n'}"
  say "INFO  upgradable, held:"
  printf '%s' "${group_held:-  (none)$'\n'}"
  if in_list cloud-init "$(printf '%s' "$held" | tr '\n' ' ')"; then
    cand="$(candidate_version cloud-init)"
    say "INFO  cloud-init: held, candidate ${cand:-none}, see docs/vps-maintenance.md (this script never touches it)"
  fi

  if [ -e "$REBOOT_REQUIRED_FILE" ]; then
    say "INFO  reboot required: YES (${REBOOT_REQUIRED_FILE} exists)"
  else
    say "INFO  reboot required: no"
  fi

  if [ -r "$UU_LOG" ]; then
    uu="$(grep -E 'All upgrades installed|No packages found|ERROR' "$UU_LOG" 2>/dev/null |
      tail -n 3 || true)"
    say "INFO  last unattended-upgrades lines: ${uu:-none matched}"
  else
    say "SKIP  unattended-upgrades log not readable (${UU_LOG})"
  fi

  if docker_usable; then
    bad="$(bad_containers)"
    if [ -n "$bad" ]; then
      say "FAIL  containers unhealthy or restarting:"
      printf '%s\n' "$bad"
      note_failed "P0 unhealthy or restarting containers"
      set_exit 1
    else
      say "OK    containers: none unhealthy or restarting ($(running_names | wc -l | tr -d ' ') running)"
    fi
  else
    say "SKIP  containers: docker not usable by this user (needs root or the docker group)"
  fi

  if health_once; then
    say "OK    app health answers 200"
  elif have curl || docker_usable; then
    say "FAIL  app health did not answer 200 (url ${LEM_HEALTH_URL}, then docker exec on: ${LEM_HEALTH_CONTAINERS})"
    note_failed "P0 app health check"
    set_exit 1
  else
    say "SKIP  app health: neither curl nor docker available"
  fi

  if pkg_installed cloudflared || have cloudflared; then
    if cloudflared_ok; then
      say "OK    cloudflared service active"
    else
      say "FAIL  cloudflared is installed but the service is not active"
      note_failed "P0 cloudflared not running"
      set_exit 1
    fi
  else
    say "SKIP  cloudflared: not installed as a host package"
  fi

  if have tailscale; then
    if tailscale_ok; then
      say "OK    tailscale up"
    else
      say "FAIL  tailscale status failed"
      note_failed "P0 tailscale down"
      set_exit 1
    fi
  else
    say "SKIP  tailscale: not installed"
  fi

  take_snapshot
}

# ---------------------------------------------------------------------------------------------
# P1 low-risk third-party packages, one at a time
# ---------------------------------------------------------------------------------------------
version_cmd_for() {
  case "$1" in
    gh) echo "gh --version" ;;
    cloudflare-warp) echo "warp-cli --version" ;;
    monarx-agent) echo "monarx-agent --version" ;;
    *) echo "" ;;
  esac
}

# postcheck_pkg PKG: 0 when the package still looks healthy after its upgrade.
postcheck_pkg() {
  local pkg="$1" vcmd bin
  local -a vparts
  case "$pkg" in
    cloudflared)
      # Demand only what was true before the upgrade: the host unit if it was active, else the
      # tunnel container if that was running. Upgrading the host package cannot stop a container.
      if [ "$PRE_CF_UNIT" -eq 1 ] && ! cloudflared_unit_active; then
        say "FAIL  post-check: systemctl is-active cloudflared is not active"
        return 1
      fi
      if [ "$PRE_CF_UNIT" -eq 0 ] && [ "$PRE_CF_OK" -eq 1 ] && ! cloudflared_ok; then
        say "FAIL  post-check: the cloudflared tunnel is no longer running"
        return 1
      fi
      if ! wait_health "$LEM_HEALTH_TIMEOUT"; then
        say "FAIL  post-check: app health not 200 within ${LEM_HEALTH_TIMEOUT}s"
        return 1
      fi
      return 0
      ;;
    tailscale)
      if ! tailscale_ok; then
        say "FAIL  post-check: tailscale status exited non-zero"
        return 1
      fi
      return 0
      ;;
    *)
      vcmd="$(version_cmd_for "$pkg")"
      bin="${vcmd%% *}"
      if [ -n "$bin" ] && have "$bin"; then
        read -r -a vparts <<<"$vcmd"
        if ! "${vparts[@]}" >/dev/null 2>&1; then
          say "FAIL  post-check: ${vcmd} failed"
          return 1
        fi
        return 0
      fi
      # No known binary on PATH: fall back to "dpkg still says installed".
      if ! pkg_installed "$pkg"; then
        say "FAIL  post-check: dpkg no longer reports ${pkg} as installed"
        return 1
      fi
      return 0
      ;;
  esac
}

phase1() {
  local pkg old cand held
  say "== P1 low-risk third-party, one at a time =="
  take_snapshot
  held="$(held_packages | tr '\n' ' ')"
  for pkg in $LOW_RISK; do
    if ! pkg_installed "$pkg"; then
      say "SKIP  ${pkg}: not installed"
      continue
    fi
    if in_list "$pkg" "$held"; then
      say "SKIP  ${pkg}: held"
      continue
    fi
    if ! is_upgradable "$pkg"; then
      say "OK    ${pkg}: already current"
      continue
    fi
    old="$(pkg_version "$pkg")"
    cand="$(candidate_version "$pkg")"
    say "INFO  ${pkg}: ${old} -> ${cand}"
    if [ "$pkg" = "cloudflared" ]; then
      PRE_CF_UNIT=0
      PRE_CF_OK=0
      if cloudflared_unit_active; then PRE_CF_UNIT=1; fi
      if cloudflared_ok; then PRE_CF_OK=1; fi
    fi
    if ! run_change "upgrade ${pkg}" "${APT_ENV[@]}" "${APT_INSTALL[@]}" "$pkg"; then
      say "FAIL  apt-get could not upgrade ${pkg}"
      say "ROLLBACK: apt-get install -y --allow-downgrades ${pkg}=${old}"
      note_failed "P1 ${pkg} upgrade command failed"
      note_next "check apt output above; to go back: apt-get install -y --allow-downgrades ${pkg}=${old}"
      set_exit 1
      return 0
    fi
    if is_apply; then
      note_changed "${pkg} ${old} -> $(pkg_version "$pkg")"
      if ! postcheck_pkg "$pkg"; then
        say "ROLLBACK: apt-get install -y --allow-downgrades ${pkg}=${old}"
        note_failed "P1 ${pkg} post-check failed"
        note_next "roll back with: apt-get install -y --allow-downgrades ${pkg}=${old}"
        set_exit 1
        return 0
      fi
      say "OK    ${pkg}: post-check passed"
    fi
  done
}

# ---------------------------------------------------------------------------------------------
# P2 docker engine family (gated)
# ---------------------------------------------------------------------------------------------
# A backup counts only if it is a gzip-valid database dump younger than 24 hours. For a directory
# that means a non-empty db-*.sql.gz inside it (the newest by name; scripts/backup.sh stamps the
# name), so a chrome-profile archive, a touched empty file or a rotated log never qualifies.
backup_is_fresh() { # $1 = path, read on THIS host
  local p="$1" f
  if [ -d "$p" ]; then
    f="$(find "$p" -maxdepth 1 -type f -name 'db-*.sql.gz' -size +0 -mmin -1440 -print 2>/dev/null |
      sort | tail -n 1)"
    [ -n "$f" ] || return 1
  elif [ -f "$p" ]; then
    [ -s "$p" ] || return 1
    [ -n "$(find "$p" -maxdepth 0 -mmin -1440 -print 2>/dev/null)" ] || return 1
    f="$p"
  else
    return 1
  fi
  gzip -t "$f" 2>/dev/null
}

confirm_yes() {
  local answer=""
  if [ "$ASSUME_YES" -eq 1 ]; then
    return 0
  fi
  # No terminal (for example over ssh with the script on stdin) means no way to ask: refuse.
  if ! { : </dev/tty; } 2>/dev/null; then
    return 1
  fi
  printf 'Upgrade the Docker engine family now? Type yes to continue: ' >/dev/tty
  read -r answer </dev/tty || true
  [ "$answer" = "yes" ]
}

refuse() { # $1 = message
  if is_apply; then
    say "REFUSED $1"
    note_failed "refused: $1"
    set_exit 3
  else
    say "WOULD REFUSE $1"
    note_next "$1"
  fi
}

# Major part of a Debian version: "5:29.9.2-1~ubuntu" -> 29 (epoch and the rest dropped).
version_major() {
  local v="${1#*:}"
  echo "${v%%[.-]*}"
}

RECOVERY_CMD="cd /opt/lem && sudo ./scripts/compose.sh up -d"

p2_failure_notes() { # $1 = rollback args, $2 = what failed
  say "ROLLBACK: apt-get install -y --allow-downgrades${1}"
  say "RECOVER: ${RECOVERY_CMD}   then check: docker ps ; curl health URL"
  note_failed "P2 ${2}"
  note_next "roll back with: apt-get install -y --allow-downgrades${1}"
  note_next "bring the stack back: ${RECOVERY_CMD}, then docker ps and the health URL"
  set_exit 1
}

phase2() {
  local pkg todo="" rollback="" old cand held before after lr hint gate_bad=0 om cm
  say "== P2 docker engine family (gated) =="
  take_snapshot
  held="$(held_packages | tr '\n' ' ')"
  for pkg in $DOCKER_FAMILY; do
    if pkg_installed "$pkg" && is_upgradable "$pkg" && ! in_list "$pkg" "$held"; then
      old="$(pkg_version "$pkg")"
      cand="$(candidate_version "$pkg")"
      say "INFO  ${pkg}: ${old} -> ${cand}"
      todo="${todo} ${pkg}"
      rollback="${rollback} ${pkg}=${old}"
    fi
  done
  if [ -z "$todo" ]; then
    say "OK    no docker engine package is installed and upgradable"
    return 0
  fi

  # Read-only simulation, in both modes, so collateral installs and removals are visible first.
  say "INFO  simulation (apt-get -s), what apt would install or remove:"
  # shellcheck disable=SC2086  # word-splitting $todo into package names is the point
  apt-get -s install --only-upgrade --no-remove $todo </dev/null 2>&1 | grep -E '^(Inst|Remv)' || true
  if ! is_apply; then
    say "DRY   would run (only after the four gates below pass): ${APT_INSTALL[*]}${todo}"
    say "DRY   the four gates are checked below in dry-run too, except the typed yes"
  fi

  # Gate 1: the RUNNING daemon has live-restore (docker info), and the docker-ce major is unchanged.
  if docker_usable; then
    lr="$(docker info --format '{{.LiveRestoreEnabled}}' 2>/dev/null || true)"
    hint="no"
    if grep -Eq '"live-restore"[[:space:]]*:[[:space:]]*true' "$DOCKER_DAEMON_JSON" 2>/dev/null; then
      hint="yes"
    fi
    say "INFO  daemon.json says live-restore true: ${hint} (a hint only; docker info is the gate)"
    if [ "$lr" = "true" ]; then
      say "OK    gate 1: docker info reports LiveRestoreEnabled=true"
    else
      refuse "gate 1: docker info reports LiveRestoreEnabled=${lr:-unknown}; containers would stop with the daemon (see the runbook, live-restore)"  # preflight: ok
      gate_bad=1
    fi
    if in_list docker-ce "$todo"; then
      om="$(version_major "$(pkg_version docker-ce)")"
      cm="$(version_major "$(candidate_version docker-ce)")"
      if [ "$om" != "$cm" ]; then
        refuse "gate 1: docker-ce major version changes (${om} -> ${cm}); live-restore does not cover that, plan an outage"  # preflight: ok
        gate_bad=1
      fi
    fi
  elif is_apply; then
    refuse "gate 1: docker is not usable, so live-restore and container health cannot be verified"
    gate_bad=1
  else
    say "SKIP  gates 1 and 2: docker not usable by this user"
  fi
  if is_apply && [ "$gate_bad" -eq 1 ]; then return 0; fi

  # Gate 2: the box must be healthy before we touch the engine.
  if docker_usable; then
    if [ -n "$(bad_containers)" ]; then
      refuse "gate 2: containers are unhealthy or restarting; fix them first"
      gate_bad=1
    else
      say "OK    gate 2: no container is unhealthy or restarting"
    fi
  fi
  if is_apply && [ "$gate_bad" -eq 1 ]; then return 0; fi

  # Gate 3: a fresh, valid database dump (read on this host).
  if [ -z "$BACKUP_PATH" ]; then
    refuse "gate 3: P2 needs --confirm-backup <path>: a gzip-valid db-*.sql.gz dump (or a directory holding one) younger than 24 hours, on this host"  # preflight: ok
    gate_bad=1
  elif ! backup_is_fresh "$BACKUP_PATH"; then
    refuse "gate 3: ${BACKUP_PATH} holds no gzip-valid, non-empty db-*.sql.gz dump younger than 24 hours"
    gate_bad=1
  else
    say "OK    gate 3: ${BACKUP_PATH} holds a gzip-valid dump younger than 24 hours"
  fi
  if is_apply && [ "$gate_bad" -eq 1 ]; then return 0; fi

  # Gate 4: the operator said yes (typed at a terminal, or --yes when there is none).
  if is_apply && ! confirm_yes; then
    refuse "gate 4: no confirmation: type yes at the prompt, or pass --yes when there is no terminal"
    return 0
  fi
  if ! is_apply; then
    return 0
  fi

  before="$(mktemp)"
  after="$(mktemp)"
  running_names >"$before" || true
  say "INFO  containers running before: $(wc -l <"$before" | tr -d ' ')"

  # shellcheck disable=SC2086  # word-splitting $todo into package names is the point
  if ! run_change "upgrade docker engine family" "${APT_ENV[@]}" "${APT_INSTALL[@]}" $todo; then
    say "FAIL  apt-get could not upgrade the docker family"
    p2_failure_notes "$rollback" "docker upgrade command failed"
    rm -f "$before" "$after"
    return 0
  fi

  note_changed "docker family:${todo}"
  running_names >"$after" || true
  say "INFO  container diff (before vs after):"
  diff "$before" "$after" || true
  if [ -n "$(comm -23 "$before" "$after")" ]; then
    say "FAIL  these containers were running before and are not now: $(comm -23 "$before" "$after" | tr '\n' ' ')"
    p2_failure_notes "$rollback" "containers missing after the docker upgrade"
  elif ! wait_health "$LEM_HEALTH_TIMEOUT"; then
    say "FAIL  app health not 200 within ${LEM_HEALTH_TIMEOUT}s after the docker upgrade"
    p2_failure_notes "$rollback" "app health after the docker upgrade"
  else
    say "OK    P2 post-check passed: every container is back and health answers 200"
    say "INFO  rollback if needed later: apt-get install -y --allow-downgrades${rollback}"
  fi
  rm -f "$before" "$after"
}

# ---------------------------------------------------------------------------------------------
# P3 reboot decision
# ---------------------------------------------------------------------------------------------
next_reboot_window() {
  local t now_min tgt_min day
  t="$(sed -n 's/^[[:space:]]*Unattended-Upgrade::Automatic-Reboot-Time[[:space:]]*"\([0-9:]*\)".*/\1/p' \
    "$UU_CONF" 2>/dev/null | tail -n 1 || true)"
  if [ -z "$t" ]; then
    echo "unknown (could not read Automatic-Reboot-Time from ${UU_CONF}; confirm with: grep -H Automatic-Reboot /etc/apt/apt.conf.d/*)"  # preflight: ok
    return 0
  fi
  now_min=$((10#$(date -u +%H) * 60 + 10#$(date -u +%M)))
  tgt_min=$((10#${t%%:*} * 60 + 10#${t##*:}))
  if [ "$now_min" -lt "$tgt_min" ]; then
    day="$(date -u +%F)"
  else
    day="$(date -u -d 'tomorrow' +%F)"
  fi
  echo "${day} ${t} UTC"
}

phase3() {
  say "== P3 reboot decision =="
  if [ ! -e "$REBOOT_REQUIRED_FILE" ]; then
    say "OK    no reboot required"
    return 0
  fi
  say "INFO  reboot required; packages: $(tr '\n' ' ' <"${REBOOT_REQUIRED_FILE}.pkgs" 2>/dev/null || echo unknown)"
  say "INFO  next unattended-upgrades auto-reboot window: $(next_reboot_window)"
  say "INFO  if the window is known you can simply wait for it"
  if [ "$DO_REBOOT" -ne 1 ]; then
    note_next "reboot is pending: wait for the window above, or re-run with --apply --phase 3 --reboot"
    return 0
  fi
  if [ "$EXIT_CODE" -ne 0 ]; then
    refuse "an earlier phase failed or was refused in this run; not rebooting"
    return 0
  fi
  if ! is_apply; then
    say "DRY   would run: systemctl reboot   (only with --apply)"
    return 0
  fi
  if ! health_once; then
    refuse "app health is not 200 right now; not rebooting a sick box"
    return 0
  fi
  note_changed "reboot requested"
  note_next "after the box is back, run: scripts/ops/vps_maintenance.sh --apply --phase post   (from the Mac: scripts/ops/vps_maintenance.sh --ssh <host> --apply --phase post)"  # preflight: ok
  say "RUN   systemctl reboot (the connection will drop; nothing else runs after this)"
  print_summary
  stop_logging
  systemctl reboot
  exit 0
}

# ---------------------------------------------------------------------------------------------
# post: post-reboot health check
# ---------------------------------------------------------------------------------------------
phase_post() {
  local ok=1 bad failed_units
  say "== post: post-reboot health check =="
  if docker_usable; then
    bad="$(bad_containers)"
    if [ -n "$bad" ] || [ -z "$(running_names)" ]; then
      say "FAIL  containers: none running, or some unhealthy/restarting"
      ok=0
    else
      say "OK    containers up"
    fi
  else
    say "FAIL  containers: docker not usable"
    ok=0
  fi
  if wait_health "$LEM_HEALTH_TIMEOUT"; then
    say "OK    app health 200"
  else
    say "FAIL  app health not 200 within ${LEM_HEALTH_TIMEOUT}s"
    ok=0
  fi
  if pkg_installed cloudflared || have cloudflared; then
    if cloudflared_ok; then say "OK    cloudflared active"; else say "FAIL  cloudflared not active"; ok=0; fi
  else
    say "SKIP  cloudflared not installed as a host package"
  fi
  if have tailscale; then
    if tailscale_ok; then say "OK    tailscale up"; else say "FAIL  tailscale status failed"; ok=0; fi
  else
    say "SKIP  tailscale not installed"
  fi
  if have systemctl; then
    failed_units="$(systemctl --failed --no-legend --plain 2>/dev/null | sed '/^$/d' || true)"
    if [ -n "$failed_units" ]; then
      say "FAIL  failed systemd units:"
      printf '%s\n' "$failed_units"
      ok=0
    else
      say "OK    no failed systemd units"
    fi
  fi
  if [ "$ok" -eq 1 ]; then
    say "POST-REBOOT CHECK: PASS"
  else
    say "POST-REBOOT CHECK: FAIL"
    note_failed "post-reboot check failed"
    set_exit 1
  fi
}

# ---------------------------------------------------------------------------------------------
# cloud-init: held on purpose; the owner has not decided. Report only.
# ---------------------------------------------------------------------------------------------
cloud_init_notice() {
  say "== cloud-init (held; report only) =="
  say "cloud-init is held and this script never unholds it. See docs/vps-maintenance.md."
  if [ "$INCLUDE_CLOUD_INIT" -eq 1 ]; then
    cat <<'EOF'
--include-cloud-init: these are the MANUAL steps. This script runs none of them.
  1. Read docs/vps-maintenance.md, section "cloud-init", and get the owner's decision first.
  2. apt-mark unhold cloud-init
  3. apt-get install --only-upgrade cloud-init
  4. cloud-init status --wait    (expect: status: done)
  5. apt-mark hold cloud-init    (put the hold back)
EOF
  fi
}

print_summary() {
  echo
  echo "== summary (${MODE}) =="
  echo "changed:"
  echo "${CHANGED:-  (nothing)}"
  echo "failed:"
  echo "${FAILED:-  (nothing)}"
  echo "next:"
  echo "${NEXT:-  (nothing)}"
  if [ -n "$RUN_LOG" ]; then
    echo "log: ${RUN_LOG}"
  fi
  echo "exit code: ${EXIT_CODE}"
}

# ---------------------------------------------------------------------------------------------
# apply-mode plumbing: log directory, run log, signal handling
# ---------------------------------------------------------------------------------------------
refuse_start() {
  echo "vps_maintenance.sh: $1" >&2
  echo "Nothing was changed." >&2
  exit 3
}

# The log directory holds the full package inventory, and root writes into it, so it must be a
# real directory owned by root (never a symlink another user planted), mode 0750.
prepare_log_dir() {
  local want_uid="${LEM_MAINT_EXPECT_UID:-0}" owner
  if [ -L "$LOG_DIR" ]; then
    refuse_start "LOG_DIR ${LOG_DIR} is a symlink; refusing to write through it."
  fi
  if [ -e "$LOG_DIR" ] && [ ! -d "$LOG_DIR" ]; then
    refuse_start "LOG_DIR ${LOG_DIR} exists and is not a directory."
  fi
  if [ -d "$LOG_DIR" ]; then
    owner="$(stat -c %u "$LOG_DIR" 2>/dev/null || echo unknown)"
    if [ "$owner" != "$want_uid" ]; then
      refuse_start "LOG_DIR ${LOG_DIR} is owned by uid ${owner}, not ${want_uid}; refusing to write there as root."
    fi
  else
    # shellcheck disable=SC2174  # -m on the deepest directory only is intended: parents exist
    ( umask 077; mkdir -m 0750 -p "$LOG_DIR" ) || refuse_start "cannot create LOG_DIR ${LOG_DIR}."
  fi
  chmod 0750 "$LOG_DIR"
}

# All output (ours and every child's) goes to the run log as well as the terminal. tee ignores
# write errors on the terminal side, so a dropped ssh session never stops the log or the children.
start_logging() {
  RUN_LOG="${LOG_DIR}/${STAMP}-run.log"
  ( umask 077; set -C; : >"$RUN_LOG" ) || refuse_start "cannot create ${RUN_LOG} (already exists?)."
  # Ignored signals are inherited by apt, dpkg and tee: a hangup or a closed pipe from a dropped
  # connection must not kill a package step halfway.
  trap '' HUP PIPE
  exec > >(tee --output-error=warn -a "$RUN_LOG") 2>&1
  TEE_PID=$!
}

stop_logging() {
  if [ -n "$TEE_PID" ]; then
    exec >&- 2>&-
    wait "$TEE_PID" 2>/dev/null || true
    TEE_PID=""
  fi
}

# ---------------------------------------------------------------------------------------------
# main (a function, so bash has parsed the whole script before any child runs; the script arrives
# on stdin under `bash -s`, and a child that read stdin could otherwise swallow the rest of it)
# ---------------------------------------------------------------------------------------------
main() {
  local ph
  if is_apply; then
    if [ "$(id -u)" -ne 0 ]; then
      echo "vps_maintenance.sh: --apply must run as root on the box (use sudo, or --ssh from the Mac)." >&2
      echo "Nothing was changed." >&2
      exit 3
    fi
    prepare_log_dir
    start_logging
    exec </dev/null
    say "vps_maintenance.sh: APPLY run ${STAMP}, run log ${RUN_LOG}"
    if [ "$REFRESH" -eq 1 ] && { has_phase 0 || has_phase 1 || has_phase 2; }; then
      say "RUN   refresh package lists: apt-get update -qq"
      if ! apt-get update -qq </dev/null; then
        say "FAIL  apt-get update failed; the upgradable list would be stale"
        note_failed "apt-get update failed"
        set_exit 1
      fi
    fi
  else
    echo "vps_maintenance.sh: DRY-RUN. Nothing will be changed. Re-run with --apply (as root) to act."
    if [ "$(id -u)" -ne 0 ]; then
      echo "note: not root, so checks that need root (docker without the group, some logs) are skipped."
    fi
  fi

  for ph in 0 1 2 3 post; do
    # Apply stops at the first failure. A dry-run changes nothing, so it keeps going to show the plan.
    if is_apply && [ "$EXIT_CODE" -ne 0 ]; then
      break
    fi
    if ! has_phase "$ph"; then
      continue
    fi
    case "$ph" in
      0) phase0 ;;
      1) phase1 ;;
      2) phase2 ;;
      3) phase3 ;;
      post) phase_post ;;
    esac
  done

  if [ "$EXIT_CODE" -ne 0 ] && is_apply; then
    note_next "fix the failure above and re-run; later phases did not run"
    note_next "if a package step was cut off: dpkg --audit ; dpkg --configure -a ; apt-get -f install ; then re-run --phase 0"  # preflight: ok
  fi
  cloud_init_notice
  print_summary
  stop_logging
  exit "$EXIT_CODE"
}

main
