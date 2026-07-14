import argparse
import json
import sys
from pathlib import Path

from . import tasks
from .config import load_config
from .core import execute_run
from .db import Db


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _parse_provider(spec, cfg) -> tuple[str, str | None]:
    """--provider 'provider[:모델]' 표기 (§19). 미지정이면 설정 기본값."""
    from .models import parse_spec
    return parse_spec(spec or cfg.default_provider, cfg.providers)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="orc")
    parser.add_argument("--config", default=None, help="orc.json 경로 (기본: ./orc.json)")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="ad-hoc 단발 실행 (Task 없이)")
    run_p.add_argument("prompt")
    run_p.add_argument("--workspace", required=True, help="대상 작업 디렉터리")
    run_p.add_argument("--provider", default=None,
                       help="provider[:모델] (예: claude, claude:sonnet)")
    run_p.add_argument("--timeout", type=int, default=None)

    sub.add_parser("models", help="모델 목록 — 쓸 수 있는 모델 vs 등록 프리셋 (§19)")

    show_p = sub.add_parser("show", help="기록된 Run 조회")
    show_p.add_argument("run_id", type=int)

    plan_p = sub.add_parser("plan", help="플랜 Task 투입 (인터뷰 → plan.json → 승인 대기)")
    plan_p.add_argument("goal", help="목표 + 자유 컨텍스트 (이미 정해진 결정을 함께 적으면 다시 묻지 않는다)")
    plan_p.add_argument("--workspace", required=True)
    plan_p.add_argument("--provider", default=None)
    plan_p.add_argument("--base", default=None)

    daemon_p = sub.add_parser("daemon", help="데몬 실행 (복구 + READY 큐 처리 루프)")
    daemon_p.add_argument("--poll", type=float, default=2.0, help="폴링 주기(초)")
    daemon_p.add_argument("--once", action="store_true",
                          help="READY 큐를 비우고 종료 (테스트/수동 드레인)")
    daemon_p.add_argument("--recover-only", action="store_true",
                          help="시작 복구만 수행하고 종료")

    tg_p = sub.add_parser("telegram",
                          help="Telegram 어댑터 (질문 푸시·답변 수신·상태 조회)")
    tg_p.add_argument("--poll", type=int, default=None,
                      help="getUpdates long-poll 초 (기본: 설정값 5)")

    task_p = sub.add_parser("task", help="Task 큐 관리")
    tsub = task_p.add_subparsers(dest="task_command", required=True)

    t_add = tsub.add_parser("add", help="Task 추가 (READY로 큐 적재)")
    t_add.add_argument("prompt")
    t_add.add_argument("--workspace", required=True)
    t_add.add_argument("--provider", default=None)
    t_add.add_argument("--base", default=None,
                       help="git workspace의 base 브랜치 (기본: 설정값 main)")

    t_list = tsub.add_parser("list", help="Task 목록")
    t_list.add_argument("--state", default=None)

    t_show = tsub.add_parser("show", help="Task 상세 + 열린 질문")
    t_show.add_argument("task_id", type=int)

    t_next = tsub.add_parser("next", help="다음 READY Task 실행 (쓰기 슬롯 1개)")
    t_next.add_argument("--timeout", type=int, default=None)

    t_run = tsub.add_parser("run", help="특정 Task 실행")
    t_run.add_argument("task_id", type=int)
    t_run.add_argument("--timeout", type=int, default=None)

    t_ans = tsub.add_parser("answer", help="NEEDS_INPUT 질문에 답변")
    t_ans.add_argument("task_id", type=int)
    t_ans.add_argument("question_id")
    t_ans.add_argument("text")

    t_rev = tsub.add_parser("revise", help="계획 제안에 수정지시/질문 (승인 전)")
    t_rev.add_argument("task_id", type=int, help="플랜 Task id")
    t_rev.add_argument("text")

    for name, help_text in [("complete", "REVIEW → DONE (+머지, 체인 승격)"),
                            ("approve", "플랜 승인 — 체인 첫 Task READY"),
                            ("unblock", "BLOCKED → READY (수동 해제)"),
                            ("release", "RUNNING → READY (크래시 잔류 복구)"),
                            ("cancel", "Task 취소")]:
        p = tsub.add_parser(name, help=help_text)
        p.add_argument("task_id", type=int)

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    db = Db(cfg.db_path)

    if args.command == "run":
        workspace = Path(args.workspace).resolve()
        if not workspace.is_dir():
            print(f"workspace not found: {workspace}", file=sys.stderr)
            return 2
        try:
            provider, model = _parse_provider(args.provider, cfg)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        result = execute_run(cfg, db, provider=provider,
                             task_prompt=args.prompt, workspace=workspace,
                             timeout_s=args.timeout, model=model)
        _print(result)
        return 0 if result["run_state"] == "SUCCEEDED" else 1

    if args.command == "models":
        from .models import available_report
        print(available_report(cfg))
        return 0

    if args.command == "show":
        _print(db.get_run(args.run_id))
        return 0

    if args.command == "plan":
        workspace = Path(args.workspace).resolve()
        if not workspace.is_dir():
            print(f"workspace not found: {workspace}", file=sys.stderr)
            return 2
        try:
            provider, model = _parse_provider(args.provider, cfg)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        task_id = tasks.add(db, args.goal, workspace, provider,
                            base_branch=args.base, kind="plan", model=model)
        _print(db.get_task(task_id))
        return 0

    if args.command == "daemon":
        from .daemon import Daemon, DaemonLockError
        d = Daemon(cfg, db, poll_s=args.poll, once=args.once)
        try:
            d.acquire_lock()
        except DaemonLockError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        if args.recover_only:
            events = d.recover()
            for line in events:
                print(f"[복구] {line}")
            print(f"복구 완료 ({len(events)}건)")
            return 0
        d.install_signal_handlers()
        d.loop()
        return 0

    if args.command == "telegram":
        from .messengers.telegram import TelegramMessenger, TelegramError
        try:
            messenger = TelegramMessenger(cfg, db, poll_override=args.poll)
            messenger.acquire_lock()
        except TelegramError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        messenger.install_signal_handlers()
        messenger.run()
        return 0

    if args.command == "task":
        try:
            return _task_command(args, cfg, db)
        except tasks.TaskError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    return 2


