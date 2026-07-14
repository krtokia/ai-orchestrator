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
        if ctx.model:  # 프리셋 해석은 호출부 — 어댑터는 값만 (§19)
            cmd += ["--model", ctx.model]
        return cmd

    def run(self, ctx: TaskContext) -> Envelope:
        cmd = self._base_cmd(ctx) + [ctx.prompt]
        # 세션 선기록: 실행 중 stdout 스트림에서 thread.started를 발견하는 즉시
        # 콜백으로 DB에 기록한다 — 크래시 복구 시 세션을 잃지 않기 위한 §3 불변식
        watcher = _ThreadIdWatcher(ctx.run_dir / "stdout.log", ctx.on_session)
        process_status, exit_code = self._spawn_collect(cmd, ctx,
                                                        watcher=watcher.poll)
        session_id = (watcher.thread_id
                      or _extract_thread_id(ctx.run_dir / "stdout.log"))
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


class _ThreadIdWatcher:
    """stdout.log를 증분 tail하며 thread.started를 찾는다. 발견 즉시 콜백 1회."""

    def __init__(self, path: Path, callback):
        self.path = path
        self.callback = callback
        self.thread_id: str | None = None
        self._pos = 0
        self._buf = b""

    def poll(self) -> None:
        if self.thread_id is not None:
            return
        try:
            with open(self.path, "rb") as f:
                f.seek(self._pos)
                chunk = f.read()
                self._pos = f.tell()
        except OSError:
            return
        if not chunk:
            return
        self._buf += chunk
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                self.thread_id = ev["thread_id"]
                if self.callback:
                    self.callback(self.thread_id)
                return


def _extract_thread_id(stdout_log: Path) -> str | None:
    """종료 후 폴백: 상태 파일 없이 죽은 Run 등 watcher가 못 잡은 경우 대비."""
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
