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
import re
import signal
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .. import gitspace, models, policies, tasks
from ..config import Config
from ..db import Db

MAX_TEXT = 4000          # Telegram 한도 4096의 여유분
PREVIEW = 60
SEP = "──────────"       # 본문과 메타(첨부·안내·버튼 지시) 구분선
# 질문 메시지 본문에 박아둔 "/answer <task> <qid>" — 답장 답변의 파싱 앵커
ANSWER_ANCHOR = re.compile(r"/answer (\d+) (\S+)")
# 계획 제안 메시지의 답장 앵커 — 답장하면 수정지시/질문 (§17-B·C)
PLAN_ANCHOR = re.compile(r"계획 제안 \(플랜 Task (\d+)\)")

HELP = """명령어 없이 **그냥 말하면 오퍼레이터 AI**가 알아서 분기한다
(잡담=대답, 명확한 일=Task 투입, 큰 일=플래너, 상태 변경=확인 버튼).
"지금 뭐 해?" 같은 질문도 됨. 교체: /op <이름> / 초기화: /newop

orc 원격 명령 (판단 없이 즉시 실행되는 직통 경로):
/add <워크스페이스> [provider[:모델]] <프롬프트> — Task 투입 (예: claude:sonnet)
/plan <워크스페이스> [provider[:모델]] <목표+컨텍스트> — 플랜 Task 투입
  (인터뷰 → 계획 제안 → 승인. 이미 정한 것도 함께 적으면 다시 묻지 않는다)
/approve <플랜id> — 계획 전체 승인 (1번 Task부터 순차 실행)
  계획이 맘에 안 들면 제안 메시지에 **답장**으로 수정지시·질문 (승인 전, 횟수 무제한)
/models — 오케스트레이터 등록 모델 (프리셋 — 모델 지정 표기의 근거). 전체 목록은 `just models`
/ws — 등록된 워크스페이스 목록
/newws <이름> — 새 워크스페이스 생성(git init) + 등록
/list [STATE] — Task 목록 (예: /list BLOCKED)
/show <id> — Task 상세 + 열린 질문
/answer <id> <질문id> <내용> — 질문에 자유 답변
/complete <id> — REVIEW → DONE (+base 브랜치로 클린 머지)
/auto [on|off] — 리뷰어 APPROVE 시 자동 완료(머지·체인 진행) 토글
/policy [on|off] — spec-first 토글. 켜면 구현 요청이 곧장 구현되지 않고
  계획(기술·기능 명세) 제안 → 네 승인 뒤에 실행된다 (제약은 policies.d/*.md)
/unblock <id> — BLOCKED → READY 재시도
/release <id> — RUNNING 잔류 복구
/cancel <id> — Task 취소 (계획 승인 전 개별 제외에도 사용)

질문(NEEDS_INPUT)·구현 완료(REVIEW)·차단(BLOCKED)·계획 제안은 자동 푸시된다.
선택지 버튼은 단일 선택 — 탭하면 그 값으로 확정된다.
자유 답변은 질문 메시지에 **답장**하면 된다 (/answer 없이)."""

# setMyCommands 등록분 — 채팅창에서 '/'만 치면 메뉴로 뜬다 (자주 쓰는 순)
BOT_COMMANDS = [
    ("plan", "계획 세우기: /plan <워크스페이스> <목표+컨텍스트>"),
    ("add", "Task 투입: /add <워크스페이스> <프롬프트>"),
    ("list", "Task 목록 (뒤에 상태 필터 가능: /list BLOCKED)"),
    ("show", "Task 상세 + 열린 질문: /show <id>"),
    ("approve", "계획 전체 승인: /approve <플랜id>"),
    ("auto", "자동 완료 토글: /auto on | off (없으면 상태 조회)"),
    ("policy", "spec-first 토글: /policy on | off (구현 전 명세·승인 강제)"),
    ("complete", "완료 처리(+머지): /complete <id>"),
    ("answer", "질문 답변(답장이 더 편함): /answer <id> <질문id> <내용>"),
    ("cancel", "Task 취소/계획 개별 제외: /cancel <id>"),
    ("unblock", "차단 해제 재시도: /unblock <id>"),
    ("release", "RUNNING 잔류 복구: /release <id>"),
    ("ws", "워크스페이스 목록"),
    ("newws", "워크스페이스 생성: /newws <이름>"),
    ("usage", "구독 사용량 (세션/주간 한도 %)"),
    ("models", "오케스트레이터 등록 모델 (프리셋)"),
    ("op", "오퍼레이터 확인/교체: /op [provider[:모델]]"),
    ("newop", "오퍼레이터 초기화 (세션·대화 이력 리셋)"),
    ("help", "전체 명령 설명"),
]

BLOCK_HINTS = {
    "NEEDS_INPUT": "질문에 답하면 데몬이 같은 세션으로 재개한다",
    "TRANSIENT_RETRY_EXHAUSTED": "재시도 상한 초과. /unblock_{id} 으로 재시도",
    "SEMANTIC_FAILURE": "에이전트가 실패를 보고. /show_{id} 확인 후"
                        " /unblock_{id} 재시도 또는 /cancel_{id}",
    "WORKSPACE_VIOLATION": "브랜치 이탈 — 자동 복구 금지."
                           " 워크스페이스를 직접 수습한 뒤 /unblock_{id}",
    "PARK_FAILED": "주차 실패 — 워크스페이스를 직접 수습한 뒤 /unblock_{id}",
    "RESULT_ENVELOPE_MISSING": "결과 보고 누락. /show_{id} 확인 후 /unblock_{id}",
    "PLAN_MISSING": "계획 파일(plan.json)을 안 썼다. /show_{id} 로 확인 —"
                    " /unblock_{id} 재시도 또는 /cancel_{id}",
    "PRECONDITION_FAILED": "실행 전제 실패(더티 트리 등). 수습 후 /unblock_{id}",
    "EXECUTOR_ERROR": "실행기 내부 오류. 데몬 로그 확인 후 /unblock_{id}",
}

# 원인(summary/로그 에러 발췌)을 함께 보여줄 실패류 사유 — 봉투 없는 실패·
# PLAN_MISSING(플래너가 계획 대신 딴짓한 경우 그 summary가 드러난다) 포함
DIAG_REASONS = {"SEMANTIC_FAILURE", "RESULT_ENVELOPE_MISSING",
                "TRANSIENT_RETRY_EXHAUSTED", "EXECUTOR_ERROR", "PLAN_MISSING"}


class TelegramError(Exception):
    pass


def _preview(text: str, n: int = PREVIEW) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


