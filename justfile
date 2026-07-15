# orc 운영 명령 모음 — `just` 또는 `just --list`로 목록 확인

# 기본: 명령 목록
default:
    @just --list --unsorted

# 데몬+텔레그램 어댑터 상주 시작 (detached, 로그: var/*.log)
up:
    @mkdir -p var
    @pgrep -f "^python3 -m orc daemon" > /dev/null && echo "데몬 이미 실행 중" || \
        (setsid nohup python3 -m orc daemon --poll 2 >> var/daemon.log 2>&1 < /dev/null & echo "데몬 시작")
    @pgrep -f "^python3 -m orc telegram" > /dev/null && echo "어댑터 이미 실행 중" || \
        (setsid nohup python3 -m orc telegram >> var/telegram.log 2>&1 < /dev/null & echo "어댑터 시작")

# 상주 프로세스 소프트 스톱 → 그레이스(현재 Run/틱 완료 대기) 후 안 죽으면 SIGKILL.
# 반드시 "사라짐"을 보장해야 restart의 up이 스킵 없이 새로 뜬다 (레이스 방지).
# SIGKILL로 끊긴 Run은 다음 시작 시 복구(INTERRUPTED→READY→세션 resume)가 이어받는다.
down grace="120":
    @pkill -TERM -f "^python3 -m orc" || echo "떠 있는 orc 프로세스 없음"
    @for i in $(seq 1 {{grace}}); do pgrep -f "^python3 -m orc" > /dev/null || break; sleep 1; done
    @pgrep -f "^python3 -m orc" > /dev/null && { echo "그레이스({{grace}}s) 초과 — SIGKILL로 강제 종료"; pkill -KILL -f "^python3 -m orc"; for i in $(seq 1 5); do pgrep -f "^python3 -m orc" > /dev/null || break; sleep 1; done; } || true
    @pgrep -af "^python3 -m orc" && echo "⚠️ 아직 남음 — just status로 확인" || echo "전부 종료됨"

# 재시작 (코드 반영은 이걸로)
restart: down up

# 프로세스·큐 상태
status:
    @pgrep -af "^python3 -m orc" || echo "상주 프로세스 없음"
    @python3 -m orc task list 2> /dev/null | python3 -c "import json,sys; ts=json.load(sys.stdin); print(*(f\"#{t['id']} {t['state']}\" + (f\"({t['block_reason']})\" if t['block_reason'] else '') + ' ' + t['prompt'][:40] for t in ts if t['state'] not in ('DONE','CANCELLED')), sep='\n')" || true

# 데몬+어댑터 로그 따라가기
logs:
    tail -n 20 -F var/daemon.log var/telegram.log

# 운영 데이터 전체 초기화 (DB·Run 로그 삭제 — Task 전부 사라짐!). 사용: just reset yes
reset confirm="":
    @[ "{{confirm}}" = "yes" ] || { echo "정말 지우려면: just reset yes  (Task·Run 기록·로그 전부 삭제)"; exit 1; }
    @just down > /dev/null
    rm -rf var
    @echo "var/ 삭제됨 — 다음 just up 때 빈 DB로 재생성된다"

# 데몬만 포그라운드로 (손테스트용)
daemon:
    python3 -m orc daemon --poll 2

# 어댑터만 포그라운드로 (손테스트용)
telegram:
    python3 -m orc telegram

# 플랜 투입: just plan <워크스페이스경로> "목표+컨텍스트"
plan ws goal:
    python3 -m orc plan "{{goal}}" --workspace "{{ws}}"

# Task 투입: just add <워크스페이스경로> "프롬프트"
add ws prompt:
    python3 -m orc task add "{{prompt}}" --workspace "{{ws}}"

# 사용 가능 전체 모델 조회 (공급자 API) vs orc.json 등록 프리셋 — 프리셋 등록 참고용
models:
    python3 -m orc models
