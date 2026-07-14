#!/bin/bash
# codex 구독 한도 조회 — `codex app-server` JSON-RPC (account/rateLimits/read).
# 깨지면 이 파일만 고치면 된다. 출력 계약은 claude.sh 상단 주석 참고.
set -euo pipefail

coproc C { codex app-server 2>/dev/null; }
trap 'kill "$C_PID" 2>/dev/null || true' EXIT

printf '%s\n' \
  '{"method":"initialize","id":0,"params":{"clientInfo":{"name":"orc-usage","title":"orc usage","version":"1.0"}}}' \
  >&"${C[1]}"
while IFS= read -r -t 10 -u "${C[0]}" line; do
  jq -e '.id == 0' <<<"$line" >/dev/null 2>&1 && break
done

printf '%s\n' \
  '{"method":"initialized","params":{}}' \
  '{"method":"account/rateLimits/read","id":1}' \
  >&"${C[1]}"
while IFS= read -r -t 10 -u "${C[0]}" line; do
  if jq -e '.id == 1' <<<"$line" >/dev/null 2>&1; then
    jq '
      if .error then error("RPC 오류: " + .error.message) else
      {limits: [ .result.rateLimits
        | .primary, .secondary
        | select(. != null)
        | {label: (if .windowDurationMins == 300 then "세션(5시간)"
                   elif .windowDurationMins == 10080 then "주간"
                   else "\(.windowDurationMins)분 창" end),
           percent: (.usedPercent | floor),
           resets_at: (try (.resetsAt | gmtime
                            | strftime("%Y-%m-%dT%H:%M:%S+00:00"))
                       catch null),
           severity: (if .usedPercent >= 80 then "warning"
                      else "normal" end)}]}
      end' <<<"$line"
    exit 0
  fi
done
echo "codex app-server 응답 없음" >&2
exit 1
