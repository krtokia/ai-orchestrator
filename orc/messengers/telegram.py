"""Telegram 어댑터: NEEDS_INPUT 질문 버튼 푸시, 답변 수신 → 데몬 자동 재개, 상태 조회.

구현 선택:
- Bot API를 stdlib urllib로 직접 호출 — 외부 의존성 0 유지. 필요한 것은
  sendMessage/getUpdates/editMessageText/answerCallbackQuery뿐이다.
- 단일 스레드 틱: 아웃박스 드레인 → getUpdates(짧은 long-poll) → 반복.
  양방향 지연 상한 = poll_timeout_s. 데몬과 별도 프로세스라 Run 중에도 응답한다.
- 중복 인스턴스 방지: var/telegram.lock (getUpdates 폴러가 둘이면 Telegram이 409 반환)
- 보안: chat_id 화이트리스트(설계 §11) 밖 입력은 응답 없이 콘솔 로그만 남긴다.
  최초 설정 시 이 로그로 자기 chat_id를 확인한다 (화이트리스트 비면 설정 모드).
"""

import fcntl
import json
import os
import signal
import time
import urllib.error
import urllib.request
from datetime import datetime

from .. import tasks
from ..config import Config
from ..db import Db

MAX_TEXT = 4000          # Telegram 한도 4096의 여유분
PREVIEW = 60

HELP = """orc 원격 명령:
/list [STATE] — Task 목록 (예: /list BLOCKED)
/show <id> — Task 상세 + 열린 질문
/answer <id> <질문id> <내용> — 질문에 자유 답변
/complete <id> — REVIEW → DONE
/unblock <id> — BLOCKED → READY 재시도
/release <id> — RUNNING 잔류 복구
/cancel <id> — Task 취소

질문(NEEDS_INPUT)·구현 완료(REVIEW)·차단(BLOCKED)은 자동 푸시된다.
선택지가 있는 질문은 버튼으로 바로 답할 수 있다."""

BLOCK_HINTS = {
    "NEEDS_INPUT": "질문에 답하면 데몬이 같은 세션으로 재개한다",
    "TRANSIENT_RETRY_EXHAUSTED": "재시도 상한 초과. /unblock {id} 으로 재시도",
    "SEMANTIC_FAILURE": "에이전트가 실패를 보고. /show {id} 확인 후"
                        " /unblock {id} 재시도 또는 /cancel {id}",
    "WORKSPACE_VIOLATION": "브랜치 이탈 — 자동 복구 금지."
                           " 워크스페이스를 직접 수습한 뒤 /unblock {id}",
    "PARK_FAILED": "주차 실패 — 워크스페이스를 직접 수습한 뒤 /unblock {id}",
    "RESULT_ENVELOPE_MISSING": "결과 보고 누락. /show {id} 확인 후 /unblock {id}",
    "PRECONDITION_FAILED": "실행 전제 실패(더티 트리 등). 수습 후 /unblock {id}",
    "EXECUTOR_ERROR": "실행기 내부 오류. 데몬 로그 확인 후 /unblock {id}",
}


class TelegramError(Exception):
    pass


def _preview(text: str, n: int = PREVIEW) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


