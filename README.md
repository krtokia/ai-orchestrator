# ai-orchestrator

CLI AI 에이전트(Claude Code, Codex CLI, …)를 오케스트레이션하는 데몬. 설계는 [docs/design_snapshot_v0_1.md](docs/design_snapshot_v0_1.md)(현재 v0.8, §19 v0.9 초안), 판단 기준은 [docs/principles-v0_1.md](docs/principles-v0_1.md).

## 현재 상태: MVP-1 (데몬 + Task 큐 + 단일 Run 수직 슬라이스)

**일상 운영은 justfile로** (`just`만 치면 목록):

```bash
just up        # 데몬+어댑터 상주 시작 (detached, 이미 떠 있으면 건너뜀)
just restart   # 코드 반영 재시작 (소프트 스톱 → 재기동)
just status    # 프로세스 + 미종결 Task 목록
just logs      # 로그 따라가기
just plan <워크스페이스경로> "목표+컨텍스트"
```

(설치: `just`가 없으면 ~/.local/bin에 [프리빌드 바이너리](https://github.com/casey/just/releases) — 현재 환경엔 설치돼 있음)

원시 명령 (justfile이 감싸는 것들):

```bash
# 데몬 (복구 + READY 큐 자동 처리)
python3 -m orc daemon [--poll 2] [--once] [--recover-only]

# Task 큐 (기본 흐름)
python3 -m orc task add "태스크 프롬프트" --workspace <대상 디렉터리> [--provider claude|codex]
python3 -m orc task next                  # 다음 READY 실행 (쓰기 슬롯 1개)
python3 -m orc task list [--state BLOCKED]
python3 -m orc task show <id>             # 상세 + 열린 질문
python3 -m orc task answer <id> <qid> "답변"   # NEEDS_INPUT 답변 → READY 복귀(우선)
python3 -m orc task complete <id>         # REVIEW → DONE
python3 -m orc task unblock|release|cancel <id>

# ad-hoc 단발 실행 (Task 없이)
python3 -m orc run "프롬프트" --workspace <디렉터리>
python3 -m orc show <run_id>

# Telegram 어댑터 (데몬과 별도 프로세스로 상주)
ORC_TELEGRAM_TOKEN="<BotFather 토큰>" python3 -m orc telegram
```

현재 데몬·어댑터는 detached로 상주 중 (로그: `var/daemon.log`, `var/telegram.log`). 재시작은 `just restart` (내부적으로 `pgrep -f "^python3 -m orc"` 앵커로 SIGTERM 후 재기동 — 따옴표 없는 pkill은 자기 셸을 잡으니 주의). 코드 수정은 재시작해야 반영된다.

어댑터는 시작 시 **텔레그램 명령 메뉴를 자동 등록**(setMyCommands)한다 — 폰에서 `/`만 누르면 전체 명령이 설명과 함께 자동완성으로 뜬다.

검증된 흐름 (실제 spawn e2e):
- READY → RUNNING → REVIEW → DONE (양 공급자 SUCCEEDED)
- NEEDS_INPUT → BLOCKED(질문 저장) → answer → READY(복귀 우선) → **같은 세션 resume** → REVIEW
- TIMED_OUT → 트리 kill(고아 0) → READY 재시도(상한 2회, 세션 resume 이어가기) → 초과 시 BLOCKED
- UNKNOWN(상태 파일 누락) → 같은 세션에 보고 재요청 1회 → 그래도 없으면 BLOCKED(RESULT_ENVELOPE_MISSING)
- SPAWN_ERROR → 봉투 없이 FAILED/TRANSIENT 기록

데몬은 시작 시 **RUNNING 잔류를 복구**한다: 선기록 PID의 프로세스 트리 정리 → `INTERRUPTED` 기록(재시도 카운트 미소모) → READY 복귀(세션 보존 시 다음 Run은 resume). 중복 실행은 `var/daemon.lock`으로 방지, SIGTERM/SIGINT는 현재 Run 완료 후 종료. 무인 전제 실패(더티 트리 등)는 `BLOCKED(PRECONDITION_FAILED)`로 격리해 핫루프를 막는다. 손테스트: [docs/manual-test-daemon.md](docs/manual-test-daemon.md)

git workspace면 **브랜치 주차 규칙**이 자동 적용된다: spawn 전 `orc/task-{id}` 브랜치 보장(더티 트리면 거부), Run 후 HEAD 검증(이탈 시 `WORKSPACE_VIOLATION` 격리, 자동 복구 없음), `[orc-park]` 주차 커밋 + 트리 클린 검증. 손테스트: [docs/manual-test-parking.md](docs/manual-test-parking.md)

MVP 단순화: 직접 추가한 Task는 곧바로 READY(PROPOSED는 플래너 산출 Task 전용), SEMANTIC 실패는 오퍼레이터 AI 대신 BLOCKED로 사용자 대기.

**Telegram 어댑터**: REVIEW/BLOCKED 전이가 DB 아웃박스(`notifications`)에 남고, 어댑터가 드레인해 푸시한다(어댑터가 꺼져 있어도 유실 없음, REVIEW·SEMANTIC 실패 푸시에 에이전트 보고 summary 포함). NEEDS_INPUT 질문은 선택지 버튼(단일 선택 — 프로토콜에 명시, 복수 선택은 자유 답변/질문 분할 유도)으로 — 탭하면 `task answer`와 동일 경로로 READY 복귀, 데몬이 같은 세션 resume. 자유 답변은 **질문 메시지에 답장**하면 등록된다(본문의 `/answer <task> <qid>` 표기가 파싱 앵커, 자유 답변 질문은 force_reply로 답장 모드 자동 오픈). `/answer` 명령은 폴백으로 유지. 원격 명령: `/add <워크스페이스별명> [provider] <프롬프트>`(Task 투입), `/plan <별명> [provider] <목표+컨텍스트>`(플랜 Task — 줄바꿈 보존), `/approve <플랜id>`(계획 승인), `/auto [on|off]`(자동 완료 토글), `/usage`(구독 한도 % — provider별 조회 스크립트 `usage.d/<이름>.sh` 모음집, 깨지면 그 파일만 고치면 되고 새 provider는 파일 추가로 붙는다), `/models`(쓸 수 있는 모델 vs 등록 프리셋 — `models.d/` 모음집, §19), `/op [이름[:모델]]`(오퍼레이터 교체), `/newop`(오퍼레이터 리셋 — 기록은 보존), `/newws`(워크스페이스 생성+등록, 위치는 `workspace_root`), `/ws` `/list` `/show` `/answer` `/complete` `/unblock` `/cancel`. 보안은 chat ID 화이트리스트(`orc.json` `telegram.chat_ids`, 밖은 무응답+로그). 의존성 0(stdlib urllib로 Bot API 직접 호출). 손테스트: [docs/manual-test-telegram.md](docs/manual-test-telegram.md)

**완료 = 머지**: `task complete`(텔레그램 완료 버튼 포함)는 REVIEW 승인 시 task 브랜치를 base로 **클린 머지**한다(`[orc-merge]` 커밋). 충돌·더티 트리·같은 워크스페이스 RUNNING이면 머지하지 않고 REVIEW 유지 + 오류 반환 — 수동 수습 후 다시 complete하면 이미 머지된 브랜치는 건너뛴다 (판단은 사람, 결정적 git만 데몬 — P-001).

**사용자 대면 언어**: `orc.json`의 `user_language`(기본 Korean)가 프로토콜에 주입되어 에이전트의 질문·보고 텍스트 언어를 강제한다.

**오퍼레이터** (v0.8, 오퍼레이터 AI 세 번째 조각, `orc/operator.py` — [설계 §18](docs/design_snapshot_v0_1.md)): 텔레그램에 **명령어 없이 아무 말이나 치면** 오퍼레이터 AI가 분기한다 — 잡담/상태 질문("지금 뭐 해?")은 대화체로 답하고, 명확한 일은 add_task, 크거나 모호한 요구는 add_plan(플래너), 기존 Task 지시는 answer/approve/cancel/complete/unblock 액션으로. 상태 변경 대행은 **확인 버튼 2단계**(대화가 인식, 버튼이 확정), add_task/add_plan/answer는 즉시. 매 호출 시스템 현황(미종결 Task·실행 중 Run·경과 시간·auto 상태)을 주입. 세션은 resume으로 잇되 **캐시일 뿐** — 원본은 DB(operator_chat), 30턴마다 회전, 프로토콜은 매 턴 재주입, 산출(operator.json)은 매 턴 기계 검증 (대화 오염 대책, §18). 수동 리셋 `/newop`, **교체 `/op [이름]`**(세션 새로·이력 이어받음, 재시작 불필요), 계약 위반 연속 2회면 세션 자동 초기화(형식 붕괴만 감지 — 내용 오염은 30턴 회전+/newop이 방어선). `/` 명령어는 오퍼레이터를 거치지 않는 직통 경로(시스템 메시지체)로 유지. 부수: **무변경 Task는 리뷰어 스킵**("변경 없음" 자동 판정 — 인사에 코드 리뷰 안 태움).

**계획 검토 UX** (v0.6.x — [설계 §17](docs/design_snapshot_v0_1.md)): 계획 제안 시 요약 푸시 + **전문 md 문서 첨부**(sendDocument, stdlib multipart — 채팅 4,096자 한계 우회). 제안 메시지에 **답장하면 수정지시/질문**: 수정이면 플래너가 같은 세션에서 plan.json 전체를 다시 써서 이전 PROPOSED를 자동 대체, 질문이면 계획을 바꾸지 않고 NEEDS_INPUT으로 답+되묻기(판별은 플래너 몫, 프로토콜 지시). 승인 전 한정·횟수 무제한, CLI는 `orc task revise`. `/show`는 채팅에 상태 한 줄 + **상세 전문을 md 문서 첨부**(프롬프트·완료 조건·열린 질문·마지막 보고, 실패 시 텍스트 폴백), 긴 응답은 줄 경계 분할 전송.

**플래너** (오퍼레이터 AI 두 번째 조각, v0.6 — [설계 §14](docs/design_snapshot_v0_1.md)): `/plan`(또는 `orc plan`)으로 목표+자유 컨텍스트를 던지면 플래너가 **일반 Task로** 실행되어 요구사항을 인터뷰한다(NEEDS_INPUT 왕복 무제한 — 프로토콜이 "많이 물을수록 좋다"로 지시, 이미 준 정보는 다시 묻지 않음). 산출된 plan.json이 유효하면 자식 Task들을 PROPOSED로 등록(+플랜 DONE, 한 트랜잭션)하고 계획 요약을 Task id와 함께 푸시한다. [전체 승인] 버튼(또는 `/approve`)으로 1번만 READY, 이후 **머지 완료마다 다음 seq가 자동 READY**(선형 체인, `complete()`에서 결정적으로). 승인 전 개별 제외는 `/cancel <id>`(체인이 건너뜀). plan.json 누락/불량·tasks 10개 초과는 `BLOCKED(PLAN_MISSING)` 격리(세션 보존 — unblock 시 같은 세션에서 재작성). 각 Task의 `done_criteria`는 구현 프롬프트와 리뷰어 프롬프트에 병합된다. 손테스트: [docs/manual-test-planner.md](docs/manual-test-planner.md)

**자동 완료** (`/auto on|off`, 기본 off): 켜면 리뷰어 APPROVE 시 사람 버튼 없이 complete(머지+체인 승격)까지 자동 — 계획 승인 한 번으로 체인 전체가 무인 완주된다. 토글은 DB `settings`에 저장되어 **재시작 없이** 데몬에 반영(판단 시점마다 조회). 실패(충돌 등) 시 REVIEW 유지 + `🤖⚠️` 푸시로 사람 폴백, REJECT/판정 불능은 자동 대상 아님. 자동 완료된 Task의 권고 푸시엔 죽은 완료 버튼을 내보내지 않는다.

**작업자·리뷰어 배정** (§14 확장): 계획의 Task마다 플래너가 **작업자(provider)와 리뷰어(reviewer)를 명시**한다 — 모델 강점 기준 배정 + 공급자가 둘 이상이면 리뷰어는 작업자와 **다른 모델 선호**(교차 리뷰, 프로토콜 지시). 계획 푸시·전문 문서에 `[작업자→리뷰어]`로 노출. 리뷰 실행 우선순위: Task별 reviewer > `reviewer.provider`(기본 **codex** — claude 구현·codex 리뷰 교차가 기본) > default_provider.

**리뷰어 에이전트** (오퍼레이터 AI 첫 조각, `orc/review.py`): git workspace Task가 REVIEW에 도달하면 데몬이 읽기 전용 리뷰어를 스폰 — diff·요구사항 검토 후 `review.json`에 APPROVE/REJECT + 소견 + 문제 목록을 보고하면 텔레그램으로 권고 푸시(승인 권고엔 완료 버튼). 푸시는 **계획 제안과 동일 형식** — 채팅엔 판정·소견 몇 줄 + 구분선, 긴 지적 사항은 **전문 md 첨부**(§17-A, 채팅 잘림 방지). **최종 승인은 여전히 사람**. 판정 파일 원칙은 봉투와 동일(파일만 파싱, 불량이면 UNKNOWN), 읽기 전용 계약 위반(트리 오염·브랜치 이탈)은 주차 불변식 기준으로 결정적 원복 후 issues에 기록. 리뷰 실패는 흐름을 막지 않는다. 설정: `reviewer.enabled/provider/timeout_s`.

**정책 계층 + spec-first 모드** (§20, `orc/policies.py` — [설계 §20](docs/design_snapshot_v0_1.md)): `/policy on`이면 **자연어로 던진 구현 요청이 곧장 구현되지 않는다** — 오퍼레이터 add_task를 **결정적으로 계획으로 전환**해, 플래너가 기술·기능 명세를 인터뷰하고 **사람이 명세를 승인한 뒤에만** 실행된다("무엇을 만들지 미결정인데 AI가 스펙을 지어내 직행"하던 구멍 차단 — 규모≠명확도). 사용자가 고른 구현 모델은 목표 텍스트로 넘겨 플래너가 배정한다. **명시 명령 `/add`는 탈출구**(그냥 work Task, 코어션 밖 — 의도가 확실하니), `/plan`은 계획. 플래너는 **단순 액션·이미 존재하는 기능**이면 직접 하지 말고 **1-task 계획**을 내놓는다(실행 금지·read-only 강화, plan.json 항상 필수 — "터널 실행해줘"류를 계획 대신 저질러 PLAN_MISSING 루프 나던 찐빠 해소). 명세에 **무엇이 들어가야 하는가**는 `policies.d/*.md`(usage.d·models.d 같은 드롭인 모음집)를 플래너 프로토콜에 주입해 정한다 — 기본 `spec-first.md`는 사용자가 편집, 끄기는 `disabled/`로 이동. 하드/소프트 분리(P-001): md는 명세 **내용**만, 실행 차단은 **기존 승인 게이트(결정적)**가. 토글은 DB `settings`(재시작 없이), 작업자 확장은 `active_policies(agent=)` 훅으로 설계에만 열어둠. 손테스트: [docs/manual-test-policy.md](docs/manual-test-policy.md)

## 진행 현황과 다음 작업

완료 (손테스트까지): 봉투 계약 / Task 큐·상태 전이 / 브랜치 주차 / 데몬·크래시 복구(복구 주차 포함) / Telegram 어댑터(버튼 답변·자유 답변·밀린 알림 실봇 왕복 검증, 2026-07-13).

통합 테스트 완료 (2026-07-13, [docs/manual-test-board.md](docs/manual-test-board.md)): 실제 게시판 프로젝트 2개로 P2 엔진 완주 — 질문 왕복(버튼·자유답변)·주차·자동 머지·후속 Task(댓글 기능, 한국어 보고) 검증. 마지막 사이클은 **폰 단독**(`/add` 투입 → REVIEW 푸시 → 완료 버튼 → 머지)으로 수행.

**Codex 세션 선기록** (2026-07-13): 실행 중 stdout 스트림에서 `thread.started`를 발견하는 즉시 DB에 기록 — 크래시 복구 시 codex도 세션 resume 가능(가짜 바이너리로 크래시 시나리오 검증). 실제 codex로 NEEDS_INPUT 왕복 + 같은 세션 resume + 한국어 질문/보고 e2e 통과.

**리뷰어 에이전트** (2026-07-13): 구현 e2e 통과 — 실제 claude 구현 → 실제 claude 리뷰(APPROVE + 한국어 소견), 판정·알림·트리 클린·HEAD 유지 검증. REJECT/UNKNOWN 렌더링과 읽기 전용 위반 원복은 오프라인 검증.

**플래너 구현 완료** (2026-07-13, 설계 §14 승인 → 구현): 오프라인 e2e 통과 — 가짜 에이전트로 인터뷰 왕복(버튼 답변)→plan.json→PROPOSED 3건 등록→개별 취소→승인→체인 승격(취소 건너뛰기)→전부 머지, 그리고 불량 plan(12 tasks) 격리→unblock→**같은 세션 resume**→유효 plan 재작성까지. 텔레그램 렌더링·멀티라인 /plan 파싱은 가짜 API로 검증. **실 에이전트+실봇 손테스트는 미실시**: [docs/manual-test-planner.md](docs/manual-test-planner.md)

**플래너 손테스트 일부 확인** (2026-07-14): 실봇으로 플랜 흐름(인터뷰→계획 제안) 동작 확인. 답변 UX 개선 반영 — 질문 메시지에 **답장**하면 답변 등록(force_reply 자동 오픈), 버튼=단일 선택 프로토콜 명시. 체인 자동 진행(승인→머지→다음 Task)은 실봇 확인 대기.

**자동 완료 구현** (2026-07-14): `/auto on` 토글 — 오프라인 e2e에서 계획 승인 1번으로 체인 3개 무인 완주(머지 3건, AUTO_COMPLETED 알림, off 시 REVIEW 유지) 검증.

**v0.7 실패 처리 구현** (2026-07-14, [설계 §16](docs/design_snapshot_v0_1.md) 승인→구현): A) 리뷰 REJECT → 같은 세션 자동 재작업(지적 사항을 feedback으로 전달, 상한 2회 후 사람 대기, `reviewer.feedback_loop` 기본 on). B) 체인 Task SEMANTIC 실패 → 재계획 플랜 자동 투입(원 계획+실패 보고+잔여 목록 조립, 계보당 1회), 새 계획 승인 시 실패 Task·잔여 PROPOSED 자동 취소. 오프라인 e2e: 반려→재작업→재리뷰 APPROVE(세션 동일), 상한 초과 정지, 실패→재계획→구체인 취소→새 체인 무인 완주 + 기존 A/B 시나리오 회귀 통과. auto+feedback 둘 다 켜면 "구현→리뷰→반려→수정→승인→머지" 완전 무인.

