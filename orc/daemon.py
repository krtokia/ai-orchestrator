"""이벤트 드리븐 데몬 (MVP: DB 폴링 루프).

- 시작 시 RUNNING 잔류 복구: 기록된 PID 트리 정리 → run_state=INTERRUPTED(봉투 없이
  직접 기록, 재시도 카운트 미소모) → 세션 보존 시 다음 Run은 resume으로 (§4)
- 루프: READY 태스크를 하나씩 실행 (쓰기 슬롯 1개). IDLE/WORKING/WAITING 상태 로그
- 중복 실행 방지: var/daemon.lock flock
- SIGTERM/SIGINT: 현재 Run 완료 후 종료 (소프트 스톱)
"""

import fcntl
import os
import signal
import time
from datetime import datetime

from pathlib import Path

from . import gitspace, tasks
from .adapters.base import kill_tree
from .config import Config
from .db import Db


class DaemonLockError(Exception):
    pass


class Daemon:
    def __init__(self, cfg: Config, db: Db, poll_s: float = 2.0,
                 once: bool = False):
        self.cfg = cfg
        self.db = db
        self.poll_s = poll_s
        self.once = once
        self.stop_requested = False
        self._last_state_line = ""
        self._lock_file = None

    # --- 락 ---

    def acquire_lock(self) -> None:
        lock_path = self.cfg.db_path.parent / "daemon.lock"
        self._lock_file = open(lock_path, "w")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DaemonLockError(f"데몬이 이미 실행 중이다 (lock: {lock_path})")
        self._lock_file.write(str(os.getpid()))
        self._lock_file.flush()

    # --- 복구 ---

    def recover(self) -> list[str]:
        """데몬 재시작 시 RUNNING 잔류 정리. 기존 Run을 입양하지 않는다 (§4)."""
        events = []
        for run in self.db.running_runs():
            pid = run["pid"]
            if pid and _is_agent_process(pid, run["provider"]):
                kill_tree(pid)
                events.append(f"run {run['id']}: 잔류 프로세스 트리 정리 (pid {pid})")
            self.db.finish_run(run["id"], run_state="INTERRUPTED",
                               process_status="INTERRUPTED")
            events.append(f"run {run['id']}: INTERRUPTED 기록")
            # 세션 선기록 값을 Task로 이관해 resume 재개를 가능하게 한다
            if run["task_id"] and run["session_id"]:
                self.db.update_task(run["task_id"],
                                    last_session_id=run["session_id"])
        for task in self.db.list_tasks("RUNNING"):
            events.extend(self._recover_task(task))
        return events

    def _recover_task(self, task: dict) -> list[str]:
        """RUNNING 잔류 Task 복구. git workspace면 복구 주차 규칙 적용 (v0.5 확정).

        INTERRUPTED는 재시도 카운트를 소모하지 않는다 (§4).
        """
        events = []
        task_id = task["id"]
        ws = Path(task["workspace"])
        # 세션은 위에서 run 선기록 값이 이관되었을 수 있으므로 재조회
        resume = 1 if self.db.get_task(task_id)["last_session_id"] else 0

        if not gitspace.is_git_repo(ws):
            self.db.update_task(task_id, state="READY", requeued=1,
                                resume_next=resume)
            events.append(f"task {task_id}: RUNNING → READY"
                          f" (non-git, resume_next={resume}, 재시도 카운트 미소모)")
            return events

        expected = gitspace.branch_name(task_id)
        try:
            head = gitspace.current_branch(ws)
        except gitspace.GitError as e:
            head = f"<확인 불가: {e}>"
        if head != expected:
            # 자동 복구 금지 — 수습은 사용자/오퍼레이터 몫
            self.db.update_task(task_id, state="BLOCKED",
                                block_reason="WORKSPACE_VIOLATION", resume_next=0)
            events.append(f"task {task_id}: HEAD {head} ≠ {expected}"
                          f" → BLOCKED(WORKSPACE_VIOLATION), 주차 없음")
            return events

        marker = gitspace.unfinished_state(ws)
        if marker:
            # merge를 잇거나 abort하는 건 판단의 영역 (P-001) — 격리
            self.db.update_task(task_id, state="BLOCKED",
                                block_reason="PARK_FAILED", resume_next=0)
            events.append(f"task {task_id}: 미완 병합 상태({marker})"
                          f" → BLOCKED(PARK_FAILED), 수습은 사용자 몫")
            return events

        lock = gitspace.stale_index_lock(ws)
        if lock:
            if gitspace.git_process_in(ws):
                self.db.update_task(task_id, state="BLOCKED",
                                    block_reason="PARK_FAILED", resume_next=0)
                events.append(f"task {task_id}: index.lock 잔류 + git 프로세스 활성"
                              f" → BLOCKED(PARK_FAILED)")
                return events
            lock.unlink(missing_ok=True)
            events.append(f"task {task_id}: 잔류 index.lock 삭제"
                          f" (workspace의 git 프로세스 없음 확인)")

        run_id = self.db.last_run_id(task_id) or 0
        try:
            park = gitspace.park(ws, task_id, run_id, "INTERRUPTED")
            note = f"커밋 {park['sha']}" if park["committed"] else "(변경 없음)"
            events.append(f"task {task_id}: 복구 주차 {note}")
        except gitspace.GitError as e:
            self.db.update_task(task_id, state="BLOCKED",
                                block_reason="PARK_FAILED", resume_next=0)
            events.append(f"task {task_id}: 복구 주차 실패"
                          f" → BLOCKED(PARK_FAILED) — {e}")
            return events

        self.db.update_task(task_id, state="READY", requeued=1,
                            resume_next=resume)
        events.append(f"task {task_id}: RUNNING → READY"
                      f" (resume_next={resume}, 재시도 카운트 미소모)")
        return events

    # --- 루프 ---

    def install_signal_handlers(self) -> None:
        def _request_stop(signum, frame):
            self.stop_requested = True
            self._log(f"종료 요청 수신 (signal {signum}) — 현재 Run 완료 후 종료")
        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)

    def loop(self) -> None:
        self._log(f"데몬 시작 (pid {os.getpid()}, poll {self.poll_s}s"
                  f"{', once' if self.once else ''})")
        for line in self.recover():
            self._log(f"[복구] {line}")
        while not self.stop_requested:
            task = self.db.next_ready_task()
            if not task:
                if self.once:
                    self._log("READY 큐 비어 있음 — once 모드 종료")
                    break
                self._log_state()
                time.sleep(self.poll_s)
                continue
            self._run_one(task)
        self._log("데몬 종료")

    def _run_one(self, task: dict) -> None:
        task_id = task["id"]
        from .models import task_spec
        self._log(f"WORKING: task {task_id} 실행 ({task_spec(task)})")
        try:
            result = tasks.run(self.cfg, self.db, task_id)
        except tasks.TaskError as e:
            # 무인 환경에서 전제 실패(더티 트리 등)는 핫루프 방지를 위해 격리
            self.db.update_task(task_id, state="BLOCKED",
                                block_reason="PRECONDITION_FAILED")
            self._log(f"task {task_id}: BLOCKED(PRECONDITION_FAILED) — {e}")
            return
        except Exception as e:
            self.db.update_task(task_id, state="BLOCKED",
                                block_reason="EXECUTOR_ERROR")
            self._log(f"task {task_id}: BLOCKED(EXECUTOR_ERROR) — {e!r}")
            return
        t = result["task"]
        park = result.get("park") or {}
        park_note = f", park={park.get('sha') or park}" if park else ""
        self._log(f"task {task_id}: run {result['run_id']}"
                  f" {result['run_state']}/{result.get('agent_claim')}"
                  f" → {t['state']}"
                  f"{'(' + t['block_reason'] + ')' if t['block_reason'] else ''}"
                  f"{park_note}")
        if result.get("plan_children"):
            self._log(f"task {task_id}: 계획 등록 — PROPOSED"
                      f" {result['plan_children']} (승인 대기)")
        elif result.get("plan_error"):
            self._log(f"task {task_id}: plan.json 불량 — {result['plan_error']}")
        self._maybe_review(t, result["run_id"])
        self._maybe_replan(t)

    def _maybe_review(self, task: dict, run_id: int) -> None:
        """REVIEW 도달 시 읽기 전용 리뷰어 실행. 실패해도 흐름을 막지 않는다
        (REVIEW 상태와 완료 버튼은 이미 푸시됨 — 권고는 부가 정보)."""
        if task["state"] != "REVIEW" or not self.cfg.reviewer.get("enabled"):
            return
        if not gitspace.is_git_repo(Path(task["workspace"])):
            return  # diff 기반 리뷰는 git workspace 한정
        task_id = task["id"]
        base = task.get("base_branch") or self.cfg.base_branch
        if not gitspace.branch_has_changes(Path(task["workspace"]), task_id, base):
            # 인사에 코드 리뷰 태우지 않기 (§18) — 변경이 없으면 리뷰 생략
            self.db.add_review(task_id, run_id, "-", "APPROVE",
                               "변경 없음 — 리뷰 생략", [], "")
            self.db.add_notification(task_id, "REVIEW_VERDICT",
                                     {"verdict": "APPROVE",
                                      "summary": "변경 없음 — 리뷰 생략",
                                      "issues": [], "provider": "orc"})
            self._log(f"task {task_id}: 변경 없음 — 리뷰 생략")
            if self._auto_complete_on():
                self._auto_complete(task_id)
            return
        provider = (task.get("reviewer") or self.cfg.reviewer.get("provider")
                    or self.cfg.default_provider)
        self._log(f"task {task_id}: 리뷰어 실행 ({provider})")
        try:
            from .review import run_review
            r = run_review(self.cfg, self.db, task, run_id)
            self._log(f"task {task_id}: 리뷰 {r['verdict']}"
                      f" — {(r['summary'] or '')[:80]}")
            if r["verdict"] == "APPROVE" and self._auto_complete_on():
                self._auto_complete(task_id)
            elif r["verdict"] == "REJECT":
                self._maybe_rework(task_id, r)
        except Exception as e:
            # REVIEW 푸시가 버튼 없이 나갔으므로(리뷰 대기 안내), 실패해도
            # 판정 불능 알림으로 완료 버튼이 도착하게 한다
            self._log(f"task {task_id}: 리뷰 실패 — {e!r}")
            self.db.add_notification(task_id, "REVIEW_VERDICT",
                                     {"verdict": "UNKNOWN",
                                      "summary": f"리뷰 실행 실패: {e}",
                                      "issues": [], "provider": provider})

    def _maybe_rework(self, task_id: int, review: dict) -> None:
        """REJECT → 같은 Task 자동 재작업 (§16-A). 상한 도달·비활성이면 REVIEW
        유지 — 반려 푸시가 이미 사람에게 나가 있으므로 흐름은 안 막힌다."""
        if not self.cfg.reviewer.get("feedback_loop", True):
            return
        task = self.db.get_task(task_id)
        if task.get("state") != "REVIEW":
            return
        if task["review_retries"] >= tasks.REVIEW_RETRY_MAX:
            self._log(f"task {task_id}: 반려 재작업 상한 도달 — 사람 판단 대기")
            return
        t = tasks.reject_rework(self.db, task_id, review.get("summary") or "",
                                review.get("issues") or [])
        self._log(f"task {task_id}: 반려 → 자동 재작업"
                  f" ({t['review_retries']}/{tasks.REVIEW_RETRY_MAX})")

    def _maybe_replan(self, task: dict) -> None:
        """체인 Task SEMANTIC 실패 → 재계획 플랜 자동 투입 (§16-B, 계보당 1회)."""
        if not (task["state"] == "BLOCKED"
                and task["block_reason"] == "SEMANTIC_FAILURE"
                and task.get("plan_id")):
            return
        new_id = tasks.start_replan(self.cfg, self.db, task)
        if new_id:
            self._log(f"task {task['id']}: SEMANTIC 실패 → 재계획 플랜"
                      f" task {new_id} 투입")
        else:
            self._log(f"task {task['id']}: 재계획 상한 도달 — 사람 판단 대기")

    def _auto_complete_on(self) -> bool:
        """실행 중 토글(DB settings, /auto로 변경)이 있으면 그것이, 없으면 설정
        파일 기본값. 판단 시점마다 새로 읽는다 — 재시작 없이 토글 반영."""
        v = self.db.get_setting("auto_complete")
        if v is not None:
            return v == "on"
        return bool(self.cfg.reviewer.get("auto_complete"))

    def _auto_complete(self, task_id: int) -> None:
        """APPROVE 권고 + 토글 on → 사람 버튼 없이 complete(머지+체인 승격).
        실패해도 Task는 REVIEW 유지 — 완료 버튼 경로가 그대로 살아 있다."""
        try:
            done = tasks.complete(self.db, task_id, self.cfg)
            self.db.add_notification(task_id, "AUTO_COMPLETED",
                                     {"merge": done.get("merge"),
                                      "chain_next": done.get("chain_next")})
            chain = (f", 다음 계획 Task {done['chain_next']}"
                     if done.get("chain_next") else "")
            self._log(f"task {task_id}: 자동 완료 (APPROVE + auto on){chain}")
        except tasks.TaskError as e:
            self.db.add_notification(task_id, "AUTO_COMPLETE_FAILED",
                                     {"error": str(e)})
            self._log(f"task {task_id}: 자동 완료 실패 — {e}")

    def _log_state(self) -> None:
        """상태 변화 시에만 IDLE/WAITING 로그 (스팸 방지)."""
        blocked = self.db.list_tasks("BLOCKED")
        review = self.db.list_tasks("REVIEW")
        if blocked or review:
            reasons = sorted({t["block_reason"] or "?" for t in blocked})
            line = (f"WAITING: blocked {len(blocked)} {reasons}"
                    f", review 대기 {len(review)}")
        else:
            line = "IDLE"
        if line != self._last_state_line:
            self._log(line)
            self._last_state_line = line

    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", flush=True)
        self._last_state_line = ""  # 이벤트 후 상태 라인은 다시 찍는다


def _is_agent_process(pid: int, provider: str) -> bool:
    """PID 재사용 오살 방지: 살아 있고 cmdline에 공급자 흔적이 있을 때만 kill 대상."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = f.read().decode(errors="replace")
    except OSError:
        return False
    markers = (provider, "claude", "codex", "agy")  # agy = gemini(Antigravity) 바이너리
    return any(m in cmdline for m in markers)
