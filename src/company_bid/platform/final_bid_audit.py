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

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import unicodedata
from typing import Callable
from uuid import uuid4
import zipfile

from docx import Document
from docx.oxml.ns import qn
import pdfplumber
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
    page: int | None = None


@dataclass
class DocTable:
    index: int
    chapter: str
    rows: list[list[str]]
    yellow_cells: list[tuple[int, int, str]]
    page: int | None = None
    # One-based grid coordinates, from Word cell identity (never equal text).
    merged_ranges: list[tuple[int, int, int, int]] = field(default_factory=list)


def _para_loc(p: DocParagraph) -> str:
    if p.page is not None:
        return f"PDF 第 {p.page} 页 · {p.chapter}"
    return f"{p.chapter} · 段落 {p.index}"


def _table_loc(tbl: DocTable, row: int | None = None, col: int | None = None) -> str:
    prefix = f"PDF 第 {tbl.page} 页 · {tbl.chapter} · 表 {tbl.index}" if tbl.page is not None else f"{tbl.chapter} · 表 {tbl.index}"
    if row is not None and col is not None:
        return f"{prefix} 第 {row} 行第 {col} 列"
    if row is not None:
        return f"{prefix} 第 {row} 行"
    return prefix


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
    page: int | None = None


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
            cell_bounds: dict[Any, list[int]] = {}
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
                    if tc_el in cell_bounds:
                        bounds = cell_bounds[tc_el]
                        bounds[2] = r_i
                        bounds[3] = max(bounds[3], c_i)
                        continue
                    cell_bounds[tc_el] = [r_i, c_i, r_i, c_i]
                    tbl_chars += len(txt)
                    tbl_todos += len(_TODO_TAG_RE.findall(txt))
                    has_y, y_txt = _paragraph_yellow_text(tc_el)
                    if has_y:
                        yellow_cells.append((r_i, c_i, y_txt))
                rows_out.append(row_vals)
            merges = [(r, c, end_r, end_c) for r, c, end_r, end_c in cell_bounds.values()
                      if (r, c) != (end_r, end_c)]
            tables.append(DocTable(t_idx, current_chapter, rows_out, yellow_cells, merged_ranges=merges))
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
# PDF Validation & Structural Extraction (Zero-LLM)
# ---------------------------------------------------------------------------

_PDF_TOC_LINE_RE = re.compile(r"(?:\.{3,}|…{2,}|·{4,})\s*\d+\s*$")
_PDF_HEADING_RE = re.compile(
    r"^(?:第\s*[一二三四五六七八九十百\d]+\s*[章节部分]\s*\S+"
    r"|[一二三四五六七八九十]+、\s*\S+"
    r"|（[一二三四五六七八九十]+）\s*\S+"
    r"|\([一二三四五六七八九十]+\)\s*\S+"
    r"|\d+(?:\.\d+){1,2}\s+\S+)$"
)
_PDF_KNOWN_SECTION_TITLES = (
    "封面", "目录", "评审索引", "投标函", "响应函", "开标一览表", "报价汇总表",
    "报价明细表", "分项报价表", "服务费用清单", "法定代表人身份证明", "授权委托书",
    "商务偏差表", "商务偏离表", "技术偏差表", "技术偏离表", "项目部人员配置",
    "拟委任的主要人员汇总表", "主要人员简历表", "信誉查询截图", "信用查询截图",
    "服务方案", "技术方案", "承诺书", "投标承诺书",
)


def _is_pdf_yellow_color(color) -> bool:
    if not isinstance(color, (list, tuple)):
        return False
    try:
        vals = [float(v) for v in color]
    except (TypeError, ValueError):
        return False
    if len(vals) == 3:
        r, g, b = vals
        return r > 0.85 and g > 0.85 and b < 0.25
    if len(vals) == 4:
        c, m, y, k = vals
        return c < 0.15 and m < 0.15 and y > 0.70 and k < 0.15
    return False


def _load_pdf_with_validation(raw_pdf: bytes) -> PdfReader:
    """Validate uploaded PDF bytes and return an unlocked PdfReader."""
    if not raw_pdf or len(raw_pdf) < 100:
        raise FinalBidValidationError("上传的 PDF 文件为空或已损坏")
    if raw_pdf.startswith(b"PK"):
        raise FinalBidValidationError("该文件实际为 .docx 或 ZIP 压缩包而非标准 PDF，请核对文件格式后上传")
    if raw_pdf.startswith(_OLE2_MAGIC):
        raise FinalBidValidationError("该文件为旧版 Office 二进制文档而非 PDF，请导出为标准 PDF 或 .docx 后上传")
    if b"%PDF-" not in raw_pdf[:1024]:
        raise FinalBidValidationError("该文件不是标准的 PDF 文档，请重新导出为标准 PDF 后上传")
    try:
        reader = PdfReader(BytesIO(raw_pdf))
    except Exception as exc:
        raise FinalBidValidationError(
            f"无法解析上传的 PDF 文件（{type(exc).__name__}），请确认文件未损坏后重试"
        ) from exc
    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
        except Exception:
            decrypted = 0
        if not decrypted:
            raise FinalBidValidationError("该 PDF 文件已设置打开密码加密，请解除密码后再上传")
    try:
        page_count = len(reader.pages)
    except Exception as exc:
        raise FinalBidValidationError(
            f"无法读取 PDF 页数（{type(exc).__name__}），请确认文件未损坏或未加密"
        ) from exc
    if page_count == 0:
        raise FinalBidValidationError("上传的 PDF 文件页数为 0 或已损坏")
    return reader


def _collect_pdf_bookmarks(reader: PdfReader) -> tuple[dict[int, str], int]:
    """Return (page_no -> first bookmark title, total bookmark count)."""
    by_page: dict[int, str] = {}
    total = 0

    def _walk(items) -> None:
        nonlocal total
        if not items:
            return
        for item in items:
            if isinstance(item, list):
                _walk(item)
                continue
            title = _norm(getattr(item, "title", None) or "").strip()
            if not title:
                continue
            total += 1
            try:
                page_no = reader.get_destination_page_number(item) + 1
            except Exception:
                continue
            if page_no >= 1 and page_no not in by_page:
                by_page[page_no] = title[:60]

    try:
        _walk(reader.outline)
    except Exception:
        pass
    return by_page, total


def _collect_page_xobject_images(
    resources,
    seen_hashes: set[str],
    images_out: list[DocImageInfo],
    page_no: int,
    *,
    depth: int = 0,
) -> int:
    """Fast metadata-only scan of PDF /XObject /Image entries without full bitmap decompression."""
    if not resources or depth > 2:
        return 0
    try:
        res_obj = resources.get_object() if hasattr(resources, "get_object") else resources
        if not res_obj or "/XObject" not in res_obj:
            return 0
        xobjs = res_obj["/XObject"].get_object()
    except Exception:
        return 0
    count = 0
    for name, ref in xobjs.items():
        try:
            obj = ref.get_object()
            subtype = str(obj.get("/Subtype") or "")
        except Exception:
            continue
        if subtype == "/Image":
            count += 1
            try:
                w = int(obj.get("/Width") or 0)
                h = int(obj.get("/Height") or 0)
            except (TypeError, ValueError):
                w = h = 0
            flt = obj.get("/Filter")
            fmt = str(flt[0] if isinstance(flt, list) and flt else (flt or "")).lstrip("/")
            raw_sample = getattr(obj, "_data", b"") or b""
            if not isinstance(raw_sample, (bytes, bytearray)):
                raw_sample = b""
            h_obj = hashlib.sha256()
            h_obj.update(f"{w}x{h}:{fmt}:{len(raw_sample)}:".encode("ascii"))
            h_obj.update(raw_sample[:16384])
            digest = h_obj.hexdigest()
            if digest not in seen_hashes:
                seen_hashes.add(digest)
                images_out.append(DocImageInfo(f"pdf:p{page_no}:{name}", digest, w, h, fmt, page=page_no))
        elif subtype == "/Form":
            count += _collect_page_xobject_images(
                obj.get("/Resources"), seen_hashes, images_out, page_no, depth=depth + 1
            )
    return count


def _detect_pdf_heading(line: str) -> str | None:
    s = line.strip()
    if not s or len(s) < 2 or len(s) > 48:
        return None
    if _PDF_TOC_LINE_RE.search(s):
        return None
    if s.endswith(("。", "；", ";", ",", "，")):
        return None
    if s in _PDF_KNOWN_SECTION_TITLES or any(s.endswith(t) and len(s) <= len(t) + 10 for t in _PDF_KNOWN_SECTION_TITLES):
        return s[:60]
    if _PDF_HEADING_RE.fullmatch(s):
        return s[:60]
    return None


_PDF_TODO_PARTIAL_RE = re.compile(r"【\s*待\s*(?:办|$)|办\s*[-－—]\s*P[0-3]\s*[：:]")
_PDF_TODO_COMPACT_RE = re.compile(r"【待办(?:[-－—]P[0-3])?[^】]{0,400}】|\[待办(?:[-－—]P[0-3])?[^\]]{0,400}\]")


def _extract_pdf_yellow_snippets(pg) -> list[str]:
    """Find text sitting on top of Word/WPS-exported yellow highlight rectangles.

    Merges vertically adjacent wrapped highlight rects (including narrow table
    cells and mid-paragraph wraps) so multi-line ``【待办-...】`` spans stay intact.
    """
    yellow_rects: list[tuple[float, float, float, float]] = []
    try:
        for r in pg.rects or ():
            if not _is_pdf_yellow_color(r.get("non_stroking_color")):
                continue
            h = float(r.get("bottom", 0)) - float(r.get("top", 0))
            w = float(r.get("x1", 0)) - float(r.get("x0", 0))
            if 4.0 <= h <= 45.0 and w >= 6.0:
                yellow_rects.append((float(r["x0"]), float(r["top"]), float(r["x1"]), float(r["bottom"])))
    except Exception:
        return []
    if not yellow_rects:
        return []

    chars = pg.chars or []
    if not chars:
        return []

    pg_width = float(getattr(pg, "width", 595.0) or 595.0)
    # Sort top-to-bottom, left-to-right, and cluster wrapped lines belonging to the same highlight span
    yellow_rects.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
    clusters: list[list[tuple[float, float, float, float]]] = []
    for box in yellow_rects:
        x0, top, x1, bottom = box
        placed = False
        for cluster in clusters:
            lx0, ltop, lx1, lbottom = cluster[-1]
            same_line = abs(top - ltop) <= 4.0 and abs(x0 - lx1) <= 12.0
            same_col_wrap = (
                0.0 <= (top - lbottom) <= 10.0
                and min(x1, lx1) > max(x0, lx0) - 8.0
                and abs(x0 - lx0) <= 24.0
            )
            mid_line_wrap = (
                0.0 <= (top - lbottom) <= 10.0
                and x0 < lx0
                and (x1 >= lx0 - 12.0 or lx1 >= pg_width * 0.65)
            )
            if same_line or same_col_wrap or mid_line_wrap:
                cluster.append(box)
                placed = True
                break
        if not placed:
            clusters.append([box])

    snippets: list[str] = []
    for cluster in clusters:
        parts: list[str] = []
        for x0, top, x1, bottom in cluster:
            box_chars = [
                (float(ch.get("x0", 0)), str(ch.get("text") or ""))
                for ch in chars
                if (x0 - 1.5) <= ((float(ch.get("x0", 0)) + float(ch.get("x1", 0))) / 2.0) <= (x1 + 1.5)
                and (top - 2.0) <= ((float(ch.get("top", 0)) + float(ch.get("bottom", 0))) / 2.0) <= (bottom + 2.0)
            ]
            if box_chars:
                box_chars.sort(key=lambda pair: pair[0])
                parts.append("".join(t for _, t in box_chars).strip())
        merged = _norm("".join(parts)).strip()
        if (
            merged
            and not _TODO_TAG_RE.search(merged)
            and not _PDF_TODO_PARTIAL_RE.search(merged)
            and not merged.startswith("【待办")
        ):
            snippets.append(merged)
    return list(dict.fromkeys(snippets))


