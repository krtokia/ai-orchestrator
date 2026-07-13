"""Task 층위: 상태 전이 엔진 (설계 v0.5 §4, §8).

전이는 전부 결정적 코드다. 로그를 읽고 추론하지 않는다.
MVP-1 단순화 (설계 대비):
- 승인 흐름 생략: 사용자가 직접 추가한 Task는 곧바로 READY (PROPOSED/APPROVED 분리는 오퍼레이터 도입 시)
- SEMANTIC 실패 시 오퍼레이터 AI 호출 대신 BLOCKED(SEMANTIC_FAILURE) — 사용자 판단 대기
- 브랜치 주차는 미구현 (git workspace 도입 시)
"""

from pathlib import Path

from . import gitspace
from .config import Config
from .core import execute_run
from .db import Db
from .envelope import NEEDS_INPUT, TASK_DONE, UNKNOWN

TRANSIENT_RETRY_MAX = 2  # 미결 항목의 N값 — MVP 상수, 추후 설정으로

CONTINUE_PROMPT = (
    "You were interrupted before finishing. Continue the task from where you "
    "left off. The original task was:\n{prompt}"
)

ANSWERS_PROMPT = (
    "The user answered your questions:\n{answers}\n"
    "Continue the task with these answers. The original task was:\n{prompt}"
)


class TaskError(Exception):
    pass


def add(db: Db, prompt: str, workspace: Path, provider: str,
        base_branch: str | None = None) -> int:
    return db.add_task(prompt, str(workspace.resolve()), provider,
                       base_branch=base_branch)


def run_next(cfg: Config, db: Db, timeout_s: int | None = None) -> dict:
    task = db.next_ready_task()
    if not task:
        raise TaskError("READY 상태의 Task가 없다")
    return run(cfg, db, task["id"], timeout_s=timeout_s)


def run(cfg: Config, db: Db, task_id: int, timeout_s: int | None = None) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise TaskError(f"Task {task_id} 없음")
    if task["state"] != "READY":
        raise TaskError(f"Task {task_id}는 READY가 아니라 {task['state']}")
    # 슬롯 점유는 원자 전이로 (READY→RUNNING, 슬롯 비어 있을 때만) — git checkout 전에
    # 점유해야 다른 실행이 브랜치를 바꿔치기하지 않는다
    if not db.claim_task(task_id):
        running = db.running_task_id()
        if running is not None:
            raise TaskError(f"쓰기 슬롯 점유 중 (Task {running} RUNNING). "
                            f"비정상 잔류면 'orc task release {running}'로 복구")
        raise TaskError(f"Task {task_id} 점유 실패 (상태 경합)")

    workspace = Path(task["workspace"])
    use_git = gitspace.is_git_repo(workspace)
    if use_git:
        # spawn 전 보장: 깨끗한 트리 + 전용 브랜치 checkout (§4 브랜치 규칙)
        base = task.get("base_branch") or cfg.base_branch
        try:
            gitspace.ensure_task_branch(workspace, task_id, base)
        except gitspace.GitError as e:
            db.update_task(task_id, state="READY")
            raise TaskError(f"브랜치 준비 실패 (Task는 READY 유지): {e}")

    try:
        result = _execute_with_continuity(cfg, db, task, workspace, timeout_s)
    except Exception:
        # 실행기 자체 오류: 슬롯을 되돌리고 원인은 위로
        db.update_task(task_id, state="READY")
        raise

    if use_git:
        _finish_with_parking(db, task_id, result, workspace)
    else:
        fields, questions = _decide_transition(db, task_id, result)
        if questions:
            db.add_questions(task_id, result["run_id"], questions)
        db.update_task(task_id, **fields)
    result["task"] = db.get_task(task_id)
    return result


