"""Normalized Agent Result Envelope — 어댑터와 데몬 코어 사이의 내부 계약 (설계 v0.5 §3)."""

import json
from dataclasses import dataclass, field
from pathlib import Path

# process_status: 어댑터가 관측한 프로세스 사실
COMPLETED = "COMPLETED"
TIMED_OUT = "TIMED_OUT"
INTERRUPTED = "INTERRUPTED"
CANCELLED = "CANCELLED"

# agent_claim: 4값 닫힌 집합. 값을 추가하지 않는다.
TASK_DONE = "TASK_DONE"
TASK_FAILED = "TASK_FAILED"
NEEDS_INPUT = "NEEDS_INPUT"
UNKNOWN = "UNKNOWN"
VALID_CLAIMS = {TASK_DONE, TASK_FAILED, NEEDS_INPUT}


@dataclass
class Envelope:
    run_id: int
    process_status: str
    exit_code: int | None
    session_id: str | None
    log_ref: str
    agent_claim: str = UNKNOWN
    claim_payload: dict = field(default_factory=dict)


def parse_status_file(status_path: Path) -> tuple[str, dict]:
    """상태 파일 하나만 파싱한다. 없거나 파싱 불가면 UNKNOWN. stdout 구제 금지."""
    if not status_path.is_file():
        return UNKNOWN, {}
    try:
        data = json.loads(status_path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return UNKNOWN, {}
    if not isinstance(data, dict):
        return UNKNOWN, {}
    claim = data.get("claim")
    if claim not in VALID_CLAIMS:
        return UNKNOWN, {}
    if claim == TASK_DONE:
        payload = {"summary": str(data.get("summary", "")),
                   "artifacts": data.get("artifacts", [])}
        # report: 산출물이 정보(답변·분석·보고)일 때 사용자에게 전달할 전체 텍스트
        if data.get("report"):
            payload["report"] = str(data["report"])
    elif claim == TASK_FAILED:
        payload = {"summary": str(data.get("summary", ""))}
        if data.get("reason_code"):
            payload["reason_code"] = str(data["reason_code"])
    else:  # NEEDS_INPUT
        questions = data.get("questions", [])
        if not isinstance(questions, list) or not questions:
            return UNKNOWN, {}
        payload = {"questions": questions}
    return claim, payload
