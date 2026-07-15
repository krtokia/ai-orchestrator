"""정책 계층 (§20) — 사용자가 md로 거는 커스텀 제약.

두 층으로 나뉜다:
- 하드 게이트: spec-first 토글이 ON이면 사용자 진입점(`/add`·오퍼레이터 add_task)의
  구현 직행을 계획으로 강제한다 — 판정은 telegram 핸들러가 결정적으로 한다
  (add_task = "지금 구현 시작"이니 계획 승인 게이트 앞으로 돌린다). 이 파일은
  토글 상태만 알려주고, 전환 자체는 messengers 쪽 코드가 수행한다.
- 소프트 제약: `policies.d/*.md`를 에이전트 프로토콜에 주입한다. 내용(명세서에
  무엇이 들어가야 하는가 등)은 판단 영역이라 프로즈로 둔다. 지금은 플래너에만
  주입하며, `agent` 인자는 나중에 작업자·리뷰어별 분기를 열어두기 위한 훅이다.

usage.d·models.d와 같은 드롭인 모음집 패턴: 파일 하나 = 정책 하나. 특정 정책을
끄려면 파일을 `policies.d/disabled/`로 옮긴다(하위 폴더는 스캔 안 함). spec-first
게이트는 별개로 `/policy on|off`(DB settings 런타임 토글)로 켜고 끈다.
"""

from pathlib import Path


def spec_first_on(cfg, db) -> bool:
    """spec-first 게이트 상태 — 런타임 토글(/policy, DB settings)이 우선,
    없으면 설정 기본값(policies.spec_first_default, 기본 off)."""
    v = db.get_setting("spec_first")
    if v is not None:
        return v == "on"
    return bool(cfg.policies.get("spec_first_default"))


def _policies_dir(cfg) -> Path:
    """제약 md 모음집 경로. 상대 경로는 설정 파일 위치 기준 (다른 경로 규칙과 동일)."""
    d = Path(cfg.policies.get("dir") or "policies.d").expanduser()
    if not d.is_absolute():
        base = cfg.source.parent if cfg.source else Path.cwd()
        d = base / d
    return d


def active_policies(cfg, agent: str = "planner") -> str:
    """활성 정책 md들을 이어붙여 반환 (없으면 빈 문자열).

    현재는 `agent`와 무관하게 policies.d 최상위의 *.md를 모두 플래너에 주입한다.
    `agent` 인자는 향후 정책별 대상 지정(플래너/작업자/리뷰어)을 위한 자리다."""
    d = _policies_dir(cfg)
    if not d.is_dir():
        return ""
    texts = []
    for f in sorted(d.glob("*.md")):
        try:
            body = f.read_text().strip()
        except OSError:
            continue
        if body:
            texts.append(body)
    return "\n\n".join(texts)


def active_policy_names(cfg) -> list[str]:
    """활성 정책 파일 이름 목록 (/policy 상태 표시용)."""
    d = _policies_dir(cfg)
    if not d.is_dir():
        return []
    return [f.stem for f in sorted(d.glob("*.md")) if f.read_text().strip()]


def planner_block(cfg) -> str:
    """플래너 프로토콜에 끼울 제약 블록 (활성 정책이 없으면 빈 문자열)."""
    pol = active_policies(cfg, "planner")
    if not pol:
        return ""
    return ("--- USER CONSTRAINTS (hard requirements for this plan) ---\n"
            f"{pol}\n"
            "The plan and every spec you produce MUST satisfy the constraints"
            " above. If any constraint is not yet decidable from the goal,"
            " interview the user until it is.\n\n")
