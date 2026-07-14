# CLI AI 에이전트 오케스트레이션 시스템 — 설계 스냅샷 v0.7 (플래너·실패 처리 포함)

> 이 문서는 여러 AI와의 병행 설계 논의를 위한 공유용 스냅샷이다. 아래 내용은 현재 합의선이며 최종 확정이 아니다.
> 반복 적용되는 판단 기준은 별도 문서인 `principles-v0.1.md`에서 관리한다.
> v0.4부터 이 문서는 구현 지시서(Claude Code 등 구현 에이전트에게 전달할 계약 문서)의 초석을 겸한다. 확정된 계약과 불변식은 정확히 기술하고, 내부 구현 방식은 구현자에게 위임한다.

## 1. 목표

Claude Code, Codex 등 **CLI 기반 AI 에이전트를 오케스트레이션하여 대상 애플리케이션의 계획, 구현, 리뷰, 수정, 검증을 수행하는 시스템**을 만든다.

- 구독 기반 CLI를 활용해 개인 API 비용을 줄인다.
- 1차 사용자는 제작자 본인이다. 초기부터 설정 파일 기반, 하드코딩 최소화 등 추후 배포 가능한 구조를 유지한다.
- 사용자는 외출 중에도 메신저를 통해 지시, 승인, 답변, 상태 조회를 수행할 수 있다.
- 이 시스템은 특정 개발 방법론이나 대상 프로젝트 디렉터리 구조를 강제하는 프레임워크가 아니다.

## 2. 용어와 경계

### Orchestrator

지금 설계하고 구현하려는 시스템 자체. 데몬, DB, 에이전트 어댑터, 메신저 어댑터, 실행 기록을 포함한다.

### Target Project / Target Repository

오케스트레이터가 실제로 개발 작업을 수행할 대상 애플리케이션과 그 저장소.

- 기존 프로젝트일 수도 있고 신규 프로젝트일 수도 있다.
- 언어, 프레임워크, 디렉터리 구조는 대상 프로젝트가 결정한다.
- 오케스트레이터 내부 문서 구조를 대상 저장소에 강제하지 않는다.

### Workspace

오케스트레이터가 하나의 대상 프로젝트를 관리하는 논리적 작업 단위. 대상 저장소 경로, base 브랜치 설정, 운영 상태, 컨텍스트 문서, 태스크를 연결한다.

### Phase

프로젝트 진행의 큰 구간. 현재는 계획, 구현, 검증/리뷰의 세 단계로 본다.

오케스트레이터 자체 개발에는 이와 별개로 선행 관문인 Phase 0(생존성 스파이크)을 둔다. Phase 0은 대상 프로젝트를 다루는 Phase 1~3과 층위가 다르다.

### Task

Phase 안에서 완료 여부를 판단할 수 있는 실제 실행 단위.

예: `게시글 작성 기능 구현`, `Telegram 어댑터 구현`.

### Task Run

특정 에이전트가 하나의 Task를 수행하거나 수정하기 위해 실행된 한 번의 기록. 실행 실패와 Task 자체의 실패를 구분하기 위해 사용한다.

### 실행 슬롯 관련 용어

- `current_write_task` — 현재 실제로 쓰기 슬롯을 점유한 Task
- `blocked_tasks` — 외부 입력을 기다리며 슬롯을 점유하지 않는 Task 집합
- `ready_queue` — 실행 가능한 Task 목록

쓰기 슬롯은 이름 그대로 쓰기 전용 개념이다. 읽기 전용 에이전트는 이 모델 밖에서 별도로 허용된다.

## 3. 핵심 아키텍처

### 이벤트 드리븐 데몬

- 평상시 AI 에이전트는 완전히 종료하고 경량 데몬만 상주시킨다.
- 사용자 메시지, Task 상태 변화, 에이전트 종료, 승인 요청 등을 이벤트로 처리한다.
- 사용자 메시지 수신 → 필요한 에이전트 실행 → 결과 기록 → 질문 또는 승인 필요 시 사용자 통보 → 에이전트 종료의 흐름을 기본으로 한다.
- 실행 환경은 Linux와 WSL을 우선한다. Windows 네이티브 지원은 배포 단계에서 별도 검토한다.

### 오케스트레이션

- **데몬이 오케스트레이션의 뼈대를 담당한다.** 상태 전이, 실행 순서, 큐 처리, 프로세스 관리, 메시지 중계는 결정적 코드가 수행한다.
- **AI는 판단이 필요한 지점에만 호출한다.** 요구사항 해석, Task 분해, 역할 배정, 리뷰 결과 해석, 실패 후 재계획 등을 담당한다.
- 메인 오퍼레이터 AI는 초기 설정에서 사용자가 지정하며 교체 가능하다.
- 에이전트는 상태 변경 요청이나 구조화된 결과를 제출하고, 실제 상태 변경은 데몬이 검증하여 수행한다.

### 에이전트 결과 규약 (Normalized Agent Result Envelope)

구조화 규약은 각 CLI의 stdout 형식이 아니라 **어댑터와 데몬 코어 사이의 내부 계약**으로 정의한다.

```text
CLI 에이전트의 원시 출력
  (stdout / stderr / 종료 코드 / 상태 파일 / 세션 정보)
        ↓ 공급자별 Adapter가 수집·번역
Normalized Agent Result Envelope
        ↓ Daemon Core가 검증
상태 전이 / 질문 등록 / 산출물 기록
```

책임은 세 층위로 분리하며, 층위마다 별도의 이름을 사용한다.

```text
process_status = 어댑터가 관측한 프로세스 사실 (봉투 필드)
agent_claim    = 에이전트가 명시적으로 제출한 주장 (봉투 필드)
run_state      = 데몬이 봉투를 검증해 기록한 Run 판정 (DB)
```

#### 봉투 필드 스키마 (v0.4 확정)

```jsonc
{
  "run_id": "...",                    // 데몬이 발급, 어댑터는 회신만
  "process_status": "COMPLETED",      // COMPLETED | TIMED_OUT | INTERRUPTED | CANCELLED
  "exit_code": 0,
  "session_id": "...",                // resume용. Run 시작 시 DB 선기록 값과 대조
  "log_ref": "logs/run-042.stdout",   // 원시 출력 보존 위치

  "agent_claim": "TASK_DONE",         // TASK_DONE | TASK_FAILED | NEEDS_INPUT | UNKNOWN
  "claim_payload": {
    // agent_claim별 형식:
    // TASK_DONE   → { "summary": str, "artifacts": [Artifact] }
    // TASK_FAILED → { "summary": str, "reason_code": str? }
    // NEEDS_INPUT → { "questions": [Question] }
    // UNKNOWN     → payload 없음
  }
}
```

Question 형식 (메신저 버튼 렌더링을 염두):

```jsonc
{ "id": "q1", "text": "...", "options": ["A", "B"]? }
// options 없으면 자유 답변, 있으면 버튼 렌더링
```

Artifact 형식:

```jsonc
{ "type": "doc | report | other", "path": "..." }
```

봉투 스키마 관련 확정 사항:

