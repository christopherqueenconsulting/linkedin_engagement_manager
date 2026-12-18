#!/usr/bin/env bash
# Installer + updater for the LEM agent pipeline. Run as user `lem` on the VPS.
#
#   ./install.sh          first install: copy runner to /home/lem/agent-pipeline, start PAUSED,
#                         add the 5-minute cron
#   ./install.sh --sync   update an EXISTING install: copy only files that are safe to update,
#                         refuse any file the box has edited since the last install
#   ./install.sh --sync --force   also overwrite box-edited files (after you read the diff)
#
# Two traps this replaces (both bit for real):
#   - The old installer ran `touch PAUSED` unconditionally, so re-running it to pick up a fix
#     silently PAUSED a live pipeline. Now PAUSED is only touched on FIRST install.
#   - It copied tick.sh + lib/ + status.sh but not docs/, so the box's operational docs drifted
#     from the repo's, and the one place that explained the live merge-queue budgets was a repo
#     file the box never received.
#
# How --sync knows what is safe: every install writes a manifest of the sha256 of each file it
# placed (.installed.sha256). On sync, a box file whose hash still matches the manifest has not
# been touched since we put it there — safe to replace. A mismatch means a box-local edit; those
# are listed and skipped unless --force. A refused file is never written to the manifest, so it
# stays refused on every later sync until someone --force's it (or the box copy matches the repo
# again) — recording its hash would make the next sync read that edit as ours and silently
# overwrite it, which is the exact loss this guard exists to prevent. A pre-manifest install can't
# tell either way, so the first --sync after upgrading treats every differing file as box-edited.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${LEM_PIPELINE_DEST:-/home/lem/agent-pipeline}"   # overridable so the installer is testable
MANIFEST="$DEST/.installed.sha256"

SYNC=0; FORCE=0
for a in "$@"; do
  case "$a" in
    --sync)  SYNC=1 ;;
    --force) FORCE=1 ;;
    # Print the whole header block, whatever its length — a fixed line range silently truncates
    # the usage text mid-sentence the moment someone adds a line to it.
    -h|--help) sed -n '2,/^set -/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $a (try --help)" >&2; exit 2 ;;
  esac
done