def _extract_pdf_document_view(raw_pdf: bytes, reader: PdfReader) -> tuple[DocumentView, dict]:
    """Build a unified DocumentView and PDF layout metrics from an uploaded PDF."""
    total_pages = len(reader.pages)
    bookmark_by_page, bookmark_count = _collect_pdf_bookmarks(reader)

    paragraphs: list[DocParagraph] = []
    tables: list[DocTable] = []
    extras: list[DocExtraText] = []
    images: list[DocImageInfo] = []
    seen_img_hashes: set[str] = set()

    chapter_order: list[str] = ["封面/前置"]
    chapter_stats: dict[str, dict] = {
        "封面/前置": {"paragraphs": 0, "tables": 0, "chars": 0, "images": 0, "todos": 0}
    }
    total_chars = 0

    def _ensure_chapter(name: str) -> None:
        if name not in chapter_stats:
            chapter_order.append(name)
            chapter_stats[name] = {"paragraphs": 0, "tables": 0, "chars": 0, "images": 0, "todos": 0}

    # Pass 1: Fast pypdf scan across all pages for text presence, blank pages, images, and PDF highlight annotations
    page_pypdf_text: dict[int, str] = {}
    page_img_counts: dict[int, int] = {}
    page_annot_yellow: set[int] = set()
    blank_pages: list[int] = []
    scanned_pages: list[int] = []
    text_pages: list[int] = []

    for idx, page in enumerate(reader.pages, 1):
        try:
            raw_txt = page.extract_text() or ""
        except Exception:
            raw_txt = ""
        page_pypdf_text[idx] = raw_txt
        stripped = re.sub(r"第\s*\d+\s*页|^\d+$", "", raw_txt, flags=re.MULTILINE).strip()
        img_cnt = _collect_page_xobject_images(page.get("/Resources"), seen_img_hashes, images, idx)
        page_img_counts[idx] = img_cnt

        try:
            annots = page.get("/Annots") or []
            for aref in annots:
                aobj = aref.get_object()
                if str(aobj.get("/Subtype") or "") == "/Highlight":
                    page_annot_yellow.add(idx)
                    break
        except Exception:
            pass

        if not stripped and img_cnt == 0:
            blank_pages.append(idx)
        elif len(stripped) < 15 and img_cnt > 0:
            scanned_pages.append(idx)
        else:
            text_pages.append(idx)

    # Pass 2: pdfplumber extraction ONLY on text pages (keeps 100+ page image-heavy PDFs fast!)
    text_page_set = set(text_pages)
    current_chapter = "封面/前置"
    p_idx = 0
    t_idx = 0
    toc_entry_count = 0
    yellow_highlight_pages: list[int] = []
    page_field_errors: list[dict] = []
    prev_page_unclosed_todo = False

    with pdfplumber.open(BytesIO(raw_pdf)) as pdf:
        for idx in range(1, total_pages + 1):
            if idx in bookmark_by_page:
                current_chapter = bookmark_by_page[idx]
                _ensure_chapter(current_chapter)

            img_cnt = page_img_counts.get(idx, 0)
            if idx not in text_page_set:
                if img_cnt > 0:
                    chapter_stats[current_chapter]["images"] += img_cnt
                continue

            pg = pdf.pages[idx - 1]
            yellow_snippets = list(dict.fromkeys(_extract_pdf_yellow_snippets(pg)))
            if yellow_snippets or idx in page_annot_yellow:
                yellow_highlight_pages.append(idx)
            matched_yellow: set[int] = set()

            # Extract tables on this page
            try:
                raw_tables = pg.extract_tables() or []
            except Exception:
                raw_tables = []

            table_cell_texts: set[str] = set()
            page_todo_compact: list[str] = []
            for raw_tbl in raw_tables:
                if not raw_tbl:
                    continue
                cleaned_rows = [
                    [
                        re.sub(r"【[^】]{0,400}】", lambda m: re.sub(r"\s+", "", m.group(0)), _norm(str(c or "")).strip())
                        for c in row
                    ]
                    for row in raw_tbl
                    if row
                ]
                non_empty_rows = [r for r in cleaned_rows if any(c for c in r)]
                if len(non_empty_rows) < 2 and not (non_empty_rows and len(non_empty_rows[0]) >= 2):
                    continue
                t_idx += 1
                yellow_cells: list[tuple[int, int, str]] = []
                tbl_chars = 0
                tbl_todos = 0
                for r_i, row in enumerate(non_empty_rows, 1):
                    for c_i, cell in enumerate(row, 1):
                        if not cell:
                            continue
                        cell_compact = re.sub(r"\s+", "", cell)
                        table_cell_texts.add(cell_compact)
                        for sub_ln in cell.splitlines():
                            sub_c = re.sub(r"\s+", "", sub_ln)
                            if sub_c:
                                table_cell_texts.add(sub_c)
                        tbl_chars += len(cell)
                        cell_todos = list(_TODO_TAG_RE.finditer(cell))
                        tbl_todos += len(cell_todos)
                        for tm in cell_todos:
                            page_todo_compact.append(re.sub(r"\s+", "", tm.group(0)))
                        for tm in _PDF_TODO_COMPACT_RE.finditer(cell_compact):
                            page_todo_compact.append(tm.group(0))
                        cell_has_todo = bool(
                            cell_todos
                            or _PDF_TODO_COMPACT_RE.search(cell_compact)
                            or _PDF_TODO_PARTIAL_RE.search(cell)
                        )
                        for y_i, ys in enumerate(yellow_snippets):
                            ys_c = re.sub(r"\s+", "", ys)
                            if len(ys_c) >= 2 and (ys_c in cell_compact or cell_compact in ys_c):
                                matched_yellow.add(y_i)
                                if not cell_has_todo:
                                    yellow_cells.append((r_i, c_i, ys))
                                break
                tables.append(DocTable(t_idx, current_chapter, non_empty_rows, yellow_cells, page=idx))
                st = chapter_stats[current_chapter]
                st["tables"] += 1
                st["chars"] += tbl_chars
                st["todos"] += tbl_todos
                total_chars += tbl_chars

            # Extract line-level text paragraphs
            try:
                pg_text = pg.extract_text() or page_pypdf_text.get(idx, "")
            except Exception:
                pg_text = page_pypdf_text.get(idx, "")

            norm_pg_text = _norm(pg_text)
            if m_fe := _FIELD_ERR_RE.search(norm_pg_text):
                page_field_errors.append({"page": idx, "snippet": _clean_snippet(m_fe.group(0))})

            compact_pg_text = re.sub(r"\s+", "", norm_pg_text)
            for tm in _TODO_TAG_RE.finditer(norm_pg_text):
                page_todo_compact.append(re.sub(r"\s+", "", tm.group(0)))
            for tm in _PDF_TODO_COMPACT_RE.finditer(compact_pg_text):
                page_todo_compact.append(tm.group(0))
            page_has_todo = bool(page_todo_compact) or ("【待办" in compact_pg_text)

            raw_lines = [_norm(ln).strip() for ln in pg_text.splitlines() if _norm(ln).strip()]
            # Re-join visual line wraps inside an unclosed ``【待办...】`` tag so Check 1 catches it intact
            lines: list[str] = []
            li = 0
            while li < len(raw_lines):
                cur = raw_lines[li]
                if "【待" in cur and cur.count("【") > cur.count("】"):
                    merged_cnt = 0
                    while li + 1 < len(raw_lines) and merged_cnt < 5 and cur.count("【") > cur.count("】"):
                        li += 1
                        cur += raw_lines[li]
                        merged_cnt += 1
                lines.append(cur)
                li += 1

            def _is_wrapped_todo_yellow(ys: str, ys_c: str) -> bool:
                if any(ys_c in td for td in page_todo_compact):
                    return True
                if _PDF_TODO_PARTIAL_RE.search(ys) or _PDF_TODO_COMPACT_RE.search(ys_c):
                    return True
                # Unmatched closing tail ``...】`` of a multi-line or cross-page ``【待办...】``
                if ys_c.endswith("】") and "【" not in ys_c and (page_has_todo or prev_page_unclosed_todo):
                    return True
                return False

            for line in lines:
                if idx <= min(20, total_pages) and _PDF_TOC_LINE_RE.search(line):
                    toc_entry_count += 1
                heading = _detect_pdf_heading(line)
                if heading:
                    current_chapter = heading
                    _ensure_chapter(current_chapter)
                # Avoid double-counting table cell lines when already captured in tables
                compact_line = re.sub(r"\s+", "", line)
                if compact_line and (
                    compact_line in table_cell_texts
                    or any(len(compact_line) >= 3 and compact_line in tc for tc in table_cell_texts)
                ):
                    continue
                p_idx += 1
                has_y = False
                y_txt_parts: list[str] = []
                for y_i, ys in enumerate(yellow_snippets):
                    ys_c = re.sub(r"\s+", "", ys)
                    if len(ys_c) >= 2 and (ys_c in compact_line or compact_line in ys_c):
                        matched_yellow.add(y_i)
                        if not _is_wrapped_todo_yellow(ys, ys_c):
                            has_y = True
                            y_txt_parts.append(ys)
                paragraphs.append(
                    DocParagraph(
                        p_idx,
                        current_chapter,
                        "Heading 1" if heading else "",
                        line,
                        has_y,
                        " ".join(y_txt_parts[:2]),
                        page=idx,
                    )
                )
                st = chapter_stats[current_chapter]
                st["paragraphs"] += 1
                st["chars"] += len(line)
                st["todos"] += len(_TODO_TAG_RE.findall(line))
                total_chars += len(line)

            if img_cnt > 0:
                chapter_stats[current_chapter]["images"] += img_cnt

            # Surface any genuine non-TODO yellow highlight snippet not already attached to a paragraph/table
            for y_i, ys in enumerate(yellow_snippets):
                ys_c = re.sub(r"\s+", "", ys)
                if (
                    y_i not in matched_yellow
                    and len(ys_c) >= 3
                    and not _is_wrapped_todo_yellow(ys, ys_c)
                    and not any(ys_c in tc for tc in table_cell_texts)
                ):
                    extras.append(DocExtraText(f"PDF 第 {idx} 页黄色高亮", ys, True))
            if idx in page_annot_yellow and not yellow_snippets:
                extras.append(DocExtraText(f"PDF 第 {idx} 页高亮批注", "检测到 PDF 高亮批注，请核查是否需清除", True))

            last_todo_open = compact_pg_text.rfind("【待")
            prev_page_unclosed_todo = last_todo_open >= 0 and "】" not in compact_pg_text[last_todo_open:]

    front_pages = [i for i in range(1, min(10, total_pages) + 1) if i not in blank_pages]
    front_scanned = sum(1 for i in front_pages if i in scanned_pages)
    front_scanned_ratio = round(front_scanned / len(front_pages), 4) if front_pages else 0.0
    is_mostly_scanned = (
        len(text_pages) == 0
        or (total_chars < 80 and len(scanned_pages) > 0)
        or (len(front_pages) >= 3 and front_scanned_ratio >= 0.8)
    )

    pdf_metrics = {
        "page_count": total_pages,
        "text_pages": len(text_pages),
        "scanned_pages": len(scanned_pages),
        "blank_pages": blank_pages,
        "toc_entry_count": toc_entry_count,
        "bookmark_count": bookmark_count,
        "yellow_highlight_pages": yellow_highlight_pages[:20],
        "field_errors": page_field_errors[:20],
        "front_scanned_ratio": front_scanned_ratio,
        "is_mostly_scanned": is_mostly_scanned,
    }
    view = DocumentView(paragraphs, tables, extras, images, chapter_order, chapter_stats, total_chars)
    return view, pdf_metrics


