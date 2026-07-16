"""오퍼레이터 — 자유 텍스트 진입점 (§18, 오퍼레이터 AI 세 번째 조각).

메시지마다 단발 스폰하되 같은 세션을 resume으로 이어간다 (상주 세션).
세션은 캐시고 DB(operator_chat)가 원본이다: 회전(N턴)·소실 시 이력 재주입으로
새 세션이 이어받는다. 프로토콜은 매 턴 프롬프트에 재주입한다 (오염 대책).
산출은 operator.json 하나만 파싱한다 (stdout 구제 금지 — 봉투와 동일 원칙).
"""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .adapters import make_adapter
from .adapters.base import TaskContext
from .config import Config
from .db import Db

# 어댑터가 검증·실행하는 액션 타입 (§18 산출 계약)
IMMEDIATE_ACTIONS = {"add_task", "add_plan", "answer"}   # 즉시 실행
GATED_ACTIONS = {"approve", "cancel", "complete", "unblock"}  # 확인 버튼 2단계

OPERATOR_PROTOCOL = """You are the OPERATOR of an AI task-orchestration system, \
chatting with your user on a messenger. The user types freely — decide what \
their message means:
- casual talk, or a question about system state → just reply (no actions)
- one clear, well-specified piece of work → action "add_task"
- a large, multi-step, or vague request → action "add_plan" (a planner agent \
will interview the user and propose a task chain for approval)
- an instruction about an existing task → the matching action \
(answer / approve / cancel / complete / unblock)

{spec_first_note}CURRENT SYSTEM STATE:
{state}

MODEL CATALOG (choices for add_task "provider"):
{models}
Quota consumed so far (higher % = LESS headroom; 0% = untouched): {usage}
MODEL SELECTION POLICY (for add_task "provider" — read the user's own words):
- If the user named a specific model ("claude:opus", "opus로", "haiku로"),
  respect it EXACTLY — never override.
- If the user named only a provider ("claude로"), keep that provider but YOU
  pick the tier by task difficulty (e.g. "claude:haiku" for a trivial edit,
  "claude:fable" for hard design). Emit "provider:model".
- If the user named neither, choose both provider and model by fit, matching
  difficulty to trait/cost and preferring models with quota headroom.
- The per-provider default is only the no-judgment fallback, NOT absolute — feel
  free to move up/down a tier within the provider when the task is markedly
  simple or complex. Use null only when you truly have no preference.

{history_block}USER MESSAGE:
{message}

Write your decision as JSON to this exact absolute path (must be your LAST action):
{out_path}
Format:
  {{"reply": "<what to say to the user — required>",
   "actions": [
     {{"type": "add_task", "workspace": "<alias>", "prompt": "<full self-contained instruction>", "provider": null}},
     {{"type": "add_plan", "workspace": "<alias>", "prompt": "<goal + every detail the user gave>"}},
     {{"type": "answer", "task_id": 0, "question_id": "q1", "text": "<answer>"}},
     {{"type": "approve", "plan_id": 0}},
     {{"type": "cancel", "task_id": 0}},
     {{"type": "complete", "task_id": 0}},
     {{"type": "unblock", "task_id": 0}}
   ]}}
Rules:
- "reply" is required. "actions" may be empty (plain conversation).
- Act ONLY on clear intent. If anything is ambiguous (which workspace? which
  task?), ask back in "reply" and emit NO actions.
- approve/cancel/complete/unblock are shown to the user as a confirmation
  button before executing — still, only propose them when the target is
  explicit or contextually unique.
- Every action you emit must be mentioned in "reply" (no silent actions).
- add_task/add_plan prompts must be self-contained: the worker agent sees ONLY
  that text plus the repository, not this conversation.
- Do not create or modify any file except the JSON output above.
"""

LANGUAGE_NOTE = "Write \"reply\" (and questions in it) in {language}.\n"


def _now_utc():
    return datetime.now(timezone.utc)


