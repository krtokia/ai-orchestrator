"""데몬 코어의 MVP-0 절단면: Run 하나를 spawn → 봉투 수집 → 검증 → DB 기록.

판정 규칙(설계 v0.5 §4)은 결정적이다. 로그를 읽고 추론하지 않는다.
"""

import json
import time
import uuid
from pathlib import Path

from . import gitspace
from .adapters import make_adapter
from .adapters.base import TaskContext
from .config import Config
from .db import Db
from .envelope import (COMPLETED, NEEDS_INPUT, TASK_DONE, TASK_FAILED,
                       TIMED_OUT, UNKNOWN, Envelope)

STATUS_PROTOCOL = """
--- ORCHESTRATOR PROTOCOL ---
When you finish the task above, you MUST write a status file at this exact absolute path:
{status_path}
It must be valid JSON in this form:
  {{"claim": "TASK_DONE", "summary": "<one short sentence>", "report": "<optional>"}}
"claim" must be one of:
  TASK_DONE   - the task is fully done
  TASK_FAILED - you could not complete it (optionally add "reason_code")
  NEEDS_INPUT - you need an answer from the user (add "questions": [{{"id": "q1", "text": "...", "options": ["A","B"]}}]; omit "options" for free-form)
"summary" is always a ONE-LINE meta note (e.g. "폴더 위치와 실행 방법을 안내함").
"report" (OPTIONAL): if the task is to ANSWER a question, explain, analyze, or
report information back to the user (rather than only change code), put the FULL
answer here — this exact text is delivered to the user, so write it FOR them
(markdown/plain, any length). summary stays one line; report carries the content.
Omit "report" for ordinary build tasks whose deliverable is the code change.
"options" are mutually exclusive SINGLE choices (rendered as one-tap buttons).
For multi-select, omit "options" and ask free-form, or split into one yes/no question per item.
Writing the status file must be the last thing you do.
"""

LANGUAGE_NOTE = (
    "All user-facing text you produce (NEEDS_INPUT question text and options,"
    " and the status file summary) MUST be written in {language}."
)

GIT_HYGIENE_NOTE = (
    "This workspace is git-managed and the orchestrator commits ALL files"
    " (git add -A) after your run. If you create runtime artifacts (virtualenvs,"
    " database files, caches, build output), add them to .gitignore so they are"
    " not committed."
)

PLAN_PROTOCOL = """
--- PLANNER PROTOCOL ---
You are a PLANNING agent. Your job is to interview the user and produce an
execution plan for an IMPLEMENTER to carry out later. You are NOT the executor.
You MUST NOT implement, modify any file, RUN the project's scripts, start
servers, or open network connections (reading files to understand the project
is allowed and encouraged). Running a script to "just do it" is a contract
violation — plan it as a task instead.

Action / already-exists requests: if the user's request is a simple action, or
the needed capability ALREADY EXISTS in the repo (e.g. a start.sh / an existing
tool), do NOT do it yourself and do NOT fail — produce a MINIMAL plan, often a
SINGLE task, that tells the implementer exactly what to run or do (e.g. "run
./start.sh, then report the public URL it prints"). A one-task plan is a valid,
expected outcome. The plan file is ALWAYS required; never report TASK_DONE
without writing it.

Interview policy (IMPORTANT): interview the user thoroughly via NEEDS_INPUT
before finalizing the plan. Asking many questions is GOOD — the goal is a plan
with no holes. Ask about anything ambiguous or unstated: scope, edge cases,
priorities, constraints, tech choices, what "done" means. Prefer several short
question rounds over guessing. Do NOT re-ask what the goal text below already
answers — context may have been carried over from a prior conversation.

{policies}When (and only when) the requirements are clear, write the plan as JSON to this
exact absolute path:
{plan_path}
Format:
  {{"goal": "<one-line goal summary>",
   "tasks": [{{"prompt": "<full self-contained instruction for an implementer AI>",
             "done_criteria": "<how to verify this task is complete>",
             "provider": null, "reviewer": null}}]}}
Rules:
- 1 to 10 tasks, ordered. They run strictly one after another; task N+1 starts
  only after task N is merged. Split so each task is independently mergeable.
- Each "prompt" must be self-contained: the implementer AI sees ONLY that text
  plus the repository — not this conversation. Include every decision made here.
- "provider" is the implementer agent, "reviewer" reviews its diff. Each is
  null (orchestrator default), a provider name, or "provider:model" — choose
  ONLY from this catalog:
{catalog}
- Subscription usage so far — percent already CONSUMED, so higher = less
  headroom left; 0% = fully available (assignment hint, may be stale or
  missing — if missing, assign by trait alone):
  {usage}
- Assign per task: match the task's difficulty to each model's trait and cost
  (do not spend a high-cost model on a trivial task), and prefer models with
  quota headroom — avoid ones marked (경고) or near their limit.
- Model-choice policy: if the user's goal text pinned a specific model, respect
  it exactly. If it named only a provider, keep that provider but pick the tier
  by each task's difficulty. Each provider's default is only a no-judgment
  fallback, not absolute — move up/down a tier within a provider as the task's
  simplicity or complexity warrants.
- For the reviewer, prefer a DIFFERENT provider than the implementer —
  same-vendor models share training and blind spots. If only one provider is
  available, use at least a different model; the same model only as a last
  resort (self-review misses its own mistakes).
Write the plan file BEFORE the status file. Then report TASK_DONE as instructed
by the ORCHESTRATOR PROTOCOL (summary = one-line plan overview).

If you receive USER FEEDBACK about a plan you already proposed:
- Change request → write the revised FULL plan (all tasks, same path), then TASK_DONE.
- Question only → do NOT rewrite the plan. Reply via NEEDS_INPUT: put your answer
  in the question text, then ask whether to revise the plan or keep it as proposed.
"""

