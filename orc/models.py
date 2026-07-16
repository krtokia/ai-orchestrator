"""모델 단위 배분 (§19): provider[:model] 표기, 프리셋 해석, 카탈로그·한도 스냅샷.

프리셋은 설정(providers.<이름>.models)에 사람이 등록한다 — 별명(키)이 사용자
대면 이름, id가 실제 CLI --model 값. trait/cost는 기계가 해석하지 않는다
(플래너·오퍼레이터 프로토콜 주입용). 배정은 계획·투입 시점 1회 — 실행 시점
자동 강등/승격은 하지 않는다 (P-001).

모델 목록 조회(/models)는 usage.d와 같은 스크립트 모음집 패턴(models.d/) —
깨지면 그 파일만 고치면 되고, 새 provider는 파일 추가로 붙는다.
"""

import json
import subprocess
import time
from pathlib import Path

from .config import Config
from .db import Db

SNAPSHOT_TTL_S = 600     # 잔여 한도 스냅샷 캐시 — 배분 경로는 실시간 조회 금지 (§19)
SCRIPT_TIMEOUT_S = 20    # models.d 스크립트 (usage.d와 동일)


def parse_spec(spec: str, providers_cfg: dict) -> tuple[str, str | None]:
    """'claude' | 'claude:sonnet' → (provider, 프리셋 별명|None). 모르면 ValueError.

    provider를 받는 모든 자리가 이 표기를 받는다 (§19) — 명령 계층은 즉시 오류,
    plan.json은 격리 사유로 이 메시지를 쓴다."""
    s = (spec or "").strip().lower()
    provider, _, alias = s.partition(":")
    if provider not in providers_cfg:
        raise ValueError(f"모르는 provider '{provider}'"
                         f" (사용 가능: {', '.join(sorted(providers_cfg))})")
    if not alias:
        return provider, None
    presets = providers_cfg[provider].get("models") or {}
    if alias not in presets:
        raise ValueError(f"모르는 모델 '{provider}:{alias}'"
                         f" (등록된 프리셋: {', '.join(presets) or '없음'})")
    return provider, alias


def spec_str(provider: str, alias: str | None = None) -> str:
    return f"{provider}:{alias}" if alias else provider


def task_spec(task: dict) -> str:
    """Task 행의 작업자 표기 — 알림·목록·문서 노출용."""
    return spec_str(task["provider"], task.get("model"))


def resolve_model_id(providers_cfg: dict, provider: str,
                     alias: str | None) -> str | None:
    """프리셋 별명 → 실제 --model 값. 별명 없으면 default_model, 그것도
    없으면 None (--model 미전달 — CLI 자체 기본). 프리셋 불량은 조용히
    넘어가지 않는다 (배정과 다른 모델로 도는 것이 최악)."""
    pcfg = providers_cfg.get(provider) or {}
    alias = alias or pcfg.get("default_model")
    if not alias:
        return None
    preset = (pcfg.get("models") or {}).get(alias) or {}
    if not preset.get("id"):
        raise ValueError(f"프리셋 불량: {provider}:{alias} — models에 id가 없다"
                         " (orc.json 확인)")
    return preset["id"]


def catalog(providers_cfg: dict) -> str:
    """프로토콜 주입용 모델 카탈로그 (배분 2단의 배정 근거, §19)."""
    lines = []
    for provider in sorted(providers_cfg):
        pcfg = providers_cfg[provider]
        presets = pcfg.get("models") or {}
        if not presets:
            lines.append(f"- {provider} (no model presets — provider-level only)")
            continue
        default = pcfg.get("default_model")
        for alias, m in presets.items():
            mark = " (default)" if alias == default else ""
            lines.append(f"- {provider}:{alias}{mark} — {m.get('trait') or '?'}"
                         f" [cost: {m.get('cost') or '?'}]")
    return "\n".join(lines)


# --- 잔여 한도 스냅샷 (§19 — 한도는 힌트이지 전제가 아니다) ---

def usage_snapshot(cfg: Config, db: Db, ttl_s: int = SNAPSHOT_TTL_S) -> str:
    """모델별 잔여 한도 한 줄 요약 — 플래너·오퍼레이터 프롬프트 주입용.

    settings에 TTL 캐시. 갱신 실패 시 이전 스냅샷(나이 표기), 그것도 없으면
    '정보 없음' — 조회가 죽어도 배분(성격 기준)과 실행은 계속된다."""
    try:
        cached = json.loads(db.get_setting("usage_snapshot") or "{}")
    except json.JSONDecodeError:
        cached = {}
    now = time.time()
    if cached.get("text") and now - cached.get("at", 0) < ttl_s:
        return cached["text"]

    from .usage import collect_usage
    sections, any_ok = [], False
    for name, data, err in collect_usage(cfg):
        if err:
            sections.append(f"{name}: 한도 정보 없음")
            continue
        any_ok = True
        line = _provider_usage_line(name, data, cfg.providers.get(name) or {})
        if line:
            sections.append(line)
    if not any_ok:
        if cached.get("text"):
            age_min = int((now - cached.get("at", now)) / 60)
            return f"{cached['text']} (스냅샷 {age_min}분 전 — 갱신 실패)"
        return "(한도 정보 없음 — 성격 기준으로만 배정)"
    text = " · ".join(sections)
    db.set_setting("usage_snapshot",
                   json.dumps({"at": now, "text": text}, ensure_ascii=False))
    return text


