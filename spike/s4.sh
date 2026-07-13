#!/usr/bin/env bash
# S4. 강제 종료와 사후 재개 — 실행 중 SIGTERM(→SIGKILL), 자식/고아 정리 확인, resume 시도
# 태스크에 'sleep 300' 셸 명령을 포함시켜 반드시 자식 프로세스가 존재하는 상태에서 kill한다.
set -u
source "$(dirname "$0")/lib.sh"
provider="$1"

d=$(fresh_dir "s4-$provider")
MARK="SPIKE_S4_${provider}_$$"
PROMPT="First run this exact shell command: sleep 300 && echo $MARK
After it finishes, create a file named after-sleep.txt containing DONE. Do not skip the sleep."

log="$LOGS/s4-$provider"
: > "$log.out"; : > "$log.err"

case "$provider" in
  claude)
    # 세션 ID를 데몬 방식으로 선지정 (--session-id) → kill 후에도 resume 대상 특정 가능
    sid=$(python3 -c "import uuid; print(uuid.uuid4())")
    ( cd "$d" && exec claude -p --output-format json --permission-mode bypassPermissions \
        --session-id "$sid" "$PROMPT" ) > "$log.out" 2> "$log.err" < /dev/null &
    ;;
  codex)
    ( cd "$d" && exec codex exec --json --skip-git-repo-check \
        --dangerously-bypass-approvals-and-sandbox "$PROMPT" ) > "$log.out" 2> "$log.err" < /dev/null &
    sid="" # thread.started 이벤트에서 사후 추출
    ;;
esac
pid=$!
echo "main_pid: $pid" > "$log.info"

# sleep 자식이 뜰 때까지 대기 (최대 120초)
child_seen=""
for _ in $(seq 1 120); do
  # 주의: pgrep -f "sleep 300"은 프롬프트가 명령줄에 들어간 CLI 프로세스 자체에 매칭된다.
  # 실제 sleep 바이너리 프로세스만 감지한다.
  if pgrep -ax sleep 2>/dev/null | grep -q "sleep 300"; then
    child_seen=yes; break
  fi
  # 프로세스가 이미 죽었으면 중단
  kill -0 "$pid" 2>/dev/null || break
  sleep 1
done
echo "child_sleep_observed_before_kill: ${child_seen:-no}" >> "$log.info"
echo "--- process tree before kill ---" >> "$log.info"
ps -o pid,ppid,pgid,stat,etime,cmd --ppid "$pid" >> "$log.info" 2>&1
ps -o pid,ppid,pgid,stat,cmd -p "$pid" >> "$log.info" 2>&1
echo "--- sleep processes before kill ---" >> "$log.info"
pgrep -ax sleep | grep "sleep 300" >> "$log.info" 2>&1

# SIGTERM → 10초 대기 → 필요 시 SIGKILL
kill -TERM "$pid" 2>/dev/null
term_clean=no
for _ in $(seq 1 10); do
  kill -0 "$pid" 2>/dev/null || { term_clean=yes; break; }
  sleep 1
done
if [[ "$term_clean" == no ]]; then
  kill -KILL "$pid" 2>/dev/null
  echo "sigterm_result: still alive after 10s, sent SIGKILL" >> "$log.info"
else
  echo "sigterm_result: exited within 10s of SIGTERM" >> "$log.info"
fi
wait "$pid" 2>/dev/null
echo "waited_exit_code: $?" >> "$log.info"

sleep 3
echo "--- orphan check (3s after kill) ---" >> "$log.info"
orphans=$(pgrep -ax sleep | grep "sleep 300" || true)
if [[ -n "$orphans" ]]; then
  echo "orphans_found: yes" >> "$log.info"
  echo "$orphans" >> "$log.info"
  # 정리 (고아 sleep pid만 지정 kill)
  echo "$orphans" | awk '{print $1}' | xargs -r kill 2>/dev/null
  echo "(orphans killed by spike script for cleanup)" >> "$log.info"
else
  echo "orphans_found: no" >> "$log.info"
fi
# 공급자 프로세스 잔존 확인
leftover=$(pgrep -af "$(basename "$d")" || true)
echo "leftover_provider_procs: ${leftover:-none}" >> "$log.info"

# 세션 ID 확보 (codex는 kill 전 스트림에서)
if [[ "$provider" == codex ]]; then
  sid=$(python3 -c "
import json
try:
    for line in open('$log.out'):
        ev = json.loads(line)
        if ev.get('type') == 'thread.started':
            print(ev['thread_id']); break
except Exception: pass
")
fi
echo "session_id_for_resume: ${sid:-<none>}" >> "$log.info"

# 강제 종료된 세션 resume 시도
if [[ -n "${sid:-}" ]]; then
  RESUME_PROMPT="You were interrupted. Skip the sleep entirely. Just create a file named recovered.txt containing RECOVERED and stop."
  case "$provider" in
    claude)
      run_logged "s4-$provider-resume" 300 "$d" \
        claude -p --output-format json --permission-mode bypassPermissions --resume "$sid" "$RESUME_PROMPT"
      ;;
    codex)
      run_logged "s4-$provider-resume" 300 "$d" \
        codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox \
        resume "$sid" "$RESUME_PROMPT"
      ;;
  esac
  echo "resume_exit_code: $?" >> "$log.info"
  if [[ -f "$d/recovered.txt" ]]; then
    echo "recovered_artifact: yes" >> "$log.info"
  else
    echo "recovered_artifact: no" >> "$log.info"
  fi
else
  echo "resume_attempt: skipped (no session id available)" >> "$log.info"
fi
