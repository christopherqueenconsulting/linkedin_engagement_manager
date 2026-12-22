#!/usr/bin/env bash
# Update health check for the Ubuntu 24.04 production VPS (issue #3070, follows #3066).
# Runbook: docs/vps-maintenance.md, section "Update health check".
#
# Read-only and needs no root: it never installs, removes, holds, restarts or reboots anything and
# never calls sudo. It warns (exit 1, one WARN line on stderr per finding) when
#   1. upgradable packages have been pending for more than PENDING_MAX_DAYS days (default 7),
#   2. /var/run/reboot-required has existed for more than REBOOT_MAX_DAYS days (default 2),
#   3. the unattended-upgrades log shows ERROR lines in the last UU_ERROR_DAYS days (default 7).
# A fact it cannot establish is reported UNKNOWN (stderr) and is never counted as OK.
#
# Evidence used, all readable without root:
#   1. `apt list --upgradable` (the pending set) and `apt-mark showhold` (held packages are listed
#      but not counted: a hold is a decision, not a neglected update). apt prints no dates, so the
#      AGE comes from a first-seen file this script keeps (see --record). Without a record that
#      proves a package is older than the limit, or provably newer, its age is UNKNOWN.
#   2. The mtime of /var/run/reboot-required (the file update-notifier-common writes).
#   3. /var/log/unattended-upgrades/unattended-upgrades.log, dated lines whose level is ERROR or
#      CRITICAL. On Ubuntu that directory is often root-only: unreadable means UNKNOWN.
#   Printed as INFO only: mtimes of the apt stamps in /var/lib/apt/periodic (index refresh and
#   last unattended run), so a reader can see whether the pending list itself is fresh.
#
#   scripts/ops/update_health_check.sh             check and print; writes nothing
#   scripts/ops/update_health_check.sh --record    the same, then update the first-seen file
#
# --record is the ONLY write: one small file in this script's own state directory (root:
# /var/lib/lem-update-health, anyone else: $XDG_STATE_HOME or ~/.local/state). It never touches
# the system. Run --record on a schedule (the weekly lem-update-report), so ages build up.
#
# Exit codes: 0 every check OK, 1 at least one WARN, 2 usage error, 4 no WARN but at least one
# UNKNOWN (never reported as 0).
#
# Environment (all optional; also the unit-test seams): PENDING_MAX_DAYS, REBOOT_MAX_DAYS,
# UU_ERROR_DAYS, REBOOT_REQUIRED_FILE, UU_LOG, APT_PERIODIC_DIR, UPDATE_HEALTH_STATE_FILE,
# UPDATE_HEALTH_NOW (epoch seconds, for tests). Linux only (GNU date and stat).
set -uo pipefail

usage() {
  cat <<'EOF'
Usage: update_health_check.sh [--record] [-h|--help]

  (no flag)   Read-only check. Writes nothing.
  --record    After checking, update the first-seen file of pending packages (the only write).

Warns (exit 1) when upgradable packages are pending more than 7 days, /var/run/reboot-required
is older than 2 days, or the unattended-upgrades log shows errors. A fact it cannot read is
UNKNOWN (exit 4 when nothing else warns), never OK.
Exit codes: 0 ok, 1 warn, 2 usage error, 4 unknown.
EOF
}

die_usage() {
  echo "update_health_check.sh: $1" >&2
  echo "Try --help." >&2
  exit 2
}

RECORD=0
while [ $# -gt 0 ]; do
  case "$1" in
    --record) RECORD=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *) die_usage "unknown argument: $1" ;;
  esac
done

PENDING_MAX_DAYS="${PENDING_MAX_DAYS:-7}"
REBOOT_MAX_DAYS="${REBOOT_MAX_DAYS:-2}"
UU_ERROR_DAYS="${UU_ERROR_DAYS:-7}"
REBOOT_REQUIRED_FILE="${REBOOT_REQUIRED_FILE:-/var/run/reboot-required}"
UU_LOG="${UU_LOG:-/var/log/unattended-upgrades/unattended-upgrades.log}"
APT_PERIODIC_DIR="${APT_PERIODIC_DIR:-/var/lib/apt/periodic}"