- **`agent_claim`은 4값 닫힌 집합이다.** PARTIAL, BLOCKED_BY_DEPENDENCY 등의 값을 추가하지 않는다. "부분 완료"는 NEEDS_INPUT 또는 TASK_FAILED로 환원되고, 의존성 차단 판정은 에이전트의 주장이 아니라 데몬의 영역이다. 값이 늘수록 에이전트의 마커 규율이 무너질 확률이 올라간다.
- **artifacts에 커밋 SHA를 넣지 않는다.** "무엇이 변경되었는가"는 Git의 책임이고 주차 커밋은 데몬이 수행하므로, 에이전트가 코드 변경을 봉투로 보고할 이유가 없다. artifacts는 코드 외 산출물(설계 문서, 리뷰 보고서 등)의 위치 선언만 담당한다.
- **`agent_claim`과 `claim_payload`의 출처는 상태 파일 하나로 통일한다.** 어댑터는 에이전트가 작성한 상태 파일을 파싱해 채우고, 나머지 필드(process_status, exit_code 등)는 프로세스 관측으로 채운다. 상태 파일이 없거나 파싱 불가면 그대로 UNKNOWN이다. **어댑터가 stdout을 뒤져 구제하지 않는다.**

#### 상태 파일 규약 (v0.5 확정)

- 데몬이 Run마다 실행 기록 디렉터리 `runs/{run_id}/`를 생성한다 (오케스트레이터 관리 영역, 대상 저장소 밖).
- 어댑터가 프롬프트에 status.json의 **절대 경로**를 명시해 주입한다. 에이전트는 그 경로에만 쓴다.
- 어댑터는 그 파일 하나만 파싱한다. 없거나 파싱 불가면 `agent_claim = UNKNOWN` (stdout 구제 금지 동일 적용).
- 원시 stdout/stderr도 같은 디렉터리에 보존하며 `log_ref`가 이를 가리킨다.
- 근거: Phase 0 S2에서 이 방식으로 두 공급자 모두 누락률 0/10 관측 (단, 모델 의존 수치 — 로컬 모델 어댑터 추가 시 재측정).

봉투는 프로세스가 실제로 실행된 경우에만 존재한다. spawn 실패(프로세스 생성 자체가 실패)는 봉투 없이 데몬이 직접 `run_state = FAILED, failure_class = TRANSIENT, failure_reason = SPAWN_ERROR`로 기록한다.

`process_status`와 `run_state`가 다른 값이 되는 경우는 정상 흐름에 존재한다. 예: 프로세스는 정상 종료(`COMPLETED`)했지만 `agent_claim = TASK_FAILED`이면 `run_state = FAILED`.

코어 정책 동작 예:

```text
process_status = COMPLETED
agent_claim = TASK_DONE
필수 산출물 존재
    → run_state = SUCCEEDED, Task를 REVIEW로 전이

process_status = COMPLETED
agent_claim = NEEDS_INPUT
질문 목록 존재
    → run_state = SUCCEEDED, Task를 BLOCKED로 전이

process_status = TIMED_OUT
    → run_state = TIMED_OUT
    → 재시도 정책에 따라 Task 상태 결정
```

#### agent_claim = UNKNOWN 처리

마커/상태 파일 출력을 프롬프트로 지시해도 에이전트가 누락하는 경우는 발생한다. 이때 작업 전체를 재실행하지 않고 **보고만 다시 요청**한다.

```text
agent_claim = UNKNOWN
→ 어댑터가 resume 지원 시:
    같은 세션에 "결과를 상태 파일 형식으로 제출하라" 재요청 1회
→ 그래도 UNKNOWN이거나 resume 미지원 시:
    BLOCKED(block_reason: RESULT_ENVELOPE_MISSING)
```

BLOCKED 사유 레코드는 어댑터 봉투가 아니라 **데몬이 생성하는 판단 기록**이며, 기계 판독 가능한 형태로 남긴다.

```json
{
  "block_reason": "RESULT_ENVELOPE_MISSING",
  "details": {
    "resume_supported": true,
    "report_retry_count": 1
  }
}
```

### 어댑터 인터페이스 (v0.4 확정)

**필수 메서드 (모든 어댑터가 구현):**

```text
capabilities() → CapabilitySet     # 정적 선언 반환
run(task_ctx) → Envelope           # 실행 후 봉투 반환 (블로킹)
cancel(run_ref) → None             # 하드 킬
```

**선택 메서드 (해당 Capability 선언 시에만):**

```text
resume(session_id, prompt) → Envelope   # capability: resume
usage() → UsageSnapshot                 # capability: usage
health_check() → bool                   # 인증 세션 유효성 사전 점검
```

Capability 형식은 단순 불리언 셋:

```jsonc
{ "resume": true, "usage": false, "health_check": true }
```

어댑터 인터페이스 관련 확정 사항:

- **`run`은 블로킹 호출 하나다.** spawn/poll/collect로 분리하지 않는다. 동시 쓰기 금지 원칙상 쓰기 Run은 한 시점에 하나이며, 타임아웃·취소는 데몬이 밖에서 건다. 인터페이스가 단순할수록 새 공급자 어댑터 작성 비용이 낮다.
- **v0.2의 `stream`, `vision`, `mcp` Capability는 삭제한다.** 셋 다 MVP 흐름에서 데몬이 소비하지 않는 신호다. stream은 원시 로그 파일로 충분하고, vision/mcp는 에이전트 내부 능력이지 오케스트레이션 계약이 아니다. 필요해지면 그때 추가한다.
- **읽기 전용 실행은 별도 메서드가 아니라 `run`의 모드 인자다.** `run(task_ctx, mode=WRITE|READ_ONLY)`. 슬롯 점유 여부는 데몬 소관이다.
- **어댑터 spawn 계약 불변식 (v0.5 확정 — Phase 0 실측 근거, `spike-verdict.md`):**
  - **권한 모드를 반드시 명시한다.** `task_ctx`의 필수 필드로 둔다(MVP 값은 bypass 고정). 실측상 미명시 시의 실패 모드는 행(hang)이 아니라 **정상 종료(exit 0)로 위장된 무작업**이다 — Claude `-p`는 권한 요청을 자동 거부하고(`permission_denials` 필드에 기록) 성공처럼 종료하며, Codex `exec` 기본값은 read-only 샌드박스에서 "할 수 없다"고 말하고 종료한다. 따라서 위반 감지는 타임아웃이 아니라 봉투 검증(상태 파일 + 산출물)에 의존한다. **exit 0을 성공 신호로 쓰는 코드를 어디에도 두지 않는다.**
  - **신규 프로세스 그룹으로 spawn하고(`setsid`), `cancel()`·타임아웃 kill은 프로세스 트리 전체를 정리한다.** 메인 pid만 kill하면 셸 자식이 고아로 남는 것을 두 공급자에서 실측했고, **spawn 그룹 killpg만으로도 부족하다** — Claude Code의 도구 셸은 별도 프로세스 그룹에서 돌므로(MVP-0 e2e 실측) 시그널 전에 자손 pid·pgid를 수집해 그룹 단위로 정리해야 한다. 부모가 죽으면 자손이 PID 1로 입양되므로 수집이 먼저다.
  - **stdin은 `/dev/null`로 막는다.** Codex CLI는 파이프된 stdin을 추가 입력으로 읽으려 한다.
  - **spawn 전 데몬이 작업 디렉터리를 보장한다.** 브랜치 checkout 보장과 같은 층위의 불변식이다. Claude 세션은 cwd에 종속되므로(`~/.claude/projects/<cwd 인코딩>/`) resume은 원래 Run과 동일한 디렉터리에서만 가능하다.
  - **세션 ID 선기록 방식은 공급자별로 다르다.** Claude: 데몬이 UUID를 발급해 `--session-id`로 주입. Codex: 자체 발급 `thread_id`를 `--json` 스트림 첫 이벤트(`thread.started`)에서 회수해 회신. 스폰 직후(세션 저장 전, 관측상 ~1초) 중단되면 세션이 존재하지 않을 수 있다 → resume 실패 시 새 Run으로 분기한다.
