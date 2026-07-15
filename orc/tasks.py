"""Task 층위: 상태 전이 엔진 (설계 v0.5 §4, §8).

전이는 전부 결정적 코드다. 로그를 읽고 추론하지 않는다.
MVP 단순화 (설계 대비):
- 사용자가 직접 추가한 Task는 곧바로 READY. PROPOSED는 플래너 산출 Task의 승인 대기
  상태로만 쓴다 (§14 — 승인 상태를 Task 상태와 분리하지 않는다)
- SEMANTIC 실패 시 오퍼레이터 AI 호출 대신 BLOCKED(SEMANTIC_FAILURE) — 사용자 판단 대기
"""

import json
from pathlib import Path

from . import gitspace
from .config import Config
from .core import PLAN_PROTOCOL, execute_run, plan_path
from .db import Db
from .envelope import NEEDS_INPUT, TASK_DONE, UNKNOWN

TRANSIENT_RETRY_MAX = 2  # 미결 항목의 N값 — MVP 상수, 추후 설정으로
PLAN_TASKS_MAX = 10      # 초과분은 잘라내지 않고 격리 — 과대 계획은 사람이 봐야 한다 (§14)
REVIEW_RETRY_MAX = 2     # 리뷰 반려 자동 재작업 상한 — 초과 시 사람 판단 (§16-A)

CONTINUE_PROMPT = (
    "You were interrupted before finishing. Continue the task from where you "
    "left off. The original task was:\n{prompt}"
)

ANSWERS_PROMPT = (
    "The user answered your questions:\n{answers}\n"
    "Continue the task with these answers. The original task was:\n{prompt}"
)

FEEDBACK_PROMPT = (
    "A code reviewer REJECTED your work with these findings:\n{issues}\n"
    "Fix these problems, then finish the task again. The original task was:\n{prompt}"
)

PLAN_FEEDBACK_PROMPT = (
    "The user reviewed your proposed plan and replied:\n{issues}\n"
    "If this is a change request: write the REVISED FULL plan (all tasks, same"
    " plan.json path) and report TASK_DONE again.\n"
    "If it is only a question: do NOT rewrite the plan — answer via NEEDS_INPUT"
    " (put your answer in the question text) and ask whether to revise or keep"
    " the plan.\nThe original planning request was:\n{prompt}"
)

REPLAN_PROMPT = """[재계획] 아래 계획이 순차 실행 중 실패했다. 실패 지점부터의 대체 계획을 세워라.

원 계획 요청:
{plan_prompt}

실패한 Task (체인 {seq}번): {failed_prompt}
실패 보고: {summary}

아직 시작되지 않은 잔여 Task (승인 시 자동 취소되고 새 계획으로 대체된다):
{remaining}

앞선 체인의 완료분은 이미 base에 머지되어 있다 — 그 위에서 이어갈 계획을 세워라.
불명확한 점은 사용자에게 질문하라."""


class TaskError(Exception):
    pass


def add(db: Db, prompt: str, workspace: Path, provider: str,
        base_branch: str | None = None, kind: str = "work",
        model: str | None = None) -> int:
    return db.add_task(prompt, str(workspace.resolve()), provider,
                       base_branch=base_branch, kind=kind, model=model)


def task_prompt(task: dict) -> str:
    """실행·리뷰에 쓰는 프롬프트: done_criteria가 있으면 병합한다 (§14)."""
    prompt = task["prompt"]
    if task.get("done_criteria"):
        prompt += ("\n\nDone criteria — the task is complete only when:\n"
                   + task["done_criteria"])
    return prompt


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
        _finish_with_parking(cfg, db, task, result, workspace)
    else:
        fields, questions = _decide_transition(cfg, db, task, result)
        _apply_transition(db, task, fields, questions, result)
    result["task"] = db.get_task(task_id)
    return result


def _apply_transition(db: Db, task: dict, fields: dict, questions: list,
                      result: dict) -> None:
    """전이 필드 적용. 플랜 Task의 DONE은 자식 등록과 한 트랜잭션 (§14)."""
    if questions:
        db.add_questions(task["id"], result["run_id"], questions)
    plan = result.pop("plan_items", None)
    if plan is not None and fields.get("state") == "DONE":
        plan_fields = {k: v for k, v in fields.items() if k != "state"}
        result["plan_children"] = db.register_plan(
            task, plan["tasks"], {"goal": plan["goal"]}, plan_fields)
    else:
        db.update_task(task["id"], **fields)


