"""SQLite 운영 장부. 도메인: tasks / task_runs / interactions (MVP-1)."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,              -- NULL이면 ad-hoc 단발 실행 (orc run)
    provider TEXT NOT NULL,
    prompt TEXT NOT NULL,
    workspace TEXT NOT NULL,
    run_dir TEXT,
    pid INTEGER,                  -- spawn 직후 선기록 (데몬 재시작 복구용)
    session_id TEXT,              -- Run 시작 시점 선기록 (Claude), Codex는 스트림 회수 후 갱신
    process_status TEXT,
    exit_code INTEGER,
    agent_claim TEXT,
    claim_payload TEXT,           -- JSON
    run_state TEXT NOT NULL,      -- QUEUED|RUNNING|SUCCEEDED|FAILED|TIMED_OUT|INTERRUPTED|CANCELLED
    failure_class TEXT,           -- TRANSIENT|SEMANTIC (FAILED일 때)
    failure_reason TEXT,          -- SPAWN_ERROR 등 자유 확장 코드
    block_reason TEXT,            -- RESULT_ENVELOPE_MISSING 등 (데몬 판단 기록)
    report_retry_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_ms INTEGER
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt TEXT NOT NULL,
    workspace TEXT NOT NULL,
    provider TEXT NOT NULL,
    state TEXT NOT NULL,          -- PROPOSED|READY|RUNNING|REVIEW|BLOCKED|DONE|CANCELLED
    block_reason TEXT,
    base_branch TEXT,             -- NULL이면 설정 기본값 (git workspace일 때만 의미)
    requeued INTEGER NOT NULL DEFAULT 0,        -- 차단 해제 복귀 우선권 (큐 정책)
    resume_next INTEGER NOT NULL DEFAULT 0,     -- 다음 Run은 세션 resume으로 이어가기 (INTERRUPTED 복구)
    transient_retries INTEGER NOT NULL DEFAULT 0,
    last_session_id TEXT,         -- resume 연속성 (TRANSIENT 재시도·답변 후 이어가기)
    created_by TEXT NOT NULL DEFAULT 'USER',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    run_id INTEGER,
    question_id TEXT,
    question_text TEXT NOT NULL,
    options TEXT,                 -- JSON 배열 또는 NULL (자유 답변)
    answer TEXT,
    delivered INTEGER NOT NULL DEFAULT 0,       -- 답변이 후속 Run에 전달되었는가
    asked_at TEXT NOT NULL,
    answered_at TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    kind TEXT NOT NULL,           -- REVIEW | BLOCKED | REVIEW_VERDICT
    payload TEXT,                 -- JSON (kind별 형식)
    created_at TEXT NOT NULL,
    sent_at TEXT                  -- NULL = 미전송 아웃박스 (메신저 어댑터가 드레인)
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    run_id INTEGER,               -- 리뷰 대상 구현 Run
    provider TEXT NOT NULL,
    verdict TEXT NOT NULL,        -- APPROVE | REJECT | UNKNOWN
    summary TEXT,
    issues TEXT,                  -- JSON 배열
    review_dir TEXT,
    created_at TEXT NOT NULL
);
"""