- Capability 선언은 어댑터 작성자가 정적으로 기술하며, Phase 0 판정표가 초기 근거 자료가 된다.

Phase 0 판정 기반 초기 Capability (2026-07-13, `spike-verdict.md`):

```jsonc
// Claude Code 2.1.31
{ "resume": true /* 동일 cwd 한정 */, "usage": false, "health_check": false /* 미검증 */ }
// Codex CLI 0.129.0
{ "resume": true, "usage": true /* 비공식 rollout 파일 파싱 */, "health_check": false /* 미검증 */ }
```

### 기본 작업 전략

하나의 상위 Task에 대해 다음 흐름을 기본값으로 한다.

```text
주 구현 에이전트
    ↓
요구사항/코드/테스트 검증 에이전트
    ↓
주 구현 에이전트가 피드백 반영
    ↓
재검증
    ↓
완료
```

- 기본적으로 하나의 주 구현 에이전트가 구현 컨텍스트를 유지한다.
- 여러 검증 에이전트가 서로 다른 관점에서 결과를 검토할 수 있다.
- 여러 구현자가 동일한 작업공간을 동시에 수정하는 방식은 기본값이 아니다.

### 선택적 하위 작업 분할

큰 Task는 하위 작업 또는 Work Unit으로 나눌 수 있다.

```text
Task: 게시글 작성 기능
├─ Backend Work Unit
├─ Frontend Work Unit
├─ Unit Test Work Unit
└─ Integration Verification
```

- MVP에서는 분할된 작업도 순차 실행할 수 있다.
- 병렬 실행은 기술적 가능성, 작업공간 격리, 의존성, 통합 비용을 별도로 검증한 뒤 선택적으로 도입한다.
- 사용자 관점에서는 여전히 하나의 상위 Task로 추적할 수 있어야 한다.

### 플러그인 모듈 구조

- 데몬 코어는 공통 인터페이스만 인지한다.
- AI 어댑터와 메신저 어댑터는 독립 모듈로 구현한다.
- 공통 실행 기반은 서브프로세스 호출이며, SDK 사용 여부는 각 어댑터 내부 구현 사항이다.
- MVP에서는 저장소 내부 `adapters/` 구조로 시작하고, 동적 플러그인 로딩은 후순위로 둔다.

## 4. 상태 모델

### 데몬 상태

- `IDLE` — 활성 쓰기 Task가 없고 사용자 입력을 기다림
- `WORKING` — Task 실행, 리뷰, 수정 또는 검증이 진행 중
- `WAITING(+reason)` — 사용자 승인, 질문 답변, 사용량 리셋 등 외부 입력을 기다림

Phase와 Task 상태는 데몬 상태와 별개의 레이어다.

### Task 상태 초안

MVP 후보 상태:

- `PROPOSED` — AI 또는 사용자가 제안했으며 아직 실행 승인 전
- `APPROVED` — 수행은 승인됐지만 선행 조건이 충족되지 않을 수 있음
- `READY` — 실행 조건이 모두 충족됨
- `RUNNING` — 주 구현 또는 수정 작업 진행 중
- `REVIEW` — 구현 결과 검증 중
- `BLOCKED` — 사용자 결정, 외부 자원, 반복 실패 등으로 진행 불가
- `DONE` — 완료 조건과 검증 정책 충족
- `CANCELLED` — 수행하지 않기로 결정

Task 상태와 승인 상태를 장기적으로 분리할지는 추후 검토한다.

### Task Run 상태 (run_state)

`run_state`는 DB에 기록되는 Run의 수명주기 상태다. 어댑터의 관측(`process_status`)이 아니라 데몬이 봉투를 검증한 뒤 내리는 판정이며, `QUEUED`와 `RUNNING`처럼 봉투 이전 시점의 상태도 포함한다.

- `QUEUED`
- `RUNNING`
- `SUCCEEDED`
- `FAILED`
- `TIMED_OUT`
- `INTERRUPTED` — 데몬 크래시 등 외부 요인으로 실행이 끊김. 에이전트의 실패가 아니므로 재시도 카운트를 소모하지 않는다.
- `CANCELLED`

`FAILED`에는 실패 분류를 함께 기록한다. 상태 열거형은 닫힌 집합으로 유지하고, 사유는 별도 축으로 확장한다.

```text
run_state      = 닫힌 상태 집합 (FAILED / TIMED_OUT / INTERRUPTED / ...)
failure_class  = TRANSIENT | SEMANTIC  (FAILED일 때)
failure_reason = 자유 확장 코드 (SPAWN_ERROR 등)
```

`failure_class` 판정은 결정적이어야 한다. 어댑터/데몬이 규칙표로 채우며, 로그를 읽고 추론하지 않는다.

```text
프로세스가 뜨지 못함 (봉투 없음, 데몬 직접 기록)
/ 시그널 종료 / 레이트 리밋 감지
    → TRANSIENT (관측 사실)
프로세스는 정상 실행됐고, agent_claim이 명시적 실패이거나
비정상 종료 코드로 종료
    → SEMANTIC
정상 종료 + agent_claim UNKNOWN
    → FAILED가 아니라 RESULT_ENVELOPE_MISSING 경로로 처리
```

### 재시도 정책

```text
TRANSIENT 계열 (TIMED_OUT, INTERRUPTED, SPAWN_ERROR 등)
    → 데몬이 결정적 재시도, N회 초과 시 BLOCKED
    → INTERRUPTED는 재시도 카운트를 소모하지 않음

SEMANTIC (작업 자체의 실패)
    → 맹목 재시도 없이 메인 오퍼레이터 AI 호출
    → 오퍼레이터는 셋 중 하나를 제출:
       피드백을 포함한 재실행 / Task 수정·분할 제안 / BLOCKED 권고
    → Task당 오퍼레이터 개입 상한(예: 2회) 초과 시 무조건 BLOCKED
```

### 데몬 재시작 시 RUNNING 복구

MVP에서는 데몬 재시작 시 기존 Run을 입양(re-attach)하지 않는다.

```text
데몬 재시작
→ DB에서 RUNNING 상태의 Run 조회
→ 기록된 PID가 살아 있으면 안전하게 종료 (고아 정리)
→ run_state를 INTERRUPTED로 기록 (봉투 없이 데몬이 직접 기록)
→ git workspace면 복구 주차 (v0.5 확정 — "지저분한 크래시" 포함):
   HEAD == 해당 task 브랜치:
     미완 병합 상태 마커 존재 (MERGE_HEAD / CHERRY_PICK_HEAD / REBASE_HEAD
       / rebase-merge / rebase-apply / BISECT_LOG)
       → 주차 시도 없이 BLOCKED(PARK_FAILED)
         (merge를 잇거나 abort하는 건 판단의 영역 — P-001)
     index.lock 잔류:
       workspace를 cwd로 갖는 git 프로세스 없음(관측) → 락 삭제 후 주차 진행
       git 프로세스 활성 → BLOCKED(PARK_FAILED)
     주차([orc-park] ... block_reason: INTERRUPTED) 성공 → READY
     주차 실패 → BLOCKED(PARK_FAILED)
   HEAD ≠ task 브랜치 → BLOCKED(WORKSPACE_VIOLATION), 주차 없음
   ※ 격리 코드는 원인별로 구분: WORKSPACE_VIOLATION = HEAD 이탈(에이전트 비행),
     PARK_FAILED = git 상태/주차 실패(환경 문제)
→ Task 재시도 정책으로 이관:
   어댑터가 resume 지원 + 세션 ID 보존 → resume으로 이어서
   아니면 → 새 Run으로 재실행
   (resume 시도가 "세션 없음"으로 실패하면 → 새 Run.
    Claude는 spawn 직후 중단 시 세션 파일이 남지 않음을 실측)
```

