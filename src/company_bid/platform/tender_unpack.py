"""Tender Rapid Unpack & Division-of-Labor Workbench (`/app/tender-unpack`).

Replaces legacy standalone tender parsers with zero-library, multi-file rapid unpacking:
1. Accepts 1..15 tender files (main PDF/DOCX + addenda/Q&A/XLSX/TXT attachments).
2. Extracts hard project facts, ★ disqualification redlines, full scoring breakdown
   with owner roles (商务/技术/造价/行政), qualification/performance/personnel/credit
   cards, specified response format checklist, and high-priority trap alerts.
3. Exports a styled, Excel/WPS-ready multi-sheet `.xlsx` division-of-labor workbook
   using pure Python stdlib OOXML (zero external dependency).
4. Hands off the stored tender bundle & structured criteria directly to Standalone
   Final Bid Audit (`/app/audit?fromUnpack=<id>`) so bid writers form a seamless
   "拆标 → 线下写标 → 审标" loop without re-uploading tender files.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import hashlib
from io import BytesIO
import json
import logging
from pathlib import Path
import re
import tempfile
import threading
from time import perf_counter
from typing import Any, Callable, Literal
from uuid import uuid4
from xml.sax.saxutils import escape as xml_escape
import zipfile

from pydantic import BaseModel, ConfigDict, Field

from ..storage import LocalStore
from .bid_proof_auditor import (
    _clean_line,
    _extract_docx_natural_order_text,
    _normalize_bid_deadline_time,
    _read_xlsx_bytes_text,
    _tender_ocr_has_readable,
    extract_tender_bundle_criteria,
)
from .db import Database, NotFound
from .final_bid_audit import FinalBidValidationError, _load_docx_with_rescue, _load_pdf_with_validation, _store_immutable_bytes
from .intranet_paddle_ocr import redact_sensitive_text_for_llm
from .standalone_audit_progress import TenderUnpackProgress
from .standalone_llm_auditor import (
    ScopedAuditLLMError,
    _call_scoped_deepseek,
    _pack_tender_bundle_for_llm,
    _parse_iso_date,
    _safe_float,
    pack_tender_bundle_with_meta,
)

logger = logging.getLogger(__name__)

TENDER_UNPACK_SCHEMA_VERSION = "tender_unpack.v1"


# ---------------------------------------------------------------------------
# Pure-Stdlib Styled Multi-Sheet OOXML (.xlsx) Builder
# ---------------------------------------------------------------------------

def _col_letter(idx_1based: int) -> str:
    out = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sanitize_xml_text(val: Any) -> str:
    s = "" if val is None else str(val)
    # Strip illegal XML 1.0 control characters (keep tab/LF/CR)
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)


def _sheet_xml(rows: list[list[Any]], col_widths: list[float], *, header_rows: set[int] | None = None, title_banner: str = "") -> bytes:
    """Render one worksheet XML with clean header shading, wrapText, borders, and column widths."""
    hdr_set = header_rows if header_rows is not None else {1}
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    ]
    if col_widths:
        lines.append("<cols>")
        for i, w in enumerate(col_widths, 1):
            lines.append(f'<col min="{i}" max="{i}" width="{w:.1f}" customWidth="1"/>')
        lines.append("</cols>")
    lines.append("<sheetData>")

    all_rows: list[tuple[list[Any], int]] = []
    r_offset = 0
    if title_banner:
        all_rows.append(([title_banner], 3))  # style 3 = title banner
        r_offset = 1
    for idx_r, row in enumerate(rows, 1):
        style_id = 1 if idx_r in hdr_set else 2  # 1=header, 2=body
        all_rows.append((row, style_id))

    for r_no, (row, style_id) in enumerate(all_rows, 1):
        ht = 28.0 if style_id == 3 else (24.0 if style_id == 1 else None)
        ht_attr = f' ht="{ht:.1f}" customHeight="1"' if ht is not None else ""
        lines.append(f'<row r="{r_no}"{ht_attr}>')
        for c_no, val in enumerate(row, 1):
            ref = f"{_col_letter(c_no)}{r_no}"
            if isinstance(val, (int, float)) and not isinstance(val, bool) and style_id == 2:
                lines.append(f'<c r="{ref}" s="4"><v>{val}</v></c>')
            else:
                txt = xml_escape(_sanitize_xml_text(val))
                lines.append(f'<c r="{ref}" t="inlineStr" s="{style_id}"><is><t xml:space="preserve">{txt}</t></is></c>')
        lines.append("</row>")
    lines.append("</sheetData>")
    if title_banner and col_widths and len(col_widths) > 1:
        end_col = _col_letter(len(col_widths))
        lines.append(f'<mergeCells count="1"><mergeCell ref="A1:{end_col}1"/></mergeCells>')
    lines.append("</worksheet>")
    return "\n".join(lines).encode("utf-8")


def build_styled_xlsx(sheets: list[dict[str, Any]]) -> bytes:
    """Create a clean, Excel & WPS-compatible `.xlsx` workbook in memory using only Python stdlib."""
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="4">
    <font><sz val="10"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Microsoft YaHei"/></font>
    <font><sz val="10"/><color rgb="FF1F2937"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="12"/><color rgb="FF3B2418"/><name val="Microsoft YaHei"/></font>
  </fonts>
  <fills count="4">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF8C4627"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF6ECE5"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD9CFC7"/></left>
      <right style="thin"><color rgb="FFD9CFC7"/></right>
      <top style="thin"><color rgb="FFD9CFC7"/></top>
      <bottom style="thin"><color rgb="FFD9CFC7"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="5">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="left" vertical="top" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="3" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="left" vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="right" vertical="top"/>
    </xf>
  </cellXfs>
</styleSheet>""".encode("utf-8")

    content_types_parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    wb_sheets = []
    wb_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
    ]
    for idx, sh in enumerate(sheets, 1):
        safe_name = re.sub(r"[\[\]:*?/\\]", "_", str(sh["name"]))[:31] or f"Sheet{idx}"
        content_types_parts.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        wb_sheets.append(f'<sheet name="{xml_escape(safe_name)}" sheetId="{idx}" r:id="rId{idx}"/>')
        wb_rels.append(
            f'<Relationship Id="rId{idx}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
    content_types_parts.append("</Types>")
    wb_rels.append("</Relationships>")

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
        f"<sheets>{''.join(wb_sheets)}</sheets>\n</workbook>"
    ).encode("utf-8")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>\n'
        "</Relationships>"
    ).encode("utf-8")

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "\n".join(content_types_parts).encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", "\n".join(wb_rels).encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml)
        for idx, sh in enumerate(sheets, 1):
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                _sheet_xml(
                    sh["rows"],
                    sh.get("widths") or [],
                    header_rows=sh.get("header_rows"),
                    title_banner=sh.get("title_banner") or "",
                ),
            )
    return buf.getvalue()


# ---------------------------------------------------------------------------
# LLM Schema for Rich Tender Unpack + Division of Labor
# ---------------------------------------------------------------------------

class UnpackDisqualItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category: Literal["资格审查", "报价与保证金", "工期与商务", "技术实质性", "签章与格式", "其他废标项"] = "其他废标项"
    clause: str = Field(min_length=1, max_length=360)
    owner_role: Literal["商务", "技术", "造价", "行政"] = "商务"
    source_location: str = Field(default="", max_length=100)
    source_quote: str = Field(default="", max_length=240)


class UnpackHardGateItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dimension: Literal["资质准入", "人员社保", "业绩财务", "限制前提"] = "资质准入"
    title: str = Field(min_length=1, max_length=180)
    impact: str = Field(default="不满足将导致资格审查不通过或否决投标", max_length=180)
    source_location: str = Field(default="", max_length=100)
    source_quote: str = Field(default="", max_length=200)


class UnpackScoringItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    section: Literal["技术分", "商务分", "报价分", "综合/其他"] = "技术分"
    item_name: str = Field(min_length=1, max_length=120)
    max_score: float | None = None
    criteria_summary: str = Field(min_length=1, max_length=420)
    evidence_needed: str = Field(default="", max_length=220)
    owner_role: Literal["商务", "技术", "造价", "行政"] = "技术"
    source_location: str = Field(default="", max_length=100)
    source_quote: str = Field(default="", max_length=200)


class UnpackQualificationItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    item_name: str = Field(min_length=1, max_length=120)
    requirement: str = Field(min_length=1, max_length=320)
    mandatory: bool = True
    owner_role: Literal["商务", "技术", "造价", "行政"] = "商务"


class UnpackResponseFormatItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    form_name: str = Field(min_length=1, max_length=140)
    must_stamp: bool = True
    must_sign_legal_rep: bool = False
    note: str = Field(default="", max_length=200)


class TenderUnpackLLMOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    project_name: str = ""
    tender_code: str | None = None
    purchaser: str = ""
    agency: str = ""
    project_location: str = ""
    ceiling_wan: float | None = None
    ceiling_note: str = ""
    bid_bond_wan: float | None = None
    bid_bond_note: str = ""
    announcement_date: str | None = None
    bid_deadline: str | None = None
    bid_deadline_time: str | None = None
    bid_validity_days: str = ""
    service_period: str = ""
    warranty_period: str = ""
    subcontract_policy: str = ""
    consortium_policy: str = ""
    payment_terms: str = ""
    delivery_requirement: str = ""

    hard_gates: list[UnpackHardGateItem] = Field(default_factory=list, max_length=14)
    disqualification_items: list[UnpackDisqualItem] = Field(default_factory=list, max_length=40)
    scoring_items: list[UnpackScoringItem] = Field(default_factory=list, max_length=45)
    qualification_checklist: list[UnpackQualificationItem] = Field(default_factory=list, max_length=25)
    required_formats: list[UnpackResponseFormatItem] = Field(default_factory=list, max_length=35)
    risk_alerts: list[str] = Field(default_factory=list, max_length=14)

    perf_since_date: str | None = None
    perf_since_expr: str = ""
    perf_min_amount_wan: float | None = None
    perf_min_count: int | None = None
    perf_scope_summary: str = ""
    perf_required_proofs: list[Literal["contract", "award_notice", "acceptance", "invoice", "owner_eval"]] = Field(
        default_factory=list
    )
    credit_required_sites: list[str] = Field(default_factory=list, max_length=10)
    credit_freshness_rule: str = ""
    personnel_required_roles: list[str] = Field(default_factory=list, max_length=12)
    personnel_cert_keywords: list[str] = Field(default_factory=list, max_length=15)
    personnel_social_security_months: int | None = None
    personnel_social_security_mode: Literal["any_in_window", "consecutive", "unspecified"] = "unspecified"
    personnel_requires_id_card: bool = False


# ---------------------------------------------------------------------------
# V2 Deterministic Enhancements: Hard Gates, Prep List, Score Check, Qty Check
# ---------------------------------------------------------------------------