# ---------------------------------------------------------------------------
# Audit Context & Check Registry
# ---------------------------------------------------------------------------

@dataclass
class AuditContext:
    doc: Document | None
    view: DocumentView
    raw_bytes: bytes
    filename: str
    source_format: str = "docx"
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
    pdf_metrics: dict | None = None
    # Mutable check metadata accumulated during run
    pricing_summary: dict = field(default_factory=dict)
    diff_summary: dict = field(default_factory=dict)
    price_terms: dict = field(default_factory=dict)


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
                    _para_loc(p),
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
                    _para_loc(p),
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
                            _table_loc(tbl, r_i, c_i),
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
                        _table_loc(tbl, r_i, c_i),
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
                "页眉、页脚、文本框或高亮区域中检测到未删除的【待办】标记。",
                ex.text,
                "定位对应页面或页眉页脚清除标记后重新导出。",
            ))
        elif ex.has_yellow_highlight and ex.text:
            yellow_only_count += 1
            if yellow_only_count <= 15:
                findings.append(_finding(
                    "todo_and_highlight", "placeholders", "warning",
                    f"{ex.source}残留黄色荧光高亮",
                    ex.source,
                    "检测到黄色荧光高亮底色或 PDF 高亮批注，请确认是否已清理。",
                    ex.text,
                    "在 Word/PDF 中清除黄色高亮后重新导出终稿。",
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
                "存在未替换的内部页码/链接标记",
                loc,
                "正文中残留未自动转换的页码或链接占位标记。",
                text,
                "修正为真实页码/超链接或删除原始标记。",
            ))
        if _FIELD_ERR_RE.search(text):
            hard_hits += 1
            findings.append(_finding(
                "placeholders_and_refs", "layout_fields", "blocker",
                "目录或页码引用存在错误（未更新）",
                loc,
                "检测到「错误!未定义书签」「更新页码」「更新目录」等域异常文本。",
                text,
                "请检查被误删的章节标题，或重新自动更新目录和页码。",
            ))
        if m := _HARD_PLACEHOLDER_RE.search(text):
            # Ignore standard tender table footnotes/instructions (e.g. "注：1.本表...请填写在《...》中")
            stripped_norm = _norm(text).lstrip()
            is_table_note = bool(re.match(r"^(?:注|备注|说明|填表说明|填写说明)\s*[：:0-9.、]", stripped_norm))
            if not _TODO_TAG_RE.search(text) and not is_table_note:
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
        _scan_text(_para_loc(p), p.text)
    for tbl in ctx.view.tables:
        for r_i, row in enumerate(tbl.rows, 1):
            for c_i, cell in enumerate(row, 1):
                _scan_text(_table_loc(tbl, r_i, c_i), cell)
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


def _extract_all_money_yuan(text: str) -> list[Decimal]:
    """Extract every explicit currency amount in Yuan from a line/cell."""
    norm = _norm(text or "")
    values: list[Decimal] = []
    for pattern in (_LOWER_MONEY_RE, _BARE_MONEY_RE):
        for m in pattern.finditer(norm):
            val = _parse_decimal(m.group(1))
            if val is None:
                continue
            if m.group(2) == "万":
                val *= Decimal(10_000)
            values.append(val.quantize(Decimal("0.01")))
    for upper in _CN_UPPER_MONEY_RE.finditer(norm):
        val = cn_upper_to_decimal(upper.group(1))
        if val is not None:
            values.append(val)
    return values


def _infer_tax_basis(text: str) -> str:
    norm = _norm(text or "")
    if any(k in norm for k in ("不含税", "不包含增值税", "不含增值税", "除税", "未税")):
        return "excl"
    if any(k in norm for k in ("含税", "含增值税", "包含增值税", "价税合计")):
        return "incl"
    return "unspecified"


_SPLIT_UPPER_TAIL_RE = re.compile(r"([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,})$")
_SPLIT_UPPER_HEAD_RE = re.compile(
    r"^([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]*(?:圆|元)(?:[零〇壹贰叁肆伍陆柒捌玖]+角)?(?:[零〇壹贰叁肆伍陆柒捌玖]+分)?(?:整|正)?)"
)
_CN_UPPER_UNIT_ORDER = {"拾": 1, "佰": 2, "仟": 3}
_CN_UPPER_FRAC_RE = re.compile(r"(?:[零〇壹贰叁肆伍陆柒捌玖]角(?:[零〇壹贰叁肆伍陆柒捌玖]分)?|[零〇壹贰叁肆伍陆柒捌玖]分)")


def _is_canonical_upper_money(text: str) -> bool:
    """Validate that a combined uppercase amount follows canonical RMB digit/unit grammar."""
    s = _norm(text or "").strip()
    if not _CN_UPPER_MONEY_RE.fullmatch(s):
        return False
    s = s.rstrip("整正").replace("圆", "元")
    int_part, frac_part = s.split("元", 1)
    if not int_part or (frac_part and not _CN_UPPER_FRAC_RE.fullmatch(frac_part)):
        return False
    if int_part.count("亿") > 1 or int_part.count("万") > 1:
        return False
    if any(ch not in "零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿" for ch in int_part):
        return False

    def _valid_section(sec: str, allow_empty: bool = False) -> bool:
        if not sec:
            return allow_empty
        pos = 0
        prev_kind = ""
        prev_unit_order = 0
        if sec[0] in "零〇":
            if len(sec) < 2 or sec[1] in "零〇":
                return False
            prev_kind = "zero"
            pos = 1
        elif sec[0] in _CN_UPPER_UNIT_ORDER:
            return False
        last_unit = 99
        last_ch = ""
        for i in range(pos, len(sec)):
            ch = sec[i]
            if ch in "零〇":
                if prev_kind == "zero" or i == len(sec) - 1:
                    return False
                prev_kind = "zero"
            elif ch in _CN_DIGITS:
                if prev_kind == "digit" and last_ch not in "零〇":
                    return False
                if i == len(sec) - 1 and prev_kind == "unit" and prev_unit_order > 1:
                    return False
                prev_kind = "digit"
            elif ch in _CN_UPPER_UNIT_ORDER:
                if prev_kind != "digit" or last_ch in "零〇":
                    return False
                order = _CN_UPPER_UNIT_ORDER[ch]
                if order >= last_unit:
                    return False
                last_unit = order
                prev_unit_order = order
                prev_kind = "unit"
            else:
                return False
            last_ch = ch
        return True

    rest = int_part
    if "亿" in rest:
        yi_sec, rest = rest.split("亿", 1)
        if not _valid_section(yi_sec):
            return False
    if "万" in rest:
        wan_sec, rest = rest.split("万", 1)
        if not _valid_section(wan_sec):
            return False
    return _valid_section(rest, allow_empty=True)


def _split_upper_pdf_boundary(prev: DocParagraph, nxt: DocParagraph) -> tuple[str, str, str] | None:
    """Return (tail, head, merged_text) when a PDF-wrapped uppercase RMB amount is safely splittable."""
    if prev.page is None or nxt.page != prev.page or prev.chapter != nxt.chapter:
        return None
    if nxt.index != prev.index + 1:
        return None
    prev_text = _norm(prev.text).rstrip()
    next_text = _norm(nxt.text).lstrip()
    tail = _SPLIT_UPPER_TAIL_RE.search(prev_text)
    head = _SPLIT_UPPER_HEAD_RE.match(next_text)
    if not tail or not head:
        return None
    if not _is_canonical_upper_money(tail.group(1) + head.group(1)):
        return None
    return tail.group(1), head.group(1), prev_text + next_text