def _finish_with_parking(cfg: Config, db: Db, task: dict, result: dict,
                         workspace: Path) -> None:
    """Run 종료 후: HEAD 검증 → 주차 → 상태 전이. 검증 실패 시 즉시 격리 (§4)."""
    task_id = task["id"]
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

    fields, questions = _decide_transition(cfg, db, task, result)
    reason = fields.get("block_reason") or fields["state"]
    try:
        result["park"] = gitspace.park(workspace, task_id, result["run_id"], reason)
    except gitspace.GitError as e:
        result["park"] = {"error": str(e)}
        db.update_task(task_id, state="BLOCKED", block_reason="PARK_FAILED",
                       resume_next=0, last_session_id=result.get("session_id"))
        return
    _apply_transition(db, task, fields, questions, result)


def _execute_with_continuity(cfg: Config, db: Db, task: dict, workspace: Path,
                             timeout_s: int | None) -> dict:
    """세션 연속성 결정: 답변 전달·중단 재개는 resume, 아니면 새 Run.

    resume이 '세션 없음'으로 실패하면(비정상 종료 + claim 없음) 새 Run으로
    폴백한다 (§4 복구 규칙). 실패한 resume Run 기록은 그대로 남긴다.
    """
    task_id = task["id"]
    answers = db.answered_undelivered(task_id)
    session = task["last_session_id"]
    base_prompt = task_prompt(task)
    extra = ""
    if task.get("kind") == "plan":
        # 배분 2단 (§19): 모델 카탈로그 + 잔여 한도 스냅샷을 플래너에게 주입
        # 정책 계층 (§20): 활성 제약(policies.d/*.md)을 프로토콜에 주입
        from .models import catalog, usage_snapshot
        from .policies import planner_block
        extra = PLAN_PROTOCOL.format(plan_path=plan_path(cfg, task_id),
                                     catalog=catalog(cfg.providers),
                                     usage=usage_snapshot(cfg, db),
                                     policies=planner_block(cfg))

    if answers:
        text = "\n".join(f"- {a['question_id'] or a['id']}: {a['question_text']}"
                         f" -> {a['answer']}" for a in answers)
        followup = ANSWERS_PROMPT.format(answers=text, prompt=base_prompt)
    elif task.get("feedback"):
        # 반려 재작업(§16-A) 또는 계획 수정지시(§17-B) — 같은 세션에서 반영
        tmpl = PLAN_FEEDBACK_PROMPT if task.get("kind") == "plan" \
            else FEEDBACK_PROMPT
        followup = tmpl.format(issues=task["feedback"], prompt=base_prompt)
    elif session and (task["transient_retries"] > 0 or task.get("resume_next")):
        # TIMED_OUT 재시도 또는 INTERRUPTED 복구 후: 세션을 이어간다
        followup = CONTINUE_PROMPT.format(prompt=base_prompt)
    else:
        followup = None

    if session and followup:
        result = execute_run(cfg, db, task["provider"], followup, workspace,
                             timeout_s=timeout_s, task_id=task_id,
                             resume_session_id=session, protocol_extra=extra,
                             model=task.get("model"))
        session_lost = (result["run_state"] == "FAILED"
                        and result.get("agent_claim") == UNKNOWN)
        if not session_lost:
            if answers:
                db.mark_delivered([a["id"] for a in answers])
            return result
        # 세션 소실 → 새 Run에 같은 컨텍스트를 프롬프트로 이월

    prompt = followup or base_prompt
    result = execute_run(cfg, db, task["provider"], prompt, workspace,
                         timeout_s=timeout_s, task_id=task_id,
                         protocol_extra=extra, model=task.get("model"))
    if answers:
        db.mark_delivered([a["id"] for a in answers])
    return result


