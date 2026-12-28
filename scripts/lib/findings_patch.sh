#!/usr/bin/env bash
# LEM_NO_PUSH=1 helpers for the weekly checks: hand a change or a plan to whoever holds a GitHub
# credential, as a timestamped file under <dir>/findings. See docs/host-crons.md.

# save_findings <dir> <name> <ext> <command...>: run the command into a new findings file and print
# its path. A failed or empty write leaves nothing behind and returns 1.
save_findings(){
  local dir="$1/findings" name="$2" ext="$3" tmp out
  shift 3
  mkdir -p "$dir" || return 1
  tmp="$(mktemp "$dir/.tmp.XXXXXX")" || return 1
  out="$dir/$name-$(date -u +%Y%m%dT%H%M%SZ).$ext"
  if "$@" >"$tmp" && [ -s "$tmp" ] && chmod 0644 "$tmp" && mv "$tmp" "$out"; then
    printf '%s\n' "$out"
  else
    rm -f "$tmp"
    return 1
  fi
}