def _extract_upper_lower_pairs(text: str) -> list[dict[str, Any]]:
    """Extract every (uppercase, lowercase) RMB currency pair inside a paragraph or multi-line cell."""
    norm = _norm(text or "")
    up_matches = list(_CN_UPPER_MONEY_RE.finditer(norm))
    if not up_matches:
        return []
    pairs: list[dict[str, Any]] = []
    for idx, up_m in enumerate(up_matches):
        up_str = up_m.group(1)
        up_val = cn_upper_to_decimal(up_str)
        if up_val is None:
            continue
        prev_end = up_matches[idx - 1].end() if idx > 0 else 0
        next_start = up_matches[idx + 1].start() if idx + 1 < len(up_matches) else len(norm)
        after_slice = norm[up_m.end() : next_start]
        before_slice = norm[prev_end : up_m.start()]
        lo_val = _extract_money_yuan(after_slice)
        if lo_val is None:
            lo_val = _extract_money_yuan(before_slice)
        clause_before = re.split(r"[；;。\n]", before_slice)[-1]
        clause_after = re.split(r"[；;。\n，,、]", after_slice.lstrip("，,、"), maxsplit=1)[0]
        clause_ctx = clause_before[-45:] + " " + clause_after[:45]
        basis_ctx = clause_before[-45:] + " " + clause_after[:25]
        pairs.append({
            "upper_str": up_str,
            "upper_yuan": up_val,
            "lower_yuan": lo_val,
            "tax_basis": _infer_tax_basis(basis_ctx),
            "clause_ctx": clause_ctx,
            "snippet": norm[max(prev_end, up_m.start() - 36) : min(next_start, up_m.end() + 40)].strip(),
        })
    return pairs


_SPLIT_LOWER_HEAD_RE = re.compile(
    r"^(?P<lead>(?:[（(]?\s*小写\s*[:：]?\s*|写\s*[:：]?\s*|[:：]\s*)?"
    r"(?:[¥￥]\s*|RMB\s*|人民币\s*(?:小写\s*)?[（(]?\s*[￥¥]?\s*)?)"
    r"(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,4})?)\s*(?P<wan>万)?\s*(?P<yuan>元)?",
    re.IGNORECASE,
)


def _split_upper_pdf_lower_boundary(
    prev: DocParagraph, nxt: DocParagraph
) -> tuple[dict[str, Any], str, str] | None:
    """Return (pair, merged_text, consumed_head) when lowercase wraps below a complete uppercase amount."""
    if prev.page is None or nxt.page != prev.page or prev.chapter != nxt.chapter:
        return None
    if nxt.index != prev.index + 1:
        return None
    prev_text = _norm(prev.text).rstrip()
    next_text = _norm(nxt.text).lstrip()
    last_up = None
    for m in _CN_UPPER_MONEY_RE.finditer(prev_text):
        if cn_upper_to_decimal(m.group(1)) is not None:
            last_up = m
    if last_up is None:
        return None
    after = prev_text[last_up.end() :]
    if _LOWER_MONEY_RE.search(after) or _BARE_MONEY_RE.search(after):
        return None
    if re.search(r"[。；;！!？?\n]", after):
        return None
    after_compact = re.sub(r"\s+", "", after)
    if len(after_compact) > 8 or any(ch not in "元圆()（）小写：:，," for ch in after_compact):
        return None
    head = _SPLIT_LOWER_HEAD_RE.match(next_text)
    if not head:
        return None
    lead = head.group("lead") or ""
    if not (
        head.group("yuan")
        or any(tok in lead for tok in ("小写", "¥", "￥", "RMB", "人民币"))
        or (after_compact.endswith("小") and "写" in lead)
    ):
        return None
    lo_val = _parse_decimal(head.group("num"))
    if lo_val is None:
        return None
    if head.group("wan"):
        lo_val *= Decimal(10_000)
    lo_val = lo_val.quantize(Decimal("0.01"))
    up_str = last_up.group(1)
    up_val = cn_upper_to_decimal(up_str)
    if up_val is None:
        return None
    before_ctx = re.split(r"[；;。\n]", prev_text[: last_up.start()])[-1][-45:]
    after_clause = re.split(r"[；;。\n，,、]", next_text[head.end() :].lstrip("，,、"), maxsplit=1)[0]
    clause_ctx = before_ctx + " " + after_clause[:45]
    merged_text = prev_text + next_text
    pair = {
        "upper_str": up_str,
        "upper_yuan": up_val,
        "lower_yuan": lo_val,
        "tax_basis": _infer_tax_basis(clause_ctx),
        "clause_ctx": clause_ctx,
        "snippet": _clean_snippet(
            prev_text[max(0, last_up.start() - 36) :] + next_text[: head.end() + 24]
        ),
    }
    return pair, merged_text, head.group(0)


_TAX_RATE_RE = re.compile(r"(?:增值税)?税率\s*[:：为]?\s*(\d{1,2}(?:\.\d+)?)\s*%")


def _pdf_page_text_and_layers(page: Any) -> tuple[str, dict[str, Any] | None]:
    """Locate page-sized raster draws and text in PDF paint order. No visibility inference."""
    box = page.cropbox
    x0, y0, x1, y1 = map(float, box)
    area = (x1 - x0) * (y1 - y0)
    images: list[tuple[int, int, int, float]] = []
    text_ops = 0

    def visit(op, args, cm, _tm):
        nonlocal text_ops
        if op in (b"Tj", b"TJ", b"'", b'"'):
            text_ops += 1
        if op != b"Do" or not args or area <= 0:
            return
        try:
            obj = page["/Resources"]["/XObject"][args[0]]
            if obj.get("/Subtype") != "/Image":
                return
            a, b, c, d, x, y = map(float, cm)
            # Only axis-aligned draws (including quarter turns). Ignore skewed images.
            if (a or d) and (b or c):
                return
            left, right = sorted((x, x + a + c))
            bottom, top = sorted((y, y + b + d))
            fraction = (max(0, min(x1, right) - max(x0, left))
                        * max(0, min(y1, top) - max(y0, bottom)) / area)
            if fraction >= 0.90:
                images.append((text_ops, int(obj["/Width"]), int(obj["/Height"]), fraction))
        except (KeyError, TypeError, ValueError, AttributeError):
            return

    try:
        text = _norm(page.extract_text(visitor_operand_before=visit) or "")
    except Exception:
        return _norm(page.extract_text() or ""), None
    if not images or not text_ops or not text.strip():
        return text, None
    before, width, height, fraction = images[-1]
    return text, {"image_px": [width, height], "coverage": round(fraction, 3),
                  "text_ops_before": before, "text_ops_after": text_ops - before,
                  "text_chars": len(text.strip())}


def extract_pdf_section_page_map(
    pdf_bytes: bytes | None,
    view: DocumentView | None,
    *,
    blank_pages: list[int] | None = None,
    max_sections: int = 80,
) -> dict[str, Any] | None:
    """Deterministically extract real physical PDF page numbers for bid sections/headings.

    Used to supply objective pagination ground truth (e.g. after WPS field refresh) to semantic
    auditors so they can flexibly verify review-index tables and cross-references without hardcoding
    table formats.
    """
    if not pdf_bytes or view is None:
        return None
    try:
        reader = PdfReader(BytesIO(pdf_bytes))
    except Exception:
        return None

    total_pages = len(reader.pages)
    if total_pages == 0:
        return None

    # 1. Collect ordered candidate section headings from DocumentView
    headings: list[str] = []
    seen_norm: set[str] = set()
    heading_rx = re.compile(
        r"^(?:第[一二三四五六七八九十百0-9]+[章节部分篇]|[一二三四五六七八九十]+、|"
        r"\d+(?:\.\d+){0,2}[、.\s]*[\u4e00-\u9fff]|初步评审表|商务部分详细评分表|技术部分详细评分表|评分索引|资格审查)"
    )
    for p in view.paragraphs:
        t = _norm(p.text).strip()
        if not t or len(t) > 55 or t.endswith(("。", "；", ";")):
            continue
        is_h = (
            "heading" in (p.style or "").lower()
            or "标题" in (p.style or "")
            or bool(heading_rx.match(t))
        )
        if not is_h:
            continue
        compact = re.sub(r"\s+", "", t)
        if len(compact) < 3 or compact in seen_norm:
            continue
        # Skip TOC heading itself
        if compact in {"目录", "目次"}:
            continue
        seen_norm.add(compact)
        headings.append(t)
        if len(headings) >= max_sections:
            break

    # 2. Extract cleaned per-page lines and identify front TOC pages (dot leaders) to skip
    page_lines: list[tuple[int, list[str], bool]] = []
    image_layers: list[dict[str, Any]] = []
    toc_leader_re = re.compile(r"[.…·]{4,}\s*\d+\s*$")
    for p_idx, pg in enumerate(reader.pages, 1):
        try:
            raw_t, layer = _pdf_page_text_and_layers(pg)
            if layer:
                image_layers.append({"pdf_page": p_idx, **layer})
        except Exception:
            raw_t = ""
        lines = [ln.strip() for ln in raw_t.splitlines() if ln.strip()]
        leader_hits = sum(1 for ln in lines if toc_leader_re.search(ln))
        is_toc = p_idx <= 12 and (leader_hits >= 5 or (any(re.sub(r"\s+", "", ln) == "目录" for ln in lines[:4]) and leader_hits >= 2))
        page_lines.append((p_idx, lines, is_toc))

    # 3. Monotonic forward match of headings onto standalone PDF lines (ignoring `链接：...` citations inside review tables)
    sections: list[dict[str, Any]] = []
    cursor_idx = 0
    for h in headings:
        h_compact = re.sub(r"\s+", "", h)
        matched_page: int | None = None
        for idx in range(cursor_idx, len(page_lines)):
            p_no, lines, is_toc = page_lines[idx]
            if is_toc:
                continue
            hit = False
            for ln in lines:
                if "链接：" in ln or "链接:" in ln:
                    continue
                ln_compact = re.sub(r"\s+", "", ln)
                if ln_compact == h_compact or (
                    len(h_compact) >= 4
                    and ln_compact.startswith(h_compact)
                    and len(ln_compact) <= len(h_compact) + 6
                ):
                    hit = True
                    break
            if hit:
                matched_page = p_no
                cursor_idx = idx
                break
        if matched_page is not None:
            sections.append({"heading": h, "pdf_page": matched_page})

    return {
        "total_pages": total_pages,
        "blank_pages": list(blank_pages or []),
        "sections": sections,
        **({"page_image_layers": image_layers} if image_layers else {}),
    }