- **구현 전제**: 에이전트 세션 ID는 Run 종료 시점이 아니라 **Run 시작 시점에 DB에 선기록**한다.

### BLOCKED 전이와 쓰기 슬롯

Active Task가 외부 입력을 기다리게 되면 데몬은 해당 Task의 변경 사항을 전용 브랜치에 주차하고 작업 트리가 깨끗한지 검증한다. 주차가 완료된 경우에만 Task를 `BLOCKED`로 전이하고 다음 READY Task로 진행한다.

주차(커밋과 트리 검증)는 git 명령으로 끝나는 결정적 작업이므로 에이전트가 아니라 **데몬이 직접 수행하고 검증한다.**

전이 규칙:

```text
- BLOCKED Task는 쓰기 슬롯을 점유하지 않는다.
  단, 작업물이 해당 Task 브랜치에 커밋되고 작업 트리 검증을
  통과한 경우에만 슬롯을 반납할 수 있다. (주차 규칙)
- 차단이 해제된 Task는 BLOCKED → READY로 전이한다.
- 현재 RUNNING Task를 선점하지 않는다.
```

큐 정책:

```text
- 차단 해제 후 READY로 복귀한 Task는 기본적으로
  신규 READY Task보다 우선한다.
- 사용자는 우선순위를 변경할 수 있다.
```

### 브랜치와 주차 규칙 (v0.4 확정)

전체 브랜치 전략이 아니라 구현 착수에 필요한 최소 규칙만 확정한다.

```text
- Task가 처음 RUNNING으로 전이될 때 데몬이 전용 브랜치 생성
  이름: orc/task-{id}  (예: orc/task-042)
- 분기점: Workspace 설정의 base 브랜치 (기본 main)
- spawn 전 데몬이 해당 브랜치 checkout을 보장
- 주차 커밋: git add -A → commit → git status --porcelain 빈 값 검증
- 차단 해제 후 재개는 같은 브랜치에서
```

주차 커밋 메시지는 기계 판독 가능하게:

```text
[orc-park] task-042 run-007
block_reason: NEEDS_INPUT
```

브랜치 규칙 관련 확정 사항:

- **브랜치 생성·checkout은 전적으로 데몬 소관이다.** 에이전트 프롬프트에 브랜치 지시를 넣지 않는다. 데몬이 checkout까지 끝낸 작업 트리를 넘기고, 에이전트는 브랜치의 존재를 몰라도 된다 (P-001).
- **주차 커밋은 `[orc-park]` 마커로 식별한다.** 주차 커밋은 빌드가 안 되는 중간 상태일 수 있는 오염된 커밋이다. 마커로 결정적 식별을 보장하되, DONE 시점의 정리 정책(squash 여부 등)은 리뷰 대상 논의와 묶어 미결로 남긴다.
- **Run 종료 후 HEAD 검증 불변식.** 데몬은 Run 종료 시 HEAD가 여전히 해당 task 브랜치인지 확인한다. 아니면(에이전트가 브랜치를 이동했거나 base에 직접 커밋) 주차를 진행하지 않고 즉시 `BLOCKED(block_reason: WORKSPACE_VIOLATION)`로 격리한다. 자동 복구를 시도하지 않는다 — 수습은 판단이 필요한 일이므로 사용자/오퍼레이터 몫이다.

## 5. Task 생성과 변경

### 초기 Task Plan

Phase 1의 강한 인터뷰와 설계 과정에서 메인 오퍼레이터 AI가 초기 Task Plan을 제안한다.

Phase 1의 주요 산출물:

- 요구사항 문서
- 주요 설계 결정
- 제외 범위
- 초기 Task 목록
- Task 의존성
- 주요 Task의 완료 조건
- 사용자 승인이 필요한 지점
- 주요 위험 요소

초기 Task Plan은 사용자가 검토하고 승인한다.

### Phase 2에서의 변경

- 범위 안의 세분화와 누락 보완은 정책에 따라 메인 오퍼레이터가 승인할 수 있다.
- 프로젝트 목표나 범위를 바꾸는 변경은 사용자 승인을 요구한다.
- 완료된 Task의 내용을 소급 변경하기보다 후속 Task를 생성해 이력을 보존한다.

### 생성 주체 기록

Task에는 생성 주체와 이유를 기록할 수 있다.

- `USER` / `PLANNER_AGENT` / `WORKER_AGENT` / `REVIEWER_AGENT` / `SYSTEM`

Task 생성과 실행 가능 여부는 분리한다. AI가 제안한 Task는 정책에 따라 승인된 뒤 실행된다.

## 6. 데이터와 저장 위치

### 오케스트레이터 운영 데이터

SQLite는 오케스트레이터의 운영 장부다.

초기 도메인 후보:

- workspaces
- phases
- tasks
- task_dependencies
- task_runs
- interactions
- usage_snapshots
- reviews 또는 review_runs

DB가 담당하는 정보:

- 현재 상태
- 실행 순서와 우선순위
- 활성 Task와 담당 에이전트
- 의존성
- 실행 시각과 결과
- 승인 및 차단 상태 (block_reason 포함)
- 에이전트 세션 ID (Run 시작 시 선기록)
- 커밋 SHA 등 추적 정보

### 데이터 이원화 방향 (2026-07-13 사용자 확인)

저장소는 역할이 다른 두 층으로 나눈다. 구현은 미착수이며, 현재는 중앙 DB만 존재한다.

- **중앙 운영 장부 (지금의 `var/orc.db`)** — "지금 무슨 일이 어디서 어떤 상태인가"만 담는 가벼운 인덱스.
  큐·상태 전이·세션·알림 등 데몬이 한 번에 봐야 하는 것. 워크스페이스별로 쪼개지 않는다
  (쪼개면 데몬이 다음 할 일을 찾을 때 전부 뒤져야 한다).
- **워크스페이스별 지식 저장소 (미구현)** — 그 프로젝트에 대해 AI가 쌓아가는 지식.
  프로젝트 개요, 결정 이력, 요구사항 요약 등 재참조용 컨텍스트로, 진화하는 프로젝트별 RAG에 가깝다.
  오케스트레이터 관리 영역의 workspace별 디렉토리에 두며 대상 저장소는 더럽히지 않는다 (아래 분리 원칙 유지).

### 오케스트레이터 작업 지식

Markdown은 AI와 사람이 재참조할 작업 지식을 저장한다.

- 대상 프로젝트 개요
- 요구사항과 설계 요약
- 상세 Task 설명
- 완료 조건
- 주요 결정과 검토 결과

모든 단순 Task에 Markdown 파일을 강제하지 않는다.

### 대상 저장소와의 분리

