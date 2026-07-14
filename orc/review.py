"""리뷰어 에이전트 — 오퍼레이터 AI의 첫 조각 (설계 §2 읽기 전용 에이전트).

REVIEW 도달 시 데몬이 호출한다. 읽기 전용 에이전트가 task 브랜치의 diff를
검토하고 승인/반려 권고를 판정 파일(review.json)로 보고하면, 아웃박스에
REVIEW_VERDICT 알림을 남긴다. **최종 승인(complete/머지)은 여전히 사람 몫**이다.

- 쓰기 슬롯 밖에서 동작 (Task 상태를 바꾸지 않는다 — 권고는 부가 정보)
- 판정도 봉투와 같은 원칙: 파일 하나만 파싱, stdout 구제 금지, 없으면 UNKNOWN
- 읽기 전용 계약 위반(트리 오염·브랜치 이탈)은 주차 불변식 기준으로 결정적 원복
- 리뷰 실패는 흐름을 막지 않는다 (REVIEW 상태·완료 버튼은 이미 푸시됨)
"""

import json
import uuid
from pathlib import Path

from . import gitspace
from .adapters import make_adapter
from .adapters.base import TaskContext
from .config import Config
from .core import LANGUAGE_NOTE
from .db import Db
from .tasks import task_prompt

VALID_VERDICTS = {"APPROVE", "REJECT"}

REVIEW_PROMPT = """You are a strict, READ-ONLY code reviewer for work done by another AI agent.

The task that was given to the implementer:
---
{task_prompt}
---

The implementation is on branch `{branch}` (currently checked out in this repository).
Base branch: `{base}`. Inspect the change with read-only commands such as:
  git diff {base}...{branch}
  git log {base}..{branch} --oneline
and by reading files.

STRICT RULES:
- You MUST NOT create, modify, or delete any file.
- You MUST NOT run the application, install packages, or execute anything that mutates state.
- Commits marked [orc-park] are made by the orchestrator, not the implementer; judge the content of the change, not commit messages.

Judge: does the change fulfill the task requirements? Are there bugs, security
issues, or serious quality problems? Minor style preferences do NOT justify rejection.
"""

REVIEW_PROTOCOL = """
--- REVIEWER PROTOCOL ---
When you finish reviewing, write a JSON file at this exact absolute path:
{review_path}
Format:
  {{"verdict": "APPROVE", "summary": "<1-3 sentences>", "issues": ["<concrete issue>", ...]}}
"verdict" must be APPROVE (safe to merge as-is) or REJECT (must be fixed first).
"issues" lists concrete problems found (empty list if none).
Writing this file must be the last thing you do.
"""


def run_review(cfg: Config, db: Db, task: dict, run_id: int | None) -> dict:
    """리뷰 1회 실행 → reviews 기록 + REVIEW_VERDICT 알림. 결과 dict 반환."""
    task_id = task["id"]
    workspace = Path(task["workspace"])
    rcfg = cfg.reviewer
    # Task별 리뷰어(계획이 명시, §14 확장) > 설정 기본값 > default_provider.
    # 값은 'provider[:model]' 표기 (§19) — 불량이면 여기서 죽고 호출부(데몬)가
    # 판정 불능 알림으로 강등한다 (리뷰 실패는 흐름을 막지 않는다)
    from .models import parse_spec, resolve_model_id, spec_str
    spec = task.get("reviewer") or rcfg.get("provider") or cfg.default_provider
    provider, model_alias = parse_spec(str(spec), cfg.providers)
    crew = spec_str(provider, model_alias)  # 기록·알림 노출용 표기
    branch = gitspace.branch_name(task_id)
    base = task.get("base_branch") or cfg.base_branch

    seq = db.count_reviews(task_id) + 1
    review_dir = cfg.runs_dir / f"review-{task_id:03d}-{seq}"
    review_dir.mkdir(parents=True, exist_ok=True)
    review_path = review_dir / "review.json"

    prompt = REVIEW_PROMPT.format(task_prompt=task_prompt(task), branch=branch,
                                  base=base)
    protocol = REVIEW_PROTOCOL.format(review_path=review_path)
    if cfg.user_language:
        protocol += LANGUAGE_NOTE.format(language=cfg.user_language) + "\n"

    adapter = make_adapter(provider, cfg.providers.get(provider, {}))
    ctx = TaskContext(
        run_id=0,  # task_runs 밖의 실행 (세션 연속성 로직과 분리)
        prompt=prompt + "\n" + protocol,
        workspace=workspace, run_dir=review_dir, status_path=review_path,
        permission_mode=cfg.permission_mode,
        timeout_s=int(rcfg.get("timeout_s") or 300),
        model=resolve_model_id(cfg.providers, provider, model_alias),
        session_id=str(uuid.uuid4()) if provider == "claude" else None,
    )
    # Envelope의 claim은 무시한다 — 리뷰 판정은 review.json만 본다
    env = adapter.run(ctx)

    verdict, summary, issues = _parse_review(review_path)
    if env.process_status != "COMPLETED" and verdict == "UNKNOWN":
        summary = summary or f"리뷰 프로세스 {env.process_status}"

    # 읽기 전용 계약 검증 — 위반 시 결정적 원복 (주차 불변식이 기준점)
    violations = gitspace.restore_clean(workspace, branch)
    if violations:
        issues = list(issues) + [f"리뷰어가 읽기 전용 계약을 위반해 원복함: {v}"
                                 for v in violations]

    db.add_review(task_id, run_id, crew, verdict, summary, issues,
                  str(review_dir))
    db.add_notification(task_id, "REVIEW_VERDICT",
                        {"verdict": verdict, "summary": summary,
                         "issues": issues, "provider": crew})
    return {"verdict": verdict, "summary": summary, "issues": issues}


def _parse_review(path: Path) -> tuple[str, str, list]:
    """판정 파일 파싱. 없거나 불량이면 UNKNOWN (stdout 구제 금지 — 봉투와 동일 원칙)."""
    if not path.is_file():
        return "UNKNOWN", "", []
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "UNKNOWN", "", []
    if not isinstance(data, dict) or data.get("verdict") not in VALID_VERDICTS:
        return "UNKNOWN", "", []
    issues = data.get("issues")
    if not isinstance(issues, list):
        issues = []
    return data["verdict"], str(data.get("summary", "")), [str(i) for i in issues]
