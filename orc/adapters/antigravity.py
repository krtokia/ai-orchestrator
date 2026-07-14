"""Antigravity CLI 어댑터 (gemini provider) — 실 바이너리 `agy`.

Phase 0 스파이크 근거 (spike-verdict.md, 2026-07-14):
- headless: `agy -p "<prompt>" --model="<표시명>" --dangerously-skip-permissions
  --add-dir <workspace> --log-file <run_dir>/agy.log --print-timeout <t>s`
- 워크스페이스는 `--add-dir`로 명시해야 쓰기 가능 (cwd만으론 환각) — claude/codex와 다른 점
- resume은 `--conversation <ID>` (cwd 무관). claude식 ID 주입은 불가 —
  세션 ID는 실행 후 회수한다: 전용 로그의 `Created conversation <UUID>`를 파싱
  (codex의 stdout thread.started 스캔에 대응하는 파일 버전, §3 선기록 불변식)
- `--model` 값은 API 키가 아니라 표시명 ("Gemini 3.5 Flash (Low)")
"""

import re
from pathlib import Path

from ..envelope import Envelope, parse_status_file
from .base import AgentAdapter, TaskContext

PERMISSION_FLAGS = {
    "bypass": ["--dangerously-skip-permissions"],
}

# 로그의 세션 선기록 앵커 — `server.go:861] Created conversation <uuid>`
CONV_RE = re.compile(r"Created conversation ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}"
                     r"-[0-9a-f]{4}-[0-9a-f]{12})")


class AntigravityAdapter(AgentAdapter):
    def capabilities(self) -> dict:
        return {"resume": True, "usage": True, "health_check": False}

    def _log_path(self, ctx: TaskContext, suffix: str) -> Path:
        return ctx.run_dir / f"agy{suffix}.log"

    def _flags(self, ctx: TaskContext, log_path: Path) -> list[str]:
        """`-p`와 프롬프트를 뺀 나머지 플래그. `agy -p`는 프롬프트를 값으로 받으므로
        (boolean 아님) 프롬프트는 반드시 `-p` 바로 뒤에 온다 — 이 목록은 그 뒤에 붙는다."""
        cmd = ["--add-dir", str(ctx.workspace),
               "--log-file", str(log_path),
               "--print-timeout", f"{ctx.timeout_s}s"]
        cmd += PERMISSION_FLAGS[ctx.permission_mode]  # 미명시 spawn 금지: KeyError로 즉사
        if ctx.model:  # 프리셋 해석은 호출부 — 어댑터는 표시명 값만 (§19)
            cmd += ["--model", ctx.model]
        return cmd

    def run(self, ctx: TaskContext) -> Envelope:
        log_path = self._log_path(ctx, "")
        log_path.unlink(missing_ok=True)  # 이전 spawn의 conversation 줄 오염 방지
        bin_ = self.cfg.get("bin", "agy")
        cmd = [bin_, "-p", ctx.prompt] + self._flags(ctx, log_path)
        # 세션 선기록: 실행 중 전용 로그에서 conversation id를 발견하는 즉시 콜백
        # (크래시 복구 시 세션을 잃지 않기 위한 §3 불변식 — codex와 동형)
        watcher = _ConversationWatcher(log_path, ctx.on_session)
        process_status, exit_code = self._spawn_collect(cmd, ctx,
                                                        watcher=watcher.poll)
        session_id = watcher.conv_id or _extract_conv_id(log_path)
        claim, payload = parse_status_file(ctx.status_path)
        return Envelope(
            run_id=ctx.run_id, process_status=process_status, exit_code=exit_code,
            session_id=session_id, log_ref=str(ctx.run_dir),
            agent_claim=claim, claim_payload=payload,
        )

    def resume(self, ctx: TaskContext, session_id: str, prompt: str,
               suffix: str = "-resume") -> Envelope:
        log_path = self._log_path(ctx, suffix)
        log_path.unlink(missing_ok=True)
        bin_ = self.cfg.get("bin", "agy")
        cmd = [bin_, "-p", prompt] + self._flags(ctx, log_path) \
            + ["--conversation", session_id]
        process_status, exit_code = self._spawn_collect(cmd, ctx, suffix=suffix)
        claim, payload = parse_status_file(ctx.status_path)
        return Envelope(
            run_id=ctx.run_id, process_status=process_status, exit_code=exit_code,
            session_id=session_id, log_ref=str(ctx.run_dir),
            agent_claim=claim, claim_payload=payload,
        )


class _ConversationWatcher:
    """전용 로그를 증분 tail하며 `Created conversation <uuid>`를 찾는다.
    발견 즉시 콜백 1회 (codex _ThreadIdWatcher의 로그 버전)."""

    def __init__(self, path: Path, callback):
        self.path = path
        self.callback = callback
        self.conv_id: str | None = None
        self._pos = 0
        self._buf = ""

    def poll(self) -> None:
        if self.conv_id is not None:
            return
        try:
            with open(self.path, "r", errors="replace") as f:
                f.seek(self._pos)
                chunk = f.read()
                self._pos = f.tell()
        except OSError:
            return
        if not chunk:
            return
        self._buf += chunk
        m = CONV_RE.search(self._buf)
        if m:
            self.conv_id = m.group(1)
            if self.callback:
                self.callback(self.conv_id)


def _extract_conv_id(log_path: Path) -> str | None:
    """종료 후 폴백: 워처가 못 잡은 경우 전체 로그에서 회수."""
    try:
        m = CONV_RE.search(log_path.read_text(errors="replace"))
    except OSError:
        return None
    return m.group(1) if m else None