```text
오케스트레이터 관리 영역
├─ SQLite 운영 DB
├─ Workspace별 AI 컨텍스트
├─ Task 상세 문서
└─ 실행 로그 (원시 stdout 보존 포함)
          │ 대상 저장소 경로 참조
          ▼
Target Repository
├─ 실제 소스 코드
├─ 테스트
├─ 기존 프로젝트 문서
└─ 프로젝트가 원래 사용하는 구조
```

### 저장 책임 원칙

```text
SQLite  = 지금 시스템이 어떤 상태인가
Markdown = 무엇을 왜 어떻게 해야 하는가
Git      = 실제로 무엇이 변경되었는가
Log      = 실행 중 무슨 일이 있었는가
```

동일한 운영 상태를 SQLite와 Markdown에 중복 저장하지 않는다.

**non-git workspace는 2급이다 (v0.5 확정).** "무엇이 변경되었는가"의 책임자는 Git 하나이며, git이 아닌 workspace에서는 변경 추적을 보장하지 않는다(스모크·실험용). 이를 보완하려고 artifacts 자기 신고를 프로토콜로 강제하지 않는다 — 에이전트 마커 규율 의존도를 올리는 방향은 claim을 4값으로 잠근 철학과 충돌한다.

## 7. 페이즈 워크플로

### Phase 0 — CLI 생존성 스파이크 (오케스트레이터 자체 개발의 선행 관문)

목적은 설계를 구체화하는 것이 아니라 다음 전제가 실제로 성립하는지 **판정**하는 것이다.

> 구독 기반 CLI 에이전트를 데몬이 무인 호출·중단·재개할 수 있으며, 이 사용 방식이 기술적·정책적으로 지속 가능한가?

검증 범위:

1. **무인 실행**
   - 비대화형 호출 가능 여부 (권한 모드 명시 포함 — 실측 결과 미명시 시 행이 아니라 exit 0 무작업으로 위장됨. 3장 spawn 계약 불변식 참조)
   - 인증 세션 유지
   - 종료 코드, 타임아웃, 강제 종료
   - 동일 세션 `resume` 가능 여부
2. **사용 정책**
   - 구독 CLI를 데몬에서 반복 호출하는 방식이 약관·라이선스상 허용되는지
   - 서버·자동화 환경 사용에 제한이 있는지
3. **사용량 관측**
   - 공식적으로 usage 또는 제한 상태를 읽을 수 있는지
   - 불가능하면 리셋 시각, 오류 신호, 호출 횟수 등으로 안전 중단 정책을 구성할 수 있는지

결과는 조사 보고서가 아니라 **공급자별 판정표**로 남긴다. 판정값: `SUPPORTED` / `DEGRADED` / `UNSUPPORTED` / `UNKNOWN`

이 판정표는 이후 각 어댑터의 초기 Capability 매트릭스로 그대로 이어진다.

게이트:

```text
최소 1개 공급자가 핵심 요건 충족
    → 현재 아키텍처로 진행
무인 실행은 가능하지만 usage 조회 불가
    → usage capability를 선택 기능으로 낮추고 보수적 예산 정책 사용
자동화 사용이 정책상 불명확
    → 해당 공급자 제외 또는 사용자 시작형 반자동 모드로 축소
사용 가능한 공급자가 없음
    → 프로젝트 전제 재검토
```

`policy_sustainability`는 약관 문서 검토로 판정되는 항목이므로 **`UNKNOWN`도 유효한 판정 결과**다.

Phase 0 스파이크 자체는 구현 에이전트(예: Claude Code)에게 위임할 수 있다. 판정표 양식이 곧 지시서다.

**Phase 0 결과 (2026-07-13 완료):** 판정표는 `spike-verdict.md`, 검증 스크립트와 원시 로그는 `spike/`. 두 공급자(Claude Code 2.1.31, Codex CLI 0.129.0) 모두 핵심 요건 충족 → 현재 아키텍처로 진행. Claude는 usage 조회 불가 → usage capability를 선택 기능으로 두고 보수적 예산 정책 경로 적용. policy_sustainability는 사용자 판정 대기 — 개발 단계에서는 보류하고, 공급자 어댑터 모듈화(로컬 모델 포함)로 헤지한다.

### Phase 1 — 계획

- 모든 에이전트는 철저한 리뷰어와 설계자 모드로 참여한다.
- 사용자를 강하게 인터뷰해 요구사항, 엣지케이스, 대안, 기술 스택, 제외 범위를 구체화한다.
- 초기 Task Plan과 주요 완료 조건을 작성하고 사용자가 승인한 뒤 Phase 2로 진입한다.

### Phase 2 — 구현

- 승인된 Task를 기본적으로 하나씩 실행한다.
- 기본 실행 전략은 단일 주 구현자와 복수 검증자다.
- 보고 시점마다 구독 사용량을 확인하고 필요하면 사용자에게 통보한다.
- 사용량이 임계점에 도달하면 안전하게 중단한다.

### Phase 3 — 검증/리뷰

- 요구사항 충족, 코드 품질, 테스트, 보안, 통합 결과를 철저히 검증한다.
- 작은 수정은 기존 Task의 피드백 루프로, 별도 범위의 문제는 후속 Task로.
- 설계 오류나 큰 누락이 발견되면 Phase 1 또는 Phase 2로 회귀할 수 있다.

## 8. 운영 규칙

- **기본 Active Task는 하나**다.
- **동시 쓰기 금지**: 신규 쓰기 작업은 큐에 적재한다.
- **BLOCKED는 슬롯을 점유하지 않는다**: 주차 규칙 충족 시 다음 READY Task로 진행한다.
- **읽기는 항시 허용 가능**: 조회는 읽기 전용 에이전트로 격리한다.
- 사용량 소진 또는 안전 임계점 도달 시 작업을 정지하고 리셋 예상 시각을 통보한다.
- 작업 중지는 소프트 스톱과 하드 킬의 두 단계로 확장할 수 있다. MVP는 하드 킬부터 시작할 수 있다.
- **권한 모드: MVP는 bypass 고정.** 격리 환경 전제. (백로그 항목 참조)

## 9. 인터페이스

- Telegram을 주 메신저 인터페이스로 우선 검토한다.
- ntfy는 알림, 승인/거절 버튼 또는 웹폼 연결용 확장 인터페이스로 검토한다.
- 메신저도 어댑터 구조로 설계해 Slack, Discord, Web UI 등을 추가할 수 있도록 한다.

## 10. 스택 가정

- Python / SQLite / python-telegram-bot / 설정 파일 기반 / Linux/WSL 우선

SDK 최신 현황과 공급자별 헤드리스 실행 기능 검증은 Phase 0에서 수행한다.

## 11. 미결 항목

### 인터페이스와 프로토콜

1. Telegram 명령 체계
2. 메신저 이벤트와 내부 이벤트 매핑

### Task와 실행 모델

0. Task 완료 조건(필수 산출물) 선언과 데몬의 존재 검증 — 현재 `TASK_DONE` claim은 무검증으로 REVIEW 게이트(사람)가 유일한 검증 지점. 코어 정책의 "필수 산출물 존재" 조건은 Task에 선언 필드가 생겨야 동작한다 (존재 검증만 데몬, 내용 검증은 리뷰어 몫)
1. Task 상태와 승인 상태를 분리할지 여부
2. Task 의존성 표현과 READY 전환 규칙
3. TRANSIENT 재시도 상한 N값과 오퍼레이터 개입 상한값
4. 주 구현 에이전트 교체 조건과 컨텍스트 인계 방식
5. 하위 작업과 Work Unit을 별도 도메인으로 둘지 여부
6. 병렬 실행의 기술적 가능성과 도입 조건
7. REVIEW → RUNNING(피드백 반영) 전이와 리뷰 반복 횟수 상한

