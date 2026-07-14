#!/bin/bash
# claude 구독 한도 조회 (비공식 OAuth 엔드포인트 — 깨지면 이 파일만 고치면 된다)
#
# 출력 계약 (stdout JSON):
#   {"limits": [{"label": "...", "percent": 0-100,
#                "resets_at": "<ISO8601|null>", "severity": "normal|..."}],
#    "note": "<선택 — 하단 참고 문구>"}
# 실패 시: 비정상 종료 (stderr 마지막 줄이 오류 메시지로 표시된다)
set -euo pipefail

TOKEN=$(jq -r '.claudeAiOauth.accessToken' ~/.claude/.credentials.json)
curl -sf --max-time 15 https://api.anthropic.com/api/oauth/usage \
  -H "Authorization: Bearer $TOKEN" \
  -H "anthropic-beta: oauth-2025-04-20" |
jq '{limits: [.limits[] | select(.percent != null) | {
      label: (if .kind == "session" then "세션(5시간)"
              elif .kind == "weekly_all" then "주간 전체"
              else ("주간 " + (.scope.model.display_name // "모델별")) end),
      percent: .percent,
      resets_at: .resets_at,
      severity: .severity}]}'