# The file set the installer owns on the box. Relative to $SRC and $DEST alike. Every entry is
# existence-guarded so the list degrades gracefully across branches (docs/ may be empty in a
# stripped checkout, and status.sh only exists from #1238 on).
files() {
  # status.sh lives next to tick.sh so it is where someone looks when they SSH in.
  # sync.sh is the self-updater. It must ship like anything else, or the box keeps running whatever
  # version of the updater it was first installed with — which is the same class of staleness the
  # updater exists to end.
  for f in tick.sh RUNBOOK.md status.sh sync.sh; do [ -e "$SRC/$f" ] && echo "$f"; done
  # RUNBOOK.md is now a short index; the per-mode instructions `agent_run.sh` actually dispatches
  # against live here. Missing this glob means the box keeps the old index with none of the files
  # it links to, and every v2 dispatch reads a file that was never shipped.
  for f in "$SRC"/runbook/*.md; do [ -e "$f" ] && echo "runbook/$(basename "$f")"; done
  # lib/ was NOT copied here until 2026-08-09, so tick.sh shipped while the helpers it sources did
  # not. The box's copies drifted out of the repo's sight: `run_lane.sh` there had gained an export
  # block (the #842 unattended-benchmark vars) that existed nowhere in git, and would have been
  # destroyed by the first person who thought to sync lib/ the obvious way — which is exactly why
  # --sync refuses a box-edited file instead of overwriting it.
  for f in "$SRC"/lib/*.sh;  do [ -e "$f" ] && echo "lib/$(basename "$f")"; done
  for f in "$SRC"/docs/*.md; do [ -e "$f" ] && echo "docs/$(basename "$f")"; done
  # mcp/ decides which MCP servers an agent RUN can reach: run_lane.sh passes this file as
  # `--mcp-config`, which overrides whatever the checkout's own .mcp.json says. It was box-local and
  # unversioned until 2026-08-10, and it listed only `perplexity` — so every agent ran without a
  # browser while the repo's .mcp.json advertised playwright and selenium-lem. Nothing failed; runs
  # just reported that they could not capture a page, and gauntlet-loop audits concluded they had no
  # visual evidence. A capability this file can silently remove belongs under version control.
  for f in "$SRC"/mcp/*.json; do [ -e "$f" ] && echo "mcp/$(basename "$f")"; done
  # config/ holds the agent permission profile (claude-headless.json) that run_lane.sh applies to
  # EVERY mode by default. A box without it REFUSES every dispatch (run_lane will not fall back to
  # the unrestricted flag on its own), so this glob is load-bearing, not optional. lib/*.sh above
  # also ships review_threads.sh, gh_safe.sh, git_commit.sh and git_push.sh, the helpers the profile
  # allows by their installed paths (review threads; every gh write; the only commit/push paths).
  for f in "$SRC"/config/*.json; do [ -e "$f" ] && echo "config/$(basename "$f")"; done
  # The Codex lane reads two more files from $BASE/config (#2795): the exec-policy rules, without
  # which run_lane.sh REFUSES every Codex dispatch (EX_SETUP, so no fallback to Sonnet), and the
  # config.toml template that gives Codex graft. Both were added after this glob was written and
  # never reached the box, because nothing but the .json glob named them.
  for f in "$SRC"/config/*.toml "$SRC"/config/*.rules; do [ -e "$f" ] && echo "config/$(basename "$f")"; done
  # v2 daemon, shipped by the SAME installer as v1 on purpose: during migration both runners live
  # on this box, and two sync mechanisms is how one of them silently goes stale — the exact drift
  # (an unversioned run_lane.sh, a 900-line status.sh git had never seen) this file was rewritten
  # to stop.
  for f in "$SRC"/v2/*.md;      do [ -e "$f" ] && echo "v2/$(basename "$f")"; done
  for f in "$SRC"/v2/*.sh;      do [ -e "$f" ] && echo "v2/$(basename "$f")"; done
  # Top-level v2 PYTHON — `lane_for.py`, `replay.py`. Missed until 2026-08-10, when the lane-routing
  # fix was installed, verified in tests, and had no effect on the box: `agent_run.sh` guards its
  # call with `[ -x ... ]`, so an unshipped decision tool degrades to "no override" and the pipeline
  # keeps routing on the old estimate while every log line looks normal. The guard is right; the
  # silence it produced is why this glob exists.
  for f in "$SRC"/v2/*.py;      do [ -e "$f" ] && echo "v2/$(basename "$f")"; done
  for f in "$SRC"/v2/lemd/*.py; do [ -e "$f" ] && echo "v2/lemd/$(basename "$f")"; done
  # The bash actions are the ONLY thing v2 uses to mutate GitHub or spawn an agent, and they source
  # lib/guards.sh from this same tree — so shipping the daemon without them installs a scheduler
  # that decides correctly and cannot act, which looks identical to an idle pipeline.
  for f in "$SRC"/v2/actions/*.sh; do [ -e "$f" ] && echo "v2/actions/$(basename "$f")"; done
  for f in "$SRC"/v2/systemd/*; do [ -e "$f" ] && echo "v2/systemd/$(basename "$f")"; done
  # Top-level systemd/ was never shipped, so `lem-gh-token.*` and the new sync units lived only in
  # /etc on the box — a rebuild from this installer would silently lose the token timer that mints
  # the pipeline's credential every 45 minutes.
  for f in "$SRC"/systemd/*; do [ -e "$f" ] && echo "systemd/$(basename "$f")"; done
}

sha() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }

manifest_sha() {  # <relpath> -> recorded sha or ""
  [ -f "$MANIFEST" ] || { echo ""; return; }
  awk -v f="$1" '$2==f{print $1}' "$MANIFEST"
}

# Atomic per-file replace: a tick may be mid-run, and bash re-reads nothing it already sourced,
# but a HALF-written file must never exist on disk for the tick that starts mid-copy.
place() {  # <relpath>
  local rel="$1" tmp
  mkdir -p "$DEST/$(dirname "$rel")"
  tmp="$DEST/$(dirname "$rel")/.$(basename "$rel").new"
  cp "$SRC/$rel" "$tmp" && mv "$tmp" "$DEST/$rel"
  case "$rel" in *.sh) chmod +x "$DEST/$rel" ;; esac
}

# Args: relpaths that were REFUSED this run. Those keep their previous manifest entry (or none) —
# recording the hash of a box-edited file would tell the NEXT --sync that the edit is what we
# placed, and it would overwrite it without asking, which is the whole failure --sync exists to
# stop. Everything else is recorded at the hash now on the box.
write_manifest() {
  local rel arg refused prev
  : > "$MANIFEST.new"
  while IFS= read -r rel; do
    refused=0
    for arg in "$@"; do [ "$arg" = "$rel" ] && refused=1; done
    if [ "$refused" = 1 ]; then
      prev="$(manifest_sha "$rel")"
      [ -n "$prev" ] && printf '%s %s\n' "$prev" "$rel" >> "$MANIFEST.new"
      continue
    fi
    printf '%s %s\n' "$(sha "$DEST/$rel")" "$rel" >> "$MANIFEST.new"
  done < <(files)
  mv "$MANIFEST.new" "$MANIFEST"
}

FIRST_INSTALL=1
[ -f "$DEST/tick.sh" ] && FIRST_INSTALL=0

if [ "$SYNC" = 1 ] && [ "$FIRST_INSTALL" = 1 ]; then
  echo "--sync requested but $DEST holds no install — run without --sync first." >&2
  exit 2
fi

mkdir -p "$DEST/logs" "$DEST/work" "$DEST/lib" "$DEST/docs" "$DEST/state" "$DEST/locks" \
         "$DEST/v2/actions" "$DEST/v2/lemd" "$DEST/v2/systemd" "$DEST/v2/state" "$DEST/mcp" \
         "$DEST/config"

if [ "$SYNC" = 1 ]; then
  updated=0; skipped=(); same=0
  while IFS= read -r rel; do
    if [ ! -f "$DEST/$rel" ]; then place "$rel"; updated=$((updated+1)); continue; fi
    if [ "$(sha "$SRC/$rel")" = "$(sha "$DEST/$rel")" ]; then same=$((same+1)); continue; fi
    # Repo and box differ. Box-edited (or pre-manifest unknown) files need --force.
    if [ "$FORCE" != 1 ] && [ "$(sha "$DEST/$rel")" != "$(manifest_sha "$rel")" ]; then
      skipped+=("$rel"); continue
    fi
    place "$rel"; updated=$((updated+1))
  done < <(files)
  write_manifest ${skipped[@]+"${skipped[@]}"}
  echo "sync: $updated updated, $same already current, ${#skipped[@]} refused."
  if [ "${#skipped[@]}" -gt 0 ]; then
    echo "REFUSED (box-local edits — diff before deciding, then --sync --force):"
    for rel in "${skipped[@]}"; do
      echo "  diff $DEST/$rel $SRC/$rel"
    done
    exit 1
  fi
  exit 0
fi

# ---- first install (or plain re-install over an existing tree) ----
while IFS= read -r rel; do place "$rel"; done < <(files)
write_manifest
if [ "$FIRST_INSTALL" = 1 ]; then
  touch "$DEST/PAUSED"   # start paused — nothing runs until you remove this file
  echo "Installed to $DEST (PAUSED)."
else
  # Re-running the installer on a live box must never pause it — that is what happened on
  # 2026-08-09's re-install, and nothing said so until the next tick logged "PAUSED file present".
  echo "Re-installed to $DEST (PAUSED untouched — use --sync for guarded updates)."
fi

# Add the tick cron for lem if not already present.
# Every 5 minutes, matching what the box actually runs — this said hourly while the installed
# crontab was `*/5`, so the documented cadence was 12x slower than the real one, and anyone
# reasoning about how long a pause takes to bite (or how much work a tick can start) got it wrong.
#
# NEVER touch the crontab when DEST is overridden. LEM_PIPELINE_DEST exists so this installer can
# be exercised against a scratch directory, and the previous version happily added a cron line for
# whatever path it was pointed at — so testing it left `*/5 * * * * /tmp/tmp.XXXX/dest/tick.sh`
# behind. Two of those accumulated on the live box and fired every five minutes against deleted
# paths until they were noticed. A test harness must not be able to schedule anything.
if [ "$DEST" != "/home/lem/agent-pipeline" ]; then
  echo "cron: skipped (DEST is overridden — a scratch install must never schedule anything)."
elif crontab -l 2>/dev/null | grep -qF "$DEST/tick.sh"; then
  echo "cron entry already present."
else
  LINE="*/5 * * * * $DEST/tick.sh >/dev/null 2>&1"
  ( crontab -l 2>/dev/null; echo "$LINE" ) | crontab -
  echo "cron entry added (every 5 minutes)."
fi

cat <<'EOF'

Next steps:
  0. See what the pipeline is doing at any time (read-only, safe to leave running):
       /home/lem/agent-pipeline/status.sh            # one-shot report
       /home/lem/agent-pipeline/status.sh --watch    # refreshing dashboard
  1. Dry-run once to validate selection/state logic (no code changes, no Claude call):
       DRY_RUN=1 /home/lem/agent-pipeline/tick.sh ; tail -n 40 /home/lem/agent-pipeline/logs/tick-*.log
  2. Go LIVE:      rm /home/lem/agent-pipeline/PAUSED
  3. Pause again:  touch /home/lem/agent-pipeline/PAUSED
  4. Run one tick manually now (instead of waiting for cron):
       /home/lem/agent-pipeline/tick.sh
  5. Later, to pick up repo changes WITHOUT pausing the box (refuses box-edited files):
       <repo>/scripts/agent-pipeline/install.sh --sync        # add --force after reading the diff
EOF