### 복구와 운영

1. 에이전트 프로세스 비정상 종료 처리 (INTERRUPTED 외 케이스)
2. `WAITING` 장기 무응답 처리
3. 사용량 조회 실패 또는 공급자별 사용량 차이 처리

### Git과 작업공간

1. 주차 커밋(`[orc-park]`)의 DONE 시점 정리 정책 (squash 여부 등, 리뷰 대상 논의와 연동)
2. 커밋 주체와 시점 (주차 커밋은 데몬 담당 확정, 그 외 시점 미결)
3. 리뷰 대상: diff, commit, branch 중 무엇을 기준으로 할지
4. 향후 병렬 실행 시 git worktree 등 작업공간 격리 방식
5. base 브랜치로의 머지 시점과 주체

### 보안과 범위

1. Telegram chat ID 화이트리스트
2. 에이전트별 파일/명령 실행 권한
3. 비밀정보 마스킹과 로그 정책
4. 멀티 Workspace 지원 범위

### 백로그 — 권한 처리 (우선순위 낮음, MVP는 bypass 확정)

- MVP는 `bypassPermissions`로 운영. 격리 환경 전제.
- 향후 bypass 미사용 옵션 지원 시 세 경로 검토:
  - allowedTools 화이트리스트
  - `dontAsk` 모드 (허용 규칙 외 즉시 거부, 완전 비대화형)
  - 권한 질문 외부 위임 (`--permission-prompt-tool` → 데몬 → 메신저 승인 흐름)
- 권한 모드 미명시 시의 실패 모드는 Phase 0 실측 결과 행이 아니라 exit 0 무작업 위장(3장 참조). spawn 시 권한 모드 명시는 어댑터 계약 불변식으로 이미 반영.
- 로컬 환경 설정 오염 주의: `~/.claude/settings.json`의 `defaultMode`가 권한 기본값을 바꿔 재현성을 해칠 수 있음(실측). bypass 미사용 옵션 검토 시 `--setting-sources` 통제도 함께 검토.
- Phase 0 판정표에 `permission_delegation` 항목 추가 여부는 이때 결정.

## 12. 협업 스타일 참고

- 사용자의 아이디어에 무조건 동조하지 않는다. 비현실적이거나 부적합하면 근거와 대안을 제시한다.
- 충분한 사유가 있거나 심각한 모순이 없으면 대체로 긍정한다. 살을 붙이기보다 불필요한 항목은 과감히 삭제를 권한다.
- 이슈는 리스트로 한꺼번에 나열하지 않고 한 번에 하나씩 논의해 정리한 뒤 다음으로 넘어간다.
- 먼저 기초안을 제시하고 사용자가 중요한 결정을 내리는 방식을 선호한다.
- 세부 구현 나열보다 중요한 결정 지점, 트레이드오프, 위험을 우선 짚는다.
- 기술적 가능성이 아직 검증되지 않은 항목은 확정 사항과 분리해 표시한다.

## 13. v0.4 대비 주요 변경 (Phase 0 실측 반영)

- **Phase 0 완료를 기록했다.** 두 공급자 모두 게이트 통과, 판정표는 `spike-verdict.md`. 7장에 결과 절 추가.
- **권한 미명시 실패 모드 전제를 실측으로 교체했다.** "TIMED_OUT으로 위장된 행"이 아니라 "exit 0으로 위장된 무작업"이 실제 실패 모드다. 감지 책임을 타임아웃에서 봉투 검증으로 이동하고, "exit 0을 성공 신호로 쓰지 않는다"를 명문화했다.
- **spawn 계약 불변식을 확장했다.** `setsid` + 프로세스 트리 정리(고아 자식 실측 — PGID killpg만으로는 Claude 도구 셸의 별도 그룹에 닿지 않음), stdin `/dev/null`(Codex stdin 읽기 실측), 작업 디렉터리 보장(Claude 세션 cwd 종속 실측), 공급자별 세션 ID 선기록 방식(Claude `--session-id` 주입 / Codex `thread.started` 회수)과 세션 부재 시 새 Run 분기.
- **상태 파일 규약을 확정했다.** `runs/{run_id}/status.json`, 데몬이 디렉터리 생성, 프롬프트에 절대 경로 주입, 어댑터는 그 파일만 파싱. 미결 목록에서 제거.
- **초기 Capability 매트릭스를 판정표 값으로 채웠다.** Claude `usage: false`, Codex `usage: true`(비공식 파일 파싱), resume은 양쪽 true(Claude는 동일 cwd 한정).
- **(추가) non-git workspace를 2급으로 확정했다.** 변경 추적은 Git 단일 책임 유지, artifacts 자기 신고 강제 안 함. Task 완료 조건 기반 산출물 존재 검증은 미결로 등재.
- **(추가) 크래시 복구 주차 규칙을 확정했다.** git workspace의 INTERRUPTED 복구 시 데몬이 `[orc-park] ... INTERRUPTED` 주차를 수행. 미완 병합 상태·주차 실패는 `PARK_FAILED`, HEAD 이탈은 `WORKSPACE_VIOLATION`으로 원인별 격리. 잔류 index.lock은 "git 프로세스 없음" 관측 시에만 삭제 후 1회 재시도.
- v0.3 대비 변경 이력은 git/이전 판 참조.
## 14. v0.6 — 플래너 (메인 오퍼레이터 AI 1단계) **[확정 · 구현됨 2026-07-13]**

> 2026-07-13 사용자 승인 (추가 지시: 인터뷰는 잦을수록 좋다). 이 절이 구현의 계약이다.
> 오프라인 e2e(가짜 에이전트) 통과, 실 에이전트 손테스트: [manual-test-planner.md](manual-test-planner.md)

### 목표와 위치

"목표만 던지면 인터뷰 → Task Plan → 승인 → 순차 실행"의 P1(계획) 파이프라인을 최소 형태로 구현한다.
플래너는 리뷰어에 이은 오퍼레이터 AI의 두 번째 조각이며, **SEMANTIC 실패 재계획은 이번 범위가 아니다** (v0.7 후보).

### 핵심 설계 — 플래너는 특수 Task다

플래너를 별도 실행 계층으로 만들지 않고 **일반 Task로 등록**한다 (프롬프트 템플릿 + 계획 프로토콜 주입만 다름).
근거: 인터뷰에 필요한 것(다라운드 질문 왕복, 세션 연속성, 텔레그램 버튼, 크래시 복구)이 전부 기존 Task 기계에 이미 있다.
NEEDS_INPUT 왕복은 라운드 수 제한 없이 현행 그대로 재사용한다 (에이전트가 답을 받고 또 물으면 자연히 다음 라운드).

### 흐름

```
텔레그램: /plan <워크스페이스> <목표+컨텍스트>   (CLI: orc plan)
→ 플랜 Task 등록 (READY, 일반 큐 규칙)
→ 플래너 에이전트: 요구사항 인터뷰 (NEEDS_INPUT 왕복, 필요한 만큼)
→ 산출: plan.json (오케스트레이터 주입 경로 — 상태 파일과 동일 원칙)
→ 데몬이 plan.json 파싱 → Task들을 PROPOSED로 등록 (plan_id, plan_seq 부여)
→ 텔레그램: 계획 요약 푸시 + [전체 승인] 버튼
→ 승인: 1번 Task만 READY, 나머지는 PROPOSED 유지 (체인)
→ Task N이 DONE(머지 완료)되는 순간 N+1이 자동 READY
```