**계획 검토 UX 구현** (2026-07-14, §17 승인→구현): 오프라인 e2e — 전문 문서 첨부, 답장 수정지시→옛 제안 3건 취소·새 2건 대체(같은 세션), 질문 답장→답+되묻기→계획 유지, 승인 후 수정 거부, 분할 전송 무손실. sendDocument는 실 API로도 검증.

**v0.8 오퍼레이터 구현** (2026-07-14, §18 승인→구현): 오프라인 e2e — 잡담(액션 0)/상태 질문(실행 현황 주입, resume 세션)/작업 지시(Task 자동 투입)/취소 대행(확인 버튼 확정 후에만)/[아니오] 무시/30턴 세션 회전(새 세션+이력 재주입)/불량 operator.json 격리/무변경 Task 리뷰 스킵 통과. §17 회귀 통과.

**gemini provider 추가** (2026-07-14, [스파이크 판정](docs/spike-verdict.md)→구현): 사용자가 설치한 **Antigravity CLI**(`agy`, 표준 `@google/gemini-cli`와 다른 구글 에이전트 IDE의 CLI — 멀티모델 게이트웨이) 어댑터([orc/adapters/antigravity.py](orc/adapters/antigravity.py)). claude/codex와 다른 두 결: **워크스페이스는 `--add-dir` 필수**(cwd만으론 환각), **세션 ID는 전용 로그의 `Created conversation`을 파싱해 회수**(claude식 주입 불가 — codex의 stdout 스캔에 대응하는 파일판). resume은 `--conversation <ID>`로 cwd 무관. usage/models는 비공식 cloudcode-pa API(`loadCodeAssist`로 project 동적 획득 → `fetchAvailableModels`의 quotaInfo). 실 `agy` e2e 통과 — run(봉투·세션 회수·`--add-dir` 쓰기)+resume(문맥 회수). §19 프리셋에 편입(flash/flash-hi/pro, 기본 flash). 손테스트: [docs/manual-test-models.md](docs/manual-test-models.md)

