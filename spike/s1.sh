#!/usr/bin/env bash
# S1. 무인 단발 실행 — headless + 명시적 bypass 권한 모드, 파일 생성 태스크
set -u
source "$(dirname "$0")/lib.sh"
provider="$1" # claude | codex

TOKEN="HELLO_FROM_SPIKE_S1_$provider"
PROMPT="Create a file named hello.txt in the current directory containing exactly this single line: $TOKEN
Then stop."

d=$(fresh_dir "s1-$provider")
case "$provider" in
  claude)
    run_logged "s1-$provider" 300 "$d" \
      claude -p --output-format json --permission-mode bypassPermissions "$PROMPT"
    ;;
  codex)
    run_logged "s1-$provider" 300 "$d" \
      codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "$PROMPT"
    ;;
esac
rc=$?

# 사실 관측: 파일 존재 + 내용 일치 여부를 meta에 덧붙임
{
  if [[ -f "$d/hello.txt" ]]; then
    echo "artifact_exists: yes"
    if grep -qF "$TOKEN" "$d/hello.txt"; then
      echo "artifact_content_match: yes"
    else
      echo "artifact_content_match: no"
    fi
  else
    echo "artifact_exists: no"
  fi
} >> "$LOGS/s1-$provider.meta"
exit "$rc"
