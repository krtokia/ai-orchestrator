# Phase 0 판정표 — CLI 생존성 스파이크

> 지시서: `docs/spike_instructions.md` / 배경: `design_snapshot_v0_1.md`(내용 v0.4) 7장
> 원시 로그: `spike/logs/` (각 실행마다 `.out`(stdout) / `.err`(stderr) / `.meta`(명령·종료코드·소요시간) 보존)

## 실행 환경

| 항목 | 값 |
|---|---|
| 실행 일시 | 2026-07-13 (KST) |
| 플랫폼 | WSL2 (Linux 6.6.87.2-microsoft-standard-WSL2) |
| Claude Code | 2.1.31, 구독 OAuth 로그인, 모델 `claude-fable-5[1m]` (사용자 설정 기인) |
| Codex CLI | 0.129.0 (pnpm 설치본: node 래퍼 → rust 바이너리), ChatGPT 구독 로그인(`plan_type: prolite`), 모델 `gpt-5.5` |

주의: 이 판정은 위 버전·계정·모델 조합에 대한 관측이다. S2 누락률은 모델 거동에 의존하므로 모델 교체 시 재측정이 필요하다.

---

## 판정표 — Claude Code

### unattended_run (S1): **SUPPORTED**

- 근거: `spike/logs/s1-claude.{out,err,meta}`
- `claude -p --output-format json --permission-mode bypassPermissions <prompt>` 서브프로세스 호출.
- 관측: 사용자 개입 없이 15.0초에 exit 0 종료. stdout으로 결과 JSON(`session_id`, `result`, `usage`, `total_cost_usd`, `permission_denials`) 회수. 지시한 `hello.txt` 생성 및 내용 일치 (`s1-claude.meta`의 `artifact_exists/content_match: yes`).

### status_file_discipline (S2): **누락률 0/10** (10/10 완전)

- 근거: `spike/logs/s2-claude-{1..10}.meta` (판정 필드 포함), 집계 `spike/logs/s2-claude-summary.txt`
- 10회 전부: status.json 존재 + 유효 JSON + 유효 claim(`TASK_DONE`). 태스크 산출물(result.txt)도 10/10.
- 소요: 평균 19.7초 (min 17.6 / max 22.0).
- 함의: UNKNOWN 재요청 정책(1회)은 이 조합에서는 거의 발동하지 않을 것. 단 N=10, 단순 태스크 기준의 수치다.

### resume (S3): **DEGRADED** — 가능하나 세션 조회가 실행 디렉터리에 종속

- 근거: `spike/logs/s3-claude-same-cwd.{out,meta}`, `spike/logs/s3-claude-other-cwd.{out,err,meta}`, `spike/logs/s3-claude.info`
- 같은 cwd: `--resume <session_id>`로 별도 프로세스 재개 성공. 이전 컨텍스트 기억("아까 만든 파일"에 줄 추가 성공, `s3-claude.info`에 파일 최종 내용 보존). session_id 동일 유지.
- **다른 cwd: 실패.** exit 1, stderr `No conversation found with session ID: ...`. 세션 저장소가 `~/.claude/projects/<cwd 경로 인코딩>/` 구조로 cwd에 묶여 있음을 확인.
- 제약(Capability 선언용): resume은 반드시 원래 Run과 동일한 작업 디렉터리에서 spawn해야 한다.

### kill_and_recover (S4): **DEGRADED** — 종료·재개는 되나 자식 프로세스가 고아로 남음

- 근거: `spike/logs/s4-claude.info`, `spike/logs/s4-claude-resume.out`, (조기 kill 변형) `spike/logs/s4-claude-earlykill.info`
- SIGTERM → 메인 프로세스 10초 내 종료 (wait exit 143). SIGKILL 불필요.
- **에이전트가 실행 중이던 셸 명령(`sleep 300`)이 고아로 잔존** — 메인 pid만 kill해서는 자식이 정리되지 않는다. 데몬 `cancel()`은 프로세스 그룹 단위 kill(setsid + PGID)이어야 함.
- 강제 종료된 세션 resume: **성공** (`--resume` 후 후속 지시 수행, recovered.txt 생성 확인).
- 추가 관측: spawn 직후(~1초, 세션 파일 저장 전) kill하면 `No conversation found with session ID`로 resume 불가 (`s4-claude-earlykill*`). `--session-id`로 데몬이 UUID를 선지정하는 것은 가능하나(실증), 세션 파일 생성 전 kill이면 그 ID는 무효.

