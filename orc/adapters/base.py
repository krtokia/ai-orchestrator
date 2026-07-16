"""어댑터 공통 계약. spawn 불변식(설계 v0.5 §3)은 전부 여기서 강제한다.

- 신규 프로세스 그룹으로 spawn (setsid) / 타임아웃·취소는 프로세스 트리 전체 정리
  (spawn 그룹 killpg만으로는 부족 — Claude Code의 도구 셸은 별도 프로세스 그룹에서
   돌므로 자손 pgid까지 수집해 정리해야 한다. MVP-0 e2e 실측)
- stdin은 /dev/null
- 권한 모드는 task_ctx 필수 필드 (어댑터가 CLI 플래그로 번역)
- exit 0을 성공 신호로 쓰지 않는다 — claim은 상태 파일에서만
"""

import os
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..envelope import COMPLETED, TIMED_OUT, Envelope

KILL_GRACE_S = 10


@dataclass
class TaskContext:
    run_id: int
    prompt: str                # 상태 파일 지시가 이미 포함된 최종 프롬프트
    workspace: Path            # 대상 작업 디렉터리 (데몬이 보장; resume 시 동일해야 함)
    run_dir: Path              # runs/{run_id}/ — stdout/stderr/status.json 보존 위치
    status_path: Path
    permission_mode: str       # MVP: "bypass" 고정
    timeout_s: int
    model: str | None = None   # 실제 --model 값 (프리셋 해석 완료분, §19). None=CLI 기본
    stall_timeout_s: int = 0   # 무진행 스톨 감지: stdout/stderr 무변화 상한 (0=끔)
    session_id: str | None = None  # Claude: 데몬 발급 UUID 선기록. Codex: None(스트림 회수)
    on_spawn: Callable[[int], None] | None = None  # spawn 직후 pid 선기록 (크래시 복구용)
    on_session: Callable[[str], None] | None = None  # 실행 중 세션 ID 발견 시 선기록 (Codex)


class AgentAdapter(ABC):
    def __init__(self, provider_cfg: dict):
        self.cfg = provider_cfg

    @abstractmethod
    def capabilities(self) -> dict: ...

    @abstractmethod
    def run(self, ctx: TaskContext) -> Envelope: ...

    def resume(self, ctx: TaskContext, session_id: str, prompt: str,
               suffix: str = "-resume") -> Envelope:
        raise NotImplementedError

    def cancel(self, root_pid: int) -> None:
        kill_tree(root_pid)

    # --- 공통 spawn/수집 ---

    def _spawn_collect(self, cmd: list[str], ctx: TaskContext, suffix: str = "",
                       watcher: Callable[[], None] | None = None,
                       ) -> tuple[str, int | None]:
        """블로킹 실행. (process_status, exit_code) 반환. 원시 로그는 run_dir에 보존.

        watcher가 있으면 실행 중 주기적으로 호출한다 (세션 ID 스트림 선기록 등).
        """
        out = ctx.run_dir / f"stdout{suffix}.log"
        err = ctx.run_dir / f"stderr{suffix}.log"
        with open(out, "wb") as fo, open(err, "wb") as fe, \
                open(os.devnull, "rb") as devnull:
            proc = subprocess.Popen(
                cmd, cwd=ctx.workspace, stdin=devnull, stdout=fo, stderr=fe,
                start_new_session=True,  # setsid: PGID 단위 정리를 위한 불변식
            )
            if ctx.on_spawn:
                ctx.on_spawn(proc.pid)
            deadline = time.monotonic() + ctx.timeout_s
            # 스톨 감지 (§11): stdout/stderr 크기가 stall_timeout_s 동안 무변화면
            # 무진행 좀비로 보고 조기 kill → TIMED_OUT과 동일 경로(재시도·resume).
            # 공급자 자체 로그(keepalive 노이즈)는 신호에서 제외 — 실측: agy 좀비는
            # agy.log가 계속 자라는 동안 stdout이 동결돼 있었다.
            last_sizes = (-1, -1)
            last_change = time.monotonic()
            while True:
                try:
                    exit_code = proc.wait(timeout=1.0)
                    if watcher:
                        watcher()  # 마지막 조각까지 스캔
                    return COMPLETED, exit_code
                except subprocess.TimeoutExpired:
                    if watcher:
                        watcher()
                    now = time.monotonic()
                    if now >= deadline:
                        kill_tree(proc.pid)
                        proc.wait()
                        return TIMED_OUT, None
                    if ctx.stall_timeout_s > 0:
                        sizes = (out.stat().st_size, err.stat().st_size)
                        if sizes != last_sizes:
                            last_sizes, last_change = sizes, now
                        elif now - last_change >= ctx.stall_timeout_s:
                            kill_tree(proc.pid)
                            proc.wait()
                            fe.write(f"\n[orc] stall: no output for "
                                     f"{ctx.stall_timeout_s}s — killed"
                                     f"\n".encode())
                            return TIMED_OUT, None


def kill_tree(root_pid: int) -> None:
    """SIGTERM → 유예 → SIGKILL. 자손 전체의 프로세스 그룹을 수집해 정리한다.

    부모가 죽으면 자손이 PID 1로 입양돼 트리를 추적할 수 없으므로,
    시그널을 보내기 전에 자손 목록부터 수집한다.
    """
    pids = [root_pid] + _descendant_pids(root_pid)
    own_pgid = os.getpgrp()
    pgids = set()
    for pid in pids:
        try:
            pgid = os.getpgid(pid)
        except (ProcessLookupError, PermissionError):
            continue
        if pgid != own_pgid:  # 데몬 자신의 그룹은 절대 대상이 아님
            pgids.add(pgid)
    _signal_pgids(pgids, signal.SIGTERM)
    deadline = time.monotonic() + KILL_GRACE_S
    while time.monotonic() < deadline:
        if not any(_alive(pid) for pid in pids):
            return
        time.sleep(0.2)
    _signal_pgids(pgids, signal.SIGKILL)


def _descendant_pids(root_pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                # stat 형식: pid (comm) state ppid ... — comm의 공백/괄호 회피
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    out: list[int] = []
    stack = [root_pid]
    while stack:
        for child in children.get(stack.pop(), []):
            out.append(child)
            stack.append(child)
    return out


def _signal_pgids(pgids: set[int], sig: int) -> None:
    for pgid in pgids:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass


def _alive(pid: int) -> bool:
    # 좀비(Z)는 죽은 것으로 본다 — root는 kill_tree 반환 후에야 reap된다
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False
