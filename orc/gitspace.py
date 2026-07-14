"""브랜치와 주차 규칙 (설계 v0.5 §4).

전부 결정적 git 명령이다. 데몬(여기서는 tasks 층)이 직접 수행하고 검증하며,
에이전트 프롬프트에 브랜치 지시를 넣지 않는다 (P-001).
"""

import os
import subprocess
from pathlib import Path

# 미완 병합류 상태 마커 — 존재하면 데몬은 판단하지 않고 격리한다 (P-001)
UNFINISHED_MARKERS = ["MERGE_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD",
                      "rebase-merge", "rebase-apply", "BISECT_LOG"]


class GitError(Exception):
    pass


def _git(ws: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(ws), *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise GitError(f"git {' '.join(args)} 실패: {p.stderr.strip()}")
    return p.stdout.strip()


def _git_ok(ws: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(ws), *args],
                          capture_output=True).returncode == 0


def is_git_repo(ws: Path) -> bool:
    return _git_ok(ws, "rev-parse", "--git-dir")


def branch_name(task_id: int) -> str:
    return f"orc/task-{task_id:03d}"


def current_branch(ws: Path) -> str:
    return _git(ws, "rev-parse", "--abbrev-ref", "HEAD")


def ensure_task_branch(ws: Path, task_id: int, base_branch: str) -> str:
    """spawn 전 보장: 깨끗한 트리에서 전용 브랜치 checkout. 없으면 base에서 생성."""
    dirty = _git(ws, "status", "--porcelain")
    if dirty:
        raise GitError(
            "작업 트리가 깨끗하지 않다 — 주차되지 않은 외부 변경이 있다. "
            f"수동으로 커밋/스태시 후 재시도:\n{dirty}")
    branch = branch_name(task_id)
    if _git_ok(ws, "rev-parse", "--verify", f"refs/heads/{branch}"):
        _git(ws, "checkout", branch)
    else:
        if not _git_ok(ws, "rev-parse", "--verify", f"refs/heads/{base_branch}"):
            raise GitError(f"base 브랜치 '{base_branch}' 없음")
        _git(ws, "checkout", "-b", branch, base_branch)
    return branch


def git_dir(ws: Path) -> Path:
    out = Path(_git(ws, "rev-parse", "--git-dir"))
    return out if out.is_absolute() else (ws / out)


def unfinished_state(ws: Path) -> str | None:
    """미완 merge/rebase 등 상태 마커. 파일 존재 검사라 결정적."""
    gd = git_dir(ws)
    for marker in UNFINISHED_MARKERS:
        if (gd / marker).exists():
            return marker
    return None


def stale_index_lock(ws: Path) -> Path | None:
    lock = git_dir(ws) / "index.lock"
    return lock if lock.exists() else None


def git_process_in(ws: Path) -> bool:
    """workspace를 cwd로 갖는 git 프로세스가 있는가 (/proc 관측)."""
    root = str(Path(ws).resolve())
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                argv0 = f.read().split(b"\0", 1)[0].decode(errors="replace")
            if os.path.basename(argv0) != "git":
                continue
            cwd = os.readlink(f"/proc/{entry}/cwd")
        except OSError:
            continue
        if cwd == root or cwd.startswith(root + "/"):
            return True
    return False


def restore_clean(ws: Path, branch: str) -> list[str]:
    """읽기 전용 계약 위반 복구: 지정 브랜치의 클린 상태로 되돌린다.

    리뷰어 직전 상태는 주차 불변식으로 '해당 브랜치 + 클린 트리'가 보장되므로,
    이 복구는 판단이 아니라 결정적 원복이다 (리뷰어가 쓴 것은 정의상 폐기물).
    """
    events = []
    if current_branch(ws) != branch:
        _git(ws, "checkout", "-f", branch)
        events.append(f"HEAD 복귀: {branch}")
    if _git(ws, "status", "--porcelain"):
        _git(ws, "checkout", "--", ".")
        _git(ws, "clean", "-fd")
        events.append("변경/신규 파일 원복 (checkout+clean)")
    return events