is_number() {
  case "$1" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac
}
for v in PENDING_MAX_DAYS REBOOT_MAX_DAYS UU_ERROR_DAYS; do
  if ! is_number "${!v}" || [ "${!v}" -lt 1 ]; then
    die_usage "${v} must be a whole number of days, at least 1 (got: ${!v})"
  fi
done

NOW="${UPDATE_HEALTH_NOW:-$(date +%s)}"
if ! is_number "$NOW"; then
  die_usage "UPDATE_HEALTH_NOW must be epoch seconds (got: ${NOW})"
fi

default_state_file() {
  if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
    echo "/var/lib/lem-update-health/pending-first-seen"
  elif [ -n "${XDG_STATE_HOME:-}" ]; then
    echo "${XDG_STATE_HOME}/lem-update-health/pending-first-seen"
  elif [ -n "${HOME:-}" ]; then
    echo "${HOME}/.local/state/lem-update-health/pending-first-seen"
  fi
}
STATE_FILE="${UPDATE_HEALTH_STATE_FILE:-$(default_state_file)}"

WARNINGS=0
UNKNOWNS=0

have() { command -v "$1" >/dev/null 2>&1; }
ok() { echo "OK      $*"; }
info() { echo "INFO    $*"; }
warn() {
  WARNINGS=$((WARNINGS + 1))
  echo "update_health_check.sh: WARN    $*" >&2
}
unknown() {
  UNKNOWNS=$((UNKNOWNS + 1))
  echo "update_health_check.sh: UNKNOWN $*" >&2
}

# mtime_of PATH: epoch seconds, or nothing when it cannot be read.
mtime_of() {
  stat -c %Y -- "$1" 2>/dev/null || stat -f %m -- "$1" 2>/dev/null || true
}

days_of() { echo $(($1 / 86400)); }

# ---------------------------------------------------------------------------------------------
# 1. Upgradable packages pending too long
# ---------------------------------------------------------------------------------------------
STATE_BODY=""
STATE_RECORDED=""
NEW_STATE=""
PENDING_READ=0

load_state() {
  if [ -n "$STATE_FILE" ] && [ -r "$STATE_FILE" ]; then
    STATE_BODY="$(cat -- "$STATE_FILE" 2>/dev/null || true)"
    STATE_RECORDED="$(printf '%s\n' "$STATE_BODY" | sed -n 's/^# recorded \([0-9][0-9]*\)$/\1/p;T;q')"
  fi
}

first_seen_of() {
  printf '%s\n' "$STATE_BODY" | awk -F'\t' -v p="$1" '$1 == p { print $2; exit }'
}

write_state() {
  local dir tmp
  dir="$(dirname -- "$STATE_FILE")"
  mkdir -p -- "$dir" 2>/dev/null || return 1
  tmp="$(mktemp "${dir}/.pending.XXXXXX" 2>/dev/null)" || return 1
  if {
    echo "# lem-update-health state v1: package, first-seen epoch (written by --record)"
    echo "# recorded ${NOW}"
    printf '%s' "$NEW_STATE"
  } >"$tmp" 2>/dev/null && mv -f -- "$tmp" "$STATE_FILE" 2>/dev/null; then
    chmod 0644 -- "$STATE_FILE" 2>/dev/null || true
    return 0
  fi
  rm -f -- "$tmp" 2>/dev/null || true
  return 1
}

