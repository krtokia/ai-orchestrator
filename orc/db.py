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
    model TEXT,                   -- 모델 프리셋 별명 (NULL이면 provider 기본, §19)
    kind TEXT NOT NULL DEFAULT 'work',          -- work | plan (플랜 Task는 plan.json 산출, §14)
    plan_id INTEGER,              -- 이 Task를 만든 플랜 Task의 id (체인 소속)
    plan_seq INTEGER,             -- 체인 내 순서 (1부터, 선형 의존성)
    done_criteria TEXT,           -- 완료 조건 자유 텍스트 (구현 프롬프트·리뷰에 병합)
    reviewer TEXT,                -- Task별 리뷰어 공급자 (NULL이면 설정 기본값, §14 확장)
    review_retries INTEGER NOT NULL DEFAULT 0,  -- 리뷰 반려 자동 재작업 횟수 (§16-A)
    feedback TEXT,                -- 미소비 리뷰 반려 사유 (다음 Run에 전달 후 해제)
    replan_of INTEGER,            -- 재계획 플랜: 대체하는 원 플랜 Task id (§16-B)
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

CREATE TABLE IF NOT EXISTS operator_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,           -- user | operator (§18 대화 이력 — 세션의 원본)
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,         -- 실행 중 토글 (데몬·어댑터 공유, 설정 파일보다 우선)
    value TEXT NOT NULL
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
    ("tasks", "kind",
     "ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'work'"),
    ("tasks", "plan_id", "ALTER TABLE tasks ADD COLUMN plan_id INTEGER"),
    ("tasks", "plan_seq", "ALTER TABLE tasks ADD COLUMN plan_seq INTEGER"),
    ("tasks", "done_criteria", "ALTER TABLE tasks ADD COLUMN done_criteria TEXT"),
    ("tasks", "review_retries",
     "ALTER TABLE tasks ADD COLUMN review_retries INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "feedback", "ALTER TABLE tasks ADD COLUMN feedback TEXT"),
    ("tasks", "replan_of", "ALTER TABLE tasks ADD COLUMN replan_of INTEGER"),
    ("tasks", "reviewer", "ALTER TABLE tasks ADD COLUMN reviewer TEXT"),
    ("tasks", "model", "ALTER TABLE tasks ADD COLUMN model TEXT"),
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
                 base_branch: str | None = None, kind: str = "work",
                 replan_of: int | None = None,
                 model: str | None = None) -> int:
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO tasks (prompt, workspace, provider, model, state,"
            " created_by, base_branch, kind, replan_of, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (prompt, workspace, provider, model, state, created_by, base_branch,
             kind, replan_of, now, now),
        )
        self.conn.commit()
        return cur.lastrowid

    def replan_exists(self, plan_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tasks WHERE kind = 'plan' AND replan_of = ? LIMIT 1",
            (plan_id,)).fetchone()
        return row is not None

    def register_plan(self, plan_task: dict, items: list[dict],
                      payload: dict, plan_fields: dict) -> list[int]:
        """plan.json 유효 판정 후: 자식 PROPOSED 등록 + 플랜 Task 전이(DONE) +
        PLAN_PROPOSED 알림을 한 트랜잭션으로 (부분 등록 잔류 방지, §14).
        재등록(수정지시 후)이면 이전 제안의 PROPOSED를 취소한다 — 대체 (§17-B).
        supersede 불변식 (§11-B): 워크스페이스당 미승인 체인은 최대 1개 —
        자식이 전부 PROPOSED/CANCELLED뿐인(승인된 적 없는) 다른 플랜의 체인도
        결정적으로 취소한다. 승인·진행 중 체인은 남은 seq가 PROPOSED로 대기
        하므로 대상이 아니다 (그 대체는 §16-B 재계획 승인의 영역)."""
        now = _now()
        self.conn.execute(
            "UPDATE tasks SET state = 'CANCELLED', updated_at = ?"
            " WHERE plan_id = ? AND state = 'PROPOSED'",
            (now, plan_task["id"]))
        superseded = []
        others = self.conn.execute(
            "SELECT DISTINCT plan_id FROM tasks WHERE workspace = ?"
            " AND state = 'PROPOSED' AND plan_id IS NOT NULL AND plan_id != ?",
            (plan_task["workspace"], plan_task["id"])).fetchall()
        for (pid,) in others:
            approved = self.conn.execute(
                "SELECT 1 FROM tasks WHERE plan_id = ?"
                " AND state NOT IN ('PROPOSED', 'CANCELLED') LIMIT 1",
                (pid,)).fetchone()
            if approved:
                continue
            superseded += [r[0] for r in self.conn.execute(
                "SELECT id FROM tasks WHERE plan_id = ? AND state = 'PROPOSED'"
                " ORDER BY plan_seq", (pid,))]
        if superseded:
            marks = ",".join("?" * len(superseded))
            self.conn.execute(
                f"UPDATE tasks SET state = 'CANCELLED', updated_at = ?"
                f" WHERE id IN ({marks})", (now, *superseded))
        child_ids = []
        for seq, item in enumerate(items, 1):
            # 모델은 provider와 짝으로 계승: 플래너가 provider를 명시했으면 그
            # 명시의 model을(없으면 provider 기본), 아니면 플랜 Task의 배정을 (§19)
            if item.get("provider"):
                provider, model = item["provider"], item.get("model")
            else:
                provider, model = plan_task["provider"], plan_task.get("model")
            cur = self.conn.execute(
                "INSERT INTO tasks (prompt, workspace, provider, model, reviewer,"
                " state, created_by, base_branch, kind, plan_id, plan_seq,"
                " done_criteria, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'PROPOSED', 'PLANNER', ?, 'work', ?, ?, ?, ?, ?)",
                (item["prompt"], plan_task["workspace"], provider, model,
                 item.get("reviewer"),
                 plan_task["base_branch"], plan_task["id"], seq,
                 item.get("done_criteria") or None, now, now))
            child_ids.append(cur.lastrowid)
        fields = {**plan_fields, "state": "DONE", "updated_at": now}
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?",
                          (*fields.values(), plan_task["id"]))
        payload = dict(payload)
        payload["task_ids"] = child_ids
        if superseded:
            payload["superseded"] = superseded
        self._insert_notification(plan_task["id"], "PLAN_PROPOSED", payload)
        self.conn.commit()
        return child_ids

    def plan_children(self, plan_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE plan_id = ? ORDER BY plan_seq", (plan_id,))
        return [dict(r) for r in rows]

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

    # --- settings (실행 중 토글) ---

    def get_setting(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?",
                                (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        self.conn.commit()

    # --- operator (자유 텍스트 진입점, §18) ---

    def add_chat(self, role: str, text: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO operator_chat (role, text, created_at) VALUES (?, ?, ?)",
            (role, text, _now()))
        self.conn.commit()
        return cur.lastrowid

    def recent_chat(self, n: int = 20) -> list[dict]:
        """주입용 최근 대화 — /newop이 그은 선(epoch) 이후만 읽는다."""
        epoch = int(self.get_setting("operator_epoch") or 0)
        rows = self.conn.execute(
            "SELECT * FROM operator_chat WHERE id > ? ORDER BY id DESC LIMIT ?",
            (epoch, n))
        return [dict(r) for r in reversed(rows.fetchall())]

    def reset_operator(self) -> None:
        """/newop — 세션 폐기 + 대화에 선 긋기. 기록은 지우지 않는다 (§18):
        선 이전 수다는 주입에서 빠질 뿐 보존된다 — 장차 지식 저장소(§6)의 원천."""
        row = self.conn.execute(
            "SELECT COALESCE(MAX(id), 0) m FROM operator_chat").fetchone()
        self.set_setting("operator_epoch", str(row["m"]))
        self.conn.execute("DELETE FROM settings WHERE key IN"
                          " ('operator_session_id', 'operator_turns')")
        self.conn.commit()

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
