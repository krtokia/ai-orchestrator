#!/usr/bin/env bash
# S6. usage 관측 — 공식 조회 수단 탐색 (직접 관측 가능한 부분만; 문서 조사는 별도 기록)
set -u
source "$(dirname "$0")/lib.sh"
provider="$1"
out="$LOGS/s6-$provider.txt"
: > "$out"

case "$provider" in
  claude)
    {
      echo "== claude --help 에서 usage/limit 관련 항목 =="
      claude --help 2>&1 | grep -in 'usage\|limit\|quota' || echo "(none)"
      echo
      echo "== 'claude usage' 서브커맨드 존재 여부 =="
      claude usage 2>&1 | head -5
      echo "exit=$?"
      echo
      echo "== headless 결과 JSON의 usage 필드 (s1-claude.out에서) =="
      python3 -c "
import json
j = json.load(open('$LOGS/s1-claude.out'))
print('usage keys:', list(j.get('usage', {}).keys()))
print('total_cost_usd:', j.get('total_cost_usd'))
print('modelUsage models:', list(j.get('modelUsage', {}).keys()))
print('rate-limit related keys at top level:', [k for k in j if 'limit' in k.lower() or 'rate' in k.lower()])
" 2>&1
      echo
      echo "== 구독 한도(5h/주간 윈도) 상태를 반환하는 headless 수단 =="
      echo "(interactive /usage 화면 외 CLI 플래그·서브커맨드 없음 — 위 help 스캔 근거)"
    } >> "$out"
    ;;
  codex)
    {
      echo "== codex --help 에서 usage/limit 관련 항목 =="
      codex --help 2>&1 | grep -in 'usage\|limit\|quota' || echo "(none)"
      echo
      echo "== 'codex usage' 서브커맨드 존재 여부 =="
      codex usage 2>&1 | head -5
      echo "exit=$?"
      echo
      echo "== 오늘 생성된 codex 세션 rollout 파일에서 rate_limit 스냅샷 탐색 =="
      today=$(date +%Y/%m/%d)
      dir="$HOME/.codex/sessions/$today"
      if [[ -d "$dir" ]]; then
        found=$(grep -l 'rate_limit' "$dir"/rollout-*.jsonl 2>/dev/null | head -3)
        if [[ -n "$found" ]]; then
          echo "rate_limit 문자열 포함 파일:"
          echo "$found"
          echo "--- 첫 스냅샷 예시 ---"
          grep -h -o '"rate_limits":{[^}]*}[^}]*}[^}]*}' $(echo "$found" | head -1) 2>/dev/null | head -2
          grep -h '"rate_limits"' $(echo "$found" | head -1) | head -1 | python3 -c "
import json,sys
line = sys.stdin.readline()
ev = json.loads(line)
def find(obj, key):
    if isinstance(obj, dict):
        if key in obj: return obj[key]
        for v in obj.values():
            r = find(v, key)
            if r is not None: return r
    if isinstance(obj, list):
        for v in obj:
            r = find(v, key)
            if r is not None: return r
    return None
print(json.dumps(find(ev, 'rate_limits'), indent=2))
" 2>&1
        else
          echo "(오늘 세션 파일에 rate_limit 문자열 없음)"
        fi
      else
        echo "(세션 디렉터리 없음: $dir)"
      fi
    } >> "$out"
    ;;
esac
cat "$out"