def _finish_with_parking(db: Db, task_id: int, result: dict,
                         workspace: Path) -> None:
    """Run 종료 후: HEAD 검증 → 주차 → 상태 전이. 검증 실패 시 즉시 격리 (§4)."""
    expected = gitspace.branch_name(task_id)
    try:
        head = gitspace.current_branch(workspace)
    except gitspace.GitError as e:
        head = f"<확인 불가: {e}>"
    if head != expected:
        # 자동 복구 금지 — 수습은 사용자/오퍼레이터 몫
        result["park"] = {"skipped": True, "expected": expected, "head": head}
        db.update_task(task_id, state="BLOCKED",
                       block_reason="WORKSPACE_VIOLATION", resume_next=0,
                       last_session_id=result.get("session_id"))
        return

    fields, questions = _decide_transition(db, task_id, result)
    reason = fields.get("block_reason") or fields["state"]
    try:
        result["park"] = gitspace.park(workspace, task_id, result["run_id"], reason)
    except gitspace.GitError as e:
        result["park"] = {"error": str(e)}
        db.update_task(task_id, state="BLOCKED", block_reason="PARK_FAILED",
                       resume_next=0, last_session_id=result.get("session_id"))
        return
    if questions:
        db.add_questions(task_id, result["run_id"], questions)
    db.update_task(task_id, **fields)


def _execute_with_continuity(cfg: Config, db: Db, task: dict, workspace: Path,
                             timeout_s: int | None) -> dict:
    """세션 연속성 결정: 답변 전달·중단 재개는 resume, 아니면 새 Run.

    resume이 '세션 없음'으로 실패하면(비정상 종료 + claim 없음) 새 Run으로
    폴백한다 (§4 복구 규칙). 실패한 resume Run 기록은 그대로 남긴다.
    """
    task_id = task["id"]
    answers = db.answered_undelivered(task_id)
    session = task["last_session_id"]

    if answers:
        text = "\n".join(f"- {a['question_id'] or a['id']}: {a['question_text']}"
                         f" -> {a['answer']}" for a in answers)
        followup = ANSWERS_PROMPT.format(answers=text, prompt=task["prompt"])
    elif session and (task["transient_retries"] > 0 or task.get("resume_next")):
        # TIMED_OUT 재시도 또는 INTERRUPTED 복구 후: 세션을 이어간다
        followup = CONTINUE_PROMPT.format(prompt=task["prompt"])
    else:
        followup = None

    if session and followup:
        result = execute_run(cfg, db, task["provider"], followup, workspace,
                             timeout_s=timeout_s, task_id=task_id,
                             resume_session_id=session)
        session_lost = (result["run_state"] == "FAILED"
                        and result.get("agent_claim") == UNKNOWN)
        if not session_lost:
            if answers:
                db.mark_delivered([a["id"] for a in answers])
            return result
        # 세션 소실 → 새 Run에 같은 컨텍스트를 프롬프트로 이월

    prompt = followup or task["prompt"]
    result = execute_run(cfg, db, task["provider"], prompt, workspace,
                         timeout_s=timeout_s, task_id=task_id)
    if answers:
        db.mark_delivered([a["id"] for a in answers])
    return result


def _decide_transition(db: Db, task_id: int, result: dict) -> tuple[dict, list]:
    """봉투 판정 → Task 전이 필드. 순수 결정 로직 (주차와 분리하기 위해 적용은 호출부)."""
    run_state = result["run_state"]
    claim = result.get("agent_claim")
    session = result.get("session_id")
    base = {"last_session_id": session, "resume_next": 0}  # 소모된 resume 플래그 해제

    if run_state == "SUCCEEDED":
        if result.get("block_reason") == "RESULT_ENVELOPE_MISSING":
            return {**base, "state": "BLOCKED",
                    "block_reason": "RESULT_ENVELOPE_MISSING"}, []
        if claim == TASK_DONE:
            return {**base, "state": "REVIEW", "transient_retries": 0}, []
        if claim == NEEDS_INPUT:
            questions = result.get("claim_payload", {}).get("questions", [])
            return {**base, "state": "BLOCKED", "block_reason": "NEEDS_INPUT"}, questions

    if run_state == "TIMED_OUT" or (
            run_state == "FAILED"
            and (result.get("failure_reason") or "").startswith("SPAWN_ERROR")):
        retries = db.get_task(task_id)["transient_retries"] + 1
        if retries > TRANSIENT_RETRY_MAX:
            return {**base, "state": "BLOCKED",
                    "block_reason": "TRANSIENT_RETRY_EXHAUSTED",
                    "transient_retries": retries}, []
        return {**base, "state": "READY", "requeued": 1,
                "transient_retries": retries}, []

    # FAILED (SEMANTIC): 오퍼레이터 부재 → 사용자 판단 대기 (MVP 단순화)
    return {**base, "state": "BLOCKED", "block_reason": "SEMANTIC_FAILURE"}, []