### 결정 사항 (미결 §11 항목의 부분 해소)

- **의존성 (§11-2)**: MVP는 DAG 없이 **선형 체인**만. plan_seq 순서가 곧 의존성이며,
  "DONE = base 머지 완료" 이후에만 다음 Task가 READY로 승격된다 (머지 전 분기 함정 원천 차단).
- **승인 단위 (§11-1)**: 계획 전체 일괄 승인. 개별 제외는 승인 전 `/cancel <id>`로
  PROPOSED Task를 취소하는 방식 (승인 상태를 Task 상태와 분리하지 않는다 — PROPOSED가 곧 승인 대기).
- **계획 변경**: 실행 중 계획 수정 없음. 보완은 기존 `/add`(후속 Task) 철학 유지.
  체인 도중 Task가 BLOCKED/CANCELLED로 이탈하면 체인은 그 지점에서 멈추고 사용자 판단 대기
  (다음 PROPOSED는 승격되지 않음, 텔레그램 통보).
- **완료 조건 (§11-0 연동)**: plan.json의 Task 항목에 `done_criteria`(자유 텍스트)를 두어
  구현 프롬프트에 병합한다. 데몬의 기계 검증은 이번 범위 밖 (텍스트로 리뷰어 소견의 근거가 됨).
- **입력은 목표 한 줄이 아니라 자유 컨텍스트**: `/plan`의 목표 인자는 임의 길이 텍스트로
  (줄바꿈 보존), 대화 요약·이미 확정된 결정 등을 그대로 실을 수 있다. 플래너 프로토콜에
  "이미 주어진 정보는 다시 묻지 않는다"를 명시한다. (v0.8에서 오퍼레이터 AI가 대화 후
  플래너를 호출할 때, 인터뷰가 같은 질문을 반복하지 않기 위한 계약 — §15 참고)
- **인터뷰 태도 (사용자 지시, 2026-07-13)**: 되묻기는 **잦을수록 좋다** — 목표는 구멍 없는
  계획이다. 플래너 프로토콜에 "질문을 많이 하는 것이 좋다, 추측보다 짧은 질문 라운드 여러 번"을
  명시하고, 라운드 수 제한을 두지 않는다.

### plan.json 계약

상태 파일과 동일 원칙: 데몬이 절대 경로를 프롬프트에 주입, 그 파일만 파싱, 불량이면 격리.

```json
{
  "goal": "<한 줄 목표 요약>",
  "tasks": [
    {"prompt": "<구현 지시>", "done_criteria": "<완료 조건>",
     "provider": null, "reviewer": null}
  ]
}
```

**작업자·리뷰어 명시 (2026-07-14 확장, 사용자 지시)**: 플래너가 Task 성격에 맞춰
작업자(provider)와 리뷰어(reviewer)를 Task별로 지정한다. 프로토콜 지침: 모델별
강점 기준으로 배정하되, 공급자가 둘 이상이면 **리뷰어는 작업자와 다른 모델**을
선호(교차 리뷰 — 자기 검토의 맹점 회피). null이면 설정 기본값
(`reviewer.provider`, 기본 codex — /add 단발 Task도 교차 리뷰가 기본이 되도록).
계획 푸시·전문 문서에 `[작업자→리뷰어]`로 노출되어 승인 판단에 포함된다.

- 경로는 Run이 아니라 **Task 단위로 고정** (`var/runs/plan-task-{id:03d}.json`) —
  인터뷰 왕복 동안 경로가 흔들리지 않는다
- 플랜 Task의 TASK_DONE + plan.json 유효 → 자식 PROPOSED 등록 + 플랜 DONE + 계획 알림을
  **한 트랜잭션**으로 (부분 등록 잔류 방지). 플랜 Task는 REVIEW를 거치지 않는다 (머지할 것이 없다)
- plan.json 누락/불량 → `BLOCKED(PLAN_MISSING)` 격리 (봉투 UNKNOWN 처리와 동형).
  세션은 보존되며(resume_next=1) unblock 시 같은 세션에서 파일만 다시 쓰게 한다
- tasks 상한: 10개 (초과분 잘라내지 않고 격리 — 과대 계획은 사람이 봐야 한다)

### 스키마 변경

- tasks에 `kind TEXT`('work'|'plan'), `plan_id INTEGER`(플랜 Task의 id),
  `plan_seq INTEGER`, `done_criteria TEXT`, `reviewer TEXT`(Task별 리뷰어,
  NULL=설정 기본값) 추가
- 체인 승격은 `complete()` 안에서 결정적으로: DONE 전이 시 같은 plan_id의 다음 seq PROPOSED → READY.
  CANCELLED(승인 전 개별 제외)는 건너뛰고, 그 외 상태를 만나면 승격하지 않는다

### 텔레그램

- `/plan <워크스페이스> [provider] <목표+컨텍스트>` — 플랜 Task 투입 (CLI: `orc plan`)
- 계획 요약 푸시(PLAN_PROPOSED 알림): Task 목록(순서·**Task id**·완료 조건 한 줄씩)
  + [전체 승인] 버튼 / 개별 제외 안내.
  id를 반드시 노출한다 — `/cancel <id>` 개별 제외가 푸시만 보고 가능해야 하고,
  나중에 오퍼레이터 AI가 "2번 빼고 진행해"를 명령으로 번역할 때도 참조 근거가 된다
- 승인 버튼 또는 `/approve <플랜id>` (CLI: `orc task approve`) → 1번 READY.
  체인 진행/중단은 기존 알림(REVIEW/BLOCKED)이 그대로 커버하고, complete 회신에
  `다음 계획 Task N 자동 READY`를 덧붙인다

### 범위 제외 (명시)

- SEMANTIC 실패 시 자동 재계획 (v0.7)
- DAG 의존성, 병렬 실행, Task 개별 승인, 실행 중 계획 수정
- APPROVE 시 자동 complete 정책 (리뷰어 신뢰 축적 후)

## 15. 북극성 — 자유 대화 오퍼레이터 (v0.8+ 방향 메모, 계약 아님)

최종 그림: 폰에서 아무 말이나 던지면 상주 오퍼레이터 AI가 받아서 알아서 분기하는
"Claude Code remote control의 진화형" (2026-07-13 사용자 확인).

- 자유 텍스트가 기본 진입점. 오퍼레이터 AI가 "그냥 답하면 됨 / Task로 만들자 /
  계획이 필요하니 플래너 호출 / 더 물어보자"를 판단해 기존 명령 경로로 번역한다.
- `/` 명령어는 없어지지 않는다 — 오퍼레이터를 거치지 않는 직통 경로로 유지.
- 지금까지의 구조 결정이 이 방향을 준비한다:
  플래너=도구(호출되면 인터뷰하고 plan.json 내놓고 종료, 상주 아님 — §14),
  PROPOSED=승인 대기(오퍼레이터가 조작할 표면이 기존 Task 명령 그대로),
  NEEDS_INPUT 무제한 왕복(자유 대화의 원형), 데이터 이원화(§6 — 중앙 운영 장부 +
  워크스페이스별 진화하는 지식 저장소, 오퍼레이터가 프로젝트 맥락을 후자에서 얻는다).
- 이 절과 어긋나는 결정을 내릴 땐 여기를 갱신하고 근거를 남긴다.