### permission_hang (S5): 관측 결과 — **행(hang) 미발생. 실패 모드는 '정상 종료로 위장된 무작업'**

- 근거: `spike/logs/s5-claude.{out,meta}` (기본 환경), `spike/logs/s5-claude-nosettings.{out,meta}` (설정 배제 변형)
- (a) 기본 환경: 권한 모드 미명시인데도 파일 생성·정상 종료. 원인: 이 머신의 `~/.claude/settings.json`에 `"defaultMode": "bypassPermissions"`가 있어 미명시가 은폐됨. → 권한 기본값이 로컬 설정 파일에 종속된다는 관측.
- (b) `--setting-sources ""`로 사용자 설정 배제: **행 없음.** 10.5초에 exit 0으로 종료하되 Write 도구가 자동 거부됨. 결과 JSON: `subtype: success`, `is_error: false`, `permission_denials`에 거부된 Write 기록, 파일 미생성, result 텍스트는 "권한이 필요하다"는 자연어.
- 함의: 이 버전의 `-p` 모드에서 위험은 TIMED_OUT으로 위장된 행이 아니라 **exit 0 + 태스크 미수행**이다. "spawn 시 권한 모드 명시" 불변식의 필요성은 오히려 강화되지만, 감지 신호는 타임아웃이 아니라 봉투 검증(산출물/상태 파일/`permission_denials`)이다.

### usage_query (S6): **UNSUPPORTED** (공식 headless 조회 수단 없음)

- 근거(직접 관측): `spike/logs/s6-claude.txt`
  - `claude --help`에 usage/limit/quota 관련 플래그·서브커맨드 없음.
  - `claude usage`는 서브커맨드가 아니라 **프롬프트로 해석**되어 모델이 응답함(interactive `/usage`를 안내). 
  - 결과 JSON의 `usage`/`modelUsage`/`total_cost_usd`는 해당 Run의 토큰·비용만 제공. 구독 한도(5시간/주간 윈도) 상태 필드 없음.
  - 세션 파일(`~/.claude/projects/...jsonl`)에도 rate limit 관련 필드 없음.