def _provider_usage_line(name: str, data: dict, pcfg: dict) -> str:
    """limit label의 usage_match 부분 일치로 모델별 귀속, 나머지는 provider 공용."""
    presets = pcfg.get("models") or {}
    matched, common = [], []
    for lim in data.get("limits", []):
        pct = lim.get("percent")
        if pct is None:
            continue
        label = str(lim.get("label") or "?")
        warn = "(경고)" if lim.get("severity") not in (None, "normal") else ""
        alias = next((a for a, m in presets.items()
                      if m.get("usage_match") and m["usage_match"] in label), None)
        if alias:
            matched.append(f"{name}:{alias} used {int(pct)}%{warn}")
        else:
            common.append(f"{label} used {int(pct)}%{warn}")
    parts = list(matched)
    if common:
        prefix = f"{name} 공용" if presets else name
        parts.append(f"{prefix}: {', '.join(common)}")
    return " · ".join(parts)


# --- 모델 목록 조회 (§19) ---
# 두 뷰: presets_report(오케스트레이터가 실제로 쓸 수 있는 것 = orc.json 등록분,
# 텔레그램 /models)와 available_report(공급자가 제공하는 전체 = orc.json 편집용
# 발견 도구, CLI `orc models`/`just models`). 실제 사용은 orc.json 등록이 전제라
# 운영 화면(/models)엔 프리셋만 보인다.

def presets_report(cfg: Config) -> str:
    """오케스트레이터 등록 모델(orc.json 프리셋)만 — 운영용 간결 뷰."""
    lines = ["🧩 오케스트레이터 등록 모델 (orc.json)"]
    for provider in sorted(cfg.providers):
        pcfg = cfg.providers[provider]
        presets = pcfg.get("models") or {}
        if not presets:
            lines.append(f"[{provider}] 프리셋 없음 — provider 단위로만 사용")
            continue
        default = pcfg.get("default_model")
        head = f"[{provider}]" + (f" 기본 {default}" if default else " 기본 미지정")
        lines.append(head)
        for alias, m in presets.items():
            mark = " ←기본" if alias == default else ""
            lines.append(f"  {provider}:{alias} — {m.get('trait', '?')}"
                         f" [{m.get('cost', '?')}]{mark}")
    lines.append("지정: /add <ws> provider:프리셋 <내용>."
                 " 전체 사용 가능 모델은 `just models` (또는 orc models)")
    return "\n".join(lines)


def available_report(cfg: Config) -> str:
    """공급자 제공 전체 모델(models.d 조회) + 등록 프리셋 대조 — 발견 도구.
    orc.json에 어떤 id를 프리셋으로 등록할지 고를 때 쓴다 (CLI/just)."""
    base = cfg.source.parent if cfg.source else cfg.db_path.parent.parent
    models_dir = base / "models.d"
    scripts = {s.stem: s for s in sorted(models_dir.glob("*.sh"))} \
        if models_dir.is_dir() else {}
    lines = ["🧩 사용 가능 모델 (공급자 조회) vs 등록 프리셋"]
    for provider in sorted(set(cfg.providers) | set(scripts)):
        lines.append(f"[{provider}]")
        script = scripts.get(provider)
        if script:
            lines += _available_lines(script)
        else:
            lines.append(f"  (조회 스크립트 없음 — models.d/{provider}.sh 추가)")
        lines += _preset_lines(cfg.providers.get(provider) or {})
    lines.append("등록: orc.json providers.<이름>.models 에 별명→{id,trait,cost,"
                 "usage_match}. 운영 화면(/models)엔 등록분만 뜬다")
    return "\n".join(lines)


def _available_lines(script: Path) -> list[str]:
    try:
        p = subprocess.run(["bash", str(script)], capture_output=True,
                           text=True, timeout=SCRIPT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return [f"  조회 시간 초과 — {script} 확인"]
    if p.returncode != 0:
        err = (p.stderr.strip().splitlines() or ["원인 불명"])[-1]
        return [f"  조회 실패: {err} — {script} 확인"]
    try:
        items = json.loads(p.stdout)["models"]
        assert isinstance(items, list)
    except (json.JSONDecodeError, KeyError, AssertionError, TypeError):
        return [f"  출력 계약 위반 — {script} 확인"]
    lines = ["  쓸 수 있는 모델:"]
    for m in items:
        mid, name = m.get("id", "?"), m.get("name", "")
        label = mid if not name or name == mid else f"{mid} ({name})"
        note = f" — {m['note']}" if m.get("note") else ""
        lines.append(f"    {label}{note}")
    return lines or ["  (모델 없음)"]


def _preset_lines(pcfg: dict) -> list[str]:
    presets = pcfg.get("models") or {}
    if not presets:
        return ["  등록 프리셋: 없음 (provider 단위로만 동작)"]
    default = pcfg.get("default_model")
    lines = ["  등록 프리셋:"]
    for alias, m in presets.items():
        mark = " ← 기본" if alias == default else ""
        lines.append(f"    {alias} → {m.get('id', '?')} — {m.get('trait', '?')}"
                     f" [{m.get('cost', '?')}]{mark}")
    if not default:
        lines.append("  기본 모델: 미지정 (CLI 자체 기본)")
    return lines
