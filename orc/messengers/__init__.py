"""메신저 어댑터 (설계 v0.5 §9 — Telegram 우선, Slack/자체 앱은 같은 계약의 구현체로 추가).

메신저 공통 계약:
- 아웃바운드: notifications 아웃박스(DB) 드레인 → 채널 푸시.
  전이 발생 지점(tasks/daemon)은 메신저를 모른다 — DB에 행만 남긴다.
- 인바운드: 채널 입력 → 기존 Task 명령(tasks.answer/complete/...)으로 매핑.
  상태 전이 규칙은 전부 tasks.py 소관이며 어댑터는 호출만 한다.
"""
