#!/bin/bash
# gemini(Antigravity) 모델 목록 조회 — `agy models`가 실제 --model에 넣을 표시명을
# 준다(프리셋 id는 이 표시명). 깨지면 이 파일만 고치면 된다.
# 출력 계약은 models.d/claude.sh 상단 주석 참고.
set -euo pipefail

AGY="${AGY_BIN:-$HOME/.local/bin/agy}"
command -v "$AGY" >/dev/null 2>&1 || AGY="agy"

# `agy models`는 표시명만 한 줄씩 출력한다 (선택 가능한 모델 = --model 값).
"$AGY" models 2>/dev/null | jq -R -s '{
  models: [splits("\n") | select(length > 0)
           | {id: ., name: .}]
}'
