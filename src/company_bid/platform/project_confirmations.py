"""Per-project confirmation checklist (personnel assignments, performances, bid params).

Supports two complementary workflows on the exact same structured record:
1. Pre-run optional setup -> merged into frozen ``platform_project_decisions`` so the
   semi-finished run prioritizes verified company groups chosen by the operator.
2. Post-run ``$0`` republish -> deterministically mounts missing selected evidence groups
   from the frozen snapshot, performs conservative empty-slot filling for basic bid
   parameters, and records an auditable confirmation/warning summary in both documents.

Never fabricates qualifications, marks tender requirements satisfied, or calls external models.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime
import json
from pathlib import Path
import re
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..archive_personnel import personnel_fields
from .db import Conflict
from .library_m3 import GroupKey, ShortText, SourceNote, _COMPANY_TIMEZONE, _fmt_fact_val


OpaqueId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
OptionalShortText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=200, pattern=r"^[^\x00-\x1f\x7f]*$"),
]
OptionalNoteText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=600, pattern=r"^[^\x00-\x1f\x7f]*$"),
]

DEFAULT_ROLE_PRESETS = (
    "项目负责人（项目经理）",
    "技术负责人",
    "安全负责人（安全员）",
    "授权委托人",
    "质量负责人",
    "现场施工/检测员",
)

BID_PARAM_LABELS = {
    "package_no": "标段 / 包号",
    "package_name": "标段 / 包名称",
    "authorized_rep": "授权代表姓名",
    "contact_phone": "联系电话",
    "contact_email": "电子邮箱",
    "postal_code": "邮政编码",
    "service_period_note": "工期 / 服务期备注",
    "extra_note": "其他确认说明",
}

_SLOT_LABEL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "package_no": ("包号", "标段号", "标段编号", "分包号"),
    "package_name": ("标段名称", "分包名称", "包件名称"),
    "authorized_rep": ("委托代理人", "授权委托人", "授权代表"),
    "contact_phone": ("联系电话", "联系人电话", "电话", "手机"),
    "contact_email": ("电子邮箱", "电子邮件", "邮箱", "E-mail", "email"),
    "postal_code": ("邮政编码", "邮编"),
}

_BLANK_CELL_RE = re.compile(
    r"^(?:[\s_＿—\-/／]*|【待办(?:-P[0-3])?[:：][^】]{0,60}】|【待补[^】]{0,40}】|\[待补[^\]]{0,40}\])$"
)
_INLINE_BLANK_RE = re.compile(
    r"(?:_{3,}|＿{3,}|【待办(?:-P[0-3])?[:：][^】]{0,60}】|【待补[^】]{0,40}】)"
)
_EXPIRY_WARN_DAYS = 60


def _blank_to_none(val: str | None) -> str | None:
    if val is None:
        return None
    text = val.strip()
    return text or None


class PersonnelAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: ShortText
    group_key: GroupKey
    note: OptionalShortText | None = None

    @model_validator(mode="after")
    def clean_note(self):
        self.note = _blank_to_none(self.note)
        return self


class BidParams(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    package_no: OptionalShortText | None = None
    package_name: OptionalShortText | None = None
    authorized_rep: OptionalShortText | None = None
    contact_phone: OptionalShortText | None = None
    contact_email: OptionalShortText | None = None
    postal_code: OptionalShortText | None = None
    service_period_note: OptionalShortText | None = None
    extra_note: OptionalNoteText | None = None

    @model_validator(mode="after")
    def clean_empty(self):
        for field_name in BID_PARAM_LABELS:
            setattr(self, field_name, _blank_to_none(getattr(self, field_name)))
        return self

    def filled_items(self) -> list[tuple[str, str, str]]:
        out = []
        for key, label in BID_PARAM_LABELS.items():
            val = getattr(self, key)
            if val:
                out.append((key, label, val))
        return out


class ProjectConfirmationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    personnel_assignments: list[PersonnelAssignment] = Field(default_factory=list, max_length=24)
    selected_performance_keys: list[GroupKey] = Field(default_factory=list, max_length=50)
    bid_params: BidParams = Field(default_factory=BidParams)

    @model_validator(mode="after")
    def normalize(self):
        # Deduplicate exact (role, group_key) pairs while preserving order.
        seen_pairs: set[tuple[str, str]] = set()
        dedup_staff: list[PersonnelAssignment] = []
        for item in self.personnel_assignments:
            pair = (item.role, item.group_key)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                dedup_staff.append(item)
        self.personnel_assignments = dedup_staff
        self.selected_performance_keys = list(dict.fromkeys(self.selected_performance_keys))
        return self

    def is_empty(self) -> bool:
        return (
            not self.personnel_assignments
            and not self.selected_performance_keys
            and not self.bid_params.filled_items()
        )


class ProjectConfirmationWrite(ProjectConfirmationPayload):
    expected_revision: int | None = Field(default=None, ge=0, le=2**31 - 1)


def _parse_date_loose(raw: Any) -> date | None:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}", text):
        try:
            y, m = int(text[:4]), int(text[5:7])
            return date(y, m, calendar.monthrange(y, m)[1])
        except ValueError:
            return None
    return None


def _group_materials(materials: list[dict[str, Any]]) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    pers: dict[str, list[dict]] = {}
    perf: dict[str, list[dict]] = {}
    for row in materials:
        gk = row.get("group_key")
        if not gk:
            continue
        cat = row.get("category")
        if cat == "personnel_social_security":
            pers.setdefault(gk, []).append(row)
        elif cat == "performance_contract":
            perf.setdefault(gk, []).append(row)
    return pers, perf


def _collect_bool_flag(rows: list[dict[str, Any]], key: str, role_keywords: tuple[str, ...]) -> bool:
    for row in rows:
        sf = row.get("structured_facts") or {}
        if sf.get(key) is True:
            return True
        page_role = str(sf.get("page_role") or "")
        name = str(row.get("name") or "")
        if any(kw in page_role or kw in name for kw in role_keywords):
            return True
    return False


def _first_fact(rows: list[dict[str, Any]], key: str) -> Any:
    for row in rows:
        sf = row.get("structured_facts") or {}
        val = sf.get(key)
        if val not in (None, "", []):
            return val
    return None


def _unique_facts(rows: list[dict[str, Any]], key: str) -> list[str]:
    out: list[str] = []
    for row in rows:
        sf = row.get("structured_facts") or {}
        val = sf.get(key)
        if isinstance(val, list):
            for item in val:
                s = str(item).strip()
                if s and s not in out:
                    out.append(s)
        elif val not in (None, ""):
            s = str(val).strip()
            if s and s not in out:
                out.append(s)
    return out


def evaluate_confirmation(
    payload: ProjectConfirmationPayload,
    materials: list[dict[str, Any]],
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Resolve archive metadata and deterministic health warnings ($0, read-only)."""
    ref_day = today or datetime.now(_COMPANY_TIMEZONE).date()
    pers_map, perf_map = _group_materials(materials)
    warnings: list[dict[str, str]] = []
    resolved_personnel: list[dict[str, Any]] = []
    resolved_performances: list[dict[str, Any]] = []

    roles_by_person: dict[str, list[str]] = {}
    for assign in payload.personnel_assignments:
        roles_by_person.setdefault(assign.group_key, []).append(assign.role)

    for assign in payload.personnel_assignments:
        rows = pers_map.get(assign.group_key) or []
        active_rows = [r for r in rows if r.get("status") == "active"]
        target_rows = active_rows or rows
        title = (
            (target_rows[0].get("group_title") if target_rows else None)
            or _first_fact(target_rows, "person_name")
            or assign.group_key
        )
        p_status = personnel_fields([r.get("structured_facts") or {} for r in target_rows]) if target_rows else {}
        certs = _unique_facts(target_rows, "certificate_name")
        majors = _unique_facts(target_rows, "registered_major")
        levels = _unique_facts(target_rows, "certificate_level")
        has_ss = _collect_bool_flag(active_rows, "has_social_security", ("社保",))
        has_lc = _collect_bool_flag(active_rows, "has_labor_contract", ("劳动合同",))
        item_warnings: list[dict[str, str]] = []

        def _add_pw(severity: Literal["high", "warning", "info"], code: str, message: str):
            entry = {
                "severity": severity,
                "scope": "personnel",
                "target_key": assign.group_key,
                "target_label": f"{assign.role} · {title}",
                "code": code,
                "message": message,
            }
            item_warnings.append(entry)
            warnings.append(entry)

        if not rows:
            _add_pw("high", "group_missing", f"未在公司档案中找到人员套包（{assign.group_key}）。")
        elif not active_rows:
            _add_pw("high", "group_inactive", f"「{title}」套包内无已启用资料，请先核对或更换人选。")
        else:
            emp = p_status.get("employment_status") or "unknown"
            disp = p_status.get("dispatch_status") or "unknown"
            cur_proj = p_status.get("current_project")
            avail = p_status.get("available_after")
            if emp == "resigned":
                _add_pw("high", "person_resigned", f"「{title}」已标记离职，禁止拟派。")
            elif disp == "assigned":
                detail = "、".join(
                    p for p in (f"项目：{cur_proj}" if cur_proj else "", f"预计释放：{avail}" if avail else "") if p
                )
                avail_dt = _parse_date_loose(avail)
                overdue = "（已过预计释放日期，请核实是否可释放）" if avail_dt and avail_dt < ref_day else ""
                _add_pw("warning", "person_assigned", f"「{title}」当前标记在建占用{f'（{detail}）' if detail else ''}{overdue}。")
            elif disp == "restricted":
                _add_pw("warning", "person_restricted", f"「{title}」当前标记暂不可派，请核对原因。")

            for row in active_rows:
                vt = _parse_date_loose(row.get("valid_through"))
                if vt is None:
                    continue
                delta = (vt - ref_day).days
                if delta < 0:
                    _add_pw("high", "cert_expired", f"「{title}」的《{row.get('name', '证件')}》已于 {vt.isoformat()} 过期。")
                elif delta <= _EXPIRY_WARN_DAYS:
                    _add_pw("warning", "cert_expiring", f"「{title}」的《{row.get('name', '证件')}》将于 {vt.isoformat()} 到期（剩余 {delta} 天）。")

            if not has_ss:
                _add_pw("info", "missing_social_security", f"「{title}」档案未标注社保证明，请核对原件。")
            if not has_lc:
                _add_pw("info", "missing_labor_contract", f"「{title}」档案未标注劳动合同，请核对原件。")

        person_name_fact = _first_fact(target_rows, "person_name")
        short_name = _short_person_name(str(person_name_fact) if person_name_fact else str(title))
        resolved_personnel.append({
            "role": assign.role,
            "group_key": assign.group_key,
            "group_id": f"library-group-personnel_social_security-{assign.group_key}",
            "title": title,
            "person_name": short_name,
            "note": assign.note,
            "active_count": len(active_rows),
            "employment_status": p_status.get("employment_status") or "unknown",
            "dispatch_status": p_status.get("dispatch_status") or "unknown",
            "employment_label": str(_fmt_fact_val("employment_status", p_status.get("employment_status"))),
            "dispatch_label": str(_fmt_fact_val("dispatch_status", p_status.get("dispatch_status"))),
            "current_project": p_status.get("current_project"),
            "available_after": p_status.get("available_after"),
            "certificates": certs[:6],
            "registered_majors": majors[:4],
            "certificate_levels": levels[:4],
            "has_social_security": has_ss,
            "has_labor_contract": has_lc,
            "warnings": item_warnings,
        })

    for gk, assigned_roles in roles_by_person.items():
        if len(assigned_roles) > 1:
            rows = pers_map.get(gk) or []
            label = (rows[0].get("group_title") if rows else None) or gk
            warnings.append({
                "severity": "info",
                "scope": "personnel",
                "target_key": gk,
                "target_label": label,
                "code": "person_multi_role",
                "message": f"「{label}」同时兼任 {'、'.join(assigned_roles)}，请核对招标文件是否允许兼任。",
            })

    for gk in payload.selected_performance_keys:
        rows = perf_map.get(gk) or []
        active_rows = [r for r in rows if r.get("status") == "active"]
        target_rows = active_rows or rows
        title = (target_rows[0].get("group_title") if target_rows else None) or gk
        client_name = _first_fact(target_rows, "client_name")
        signed_year = _first_fact(target_rows, "signed_year")
        amount_wan = _first_fact(target_rows, "contract_amount_wan")
        pm_name = _first_fact(target_rows, "project_manager_name")
        has_stamp = _collect_bool_flag(active_rows, "has_contract_stamp", ("签章", "盖章", "签署页"))
        has_invoice = _collect_bool_flag(active_rows, "has_invoice", ("发票",))
        has_acceptance = _collect_bool_flag(active_rows, "has_acceptance", ("验收",))
        item_warnings = []

        def _add_fw(severity: Literal["high", "warning", "info"], code: str, message: str):
            entry = {
                "severity": severity,
                "scope": "performance",
                "target_key": gk,
                "target_label": title,
                "code": code,
                "message": message,
            }
            item_warnings.append(entry)
            warnings.append(entry)

        if not rows:
            _add_fw("high", "group_missing", f"未在公司档案中找到业绩套包（{gk}）。")
        elif not active_rows:
            _add_fw("high", "group_inactive", f"业绩「{title}」内无已启用资料。")
        else:
            missing_proofs = [
                lbl for ok, lbl in ((has_stamp, "合同签章"), (has_invoice, "发票"), (has_acceptance, "验收报告")) if not ok
            ]
            if missing_proofs:
                _add_fw("info", "missing_proofs", f"业绩「{title}」档案未标注{'、'.join(missing_proofs)}，请核对原件。")

        resolved_performances.append({
            "group_key": gk,
            "group_id": f"library-group-performance_contract-{gk}",
            "title": title,
            "active_count": len(active_rows),
            "client_name": client_name,
            "signed_year": signed_year,
            "contract_amount_wan": amount_wan,
            "project_manager_name": pm_name,
            "has_contract_stamp": has_stamp,
            "has_invoice": has_invoice,
            "has_acceptance": has_acceptance,
            "warnings": item_warnings,
        })

    sev_rank = {"high": 0, "warning": 1, "info": 2}
    warnings.sort(key=lambda w: (sev_rank.get(w["severity"], 9), w["scope"], w["target_label"]))
    return {
        "resolved": {
            "personnel": resolved_personnel,
            "performances": resolved_performances,
        },
        "warnings": warnings,
    }


