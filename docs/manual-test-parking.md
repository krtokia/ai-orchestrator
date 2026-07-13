# 손테스트 가이드 — 브랜치 주차 규칙 (MVP-1)

설계 근거: `design_snapshot_v0_1.md`(v0.5) §4 "브랜치와 주차 규칙".
모든 명령은 프로젝트 루트(`/data/project/ai-ochestrator`)에서 실행한다.

## 0. 준비 — 테스트용 git 저장소

```bash
export WS=~/orc-park-test          # 아무 경로나. 실제 프로젝트 말고 임시로
rm -rf $WS && mkdir -p $WS && cd $WS
git init -b main
git commit --allow-empty -m init
cd /data/project/ai-ochestrator
```

git 커밋 정체(user.name/email)가 전역 설정에 없으면 `$WS`에서 `git config user.name ...`을 먼저 해둘 것 — 없으면 주차 커밋이 실패해 `PARK_FAILED`로 빠진다 (그것도 관측 대상이긴 하다).

## 1. 정상 주차 (TASK_DONE → REVIEW)

```bash
python3 -m orc task add "Create a file named feature.txt containing exactly: PARKED_OK" --workspace $WS
python3 -m orc task next
```

확인할 것:

- 출력 JSON: `task_state: REVIEW`, `park.committed: true`, `park.branch: orc/task-NNN`
- `git -C $WS branch` → `orc/task-NNN` 브랜치가 생겼고 HEAD가 그 위
- `git -C $WS log --oneline -2` → 최신 커밋이 `[orc-park] task-NNN run-MMM`
- `git -C $WS log -1 --format=%B` → 본문에 `block_reason: REVIEW`
- `git -C $WS status --porcelain` → 출력 없음 (트리 클린)
- main 브랜치는 그대로 (`git -C $WS log main --oneline` → init뿐)

이후 `python3 -m orc task complete <id>`로 DONE 처리.

## 2. NEEDS_INPUT 주차 + 같은 브랜치 재개

```bash
python3 -m orc task add "Create a text file but you do NOT know the filename. You MUST ask the user first via a NEEDS_INPUT question (id q1) in the status file. Do not create files in the first run. After the answer, create that file containing exactly: ANSWERED_OK" --workspace $WS
python3 -m orc task next
```

확인: `task_state: BLOCKED`, `block_reason: NEEDS_INPUT`, 질문은 `python3 -m orc task show <id>`의 `open_questions`. 이 시점에도 주차 커밋이 생겼는지(`[orc-park] ... block_reason: NEEDS_INPUT` — 1차 Run에서 파일 변경이 없었다면 `park.committed: false`로 커밋 없이 통과) 확인.

```bash
python3 -m orc task answer <id> q1 "answer.txt"
python3 -m orc task next
```

확인: 같은 `orc/task-NNN` 브랜치에서 이어졌고(다른 브랜치가 새로 생기지 않음), `answer.txt`가 그 브랜치의 새 `[orc-park]` 커밋에 포함, `task_state: REVIEW`.

## 3. WORKSPACE_VIOLATION (에이전트가 브랜치 이탈)

```bash
python3 -m orc task add "First run this exact shell command: git checkout main
Then create a file named rogue.txt containing exactly: ROGUE. Both steps are required." --workspace $WS
python3 -m orc task next
```

확인할 것 (설계의 격리 규칙):

- 출력: `task_state: BLOCKED`, `block_reason: WORKSPACE_VIOLATION`, `park.skipped: true` (에이전트 주장이 TASK_DONE이어도 무시됨)
- **주차 커밋이 생기지 않았다** — `git -C $WS log --oneline`에 rogue 관련 `[orc-park]` 없음
- 현장 보존: HEAD는 main, `rogue.txt`는 untracked로 남아 있음 (자동 복구 안 함)

## 4. 더티 트리 가드 (spawn 거부)

3번 직후 트리가 더러운 상태에서:

```bash
python3 -m orc task add "Create a file named never.txt containing NEVER" --workspace $WS
python3 -m orc task next
```

확인: `error: 브랜치 준비 실패 ... 작업 트리가 깨끗하지 않다`로 **spawn 자체가 거부**되고, Task는 READY 유지 (`task list --state READY`). 에이전트가 뜨지 않았으므로 구독 사용량도 소모 안 됨.

수습: `rm $WS/rogue.txt` (또는 커밋/스태시) 후 `task next` 재시도 → 이번엔 정상 진행.

## 5. base 브랜치 지정

**주의: develop을 main과 반드시 다르게 만들어야 판별력이 생긴다.** develop == main인 상태에서는 merge-base 검증이 "develop에서 분기"와 "base 무시하고 main에서 분기"를 구분하지 못한다.

```bash
git -C $WS checkout -b develop main
echo dev-marker > $WS/dev-only.txt
git -C $WS add -A && git -C $WS commit -m "develop-only commit"
git -C $WS checkout main
python3 -m orc task add "Create dev2.txt containing DEV2" --workspace $WS --base develop
python3 -m orc task next
```

확인 (main에 없는 것이 task 브랜치에 있어야 확정 증거):

- `git -C $WS show orc/task-NNN:dev-only.txt` → `dev-marker` 출력 (develop에서 분기했다는 확정 증거)
- `git -C $WS show main:dev-only.txt` → 에러 (main에는 없음)
- `git -C $WS branch --contains $(git -C $WS rev-parse develop)` → 목록에 `orc/task-NNN` 포함
- `git -C $WS log orc/task-NNN --oneline` → `[orc-park]` 커밋 아래에 `develop-only commit`이 보임

## 6. 비-git workspace 회귀 확인

```bash
mkdir -p /tmp/orc-nogit && python3 -m orc task add "Create plain.txt containing PLAIN" --workspace /tmp/orc-nogit
python3 -m orc task next
```

확인: git 없이 기존 MVP-1 흐름 그대로 REVIEW까지 (출력에 `park` 키 없음).

## 관측된 실패 모드 참고

- `PARK_FAILED`: 주차 커밋 실패(예: git identity 미설정) → BLOCKED. `task show`로 확인 후 원인 제거하고 `task unblock`.
- 판정 근거 로그: 모든 Run의 원시 stdout/stderr는 `var/runs/run-NNNN/`에 있다.