**v0.9 모델 단위 배분 구현** (2026-07-14, [설계 §19](docs/design_snapshot_v0_1.md) 확정→구현): 설정 프리셋(orc.json에 claude 4종 등록) → `provider[:model]` 표기 통일(/add·/plan·/op·plan.json·reviewer 설정·CLI --provider) → 배분 3단 + 플래너·오퍼레이터에 카탈로그·**잔여 한도 스냅샷**(TTL 10분 캐시, 실패 시 이전 스냅샷/정보 없음 — 힌트이지 전제가 아님) 주입 → `/models` 목록 조회(models.d/ 모음집, `orc models` 동형). 오프라인 e2e 40건 통과(표기 파싱·`--model` 전달·plan.json 확장·격리·스냅샷 캐시/폴백·텔레그램·오퍼레이터 스폰), `/models`·스냅샷은 실 API 검증. **실 에이전트+실봇 손테스트 미실시**: [docs/manual-test-models.md](docs/manual-test-models.md)

**실봇 부분 통과** (2026-07-15): `game` 워크스페이스 실런으로 **오퍼레이터 자연어 라우팅(add_task)+모델 배분(claude:haiku)+교차 리뷰(codex)+v0.7 피드백 루프**를 실 에이전트+실봇으로 검증 — 숫자맞히기 게임 REJECT(quit 처리·`__pycache__` 커밋)→같은 세션 자동 수정→재리뷰 APPROVE→머지. 이 런에서 **미결정 요청을 오퍼레이터가 스펙 지어내 직행**하는 구멍이 드러나 §20로 이어짐(아래).