def confirmation_to_decisions(
    payload: ProjectConfirmationPayload,
    materials: list[dict[str, Any]],
    tender_sha256: str,
    *,
    existing_decisions: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Convert non-empty project confirmation into verified ``platform_project_decisions`` format."""
    decisions: list[dict[str, str]] = [dict(row) for row in (existing_decisions or [])]
    used_ids = {row["id"] for row in decisions if isinstance(row, dict) and "id" in row}

    def _add(dec_id: str, statement: str) -> None:
        key = dec_id
        seq = 2
        while key in used_ids:
            key = f"{dec_id}_{seq}"
            seq += 1
        used_ids.add(key)
        decisions.append({"id": key, "statement": statement})

    if not payload.is_empty():
        evaluated = evaluate_confirmation(payload, materials)
        for idx, person in enumerate(evaluated["resolved"]["personnel"], 1):
            if person["active_count"] == 0:
                continue
            note = f"；备注：{person['note']}" if person.get("note") else ""
            status_note = f"（当前档案状态：{person['employment_label']}·{person['dispatch_label']}）"
            _add(
                f"confirm_person_{idx:02d}",
                f"经办人本项目预选拟派人员：【{person['role']}】拟选「{person['title']}」"
                f"（档案套包 {person['group_id']}）{status_note}{note}。"
                "请优先核验其冻结原件并挂载其证明图片；原件未载明的字段仍保持对应【待办-P1/P2：...】标签，不得编造。",
            )
        for idx, perf in enumerate(evaluated["resolved"]["performances"], 1):
            if perf["active_count"] == 0:
                continue
            meta = []
            if perf.get("client_name"):
                meta.append(f"业主：{perf['client_name']}")
            if perf.get("signed_year"):
                meta.append(f"年份：{perf['signed_year']}")
            if perf.get("contract_amount_wan") is not None:
                meta.append(f"金额：{perf['contract_amount_wan']}万元")
            meta_txt = f"（{'，'.join(meta)}）" if meta else ""
            _add(
                f"confirm_perf_{idx:02d}",
                f"经办人本项目预选业绩：「{perf['title']}」{meta_txt}"
                f"（档案套包 {perf['group_id']}）。请优先核验原件并挂载证明图片。",
            )
        for key, label, val in payload.bid_params.filled_items():
            _add(
                f"confirm_param_{key}",
                f"经办人确认本次项目投标基础参数：{label}为「{val}」。",
            )

    if not decisions:
        return None
    return {"tender_sha256": tender_sha256, "decisions": decisions}


_ROLE_HEADER_KEYWORDS = ("拟任岗位", "拟派岗位", "岗位", "职务", "角色", "拟担任")
_NAME_HEADER_KEYWORDS = ("姓名", "人员姓名", "拟派人员", "拟任人员", "人选")
_CERT_HEADER_KEYWORDS = ("证书", "资质", "执业", "资格", "职称")
_NOTE_HEADER_KEYWORDS = ("备注", "说明")

_AUTH_PERSON_RE = re.compile(
    r"【([^】]+)】拟选「([^」]+)」（档案套包\s+(library-group-personnel_social_security-([a-z0-9][a-z0-9_-]*))）"
)
_CAPTION_PREFIX_RE = re.compile(r"^((?:[0-9]+(?:\.[0-9]+)*-[0-9]+|序号\s*[0-9]+|[0-9]+[\.、]))\s*")
_PERF_CONTEXT_HINTS = ("合同金额", "业主", "采购单位", "验收报告", "中标通知书", "签订年份")
_CERT_PROSE_HINTS = ("Cert", "证书", "职称", "建造师", "编号", "CP1", "CP2", "CP3", "CP4")

_ROLE_CANON_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pm", ("项目负责人", "项目经理")),
    ("tech", ("技术负责人", "总工", "技术主管")),
    ("safety", ("安全负责人", "安全员", "专职安全员", "专职安全生产管理人员", "HSE负责人")),
    ("auth_rep", ("授权委托人", "委托代理人", "授权代表")),
    ("quality", ("质量负责人", "质检员", "质量主管")),
)


def _short_person_name(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.split(r"\s*[·•|/]\s*", text, maxsplit=1)[0].strip()
    text = re.sub(r"[（(][^）)]*(?:人员|资质|档案|社保|证件)[^）)]*[）)]$", "", text).strip()
    return text or str(raw or "").strip()


def _short_role_label(role: str) -> str:
    text = str(role or "").strip()
    return re.sub(r"[（(][^）)]*[）)]$", "", text).strip() or text


def _normalize_role(role: str) -> str:
    compact = re.sub(r"[\s:：*()（）【】\[\]_/、·-]+", "", str(role or ""))
    return compact.casefold()


def _role_canon(role: str) -> str | None:
    compact = _normalize_role(role)
    if not compact:
        return None
    for canon, aliases in _ROLE_CANON_GROUPS:
        if any(alias.casefold() in compact for alias in aliases):
            return canon
    return None


def _caption_matches_role(caption: str, role: str) -> bool:
    head = re.split(r"[:：]", str(caption or ""), maxsplit=1)[0]
    m = re.search(r"[（(]([^）)]*)[）)]", head)
    if m and _roles_match(m.group(1), role):
        return True
    return _roles_match(head, role)


def _roles_match(role_a: str, role_b: str) -> bool:
    na, nb = _normalize_role(role_a), _normalize_role(role_b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    ca, cb = _role_canon(role_a), _role_canon(role_b)
    return ca is not None and ca == cb


def _manifest_person_facts(manifest_obj: dict[str, Any], group_id: str, resolved_entry: dict[str, Any]) -> dict[str, Any]:
    """Build strictly source-bound person facts from frozen manifest evidence + resolved snapshot."""
    evidence_rows = [
        e for e in (manifest_obj.get("evidence") or [])
        if isinstance(e, dict) and e.get("group_id") == group_id
    ]
    group_row = next(
        (g for g in (manifest_obj.get("groups") or []) if isinstance(g, dict) and g.get("group_id") == group_id),
        None,
    )
    page_count = len((group_row or {}).get("evidence_ids") or evidence_rows) or int(resolved_entry.get("active_count") or 0)
    certs: list[str] = []
    cert_nos: list[str] = []
    majors: list[str] = []
    person_name = str(resolved_entry.get("person_name") or "").strip()
    has_ss = bool(resolved_entry.get("has_social_security"))
    has_lc = bool(resolved_entry.get("has_labor_contract"))

    for ev in evidence_rows:
        sf = ev.get("structured_facts") or {}
        if not isinstance(sf, dict):
            continue
        if not person_name and sf.get("person_name"):
            person_name = _short_person_name(str(sf["person_name"]))
        cno = sf.get("certificate_no")
        if isinstance(cno, str) and cno.strip() and cno.strip() not in cert_nos:
            cert_nos.append(cno.strip())
        cn = sf.get("certificate_name")
        if isinstance(cn, str) and cn.strip():
            label = cn.strip()
            lvl = str(sf.get("certificate_level") or "").strip()
            if lvl and lvl not in label and any(tok in label for tok in ("安全生产考核", "注册", "C类", "B类")):
                label = f"{label}（{lvl}）"
            if label not in certs:
                certs.append(label)
        rm = sf.get("registered_major")
        if isinstance(rm, str) and rm.strip() and rm.strip() not in majors:
            majors.append(rm.strip())
        pr = str(sf.get("page_role") or "")
        if sf.get("has_social_security") is True or "社保" in pr:
            has_ss = True
        if sf.get("has_labor_contract") is True or "劳动合同" in pr:
            has_lc = True

    for cn in (resolved_entry.get("certificates") or []):
        s = str(cn).strip()
        if s and not any(s in existing for existing in certs):
            certs.append(s)
    for rm in (resolved_entry.get("registered_majors") or []):
        s = str(rm).strip()
        if s and s not in majors:
            majors.append(s)
    cno = resolved_entry.get("certificate_no")
    if isinstance(cno, str) and cno.strip() and cno.strip() not in cert_nos:
        cert_nos.append(cno.strip())
    if not person_name:
        person_name = _short_person_name(resolved_entry.get("title") or (group_row or {}).get("title") or resolved_entry.get("group_key"))

    cert_text = "；".join(certs) if certs else "档案未标注，请核对原件"
    if majors:
        cert_text += f"（注册专业：{'、'.join(majors)}）"
    missing_docs = [lbl for ok, lbl in ((has_ss, "社保缴费证明"), (has_lc, "劳动合同")) if not ok]
    missing_suffix = f"；本次库内未见{'、'.join(missing_docs)}" if missing_docs else ""
    return {
        "person_name": person_name,
        "certs": certs,
        "majors": majors,
        "cert_text": cert_text,
        "certificate_no": cert_nos[0] if len(cert_nos) == 1 else None,
        "page_count": page_count,
        "missing_suffix": missing_suffix,
    }


def _prior_role_assignments(manifest_obj: dict[str, Any], prev_meta: dict[str, Any] | None) -> list[dict[str, str]]:
    """Recover previous (role, group_key, group_id, person_name) from prior confirmed_summary or frozen authorizations."""
    if isinstance(prev_meta, dict) and isinstance(prev_meta.get("role_assignments"), list) and prev_meta["role_assignments"]:
        out = []
        for entry in prev_meta["role_assignments"]:
            if isinstance(entry, dict) and entry.get("role") and entry.get("group_id"):
                out.append({
                    "role": str(entry["role"]),
                    "group_key": str(entry.get("group_key") or ""),
                    "group_id": str(entry["group_id"]),
                    "person_name": _short_person_name(entry.get("person_name") or entry.get("title")),
                })
        if out:
            return out

    auth_ref = manifest_obj.get("authorizations")
    auth_rows: list[dict[str, Any]] = []
    if isinstance(auth_ref, list):
        auth_rows = auth_ref
    elif isinstance(auth_ref, dict) and isinstance(auth_ref.get("path"), str):
        try:
            loaded = json.loads(Path(auth_ref["path"]).read_text(encoding="utf-8-sig"))
            if isinstance(loaded, list):
                auth_rows = loaded
        except (OSError, ValueError, TypeError):
            auth_rows = []
    out = []
    for row in auth_rows:
        if not isinstance(row, dict):
            continue
        stmt = str(row.get("statement") or "")
        m = _AUTH_PERSON_RE.search(stmt)
        if m:
            role_txt, title_txt, gid, gk = m.groups()
            out.append({
                "role": role_txt.strip(),
                "group_key": gk.strip(),
                "group_id": gid.strip(),
                "person_name": _short_person_name(title_txt),
            })
    return out


def _detect_personnel_table_cols(header_row: list[Any]) -> tuple[int, int, int | None, int | None] | None:
    role_col = name_col = cert_col = note_col = None
    for idx, cell in enumerate(header_row):
        if not isinstance(cell, str):
            continue
        lbl = re.sub(r"[\s:：*()（）【】]+", "", cell)
        if not lbl or len(lbl) > 20:
            continue
        if role_col is None and any(kw in lbl for kw in _ROLE_HEADER_KEYWORDS):
            role_col = idx
        elif name_col is None and any(kw in lbl for kw in _NAME_HEADER_KEYWORDS):
            name_col = idx
        elif cert_col is None and any(kw in lbl for kw in _CERT_HEADER_KEYWORDS):
            cert_col = idx
        elif note_col is None and any(kw in lbl for kw in _NOTE_HEADER_KEYWORDS):
            note_col = idx
    if role_col is None or name_col is None or role_col == name_col:
        return None
    return role_col, name_col, cert_col, note_col


def _build_group_caption(old_caption: str, role: str, facts: dict[str, Any]) -> str:
    prefix_match = _CAPTION_PREFIX_RE.match(old_caption.strip())
    prefix = f"{prefix_match.group(1)} " if prefix_match else ""
    short_role = _short_role_label(role)
    certs_brief = "、".join(facts["certs"][:4]) if facts["certs"] else "档案证明原件"
    page_txt = f"库内 {facts['page_count']} 页{facts['missing_suffix']}" if facts["page_count"] else "原件请核对"
    return f"{prefix}{facts['person_name']}（拟派{short_role}）：{certs_brief}（{page_txt}）"


def _fill_source_table_placeholders(fills: list[Any], param_values: dict[str, str]) -> int:
    if not param_values or not isinstance(fills, list):
        return 0
    active_pairs = [(k, v, _SLOT_LABEL_KEYWORDS[k]) for k, v in param_values.items() if k in _SLOT_LABEL_KEYWORDS and v]
    if not active_pairs:
        return 0
    filled = 0
    for item in fills:
        if not isinstance(item, list) or len(item) < 3 or not isinstance(item[2], str):
            continue
        cell_text = item[2].strip()
        if not _BLANK_CELL_RE.fullmatch(cell_text) or not cell_text.startswith("【"):
            continue
        for _key, val, keywords in active_pairs:
            if any(kw in cell_text for kw in keywords):
                item[2] = val
                filled += 1
                break
    return filled


def _conservative_slot_fill(blocks: list[dict[str, Any]], param_values: dict[str, str]) -> int:
    """Fill ONLY explicit empty/placeholder slots whose adjacent label unambiguously matches a confirmed param."""
    if not param_values:
        return 0
    active_pairs = [(k, v, _SLOT_LABEL_KEYWORDS[k]) for k, v in param_values.items() if k in _SLOT_LABEL_KEYWORDS and v]
    if not active_pairs:
        return 0
    filled = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "source_table" and isinstance(block.get("fills"), list):
            filled += _fill_source_table_placeholders(block["fills"], param_values)
        elif btype == "table" and isinstance(block.get("rows"), list):
            rows = block["rows"]
            for row in rows:
                if not isinstance(row, list) or len(row) < 2:
                    continue
                for col_idx in range(len(row) - 1):
                    label_cell = row[col_idx]
                    val_cell = row[col_idx + 1]
                    if not isinstance(label_cell, str) or not isinstance(val_cell, str):
                        continue
                    compact_lbl = re.sub(r"[\s:：*()（）]+", "", label_cell)
                    if not compact_lbl or len(compact_lbl) > 16:
                        continue
                    if not _BLANK_CELL_RE.fullmatch(val_cell.strip()):
                        continue
                    for _key, value, keywords in active_pairs:
                        if any(compact_lbl == kw or compact_lbl.endswith(kw) for kw in keywords):
                            row[col_idx + 1] = value
                            filled += 1
                            break
        elif btype == "p" and isinstance(block.get("text"), str):
            text = block["text"]
            for sep in ("：", ":"):
                if sep not in text:
                    continue
                head, tail = text.split(sep, 1)
                compact_head = re.sub(r"[\s*()（）]+", "", head)
                if not compact_head or len(compact_head) > 16:
                    continue
                matched_val = None
                for _key, value, keywords in active_pairs:
                    if any(compact_head == kw or compact_head.endswith(kw) for kw in keywords):
                        matched_val = value
                        break
                if matched_val and _BLANK_CELL_RE.fullmatch(tail.strip()):
                    block["text"] = f"{head}{sep}{matched_val}"
                    filled += 1
                    break
                if matched_val and _INLINE_BLANK_RE.fullmatch(tail.strip()):
                    block["text"] = f"{head}{sep}{matched_val}"
                    filled += 1
                    break
    return filled


_HISTORY_WORDS = ("历史", "业绩", "已完", "合同", "履历")
_LIVE_CONTRACT_REF_RE = re.compile(
    r"劳动合同|(?:缺少|缺失|未见|未提供|未签|无|缺)合同(?:提醒|证明|原件|复印件|扫描件)?"
)
_NONHISTORY_GUARD_WORDS = (
    "签字", "签名", "签署", "盖章", "公章", "授权委托书", "法定代表人",
    "项目名称", "工程名称", "项目名", "标段名称",
)
_CERT_NO_HEADER_WORDS = ("证书编号", "证书号", "证号", "注册号", "执业证号")
_CERT_PHRASE_RE = re.compile(r"(证书编号|证书号|执业证号|注册号|证号)(\s*[:：]?\s*)([A-Za-z0-9][A-Za-z0-9\-_/]{2,})")
_PENDING_PREFIX = "【待办-P1：核对"


def _has_word(text: str, words: tuple[str, ...]) -> bool:
    return any(w in str(text or "") for w in words)


def _has_history_word(text: str) -> bool:
    """History check that ignores live labor-contract proof/reminder phrases."""
    cleaned = _LIVE_CONTRACT_REF_RE.sub("", str(text or ""))
    return _has_word(cleaned, _HISTORY_WORDS)


def _is_pending(value: Any) -> bool:
    return _PENDING_PREFIX in str(value or "")


def _pending_cert(name: str) -> str:
    return f"{_PENDING_PREFIX}{name}证书编号】"


def _pending_evidence(role: str, name: str) -> str:
    who = f"{_short_role_label(role)}{name}" if role else str(name or "拟派人员")
    return f"{_PENDING_PREFIX}拟派{who}证明原件】"


def _role_in_text(role: str, text: str) -> bool:
    norm = _normalize_role(text)
    if not norm:
        return False
    short = _normalize_role(_short_role_label(role))
    if short and short in norm:
        return True
    canon = _role_canon(role)
    if canon:
        for c, aliases in _ROLE_CANON_GROUPS:
            if c == canon:
                return any(_normalize_role(a) in norm for a in aliases)
    return False


def _identifier_in_text(token: str, text: str) -> bool:
    if not token:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])", text))


def _group_hits(text: str, swaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        sw for sw in swaps
        if _identifier_in_text(str(sw.get("old_group_id") or ""), text)
        or _identifier_in_text(str(sw.get("old_group_key") or ""), text)
    ]


def _simultaneous_replace(text: str, mapping: dict[str, str]) -> str:
    keys = [k for k in mapping if k]
    if not keys:
        return text
    pat = re.compile("|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True)))
    return pat.sub(lambda m: mapping[m.group(0)], text)


def _replace_identifiers(text: str, mapping: dict[str, str]) -> str:
    keys = [k for k in mapping if k]
    if not keys:
        return text
    alt = "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True))
    pat = re.compile(rf"(?<![A-Za-z0-9_-])(?:{alt})(?![A-Za-z0-9_-])")
    return pat.sub(lambda m: mapping[m.group(0)], text)


def _rewrite_text(
    text: str, context: str, swaps: list[dict[str, Any]], allow_orphan_cert: bool = False,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    if not isinstance(text, str) or not text.strip() or not swaps:
        return text, [], []
    if _has_history_word(text) or _has_word(text, _NONHISTORY_GUARD_WORDS):
        return text, [], []
    role_hits = [sw for sw in swaps if _role_in_text(sw["role"], text) or (context and _role_in_text(sw["role"], context))]
    group_hits = _group_hits(text, swaps)
    applicable: list[dict[str, Any]] = []
    for sw in role_hits + group_hits:
        if all(sw is not x for x in applicable):
            applicable.append(sw)
    reasons: list[str] = []
    applied: list[dict[str, Any]] = []
    if not applicable:
        for sw in swaps:
            if sw.get("old_name") and sw["old_name"] in text:
                reasons.append(f"「{sw['old_name']}」未绑定明确拟派岗位或唯一旧组，已保留原文")
        if allow_orphan_cert and _CERT_PHRASE_RE.search(text):
            reasons.append("证号无法确定归属，未自动改写，已保留原文待核")
        return text, reasons, []
    names: dict[str, str] = {}
    conflicted_names: set[str] = set()
    ids: dict[str, str] = {}
    conflicted_ids: set[str] = set()
    for sw in applicable:
        old_nm = sw.get("old_name")
        if old_nm and old_nm not in conflicted_names:
            new_nm = sw["new"]["person_name"]
            if old_nm in names and names[old_nm] != new_nm:
                names.pop(old_nm, None)
                conflicted_names.add(old_nm)
            else:
                names[old_nm] = new_nm
        for old, new in (
            (sw.get("old_group_id"), sw["new"].get("group_id")),
            (sw.get("old_group_key"), sw["new"].get("group_key")),
        ):
            if old and new and old not in conflicted_ids:
                if old in ids and ids[old] != new:
                    ids.pop(old, None)
                    conflicted_ids.add(old)
                else:
                    ids[old] = new
    for nm in sorted(conflicted_names):
        if nm in text:
            reasons.append(f"「{nm}」同名对应多个替换去向，已保留原文")
    for old in sorted(conflicted_ids):
        if _identifier_in_text(old, text):
            reasons.append(f"「{old}」对应多个替换去向，已保留原文")
    new_text = _replace_identifiers(_simultaneous_replace(text, names), ids)
    for sw in applicable:
        old_nm = sw.get("old_name")
        if (old_nm and old_nm not in conflicted_names and old_nm in text) or any(
            _identifier_in_text(str(sw.get(k) or ""), text) and str(sw.get(k) or "") not in conflicted_ids
            for k in ("old_group_id", "old_group_key")
        ):
            applied.append(sw)
    if _CERT_PHRASE_RE.search(new_text):
        cert_swaps = role_hits or (group_hits if len(group_hits) == 1 else [])
        if len(cert_swaps) == 1:
            sw = cert_swaps[0]
            cno = sw["new"].get("_facts", {}).get("certificate_no")
            if cno:
                new_text = _CERT_PHRASE_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{cno}", new_text)
            else:
                new_text = _CERT_PHRASE_RE.sub(lambda _m: _pending_cert(sw["new"]["person_name"]), new_text)
                reasons.append(f"「{sw['new']['person_name']}」证书编号无唯一来源，已置待办")
            if all(sw is not x for x in applied):
                applied.append(sw)
        else:
            new_text = _CERT_PHRASE_RE.sub(lambda _m: f"{_PENDING_PREFIX}证书编号】", new_text)
            reasons.append("证号存在多个可能归属，已置待办")
    for sw in swaps:
        if all(sw is not x for x in applicable) and sw.get("old_name") and sw["old_name"] in text:
            reasons.append(f"「{sw['old_name']}」未绑定明确拟派岗位或唯一旧组，已保留原文")
    if new_text != text and not applied and _is_pending(new_text):
        applied = []
    return new_text, reasons, applied


def _iter_live_blocks(blocks: list[Any]):
    heading = ""
    history = False
    heading_stack: list[tuple[int, bool]] = []
    for idx, blk in enumerate(blocks):
        if not isinstance(blk, dict):
            continue
        if blk.get("type") == "heading":
            heading = str(blk.get("text") or "")
            try:
                level = int(blk.get("level"))
            except (TypeError, ValueError):
                level = 1
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            parent_history = heading_stack[-1][1] if heading_stack else False
            history = parent_history or _has_history_word(heading)
            heading_stack.append((level, history))
            continue
        if history:
            continue
        if _has_history_word(f"{blk.get('text') or ''} {blk.get('caption') or ''}"):
            continue
        yield idx, blk, heading


def _row_skipped(row: list[Any]) -> bool:
    text = " ".join(str(c) for c in row if isinstance(c, str))
    return _has_history_word(text) or _has_word(text, _NONHISTORY_GUARD_WORDS)


def _block_location(ch: dict[str, Any], idx: int, blk: dict[str, Any]) -> str:
    num = blk.get("block")
    extra = f"(block={num})" if num is not None else ""
    return f"{ch['role']}/{ch['key']} 第{idx + 1}块{extra}"


def _cert_no_columns(header: list[Any]) -> set[int]:
    out: set[int] = set()
    for idx, cell in enumerate(header):
        if isinstance(cell, str):
            compact = re.sub(r"[\s:：*()（）【】]+", "", cell)
            if any(w in compact for w in _CERT_NO_HEADER_WORDS):
                out.add(idx)
    return out


def _cert_desc_columns(header: list[Any], exclude: set[int]) -> set[int]:
    out: set[int] = set()
    for idx, cell in enumerate(header):
        if idx in exclude or not isinstance(cell, str):
            continue
        if any(w in cell for w in _CERT_HEADER_KEYWORDS):
            out.add(idx)
    return out


def _flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_flatten_text(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_flatten_text(v) for v in value.values())
    return ""


def _convert_to_placeholder(container: dict[str, Any], role: str, name: str, reason: str, loc: str, notes: list[str]) -> None:
    for key in ("group_id", "evidence_id", "evidence_ids"):
        container.pop(key, None)
    container["placeholder"] = _pending_evidence(role, name)
    notes.append(f"{loc}：{reason}")


def _sync_evidence_card(
    blk: dict[str, Any], heading: str, swaps: list[dict[str, Any]], frozen_ids: set[str], loc: str,
) -> tuple[bool, list[str]]:
    headers = blk.get("header_rows") if isinstance(blk.get("header_rows"), list) else []
    cap = str(blk.get("caption") or "")
    head_txt = _flatten_text(headers)
    if _has_history_word(head_txt + " " + cap) or _has_word(head_txt + " " + cap, _NONHISTORY_GUARD_WORDS):
        return False, []
    sel_keys = [k for k in ("group_id", "evidence_ids", "evidence_id", "placeholder") if blk.get(k) not in (None, "", [], {})]
    affected: list[dict[str, Any]] = []
    for sw in swaps:
        role_row = any(isinstance(row, list) and _role_in_text(sw["role"], _flatten_text(row)) for row in headers)
        old_present = bool(sw.get("old_name")) and sw["old_name"] in head_txt
        new_present = bool(sw["new"].get("person_name")) and sw["new"]["person_name"] in head_txt
        if (role_row and (old_present or new_present or sel_keys)) or (
            _role_in_text(sw["role"], heading) and (old_present or new_present or sel_keys or cap)
        ) or (sw.get("old_group_id") and str(blk.get("group_id") or "") == sw["old_group_id"]):
            if all(sw is not x for x in affected):
                affected.append(sw)
    if not affected:
        return False, []
    changed = False
    notes: list[str] = []
    for ri, row in enumerate(headers):
        if not isinstance(row, list):
            continue
        row_txt = _flatten_text(row)
        ctx = f"{heading} {row_txt}"
        for ci, cell in enumerate(row):
            if isinstance(cell, str):
                new_cell, rs, _applied = _rewrite_text(cell, ctx, swaps)
                if new_cell != cell:
                    row[ci] = new_cell
                    changed = True
                notes.extend(f"{loc} header_rows[{ri}][{ci}]：{r}" for r in rs)
    if cap:
        new_cap, rs, _applied = _rewrite_text(cap, heading, swaps)
        if new_cap != cap:
            blk["caption"] = new_cap
            changed = True
        notes.extend(f"{loc} caption：{r}" for r in rs)
    sw = affected[0]
    if len(sel_keys) != 1:
        _convert_to_placeholder(blk, sw["role"], sw["new"]["person_name"], "证据卡选择字段不唯一或缺失，已转占位待核", loc, notes)
        return True, notes
    key = sel_keys[0]
    if key == "placeholder":
        notes.append(f"{loc}：证据卡仍为占位待核")
    elif key in ("evidence_id", "evidence_ids"):
        _convert_to_placeholder(blk, sw["role"], sw["new"]["person_name"], "旧人员证据ID无法安全映射，已转占位待核", loc, notes)
        changed = True
    else:
        gid = str(blk.get("group_id") or "")
        hits = [x for x in swaps if x.get("old_group_id") and gid == x["old_group_id"]]
        if len(hits) == 1 and hits[0]["new"].get("group_id") in frozen_ids:
            blk["group_id"] = hits[0]["new"]["group_id"]
            changed = True
        elif len(hits) == 1 or len(hits) > 1:
            h = hits[0]
            reason = "新人员组未在冻结清单内" if len(hits) == 1 else "旧人员组存在多个去向"
            _convert_to_placeholder(blk, h["role"], h["new"]["person_name"], f"{reason}，已转占位待核", loc, notes)
            changed = True
        elif gid not in {x["new"].get("group_id") for x in affected}:
            _convert_to_placeholder(blk, sw["role"], sw["new"]["person_name"], "旧人员组归属不确定，已转占位待核", loc, notes)
            changed = True
    return changed, notes


def _sync_image_grid(
    blk: dict[str, Any], heading: str, swaps: list[dict[str, Any]], frozen_ids: set[str], loc: str,
) -> tuple[bool, list[str]]:
    cells = blk.get("cells")
    if not isinstance(cells, list):
        return False, []
    changed = False
    notes: list[str] = []
    for ci, cell in enumerate(cells):
        if not isinstance(cell, dict):
            continue
        cloc = f"{loc} cells[{ci}]"
        label = str(cell.get("label") or "")
        if _has_history_word(label) or _has_word(label, _NONHISTORY_GUARD_WORDS):
            continue
        keys = [k for k in ("group_id", "evidence_id", "evidence_ids", "placeholder") if cell.get(k) not in (None, "", [], {})]
        affected: list[dict[str, Any]] = []
        for sw in swaps:
            if _role_in_text(sw["role"], label) or (
                _role_in_text(sw["role"], heading) and (keys or (sw.get("old_name") and sw["old_name"] in label))
            ) or (sw.get("old_group_id") and str(cell.get("group_id") or "") == sw["old_group_id"]):
                if all(sw is not x for x in affected):
                    affected.append(sw)
        if not affected:
            continue
        if label:
            new_label, rs, _applied = _rewrite_text(label, f"{heading} {label}", swaps)
            if new_label != label:
                cell["label"] = new_label
                changed = True
            notes.extend(f"{cloc} label：{r}" for r in rs)
        sw = affected[0]
        if len(keys) != 1:
            _convert_to_placeholder(cell, sw["role"], sw["new"]["person_name"], "图片格证据选择不唯一或缺失，已转占位待核", cloc, notes)
            changed = True
            continue
        key = keys[0]
        if key == "placeholder":
            notes.append(f"{cloc}：图片格仍为占位待核")
        elif key in ("evidence_id", "evidence_ids"):
            _convert_to_placeholder(cell, sw["role"], sw["new"]["person_name"], "旧人员证据ID无法安全映射，已转占位待核", cloc, notes)
            changed = True
        else:
            gid = str(cell.get("group_id") or "")
            hits = [x for x in swaps if x.get("old_group_id") and gid == x["old_group_id"]]
            if len(hits) == 1 and hits[0]["new"].get("group_id") in frozen_ids:
                cell["group_id"] = hits[0]["new"]["group_id"]
                changed = True
            elif len(hits) >= 1:
                h = hits[0]
                reason = "新人员组未在冻结清单内" if len(hits) == 1 else "旧人员组存在多个去向"
                _convert_to_placeholder(cell, h["role"], h["new"]["person_name"], f"{reason}，已转占位待核", cloc, notes)
                changed = True
            elif gid not in {x["new"].get("group_id") for x in affected}:
                _convert_to_placeholder(cell, sw["role"], sw["new"]["person_name"], "旧人员组归属不确定，已转占位待核", cloc, notes)
                changed = True
    return changed, notes


def apply_confirmation_to_draft(
    db_path: Path,
    manifest_obj: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically apply a frozen confirmation snapshot to a copied ``draft.sqlite`` ($0).

    Performs universal in-place role/person synchronization across drafted personnel summary
    tables, mounted evidence ``group`` blocks, official DOCX ``source_table`` fills, and safe
    prose/checklist references using strictly frozen archive facts. Appends a compact
    ``confirmed_pack`` chapter only when unmounted groups, unfrozen notices, or explicit bid
    parameters still need an appendix slot. Fully idempotent across repeated republishes.
    """
    payload = ProjectConfirmationPayload.model_validate(snapshot.get("payload") or {})
    resolved = snapshot.get("resolved") or {}
    pers_list = resolved.get("personnel") or []
    perf_list = resolved.get("performances") or []
    warnings = snapshot.get("warnings") or []
    revision = int(snapshot.get("revision") or 1)
    frozen_group_ids = {
        g["group_id"] for g in (manifest_obj.get("groups") or []) if isinstance(g, dict) and g.get("group_id")
    }
    name_group_pairs: dict[str, set[tuple[str, str]]] = {}
    for g in (manifest_obj.get("groups") or []):
        if isinstance(g, dict) and g.get("category") == "personnel_social_security" and g.get("group_id"):
            gid = str(g["group_id"])
            gk = gid.removeprefix("library-group-personnel_social_security-")
            sname = _short_person_name(g.get("title"))
            if sname:
                name_group_pairs.setdefault(sname, set()).add((gk, gid))
    for ev in (manifest_obj.get("evidence") or []):
        if isinstance(ev, dict) and ev.get("category") == "personnel_social_security" and ev.get("group_id"):
            sf = ev.get("structured_facts") or {}
            if isinstance(sf, dict) and sf.get("person_name"):
                gid = str(ev["group_id"])
                gk = gid.removeprefix("library-group-personnel_social_security-")
                sname = _short_person_name(sf["person_name"])
                if sname:
                    name_group_pairs.setdefault(sname, set()).add((gk, gid))
    group_by_name = {sname: next(iter(pairs)) for sname, pairs in name_group_pairs.items() if len(pairs) == 1}
    ambiguous_person_names = {sname for sname, pairs in name_group_pairs.items() if len(pairs) > 1}

    enriched_pers: list[dict[str, Any]] = []
    for p in pers_list:
        facts = _manifest_person_facts(manifest_obj, p["group_id"], p)
        enriched_pers.append({**p, "person_name": facts["person_name"], "_facts": facts})

    param_map = {k: v for k, _lbl, v in payload.bid_params.filled_items()}
    if "authorized_rep" not in param_map:
        reps = [
            p["person_name"] for p in enriched_pers
            if "授权" in str(p.get("role") or "") or "委托代理" in str(p.get("role") or "")
        ]
        if len(reps) == 1 and reps[0]:
            param_map["authorized_rep"] = reps[0]

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT role, key, position, body, rev FROM chapters ORDER BY role, position").fetchall()
        max_bid_pos = 0
        max_issues_pos = 0
        existing_bid_pack = None
        existing_issues_pack = None
        prev_meta = None
        parsed_chapters: list[dict[str, Any]] = []

        for role, key, pos, body_raw, rev in rows:
            body = json.loads(body_raw)
            if role == "bid" and key == "confirmed_pack":
                existing_bid_pack = (pos, rev)
                continue
            if role == "issues" and key == "confirmed_summary":
                existing_issues_pack = (pos, rev)
                if isinstance(body, dict) and isinstance(body.get("confirmation_meta"), dict):
                    prev_meta = body["confirmation_meta"]
                continue
            if role == "bid":
                max_bid_pos = max(max_bid_pos, int(pos))
            elif role == "issues":
                max_issues_pos = max(max_issues_pos, int(pos))
            parsed_chapters.append({
                "role": role, "key": key, "position": int(pos), "body": body, "rev": int(rev), "dirty": False,
            })

        # Discover prior role holders (heading/history aware; never read historical tables as proposed holders).
        prior_list = _prior_role_assignments(manifest_obj, prev_meta)
        role_table_holders: list[dict[str, str]] = []
        for ch in parsed_chapters:
            if ch["role"] != "bid":
                continue
            blocks = ch["body"].get("blocks") if isinstance(ch["body"], dict) else None
            if not isinstance(blocks, list):
                continue
            for _idx, blk, _heading in _iter_live_blocks(blocks):
                if blk.get("type") != "table" or not isinstance(blk.get("rows"), list):
                    continue
                trows = blk["rows"]
                if len(trows) < 2 or not isinstance(trows[0], list):
                    continue
                if _has_history_word(_flatten_text(trows[0])):
                    continue
                cols = _detect_personnel_table_cols(trows[0])
                if cols is None:
                    continue
                r_col, n_col, _c_col, _note_col = cols
                for rdata in trows[1:]:
                    if not isinstance(rdata, list) or max(r_col, n_col) >= len(rdata):
                        continue
                    if _has_word(" ".join(str(c) for c in rdata if isinstance(c, str)), _HISTORY_WORDS):
                        continue
                    r_txt = str(rdata[r_col] or "").strip()
                    n_txt = _short_person_name(str(rdata[n_col] or "").strip())
                    if not r_txt or not n_txt or _BLANK_CELL_RE.fullmatch(n_txt):
                        continue
                    gk, gid = group_by_name.get(n_txt, ("", ""))
                    role_table_holders.append({
                        "role": r_txt, "group_key": gk, "group_id": gid, "person_name": n_txt,
                        "group_ambiguous": n_txt in ambiguous_person_names,
                    })

        new_group_ids = {p["group_id"] for p in enriched_pers}
        new_person_names = {p["person_name"] for p in enriched_pers if p["person_name"]}

        swaps: list[dict[str, Any]] = []
        binding_notes: list[tuple[str, str]] = []
        used_prior_idx: set[int] = set()
        for new_p in enriched_pers:
            old_match = None
            same_live = [
                c for c in role_table_holders
                if _roles_match(c["role"], new_p["role"]) and c["person_name"] == new_p["person_name"]
            ]
            cands = [
                c for c in role_table_holders
                if _roles_match(c["role"], new_p["role"]) and c["person_name"] != new_p["person_name"]
            ]
            if len(cands) == 1:
                old_match = cands[0]
            elif len(cands) > 1:
                with_gid = [c for c in cands if c.get("group_id")]
                if len(with_gid) == 1:
                    old_match = with_gid[0]
                else:
                    binding_notes.append((
                        f"岗位「{new_p['role']}」",
                        "当前人员表存在多个人选且套包不唯一，未自动替换原件",
                    ))
            if old_match is None and not cands and not same_live:
                for pi, cand in enumerate(prior_list):
                    if pi in used_prior_idx:
                        continue
                    if _roles_match(cand["role"], new_p["role"]):
                        used_prior_idx.add(pi)
                        if cand["group_id"] != new_p["group_id"] or cand["person_name"] != new_p["person_name"]:
                            old_match = cand
                        break
            elif old_match is None and same_live:
                unclear_same = [
                    c for c in same_live
                    if c.get("group_ambiguous") or (c.get("group_id") and c["group_id"] != new_p["group_id"])
                ]
                if unclear_same:
                    binding_notes.append((
                        f"岗位「{new_p['role']}」",
                        f"当前人员与本次人选同名「{new_p['person_name']}」但存在多套包/套包不一致，未自动替换原件",
                    ))
            if old_match is not None and (old_match.get("group_id") != new_p["group_id"] or old_match.get("person_name") != new_p["person_name"]):
                old_gid = old_match.get("group_id") or ""
                old_name = old_match.get("person_name") or ""
                old_gk = old_match.get("group_key") or (old_gid.removeprefix("library-group-personnel_social_security-") if old_gid else "")
                unique_out = (
                    (not old_gid or old_gid not in new_group_ids)
                    and (not old_name or old_name not in new_person_names)
                )
                swaps.append({
                    "role": new_p["role"],
                    "old_group_id": old_gid,
                    "old_group_key": old_gk,
                    "old_name": old_name,
                    "new": new_p,
                    "unique_out": unique_out,
                    "old_ambiguous": bool(old_match.get("group_ambiguous")),
                })

        slot_fills = 0
        table_updates = 0
        group_swaps = 0
        text_updates = 0
        prose_review_notes: list[str] = []
        skipped_unfrozen: list[str] = []
        uncertain_notes: list[str] = []

        def add_note(loc: str, reason: str) -> None:
            item = f"{loc}：{reason}"
            if item not in uncertain_notes:
                uncertain_notes.append(item)

        for note_loc, note_reason in binding_notes:
            add_note(note_loc, note_reason)
        for sw in swaps:
            if sw.get("old_ambiguous"):
                add_note(
                    f"岗位「{sw['role']}」",
                    f"旧人选「{sw['old_name']}」存在同名多套包，无法定位原套包，未自动替换原件",
                )

        # Step 1: Apply in-place personnel swaps and conservative parameter slot fills across bid chapters.
        for ch in parsed_chapters:
            blocks = ch["body"].get("blocks") if isinstance(ch["body"], dict) else None
            if not isinstance(blocks, list):
                continue
            if ch["role"] == "bid":
                filled_now = _conservative_slot_fill(blocks, param_map)
                if filled_now:
                    slot_fills += filled_now
                    ch["dirty"] = True

                for bi, blk, heading in _iter_live_blocks(blocks):
                    loc = _block_location(ch, bi, blk)
                    btype = blk.get("type")

                    if (
                        btype == "table"
                        and isinstance(blk.get("rows"), list)
                        and len(blk["rows"]) >= 2
                        and not (
                            isinstance(blk["rows"][0], list)
                            and _has_history_word(_flatten_text(blk["rows"][0]))
                        )
                    ):
                        header = blk["rows"][0]
                        cols = _detect_personnel_table_cols(header) if isinstance(header, list) else None
                        if cols is not None:
                            r_col, n_col, _c_col, note_col = cols
                            cert_no_cols = _cert_no_columns(header)
                            cert_desc_cols = _cert_desc_columns(header, {r_col, n_col, note_col} | cert_no_cols)
                            for ri, rdata in enumerate(blk["rows"][1:], start=1):
                                if not isinstance(rdata, list) or max(r_col, n_col) >= len(rdata):
                                    continue
                                if _row_skipped(rdata):
                                    continue
                                cell_role = str(rdata[r_col] or "").strip()
                                if not cell_role:
                                    continue
                                matches = [p for p in enriched_pers if _roles_match(cell_role, p["role"])]
                                if len(matches) > 1:
                                    add_note(f"{loc} 第{ri + 1}行", f"岗位「{cell_role}」对应多个人选，未自动改写")
                                    continue
                                if not matches:
                                    continue
                                matched_new = matches[0]
                                facts = matched_new["_facts"]
                                new_name = matched_new["person_name"]
                                cur_name = _short_person_name(str(rdata[n_col] or "").strip())
                                row_loc = f"{loc} 第{ri + 1}行"
                                if cur_name != new_name:
                                    rdata[n_col] = new_name
                                    for ci in cert_desc_cols:
                                        if ci < len(rdata):
                                            rdata[ci] = facts["cert_text"]
                                    for ci in cert_no_cols:
                                        if ci < len(rdata):
                                            cno = facts.get("certificate_no")
                                            rdata[ci] = cno if cno else _pending_cert(new_name)
                                            if not cno:
                                                add_note(row_loc, f"「{new_name}」证书编号无唯一来源，已写待办")
                                    if note_col is not None and note_col < len(rdata):
                                        cur_note = str(rdata[note_col] or "")
                                        extra = f"（{matched_new['note']}）" if matched_new.get("note") else ""
                                        if "经办预选" in cur_note:
                                            rdata[note_col] = cur_note.replace("经办预选", f"经办确认{extra}", 1)
                                        elif extra and matched_new["note"] not in cur_note:
                                            rdata[note_col] = (cur_note + extra).strip()
                                    table_updates += 1
                                    ch["dirty"] = True
                                else:
                                    for ci in cert_no_cols:
                                        if ci < len(rdata) and _is_pending(rdata[ci]):
                                            add_note(row_loc, f"「{new_name}」证书编号仍待核")
                        else:
                            cert_no_cols = _cert_no_columns(header) if isinstance(header, list) else set()
                            if cert_no_cols:
                                for ri, rdata in enumerate(blk["rows"][1:], start=1):
                                    if not isinstance(rdata, list) or _row_skipped(rdata):
                                        continue
                                    row_txt = " ".join(str(c) for c in rdata if isinstance(c, str))
                                    row_loc = f"{loc} 第{ri + 1}行"
                                    sws = [sw for sw in swaps if _role_in_text(sw["role"], row_txt)]
                                    if len(sws) > 1:
                                        add_note(row_loc, "岗位对应多个替换去向，未自动改写")
                                        continue
                                    if len(sws) != 1:
                                        continue
                                    sw = sws[0]
                                    row_has_old = (
                                        (sw.get("old_name") and sw["old_name"] in row_txt)
                                        or (
                                            sw.get("old_group_id")
                                            and _identifier_in_text(str(sw["old_group_id"]), row_txt)
                                        )
                                    )
                                    if not row_has_old:
                                        continue
                                    changed_row = False
                                    for ci, val in enumerate(rdata):
                                        if isinstance(val, str) and ci not in cert_no_cols and sw["old_name"] in val:
                                            nv = _simultaneous_replace(val, {sw["old_name"]: sw["new"]["person_name"]})
                                            if nv != val:
                                                rdata[ci] = nv
                                                changed_row = True
                                    for ci in cert_no_cols:
                                        if ci < len(rdata) and isinstance(rdata[ci], str):
                                            cno = sw["new"]["_facts"].get("certificate_no")
                                            nv = cno if cno else _pending_cert(sw["new"]["person_name"])
                                            if rdata[ci] != nv:
                                                rdata[ci] = nv
                                                changed_row = True
                                            if not cno:
                                                add_note(row_loc, f"「{sw['new']['person_name']}」证书编号无唯一来源，已写待办")
                                    if changed_row:
                                        table_updates += 1
                                        ch["dirty"] = True

                    elif btype == "group" and swaps:
                        gid = str(blk.get("group_id") or "")
                        gkey = str(blk.get("group_key") or "")
                        cap = str(blk.get("caption") or "")
                        hits = [sw for sw in swaps if sw.get("old_group_id") and gid and gid == sw["old_group_id"]]
                        if not hits and not gid and gkey:
                            hits = [sw for sw in swaps if sw.get("old_group_key") and gkey == sw["old_group_key"]]
                        if len(hits) > 1:
                            add_note(loc, "人员组存在多个替换去向，未自动改写")
                        elif len(hits) == 1:
                            sw = hits[0]
                            other_role = any(o is not sw and _role_in_text(o["role"], cap) for o in swaps)
                            if cap and other_role and not _caption_matches_role(cap, sw["role"]):
                                add_note(loc, f"人员组「{gid or gkey}」标题岗位不一致，未自动改写")
                            else:
                                new_p = sw["new"]
                                if new_p["group_id"] in frozen_group_ids:
                                    blk["group_id"] = new_p["group_id"]
                                    if "group_key" in blk:
                                        blk["group_key"] = new_p["group_key"]
                                    blk["caption"] = _build_group_caption(cap, sw["role"], new_p["_facts"])
                                    group_swaps += 1
                                    ch["dirty"] = True
                                else:
                                    blk.clear()
                                    blk["type"] = "p"
                                    blk["text"] = (
                                        f"【待办-P2：原拟派{_short_role_label(sw['role'])}{sw['old_name']}已更换为"
                                        f"{new_p['person_name']}，新套包（{new_p['group_key']}）未在父版快照内，"
                                        "请发起全新生成或线下补插原件】"
                                    )
                                    skipped_unfrozen.append(f"人员「{new_p['person_name']}」({new_p['group_key']})")
                                    group_swaps += 1
                                    ch["dirty"] = True

                    if btype == "source_table" and isinstance(blk.get("fills"), list):
                        for fi, fitem in enumerate(blk["fills"]):
                            if not isinstance(fitem, list) or len(fitem) < 3 or not isinstance(fitem[2], str):
                                continue
                            txt = fitem[2]
                            if _has_word(txt, _HISTORY_WORDS):
                                continue
                            new_txt, rs, _applied = _rewrite_text(txt, heading, swaps, allow_orphan_cert=True)
                            for r in rs:
                                add_note(f"{loc} fills[{fi}]", r)
                            if new_txt != txt:
                                fitem[2] = new_txt
                                text_updates += 1
                                ch["dirty"] = True

                    if isinstance(blk.get("cell_edits"), list):
                        for ei, item in enumerate(blk["cell_edits"]):
                            if not isinstance(item, list) or len(item) < 2 or not isinstance(item[-1], str):
                                continue
                            txt = item[-1]
                            if _has_word(txt, _HISTORY_WORDS):
                                continue
                            new_txt, rs, _applied = _rewrite_text(txt, heading, swaps, allow_orphan_cert=True)
                            for r in rs:
                                add_note(f"{loc} cell_edits[{ei}]", r)
                            if new_txt != txt:
                                item[-1] = new_txt
                                text_updates += 1
                                ch["dirty"] = True

                    if btype == "source_section" and isinstance(blk.get("edits"), list):
                        for ei, item in enumerate(blk["edits"]):
                            if not isinstance(item, list) or len(item) < 2 or not isinstance(item[-1], str):
                                continue
                            txt = item[-1]
                            if _has_word(txt, _HISTORY_WORDS):
                                continue
                            new_txt, rs, _applied = _rewrite_text(txt, heading, swaps, allow_orphan_cert=True)
                            for r in rs:
                                add_note(f"{loc} edits[{ei}]", r)
                            if new_txt != txt:
                                item[-1] = new_txt
                                text_updates += 1
                                ch["dirty"] = True

                    if btype == "p" and isinstance(blk.get("text"), str):
                        orig = blk["text"]
                        new_txt, rs, applied = _rewrite_text(orig, heading, swaps)
                        for r in rs:
                            add_note(loc, r)
                        if new_txt != orig:
                            blk["text"] = new_txt
                            text_updates += 1
                            ch["dirty"] = True
                            if any(h in orig for h in _CERT_PROSE_HINTS) and applied:
                                sw = applied[0]
                                note = (
                                    f"正文 {ch['key']} 段落已将「{sw['old_name']}」同步为「{sw['new']['person_name']}」，"
                                    "请人工复核该段附带的证书/编号描述。"
                                )
                                if note not in prose_review_notes:
                                    prose_review_notes.append(note)

                    if btype == "evidence_card":
                        changed, notes = _sync_evidence_card(blk, heading, swaps, frozen_group_ids, loc)
                        for n in notes:
                            if n not in uncertain_notes:
                                uncertain_notes.append(n)
                        if changed:
                            ch["dirty"] = True

                    if btype == "image_grid":
                        changed, notes = _sync_image_grid(blk, heading, swaps, frozen_group_ids, loc)
                        for n in notes:
                            if n not in uncertain_notes:
                                uncertain_notes.append(n)
                        if changed:
                            ch["dirty"] = True

            elif ch["role"] == "issues" and swaps:
                for bi, blk, heading in _iter_live_blocks(blocks):
                    loc = _block_location(ch, bi, blk)
                    if blk.get("type") == "p" and isinstance(blk.get("text"), str):
                        orig = blk["text"]
                        new_txt, rs, _applied = _rewrite_text(orig, heading, swaps)
                        for r in rs:
                            add_note(loc, r)
                        if new_txt != orig:
                            blk["text"] = new_txt
                            text_updates += 1
                            ch["dirty"] = True
                    elif blk.get("type") == "table" and isinstance(blk.get("rows"), list):
                        for ri, rdata in enumerate(blk["rows"]):
                            if not isinstance(rdata, list) or _row_skipped(rdata):
                                continue
                            for ci, val in enumerate(rdata):
                                if not isinstance(val, str):
                                    continue
                                new_txt, rs, _applied = _rewrite_text(val, heading, swaps)
                                for r in rs:
                                    add_note(f"{loc} 第{ri + 1}行第{ci + 1}格", r)
                                if new_txt != val:
                                    rdata[ci] = new_txt
                                    text_updates += 1
                                    ch["dirty"] = True

        # Persist modified body/issues chapters and compute mounted groups AFTER in-place swaps.
        def _complete_group_mount(container: Any) -> str:
            if not isinstance(container, dict):
                return ""
            gid = container.get("group_id")
            if not isinstance(gid, str) or not gid.strip():
                return ""
            if any(container.get(k) not in (None, "", [], {}) for k in ("placeholder", "evidence_id", "evidence_ids")):
                return ""
            return gid

        already_mounted: set[str] = set()
        for ch in parsed_chapters:
            if ch["dirty"]:
                conn.execute(
                    "UPDATE chapters SET body = ?, rev = ? WHERE role = ? AND key = ?",
                    (json.dumps(ch["body"], ensure_ascii=False), ch["rev"] + 1, ch["role"], ch["key"]),
                )
            if ch["role"] == "bid":
                for blk in (ch["body"].get("blocks") or []):
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "group" and blk.get("group_id"):
                        already_mounted.add(str(blk["group_id"]))
                    elif btype == "evidence_card":
                        gid = _complete_group_mount(blk)
                        if gid:
                            already_mounted.add(gid)
                    elif btype == "image_grid" and isinstance(blk.get("cells"), list):
                        for cell in blk["cells"]:
                            gid = _complete_group_mount(cell)
                            if gid:
                                already_mounted.add(gid)

        mounted_groups: list[str] = []
        pers_to_mount: list[dict[str, Any]] = []
        perf_to_mount: list[dict[str, Any]] = []
        for p in enriched_pers:
            gid = p["group_id"]
            if gid in already_mounted:
                continue
            if gid in frozen_group_ids:
                if gid not in mounted_groups:
                    mounted_groups.append(gid)
                    pers_to_mount.append(p)
            else:
                tag = f"人员「{p['person_name']}」({p['group_key']})"
                if tag not in skipped_unfrozen:
                    skipped_unfrozen.append(tag)
        for f in perf_list:
            gid = f["group_id"]
            if gid in already_mounted:
                continue
            if gid in frozen_group_ids:
                if gid not in mounted_groups:
                    mounted_groups.append(gid)
                    perf_to_mount.append(f)
            else:
                tag = f"业绩「{f['title']}」({f['group_key']})"
                if tag not in skipped_unfrozen:
                    skipped_unfrozen.append(tag)

        filled_params = payload.bid_params.filled_items()
        need_bid_appendix = bool(mounted_groups or skipped_unfrozen or filled_params)

        if not payload.is_empty():
            if need_bid_appendix:
                bid_blocks: list[dict[str, Any]] = [
                    {"type": "heading", "level": 1, "text": "经办确认人选、业绩与补充原件", "page_break_before": True},
                    {
                        "type": "p",
                        "text": (
                            f"本章由系统按项目确认清单（修订 v{revision}）以零费用方式自动汇编，"
                            "仅补充正文尚未挂载的冻结原件与经办显式输入参数；已在正文对应章节原地替换/挂载的套包不重复贴图。"
                        ),
                    },
                ]
                if filled_params:
                    bid_blocks.append({"type": "heading", "level": 2, "text": "一、经办确认的投标基础参数"})
                    bid_blocks.append({
                        "type": "table",
                        "rows": [["参数项", "经办确认值"], *[[label, val] for _k, label, val in filled_params]],
                    })
                if enriched_pers:
                    bid_blocks.append({"type": "heading", "level": 2, "text": "二、拟派人员确认清单"})
                    p_rows = [["序号", "拟派岗位", "姓名", "档案状态", "证书与专业（档案标注）", "原件挂载情况"]]
                    for idx, p in enumerate(enriched_pers, 1):
                        gid = p["group_id"]
                        if gid in already_mounted:
                            mount_txt = "已在正文对应章节挂载"
                        elif gid in frozen_group_ids:
                            mount_txt = "已随本章附后挂载"
                        else:
                            mount_txt = "父版快照未收录，需新跑或线下补插"
                        st_txt = f"{p.get('employment_label', '未维护')} · {p.get('dispatch_label', '未维护')}"
                        if p.get("note"):
                            st_txt += f"（{p['note']}）"
                        p_rows.append([str(idx), p["role"], p["person_name"], st_txt, p["_facts"]["cert_text"], mount_txt])
                    bid_blocks.append({"type": "table", "rows": p_rows})
                    for p in pers_to_mount:
                        bid_blocks.append({"type": "heading", "level": 3, "text": f"【{p['role']}】{p['person_name']} — 人员证明原件"})
                        bid_blocks.append({
                            "type": "group",
                            "group_id": p["group_id"],
                            "caption": _build_group_caption("", p["role"], p["_facts"]),
                        })
                if perf_list:
                    bid_blocks.append({"type": "heading", "level": 2, "text": "三、选定业绩确认清单"})
                    f_rows = [["序号", "业绩项目名称", "业主 / 采购单位", "年份", "金额（万元）", "项目经理", "原件挂载情况"]]
                    for idx, f in enumerate(perf_list, 1):
                        gid = f["group_id"]
                        mount_txt = (
                            "已在正文对应章节挂载" if gid in already_mounted
                            else ("已随本章附后挂载" if gid in frozen_group_ids else "父版快照未收录，需新跑或线下补插")
                        )
                        amt = str(f["contract_amount_wan"]) if f.get("contract_amount_wan") is not None else "待核"
                        f_rows.append([
                            str(idx),
                            f["title"],
                            str(f.get("client_name") or "待核"),
                            str(f.get("signed_year") or "待核"),
                            amt,
                            str(f.get("project_manager_name") or "待核"),
                            mount_txt,
                        ])
                    bid_blocks.append({"type": "table", "rows": f_rows})
                    for f in perf_to_mount:
                        bid_blocks.append({"type": "heading", "level": 3, "text": f"【选定业绩】{f['title']} — 业绩证明原件"})
                        bid_blocks.append({"type": "group", "group_id": f["group_id"], "caption": f"【选定业绩】{f['title']}"})
                bid_body = json.dumps({"blocks": bid_blocks, "sources": []}, ensure_ascii=False)
                if existing_bid_pack is not None:
                    conn.execute(
                        "UPDATE chapters SET body = ?, rev = ? WHERE role = 'bid' AND key = 'confirmed_pack'",
                        (bid_body, int(existing_bid_pack[1]) + 1),
                    )
                else:
                    conn.execute(
                        "INSERT INTO chapters (role, key, position, body, rev) VALUES ('bid', 'confirmed_pack', ?, ?, 1)",
                        (max_bid_pos + 1, bid_body),
                    )
            elif existing_bid_pack is not None:
                # All selected groups were cleanly swapped/mounted in-place inside body chapters.
                conn.execute("DELETE FROM chapters WHERE role = 'bid' AND key = 'confirmed_pack'")

            swap_desc = [f"{sw['role']}：{sw['old_name']} → {sw['new']['person_name']}" for sw in swaps]
            issue_blocks: list[dict[str, Any]] = [
                {"type": "heading", "level": 1, "text": f"经办确认清单应用记录（修订 v{revision} · 零费用重发）"},
                {
                    "type": "p",
                    "text": (
                        f"已应用经办确认清单：拟派人员 {len(enriched_pers)} 项、选定业绩 {len(perf_list)} 项、"
                        f"基础参数 {len(filled_params)} 项；原地更新人员表 {table_updates} 行、替换原件挂载 {group_swaps} 处、"
                        f"同步文本引用 {text_updates} 处、回填空白槽位 {slot_fills} 处，文末补充挂载 {len(mounted_groups)} 套。"
                    ),
                },
            ]
            if swap_desc:
                issue_blocks.append({
                    "type": "p",
                    "text": "本次岗位人选原地替换：" + "；".join(swap_desc) + "。",
                })
            for note in prose_review_notes:
                issue_blocks.append({"type": "p", "text": f"【待办-P2：{note}】"})
            if uncertain_notes:
                issue_blocks.append({"type": "heading", "level": 2, "text": "不确定位置清单（未自动改写，请人工核对）"})
                for note in uncertain_notes:
                    issue_blocks.append({"type": "p", "text": f"【待办-P1：核对{note}】"})
            if skipped_unfrozen:
                issue_blocks.append({
                    "type": "p",
                    "text": "【待办-P2：以下套包未包含在父版本冻结快照中（可能为出稿后新上传），请发起全新生成或线下插入原件】"
                            + "；".join(skipped_unfrozen),
                })
            if warnings:
                sev_zh = {"high": "高危", "warning": "提示", "info": "待核"}
                issue_blocks.append({
                    "type": "table",
                    "rows": [
                        ["级别", "对象", "核查提示"],
                        *[[sev_zh.get(w["severity"], "提示"), w["target_label"], w["message"]] for w in warnings],
                    ],
                })
            else:
                issue_blocks.append({"type": "p", "text": "当前所选人员与业绩无系统检测到的在建/过期/缺标提示（仍请人工核对原件与签章）。"})
            confirmation_meta = {
                "revision": revision,
                "role_assignments": [
                    {
                        "role": p["role"],
                        "group_key": p["group_key"],
                        "group_id": p["group_id"],
                        "person_name": p["person_name"],
                    }
                    for p in enriched_pers
                ],
            }
            issues_body = json.dumps(
                {"blocks": issue_blocks, "sources": [], "confirmation_meta": confirmation_meta},
                ensure_ascii=False,
            )
            if existing_issues_pack is not None:
                conn.execute(
                    "UPDATE chapters SET body = ?, rev = ? WHERE role = 'issues' AND key = 'confirmed_summary'",
                    (issues_body, int(existing_issues_pack[1]) + 1),
                )
            else:
                conn.execute(
                    "INSERT INTO chapters (role, key, position, body, rev) VALUES ('issues', 'confirmed_summary', ?, ?, 1)",
                    (max_issues_pos + 1, issues_body),
                )
        conn.commit()
    finally:
        conn.close()

    return {
        "revision": revision,
        "personnel_count": len(enriched_pers),
        "performance_count": len(perf_list),
        "param_count": len(filled_params),
        "swapped_roles": len(swaps),
        "table_updates": table_updates,
        "group_swaps": group_swaps,
        "text_updates": text_updates,
        "slot_fills": slot_fills,
        "mounted_groups": len(mounted_groups),
        "skipped_unfrozen_groups": skipped_unfrozen,
        "warning_count": len(warnings) + len(uncertain_notes),
    }


def load_confirmation_record(connection, project_id: str) -> dict[str, Any] | None:
    return connection.execute(
        """SELECT project_id, owner_user_id, revision, payload_json, updated_at
           FROM project_confirmations WHERE project_id = %s""",
        (project_id,),
    ).fetchone()


def get_project_confirmation(db, library, actor: dict[str, Any], project_id: str) -> dict[str, Any]:
    project = db.get_project(actor["user_id"], project_id)
    with db._transaction() as connection:
        db._actor(connection, actor["user_id"])
        row = load_confirmation_record(connection, project_id)
    payload = ProjectConfirmationPayload.model_validate((row or {}).get("payload_json") or {})
    materials = library.materials(actor["user_id"])
    evaluated = evaluate_confirmation(payload, materials)
    updated = (row or {}).get("updated_at")
    return {
        "project_id": project_id,
        "revision": int(row["revision"]) if row else 0,
        "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else (str(updated) if updated else None),
        "can_edit": project["owner_user_id"] == actor["user_id"],
        "role_presets": list(DEFAULT_ROLE_PRESETS),
        "payload": payload.model_dump(mode="json"),
        **evaluated,
    }


def put_project_confirmation(
    db,
    library,
    actor: dict[str, Any],
    project_id: str,
    body: ProjectConfirmationWrite,
) -> dict[str, Any]:
    payload = ProjectConfirmationPayload(
        personnel_assignments=body.personnel_assignments,
        selected_performance_keys=body.selected_performance_keys,
        bid_params=body.bid_params,
    )
    with db._transaction() as connection:
        db._actor(connection, actor["user_id"])
        existing = connection.execute(
            "SELECT revision FROM project_confirmations WHERE project_id = %s FOR UPDATE",
            (project_id,),
        ).fetchone()
        current_rev = int(existing["revision"]) if existing else 0
        if body.expected_revision is not None and body.expected_revision != current_rev:
            raise Conflict("项目确认清单已被更新，请刷新后重试。")
        next_rev = current_rev + 1
        row = connection.execute(
            """INSERT INTO project_confirmations (project_id, owner_user_id, revision, payload_json, updated_by, updated_at)
               VALUES (%s, %s, %s, %s, %s, clock_timestamp())
               ON CONFLICT (project_id) DO UPDATE
                 SET revision = EXCLUDED.revision,
                     payload_json = EXCLUDED.payload_json,
                     updated_by = EXCLUDED.updated_by,
                     updated_at = clock_timestamp()
               RETURNING project_id, revision, payload_json, updated_at""",
            (project_id, actor["user_id"], next_rev, Jsonb(payload.model_dump(mode="json")), actor["user_id"]),
        ).fetchone()
        db._audit(connection, "project.confirmation_updated", actor_id=actor["user_id"], project_id=project_id)
    materials = library.materials(actor["user_id"])
    evaluated = evaluate_confirmation(payload, materials)
    updated = row["updated_at"]
    return {
        "project_id": project_id,
        "revision": int(row["revision"]),
        "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else str(updated),
        "can_edit": True,
        "role_presets": list(DEFAULT_ROLE_PRESETS),
        "payload": payload.model_dump(mode="json"),
        **evaluated,
    }


def install_project_confirmation_routes(app: FastAPI, db, library, current_user, owned_project) -> None:
    router = APIRouter()

    @router.get("/projects/{project_id}/confirmation")
    def read_confirmation(project_id: OpaqueId, actor: dict = Depends(current_user)):
        return get_project_confirmation(db, library, actor, project_id)

    @router.put("/projects/{project_id}/confirmation")
    def save_confirmation(
        project_id: OpaqueId,
        body: ProjectConfirmationWrite,
        actor: dict = Depends(current_user),
    ):
        owned_project(project_id, actor)
        return put_project_confirmation(db, library, actor, project_id, body)

    app.include_router(router)