_BOILERPLATE_VETO_RE = re.compile(
    r"盖章|签字|密封|胶装|装订|正本|副本|CA|数字证书|电子签章|解密|逾期(?:未)?递交|"
    r"未按.{0,8}格式|只能有一个有效报价|响应文件编制工具|文件不完整|串通投标|弄虚作假"
)
_UNIT_TOKEN_RE = re.compile(r"^(?:km|m|mm|cm|m2|m3|㎡|㎥|kg|t|套|台|座|个|处|根|米|千米|公里|项|批|次|吨|块|组|辆|天|月|年)$", re.IGNORECASE)
_ITEM_TAIL_RE = re.compile(r"(?:敷设|安装|施工|工程量|工程|增设|采购|运维|调试)$")


def _build_hard_gates_fallback(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive ≤12 concise go/no-go hard gates when LLM didn't emit `hard_gates` (including legacy V1 records)."""
    gates: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()
    for d in res.get("disqualification_items") or []:
        clause = str(d.get("clause") or "").strip()
        if not clause:
            continue
        # Skip routine submission/sealing/CA boilerplate so management sees ONLY true eligibility gates
        if _BOILERPLATE_VETO_RE.search(clause) and not any(
            k in clause for k in ("资质", "建造师", "安全员", "社保", "业绩", "审计", "联合体", "分包", "黑名单", "限价")
        ):
            continue
        if any(k in clause for k in ("资质", "安全生产许可", "营业执照")):
            dim = "资质准入"
        elif any(k in clause for k in ("项目经理", "建造师", "安全员", "技术负责", "社保", "劳动合同", "职称")):
            dim = "人员社保"
        elif any(k in clause for k in ("业绩", "审计", "财务", "信誉", "信用中国")):
            dim = "业绩财务"
        else:
            dim = "限制前提"
        sig = re.sub(r"\s+", "", clause)[:28]
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        gates.append({
            "dimension": dim,
            "title": _clean_line(clause, 140),
            "impact": "不满足将直接导致资格审查不通过或否决投标",
            "source_location": str(d.get("source_location") or ""),
            "source_quote": str(d.get("source_quote") or ""),
        })
        if len(gates) >= 12:
            break
    return gates


def _build_prep_list(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Deduplicate & group all required materials across qualifications, scoring, and response formats."""
    items: list[dict[str, Any]] = []
    by_norm: dict[str, dict[str, Any]] = {}

    def _add(name: str, detail: str, owner_role: str, priority_tag: str, source_hint: str) -> None:
        clean_name = _clean_line(name, 80)
        if not clean_name or clean_name in {"无", "无需准备", "见原文"}:
            return
        key = re.sub(r"[\s（）()【】\[\]、，,。；;：:·\-—]+", "", clean_name).lower()[:28]
        if not key:
            return
        if key in by_norm:
            ex = by_norm[key]
            if priority_tag not in ex["source_tags"]:
                ex["source_tags"].append(priority_tag)
            if source_hint and source_hint not in ex["source_hints"]:
                ex["source_hints"].append(source_hint)
            if detail and len(detail) > len(ex["detail"]):
                ex["detail"] = detail
            if priority_tag == "硬门槛":
                ex["mandatory"] = True
            return
        rec = {
            "prep_id": f"prep_{len(items) + 1}",
            "material_name": clean_name,
            "detail": _clean_line(detail, 260),
            "owner_role": owner_role if owner_role in {"商务", "技术", "造价", "行政"} else "商务",
            "mandatory": priority_tag == "硬门槛",
            "source_tags": [priority_tag],
            "source_hints": [source_hint] if source_hint else [],
        }
        by_norm[key] = rec
        items.append(rec)

    for q in res.get("qualification_checklist") or []:
        _add(
            str(q.get("item_name") or ""),
            str(q.get("requirement") or ""),
            str(q.get("owner_role") or "商务"),
            "硬门槛" if q.get("mandatory", True) else "加分项",
            "资格审查",
        )

    for sc in res.get("scoring_items") or []:
        ev = str(sc.get("evidence_needed") or "").strip()
        if not ev:
            continue
        sec = str(sc.get("section") or "技术分")
        ms = sc.get("max_score")
        hint = f"{sec}·{sc.get('item_name') or ''}" + (f"（{ms}分）" if ms is not None else "")
        _add(
            ev,
            str(sc.get("criteria_summary") or ""),
            str(sc.get("owner_role") or ("造价" if sec == "报价分" else ("商务" if sec == "商务分" else "技术"))),
            "加分项",
            hint,
        )

    for rf in res.get("required_formats") or []:
        fname = str(rf.get("form_name") or "").strip()
        if not fname:
            continue
        stamp_note = []
        if rf.get("must_stamp"):
            stamp_note.append("盖公章")
        if rf.get("must_sign_legal_rep"):
            stamp_note.append("法代/授权人签字")
        extra = f"（{'+'.join(stamp_note)}）" if stamp_note else ""
        role = "造价" if any(k in fname for k in ("报价", "清单", "预算")) else (
            "技术" if any(k in fname for k in ("技术", "施工", "进度", "设备")) else (
                "行政" if any(k in fname for k in ("封面", "法定代表人", "授权")) else "商务"
            )
        )
        _add(fname, f"{rf.get('note') or ''}{extra}".strip(), role, "指定格式", "响应文件格式")

    items.sort(key=lambda x: (0 if x["mandatory"] else (1 if "加分项" in x["source_tags"] else 2), x["owner_role"], x["material_name"]))
    return items


def _reconcile_scoring(scoring_items: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum extracted scoring weights by section and flag reconciliation alerts if != 100."""
    group_map: dict[str, dict[str, Any]] = {}
    total = 0.0
    numeric_count = 0
    for sc in scoring_items or []:
        sec = str(sc.get("section") or "综合/其他")
        g = group_map.setdefault(sec, {"section": sec, "score": 0.0, "count": 0})
        g["count"] += 1
        ms = sc.get("max_score")
        if isinstance(ms, (int, float)):
            g["score"] = round(g["score"] + float(ms), 2)
            total = round(total + float(ms), 2)
            numeric_count += 1
    groups = list(group_map.values())
    if numeric_count == 0:
        return {
            "total_score": None,
            "expected_total": 100.0,
            "status": "unknown",
            "group_totals": groups,
            "message": "未识别到数值分值（可能是最低价/合格制评标），请对照招标评标办法确认。",
        }
    diff = round(total - 100.0, 2)
    if abs(diff) <= 0.01:
        return {
            "total_score": total,
            "expected_total": 100.0,
            "status": "ok",
            "group_totals": groups,
            "message": "评分总分校验闭合：合计 100 分。",
        }
    return {
        "total_score": total,
        "expected_total": 100.0,
        "status": "mismatch",
        "group_totals": groups,
        "message": f"已识别评分项合计 {total} 分（与 100 分相差 {diff:+.2f} 分），建议对照原件核对是否存在漏拆、重复拆分或非百分制评分。",
    }


def _extract_qty_mentions(text: str) -> list[tuple[str, str, str]]:
    """Extract (normalized_item_name, qty_str, unit_str) tuples from pipe-delimited table rows."""
    hits: list[tuple[str, str, str]] = []
    for ln in (text or "").splitlines():
        if "|" not in ln:
            continue
        cells = [c.strip() for c in ln.split("|") if c.strip()]
        if len(cells) < 3:
            continue
        for idx, cell in enumerate(cells):
            if not _UNIT_TOKEN_RE.fullmatch(cell):
                continue
            qty = ""
            if idx + 1 < len(cells) and re.fullmatch(r"\d+(?:\.\d+)?", cells[idx + 1]):
                qty = cells[idx + 1]
            elif idx > 0 and re.fullmatch(r"\d+(?:\.\d+)?", cells[idx - 1]):
                qty = cells[idx - 1]
            if not qty:
                continue
            # Find item name cell (Chinese text >= 2 chars, not pure code/number/unit)
            item_name = ""
            for cand in cells[:idx]:
                if re.fullmatch(r"[\d.\-A-Za-z（）()一二三四五六七八九十]+", cand):
                    continue
                cleaned = re.split(r"[\[(（【:：]", cand, maxsplit=1)[0].strip()
                if len(cleaned) >= 2 and not _UNIT_TOKEN_RE.fullmatch(cleaned):
                    item_name = cleaned
                    break
            if item_name:
                hits.append((item_name, qty, cell.lower()))
                break
    return hits


def _check_cross_file_qty_conflicts(per_file_texts: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """Detect quantity or unit conflicts for the same item across main tender vs BOQ/attachment files."""
    if len(per_file_texts) < 2:
        return []
    # Map normalized item key -> list[(file_idx, filename, raw_name, qty, unit)]
    by_item: dict[str, list[tuple[int, str, str, str, str]]] = {}
    for file_idx, (fname, _role, txt) in enumerate(per_file_texts):
        seen_in_file: set[tuple[str, str, str]] = set()
        for raw_name, qty, unit in _extract_qty_mentions(txt):
            norm_name = re.sub(r"\s+", "", raw_name)
            key = _ITEM_TAIL_RE.sub("", norm_name)
            if len(key) < 3:
                # 词尾过滤后过短时回退完整原名，避免丢弃短项或与近名项误并
                key = norm_name
            if len(key) < 2:
                continue
            sig = (key, qty, unit)
            if sig in seen_in_file:
                continue
            seen_in_file.add(sig)
            by_item.setdefault(key, []).append((file_idx, fname, raw_name, qty, unit))

    name_counts: dict[str, int] = {}
    for fn, _role, _txt in per_file_texts:
        name_counts[fn] = name_counts.get(fn, 0) + 1
    seen_name: dict[str, int] = {}
    file_labels: list[str] = []
    for fn, _role, _txt in per_file_texts:
        if name_counts.get(fn, 0) >= 2:
            seen_name[fn] = seen_name.get(fn, 0) + 1
            file_labels.append(f"{fn}（第{seen_name[fn]}份）")
        else:
            file_labels.append(fn)

    conflicts: list[dict[str, Any]] = []
    for key, entries in by_item.items():
        files = {e[0] for e in entries}
        if len(files) < 2:
            continue
        units = {e[4] for e in entries}
        qtys = {e[3] for e in entries}
        if len(units) > 1:
            detail = "；".join(f"《{file_labels[e[0]]}》为 {e[3]} {e[4]}" for e in entries[:4])
            conflicts.append({
                "severity": "high",
                "kind": "unit_conflict",
                "title": f"跨文件计量单位不一致：{entries[0][2]}",
                "detail": f"同名工程项在不同文件中的计量单位冲突（{detail}），组价前务必以招标工程量清单为准或向招标人澄清，谨防差一个数量级。",
            })
        elif len(qtys) > 1:
            # Check if quantities differ (excluding exact 0 or trivial formatting like 10 vs 10.0)
            num_vals = set()
            for _fi, _fn, _rn, q, _u in entries:
                try:
                    num_vals.add(Decimal(q).normalize())
                except Exception:
                    num_vals.add(q)
            if len(num_vals) > 1:
                detail = "；".join(f"《{file_labels[e[0]]}》为 {e[3]} {e[4]}" for e in entries[:4])
                conflicts.append({
                    "severity": "warning",
                    "kind": "qty_conflict",
                    "title": f"跨文件工程量数值不一致：{entries[0][2]}",
                    "detail": f"同名项在不同文件中的数量存在差异（{detail}），请报价前与工程量清单核对。",
                })
    return conflicts[:10]


def _ensure_v2_derived_fields(res: dict[str, Any]) -> dict[str, Any]:
    """Ensure `hard_gates`, `prep_items`, `score_check`, and `consistency_checks` exist on both V1 & V2 records."""
    out = dict(res or {})
    if not out.get("hard_gates"):
        out["hard_gates"] = _build_hard_gates_fallback(out)
    if not out.get("prep_items"):
        out["prep_items"] = _build_prep_list(out)
    if not out.get("score_check"):
        out["score_check"] = _reconcile_scoring(out.get("scoring_items") or [])
    if "consistency_checks" not in out:
        out["consistency_checks"] = []
    return out


def _deterministic_fallback_unpack(base_criteria: dict[str, Any], full_text: str) -> dict[str, Any]:
    """Build a structured unpack payload purely from deterministic extraction when offline or LLM fails."""
    perf = base_criteria.get("performance_requirements") or {}
    cred = base_criteria.get("credit_requirements") or {}
    pers = base_criteria.get("personnel_requirements") or {}
    qual = base_criteria.get("qualification_requirements") or {}

    disqual_items = [
        {
            "category": "资格审查" if any(k in ex for k in ("资质", "营业执照", "业绩", "社保", "信用")) else (
                "报价与保证金" if any(k in ex for k in ("限价", "报价", "保证金")) else "其他废标项"
            ),
            "clause": ex,
            "owner_role": "造价" if any(k in ex for k in ("限价", "报价")) else ("技术" if any(k in ex for k in ("技术", "方案", "工期")) else "商务"),
            "source_location": "招标文件摘录",
        }
        for ex in (base_criteria.get("disqualification_excerpts") or [])[:25]
    ]
    scoring_items = [
        {
            "section": "报价分" if any(k in ex for k in ("报价", "基准价")) else ("商务分" if any(k in ex for k in ("业绩", "资质", "体系", "财务")) else "技术分"),
            "item_name": _clean_line(ex, 40),
            "max_score": None,
            "criteria_summary": ex,
            "evidence_needed": "",
            "owner_role": "造价" if "报价" in ex else ("商务" if any(k in ex for k in ("业绩", "资质", "财务")) else "技术"),
        }
        for ex in (base_criteria.get("scoring_excerpts") or [])[:25]
    ]
    qual_list = [
        {
            "item_name": kw,
            "requirement": f"招标文件要求具备或提供「{kw}」相关有效证明材料",
            "mandatory": True,
            "owner_role": "商务",
        }
        for kw in (qual.get("keywords") or [])
    ]
    # Detect common response format headings in tender text
    fmt_names: list[str] = []
    for m in re.finditer(
        r"(?:格式\s*[一二三四五六七八九十\d]+|附件\s*[一二三四五六七八九十\d]+)[：:\s、.]+([^\n。；;]{3,36})",
        full_text[:80_000],
    ):
        cand = _clean_line(m.group(1), 40)
        if cand and cand not in fmt_names and any(
            k in cand for k in ("函", "表", "书", "证明", "承诺", "清单", "简历", "业绩", "方案", "目录", "封面")
        ):
            fmt_names.append(cand)
        if len(fmt_names) >= 20:
            break
    required_formats = [
        {
            "form_name": fn,
            "must_stamp": True,
            "must_sign_legal_rep": any(k in fn for k in ("投标函", "报价函", "响应函", "授权", "承诺书", "声明")),
            "note": "按招标文件指定格式填写并签章",
        }
        for fn in fmt_names
    ]

    return {
        "schema_version": TENDER_UNPACK_SCHEMA_VERSION,
        "key_facts": {
            "project_name": base_criteria.get("project_name") or "",
            "tender_code": base_criteria.get("tender_code"),
            "purchaser": "",
            "agency": "",
            "project_location": "",
            "ceiling_wan": base_criteria.get("ceiling_wan"),
            "ceiling_note": f"最高限价 {base_criteria['ceiling_wan']} 万元" if base_criteria.get("ceiling_wan") else "",
            "bid_bond_wan": None,
            "bid_bond_note": "",
            "announcement_date": base_criteria.get("announcement_date"),
            "bid_deadline": base_criteria.get("bid_deadline"),
            "bid_deadline_time": base_criteria.get("bid_deadline_time"),
            "bid_validity_days": "",
            "service_period": "",
            "warranty_period": "",
            "subcontract_policy": "",
            "consortium_policy": "",
            "payment_terms": "",
            "delivery_requirement": "",
        },
        "disqualification_items": disqual_items,
        "scoring_items": scoring_items,
        "qualification_checklist": qual_list,
        "performance_summary": perf,
        "personnel_summary": pers,
        "credit_summary": cred,
        "required_formats": required_formats,
        "risk_alerts": [],
        "tender_criteria": {k: v for k, v in base_criteria.items() if k != "_full_text"},
        "llm_meta": {"enabled": False, "status": "offline", "cost_cny": 0.0},
    }


def _llm_deadline_time_grounded(full_text: str, hhmm: str, target_date: str | None = None) -> bool:
    if not (full_text or "").strip():
        return False
    date_re = None
    if target_date:
        m_td = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(target_date).strip())
        if m_td is None:
            return False
        ty, tmo, td = int(m_td.group(1)), int(m_td.group(2)), int(m_td.group(3))
        date_re = re.compile(
            rf"{ty}\s*(?:年\s*0?{tmo}\s*月\s*0?{td}\s*日|[-/]\s*0?{tmo}\s*[-/]\s*0?{td}(?!\d))"
        )
    for ln in full_text.splitlines():
        if not re.search(r"投标截止|响应文件递交截止|开标|递交截止", ln):
            continue
        if re.search(r"保证金[^。；;\n]{0,16}(?:截止|递交)", ln) and not re.search(r"投标截止|开标时间", ln):
            continue
        if date_re is not None and not date_re.search(ln):
            continue
        if _normalize_bid_deadline_time(ln) == hhmm:
            return True
    return False


class TenderUnpackTailSupplementOutput(BaseModel):
    """Focused secondary window output when a mega-tender (>155K chars) has omitted tail pages/clauses."""
    model_config = ConfigDict(extra="ignore")

    disqualification_items: list[UnpackDisqualItem] = Field(default_factory=list, max_length=25)
    required_formats: list[UnpackResponseFormatItem] = Field(default_factory=list, max_length=20)
    risk_alerts: list[str] = Field(default_factory=list, max_length=10)


def _extract_omitted_tender_tail_for_second_window(
    full_text: str, omitted_pages: list[int], *, max_chars: int = 145_000
) -> tuple[str, list[int]]:
    """Build a secondary window covering pages omitted from Window 1 so mega-tenders lose zero clauses."""
    norm_text = (full_text or "").strip()
    if omitted_pages:
        parts = re.split(r"(?m)^\[招标第(\d+)页\][ \t]*\r?\n", norm_text)
        if len(parts) > 3 and not parts[0].strip():
            page_map = {int(n): body.strip() for n, body in zip(parts[1::2], parts[2::2]) if body.strip()}
            selected: list[str] = []
            still_omitted: list[int] = []
            used = 0
            for pno in sorted(set(omitted_pages)):
                body = page_map.get(pno)
                if not body:
                    continue
                blk = f"[招标第{pno}页]\n{body}"
                if used + len(blk) + 2 <= max_chars:
                    selected.append(blk)
                    used += len(blk) + 2
                else:
                    still_omitted.append(pno)
            return "\n\n".join(selected), still_omitted
    # Non-paginated mega-tender: take the second half of the main text up to max_chars
    m_att = re.search(r"\n\n\[招标附件[:：]", norm_text)
    main_part = norm_text[: m_att.start()] if m_att is not None else norm_text
    tail_slice = main_part[len(main_part) // 2 :].strip()
    if len(tail_slice) <= max_chars:
        return tail_slice, []
    return tail_slice[:max_chars], [-1]


def _enrich_unpack_with_llm(
    full_text: str,
    base_criteria: dict[str, Any],
    *,
    store: LocalStore,
    db: Any = None,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress: TenderUnpackProgress | None = None,
) -> dict[str, Any]:
    fallback = _deterministic_fallback_unpack(base_criteria, full_text)
    if not (full_text or "").strip():
        if progress is not None:
            progress.finish_step("llm", detail="招标正文为空，保留规则初筛结果", status="skipped", percent=92)
        return fallback

    packed, pack_meta = pack_tender_bundle_with_meta(full_text, max_chars=155_000)
    redacted_tender, _ = redact_sensitive_text_for_llm(packed, redact_itemized_pricing=False)
    is_full_verbatim = bool(pack_meta.get("full_verbatim"))
    truncation_notices: list[str] = list(pack_meta.get("truncation_notices") or [])

    # When a mega-tender exceeds single-window capacity (>155K chars), spawn a bounded 2nd parallel
    # supplement window covering the omitted contract/technical/tail pages instead of dropping them!
    tail_text = ""
    still_omitted_tail: list[int] = []
    if not is_full_verbatim:
        tail_text, still_omitted_tail = _extract_omitted_tender_tail_for_second_window(
            full_text, list(pack_meta.get("omitted_pages") or []), max_chars=145_000
        )
        if tail_text.strip():
            tail_text, _ = redact_sensitive_text_for_llm(tail_text, redact_itemized_pricing=False)

    if progress is not None:
        wan_chars = round(len(redacted_tender) / 10000.0, 2)
        mode_tag = "整本无截断通读" if is_full_verbatim else ("双窗全本并行通读" if tail_text else "全文重点通读")
        progress.start_step(
            "llm",
            label="DeepSeek 正在深度拆解红线、评分与决策门槛…",
            detail=f"正在{mode_tag}脱敏招标全文（约 {wan_chars} 万字），一次提炼决策硬门槛、★ 废标项、评分分工与响应格式",
            percent=48,
        )

    instructions = (
        "你是资深中国工程与技术服务类投标主管（拆标专家）。请通读上传的完整招标文件包（主文件+工程量清单+补遗/答疑/附件），"
        "一次性产出给管理层与写标团队直接使用的《招标速拆与决策分工表》结构化 JSON（思考过程务必简洁直接，严格依据原文，严禁编造）：\n"
        "1. **项目核心硬要素**：项目名称、招标编号、采购人/业主、代理机构、项目地点、最高限价（万元纯数字及说明）、投标保证金（万元及说明）、"
        "公告发布日、投标/响应截止日（YYYY-MM-DD，有补遗延期以最新为准；若原文仅写见平台公告则留空 null）、投标截止时分（仅原文对同一截止时刻明确载明时分时填 `bid_deadline_time`，格式 HH:MM；仅有日期则留空 null，严禁自行推测，且不得把投标保证金截止时间当作投标截止/开标时间）、投标有效期、服务期/工期、质保期、分包政策、联合体政策、付款方式、递交份数/电子标要求。\n"
        "2. **`hard_gates`（能不能投 · 管理层核心硬门槛，≤12 条）**：只提炼真正决定本公司能不能参与投标的实质门槛（维度分 4 类：资质准入 / 人员社保 / 业绩财务 / 限制前提），"
        "每条写清具体等级、证书、人数、金额、年份和社保口径及违背后果（`impact`）、出处章节（`source_location`）和原文关键短句（`source_quote`）。"
        "**严格剔除流程套话**：不要把盖章、签字、密封、装订、CA 加密、解密超时、逾期递交、未按格式编制等常规流程放进 `hard_gates`！\n"
        "3. **`disqualification_items`（完整废标红线表）**：提取全部带 ★、否决投标、无效投标、资格硬条件、实质性不可偏离条款，"
        "每条务必填写类别、负责角色（商务/技术/造价/行政）、具体出处章节（`source_location`，如「第二章 3.1 资质要求」「第三章 初步评审表」）及原文关键短句（`source_quote`，20～120字）。\n"
        "4. **`scoring_items`（评分细则与分工清单）**：逐条拆出商务分、技术分、报价分的所有评分项、精确分值（`max_score` 纯数字，总分须与招标文件满分严格闭合）、"
        "得分要点摘要、需要准备的证明/方案材料、建议负责角色（商务/技术/造价/行政）及出处章节（`source_location`）。\n"
        "5. **`qualification_checklist`（企业资格证照清单）**：营业执照、具体资质等级、安许证、ISO/QHSE、审计报告年份等。\n"
        "6. **`required_formats`（指定响应格式清单）**：招标文件响应文件格式中明确列出的固定表格与承诺书清单，标明是否须盖公章/法代签字及是否要求附法人/代理人身份证扫描件。\n"
        "7. **`risk_alerts`（项目排雷提醒）**：提炼 3～10 条写标与报价最容易踩坑的硬陷阱（务必检查是否存在**甲供材料/设备清单**避免重复报价、**招标代理服务费**由谁承担、严苛社保口径、特殊资质、严禁联合体、工程量清单 ★ 重点项限价、高额违约罚款条款等）。\n"
        "8. 同步精准填好业绩门槛（`perf_*`）、信誉网站与时效（`credit_*`）及人员社保口径（`personnel_*`，若要求附法人或代理人身份证则 `personnel_requires_id_card=true`），方便一键传给后续的成品标书审标模块。\n"
        "9. 若正文中出现 `...[招标主件因超长省略...]...` 提示，禁止据此断言省略页没有要求。\n"
        "10. **输出精简纪律**：思考过程务必极简直接；每条 `source_quote` 控制在 15～60 字核心短句，避免整段抄录导致输出超限。"
    )
    tail_instructions = (
        "你是投标拆标专家，正在审阅超长招标文件的【后半本/合同与技术规范补充窗口】（前半本的须知、评分与资格条件已由主窗拆解）。"
        "请专注从本段原文中补充提取：\n"
        "1. `disqualification_items`：本段中隐藏的 ★ 实质性技术要求、否决/废标条款、不可偏离项；\n"
        "2. `required_formats`：本段中出现的指定响应格式/表格/承诺书名称；\n"
        "3. `risk_alerts`：本段合同条款或技术规范中容易踩坑的硬陷阱（违约罚款、甲供材料/设备、超长质保、严苛验收/工期节点、隐蔽费用承担等）。\n"
        "严格依据原文输出，无新增项直接返回空列表 `[]`。"
    )
    tail_parsed: TenderUnpackTailSupplementOutput | None = None
    tail_meta: dict[str, Any] = {}
    try:
        if tail_text:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_main = pool.submit(
                    _call_scoped_deepseek,
                    store=store,
                    db=db,
                    operation="tender_unpack",
                    payload={
                        "source_files": base_criteria.get("source_files") or [],
                        "tender_bundle_text": redacted_tender,
                    },
                    instructions=instructions,
                    schema=TenderUnpackLLMOutput,
                    max_output_tokens=32000,
                    timeout_seconds=180,
                    http_caller=http_caller,
                )
                f_tail = pool.submit(
                    _call_scoped_deepseek,
                    store=store,
                    db=db,
                    operation="tender_unpack_tail",
                    payload={
                        "source_files": base_criteria.get("source_files") or [],
                        "tender_tail_text": tail_text,
                    },
                    instructions=tail_instructions,
                    schema=TenderUnpackTailSupplementOutput,
                    max_output_tokens=20000,
                    timeout_seconds=180,
                    http_caller=http_caller,
                )
                parsed, meta = f_main.result()
                try:
                    tail_parsed, tail_meta = f_tail.result()
                    if not still_omitted_tail:
                        # All omitted main pages were covered by the 2nd window! Keep only attachment notices if any.
                        truncation_notices = [n for n in truncation_notices if "招标主件" not in n]
                except Exception as tail_exc:
                    logger.warning("Tender unpack tail supplement failed: %s", type(tail_exc).__name__)
        else:
            parsed, meta = _call_scoped_deepseek(
                store=store,
                db=db,
                operation="tender_unpack",
                payload={
                    "source_files": base_criteria.get("source_files") or [],
                    "tender_bundle_text": redacted_tender,
                },
                instructions=instructions,
                schema=TenderUnpackLLMOutput,
                max_output_tokens=32000,
                timeout_seconds=180,
                http_caller=http_caller,
            )
    except ScopedAuditLLMError as exc:
        fallback["llm_meta"] = {"enabled": exc.code != "offline", "status": exc.code, "error": exc.message, "cost_cny": 0.0}
        fb_notices = list(fallback.get("coverage_notices") or [])
        fb_msg = (
            f"AI 深度拆解未完成（{exc.message}），当前仅展示本地规则初筛结果（部分核心要素、评分细则或指定格式可能未完整拆出），建议重新速拆或对照招标原件核对。"
            if exc.code != "offline"
            else "当前为离线模式，仅展示本地规则初筛结果；请对照招标原件核对完整要素。"
        )
        if fb_msg not in fb_notices:
            fb_notices.insert(0, fb_msg)
        fallback["coverage_notices"] = fb_notices
        if progress is not None:
            progress.finish_step("llm", detail=f"已回退本地规则拆解（{exc.code}）", status="skipped", percent=92)
        return fallback

    # Merge tail supplement (deduped) when mega-tender ran dual-window mode
    if tail_parsed is not None:
        existing_dq = {re.sub(r"\s+", "", d.clause)[:28] for d in parsed.disqualification_items}
        for d in tail_parsed.disqualification_items:
            sig = re.sub(r"\s+", "", d.clause)[:28]
            if sig and sig not in existing_dq:
                existing_dq.add(sig)
                parsed.disqualification_items.append(d)
        existing_fmt = {re.sub(r"\s+", "", f.form_name) for f in parsed.required_formats}
        for fm in tail_parsed.required_formats:
            sig = re.sub(r"\s+", "", fm.form_name)
            if sig and sig not in existing_fmt:
                existing_fmt.add(sig)
                parsed.required_formats.append(fm)
        existing_rk = {re.sub(r"\s+", "", r)[:24] for r in parsed.risk_alerts}
        for rk in tail_parsed.risk_alerts:
            sig = re.sub(r"\s+", "", rk)[:24]
            if sig and sig not in existing_rk:
                existing_rk.add(sig)
                parsed.risk_alerts.append(rk)
        meta["cost_cny"] = round(float(meta.get("cost_cny") or 0.0) + float(tail_meta.get("cost_cny") or 0.0), 6)
        meta["dual_window"] = True

    # Merge structured criteria cleanly so downstream Standalone Bid Audit inherits 100% of unpacked rules!
    merged_criteria = json.loads(json.dumps({k: v for k, v in base_criteria.items() if k != "_full_text"}, ensure_ascii=False))
    if parsed.project_name.strip():
        merged_criteria["project_name"] = parsed.project_name.strip()[:180]
    if parsed.tender_code and parsed.tender_code.strip():
        merged_criteria["tender_code"] = parsed.tender_code.strip()[:80]
    ceil_wan = _safe_float(parsed.ceiling_wan)
    if ceil_wan is not None:
        merged_criteria["ceiling_wan"] = round(ceil_wan, 4)
        merged_criteria["ceiling_yuan"] = float((Decimal(str(ceil_wan)) * Decimal(10_000)).quantize(Decimal("0.01")))
    dl = _parse_iso_date(parsed.bid_deadline)
    if dl is not None:
        merged_criteria["bid_deadline"] = dl.isoformat()
    if merged_criteria.get("bid_deadline") != base_criteria.get("bid_deadline"):
        # 补遗改期后只认可与新截止日同行的明确时分，绝不把旧日期的时分嫁接到新日期。
        new_deadline = merged_criteria.get("bid_deadline")
        llm_dl_time = _normalize_bid_deadline_time(parsed.bid_deadline_time)
        merged_dl_time = (
            llm_dl_time
            if llm_dl_time
            and new_deadline
            and _llm_deadline_time_grounded(full_text, llm_dl_time, str(new_deadline))
            else None
        )
    elif "bid_deadline_time" in base_criteria:
        merged_dl_time = _normalize_bid_deadline_time(base_criteria.get("bid_deadline_time"))
    else:
        llm_dl_time = _normalize_bid_deadline_time(parsed.bid_deadline_time)
        merged_dl_time = llm_dl_time if llm_dl_time and _llm_deadline_time_grounded(full_text, llm_dl_time) else None
    if merged_criteria.get("bid_deadline"):
        merged_criteria["bid_deadline_time"] = merged_dl_time
    ann = _parse_iso_date(parsed.announcement_date)
    if ann is not None:
        merged_criteria["announcement_date"] = ann.isoformat()

    perf = dict(merged_criteria.get("performance_requirements") or {})
    if parsed.perf_since_date or parsed.perf_scope_summary or parsed.perf_min_amount_wan or parsed.perf_min_count:
        perf["has_requirement"] = True
    p_since = _parse_iso_date(parsed.perf_since_date)
    if p_since is not None:
        perf["since_date"] = p_since.isoformat()
    if parsed.perf_since_expr.strip():
        perf["since_expr"] = parsed.perf_since_expr.strip()[:120]
    p_amt = _safe_float(parsed.perf_min_amount_wan)
    if p_amt is not None:
        perf["min_amount_wan"] = p_amt
    if parsed.perf_min_count is not None and 1 <= int(parsed.perf_min_count) <= 20:
        perf["min_count"] = int(parsed.perf_min_count)
    if parsed.perf_scope_summary.strip():
        perf["scope_summary"] = parsed.perf_scope_summary.strip()[:300]
    if parsed.perf_required_proofs:
        perf["required_proofs"] = list(dict.fromkeys(parsed.perf_required_proofs))
    merged_criteria["performance_requirements"] = perf

    cred = dict(merged_criteria.get("credit_requirements") or {})
    if parsed.credit_required_sites:
        cred["required_sites"] = list(dict.fromkeys(s.strip() for s in parsed.credit_required_sites if s.strip()))[:10]
    if parsed.credit_freshness_rule.strip():
        cred["freshness_rule"] = parsed.credit_freshness_rule.strip()[:200]
    merged_criteria["credit_requirements"] = cred

    pers = dict(merged_criteria.get("personnel_requirements") or {})
    if parsed.personnel_required_roles:
        pers["required_roles"] = list(dict.fromkeys(r.strip() for r in parsed.personnel_required_roles if r.strip()))[:12]
    if parsed.personnel_cert_keywords:
        pers["cert_keywords"] = list(dict.fromkeys(c.strip() for c in parsed.personnel_cert_keywords if c.strip()))[:15]
    if parsed.personnel_social_security_months is not None and 1 <= int(parsed.personnel_social_security_months) <= 36:
        pers["social_security_months"] = int(parsed.personnel_social_security_months)
    if parsed.personnel_social_security_mode != "unspecified":
        pers["social_security_mode"] = parsed.personnel_social_security_mode
    pers["requires_id_card"] = bool(parsed.personnel_requires_id_card)
    merged_criteria["personnel_requirements"] = pers

    qual = dict(merged_criteria.get("qualification_requirements") or {})
    if parsed.qualification_checklist:
        qual["keywords"] = [q.item_name.strip() for q in parsed.qualification_checklist if q.item_name.strip()][:15]
        qual["excerpts"] = [f"{q.item_name}：{q.requirement}" for q in parsed.qualification_checklist][:10]
    merged_criteria["qualification_requirements"] = qual

    if parsed.disqualification_items:
        merged_criteria["disqualification_excerpts"] = [
            f"[{d.category}] {d.clause}" for d in parsed.disqualification_items
        ][:16]
    if parsed.scoring_items:
        merged_criteria["scoring_excerpts"] = [
            f"[{s.section}{f'·{s.max_score}分' if s.max_score is not None else ''}] {s.item_name}：{s.criteria_summary}"
            for s in parsed.scoring_items
        ][:16]
    merged_criteria["llm_extraction"] = {
        "enabled": True,
        "status": "completed",
        "model": meta["model"],
        "cost_cny": meta["cost_cny"],
        "duration_ms": meta["duration_ms"],
        "source": "tender_unpack",
    }

    out_res = {
        "schema_version": "tender_unpack.v2",
        "key_facts": {
            "project_name": merged_criteria.get("project_name") or "",
            "tender_code": merged_criteria.get("tender_code"),
            "purchaser": parsed.purchaser.strip()[:160],
            "agency": parsed.agency.strip()[:160],
            "project_location": parsed.project_location.strip()[:160],
            "ceiling_wan": merged_criteria.get("ceiling_wan"),
            "ceiling_note": parsed.ceiling_note.strip()[:240],
            "bid_bond_wan": _safe_float(parsed.bid_bond_wan),
            "bid_bond_note": parsed.bid_bond_note.strip()[:200],
            "announcement_date": merged_criteria.get("announcement_date"),
            "bid_deadline": merged_criteria.get("bid_deadline"),
            "bid_deadline_time": merged_criteria.get("bid_deadline_time"),
            "bid_validity_days": parsed.bid_validity_days.strip()[:80],
            "service_period": parsed.service_period.strip()[:160],
            "warranty_period": parsed.warranty_period.strip()[:220],
            "subcontract_policy": parsed.subcontract_policy.strip()[:180],
            "consortium_policy": parsed.consortium_policy.strip()[:160],
            "payment_terms": parsed.payment_terms.strip()[:260],
            "delivery_requirement": parsed.delivery_requirement.strip()[:240],
        },
        "hard_gates": [h.model_dump() for h in parsed.hard_gates],
        "disqualification_items": [d.model_dump() for d in parsed.disqualification_items] or fallback["disqualification_items"],
        "scoring_items": [s.model_dump() for s in parsed.scoring_items] or fallback["scoring_items"],
        "qualification_checklist": [q.model_dump() for q in parsed.qualification_checklist] or fallback["qualification_checklist"],
        "performance_summary": perf,
        "personnel_summary": pers,
        "credit_summary": cred,
        "required_formats": [f.model_dump() for f in parsed.required_formats] or fallback["required_formats"],
        "risk_alerts": [r.strip() for r in parsed.risk_alerts if r.strip()][:14],
        "coverage_notices": truncation_notices,
        "tender_criteria": merged_criteria,
        "llm_meta": {
            "enabled": True,
            "status": "completed",
            "model": meta["model"],
            "cost_cny": meta["cost_cny"],
            "duration_ms": meta["duration_ms"],
            "input_chars": len(redacted_tender) + (len(tail_text) if tail_parsed is not None else 0),
            "full_verbatim": is_full_verbatim or (tail_parsed is not None and not still_omitted_tail),
            "dual_window": bool(meta.get("dual_window")),
            "truncation_notices": truncation_notices,
        },
    }
    return _ensure_v2_derived_fields(out_res)


# ---------------------------------------------------------------------------
# Excel Division-of-Labor Export
# ---------------------------------------------------------------------------

class TenderUnpackNotReadyError(FinalBidValidationError):
    """Raised when an unpack record is not ready for export or handoff."""


def validate_tender_unpack_handoff_ready(record: dict[str, Any]) -> None:
    """Reject failed/running records and records whose source files yielded no readable chars."""
    status = str(record.get("status") or "completed").strip().lower()
    if status == "running":
        raise TenderUnpackNotReadyError("招标速拆任务仍在处理中，请等待拆解完成后再建项、导出或带入审标")
    if status != "completed":
        raise TenderUnpackNotReadyError("该招标速拆任务未成功完成，无法建项、导出或带入审标，请重新拆解")
    res = record.get("result") if isinstance(record.get("result"), dict) else record.get("result_json")
    if not isinstance(res, dict):
        return
    criteria = res.get("tender_criteria")
    if not isinstance(criteria, dict):
        return
    source_files = criteria.get("source_files")
    if not isinstance(source_files, list):
        return
    for sf in source_files:
        if not isinstance(sf, dict) or "chars" not in sf:
            continue
        raw_chars = sf.get("chars")
        if raw_chars is None:
            continue
        try:
            chars = int(float(raw_chars))
        except (TypeError, ValueError):
            continue
        if chars <= 0:
            raise TenderUnpackNotReadyError(
                "该招标速拆记录存在未提取到有效正文的文件，无法建项、导出或带入审标，请重新拆解"
            )


def export_tender_unpack_xlsx(record: dict[str, Any]) -> bytes:
    """Render a 4-sheet Excel/WPS division-of-labor workbook from an unpacked tender record."""
    validate_tender_unpack_handoff_ready(record)
    res = record.get("result") or {}
    kf = res.get("key_facts") or {}
    title = kf.get("project_name") or record.get("title") or "招标文件速拆表"

    # Sheet 1: Key Facts + Disqualification Redlines
    bid_deadline_display = "—"
    if kf.get("bid_deadline"):
        bid_deadline_display = f"{kf['bid_deadline']} {kf['bid_deadline_time']}" if kf.get("bid_deadline_time") else str(kf["bid_deadline"])
    s1_rows: list[list[Any]] = [
        ["要素项", "招标明确内容", "备注/自查提示", "责任角色"],
        ["项目名称", kf.get("project_name") or record.get("title") or "—", "", "商务"],
        ["招标/项目编号", kf.get("tender_code") or "—", "全文封面、投标函、页眉务必核对一致", "商务"],
        ["采购人 / 业主", kf.get("purchaser") or "—", "", "商务"],
        ["招标代理机构", kf.get("agency") or "—", "", "商务"],
        ["项目实施地点", kf.get("project_location") or "—", "防止技术方案残留旧项目地名", "技术"],
        ["最高投标限价", f"{kf['ceiling_wan']} 万元" if kf.get("ceiling_wan") is not None else (kf.get("ceiling_note") or "未明确"), kf.get("ceiling_note") or "", "造价"],
        ["投标保证金", f"{kf['bid_bond_wan']} 万元" if kf.get("bid_bond_wan") is not None else (kf.get("bid_bond_note") or "未明确"), kf.get("bid_bond_note") or "", "财务/商务"],
        ["公告发布日期", kf.get("announcement_date") or "—", "信用查询截图须在公告日之后", "商务"],
        ["投标截止/开标日", bid_deadline_display, "所有证照有效期须覆盖开标日", "商务"],
        ["投标有效期", kf.get("bid_validity_days") or "—", "", "商务"],
        ["工期 / 服务期", kf.get("service_period") or "—", "投标函、偏差表与技术方案须一致", "商务/技术"],
        ["质保期 / 缺陷责任期", kf.get("warranty_period") or "—", "切勿残留总包终身责任模板", "商务/技术"],
        ["分包 / 联合体政策", f"分包：{kf.get('subcontract_policy') or '见原文'}；联合体：{kf.get('consortium_policy') or '见原文'}", "", "商务"],
        ["付款条款", kf.get("payment_terms") or "—", "", "商务/造价"],
        ["递交与封装要求", kf.get("delivery_requirement") or "—", "", "行政/商务"],
        ["", "", "", ""],
        ["序号 / 类别", "★ 废标红线与实质性条款摘录", "自查状态（□未核 □已响应）", "建议负责角色"],
    ]
    disq_header_row = len(s1_rows)
    for idx, d in enumerate(res.get("disqualification_items") or [], 1):
        s1_rows.append([
            f"{idx}. {d.get('category') or '废标项'}",
            d.get("clause") or "",
            f"□ 待核查（{d.get('source_location') or '见招标原文'}）",
            d.get("owner_role") or "商务",
        ])

    # Sheet 2: Scoring Breakdown & Division of Labor
    s2_rows: list[list[Any]] = [
        ["序号", "评审板块", "评分项名称", "满分分值", "评分要点与扣分标准", "需准备的方案/证明材料", "负责角色", "对接人", "完成状态"],
    ]
    total_score = 0.0
    has_numeric_score = False
    for idx, sc in enumerate(res.get("scoring_items") or [], 1):
        ms = sc.get("max_score")
        if isinstance(ms, (int, float)):
            total_score += float(ms)
            has_numeric_score = True
        s2_rows.append([
            idx,
            sc.get("section") or "技术分",
            sc.get("item_name") or "",
            ms if ms is not None else "见原文",
            sc.get("criteria_summary") or "",
            sc.get("evidence_needed") or "",
            sc.get("owner_role") or "技术",
            "",
            "□ 未开始",
        ])
    if has_numeric_score:
        s2_rows.append(["", "合计", f"共 {len(res.get('scoring_items') or [])} 项评分细则", round(total_score, 2), "", "", "", "", ""])

    # Sheet 3: Qualifications, Performance, Personnel & Credit
    s3_rows: list[list[Any]] = [
        ["板块", "要求项", "具体门槛与核验要点", "是否硬门槛", "负责角色", "备料状态"],
    ]
    for q in res.get("qualification_checklist") or []:
        s3_rows.append([
            "企业资格证照",
            q.get("item_name") or "",
            q.get("requirement") or "",
            "是（废标项）" if q.get("mandatory", True) else "加分/可选",
            q.get("owner_role") or "商务",
            "□ 待核",
        ])
    perf = res.get("performance_summary") or {}
    if perf:
        parts = []
        if perf.get("since_date"):
            parts.append(f"起算日：{perf['since_date']} 起（{perf.get('since_expr') or ''}）")
        if perf.get("min_amount_wan") is not None:
            parts.append(f"单笔金额 ≥ {perf['min_amount_wan']} 万元")
        if perf.get("min_count") is not None:
            parts.append(f"不少于 {perf['min_count']} 项")
        if perf.get("scope_summary"):
            parts.append(f"专业范围：{perf['scope_summary']}")
        if parts:
            s3_rows.append(["业绩门槛", "同类/类似项目业绩", "；".join(parts), "按招标规定", "商务", "□ 待核"])
    pers = res.get("personnel_summary") or {}
    if pers:
        pparts = []
        if pers.get("required_roles"):
            pparts.append("岗位：" + "、".join(pers["required_roles"]))
        if pers.get("cert_keywords"):
            pparts.append("证书：" + "、".join(pers["cert_keywords"]))
        if pers.get("social_security_months"):
            mode_txt = "近窗口内任意1个月" if pers.get("social_security_mode") == "any_in_window" else f"近 {pers['social_security_months']} 个月"
            pparts.append(f"社保：{mode_txt}")
        if pparts:
            s3_rows.append(["人员与社保", "关键人员配置及社保", "；".join(pparts), "按招标规定", "商务/技术", "□ 待核"])
    cred = res.get("credit_summary") or {}
    if cred.get("required_sites") or cred.get("freshness_rule"):
        s3_rows.append([
            "信誉截图",
            "信用网站查询记录",
            f"指定网站：{'、'.join(cred.get('required_sites') or ['见原文'])}；时效要求：{cred.get('freshness_rule') or '公告发布后至截标前'}",
            "是（废标项）",
            "商务",
            "□ 待核",
        ])

    # Sheet 4: Specified Response Formats
    s4_rows: list[list[Any]] = [
        ["序号", "指定响应格式/表式名称", "须盖公章", "须法代/授权人签字", "填写与注意事项", "完成状态"],
    ]
    for idx, rf in enumerate(res.get("required_formats") or [], 1):
        s4_rows.append([
            idx,
            rf.get("form_name") or "",
            "是" if rf.get("must_stamp", True) else "按需",
            "是" if rf.get("must_sign_legal_rep") else "按需",
            rf.get("note") or "",
            "□ 未填",
        ])

    # Sheet 5: Consolidated Material Preparation Checklist
    res_v2 = _ensure_v2_derived_fields(res)
    s5_rows: list[list[Any]] = [
        ["序号", "备料名称", "性质", "具体准备要点", "对应出处", "负责角色", "备料状态"],
    ]
    for idx, pr in enumerate(res_v2.get("prep_items") or [], 1):
        s5_rows.append([
            idx,
            pr.get("material_name") or "",
            "、".join(pr.get("source_tags") or ["常规"]),
            pr.get("detail") or "",
            "；".join(pr.get("source_hints") or []),
            pr.get("owner_role") or "商务",
            "□ 未备齐",
        ])

    return build_styled_xlsx([
        {
            "name": "1-硬条件与废标红线",
            "title_banner": f"《{title}》招标速拆 — 项目硬条件与 ★ 废标红线表",
            "rows": s1_rows,
            "header_rows": {1, disq_header_row},
            "widths": [22, 58, 30, 14],
        },
        {
            "name": "2-评分细则与分工表",
            "title_banner": f"《{title}》评分细则拆解与团队分工清单",
            "rows": s2_rows,
            "header_rows": {1},
            "widths": [8, 12, 24, 11, 48, 30, 12, 12, 12],
        },
        {
            "name": "3-资格业绩与人员清单",
            "title_banner": f"《{title}》资格证照、业绩门槛、人员与信誉核验清单",
            "rows": s3_rows,
            "header_rows": {1},
            "widths": [16, 24, 56, 14, 12, 12],
        },
        {
            "name": "4-指定响应格式清单",
            "title_banner": f"《{title}》指定响应格式与签章清单",
            "rows": s4_rows,
            "header_rows": {1},
            "widths": [8, 34, 12, 16, 40, 12],
        },
        {
            "name": "5-备料总清单",
            "title_banner": f"《{title}》按材料去重归并的备料总清单",
            "rows": s5_rows,
            "header_rows": {1},
            "widths": [8, 28, 14, 48, 26, 12, 12],
        },
    ])


# ---------------------------------------------------------------------------
# Persistence & Service Functions
# ---------------------------------------------------------------------------

def _serialize_unpack(row: dict[str, Any], *, include_detail: bool = False, owner_username: str | None = None) -> dict[str, Any]:
    raw_res = row.get("result_json") if isinstance(row.get("result_json"), dict) else {}
    status = str(row.get("status") or "completed")
    res = _ensure_v2_derived_fields(raw_res) if (status == "completed" and raw_res) else raw_res
    raw_files = row.get("tender_files_json") if isinstance(row.get("tender_files_json"), list) else []
    files_public = [
        {
            "file_id": str(f.get("file_id") or ""),
            "filename": str(f.get("filename") or ""),
            "role": "main" if f.get("role") == "main" else "attachment",
            "format": str(f.get("format") or "pdf"),
            "size_bytes": int(f.get("size_bytes") or 0),
            "pages": int(f.get("pages") or 0),
        }
        for f in raw_files
        if isinstance(f, dict) and f.get("filename")
    ]
    out: dict[str, Any] = {
        "unpack_id": row["unpack_id"],
        "owner_user_id": row["owner_user_id"],
        "owner_username": owner_username,
        "status": status,
        "progress_id": row.get("progress_id") or None,
        "error_message": row.get("error_message") or None,
        "title": row["title"],
        "project_name": row.get("project_name") or row["title"],
        "tender_code": row.get("tender_code"),
        "ceiling_wan": float(row["ceiling_wan"]) if row.get("ceiling_wan") is not None else None,
        "bid_deadline_date": row["bid_deadline_date"].isoformat() if row.get("bid_deadline_date") else None,
        "announcement_date": row["announcement_date"].isoformat() if row.get("announcement_date") else None,
        "primary_filename": row["primary_filename"],
        "tender_files": files_public,
        "hard_gate_count": len(res.get("hard_gates") or []),
        "prep_count": len(res.get("prep_items") or []),
        "disqualification_count": len(res.get("disqualification_items") or []),
        "scoring_count": len(res.get("scoring_items") or []),
        "qualification_count": len(res.get("qualification_checklist") or []),
        "format_count": len(res.get("required_formats") or []),
        "risk_alert_count": len(res.get("risk_alerts") or []),
        "llm_status": (res.get("llm_meta") or {}).get("status") or ("running" if status == "running" else "offline"),
        "llm_cost_cny": float((res.get("llm_meta") or {}).get("cost_cny") or 0.0),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }
    if include_detail:
        out["result"] = res if res else None
    return out


def _validate_and_store_unpack_files(
    unpack_id: str,
    store: LocalStore,
    tender_files: list[tuple[str, bytes]],
    *,
    progress: TenderUnpackProgress | None = None,
) -> tuple[list[tuple[str, bytes]], list[dict[str, Any]]]:
    prepared: list[tuple[str, bytes]] = []
    stored_records: list[dict[str, Any]] = []
    total_files = len(tender_files)
    for idx, (raw_name, blob) in enumerate(tender_files):
        safe_name = Path(raw_name).name[:240]
        if progress is not None:
            progress.update_step(
                "ingest",
                label=f"正在校验招标文件（{idx + 1}/{total_files}）…",
                detail=f"校验并归档：《{safe_name[:50]}》",
                percent=6 + int(((idx + 1) / max(1, total_files)) * 10),
            )
        lower = safe_name.lower()
        if lower.endswith((".xlsx", ".xlsm")):
            try:
                _read_xlsx_bytes_text(blob)
            except Exception as exc:
                raise FinalBidValidationError(f"招标附件《{safe_name}》无法读取（{exc}），请确认未设置打开密码。") from exc
            ext = "xlsm" if lower.endswith(".xlsm") else "xlsx"
        elif lower.endswith(".txt"):
            ext = "txt"
        elif lower.endswith(".pdf") or (not lower.endswith(".docx") and b"%PDF-" in blob[:1024]):
            _load_pdf_with_validation(blob)
            ext = "pdf"
        else:
            try:
                _load_docx_with_rescue(blob, run_wps=False)
            except Exception:
                try:
                    _extract_docx_natural_order_text(blob)
                except Exception as exc:
                    raise FinalBidValidationError(f"招标 Word 文件《{safe_name}》无法读取，请确认未加密且未损坏。") from exc
            ext = "docx"

        fid = f"tf{idx + 1}_{uuid4().hex[:6]}"
        storage_key = f"tender-unpack/{unpack_id}/{fid}.{ext}"
        sha = hashlib.sha256(blob).hexdigest()
        _store_immutable_bytes(store, storage_key, blob)
        prepared.append((safe_name, blob))
        stored_records.append({
            "file_id": fid,
            "filename": safe_name,
            "role": "main" if idx == 0 else "attachment",
            "format": ext,
            "storage_key": storage_key,
            "sha256": sha,
            "size_bytes": len(blob),
            "pages": 0,
        })
    return prepared, stored_records


def _tender_text_has_readable_chars(text: str) -> bool:
    return _tender_ocr_has_readable(text)


_OCR_REASON_ZH: dict[str, str] = {
    "ocr_disabled": "未启用 OCR 识别",
    "ocr_engine_unconfigured": "OCR 引擎未配置",
    "ocr_no_readable_text": "OCR 未识别到可读正文",
    "ocr_partial_unread": "部分页面未识别到可读正文",
    "consecutive_unreachable": "OCR 服务连续不可达，已停止后续识别",
    "scanned_ratio_below_threshold": "扫描页比例未达自动识别条件",
    "OCR_EMPTY_TEXT": "OCR 未返回有效正文（仅空文、页码或分隔符）",
    "OCR_BUDGET_EXHAUSTED": "超出 OCR 页数预算，未识别",
    "OCR_UNREACHABLE": "OCR 服务不可达",
    "OCR_ABORTED_UNREACHABLE": "OCR 服务连续不可达，已停止后续识别",
    "OCR_FAILED": "OCR 识别失败",
    "OCR_UNCONFIGURED": "OCR 引擎未配置",
    "empty": "OCR 未返回有效正文（仅空文、页码或分隔符）",
    "unreachable": "OCR 服务不可达",
    "failed": "OCR 识别失败",
    "skipped": "超出 OCR 页数预算，未识别",
}


def _ocr_reason_zh(value: Any, fallback: str = "OCR 未识别到可读正文") -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    mapped = _OCR_REASON_ZH.get(raw)
    if mapped:
        return mapped
    if re.search(r"[\u4e00-\u9fff]", raw):
        return raw
    return fallback


def _empty_tender_body_error(fname: str, role: str, sf: dict[str, Any]) -> FinalBidValidationError:
    pages = int(sf.get("pages") or 0)
    unread = [int(p) for p in (sf.get("ocr_unread_pages") or []) if str(p).isdigit()]
    page_list = unread if unread else (list(range(1, pages + 1)) if pages > 0 else [1])
    shown = page_list[:4]
    page_txt = "、".join(f"第{p}页" for p in shown)
    if len(page_list) > 4:
        page_txt += f"等共{len(page_list)}页"
    raw_failures = list(sf.get("ocr_failures") or [])
    failures = [f for f in raw_failures if isinstance(f, dict)]
    error_codes: list[str] = []
    for fail in failures:
        code = str(fail.get("error_code") or "").strip()
        if code and code not in error_codes:
            error_codes.append(code)
    ocr_reason = str(sf.get("ocr_reason") or "")
    reasons: list[str] = []
    if ocr_reason:
        reasons.append(_ocr_reason_zh(ocr_reason))
    for fail in failures:
        code = str(fail.get("error_code") or "").strip()
        why = _OCR_REASON_ZH.get(code)
        if not why:
            why = _ocr_reason_zh(fail.get("reason") or fail.get("status"), "OCR 识别异常")
        reasons.append(why)
    reasons = [r for r in reasons if r]
    reason_txt = f"；未读/失败原因：{'；'.join(dict.fromkeys(reasons))}" if reasons else ""
    label = "招标主文件" if role == "main" else "招标附件"
    err = FinalBidValidationError(
        f"{label}《{fname}》{page_txt}未读取到可读正文{reason_txt}。无法完成速拆，请人工核实该文件是否为纯图片/扫描件、OCR 是否可用或文件是否为空。"
    )
    err.ocr_reason = ocr_reason
    err.error_code = error_codes[0] if error_codes else ocr_reason
    err.error_codes = error_codes
    err.ocr_failures = raw_failures
    return err


def _run_unpack_analysis_core(
    db: Database,
    store: LocalStore,
    prepared: list[tuple[str, bytes]],
    stored_records: list[dict[str, Any]],
    *,
    run_ocr: bool,
    progress: TenderUnpackProgress,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> dict[str, Any]:
    total_files = len(prepared)
    progress.finish_step("ingest", detail=f"已校验并归档 {total_files} 份招标文件", percent=18)
    progress.start_step(
        "parse",
        label="正在提取招标正文、表格与初步条件…",
        detail=f"开始读取 {total_files} 份招标文件",
        percent=20,
    )

    def _on_file(fi: int, ftotal: int, fname: str) -> None:
        pct = 20 + int((fi / max(1, ftotal)) * 14)
        progress.update_step(
            "parse",
            label=f"正在提取招标正文（{fi}/{ftotal}）…",
            detail=f"按自然顺序读取《{fname[:48]}》段落与表格",
            percent=pct,
        )

    def _on_ocr(oi: int, ototal: int, eng_lbl: str) -> None:
        pct = 26 + int((oi / max(1, ototal)) * 16)
        progress.update_step(
            "parse",
            label=f"{eng_lbl} 正在识别招标扫描页（{oi}/{ototal} 页）…",
            detail=f"已完成扫描页识别 {oi} / {ototal} 页",
            percent=pct,
        )

    base_criteria = extract_tender_bundle_criteria(
        prepared,
        store=store,
        run_ocr=run_ocr,
        ocr_transport=ocr_transport,
        include_full_text=True,
        on_file_progress=_on_file,
        on_ocr_progress=_on_ocr,
    )
    full_text = str(base_criteria.pop("_full_text", "") or "")
    per_file_texts = list(base_criteria.pop("_per_file_texts", []) or [])
    source_file_meta = list(base_criteria.get("source_files") or [])
    for file_i, (fname, role, txt) in enumerate(per_file_texts):
        sf = source_file_meta[file_i] if file_i < len(source_file_meta) else {}
        sf = sf if isinstance(sf, dict) else {}
        unread_pages = list(sf.get("ocr_unread_pages") or [])
        ocr_status = str(sf.get("ocr_status") or "not_needed")
        ocr_failures = list(sf.get("ocr_failures") or [])
        if (
            not _tender_text_has_readable_chars(txt)
            or (unread_pages and (ocr_status != "not_needed" or ocr_failures))
        ):
            raise _empty_tender_body_error(fname, role, sf)
    total_ocr_pages = 0
    for rec, sf in zip(stored_records, base_criteria.get("source_files") or []):
        rec["pages"] = int(sf.get("pages") or 0)
        total_ocr_pages += int(sf.get("ocr_pages") or 0)

    parse_detail = f"已提取 {len(full_text):,} 字" + (f"（含扫描页识图 {total_ocr_pages} 页）" if total_ocr_pages > 0 else "")
    progress.finish_step("parse", detail=parse_detail, percent=44)

    result = _enrich_unpack_with_llm(
        full_text,
        base_criteria,
        store=store,
        db=db,
        http_caller=llm_http_caller,
        progress=progress,
    )
    # Run cross-file quantity/unit conflict checks & score reconciliation
    qty_conflicts = _check_cross_file_qty_conflicts(per_file_texts)
    result = _ensure_v2_derived_fields(result)
    result["consistency_checks"] = qty_conflicts
    if qty_conflicts:
        existing_alerts = list(result.get("risk_alerts") or [])
        for cf in qty_conflicts:
            alert_line = f"【跨文件核对预警】{cf['title']}：{cf['detail']}"
            if alert_line not in existing_alerts:
                existing_alerts.insert(0, alert_line)
        result["risk_alerts"] = existing_alerts[:14]

    llm_status = (result.get("llm_meta") or {}).get("status")
    if llm_status in {"completed", "ok"}:
        dq_cnt = len(result.get("disqualification_items") or [])
        sc_cnt = len(result.get("scoring_items") or [])
        hg_cnt = len(result.get("hard_gates") or [])
        progress.finish_step("llm", detail=f"{hg_cnt} 条决策硬门槛 · {dq_cnt} 红线 · {sc_cnt} 评分", percent=93)

    return result


def create_tender_unpack(
    db: Database,
    store: LocalStore,
    actor_id: str,
    *,
    tender_files: list[tuple[str, bytes]],
    title: str = "",
    run_ocr: bool = True,
    progress_id: str | None = None,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> dict[str, Any]:
    if not tender_files:
        raise FinalBidValidationError("请至少上传 1 份招标文件（PDF / DOCX / XLSX / XLSM / TXT）")

    progress = TenderUnpackProgress(actor_id, progress_id, file_count=len(tender_files), run_ocr=run_ocr)
    unpack_id = uuid4().hex

    try:
        prepared, stored_records = _validate_and_store_unpack_files(unpack_id, store, tender_files, progress=progress)
        result = _run_unpack_analysis_core(
            db,
            store,
            prepared,
            stored_records,
            run_ocr=run_ocr,
            progress=progress,
            ocr_transport=ocr_transport,
            llm_http_caller=llm_http_caller,
        )
        progress.start_step("save", label="正在生成分工表并入库归档…", detail="写入拆标记录与审标条件包", percent=95)
        kf = result["key_facts"]
        eff_title = (title or "").strip()[:220] or kf.get("project_name") or Path(stored_records[0]["filename"]).stem[:220]
        ceil_val = Decimal(str(kf["ceiling_wan"])).quantize(Decimal("0.0001")) if kf.get("ceiling_wan") is not None else None
        dl_dt = _parse_iso_date(kf.get("bid_deadline"))
        ann_dt = _parse_iso_date(kf.get("announcement_date"))

        with db._transaction() as conn:
            actor = db._actor(conn, actor_id, lock=True)
            row = conn.execute(
                """INSERT INTO tender_unpack_records (
                       unpack_id, owner_user_id, status, progress_id, title, project_name, tender_code,
                       ceiling_wan, bid_deadline_date, announcement_date,
                       primary_filename, tender_files_json, result_json
                   ) VALUES (%s, %s, 'completed', %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                   RETURNING *""",
                (
                    unpack_id,
                    actor["user_id"],
                    progress_id or None,
                    eff_title,
                    (kf.get("project_name") or eff_title)[:240],
                    (kf.get("tender_code") or None),
                    ceil_val,
                    dl_dt,
                    ann_dt,
                    stored_records[0]["filename"],
                    json.dumps(stored_records, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False),
                ),
            ).fetchone()
            db._audit(
                conn,
                "tender_unpack.created",
                actor_id=actor["user_id"],
                provenance={"unpack_id": unpack_id, "files": len(stored_records), "title": eff_title[:100]},
            )
            owner_username = actor["username"]

        progress.complete(f"已生成 {len(result.get('hard_gates') or [])} 条核心门槛、{len(result.get('disqualification_items') or [])} 条废标红线与 {len(result.get('scoring_items') or [])} 项评分分工")
        return _serialize_unpack(dict(row), include_detail=True, owner_username=owner_username)
    except Exception as exc:
        progress.fail(str(exc) or type(exc).__name__)
        raise


def start_tender_unpack_async(
    db: Database,
    store: LocalStore,
    actor_id: str,
    *,
    tender_files: list[tuple[str, bytes]],
    title: str = "",
    run_ocr: bool = True,
    progress_id: str | None = None,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> dict[str, Any]:
    """Validate & store tender files immediately, insert a `running` record, and execute DeepSeek unpack in background.

    Survives browser tab switching and page refreshes cleanly!
    """
    if not tender_files:
        raise FinalBidValidationError("请至少上传 1 份招标文件（PDF / DOCX / XLSX / XLSM / TXT）")

    unpack_id = uuid4().hex
    eff_progress_id = (progress_id or "").strip() or f"up_{unpack_id[:16]}"
    progress = TenderUnpackProgress(actor_id, eff_progress_id, file_count=len(tender_files), run_ocr=run_ocr)
    prepared, stored_records = _validate_and_store_unpack_files(unpack_id, store, tender_files, progress=progress)

    init_title = (title or "").strip()[:220] or Path(stored_records[0]["filename"]).stem[:220]
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id, lock=True)
        row = conn.execute(
            """INSERT INTO tender_unpack_records (
                   unpack_id, owner_user_id, status, progress_id, title, project_name,
                   primary_filename, tender_files_json, result_json
               ) VALUES (%s, %s, 'running', %s, %s, %s, %s, %s::jsonb, '{}'::jsonb)
               RETURNING *""",
            (
                unpack_id,
                actor["user_id"],
                eff_progress_id,
                init_title,
                init_title[:240],
                stored_records[0]["filename"],
                json.dumps(stored_records, ensure_ascii=False),
            ),
        ).fetchone()
        owner_username = actor["username"]

    def _worker() -> None:
        try:
            result = _run_unpack_analysis_core(
                db,
                store,
                prepared,
                stored_records,
                run_ocr=run_ocr,
                progress=progress,
                ocr_transport=ocr_transport,
                llm_http_caller=llm_http_caller,
            )
            progress.start_step("save", label="正在生成分工表并入库归档…", detail="写入拆标记录与审标条件包", percent=95)
            kf = result["key_facts"]
            eff_title = (title or "").strip()[:220] or kf.get("project_name") or init_title
            ceil_val = Decimal(str(kf["ceiling_wan"])).quantize(Decimal("0.0001")) if kf.get("ceiling_wan") is not None else None
            dl_dt = _parse_iso_date(kf.get("bid_deadline"))
            ann_dt = _parse_iso_date(kf.get("announcement_date"))
            with db._transaction() as conn:
                conn.execute(
                    """UPDATE tender_unpack_records
                          SET status = 'completed',
                              error_message = NULL,
                              title = %s,
                              project_name = %s,
                              tender_code = %s,
                              ceiling_wan = %s,
                              bid_deadline_date = %s,
                              announcement_date = %s,
                              tender_files_json = %s::jsonb,
                              result_json = %s::jsonb,
                              updated_at = clock_timestamp()
                        WHERE unpack_id = %s""",
                    (
                        eff_title,
                        (kf.get("project_name") or eff_title)[:240],
                        (kf.get("tender_code") or None),
                        ceil_val,
                        dl_dt,
                        ann_dt,
                        json.dumps(stored_records, ensure_ascii=False),
                        json.dumps(result, ensure_ascii=False),
                        unpack_id,
                    ),
                )
                db._audit(
                    conn,
                    "tender_unpack.created",
                    actor_id=actor_id,
                    provenance={"unpack_id": unpack_id, "files": len(stored_records), "title": eff_title[:100]},
                )
            progress.complete(f"已生成 {len(result.get('hard_gates') or [])} 条核心门槛、{len(result.get('disqualification_items') or [])} 条废标红线与 {len(result.get('scoring_items') or [])} 项评分分工")
        except Exception as exc:
            logger.exception("Background tender unpack failed for %s", unpack_id)
            err_msg = str(exc)[:300] or type(exc).__name__
            progress.fail(err_msg)
            try:
                with db._transaction() as conn:
                    conn.execute(
                        """UPDATE tender_unpack_records
                              SET status = 'failed',
                                  error_message = %s,
                                  updated_at = clock_timestamp()
                            WHERE unpack_id = %s""",
                        (err_msg, unpack_id),
                    )
            except Exception:
                logger.exception("Failed to persist failed status for tender unpack %s", unpack_id)

    t = threading.Thread(target=_worker, name=f"tender-unpack-{unpack_id[:8]}", daemon=True)
    t.start()
    return _serialize_unpack(dict(row), include_detail=True, owner_username=owner_username)


def list_tender_unpacks(db: Database, actor_id: str) -> list[dict[str, Any]]:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        if actor["role"] == "superadmin":
            rows = conn.execute(
                """SELECT r.*, u.username AS owner_username
                     FROM tender_unpack_records r
                     LEFT JOIN users u ON u.user_id = r.owner_user_id
                    WHERE NOT r.archived
                    ORDER BY r.updated_at DESC, r.created_at DESC
                    LIMIT 100"""
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT r.*, u.username AS owner_username
                     FROM tender_unpack_records r
                     LEFT JOIN users u ON u.user_id = r.owner_user_id
                    WHERE NOT r.archived AND r.owner_user_id = %s
                    ORDER BY r.updated_at DESC, r.created_at DESC
                    LIMIT 100""",
                (actor["user_id"],),
            ).fetchall()
    return [_serialize_unpack(dict(r), include_detail=False, owner_username=r.get("owner_username")) for r in rows]


def get_tender_unpack(db: Database, actor_id: str, unpack_id: str) -> dict[str, Any]:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            """SELECT r.*, u.username AS owner_username
                 FROM tender_unpack_records r
                 LEFT JOIN users u ON u.user_id = r.owner_user_id
                WHERE r.unpack_id = %s AND NOT r.archived""",
            (unpack_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
    return _serialize_unpack(dict(row), include_detail=True, owner_username=row.get("owner_username"))


def archive_tender_unpack(db: Database, actor_id: str, unpack_id: str) -> None:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id, lock=True)
        row = conn.execute(
            "SELECT unpack_id, owner_user_id FROM tender_unpack_records WHERE unpack_id = %s AND NOT archived FOR UPDATE",
            (unpack_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
        conn.execute(
            "UPDATE tender_unpack_records SET archived = true, updated_at = clock_timestamp() WHERE unpack_id = %s",
            (unpack_id,),
        )


def load_tender_unpack_for_audit_handoff(
    db: Database,
    store: LocalStore,
    actor_id: str,
    unpack_id: str,
) -> tuple[list[tuple[str, bytes]], dict[str, Any]]:
    """Load stored tender file bytes + pre-extracted criteria from a tender_unpack record for Standalone Audit handoff."""
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            "SELECT * FROM tender_unpack_records WHERE unpack_id = %s AND NOT archived",
            (unpack_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
        validate_tender_unpack_handoff_ready(dict(row))
    raw_files = row.get("tender_files_json") if isinstance(row.get("tender_files_json"), list) else []
    files_out: list[tuple[str, bytes]] = []
    for f in raw_files:
        if not isinstance(f, dict) or not f.get("storage_key"):
            continue
        p = store.resolve(str(f["storage_key"]))
        if p.is_file():
            files_out.append((str(f.get("filename") or "招标文件.pdf"), p.read_bytes()))
    res = row.get("result_json") if isinstance(row.get("result_json"), dict) else {}
    criteria = dict(res.get("tender_criteria") or {})
    return files_out, criteria


def create_project_from_tender_unpack(
    db: Database,
    library: Any,
    actor_id: str,
    unpack_id: str,
) -> dict[str, Any]:
    """One-click handoff: create an AI bid-writing project pre-loaded with the unpacked tender files (zero re-upload)."""
    import shutil
    import tempfile
    from .uploads import IncomingFile, LibraryProblem

    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            "SELECT * FROM tender_unpack_records WHERE unpack_id = %s AND NOT archived",
            (unpack_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
        validate_tender_unpack_handoff_ready(dict(row))

    res = row.get("result_json") if isinstance(row.get("result_json"), dict) else {}
    kf = res.get("key_facts") if isinstance(res.get("key_facts"), dict) else {}
    raw_name = (
        str(kf.get("project_name") or "").strip()
        or str(row.get("project_name") or "").strip()
        or str(row.get("title") or "").strip()
        or "招标项目"
    )
    project_name = raw_name.replace("\x00", "")[:180].strip() or "招标项目"
    project = db.create_project(actor_id, project_name)
    project_id = project["project_id"]

    raw_files = row.get("tender_files_json") if isinstance(row.get("tender_files_json"), list) else []
    imported: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    store = library.store

    with tempfile.TemporaryDirectory(prefix="unpack-to-proj-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, meta in enumerate(raw_files):
            if not isinstance(meta, dict) or not meta.get("storage_key"):
                continue
            fname = str(meta.get("filename") or f"tender_{idx + 1}.pdf").strip()
            src_path = store.resolve(str(meta["storage_key"]))
            if not src_path.is_file():
                skipped.append({"filename": fname, "reason": "原件文件已缺失，请手动补传"})
                continue
            # Copy to an isolated temp path so library._publish_original never mutates tender_unpack storage.
            ext = Path(fname).suffix.lower()
            tmp_file = tmp_root / f"f_{idx}{ext}"
            shutil.copyfile(src_path, tmp_file)
            data = tmp_file.read_bytes()
            incoming = IncomingFile(
                temporary=tmp_file,
                filename=fname,
                sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
            )
            try:
                saved = library.add_input(actor_id, project_id, incoming, "tender")
                imported.append({
                    "input_id": saved["input_id"],
                    "filename": saved["filename"],
                    "format": saved["format"],
                })
            except LibraryProblem as exc:
                skipped.append({"filename": fname, "reason": exc.message})
            except Exception as exc:
                skipped.append({"filename": fname, "reason": str(exc)[:160] or "格式暂不支持写标直接导入"})

    return {
        "project_id": project_id,
        "project_name": project["name"],
        "unpack_id": unpack_id,
        "imported_files": imported,
        "skipped_files": skipped,
    }


def load_matching_unpack_blueprint(
    db: Database,
    actor_id: str,
    tender_sha256: str | list[str] | tuple[str, ...] | set[str],
    *,
    unpack_id: str | None = None,
    connection: Any = None,
) -> dict[str, Any] | None:
    """Return a compact, reference-only blueprint from a completed Tender Unpack matching this tender.

    Looks up explicit ``unpack_id`` first (enforcing ownership), or falls back to the caller's
    most recent completed unpack record whose frozen tender files intersect ``tender_sha256``.
    Reuses an existing DB ``connection`` when supplied to avoid nested transactions.
    Never raises on missing records.
    """
    if isinstance(tender_sha256, str):
        target_shas = {tender_sha256.strip().lower()} if tender_sha256.strip() else set()
    else:
        target_shas = {str(s or "").strip().lower() for s in (tender_sha256 or ()) if str(s or "").strip()}
    if not target_shas and not unpack_id:
        return None
    row: dict[str, Any] | None = None

    def _query(conn) -> dict[str, Any] | None:
        actor = db._actor(conn, actor_id)
        is_admin = actor.get("role") == "superadmin"
        if unpack_id:
            cand = conn.execute(
                "SELECT * FROM tender_unpack_records WHERE unpack_id = %s AND NOT archived AND status = 'succeeded'",
                (unpack_id,),
            ).fetchone()
            if cand is not None and (is_admin or cand.get("owner_user_id") == actor["user_id"]):
                return dict(cand)
        if target_shas:
            if is_admin:
                cands = conn.execute(
                    """SELECT * FROM tender_unpack_records
                        WHERE NOT archived AND status = 'succeeded'
                        ORDER BY created_at DESC LIMIT 30"""
                ).fetchall()
            else:
                cands = conn.execute(
                    """SELECT * FROM tender_unpack_records
                        WHERE owner_user_id = %s AND NOT archived AND status = 'succeeded'
                        ORDER BY created_at DESC LIMIT 30""",
                    (actor["user_id"],),
                ).fetchall()
            for cand in cands or ():
                files = cand.get("tender_files_json") if isinstance(cand.get("tender_files_json"), list) else []
                if any(str(item.get("sha256") or "").strip().lower() in target_shas for item in files if isinstance(item, dict)):
                    return dict(cand)
        return None

    try:
        if connection is not None:
            row = _query(connection)
        else:
            with db._transaction() as conn:
                row = _query(conn)
    except Exception:
        return None
    if row is None:
        return None
    res = row.get("result_json") if isinstance(row.get("result_json"), dict) else {}
    if not res:
        return None
    raw_kf = res.get("key_facts") if isinstance(res.get("key_facts"), dict) else {}
    compact_kf = {k: v for k, v in raw_kf.items() if v not in (None, "", [], {})}
    return {
        "schema_version": "tender_unpack_blueprint.v1",
        "source_unpack_id": str(row.get("unpack_id") or ""),
        "reference_only": True,
        "notice": "来自前置「招标速拆」的结构化参考摘要，仅用于快速导航与防漏核对；所有金额、日期、资格条件与原表结构均须回查冻结招标原件核实。",
        "key_facts": compact_kf,
        "hard_gates": (res.get("hard_gates") or [])[:20],
        "disqualification_items": (res.get("disqualification_items") or [])[:25],
        "scoring_items": (res.get("scoring_items") or [])[:40],
        "required_formats": (res.get("required_formats") or [])[:30],
        "performance_summary": res.get("performance_summary") or {},
        "personnel_summary": res.get("personnel_summary") or {},
        "credit_summary": res.get("credit_summary") or {},
        "risk_alerts": (res.get("risk_alerts") or [])[:12],
    }
