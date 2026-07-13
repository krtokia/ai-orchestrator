import json
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS = {
    "db_path": "var/orc.db",
    "runs_dir": "var/runs",
    "default_provider": "claude",
    "permission_mode": "bypass",
    "timeout_s": 600,
    "base_branch": "main",
    "providers": {
        "claude": {"bin": "claude", "model": None},
        "codex": {"bin": "codex", "model": None},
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
    providers: dict = field(default_factory=dict)
    telegram: dict = field(default_factory=dict)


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
    return Config(
        db_path=(base / data["db_path"]).resolve(),
        runs_dir=(base / data["runs_dir"]).resolve(),
        default_provider=data["default_provider"],
        permission_mode=data["permission_mode"],
        timeout_s=int(data["timeout_s"]),
        base_branch=data["base_branch"],
        providers=data["providers"],
        telegram=data["telegram"],
    )
