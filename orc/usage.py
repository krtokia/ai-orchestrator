"""사용량 조회 — claude 구독 한도 (§6 usage_snapshots 도메인의 첫 조각).

비공식 OAuth 엔드포인트(anthropic-beta: oauth-2025-04-20)를 쓴다. Claude Code
CLI 로그인이 만든 ~/.claude/.credentials.json의 토큰을 재사용하므로 별도 인증이
없다. 형식이 바뀌면 조용히 실패하는 대신 오류 문자열을 돌려준다 (조회는 부가
기능 — 파이프라인과 무관). codex 쪽 한도 조회는 미지원 (추후)."""

import json
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CREDENTIALS = Path.home() / ".claude" / ".credentials.json"


def fetch_claude_usage(timeout: int = 15) -> dict:
    """{"limits": [...]} 또는 {"error": "..."}."""
    try:
        token = json.loads(CREDENTIALS.read_text())["claudeAiOauth"]["accessToken"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return {"error": f"claude 자격증명 없음 ({CREDENTIALS}) — claude 로그인 필요"}
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": f"조회 실패 HTTP {e.code} (토큰 만료면 claude 재로그인)"}
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        return {"error": f"조회 실패: {e}"}
    if not isinstance(data.get("limits"), list):
        return {"error": "응답 형식이 바뀜 — usage.py 갱신 필요"}
    return data


def _bar(percent: int, width: int = 10) -> str:
    filled = min(width, round(percent / 100 * width))
    return "▮" * filled + "▯" * (width - filled)


def _fmt_reset(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso).astimezone()
        return f" (리셋 {dt.strftime('%m/%d %H:%M')})"
    except ValueError:
        return ""


KIND_LABELS = {"session": "세션(5시간)", "weekly_all": "주간 전체",
               "weekly_scoped": "주간 {scope}"}


def render_usage(data: dict) -> str:
    """한도 목록 → 텔레그램용 요약 텍스트."""
    if "error" in data:
        return f"사용량 조회 불가 — {data['error']}"
    lines = ["📊 claude 구독 사용량"]
    for lim in data["limits"]:
        pct = lim.get("percent")
        if pct is None:
            continue
        label = KIND_LABELS.get(lim.get("kind"), lim.get("kind", "?"))
        if "{scope}" in label:
            scope = ((lim.get("scope") or {}).get("model") or {}) \
                .get("display_name") or "모델별"
            label = label.format(scope=scope)
        mark = ""
        if lim.get("severity") not in (None, "normal"):
            mark = " ⚠️"
        lines.append(f"{label}: {_bar(pct)} {pct}%"
                     f"{_fmt_reset(lim.get('resets_at'))}{mark}")
    if len(lines) == 1:
        return "사용량 데이터 없음"
    lines.append("(codex 한도 조회는 미지원)")
    return "\n".join(lines)
