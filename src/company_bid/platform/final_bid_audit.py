"""Deterministic zero-LLM pre-submission audit engine for user-uploaded final bid DOCX files.

Features:
- Pluggable check registry (`CHECK_REGISTRY`) so new colleague-suggested review rules can be
  added without touching orchestration or UI code.
- Pure-Python DOCX structural checks: residual `【待办】` & yellow highlights, unfilled blanks /
  raw ref leaks, Chinese uppercase vs lowercase pricing, cross-section pricing & ceiling &
  table arithmetic verification, signing date vs bid deadline logic, live company archive
  compliance (resigned/assigned staff & expired certs), and project identity consistency.
- Real WPS Writer field refresh (TOC + PAGEREF) and delivery PDF export reusing
  `deepseek_harness.preview`, with graceful degradation when WPS COM is unavailable.
- Structured diff against the project's AI-generated semi-finished draft (ready for V2
  controlled asset harvesting without schema changes).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
from io import BytesIO
import json
import logging
from pathlib import Path
import re
import tempfile
import unicodedata
from typing import Callable
from uuid import uuid4
import zipfile

from docx import Document
from docx.oxml.ns import qn
from PIL import Image
from pypdf import PdfReader

from ..storage import LocalStore, _sync_directory
from .db import Database, NotFound
from .semi_finished_runner import harness_dir
from .store import DOCX_MEDIA_TYPE

logger = logging.getLogger(__name__)

PDF_MEDIA_TYPE = "application/pdf"
AUDIT_SCHEMA_VERSION = "final_bid_audit.v1"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class FinalBidValidationError(ValueError):
    """Explicit user-facing validation error for uploaded final bid files."""

# ---------------------------------------------------------------------------
# Regexes & Chinese Uppercase Amount Parser
# ---------------------------------------------------------------------------

_TODO_TAG_RE = re.compile(r"【\s*待办(?:\s*[-－—]\s*P([0-3]))?[^】]{0,160}】|\[\s*待办(?:\s*[-－—]\s*P([0-3]))?[^\]]{0,160}\]")
_RAW_REF_RE = re.compile(r"\[\[(?:page|link):[^\[\]\r\n]+\]\]")
_FIELD_ERR_RE = re.compile(
    r"错误\s*!\s*未定义|错误\s*!\s*未找到引用源|Error!\s*(?:Reference source not found|Bookmark not defined|Not a valid bookmark)|更新页码|更新目录",
    re.IGNORECASE,
)
_HARD_PLACEHOLDER_RE = re.compile(
    r"待经办(?:核填|确认|核算|填写|决定)|待核填|请填写[^\s，。；）】]{0,20}|XXXX|\{\{[^{}]{1,40}\}\}|（\s*填写[^）]{0,16}）"
)
_DATE_BLANK_RE = re.compile(
    r"(?:20)?_{2,6}\s*年\s*_{1,4}\s*月\s*_{1,4}\s*日|202_\s*年\s*_\s*月\s*_\s*日|(?<![0-9一二三四五六七八九十〇零])年\s{2,}月\s{2,}日"
)
_EXPLICIT_DATE_RE = re.compile(
    r"(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?"
)
_TENDER_CODE_RE = re.compile(
    r"(?:招标编号|项目编号|采购编号|文件编号)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9\-_/]{4,40})"
)
_CEILING_RE = re.compile(
    r"(?:最高(?:投标)?限价|控制价|最高控制价|预算金额)[^0-9\n]{0,28}?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(万)?\s*元"
)
_DEADLINE_RE = re.compile(
    r"(?:投标截止(?:（开标）)?|开标|递交截止)(?:时间|日期)[^0-9\n]{0,24}?(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})"
)
_LOWER_MONEY_RE = re.compile(
    r"(?:[￥¥]|RMB\s*|人民币\s*(?:小写\s*)?[（(]?\s*[￥¥]?\s*)((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,4})?)\s*(万)?\s*元?",
    re.IGNORECASE,
)
_BARE_MONEY_RE = re.compile(
    r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,4})?)\s*(万)?\s*元"
)
_CN_UPPER_MONEY_RE = re.compile(
    r"([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}(?:圆|元)(?:[零〇壹贰叁肆伍陆柒捌玖]+角)?(?:[零〇壹贰叁肆伍陆柒捌玖]+分)?(?:整|正)?)"
)

_CN_DIGITS = {"零": 0, "〇": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9}
_CN_SMALL_UNITS = {"拾": 10, "佰": 100, "仟": 1000}


def _norm(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _clean_snippet(text: str, limit: int = 120) -> str:
    compact = re.sub(r"\s+", " ", _norm(text)).strip()
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def cn_upper_to_decimal(text: str) -> Decimal | None:
    """Convert Chinese uppercase currency (e.g. 壹佰肆拾捌万伍仟元整) into exact Decimal Yuan."""
    raw = _norm(text).strip().replace(" ", "")
    raw = raw.rstrip("整正")
    if not raw or not any(ch in raw for ch in ("元", "圆")):
        return None
    if "圆" in raw:
        raw = raw.replace("圆", "元")
    parts = raw.split("元", 1)
    int_part, frac_part = parts[0], parts[1]

    def _parse_section(sec: str) -> int | None:
        if not sec:
            return 0
        total = 0
        num = 0
        has_any = False
        for ch in sec:
            if ch in _CN_DIGITS:
                num = _CN_DIGITS[ch]
                has_any = True
            elif ch in _CN_SMALL_UNITS:
                unit = _CN_SMALL_UNITS[ch]
                total += (num if (num or has_any) else 1) * unit
                num = 0
                has_any = True
            else:
                return None
        return total + num

    yi_total = 0
    rem = int_part
    if "亿" in rem:
        yi_str, rem = rem.split("亿", 1)
        yi_val = _parse_section(yi_str)
        if yi_val is None:
            return None
        yi_total = yi_val * 100_000_000
    wan_total = 0
    if "万" in rem:
        wan_str, rem = rem.split("万", 1)
        wan_val = _parse_section(wan_str)
        if wan_val is None:
            return None
        wan_total = wan_val * 10_000
    tail_val = _parse_section(rem)
    if tail_val is None:
        return None
    yuan = Decimal(yi_total + wan_total + tail_val)

    # Parse 角 / 分
    jiao = Decimal(0)
    fen = Decimal(0)
    if frac_part:
        m_j = re.search(r"([零〇壹贰叁肆伍陆柒捌玖])角", frac_part)
        m_f = re.search(r"([零〇壹贰叁肆伍陆柒捌玖])分", frac_part)
        if m_j:
            jiao = Decimal(_CN_DIGITS[m_j.group(1)]) / Decimal(10)
        if m_f:
            fen = Decimal(_CN_DIGITS[m_f.group(1)]) / Decimal(100)
        leftover = re.sub(r"[零〇壹贰叁肆伍陆柒捌玖]角|[零〇壹贰叁肆伍陆柒捌玖]分|零|〇", "", frac_part)
        if leftover:
            return None
    return (yuan + jiao + fen).quantize(Decimal("0.01"))


def _parse_decimal(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    cleaned = _norm(str(raw)).strip().replace(",", "").replace(" ", "")
    cleaned = re.sub(r"^[￥¥]|元$", "", cleaned)
    if not cleaned or not re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_date(y: str | int, m: str | int, d: str | int) -> date | None:
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Document Structural View
# ---------------------------------------------------------------------------

@dataclass
class DocParagraph:
    index: int
    chapter: str
    style: str
    text: str
    has_yellow_highlight: bool
    yellow_text: str


@dataclass
class DocTable:
    index: int
    chapter: str
    rows: list[list[str]]
    yellow_cells: list[tuple[int, int, str]]


@dataclass
class DocExtraText:
    source: str
    text: str
    has_yellow_highlight: bool


@dataclass
class DocImageInfo:
    partname: str
    sha256: str
    width: int
    height: int
    fmt: str


@dataclass
class DocumentView:
    paragraphs: list[DocParagraph]
    tables: list[DocTable]
    extras: list[DocExtraText]
    images: list[DocImageInfo]
    chapter_order: list[str]
    chapter_stats: dict[str, dict]
    total_chars: int


def _paragraph_yellow_text(p_el) -> tuple[bool, str]:
    yellow_chunks: list[str] = []
    for run in p_el.iter(qn("w:r")):
        rpr = run.find(qn("w:rPr"))
        if rpr is None:
            continue
        hl = rpr.find(qn("w:highlight"))
        if hl is not None and (hl.get(qn("w:val")) or "").lower() == "yellow":
            txt = "".join(t.text for t in run.iter(qn("w:t")) if t.text)
            if txt.strip():
                yellow_chunks.append(txt.strip())
    return bool(yellow_chunks), " ".join(yellow_chunks)


def _extract_document_view(doc: Document) -> DocumentView:
    body = doc.element.body
    para_map = {p._p: p for p in doc.paragraphs}
    table_map = {t._tbl: t for t in doc.tables}

    paragraphs: list[DocParagraph] = []
    tables: list[DocTable] = []
    chapter_order: list[str] = ["封面/前置"]
    chapter_stats: dict[str, dict] = {
        "封面/前置": {"paragraphs": 0, "tables": 0, "chars": 0, "images": 0, "todos": 0}
    }
    current_chapter = "封面/前置"
    total_chars = 0

    def _ensure_chapter(name: str) -> None:
        if name not in chapter_stats:
            chapter_order.append(name)
            chapter_stats[name] = {"paragraphs": 0, "tables": 0, "chars": 0, "images": 0, "todos": 0}

    p_idx = 0
    t_idx = 0
    for child in body:
        tag = child.tag
        if tag == qn("w:p"):
            p = para_map.get(child)
            if p is None:
                continue
            p_idx += 1
            try:
                style_name = p.style.name if p.style else ""
            except Exception:
                style_name = ""
            text = _norm(p.text).strip()
            # Count inline drawings/pictures inside this paragraph
            pic_count = len(child.xpath(".//*[local-name()='blip']"))
            if style_name in {"Heading 1", "Heading 2", "Title", "标题 1", "标题 2"} and text:
                if style_name in {"Heading 1", "Title", "标题 1"} or text.startswith(("一、", "二、", "三、", "四、", "五、", "六、", "七、", "八、", "九、", "十、", "6.", "7.", "9.", "10.")):
                    current_chapter = text[:60]
                    _ensure_chapter(current_chapter)
            has_y, y_txt = _paragraph_yellow_text(child)
            paragraphs.append(DocParagraph(p_idx, current_chapter, style_name, text, has_y, y_txt))
            st = chapter_stats[current_chapter]
            st["paragraphs"] += 1
            st["chars"] += len(text)
            st["images"] += pic_count
            st["todos"] += len(_TODO_TAG_RE.findall(text))
            total_chars += len(text)
        elif tag == qn("w:tbl"):
            tbl = table_map.get(child)
            if tbl is None:
                continue
            t_idx += 1
            rows_out: list[list[str]] = []
            yellow_cells: list[tuple[int, int, str]] = []
            seen_tc: set = set()
            tbl_chars = 0
            tbl_todos = 0
            tbl_pics = len(child.xpath(".//*[local-name()='blip']"))
            for r_i, row in enumerate(tbl.rows, 1):
                row_vals: list[str] = []
                try:
                    cell_tcs = [cell._tc for cell in row.cells]
                except Exception:
                    cell_tcs = list(row._tr.findall(qn("w:tc")))
                for c_i, tc_el in enumerate(cell_tcs, 1):
                    txt = _norm(
                        "\n".join(
                            "".join(t.text for t in p_el.iter(qn("w:t")) if t.text)
                            for p_el in tc_el.findall(qn("w:p"))
                        )
                    ).strip()
                    row_vals.append(txt)
                    if tc_el in seen_tc:
                        continue
                    seen_tc.add(tc_el)
                    tbl_chars += len(txt)
                    tbl_todos += len(_TODO_TAG_RE.findall(txt))
                    has_y, y_txt = _paragraph_yellow_text(tc_el)
                    if has_y:
                        yellow_cells.append((r_i, c_i, y_txt))
                rows_out.append(row_vals)
            tables.append(DocTable(t_idx, current_chapter, rows_out, yellow_cells))
            st = chapter_stats[current_chapter]
            st["tables"] += 1
            st["chars"] += tbl_chars
            st["images"] += tbl_pics
            st["todos"] += tbl_todos
            total_chars += tbl_chars

    extras: list[DocExtraText] = []
    # Scan headers/footers (tolerant of linked/missing header parts)
    for s_i, sec in enumerate(doc.sections, 1):
        for label, hf_attr in (("页眉", "header"), ("页脚", "footer")):
            try:
                hf = getattr(sec, hf_attr, None)
                if hf is None or (s_i > 1 and getattr(hf, "is_linked_to_previous", False)):
                    continue
                hf_paras = list(hf.paragraphs)
            except Exception:
                continue
            for p in hf_paras:
                txt = _norm(p.text).strip()
                if txt:
                    has_y, _ = _paragraph_yellow_text(p._p)
                    extras.append(DocExtraText(f"第 {s_i} 节{label}", txt, has_y))
    # Scan textboxes inside body XML
    for tb_i, txbx in enumerate(body.xpath(".//*[local-name()='txbxContent']"), 1):
        txt = _norm(" ".join(t.text for t in txbx.iter(qn("w:t")) if t.text)).strip()
        if txt:
            has_y, _ = _paragraph_yellow_text(txbx)
            extras.append(DocExtraText(f"文本框 {tb_i}", txt, has_y))

    # Embedded image inspection (deduplicated by related part; skip external/dangling rels)
    images: list[DocImageInfo] = []
    seen_parts: set[str] = set()
    for rel in doc.part.rels.values():
        if "image" not in (rel.reltype or ""):
            continue
        if getattr(rel, "is_external", False):
            continue
        try:
            part = rel.target_part
        except Exception:
            continue
        pname = str(getattr(part, "partname", ""))
        if not pname or pname in seen_parts:
            continue
        seen_parts.add(pname)
        try:
            blob = getattr(part, "blob", b"")
        except Exception:
            continue
        if not blob:
            continue
        digest = hashlib.sha256(blob).hexdigest()
        w = h = 0
        fmt = ""
        try:
            with Image.open(BytesIO(blob)) as im:
                w, h = im.size
                fmt = str(im.format or "")
        except Exception:
            pass
        images.append(DocImageInfo(pname, digest, w, h, fmt))

    return DocumentView(paragraphs, tables, extras, images, chapter_order, chapter_stats, total_chars)


# ---------------------------------------------------------------------------
# Audit Context & Check Registry
# ---------------------------------------------------------------------------

@dataclass
class AuditContext:
    doc: Document
    view: DocumentView
    raw_bytes: bytes
    filename: str
    project_name: str = ""
    company_name: str = ""
    ceiling_yuan: Decimal | None = None
    ceiling_source: str = ""
    bid_deadline: date | None = None
    bid_deadline_source: str = ""
    tender_code: str | None = None
    draft_docx_bytes: bytes | None = None
    issues_docx_bytes: bytes | None = None
    archive_personnel: list[dict] = field(default_factory=list)
    archive_qualifications: list[dict] = field(default_factory=list)
    wps_result: dict | None = None
    # Mutable check metadata accumulated during run
    pricing_summary: dict = field(default_factory=dict)
    diff_summary: dict = field(default_factory=dict)


def _finding(
    check_id: str,
    category: str,
    severity: str,
    title: str,
    location: str,
    detail: str,
    snippet: str = "",
    suggestion: str = "",
) -> dict:
    return {
        "check_id": check_id,
        "category": category,
        "severity": severity,
        "title": title,
        "location": location,
        "detail": detail,
        "snippet": _clean_snippet(snippet) if snippet else "",
        "suggestion": suggestion,
    }


# ---------------------------------------------------------------------------
# Check 1: Residual 【待办】 & Yellow Highlights
# ---------------------------------------------------------------------------

def _check_todo_and_highlight(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    todo_count = 0
    yellow_only_count = 0

    for p in ctx.view.paragraphs:
        matches = list(_TODO_TAG_RE.finditer(p.text))
        if matches:
            todo_count += len(matches)
            if len(findings) < 40:
                findings.append(_finding(
                    "todo_and_highlight", "placeholders", "blocker",
                    "正文残留【待办】标记",
                    f"{p.chapter} · 段落 {p.index}",
                    f"该段落仍保留 {len(matches)} 处未清理的【待办】标签。",
                    p.text,
                    "在 Word 中按 Ctrl+F 搜索「【待办」补齐内容并彻底删除标签与高亮底色。",
                ))
        elif p.has_yellow_highlight and p.yellow_text:
            yellow_only_count += 1
            if yellow_only_count <= 15:
                findings.append(_finding(
                    "todo_and_highlight", "placeholders", "warning",
                    "正文残留黄色荧光高亮",
                    f"{p.chapter} · 段落 {p.index}",
                    "检测到黄色高亮文字（可能为半成品待办底色未清除）。",
                    p.yellow_text,
                    "核对内容是否已定稿，并在 Word 中取消黄色突出显示。",
                ))

    for tbl in ctx.view.tables:
        seen_rows: set[tuple[int, int]] = set()
        for r_i, row in enumerate(tbl.rows, 1):
            for c_i, cell in enumerate(row, 1):
                matches = list(_TODO_TAG_RE.finditer(cell))
                if matches and (r_i, c_i) not in seen_rows:
                    seen_rows.add((r_i, c_i))
                    todo_count += len(matches)
                    if len(findings) < 40:
                        findings.append(_finding(
                            "todo_and_highlight", "placeholders", "blocker",
                            "表格残留【待办】标记",
                            f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行第 {c_i} 列",
                            f"该单元格仍保留 {len(matches)} 处未清理的【待办】标签。",
                            cell,
                            "按表头口径补填真实内容并删除【待办】标签及高亮。",
                        ))
        for r_i, c_i, y_txt in tbl.yellow_cells:
            if not _TODO_TAG_RE.search(y_txt):
                yellow_only_count += 1
                if yellow_only_count <= 15:
                    findings.append(_finding(
                        "todo_and_highlight", "placeholders", "warning",
                        "表格残留黄色荧光高亮",
                        f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行第 {c_i} 列",
                        "单元格存在黄色突出显示底色，请确认已清理完毕。",
                        y_txt,
                        "在 Word 中清除单元格文字的黄色高亮。",
                    ))

    for ex in ctx.view.extras:
        if _TODO_TAG_RE.search(ex.text):
            todo_count += 1
            findings.append(_finding(
                "todo_and_highlight", "placeholders", "blocker",
                f"{ex.source}残留【待办】标记",
                ex.source,
                "页眉、页脚或文本框中检测到未删除的【待办】标记。",
                ex.text,
                "双击进入对应页眉/页脚或文本框清除标记。",
            ))

    if todo_count == 0 and yellow_only_count == 0:
        return [], "全文（含表格、页眉页脚、文本框）已清零【待办】标签及黄色荧光底色"
    return findings, f"检出 {todo_count} 处【待办】残留、{yellow_only_count} 处黄色高亮"


# ---------------------------------------------------------------------------
# Check 2: Raw Refs, Field Errors & Unfilled Blanks
# ---------------------------------------------------------------------------

def _check_placeholders_and_refs(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    date_blank_locs: list[str] = []
    hard_hits = 0

    def _scan_text(loc: str, text: str) -> None:
        nonlocal hard_hits
        if not text:
            return
        if _RAW_REF_RE.search(text):
            hard_hits += 1
            findings.append(_finding(
                "placeholders_and_refs", "placeholders", "blocker",
                "存在未渲染的内部引用语法",
                loc,
                "检测到原始 [[page:...]] 或 [[link:...|...]] 标记。",
                text,
                "修正为真实页码/超链接或删除原始标记。",
            ))
        if _FIELD_ERR_RE.search(text):
            hard_hits += 1
            findings.append(_finding(
                "placeholders_and_refs", "layout_fields", "blocker",
                "存在 Word 书签/域错误或未刷新占位",
                loc,
                "检测到「错误!未定义书签」「更新页码」「更新目录」等域异常文本。",
                text,
                "使用系统 WPS 刷域成品或检查被删除的章节书签。",
            ))
        if m := _HARD_PLACEHOLDER_RE.search(text):
            if not _TODO_TAG_RE.search(text):
                hard_hits += 1
                if hard_hits <= 25:
                    findings.append(_finding(
                        "placeholders_and_refs", "placeholders", "blocker",
                        "存在未填模板占位词",
                        loc,
                        f"检测到未替换的占位词「{m.group(0)}」。",
                        text,
                        "按真实项目信息补齐或删除提示语。",
                    ))
        if _DATE_BLANK_RE.search(text):
            date_blank_locs.append(loc)

    for p in ctx.view.paragraphs:
        _scan_text(f"{p.chapter} · 段落 {p.index}", p.text)
    for tbl in ctx.view.tables:
        for r_i, row in enumerate(tbl.rows, 1):
            for c_i, cell in enumerate(row, 1):
                _scan_text(f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行第 {c_i} 列", cell)
    for ex in ctx.view.extras:
        _scan_text(ex.source, ex.text)

    if date_blank_locs:
        preview_locs = "、".join(date_blank_locs[:6]) + (f" 等共 {len(date_blank_locs)} 处" if len(date_blank_locs) > 6 else "")
        findings.append(_finding(
            "placeholders_and_refs", "placeholders", "warning",
            f"存在 {len(date_blank_locs)} 处未填日期空槽（____年__月__日）",
            preview_locs,
            "封面、投标函、授权书或承诺书落款仍保留空白日期槽。",
            "",
            "电子标加密上传前请填齐具体日期（且须不晚于开标日）；若为纸质手签日期可忽略。",
        ))

    if not findings:
        return [], "无未渲染标记、无模板占位词、无漏填日期槽"
    return findings, f"检出 {hard_hits} 处硬性占位/域错、{len(date_blank_locs)} 处空白日期槽"


# ---------------------------------------------------------------------------
# Check 3: Pricing Uppercase/Lowercase, Cross-Table, Ceiling & Arithmetic
# ---------------------------------------------------------------------------

def _extract_money_yuan(text: str) -> Decimal | None:
    """Extract first explicit currency amount in Yuan from a line/cell."""
    m = _LOWER_MONEY_RE.search(text) or _BARE_MONEY_RE.search(text)
    if not m:
        return None
    val = _parse_decimal(m.group(1))
    if val is None:
        return None
    if m.group(2) == "万":
        val *= Decimal(10_000)
    return val.quantize(Decimal("0.01"))


def _check_pricing_and_arithmetic(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    totals_found: list[dict] = []
    uppercase_checked = 0
    uppercase_mismatches = 0
    arith_tables_checked = 0
    arith_errors = 0

    def _classify_price_zone(chapter: str, text: str) -> str | None:
        blob = f"{chapter} {text}"
        if "开标一览表" in blob:
            return "开标一览表"
        if "投标函" in chapter or ("愿意以人民币" in text and "投标总报价" in text):
            return "投标函"
        if any(k in chapter for k in ("报价", "费用清单", "服务费用")):
            return "报价汇总表"
        return None

    # 1) Scan paragraphs for uppercase <-> lowercase pairing and bid letter total
    for p in ctx.view.paragraphs:
        zone = _classify_price_zone(p.chapter, p.text)
        up_m = _CN_UPPER_MONEY_RE.search(p.text)
        lo_val = _extract_money_yuan(p.text) if ("报价" in p.text or "总价" in p.text or "人民币" in p.text) else None
        up_val = cn_upper_to_decimal(up_m.group(1)) if up_m else None
        if up_val is not None and lo_val is not None:
            uppercase_checked += 1
            if abs(up_val - lo_val) > Decimal("0.01"):
                uppercase_mismatches += 1
                findings.append(_finding(
                    "pricing_and_arithmetic", "pricing", "blocker",
                    "人民币大小写金额不一致",
                    f"{p.chapter} · 段落 {p.index}",
                    f"大写「{up_m.group(1)}」折合 {up_val:,.2f} 元，但同段小写金额为 {lo_val:,.2f} 元（差额 {abs(up_val - lo_val):,.2f} 元）。",
                    p.text,
                    "立即核对并统一大写与小写金额（评标通常以大写为准，差错可能引发否决或大幅算术修正）。",
                ))
        if zone == "投标函" and ("投标总报价" in p.text or "愿意以人民币" in p.text or "总报价" in p.text):
            val = lo_val or up_val
            if val is not None and val > Decimal(0):
                totals_found.append({"source": "投标函", "location": f"{p.chapter} · 段落 {p.index}", "yuan": val})

    # 2) Scan tables for 开标一览表 / 报价汇总表 totals AND itemized arithmetic
    for tbl in ctx.view.tables:
        zone = _classify_price_zone(tbl.chapter, " ".join(tbl.rows[0]) if tbl.rows else "")
        # Check uppercase vs lowercase inside any table cell / row
        for r_i, row in enumerate(tbl.rows, 1):
            row_joined = " ".join(row)
            up_m = _CN_UPPER_MONEY_RE.search(row_joined)
            up_val = cn_upper_to_decimal(up_m.group(1)) if up_m else None
            lo_val = _extract_money_yuan(row_joined) if any(k in row_joined for k in ("总价", "总报价", "合计", "人民币", "￥", "¥")) else None
            if up_val is not None and lo_val is not None:
                uppercase_checked += 1
                if abs(up_val - lo_val) > Decimal("0.01"):
                    uppercase_mismatches += 1
                    findings.append(_finding(
                        "pricing_and_arithmetic", "pricing", "blocker",
                        "表格内人民币大小写金额不一致",
                        f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行",
                        f"大写「{up_m.group(1)}」折合 {up_val:,.2f} 元，同行小写为 {lo_val:,.2f} 元。",
                        row_joined,
                        "统一表格该行的大小写金额。",
                    ))
            if zone in {"开标一览表", "报价汇总表"} and any(k in row_joined for k in ("投标总价", "投标总报价", "总报价", "不含税总价", "含税总价", "报价合计", "合价合计")):
                # Prefer explicit currency or last numeric cell in total row
                cand = lo_val or up_val
                if cand is None:
                    # Check numeric cell in row; respect header unit (万元 vs 元)
                    hdr_str = " ".join(tbl.rows[0]) if tbl.rows else ""
                    is_wan = "万元" in hdr_str or "万元" in row_joined
                    for cell in reversed(row):
                        num = _parse_decimal(cell)
                        if num is not None and num > Decimal(0):
                            cand = (num * Decimal(10_000) if is_wan else num).quantize(Decimal("0.01"))
                            break
                if cand is not None and cand > Decimal(0):
                    if not any(t["source"] == zone for t in totals_found):
                        totals_found.append({"source": zone, "location": f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行", "yuan": cand})

        # Itemized arithmetic verification (数量 * 单价 == 合价 & SUM(合价) == 合计)
        if len(tbl.rows) >= 3:
            header = tbl.rows[0]
            qty_col = next((i for i, h in enumerate(header) if "数量" in h or "工程量" in h), None)
            unit_col = next((i for i, h in enumerate(header) if "单价" in h), None)
            sub_col = next((i for i, h in enumerate(header) if any(k in h for k in ("合价", "小计", "总价", "金额")) and "单价" not in h), None)
            if qty_col is not None and unit_col is not None and sub_col is not None and len({qty_col, unit_col, sub_col}) == 3:
                row_sums: list[Decimal] = []
                checked_any = False
                for r_i, row in enumerate(tbl.rows[1:], 2):
                    if max(qty_col, unit_col, sub_col) >= len(row):
                        continue
                    joined = " ".join(row)
                    if any(k in joined for k in ("合计", "总计", "投标总价", "小计")) and _parse_decimal(row[qty_col]) is None:
                        tot_val = _parse_decimal(row[sub_col]) or _extract_money_yuan(row[sub_col])
                        if tot_val is not None and row_sums:
                            calc_sum = sum(row_sums, Decimal(0)).quantize(Decimal("0.01"))
                            if abs(calc_sum - tot_val) > Decimal("0.05"):
                                arith_errors += 1
                                findings.append(_finding(
                                    "pricing_and_arithmetic", "pricing", "blocker",
                                    "分项报价表纵向加总不一致",
                                    f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行",
                                    f"各分项合价累计为 {calc_sum:,.2f}，但合计行填写为 {tot_val:,.2f}（差额 {abs(calc_sum - tot_val):,.2f}）。",
                                    joined,
                                    "重新核对并修正分项合计，防止评标算术修正风险。",
                                ))
                        continue
                    q = _parse_decimal(row[qty_col])
                    u = _parse_decimal(row[unit_col])
                    s = _parse_decimal(row[sub_col])
                    if q is not None and u is not None and s is not None:
                        checked_any = True
                        expected = (q * u).quantize(Decimal("0.01"))
                        if abs(expected - s) > Decimal("0.02"):
                            arith_errors += 1
                            findings.append(_finding(
                                "pricing_and_arithmetic", "pricing", "blocker",
                                "分项报价单价×数量≠合价",
                                f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行",
                                f"数量 {q} × 单价 {u} = {expected:,.2f}，但合价栏填写为 {s:,.2f}。",
                                joined,
                                "重新计算并修正该行单价或合价。",
                            ))
                        row_sums.append(s)
                if checked_any:
                    arith_tables_checked += 1

    # 3) Cross-section consistency across 投标函 / 开标一览表 / 报价汇总表
    cross_table_ok = True
    if len(totals_found) >= 2:
        distinct = {t["yuan"] for t in totals_found}
        if len(distinct) > 1:
            cross_table_ok = False
            detail_parts = [f"{t['source']}={t['yuan']:,.2f}元" for t in totals_found]
            findings.append(_finding(
                "pricing_and_arithmetic", "pricing", "blocker",
                "多处投标总报价不一致",
                " / ".join(t["source"] for t in totals_found),
                f"检测到多处报价金额不一致：{'；'.join(detail_parts)}。",
                "",
                "确保《投标函》《开标一览表》《报价汇总表》三处总报价完全一致（并区分含税/不含税口径）。",
            ))

    # 4) Maximum ceiling check
    canonical_yuan = totals_found[0]["yuan"] if totals_found else None
    within_ceiling: bool | None = None
    if canonical_yuan is not None and ctx.ceiling_yuan is not None and ctx.ceiling_yuan > 0:
        within_ceiling = canonical_yuan <= ctx.ceiling_yuan
        if not within_ceiling:
            over_by = canonical_yuan - ctx.ceiling_yuan
            findings.append(_finding(
                "pricing_and_arithmetic", "pricing", "blocker",
                "投标总报价超过最高投标限价（一票否决红线）",
                totals_found[0]["location"],
                f"检测到投标总报价 {canonical_yuan:,.2f} 元（{canonical_yuan / 10000:,.4f} 万元），超出最高限价 {ctx.ceiling_yuan:,.2f} 元（{ctx.ceiling_yuan / 10000:,.4f} 万元，来源：{ctx.ceiling_source}）达 {over_by:,.2f} 元！",
                "",
                "立即下调报价至最高限价以内，并同步更新投标函、开标一览表与费用清单。",
            ))

    ctx.pricing_summary = {
        "totals_found": [
            {"source": t["source"], "location": t["location"], "yuan": float(t["yuan"]), "wan": float((t["yuan"] / 10000).quantize(Decimal("0.0001")))}
            for t in totals_found
        ],
        "canonical_total_yuan": float(canonical_yuan) if canonical_yuan is not None else None,
        "canonical_total_wan": float((canonical_yuan / 10000).quantize(Decimal("0.0001"))) if canonical_yuan is not None else None,
        "ceiling_yuan": float(ctx.ceiling_yuan) if ctx.ceiling_yuan is not None else None,
        "ceiling_wan": float((ctx.ceiling_yuan / 10000).quantize(Decimal("0.0001"))) if ctx.ceiling_yuan is not None else None,
        "ceiling_source": ctx.ceiling_source,
        "within_ceiling": within_ceiling,
        "uppercase_checked": uppercase_checked,
        "uppercase_mismatches": uppercase_mismatches,
        "cross_table_ok": cross_table_ok,
        "arithmetic_tables_checked": arith_tables_checked,
        "arithmetic_errors": arith_errors,
    }

    if not findings:
        if canonical_yuan is not None:
            ceil_note = (
                f"、未超限价（{ctx.ceiling_yuan / 10000:g} 万元）"
                if within_ceiling
                else ""
            )
            return [], f"识别到投标报价 {canonical_yuan / 10000:,.4f} 万元（{len(totals_found)} 处一致{ceil_note}，算术复核 {arith_tables_checked} 张表无误）"
        return [], "未发现大小写矛盾或算术错误（若报价仍留空，请核对占位项）"
    return findings, f"检出 {len(findings)} 项报价/限价/算术异常"


# ---------------------------------------------------------------------------
# Check 4: Signing Dates vs Bid Deadline & Authorization Ordering
# ---------------------------------------------------------------------------

def _check_dates_and_deadline(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    ref_year = (ctx.bid_deadline or date.today()).year
    sign_dates: dict[str, tuple[date, str]] = {}

    def _classify_date_zone(chapter: str) -> str | None:
        if "封面" in chapter:
            return "封面"
        if "授权委托书" in chapter:
            return "授权委托书"
        if "法定代表人" in chapter:
            return "法定代表人身份证明"
        if "投标函" in chapter:
            return "投标函"
        if "开标一览表" in chapter:
            return "开标一览表"
        if "承诺" in chapter or "声明" in chapter:
            return "承诺/声明"
        return None

    for p in ctx.view.paragraphs:
        zone = _classify_date_zone(p.chapter)
        if not zone:
            continue
        # Only inspect date-like sign-off lines (avoid contract history / qualification dates in prose)
        if len(p.text) > 120 and "日期" not in p.text and "签" not in p.text:
            continue
        for m in _EXPLICIT_DATE_RE.finditer(p.text):
            dt = _parse_date(m.group(1), m.group(2), m.group(3))
            if dt is None:
                continue
            loc = f"{p.chapter} · 段落 {p.index}"
            sign_dates.setdefault(zone, (dt, loc))
            if ctx.bid_deadline and dt > ctx.bid_deadline:
                findings.append(_finding(
                    "dates_and_deadline", "dates_compliance", "blocker",
                    f"{zone}落款日期晚于开标截止时间",
                    loc,
                    f"检测到签署日期 {dt.isoformat()}，晚于本项目投标截止日 {ctx.bid_deadline.isoformat()}（来源：{ctx.bid_deadline_source}）。",
                    p.text,
                    "将落款日期调整为不晚于投标截止时间的有效日期。",
                ))
            elif zone in {"封面", "投标函", "授权委托书"} and dt.year < ref_year:
                findings.append(_finding(
                    "dates_and_deadline", "dates_compliance", "warning",
                    f"{zone}出现跨年旧日期（{dt.year}年）",
                    loc,
                    f"落款日期为 {dt.isoformat()}，早于当前参考年份 {ref_year}，疑似沿用历史模板未修改。",
                    p.text,
                    "核实并更新为本次投标日期。",
                ))

    if "授权委托书" in sign_dates and "投标函" in sign_dates:
        auth_dt, auth_loc = sign_dates["授权委托书"]
        bid_dt, bid_loc = sign_dates["投标函"]
        if auth_dt > bid_dt:
            findings.append(_finding(
                "dates_and_deadline", "dates_compliance", "blocker",
                "授权委托书日期晚于投标函签署日期",
                f"{auth_loc} vs {bid_loc}",
                f"授权委托书日期（{auth_dt.isoformat()}）晚于投标函日期（{bid_dt.isoformat()}），违反“委托代理人签署投标文件日期不得早于授权委托书日期”的通行规则。",
                "",
                "将授权委托书日期修改为早于或等于投标函签署日期。",
            ))

    if not findings:
        dl_note = f"（基准开标日：{ctx.bid_deadline.isoformat()}）" if ctx.bid_deadline else ""
        return [], f"已核查落款签署日期逻辑，未见超期或授权倒挂{dl_note}"
    return findings, f"检出 {len(findings)} 项日期逻辑异常"


# ---------------------------------------------------------------------------
# Check 5: Live Company Archive Compliance (Resigned / Assigned Staff & Expired Certs)
# ---------------------------------------------------------------------------

def _check_archive_personnel_and_certs(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    check_date = ctx.bid_deadline or date.today()
    warn_cutoff = check_date + timedelta(days=30)

    # Collect text of personnel-related chapters & tables (plus commitments) to avoid random substring noise
    personnel_blocks: list[tuple[str, str]] = []
    for p in ctx.view.paragraphs:
        if any(k in p.chapter for k in ("人员", "项目部", "组织机构", "承诺", "负责人", "简历", "团队")):
            personnel_blocks.append((f"{p.chapter} · 段落 {p.index}", p.text))
    for tbl in ctx.view.tables:
        if any(k in tbl.chapter for k in ("人员", "项目部", "组织机构", "简历", "团队")) or (
            tbl.rows and any(k in " ".join(tbl.rows[0]) for k in ("姓名", "拟任", "任职", "职务", "职称"))
        ):
            for r_i, row in enumerate(tbl.rows, 1):
                personnel_blocks.append((f"{tbl.chapter} · 表 {tbl.index} 第 {r_i} 行", " ".join(row)))

    full_text = "\n".join(p.text for p in ctx.view.paragraphs) + "\n" + "\n".join(
        " ".join(row) for tbl in ctx.view.tables for row in tbl.rows
    )

    matched_people: set[str] = set()
    for person in ctx.archive_personnel:
        name = str(person.get("person_name") or "").strip()
        if len(name) < 2:
            continue
        hit_loc = next((loc for loc, txt in personnel_blocks if name in txt), None)
        if not hit_loc:
            continue
        matched_people.add(name)
        emp = str(person.get("employment_status") or "unknown")
        disp = str(person.get("dispatch_status") or "unknown")
        if emp == "resigned":
            findings.append(_finding(
                "archive_personnel_and_certs", "personnel_archive", "blocker",
                f"拟派名单疑似误用已离职人员：{name}",
                hit_loc,
                f"公司档案库中「{name}」状态为已离职（resigned），严禁拟派参与投标。",
                "",
                f"将「{name}」替换为在职可派人员，并同步更换对应资质证明原图。",
            ))
        elif disp in {"assigned", "restricted"}:
            proj_note = f"（当前占用：{person.get('current_project')}）" if person.get("current_project") else ""
            findings.append(_finding(
                "archive_personnel_and_certs", "personnel_archive", "warning",
                f"拟派人员在档案库标注为在建占用/受限：{name}",
                hit_loc,
                f"「{name}」当前派驻状态为 {disp}{proj_note}，若招标要求项目期间不得兼职其他项目存在履约或资格风险。",
                "",
                "确认原项目是否已释放或办理更换手续，必要时替换为可派人员。",
            ))
        for cert in person.get("certs") or ():
            vt = cert.get("valid_through")
            if isinstance(vt, str):
                try:
                    vt = date.fromisoformat(vt[:10])
                except ValueError:
                    vt = None
            if not isinstance(vt, date):
                continue
            cname = str(cert.get("cert_name") or "执业/专业证书")
            if vt < check_date:
                findings.append(_finding(
                    "archive_personnel_and_certs", "personnel_archive", "blocker",
                    f"拟派人员证书已过期：{name} · {cname}",
                    hit_loc,
                    f"证书有效期至 {vt.isoformat()}，早于核验基准日 {check_date.isoformat()}。",
                    "",
                    "核查是否已换发新证并更新扫描件，或更换人员。",
                ))
            elif vt <= warn_cutoff:
                findings.append(_finding(
                    "archive_personnel_and_certs", "personnel_archive", "warning",
                    f"拟派人员证书 30 天内到期：{name} · {cname}",
                    hit_loc,
                    f"证书有效期至 {vt.isoformat()}，临近评标或履约节点。",
                    "",
                    "提前确认续期证明或备用人员。",
                ))

    # Company qualifications expiry check (if title referenced in document)
    for qual in ctx.archive_qualifications:
        title = str(qual.get("title") or "").strip()
        # Strip numeric prefixes or "_已过期_..." suffixes for matching
        clean_title = re.sub(r"^\d+[_-]|_已过期.*$", "", title).strip()
        if len(clean_title) < 4 or clean_title not in full_text:
            continue
        vt = qual.get("valid_through")
        if isinstance(vt, str):
            try:
                vt = date.fromisoformat(vt[:10])
            except ValueError:
                vt = None
        expired_flag = "expired" in (qual.get("missing_flags") or ())
        if expired_flag or (isinstance(vt, date) and vt < check_date):
            vt_str = vt.isoformat() if isinstance(vt, date) else "已标注过期"
            findings.append(_finding(
                "archive_personnel_and_certs", "personnel_archive", "blocker",
                f"所引企业证照已过期：{clean_title}",
                "企业资质章节",
                f"终稿提及「{clean_title}」，但公司档案库中该证照状态为已过期（{vt_str}）。",
                "",
                "替换为最新有效版本证照扫描件，并在公司档案中心更新该证照版本。",
            ))
        elif isinstance(vt, date) and vt <= warn_cutoff:
            findings.append(_finding(
                "archive_personnel_and_certs", "personnel_archive", "warning",
                f"所引企业证照 30 天内到期：{clean_title}",
                "企业资质章节",
                f"该证照有效期至 {vt.isoformat()}。",
                "",
                "关注证照续期进度，避免评标期间失效。",
            ))

    if not findings:
        return [], f"反查公司档案库完毕（核对到 {len(matched_people)} 名库内人员与企业证照，无离职/过期冲突）"
    return findings, f"检出 {len(findings)} 项人员状态或证照时效问题"


# ---------------------------------------------------------------------------
# Check 6: Identity Consistency (Company Name & Tender Code)
# ---------------------------------------------------------------------------

def _check_identity_consistency(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    head_text = "\n".join(p.text for p in ctx.view.paragraphs[:80])
    if ctx.company_name and ctx.company_name not in head_text:
        findings.append(_finding(
            "identity_consistency", "dates_compliance", "warning",
            "封面与前部章节未检测到本公司全称",
            "封面 / 投标函",
            f"未在前 80 段检测到固定公司名称「{ctx.company_name}」。",
            "",
            "核对封面、投标函及落款的投标人名称是否与营业执照完全一致。",
        ))
    if ctx.tender_code:
        found_codes: set[str] = set()
        for p in ctx.view.paragraphs[:120]:
            for m in _TENDER_CODE_RE.finditer(p.text):
                code = m.group(1).strip("（）()，。；")
                if code and len(code) >= 5:
                    found_codes.add(code)
        mismatched = [c for c in sorted(found_codes) if c.upper() != ctx.tender_code.upper()]
        if mismatched:
            findings.append(_finding(
                "identity_consistency", "dates_compliance", "warning",
                "检测到与本项目不一致的招标编号",
                "封面 / 投标函 / 响应章节",
                f"本项目招标编号为「{ctx.tender_code}」，但文中出现其他编号：{'、'.join(mismatched[:5])}。",
                "",
                "排查是否存在从历史标书复制粘贴遗留的旧项目编号。",
            ))

    if not findings:
        return [], "投标人主体名称与招标编号核对一致，未见串标残留"
    return findings, f"检出 {len(findings)} 项主体/编号一致性提醒"


# ---------------------------------------------------------------------------
# Check 7: WPS Refresh, Layout, Blank Pages & Low-Res Images
# ---------------------------------------------------------------------------

def _check_wps_and_layout(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    wps = ctx.wps_result or {}
    status = wps.get("status", "skipped")

    if status == "refreshed":
        for err in wps.get("field_errors") or ():
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "blocker",
                f"WPS 刷域后第 {err.get('page')} 页仍有域错误",
                f"PDF 第 {err.get('page')} 页",
                "WPS 自动刷新目录和页码后，该页仍出现书签未定义或引用源缺失错误。",
                str(err.get("snippet") or ""),
                "排查该页交叉引用或评审索引指向的书签是否被线下删改。",
            ))
        if wps.get("docx_field_placeholders"):
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "blocker",
                "WPS 刷新稿仍残留未展开的域占位词",
                "目录 / 评审索引",
                "刷新后的 Word 仍检测到「更新目录」或「更新页码」缓存文本。",
                "",
                "在 Word/WPS 中全选按 F9 手动更新全部域后复查。",
            ))
        blank_pages = wps.get("blank_pages") or []
        if blank_pages:
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "warning",
                f"导出 PDF 检出 {len(blank_pages)} 页疑似意外空白页",
                "第 " + "、".join(str(p) for p in blank_pages[:8]) + " 页",
                "这些页面既无文字也无图片，多由多余分页符或分节符导致。",
                "",
                "打开 Word 显示段落标记（¶），删去多余空白分页符后重新刷域。",
            ))
        if wps.get("has_toc_field") and int(wps.get("toc_entry_count") or 0) == 0:
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "warning",
                "目录域未生成任何目录条目",
                "目录页",
                "文档包含目录域，但刷新后未展开任何带页码的目录项。",
                "",
                "检查各级标题是否保留了 Word「标题 1/2/3」大纲样式。",
            ))
    elif status in {"unavailable", "failed"}:
        findings.append(_finding(
            "wps_and_layout", "layout_fields", "info",
            "本次未执行 WPS 自动刷目录与导出 PDF",
            "文档级",
            f"原因：{wps.get('error_reason') or status}。已完整执行所有纯文档确定性检查。",
            "",
            "交标前请在本地 Word/WPS 中右键更新目录并全选按 F9 刷新全部页码。",
        ))

    # Image clarity check (pure-Python via PIL, works with or without WPS)
    low_res = [
        img for img in ctx.view.images
        if img.width > 0 and img.height > 0
        and max(img.width, img.height) < 420
        and min(img.width, img.height) >= 120  # skip tiny icons/stamps
    ]
    if low_res:
        dims = "、".join(f"{im.width}×{im.height}" for im in low_res[:5])
        findings.append(_finding(
            "wps_and_layout", "layout_fields", "warning",
            f"检出 {len(low_res)} 张低分辨率嵌入图片（易被扣图文不清晰分）",
            f"共 {len(ctx.view.images)} 张内嵌图",
            f"部分扫描件/截图尺寸偏小（{dims} 像素），打印或 PDF 放大后字迹可能模糊。",
            "",
            "核查相关证照或信用查询截图，尽量替换为高清原图（建议长边 ≥ 1000px）。",
        ))

    if not any(f["severity"] in {"blocker", "warning"} for f in findings):
        if status == "refreshed":
            return findings, f"WPS 已刷完目录与全本页码（共 {wps.get('page_count')} 页 · {wps.get('toc_entry_count')} 条目录 · 0 域错 · {len(ctx.view.images)} 张高清图）"
        return findings, f"排版与图片清晰度检查通过（共 {len(ctx.view.images)} 张内嵌图）"
    return findings, f"检出 {sum(1 for f in findings if f['severity'] == 'blocker')} 项排版阻断、{sum(1 for f in findings if f['severity'] == 'warning')} 项提醒"


# ---------------------------------------------------------------------------
# Check 8: Structured Diff Against AI Draft & P0 Evidence Closure
# ---------------------------------------------------------------------------

def _check_draft_diff_and_p0(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    final_todos = sum(s["todos"] for s in ctx.view.chapter_stats.values())

    # Heuristic check: credit-screenshot / proof chapters with 0 embedded images
    for ch, st in ctx.view.chapter_stats.items():
        if any(k in ch for k in ("信誉查询截图", "信用查询截图", "信誉截图")) and st["images"] == 0:
            findings.append(_finding(
                "draft_diff_and_p0", "p0_checklist", "warning",
                f"「{ch}」未检测到内嵌查询截图",
                ch,
                "该章节通常要求附国家企业信用信息公示系统、信用中国、裁判文书网等当期查询截图，但终稿本节图片数为 0。",
                "",
                "确认是否已将全部信用查询截图贴入正确章节（或单列于附件）。",
            ))

    diff_summary: dict = {
        "has_baseline_draft": ctx.draft_docx_bytes is not None,
        "final_stats": {
            "chapters": len(ctx.view.chapter_order),
            "paragraphs": len(ctx.view.paragraphs),
            "tables": len(ctx.view.tables),
            "images": len(ctx.view.images),
            "chars": ctx.view.total_chars,
            "remaining_todos": final_todos,
        },
    }

    if ctx.draft_docx_bytes:
        try:
            draft_doc = Document(BytesIO(ctx.draft_docx_bytes))
            draft_view = _extract_document_view(draft_doc)
            draft_todos = sum(s["todos"] for s in draft_view.chapter_stats.values())
            draft_img_shas = {im.sha256 for im in draft_view.images}
            final_img_shas = {im.sha256 for im in ctx.view.images}
            added_imgs = len(final_img_shas - draft_img_shas)
            removed_imgs = len(draft_img_shas - final_img_shas)

            chapters_changed: list[dict] = []
            chapters_added: list[str] = []
            for ch in ctx.view.chapter_order:
                fst = ctx.view.chapter_stats[ch]
                dst = draft_view.chapter_stats.get(ch)
                if dst is None:
                    chapters_added.append(ch)
                    continue
                char_delta = fst["chars"] - dst["chars"]
                img_delta = fst["images"] - dst["images"]
                todo_delta = fst["todos"] - dst["todos"]
                if abs(char_delta) >= 20 or img_delta != 0 or todo_delta != 0:
                    chapters_changed.append({
                        "chapter": ch,
                        "char_delta": char_delta,
                        "image_delta": img_delta,
                        "draft_todos": dst["todos"],
                        "final_todos": fst["todos"],
                    })

            cleared_ratio = (
                round((draft_todos - final_todos) / draft_todos, 4)
                if draft_todos > 0
                else 1.0
            )
            diff_summary.update({
                "draft_stats": {
                    "chapters": len(draft_view.chapter_order),
                    "paragraphs": len(draft_view.paragraphs),
                    "tables": len(draft_view.tables),
                    "images": len(draft_view.images),
                    "chars": draft_view.total_chars,
                    "initial_todos": draft_todos,
                },
                "deltas": {
                    "chars": ctx.view.total_chars - draft_view.total_chars,
                    "tables": len(ctx.view.tables) - len(draft_view.tables),
                    "images_net": len(ctx.view.images) - len(draft_view.images),
                    "images_added_unique": added_imgs,
                    "images_removed_unique": removed_imgs,
                    "todos_cleared": max(0, draft_todos - final_todos),
                    "todo_clearance_ratio": max(0.0, min(1.0, cleared_ratio)),
                },
                "chapters_changed": chapters_changed[:40],
                "chapters_added": chapters_added[:20],
            })
        except Exception:
            diff_summary["has_baseline_draft"] = False

    ctx.diff_summary = diff_summary
    if diff_summary.get("has_baseline_draft"):
        d = diff_summary["deltas"]
        summary_msg = (
            f"相对初稿：净增 {d['chars']:+d} 字、新增 {d['images_added_unique']} 张新图、"
            f"改动 {len(diff_summary['chapters_changed'])} 个章节、待办清理 {d['todos_cleared']} 处"
        )
    else:
        summary_msg = f"终稿统计：{len(ctx.view.chapter_order)} 个章节、{len(ctx.view.tables)} 张表、{len(ctx.view.images)} 张内嵌图"
    return findings, summary_msg


# Pluggable ordered registry — append new rules here after colleague demo!
CHECK_REGISTRY: list[tuple[str, str, str, Callable[[AuditContext], tuple[list[dict], str]]]] = [
    ("todo_and_highlight", "待办标记与荧光高亮清零", "placeholders", _check_todo_and_highlight),
    ("placeholders_and_refs", "未填占位符、日期槽与引用域", "placeholders", _check_placeholders_and_refs),
    ("pricing_and_arithmetic", "报价大小写、三处一致、限价与算术", "pricing", _check_pricing_and_arithmetic),
    ("dates_and_deadline", "签署日期与开标截止逻辑", "dates_compliance", _check_dates_and_deadline),
    ("archive_personnel_and_certs", "档案库人员状态与证照有效期反查", "personnel_archive", _check_archive_personnel_and_certs),
    ("identity_consistency", "投标人主体与招标编号一致性", "dates_compliance", _check_identity_consistency),
    ("wps_and_layout", "WPS 真实刷目录页码、空白页与图片清晰度", "layout_fields", _check_wps_and_layout),
    ("draft_diff_and_p0", "初稿差异对比与核心贴图核查", "p0_checklist", _check_draft_diff_and_p0),
]


# ---------------------------------------------------------------------------
# WPS Refresh Helper (Reuses preview.py + wps_export.ps1)
# ---------------------------------------------------------------------------

def _run_wps_refresh(raw_docx: bytes) -> dict:
    """Refresh TOC & fields and export PDF via existing WPS Writer automation."""
    import sys

    hdir = harness_dir()
    if str(hdir.parent) not in sys.path:
        sys.path.insert(0, str(hdir.parent))
    from deepseek_harness import preview

    reason = preview.wps_registration_reason()
    if reason is not None:
        return {"status": "unavailable", "error_reason": reason}

    with tempfile.TemporaryDirectory(prefix="final_audit_wps_") as td:
        work = Path(td)
        src = work / "uploaded.docx"
        src.write_bytes(raw_docx)
        source_hash = hashlib.sha256(raw_docx).hexdigest()
        export_dir = work / "wps"
        export_dir.mkdir()
        try:
            preview._export(src, export_dir, source_hash, work)
        except preview.PreviewError as exc:
            return {"status": "failed", "error_reason": exc.refresh_error_reason}
        except Exception as exc:
            return {"status": "failed", "error_reason": type(exc).__name__}

        receipt = json.loads((export_dir / "receipt.json").read_text(encoding="utf-8"))
        refreshed_docx = (export_dir / "refreshed.docx").read_bytes()
        refreshed_pdf = (export_dir / "pages.pdf").read_bytes()

        # Detect unexpected blank pages (neither text nor images)
        blank_pages: list[int] = []
        try:
            with PdfReader(BytesIO(refreshed_pdf)) as reader:
                for idx, page in enumerate(reader.pages, 1):
                    txt = (page.extract_text() or "").strip()
                    # Ignore lone header/footer page numbers like "第 12 页"
                    stripped = re.sub(r"第\s*\d+\s*页|^\d+$", "", txt).strip()
                    has_imgs = False
                    try:
                        has_imgs = len(page.images) > 0
                    except Exception:
                        has_imgs = True
                    if not stripped and not has_imgs:
                        blank_pages.append(idx)
        except Exception:
            blank_pages = []

        # Check whether the uploaded DOCX actually has a TOC field
        try:
            doc_ref = Document(BytesIO(refreshed_docx))
            has_toc = any(
                re.match(r"\s*TOC(?:\s|$)", code, re.IGNORECASE)
                for code in preview._field_instructions(doc_ref.element.body)
            )
        except Exception:
            has_toc = bool(receipt.get("toc_entry_count"))
        return {
            "status": "refreshed",
            "error_reason": None,
            "page_count": int(receipt.get("pageCount") or 0),
            "toc_entry_count": int(receipt.get("toc_entry_count") or 0),
            "has_toc_field": has_toc,
            "field_errors": list(receipt.get("field_errors") or ()),
            "docx_field_placeholders": bool(receipt.get("docx_field_placeholders")),
            "blank_pages": blank_pages,
            "refreshed_docx_bytes": refreshed_docx,
            "refreshed_pdf_bytes": refreshed_pdf,
        }


# ---------------------------------------------------------------------------
# Tender / Issues Context Extraction Helpers
# ---------------------------------------------------------------------------

def extract_reference_facts_from_texts(texts: list[tuple[str, str]]) -> dict:
    """Extract ceiling_yuan, bid_deadline, and tender_code deterministically from reference texts."""
    ceiling_yuan: Decimal | None = None
    ceiling_source = ""
    bid_deadline: date | None = None
    bid_deadline_source = ""
    tender_code: str | None = None

    for src_label, text in texts:
        norm = _norm(text)
        if ceiling_yuan is None:
            if m := _CEILING_RE.search(norm):
                val = _parse_decimal(m.group(1))
                if val is not None and val > 0:
                    ceiling_yuan = (val * Decimal(10_000) if m.group(2) == "万" else val).quantize(Decimal("0.01"))
                    ceiling_source = src_label
        if bid_deadline is None:
            if m := _DEADLINE_RE.search(norm):
                dt = _parse_date(m.group(1), m.group(2), m.group(3))
                if dt is not None:
                    bid_deadline = dt
                    bid_deadline_source = src_label
        if tender_code is None:
            if m := _TENDER_CODE_RE.search(norm):
                cand = m.group(1).strip("（）()，。；")
                if len(cand) >= 5:
                    tender_code = cand
    return {
        "ceiling_yuan": ceiling_yuan,
        "ceiling_source": ceiling_source,
        "bid_deadline": bid_deadline,
        "bid_deadline_source": bid_deadline_source,
        "tender_code": tender_code,
    }


def _docx_plain_text(raw: bytes) -> str:
    doc = Document(BytesIO(raw))
    chunks = [p.text for p in doc.paragraphs if p.text.strip()]
    for tbl in doc.tables:
        for row in tbl.rows:
            chunks.append(" ".join(c.text.strip() for c in row.cells if c.text.strip()))
    return "\n".join(chunks)


def _pdf_head_text(raw: bytes, max_pages: int = 15) -> str:
    with PdfReader(BytesIO(raw)) as reader:
        return "\n".join((page.extract_text() or "") for page in reader.pages[:max_pages])


# ---------------------------------------------------------------------------
# Pure Execution Entry Point (Easy to Unit Test Offline)
# ---------------------------------------------------------------------------

def evaluate_final_bid(ctx: AuditContext) -> dict:
    """Run all registered deterministic checks and assemble the canonical audit report."""
    checks_summary: list[dict] = []
    all_findings: list[dict] = []

    for check_id, label, category, fn in CHECK_REGISTRY:
        findings, summary_text = fn(ctx)
        b_cnt = sum(1 for f in findings if f["severity"] == "blocker")
        w_cnt = sum(1 for f in findings if f["severity"] == "warning")
        i_cnt = sum(1 for f in findings if f["severity"] == "info")
        status = "fail" if b_cnt else ("warning" if w_cnt else "pass")
        checks_summary.append({
            "check_id": check_id,
            "label": label,
            "category": category,
            "status": status,
            "blocker_count": b_cnt,
            "warning_count": w_cnt,
            "info_count": i_cnt,
            "summary": summary_text,
        })
        all_findings.extend(findings)

    blocker_count = sum(1 for f in all_findings if f["severity"] == "blocker")
    warning_count = sum(1 for f in all_findings if f["severity"] == "warning")
    info_count = sum(1 for f in all_findings if f["severity"] == "info")
    overall = "fail" if blocker_count > 0 else ("warning" if warning_count > 0 else "pass")

    wps_public = None
    if ctx.wps_result is not None:
        wps_public = {
            k: v for k, v in ctx.wps_result.items()
            if k not in {"refreshed_docx_bytes", "refreshed_pdf_bytes"}
        }

    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "overall_status": overall,
        "counts": {
            "blocker": blocker_count,
            "warning": warning_count,
            "info": info_count,
            "checks_total": len(checks_summary),
            "checks_passed": sum(1 for c in checks_summary if c["status"] == "pass"),
        },
        "context": {
            "filename": ctx.filename,
            "project_name": ctx.project_name,
            "company_name": ctx.company_name,
            "ceiling_wan": float((ctx.ceiling_yuan / 10000).quantize(Decimal("0.0001"))) if ctx.ceiling_yuan is not None else None,
            "ceiling_source": ctx.ceiling_source,
            "bid_deadline": ctx.bid_deadline.isoformat() if ctx.bid_deadline else None,
            "bid_deadline_source": ctx.bid_deadline_source,
            "tender_code": ctx.tender_code,
        },
        "pricing": ctx.pricing_summary,
        "wps": wps_public,
        "checks": checks_summary,
        "findings": all_findings,
        "diff_summary": ctx.diff_summary,
    }


# ---------------------------------------------------------------------------
# Platform Persistence & Orchestration Service
# ---------------------------------------------------------------------------

def _load_company_context(conn, store: LocalStore) -> tuple[str, list[dict], list[dict]]:
    company_name = ""
    prof_row = conn.execute(
        """SELECT a.path
             FROM company_profile cp
             JOIN artifacts a ON a.artifact_id = cp.profile_artifact_id
            WHERE cp.singleton"""
    ).fetchone()
    if prof_row:
        try:
            payload = json.loads(store.resolve(prof_row["path"]).read_text(encoding="utf-8"))
            company_name = str((payload.get("fields") or {}).get("company_name") or "").strip()
        except Exception:
            company_name = ""

    personnel: list[dict] = []
    qualifications: list[dict] = []
    # Check archive_entities availability (migration 017)
    has_entities = conn.execute(
        "SELECT to_regclass(current_schema() || '.archive_entities') IS NOT NULL AS ok"
    ).fetchone()["ok"]
    if has_entities:
        certs_by_entity: dict[str, list[dict]] = {}
        for cr in conn.execute(
            """SELECT entity_id, cert_name, valid_through
                 FROM personnel_certificates
                WHERE is_active"""
        ).fetchall():
            certs_by_entity.setdefault(cr["entity_id"], []).append({
                "cert_name": cr["cert_name"],
                "valid_through": cr["valid_through"].isoformat() if cr["valid_through"] else None,
            })
        for er in conn.execute(
            """SELECT entity_id, category, title, employment_status, dispatch_status,
                      structured_facts, missing_flags
                 FROM archive_entities
                WHERE to_rev IS NULL AND status = 'active'
                  AND category IN ('personnel_social_security', 'qualification_certificate', 'business_license')"""
        ).fetchall():
            sf = er["structured_facts"] if isinstance(er["structured_facts"], dict) else {}
            if er["category"] == "personnel_social_security":
                pname = str(sf.get("person_name") or er["title"] or "").split("·")[0].strip()
                personnel.append({
                    "entity_id": er["entity_id"],
                    "person_name": pname,
                    "employment_status": er["employment_status"] or "unknown",
                    "dispatch_status": er["dispatch_status"] or "unknown",
                    "current_project": sf.get("current_project") or "",
                    "certs": certs_by_entity.get(er["entity_id"], []),
                })
            else:
                qualifications.append({
                    "entity_id": er["entity_id"],
                    "title": er["title"] or "",
                    "valid_through": sf.get("valid_through"),
                    "missing_flags": list(er["missing_flags"] or ()),
                })
    return company_name, personnel, qualifications


def _load_project_baseline(
    conn,
    store: LocalStore,
    project_id: str,
    source_run_id: str | None,
) -> tuple[str, str | None, bytes | None, bytes | None, list[tuple[str, str]]]:
    proj = conn.execute(
        "SELECT project_id, name, owner_user_id FROM projects WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    if not proj:
        raise NotFound("项目不存在")

    resolved_run_id = source_run_id
    if resolved_run_id is None:
        latest = conn.execute(
            """SELECT r.run_id
                 FROM generation_runs r
                 JOIN jobs j ON j.run_id = r.run_id
                WHERE r.project_id = %s AND j.status = 'succeeded'
                ORDER BY r.created_at DESC LIMIT 1""",
            (project_id,),
        ).fetchone()
        if latest:
            resolved_run_id = latest["run_id"]
    else:
        exists = conn.execute(
            "SELECT 1 FROM generation_runs WHERE project_id = %s AND run_id = %s",
            (project_id, resolved_run_id),
        ).fetchone()
        if not exists:
            raise NotFound("关联的运行记录不存在")

    draft_bytes: bytes | None = None
    issues_bytes: bytes | None = None
    ref_texts: list[tuple[str, str]] = []

    if resolved_run_id:
        for res in conn.execute(
            """SELECT rr.role, a.path
                 FROM run_results rr
                 JOIN artifacts a ON a.artifact_id = rr.artifact_id
                WHERE rr.project_id = %s AND rr.run_id = %s
                  AND rr.role IN ('bid_docx', 'issues_docx')""",
            (project_id, resolved_run_id),
        ).fetchall():
            path = store.resolve(res["path"])
            if not path.is_file():
                continue
            blob = path.read_bytes()
            if res["role"] == "bid_docx":
                draft_bytes = blob
            elif res["role"] == "issues_docx":
                issues_bytes = blob
                try:
                    ref_texts.append(("待办与风险清单自动识别", _docx_plain_text(blob)))
                except Exception:
                    pass

    # Fallback reference text from project's primary tender input(s)
    for inp in conn.execute(
        """SELECT a.path, a.media_type
             FROM project_inputs pi
             JOIN artifacts a ON a.artifact_id = pi.artifact_id
            WHERE pi.project_id = %s AND pi.purpose = 'tender'
            ORDER BY pi.created_at ASC LIMIT 3""",
        (project_id,),
    ).fetchall():
        path = store.resolve(inp["path"])
        if not path.is_file():
            continue
        fname = path.name.lower()
        try:
            if fname.endswith(".pdf") or "pdf" in str(inp["media_type"] or ""):
                ref_texts.append(("招标原件自动识别", _pdf_head_text(path.read_bytes())))
            elif fname.endswith(".docx") or "wordprocessingml" in str(inp["media_type"] or ""):
                ref_texts.append(("招标原件自动识别", _docx_plain_text(path.read_bytes())))
        except Exception:
            pass

    return proj["name"], resolved_run_id, draft_bytes, issues_bytes, ref_texts


def _serialize_audit_row(row: dict, *, include_report: bool = False) -> dict:
    item = {
        "audit_id": row["audit_id"],
        "project_id": row["project_id"],
        "source_run_id": row["source_run_id"],
        "version_no": int(row["version_no"]),
        "uploaded_by": row["uploaded_by"],
        "original_filename": row["original_filename"],
        "source_sha256": row["source_sha256"],
        "source_size_bytes": int(row["source_size_bytes"]),
        "has_refreshed_docx": bool(row["refreshed_docx_key"]),
        "refreshed_docx_bytes": int(row["refreshed_docx_bytes"]) if row["refreshed_docx_bytes"] else None,
        "has_refreshed_pdf": bool(row["refreshed_pdf_key"]),
        "refreshed_pdf_bytes": int(row["refreshed_pdf_bytes"]) if row["refreshed_pdf_bytes"] else None,
        "wps_status": row["wps_status"],
        "wps_error_reason": row["wps_error_reason"],
        "page_count": row["page_count"],
        "toc_entry_count": row["toc_entry_count"],
        "overall_status": row["overall_status"],
        "blocker_count": int(row["blocker_count"]),
        "warning_count": int(row["warning_count"]),
        "info_count": int(row["info_count"]),
        "ceiling_wan": float(row["ceiling_wan"]) if row["ceiling_wan"] is not None else None,
        "bid_deadline_date": row["bid_deadline_date"].isoformat() if row["bid_deadline_date"] else None,
        "notes": row["notes"] or "",
        "diff_summary": row["diff_summary_json"] or {},
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }
    if include_report:
        item["report"] = row["report_json"] or {}
    return item


def _store_immutable_bytes(store: LocalStore, relative_key: str, content: bytes) -> None:
    target = store.resolve(relative_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    tmp.write_bytes(content)
    tmp.replace(target)
    _sync_directory(target.parent)


def _repair_docx_zip_bytes(raw_docx: bytes) -> bytes | None:
    """Best-effort in-memory normalizer for WPS/legacy OOXML quirks (backslash rels, duplicate entries, NULL targets)."""
    try:
        entries: dict[str, bytes] = {}
        changed = False
        with zipfile.ZipFile(BytesIO(raw_docx), "r") as zin:
            for info in zin.infolist():
                norm_name = info.filename.replace("\\", "/").lstrip("/")
                if norm_name != info.filename or norm_name in entries:
                    changed = True
                data = zin.read(info.filename)
                if norm_name.endswith(".rels"):
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError:
                        text = None
                    if text is not None:
                        # Strip dangling Target="NULL" rels and normalize backslash paths inside Target="..."
                        fixed = re.sub(
                            r'<Relationship\b[^>]*\bTarget="NULL"[^>]*/?>',
                            "",
                            text,
                            flags=re.IGNORECASE,
                        )
                        fixed = re.sub(
                            r'(Target=")([^"]*)(")',
                            lambda m: m.group(1) + m.group(2).replace("\\", "/") + m.group(3),
                            fixed,
                        )
                        if fixed != text:
                            data = fixed.encode("utf-8")
                            changed = True
                entries[norm_name] = data
        if not changed:
            return None
        out = BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for name, payload in entries.items():
                zout.writestr(name, payload)
        return out.getvalue()
    except Exception:
        return None


def _load_docx_with_rescue(raw_docx: bytes, *, run_wps: bool) -> tuple[Document, dict | None]:
    """Load uploaded DOCX with clear diagnostics, rels repair, and optional WPS normalization fallback."""
    if not raw_docx or len(raw_docx) < 100:
        raise FinalBidValidationError("上传的 Word 文件为空或已损坏")
    if raw_docx.startswith(_OLE2_MAGIC):
        if b"E\x00n\x00c\x00r\x00y\x00p\x00t\x00e\x00d\x00P\x00a\x00c\x00k\x00a\x00g\x00e" in raw_docx[:65536]:
            raise FinalBidValidationError("该 Word 文件已设置打开密码加密，请取消密码并另存为未加密 .docx 后上传")
        raise FinalBidValidationError(
            "该文件实际为旧版二进制 .doc 格式（非标准 .docx），请在 WPS/Word 中「另存为 → Word 文档 (*.docx)」后再上传"
        )
    if not raw_docx.startswith(b"PK"):
        raise FinalBidValidationError("该文件不是标准的 .docx 文档，请在 WPS/Word 中重新另存为 .docx 后上传")

    last_exc: Exception | None = None
    try:
        return Document(BytesIO(raw_docx)), None
    except Exception as exc:
        last_exc = exc
        logger.warning("python-docx direct load failed (%s: %s); trying in-memory rels repair", type(exc).__name__, exc)

    repaired = _repair_docx_zip_bytes(raw_docx)
    if repaired:
        try:
            return Document(BytesIO(repaired)), None
        except Exception as exc:
            last_exc = exc
            logger.warning("python-docx load after zip/rels repair failed (%s: %s)", type(exc).__name__, exc)

    # Last rescue: if WPS refresh is enabled, let WPS open & normalize Strict OOXML / quirky WPS docx once
    if run_wps:
        wps_res = _run_wps_refresh(raw_docx)
        if wps_res.get("status") == "refreshed" and wps_res.get("refreshed_docx_bytes"):
            try:
                return Document(BytesIO(wps_res["refreshed_docx_bytes"])), wps_res
            except Exception as exc:
                last_exc = exc

    reason = f"{type(last_exc).__name__}: {str(last_exc)[:120]}" if last_exc else "未知结构错误"
    raise FinalBidValidationError(
        f"无法解析上传的 .docx 文件（{reason}）。请在 WPS/Word 中打开后选择「另存为标准 Word 文档 (*.docx)」再上传"
    ) from last_exc


def run_final_bid_audit(
    db: Database,
    store: LocalStore,
    actor_id: str,
    project_id: str,
    *,
    filename: str,
    raw_docx: bytes,
    source_run_id: str | None = None,
    ceiling_wan: Decimal | None = None,
    bid_deadline: date | None = None,
    run_wps: bool = True,
    notes: str = "",
) -> dict:
    """Validate uploaded final DOCX, run deterministic audit + optional WPS refresh, and persist."""
    doc, precomputed_wps = _load_docx_with_rescue(raw_docx, run_wps=run_wps)

    safe_name = Path(filename or "终稿投标文件.docx").name[:240]
    if not safe_name.lower().endswith(".docx"):
        safe_name += ".docx"

    # 1) Read project & company context inside a short read transaction
    with db._transaction() as conn:
        project = db._project(conn, actor_id, project_id, write=True)
        owner_user_id = project["owner_user_id"]
        project_name, resolved_run_id, draft_bytes, issues_bytes, ref_texts = _load_project_baseline(
            conn, store, project_id, source_run_id
        )
        company_name, archive_personnel, archive_qualifications = _load_company_context(conn, store)

    # 2) Extract document view + reference tender facts
    view = _extract_document_view(doc)
    auto_facts = extract_reference_facts_from_texts(ref_texts)

    eff_ceiling_yuan = (
        (ceiling_wan * Decimal(10_000)).quantize(Decimal("0.01"))
        if ceiling_wan is not None and ceiling_wan > 0
        else auto_facts["ceiling_yuan"]
    )
    eff_ceiling_src = "经办本次填报" if (ceiling_wan is not None and ceiling_wan > 0) else auto_facts["ceiling_source"]
    eff_deadline = bid_deadline or auto_facts["bid_deadline"]
    eff_deadline_src = "经办本次填报" if bid_deadline is not None else auto_facts["bid_deadline_source"]

    # 3) Optional WPS refresh & delivery PDF export (outside DB transaction; reuse if already run during rescue)
    if precomputed_wps is not None:
        wps_result = precomputed_wps
    else:
        wps_result = _run_wps_refresh(raw_docx) if run_wps else {"status": "skipped", "error_reason": None}

    # 4) Execute pluggable deterministic check suite
    ctx = AuditContext(
        doc=doc,
        view=view,
        raw_bytes=raw_docx,
        filename=safe_name,
        project_name=project_name,
        company_name=company_name,
        ceiling_yuan=eff_ceiling_yuan,
        ceiling_source=eff_ceiling_src,
        bid_deadline=eff_deadline,
        bid_deadline_source=eff_deadline_src,
        tender_code=auto_facts["tender_code"],
        draft_docx_bytes=draft_bytes,
        issues_docx_bytes=issues_bytes,
        archive_personnel=archive_personnel,
        archive_qualifications=archive_qualifications,
        wps_result=wps_result,
    )
    report = evaluate_final_bid(ctx)

    # 5) Persist immutable artifacts & audit row atomically
    audit_id = uuid4().hex
    prefix = f"projects/{project_id}/final-audits/{audit_id}"
    src_key = f"{prefix}/source.docx"
    src_sha = hashlib.sha256(raw_docx).hexdigest()
    _store_immutable_bytes(store, src_key, raw_docx)

    ref_docx_key = ref_docx_sha = None
    ref_docx_bytes_len = None
    ref_pdf_key = ref_pdf_sha = None
    ref_pdf_bytes_len = None
    if wps_result.get("status") == "refreshed":
        rd = wps_result["refreshed_docx_bytes"]
        rp = wps_result["refreshed_pdf_bytes"]
        ref_docx_key = f"{prefix}/refreshed.docx"
        ref_docx_sha = hashlib.sha256(rd).hexdigest()
        ref_docx_bytes_len = len(rd)
        _store_immutable_bytes(store, ref_docx_key, rd)
        ref_pdf_key = f"{prefix}/delivery.pdf"
        ref_pdf_sha = hashlib.sha256(rp).hexdigest()
        ref_pdf_bytes_len = len(rp)
        _store_immutable_bytes(store, ref_pdf_key, rp)

    counts = report["counts"]
    eff_ceiling_wan = (
        (eff_ceiling_yuan / Decimal(10_000)).quantize(Decimal("0.0001"))
        if eff_ceiling_yuan is not None
        else None
    )

    with db._transaction() as conn:
        # Lock project row to safely assign sequential version_no
        db._project(conn, actor_id, project_id, write=True)
        ver_row = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_ver FROM project_final_audits WHERE project_id = %s",
            (project_id,),
        ).fetchone()
        version_no = int(ver_row["next_ver"])
        row = conn.execute(
            """INSERT INTO project_final_audits (
                   audit_id, project_id, owner_user_id, source_run_id, version_no, uploaded_by,
                   original_filename, source_storage_key, source_sha256, source_size_bytes,
                   refreshed_docx_key, refreshed_docx_sha256, refreshed_docx_bytes,
                   refreshed_pdf_key, refreshed_pdf_sha256, refreshed_pdf_bytes,
                   wps_status, wps_error_reason, page_count, toc_entry_count,
                   overall_status, blocker_count, warning_count, info_count,
                   ceiling_wan, bid_deadline_date, notes, report_json, diff_summary_json
               ) VALUES (
                   %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s,
                   %s, %s, %s,
                   %s, %s, %s,
                   %s, %s, %s, %s,
                   %s, %s, %s, %s,
                   %s, %s, %s, %s::jsonb, %s::jsonb
               )
               RETURNING *""",
            (
                audit_id, project_id, owner_user_id, resolved_run_id, version_no, actor_id,
                safe_name, src_key, src_sha, len(raw_docx),
                ref_docx_key, ref_docx_sha, ref_docx_bytes_len,
                ref_pdf_key, ref_pdf_sha, ref_pdf_bytes_len,
                wps_result.get("status", "skipped"), wps_result.get("error_reason"),
                wps_result.get("page_count"), wps_result.get("toc_entry_count"),
                report["overall_status"], counts["blocker"], counts["warning"], counts["info"],
                eff_ceiling_wan, eff_deadline, (notes or "").strip()[:500],
                json.dumps(report, ensure_ascii=False),
                json.dumps(report.get("diff_summary") or {}, ensure_ascii=False),
            ),
        ).fetchone()
        db._audit(conn, "final_bid_audit.created", actor_id=actor_id, project_id=project_id, run_id=resolved_run_id)

    return _serialize_audit_row(dict(row), include_report=True)


def list_final_bid_audits(db: Database, actor_id: str, project_id: str) -> list[dict]:
    with db._transaction() as conn:
        db._project(conn, actor_id, project_id, write=False)
        rows = conn.execute(
            """SELECT * FROM project_final_audits
                WHERE project_id = %s
                ORDER BY version_no DESC""",
            (project_id,),
        ).fetchall()
    return [_serialize_audit_row(dict(r), include_report=False) for r in rows]


def get_final_bid_audit(db: Database, actor_id: str, project_id: str, audit_id: str) -> dict:
    with db._transaction() as conn:
        db._project(conn, actor_id, project_id, write=False)
        row = conn.execute(
            """SELECT * FROM project_final_audits
                WHERE project_id = %s AND audit_id = %s""",
            (project_id, audit_id),
        ).fetchone()
    if not row:
        raise NotFound("未找到该终稿体检记录")
    return _serialize_audit_row(dict(row), include_report=True)


def load_final_bid_audit_file(
    db: Database,
    store: LocalStore,
    actor_id: str,
    project_id: str,
    audit_id: str,
    kind: str,
) -> tuple[bytes, str, str]:
    """Return `(bytes, media_type, download_filename)` for source_docx / refreshed_docx / refreshed_pdf."""
    with db._transaction() as conn:
        db._project(conn, actor_id, project_id, write=False)
        row = conn.execute(
            """SELECT original_filename, version_no,
                      source_storage_key, refreshed_docx_key, refreshed_pdf_key
                 FROM project_final_audits
                WHERE project_id = %s AND audit_id = %s""",
            (project_id, audit_id),
        ).fetchone()
    if not row:
        raise NotFound("未找到该终稿体检记录")

    stem = Path(row["original_filename"]).stem or "投标文件终稿"
    ver = int(row["version_no"])
    if kind == "source_docx":
        key, media, fname = row["source_storage_key"], DOCX_MEDIA_TYPE, f"{stem}_v{ver}_原上传稿.docx"
    elif kind == "refreshed_docx":
        key, media, fname = row["refreshed_docx_key"], DOCX_MEDIA_TYPE, f"{stem}_v{ver}_已刷目录定稿.docx"
    elif kind == "refreshed_pdf":
        key, media, fname = row["refreshed_pdf_key"], PDF_MEDIA_TYPE, f"{stem}_v{ver}_交标成品.pdf"
    else:
        raise FinalBidValidationError("不支持的文件下载类型")
    if not key:
        raise NotFound("该版本尚未生成对应的 WPS 刷域成品文件")
    path = store.resolve(key)
    if not path.is_file():
        raise NotFound("归档文件缺失")
    return path.read_bytes(), media, fname