class TelegramMessenger:
    ACTIONS = {"/complete": tasks.complete, "/unblock": tasks.unblock,
               "/release": tasks.release, "/cancel": tasks.cancel}

    def __init__(self, cfg: Config, db: Db, poll_override: int | None = None):
        tg = cfg.telegram
        env_key = tg.get("token_env") or "ORC_TELEGRAM_TOKEN"
        token = os.environ.get(env_key) or tg.get("token")
        if not token:
            raise TelegramError(f"봇 토큰 없음: 환경변수 {env_key} 또는"
                                " orc.json의 telegram.token에 설정")
        self.api_base = f"https://api.telegram.org/bot{token}"
        self.chat_ids = [int(c) for c in tg.get("chat_ids") or []]
        self.poll_timeout = int(poll_override or tg.get("poll_timeout_s") or 5)
        self.cfg = cfg
        self.db = db
        self.offset = 0
        self.stop_requested = False
        self._lock_file = None

    # --- 락/시그널 (데몬과 같은 패턴) ---

    def acquire_lock(self) -> None:
        lock_path = self.cfg.db_path.parent / "telegram.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = open(lock_path, "w")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TelegramError(f"어댑터가 이미 실행 중이다 (lock: {lock_path})")
        self._lock_file.write(str(os.getpid()))
        self._lock_file.flush()

    def install_signal_handlers(self) -> None:
        def _request_stop(signum, frame):
            self.stop_requested = True
            self._log(f"종료 요청 수신 (signal {signum}) — 현재 틱 완료 후 종료")
        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)

    # --- Bot API ---

    def api(self, method: str, **params):
        req = urllib.request.Request(
            f"{self.api_base}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.poll_timeout + 15) as r:
                resp = json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:200]
            raise TelegramError(f"{method} HTTP {e.code}: {body}")
        if not resp.get("ok"):
            raise TelegramError(f"{method}: {resp}")
        return resp["result"]

    def send(self, text: str, buttons: list | None = None,
             chat_id: int | None = None) -> None:
        payload = {"text": text[:MAX_TEXT], "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        for cid in ([chat_id] if chat_id is not None else self.chat_ids):
            self.api("sendMessage", chat_id=cid, **payload)

    # --- 메인 루프 ---

    def run(self) -> None:
        me = self.api("getMe")
        self._log(f"어댑터 시작 (bot @{me.get('username')}, poll {self.poll_timeout}s,"
                  f" chat 화이트리스트 {self.chat_ids or '없음'})")
        if not self.chat_ids:
            self._log("설정 모드: chat_ids가 비어 있다. 봇에게 아무 메시지나 보내면"
                      " 콘솔에 chat id가 찍힌다 → orc.json telegram.chat_ids에 추가")
        else:
            pending = len(self.db.unsent_notifications())
            note = f" (밀린 알림 {pending}건 전송)" if pending else ""
            self.send(f"🤖 orc Telegram 어댑터 시작{note}. /help 로 명령 확인")
        while not self.stop_requested:
            try:
                self.drain_outbox()
                self.poll_updates()
            except (urllib.error.URLError, TelegramError, OSError) as e:
                self._log(f"통신 오류 (재시도): {e}")
                time.sleep(3)
        self._log("어댑터 종료")

    def poll_updates(self) -> None:
        updates = self.api("getUpdates", offset=self.offset,
                           timeout=self.poll_timeout,
                           allowed_updates=["message", "callback_query"])
        for u in updates:
            self.offset = u["update_id"] + 1
            if "message" in u:
                self.handle_message(u["message"])
            elif "callback_query" in u:
                self.handle_callback(u["callback_query"])

    # --- 인바운드: 명령 ---

    def handle_message(self, msg: dict) -> None:
        chat_id = msg.get("chat", {}).get("id")
        text = (msg.get("text") or "").strip()
        if chat_id not in self.chat_ids:
            self._log(f"[무시] 미허용 chat {chat_id}: {_preview(text, 40)!r}")
            return
        if not text:
            return
        try:
            reply = self.dispatch_command(text)
        except tasks.TaskError as e:
            reply = f"오류: {e}"
        self.send(reply, chat_id=chat_id)
        self._log(f"명령 처리: chat {chat_id} {_preview(text, 40)!r}")

    def dispatch_command(self, text: str) -> str:
        parts = text.split()
        cmd, args = parts[0].split("@")[0].lower(), parts[1:]  # /list@bot 형태 지원
        try:
            if cmd in ("/start", "/help"):
                return HELP
            if cmd == "/list":
                return self._cmd_list(args[0].upper() if args else None)
            if cmd == "/show" and len(args) == 1:
                return self._cmd_show(int(args[0]))
            if cmd == "/answer" and len(args) >= 3:
                task = tasks.answer(self.db, int(args[0]), args[1],
                                    " ".join(args[2:]))
                return (f"답변 저장 — Task {task['id']} {task['state']}"
                        + (" (남은 질문 있음)" if task["state"] == "BLOCKED"
                           else ", 데몬이 재개한다"))
            if cmd in self.ACTIONS and len(args) == 1:
                task = self.ACTIONS[cmd](self.db, int(args[0]))
                return f"Task {task['id']} → {task['state']}"
        except ValueError:
            return "인자 형식 오류. /help 참고"
        return "알 수 없는 명령 또는 인자 부족. /help 참고"

    def _cmd_list(self, state: str | None) -> str:
        rows = self.db.list_tasks(state)
        if not rows:
            return "Task 없음" + (f" (state={state})" if state else "")
        lines = [f"#{t['id']} {t['state']}"
                 + (f"({t['block_reason']})" if t["block_reason"] else "")
                 + f" [{t['provider']}] {_preview(t['prompt'], 40)}"
                 for t in rows]
        return "\n".join(lines)

    def _cmd_show(self, task_id: int) -> str:
        t = self.db.get_task(task_id)
        if not t:
            return f"Task {task_id} 없음"
        lines = [f"#{t['id']} {t['state']}"
                 + (f"({t['block_reason']})" if t["block_reason"] else ""),
                 f"공급자: {t['provider']} / 재시도 {t['transient_retries']}"
                 f" / requeued {t['requeued']}",
                 f"워크스페이스: {t['workspace']}",
                 f"프롬프트: {_preview(t['prompt'], 300)}"]
        open_qs = self.db.open_questions(task_id)
        if open_qs:
            lines.append("열린 질문:")
            for q in open_qs:
                qid = q["question_id"] or str(q["id"])
                lines.append(f"  [{qid}] {_preview(q['question_text'], 100)}")
            lines.append(f"답변: /answer {task_id} <질문id> <내용>")
        return "\n".join(lines)

    # --- 인바운드: 버튼 콜백 ---

    def handle_callback(self, cq: dict) -> None:
        chat_id = cq.get("message", {}).get("chat", {}).get("id")
        data = cq.get("data") or ""
        if chat_id not in self.chat_ids:
            self._log(f"[무시] 미허용 callback chat {chat_id}: {data}")
            return
        try:
            note = self._apply_callback(cq)
        except tasks.TaskError as e:
            self.api("answerCallbackQuery", callback_query_id=cq["id"],
                     text=f"오류: {e}"[:190], show_alert=True)
            return
        self.api("answerCallbackQuery", callback_query_id=cq["id"],
                 text=note[:190])
        self._log(f"버튼 처리: chat {chat_id} {data!r} → {note}")

    def _apply_callback(self, cq: dict) -> str:
        parts = (cq.get("data") or "").split(":")
        msg = cq.get("message", {})
        if parts[0] == "ans" and len(parts) == 3:
            row = self.db.get_interaction(int(parts[1]))
            if not row:
                return "질문을 찾을 수 없음"
            if row["answer"] is not None:
                return "이미 답변된 질문"
            options = json.loads(row["options"] or "[]")
            idx = int(parts[2])
            if idx >= len(options):
                return "옵션 범위 밖"
            choice = str(options[idx])
            qid = row["question_id"] or str(row["id"])
            task = tasks.answer(self.db, row["task_id"], qid, choice)
            self._edit_append(msg, f"➡️ 답변: {choice}")
            return ("답변 저장 — 남은 질문에 마저 답하면 재개"
                    if task["state"] == "BLOCKED" else "답변 저장 — 데몬이 재개한다")
        if parts[0] == "cmp" and len(parts) == 2:
            tasks.complete(self.db, int(parts[1]))
            self._edit_append(msg, "➡️ DONE 처리됨")
            return "완료 처리됨"
        return "알 수 없는 버튼"

    def _edit_append(self, msg: dict, suffix: str) -> None:
        """원본 메시지에 결과를 덧붙이고 버튼을 제거한다. 실패해도 답변 처리는 유효."""
        try:
            base = (msg.get("text") or "")[:MAX_TEXT - len(suffix) - 1]
            self.api("editMessageText", chat_id=msg["chat"]["id"],
                     message_id=msg["message_id"], text=f"{base}\n{suffix}")
        except (TelegramError, urllib.error.URLError, KeyError) as e:
            self._log(f"메시지 수정 실패 (답변 처리는 완료): {e}")

    # --- 아웃바운드: 아웃박스 드레인 ---

    def drain_outbox(self) -> None:
        if not self.chat_ids:
            return
        for note in self.db.unsent_notifications():
            self._push_notification(note)
            self.db.mark_notified([note["id"]])

    def _push_notification(self, note: dict) -> None:
        task_id = note["task_id"]
        task = self.db.get_task(task_id)
        if not task:
            return
        payload = json.loads(note["payload"] or "{}")
        reason = payload.get("block_reason")
        head = f"Task {task_id} — {_preview(task['prompt'])}"
        if note["kind"] == "REVIEW":
            summary = self._last_summary(task_id)
            report = f"\n보고: {summary}" if summary else ""
            self.send(f"✅ {head}\n구현 완료 → REVIEW.{report}"
                      f"\n결과 확인 후 완료 처리하세요.",
                      buttons=[[{"text": "완료 처리 (DONE)",
                                 "callback_data": f"cmp:{task_id}"}]])
            self._log(f"푸시: task {task_id} REVIEW")
            return
        if reason == "NEEDS_INPUT":
            open_qs = self.db.open_questions(task_id)
            self.send(f"❓ {head}\n에이전트가 답변을 기다린다 (질문 {len(open_qs)}개):")
            for q in open_qs:
                self._push_question(q)
            self._log(f"푸시: task {task_id} 질문 {len(open_qs)}개")
            return
        hint = BLOCK_HINTS.get(reason, "/show {id} 로 확인").format(id=task_id)
        # SEMANTIC 실패는 에이전트의 실패 보고(summary)가 원인 파악의 핵심
        summary = self._last_summary(task_id) if reason == "SEMANTIC_FAILURE" else None
        report = f"\n보고: {summary}" if summary else ""
        self.send(f"⛔ {head}\nBLOCKED({reason}){report}\n{hint}")
        self._log(f"푸시: task {task_id} BLOCKED({reason})")

    def _last_summary(self, task_id: int) -> str | None:
        """마지막 Run의 에이전트 보고 한 줄 (TASK_DONE/TASK_FAILED의 summary)."""
        run = self.db.get_run(self.db.last_run_id(task_id) or 0)
        if not run:
            return None
        payload = json.loads(run.get("claim_payload") or "{}")
        return _preview(payload.get("summary") or "", 200) or None

    def _push_question(self, q: dict) -> None:
        qid = q["question_id"] or str(q["id"])
        options = json.loads(q["options"] or "[]")
        text = (f"[{qid}] {q['question_text']}\n"
                f"자유 답변: /answer {q['task_id']} {qid} <내용>")
        buttons = [[{"text": _preview(str(o), 48),
                     "callback_data": f"ans:{q['id']}:{i}"}]
                   for i, o in enumerate(options)] or None
        self.send(text, buttons=buttons)

    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", flush=True)
