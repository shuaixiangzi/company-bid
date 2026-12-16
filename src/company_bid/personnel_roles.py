"""Shared canonical contract-to-personnel role normalization, hierarchy matching, and guards.

Pure-Python module with zero database dependency so backend sync, AI enricher,
PostgreSQL retrieval, and offline bid-writing PackageIndex all enforce identical rules.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Literal

RoleCategory = Literal["project_manager", "technical_lead", "specialist", "participant"]
BindingStatus = Literal["confirmed", "ambiguous", "unlinked", "external_ignored"]
EvidenceSource = Literal["document_attested", "manual_claimed"]

VALID_ROLE_CATEGORIES: frozenset[str] = frozenset({
    "project_manager",
    "technical_lead",
    "specialist",
    "participant",
})
VALID_BINDING_STATUSES: frozenset[str] = frozenset({
    "confirmed",
    "ambiguous",
    "unlinked",
    "external_ignored",
})
VALID_EVIDENCE_SOURCES: frozenset[str] = frozenset({
    "document_attested",
    "manual_claimed",
})

ROLE_CATEGORY_LABELS_ZH: dict[str, str] = {
    "project_manager": "项目负责人",
    "technical_lead": "技术负责人",
    "specialist": "专项岗位",
    "participant": "项目参与人",
}

BINDING_STATUS_LABELS_ZH: dict[str, str] = {
    "confirmed": "已绑定",
    "ambiguous": "重名待选",
    "unlinked": "未建档待选",
    "external_ignored": "非本司忽略",
}

EVIDENCE_SOURCE_LABELS_ZH: dict[str, str] = {
    "document_attested": "原件载明",
    "manual_claimed": "人工认领",
}

# Commercial signatories / sales reps must NEVER be auto-treated as project managers.
_NON_TECHNICAL_SIGNATORY_RE = re.compile(
    r"(?:业务员|销售|商务(?:代表|经办|经理|联系人)?|经办人|委托代理人|授权(?:委托)?代表|"
    r"签约代表|法定代表人|法人代表|甲方(?:代表|联系人|经办)|采购(?:人|方)代表|联系人)"
)

_PM_ROLE_RE = re.compile(
    r"(?:项目经理|项目负责人|项目总负责|项目总代|总负责人|施工项目经理|工程负责人|(?<![a-z])pm(?![a-z]))",
    re.IGNORECASE,
)
_TECH_LEAD_ROLE_RE = re.compile(
    r"(?:技术负责人|项目总工|总工程师|设计负责人|技术总负责|技术主管|主设)"
)
_SPECIALIST_ROLE_RE = re.compile(
    r"(?:安全(?:员|负责人|总监|主管)|质量(?:员|负责人|主管)|质检|施工员|材料员|资料员|"
    r"预算员|造价(?:师|员)|检测(?:负责人|工程师|员)|阴保(?:工程师|负责人|专工)|"
    r"电气(?:工程师|负责人)|防腐(?:工程师|负责人)|现场(?:工程师|主管)|专职|工程师|主检)"
)
_PARTICIPANT_ROLE_RE = re.compile(
    r"(?:参与|成员|团队|组员|验收签字|施工人员|技术人员|主要人员|配合)"
)


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def is_non_technical_signatory_role(role_text: str | None) -> bool:
    """Return True when a role label is a commercial/legal signatory rather than project delivery staff."""
    raw = _norm(role_text)
    if not raw:
        return False
    if _PM_ROLE_RE.search(raw) or _TECH_LEAD_ROLE_RE.search(raw):
        return False
    return bool(_NON_TECHNICAL_SIGNATORY_RE.search(raw))


def normalize_personnel_role_category(
    role_name: str | None = None,
    explicit_category: str | None = None,
) -> tuple[RoleCategory, str]:
    """Normalize a free-form role label into (canonical_category, display_role_name)."""
    raw_name = _norm(role_name)
    raw_cat = _norm(explicit_category).lower()

    if raw_cat in VALID_ROLE_CATEGORIES:
        category: RoleCategory = raw_cat  # type: ignore[assignment]
        display = raw_name or ROLE_CATEGORY_LABELS_ZH[category]
        return category, display[:80]

    if raw_name:
        if _PM_ROLE_RE.search(raw_name):
            return "project_manager", raw_name[:80]
        if _TECH_LEAD_ROLE_RE.search(raw_name):
            return "technical_lead", raw_name[:80]
        if _SPECIALIST_ROLE_RE.search(raw_name):
            return "specialist", raw_name[:80]
        if _PARTICIPANT_ROLE_RE.search(raw_name):
            return "participant", raw_name[:80]
        return "participant", raw_name[:80]

    return "project_manager", ROLE_CATEGORY_LABELS_ZH["project_manager"]


def parse_required_role(required_role: str | None) -> tuple[str | None, str]:
    """Parse a search filter `person_role` into (canonical_category_or_None_for_any, raw_keyword).

    Returns:
      - (None, "") for "any" / "参与" / "" -> matches all 4 delivery role categories.
      - ("project_manager", raw) -> matches ONLY project_manager.
      - ("technical_lead", raw) -> matches ONLY technical_lead.
      - ("specialist", raw) -> matches specialist (and if raw has specific title like 安全员, requires match).
      - ("participant", raw) -> matches ALL 4 categories (downward compatibility: PM/TechLead/Specialist all participated!).
    """
    raw = _norm(required_role)
    if not raw:
        return None, ""
    low = raw.lower()
    if low in {"any", "all", "任意", "不限", "不限岗位", "参与", "参与过", "项目参与人", "participant"}:
        return "participant", ""
    if low in {"project_manager", "pm"} or _PM_ROLE_RE.search(raw):
        return "project_manager", raw
    if low in {"technical_lead", "tech_lead"} or _TECH_LEAD_ROLE_RE.search(raw):
        return "technical_lead", raw
    if low == "specialist" or raw in {"专项", "专项岗位"}:
        return "specialist", ""
    if _SPECIALIST_ROLE_RE.search(raw):
        return "specialist", raw
    if _PARTICIPANT_ROLE_RE.search(raw):
        return "participant", ""
    # Unknown specific role keyword -> check against specialist / exact role_name
    return "specialist", raw


def role_matches_requirement(
    actual_category: str | None,
    actual_role_name: str | None,
    required_role: str | None,
) -> bool:
    """Enforce downward-compatible, upward-strict role matching.

    - Requiring `any` / `participant` matches all delivery roles (PM, TechLead, Specialist, Participant).
    - Requiring `project_manager` matches ONLY `project_manager` (participant CANNOT impersonate PM!).
    - Requiring `technical_lead` matches ONLY `technical_lead`.
    - Requiring a specific specialist title (e.g. `安全员`) matches `specialist` whose `role_name` contains it
      (or exact substring match on `role_name`).
    """
    req_cat, req_kw = parse_required_role(required_role)
    act_cat, act_name = normalize_personnel_role_category(actual_role_name, actual_category)
    if req_cat is None or req_cat == "participant":
        return act_cat in VALID_ROLE_CATEGORIES
    if req_cat == "project_manager":
        return act_cat == "project_manager"
    if req_cat == "technical_lead":
        return act_cat == "technical_lead"
    if req_cat == "specialist":
        if not req_kw:
            return act_cat == "specialist"
        act_low = act_name.casefold()
        req_low = req_kw.casefold()
        # Strip trailing 员/师/岗/负责人 suffixes for gentle matching (安全员 <-> 安全负责人)
        core = re.sub(r"(?:负责人|工程师|专工|主管|总监|员|师|岗)$", "", req_low).strip()
        return req_low in act_low or (len(core) >= 2 and core in act_low)
    return False
