# 손테스트 가이드 — 데몬 (MVP-1)

설계 근거: `design_snapshot_v0_1.md`(v0.5) §3 이벤트 드리븐 데몬, §4 "데몬 재시작 시 RUNNING 복구".
모든 명령은 프로젝트 루트에서.

**워크스페이스 전제**: 이 가이드의 1~4번은 **non-git 워크스페이스 기준**이다 (`export WS=/tmp/orc-daemon-test && mkdir -p $WS`). non-git에서는 주차·HEAD 검증·사전 트리 검사가 의도적으로 꺼진다(2급 워크스페이스, 설계 §6) — 그 불변식들의 커버리지는 `manual-test-parking.md`가 담당한다. **5번(전제 실패 격리)과 6번(git 크래시 복구 주차)만 git 워크스페이스를 전제한다.**

## 1. 큐 드레인 (--once)

```bash
python3 -m orc task add "Create d1.txt containing D1" --workspace $WS
python3 -m orc task add "Create d2.txt containing D2" --workspace $WS
python3 -m orc daemon --once
```

확인할 것:

- 로그에 `WORKING: task A` → 완료 → `WORKING: task B` — **동시가 아니라 순차** (쓰기 슬롯 1개)
- 각 줄에 `run N SUCCEEDED/TASK_DONE → REVIEW`
- `READY 큐 비어 있음 — once 모드 종료`로 스스로 종료
- `d1.txt`, `d2.txt` 생성 확인

## 2. 상주 모드 + 안전 종료

```bash
python3 -m orc daemon --poll 2   # 포그라운드로 띄워두고
```

- 큐가 비어 있으면 `IDLE` 또는 `WAITING: ...` 한 줄만 찍고 조용해야 한다 (반복 스팸 없음)
- **다른 터미널**에서 `python3 -m orc task add ...` → 몇 초 안에 데몬이 집어간다
- Ctrl+C (또는 `kill -TERM <pid>`) → `종료 요청 수신 ... 현재 Run 완료 후 종료` → Run 중이었다면 그 Run이 끝난 뒤 종료 (즉사하지 않음)

## 3. 중복 실행 방지 락

데몬이 떠 있는 상태에서 다른 터미널:

```bash
python3 -m orc daemon
# → error: 데몬이 이미 실행 중이다 (lock: .../var/daemon.lock)
```

## 4. 크래시 복구 (핵심 시나리오)

오케스트레이터가 Run 도중 죽은 상황을 재현한다:

```bash
python3 -m orc task add "Run this exact shell command and wait for it: sleep 300. Then create done.txt" --workspace $WS
python3 -m orc task next &          # 백그라운드 실행
ORC_PID=$!
sleep 20                            # 에이전트가 sleep을 띄울 때까지
pgrep -ax sleep | grep 300          # 에이전트의 자식이 돌고 있음을 확인
kill -9 $ORC_PID                    # 오케스트레이터만 즉사 (크래시 시뮬레이션)
```

이 시점의 고장 상태 확인:

```bash
pgrep -af claude | head -3          # 에이전트가 고아로 살아 있음
python3 -m orc task list --state RUNNING   # task가 RUNNING으로 고착
```

복구:

```bash
python3 -m orc daemon --recover-only
```

확인할 것 (설계 §4 규칙 그대로):

- 로그: `잔류 프로세스 트리 정리 (pid N)` / `INTERRUPTED 기록` / `RUNNING → READY (resume_next=1, 재시도 카운트 미소모)`
- `pgrep -af claude`, `pgrep -ax sleep | grep 300` → 아무것도 없음 (트리 정리)
- `python3 -m orc show <run_id>` → `run_state: INTERRUPTED`, `process_status: INTERRUPTED`, `agent_claim: null` (봉투 없이 데몬 직접 기록)
- `task show <id>` → `state: READY`, `requeued: 1`, `resume_next: 1`, **`transient_retries: 0`** (INTERRUPTED는 카운트 미소모), `last_session_id`에 선기록 세션 이관됨

이후 데몬을 다시 띄우면 이 task를 **같은 세션 resume으로 이어서** 실행한다 (sleep 태스크라면 또 300초 자니까, 확인만 했으면 `task cancel <id>`로 정리 권장).

