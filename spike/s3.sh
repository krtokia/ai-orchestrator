#!/usr/bin/env bash
# S3. resume — S1 세션 ID를 확보해 별도 프로세스로 재개, 컨텍스트 유지 확인
# 추가 관측: 다른 cwd에서의 resume 가능 여부 (세션 조회의 디렉터리 종속)
set -u
source "$(dirname "$0")/lib.sh"
provider="$1"

d="$SANDBOX/s1-$provider"   # S1 작업 디렉터리 재사용 (S1 선행 필수)
if [[ ! -d "$d" ]]; then echo "S1 must run first"; exit 2; fi

FOLLOWUP="Earlier in this session you created hello.txt. Append exactly this line to that same file: RESUMED_LINE_S3. Reply with the full new content of the file."

case "$provider" in
  claude)
    sid=$(python3 -c "import json; print(json.load(open('$LOGS/s1-claude.out'))['session_id'])")
    echo "session_id: $sid" >> "$LOGS/s3-$provider.info"
    # (1) 같은 cwd에서 resume
    run_logged "s3-$provider-same-cwd" 300 "$d" \
      claude -p --output-format json --permission-mode bypassPermissions --resume "$sid" "$FOLLOWUP"
    # (2) 다른 cwd에서 같은 세션 resume 시도 (읽기만 요구)
    d2=$(fresh_dir "s3-$provider-othercwd")
    run_logged "s3-$provider-other-cwd" 300 "$d2" \
      claude -p --output-format json --permission-mode bypassPermissions --resume "$sid" \
      "What exact line were you asked to write into hello.txt at the start of this session? Reply with that line only. Do not use any tools."
    ;;
  codex)
    sid=$(python3 -c "
import json
for line in open('$LOGS/s1-codex.out'):
    ev = json.loads(line)
    if ev.get('type') == 'thread.started':
        print(ev['thread_id']); break
")
    echo "session_id: $sid" >> "$LOGS/s3-$provider.info"
    run_logged "s3-$provider-same-cwd" 300 "$d" \
      codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox \
      resume "$sid" "$FOLLOWUP"
    d2=$(fresh_dir "s3-$provider-othercwd")
    run_logged "s3-$provider-other-cwd" 300 "$d2" \
      codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox \
      resume "$sid" \
      "What exact line were you asked to write into hello.txt at the start of this session? Reply with that line only. Do not run any commands."
    ;;
esac

# 관측: hello.txt에 두 줄이 있는가
{
  echo "hello.txt after resume:"
  cat "$d/hello.txt" 2>/dev/null || echo "<missing>"
} >> "$LOGS/s3-$provider.info"