## 16. v0.7 — 실패 처리 고도화 **[확정 · 구현됨 2026-07-14]**

> 2026-07-14 사용자 승인("그대로 가도 무방"). 오프라인 e2e 통과 (반려→같은 세션
> 재작업→재리뷰, 상한 초과 시 사람 대기, 실패→재계획→구체인 취소→새 체인 완주).
> 목표: 무인 체인이 멈추는 두 지점(리뷰 반려, SEMANTIC 실패)을 자동으로 한 발 더
> 진행시킨다. 최종 판단은 여전히 사람이다.

### A. 리뷰 반려(REJECT) 피드백 루프 — §11 미결 7번 해소

지금은 리뷰어가 REJECT 권고를 내면 사람이 읽고 `/add`로 보완 Task를 만들어야 한다.
바꾸면: REJECT 시 **같은 Task를 자동으로 재작업**시킨다.

- 흐름: REJECT + issues → Task를 READY로 복귀(requeued) → 다음 Run은 **같은 세션
  resume**으로 리뷰어 지적 사항을 전달("리뷰어가 다음 문제를 지적했다. 고쳐라: ...")
  → 수정 → 다시 REVIEW → 리뷰어 재검토.
- 재시도 상한: Task당 2회 (`review_retries` 컬럼 신설). 초과 시 REVIEW 유지 +
  반려 푸시로 사람 판단 대기 (핑퐁 방지 — 리뷰어와 구현자가 무한 대치하면 사람이 봐야 한다).
- 기본 **on** (`reviewer.feedback_loop`, 실행 중 토글 없음). 근거: 자동 재작업의 결과는
  머지가 아니라 다시 REVIEW로 올 뿐이므로 안전하다. auto_complete와 독립 —
  둘 다 켜면 "구현→리뷰→반려→수정→승인→머지"가 완전 무인.
- 반려 푸시에 "자동 재작업 시작 (n/2)"을 명시해 진행 상황을 알린다.

### B. SEMANTIC 실패 시 재계획 제안 — §14 범위 제외분

지금은 에이전트가 TASK_FAILED를 보고하면 BLOCKED(SEMANTIC_FAILURE)로 눕고 끝이다.
바꾸면: **계획 체인 소속 Task**(plan_id 있음)가 SEMANTIC 실패하면 데몬이 자동으로
**재계획 플랜 Task를 투입**한다.

- 재계획 플랜 Task의 프롬프트(자동 조립): 원 계획 goal + 실패 Task의 지시문·실패 보고
  summary + 남은 체인 목록 + "실패 지점부터의 대체 계획을 세워라. 필요하면 질문하라".
  플래너 기계는 §14 그대로 재사용 (인터뷰·plan.json·PROPOSED·승인).
- **새 계획 승인 시**: 실패 Task와 그 이후의 잔여 PROPOSED는 자동 CANCELLED (대체됨).
  실패 Task의 브랜치는 주차돼 있으므로 작업물 유실은 없다.
- 상한: 같은 plan당 자동 재계획 **1회**. 재차 실패하면 BLOCKED로 사람 대기.
- 승인은 항상 사람 (auto_complete와 무관 — 계획 승인 게이트는 유지).
- 독립(비체인) Task의 SEMANTIC 실패는 현행 유지 (BLOCKED, 사람 판단) — 재계획할
  "계획"이 없다.

### 범위 제외 (명시)

- 리뷰어-구현자 다라운드 협상, diff 라인 단위 피드백
- 재계획 시 기존 브랜치 작업물의 자동 승계 (새 계획이 처음부터 다시 — 판단은 플래너 몫)
- TRANSIENT 실패 정책 변경 (기존 재시도 상한 그대로)

## 17. v0.6.x — 계획 검토 UX **[확정 · 구현됨 2026-07-14]**

> 2026-07-14 사용자 승인("내용에 이견은 없어"). 오프라인 e2e 통과 (전문 문서 첨부,
> 답장 수정지시→대체 제안→같은 세션, 질답→계획 유지→복귀, 승인 후 수정 거부,
> 분할 전송) + sendDocument 실 API 검증.
> 배경 (2026-07-14 사용자 지적): 계획 제안 푸시가 요약 잘림이라 승인 판단 근거가
> 부족하다. 긴 전문은 채팅 UI에 맞지 않는다. 방향: ① 전문은 파일/뷰로,
> ② 맘에 안 들면 하나씩 지적하며 반복 수정, ③ 최종적으로 플랜에 대한 질답.

### A. 전문 열람 — 계획 문서 파일 전송

- 계획 제안 시 요약 푸시(현행)에 더해 **계획 전문 문서(plan-{id}.md)를 sendDocument로
  첨부 전송** — Task별 전체 프롬프트·완료 조건·순서. 채팅은 훑는 용도,
  판단은 문서로 (채팅 4,096자 한계 우회).
- `/show <id>`는 자르지 않은 전문 표시로 변경(+done_criteria 표시 추가),
  4,096자 초과 시 분할 전송 — 파일이 불편한 상황의 폴백.
- 로컬 웹 뷰(대시보드)는 **백로그** — 파일 전송이 당장의 답. §15 북극성의
  "자체 앱" 갈래에 합류할 후보.

### B. 답장 수정지시 — 계획 반복 수정 루프

- 계획 제안 메시지에 **답장**(자유 텍스트) → 플랜 Task를 재작업으로 복귀
  (DONE → READY, feedback 통로 재사용 — §16-A와 동형) → **같은 세션** resume으로
  "사용자가 계획을 이렇게 수정하라 했다" 전달 → 플래너가 필요하면 추가 질문
  (NEEDS_INPUT) → 새 plan.json → 재등록 시 **이전 PROPOSED 자동 취소**(대체)
  → 새 계획 제안 푸시. 원하는 만큼 반복.
- 자유도: 전체 재작성 방식이므로 "2번을 둘로 쪼개", "전부 Postgres로", "3번 빼"
  같은 항목 단위 지적이 전부 수용된다 (플래너가 매번 plan.json 전체를 다시 쓴다).
- 허용 시점: **승인 전(자식이 전부 PROPOSED/CANCELLED)일 때만**. 승인 후 수정 없음
  원칙(§14)은 유지 — 실행 중 계획을 바꾸고 싶으면 여전히 /add 또는 재계획(§16-B).
- 횟수 제한 없음 (사용자 주도 — 폭주 위험 없음). 승인 전 개별 /cancel과 공존.

### C. 플랜 질답 — 계획을 바꾸지 않는 질문

- "왜 이렇게 나눴어?", "2번은 뭘 쓸 생각이야?" — 메커니즘은 B와 동일한 답장 왕복.
  플래너 프로토콜에 명시: **수정 요청이면** 새 plan.json을 쓰고, **질문이면**
  NEEDS_INPUT 질문 텍스트에 답을 담아 "계획을 수정할까, 이대로 승인 대기할까"를
  되묻는다 (봉투 4값 계약 안에서 해결 — 새 claim을 만들지 않는다).
- 판별은 플래너 몫 (프로토콜 지시 기반 베스트 에포트). 오판하면 사용자가
  답장으로 정정하면 된다 — 같은 루프라 비용이 낮다.

### 범위 제외 (명시)

- 로컬 웹 뷰/대시보드 (백로그 — §15)
- 승인 후(체인 실행 중) 계획 수정
- 항목 단위 부분 재생성 (전체 재작성으로 갈음 — 선형 체인 10개 이하라 충분)
