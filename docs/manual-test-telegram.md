# 손테스트 가이드 — Telegram 어댑터

설계 근거: `design_snapshot_v0_1.md`(v0.5) §9 메신저 인터페이스, §11 chat ID 화이트리스트.
모든 명령은 프로젝트 루트에서. 오프라인 로직(아웃박스 기록·렌더링·콜백·명령 디스패치·화이트리스트)은
가짜 API 스모크로 검증 완료 — 이 가이드는 **실제 Telegram 왕복**만 다룬다.

**전제**: 터미널 3개가 필요하다 — ① 데몬, ② 어댑터, ③ 명령 입력용.
non-git 워크스페이스 기준 (`export WS=/tmp/orc-tg-test && mkdir -p $WS`).

## 0. 사전 준비 (1회)

1. Telegram에서 [@BotFather](https://t.me/BotFather)에게 `/newbot` → 봇 이름/username 지정 → **토큰** 수령
2. 토큰을 환경변수로:

```bash
export ORC_TELEGRAM_TOKEN="123456:ABC-..."   # 어댑터를 띄울 셸에서
```

(orc.json의 `telegram.token`에 직접 넣어도 되지만, 커밋 위험이 있어 env 권장)

## 1. chat ID 확인 (설정 모드)

`orc.json`의 `telegram.chat_ids`가 빈 배열인 상태에서:

```bash
python3 -m orc telegram
```

- `설정 모드: chat_ids가 비어 있다...` 로그 확인
- 폰에서 봇을 찾아 `/start` 전송 → 콘솔에 `[무시] 미허용 chat 123456789: '/start'` — **이 숫자가 내 chat ID**
- 봇은 **아무 응답도 하지 않아야 한다** (미허용 chat에는 침묵)
- Ctrl+C로 종료 → `orc.json`의 `chat_ids`에 `[123456789]` 기입

## 2. 시작·원격 조회 명령

```bash
python3 -m orc telegram        # 터미널 ②
```

- 폰으로 `🤖 orc Telegram 어댑터 시작...` 수신
- `/help` → 명령 목록 수신
- `/list` → 기존 Task 목록 (없으면 `Task 없음`)
- `/show 999` → `Task 999 없음` (에러가 아니라 정상 응답)

## 3. NEEDS_INPUT 왕복 → 완료 버튼 (핵심 시나리오)

어댑터(②)와 데몬(①)을 둘 다 띄운 상태에서, 터미널 ③:

```bash
python3 -m orc daemon --poll 2     # 터미널 ①
python3 -m orc task add "Create a text file but you do NOT know the filename. You MUST ask the user first via a NEEDS_INPUT question (id q1) with options [\"alpha.txt\", \"beta.txt\"]. Do not create files in the first run. After the answer, create that file containing exactly: ANSWERED_OK" --workspace $WS
```

확인 순서 (전부 폰에서):

1. 데몬이 Run을 끝내면 `❓ Task N — ...  에이전트가 답변을 기다린다 (질문 1개)` 푸시
2. 이어서 `[q1] ...` 질문 메시지 + **alpha.txt / beta.txt 버튼**
3. 버튼 하나 탭 → toast `답변 저장 — 데몬이 재개한다`, 원본 메시지에 `➡️ 답변: alpha.txt` 덧붙고 버튼 사라짐
4. 데몬 로그(①)에서 같은 세션 resume으로 후속 Run 진행
5. `✅ Task N — ... 구현 완료 → REVIEW` 푸시 + **[완료 처리 (DONE)] 버튼**
6. `cat $WS/alpha.txt` → `ANSWERED_OK` 확인 후 완료 버튼 탭 → `➡️ DONE 처리됨`
7. `/list` → `#N DONE ...`

추가 확인: 3에서 답한 버튼을 **한 번 더** 탭 → toast `이미 답변된 질문` (중복 방어).

## 4. 자유 답변 (/answer)

옵션 없는 질문 유도:

```bash
python3 -m orc task add "Ask the user via a NEEDS_INPUT question (id q1, no options) what content to write into note.txt. Do not create files in the first run. After the answer, create note.txt with exactly that content." --workspace $WS
```

- 질문 푸시에 버튼이 **없고** `자유 답변: /answer N q1 <내용>` 안내만 있어야 한다
- 폰에서 `/answer N q1 hello orc` → `답변 저장 — Task N READY, 데몬이 재개한다`
- REVIEW 푸시 후 `cat $WS/note.txt` → `hello orc`

## 5. 밀린 알림 (아웃박스 내구성)

어댑터(②)를 **끈 상태**에서:

```bash
python3 -m orc task add "Create durable.txt containing OK" --workspace $WS
# 데몬이 REVIEW까지 보낸 뒤
python3 -m orc telegram
```

- 시작 메시지에 `(밀린 알림 1건 전송)` 표기 + 직후 `✅ Task N ... REVIEW` 푸시
- 어댑터가 꺼져 있던 동안의 전이가 유실되지 않아야 한다

## 6. 중복 인스턴스 락

어댑터가 떠 있는 상태에서 다른 터미널:

```bash
python3 -m orc telegram
# → error: 어댑터가 이미 실행 중이다 (lock: .../var/telegram.lock)
```

## 7. 화이트리스트 (가능하면)

다른 Telegram 계정(가족 폰 등)에서 봇에게 `/list` 전송:

- 봇 무응답 + 어댑터 콘솔에 `[무시] 미허용 chat ...` 로그만