def _check_pricing_and_arithmetic(ctx: AuditContext) -> tuple[list[dict], str]:
    findings: list[dict] = []
    totals_found: list[dict] = []
    uppercase_checked = 0
    uppercase_mismatches = 0
    arith_tables_checked = 0
    arith_errors = 0
    tax_checks_done = 0
    tax_deltas: list[tuple[Decimal, str]] = []
    tax_quote = ctx.price_terms.get("separate_tax_amount_quote")
    explicit_amounts: set[Decimal] = set()

    def collect_amounts(text: str) -> None:
        # Compare only local currency figures. A numerical hit does not prove
        # the label or location complies with the prescribed form.
        for pattern in (_LOWER_MONEY_RE, _BARE_MONEY_RE):
            for match in pattern.finditer(_norm(text)):
                val = _extract_money_yuan(match.group())
                if val is not None:
                    explicit_amounts.add(val)
        for upper in _CN_UPPER_MONEY_RE.finditer(_norm(text)):
            val = cn_upper_to_decimal(upper.group(1))
            if val is not None:
                explicit_amounts.add(val)

    total_price_keys = ("总报价", "投标总报价", "响应总报价", "愿意以人民币", "愿意人民币")
    non_total_item_keys = ("安全生产费", "安全文明施工费", "安全费", "暂列金额", "暂估价")

    def _classify_price_zone(chapter: str, text: str) -> str | None:
        blob = f"{chapter} {text}"
        if "开标一览表" in blob:
            return "开标一览表"
        if "投标函" in chapter and "附录" not in chapter:
            return "投标函"
        if "响应函" in chapter and "附录" not in chapter:
            return "响应函"
        if "愿意以人民币" in text and "投标总报价" in text:
            return "投标函"
        if any(k in text for k in ("愿意以人民币", "愿意人民币")) and any(
            k in text for k in ("总报价", "投标总报价", "响应总报价")
        ):
            return "响应函"
        if any(k in chapter for k in ("报价", "费用清单", "服务费用")):
            return "报价汇总表"
        return None

    # 1) Scan paragraphs for uppercase <-> lowercase pairing and bid letter total
    paragraphs = ctx.view.paragraphs
    split_boundaries: dict[int, tuple[str, str, str]] = {}
    trim_heads: dict[int, str] = {}
    _SPLIT_PAIRED_LOWER_RE = re.compile(
        r"^[元圆)）\s]*[（(]?\s*(?P<lead>(?:小写\s*[:：]?\s*)?(?:[¥￥]\s*|RMB\s*|人民币\s*)?)"
        r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,4})?\s*(?P<unit>万元|万|元)?\s*[)）]?",
        re.IGNORECASE,
    )
    for idx in range(len(paragraphs) - 1):
        prev_p = paragraphs[idx]
        prev_trim = trim_heads.get(idx)
        if prev_trim:
            t_prev = _norm(prev_p.text).lstrip()
            if t_prev.startswith(prev_trim):
                prev_p = replace(prev_p, text=t_prev[len(prev_trim):])
        boundary = _split_upper_pdf_boundary(prev_p, paragraphs[idx + 1])
        if boundary is not None:
            split_boundaries[idx] = boundary
            next_norm = _norm(paragraphs[idx + 1].text).lstrip()
            after_head = next_norm[len(boundary[1]):]
            m_lo = _SPLIT_PAIRED_LOWER_RE.match(after_head)
            if m_lo and (
                m_lo.group("unit")
                or any(tok in (m_lo.group("lead") or "") for tok in ("小写", "¥", "￥", "RMB", "人民币"))
            ):
                trim_heads[idx + 1] = boundary[1] + m_lo.group(0)
            else:
                trim_heads[idx + 1] = boundary[1]
    lower_boundaries: dict[int, tuple[dict[str, Any], str, str]] = {}
    lower_head_trims: dict[int, str] = {}
    for idx in range(len(paragraphs) - 1):
        if idx + 1 in trim_heads:
            continue
        prev_p = paragraphs[idx]
        prev_trim = trim_heads.get(idx)
        if prev_trim:
            t_prev = _norm(prev_p.text).lstrip()
            if t_prev.startswith(prev_trim):
                prev_p = replace(prev_p, text=t_prev[len(prev_trim):])
        lower_boundary = _split_upper_pdf_lower_boundary(prev_p, paragraphs[idx + 1])
        if lower_boundary is not None:
            lower_boundaries[idx] = lower_boundary
            lower_head_trims[idx + 1] = lower_boundary[2]

    for p_pos, p in enumerate(paragraphs):
        p_text = p.text
        trim_head = trim_heads.get(p_pos)
        if trim_head:
            trimmed = _norm(p_text).lstrip()
            if trimmed.startswith(trim_head):
                p_text = trimmed[len(trim_head):]
        lower_trim = lower_head_trims.get(p_pos)
        if lower_trim:
            trimmed = _norm(p_text).lstrip()
            if trimmed.startswith(lower_trim):
                p_text = trimmed[len(lower_trim):]
        zone = _classify_price_zone(p.chapter, p_text)
        if tax_quote and zone:
            collect_amounts(p_text)
        has_money_ctx = any(k in p_text for k in ("报价", "总价", "人民币", "合计", "￥", "¥"))
        pair_items: list[tuple[dict[str, Any], bool, str]] = [
            (pair, has_money_ctx, p_text) for pair in _extract_upper_lower_pairs(p_text)
        ]
        boundary = split_boundaries.get(p_pos)
        if boundary is not None:
            tail, head, merged_text = boundary
            if tax_quote and _classify_price_zone(p.chapter, merged_text):
                collect_amounts(merged_text)
            boundary_pairs = _extract_upper_lower_pairs(merged_text)
            next_norm = _norm(paragraphs[p_pos + 1].text).lstrip()
            prev_norm = merged_text[: len(merged_text) - len(next_norm)]
            prefix = prev_norm[: len(prev_norm) - len(tail)]
            prefix_count = sum(
                1 for m in _CN_UPPER_MONEY_RE.finditer(prefix)
                if cn_upper_to_decimal(m.group(1)) is not None
            )
            pair = boundary_pairs[prefix_count] if prefix_count < len(boundary_pairs) else None
            if pair is not None and pair["upper_str"] == tail + head:
                prev_upper_ends = [
                    m.end() for m in _CN_UPPER_MONEY_RE.finditer(prefix)
                    if cn_upper_to_decimal(m.group(1)) is not None
                ]
                before_ctx = prev_norm[prev_upper_ends[-1] if prev_upper_ends else 0 : len(prev_norm) - len(tail)]
                after_rest = merged_text[len(prev_norm) + len(head):]
                after_clause = re.split(r"[；;。\n]", after_rest, maxsplit=1)[0]
                lower_match = _LOWER_MONEY_RE.search(after_clause) or _BARE_MONEY_RE.search(after_clause)
                if lower_match:
                    suffix = re.split(r"[，,；;。\n]", after_clause[lower_match.end():], maxsplit=1)[0]
                    after_ctx = (after_clause[:lower_match.end()] + suffix)[:30]
                else:
                    after_ctx = after_clause[:25]
                pair = dict(pair)
                pair["tax_basis"] = _infer_tax_basis(before_ctx[-45:] + " " + after_ctx[:25])
                boundary_ctx = any(k in merged_text for k in ("报价", "总价", "人民币", "合计", "￥", "¥"))
                pair_items.append((pair, boundary_ctx, merged_text))
        lower_boundary = lower_boundaries.get(p_pos)
        if lower_boundary is not None:
            lb_pair, lb_merged_text, _ = lower_boundary
            if pair_items and pair_items[-1][0]["upper_str"] == lb_pair["upper_str"]:
                pair_items.pop()
            if tax_quote and _classify_price_zone(p.chapter, lb_merged_text):
                collect_amounts(lb_merged_text)
            lb_ctx = any(k in lb_merged_text for k in ("报价", "总价", "人民币", "合计", "￥", "¥"))
            pair_items.append((lb_pair, lb_ctx, lb_merged_text))
        for pair, pair_money_ctx, pair_text in pair_items:
            up_val = pair["upper_yuan"]
            lo_val = pair["lower_yuan"] if pair_money_ctx else None
            if lo_val is not None:
                uppercase_checked += 1
                if abs(up_val - lo_val) >= Decimal("0.01"):
                    uppercase_mismatches += 1
                    findings.append(_finding(
                        "pricing_and_arithmetic", "pricing", "blocker",
                        "人民币大小写金额不一致",
                        _para_loc(p),
                        f"大写「{pair['upper_str']}」折合 {up_val:,.2f} 元，但同段小写金额为 {lo_val:,.2f} 元（差额 {abs(up_val - lo_val):,.2f} 元）。",
                        pair["snippet"] or pair_text,
                        "立即核对并统一大写与小写金额（评标通常以大写为准，差错可能引发否决或大幅算术修正）。",
                    ))
            pair_zone = _classify_price_zone(p.chapter, pair_text) or zone
            if pair_zone in {"投标函", "响应函"} and any(k in pair_text for k in total_price_keys):
                if not any(k in pair.get("clause_ctx", "") for k in non_total_item_keys):
                    val = lo_val or up_val
                    if val is not None and val > Decimal(0):
                        totals_found.append({
                            "source": pair_zone,
                            "location": _para_loc(p),
                            "yuan": val,
                            "tax_basis": pair["tax_basis"],
                            "snippet": pair["snippet"] or _clean_snippet(p_text),
                        })
        if zone in {"投标函", "响应函"} and not _CN_UPPER_MONEY_RE.search(p_text) and any(k in p_text for k in total_price_keys):
            for clause in re.split(r"[；;。\n]", p_text):
                if not any(k in clause for k in total_price_keys):
                    continue
                if any(k in clause for k in non_total_item_keys):
                    continue
                lo_val = _extract_money_yuan(clause)
                if lo_val is not None and lo_val > Decimal(0):
                    totals_found.append({
                        "source": zone,
                        "location": _para_loc(p),
                        "yuan": lo_val,
                        "tax_basis": _infer_tax_basis(clause),
                        "snippet": _clean_snippet(clause),
                    })
                    break

    # 2) Scan tables for 开标一览表 / 报价汇总表 totals, VAT arithmetic, AND itemized arithmetic
    for tbl in ctx.view.tables:
        table_header_joined = " ".join(tbl.rows[0]) if tbl.rows else ""
        zone = _classify_price_zone(tbl.chapter, table_header_joined)
        table_excl_totals: list[tuple[Decimal, str]] = []
        table_incl_totals: list[tuple[Decimal, str]] = []
        table_tax_rates: list[Decimal] = []

        # 2a) Check ALL uppercase vs lowercase pairs inside every table row, plus tax rate & summary totals
        for r_i, row in enumerate(tbl.rows, 1):
            row_joined = " ".join(row)
            if tax_quote and zone:
                collect_amounts(row_joined)
                is_wan_unit = "万元" in table_header_joined or "万元" in row_joined
                for cell in row:
                    value = _parse_decimal(cell)
                    if value is not None and value.is_finite():
                        explicit_amounts.add(value)
                        if is_wan_unit and value > 0:
                            explicit_amounts.add((value * Decimal(10_000)).quantize(Decimal("0.01")))
            for m_tr in _TAX_RATE_RE.finditer(_norm(row_joined)):
                tr_val = _parse_decimal(m_tr.group(1))
                if tr_val is not None and Decimal("0") < tr_val <= Decimal("20"):
                    table_tax_rates.append(tr_val)

            row_has_money_kw = any(k in row_joined for k in ("总价", "总报价", "合计", "人民币", "￥", "¥", "报价"))
            pairs = _extract_upper_lower_pairs(row_joined)
            for pair in pairs:
                up_val = pair["upper_yuan"]
                lo_val = pair["lower_yuan"] if row_has_money_kw else None
                if lo_val is not None:
                    uppercase_checked += 1
                    if abs(up_val - lo_val) >= Decimal("0.01"):
                        uppercase_mismatches += 1
                        findings.append(_finding(
                            "pricing_and_arithmetic", "pricing", "blocker",
                            "表格内人民币大小写金额不一致",
                            _table_loc(tbl, r_i),
                            f"大写「{pair['upper_str']}」折合 {up_val:,.2f} 元，同行小写为 {lo_val:,.2f} 元。",
                            pair["snippet"] or row_joined,
                            "统一表格该行的大小写金额。",
                        ))
                if zone in {"开标一览表", "报价汇总表"} and any(k in row_joined for k in ("投标总价", "投标总报价", "总报价", "不含税总价", "含税总价", "报价合计", "合价合计")):
                    cand = lo_val or up_val
                    if cand is not None and cand > Decimal(0):
                        basis = pair["tax_basis"]
                        loc = _table_loc(tbl, r_i)
                        if basis == "excl":
                            table_excl_totals.append((cand, loc))
                        elif basis == "incl":
                            table_incl_totals.append((cand, loc))
                        src_label = tbl.chapter or zone
                        if not any(t["source"] == src_label and t.get("tax_basis") == basis for t in totals_found):
                            totals_found.append({
                                "source": src_label,
                                "location": loc,
                                "yuan": cand,
                                "tax_basis": basis,
                                "snippet": pair["snippet"] or _clean_snippet(row_joined),
                            })

            if not pairs and zone in {"开标一览表", "报价汇总表"} and any(k in row_joined for k in ("投标总价", "投标总报价", "总报价", "不含税总价", "含税总价", "报价合计", "合价合计", "合计总价")):
                lo_val = _extract_money_yuan(row_joined)
                cand = lo_val
                hdr_str = " ".join(tbl.rows[0]) if tbl.rows else ""
                if cand is None:
                    is_wan = "万元" in hdr_str or "万元" in row_joined
                    for cell in reversed(row):
                        num = _parse_decimal(cell)
                        if num is not None and num > Decimal(0):
                            cand = (num * Decimal(10_000) if is_wan else num).quantize(Decimal("0.01"))
                            break
                if cand is not None and cand > Decimal(0):
                    basis = _infer_tax_basis(row_joined + " " + hdr_str)
                    loc = _table_loc(tbl, r_i)
                    if basis == "excl":
                        table_excl_totals.append((cand, loc))
                    elif basis == "incl":
                        table_incl_totals.append((cand, loc))
                    src_label = tbl.chapter or zone
                    if not any(t["source"] == src_label and t.get("tax_basis") == basis for t in totals_found):
                        totals_found.append({
                            "source": src_label,
                            "location": loc,
                            "yuan": cand,
                            "tax_basis": basis,
                            "snippet": _clean_snippet(row_joined),
                        })

        # 2b) VAT rate cross-check when same pricing summary table contains both excl-tax and incl-tax totals + tax rate
        if table_excl_totals and table_incl_totals and table_tax_rates:
            excl_y, excl_loc = table_excl_totals[0]
            incl_y, _ = table_incl_totals[0]
            rate = table_tax_rates[0]
            expected_incl = (excl_y * (Decimal(1) + rate / Decimal(100))).quantize(Decimal("0.01"))
            tax_checks_done += 1
            if tax_quote and incl_y > excl_y and abs(expected_incl - incl_y) <= Decimal("0.50"):
                tax_deltas.append((incl_y - excl_y, excl_loc))
            if abs(expected_incl - incl_y) > Decimal("0.50"):
                arith_errors += 1
                findings.append(_finding(
                    "pricing_and_arithmetic", "pricing", "blocker",
                    "含税总报价与不含税总报价按税率勾稽不一致",
                    excl_loc,
                    f"不含税总价 {excl_y:,.2f} 元 × (1 + {rate:g}%) = {expected_incl:,.2f} 元，但表内含税总价填写为 {incl_y:,.2f} 元（差额 {abs(expected_incl - incl_y):,.2f} 元）。",
                    f"不含税 {excl_y:,.2f} / 税率 {rate:g}% / 含税 {incl_y:,.2f}",
                    "请重新核对含税价、不含税价与税率，确保三者算术一致。",
                ))

        # 2c) Itemized arithmetic verification:
        # Mode A (full BOQ): 数量 * 单价 == 合价 & SUM(合价) == 小计/合计
        # Mode B (lump-sum service breakdown in pricing zone): SUM(报价/金额列) == 合计/合计总价
        if len(tbl.rows) >= 3:
            header = tbl.rows[0]
            seq_col = next((i for i, h in enumerate(header) if "序号" in h or h.strip() == "序"), None)
            qty_col = next((i for i, h in enumerate(header) if "数量" in h or "工程量" in h), None)
            unit_col = next((i for i, h in enumerate(header) if "单价" in h), None)
            sub_col = next(
                (i for i, h in enumerate(header) if any(k in h for k in ("合价", "小计", "总价", "金额")) and "单价" not in h),
                None,
            )
            if sub_col is None and zone in {"开标一览表", "报价汇总表"}:
                sub_col = next(
                    (i for i, h in enumerate(header) if any(k in h for k in ("报价", "费用")) and "单价" not in h and "备注" not in h),
                    None,
                )

            full_boq_mode = (
                qty_col is not None
                and unit_col is not None
                and sub_col is not None
                and len({qty_col, unit_col, sub_col}) == 3
            )
            has_total_row = any(
                any(k in " ".join(r) for k in ("合计", "总计", "投标总价", "报价总"))
                for r in tbl.rows[1:]
            )
            lump_sum_mode = (
                not full_boq_mode
                and zone in {"开标一览表", "报价汇总表"}
                and sub_col is not None
                and has_total_row
            )

            if full_boq_mode or lump_sum_mode:
                assert sub_col is not None
                col_hdr = header[sub_col] if sub_col < len(header) else ""
                is_wan_col = "万元" in col_hdr
                unit_mult = Decimal(10_000) if is_wan_col else Decimal(1)
                tol_yuan = Decimal("1.00") if is_wan_col else Decimal("0.05")
                all_items: list[tuple[int, Decimal]] = []
                section_items: list[tuple[int, Decimal]] = []
                seen_seqs: list[str] = []
                has_hierarchical_seq = False
                checked_any = False

                for r_i, row in enumerate(tbl.rows[1:], 2):
                    if sub_col >= len(row):
                        continue
                    if full_boq_mode and max(qty_col, unit_col, sub_col) >= len(row):  # type: ignore[type-var]
                        continue
                    joined = " ".join(row)
                    q = _parse_decimal(row[qty_col]) if (full_boq_mode and qty_col is not None) else None
                    u = _parse_decimal(row[unit_col]) if (full_boq_mode and unit_col is not None) else None
                    s = _parse_decimal(row[sub_col])

                    is_subtotal = "小计" in joined and q is None
                    is_grand_total = any(k in joined for k in ("合计", "总计", "投标总价", "报价总")) and not is_subtotal and q is None

                    if is_subtotal or is_grand_total:
                        tot_raw = s
                        tot_yuan = (
                            (tot_raw * unit_mult).quantize(Decimal("0.01"))
                            if tot_raw is not None
                            else _extract_money_yuan(row[sub_col])
                        )
                        active_items = section_items if (is_subtotal and section_items) else all_items
                        if tot_yuan is not None and active_items:
                            checked_any = True
                            calc_sum_yuan = sum((v * unit_mult for _, v in active_items), Decimal(0)).quantize(Decimal("0.01"))
                            if abs(calc_sum_yuan - tot_yuan) > tol_yuan:
                                first_seq_int = int(seen_seqs[0]) if (seen_seqs and seen_seqs[0].isdigit()) else None
                                likely_cross_page = first_seq_int is not None and first_seq_int > 1
                                is_ambiguous = has_hierarchical_seq or likely_cross_page
                                severity = "warning" if is_ambiguous else "blocker"
                                unit_label = "万元" if is_wan_col else "元"
                                calc_disp = (calc_sum_yuan / unit_mult).quantize(Decimal("0.0001") if is_wan_col else Decimal("0.01"))
                                tot_disp = (tot_yuan / unit_mult).quantize(Decimal("0.0001") if is_wan_col else Decimal("0.01"))
                                formula_parts = [
                                    f"第{rn}行 {val:,.4f}" if is_wan_col else f"第{rn}行 {val:,.2f}"
                                    for rn, val in active_items[:12]
                                ]
                                if len(active_items) > 12:
                                    formula_parts.append(f"…共{len(active_items)}项")
                                formula_str = " + ".join(formula_parts)
                                note_suffix = (
                                    "（检测到跨页续表或多级编号，已降级为人工复核提醒）"
                                    if is_ambiguous
                                    else ""
                                )
                                if severity == "blocker":
                                    arith_errors += 1
                                findings.append(_finding(
                                    "pricing_and_arithmetic", "pricing", severity,
                                    "分项报价表纵向加总不一致" if severity == "blocker" else "复杂/跨页报价表加总待人工复核",
                                    _table_loc(tbl, r_i),
                                    f"各分项合价累计为 {calc_disp:g} {unit_label}（{formula_str}），但{'小计' if is_subtotal else '合计'}行填写为 {tot_disp:g} {unit_label}（差额 {abs(calc_sum_yuan - tot_yuan):,.2f} 元）{note_suffix}。",
                                    joined,
                                    "核对原表是否含跨页明细、多级子项或税金行，防止评标算术修正风险。",
                                ))
                        if is_grand_total and tot_yuan is not None and tot_yuan > Decimal(0) and zone in {"开标一览表", "报价汇总表"}:
                            basis = _infer_tax_basis(col_hdr + " " + joined)
                            src_label = tbl.chapter or "分项报价明细表"
                            if not any(t["source"] == src_label and t.get("tax_basis") == basis for t in totals_found):
                                totals_found.append({
                                    "source": src_label,
                                    "location": _table_loc(tbl, r_i),
                                    "yuan": tot_yuan,
                                    "tax_basis": basis,
                                    "snippet": _clean_snippet(joined),
                                })
                        if is_subtotal:
                            section_items = []
                        continue

                    if seq_col is not None and seq_col < len(row):
                        seq_txt = row[seq_col].strip()
                        if seq_txt:
                            seen_seqs.append(seq_txt)
                            if re.match(r"^(?:[一二三四五六七八九十]+|\d+\.\d+|[（(]\d+[）)])$", seq_txt):
                                has_hierarchical_seq = True

                    if full_boq_mode and q is not None and u is not None and s is not None:
                        checked_any = True
                        expected = (q * u).quantize(Decimal("0.01"))
                        if abs(expected - s) > Decimal("0.02"):
                            arith_errors += 1
                            findings.append(_finding(
                                "pricing_and_arithmetic", "pricing", "blocker",
                                "分项报价单价×数量≠合价",
                                _table_loc(tbl, r_i),
                                f"数量 {q} × 单价 {u} = {expected:,.2f}，但合价栏填写为 {s:,.2f}。",
                                joined,
                                "重新计算并修正该行单价或合价。",
                            ))

                    if s is not None:
                        checked_any = True
                        all_items.append((r_i, s))
                        section_items.append((r_i, s))

                if checked_any:
                    arith_tables_checked += 1

    # 3) Cross-section consistency across 投标函 / 开标一览表 / 报价汇总表 / 分项报价明细表
    cross_table_ok = True
    by_basis: dict[str, list[dict]] = {}
    for t in totals_found:
        by_basis.setdefault(t.get("tax_basis") or "unspecified", []).append(t)

    comparable_groups: list[tuple[str, list[dict]]] = []
    if len(by_basis.get("excl") or []) >= 2:
        comparable_groups.append(("不含税", by_basis["excl"]))
    if len(by_basis.get("incl") or []) >= 2:
        comparable_groups.append(("含税", by_basis["incl"]))
    if len(by_basis.get("unspecified") or []) >= 2:
        comparable_groups.append(("", by_basis["unspecified"]))
    elif len(by_basis.get("unspecified") or []) == 1 and (by_basis.get("excl") or by_basis.get("incl")):
        u_entry = by_basis["unspecified"][0]
        known_vals = {t["yuan"] for t in (by_basis.get("excl") or []) + (by_basis.get("incl") or [])}
        if u_entry["yuan"] not in known_vals:
            comparable_groups.append(("", [u_entry] + (by_basis.get("excl") or by_basis.get("incl") or [])[:1]))

    for basis_lbl, grp in comparable_groups:
        distinct = {t["yuan"] for t in grp}
        if len(distinct) > 1:
            cross_table_ok = False
            detail_parts = [f"{t['source']}={t['yuan']:,.2f}元" for t in grp]
            findings.append(_finding(
                "pricing_and_arithmetic", "pricing", "blocker",
                f"多处{basis_lbl}投标总报价不一致",
                " / ".join(t["source"] for t in grp),
                f"检测到多处{basis_lbl}报价金额不一致：{'；'.join(detail_parts)}。",
                "",
                "确保《投标函》《开标一览表》《报价汇总表》《分项报价明细表》同口径总报价完全一致。",
            ))

    for delta, location in dict.fromkeys(tax_deltas):
        if not any(abs(amount - delta) <= Decimal("0.01") for amount in explicit_amounts):
            findings.append(_finding(
                "pricing_and_arithmetic", "pricing", "warning",
                "请核对报价是否单列增值税税额", location,
                "含税与不含税总价、税率可勾稽，但在可读报价区未定位到与两者差额对应的独立金额。"
                "如采用其他单位、图片或平台单列，请对照原件确认。",
                tax_quote, "请在指定报价格式允许的位置核对税额，保留招标要求的税率和两种总价。",
            ))

    # 4) Maximum ceiling check
    canonical_entry = (by_basis.get("excl") or [None])[0] or (totals_found[0] if totals_found else None)
    canonical_yuan = canonical_entry["yuan"] if canonical_entry else None
    within_ceiling: bool | None = None
    terms = ctx.price_terms if ctx.price_terms.get("ceiling_yuan") is not None and (
        Decimal(str(ctx.price_terms["ceiling_yuan"])) == ctx.ceiling_yuan
    ) else {}
    required_basis = terms.get("basis", "unspecified")
    strict = terms.get("comparison") == "lt"
    ceiling_entry = ((by_basis.get(required_basis) or [None])[0]
                     if required_basis in {"excl", "incl"} else canonical_entry)
    if canonical_yuan is not None and ctx.ceiling_yuan is not None and ctx.ceiling_yuan > 0:
        if ceiling_entry is None:
            findings.append(_finding(
                "pricing_and_arithmetic", "pricing", "warning", "限价税口径缺少可比报价", "报价表",
                "未定位与招标限价同一税口径的总价，暂不能完成限价比较。", terms.get("quote", ""),
                "请核对含税、不含税总价与招标规定的比较口径。",
            ))
        else:
            compared = ceiling_entry["yuan"]
            within_ceiling = compared < ctx.ceiling_yuan if strict else compared <= ctx.ceiling_yuan
        if within_ceiling is False:
            equal = compared == ctx.ceiling_yuan
            findings.append(_finding(
                "pricing_and_arithmetic", "pricing", "blocker",
                "报价等于限价，招标要求严格低于限价" if equal else "投标总报价超过最高投标限价（一票否决红线）",
                ceiling_entry["location"],
                f"可比报价 {compared:,.2f} 元，要求{'低于' if strict else '不超过'} {ctx.ceiling_yuan:,.2f} 元（{ctx.ceiling_source}）。",
                ceiling_entry.get("snippet") or terms.get("quote", ""), "请经办人确认限价口径并同步复核各处报价。",
            ))

    canonical_basis = (canonical_entry.get("tax_basis") or "unspecified") if canonical_entry else "unspecified"
    same_basis_entries = by_basis.get(canonical_basis) or totals_found
    consistent_places = len({t["source"] for t in same_basis_entries}) if same_basis_entries else 0

    ctx.pricing_summary = {
        "totals_found": [
            {
                "source": t["source"],
                "location": t["location"],
                "yuan": float(t["yuan"]),
                "wan": float((t["yuan"] / 10000).quantize(Decimal("0.0001"))),
                "tax_basis": t.get("tax_basis") or "unspecified",
            }
            for t in totals_found
        ],
        "canonical_total_yuan": float(canonical_yuan) if canonical_yuan is not None else None,
        "canonical_total_wan": float((canonical_yuan / 10000).quantize(Decimal("0.0001"))) if canonical_yuan is not None else None,
        "ceiling_yuan": float(ctx.ceiling_yuan) if ctx.ceiling_yuan is not None else None,
        "ceiling_wan": float((ctx.ceiling_yuan / 10000).quantize(Decimal("0.0001"))) if ctx.ceiling_yuan is not None else None,
        "ceiling_source": ctx.ceiling_source,
        "within_ceiling": within_ceiling,
        "ceiling_basis": required_basis,
        "ceiling_comparison": terms.get("comparison", "unspecified"),
        "tax_amount_checks": len(tax_deltas),
        "uppercase_checked": uppercase_checked,
        "uppercase_mismatches": uppercase_mismatches,
        "tax_checks_done": tax_checks_done,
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
            tax_note = f"、税率复核 {tax_checks_done} 处无误" if tax_checks_done else ""
            return [], (
                f"识别到投标报价 {canonical_yuan / 10000:,.4f} 万元（{consistent_places} 处同口径一致"
                f"{ceil_note}，大小写校验 {uppercase_checked} 组{tax_note}，算术复核 {arith_tables_checked} 张表无误）"
            )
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
            loc = _para_loc(p)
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
            personnel_blocks.append((_para_loc(p), p.text))
    for tbl in ctx.view.tables:
        if any(k in tbl.chapter for k in ("人员", "项目部", "组织机构", "简历", "团队")) or (
            tbl.rows and any(k in " ".join(tbl.rows[0]) for k in ("姓名", "拟任", "任职", "职务", "职称"))
        ):
            for r_i, row in enumerate(tbl.rows, 1):
                personnel_blocks.append((_table_loc(tbl, r_i), " ".join(row)))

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
                f"公司档案库中「{name}」状态为已离职，严禁拟派参与投标。",
                "",
                f"将「{name}」替换为在职可派人员，并同步更换对应资质证明原图。",
            ))
        elif disp in {"assigned", "restricted"}:
            proj_note = f"（当前占用：{person.get('current_project')}）" if person.get("current_project") else ""
            disp_label = {"assigned": "在建项目占用", "restricted": "暂不可派驻"}.get(disp, "占用/受限")
            findings.append(_finding(
                "archive_personnel_and_certs", "personnel_archive", "warning",
                f"拟派人员在档案库标注为在建占用/受限：{name}",
                hit_loc,
                f"「{name}」当前派驻状态为{disp_label}{proj_note}，若招标要求项目期间不得兼职其他项目存在履约或资格风险。",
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

    if ctx.source_format == "pdf":
        pm = ctx.pdf_metrics or {}
        page_count = int(pm.get("page_count") or 0)
        text_pages = int(pm.get("text_pages") or 0)
        scanned_pages = int(pm.get("scanned_pages") or 0)
        toc_count = int(pm.get("toc_entry_count") or 0)
        blank_pages = pm.get("blank_pages") or []
        if pm.get("is_mostly_scanned"):
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "warning",
                "该 PDF 主要为纯扫描图片版，缺少可选中文字层",
                f"全本共 {page_count} 页（文字页 {text_pages} 页 · 纯图页 {scanned_pages} 页）",
                "自动规则核验依赖 PDF 可选中文字层；纯扫描件无法自动核验【待办】标记、报价大小写/算术、落款日期及档案人员证照反查。已执行空白页与图片清晰度检查。",
                "",
                "建议上传 Word 终稿（.docx）或由 Word/WPS 直接导出的可选中文字版 PDF，以获得完整 8 项红线核验。",
            ))
        if blank_pages:
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "warning",
                f"PDF 检出 {len(blank_pages)} 页疑似意外空白页",
                "第 " + "、".join(str(p) for p in blank_pages[:8]) + " 页",
                "这些页面既无文字也无图片，多由多余分页符或分节符导致。",
                "",
                "检查源文档对应页前后是否有多余空白分页符，清理后重新导出 PDF。",
            ))
        low_res = [
            img for img in ctx.view.images
            if img.width > 0 and img.height > 0
            and max(img.width, img.height) < 420
            and min(img.width, img.height) >= 120
        ]
        if low_res:
            pages = sorted({im.page for im in low_res if im.page is not None})
            loc_str = (
                "PDF 第 " + "、".join(str(p) for p in pages[:8]) + (" 等页" if len(pages) > 8 else " 页")
                if pages
                else f"共 {len(ctx.view.images)} 张内嵌图"
            )
            dims = "、".join(
                (f"第{im.page}页 {im.width}×{im.height}" if im.page is not None else f"{im.width}×{im.height}")
                for im in low_res[:5]
            )
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "warning",
                f"检出 {len(low_res)} 张低分辨率嵌入图片（易被扣图文不清晰分）",
                loc_str,
                f"部分扫描件/截图尺寸偏小（{dims} 像素），放大或打印后字迹可能模糊。",
                "",
                "核查对应页面的证照或信用查询截图，尽量替换为高清原图（建议长边 ≥ 1000px）。",
            ))
        if not any(f["severity"] in {"blocker", "warning"} for f in findings):
            return findings, (
                f"PDF 终稿排版核验通过（共 {page_count} 页 · 文字页 {text_pages} 页 · 纯图附件页 {scanned_pages} 页"
                f" · 0 空白页 · 检出 {toc_count} 条目录 · {len(ctx.view.images)} 张内嵌图）"
            )
        return findings, f"检出 {sum(1 for f in findings if f['severity'] == 'blocker')} 项阻断、{sum(1 for f in findings if f['severity'] == 'warning')} 项 PDF 排版/可读性提醒"

    wps = ctx.wps_result or {}
    status = wps.get("status", "skipped")

    if status == "refreshed":
        for err in wps.get("field_errors") or ():
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "blocker",
                f"更新目录和页码后第 {err.get('page')} 页仍存在引用错误",
                f"PDF 第 {err.get('page')} 页",
                "自动更新目录和页码后，该页仍出现书签未定义或引用源缺失错误。",
                str(err.get("snippet") or ""),
                "排查该页交叉引用或评审索引指向的书签是否被线下删改。",
            ))
        if wps.get("docx_field_placeholders"):
            findings.append(_finding(
                "wps_and_layout", "layout_fields", "blocker",
                "文档仍残留未更新的目录/页码提示",
                "目录 / 评审索引",
                "更新后的 Word 中仍残留「更新目录」或「更新页码」占位提示。",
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
                "打开 Word 显示段落标记（¶），删去多余空白分页符后重新更新目录并导出 PDF。",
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
        raw_reason = str(wps.get("error_reason") or "").strip()
        if raw_reason and re.search(r"[\u4e00-\u9fff]", raw_reason) and not re.search(r"[A-Za-z]{2,}", raw_reason):
            detail_msg = f"原因：{raw_reason}。已完整执行其余文档检查。"
        else:
            detail_msg = "当前环境未启用 WPS 自动转换或本次转换超时，已完整执行其余文档检查。"
        findings.append(_finding(
            "wps_and_layout", "layout_fields", "info",
            "本次未执行自动更新目录与导出 PDF",
            "文档级",
            detail_msg,
            "",
            "交标前请在本地 Word/WPS 中右键更新目录并全选按 F9 更新全部页码。",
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
        return findings, f"图片清晰度未见低清异常（共 {len(ctx.view.images)} 张内嵌图；WPS 刷域未执行，目录与页码待人工核对）"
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
    ("wps_and_layout", "目录页码更新、空白页与图片清晰度", "layout_fields", _check_wps_and_layout),
    ("draft_diff_and_p0", "初稿差异对比与核心贴图核查", "p0_checklist", _check_draft_diff_and_p0),
]


# ---------------------------------------------------------------------------
# WPS Refresh Helper (Reuses preview.py + wps_export.ps1)
# ---------------------------------------------------------------------------

# Windows WPS Writer COM automation is single-instance; serialize local refreshes.
# Remote Windows lightweight nodes already serialize via wps_refresh_server._com_lock.
_WPS_COM_LOCK = threading.Lock()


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
        remote_wps = os.environ.get("COMPANY_BID_WPS_REMOTE_URL", "").strip()
        try:
            if remote_wps:
                preview._export(src, export_dir, source_hash, work)
            else:
                with _WPS_COM_LOCK:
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
        eff_label = (
            "PDF 版面、目录页码、空白页与图片清晰度"
            if check_id == "wps_and_layout" and ctx.source_format == "pdf"
            else label
        )
        b_cnt = sum(1 for f in findings if f["severity"] == "blocker")
        w_cnt = sum(1 for f in findings if f["severity"] == "warning")
        i_cnt = sum(1 for f in findings if f["severity"] == "info")
        status = "fail" if b_cnt else ("warning" if w_cnt else "pass")
        checks_summary.append({
            "check_id": check_id,
            "label": eff_label,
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
            "source_format": ctx.source_format,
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
        "pdf_metrics": ctx.pdf_metrics,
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
    orig_name = str(row["original_filename"] or "")
    src_key = str(row["source_storage_key"] or "")
    source_format = "pdf" if (orig_name.lower().endswith(".pdf") or src_key.lower().endswith(".pdf")) else "docx"
    ai_review = row.get("ai_review_json") if isinstance(row.get("ai_review_json"), dict) else None
    ai_counts = (ai_review.get("counts") or {}) if ai_review else {}
    ai_billing = (ai_review.get("billing_cny") or {}) if ai_review else {}
    item = {
        "audit_id": row["audit_id"],
        "project_id": row["project_id"],
        "source_run_id": row["source_run_id"],
        "version_no": int(row["version_no"]),
        "uploaded_by": row["uploaded_by"],
        "original_filename": row["original_filename"],
        "source_format": source_format,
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
        "has_ai_review": bool(ai_review),
        "ai_review_risk_level": ai_review.get("risk_level") if ai_review else None,
        "ai_review_finding_count": int(ai_counts.get("total") or 0) if ai_review else None,
        "ai_review_cost_cny": ai_billing.get("actual_cost_cny") if ai_review else None,
        "ai_reviewed_at": ai_review.get("reviewed_at") if ai_review else None,
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }
    if include_report:
        item["report"] = row["report_json"] or {}
        item["ai_review"] = ai_review
    return item


def _store_immutable_bytes(store: LocalStore, relative_key: str, content: bytes) -> None:
    target = store.resolve(relative_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{uuid4().hex[:12]}.tmp")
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
    raw_docx: bytes | None = None,
    raw_bytes: bytes | None = None,
    source_run_id: str | None = None,
    ceiling_wan: Decimal | None = None,
    bid_deadline: date | None = None,
    run_wps: bool = True,
    notes: str = "",
) -> dict:
    """Validate uploaded final DOCX or PDF, run deterministic audit + optional WPS refresh (DOCX), and persist."""
    payload = raw_bytes if raw_bytes is not None else (raw_docx if raw_docx is not None else b"")
    lower_name = (filename or "").strip().lower()
    is_pdf = lower_name.endswith(".pdf") or (not lower_name.endswith(".docx") and b"%PDF-" in payload[:1024])
    source_format = "pdf" if is_pdf else "docx"

    doc: Document | None = None
    pdf_reader: PdfReader | None = None
    precomputed_wps: dict | None = None
    if is_pdf:
        pdf_reader = _load_pdf_with_validation(payload)
        safe_name = Path(filename or "终稿投标文件.pdf").name[:240]
        if not safe_name.lower().endswith(".pdf"):
            safe_name += ".pdf"
    else:
        doc, precomputed_wps = _load_docx_with_rescue(payload, run_wps=run_wps)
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
    pdf_metrics: dict | None = None
    if is_pdf:
        assert pdf_reader is not None
        view, pdf_metrics = _extract_pdf_document_view(payload, pdf_reader)
    else:
        assert doc is not None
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

    # 3) Optional WPS refresh & delivery PDF export (DOCX only; PDF is already finalized)
    if is_pdf:
        assert pdf_metrics is not None
        wps_result = {
            "status": "skipped",
            "error_reason": None,
            "page_count": pdf_metrics["page_count"],
            "toc_entry_count": pdf_metrics["toc_entry_count"],
            "blank_pages": pdf_metrics["blank_pages"],
            "field_errors": pdf_metrics["field_errors"],
        }
    elif precomputed_wps is not None:
        wps_result = precomputed_wps
    else:
        wps_result = _run_wps_refresh(payload) if run_wps else {"status": "skipped", "error_reason": None}

    # 4) Execute pluggable deterministic check suite
    ctx = AuditContext(
        doc=doc,
        view=view,
        raw_bytes=payload,
        filename=safe_name,
        source_format=source_format,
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
        pdf_metrics=pdf_metrics,
    )
    report = evaluate_final_bid(ctx)

    # 5) Persist immutable artifacts & audit row atomically
    audit_id = uuid4().hex
    prefix = f"projects/{project_id}/final-audits/{audit_id}"
    src_key = f"{prefix}/source.pdf" if is_pdf else f"{prefix}/source.docx"
    src_sha = hashlib.sha256(payload).hexdigest()
    _store_immutable_bytes(store, src_key, payload)

    ref_docx_key = ref_docx_sha = None
    ref_docx_bytes_len = None
    ref_pdf_key = ref_pdf_sha = None
    ref_pdf_bytes_len = None
    if not is_pdf and wps_result.get("status") == "refreshed":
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
                safe_name, src_key, src_sha, len(payload),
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
    src_is_pdf = (
        str(row["source_storage_key"] or "").lower().endswith(".pdf")
        or str(row["original_filename"] or "").lower().endswith(".pdf")
    )
    if kind in {"source_file", "source_docx", "source_pdf"}:
        if src_is_pdf:
            key, media, fname = row["source_storage_key"], PDF_MEDIA_TYPE, f"{stem}_v{ver}_原上传稿.pdf"
        else:
            key, media, fname = row["source_storage_key"], DOCX_MEDIA_TYPE, f"{stem}_v{ver}_原上传稿.docx"
    elif kind == "refreshed_docx":
        key, media, fname = row["refreshed_docx_key"], DOCX_MEDIA_TYPE, f"{stem}_v{ver}_目录更新版.docx"
    elif kind == "refreshed_pdf":
        key, media, fname = row["refreshed_pdf_key"], PDF_MEDIA_TYPE, f"{stem}_v{ver}_目录更新版_待核对.pdf"
    else:
        raise FinalBidValidationError("不支持的文件下载类型")
    if not key:
        raise NotFound("该版本尚未生成对应的 WPS 刷域成品文件")
    path = store.resolve(key)
    if not path.is_file():
        raise NotFound("归档文件缺失")
    return path.read_bytes(), media, fname