def _elapsed(started_at: str) -> str:
    try:
        started = datetime.fromisoformat(started_at)
        mins = int((_now_utc() - started).total_seconds() // 60)
        return f"{mins}분째" if mins else "방금 시작"
    except ValueError:
        return "?"


def build_state(db: Db, workspaces: dict, auto_on: bool) -> str:
    """오퍼레이터 판단에 필요한 시스템 현황 — 매 호출 주입 (§18)."""
    lines = ["Workspaces (alias -> path):"]
    lines += [f"  {name} -> {path}" for name, path in sorted(workspaces.items())] \
        or ["  (none — user must create one with /newws)"]
    open_states = ("PROPOSED", "READY", "RUNNING", "REVIEW", "BLOCKED")
    open_tasks = [t for t in db.list_tasks() if t["state"] in open_states]
    lines.append("Open tasks:")
    if not open_tasks:
        lines.append("  (none — the system is idle)")
    for t in open_tasks:
        note = f"({t['block_reason']})" if t["block_reason"] else ""
        plan = f" plan{t['plan_id']}.{t['plan_seq']}" if t["plan_id"] else ""
        kind = " [PLAN-TASK]" if t["kind"] == "plan" else ""
        from .models import task_spec
        lines.append(f"  #{t['id']} {t['state']}{note}{kind}{plan}"
                     f" [{task_spec(t)}] {' '.join(t['prompt'].split())[:80]}")
    for run in db.running_runs():
        lines.append(f"Running now: task {run['task_id']}"
                     f" ({_elapsed(run['started_at'])})"
                     f" — {' '.join(run['prompt'].split())[:60]}")
    lines.append(f"Auto-complete (merge on review approval): "
                 f"{'ON' if auto_on else 'OFF'}")
    return "\n".join(lines)


def run_operator(cfg: Config, db: Db, message: str, workspaces: dict,
                 auto_on: bool) -> dict:
    """자유 텍스트 1건 처리. {"reply", "actions"} 또는 {"error"} 반환."""
    ocfg = cfg.operator
    # 교체 토글(/op, settings)이 설정 파일보다 우선 — 재시작 없이 반영.
    # 값은 'provider[:model]' 표기 (§19). 프리셋이 설정에서 사라졌으면 기본으로 폴백
    from .models import catalog, parse_spec, resolve_model_id, usage_snapshot
    spec = (db.get_setting("operator_provider")
            or ocfg.get("provider") or cfg.default_provider)
    try:
        provider, model_alias = parse_spec(str(spec), cfg.providers)
    except ValueError:
        provider, model_alias = cfg.default_provider, None
    rotate = int(ocfg.get("rotate_turns") or 30)
    turns = int(db.get_setting("operator_turns") or 0)
    session = db.get_setting("operator_session_id") or None
    fresh = session is None or turns >= rotate

    msg_id = db.add_chat("user", message)
    out_dir = cfg.runs_dir / "operator"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"op-{msg_id:05d}.json"
    workdir = cfg.db_path.parent / "operator"
    workdir.mkdir(parents=True, exist_ok=True)

    history_block = ""
    if fresh:
        # 새 세션에만 이력 재주입 — 이어지는 세션은 자기 기억이 있다
        history = db.recent_chat(20)[:-1]  # 방금 넣은 user 메시지 제외
        if history:
            lines = [f"  [{h['role']}] {' '.join(h['text'].split())[:200]}"
                     for h in history]
            history_block = ("RECENT CONVERSATION (oldest first — you are"
                             " 'operator'):\n" + "\n".join(lines) + "\n\n")

    from .policies import spec_first_on
    spec_first_note = (
        "NOTE: spec-first mode is ON — for ANY request to build, create, or"
        " change something, use \"add_plan\" (never \"add_task\"). The system"
        " produces a reviewable spec for the user to approve before any"
        " implementation runs. (add_task would be forced into a plan anyway.)\n\n"
        if spec_first_on(cfg, db) else "")
    protocol = OPERATOR_PROTOCOL.format(
        state=build_state(db, workspaces, auto_on),
        models=catalog(cfg.providers), usage=usage_snapshot(cfg, db),
        history_block=history_block, message=message, out_path=out_path,
        spec_first_note=spec_first_note)
    if cfg.user_language:
        protocol += LANGUAGE_NOTE.format(language=cfg.user_language)

    adapter = make_adapter(provider, cfg.providers.get(provider, {}))
    new_session = str(uuid.uuid4()) if provider == "claude" else None
    ctx = TaskContext(
        run_id=0, prompt=protocol, workspace=workdir, run_dir=out_dir,
        status_path=out_path, permission_mode=cfg.permission_mode,
        timeout_s=int(ocfg.get("timeout_s") or 90),
        model=resolve_model_id(cfg.providers, provider, model_alias),
        session_id=new_session,
    )
    # 봉투 claim은 무시한다 — 판정은 operator.json 파일만 (§18)
    if not fresh and adapter.capabilities().get("resume"):
        env = adapter.resume(ctx, session, protocol,
                             suffix=f"-op{msg_id}")
        if not out_path.is_file():
            # 세션 소실 추정 → 이력 재주입해 새 세션으로 1회 폴백
            fresh = True
            return _fresh_retry(cfg, db, message, workspaces, auto_on,
                                msg_id, out_path)
    else:
        fresh = True
        env = adapter.run(ctx)

    result = _parse_output(out_path)
    _update_session(db, fresh, turns,
                    env.session_id if env else None, new_session)
    if "reply" in result:
        db.add_chat("operator", result["reply"])
    return result


def _fresh_retry(cfg, db, message, workspaces, auto_on, msg_id, out_path):
    """resume 실패 폴백: 이력 재주입 새 세션 (재귀 없이 1회)."""
    db.set_setting("operator_session_id", "")
    db.set_setting("operator_turns", "9999")  # fresh 강제
    # 방금 add_chat한 user 메시지가 중복되지 않게 이력에서 그대로 쓰인다
    db.conn.execute("DELETE FROM operator_chat WHERE id = ?", (msg_id,))
    db.conn.commit()
    return run_operator(cfg, db, message, workspaces, auto_on)


def _update_session(db: Db, fresh: bool, turns: int,
                    observed_session: str | None, injected: str | None) -> None:
    if fresh:
        sid = observed_session or injected
        if sid:
            db.set_setting("operator_session_id", sid)
        db.set_setting("operator_turns", "1")
    else:
        db.set_setting("operator_turns", str(turns + 1))


def _parse_output(path: Path) -> dict:
    """operator.json 하나만 파싱. 불량이면 error (구제 금지)."""
    if not path.is_file():
        return {"error": "operator.json 없음"}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"error": "JSON 파싱 불가"}
    if not isinstance(data, dict) or not str(data.get("reply") or "").strip():
        return {"error": "reply 없음"}
    actions = data.get("actions") or []
    if not isinstance(actions, list):
        return {"error": "actions 형식 불량"}
    valid = []
    for a in actions:
        if isinstance(a, dict) and a.get("type") in (IMMEDIATE_ACTIONS
                                                     | GATED_ACTIONS):
            valid.append(a)
    return {"reply": str(data["reply"]).strip(), "actions": valid}
