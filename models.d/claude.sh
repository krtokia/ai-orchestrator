#!/bin/bash
# claude 모델 목록 조회 — /v1/models + OAuth (usage.d/claude.sh와 같은 인증,
# 비공식 경로 — 깨지면 이 파일만 고치면 된다)
#
# 출력 계약 (stdout JSON):
#   {"models": [{"id": "...", "name": "...", "note": "<선택>"}]}
# 실패 시: 비정상 종료 (stderr 마지막 줄이 오류 메시지로 표시된다)
set -euo pipefail

TOKEN=$(jq -r '.claudeAiOauth.accessToken' ~/.claude/.credentials.json)
curl -sf --max-time 15 "https://api.anthropic.com/v1/models?limit=50" \
  -H "Authorization: Bearer $TOKEN" \
  -H "anthropic-beta: oauth-2025-04-20" \
  -H "anthropic-version: 2023-06-01" |
jq '{models: [.data[] | {
      id: .id,
      name: .display_name,
      note: ("출시 " + (.created_at | split("T")[0]))}]}'
