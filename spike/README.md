# Phase 0 스파이크 — 검증 스크립트

버리는 코드다. 재현 가능성과 기록이 목적이며 본 구현에 재사용하지 않는다.
판정 결과는 `../docs/spike-verdict.md`.

## 구성

- `lib.sh` — 공통: `run_logged`(stdout/stderr/exit/소요시간을 `logs/`에 보존), sandbox 생성
- `s1.sh <claude|codex>` — 무인 단발 실행 (bypass 권한 모드 명시)
- `s2.sh <provider> [N]` — status.json 규율 N회(기본 10) 반복 + 누락률 집계
- `s3.sh <provider>` — S1 세션 resume (같은 cwd / 다른 cwd)
- `s4.sh <provider>` — 실행 중 SIGTERM, 고아 프로세스 확인, 사후 resume
- `s5.sh <provider>` — 권한 모드 미명시 실행 (120초 타임아웃)
- `s6.sh <provider>` — usage 조회 수단 탐색 (직접 관측분만)
- `run_all.sh <provider>` — S1~S6 순차 실행
- `logs/` — 원시 로그. `<시나리오>-<공급자>.{out,err,meta}` + 시나리오별 `.info`/`.txt`
- `sandbox/` — 대상 CLI가 파일을 생성한 임시 작업 디렉터리 (증거물로 보존)

## 재현

```bash
bash run_all.sh claude
bash run_all.sh codex
```

전제: WSL에 claude / codex 설치·로그인. 실행 시점 버전은 spike-verdict.md의 환경 표 참조.

## 주의 (재현 시 함정)

- `pgrep -f "sleep 300"`은 프롬프트가 명령줄에 들어간 CLI 프로세스 자체에 매칭된다.
  s4.sh는 `pgrep -ax sleep`으로 실제 sleep 바이너리만 감지한다.
- `~/.claude/settings.json`의 `defaultMode`가 S5 결과를 오염시킨다.
  클린 관측은 `--setting-sources ""` 변형(`logs/s5-claude-nosettings.*`) 참조.
- S4 최초 실행분(스폰 ~1초 후 조기 kill)은 `logs/s4-claude-earlykill.*`로 보존했다.
  세션 파일 저장 전 kill이면 resume 불가라는 부가 관측이다.
