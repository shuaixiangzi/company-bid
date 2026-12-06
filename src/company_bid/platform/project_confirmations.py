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

        resolved_personnel.append({
            "role": assign.role,
            "group_key": assign.group_key,
            "group_id": f"library-group-personnel_social_security-{assign.group_key}",
            "title": title,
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
        if btype == "table" and isinstance(block.get("rows"), list):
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


def apply_confirmation_to_draft(
    db_path: Path,
    manifest_obj: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically apply a frozen confirmation snapshot to a copied ``draft.sqlite`` ($0).

    Idempotent: re-running replaces only the synthetic ``confirmed_pack`` (bid) and
    ``confirmed_summary`` (issues) chapters while preserving all prior drafted chapters.
    """
    payload = ProjectConfirmationPayload.model_validate(snapshot.get("payload") or {})
    resolved = snapshot.get("resolved") or {}
    pers_list = resolved.get("personnel") or []
    perf_list = resolved.get("performances") or []
    warnings = snapshot.get("warnings") or []
    revision = int(snapshot.get("revision") or 1)
    frozen_group_ids = {g["group_id"] for g in (manifest_obj.get("groups") or []) if isinstance(g, dict) and g.get("group_id")}

    param_map = {k: v for k, _lbl, v in payload.bid_params.filled_items()}
    # If authorized_rep param wasn't entered manually, use assigned 授权委托人 title if unique.
    if "authorized_rep" not in param_map:
        reps = [p["title"] for p in pers_list if "授权" in str(p.get("role") or "") or "委托代理" in str(p.get("role") or "")]
        if len(reps) == 1 and reps[0]:
            param_map["authorized_rep"] = reps[0]

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT role, key, position, body, rev FROM chapters ORDER BY role, position").fetchall()
        already_mounted: set[str] = set()
        slot_fills = 0
        max_bid_pos = 0
        max_issues_pos = 0
        existing_bid_pack = None
        existing_issues_pack = None

        for role, key, pos, body_raw, rev in rows:
            body = json.loads(body_raw)
            blocks = body.get("blocks") if isinstance(body, dict) else None
            if role == "bid":
                if key == "confirmed_pack":
                    existing_bid_pack = (pos, rev)
                    continue
                max_bid_pos = max(max_bid_pos, int(pos))
                if isinstance(blocks, list):
                    for blk in blocks:
                        if isinstance(blk, dict) and blk.get("type") == "group" and blk.get("group_id"):
                            already_mounted.add(str(blk["group_id"]))
                    changed = _conservative_slot_fill(blocks, param_map)
                    if changed:
                        slot_fills += changed
                        conn.execute(
                            "UPDATE chapters SET body = ?, rev = ? WHERE role = 'bid' AND key = ?",
                            (json.dumps(body, ensure_ascii=False), int(rev) + 1, key),
                        )
            elif role == "issues":
                if key == "confirmed_summary":
                    existing_issues_pack = (pos, rev)
                    continue
                max_issues_pos = max(max_issues_pos, int(pos))

        mounted_groups: list[str] = []
        skipped_unfrozen: list[str] = []
        bid_blocks: list[dict[str, Any]] = [
            {"type": "heading", "level": 1, "text": "经办确认人选、业绩与补充原件", "page_break_before": True},
            {
                "type": "p",
                "text": (
                    f"本章由系统按项目确认清单（修订 v{revision}）以零费用方式自动汇编，"
                    "仅引用公司公共档案库冻结原件与经办人显式输入；未标注字段仍待人工核对原件补齐。"
                ),
            },
        ]

        filled_params = payload.bid_params.filled_items()
        if filled_params:
            bid_blocks.append({"type": "heading", "level": 2, "text": "一、经办确认的投标基础参数"})
            bid_blocks.append({
                "type": "table",
                "rows": [["参数项", "经办确认值"], *[[label, val] for _k, label, val in filled_params]],
            })

        if pers_list:
            bid_blocks.append({"type": "heading", "level": 2, "text": "二、拟派人员确认清单"})
            p_rows = [["序号", "拟派岗位", "姓名 / 套包", "档案状态", "证书与专业（档案标注）", "原件挂载情况"]]
            pers_to_mount: list[dict[str, Any]] = []
            for idx, p in enumerate(pers_list, 1):
                gid = p["group_id"]
                if gid in already_mounted:
                    mount_txt = "已在正文对应章节挂载"
                elif gid in frozen_group_ids:
                    if gid not in mounted_groups:
                        mounted_groups.append(gid)
                        pers_to_mount.append(p)
                    mount_txt = "已随本章附后挂载"
                else:
                    skipped_unfrozen.append(f"人员「{p['title']}」({p['group_key']})")
                    mount_txt = "父版快照未收录，需新跑或线下补插"
                certs_parts = []
                if p.get("certificates"):
                    certs_parts.append("、".join(p["certificates"][:3]))
                if p.get("registered_majors"):
                    certs_parts.append("专业：" + "、".join(p["registered_majors"][:2]))
                cert_summary = "；".join(certs_parts) if certs_parts else "档案未标注"
                st_txt = f"{p.get('employment_label', '未维护')} · {p.get('dispatch_label', '未维护')}"
                if p.get("note"):
                    st_txt += f"（{p['note']}）"
                p_rows.append([str(idx), p["role"], p["title"], st_txt, cert_summary, mount_txt])
            bid_blocks.append({"type": "table", "rows": p_rows})
            for p in pers_to_mount:
                bid_blocks.append({"type": "heading", "level": 3, "text": f"【{p['role']}】{p['title']} — 人员证明原件"})
                bid_blocks.append({"type": "group", "group_id": p["group_id"], "caption": f"【{p['role']}】{p['title']}"})

        if perf_list:
            bid_blocks.append({"type": "heading", "level": 2, "text": "三、选定业绩确认清单"})
            f_rows = [["序号", "业绩项目名称", "业主 / 采购单位", "年份", "金额（万元）", "项目经理", "原件挂载情况"]]
            perf_to_mount: list[dict[str, Any]] = []
            for idx, f in enumerate(perf_list, 1):
                gid = f["group_id"]
                if gid in already_mounted:
                    mount_txt = "已在正文对应章节挂载"
                elif gid in frozen_group_ids:
                    if gid not in mounted_groups:
                        mounted_groups.append(gid)
                        perf_to_mount.append(f)
                    mount_txt = "已随本章附后挂载"
                else:
                    skipped_unfrozen.append(f"业绩「{f['title']}」({f['group_key']})")
                    mount_txt = "父版快照未收录，需新跑或线下补插"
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

        if not payload.is_empty():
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

            issue_blocks: list[dict[str, Any]] = [
                {"type": "heading", "level": 1, "text": f"经办确认清单应用记录（修订 v{revision} · 零费用重发）"},
                {
                    "type": "p",
                    "text": (
                        f"已应用经办确认清单：拟派人员 {len(pers_list)} 项、选定业绩 {len(perf_list)} 项、"
                        f"基础参数 {len(filled_params)} 项；自动回填明确空白槽位 {slot_fills} 处，"
                        f"新增挂载冻结原件套包 {len(mounted_groups)} 套。"
                    ),
                },
            ]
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
            issues_body = json.dumps({"blocks": issue_blocks, "sources": []}, ensure_ascii=False)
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
        "personnel_count": len(pers_list),
        "performance_count": len(perf_list),
        "param_count": len(filled_params),
        "slot_fills": slot_fills,
        "mounted_groups": len(mounted_groups),
        "skipped_unfrozen_groups": skipped_unfrozen,
        "warning_count": len(warnings),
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