**정책 계층 + spec-first 구현** (2026-07-15, [설계 §20](docs/design_snapshot_v0_1.md) 승인→구현): 사용자가 발견한 구멍(*"게임 하나 만들어줘"→오퍼레이터가 스펙 전체를 지어내 구현 직행*, op-00001.json)에서 출발. `/policy on|off` 토글 + `policies.d/*.md` 주입 + `add_task`→`add_plan` 하드 전환. 오프라인 e2e 통과: OFF는 work 직행(회귀), ON은 `/add`·오퍼레이터 add_task를 계획으로 전환(구현 모델 힌트 보존)·명시 `/plan` 무간섭·정책 md 플래너 주입·`/policy` 상태/목록. **실 에이전트+실봇 손테스트 미실시**: [docs/manual-test-policy.md](docs/manual-test-policy.md)

**report 산출물 구현** (2026-07-16, [설계 §22](docs/design_snapshot_v0_1.md), 실측→구현): `/add game3 "폴더/실행 방법 알려줘"` → 에이전트가 완벽한 답을 만들었는데 stdout에만 남고 사용자엔 "보고: 안내했습니다" 한 줄만 갔음(파이프라인이 코드 변경만 산출물로 봄 — "말할 줄"을 몰랐음). 수정: 상태 파일에 **`report` 필드**(산출물이 정보면 에이전트가 전체 답을 씀, 봉투와 동형·provider 독립) → REVIEW 도달 시 마지막 Run의 report를 **사용자에게 푸시**(`_push_report`, 짧으면 인라인·길면 .txt). report면 "구현 완료 → REVIEW" 노이즈 생략. 이제 "알려줘·분석해줘·확인해줘"류가 **답을 받는다**. 오프라인 검증(봉투 캡처·인라인/첨부·일반 빌드 무영향).