def answer(db: Db, task_id: int, question_id: str, answer_text: str) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise TaskError(f"Task {task_id} 없음")
    open_qs = db.open_questions(task_id)
    # 에이전트 부여 id 우선, 없으면 interaction 행 id로 폴백 (id 미부여 질문 대비)
    matched = [q for q in open_qs if q["question_id"] == question_id
               or str(q["id"]) == question_id]
    if not matched:
        raise TaskError(f"미답변 질문 '{question_id}' 없음. 열린 질문: "
                        f"{[q['question_id'] or q['id'] for q in open_qs]}")
    db.answer_question(matched[0]["id"], answer_text)
    # 모든 질문이 답변되면 차단 해제, 복귀 Task는 신규보다 우선 (§4 큐 정책)
    if task["state"] == "BLOCKED" and not db.open_questions(task_id):
        db.update_task(task_id, state="READY", requeued=1, block_reason=None)
    return db.get_task(task_id)


def complete(db: Db, task_id: int, cfg: Config | None = None) -> dict:
    """REVIEW → DONE. git workspace면 사용자 승인 = 머지 승인으로 보고
    base로 클린 머지한다 (충돌·더티 트리는 TaskError, Task는 REVIEW 유지)."""
    task = _require_state(db, task_id, "REVIEW")
    workspace = Path(task["workspace"])
    merge = None
    if cfg is not None and gitspace.is_git_repo(workspace):
        # 같은 워크스페이스에서 RUNNING 중이면 checkout이 그 Run을 깨뜨린다
        for t in db.list_tasks("RUNNING"):
            if t["workspace"] == task["workspace"]:
                raise TaskError(f"같은 워크스페이스에서 Task {t['id']} 실행 중 — "
                                f"끝난 뒤 다시 complete")
        base = task.get("base_branch") or cfg.base_branch
        try:
            merge = gitspace.merge_task_branch(workspace, task_id, base)
        except gitspace.GitError as e:
            raise TaskError(f"머지 실패 (Task는 REVIEW 유지): {e}")
    db.update_task(task_id, state="DONE")
    result = db.get_task(task_id)
    result["merge"] = merge
    return result


def unblock(db: Db, task_id: int) -> dict:
    """BLOCKED → READY 수동 해제 (RESULT_ENVELOPE_MISSING·SEMANTIC 등 사용자 판단)."""
    _require_state(db, task_id, "BLOCKED")
    db.update_task(task_id, state="READY", requeued=1, block_reason=None)
    return db.get_task(task_id)


def release(db: Db, task_id: int) -> dict:
    """RUNNING → READY 수동 복구 (실행기 크래시 잔류용). 프로세스 정리는 별도."""
    _require_state(db, task_id, "RUNNING")
    db.update_task(task_id, state="READY", requeued=1)
    return db.get_task(task_id)


def cancel(db: Db, task_id: int) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise TaskError(f"Task {task_id} 없음")
    if task["state"] in ("DONE", "CANCELLED"):
        raise TaskError(f"이미 종결 상태: {task['state']}")
    if task["state"] == "RUNNING":
        raise TaskError("RUNNING Task는 취소 불가 (MVP: 실행 종료 후 취소)")
    db.update_task(task_id, state="CANCELLED")
    return db.get_task(task_id)


def _require_state(db: Db, task_id: int, expected: str) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise TaskError(f"Task {task_id} 없음")
    if task["state"] != expected:
        raise TaskError(f"Task {task_id}는 {expected}가 아니라 {task['state']}")
    return task