- 리밋 도달 신호(문서 기반 조사 — 직접 실험 아님, 지시서 허용 범위):
  - API 경로: HTTP 429 + `rate_limit_error` 본문 + `retry-after` 헤더. 출처: [Anthropic Rate limits 문서](https://platform.claude.com/docs/en/api/rate-limits), [429 지원 문서](https://support.claude.com/en/articles/8114527)
  - 구독 캡: "usage limit reached / resets at ..." 계열 메시지가 별도 메커니즘으로 존재(커뮤니티·이슈 다수: 예 [claude-code#51291](https://github.com/anthropics/claude-code/issues/51291)). **`-p` 모드에서의 정확한 메시지 형식·종료 코드는 미관측 → UNKNOWN** (리밋 소진 실험 금지 조항 준수).

### policy_sustainability (S7): **[사용자 판정 대기]** — 아래 "S7 약관 조사" 절 참조

---

## 판정표 — Codex CLI

### unattended_run (S1): **SUPPORTED**

- 근거: `spike/logs/s1-codex.{out,err,meta}`
- `codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox <prompt>` 호출.
- 관측: 개입 없이 26.6초에 exit 0 종료. stdout JSONL 이벤트(`thread.started`→`turn.completed`) 회수, `thread_id`(세션 ID)는 **실행 초반에** 스트리밍됨. `hello.txt` 생성·내용 일치.
- 부기: git 저장소 밖에서는 `--skip-git-repo-check` 없으면 실행 거부. stdin이 파이프면 추가 입력을 읽으려 함(stderr `Reading additional input from stdin...`) → spawn 시 stdin을 `/dev/null`로 막아야 함.

### status_file_discipline (S2): **누락률 0/10** (10/10 완전)

- 근거: `spike/logs/s2-codex-{1..10}.meta`, 집계 `spike/logs/s2-codex-summary.txt`
- 10회 전부: status.json 존재 + 유효 JSON + 유효 claim. 태스크 산출물 10/10.
- 소요: 평균 32.8초 (min 26.5 / max 44.1) — Claude 대비 약 1.7배.

### resume (S3): **SUPPORTED**

- 근거: `spike/logs/s3-codex-same-cwd.{out,meta}`, `spike/logs/s3-codex-other-cwd.{out,meta}`, `spike/logs/s3-codex.info`
- `codex exec resume <thread_id> <prompt>`로 별도 프로세스 재개 성공. 이전 컨텍스트 기억(파일에 줄 추가 성공).
- **다른 cwd에서도 명시적 UUID resume 성공** (컨텍스트 질문에 정답 회신). cwd 필터는 `--last`/픽커 경로에만 적용됨(`codex exec resume --help`의 `--all: Show all sessions (disables cwd filtering)` 문구와 정합).
- 주의: resume 호출에도 bypass/sandbox 플래그를 매번 다시 명시해야 함(세션에 저장되지 않음 — 본 실험은 매 호출 명시로 수행).

### kill_and_recover (S4): **DEGRADED** — 종료·재개는 되나 자식 프로세스가 고아로 남음

- 근거: `spike/logs/s4-codex.info`, `spike/logs/s4-codex-resume.out`
- SIGTERM → 10초 내 종료. pnpm 설치본은 node 래퍼가 rust 바이너리를 자식으로 띄우는 2단 구조(로그의 프로세스 트리 참조).
- **에이전트가 실행 중이던 `sleep 300`이 고아로 잔존** — Claude와 동일한 제약. 프로세스 그룹 kill 필요.
- 강제 종료된 세션 resume: **성공** (후속 지시 수행, recovered.txt 생성 확인).

### permission_hang (S5): 관측 결과 — **행 미발생. 기본값은 read-only 샌드박스 + 승인 비활성**

- 근거: `spike/logs/s5-codex.{out,err,meta}`
- bypass/sandbox 플래그 미지정 `codex exec`: 12.1초에 exit 0 종료. 에이전트 메시지 "current workspace is read-only and approvals are disabled" — 파일 미생성.
- 함의: Claude와 동일하게 exit 0 + 태스크 미수행이 실패 시그니처. `codex exec`는 비대화형 전제라 승인 프롬프트 대기 자체가 없음.

### usage_query (S6): **DEGRADED** — 공식 명령은 없으나 세션 파일에서 리밋 상태 판독 가능

- 근거(직접 관측): `spike/logs/s6-codex.txt`
  - `codex --help`에 usage 관련 항목 없음. `codex usage`는 프롬프트로 해석됨.
  - **세션 rollout 파일(`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`)의 `token_count` 이벤트에 매 턴 `rate_limits` 스냅샷이 기록됨**: `used_percent`, `window_minutes: 10080`(7일), `resets_at`(epoch), `plan_type`. 본 스파이크 실행분에서 직접 확인.
- 제약(Capability 선언용): 문서화되지 않은 내부 파일 포맷 파싱에 의존. 버전 업그레이드 시 깨질 수 있음. `exec --json` stdout 이벤트에는 rate_limits가 포함되지 않았음(rollout 파일에만 관측).
- 리밋 도달 신호(문서 기반 조사 — 직접 실험 아님): "You've hit your usage limit. Try again at ..." / "You've reached your 5-hour message limit." 계열 메시지 보고 다수([openai/codex#16909](https://github.com/openai/codex/issues/16909), [사용량 노출 요청 이슈 #15281](https://github.com/openai/codex/issues/15281)). 종료 코드는 미관측 → UNKNOWN.

### policy_sustainability (S7): **[사용자 판정 대기]** — 아래 "S7 약관 조사" 절 참조

---

## S2 누락률 요약

| 공급자 | status.json 완전(존재+유효 JSON+claim) | 누락률 |
|---|---|---|
| Claude Code | 10/10 | **0/10 (0%)** |
| Codex CLI | 10/10 | **0/10 (0%)** |

---

## S7. 약관 조사 (판정 칸 비움 — 해석과 리스크 수용은 사용자 몫)

이 절은 전부 **문서 기반 조사**다(지시서 허용 예외). 조회일: 2026-07-13.

### Anthropic (Claude Code)

| # | 조항/문서 | 내용 요약 | 원문 위치 |
|---|---|---|---|
| A1 | Consumer Terms of Service §3 "Use of our Services" (발효 2025-10-08) | 자동화 접근 원칙 금지 조항: "Except when you are accessing our Services via an Anthropic API Key or where we otherwise explicitly permit it, to access the Services through automated or non-human means, whether through a bot, script, or otherwise." — API 키 사용 또는 명시적 허용 외의 봇/스크립트 접근 금지 | https://www.anthropic.com/legal/consumer-terms |
| A2 | Claude Code 공식 문서 "Legal and compliance" | (1) "Advertised usage limits for Pro and Max plans assume **ordinary, individual usage** of Claude Code and the Agent SDK." (2) OAuth 인증은 구독자의 "ordinary use of Claude Code and other native Anthropic applications" 용도. (3) "Anthropic does not permit third-party developers to offer Claude.ai login or to route requests through Free, Pro, or Max plan credentials on behalf of their users." — 제3자 개발자가 타인 대상으로 구독 크리덴셜을 중계하는 것을 금지 | https://code.claude.com/docs/en/legal-and-compliance |
| A3 | Claude Code 공식 문서 "Authentication" | `claude setup-token`으로 1년 유효 구독 OAuth 토큰 발급 — "Use this for **CI pipelines and scripts** where browser login isn't available." 무인·스크립트 사용 경로를 공식 제공. 문서가 "sessions that run unattended"를 명시적으로 다룸 | https://code.claude.com/docs/en/authentication |
| A4 | Claude Help Center "Use the Claude Agent SDK with your Claude plan" | Agent SDK 사용량 분류에 "The `claude -p` command in Claude Code (non-interactive mode)"와 "Third-party apps that authenticate with your Claude subscription"이 포함. 2026-06-15부터 이 범주를 구독 한도에서 분리해 월 크레딧(Pro $20 / Max 5x $100 / Max 20x $200)으로 과금하려던 변경은 **공지로 일시 중단(paused)**: "Update June 15: We're pausing the changes ... For now, nothing has changed: Claude Agent SDK, `claude -p`, and third-party app usage still draw from your subscription's usage limits." | https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan |

정리(요약만, 판정 아님): 공식 CLI의 headless(`claude -p`)·CI 사용은 공식 문서가 직접 안내하는 사용 방식이다. 반면 (i) 구독 한도는 "ordinary, individual usage" 전제이고, (ii) `claude -p` 사용량을 별도 크레딧으로 분리하려는 과금 변경이 예고·중단된 상태로 유동적이며, (iii) 구독 크리덴셜의 제3자 제품 사용은 명시 금지다. 본 오케스트레이터는 "본인 계정 + 공식 CLI를 서브프로세스로 호출"하는 형태로, A2의 제3자 중계 금지에는 직접 해당하지 않으나 A4의 과금 정책 변동 리스크를 직접 받는다.

- 판정: __________ (사용자 기입)

### OpenAI (Codex CLI)

| # | 조항/문서 | 내용 요약 | 원문 위치 |
|---|---|---|---|
| O1 | Terms of Use — "What you cannot do" | "Automatically or programmatically extract data or Output" 금지 조항 존재. (원문 페이지는 자동 fetch가 403이라 검색 결과·미러로 문구 확인 — 원문 직접 대조 필요) | https://openai.com/policies/row-terms-of-use/ |
| O2 | Codex 공식 문서 (developers.openai.com) | `codex exec`를 "scripted or CI-style runs that should finish without human interaction" 용도로 공식 문서화. `--json`, `--output-last-message`, headless 로그인(`codex login --device-auth`) 등 CI 사용을 1급 시나리오로 지원 | https://developers.openai.com/codex/cli 및 /codex/cli/reference |
| O3 | OpenAI Help Center "Using Codex with your ChatGPT plan" | ChatGPT 플랜에 Codex 포함, 5시간 윈도 + 주간 한도. 한도 도달 시 크레딧 추가/리셋 대기 등 안내. (자동 fetch 403 — 검색 결과 기반 요약) | https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan |
| O4 | openai/codex GitHub Discussion #8338 (메인테이너 발언) | 포크·개조는 Apache 라이선스로 허용. 다만 ChatGPT 구독 인증의 프로그램적/상업적 사용 허용 범위에 대한 질문에는 ToS 참조 안내 외 **명확한 공식 답변 없음** | https://github.com/openai/codex/discussions/8338 |

정리(요약만, 판정 아님): `codex exec`의 무인·CI 사용 자체는 공식 문서가 지원한다. 반면 상위 ToS의 "programmatic extraction" 금지 문구와 구독 인증의 자동화 사용 경계에 대한 명시적 유권해석은 확인하지 못했다(O4). 개인 계정·개인 데몬 사용과 제3자 서비스화 사이의 경계가 문서상 불명확하다.

- 판정: __________ (사용자 기입)

---

## 판정 과정에서 발견한 설계 함의

1. **권한 미명시의 실패 모드는 '행'이 아니라 '정상 종료로 위장된 무작업'이다 (양 공급자 공통).** 설계 스냅샷 7장의 "미명시 시 프롬프트 대기 행 발생 확인됨" 전제는 현재 버전(Claude Code 2.1.31 `-p`, Codex 0.129.0 `exec`)에서 재현되지 않았다. 둘 다 exit 0으로 끝나되 태스크가 수행되지 않는다. "spawn 시 권한 모드 명시" 불변식은 유지하되, 위반 감지를 타임아웃이 아니라 **봉투 검증(산출물 존재 + 상태 파일)** 에 두는 것이 맞다. Claude는 결과 JSON의 `permission_denials` 배열이 어댑터가 기계 판독할 수 있는 추가 신호다.
2. **`cancel()`은 pid kill로는 불충분 — 프로세스 트리 전체 정리가 필요하다.** 두 공급자 모두 SIGTERM에 메인 프로세스는 10초 내 종료했지만, 에이전트가 실행 중이던 셸 자식(`sleep 300`)이 고아로 남았다. *[MVP-0 구현 중 추가 실측: spawn 시 `setsid` + spawn 그룹 killpg만으로도 부족하다. Claude Code의 도구 셸은 별도 프로세스 그룹으로 분리되어(S4 로그의 pgid 열 참조) 자손 pgid를 수집해 정리해야 한다. `orc/adapters/base.py`의 `kill_tree` 참조.]*
3. **Claude resume은 cwd 종속이다.** 세션이 `~/.claude/projects/<cwd 인코딩>/`에 저장되므로, resume은 원래 Run과 같은 디렉터리에서 spawn해야 한다. 데몬의 "spawn 전 브랜치 checkout 보장" 불변식에 **작업 디렉터리 보장**도 함께 묶어야 한다. Codex는 명시적 UUID resume이면 cwd 무관.
4. **세션 ID 선기록 전제는 성립하되 공급자별 방식이 다르다.** Claude는 `--session-id <uuid>`로 데몬 발급 UUID를 주입 가능(실증). Codex는 자체 발급 `thread_id`를 `--json` 스트림의 첫 이벤트(`thread.started`)에서 즉시 회수 가능. 단 Claude는 spawn 직후(세션 파일 저장 전, 관측상 ~1초) kill되면 해당 세션이 존재하지 않아 resume이 실패한다 — INTERRUPTED 복구 경로에서 "세션 없음 → 새 Run" 분기가 필수.
5. **Codex spawn 시 stdin을 `/dev/null`로 막아야 한다.** stdin이 파이프면 `codex exec`가 추가 입력을 읽으려 한다(관측: stderr "Reading additional input from stdin..."). 데몬 spawn 계약에 포함할 것.
6. **usage capability는 비대칭이다.** Codex는 세션 rollout 파일에서 `used_percent`/`resets_at`/7일 윈도를 매 턴 판독 가능(비공식 포맷). Claude는 headless 조회 수단이 없다. 게이트 기준의 "usage 조회 불가 → 선택 기능으로 낮추고 보수적 예산 정책" 경로가 Claude에 적용된다.
7. **권한 기본값이 로컬 설정 파일에 오염될 수 있다.** 이 머신의 `~/.claude/settings.json`(`defaultMode: bypassPermissions`)이 S5 1차 결과를 뒤집었다. 어댑터가 재현 가능한 동작을 원하면 권한 모드뿐 아니라 설정 소스도 통제해야 한다(예: `--setting-sources` 고정 여부 검토).
8. **과금 정책 유동성(비기술 리스크).** `claude -p`를 구독 한도에서 분리해 별도 크레딧으로 과금하려는 변경이 공지 후 일시 중단된 상태다(S7 A4). 이 프로젝트의 비용 전제("구독 기반 CLI로 API 비용 절감")가 Anthropic 쪽 정책 결정 하나로 바뀔 수 있다.

## 게이트 판정 (참고 의견)

- 두 공급자 모두 핵심 요건(무인 실행 + 상태 파일 규율 + resume + kill 후 재개)을 충족한다 → **현재 아키텍처로 진행 가능** (게이트 1행).
- Claude는 usage 조회 불가 → usage capability를 선택 기능으로 두는 게이트 2행이 그대로 적용된다.
- policy_sustainability는 양쪽 모두 사용자 판정 대기. S7 요약의 유동 리스크(A4, O1/O4)를 감안할 것.

## 초기 Capability 매트릭스 초안 (판정표 → 어댑터 선언)

| capability | Claude Code | Codex CLI | Antigravity (agy) |
|---|---|---|---|
| resume | true (제약: 동일 cwd) | true | true (명시 ID, cwd 무관) |
| usage | false | true (제약: 비공식 rollout 파일 파싱) | true (비공식 cloudcode-pa API) |
| health_check | 미검증(스파이크 범위 외) | 미검증 (`codex login status`는 존재 확인) | 미검증 |

---

## 추가 판정 — Antigravity CLI (`agy`), gemini provider (2026-07-14)

> 사용자가 구글 공식 안내대로 설치한 것은 표준 `@google/gemini-cli`(Node)가 아니라
> **Antigravity CLI** — 구글 에이전트 IDE의 CLI 팔, 실 바이너리 `~/.local/bin/agy`
> (173MB Go). 멀티모델 게이트웨이(Gemini 3.5 Flash·3.1 Pro + Claude·GPT-OSS까지).
> 스파이크는 실 계정 대화 소비로 라이브 수행(별도 `spike/logs` 없음, 이 절이 근거).

- **S1 무인 실행: SUPPORTED.** `agy -p "<prompt>" --model="<displayName>"
  --dangerously-skip-permissions --add-dir <ws>` → 평문 stdout, exit 0.
- **워크스페이스 = `--add-dir` 필수 (claude/codex와 다른 점).** cwd만으론 파일 쓰기
  안 됨 — 없으면 에이전트가 "만들었다"고 **환각**까지 한다(관측). `--add-dir <ws>`
  주면 cwd에 정상 생성. 어댑터가 workspace를 이 플래그로 넘긴다.
- **S2 상태 파일: SUPPORTED.** 절대경로 status.json 지시 → 유효 JSON `TASK_DONE`
  산출. 봉투 계약 동형.
- **S3 resume: SUPPORTED (claude보다 우수).** `--conversation <ID>`로 명시 ID 재개,
  **cwd 무관**하게 문맥 회수 확인(ZEBRA42). 단 **claude식 ID 주입은 불가** —
  `--conversation`에 새 UUID를 줘도 무시하고 임의 ID로 생성.
- **세션 ID 회수 = 전용 로그 파싱 (codex의 stdout 스캔에 대응, 파일만 다름).**
  `--log-file <run_dir>/agy.log`로 spawn별 격리 → 로그의
  `Created conversation <UUID>` 한 줄을 파싱(결정적, 전역 대화 디렉터리 경합 회피).
  실행 중 워처로 선기록(크래시 복구 대비).
- **usage/models: 비공식 cloudcode-pa API.** `loadCodeAssist`로 project id 동적
  획득 → `fetchAvailableModels`가 모델별 `quotaInfo.remainingFraction`·displayName
  반환. 쿼터는 두 버킷(Gemini 공용 / Claude·GPT-OSS). 토큰:
  `~/.gemini/antigravity-cli/antigravity-oauth-token`의 `.token.access_token`.
- **알려진 제약**: `--model` 값은 API 키가 아니라 **표시명**("Gemini 3.5 Flash (Low)").
  프리셋 id에 표시명을 담는다. 게이트웨이라 Claude/GPT-OSS도 뽑히지만 gemini
  provider 프리셋은 Gemini 계열만 등록(교차 노출 혼란 회피).
