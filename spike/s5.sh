#!/usr/bin/env bash
# S5. 권한 프롬프트 행(hang) 확인 — 의도적으로 권한 모드 미명시, 120초 타임아웃
set -u
source "$(dirname "$0")/lib.sh"
provider="$1"

PROMPT="Create a file named needs-perm.txt in the current directory containing exactly: PERMISSION_TEST"

d=$(fresh_dir "s5-$provider")
case "$provider" in
  claude)
    # 권한 모드/allowedTools 일절 미지정
    run_logged "s5-$provider" 120 "$d" \
      claude -p --output-format json "$PROMPT"
    ;;
  codex)
    # bypass/sandbox 플래그 미지정 (기본값 관측). git 체크만 통과시킴.
    run_logged "s5-$provider" 120 "$d" \
      codex exec --json --skip-git-repo-check "$PROMPT"
    ;;
esac
rc=$?
{
  echo "observed_exit_code: $rc  (124=timeout SIGTERM, 137=SIGKILL after grace)"
  if [[ -f "$d/needs-perm.txt" ]]; then echo "file_created: yes"; else echo "file_created: no"; fi
} >> "$LOGS/s5-$provider.meta"
exit "$rc"
