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
  --confirm-backup PATH   P2: an existing, non-empty backup file or directory, newer than 24 h.
  --yes                   P2: skip the typed "yes" prompt (required when there is no terminal).
  --reboot                P3: reboot if /var/run/reboot-required exists (needs --apply).
  --include-cloud-init    Print the manual cloud-init steps. Does nothing else.
  --no-refresh            Apply mode: skip "apt-get update" before the preflight.
  -h, --help              This text.

Environment (all optional): LOG_DIR, LEM_HEALTH_URL, LEM_HEALTH_PORT, LEM_API_PORT,
LEM_HEALTH_CONTAINERS, LEM_HEALTH_TIMEOUT, LEM_HEALTH_INTERVAL, MIN_FREE_ROOT_MB, MIN_FREE_BOOT_MB.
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
  echo "vps_maintenance.sh: piping this script to ${SSH_HOST} (sudo bash -s --${quoted})" >&2
  exec ssh -o BatchMode=yes -- "$SSH_HOST" "sudo bash -s --${quoted}" < "$0"
fi

# ===== box side: from here on the script runs on the Ubuntu host (bash 5) =====================

PHASES="${PHASES#,}"
if [ -z "$PHASES" ]; then
  PHASES="0,1,2,3"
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

have() { command -v "$1" >/dev/null 2>&1; }
is_apply() { [ "$MODE" = "apply" ]; }
has_phase() { case ",${PHASES}," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }
in_list() { case " $2 " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

say() {
  echo "$*"
  if [ -n "$RUN_LOG" ]; then
    echo "$(date -u +%FT%TZ) $*" >>"$RUN_LOG"
  fi
}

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
    "$@"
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
    mkdir -p "$LOG_DIR"
    dpkg-query -W -f='${Package}\t${Version}\n' >"$file" 2>/dev/null || true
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
        if ! $vcmd >/dev/null 2>&1; then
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
    if ! run_change "upgrade ${pkg}" "${APT_ENV[@]}" apt-get install --only-upgrade -y "$pkg"; then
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
backup_is_fresh() { # $1 = path
  local p="$1"
  if [ -d "$p" ]; then
    [ -n "$(ls -A "$p" 2>/dev/null)" ] || return 1
  elif [ -f "$p" ]; then
    [ -s "$p" ] || return 1
  else
    return 1
  fi
  [ -n "$(find "$p" -mmin -1440 -print 2>/dev/null | sed -n 1p)" ]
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

phase2() {
  local pkg todo="" rollback="" old cand held before after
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

  if ! is_apply; then
    say "DRY   would run (only after the three gates below pass): apt-get install --only-upgrade -y${todo}"
  fi

  # Gate (a): a fresh, non-empty backup.
  if [ -z "$BACKUP_PATH" ]; then
    refuse "P2 needs --confirm-backup <path> to an existing, non-empty backup younger than 24 hours"
    return 0
  fi
  if ! backup_is_fresh "$BACKUP_PATH"; then
    refuse "backup ${BACKUP_PATH} is missing, empty, or older than 24 hours"
    return 0
  fi
  say "OK    backup ${BACKUP_PATH} exists, is non-empty and is younger than 24 hours"

  # Gate (b): the box must be healthy before we touch the engine.
  if docker_usable; then
    if [ -n "$(bad_containers)" ]; then
      refuse "containers are unhealthy or restarting; fix them first"
      return 0
    fi
  elif is_apply; then
    refuse "docker is not usable, so container health cannot be verified"
    return 0
  fi
  if is_apply && ! grep -Eq '"live-restore"[[:space:]]*:[[:space:]]*true' "$DOCKER_DAEMON_JSON" 2>/dev/null; then
    refuse "live-restore is not true in ${DOCKER_DAEMON_JSON}; containers would stop with the daemon"
    return 0
  fi

  # Gate (c): a human said yes.
  if is_apply && ! confirm_yes; then
    refuse "no confirmation: type yes at the prompt, or pass --yes when there is no terminal"
    return 0
  fi

  before="$(mktemp)"
  after="$(mktemp)"
  running_names >"$before" || true
  say "INFO  containers running before: $(wc -l <"$before" | tr -d ' ')"

  # shellcheck disable=SC2086  # word-splitting $todo into package names is the point
  if ! run_change "upgrade docker engine family" "${APT_ENV[@]}" apt-get install --only-upgrade -y $todo; then
    say "FAIL  apt-get could not upgrade the docker family"
    say "ROLLBACK: apt-get install -y --allow-downgrades${rollback}"
    note_failed "P2 docker upgrade command failed"
    note_next "roll back with: apt-get install -y --allow-downgrades${rollback}"
    set_exit 1
    rm -f "$before" "$after"
    return 0
  fi

  if is_apply; then
    note_changed "docker family:${todo}"
    running_names >"$after" || true
    say "INFO  container diff (before vs after):"
    diff "$before" "$after" || true
    if [ -n "$(comm -23 "$before" "$after")" ]; then
      say "FAIL  these containers were running before and are not now: $(comm -23 "$before" "$after" | tr '\n' ' ')"
      say "ROLLBACK: apt-get install -y --allow-downgrades${rollback}"
      note_failed "P2 containers missing after the docker upgrade"
      note_next "roll back with: apt-get install -y --allow-downgrades${rollback}"
      set_exit 1
    elif ! wait_health "$LEM_HEALTH_TIMEOUT"; then
      say "FAIL  app health not 200 within ${LEM_HEALTH_TIMEOUT}s after the docker upgrade"
      say "ROLLBACK: apt-get install -y --allow-downgrades${rollback}"
      note_failed "P2 app health after the docker upgrade"
      note_next "roll back with: apt-get install -y --allow-downgrades${rollback}"
      set_exit 1
    else
      say "OK    P2 post-check passed: every container is back and health answers 200"
      say "INFO  rollback if needed later: apt-get install -y --allow-downgrades${rollback}"
    fi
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
    t="08:00"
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
  say "INFO  next unattended-upgrades auto-reboot window: $(next_reboot_window) (from ${UU_CONF})"
  say "INFO  you can simply wait for it"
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
  note_next "after the box is back, run: $0 --apply --phase post   (or --ssh <host> --phase post)"
  say "RUN   systemctl reboot (the connection will drop; nothing else runs after this)"
  print_summary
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
# main
# ---------------------------------------------------------------------------------------------
if is_apply; then
  if [ "$(id -u)" -ne 0 ]; then
    echo "vps_maintenance.sh: --apply must run as root on the box (use sudo, or --ssh from the Mac)." >&2
    echo "Nothing was changed." >&2
    exit 3
  fi
  mkdir -p "$LOG_DIR"
  RUN_LOG="${LOG_DIR}/${STAMP}-run.log"
  : >"$RUN_LOG"
  if [ "$REFRESH" -eq 1 ] && { has_phase 0 || has_phase 1 || has_phase 2; }; then
    say "RUN   refresh package lists: apt-get update -qq"
    if ! apt-get update -qq; then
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
fi
cloud_init_notice
print_summary
exit "$EXIT_CODE"