def _task_command(args, cfg, db) -> int:
    tc = args.task_command
    if tc == "add":
        workspace = Path(args.workspace).resolve()
        if not workspace.is_dir():
            print(f"workspace not found: {workspace}", file=sys.stderr)
            return 2
        try:
            provider, model = _parse_provider(args.provider, cfg)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        task_id = tasks.add(db, args.prompt, workspace, provider,
                            base_branch=args.base, model=model)
        _print(db.get_task(task_id))
        return 0
    if tc == "list":
        rows = db.list_tasks(args.state)
        _print([{k: t[k] for k in ("id", "state", "kind", "plan_id", "plan_seq",
                                   "provider", "block_reason",
                                   "requeued", "transient_retries", "prompt")}
                for t in rows])
        return 0
    if tc == "show":
        task = db.get_task(args.task_id)
        if task:
            task["open_questions"] = db.open_questions(args.task_id)
        _print(task)
        return 0
    if tc in ("next", "run"):
        if tc == "next":
            result = tasks.run_next(cfg, db, timeout_s=args.timeout)
        else:
            result = tasks.run(cfg, db, args.task_id, timeout_s=args.timeout)
        _print(result)
        return 0 if result["task"]["state"] in ("REVIEW", "DONE") else 1
    if tc == "answer":
        _print(tasks.answer(db, args.task_id, args.question_id, args.text))
        return 0
    if tc == "complete":
        _print(tasks.complete(db, args.task_id, cfg))
        return 0
    if tc == "approve":
        _print(tasks.approve_plan(db, args.task_id))
        return 0
    if tc == "revise":
        _print(tasks.revise_plan(db, args.task_id, args.text))
        return 0
    if tc == "unblock":
        _print(tasks.unblock(db, args.task_id))
        return 0
    if tc == "release":
        _print(tasks.release(db, args.task_id))
        return 0
    if tc == "cancel":
        _print(tasks.cancel(db, args.task_id))
        return 0
    return 2
