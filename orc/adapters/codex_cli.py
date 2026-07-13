"""Codex CLI 어댑터.

Phase 0 근거 (spike-verdict.md):
- headless: `codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox`
- 세션 ID는 stdout JSONL의 thread.started 이벤트에서 회수
- resume은 명시적 UUID면 cwd 무관. bypass 플래그는 resume 호출에도 매번 재지정
"""

import json
from pathlib import Path

from ..envelope import Envelope, parse_status_file
from .base import AgentAdapter, TaskContext

PERMISSION_FLAGS = {
    "bypass": ["--dangerously-bypass-approvals-and-sandbox"],
}


class CodexCliAdapter(AgentAdapter):
    def capabilities(self) -> dict:
        return {"resume": True, "usage": True, "health_check": False}

    def _base_cmd(self, ctx: TaskContext) -> list[str]:
        cmd = [self.cfg.get("bin", "codex"), "exec", "--json", "--skip-git-repo-check"]
        cmd += PERMISSION_FLAGS[ctx.permission_mode]
        if self.cfg.get("model"):
            cmd += ["--model", self.cfg["model"]]
        return cmd

    def run(self, ctx: TaskContext) -> Envelope:
        cmd = self._base_cmd(ctx) + [ctx.prompt]
        process_status, exit_code = self._spawn_collect(cmd, ctx)
        session_id = _extract_thread_id(ctx.run_dir / "stdout.log")
        claim, payload = parse_status_file(ctx.status_path)
        return Envelope(
            run_id=ctx.run_id, process_status=process_status, exit_code=exit_code,
            session_id=session_id, log_ref=str(ctx.run_dir),
            agent_claim=claim, claim_payload=payload,
        )

    def resume(self, ctx: TaskContext, session_id: str, prompt: str,
               suffix: str = "-resume") -> Envelope:
        # 공통 플래그는 exec 뒤, resume 서브커맨드 앞 (스파이크 s3/s4 실증 형태)
        cmd = self._base_cmd(ctx) + ["resume", session_id, prompt]
        process_status, exit_code = self._spawn_collect(cmd, ctx, suffix=suffix)
        claim, payload = parse_status_file(ctx.status_path)
        return Envelope(
            run_id=ctx.run_id, process_status=process_status, exit_code=exit_code,
            session_id=session_id, log_ref=str(ctx.run_dir),
            agent_claim=claim, claim_payload=payload,
        )


def _extract_thread_id(stdout_log: Path) -> str | None:
    """thread.started 이벤트에서 세션 ID 회수.

    TODO(선기록): 데몬화 시 실행 중 스트림을 tail해 시작 직후 DB에 기록해야
    크래시 복구 시나리오에서 세션을 잃지 않는다. MVP-0은 종료 후 회수.
    """
    try:
        with open(stdout_log) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") == "thread.started":
                    return ev.get("thread_id")
    except OSError:
        return None
    return None