def _elapsed_kr(started_at: str) -> str:
    try:
        started = datetime.fromisoformat(started_at)
        now = datetime.now(started.tzinfo or timezone.utc)
        mins = int((now - started).total_seconds() // 60)
    except (ValueError, TypeError):
        return "?"
    return f"{mins}분째" if mins else "방금 시작"


def _merge_note(merge: dict | None) -> str:
    if not merge:
        return "(non-git — 머지 없음)"
    if merge.get("merged"):
        return f"({merge['base']}에 머지됨 {merge['sha']})"
    if merge.get("reason") == "ALREADY_MERGED":
        return "(이미 머지되어 있음)"
    return "(머지할 브랜치 없음)"


class TelegramMessenger:
    ACTIONS = {"/unblock": tasks.unblock, "/release": tasks.release,
               "/cancel": tasks.cancel}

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
        self.workspaces = {name: str(Path(p).expanduser())
                           for name, p in (cfg.workspaces or {}).items()}
        self.offset = 0
        self.stop_requested = False
        self._lock_file = None
        self._live = None   # 실행 중 라이브 인디케이터: {task_id, msgs:{chat:mid}, text}
        self._review_live = {}  # 리뷰 중 임시 인디케이터(무음): task_id -> {chat:mid}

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
             chat_id: int | None = None, force_reply: bool = False) -> None:
        payload = {"text": text[:MAX_TEXT], "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        elif force_reply:
            # 자유 답변 질문: 폰에서 답장 모드가 자동으로 열린다
            payload["reply_markup"] = {"force_reply": True,
                                       "input_field_placeholder": "답변 입력…"}
        for cid in ([chat_id] if chat_id is not None else self.chat_ids):
            self.api("sendMessage", chat_id=cid, **payload)

    def send_long(self, text: str, chat_id: int | None = None,
                  buttons: list | None = None) -> None:
        """4,096자 한도를 넘는 텍스트를 줄 경계에서 나눠 순서대로 전송.
        buttons는 마지막 조각에만 붙인다 (인라인 버튼은 메시지 하나에만 유효)."""
        while text:
            if len(text) <= MAX_TEXT:
                self.send(text, buttons=buttons, chat_id=chat_id)
                return
            cut = text.rfind("\n", 0, MAX_TEXT)
            if cut < MAX_TEXT // 2:
                cut = MAX_TEXT  # 줄이 너무 길면 그냥 자른다
            self.send(text[:cut], chat_id=chat_id)
            text = text[cut:].lstrip("\n")

    def send_document(self, filename: str, data: bytes,
                      caption: str | None = None) -> None:
        """파일 첨부 전송 (multipart, stdlib) — 계획 전문 등 채팅에 안 맞는
        긴 텍스트용 (§17-A)."""
        boundary = "----orc-doc-boundary"
        for cid in self.chat_ids:
            body = (f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="chat_id"\r\n\r\n'
                    f"{cid}\r\n").encode()
            if caption:
                body += (f"--{boundary}\r\n"
                         f'Content-Disposition: form-data; name="caption"\r\n'
                         f"\r\n{caption[:1000]}\r\n").encode()
            body += (f"--{boundary}\r\n"
                     f'Content-Disposition: form-data; name="document";'
                     f' filename="{filename}"\r\n'
                     f"Content-Type: text/markdown\r\n\r\n").encode()
            body += data + f"\r\n--{boundary}--\r\n".encode()
            req = urllib.request.Request(
                f"{self.api_base}/sendDocument", data=body,
                headers={"Content-Type":
                         f"multipart/form-data; boundary={boundary}"})
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.load(r)
            if not resp.get("ok"):
                raise TelegramError(f"sendDocument: {resp}")

    # --- 메인 루프 ---

    def run(self) -> None:
        me = self.api("getMe")
        self._log(f"어댑터 시작 (bot @{me.get('username')}, poll {self.poll_timeout}s,"
                  f" chat 화이트리스트 {self.chat_ids or '없음'})")
        self._register_commands()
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
                self._reconcile_live()
                self.poll_updates()
            except (urllib.error.URLError, TelegramError, OSError) as e:
                self._log(f"통신 오류 (재시도): {e}")
                time.sleep(3)
        self._clear_live()   # 종료 시 라이브 인디케이터 정리 (남으면 스테일)
        for tid in list(self._review_live):
            self._review_live_clear(tid)
        self._log("어댑터 종료")

    def _register_commands(self) -> None:
        """명령 메뉴 등록 — 채팅창에서 '/'만 눌러도 자동완성 메뉴가 뜬다.
        실패해도 어댑터 동작에는 지장 없다 (메뉴는 편의 기능)."""
        try:
            self.api("setMyCommands",
                     commands=[{"command": c, "description": d[:256]}
                               for c, d in BOT_COMMANDS])
            self._log(f"명령 메뉴 등록 ({len(BOT_COMMANDS)}개)")
        except (TelegramError, urllib.error.URLError, OSError) as e:
            self._log(f"명령 메뉴 등록 실패 (무시): {e}")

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
        reply = None
        if msg.get("reply_to_message") and not text.startswith("/"):
            reply = self._answer_by_reply(msg, text)
        if reply is None and not text.startswith("/") \
                and self.cfg.operator.get("enabled", True):
            # 자유 텍스트 → 오퍼레이터 (§18 라우팅 ③). 응답은 흐름 안에서 전송
            self._operator_flow(text, chat_id)
            return
        if reply is None:
            try:
                reply = self.dispatch_command(text)
            except tasks.TaskError as e:
                reply = f"오류: {e}"
        self.send_long(reply, chat_id=chat_id)
        self._log(f"명령 처리: chat {chat_id} {_preview(text, 40)!r}")

    # --- 오퍼레이터 (§18) ---

    def _operator_flow(self, text: str, chat_id: int) -> None:
        self._log(f"오퍼레이터: {_preview(text, 60)!r}")
        try:
            self.api("sendChatAction", chat_id=chat_id, action="typing")
        except (TelegramError, urllib.error.URLError, OSError):
            pass  # 타이핑 표시는 장식
        from ..operator import GATED_ACTIONS, run_operator
        try:
            result = run_operator(self.cfg, self.db, text, self.workspaces,
                                  self._auto_state())
        except Exception as e:
            self._log(f"오퍼레이터 실행 실패: {e!r}")
            result = {"error": f"실행 실패 ({e})"}
        if "error" in result:
            # 형식 붕괴(계약 위반)가 연속되면 세션 오염으로 보고 자동 초기화 (§18)
            bad = int(self.db.get_setting("operator_bad") or 0) + 1
            note = ""
            if bad >= 2:
                self.db.set_setting("operator_session_id", "")
                bad = 0
                note = "\n연속 실패 — 세션을 자동 초기화했다 (대화 기억은 유지)"
            self.db.set_setting("operator_bad", str(bad))
            self.send(f"🤖 판단 실패 ({result['error']}) — 다시 말하거나"
                      f" 명령어(/help)를 써달라{note}", chat_id=chat_id)
            return
        self.db.set_setting("operator_bad", "0")
        notes, confirms = [], []
        for a in result["actions"]:
            if a["type"] in GATED_ACTIONS:
                confirms.append(a)
            else:
                notes.append(self._run_action(a))
        reply = result["reply"]
        if notes:
            reply += "\n" + "\n".join(notes)
        self.send_long(reply, chat_id=chat_id)
        for a in confirms:
            self._send_confirm(a, chat_id)

    def _auto_state(self) -> bool:
        v = self.db.get_setting("auto_complete")
        if v is not None:
            return v == "on"
        return bool(self.cfg.reviewer.get("auto_complete"))

    def _spec_first_gate(self, kind, prompt, provider, model):
        """spec-first 하드 게이트 (§20): ON이면 구현 직행(work Task)을 계획으로
        승격한다 — add_task = "지금 구현"이니 명세 승인 게이트 앞으로 돌린다.
        사용자가 고른 구현 모델은 목표 텍스트로 넘겨 플래너가 배정하게 하고,
        플래너 자신은 기본 provider로 돈다. (kind, prompt, provider, model,
        coerced) 반환."""
        if kind != "work" or not policies.spec_first_on(self.cfg, self.db):
            return kind, prompt, provider, model, False
        hint = ""
        if model or provider != self.cfg.default_provider:
            hint = f"\n\n(구현 담당 선호: {models.spec_str(provider, model)})"
        return "plan", prompt + hint, self.cfg.default_provider, None, True

    def _run_action(self, a: dict) -> str:
        """즉시 실행 액션 (add_task/add_plan/answer) — 명령어와 동일 경로."""
        try:
            if a["type"] in ("add_task", "add_plan"):
                name = str(a.get("workspace") or "")
                if name not in self.workspaces:
                    return f"⚠️ 액션 무시 — 모르는 워크스페이스 '{name}'"
                workspace = Path(self.workspaces[name])
                if not workspace.is_dir():
                    return f"⚠️ 액션 무시 — 경로 없음: {workspace}"
                prompt = str(a.get("prompt") or "").strip()
                if not prompt:
                    return "⚠️ 액션 무시 — prompt 없음"
                try:
                    provider, model = models.parse_spec(
                        str(a.get("provider") or self.cfg.default_provider),
                        self.cfg.providers)
                except ValueError as e:
                    return f"⚠️ 액션 무시 — {e}"
                kind = "plan" if a["type"] == "add_plan" else "work"
                kind, prompt, provider, model, coerced = \
                    self._spec_first_gate(kind, prompt, provider, model)
                task_id = tasks.add(self.db, prompt, workspace, provider,
                                    kind=kind, model=model)
                label = "플랜" if kind == "plan" else "Task"
                prefix = "🔒 spec-first — 구현 직행 대신 계획으로. " if coerced else ""
                return (f"{prefix}→ {label} {task_id} 투입"
                        f" [{models.spec_str(provider, model)}] ({name})")
            if a["type"] == "answer":
                t = tasks.answer(self.db, int(a.get("task_id") or 0),
                                 str(a.get("question_id") or ""),
                                 str(a.get("text") or ""))
                return f"→ Task {t['id']} 답변 등록 ({t['state']})"
        except (tasks.TaskError, ValueError) as e:
            return f"⚠️ 액션 실패 — {e}"
        return "⚠️ 액션 무시 — 알 수 없는 형식"

    CONFIRM_LABELS = {"approve": "계획 {id} 승인 — 실행 시작",
                      "cancel": "Task {id} 취소",
                      "complete": "Task {id} 완료 처리(+머지)",
                      "unblock": "Task {id} 차단 해제 재시도"}

    def _send_confirm(self, a: dict, chat_id: int) -> None:
        """상태 변경 대행은 2단계: 대화가 인식, 버튼이 확정 (§18)."""
        target = int(a.get("plan_id") or a.get("task_id") or 0)
        label = self.CONFIRM_LABELS[a["type"]].format(id=target)
        self.send(f"⚠️ 확인 필요: {label}",
                  buttons=[[{"text": "실행",
                             "callback_data": f"opx:{a['type']}:{target}"},
                            {"text": "아니오", "callback_data": "opn:"}]],
                  chat_id=chat_id)

    def _answer_by_reply(self, msg: dict, text: str) -> str | None:
        """봇 메시지에 답장한 자유 텍스트 해석: 질문 메시지면 답변 등록,
        계획 제안 메시지면 수정지시/질문 (§17). 어느 쪽도 아니면 None(명령 폴백)."""
        src = msg["reply_to_message"].get("text") or ""
        m = ANSWER_ANCHOR.search(src)
        if m:
            try:
                task = tasks.answer(self.db, int(m.group(1)), m.group(2), text)
            except tasks.TaskError as e:
                return f"오류: {e}"
            # 버튼 경로와 동일하게 원본 질문 메시지에 답변을 박고 버튼 제거
            self._edit_append(msg["reply_to_message"],
                              f"➡️ 답변: {_preview(text)}")
            return self._answer_note(task)
        p = PLAN_ANCHOR.search(src)
        if p:
            try:
                tasks.revise_plan(self.db, int(p.group(1)), text)
            except tasks.TaskError as e:
                return f"오류: {e}"
            return (f"계획 피드백 접수 — 플래너가 같은 세션에서 반영한다"
                    f" (수정이면 새 제안, 질문이면 답변이 온다)")
        return None

    def _resume_note(self, task: dict) -> str:
        """모든 질문에 답이 된 순간의 재개 신호 — Task 종류 반영, 세 경로
        (버튼·답장·/answer) 공통. 마지막 답변으로 BLOCKED→READY 전이한 뒤 부른다."""
        if task.get("kind") == "plan":
            return f"🧩 답변 완료 — 플래너가 계획을 이어간다 (Task {task['id']})"
        return f"▶ 답변 완료 — 데몬이 구현을 재개한다 (Task {task['id']})"

    def _answer_note(self, task: dict) -> str:
        if task["state"] != "BLOCKED":          # 마지막 답 → READY: 재개 신호
            return self._resume_note(task)
        n = len(self.db.open_questions(task["id"]))
        return f"답변 저장 — Task {task['id']} (남은 질문 {n}개)"

    def dispatch_command(self, text: str) -> str:
        parts = text.split()
        base = parts[0].split("@")[0].lower()  # /list@bot 형태 지원
        args = parts[1:]
        # 탭 가능한 명령 토큰: 텔레그램이 /토큰을 링크로 만들어 탭하면 그대로 전송한다.
        # 공백은 안 되므로 밑줄로 id를 붙인 /cancel_14 → /cancel 14 로 푼다 (id 타이핑·
        # 혼동 제거 — /list·계획 제안이 이 형식으로 렌더한다).
        m = re.fullmatch(r"(/[a-z]+)_(\d+)", base)
        if m and not args:
            cmd, args = m.group(1), [m.group(2)]
        else:
            cmd = base
        try:
            if cmd in ("/start", "/help"):
                return HELP
            if cmd == "/ws":
                return self._cmd_ws()
            if cmd == "/newws" and len(args) == 1:
                return self._cmd_newws(args[0])
            if cmd == "/add" and len(args) >= 2:
                return self._cmd_add(text)
            if cmd == "/plan" and len(args) >= 2:
                return self._cmd_add(text, kind="plan")
            if cmd == "/auto":
                return self._cmd_auto(args[0].lower() if args else None)
            if cmd == "/policy":
                return self._cmd_policy(args[0].lower() if args else None)
            if cmd == "/newop":
                self.db.reset_operator()
                return ("오퍼레이터 초기화 — 새 세션으로 새 출발."
                        " 이전 수다는 기억에서 내렸고 기록으로는 보존된다")
            if cmd == "/op":
                return self._cmd_op(args[0].lower() if args else None)
            if cmd == "/usage":
                from ..usage import usage_report
                return usage_report(self.cfg)
            if cmd == "/models":
                return models.presets_report(self.cfg)
            if cmd == "/approve" and len(args) == 1:
                t = tasks.approve_plan(self.db, int(args[0]))
                return (f"계획 승인 — Task {t['id']}(1번) READY,"
                        f" 데몬이 곧 집어간다. 이후는 머지 완료마다 자동 진행")
            if cmd == "/list":
                return self._cmd_list(args[0].upper() if args else None)
            if cmd == "/show" and len(args) == 1:
                return self._cmd_show(int(args[0]))
            if cmd == "/answer" and len(args) >= 3:
                task = tasks.answer(self.db, int(args[0]), args[1],
                                    " ".join(args[2:]))
                return self._answer_note(task)
            if cmd == "/complete" and len(args) == 1:
                task = tasks.complete(self.db, int(args[0]), self.cfg)
                chain = (f"\n다음 계획 Task {task['chain_next']} 자동 READY"
                         if task.get("chain_next") else "")
                return f"Task {task['id']} → DONE {_merge_note(task['merge'])}{chain}"
            if cmd in self.ACTIONS and len(args) == 1:
                task = self.ACTIONS[cmd](self.db, int(args[0]))
                return f"Task {task['id']} → {task['state']}"
        except ValueError:
            return "인자 형식 오류. /help 참고"
        return "알 수 없는 명령 또는 인자 부족. /help 참고"

    def _cmd_op(self, arg: str | None) -> str:
        """오퍼레이터 교체 (§18, 표기는 provider[:모델] — §19). 세션은 폐기하되
        대화 이력(DB)은 유지 — 새 모델이 이력 재주입으로 대화를 이어받는다."""
        cur = (self.db.get_setting("operator_provider")
               or self.cfg.operator.get("provider") or self.cfg.default_provider)
        avail = ", ".join(sorted(self.cfg.providers))
        if arg is None:
            return (f"오퍼레이터: {cur}\n사용 가능: {avail} (모델 지정은"
                    f" provider:프리셋 — 목록은 /models)\n"
                    f"교체: /op <이름[:모델]> — 세션은 새로 시작, 대화 기억은"
                    f" 이어받는다")
        try:
            spec = models.spec_str(*models.parse_spec(arg, self.cfg.providers))
        except ValueError as e:
            return f"{e}\n프리셋 목록은 /models"
        if spec == cur:
            return f"이미 {spec}가 오퍼레이터다"
        self.db.set_setting("operator_provider", spec)
        self.db.set_setting("operator_session_id", "")  # 세션 폐기 (이력은 유지)
        return (f"오퍼레이터 교체: {cur} → {spec}\n"
                f"다음 메시지부터 {spec}가 대화 이력을 이어받아 응답한다")

    def _cmd_auto(self, arg: str | None) -> str:
        if arg in ("on", "off"):
            self.db.set_setting("auto_complete", arg)
            return ("🤖 자동 완료 ON — 리뷰어 APPROVE 시 사람 버튼 없이"
                    " 머지·체인 진행 (끄기: /auto off)" if arg == "on"
                    else "자동 완료 OFF — APPROVE여도 완료 버튼을 기다린다")
        v = self.db.get_setting("auto_complete")
        cur = v if v is not None else \
            ("on" if self.cfg.reviewer.get("auto_complete") else "off")
        src = "토글" if v is not None else "설정 기본값"
        return f"자동 완료: {cur} ({src}). 변경: /auto on | /auto off"

    def _cmd_policy(self, arg: str | None) -> str:
        """spec-first 게이트 토글 (§20). 없으면 상태 + 활성 정책 파일 목록.
        게이트는 구현 직행(add_task)을 계획으로 돌리는 하드 규칙, 명세 내용은
        policies.d/*.md(플래너 주입)가 담당한다."""
        if arg in ("on", "off"):
            self.db.set_setting("spec_first", arg)
            return ("🔒 spec-first ON — **자연어**로 던진 구현 요청은 곧장 구현하지"
                    " 않고 계획(명세) 제안 → 승인 뒤 실행한다. 명시 명령 /add 는"
                    " 탈출구(그냥 태스크), /plan 은 계획. 끄기: /policy off"
                    if arg == "on"
                    else "spec-first OFF — 자연어 요청도 오퍼레이터 판단대로"
                    " (명확하면 바로, 모호하면 계획/되묻기)")
        on = policies.spec_first_on(self.cfg, self.db)
        v = self.db.get_setting("spec_first")
        src = "토글" if v is not None else "설정 기본값"
        files = policies.active_policy_names(self.cfg)
        pol = ("활성 제약: " + ", ".join(files)) if files \
            else "활성 제약 파일 없음 (policies.d/*.md 추가로 붙는다)"
        return (f"spec-first: {'on' if on else 'off'} ({src})."
                f" 변경: /policy on | /policy off\n{pol}")

    def _cmd_ws(self) -> str:
        if not self.workspaces:
            return ("등록된 워크스페이스 없음. /newws <이름> 으로 만들거나"
                    " orc.json의 workspaces에 별명: 경로를 등록하라")
        return "\n".join(f"{name} → {path}"
                         for name, path in sorted(self.workspaces.items()))

    def _cmd_newws(self, name: str) -> str:
        if name in self.workspaces:
            return f"이미 있는 이름: {name} → {self.workspaces[name]}"
        path = Path(self.cfg.workspace_root).expanduser() / name
        try:
            gitspace.init_workspace(path)
        except gitspace.GitError as e:
            return f"워크스페이스 생성 실패: {e}"
        self.workspaces[name] = str(path)
        persisted = self._persist_workspace(name, str(path))
        note = "" if persisted else " (orc.json 기록 실패 — 재시작 시 사라짐)"
        return f"워크스페이스 생성: {name} → {path}{note}\n/add {name} <프롬프트> 로 시작"

    def _cmd_add(self, text: str, kind: str = "work") -> str:
        """/add·/plan 공용. 프롬프트는 원문 그대로 보존한다 (줄바꿈 포함 —
        /plan의 목표+컨텍스트는 임의 길이 자유 텍스트, §14)."""
        cmd = "/plan" if kind == "plan" else "/add"
        usage = f"{cmd} <워크스페이스> [provider[:모델]] <내용>"
        parts = text.split(None, 2)  # [명령, 워크스페이스, 나머지 원문]
        if len(parts) < 3:
            return f"내용이 비어 있다. {usage}"
        name, rest = parts[1], parts[2]
        if name not in self.workspaces:
            return f"모르는 워크스페이스 '{name}'. 목록은 /ws"
        provider, model = self.cfg.default_provider, None
        head = rest.split(None, 1)
        try:
            provider, model = models.parse_spec(head[0], self.cfg.providers)
            if len(head) < 2:
                return f"내용이 비어 있다. {usage}"
            rest = head[1]
        except ValueError as e:
            # 첫 단어가 provider 표기가 아니면 내용의 일부다. 단, 아는 provider에
            # 모르는 프리셋을 붙인 오타(claude:sonet)는 삼키지 않고 알린다 (§19)
            base = head[0].split(":")[0].lower()
            if ":" in head[0] and base in self.cfg.providers:
                return f"오류: {e}\n프리셋 목록은 /models"
        workspace = Path(self.workspaces[name])
        if not workspace.is_dir():
            return f"워크스페이스 경로가 없다: {workspace}"
        # 명시 명령(/add·/plan)은 spec-first 코어션 밖 — 탈출구 (§20). 명령을 직접
        # 친 건 의도가 확실하다는 신호. spec-first는 자연어(오퍼레이터)에만 건다.
        task_id = tasks.add(self.db, rest, workspace, provider, kind=kind,
                            model=model)
        note = ("\n플래너가 요구사항을 인터뷰한 뒤 계획을 제안한다"
                if kind == "plan" else "")
        return (f"Task {task_id} READY [{models.spec_str(provider, model)}]"
                f" → {name}\n데몬이 곧 집어간다{note}")

    def _persist_workspace(self, name: str, path: str) -> bool:
        """새 별명을 orc.json에 기록해 재시작 후에도 유지한다."""
        if not self.cfg.source:
            return False
        try:
            data = json.loads(self.cfg.source.read_text())
            data.setdefault("workspaces", {})[name] = path
            self.cfg.source.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return True
        except (OSError, json.JSONDecodeError) as e:
            self._log(f"orc.json 기록 실패: {e}")
            return False

    def _cmd_list(self, state: str | None) -> str:
        rows = self.db.list_tasks(state)
        if not rows:
            return "Task 없음" + (f" (state={state})" if state else "")
        lines = [f"#{t['id']} {t['state']}"
                 + (f"({t['block_reason']})" if t["block_reason"] else "")
                 + ("📋" if t["kind"] == "plan" else "")
                 + (f" p{t['plan_id']}·{t['plan_seq']}" if t["plan_id"] else "")
                 + f" [{models.task_spec(t)}] {_preview(t['prompt'], 40)}"
                 + f"\n  ↳ {self._task_actions(t)}"
                 for t in rows]
        return "\n".join(lines)

    @staticmethod
    def _task_actions(t: dict) -> str:
        """탭 가능한 명령 토큰(밑줄 형식) — 탭하면 그대로 전송돼 실행된다."""
        acts = [f"/show_{t['id']}"]
        if t["state"] not in ("DONE", "CANCELLED"):
            acts.append(f"/cancel_{t['id']}")
        if t["state"] == "REVIEW":
            acts.append(f"/complete_{t['id']}")
        if t["state"] == "BLOCKED":
            acts.append(f"/unblock_{t['id']}")
        return " · ".join(acts)

    def _cmd_show(self, task_id: int) -> str:
        """상태 한 줄은 채팅으로, 전문 상세는 md 문서 첨부로 (§17-A).
        문서 전송 실패 시 전문 텍스트 분할 전송으로 폴백."""
        t = self.db.get_task(task_id)
        if not t:
            return f"Task {task_id} 없음"
        open_qs = self.db.open_questions(task_id)
        head = (f"#{t['id']} {t['state']}"
                + (f"({t['block_reason']})" if t["block_reason"] else "")
                + f" [{models.task_spec(t)}] {_preview(t['prompt'], 60)}")
        hint = (f"\n열린 질문 {len(open_qs)}개 — 질문 메시지에 답장하거나"
                f" /answer {task_id} <질문id> <내용>") if open_qs else ""
        doc = self._task_doc(t, open_qs)
        try:
            self.send_document(f"task-{task_id}.md", doc.encode(),
                               caption=f"Task {task_id} 상세")
            return f"{head}{hint}\n(전문은 첨부 문서)"
        except (TelegramError, urllib.error.URLError, OSError) as e:
            self._log(f"task 문서 전송 실패 — 텍스트 폴백: {e}")
            return f"{head}{hint}\n\n{doc}"

    def _task_doc(self, t: dict, open_qs: list[dict]) -> str:
        lines = [f"# Task #{t['id']} — {t['state']}"
                 + (f" ({t['block_reason']})" if t["block_reason"] else ""), ""]
        meta = [f"- 작업자: {models.task_spec(t)}"
                + (f" / 리뷰어: {t['reviewer']}" if t.get("reviewer") else ""),
                f"- 워크스페이스: {t['workspace']}",
                f"- 재시도: transient {t['transient_retries']}"
                f" / 리뷰 반려 {t.get('review_retries', 0)}"]
        if t.get("plan_id"):
            meta.append(f"- 계획: 플랜 Task {t['plan_id']}의 {t['plan_seq']}번")
        if t.get("kind") == "plan":
            meta.append("- 종류: 플랜 Task")
        lines += meta + ["", "## 프롬프트", "", t["prompt"], ""]
        if t.get("done_criteria"):
            lines += ["## 완료 조건", "", t["done_criteria"], ""]
        if t.get("feedback"):
            lines += ["## 대기 중 피드백", "", t["feedback"], ""]
        if open_qs:
            lines += ["## 열린 질문", ""]
            for q in open_qs:
                qid = q["question_id"] or str(q["id"])
                lines.append(f"- [{qid}] {q['question_text']}")
            lines.append("")
        summary = self._last_summary(t["id"])
        if summary:
            lines += ["## 마지막 보고", "", summary, ""]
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
            if task["state"] != "BLOCKED":      # 마지막 답 → 재개 신호를 지속 메시지로
                self.send(self._resume_note(task))
                return "답변 저장 — 재개"
            n = len(self.db.open_questions(task["id"]))
            return f"답변 저장 — 남은 질문 {n}개"
        if parts[0] == "cmp" and len(parts) == 2:
            task = tasks.complete(self.db, int(parts[1]), self.cfg)
            note = _merge_note(task["merge"])
            if task.get("chain_next"):
                note += f" → 다음 계획 Task {task['chain_next']} 자동 READY"
            self._edit_append(msg, f"➡️ DONE 처리됨 {note}")
            return f"완료 {note}"
        if parts[0] == "pln" and len(parts) == 2:
            first = tasks.approve_plan(self.db, int(parts[1]))
            self._edit_append(msg, f"➡️ 승인됨 — Task {first['id']}(1번) READY")
            return f"승인 — Task {first['id']} 실행 시작"
        if parts[0] == "opx" and len(parts) == 3:
            note = self._apply_gated(parts[1], int(parts[2]))
            self._edit_append(msg, f"➡️ {note}")
            return note
        if parts[0] == "opn":
            self._edit_append(msg, "➡️ 실행 안 함")
            return "실행 안 함"
        return "알 수 없는 버튼"

    def _apply_gated(self, action: str, target: int) -> str:
        """오퍼레이터 대행 확정 버튼 → 명령어와 동일 경로 실행 (§18)."""
        if action == "approve":
            t = tasks.approve_plan(self.db, target)
            return f"승인 — Task {t['id']} 실행 시작"
        if action == "cancel":
            t = tasks.cancel(self.db, target)
            return f"Task {target} 취소됨"
        if action == "complete":
            t = tasks.complete(self.db, target, self.cfg)
            note = _merge_note(t["merge"])
            if t.get("chain_next"):
                note += f" → 다음 계획 Task {t['chain_next']} 자동 READY"
            return f"Task {target} 완료 {note}"
        if action == "unblock":
            tasks.unblock(self.db, target)
            return f"Task {target} 재시도 (READY)"
        return "알 수 없는 액션"

    def _edit_append(self, msg: dict, suffix: str) -> None:
        """원본 메시지에 결과를 덧붙이고 버튼을 제거한다. 실패해도 답변 처리는 유효."""
        try:
            base = (msg.get("text") or "")[:MAX_TEXT - len(suffix) - 1]
            self.api("editMessageText", chat_id=msg["chat"]["id"],
                     message_id=msg["message_id"], text=f"{base}\n{suffix}")
        except (TelegramError, urllib.error.URLError, KeyError) as e:
            self._log(f"메시지 수정 실패 (답변 처리는 완료): {e}")

    # --- 라이브 인디케이터 (실행 중 Task, edit 기반 — 알림 무음) ---

    def _reconcile_live(self) -> None:
        """현재 RUNNING Task의 라이브 인디케이터를 유지한다. 실행 시작 시 조용히
        (무음) 메시지 하나를 띄우고 경과를 edit로 갱신, RUNNING을 벗어나면 지운다
        (delete 우선, 실패 시 중립 문구로 마무리). 결과 라벨(완료/반려/질문)은 별도
        아웃박스 푸시(새 메시지, 알림 울림)가 담당한다. 쓰기 슬롯 1개라 인디케이터도
        하나. message_id는 인메모리 — 재시작 시 새로 띄운다."""
        if not self.chat_ids:
            return
        runs = self.db.running_runs()
        cur = runs[0] if runs else None
        try:
            if cur is None:
                self._clear_live()
                return
            tid = cur["task_id"]
            text = (f"🔧 Task {tid} 실행 중 · {_elapsed_kr(cur['started_at'])}"
                    f" — {_preview(cur['prompt'], 60)}")
            if self._live and self._live["task_id"] != tid:
                self._clear_live()          # 다른 Task로 넘어감 — 옛것 정리
            if self._live is None:
                msgs = self._send_capture(text)
                if msgs:
                    self._live = {"task_id": tid, "msgs": msgs, "text": text}
            elif text != self._live["text"]:
                self._edit_live(text)
        except (TelegramError, urllib.error.URLError, OSError) as e:
            self._log(f"라이브 인디케이터 오류 (무시): {e}")

    def _send_capture(self, text: str) -> dict:
        """무음 전송 + message_id 회수 (인디케이터 등장은 알림을 울리지 않는다)."""
        msgs = {}
        for cid in self.chat_ids:
            r = self.api("sendMessage", chat_id=cid, text=text[:MAX_TEXT],
                         disable_web_page_preview=True, disable_notification=True)
            if r and r.get("message_id"):
                msgs[cid] = r["message_id"]
        return msgs

    def _edit_live(self, text: str) -> None:
        for cid, mid in list(self._live["msgs"].items()):
            try:
                self.api("editMessageText", chat_id=cid, message_id=mid,
                         text=text[:MAX_TEXT], disable_web_page_preview=True)
            except (TelegramError, urllib.error.URLError, OSError):
                pass
        self._live["text"] = text

    def _review_live_start(self, task_id: int) -> None:
        """리뷰 중 임시 인디케이터(무음) — 판정 푸시가 오면 지워진다."""
        msgs = self._send_capture(f"🔍 Task {task_id} 리뷰 중 — 권고가 곧 도착한다")
        if msgs:
            self._review_live[task_id] = msgs

    def _review_live_clear(self, task_id: int) -> None:
        msgs = self._review_live.pop(task_id, None)
        for cid, mid in (msgs or {}).items():
            try:
                self.api("deleteMessage", chat_id=cid, message_id=mid)
            except (TelegramError, urllib.error.URLError, OSError):
                pass

    def _clear_live(self) -> None:
        if not self._live:
            return
        for cid, mid in list(self._live["msgs"].items()):
            try:
                self.api("deleteMessage", chat_id=cid, message_id=mid)  # A: 지우기
            except (TelegramError, urllib.error.URLError, OSError):
                try:                                                     # B 폴백: 중립
                    self.api("editMessageText", chat_id=cid, message_id=mid,
                             text="🔧 실행 종료 — 결과는 아래",
                             disable_web_page_preview=True)
                except (TelegramError, urllib.error.URLError, OSError):
                    pass
        self._live = None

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
        if note["kind"] == "REVIEW_VERDICT":
            self._push_verdict(task_id, head, payload)
            return
        if note["kind"] == "PLAN_PROPOSED":
            self._push_plan(task_id, payload)
            return
        if note["kind"] == "REPLAN_STARTED":
            self.send(f"🔁📋 Task {payload.get('failed_task')} 실패 → 재계획"
                      f" 플래너 자동 투입 (플랜 Task {task_id})\n"
                      f"인터뷰/계획 제안이 곧 온다. 새 계획 승인 시 기존 잔여"
                      f" Task는 자동 취소된다")
            self._log(f"푸시: 재계획 시작 (plan task {task_id})")
            return
        if note["kind"] == "AUTO_COMPLETED":
            merge = payload.get("merge") or {}
            chain = (f"\n→ 다음 계획 Task {payload['chain_next']} 자동 진행"
                     if payload.get("chain_next") else "")
            self.send(f"🤖✅ {head}\n자동 완료 {_merge_note(merge)}{chain}")
            self._log(f"푸시: task {task_id} 자동 완료")
            return
        if note["kind"] == "AUTO_COMPLETE_FAILED":
            self.send(f"🤖⚠️ {head}\n자동 완료 실패 — {payload.get('error')}"
                      f"\nTask는 REVIEW 유지. 수습 후 /complete {task_id}")
            self._log(f"푸시: task {task_id} 자동 완료 실패")
            return
        if note["kind"] == "REVIEW":
            answer = self._last_report(task_id)   # 산출물이 답변/보고면 전달
            summary = self._last_summary(task_id)
            report_line = f"\n보고: {summary}" if summary else ""
            reviewing = (self.cfg.reviewer.get("enabled")
                         and gitspace.is_git_repo(Path(task["workspace"])))
            if answer:
                # 답변/보고 산출물 — 에이전트가 쓴 전체 답을 그대로 사용자에게 전달
                self._push_report(task_id, head, answer)
            if reviewing:
                # report면 리뷰 스킵/판정이 완료를 처리 — "구현 완료" 노이즈 생략.
                # 아니면 구현 완료(전이) 푸시 + 무음 "리뷰 중" 임시 인디케이터.
                if not answer:
                    self.send(f"✅ {head}\n구현 완료 → REVIEW.{report_line}")
                    self._review_live_start(task_id)
            elif answer:
                self.send("↑ 답변 확인 후 완료",
                          buttons=[[{"text": "완료 (DONE)",
                                     "callback_data": f"cmp:{task_id}"}]])
            else:
                self.send(f"✅ {head}\n구현 완료 → REVIEW.{report_line}"
                          f"\n결과 확인 후 완료 처리하세요.",
                          buttons=[[{"text": "완료 처리 (DONE)",
                                     "callback_data": f"cmp:{task_id}"}]])
            self._log(f"푸시: task {task_id} REVIEW{' +report' if answer else ''}")
            return
        if reason == "NEEDS_INPUT":
            open_qs = self.db.open_questions(task_id)
            self.send(f"❓ {head}\n에이전트가 답변을 기다린다 (질문 {len(open_qs)}개):")
            for q in open_qs:
                self._push_question(q)
            self._log(f"푸시: task {task_id} 질문 {len(open_qs)}개")
            return
        hint = BLOCK_HINTS.get(reason, "/show {id} 로 확인").format(id=task_id)
        # 실패류 사유는 원인(에이전트 실패 보고 or 봉투 없는 실패의 로그 에러 발췌)을
        # 함께 노출한다 — summary는 core가 UNKNOWN 실패에 로그 에러를 채워둔다
        summary = self._last_summary(task_id) if reason in DIAG_REASONS else None
        report = f"\n원인: {summary}" if summary else ""
        self.send(f"⛔ {head}\nBLOCKED({reason}){report}\n{hint}")
        self._log(f"푸시: task {task_id} BLOCKED({reason})")

    def _push_plan(self, plan_id: int, payload: dict) -> None:
        """계획 제안 푸시: 요약(Task id 노출 — /cancel·참조 근거, §14) + 전문 md
        문서 첨부 (§17-A). 수정지시·질문은 이 메시지에 답장 (§17-B·C)."""
        goal = payload.get("goal") or ""
        ids = payload.get("task_ids") or []
        kids = [self.db.get_task(i) for i in ids] if ids else \
            [t for t in self.db.plan_children(plan_id) if t["state"] == "PROPOSED"]
        lines = [f"📋 계획 제안 (플랜 #{plan_id})"]
        if goal:
            lines.append(f"목표: {_preview(goal, 150)}")
        old = payload.get("superseded") or []
        if old:  # supersede 불변식 (§11-B) — 미승인 구 체인 자동 대체
            lines.append("♻️ 이전 미승인 제안 자동 취소: "
                         + ", ".join(f"#{i}" for i in old))
        for t in kids:
            crit = f" · 완료: {_preview(t['done_criteria'], 60)}" \
                if t["done_criteria"] else ""
            crew = models.task_spec(t) + (f"→{t['reviewer']}"
                                          if t.get("reviewer") else "")
            lines.append(f"{t['plan_seq']}. (#{t['id']}) [{crew}]"
                         f" {_preview(t['prompt'], 100)}{crit}")
            # 탭 토큰: id 타이핑·혼동 없이 바로 실행 (승인은 아래 버튼). [[user-collab-style]]
            lines.append(f"  ↳ /show_{t['id']} · 승인 전 제외 /cancel_{t['id']}")
        lines.append(SEP)
        lines.append("📎 전문 첨부 · ✏️ 이 메시지에 답장 = 수정지시·질문 (플래너가 다듬음)")
        self.send("\n".join(lines),
                  buttons=[[{"text": "전체 승인 — 실행 시작",
                             "callback_data": f"pln:{plan_id}"}]])
        try:
            self.send_document(f"plan-{plan_id}.txt",
                               self._plan_doc(plan_id, goal, kids).encode(),
                               caption=f"계획 전문 — 플랜 #{plan_id}")
        except (TelegramError, urllib.error.URLError, OSError) as e:
            self._log(f"계획 문서 전송 실패 (요약은 전송됨): {e}")
        self._log(f"푸시: plan {plan_id} 계획 제안 (+전문 문서)")

    @staticmethod
    def _plan_doc(plan_id: int, goal: str, kids: list[dict]) -> str:
        # 평문(.txt) — 폰의 마크다운 뷰어가 #/** 를 화려하게 렌더/깨뜨리는 걸 피한다.
        title = f"계획 전문 — 플랜 #{plan_id}"
        lines = [title, "=" * 40, ""]
        if goal:
            lines += [f"목표: {goal}", ""]
        for t in kids:
            crew = f"작업 {models.task_spec(t)}"
            if t.get("reviewer"):
                crew += f" / 리뷰 {t['reviewer']}"
            lines += ["─" * 40,
                      f"{t['plan_seq']}. Task #{t['id']}   [{crew}]",
                      "─" * 40, "", t["prompt"], ""]
            if t["done_criteria"]:
                lines += [f"완료 조건: {t['done_criteria']}", ""]
        return "\n".join(lines)

    def _push_verdict(self, task_id: int, head: str, payload: dict) -> None:
        """리뷰 권고 푸시: 앞 몇 줄(판정·소견) + 구분선 + 메타, 긴 지적 사항은
        채팅을 채우지 않고 전문 md로 첨부 (계획 제안과 동일 형식, §17-A)."""
        self._review_live_clear(task_id)   # 리뷰 중 임시 인디케이터 제거
        verdict = payload.get("verdict")
        summary = payload.get("summary") or ""
        issues = payload.get("issues") or []
        provider = payload.get("provider", "?")
        task = self.db.get_task(task_id)
        lines = []
        buttons = None
        if verdict == "APPROVE":
            lines.append(f"🔍✅ {head}\n리뷰({provider}): 승인 권고")
            buttons = [[{"text": "완료 처리 (DONE)",
                         "callback_data": f"cmp:{task_id}"}]]
        elif verdict == "REJECT":
            lines.append(f"🔍❌ {head}\n리뷰({provider}): 반려 권고")
        else:
            lines.append(f"🔍⚠️ {head}\n리뷰({provider}): 판정 불능 — 직접 확인 필요")
            buttons = [[{"text": "직접 확인했음 — 완료 처리",
                         "callback_data": f"cmp:{task_id}"}]]
        if task.get("state") == "DONE":
            # 자동 완료가 이미 처리됨 — 죽은 완료 버튼을 내보내지 않는다
            buttons = None
            lines.append("(자동 완료 처리됨)")
        if summary:
            lines.append(f"소견: {_preview(summary, 400)}")
        meta = []
        if issues:
            meta.append(f"📎 지적 {len(issues)}건 — 전문 첨부 (또는 /show {task_id})")
        if verdict == "REJECT":
            if task.get("state") in ("READY", "RUNNING"):
                meta.append(f"🔁 자동 재작업 진행 중"
                            f" ({task['review_retries']}/2) — 같은 세션에서 수정 후 재리뷰")
            else:
                if task.get("review_retries", 0) >= 2:
                    meta.append("자동 재작업 상한(2회) 도달 — 사람 판단 필요")
                meta.append(f"보완 지시: /add <워크스페이스> <프롬프트>"
                            f" / 무시하고 진행: /complete {task_id}")
        if meta:
            lines.append(SEP)
            lines += meta
        self.send("\n".join(lines), buttons=buttons)
        if issues:
            try:
                self.send_document(
                    f"review-{task_id}.txt",
                    self._review_doc(task_id, task, verdict, provider,
                                     summary, issues).encode(),
                    caption=f"리뷰 전문 — Task {task_id}")
            except (TelegramError, urllib.error.URLError, OSError) as e:
                self._log(f"리뷰 문서 전송 실패 (요약은 전송됨): {e}")
        self._log(f"푸시: task {task_id} 리뷰 {verdict}")

    @staticmethod
    def _review_doc(task_id: int, task: dict, verdict: str, provider: str,
                    summary: str, issues: list) -> str:
        # 평문(.txt) — 폰 마크다운 뷰어 렌더 깨짐 방지 (계획 전문과 동일 방침)
        icon = {"APPROVE": "✅", "REJECT": "❌"}.get(verdict, "⚠️")
        title = f"리뷰 전문 — Task #{task_id} {icon} {verdict}"
        lines = [title, "=" * 40, f"리뷰어: {provider}", ""]
        prompt = (task or {}).get("prompt") or ""
        if prompt:
            lines += ["[대상 Task]", prompt, ""]
        if summary:
            lines += ["[소견]", summary, ""]
        if issues:
            lines += ["[지적 사항]"]
            lines += [f"{i}. {issue}" for i, issue in enumerate(issues, 1)]
            lines.append("")
        return "\n".join(lines)

    def _last_summary(self, task_id: int) -> str | None:
        """마지막 Run의 에이전트 보고 한 줄 (TASK_DONE/TASK_FAILED의 summary)."""
        run = self.db.get_run(self.db.last_run_id(task_id) or 0)
        if not run:
            return None
        payload = json.loads(run.get("claim_payload") or "{}")
        return _preview(payload.get("summary") or "", 200) or None

    def _last_report(self, task_id: int) -> str | None:
        """마지막 Run의 report — 산출물이 답변/보고인 Task가 채운 전체 텍스트."""
        run = self.db.get_run(self.db.last_run_id(task_id) or 0)
        if not run:
            return None
        payload = json.loads(run.get("claim_payload") or "{}")
        return (payload.get("report") or "").strip() or None

    def _push_report(self, task_id: int, head: str, report: str) -> None:
        """답변/보고 산출물을 사용자에게 — 짧으면 인라인, 길면 .txt 첨부
        (계획·리뷰 전문과 동일 방침, 폰 렌더 안전)."""
        intro = f"📄 {head}"
        if len(report) <= 1500:
            self.send_long(f"{intro}\n\n{report}")
            return
        self.send(f"{intro}\n답변 전문 첨부 ↓")
        try:
            self.send_document(f"report-{task_id}.txt", report.encode(),
                               caption=f"답변 — Task {task_id}")
        except (TelegramError, urllib.error.URLError, OSError) as e:
            self._log(f"보고 문서 전송 실패 — 인라인 폴백: {e}")
            self.send_long(f"{intro}\n\n{report}")

    def _push_question(self, q: dict) -> None:
        qid = q["question_id"] or str(q["id"])
        options = json.loads(q["options"] or "[]")
        # "/answer <task> <qid>" 표기는 답장 파싱의 앵커이기도 하다 — 형식 유지
        text = (f"[{qid}] {q['question_text']}\n"
                f"이 메시지에 답장하면 답변 등록 (또는 /answer"
                f" {q['task_id']} {qid} <내용>)")
        buttons = [[{"text": _preview(str(o), 48),
                     "callback_data": f"ans:{q['id']}:{i}"}]
                   for i, o in enumerate(options)] or None
        self.send(text, buttons=buttons, force_reply=not buttons)

    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", flush=True)
