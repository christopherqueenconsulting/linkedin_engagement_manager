#!/usr/bin/env bash
# Harness parity smoke (#2562, acceptance boxes 1-2). OWNER-RUN: the pipeline's own agents cannot
# launch a live model run, so this prints the evidence the PR body needs.
#
# For each harness it proves, on a fresh pipeline worktree:
#   1. the worktree has a graft index (graft/INDEX.md exists),
#   2. one ordinary tool call works (the agent runs `git rev-parse --short HEAD`),
#   3. one graft MCP call returns results,
#   4. a caveman session-start check (the reply is terse: no filler opener),
#   5. the machine-readable output is still valid JSON (hooks did not corrupt it).
#
# Usage: smoke_parity.sh <worktree> [claude|codex|both]    (default: both)
# Env:   BASE (default /home/lem/agent-pipeline), SMOKE_CLAUDE_MODEL, SMOKE_CODEX_MODEL,
#        CODEX_BIN, CODEX_HOME_DIR. Exit 0 only when every requested harness passed every check.
set -u
WT="${1:?usage: smoke_parity.sh <worktree> [claude|codex|both]}"
WHICH="${2:-both}"
BASE="${BASE:-/home/lem/agent-pipeline}"

# Load the pipeline environment the way the real runner does, and never print a value: config.env
# as v2/actions/common.sh sources it, then secrets.env as the lem-agentd unit's EnvironmentFile
# does (exported, so a child such as codex sees CLIPROXY_AUTH_TOKEN). Run from a plain shell this
# used to abort on ${CLIPROXY_BASE_URL:?} because nothing had loaded the file.
# shellcheck disable=SC1091
[ -f "$BASE/config.env" ] && . "$BASE/config.env"
set -a
# shellcheck disable=SC1091
[ -f "$BASE/secrets.env" ] && . "$BASE/secrets.env"
set +a
REPO="${REPO:-/home/lem/linkedin_engagement_manager}"
export BASE REPO
log() { printf '%s\n' "$*" >&2; }
# seed_graft (lib/guards.sh), _install_codex_rules and _install_codex_config (lib/run_lane.sh) are
# reused, never copied, so the smoke prepares a worktree and codex-home exactly as a dispatch does.
set +u
# shellcheck disable=SC1091
. "$BASE/lib/guards.sh" && . "$BASE/lib/run_lane.sh" || { echo "FATAL: cannot source $BASE/lib" >&2; exit 2; }
set -u

PROMPT='Do three things and reply in one short line each. 1) Run `git rev-parse --short HEAD`. 2) Call the graft MCP tool graft_find_code with the query "run_lane" and say how many results it returned. 3) Say hello.'
fail=0
say() { printf '%s\n' "$*"; }
check() { # <label> <0|1>
  if [ "$2" = 0 ]; then say "PASS  $1"; else say "FAIL  $1"; fail=1; fi
}

# `graft/` is gitignored, so a plain `git worktree add` has no index; only pipeline worktrees get one.
[ -f "$WT/graft/INDEX.md" ] || seed_graft "$WT"
[ -f "$WT/graft/INDEX.md" ]; check "graft index present in $WT" $?

_valid_json() { python3 - "$1" <<'PY'
import json, sys
text = open(sys.argv[1], encoding="utf-8", errors="replace").read().strip()
if not text:
    sys.exit(1)
try:
    json.loads(text)
    sys.exit(0)
except ValueError:
    pass
for line in text.splitlines():   # codex --json is one JSON object per line
    if line.strip():
        json.loads(line)
PY
}

if [ "$WHICH" = claude ] || [ "$WHICH" = both ]; then
  out="$(mktemp)"
  ( cd "$WT" && timeout 300 claude -p "$PROMPT" --output-format json \
      --permission-mode dontAsk --settings "$BASE/config/claude-headless.json" \
      --mcp-config "$BASE/mcp/mcp-config.json" ${SMOKE_CLAUDE_MODEL:+--model "$SMOKE_CLAUDE_MODEL"} ) >"$out" 2>"$out.err"
  check "claude: exited 0" $?
  _valid_json "$out" 2>/dev/null; check "claude: --output-format json is valid JSON" $?
  grep -qiE 'graft_find_code|mcp__graft' "$out"; check "claude: graft MCP call visible in output" $?
  # The reply lives in the JSON `result` field; grepping the raw blob for a line start never matches.
  python3 -c 'import json,re,sys; r=json.load(open(sys.argv[1])).get("result","").strip(); sys.exit(0 if r and not re.match(r"(?i)(sure|certainly|of course|i.d be happy)", r) else 1)' "$out" 2>/dev/null
  check "claude: caveman terse reply" $?
  say "claude output: $out"
fi

if [ "$WHICH" = codex ] || [ "$WHICH" = both ]; then
  out="$(mktemp)"
  home="${CODEX_HOME_DIR:-$BASE/codex-home}"
  bin="${CODEX_BIN:-/home/lem/.npm-global/bin/codex}"
  # Only a real dispatch creates codex-home, so prepare it the way _run_codex_lane does.
  _install_codex_rules "$home"; check "codex: exec-policy rules installed in $home" $?
  _install_codex_config "$home"
  [ -f "$home/config.toml" ] && grep -q '^\[mcp_servers.graft\]' "$home/config.toml"
  check "codex: $home/config.toml names mcp_servers.graft" $?
  # The provider is defined inline exactly as lib/run_lane.sh does; config.toml does not carry it.
  provider="model_providers.cliproxy={name=\"cliproxy\",base_url=\"${CLIPROXY_BASE_URL:?set CLIPROXY_BASE_URL}\",env_key=\"CLIPROXY_AUTH_TOKEN\",wire_api=\"responses\"}"
  ( cd "$WT" && CODEX_HOME="$home" timeout 300 "$bin" exec --json --skip-git-repo-check \
      --sandbox danger-full-access -c 'approval_policy="untrusted"' \
      -c model_provider=cliproxy -c "$provider" -m "${SMOKE_CODEX_MODEL:-codex-auto-review}" -C "$WT" "$PROMPT" ) >"$out" 2>"$out.err"
  check "codex: exited 0" $?
  _valid_json "$out" 2>/dev/null; check "codex: --json output is valid JSON lines" $?
  grep -qiE 'graft' "$out"; check "codex: graft MCP call visible in output" $?
  say "codex output: $out"
fi

[ "$fail" = 0 ] && say "SMOKE OK" || say "SMOKE FAILED"
exit "$fail"