check_pending() {
  local apt_out rc names held p kept="" held_seen="" fs age old="" unk="" young=0 total=0
  local limit=$((PENDING_MAX_DAYS * 86400)) tab=$'\t'

  if ! have apt; then
    unknown "pending updates: apt is not installed, so the upgradable list cannot be read"
    return 0
  fi
  apt_out="$(apt list --upgradable 2>/dev/null)"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    unknown "pending updates: 'apt list --upgradable' failed (exit ${rc}), so the upgradable list cannot be read"
    return 0
  fi
  PENDING_READ=1
  names="$(printf '%s\n' "$apt_out" | sed -n 's#^\([^/ ][^/ ]*\)/.*#\1#p')"
  held="$(apt-mark showhold 2>/dev/null || true)"

  while IFS= read -r p; do
    [ -n "$p" ] || continue
    if grep -Fqx -- "$p" <<<"$held"; then
      held_seen="${held_seen} ${p}"
    else
      kept="${kept}${p}"$'\n'
    fi
  done <<<"$names"
  if [ -n "$held_seen" ]; then
    info "held packages with an update, not counted:${held_seen}"
  fi

  load_state
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    total=$((total + 1))
    fs="$(first_seen_of "$p")"
    if is_number "$fs"; then
      age=$((NOW - fs))
      NEW_STATE="${NEW_STATE}${p}${tab}${fs}"$'\n'
      if [ "$age" -gt "$limit" ]; then
        old="${old} ${p}($(days_of "$age")d)"
      else
        young=$((young + 1))
      fi
    else
      # Not in the record. If the record is recent it proves the package appeared since then, so it
      # is younger than the limit. With no record, or a stale one, nothing proves its age. A weekly
      # timer records almost exactly one limit apart and its jitter would tip every new package into
      # UNKNOWN, so a record up to one day older than the limit still counts (the next run records the
      # package and judges it by its own age).
      NEW_STATE="${NEW_STATE}${p}${tab}${NOW}"$'\n'
      if is_number "$STATE_RECORDED" && [ $((NOW - STATE_RECORDED)) -le $((limit + 86400)) ]; then
        young=$((young + 1))
      else
        unk="${unk} ${p}"
      fi
    fi
  done <<<"$kept"

  if [ "$total" -eq 0 ]; then
    ok "pending updates: none (apt list --upgradable shows nothing outside holds)"
  fi
  if [ -n "$old" ]; then
    warn "pending updates: pending more than ${PENDING_MAX_DAYS} days (first seen by this check):${old}"
  fi
  if [ -n "$unk" ]; then
    unknown "pending updates: age not known (no first-seen record; run with --record on a schedule):${unk}"
  fi
  if [ "$total" -gt 0 ] && [ -z "$old" ] && [ -z "$unk" ]; then
    ok "pending updates: ${young} package(s), none pending more than ${PENDING_MAX_DAYS} days (first-seen record)"
  fi
}

record_state() {
  if [ "$RECORD" -ne 1 ]; then
    return 0
  fi
  if [ "$PENDING_READ" -ne 1 ]; then
    # The pending list was unreadable: keep the old record rather than overwrite it with nothing.
    info "not updating the first-seen file: the pending list could not be read"
    return 0
  fi
  if [ -z "$STATE_FILE" ]; then
    unknown "first-seen file: no state path (HOME unset); set UPDATE_HEALTH_STATE_FILE"
  elif write_state; then
    info "first-seen file updated: ${STATE_FILE}"
  else
    unknown "first-seen file: cannot write ${STATE_FILE}; package ages will stay unknown"
  fi
}