REPORT_RETRY_PROMPT = (
    "You did not submit the required status file. Do not redo the task. "
    "Based on what you already did in this session, write the status file now, "
    "exactly as specified by the ORCHESTRATOR PROTOCOL, at: {status_path}"
)


def plan_path(cfg: Config, task_id: int) -> Path:
    """플랜 Task의 plan.json 경로 — Run이 아니라 Task 단위로 고정 (인터뷰 왕복
    동안 경로가 흔들리지 않아야 한다)."""
    return cfg.runs_dir / f"plan-task-{task_id:03d}.json"


def execute_run(cfg: Config, db: Db, provider: str, task_prompt: str,
                workspace: Path, timeout_s: int | None = None,
                task_id: int | None = None,
                resume_session_id: str | None = None,
                protocol_extra: str = "",
                model: str | None = None) -> dict:
    """Run 하나를 실행한다. resume_session_id가 있으면 기존 세션을 이어간다.

    model은 프리셋 별명 (§19) — 여기서 실제 --model 값으로 해석해 어댑터에
    넘긴다. None이면 provider의 default_model, 그것도 없으면 CLI 기본."""
    from .models import resolve_model_id
    model_id = resolve_model_id(cfg.providers, provider, model)
    adapter = make_adapter(provider, cfg.providers.get(provider, {}))
    caps = adapter.capabilities()

    # 세션 ID 선기록: Claude는 데몬 발급 UUID 주입, Codex는 실행 후 회수(§3 불변식)
    if resume_session_id:
        session_id = resume_session_id
    else:
        session_id = str(uuid.uuid4()) if provider == "claude" else None
    run_id = db.start_run(provider, task_prompt, str(workspace), session_id,
                          task_id=task_id)

    run_dir = cfg.runs_dir / f"run-{run_id:04d}"
    run_dir.mkdir(parents=True, exist_ok=True)
    db.set_run_dir(run_id, str(run_dir))
    status_path = run_dir / "status.json"

    protocol = STATUS_PROTOCOL.format(status_path=status_path)
    if cfg.user_language:
        protocol += LANGUAGE_NOTE.format(language=cfg.user_language) + "\n"
    if gitspace.is_git_repo(workspace):
        protocol += GIT_HYGIENE_NOTE + "\n"
    if protocol_extra:
        protocol += protocol_extra
    ctx = TaskContext(
        run_id=run_id,
        prompt=task_prompt + "\n" + protocol,
        workspace=workspace, run_dir=run_dir, status_path=status_path,
        permission_mode=cfg.permission_mode,
        timeout_s=timeout_s or cfg.timeout_s,
        stall_timeout_s=cfg.stall_timeout_s,
        model=model_id,
        session_id=session_id,
        on_spawn=lambda pid: db.record_pid(run_id, pid),
        on_session=lambda sid: db.set_run_session(run_id, sid),
    )

    started = time.monotonic()
    retry_count = 0
    try:
        if resume_session_id:
            # 초기 액션이 resume이어도 로그는 stdout.log (보고 재요청만 -resume)
            env = adapter.resume(ctx, resume_session_id, ctx.prompt, suffix="")
        else:
            env = adapter.run(ctx)
    except FileNotFoundError as e:
        # spawn 실패: 봉투 없음, 데몬이 직접 기록 (§3)
        db.finish_run(run_id, run_state="FAILED", failure_class="TRANSIENT",
                      failure_reason="SPAWN_ERROR",
                      duration_ms=int((time.monotonic() - started) * 1000))
        return {"run_id": run_id, "run_state": "FAILED",
                "failure_reason": f"SPAWN_ERROR: {e}"}

    # UNKNOWN 재요청 정책: 작업 재실행 없이 보고만 1회 재요청 (§3)
    if (env.agent_claim == UNKNOWN and env.process_status == COMPLETED
            and caps.get("resume") and env.session_id):
        retry_count = 1
        env = adapter.resume(ctx, env.session_id,
                             REPORT_RETRY_PROMPT.format(status_path=status_path))

    duration_ms = int((time.monotonic() - started) * 1000)
    verdict = _judge(env)
    payload = env.claim_payload
    # 봉투 없는 실패(UNKNOWN)면 stdout/stderr에서 실제 에러를 뽑아 summary에 넣어
    # BLOCKED 사유·푸시에 노출한다. 성공을 stdout으로 판정하는 게 아니라 이미 정한
    # 실패를 설명하는 것 — §4 stdout 구제 금지와 다른 층 (봉투 진단 백로그).
    if env.agent_claim == UNKNOWN and not (payload or {}).get("summary"):
        excerpt = _error_excerpt(run_dir)
        if excerpt:
            payload = dict(payload or {})
            payload["summary"] = excerpt
    db.finish_run(
        run_id, run_state=verdict["run_state"],
        process_status=env.process_status, exit_code=env.exit_code,
        session_id=env.session_id, agent_claim=env.agent_claim,
        claim_payload=payload,
        failure_class=verdict.get("failure_class"),
        failure_reason=verdict.get("failure_reason"),
        block_reason=verdict.get("block_reason"),
        report_retry_count=retry_count, duration_ms=duration_ms,
    )
    return {
        "run_id": run_id, "provider": provider,
        "run_state": verdict["run_state"],
        "process_status": env.process_status, "exit_code": env.exit_code,
        "agent_claim": env.agent_claim, "claim_payload": payload,
        "block_reason": verdict.get("block_reason"),
        "session_id": env.session_id, "log_ref": env.log_ref,
        "report_retry_count": retry_count, "duration_ms": duration_ms,
    }