MIGRATIONS = [
    # (테이블, 컬럼, ALTER 문) — 구버전 DB 호환
    ("task_runs", "task_id", "ALTER TABLE task_runs ADD COLUMN task_id INTEGER"),
    ("tasks", "base_branch", "ALTER TABLE tasks ADD COLUMN base_branch TEXT"),
    ("task_runs", "pid", "ALTER TABLE task_runs ADD COLUMN pid INTEGER"),
    ("tasks", "resume_next",
     "ALTER TABLE tasks ADD COLUMN resume_next INTEGER NOT NULL DEFAULT 0"),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Db:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        # 데몬과 메신저 어댑터가 같은 DB에 동시 접근한다 — 잠금 경합 시 대기
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.executescript(SCHEMA)
        for table, column, ddl in MIGRATIONS:
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self.conn.execute(ddl)
        self.conn.commit()

    def start_run(self, provider: str, prompt: str, workspace: str,
                  session_id: str | None, task_id: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO task_runs (task_id, provider, prompt, workspace, session_id,"
            " run_state, started_at) VALUES (?, ?, ?, ?, ?, 'RUNNING', ?)",
            (task_id, provider, prompt, workspace, session_id, _now()),
        )
        self.conn.commit()
        return cur.lastrowid

    def set_run_dir(self, run_id: int, run_dir: str) -> None:
        self.conn.execute("UPDATE task_runs SET run_dir = ? WHERE id = ?",
                          (run_dir, run_id))
        self.conn.commit()

    def record_pid(self, run_id: int, pid: int) -> None:
        self.conn.execute("UPDATE task_runs SET pid = ? WHERE id = ?",
                          (pid, run_id))
        self.conn.commit()

    def set_run_session(self, run_id: int, session_id: str) -> None:
        """실행 중 세션 ID 선기록 (Codex thread.started 스트림 회수)."""
        self.conn.execute("UPDATE task_runs SET session_id = ? WHERE id = ?",
                          (session_id, run_id))
        self.conn.commit()

    def running_runs(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM task_runs WHERE run_state = 'RUNNING' ORDER BY id")
        return [dict(r) for r in rows]

    def last_run_id(self, task_id: int) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,)).fetchone()
        return row["id"] if row else None

    def finish_run(self, run_id: int, *, run_state: str,
                   process_status: str | None = None,
                   exit_code: int | None = None,
                   session_id: str | None = None,
                   agent_claim: str | None = None,
                   claim_payload: dict | None = None,
                   failure_class: str | None = None,
                   failure_reason: str | None = None,
                   block_reason: str | None = None,
                   report_retry_count: int = 0,
                   duration_ms: int | None = None) -> None:
        self.conn.execute(
            "UPDATE task_runs SET run_state=?, process_status=?, exit_code=?,"
            " session_id=COALESCE(?, session_id), agent_claim=?, claim_payload=?,"
            " failure_class=?, failure_reason=?, block_reason=?,"
            " report_retry_count=?, ended_at=?, duration_ms=? WHERE id=?",
            (run_state, process_status, exit_code, session_id, agent_claim,
             json.dumps(claim_payload or {}, ensure_ascii=False),
             failure_class, failure_reason, block_reason,
             report_retry_count, _now(), duration_ms, run_id),
        )
        self.conn.commit()

    def get_run(self, run_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM task_runs WHERE id = ?",
                                (run_id,)).fetchone()
        return dict(row) if row else {}

    # --- tasks ---

    def add_task(self, prompt: str, workspace: str, provider: str,
                 state: str = "READY", created_by: str = "USER",
                 base_branch: str | None = None) -> int:
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO tasks (prompt, workspace, provider, state, created_by,"
            " base_branch, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (prompt, workspace, provider, state, created_by, base_branch, now, now),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_task(self, task_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?",
                                (task_id,)).fetchone()
        return dict(row) if row else {}

    def list_tasks(self, state: str | None = None) -> list[dict]:
        if state:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE state = ? ORDER BY id", (state,))
        else:
            rows = self.conn.execute("SELECT * FROM tasks ORDER BY id")
        return [dict(r) for r in rows]

    def running_task_id(self) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM tasks WHERE state = 'RUNNING' LIMIT 1").fetchone()
        return row["id"] if row else None

    def next_ready_task(self) -> dict | None:
        """큐 정책: 차단 해제 복귀(requeued) Task가 신규보다 우선, 그다음 오래된 순."""
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE state = 'READY'"
            " ORDER BY requeued DESC, id ASC LIMIT 1").fetchone()
        return dict(row) if row else None

    def claim_task(self, task_id: int) -> bool:
        """READY → RUNNING 원자 전이. 쓰기 슬롯이 비어 있을 때만 성공 (§8)."""
        cur = self.conn.execute(
            "UPDATE tasks SET state = 'RUNNING', block_reason = NULL,"
            " updated_at = ? WHERE id = ? AND state = 'READY'"
            " AND NOT EXISTS (SELECT 1 FROM tasks WHERE state = 'RUNNING')",
            (_now(), task_id))
        self.conn.commit()
        return cur.rowcount == 1

    def update_task(self, task_id: int, **fields) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?",
                          (*fields.values(), task_id))
        # 사용자 주의가 필요한 전이는 아웃박스에 기록 (전이와 같은 트랜잭션 —
        # 메신저 어댑터가 미전송분을 드레인하므로 어댑터가 꺼져 있어도 유실 없음)
        state = fields.get("state")
        if state in ("REVIEW", "BLOCKED"):
            self._insert_notification(
                task_id, state,
                {"state": state, "block_reason": fields.get("block_reason")})
        self.conn.commit()

    def _insert_notification(self, task_id: int, kind: str, payload: dict) -> None:
        self.conn.execute(
            "INSERT INTO notifications (task_id, kind, payload, created_at)"
            " VALUES (?, ?, ?, ?)",
            (task_id, kind, json.dumps(payload, ensure_ascii=False), _now()))

    def add_notification(self, task_id: int, kind: str, payload: dict) -> None:
        self._insert_notification(task_id, kind, payload)
        self.conn.commit()

    # --- interactions ---

    def add_questions(self, task_id: int, run_id: int, questions: list[dict]) -> None:
        now = _now()
        for q in questions:
            options = q.get("options")
            self.conn.execute(
                "INSERT INTO interactions (task_id, run_id, question_id,"
                " question_text, options, asked_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, run_id, str(q.get("id", "")), str(q.get("text", "")),
                 json.dumps(options, ensure_ascii=False) if options else None, now),
            )
        self.conn.commit()

    def open_questions(self, task_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM interactions WHERE task_id = ? AND answer IS NULL"
            " ORDER BY id", (task_id,))
        return [dict(r) for r in rows]

    def answered_undelivered(self, task_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM interactions WHERE task_id = ? AND answer IS NOT NULL"
            " AND delivered = 0 ORDER BY id", (task_id,))
        return [dict(r) for r in rows]

    def answer_question(self, interaction_id: int, answer: str) -> None:
        self.conn.execute(
            "UPDATE interactions SET answer = ?, answered_at = ? WHERE id = ?",
            (answer, _now(), interaction_id))
        self.conn.commit()

    def mark_delivered(self, interaction_ids: list[int]) -> None:
        self.conn.executemany(
            "UPDATE interactions SET delivered = 1 WHERE id = ?",
            [(i,) for i in interaction_ids])
        self.conn.commit()

    def get_interaction(self, interaction_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM interactions WHERE id = ?",
                                (interaction_id,)).fetchone()
        return dict(row) if row else {}

    # --- reviews (리뷰어 에이전트) ---

    def add_review(self, task_id: int, run_id: int | None, provider: str,
                   verdict: str, summary: str, issues: list,
                   review_dir: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO reviews (task_id, run_id, provider, verdict, summary,"
            " issues, review_dir, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, run_id, provider, verdict, summary,
             json.dumps(issues, ensure_ascii=False), review_dir, _now()))
        self.conn.commit()
        return cur.lastrowid

    def count_reviews(self, task_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM reviews WHERE task_id = ?", (task_id,)).fetchone()
        return row["c"]

    # --- notifications (메신저 아웃박스) ---

    def unsent_notifications(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM notifications WHERE sent_at IS NULL ORDER BY id")
        return [dict(r) for r in rows]

    def mark_notified(self, notification_ids: list[int]) -> None:
        now = _now()
        self.conn.executemany(
            "UPDATE notifications SET sent_at = ? WHERE id = ?",
            [(now, i) for i in notification_ids])
        self.conn.commit()
