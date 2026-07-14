"""사용량 조회 — provider별 스크립트 모음집(usage.d/) 실행기 (§6 usage 도메인).

provider별 조회 방법은 전부 `usage.d/<이름>.sh`에 산다 — 비공식 엔드포인트가
깨지면 그 스크립트만 고치면 되고, 새 provider(gemini 등)는 파일 하나 추가로
붙는다. 파이썬 본체는 실행·파싱·렌더링만 담당한다.

스크립트 출력 계약 (stdout JSON):
  {"limits": [{"label": str, "percent": int,
               "resets_at": ISO8601|null, "severity": "normal"|...}],
   "note": str(선택)}
비정상 종료 시 stderr 마지막 줄이 오류로 표시된다. 실패는 그 provider에만
국한된다 (조회는 부가 기능 — 파이프라인과 무관)."""

import json
import subprocess
from datetime import datetime
from pathlib import Path

from .config import Config

SCRIPT_TIMEOUT_S = 20


def collect_usage(cfg: Config) -> list[tuple[str, dict | None, str | None]]:
    """usage.d/*.sh 실행 → (provider명, 데이터, 오류) 목록.

    /usage 렌더링과 잔여 한도 스냅샷(§19 models.usage_snapshot)이 공유한다."""
    usage_dir = (cfg.db_path.parent.parent / "usage.d")
    if cfg.source:
        usage_dir = cfg.source.parent / "usage.d"
    scripts = sorted(usage_dir.glob("*.sh")) if usage_dir.is_dir() else []
    out = []
    for script in scripts:
        name = script.stem
        try:
            p = subprocess.run(["bash", str(script)], capture_output=True,
                               text=True, timeout=SCRIPT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            out.append((name, None, f"조회 시간 초과 — {script} 확인"))
            continue
        if p.returncode != 0:
            err = (p.stderr.strip().splitlines() or ["원인 불명"])[-1]
            out.append((name, None, f"조회 실패: {err} — {script} 확인"))
            continue
        try:
            data = json.loads(p.stdout)
            assert isinstance(data["limits"], list)
        except (json.JSONDecodeError, KeyError, AssertionError, TypeError):
            out.append((name, None, f"출력 계약 위반 — {script} 확인"))
            continue
        out.append((name, data, None))
    return out


def usage_report(cfg: Config) -> str:
    collected = collect_usage(cfg)
    if not collected:
        return "usage.d/ 에 조회 스크립트가 없다"
    sections = [_render_section(name, data, err)
                for name, data, err in collected]
    return "📊 사용량\n" + "\n".join(sections)


def _render_section(name: str, data: dict | None, err: str | None) -> str:
    if err:
        return f"[{name}] {err}"
    lines = [f"[{name}]"]
    for lim in data["limits"]:
        pct = lim.get("percent")
        if pct is None:
            continue
        mark = " ⚠️" if lim.get("severity") not in (None, "normal") else ""
        lines.append(f"  {lim.get('label', '?')}: {_bar(int(pct))} {pct}%"
                     f"{_fmt_reset(lim.get('resets_at'))}{mark}")
    if len(lines) == 1:
        lines.append("  (한도 데이터 없음)")
    if data.get("note"):
        lines.append(f"  {data['note']}")
    return "\n".join(lines)


def _bar(percent: int, width: int = 10) -> str:
    filled = max(0, min(width, round(percent / 100 * width)))
    return "▮" * filled + "▯" * (width - filled)


def _fmt_reset(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso).astimezone()
        return f" (리셋 {dt.strftime('%m/%d %H:%M')})"
    except ValueError:
        return ""