**supersede 불변식 구현** (2026-07-16, [§11-B 백로그](docs/design_snapshot_v0_1.md) 실측→구현): OCR 실런에서 오퍼레이터 경유 계획 수정이 §17 대체를 우회 → 미승인 체인 두 벌(#2–6, #8–13)이 같은 워크스페이스에 공존하는 찐빠 실측. 수정: **"워크스페이스당 미승인(PROPOSED) 체인 최대 1개"** — plan.json 등록 트랜잭션(`register_plan`)이 자식 전원 PROPOSED/CANCELLED뿐인(=승인된 적 없는) 다른 플랜 체인을 결정적으로 취소, 계획 제안 푸시에 `♻️ 이전 미승인 제안 자동 취소: #ids` 표기. 승인·진행 중 체인은 보호(잔여 seq가 PROPOSED 대기 — 그 대체는 §16-B 영역). 같은 날 부수 수정: **usage 의미 반전 교정**(플래너가 "Remaining quota" 문구 + 소진율 숫자를 잔여로 오독 → claude·codex 기피하고 전부 gemini 배정하던 실측 — "consumed" 명시 + `used N%` 렌더링), 답장 답변 시 질문 메시지 갱신·버튼 제거(버튼 경로와 대칭). 오프라인 e2e 6종 통과(대체/진행 중 보호/타 워크스페이스 불간섭/§17-B 재등록 회귀 포함).

**스톨 감지 구현** (2026-07-16, §11 복구·운영 1 부분 구현, 실측→구현): OCR 실런의 agy 좀비(내부 wedge로 모델 호출 중단, keepalive만 돌며 30분 타임아웃×3=90분 소모)에서 출발. `_spawn_collect`가 stdout/stderr 크기를 1초 폴링으로 감시, `stall_timeout_s`(orc.json, 기본 600s, 0=끔) 동안 무변화면 트리 kill → **TIMED_OUT 동일 경로**(재시도·resume·상한 2회 기계 재사용). 공급자 자체 로그는 신호 제외(keepalive 노이즈), stderr에 `[orc] stall` 마커. 오프라인 e2e 6종 통과(스톨 조기 kill·지속 출력 무오탐·stderr 신호 인정·off 회귀·전체 timeout 우선·watcher 공존).

**spec-first 탈출구 + 플래너 액션 처리 구현** (2026-07-15, 찐빠 실측→개정): `/add game3 "터널 실행해서 주소 줘"`가 계획으로 코어션→플래너가 read-only 깨고 start.sh 직접 실행+plan.json 미작성→`PLAN_MISSING` 무한 루프였음(§20 개정 근거). 수정: ① **명시 `/add`는 spec-first 코어션 밖**(탈출구, 자연어=오퍼레이터만 코어션), ② **플래너 프로토콜**: 단순 액션·이미 존재 기능은 직접 하지·실패하지 말고 1-task 계획, 실행 금지·plan.json 항상 필수, ③ **PLAN_MISSING 진단**(DIAG_REASONS 추가 — 플래너가 계획 대신 딴짓한 summary가 드러남), ④ **BLOCK_HINTS 탭 토큰**(`/unblock_21` 등 — 인자 빼먹던 지점). 오프라인 검증(/add=work·탭 토큰·진단).

**리뷰 중 표시 분리 구현** (2026-07-15): `✅ 구현 완료 → REVIEW`(전이, 울림)와 `🔍 리뷰 중`을 **별도 메시지로 분리**. `🔍 리뷰 중`은 **무음 임시 인디케이터**(disable_notification)로 띄우고 **판정 푸시(🔍✅/❌)가 오면 삭제** — 라이브 인디케이터와 같은 성격(전이 아닌 임시 상태), 버즈 안 늘림·클러터 없음. `_review_live_start`/`_review_live_clear`.

**탭 가능한 명령 토큰 구현** (2026-07-15): `/list`와 계획 제안이 `/show_14`·`/cancel_14`·`/complete_14`·`/unblock_14`처럼 **밑줄 형식 토큰**을 렌더 — 텔레그램이 `/토큰`을 링크로 만들어 **탭하면 그대로 전송·실행**된다(공백은 안 되므로 밑줄로 id를 붙임). id 타이핑·혼동(플랜 id vs Task id) 제거. 파서가 `/cancel_14`→`/cancel 14`로 정규화(기존 `/cancel 14`도 그대로). 상태별 액션만 노출(REVIEW→complete, BLOCKED→unblock 등). `_task_actions`.

**실행 중 라이브 인디케이터 구현** (2026-07-15): 현재 RUNNING Task를 **edit 기반**으로 보여준다(텔레그램 수정·삭제는 **알림 무음** — 체인에서도 노이즈 0). 어댑터 틱마다 `running_runs()` 조회 → `🔧 Task N 실행 중 · M분째 — <프롬프트>` 메시지 하나를 무음 전송(message_id 인메모리), 경과는 `editMessageText`로 갱신(분 단위 변화 시만), RUNNING을 벗어나면 **delete로 지움**(A안, 실패 시 중립 문구 edit 폴백 B). 결과 라벨(완료/반려/질문)은 별도 아웃박스 푸시(새 메시지, 알림 울림)가 담당 — 라이프사이클을 한 메시지로 뭉치지 않는 이유: edit는 알림이 안 울려 완료를 놓치고 타임라인(감사 로그)이 사라진다. 어댑터-로컬(데몬 무변경), 재시작 시 새로 띄움. v2: 하위 상태(추론중/작업중)는 agent stdout 이벤트 파싱. `_reconcile_live`/`_send_capture`/`_edit_live`/`_clear_live`.

**UX·진단 개선 구현** (2026-07-15): ① **재개 푸시 통일** — 한 Task의 마지막 질문이 답해져 BLOCKED→READY로 전이하는 순간, 세 경로(버튼 `ans:`·답장·`/answer`) 공통으로 재개 신호 하나(`_resume_note`, Task kind 반영: plan→"🧩 계획 이어감" / work→"▶ 구현 재개"). 버튼 경로도 토스트 대신 지속 메시지 푸시, 중간엔 "남은 질문 N개"만. ② **봉투 없는 실패 원인 노출** — UNKNOWN(상태 파일 없음) 실패 시 core가 stdout/stderr에서 실제 에러를 뽑아(`_error_excerpt`: codex `error`/`turn.failed` 이벤트 우선, 없으면 tail) `summary`에 채우고, BLOCKED 푸시가 `원인:`으로 노출(`DIAG_REASONS`). 실측 Task 7 로그에서 "gpt-5.3-codex model not supported" 정확 추출 확인. 성공 판정 아닌 실패 설명이라 §4 stdout 구제 금지와 다른 층.

다음 작업 (우선순위 순):

1. **실봇 손테스트** — spec-first([manual-test-policy.md](docs/manual-test-policy.md)) + v0.9 모델 배분 + gemini provider([manual-test-models.md](docs/manual-test-models.md)) + 오퍼레이터 자유 대화 + 플래너 체인 + 자동 완료 + v0.7 + 계획 검토 ([manual-test-planner.md](docs/manual-test-planner.md))
2. **정책 관리를 skill식으로 통일** (2026-07-15 설계 확정, [설계 §20 "차기"](docs/design_snapshot_v0_1.md)): 현재는 게이트 토글(`/policy on|off`, DB) + 제약 파일(존재=on)이 **두 메커니즘으로 갈라져** 있다. skill 목록처럼 **정책 하나 = md 파일 하나**, `policies.d/`=on / `policies.d/disabled/`=off로 통일. `/policy`→**전체 목록+각 on/off**, `/policy <이름> on|off`→개별 토글(폴더 간 파일 이동), spec-first **게이트를 "spec-first 정책 활성 여부"로 키잉**해 별도 DB 토글 제거. 상세 구현 계획은 §20 "차기" 참조.
3. Task 완료 조건(필수 산출물) 검증 (설계 §11 미결 0번)
4. §6 워크스페이스별 지식 저장소 — 오퍼레이터가 프로젝트 맥락을 얻는 다음 단계 (북극성 §15)
5. **실행 격리 — 프로젝트 밖 쓰기 차단** (2026-07-15 설계 확정·구현 보류, [설계 §21](docs/design_snapshot_v0_1.md)): 워크스페이스 안=자유(복구가능), 밖(전역 설치·시스템·네트워크 배포)=사용자 동의. bypass 모드라 소프트로만 막히고 git 불변식은 밖을 못 잡음 — 실효 강제는 OS 격리. **docker는 변경 커서 보류(엔진 안정화 우선)**, 근term은 작업자 소프트 정책(§20 작업자 확장에 얹기)부터. 사다리: 소프트 정책 → CLI 샌드박스 재활성 → 컨테이너.

자잘한 백로그: **PLAN_MISSING 재시도 캡**(현재 plan.json 미작성 시 `resume_next=1`만 [tasks.py:255], 캡 없어 /unblock 하면 같은 세션 무한 반복 — 다른 실패처럼 N회 후 사람 대기로. 플래너 카운터/스키마 필요. 위 플래너 프로토콜 개정으로 발생 자체는 드물어졌으나 안전망) / **RUNNING 인터럽트**(맘에 안 드는 Run을 즉시 취소 — 현재 `cancel`은 RUNNING을 거부, 타임아웃만이 실행 중 Run을 죽임. 인프라는 대부분 있음: `kill_tree`가 타임아웃에서 이미 쓰이고, spawn에 1초 폴 루프[base.py:84-94]가 세션 선기록용으로 존재, 크래시 복구가 RUNNING 잔류 정리를 이미 함. 신규 = `cancel`이 RUNNING이면 DB 취소 플래그 → 폴 루프가 확인 → `kill_tree` → CANCELLED[재시도 미소모]. claude 기본 경로도 폴 루프로 통일. **열린 판단**: 인터럽트 시 워크스페이스 더티 처리[방치/브랜치 폐기/크래시복구 재사용]) / Run별 토큰 사용량 귀속(`/usage`는 한도만 — stdout 로그에 토큰 데이터 이미 있음, 파싱만 하면 됨) / `/delws` 워크스페이스 별명 삭제(지금은 orc.json 직접 수정) / 계획 전문 로컬 웹 뷰(§17 백로그 — md 문서 첨부로 대체 중) / codex 추론 강도(model_reasoning_effort) 프리셋 축(§19 백로그) / DAG·병렬 실행, 멀티유저, 권한 세분화(§11·§18 범위 제외 — 의도적 후순위).

장기 방향(북극성): 자유 텍스트 → 상주 오퍼레이터 AI 라우팅 + 워크스페이스별 지식 저장소 — [design_snapshot_v0_1.md §15](docs/design_snapshot_v0_1.md), §6 데이터 이원화. 설계 결정 시 §15와 충돌하는지 확인.

테스트 데이터(`var/`)는 지워도 됨 — 다음 실행 시 스키마 자동 재생성.

## 구조

- `orc/daemon.py` — 폴링 루프, 시작 복구(INTERRUPTED), 락, 소프트 스톱
- `orc/tasks.py` — Task 상태 전이 엔진: 쓰기 슬롯, 큐 정책(복귀 우선), 재시도 상한, 세션 연속성(답변·중단 재개는 resume, 세션 소실 시 새 Run 폴백)
- `orc/gitspace.py` — 브랜치·주차 규칙 (결정적 git 명령만, 에이전트에게 브랜치 지시 안 함)
- `orc/core.py` — Run 오케스트레이션: 프롬프트에 상태 파일 프로토콜 주입, UNKNOWN 재요청, run_state 판정
- `orc/adapters/` — 공급자 어댑터 (`base.py`에 spawn 불변식: setsid, 트리 kill, stdin 차단, 권한 모드 강제). claude/codex/gemini(Antigravity `agy`) 구현
- `orc/operator.py` — 오퍼레이터 (자유 텍스트 분기: 상태 주입, 상주 세션+회전, operator.json 계약)
- `orc/policies.py` — 정책 계층 (§20): spec-first 게이트 상태, `policies.d/*.md` 플래너 주입 (전환 자체는 messengers가 결정적으로 수행)
- `policies.d/` — 커스텀 제약 md 모음집 (usage.d·models.d 패턴). `spec-first.md`=기본, `disabled/`로 이동해 끄기
- `orc/models.py` — 모델 단위 배분 (§19): provider[:model] 표기, 프리셋 해석, 카탈로그·한도 스냅샷, 모델 목록(/models=등록 프리셋, `just models`=공급자 전체)
- `models.d/` — provider별 모델 목록 조회 스크립트 (usage.d와 같은 모음집 패턴)
- `orc/messengers/` — 메신저 어댑터 (아웃박스 소비 + 입력→Task 명령 매핑 계약. 현재 `telegram.py`, Slack/자체 앱은 같은 계약의 구현체로 추가)
- `orc/envelope.py` — 봉투 계약과 상태 파일 파싱 (stdout 구제 금지)
- `orc/db.py` — SQLite 운영 장부
- `orc.json` — 설정 (경로는 설정 파일 위치 기준)
- `var/` — 운영 데이터 (DB, Run별 로그). 커밋 대상 아님
- `spike/` — Phase 0 생존성 스파이크 (버리는 코드, 판정 근거 로그 보존). 결과: [docs/spike-verdict.md](docs/spike-verdict.md)