def _decide_transition(cfg: Config, db: Db, task: dict,
                       result: dict) -> tuple[dict, list]:
    """봉투 판정 → Task 전이 필드. 순수 결정 로직 (주차와 분리하기 위해 적용은 호출부)."""
    task_id = task["id"]
    run_state = result["run_state"]
    claim = result.get("agent_claim")
    session = result.get("session_id")
    # 소모된 resume 플래그·반려 피드백 해제 (피드백은 이번 Run에 이미 전달됨)
    base = {"last_session_id": session, "resume_next": 0, "feedback": None}

    if run_state == "SUCCEEDED":
        if result.get("block_reason") == "RESULT_ENVELOPE_MISSING":
            return {**base, "state": "BLOCKED",
                    "block_reason": "RESULT_ENVELOPE_MISSING"}, []
        if claim == TASK_DONE:
            if task.get("kind") == "plan":
                # 플랜 Task는 REVIEW 대신 plan.json 판정 → DONE(자식 등록) 또는 격리
                plan, err = _parse_plan(plan_path(cfg, task_id), cfg.providers)
                if plan is None:
                    # 세션은 살아 있다 — unblock 시 같은 세션에서 파일만 다시 쓰게 한다
                    result["plan_error"] = err
                    return {**base, "state": "BLOCKED",
                            "block_reason": "PLAN_MISSING", "resume_next": 1}, []
                result["plan_items"] = plan
                return {**base, "state": "DONE", "transient_retries": 0}, []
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


def _parse_plan(path: Path, providers_cfg: dict) -> tuple[dict | None, str]:
    """plan.json 하나만 파싱. 불량이면 (None, 사유) — 구제·잘라내기 금지 (§14).

    provider/reviewer는 'provider[:model]' 표기 (§19) — provider는 (이름, 별명)
    으로 분해해 저장하고, reviewer는 표기 문자열 그대로 (사용 시점 파싱)."""
    from .models import parse_spec, spec_str
    if not path.is_file():
        return None, "plan.json 없음"
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, "JSON 파싱 불가"
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return None, "형식 불량 (tasks 배열 없음)"
    items = data["tasks"]
    if not 1 <= len(items) <= PLAN_TASKS_MAX:
        return None, f"tasks {len(items)}개 (허용 1..{PLAN_TASKS_MAX})"
    parsed = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict) or not str(item.get("prompt") or "").strip():
            return None, f"tasks[{i}]에 prompt 없음"
        provider = model = reviewer = None
        if item.get("provider") is not None:
            try:
                provider, model = parse_spec(str(item["provider"]), providers_cfg)
            except ValueError as e:
                return None, f"tasks[{i}] provider — {e}"
        if item.get("reviewer") is not None:
            try:
                reviewer = spec_str(*parse_spec(str(item["reviewer"]),
                                                providers_cfg))
            except ValueError as e:
                return None, f"tasks[{i}] reviewer — {e}"
        criteria = str(item.get("done_criteria") or "").strip()
        parsed.append({"prompt": str(item["prompt"]).strip(),
                       "done_criteria": criteria or None,
                       "provider": provider, "model": model,
                       "reviewer": reviewer})
    return {"goal": str(data.get("goal", "")).strip(), "tasks": parsed}, ""


def approve_plan(db: Db, plan_task_id: int) -> dict:
    """계획 일괄 승인: 체인의 첫 PROPOSED만 READY로 (§14). 반환 = 승격된 Task."""
    plan = db.get_task(plan_task_id)
    if not plan:
        raise TaskError(f"Task {plan_task_id} 없음")
    if plan.get("kind") != "plan":
        raise TaskError(f"Task {plan_task_id}는 플랜 Task가 아니다")
    children = db.plan_children(plan_task_id)
    if not children:
        raise TaskError("등록된 계획 Task가 없다 (플랜이 아직 DONE이 아니거나 격리됨)")
    for t in children:
        if t["state"] == "CANCELLED":
            continue  # 승인 전 개별 제외 — 건너뛴다
        if t["state"] == "PROPOSED":
            # 재계획 승인 = 구체인 대체: 실패 Task(BLOCKED)와 잔여 PROPOSED 취소 (§16-B)
            if plan.get("replan_of"):
                for old in db.plan_children(plan["replan_of"]):
                    if old["state"] in ("PROPOSED", "BLOCKED"):
                        db.update_task(old["id"], state="CANCELLED",
                                       block_reason=None)
            db.update_task(t["id"], state="READY")
            return db.get_task(t["id"])
        raise TaskError(f"이미 승인된 계획 (Task {t['id']} {t['state']})")
    raise TaskError("승격할 Task 없음 (전부 취소됨)")


def reject_rework(db: Db, task_id: int, summary: str, issues: list) -> dict:
    """리뷰 REJECT → 같은 Task 자동 재작업 (§16-A). REVIEW → READY(복귀 우선),
    지적 사항은 feedback으로 다음 Run에 전달된다 (세션 보존 → resume)."""
    task = _require_state(db, task_id, "REVIEW")
    if task["review_retries"] >= REVIEW_RETRY_MAX:
        raise TaskError(f"재작업 상한({REVIEW_RETRY_MAX}회) 도달 — 사람 판단 필요")
    text = summary or ""
    if issues:
        text += "\n" + "\n".join(f"- {i}" for i in issues)
    db.update_task(task_id, state="READY", requeued=1,
                   review_retries=task["review_retries"] + 1,
                   feedback=text.strip() or "(사유 미기재 반려)")
    return db.get_task(task_id)


