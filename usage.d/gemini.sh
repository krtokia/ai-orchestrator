#!/bin/bash
# gemini(Antigravity) 구독 한도 조회 — 비공식 cloudcode-pa API.
# project id는 loadCodeAssist로 동적 획득(하드코딩 금지), 쿼터는
# fetchAvailableModels의 quotaInfo.remainingFraction. 깨지면 이 파일만 고치면 된다.
# 출력 계약은 usage.d/claude.sh 상단 주석 참고.
set -euo pipefail

TOKEN_FILE="$HOME/.gemini/antigravity-cli/antigravity-oauth-token"
TOKEN=$(jq -r '.token.access_token' "$TOKEN_FILE")
API="https://cloudcode-pa.googleapis.com/v1internal"

PROJECT=$(curl -sf --max-time 15 -X POST "$API:loadCodeAssist" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "User-Agent: antigravity" -d '{"metadata":{"pluginType":"GEMINI"}}' \
  | jq -r '.cloudaicompanionProject // empty')
[ -n "$PROJECT" ] || { echo "project id 조회 실패 (토큰 만료?)" >&2; exit 1; }

# 쿼터는 모델 개별이 아니라 버킷 단위(Gemini 공용 / Claude·GPT-OSS)로 겹친다 —
# (remainingFraction, resetTime) 조합으로 중복 제거하고, 대표 모델명으로 라벨링.
curl -sf --max-time 15 -X POST "$API:fetchAvailableModels" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "User-Agent: antigravity" -d "{\"project\": \"$PROJECT\"}" |
jq '{limits: [
  .models | to_entries
  | map(select(.value.quotaInfo.remainingFraction != null
               and (.value.displayName // "") != ""))
  | group_by(.value.quotaInfo.resetTime)
  | .[]
  | (.[0].value) as $m
  | {label: (if ($m.displayName | test("Gemini")) then "Gemini"
             else "Claude/GPT-OSS" end),
     percent: ((1 - $m.quotaInfo.remainingFraction) * 100 | round),
     resets_at: $m.quotaInfo.resetTime,
     severity: (if $m.quotaInfo.remainingFraction <= 0.2 then "warning"
                else "normal" end)}
]}'
