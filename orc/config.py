import json
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS = {
    "db_path": "var/orc.db",
    "runs_dir": "var/runs",
    "default_provider": "claude",
    "permission_mode": "bypass",
    "timeout_s": 600,
    "stall_timeout_s": 600,               # 무진행 스톨 감지: stdout/stderr 무변화 상한 (0=끔)
    "base_branch": "main",
    "user_language": "Korean",           # 에이전트의 사용자 대면 텍스트 언어 (null=지시 없음)
    "reviewer": {                         # REVIEW 도달 시 읽기 전용 리뷰어 (git workspace 한정)
        "enabled": True,
        "provider": "claude",             # null이면 default_provider
        "timeout_s": 300,
        "auto_complete": False,           # APPROVE 시 자동 머지. 실행 중 토글(/auto)이 우선
        "feedback_loop": True,            # REJECT 시 같은 세션 자동 재작업 (상한 2회, §16-A)
    },
    "operator": {                         # 자유 텍스트 진입점 (§18)
        "enabled": True,
        "provider": "claude",             # null이면 default_provider
        "timeout_s": 90,                  # 대화 상대라 짧게
        "rotate_turns": 30,               # 세션 회전 주기 (오염 수명 상한)
    },
    "policies": {                         # 정책 계층 (§20)
        "dir": "policies.d",              # 제약 md 모음집 (플래너 프로토콜 주입)
        "spec_first_default": False,      # spec-first 게이트 기본값 (런타임 /policy 우선)
    },
    "workspaces": {},                     # 별명 → 경로 (텔레그램 /add용)
    "workspace_root": "~/orc-workspaces", # 텔레그램 /newws가 새 워크스페이스를 만들 위치
    "providers": {
        # models: 프리셋 사전 (별명 → {id, trait, cost, usage_match}, §19).
        # 별명이 사용자 대면 이름(provider:별명 표기), id가 실제 --model 값.
        # default_model: 기본 프리셋 별명 (null이면 --model 미전달 — CLI 기본).
        "claude": {"bin": "claude", "default_model": None, "models": {}},
        "codex": {"bin": "codex", "default_model": None, "models": {}},
        # gemini = Antigravity CLI (`agy`). --model 값은 표시명 (spike-verdict.md)
        "gemini": {"bin": "agy", "default_model": None, "models": {}},
    },
    "telegram": {
        "token": None,                       # 토큰 직접 기입 (env가 우선)
        "token_env": "ORC_TELEGRAM_TOKEN",   # 토큰을 읽을 환경변수
        "chat_ids": [],                      # 화이트리스트 (설계 §11) — 비면 설정 모드
        "poll_timeout_s": 5,                 # getUpdates long-poll (아웃박스 지연 상한)
    },
}


@dataclass
class Config:
    db_path: Path
    runs_dir: Path
    default_provider: str
    permission_mode: str
    timeout_s: int
    base_branch: str
    stall_timeout_s: int = 600
    user_language: str | None = None
    reviewer: dict = field(default_factory=dict)
    operator: dict = field(default_factory=dict)
    policies: dict = field(default_factory=dict)
    providers: dict = field(default_factory=dict)
    telegram: dict = field(default_factory=dict)
    workspaces: dict = field(default_factory=dict)
    workspace_root: str = "~/orc-workspaces"
    source: Path | None = None            # 설정 파일 경로 (별명 등록 영속화용)


def load_config(path: str | None) -> Config:
    """orc.json을 읽는다. 상대 경로는 설정 파일 위치 기준으로 해석한다."""
    if path:
        cfg_file = Path(path)
    else:
        cfg_file = Path.cwd() / "orc.json"
    data = dict(DEFAULTS)
    base = cfg_file.parent if cfg_file.exists() else Path.cwd()
    if cfg_file.exists():
        loaded = json.loads(cfg_file.read_text())
        data.update(loaded)
        providers = dict(DEFAULTS["providers"])
        providers.update(loaded.get("providers", {}))
        data["providers"] = providers
        telegram = dict(DEFAULTS["telegram"])
        telegram.update(loaded.get("telegram", {}))
        data["telegram"] = telegram
        reviewer = dict(DEFAULTS["reviewer"])
        reviewer.update(loaded.get("reviewer", {}))
        data["reviewer"] = reviewer
        operator = dict(DEFAULTS["operator"])
        operator.update(loaded.get("operator", {}))
        data["operator"] = operator
        policies = dict(DEFAULTS["policies"])
        policies.update(loaded.get("policies", {}))
        data["policies"] = policies
    return Config(
        db_path=(base / data["db_path"]).resolve(),
        runs_dir=(base / data["runs_dir"]).resolve(),
        default_provider=data["default_provider"],
        permission_mode=data["permission_mode"],
        timeout_s=int(data["timeout_s"]),
        stall_timeout_s=int(data["stall_timeout_s"]),
        base_branch=data["base_branch"],
        user_language=data["user_language"],
        reviewer=data["reviewer"],
        operator=data["operator"],
        policies=data["policies"],
        providers=data["providers"],
        telegram=data["telegram"],
        workspaces=data["workspaces"],
        workspace_root=data["workspace_root"],
        source=cfg_file if cfg_file.exists() else None,
    )