def init_workspace(ws: Path) -> str:
    """새 워크스페이스 부트스트랩: mkdir + git init(-b main) + 최초 빈 커밋."""
    ws.mkdir(parents=True, exist_ok=True)
    if is_git_repo(ws):
        return current_branch(ws)
    p = subprocess.run(["git", "init", "-b", "main", str(ws)],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise GitError(f"git init 실패: {p.stderr.strip()}")
    _git(ws, "commit", "--allow-empty", "-m", "init (orc workspace)")
    return "main"


def branch_has_changes(ws: Path, task_id: int, base_branch: str) -> bool:
    """task 브랜치에 base 대비 새 커밋이 있는가 (§18 — 무변경이면 리뷰 생략)."""
    branch = branch_name(task_id)
    if not _git_ok(ws, "rev-parse", "--verify", f"refs/heads/{branch}"):
        return False
    if not _git_ok(ws, "rev-parse", "--verify", f"refs/heads/{base_branch}"):
        return True  # base를 못 찾으면 판단 불가 — 리뷰를 태우는 쪽이 안전
    return not _git_ok(ws, "merge-base", "--is-ancestor", branch, base_branch)


def merge_task_branch(ws: Path, task_id: int, base_branch: str) -> dict:
    """complete 승인 시 task 브랜치를 base로 클린 머지.

    충돌이면 abort로 원상복구 후 GitError — merge를 잇는 건 판단의 영역이라
    사람 몫이다 (P-001). 이미 머지됐거나 브랜치가 없으면 아무것도 하지 않는다.
    """
    branch = branch_name(task_id)
    if not _git_ok(ws, "rev-parse", "--verify", f"refs/heads/{branch}"):
        return {"merged": False, "reason": "NO_BRANCH"}
    if not _git_ok(ws, "rev-parse", "--verify", f"refs/heads/{base_branch}"):
        raise GitError(f"base 브랜치 '{base_branch}' 없음")
    if _git_ok(ws, "merge-base", "--is-ancestor", branch, base_branch):
        return {"merged": False, "reason": "ALREADY_MERGED", "base": base_branch}
    marker = unfinished_state(ws)
    if marker:
        raise GitError(f"미완 병합 상태({marker}) — 수습 후 다시 complete")
    dirty = _git(ws, "status", "--porcelain")
    if dirty:
        raise GitError(f"작업 트리가 깨끗하지 않다 — 수습 후 다시 complete:\n{dirty}")
    _git(ws, "checkout", base_branch)
    try:
        _git(ws, "merge", "--no-ff", "-m",
             f"[orc-merge] task-{task_id:03d} -> {base_branch}", branch)
    except GitError as e:
        _git_ok(ws, "merge", "--abort")
        raise GitError(f"머지 충돌 — 수동으로 머지한 뒤 다시 complete하라. {e}")
    return {"merged": True, "sha": _git(ws, "rev-parse", "--short", "HEAD"),
            "base": base_branch, "branch": branch}


def park(ws: Path, task_id: int, run_id: int, reason: str) -> dict:
    """주차 커밋: add -A → (변경 있으면) commit → porcelain 빈 값 검증."""
    _git(ws, "add", "-A")
    committed = False
    sha = None
    if _git(ws, "status", "--porcelain"):
        msg = (f"[orc-park] task-{task_id:03d} run-{run_id:03d}\n"
               f"block_reason: {reason}")
        _git(ws, "commit", "-m", msg)
        committed = True
        sha = _git(ws, "rev-parse", "--short", "HEAD")
    leftover = _git(ws, "status", "--porcelain")
    if leftover:
        raise GitError(f"주차 후에도 트리가 깨끗하지 않다:\n{leftover}")
    return {"committed": committed, "sha": sha, "branch": current_branch(ws)}
