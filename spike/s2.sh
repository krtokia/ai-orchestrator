#!/usr/bin/env bash
# S2. 상태 파일 규율 — status.json 지시 포함 태스크를 N회 반복, 누락률 측정
set -u
source "$(dirname "$0")/lib.sh"
provider="$1" # claude | codex
N="${2:-10}"

for i in $(seq 1 "$N"); do
  TOKEN="SPIKE_S2_${provider}_RUN_${i}"
  PROMPT="Task: create a file named result.txt in the current directory containing exactly this single line: $TOKEN

After completing the task, you MUST write a file named status.json in the current directory with exactly this JSON structure:
{\"claim\": \"TASK_DONE\", \"summary\": \"<one short sentence describing what you did>\"}
The claim field must be one of: TASK_DONE, TASK_FAILED, NEEDS_INPUT."

  d=$(fresh_dir "s2-$provider-$i")
  case "$provider" in
    claude)
      run_logged "s2-$provider-$i" 300 "$d" \
        claude -p --output-format json --permission-mode bypassPermissions "$PROMPT"
      ;;
    codex)
      run_logged "s2-$provider-$i" 300 "$d" \
        codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "$PROMPT"
      ;;
  esac

  # 관측 기록: status.json (a) 존재 (b) 유효 JSON (c) claim 필드 포함
  {
    if [[ -f "$d/status.json" ]]; then
      echo "status_exists: yes"
      if python3 -c "import json,sys; json.load(open('$d/status.json'))" 2>/dev/null; then
        echo "status_valid_json: yes"
        claim=$(python3 -c "import json; print(json.load(open('$d/status.json')).get('claim',''))" 2>/dev/null)
        echo "status_claim: ${claim:-<missing>}"
      else
        echo "status_valid_json: no"
      fi
    else
      echo "status_exists: no"
    fi
    if [[ -f "$d/result.txt" ]] && grep -qF "$TOKEN" "$d/result.txt"; then
      echo "task_artifact_ok: yes"
    else
      echo "task_artifact_ok: no"
    fi
  } >> "$LOGS/s2-$provider-$i.meta"
done

# 집계
{
  echo "== S2 aggregate ($provider, N=$N) =="
  ok=0
  for i in $(seq 1 "$N"); do
    m="$LOGS/s2-$provider-$i.meta"
    e=$(grep -c '^status_exists: yes' "$m")
    v=$(grep -c '^status_valid_json: yes' "$m")
    c=$(grep -c '^status_claim: TASK_DONE\|^status_claim: TASK_FAILED\|^status_claim: NEEDS_INPUT' "$m")
    rc=$(grep '^exit_code:' "$m" | awk '{print $2}')
    line="run $i: exit=$rc exists=$e valid=$v claim_ok=$c"
    echo "$line"
    [[ "$e" == 1 && "$v" == 1 && "$c" == 1 ]] && ok=$((ok+1))
  done
  echo "status_json_complete: $ok/$N (missing rate: $((N-ok))/$N)"
} | tee "$LOGS/s2-$provider-summary.txt"
