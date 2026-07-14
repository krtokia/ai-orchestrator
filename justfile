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

# 상주 프로세스 소프트 스톱 (현재 Run/틱 완료 후 종료 대기)
down:
    @pkill -TERM -f "^python3 -m orc" || echo "떠 있는 orc 프로세스 없음"
    @for i in $(seq 1 30); do pgrep -f "^python3 -m orc" > /dev/null || break; sleep 1; done
    @pgrep -af "^python3 -m orc" && echo "아직 종료 중 — just status로 확인" || echo "전부 종료됨"

# 재시작 (코드 반영은 이걸로)
restart: down up

# 프로세스·큐 상태
status:
    @pgrep -af "^python3 -m orc" || echo "상주 프로세스 없음"
    @python3 -m orc task list 2> /dev/null | python3 -c "import json,sys; ts=json.load(sys.stdin); print(*(f\"#{t['id']} {t['state']}\" + (f\"({t['block_reason']})\" if t['block_reason'] else '') + ' ' + t['prompt'][:40] for t in ts if t['state'] not in ('DONE','CANCELLED')), sep='\n')" || true

# 데몬+어댑터 로그 따라가기
logs:
    tail -n 20 -F var/daemon.log var/telegram.log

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
