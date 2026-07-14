"""Claude Code 어댑터.

Phase 0 근거 (spike-verdict.md):
- headless: `claude -p --output-format json --permission-mode bypassPermissions`
- 세션 ID는 데몬이 발급해 `--session-id`로 주입 (선기록 전제)
- resume은 원래 Run과 동일 cwd에서만 가능
"""

from pathlib import Path

from ..envelope import Envelope, parse_status_file
from .base import AgentAdapter, TaskContext

PERMISSION_FLAGS = {
    "bypass": ["--permission-mode", "bypassPermissions"],
}


class ClaudeCodeAdapter(AgentAdapter):
    def capabilities(self) -> dict:
        return {"resume": True, "usage": False, "health_check": False}

    def _base_cmd(self, ctx: TaskContext) -> list[str]:
        cmd = [self.cfg.get("bin", "claude"), "-p", "--output-format", "json"]
        cmd += PERMISSION_FLAGS[ctx.permission_mode]  # 미명시 spawn 금지: KeyError로 즉사
        if ctx.model:  # 프리셋 해석은 호출부(execute_run 등) — 어댑터는 값만 (§19)
            cmd += ["--model", ctx.model]
        return cmd

    def run(self, ctx: TaskContext) -> Envelope:
        cmd = self._base_cmd(ctx) + ["--session-id", ctx.session_id, ctx.prompt]
        process_status, exit_code = self._spawn_collect(cmd, ctx)
        claim, payload = parse_status_file(ctx.status_path)
        return Envelope(
            run_id=ctx.run_id, process_status=process_status, exit_code=exit_code,
            session_id=ctx.session_id, log_ref=str(ctx.run_dir),
            agent_claim=claim, claim_payload=payload,
        )

    def resume(self, ctx: TaskContext, session_id: str, prompt: str,
               suffix: str = "-resume") -> Envelope:
        cmd = self._base_cmd(ctx) + ["--resume", session_id, prompt]
        process_status, exit_code = self._spawn_collect(cmd, ctx, suffix=suffix)
        claim, payload = parse_status_file(ctx.status_path)
        return Envelope(
            run_id=ctx.run_id, process_status=process_status, exit_code=exit_code,
            session_id=session_id, log_ref=str(ctx.run_dir),
            agent_claim=claim, claim_payload=payload,
        )
