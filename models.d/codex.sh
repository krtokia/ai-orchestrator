#!/bin/bash
# codex 모델 목록 조회 — `codex app-server` JSON-RPC (model/list, params 필수).
# usage.d/codex.sh와 같은 통로. 깨지면 이 파일만 고치면 된다.
# 출력 계약은 models.d/claude.sh 상단 주석 참고.
set -euo pipefail

coproc C { codex app-server 2>/dev/null; }
trap 'kill "$C_PID" 2>/dev/null || true' EXIT

printf '%s\n' \
  '{"method":"initialize","id":0,"params":{"clientInfo":{"name":"orc-models","title":"orc models","version":"1.0"}}}' \
  >&"${C[1]}"
while IFS= read -r -t 10 -u "${C[0]}" line; do
  jq -e '.id == 0' <<<"$line" >/dev/null 2>&1 && break
done

printf '%s\n' \
  '{"method":"initialized","params":{}}' \
  '{"method":"model/list","id":1,"params":{}}' \
  >&"${C[1]}"
while IFS= read -r -t 10 -u "${C[0]}" line; do
  if jq -e '.id == 1' <<<"$line" >/dev/null 2>&1; then
    jq '
      if .error then error("RPC 오류: " + .error.message) else
      {models: [.result.data[]
        | select(.hidden != true)
        | {id: .id, name: .displayName,
           note: ((.description // "")
                  + (if .supportedReasoningEfforts then
                       " (추론: " + ([.supportedReasoningEfforts[].reasoningEffort]
                                     | join("/")) + ")"
                     else "" end))}]}
      end' <<<"$line"
    exit 0
  fi
done
echo "codex app-server 응답 없음" >&2
exit 1
