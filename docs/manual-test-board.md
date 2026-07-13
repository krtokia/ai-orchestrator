# 손테스트 가이드 — 게시판 통합 테스트 (P2 엔진 완주)

목적: 실제 프로젝트를 git workspace로 잡고 **Task 투입 → 텔레그램 질문 왕복 → 브랜치 주차 →
사람 리뷰·머지 → DONE**까지 전 구간을 완주한다. 메인 Task는 claude, 사이드 Task는 codex로
돌려 두 공급자 경로를 모두 태운다. 개별 기능의 커버리지는 기존 가이드
(daemon/parking/telegram)가 담당하고, 여기서는 **전체가 하나로 이어지는지**를 본다.

**전제**: 터미널 ① 데몬, ② Telegram 어댑터, ③ 명령 입력. ①②는 켜둔 채 진행한다.
Task는 쓰기 슬롯 1개라 순차 실행된다 — 2번 Task는 1번이 끝나고 머지한 **뒤에** 넣는다 (순서 중요).

## 0. 준비

**타임아웃 상향** (게시판 구현 Run은 10분을 넘을 수 있다). `orc.json`:

```json
"timeout_s": 1800,
```

(TIMED_OUT이 나도 세션 resume 재시도 2회가 받쳐주지만, 깔끔한 완주를 위해 올려둔다. 끝나면 되돌려도 됨.)

**워크스페이스**: 빈 git 저장소 + 최초 커밋 (base 브랜치 `main`이 존재해야 `orc/task-N` 분기가 가능하다):

```bash
export WS=~/board-test
mkdir -p $WS && cd $WS
git init -b main
git commit --allow-empty -m "init"
```

## 1. 게시판 Task 투입 (claude)

터미널 ③, 프로젝트 루트에서:

```bash
python3 -m orc task add "Build a simple bulletin board web app in this repository. Requirements: Python, SQLite storage, features: list posts, create a post (title + content), delete a post. Before writing any code, you MUST first ask the user one NEEDS_INPUT question (id q1) with options [\"Flask\", \"stdlib http.server\"] asking which HTTP stack to use, and wait for the answer. Implement according to the answer. If you need third-party packages, create a venv at .venv and install them there. Write a short RUN.md explaining how to start the app (do NOT write README.md - that is another task's job). Verify the server starts, then make sure to stop it - do not leave any process running when you finish." --workspace $WS
```

폰에서 확인할 흐름:

1. `❓ Task N ...` 질문 푸시 + **Flask / stdlib http.server 버튼**
2. 원하는 쪽 탭 (Flask 추천 — venv 설치 경로까지 검증됨) → `답변 저장 — 데몬이 재개한다`
3. 데몬 로그(①)에서 같은 세션 resume 후 구현 진행 (수 분 소요)
4. `✅ Task N ... 구현 완료 → REVIEW` 푸시 + [완료 처리] 버튼 — **아직 누르지 말 것** (먼저 리뷰)

중간에 폰에서 `/list`, `/show N`으로 진행 상태를 봐도 된다 (RUNNING 중에도 어댑터는 응답한다).

## 2. 리뷰 → 머지 → 완료 (사람이 P3 역할)

```bash
cd $WS
git branch                          # orc/task-N 확인 (HEAD는 task 브랜치에 있음)
git log --oneline orc/task-N        # 마지막에 [orc-park] 커밋
git status                          # 트리 클린이어야 함
```

앱을 직접 돌려본다 (RUN.md 참고, Flask 선택 기준 예시):

```bash
source .venv/bin/activate 2>/dev/null
python3 app.py     # 또는 RUN.md에 적힌 명령
```

브라우저에서 `http://localhost:5000` (포트는 RUN.md 확인) → **글 작성 / 목록 / 삭제** 동작 확인 후 서버 Ctrl+C.

이상 없으면 main에 머지하고, **폰에서 [완료 처리] 버튼** 탭 (또는 `/complete N`):

```bash
git checkout main
git merge orc/task-N
```

확인: `/list` → `#N DONE`.

## 3. 사이드 Task: README 작성 (codex)

머지가 끝난 **뒤에** 투입한다 (codex Task의 브랜치는 main에서 분기하므로, 머지 전이면 게시판 코드가 안 보인다):

```bash
python3 -m orc task add "Read the code in this repository and write README.md in Korean: what this bulletin board app does, how to run it, and the file structure. Do not modify any code files." --workspace $WS --provider codex
```

확인할 것:

- 데몬 로그(①): `provider codex`로 Run 진행
- `✅ REVIEW` 푸시 → `cd $WS && git log --oneline orc/task-M` 에 README 커밋(+주차) 확인
- `python3 -m orc task show M` → `last_session_id`가 채워져 있는지 (codex는 정상 종료 후 세션 회수 — 이게 비어 있으면 다음 작업 1번(세션 선기록)의 근거 데이터가 된다)
- README.md 내용 훑고 main 머지 → 완료 버튼

## 4. 이상 신호가 오면

| 폰 알림 | 의미 | 대응 |
|---|---|---|
| `⛔ BLOCKED(TRANSIENT_RETRY_EXHAUSTED)` | 타임아웃 3회 초과 | `orc.json` timeout 상향 후 `/unblock N` (세션 이어감) |
| `⛔ BLOCKED(SEMANTIC_FAILURE)` | 에이전트가 실패 보고 | `/show N` + `var/runs/<run>/` 로그 확인 후 `/unblock N` 또는 `/cancel N` |
| `⛔ BLOCKED(PRECONDITION_FAILED)` | 더티 트리 등 전제 실패 | `cd $WS && git status`로 수습 후 `/unblock N` |
| `⛔ BLOCKED(WORKSPACE_VIOLATION)` | 에이전트가 브랜치 이탈 | 자동 복구 없음 — 워크스페이스 직접 수습 후 `/unblock N` |

완주하면: **P2 실행 엔진 + 원격 질문 왕복 + 두 공급자 + 브랜치 주차·머지**가 실제 프로젝트에서
한 사이클로 검증된 것. 다음 단계(오퍼레이터 AI)는 이 사이클의 "사람 몫"(Task 작성, 리뷰 판단)을
줄여가는 작업이 된다.
