# 손테스트 — v0.9 모델 단위 배분 (§19)

오프라인 e2e(가짜 에이전트, 40건)와 `/models`·한도 스냅샷의 실 API 검증은 완료
(2026-07-14). 여기는 **실 에이전트 + 실봇**으로 확인할 것만 남긴다.

사전: `just restart` (데몬+어댑터 재시작 — 코드 반영)

## 1. /models(프리셋) vs just models(전체)

- 폰에서 `/models` → **등록 프리셋만** 간결하게: `[claude]` fable/opus/sonnet/haiku,
  `[codex]` 프리셋 없음, `[gemini]` flash(기본)/flash-hi/pro. 전체 목록 아님
- 터미널 `just models`(= `orc models`) → **공급자 제공 전체**(claude 10종·codex
  6종·gemini 8종) + 프리셋 대조 — orc.json 등록 참고용 발견 도구

## 2. 사용자 명시 배분 (배분 1단)

- `/add test1 claude:haiku README에 오타가 있으면 고쳐줘` (아무 간단한 일)
- 확인:
  - 회신에 `[claude:haiku]` 표기
  - 데몬 로그: `WORKING: task N 실행 (claude:haiku)`
  - 실제 모델 사용 확인: `grep -o '"model":"[^"]*"' var/runs/run-<id>/stdout.log`
    → `claude-haiku-4-5-...`가 나와야 한다
- 오타 방어: `/add test1 claude:sonet 아무거나` → 오류 + `/models` 안내
  (Task 미투입)

## 3. 플래너 배정 (배분 2단 — 성격+잔여 한도)

- `/plan test1 <적당한 2~3 Task짜리 목표>` → 인터뷰 → 계획 제안
- 확인:
  - 계획 푸시의 Task마다 `[작업자→리뷰어]`에 모델 표기가 붙는지
    (예: `[claude:sonnet→codex]`) — 프리셋 없는 codex는 `codex`만
  - 리뷰어가 작업자와 **다른 provider**로 배정되는지 (같으면 최소 다른 모델)
  - 한도 여유가 없는 모델(현재 fable 77%)을 피하는 경향이 있는지 (참고 관찰 —
    강제 규칙은 아님)
- 승인 → 실행 → 자식 Task의 실제 `--model` 반영을 2번과 같은 방법으로 확인

## 4. 오퍼레이터 (모델 교체 + 배정 대행)

- `/op` → 현재 오퍼레이터와 "provider:프리셋" 안내 확인
- `/op claude:haiku` → 교체. 아무 말 걸어서 대화 정상 확인
  (`var/runs/operator/` 최신 로그에서 `--model` 확인 가능)
- 자유 텍스트로 일 시키기: "test1에서 ~~~ 해줘, 간단한 거니까 싼 모델로"
  → 오퍼레이터가 add_task에 `claude:haiku` 류를 배정하는지 (회신의 `[...]` 표기)
- `/op claude` 로 원복

## 5. 회귀 확인 (모델 미지정 경로)

- `/add test1 아무 간단한 일` (모델 표기 없이) → 현행과 동일하게 동작,
  `--model` 미전달 (stdout.log의 model은 CLI 기본값)
- `/usage` 정상 동작 (스냅샷과 별개 경로)

## 6. gemini provider (Antigravity `agy`)

어댑터 자체는 실 `agy` e2e 통과(run 봉투·세션 회수·`--add-dir` 쓰기 + resume 문맥
회수). 여기는 파이프라인 안에서의 실봇 확인.

- `/models` → `[gemini]`에 등록 프리셋(flash/flash-hi/pro, 기본 flash).
  전체 표시명 목록(Gemini/Claude/GPT-OSS)은 `just models`에서 확인
- `/usage` → gemini 두 버킷(Gemini 공용 / Claude·GPT-OSS) % 표시
- `/add test1 gemini 간단한 일` → 기본 flash로 실행. 완주 확인
  (`grep 'Created conversation' var/runs/run-<id>/agy.log`로 세션 회수 확인,
  git workspace면 주차 커밋까지)
- `/add test1 gemini:pro 조금 더 복잡한 일` → pro 반영
- **크로스 provider 리뷰**: gemini 작업 Task가 REVIEW 도달 시 리뷰어가
  codex/claude로 붙는지 (교차 리뷰 §14). 반대로 `reviewer.provider`를 gemini로
  두고 claude/codex 작업을 gemini가 리뷰하는 것도 가능
- NEEDS_INPUT 왕복이 gemini에서도 되는지(질문→답변→**같은 conversation resume**):
  질문을 유발하는 모호한 `/add` 후 버튼/답장 답변 → 재개 확인

## 판정 기록

| # | 시나리오 | 결과 | 비고 |
|---|---|---|---|
| 1 | /models(프리셋) vs just models(전체) | | |
| 2 | 명시 배분 + 오타 방어 | | |
| 3 | 플래너 배정 (교차 리뷰) | | |
| 4 | 오퍼레이터 교체·대행 배정 | | |
| 5 | 미지정 회귀 + /usage | | |
| 6 | gemini run/resume + 크로스 리뷰 | | |