def _error_excerpt(run_dir: Path, limit: int = 400) -> str:
    """봉투 없는 실패의 원인을 로그에서 추출한다 (실패 설명용 — 성공 판정 아님).
    codex는 stdout에 구조화된 error/turn.failed 이벤트를 뱉으니 그걸 우선 쓰고,
    없으면 stderr → stdout의 마지막 비어있지 않은 줄로 폴백한다."""
    stdout = run_dir / "stdout.log"
    stderr = run_dir / "stderr.log"
    try:
        for line in reversed(stdout.read_text(errors="replace").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") in ("error", "turn.failed"):
                msg = ev.get("message") or (ev.get("error") or {}).get("message")
                if not msg:
                    continue
                # 메시지가 중첩 JSON 문자열이면 안쪽 message까지 벗겨낸다
                try:
                    inner = json.loads(msg)
                    msg = ((inner.get("error") or {}).get("message")
                           or inner.get("message") or msg)
                except (ValueError, TypeError):
                    pass
                return " ".join(str(msg).split())[:limit]
    except OSError:
        pass
    for f in (stderr, stdout):
        try:
            lines = [ln.strip() for ln
                     in f.read_text(errors="replace").splitlines() if ln.strip()]
        except OSError:
            lines = []
        if lines:
            return " ".join(lines[-1].split())[:limit]
    return ""


def _judge(env: Envelope) -> dict:
    """봉투 → run_state. exit_code는 성공 신호가 아니라 실패 신호로만 쓴다."""
    if env.process_status == TIMED_OUT:
        return {"run_state": "TIMED_OUT"}
    if env.process_status in ("INTERRUPTED", "CANCELLED"):
        return {"run_state": env.process_status}

    # process_status == COMPLETED
    if env.agent_claim == TASK_FAILED:
        return {"run_state": "FAILED", "failure_class": "SEMANTIC",
                "failure_reason": env.claim_payload.get("reason_code")}
    if env.agent_claim == UNKNOWN:
        if env.exit_code != 0:
            # 비정상 종료 + 주장 없음 → SEMANTIC 실패 (§4 규칙표)
            return {"run_state": "FAILED", "failure_class": "SEMANTIC",
                    "failure_reason": f"EXIT_{env.exit_code}"}
        # 정상 종료 + UNKNOWN → Run은 성립, Task 층위에서 BLOCKED 처리 대상 (§3)
        return {"run_state": "SUCCEEDED", "block_reason": "RESULT_ENVELOPE_MISSING"}
    # TASK_DONE / NEEDS_INPUT → Run 성공 (Task 전이는 상위 층위 소관)
    return {"run_state": "SUCCEEDED"}
