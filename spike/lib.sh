#!/usr/bin/env bash
# Phase 0 spike - common helpers.
# Throwaway code: reproducibility and logging over quality.

SPIKE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGS="$SPIKE_DIR/logs"
SANDBOX="$SPIKE_DIR/sandbox"
mkdir -p "$LOGS" "$SANDBOX"

# run_logged <name> <timeout_sec> <workdir> <cmd...>
# Preserves stdout/stderr/exit code/duration under spike/logs/<name>.*
# Exit code 124 = timeout(1) fired, 137 = KILLed after grace.
run_logged() {
  local name="$1" tmo="$2" workdir="$3"
  shift 3
  local start_ns end_ns rc
  {
    printf 'cmd:'
    printf ' %q' "$@"
    printf '\nworkdir: %s\ntimeout_s: %s\nstarted_at: %s\n' \
      "$workdir" "$tmo" "$(date -Is)"
  } > "$LOGS/$name.meta"
  start_ns=$(date +%s%N)
  # stdin from /dev/null: codex exec reads piped stdin, which can stall a daemon-style spawn
  ( cd "$workdir" && timeout --kill-after=15 "$tmo" "$@" ) \
    > "$LOGS/$name.out" 2> "$LOGS/$name.err" < /dev/null
  rc=$?
  end_ns=$(date +%s%N)
  {
    printf 'exit_code: %d\nduration_ms: %d\nended_at: %s\n' \
      "$rc" "$(( (end_ns - start_ns) / 1000000 ))" "$(date -Is)"
  } >> "$LOGS/$name.meta"
  return "$rc"
}

fresh_dir() { # fresh_dir <name> -> prints path
  local d="$SANDBOX/$1"
  rm -rf "$d"
  mkdir -p "$d"
  printf '%s' "$d"
}

# claude_cmd <prompt...> : headless claude with explicit bypass permission mode
claude_headless() {
  claude -p --output-format json --permission-mode bypassPermissions "$@"
}

# codex headless with explicit bypass; sandbox dirs are not git repos
codex_headless() {
  codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "$@"
}