복구는 데몬 시작 시에도 자동 수행된다 — `--recover-only`는 복구만 하고 루프 없이 종료하는 운영 도구.

## 5. 무인 전제 실패 격리 (핫루프 방지)

git 워크스페이스를 더럽혀 놓고 (untracked 파일 하나) 그 워크스페이스의 task를 큐에 넣은 뒤 데몬을 돌리면:

- 수동 `task next`는 에러를 뱉고 READY 유지 (사람이 보고 있으니)
- **데몬은** `BLOCKED(PRECONDITION_FAILED)`로 격리하고 다음 task로 넘어간다 — 같은 task를 무한 재시도하지 않는지 확인

수습 후 `task unblock <id>`로 복귀.

## 6. git workspace 크래시 복구 주차 (v0.5 확정 규칙)

git 저장소에서 4번과 같은 크래시를 재현한다. 태스크는 **파일을 먼저 만들고 나서** sleep하도록 지시해 크래시 시점에 트리가 더럽게 만든다:

```bash
export GWS=/tmp/orc-crash-git && rm -rf $GWS && mkdir -p $GWS
git -C $GWS init -b main && git -C $GWS commit --allow-empty -m init
python3 -m orc task add "First create wip.txt containing WIP. Then run this exact shell command and wait: sleep 300" --workspace $GWS
python3 -m orc task next &
sleep 25 && kill -9 $!
touch $GWS/.git/index.lock        # 지저분한 크래시 시뮬레이션 (git 연산 중 사망)
python3 -m orc daemon --recover-only
```

확인할 것:

- 로그: `잔류 index.lock 삭제 (workspace의 git 프로세스 없음 확인)` → `복구 주차 커밋 <sha>` → `READY (resume_next=1, 재시도 카운트 미소모)`
- `git -C $GWS log --oneline -1` → `[orc-park] task-NNN run-MMM`, 메시지 본문 `block_reason: INTERRUPTED`
- `git -C $GWS status --porcelain` → 빈 값 (wip.txt가 주차 커밋에 거둬짐)
- `.git/index.lock` 사라짐

**미완 병합 상태 격리** (에이전트 spawn 없이 상태만 조작해도 검증 가능):

```bash
touch $GWS/.git/MERGE_HEAD        # 미완 merge 시뮬레이션
echo dirty > $GWS/wip2.txt        # 트리도 실제 크래시처럼 더럽혀 놓는다
# task와 run을 모두 RUNNING 잔류 상태로 조작 (실제 크래시와 같은 DB 모양):
python3 -c "import sqlite3; c=sqlite3.connect('var/orc.db'); c.execute(\"UPDATE tasks SET state='RUNNING' WHERE id=<task_id>\"); c.execute(\"UPDATE task_runs SET run_state='RUNNING' WHERE id=(SELECT MAX(id) FROM task_runs WHERE task_id=<task_id>)\"); c.commit()"
python3 -m orc daemon --recover-only
# → BLOCKED(PARK_FAILED), "미완 병합 상태(MERGE_HEAD)" 로그, 주차 커밋 없음,
#   wip2.txt는 커밋되지 않고 그대로 남아야 함 (주차 시도 자체가 없었다는 증거)
# 정리: rm $GWS/.git/MERGE_HEAD $GWS/wip2.txt && python3 -m orc task unblock <task_id>
```

- 이때 데몬이 merge를 이어가거나 abort하지 않는지(트리·`.git` 무변경) 확인. 수습은 사용자 몫 — `git merge --abort` 등으로 정리 후 `task unblock`.

## 판정 포인트 요약

| 관측 | 정상 |
|---|---|
| 두 task 동시 실행 | 절대 없어야 함 (순차) |
| 크래시 후 고아 프로세스 | 복구 뒤 0 |
| INTERRUPTED가 transient_retries를 올림 | 안 올려야 함 (0 유지) |
| 복구된 task의 재실행 | 같은 세션 resume (`resume_next: 1`) |
| 데몬 2개 | 락으로 거부 |
| git 크래시 복구 | `[orc-park] ... INTERRUPTED` 커밋 + 트리 클린 후 READY |
| 미완 병합 상태 크래시 | `BLOCKED(PARK_FAILED)`, git 상태 무변경 (abort/continue 안 함) |