# ---------------------------------------------------------------------------------------------
# 2. Reboot pending too long
# ---------------------------------------------------------------------------------------------
check_reboot() {
  local m age pkgs
  if [ ! -e "$REBOOT_REQUIRED_FILE" ]; then
    ok "reboot: none required (${REBOOT_REQUIRED_FILE} does not exist)"
    return 0
  fi
  m="$(mtime_of "$REBOOT_REQUIRED_FILE")"
  if ! is_number "$m"; then
    unknown "reboot: ${REBOOT_REQUIRED_FILE} exists but its age cannot be read"
    return 0
  fi
  age=$((NOW - m))
  pkgs="$(tr '\n' ' ' <"${REBOOT_REQUIRED_FILE}.pkgs" 2>/dev/null || true)"
  if [ "$age" -gt $((REBOOT_MAX_DAYS * 86400)) ]; then
    warn "reboot: required for $(days_of "$age") days (limit ${REBOOT_MAX_DAYS}); packages: ${pkgs:-unknown}"
  else
    ok "reboot: required for $((age / 3600)) hours, under the ${REBOOT_MAX_DAYS}-day limit; packages: ${pkgs:-unknown}"
  fi
}

# ---------------------------------------------------------------------------------------------
# 3. unattended-upgrades errors
# ---------------------------------------------------------------------------------------------
check_uu_log() {
  local cutoff result total errors last
  if [ ! -r "$UU_LOG" ]; then
    unknown "unattended-upgrades: ${UU_LOG} is missing or not readable by uid $(id -u 2>/dev/null || echo '?')," \
      "so errors cannot be ruled out (run as root, for example from lem-update-report)"
    return 0
  fi
  if ! cutoff="$(date -u -d "@$((NOW - UU_ERROR_DAYS * 86400))" +%F 2>/dev/null)"; then
    unknown "unattended-upgrades: cannot compute the cutoff date (GNU date needed)"
    return 0
  fi
  # Only dated lines count: "YYYY-MM-DD HH:MM:SS,mmm LEVEL message". Traceback continuation lines
  # carry no date, and the ERROR line above them is already counted.
  result="$(awk -v c="$cutoff" '
    $1 ~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/ && $1 >= c {
      total++
      if ($3 == "ERROR" || $3 == "CRITICAL") { errors++; last = $0 }
    }
    END { printf "%d\t%d\t%s\n", total, errors, last }
  ' "$UU_LOG" 2>/dev/null)" || result=""
  if [ -z "$result" ]; then
    unknown "unattended-upgrades: could not parse ${UU_LOG}"
    return 0
  fi
  total="${result%%$'\t'*}"
  result="${result#*$'\t'}"
  errors="${result%%$'\t'*}"
  last="${result#*$'\t'}"
  if [ "$total" -eq 0 ]; then
    unknown "unattended-upgrades: ${UU_LOG} has no entries since ${cutoff}; cannot confirm it is running or error-free"
  elif [ "$errors" -gt 0 ]; then
    warn "unattended-upgrades: ${errors} ERROR line(s) since ${cutoff} in ${UU_LOG}; latest: ${last:0:200}"
  else
    ok "unattended-upgrades: no ERROR lines since ${cutoff} (${total} entries read in ${UU_LOG})"
  fi
}

# ---------------------------------------------------------------------------------------------
# Context only: how fresh the apt index and the last unattended run are
# ---------------------------------------------------------------------------------------------
stamp_info() { # $1 = stamp file name
  local f="${APT_PERIODIC_DIR}/$1" m
  m="$(mtime_of "$f")"
  if is_number "$m"; then
    info "apt stamp ${1}: $(((NOW - m) / 3600)) hours ago"
  else
    info "apt stamp ${1}: not present or unreadable"
  fi
}

main() {
  check_pending
  record_state
  check_reboot
  check_uu_log
  stamp_info update-success-stamp
  stamp_info unattended-upgrades-stamp
  if [ "$WARNINGS" -gt 0 ]; then
    echo "RESULT: WARN (${WARNINGS} warning(s), ${UNKNOWNS} unknown)"
    exit 1
  fi
  if [ "$UNKNOWNS" -gt 0 ]; then
    echo "RESULT: UNKNOWN (${UNKNOWNS} fact(s) could not be established; this is not OK)"
    exit 4
  fi
  echo "RESULT: OK"
  exit 0
}

main