def revise_plan(db: Db, plan_task_id: int, feedback_text: str) -> dict:
    """계획 제안에 대한 수정지시/질문 (§17-B·C). 승인 전에만 — 플랜 Task를
    READY로 되돌려 같은 세션에서 피드백을 반영하게 한다. 횟수 제한 없음."""
    plan = db.get_task(plan_task_id)
    if not plan or plan.get("kind") != "plan":
        raise TaskError(f"Task {plan_task_id}는 플랜 Task가 아니다")
    if plan["state"] != "DONE":
        raise TaskError(f"수정할 계획 제안이 없다 (플랜 상태 {plan['state']})")
    children = db.plan_children(plan_task_id)
    if not children:
        raise TaskError("등록된 계획이 없다")
    for t in children:
        if t["state"] not in ("PROPOSED", "CANCELLED"):
            raise TaskError(f"이미 승인된 계획은 수정 불가 (Task {t['id']}"
                            f" {t['state']}) — 보완은 /add, 실행 중 실패는 재계획")
    if not feedback_text.strip():
        raise TaskError("피드백 내용이 비어 있다")
    db.update_task(plan_task_id, state="READY", requeued=1,
                   feedback=feedback_text.strip())
    return db.get_task(plan_task_id)


def start_replan(cfg: Config, db: Db, failed_task: dict) -> int | None:
    """체인 Task SEMANTIC 실패 → 재계획 플랜 Task 자동 투입 (§16-B).

    상한: 같은 계획 계보당 1회 — 재계획 체인(replan_of 있음)이 또 실패하거나
    이미 재계획이 존재하면 None (BLOCKED 유지, 사람 판단)."""
    plan_task = db.get_task(failed_task["plan_id"])
    if not plan_task or plan_task.get("replan_of"):
        return None
    if db.replan_exists(plan_task["id"]):
        return None
    remaining = [t for t in db.plan_children(plan_task["id"])
                 if (t["plan_seq"] or 0) > (failed_task["plan_seq"] or 0)
                 and t["state"] == "PROPOSED"]
    run = db.get_run(db.last_run_id(failed_task["id"]) or 0)
    summary = json.loads(run.get("claim_payload") or "{}").get("summary") \
        if run else None
    prompt = REPLAN_PROMPT.format(
        plan_prompt=plan_task["prompt"],
        seq=failed_task["plan_seq"], failed_prompt=failed_task["prompt"],
        summary=summary or "(보고 없음)",
        remaining="\n".join(f"- (#{t['id']}) {t['prompt']}" for t in remaining)
                  or "(없음)")
    new_id = db.add_task(prompt, plan_task["workspace"], plan_task["provider"],
                         created_by="ORCHESTRATOR", kind="plan",
                         base_branch=plan_task["base_branch"],
                         replan_of=plan_task["id"],
                         model=plan_task.get("model"))
    db.add_notification(new_id, "REPLAN_STARTED",
                        {"failed_task": failed_task["id"],
                         "plan_id": plan_task["id"]})
    return new_id


def _promote_next(db: Db, done_task: dict) -> dict | None:
    """체인 승격: DONE(머지 완료) 시 같은 plan_id의 다음 seq PROPOSED → READY (§14).
    CANCELLED(승인 전 제외)는 건너뛰고, 그 외 상태를 만나면 승격하지 않는다."""
    if not done_task.get("plan_id"):
        return None
    for t in db.plan_children(done_task["plan_id"]):
        if t["plan_seq"] <= (done_task["plan_seq"] or 0):
            continue
        if t["state"] == "CANCELLED":
            continue
        if t["state"] == "PROPOSED":
            db.update_task(t["id"], state="READY")
            return db.get_task(t["id"])
        return None  # 이미 승격됐거나 이탈 — 체인은 사람 판단 대기
    return None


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
    # 체인 승격은 여기서 결정적으로 — DONE = 머지 완료 이후에만 다음 Task READY (§14)
    nxt = _promote_next(db, result)
    result["chain_next"] = nxt["id"] if nxt else None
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
