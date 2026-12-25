"""Export standalone bid audit results as Word (.docx) report and Excel (.xlsx) tracker.

Both exporters require zero extra third-party dependencies beyond already-installed
`python-docx` and Python's standard library (`zipfile` OOXML builder).

Key UX focus for real bid remediation:
- Optional fast XML-only scan of the archived source `.docx` (`word/document.xml`, ~50ms
  even on 100MB+ image-heavy bids) verifies every Ctrl+F search keyword verbatim against
  the actual bid text, resolves exact full chapter breadcrumb paths, captures surrounding
  context sentences, and computes true document order (`封面 -> 商务 -> 报价 -> 业绩 -> 技术`).
- Word report opens with a document-order chapter navigation table ("按标书先后顺序 · 逐章改稿导航表")
  so writers can fix issues top-to-bottom in a single linear pass, followed by severity-grouped
  detail cards with prominent 3-part location headers (directory path, page/position/image tag,
  verified Ctrl+F keywords + real context excerpt).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
import zipfile

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

from ..version import get_version_info

DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_CN_TZ = timezone(timedelta(hours=8))
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

_CHECK_CATEGORY_LABELS: dict[str, str] = {
    "ai_body_semantics": "正文内容与条款",
    "proof_performance_suitability": "业绩核验",
    "proof_qual_and_credit": "证照与信誉",
    "proof_personnel_consistency": "人员与社保",
    "pricing_and_arithmetic": "报价与算术",
    "placeholders_and_refs": "占位符与日期",
    "todo_and_highlight": "待办与高亮",
    "todo_and_highlight_clearance": "待办与高亮",
    "wps_and_layout": "目录版面与清晰度",
    "dates_and_deadline": "签章与日期",
    "dates_and_signature_logic": "签章与日期",
    "identity_consistency": "主体与编号",
    "entity_and_tender_consistency": "主体与编号",
    "archive_personnel_and_certs": "档案核验",
    "draft_diff_and_p0": "附件与贴图",
    "draft_delta_and_attachments": "附件与贴图",
}

_LLM_MODULE_LABELS: dict[str, str] = {
    "qual_and_credit": "证照与信誉",
    "qualification_credit": "证照与信誉",
    "qualification_and_credit": "证照与信誉",
    "qual_and_credit_audit": "证照与信誉",
    "personnel": "人员与社保",
    "personnel_consistency": "人员与社保",
    "performance": "业绩与合同",
    "performance_suitability": "业绩与合同",
    "pricing_audit": "匿名报价与清单",
    "body_commercial": "商务与表证",
    "body_technical": "技术方案与评分",
    "body_semantics": "正文内容与条款",
}

_SEVERITY_ORDER = {"blocker": 0, "warning": 1, "info": 2}
_SEVERITY_LABELS = {
    "blocker": "红线阻断",
    "warning": "风险预警",
    "info": "辅助提示",
}
_SEVERITY_GROUP_TITLES = {
    "blocker": "红线阻断 · 必须优先核改",
    "warning": "风险预警 · 建议逐项核对",
    "info": "辅助提示 · 文字校对与版面提醒",
}
_LLM_FAIL_STATUSES = {"failed", "error", "timeout", "transport_error", "response_invalid"}

_META_SNIPPET_RE = re.compile(
    r"(?:未见|未检出|未附|所附材料清单|缺少|缺失|表\s*\d+\s*[^\s]{0,12}(?:所附|未见|缺))"
)
_GENERIC_QUOTES = {
    "技术负责人", "项目经理", "安全负责人", "现场人员", "现场负责人", "技术员", "资料员",
    "有效", "无效", "通过", "不通过", "合格", "不合格", "签字生效", "终身负责", "免费支持",
    "四年制本科", "持证率100%", "无偏离", "完全满足",
}
_IMAGE_RANGE_RE = re.compile(r"第\s*(\d{1,5})(?:\s*[—～~-]\s*(\d{1,5}))?\s*张(?:附图|扫描|图)")
_BARE_PAGE_RE = re.compile(r"(?<!PDF)(?<!PDF )(?<!约)[\s·•，,]*第\s*\d{1,5}\s*(?:[～~-]\s*\d{1,5})?\s*页")
_TABLE_NO_RE = re.compile(r"(?:^|[\s·•（(,/、])表\s*(\d{1,4})(?!\d)")


# ---------------------------------------------------------------------------
# Fast XML-only Source DOCX Locator Index (~50ms even on 100MB+ bids)
# ---------------------------------------------------------------------------

@dataclass
class _DocxBlock:
    order: int
    kind: str  # "p" | "tbl"
    text: str
    compact: str
    chapter_path: str
    chapter_leaf: str
    page_no: int | None
    tbl_no: int | None
    img_start: int | None
    img_end: int | None
    is_heading: bool
    is_toc: bool


def _compact_norm(text: str) -> str:
    return re.sub(r"[\s:：,，.。;；、（）()【】\[\]\"'“”‘’\-—_<>《》·•]+", "", text or "").lower()


def _detect_heading_level(p_el: ET.Element, text: str, style_levels: dict[str, int]) -> int | None:
    if not text or len(text) > 80:
        return None
    pPr = p_el.find(f"{_W_NS}pPr")
    if pPr is not None:
        pStyle = pPr.find(f"{_W_NS}pStyle")
        if pStyle is not None:
            sid = str(pStyle.get(f"{_W_NS}val") or "").strip()
            low = sid.lower()
            if "toc" in low or "目录" in low:
                return None
            if sid in style_levels:
                return style_levels[sid]
            m = re.match(r"^(?:heading|标题)\s*(\d)$", low)
            if m:
                return int(m.group(1))
            if sid.isdigit() and 1 <= int(sid) <= 6:
                return int(sid)
        ol = pPr.find(f"{_W_NS}outlineLvl")
        if ol is not None:
            try:
                val = int(ol.get(f"{_W_NS}val") or "9")
                if 0 <= val <= 5:
                    return val + 1
            except ValueError:
                pass
    return None


def _is_toc_para(p_el: ET.Element, text: str) -> bool:
    pPr = p_el.find(f"{_W_NS}pPr")
    if pPr is not None:
        pStyle = pPr.find(f"{_W_NS}pStyle")
        if pStyle is not None:
            sid = str(pStyle.get(f"{_W_NS}val") or "").lower()
            if "toc" in sid or "目录" in sid:
                return True
    if re.search(r"[\.…·]{4,}\s*\d+\s*$", text):
        return True
    return False


class _DocxFastLocateIndex:
    """Lightweight read-only index of a source DOCX built from `word/document.xml` only."""

    def __init__(self, blocks: list[_DocxBlock], has_pages: bool) -> None:
        self.blocks = blocks
        self.has_pages = has_pages
        self.total_blocks = max(len(blocks), 1)
        self.body_blocks = [b for b in blocks if not b.is_toc]
        self.table_by_no = {b.tbl_no: b for b in blocks if b.tbl_no is not None}

    @classmethod
    def from_docx_path(cls, path: Path | None) -> _DocxFastLocateIndex | None:
        if path is None or not path.is_file() or path.suffix.lower() != ".docx":
            return None
        try:
            with zipfile.ZipFile(path, "r") as zf:
                if "word/document.xml" not in zf.namelist():
                    return None
                style_levels: dict[str, int] = {}
                if "word/styles.xml" in zf.namelist():
                    try:
                        sroot = ET.fromstring(zf.read("word/styles.xml"))
                        for st in sroot.findall(f"{_W_NS}style"):
                            sid = str(st.get(f"{_W_NS}styleId") or "").strip()
                            nm_el = st.find(f"{_W_NS}name")
                            nm = str(nm_el.get(f"{_W_NS}val") or "").strip().lower() if nm_el is not None else ""
                            m = re.match(r"^(?:heading|标题)\s*(\d)$", nm)
                            if sid and m:
                                style_levels[sid] = int(m.group(1))
                    except Exception:
                        pass
                doc_xml = zf.read("word/document.xml")
            root = ET.fromstring(doc_xml)
        except Exception:
            return None

        body = root.find(f"{_W_NS}body")
        if body is None:
            return None

        has_lrpb = b"lastRenderedPageBreak" in doc_xml
        cur_page = 1 if has_lrpb else None
        heading_stack: dict[int, str] = {}
        blocks: list[_DocxBlock] = []
        tbl_idx = 0
        img_idx = 0

        def _cur_breadcrumb() -> tuple[str, str]:
            if not heading_stack:
                return "封面 / 前置页", "封面 / 前置页"
            ordered = [heading_stack[k] for k in sorted(heading_stack)]
            # Keep top major chapter + immediate parent + leaf (at most 3 tiers),
            # trimming overly verbose generic middle headings so the path stays scannable.
            if len(ordered) <= 3:
                chosen = ordered
            else:
                chosen = [ordered[0], ordered[-2], ordered[-1]]
            compact_parts = [p if len(p) <= 28 else (p[:26] + "…") for p in chosen]
            return " › ".join(compact_parts), ordered[-1]

        for child in body:
            tag = child.tag.split("}")[-1]
            if tag == "p":
                if has_lrpb and cur_page is not None:
                    cur_page += len(child.findall(f".//{_W_NS}lastRenderedPageBreak"))
                txt = "".join(t.text or "" for t in child.iter(f"{_W_NS}t"))
                txt_clean = re.sub(r"\s+", " ", txt).strip()
                blips = len(child.findall(f".//{_A_NS}blip"))
                img_s = img_e = None
                if blips:
                    img_s = img_idx + 1
                    img_idx += blips
                    img_e = img_idx

                is_toc = _is_toc_para(child, txt_clean)
                hlvl = None if is_toc else _detect_heading_level(child, txt_clean, style_levels)
                if hlvl is not None:
                    heading_stack[hlvl] = txt_clean
                    for deeper in [k for k in list(heading_stack) if k > hlvl]:
                        del heading_stack[deeper]

                if not txt_clean and blips == 0:
                    continue
                ch_path, ch_leaf = _cur_breadcrumb()
                blocks.append(
                    _DocxBlock(
                        order=len(blocks),
                        kind="p",
                        text=txt_clean,
                        compact=_compact_norm(txt_clean),
                        chapter_path=ch_path,
                        chapter_leaf=ch_leaf,
                        page_no=cur_page,
                        tbl_no=None,
                        img_start=img_s,
                        img_end=img_e,
                        is_heading=(hlvl is not None),
                        is_toc=is_toc,
                    )
                )
            elif tag == "tbl":
                tbl_idx += 1
                if has_lrpb and cur_page is not None:
                    lrpbs_in_tbl = len(child.findall(f".//{_W_NS}lastRenderedPageBreak"))
                else:
                    lrpbs_in_tbl = 0
                tbl_page = cur_page
                blips = len(child.findall(f".//{_A_NS}blip"))
                img_s = img_e = None
                if blips:
                    img_s = img_idx + 1
                    img_idx += blips
                    img_e = img_idx
                # Collect compact unique cell texts in row order
                cell_texts: list[str] = []
                for tr in child.findall(f"{_W_NS}tr"):
                    seen_row: list[str] = []
                    for tc in tr.findall(f"{_W_NS}tc"):
                        ct = re.sub(r"\s+", " ", "".join(t.text or "" for t in tc.iter(f"{_W_NS}t"))).strip()
                        if ct and (not seen_row or seen_row[-1] != ct):
                            seen_row.append(ct)
                    if seen_row:
                        cell_texts.append(" | ".join(seen_row))
                tbl_text = "\n".join(cell_texts)
                ch_path, ch_leaf = _cur_breadcrumb()
                blocks.append(
                    _DocxBlock(
                        order=len(blocks),
                        kind="tbl",
                        text=tbl_text,
                        compact=_compact_norm(tbl_text),
                        chapter_path=ch_path,
                        chapter_leaf=ch_leaf,
                        page_no=tbl_page,
                        tbl_no=tbl_idx,
                        img_start=img_s,
                        img_end=img_e,
                        is_heading=False,
                        is_toc=False,
                    )
                )
                if cur_page is not None and lrpbs_in_tbl:
                    cur_page += lrpbs_in_tbl

        return cls(blocks, has_pages=has_lrpb)

    def position_pct(self, order: int) -> int:
        pct = round((order + 1) * 100 / self.total_blocks)
        return max(1, min(99, pct))

    def find_by_image_order(self, img_no: int) -> _DocxBlock | None:
        for b in self.blocks:
            if b.img_start is not None and b.img_end is not None and b.img_start <= img_no <= b.img_end:
                return b
        return None

    def find_verbatim(
        self,
        phrase: str,
        *,
        chapter_hint: str = "",
        prefer_table_card: bool = False,
    ) -> tuple[_DocxBlock, str, str] | None:
        """Find a verbatim phrase inside body blocks; return (block, exact_term, context_snippet)."""
        q = _clean_text(phrase)
        if len(q) < 2:
            return None
        q_comp = _compact_norm(q)
        if len(q_comp) < 2:
            return None
        hint_comp = _compact_norm(chapter_hint)

        matches: list[tuple[int, _DocxBlock, str]] = []
        for b in self.body_blocks:
            exact_term = ""
            if q in b.text:
                exact_term = q
            elif len(q_comp) >= 4 and q_comp in b.compact:
                # Recover verbatim slice from b.text using flexible punctuation regex
                exact_term = _recover_verbatim_substring(b.text, q) or ""
            if not exact_term:
                continue
            score = 0
            if hint_comp and hint_comp in _compact_norm(b.chapter_path):
                score += 40
            if not b.is_heading:
                score += 10
            if prefer_table_card and b.kind == "tbl" and b.img_start is not None:
                score += 35
            if prefer_table_card and b.kind == "tbl" and len(b.text) < 200:
                score += 20
            matches.append((score, b, exact_term))

        if not matches:
            return None
        matches.sort(key=lambda item: (-item[0], item[1].order))
        _, best_blk, exact_term = matches[0]
        ctx = _slice_context(best_blk.text, exact_term)
        return best_blk, exact_term, ctx


def _recover_verbatim_substring(haystack: str, needle: str) -> str:
    """Recover exact verbatim substring from haystack when punctuation/brackets/spaces differ slightly."""
    stripped = re.sub(r"[\s,，:：;；、。\-—~～()（）\[\]【】\"'“”‘’]+", "", needle)
    tokens = [re.escape(ch) for ch in stripped]
    if not tokens or len(tokens) > 36:
        return ""
    pattern = r"[\s,，:：;；、。\-—~～()（）\[\]【】\"'“”‘’]*".join(tokens)
    m = re.search(pattern, haystack)
    if m:
        hit = m.group(0).strip()
        if 2 <= len(hit) <= 40:
            return hit
    return ""


def _slice_context(text: str, term: str, radius: int = 44) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    pos = flat.find(term)
    if pos < 0:
        return flat[:110] + ("…" if len(flat) > 110 else "")
    start = max(0, pos - radius)
    end = min(len(flat), pos + len(term) + radius)
    out = flat[start:end].strip()
    if start > 0:
        out = "…" + out
    if end < len(flat):
        out = out + "…"
    return out


# ---------------------------------------------------------------------------
# Shared Text / Locator / Candidate Anchor Helpers
# ---------------------------------------------------------------------------

def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def _safe_filename_stem(raw: str, max_len: int = 48) -> str:
    cleaned = _clean_text(raw)
    cleaned = re.sub(r"\.(docx|pdf|doc)$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", cleaned).strip(" ._")
    if not cleaned:
        return "成品标书"
    return cleaned[:max_len].rstrip(" ._") or "成品标书"


def build_export_filename(case_detail: dict[str, Any], fmt: str) -> str:
    case_info = case_detail.get("case") or {}
    audit = case_detail.get("active_audit") or {}
    raw_title = str(case_info.get("title") or audit.get("original_filename") or "成品标书")
    stem = _safe_filename_stem(raw_title)
    vno = audit.get("version_no")
    v_part = f"_v{vno}" if vno else ""
    if fmt == "xlsx":
        return f"{stem}{v_part}_审标整改清单.xlsx"
    return f"{stem}{v_part}_审标报告.docx"


def _format_dt(raw: Any) -> str:
    s = _clean_text(raw)
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(_CN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return s[:19].replace("T", " ")


def _format_ceiling(wan: Any, yuan: Any = None) -> str:
    if yuan is not None:
        try:
            y = float(yuan)
            if y > 0:
                return f"{y / 10000:,.4f}".rstrip("0").rstrip(".") + f" 万元（{y:,.2f} 元）"
        except Exception:
            pass
    if wan is not None:
        try:
            w = float(wan)
            if w > 0:
                return f"{w:,.4f}".rstrip("0").rstrip(".") + " 万元"
        except Exception:
            pass
    return "未识别 / 未填写"


def _parse_finding_title(f: dict[str, Any]) -> tuple[str, str]:
    raw = _clean_text(f.get("title"))
    m = re.match(r"^【([^】]{2,14})】\s*(.+)$", raw)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    check_id = str(f.get("check_id") or "")
    return _CHECK_CATEGORY_LABELS.get(check_id, _clean_text(f.get("category")) or "综合检查"), raw


def _finding_citations_text(f: dict[str, Any]) -> str:
    cites = f.get("tender_citations")
    if not isinstance(cites, list) or not cites:
        return ""
    parts: list[str] = []
    for c in cites:
        if not isinstance(c, dict):
            continue
        sid = _clean_text(c.get("source_id"))
        qt = _clean_text(c.get("quote"))
        if sid or qt:
            parts.append(f"{sid}「{qt}」" if qt else sid)
    return "；".join(parts)


def _finding_detail_body(f: dict[str, Any]) -> str:
    detail = str(f.get("detail") or "")
    cites = f.get("tender_citations")
    if isinstance(cites, list) and cites:
        items = [f"{c.get('source_id', '')}「{c.get('quote', '')}」" for c in cites if isinstance(c, dict)]
        trimmed_end = detail.rstrip()
        stripped = False
        for suffix in (
            f"\n招标依据：{'；'.join(items)}",
            f"\r\n招标依据：{'；'.join(items)}",
            f"\n{'、'.join(items)}",
            f"\r\n{'、'.join(items)}",
            f"\n{'；'.join(items)}",
            f"\r\n{'；'.join(items)}",
        ):
            if trimmed_end.endswith(suffix):
                detail = trimmed_end[: -len(suffix)]
                stripped = True
                break
        if not stripped:
            idx = trimmed_end.rfind("\n招标依据：")
            if idx > 0:
                detail = trimmed_end[:idx]
    return _clean_text(detail)


def _trim_anchor_phrase(text: str, max_len: int = 22) -> str:
    s = _clean_text(text).strip("\"'“”‘’「」【】 ")
    s = re.sub(r"^(?:表列|原件|简历表|表\d+|序号\d+行?|判定依据|验证标准|服务内容|工程名称)\s*[:：]?\s*", "", s)
    s = s.strip("\"'“”‘’「」 ")
    if len(s) <= max_len:
        return s
    m = re.search(r"[，,。；;：:、]", s[7:max_len + 4])
    if m:
        return s[: 7 + m.start()].strip()
    return s[:max_len].strip()


def _generate_candidate_anchors(f: dict[str, Any], detail_body: str, title: str) -> list[str]:
    """Build ordered list of concrete Ctrl+F candidate phrases from snippet, detail, location, title."""
    cands: list[str] = []

    def add(raw: str) -> None:
        t = _trim_anchor_phrase(raw)
        if len(t) < 2 or t in _GENERIC_QUOTES:
            return
        if re.fullmatch(r"\d+(?:\.\d+)?[人项个年天月次页处份张套家%％]", t):
            return
        if _META_SNIPPET_RE.search(t):
            return
        if t not in cands:
            cands.append(t)

    # 1. Verbatim snippet segments (if not AI meta-description)
    sn = _clean_text(f.get("snippet"))
    if sn and not _META_SNIPPET_RE.search(sn):
        for seg in re.split(r"\s*[｜|;；]\s*", sn):
            if seg and not seg.strip().startswith("招标要求"):
                add(seg)
                # Also extract high-signal inner clauses (e.g. after comma) for long sentences
                for sub in re.split(r"[，,。]", seg):
                    sub_s = sub.strip()
                    if 6 <= len(sub_s) <= 24:
                        add(sub_s)

    # 2. Quoted verbatim phrases inside detail (skip tender-requirement quotes)
    for m in re.finditer(r"[“「]([^”」]{2,32})[”」]", detail_body):
        q = m.group(1).strip()
        prefix_ctx = detail_body[max(0, m.start() - 10) : m.start()]
        if any(k in prefix_ctx for k in ("招标", "采购文件", "要求")):
            continue
        add(q)

    # 3. Specific numbers / dates / negative thresholds / concrete names in detail
    for m in re.finditer(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", detail_body):
        add(m.group(0))
    for m in re.finditer(r"-\d+\.\d+\s*V", detail_body, flags=re.IGNORECASE):
        add(m.group(0))
    for m in re.finditer(r"(?:填写为|填报为)\s*([^\s，,。；;（(]{2,12})", detail_body):
        add(m.group(1))

    # 4. Person / project names inside location parentheses (e.g. "（韩涛）", "（长庆油田...）")
    raw_loc = _clean_text(f.get("location"))
    for m in re.finditer(r"[（(]([^）)]{2,44})[）)]", raw_loc):
        inner = m.group(1).strip()
        inner_clean = re.sub(r"^(?:项目经理|技术负责人|安全负责人|现场负责人|技术员|资料员)[—\-：:\s]*", "", inner)
        add(inner_clean or inner)
        if len(inner_clean or inner) > 14:
            add((inner_clean or inner)[:14])

    # 5. Concrete Chinese form / heading titles from location (excluding parentheticals already parsed) & section_label
    loc_no_paren = re.sub(r"[（(][^）)]*[）)]", "", raw_loc)
    for src in (loc_no_paren, _clean_text(f.get("section_label"))):
        for seg in re.split(r"[、，,；;›·/]+", src):
            seg_c = _IMAGE_RANGE_RE.sub("", seg)
            seg_c = re.sub(r"^(?:技术方案|其他技术类资料)", "", seg_c).strip()
            seg_c = re.sub(r"第\s*\d+(?:\.\d+)*\s*[节页]$", "", seg_c).strip()
            if 3 <= len(seg_c) <= 24:
                add(seg_c)

    return cands


def _resolve_finding_locator_rich(
    f: dict[str, Any],
    detail_body: str,
    title: str,
    *,
    source_format: str,
    wps_refreshed: bool,
    docx_index: _DocxFastLocateIndex | None,
) -> dict[str, Any]:
    """Produce rich, verifiable navigation info (chapter path, page/position, verified Ctrl+F terms, context)."""
    raw_loc = _clean_text(f.get("location"))
    is_pdf = source_format.lower() == "pdf"
    check_id = str(f.get("check_id") or "")
    is_proof_scan = check_id in {
        "proof_personnel_consistency",
        "proof_performance_suitability",
        "proof_qual_and_credit",
    } or bool(_IMAGE_RANGE_RE.search(raw_loc))

    # Clean hallucinated bare "第X页" on unpaginated WPS DOCX
    docx_unpaginated = (not is_pdf) and (not wps_refreshed) and (
        (docx_index is not None and not docx_index.has_pages)
        or (docx_index is None and not bool(f.get("page_estimated")))
    )
    clean_loc = _BARE_PAGE_RE.sub("", raw_loc).strip(" ·•，,") if docx_unpaginated else raw_loc

    # Extract image range hint if present (e.g., "第197—201张附图")
    m_img = _IMAGE_RANGE_RE.search(raw_loc)
    img_range_label = ""
    img_first_no: int | None = None
    if m_img:
        img_first_no = int(m_img.group(1))
        img_range_label = f"第 {m_img.group(1)}～{m_img.group(2)} 张附图" if m_img.group(2) else f"第 {m_img.group(1)} 张附图"

    # Extract page number honestly (NEVER fabricate exact page on unpaginated WPS DOCX)
    page_no = f.get("page_no")
    page_end = f.get("page_end")
    page_estimated = bool(f.get("page_estimated"))
    if docx_unpaginated and not page_estimated:
        page_no = None
        page_end = None

    page_label = ""
    if isinstance(page_no, int) and page_no > 0:
        if isinstance(page_end, int) and page_end > page_no:
            page_label = f"约第 {page_no}～{page_end} 页" if page_estimated else f"第 {page_no}～{page_end} 页"
        else:
            page_label = f"约第 {page_no} 页" if page_estimated else f"第 {page_no} 页"
    elif is_pdf and raw_loc:
        m_pg = re.search(r"(?:PDF\s*)?第\s*(\d{1,5})(?:\s*[～~-]\s*(\d{1,5}))?\s*页", raw_loc)
        if m_pg:
            p1, p2 = m_pg.group(1), m_pg.group(2)
            page_label = f"第 {p1}～{p2} 页" if (p2 and int(p2) > int(p1)) else f"第 {p1} 页"
    elif not is_pdf and raw_loc:
        m_est = re.search(r"约第\s*(\d{1,5})(?:\s*[～~-]\s*(\d{1,5}))?\s*页", raw_loc)
        if m_est:
            p1, p2 = m_est.group(1), m_est.group(2)
            page_label = f"约第 {p1}～{p2} 页" if (p2 and int(p2) > int(p1)) else f"约第 {p1} 页"

    chapter_hint = _clean_text(f.get("chapter_path") or f.get("chapter_label") or f.get("section_label"))
    candidates = _generate_candidate_anchors(f, detail_body, title)

    verified_terms: list[str] = []
    matched_block: _DocxBlock | None = None
    verified_context = ""
    tbl_label = ""

    if docx_index is not None:
        # 1. If explicit image range exists, resolve exact block where those images sit!
        img_block = docx_index.find_by_image_order(img_first_no) if img_first_no is not None else None

        # 2. Check table number in location/snippet
        m_tbl = _TABLE_NO_RE.search(clean_loc) or _TABLE_NO_RE.search(_clean_text(f.get("snippet")))
        tbl_block = docx_index.table_by_no.get(int(m_tbl.group(1))) if m_tbl else None

        # 3. Verify candidate anchors directly against real word/document.xml!
        prefer_card = check_id == "proof_personnel_consistency"
        img_major_hint = img_block.chapter_path.split(" › ")[0] if img_block is not None else ""
        eff_hint = chapter_hint or img_major_hint

        def _is_overlapping(term: str, existing: list[str]) -> bool:
            tc = _compact_norm(term)
            for ex in existing:
                ec = _compact_norm(ex)
                if tc in ec or ec in tc:
                    return True
            return False

        for cand in candidates:
            hit = docx_index.find_verbatim(cand, chapter_hint=eff_hint, prefer_table_card=prefer_card)
            if hit is not None:
                blk, exact_term, ctx = hit
                # For image-range proofs, never adopt a stray hit from a totally different major chapter
                if img_block is not None and img_major_hint and blk.chapter_path.split(" › ")[0] != img_major_hint:
                    continue
                if not _is_overlapping(exact_term, verified_terms):
                    verified_terms.append(exact_term)
                if matched_block is None:
                    matched_block = blk
                    verified_context = ctx
                if len(verified_terms) >= 2:
                    break

        # For image-based proofs (e.g. performance scans), prefer the image block's exact chapter & doc order
        if img_block is not None:
            matched_block = img_block
            if not verified_terms:
                # Prefer the immediate parent + leaf heading right above the images
                parts = [p.strip() for p in img_block.chapter_path.split(" › ") if p.strip()]
                if len(parts) >= 2:
                    verified_terms.append(parts[-2])
                elif parts:
                    verified_terms.append(parts[-1])
        elif matched_block is None and tbl_block is not None:
            matched_block = tbl_block

        if matched_block is not None:
            if matched_block.tbl_no is not None:
                tbl_label = f"表 {matched_block.tbl_no}"
            if not page_label and docx_index.has_pages and matched_block.page_no is not None:
                page_label = f"约第 {matched_block.page_no} 页"

    # Build final chapter breadcrumb
    chapter_path = _clean_text(f.get("chapter_path"))
    if not chapter_path and matched_block is not None and matched_block.chapter_path != "封面 / 前置页":
        chapter_path = matched_block.chapter_path
    if not chapter_path:
        ch = _clean_text(f.get("chapter_label"))
        sec = _clean_text(f.get("section_label"))
        if ch and sec and sec != ch:
            chapter_path = f"{ch} › {sec}"
        elif ch:
            chapter_path = ch
        elif sec:
            chapter_path = sec
        else:
            chapter_path = clean_loc or "请按查找词定位"

    # Preserve multi-section / detail locator cues from clean_loc if not already in chapter_path
    extra_detail_loc = ""
    if clean_loc:
        c_norm = _compact_norm(chapter_path)
        l_norm = _compact_norm(clean_loc)
        if l_norm and l_norm not in c_norm and not c_norm.endswith(l_norm):
            # Avoid duplicating pure image range already shown separately
            stripped_l = _IMAGE_RANGE_RE.sub("", clean_loc).strip(" ·•，,（）()")
            if stripped_l and _compact_norm(stripped_l) not in c_norm:
                extra_detail_loc = stripped_l

    # Position badge: page_label OR exact document progress percentage + table/image tags
    pos_parts: list[str] = []
    if page_label:
        pos_parts.append(page_label)
    elif matched_block is not None:
        pos_parts.append(f"全文约 {docx_index.position_pct(matched_block.order)}% 处")
    if tbl_label and tbl_label not in chapter_path:
        pos_parts.append(tbl_label)
    if img_range_label:
        pos_parts.append(img_range_label)
    position_badge = " · ".join(pos_parts) if pos_parts else ("按目录与查找词定位" if not is_pdf else "—")

    # Final search terms (verified first; fallback to best clean candidate so NEVER blank!)
    final_terms = list(verified_terms)
    verified_flag = bool(verified_terms)
    if not final_terms:
        for cand in candidates[:2]:
            if cand not in final_terms:
                final_terms.append(cand)
    if not final_terms:
        leaf = chapter_path.split(" › ")[-1].strip()
        if leaf and leaf != "请按查找词定位":
            final_terms.append(leaf[:20])

    # Actionable human locate tip
    if is_proof_scan:
        if final_terms and img_range_label:
            locate_tip = f"扫描附件问题：在 Word 中按 Ctrl+F 搜「{final_terms[0]}」定位到对应章节，再核对下方 {img_range_label}。"
        elif final_terms:
            locate_tip = f"扫描附件问题：在 Word 中按 Ctrl+F 搜「{final_terms[0]}」定位到对应人员/业绩区，再核对下方扫描附图。"
        else:
            locate_tip = f"扫描附件问题：按章节路径翻到对应位置核对扫描原件。"
    elif is_pdf and page_label:
        locate_tip = f"打开 PDF 直接跳转至 {page_label}" + (f"，或按 Ctrl+F 搜「{final_terms[0]}」。" if final_terms else "。")
    elif verified_flag:
        locate_tip = "以上查找词已在原标书文档中核实存在，在 Word/WPS 按 Ctrl+F 粘贴即可 1 秒直达。"
    else:
        locate_tip = "在 Word/WPS 按 Ctrl+F 搜索上方关键词或按目录导航展开对应章节。"

    # Compute deterministic document reading order
    if matched_block is not None:
        doc_order = matched_block.order
    elif isinstance(f.get("doc_order"), int):
        doc_order = int(f["doc_order"]) * 100
    else:
        # Rough order by Chinese major chapter prefix ("一、" < "二、" < "三、"...)
        cn_map = {"封": 0, "一": 10000, "二": 20000, "三": 30000, "四": 40000, "五": 50000, "六": 60000}
        first_ch = chapter_path[:1]
        doc_order = cn_map.get(first_ch, 90000)

    # Combined concise display string
    combined = chapter_path
    if position_badge and position_badge != "—":
        combined = f"{chapter_path}（{position_badge}）"

    return {
        "chapter": chapter_path.split(" › ")[0].strip() if " › " in chapter_path else chapter_path,
        "section": " › ".join(chapter_path.split(" › ")[1:]).strip() if " › " in chapter_path else (extra_detail_loc or ""),
        "chapter_path": chapter_path,
        "extra_detail_loc": extra_detail_loc,
        "page": page_label or position_badge,
        "position_badge": position_badge,
        "combined": combined,
        "search_terms": final_terms[:2],
        "search_terms_verified": verified_flag,
        "locate_keyword": " / ".join(final_terms[:2]) if final_terms else "",
        "locate_tip": locate_tip,
        "context_excerpt": verified_context,
        "doc_order": doc_order,
    }


def _collect_unverified_items(audit: dict[str, Any]) -> tuple[list[dict[str, str]], set[str]]:
    """Mirror frontend unverified/boundary scope items so export never overstates coverage."""
    items: list[dict[str, str]] = []
    covered_checks: set[str] = set()
    rep = audit.get("report") or {}
    proof = audit.get("proof_audit") or {}

    def push(label: str, state: str, reason: str) -> None:
        r = _clean_text(reason)
        if not r:
            return
        if any(it["reason"] == r for it in items):
            return
        items.append({"label": label, "state": state, "reason": r})

    wps_status = str(audit.get("wps_status") or (rep.get("wps") or {}).get("status") or "").lower()
    wps_reason = _clean_text(audit.get("wps_error_reason") or (rep.get("wps") or {}).get("error_reason"))
    src_fmt = str(audit.get("source_format") or (rep.get("context") or {}).get("source_format") or "docx").lower()
    if src_fmt != "pdf":
        if wps_status == "skipped":
            push("WPS 目录与页码", "已跳过", wps_reason or "本次未运行 WPS 刷目录，目录页码一致性未自动核实。")
            covered_checks.add("wps_and_layout")
        elif wps_status == "failed":
            push("WPS 目录与页码", "失败", f"{wps_reason or 'WPS 刷域失败'}；目录页码未自动核实。")
            covered_checks.add("wps_and_layout")
        elif wps_status == "unavailable":
            push("WPS 目录与页码", "缺条件", f"{wps_reason or 'WPS 暂不可用'}；目录页码未自动核实。")
            covered_checks.add("wps_and_layout")

    ocr = proof.get("ocr") if isinstance(proof, dict) else None
    if isinstance(ocr, dict):
        st = str(ocr.get("status") or "").lower()
        msg = _clean_text(ocr.get("message")).rstrip("。")
        failed_cnt = int(ocr.get("failed_count") or 0)
        failed_locs = "、".join(_clean_text(x) for x in (ocr.get("failed_locations") or []) if _clean_text(x))
        if ocr.get("unreachable") or st in {"offline", "unreachable"}:
            push("扫描证明识图", "离线", f"{msg or '识图服务离线或不可达'}；扫描证明未完成自动核验。")
            covered_checks.update({"proof_qual_and_credit", "proof_personnel_consistency", "proof_performance_suitability"})
        elif ocr.get("enabled") is False or st in {"skipped", "disabled"}:
            push("扫描证明识图", "已跳过", f"{msg or '本次未启用扫描证明识图'}；扫描件需人工对照原件。")
            covered_checks.update({"proof_qual_and_credit", "proof_personnel_consistency", "proof_performance_suitability"})
        elif st in {"failed", "error"} or failed_cnt > 0:
            extra = f"（{failed_cnt} 张失败{f'：{failed_locs}' if failed_locs else ''}）" if failed_cnt else ""
            push("扫描证明识图", "部分失败", f"{msg or '扫描证明识图存在失败'}{extra}；未识别部分需人工核对原件。")
            covered_checks.update({"proof_qual_and_credit", "proof_personnel_consistency", "proof_performance_suitability"})
        if int(ocr.get("skipped_technical_diagrams") or 0) > 0:
            push(
                "技术示意图识图",
                "已跳过",
                f"已跳过 {int(ocr['skipped_technical_diagrams'])} 张技术示意图（不参与证明核验）；如涉证明内容请人工核对原件。",
            )

    lm = proof.get("llm_audit") if isinstance(proof, dict) else None
    if isinstance(lm, dict):
        lm_status = str(lm.get("status") or "").lower()
        if lm_status in {"offline", "unreachable"}:
            push("智能深度核验", "离线", "智能深度核验服务离线或不可达，正文条款与跨章节核验未执行。")
            covered_checks.add("ai_body_semantics")
        elif not lm.get("enabled", True):
            push("智能深度核验", "已跳过", "本次未启用智能深度核验。")
            covered_checks.add("ai_body_semantics")
        else:
            mods = lm.get("modules") or {}
            if isinstance(mods, dict):
                for mkey, mod in mods.items():
                    if not isinstance(mod, dict):
                        continue
                    mst = str(mod.get("status") or "").lower()
                    if mst in _LLM_FAIL_STATUSES or mst == "partial":
                        mlabel = _LLM_MODULE_LABELS.get(mkey, mkey)
                        merr = _clean_text(mod.get("error") or mod.get("error_code"))
                        push(
                            f"{mlabel}核验",
                            "部分未完成" if mst == "partial" else "未完成",
                            f"模块「{mlabel}」执行未完成{f'（{merr}）' if merr else ''}；未覆盖内容请人工对照招标原件核对。",
                        )
                body_mod = mods.get("body_semantics")
                if isinstance(body_mod, dict) and body_mod.get("main_sources_truncated") is True:
                    push("招标原文抽样范围", "待核对", "招标原文较长已按预算抽样，未覆盖章节请人工对照原件核对。")
            for notice in lm.get("truncation_notices") or []:
                txt = _clean_text(notice)
                if txt:
                    push("超长折叠边界", "待核对", txt)

    for entry in rep.get("unverified_items") or []:
        txt = _clean_text(entry)
        if not txt:
            continue
        if "目录页码" in txt and any(it["label"] == "WPS 目录与页码" for it in items):
            continue
        push("目录页码与域更新" if "目录页码" in txt else "核验边界说明", "待核对", txt)

    return items, covered_checks


def _extract_normalized_context(
    case_detail: dict[str, Any],
    *,
    source_path: Path | None = None,
) -> dict[str, Any]:
    case_info = case_detail.get("case") or {}
    audit = case_detail.get("active_audit") or {}
    report = audit.get("report") or {}
    proof = audit.get("proof_audit") or {}
    criteria = case_info.get("tender_criteria") or {}

    source_format = str(audit.get("source_format") or (report.get("context") or {}).get("source_format") or "docx").lower()
    wps_refreshed = str(audit.get("wps_status") or "").lower() == "refreshed"
    docx_index = _DocxFastLocateIndex.from_docx_path(source_path) if source_format == "docx" else None

    raw_findings = list(report.get("findings") or [])
    raw_findings.sort(
        key=lambda f: (
            _SEVERITY_ORDER.get(str(f.get("severity") or "info"), 9),
            str(f.get("check_id") or ""),
        )
    )

    findings: list[dict[str, Any]] = []
    for idx, f in enumerate(raw_findings, 1):
        sev = str(f.get("severity") or "info")
        if sev not in _SEVERITY_LABELS:
            sev = "info"
        tag, title = _parse_finding_title(f)
        detail_body = _finding_detail_body(f)
        loc = _resolve_finding_locator_rich(
            f,
            detail_body,
            title,
            source_format=source_format,
            wps_refreshed=wps_refreshed,
            docx_index=docx_index,
        )
        findings.append(
            {
                "index": idx,
                "severity": sev,
                "severity_label": _SEVERITY_LABELS[sev],
                "category": tag,
                "title": title,
                "chapter": loc["chapter"],
                "section": loc["section"],
                "chapter_path": loc["chapter_path"],
                "extra_detail_loc": loc["extra_detail_loc"],
                "page": loc["page"],
                "position_badge": loc["position_badge"],
                "location_combined": loc["combined"],
                "search_terms": loc["search_terms"],
                "search_terms_verified": loc["search_terms_verified"],
                "locate_keyword": loc["locate_keyword"],
                "locate_tip": loc["locate_tip"],
                "context_excerpt": loc["context_excerpt"],
                "doc_order": loc["doc_order"],
                "detail": detail_body,
                "suggestion": _clean_text(f.get("suggestion")),
                "snippet": _clean_text(f.get("snippet")),
                "citations": _finding_citations_text(f),
                "tender_ref_unverified": bool(f.get("tender_reference_unverified")),
            }
        )

    findings_in_doc_order = sorted(findings, key=lambda item: (item["doc_order"], item["index"]))

    unverified_items, unverified_check_ids = _collect_unverified_items(audit)
    checks = list(report.get("checks") or [])
    passed_checks = [
        c
        for c in checks
        if str(c.get("status") or "") == "pass" and str(c.get("check_id") or "") not in unverified_check_ids
    ]

    vinfo = get_version_info()
    now_str = datetime.now(_CN_TZ).strftime("%Y-%m-%d %H:%M")

    tender_name = _clean_text(case_info.get("tender_filename"))
    tender_cnt = int(case_info.get("tender_file_count") or (1 if tender_name else 0))
    if tender_name and tender_cnt > 1:
        tender_display = f"{tender_name} 等 {tender_cnt} 份"
    elif tender_name:
        tender_display = tender_name
    else:
        tender_display = "未上传招标文件（独立审标）"

    ocr = proof.get("ocr") or {}
    perf_block = proof.get("performance") or {}
    perf_items = list(perf_block.get("items") or [])
    qual_items = list(proof.get("qualifications") or [])
    credit_items = list(proof.get("credit_screenshots") or [])
    person_items = list(proof.get("personnel") or [])

    blocker_cnt = sum(1 for f in findings if f["severity"] == "blocker")
    warning_cnt = sum(1 for f in findings if f["severity"] == "warning")
    info_cnt = sum(1 for f in findings if f["severity"] == "info")

    if blocker_cnt > 0:
        headline = f"检出 {blocker_cnt} 项红线阻断、{warning_cnt} 项风险预警，请优先核改后再封标。"
    elif warning_cnt > 0:
        headline = f"未检出红线阻断，检出 {warning_cnt} 项风险预警与 {info_cnt} 项辅助提示，建议逐项核对。"
    elif unverified_items:
        headline = f"未检出红线与预警，另有 {len(unverified_items)} 项未自动核实，请对照原件复核。"
    else:
        headline = "已完成全部核查项，未检出红线阻断或风险预警（仍请人工终核签章与报价）。"

    verified_count = sum(1 for f in findings if f["search_terms_verified"])

    return {
        "title": _clean_text(case_info.get("title") or audit.get("original_filename") or "成品标书审核"),
        "version_no": audit.get("version_no") or 1,
        "original_filename": _clean_text(audit.get("original_filename") or "—"),
        "source_format": source_format.upper(),
        "docx_has_pages": bool(docx_index.has_pages) if docx_index is not None else False,
        "verified_anchor_count": verified_count,
        "page_count": audit.get("page_count"),
        "created_at": _format_dt(audit.get("created_at")),
        "exported_at": now_str,
        "app_version": vinfo.get("display") or "v2026.12.25",
        "app_revision": vinfo.get("revision") or "",
        "owner_username": _clean_text(case_info.get("owner_username") or audit.get("uploaded_by") or "—"),
        "tender_display": tender_display,
        "has_tender": bool(case_info.get("has_tender")),
        "ceiling_display": _format_ceiling(
            audit.get("ceiling_wan") if audit.get("ceiling_wan") is not None else case_info.get("ceiling_wan"),
            audit.get("ceiling_yuan") if audit.get("ceiling_yuan") is not None else case_info.get("ceiling_yuan"),
        ),
        "bid_deadline": _clean_text(audit.get("bid_deadline_date") or case_info.get("bid_deadline_date") or "未识别"),
        "ocr_recognized_count": int(audit.get("ocr_recognized_count") or ocr.get("recognized_count") or 0),
        "blocker_count": blocker_cnt,
        "warning_count": warning_cnt,
        "info_count": info_cnt,
        "total_findings": len(findings),
        "headline": headline,
        "findings": findings,
        "findings_in_doc_order": findings_in_doc_order,
        "perf_items": perf_items,
        "qual_items": qual_items,
        "credit_items": credit_items,
        "person_items": person_items,
        "criteria": criteria,
        "unverified_items": unverified_items,
        "passed_checks": passed_checks,
        "pricing": report.get("pricing") or {},
    }


# ---------------------------------------------------------------------------
# Word (.docx) Executive Audit Report Exporter
# ---------------------------------------------------------------------------

def _set_cell_shading(cell, fill_hex: str) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcPr.append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>'))


def _set_cell_margins(cell, *, top: int = 80, bottom: int = 80, left: int = 110, right: int = 110) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def _set_table_borders(table, color: str = "D9CFC7") -> None:
    tblPr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'<w:top w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:left w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:bottom w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:right w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:insideV w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        "</w:tblBorders>"
    )
    tblPr.append(borders)


def _set_row_cant_split(row) -> None:
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:cantSplit"))


def _set_row_header(row) -> None:
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:tblHeader"))


def _set_run_font(
    run,
    *,
    size_pt: float = 10.5,
    bold: bool = False,
    color: RGBColor | None = None,
    font_name: str = "宋体",
) -> None:
    run.font.name = font_name
    run.font.size = Pt(size_pt)
    run.bold = bold
    if color is not None:
        run.font.color.rgb = color
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:eastAsia"), font_name)
    rFonts.set(qn("w:ascii"), font_name)
    rFonts.set(qn("w:hAnsi"), font_name)


def _set_run_shading(run, fill_hex: str) -> None:
    rPr = run._r.get_or_add_rPr()
    rPr.append(parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="{fill_hex}"/>'))


def _add_page_number_footer(section, app_version: str) -> None:
    footer = section.footer
    p = footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)

    muted = RGBColor(0x78, 0x71, 0x6C)
    r1 = p.add_run(f"标书智能工作台 {app_version} · 成品审标报告    第 ")
    _set_run_font(r1, size_pt=8.5, color=muted)

    fld1 = parse_xml(
        f'<w:fldSimple {nsdecls("w")} w:instr="PAGE">'
        '<w:r><w:rPr><w:rFonts w:ascii="宋体" w:hAnsi="宋体" w:eastAsia="宋体"/>'
        '<w:color w:val="78716C"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr><w:t>1</w:t></w:r>'
        "</w:fldSimple>"
    )
    p._p.append(fld1)

    r2 = p.add_run(" 页 / 共 ")
    _set_run_font(r2, size_pt=8.5, color=muted)

    fld2 = parse_xml(
        f'<w:fldSimple {nsdecls("w")} w:instr="NUMPAGES">'
        '<w:r><w:rPr><w:rFonts w:ascii="宋体" w:hAnsi="宋体" w:eastAsia="宋体"/>'
        '<w:color w:val="78716C"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr><w:t>1</w:t></w:r>'
        "</w:fldSimple>"
    )
    p._p.append(fld2)

    r3 = p.add_run(" 页")
    _set_run_font(r3, size_pt=8.5, color=muted)


def _add_section_heading(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(14)
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.keep_with_next = True
    pPr = p._p.get_or_add_pPr()
    pPr.append(
        parse_xml(
            f'<w:pBdr {nsdecls("w")}>'
            '<w:bottom w:val="single" w:sz="8" w:space="3" w:color="8C4627"/>'
            "</w:pBdr>"
        )
    )
    r = p.add_run(text)
    _set_run_font(r, size_pt=13.5, bold=True, color=RGBColor(0x5C, 0x2B, 0x16), font_name="黑体")


def _add_sub_heading(doc: Document, text: str, *, color: RGBColor | None = None) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    _set_run_font(
        r,
        size_pt=11.5,
        bold=True,
        color=color or RGBColor(0x29, 0x25, 0x24),
        font_name="黑体",
    )


def _add_guide_callout(doc: Document, title: str, body: str) -> None:
    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    tblPr = tbl._tbl.tblPr
    tblPr.append(
        parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="BFDBFE"/>'
            '<w:left w:val="single" w:sz="18" w:space="0" w:color="1D4ED8"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="BFDBFE"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="BFDBFE"/>'
            "</w:tblBorders>"
        )
    )
    row = tbl.rows[0]
    _set_row_cant_split(row)
    cell = row.cells[0]
    cell.width = Cm(17.0)
    _set_cell_shading(cell, "EFF6FF")
    _set_cell_margins(cell, top=75, bottom=75, left=120, right=110)
    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = 1.3
    rt = p.add_run(f"{title}：")
    _set_run_font(rt, size_pt=9.5, bold=True, color=RGBColor(0x1E, 0x3A, 0x8A), font_name="黑体")
    rb = p.add_run(body)
    _set_run_font(rb, size_pt=9.5, color=RGBColor(0x1E, 0x40, 0xAF))


def _add_styled_table(
    doc: Document,
    headers: list[str],
    rows: list[list[str]],
    col_widths_cm: list[float],
    *,
    header_bg: str = "8C4627",
    severity_col: int | None = None,
    keyword_col: int | None = None,
) -> None:
    tbl = doc.add_table(rows=1 + len(rows), cols=len(headers))
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl)

    hdr_row = tbl.rows[0]
    _set_row_header(hdr_row)
    _set_row_cant_split(hdr_row)
    for c_idx, h_text in enumerate(headers):
        cell = hdr_row.cells[c_idx]
        cell.width = Cm(col_widths_cm[c_idx])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        _set_cell_shading(cell, header_bg)
        _set_cell_margins(cell, top=75, bottom=75, left=80, right=80)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.15
        r = p.add_run(h_text)
        _set_run_font(r, size_pt=9.5, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF), font_name="黑体")

    for r_idx, row_vals in enumerate(rows):
        row = tbl.rows[r_idx + 1]
        _set_row_cant_split(row)
        zebra = "FAF7F4" if r_idx % 2 == 1 else "FFFFFF"
        for c_idx, raw_val in enumerate(row_vals):
            cell = row.cells[c_idx]
            cell.width = Cm(col_widths_cm[c_idx])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
            txt = _clean_text(raw_val)
            bg = zebra
            txt_color = RGBColor(0x1F, 0x29, 0x37)
            is_bold = False
            if severity_col is not None and c_idx == severity_col:
                if "红线" in txt or "不满足" in txt or "过期" in txt or "未通过" in txt:
                    bg = "FEE2E2"
                    txt_color = RGBColor(0xB9, 0x1C, 0x1C)
                    is_bold = True
                elif "预警" in txt or "复核" in txt or "存疑" in txt or "失败" in txt or "临期" in txt:
                    bg = "FEF3C7"
                    txt_color = RGBColor(0xB4, 0x53, 0x09)
                    is_bold = True
                elif "符合" in txt or "通过" in txt or "正常" in txt:
                    bg = "ECFDF5"
                    txt_color = RGBColor(0x04, 0x78, 0x57)
                    is_bold = True
                else:
                    bg = "F3F4F6"
                    txt_color = RGBColor(0x4B, 0x55, 0x63)
            elif keyword_col is not None and c_idx == keyword_col and txt and txt != "—":
                bg = "EFF6FF"
                txt_color = RGBColor(0x1D, 0x4E, 0xD8)
                is_bold = True
            _set_cell_shading(cell, bg)
            _set_cell_margins(cell, top=65, bottom=65, left=80, right=80)
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER if c_idx == 0 and len(txt) <= 5 else WD_ALIGN_PARAGRAPH.LEFT
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.2
            r = p.add_run(txt or "—")
            _set_run_font(r, size_pt=9.0, bold=is_bold, color=txt_color)


def _add_finding_card(doc: Document, f: dict[str, Any]) -> None:
    """Render a 3-tier finding card: (1) severity header, (2) prominent locator box, (3) remediation body."""
    sev = f["severity"]
    accent_hex = {"blocker": "B91C1C", "warning": "D97706", "info": "6B7280"}.get(sev, "6B7280")
    head_bg = {"blocker": "FEF2F2", "warning": "FFFBEB", "info": "F9FAFB"}.get(sev, "F9FAFB")
    accent_rgb = {
        "blocker": RGBColor(0xB9, 0x1C, 0x1C),
        "warning": RGBColor(0xB4, 0x53, 0x09),
        "info": RGBColor(0x37, 0x41, 0x51),
    }.get(sev, RGBColor(0x37, 0x41, 0x51))

    tbl = doc.add_table(rows=3, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    tblPr = tbl._tbl.tblPr
    tblPr.append(
        parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="DDD3CA"/>'
            f'<w:left w:val="single" w:sz="18" w:space="0" w:color="{accent_hex}"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="DDD3CA"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="DDD3CA"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E9E1DA"/>'
            "</w:tblBorders>"
        )
    )

    # Row 0: Severity & Title Header
    r0 = tbl.rows[0]
    _set_row_cant_split(r0)
    c0 = r0.cells[0]
    c0.width = Cm(17.0)
    _set_cell_shading(c0, head_bg)
    _set_cell_margins(c0, top=75, bottom=65, left=120, right=110)
    p0 = c0.paragraphs[0]
    p0.paragraph_format.space_before = Pt(0)
    p0.paragraph_format.space_after = Pt(0)
    p0.paragraph_format.line_spacing = 1.25
    run_badge = p0.add_run(f"#{f['index']} 【{f['severity_label']} · {f['category']}】 ")
    _set_run_font(run_badge, size_pt=10.0, bold=True, color=accent_rgb, font_name="黑体")
    run_title = p0.add_run(f["title"])
    _set_run_font(run_title, size_pt=10.5, bold=True, color=RGBColor(0x1C, 0x19, 0x17), font_name="黑体")

    # Row 1: Dedicated Prominent Locator Navigation Strip (light blue/slate box!)
    r1 = tbl.rows[1]
    _set_row_cant_split(r1)
    c1 = r1.cells[0]
    c1.width = Cm(17.0)
    _set_cell_shading(c1, "F4F7FC")
    _set_cell_margins(c1, top=70, bottom=70, left=120, right=110)

    # Line 1: Full Chapter Directory Path + Position/Page/Image Badge
    p_path = c1.paragraphs[0]
    p_path.paragraph_format.space_before = Pt(0)
    p_path.paragraph_format.space_after = Pt(2)
    p_path.paragraph_format.line_spacing = 1.25
    rl1 = p_path.add_run("所在章节：")
    _set_run_font(rl1, size_pt=9.5, bold=True, color=RGBColor(0x1E, 0x3A, 0x8A), font_name="黑体")
    rv1 = p_path.add_run(f["chapter_path"])
    _set_run_font(rv1, size_pt=9.5, bold=True, color=RGBColor(0x11, 0x18, 0x27))
    if f.get("extra_detail_loc"):
        rx = p_path.add_run(f"（涉及：{f['extra_detail_loc']}）")
        _set_run_font(rx, size_pt=9.0, color=RGBColor(0x4B, 0x55, 0x63))
    if f.get("position_badge") and f["position_badge"] != "—":
        rp_sep = p_path.add_run("    ")
        _set_run_font(rp_sep, size_pt=9.0)
        rp = p_path.add_run(f" {f['position_badge']} ")
        _set_run_font(rp, size_pt=9.0, bold=True, color=RGBColor(0x8C, 0x46, 0x27))
        _set_run_shading(rp, "FDEEE6")

    # Line 2: Highlighted Verified Ctrl+F Keywords + Locate Tip
    p_kw = c1.add_paragraph()
    p_kw.paragraph_format.space_before = Pt(1)
    p_kw.paragraph_format.space_after = Pt(0)
    p_kw.paragraph_format.line_spacing = 1.25
    rl2 = p_kw.add_run("Word 查找词 (Ctrl+F)：")
    _set_run_font(rl2, size_pt=9.5, bold=True, color=RGBColor(0x1E, 0x3A, 0x8A), font_name="黑体")
    terms = f.get("search_terms") or []
    if terms:
        for t_idx, term in enumerate(terms):
            if t_idx > 0:
                r_or = p_kw.add_run("  或  ")
                _set_run_font(r_or, size_pt=9.0, color=RGBColor(0x6B, 0x72, 0x80))
            r_term = p_kw.add_run(f" {term} ")
            _set_run_font(r_term, size_pt=9.5, bold=True, color=RGBColor(0x1D, 0x4E, 0xD8))
            _set_run_shading(r_term, "DBEAFE")
        if f.get("search_terms_verified"):
            r_v = p_kw.add_run("  ✓ 已在原标书核实可搜到")
            _set_run_font(r_v, size_pt=8.5, color=RGBColor(0x04, 0x78, 0x57))
    else:
        r_no = p_kw.add_run("请按上方章节路径翻阅对应区域")
        _set_run_font(r_no, size_pt=9.0, color=RGBColor(0x57, 0x53, 0x4E))

    if f.get("locate_tip") and (not f.get("search_terms_verified") or "扫描附件" in f["locate_tip"] or "PDF" in f["locate_tip"]):
        p_tip = c1.add_paragraph()
        p_tip.paragraph_format.space_before = Pt(2)
        p_tip.paragraph_format.space_after = Pt(0)
        p_tip.paragraph_format.line_spacing = 1.2
        r_tip = p_tip.add_run(f"定位指引：{f['locate_tip']}")
        _set_run_font(r_tip, size_pt=8.5, color=RGBColor(0x47, 0x55, 0x69))

    # Line 3 (optional): Real surrounding context excerpt from the source DOCX!
    ctx_txt = f.get("context_excerpt") or (f.get("snippet") if not _META_SNIPPET_RE.search(f.get("snippet") or "") else "")
    if ctx_txt:
        p_ctx = c1.add_paragraph()
        p_ctx.paragraph_format.space_before = Pt(2)
        p_ctx.paragraph_format.space_after = Pt(0)
        p_ctx.paragraph_format.line_spacing = 1.2
        rl_ctx = p_ctx.add_run("原标书上下文：")
        _set_run_font(rl_ctx, size_pt=8.5, bold=True, color=RGBColor(0x57, 0x53, 0x4E))
        rv_ctx = p_ctx.add_run(f"“{ctx_txt[:140]}{'…' if len(ctx_txt) > 140 else ''}”")
        _set_run_font(rv_ctx, size_pt=8.5, color=RGBColor(0x44, 0x40, 0x3C))

    # Row 2: Issue Detail, Suggestion & Tender Citations
    r2 = tbl.rows[2]
    _set_row_cant_split(r2)
    c2 = r2.cells[0]
    c2.width = Cm(17.0)
    _set_cell_shading(c2, "FFFFFF")
    _set_cell_margins(c2, top=75, bottom=75, left=120, right=110)

    first_para_used = False

    def add_kv(label: str, value: str, *, label_color: RGBColor | None = None, val_color: RGBColor | None = None) -> None:
        nonlocal first_para_used
        if not value:
            return
        p = c2.paragraphs[0] if not first_para_used else c2.add_paragraph()
        first_para_used = True
        p.paragraph_format.space_before = Pt(0 if p is c2.paragraphs[0] else 3)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.3
        rl = p.add_run(f"{label}：")
        _set_run_font(rl, size_pt=9.5, bold=True, color=label_color or RGBColor(0x44, 0x40, 0x3C))
        rv = p.add_run(value)
        _set_run_font(rv, size_pt=9.5, color=val_color or RGBColor(0x1F, 0x29, 0x37))

    add_kv("问题说明", f["detail"])
    add_kv(
        "修改建议",
        f["suggestion"],
        label_color=RGBColor(0x8C, 0x46, 0x27),
        val_color=RGBColor(0x7C, 0x2D, 0x12),
    )
    if f["snippet"] and f["snippet"] != ctx_txt and not _META_SNIPPET_RE.search(f["snippet"]):
        add_kv("核验摘录", f["snippet"], val_color=RGBColor(0x57, 0x53, 0x4E))
    if f["citations"]:
        cite_val = f["citations"]
        if f["tender_ref_unverified"]:
            cite_val += "（注：部分引用待核对招标原件）"
        add_kv("招标依据", cite_val, val_color=RGBColor(0x57, 0x53, 0x4E))
    elif f["tender_ref_unverified"]:
        add_kv("依据提示", "部分核验依据待人工对照招标原件复核", val_color=RGBColor(0xB4, 0x53, 0x09))

    if not first_para_used:
        p = c2.paragraphs[0]
        r = p.add_run("请结合标书与招标原件核对。")
        _set_run_font(r, size_pt=9.5, color=RGBColor(0x57, 0x53, 0x4E))

    sp = doc.add_paragraph()
    sp.paragraph_format.space_before = Pt(0)
    sp.paragraph_format.space_after = Pt(4)
    sp.paragraph_format.line_spacing = 0.5


def _verdict_label(v: Any) -> str:
    s = str(v or "")
    return {
        "preliminary_pass": "初筛符合（待核）",
        "likely_unqualified": "疑似不满足",
        "needs_review": "待人工复核",
        "pass": "正常",
        "expired": "已过期",
        "expiring_soon": "临近到期",
        "stale": "截图偏早",
        "abnormal": "存在异常",
        "warning": "待核对",
        "fail": "未通过",
        "unknown": "待人工确认",
    }.get(s, s or "待确认")


def render_standalone_audit_docx(
    case_detail: dict[str, Any],
    *,
    source_path: Path | None = None,
) -> bytes:
    """Render an executive-grade Word (.docx) standalone bid audit report with verified Ctrl+F locators."""
    ctx = _extract_normalized_context(case_detail, source_path=source_path)
    doc = Document()

    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(2.0)
        sec.bottom_margin = Cm(2.0)
        sec.left_margin = Cm(2.0)
        sec.right_margin = Cm(2.0)
        _add_page_number_footer(sec, ctx["app_version"])

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "宋体"
    normal_style.font.size = Pt(10.5)
    normal_style._element.get_or_add_rPr().append(
        parse_xml(f'<w:rFonts {nsdecls("w")} w:eastAsia="宋体" w:ascii="宋体" w:hAnsi="宋体"/>')
    )

    # Title Banner
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(4)
    p_title.paragraph_format.space_after = Pt(4)
    rt = p_title.add_run("成品标书智能审核报告")
    _set_run_font(rt, size_pt=18.0, bold=True, color=RGBColor(0x5C, 0x2B, 0x16), font_name="黑体")

    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.paragraph_format.space_before = Pt(0)
    p_sub.paragraph_format.space_after = Pt(10)
    rs = p_sub.add_run(
        f"项目：{ctx['title']}    |    审标版本：v{ctx['version_no']}    |    导出时间：{ctx['exported_at']}"
    )
    _set_run_font(rs, size_pt=9.5, color=RGBColor(0x57, 0x53, 0x4E))

    # Executive Summary Table
    meta_rows = [
        ["标书原文件", f"{ctx['original_filename']}（{ctx['source_format']}）", "关联招标文件", ctx["tender_display"]],
        ["审标时间", ctx["created_at"] or ctx["exported_at"], "经办账号", ctx["owner_username"]],
        [
            "问题统计",
            f"红线阻断 {ctx['blocker_count']} 项 · 风险预警 {ctx['warning_count']} 项 · 辅助提示 {ctx['info_count']} 项（共 {ctx['total_findings']} 项）",
            "扫描识图与业绩",
            f"已识图 {ctx['ocr_recognized_count']} 张 · 业绩 {len(ctx['perf_items'])} 项",
        ],
        ["最高限价", ctx["ceiling_display"], "开标 / 截止日期", ctx["bid_deadline"]],
    ]
    tbl_meta = doc.add_table(rows=len(meta_rows), cols=4)
    tbl_meta.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl_meta.autofit = False
    _set_table_borders(tbl_meta)
    meta_widths = [2.9, 6.0, 2.9, 5.2]
    for r_i, mrow in enumerate(meta_rows):
        row = tbl_meta.rows[r_i]
        _set_row_cant_split(row)
        for c_i, val in enumerate(mrow):
            cell = row.cells[c_i]
            cell.width = Cm(meta_widths[c_i])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            is_label = c_i in (0, 2)
            _set_cell_shading(cell, "F6ECE5" if is_label else "FFFFFF")
            _set_cell_margins(cell, top=65, bottom=65, left=85, right=85)
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.2
            r = p.add_run(val)
            _set_run_font(
                r,
                size_pt=9.5,
                bold=is_label,
                color=RGBColor(0x5C, 0x2B, 0x16) if is_label else RGBColor(0x1F, 0x29, 0x37),
                font_name="黑体" if is_label else "宋体",
            )

    p_hl = doc.add_paragraph()
    p_hl.paragraph_format.space_before = Pt(8)
    p_hl.paragraph_format.space_after = Pt(6)
    p_hl.paragraph_format.line_spacing = 1.35
    r_hl_lbl = p_hl.add_run("综合结论：")
    _set_run_font(r_hl_lbl, size_pt=10.5, bold=True, color=RGBColor(0x8C, 0x46, 0x27), font_name="黑体")
    r_hl_val = p_hl.add_run(ctx["headline"])
    _set_run_font(r_hl_val, size_pt=10.5, bold=True, color=RGBColor(0x1C, 0x19, 0x17))

    # Practical Remediation Navigation Guide Callout
    if ctx["findings"]:
        if ctx["source_format"] == "PDF":
            guide_txt = (
                "先看下表「1.1 按标书先后顺序 · 逐章改稿导航表」，按页码从前到后依次修改；"
                "如需快速定位正文句子，可在 PDF 阅读器按 Ctrl+F 粘贴蓝色「查找词」。"
            )
        else:
            v_note = (
                f"（其中 {ctx['verified_anchor_count']}/{ctx['total_findings']} 项查找词已与原标书 Word 实时核实确保可搜到）"
                if ctx["verified_anchor_count"] > 0
                else ""
            )
            guide_txt = (
                "建议按「1.1 按标书先后顺序 · 逐章改稿导航表」从封面到结尾顺序修改，免去来回翻页。"
                f"在 Word / WPS 中按 Ctrl+F 复制粘贴蓝色「Word 查找词」即可 1 秒直达对应段落或表格{v_note}；"
                "扫描件/业绩类问题先搜对应人员或业绩名定位到章节，再查看下方扫描附图。"
            )
        _add_guide_callout(doc, "快速定位改稿指引", guide_txt)

    # Section 1: Findings
    _add_section_heading(doc, f"一、待处理问题清单（共 {ctx['total_findings']} 项）")

    if not ctx["findings"]:
        p_none = doc.add_paragraph()
        p_none.paragraph_format.space_before = Pt(4)
        r_none = p_none.add_run("本次审核未检出待处理问题。")
        _set_run_font(r_none, size_pt=10.5, color=RGBColor(0x04, 0x78, 0x57))
    else:
        _add_sub_heading(doc, "1.1 按标书先后顺序 · 逐章改稿导航表（顺着原标书从前到后改，蓝色词直接 Ctrl+F）")
        nav_rows = [
            [
                f"#{f['index']}",
                f["severity_label"],
                f"{f['chapter_path']}" + (f"\n（{f['position_badge']}）" if f["position_badge"] and f["position_badge"] != "—" else ""),
                " / ".join(f["search_terms"]) if f["search_terms"] else "—",
                f["title"],
                "□",
            ]
            for f in ctx["findings_in_doc_order"]
        ]
        _add_styled_table(
            doc,
            ["详述", "级别", "所在章节与位置（从前到后）", "Word 查找词 (Ctrl+F)", "问题摘要", "已改"],
            nav_rows,
            [1.1, 1.7, 5.1, 3.6, 4.4, 1.1],
            severity_col=1,
            keyword_col=3,
        )

        _add_sub_heading(doc, "1.2 分级详细说明与修改建议（编号与上表「详述」列一一对应）")
        for sev in ("blocker", "warning", "info"):
            group = [f for f in ctx["findings"] if f["severity"] == sev]
            if not group:
                continue
            grp_color = {
                "blocker": RGBColor(0xB9, 0x1C, 0x1C),
                "warning": RGBColor(0xB4, 0x53, 0x09),
                "info": RGBColor(0x4B, 0x55, 0x63),
            }[sev]
            _add_sub_heading(doc, f"{_SEVERITY_GROUP_TITLES[sev]}（{len(group)} 项）", color=grp_color)
            for f in group:
                _add_finding_card(doc, f)

    # Section 2: Performance & Proof Details
    has_proof_section = any((ctx["perf_items"], ctx["qual_items"], ctx["credit_items"], ctx["person_items"]))
    if has_proof_section:
        _add_section_heading(doc, "二、业绩与证明材料核验明细")

        if ctx["perf_items"]:
            _add_sub_heading(doc, f"2.1 业绩核验明细（共 {len(ctx['perf_items'])} 项）")
            perf_rows: list[list[str]] = []
            for idx, it in enumerate(ctx["perf_items"], 1):
                amt = it.get("effective_amount_wan")
                amt_str = f"{float(amt):,.2f}" if isinstance(amt, (int, float)) else "—"
                proofs = "、".join(_clean_text(x) for x in (it.get("proof_labels") or [])) or "—"
                missing = "、".join(_clean_text(x) for x in (it.get("missing_proof_labels") or []))
                reasons = [
                    _clean_text(x)
                    for x in [*(it.get("fail_reasons") or []), *(it.get("warn_reasons") or [])]
                    if _clean_text(x)
                ]
                if missing:
                    reasons.insert(0, f"缺证明：{missing}")
                note = "；".join(reasons) or _clean_text(it.get("scope_support")) or "未见明显缺项"
                loc = " / ".join(_clean_text(x) for x in (it.get("locations") or [])[:2]) or "—"
                perf_rows.append(
                    [
                        str(idx),
                        _clean_text(it.get("title") or "未命名业绩"),
                        amt_str,
                        _clean_text(it.get("effective_date") or "—"),
                        proofs,
                        _verdict_label(it.get("verdict")),
                        f"{note}（{loc}）" if loc != "—" else note,
                    ]
                )
            _add_styled_table(
                doc,
                ["序号", "业绩项目名称", "金额(万)", "日期", "已附支撑件", "核验状态", "说明与位置"],
                perf_rows,
                [1.0, 4.0, 1.7, 1.9, 2.4, 2.2, 3.8],
                severity_col=5,
            )

        if ctx["qual_items"]:
            _add_sub_heading(doc, f"2.2 证照与财务审计核验（共 {len(ctx['qual_items'])} 项）")
            q_rows = [
                [
                    str(i),
                    _clean_text(q.get("doc_label") or "证照"),
                    _clean_text(q.get("location") or "—"),
                    _clean_text(q.get("valid_through") or (f"{q['audit_year']}年度" if q.get("audit_year") else "长期/未标注")),
                    _verdict_label(q.get("status")),
                    _clean_text(q.get("note") or q.get("net_assets_summary") or "—"),
                ]
                for i, q in enumerate(ctx["qual_items"], 1)
            ]
            _add_styled_table(
                doc,
                ["序号", "证照 / 报告名称", "位置", "有效期 / 年度", "状态", "核验说明"],
                q_rows,
                [1.0, 3.6, 2.8, 2.4, 2.0, 5.2],
                severity_col=4,
            )

        if ctx["credit_items"]:
            _add_sub_heading(doc, f"2.3 信誉查询截图核验（共 {len(ctx['credit_items'])} 项）")
            c_rows = [
                [
                    str(i),
                    _clean_text(c.get("site") or "信誉平台"),
                    _clean_text(c.get("location") or "—"),
                    _clean_text(c.get("query_date") or "未识别"),
                    _verdict_label(c.get("status")),
                    _clean_text(c.get("note") or "—"),
                ]
                for i, c in enumerate(ctx["credit_items"], 1)
            ]
            _add_styled_table(
                doc,
                ["序号", "查询平台", "位置", "查询日期", "状态", "核验说明"],
                c_rows,
                [1.0, 3.8, 2.8, 2.3, 2.0, 5.1],
                severity_col=4,
            )

        if ctx["person_items"]:
            _add_sub_heading(doc, f"2.4 人员与社保核验（共 {len(ctx['person_items'])} 项）")
            p_rows = [
                [
                    str(i),
                    _clean_text(p.get("role") or "—"),
                    _clean_text(p.get("name") or "—"),
                    f"证书 {int(p.get('matched_cert_count') or 0)} 项 · 社保 {int(p.get('matched_ss_count') or 0)} 份"
                    + (f"（{'、'.join(p.get('ss_months') or [])}）" if p.get("ss_months") else ""),
                    _verdict_label(p.get("status")),
                    "；".join(_clean_text(n) for n in (p.get("notes") or []) if _clean_text(n)) or "—",
                ]
                for i, p in enumerate(ctx["person_items"], 1)
            ]
            _add_styled_table(
                doc,
                ["序号", "岗位", "姓名", "证书与社保覆盖", "状态", "核验说明"],
                p_rows,
                [1.0, 2.4, 2.0, 4.2, 2.0, 5.4],
                severity_col=4,
            )

    # Section 3: Tender Criteria Overview
    criteria = ctx["criteria"]
    if ctx["has_tender"] and isinstance(criteria, dict) and criteria:
        _add_section_heading(doc, "三、招标对照硬条件摘要")
        crit_rows: list[list[str]] = []
        if criteria.get("project_name"):
            crit_rows.append(["招标项目名称", _clean_text(criteria.get("project_name"))])
        if criteria.get("tender_code"):
            crit_rows.append(["招标编号", _clean_text(criteria.get("tender_code"))])
        crit_rows.append(["最高限价", ctx["ceiling_display"]])
        lot_ceilings = criteria.get("lot_ceilings") or []
        if lot_ceilings:
            lots_str = "；".join(
                f"{_clean_text(x.get('lot'))}：{_format_ceiling(x.get('ceiling_wan'), x.get('ceiling_yuan'))}"
                for x in lot_ceilings
                if isinstance(x, dict)
            )
            if lots_str:
                crit_rows.append(["多标段限价", lots_str])
        crit_rows.append(["开标 / 截止日期", ctx["bid_deadline"]])

        perf_req = criteria.get("performance_requirements") or {}
        if isinstance(perf_req, dict) and perf_req.get("has_requirement"):
            pr_parts = []
            if perf_req.get("since_date") or perf_req.get("since_expr"):
                pr_parts.append(f"时间：{perf_req.get('since_date') or perf_req.get('since_expr')}")
            if perf_req.get("min_count"):
                pr_parts.append(f"数量：不少于 {perf_req['min_count']} 项")
            if perf_req.get("min_amount_wan"):
                pr_parts.append(f"单项金额：≥ {perf_req['min_amount_wan']} 万元")
            if perf_req.get("required_proof_labels"):
                pr_parts.append(f"要求证明：{'、'.join(perf_req['required_proof_labels'])}")
            if perf_req.get("scope_summary"):
                pr_parts.append(f"范围：{_clean_text(perf_req['scope_summary'])}")
            crit_rows.append(["业绩门槛", "；".join(pr_parts) or "有业绩要求（详见招标原文）"])

        qual_req = criteria.get("qualification_requirements") or {}
        if isinstance(qual_req, dict) and (qual_req.get("keywords") or qual_req.get("excerpts")):
            q_txt = "、".join(_clean_text(x) for x in (qual_req.get("keywords") or [])) or "；".join(
                _clean_text(x) for x in (qual_req.get("excerpts") or [])[:3]
            )
            crit_rows.append(["资质要求", q_txt])

        pers_req = criteria.get("personnel_requirements") or {}
        if isinstance(pers_req, dict) and (pers_req.get("required_roles") or pers_req.get("social_security_months")):
            p_parts = []
            if pers_req.get("required_roles"):
                p_parts.append(f"岗位：{'、'.join(pers_req['required_roles'])}")
            if pers_req.get("social_security_months"):
                p_parts.append(f"社保：{pers_req['social_security_months']} 个月")
            if pers_req.get("cert_keywords"):
                p_parts.append(f"证书关键词：{'、'.join(pers_req['cert_keywords'])}")
            crit_rows.append(["人员与社保要求", "；".join(p_parts)])

        cred_req = criteria.get("credit_requirements") or {}
        if isinstance(cred_req, dict) and cred_req.get("required_sites"):
            crit_rows.append(["信誉查询平台", "、".join(_clean_text(x) for x in cred_req["required_sites"])])

        disq = [d for d in (criteria.get("disqualification_excerpts") or []) if _clean_text(d)]
        if disq:
            crit_rows.append(["废标红线摘录", "\n".join(f"{i}. {_clean_text(d)}" for i, d in enumerate(disq[:10], 1))])

        if crit_rows:
            _add_styled_table(doc, ["对照项", "招标要求摘要"], crit_rows, [3.6, 13.4])

    # Section 4: Scope, Unverified Notices & Passed Checks
    sec_no = "四" if (ctx["has_tender"] and criteria) else ("三" if has_proof_section else "二")
    _add_section_heading(doc, f"{sec_no}、核查范围与边界说明")

    if ctx["unverified_items"]:
        _add_sub_heading(doc, f"未自动核实 / 核查边界（{len(ctx['unverified_items'])} 项，需人工对照原件）")
        u_rows = [[str(i), u["label"], u["state"], u["reason"]] for i, u in enumerate(ctx["unverified_items"], 1)]
        _add_styled_table(doc, ["序号", "核查项", "状态", "边界说明"], u_rows, [1.1, 3.6, 2.1, 10.2], severity_col=2)

    if ctx["passed_checks"]:
        _add_sub_heading(doc, f"已核对未见异常（{len(ctx['passed_checks'])} 项）")
        ok_rows = [
            [str(i), _clean_text(c.get("label") or c.get("check_id")), _clean_text(c.get("summary") or "未见异常")]
            for i, c in enumerate(ctx["passed_checks"], 1)
        ]
        _add_styled_table(doc, ["序号", "已核对项目", "核查说明"], ok_rows, [1.1, 4.4, 11.5])

    p_disc = doc.add_paragraph()
    p_disc.paragraph_format.space_before = Pt(12)
    p_disc.paragraph_format.space_after = Pt(0)
    p_disc.paragraph_format.line_spacing = 1.3
    r_disc = p_disc.add_run(
        "免责声明：本报告由标书智能工作台自动生成，仅作交标前红线排雷与人工复核辅助；"
        "最终投标报价、签章、资格与业绩有效性，请经办人对照投标原件与招标文件线下核定。"
    )
    _set_run_font(r_disc, size_pt=8.5, color=RGBColor(0x78, 0x71, 0x6C))

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Excel (.xlsx) Multi-Sheet Action Tracker Exporter (Pure Stdlib OOXML)
# ---------------------------------------------------------------------------

def _col_letter(idx_1based: int) -> str:
    out = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _xlsx_sheet_xml(
    rows: list[list[Any]],
    col_widths: list[float],
    *,
    title_banner: str = "",
    header_rows: set[int] | None = None,
    severity_col: int | None = None,
    freeze_row: int = 0,
    enable_autofilter: bool = False,
    tab_selected: bool = False,
) -> bytes:
    """Render one worksheet XML with frozen panes, autofilter, and severity cell fills."""
    hdr_set = header_rows if header_rows is not None else {1}
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    ]
    sel_val = "1" if tab_selected else "0"
    if freeze_row > 0:
        top_left = f"A{freeze_row + 1}"
        lines.append(
            f'<sheetViews><sheetView tabSelected="{sel_val}" workbookViewId="0">'
            f'<pane ySplit="{freeze_row}" topLeftCell="{top_left}" activePane="bottomLeft" state="frozen"/>'
            "</sheetView></sheetViews>"
        )
    elif tab_selected:
        lines.append('<sheetViews><sheetView tabSelected="1" workbookViewId="0"/></sheetViews>')
    if col_widths:
        lines.append("<cols>")
        for i, w in enumerate(col_widths, 1):
            lines.append(f'<col min="{i}" max="{i}" width="{w:.1f}" customWidth="1"/>')
        lines.append("</cols>")
    lines.append("<sheetData>")

    all_rows: list[tuple[list[Any], int]] = []
    if title_banner:
        all_rows.append(([title_banner], 3))
    for idx_r, row in enumerate(rows, 1):
        if len(row) == 1 and str(row[0]).startswith("【") and str(row[0]).endswith("】"):
            all_rows.append((row, 9))
        elif idx_r in hdr_set:
            all_rows.append((row, 1))
        else:
            all_rows.append((row, 2))

    merges: list[str] = []
    end_col = _col_letter(max(len(col_widths), 1))

    for r_no, (row, base_style) in enumerate(all_rows, 1):
        if base_style in (3, 9) and len(col_widths) > 1:
            merges.append(f"A{r_no}:{end_col}{r_no}")
        ht = 28.0 if base_style == 3 else (24.0 if base_style in (1, 9) else None)
        ht_attr = f' ht="{ht:.1f}" customHeight="1"' if ht is not None else ""
        lines.append(f'<row r="{r_no}"{ht_attr}>')
        for c_no, val in enumerate(row, 1):
            ref = f"{_col_letter(c_no)}{r_no}"
            style_id = base_style
            if base_style == 2 and severity_col is not None and c_no == severity_col:
                sval = str(val or "")
                if "红线" in sval or "不满足" in sval or "过期" in sval or "未通过" in sval:
                    style_id = 5
                elif "预警" in sval or "复核" in sval or "存疑" in sval or "失败" in sval or "临期" in sval:
                    style_id = 6
                elif "符合" in sval or "通过" in sval or "正常" in sval or "无异常" in sval:
                    style_id = 7
                else:
                    style_id = 8
            if isinstance(val, (int, float)) and not isinstance(val, bool) and base_style == 2:
                lines.append(f'<c r="{ref}" s="4"><v>{val}</v></c>')
            else:
                txt = xml_escape(_clean_text(val))
                lines.append(
                    f'<c r="{ref}" t="inlineStr" s="{style_id}"><is><t xml:space="preserve">{txt}</t></is></c>'
                )
        lines.append("</row>")
    lines.append("</sheetData>")

    if enable_autofilter and col_widths and len(all_rows) >= (2 if title_banner else 1):
        hdr_row_no = 2 if title_banner else 1
        lines.append(f'<autoFilter ref="A{hdr_row_no}:{end_col}{len(all_rows)}"/>')
    if merges:
        lines.append(f'<mergeCells count="{len(merges)}">' + "".join(f'<mergeCell ref="{m}"/>' for m in merges) + "</mergeCells>")
    lines.append("</worksheet>")
    return "\n".join(lines).encode("utf-8")


def _build_audit_xlsx_bytes(sheets: list[dict[str, Any]]) -> bytes:
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="8">
    <font><sz val="10"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Microsoft YaHei"/></font>
    <font><sz val="10"/><color rgb="FF1F2937"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="12"/><color rgb="FF3B2418"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="10"/><color rgb="FFB91C1C"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="10"/><color rgb="FFB45309"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="10"/><color rgb="FF047857"/><name val="Microsoft YaHei"/></font>
    <font><sz val="10"/><color rgb="FF4B5563"/><name val="Microsoft YaHei"/></font>
  </fonts>
  <fills count="8">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF8C4627"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF6ECE5"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFECFDF5"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/><bgColor indexed="64"/></patternFill></fill>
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
  <cellXfs count="10">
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
    <xf numFmtId="0" fontId="4" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="top" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="5" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="top" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="6" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="top" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="7" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="top" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="3" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="left" vertical="center" wrapText="1"/>
    </xf>
  </cellXfs>
</styleSheet>""".encode("utf-8")

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    wb_sheets: list[str] = []
    wb_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
    ]
    for idx, sh in enumerate(sheets, 1):
        safe_name = re.sub(r"[\[\]:*?/\\]", "_", str(sh["name"]))[:31] or f"Sheet{idx}"
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        wb_sheets.append(f'<sheet name="{xml_escape(safe_name)}" sheetId="{idx}" r:id="rId{idx}"/>')
        wb_rels.append(
            f'<Relationship Id="rId{idx}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
    content_types.append("</Types>")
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
        zf.writestr("[Content_Types].xml", "\n".join(content_types).encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", "\n".join(wb_rels).encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml)
        for idx, sh in enumerate(sheets, 1):
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                _xlsx_sheet_xml(
                    sh["rows"],
                    sh.get("widths") or [],
                    title_banner=sh.get("title_banner") or "",
                    header_rows=sh.get("header_rows"),
                    severity_col=sh.get("severity_col"),
                    freeze_row=int(sh.get("freeze_row") or 0),
                    enable_autofilter=bool(sh.get("enable_autofilter")),
                    tab_selected=(idx == 1),
                ),
            )
    return buf.getvalue()


def render_standalone_audit_xlsx(
    case_detail: dict[str, Any],
    *,
    source_path: Path | None = None,
) -> bytes:
    """Render a 4-sheet Excel/WPS-ready audit remediation tracker (.xlsx)."""
    ctx = _extract_normalized_context(case_detail, source_path=source_path)

    # Sheet 1: Actionable Findings Tracker (with verified Ctrl+F terms & full chapter path)
    s1_rows: list[list[Any]] = [
        [
            "序号",
            "严重级别",
            "问题分类",
            "完整章节路径",
            "页码 / 位置进度",
            "Word 查找词(Ctrl+F)",
            "问题标题",
            "原标书上下文摘录",
            "问题描述",
            "修改建议",
            "招标依据摘录",
            "定位指引",
            "责任人(待填)",
            "整改状态",
        ]
    ]
    if ctx["findings"]:
        for f in ctx["findings"]:
            cite_txt = f["citations"]
            if f["tender_ref_unverified"]:
                cite_txt = f"{cite_txt}（部分依据待核对招标原件）" if cite_txt else "部分依据待核对招标原件"
            ctx_snip = f["context_excerpt"] or f["snippet"] or "—"
            s1_rows.append(
                [
                    f["index"],
                    f["severity_label"],
                    f["category"],
                    f["chapter_path"],
                    f["position_badge"],
                    f["locate_keyword"] or "—",
                    f["title"],
                    ctx_snip,
                    f["detail"],
                    f["suggestion"],
                    cite_txt or "—",
                    f["locate_tip"],
                    "",
                    "待整改",
                ]
            )
    else:
        s1_rows.append([1, "无异常", "—", "—", "—", "—", "本次审核未检出待处理问题", "—", ctx["headline"], "—", "—", "—", "", "无需整改"])

    # Sheet 2: Performances & Proofs
    s2_rows: list[list[Any]] = []
    s2_header_rows: set[int] = set()

    s2_rows.append(["【一、业绩核验明细】"])
    s2_rows.append(["序号", "业绩项目名称", "业主 / 客户", "金额(万元)", "日期", "已附支撑件", "核验状态", "缺失 / 风险说明", "标书位置"])
    s2_header_rows.add(len(s2_rows))
    if ctx["perf_items"]:
        for i, it in enumerate(ctx["perf_items"], 1):
            amt = it.get("effective_amount_wan")
            proofs = "、".join(_clean_text(x) for x in (it.get("proof_labels") or [])) or "—"
            missing = "、".join(_clean_text(x) for x in (it.get("missing_proof_labels") or []))
            reasons = [_clean_text(x) for x in [*(it.get("fail_reasons") or []), *(it.get("warn_reasons") or [])] if _clean_text(x)]
            if missing:
                reasons.insert(0, f"缺证明：{missing}")
            s2_rows.append(
                [
                    i,
                    _clean_text(it.get("title") or "未命名业绩"),
                    _clean_text(it.get("client") or "—"),
                    round(float(amt), 4) if isinstance(amt, (int, float)) else "—",
                    _clean_text(it.get("effective_date") or "—"),
                    proofs,
                    _verdict_label(it.get("verdict")),
                    "；".join(reasons) or _clean_text(it.get("scope_support")) or "未见明显缺项",
                    " / ".join(_clean_text(x) for x in (it.get("locations") or [])[:2]) or "—",
                ]
            )
    else:
        s2_rows.append(["—", "本次未识别出独立业绩明细", "—", "—", "—", "—", "—", "—", "—"])

    s2_rows.append(["【二、证照、信誉与人员社保核验明细】"])
    s2_rows.append(["类别", "名称 / 姓名", "岗位 / 子类", "有效期 / 查询日", "证书与社保", "标书位置", "核验状态", "核验说明", "备注"])
    s2_header_rows.add(len(s2_rows))
    proof_misc_added = 0
    for q in ctx["qual_items"]:
        proof_misc_added += 1
        s2_rows.append(
            [
                "证照/财报",
                _clean_text(q.get("doc_label") or "证照"),
                _clean_text(q.get("doc_category") or "证照"),
                _clean_text(q.get("valid_through") or (f"{q['audit_year']}年度" if q.get("audit_year") else "长期/未标注")),
                "—",
                _clean_text(q.get("location") or "—"),
                _verdict_label(q.get("status")),
                _clean_text(q.get("note") or q.get("net_assets_summary") or "—"),
                "",
            ]
        )
    for c in ctx["credit_items"]:
        proof_misc_added += 1
        s2_rows.append(
            [
                "信誉截图",
                _clean_text(c.get("site") or "信誉平台"),
                "信用查询",
                _clean_text(c.get("query_date") or "未识别"),
                "—",
                _clean_text(c.get("location") or "—"),
                _verdict_label(c.get("status")),
                _clean_text(c.get("note") or "—"),
                "",
            ]
        )
    for p in ctx["person_items"]:
        proof_misc_added += 1
        ss = f"证书 {int(p.get('matched_cert_count') or 0)} 项 / 社保 {int(p.get('matched_ss_count') or 0)} 份"
        if p.get("ss_months"):
            ss += f"（{'、'.join(p['ss_months'])}）"
        s2_rows.append(
            [
                "人员社保",
                _clean_text(p.get("name") or "—"),
                _clean_text(p.get("role") or "—"),
                "—",
                ss,
                _clean_text(p.get("location") or "—"),
                _verdict_label(p.get("status")),
                "；".join(_clean_text(n) for n in (p.get("notes") or []) if _clean_text(n)) or "—",
                "",
            ]
        )
    if proof_misc_added == 0:
        s2_rows.append(["—", "无证照/信誉/人员明细记录", "—", "—", "—", "—", "—", "—", ""])

    # Sheet 3: Tender Criteria
    criteria = ctx["criteria"] if isinstance(ctx["criteria"], dict) else {}
    s3_rows: list[list[Any]] = [["对照项目", "招标要求摘要"]]
    if ctx["has_tender"] and criteria:
        s3_rows.append(["招标文件", ctx["tender_display"]])
        if criteria.get("project_name"):
            s3_rows.append(["招标项目名称", _clean_text(criteria.get("project_name"))])
        if criteria.get("tender_code"):
            s3_rows.append(["招标编号", _clean_text(criteria.get("tender_code"))])
        s3_rows.append(["最高限价", ctx["ceiling_display"]])
        for lot in criteria.get("lot_ceilings") or []:
            if isinstance(lot, dict):
                s3_rows.append([f"标段限价 - {_clean_text(lot.get('lot'))}", _format_ceiling(lot.get("ceiling_wan"), lot.get("ceiling_yuan"))])
        s3_rows.append(["开标 / 截止日期", ctx["bid_deadline"]])
        perf_req = criteria.get("performance_requirements") or {}
        if isinstance(perf_req, dict) and perf_req.get("has_requirement"):
            pr_parts = []
            if perf_req.get("since_date") or perf_req.get("since_expr"):
                pr_parts.append(f"时间：{perf_req.get('since_date') or perf_req.get('since_expr')}")
            if perf_req.get("min_count"):
                pr_parts.append(f"数量：≥ {perf_req['min_count']} 项")
            if perf_req.get("min_amount_wan"):
                pr_parts.append(f"单项金额：≥ {perf_req['min_amount_wan']} 万元")
            if perf_req.get("required_proof_labels"):
                pr_parts.append(f"要求证明：{'、'.join(perf_req['required_proof_labels'])}")
            if perf_req.get("scope_summary"):
                pr_parts.append(f"范围：{_clean_text(perf_req['scope_summary'])}")
            s3_rows.append(["业绩门槛", "；".join(pr_parts) or "有业绩要求"])
        qual_req = criteria.get("qualification_requirements") or {}
        if isinstance(qual_req, dict) and (qual_req.get("keywords") or qual_req.get("excerpts")):
            s3_rows.append(
                [
                    "资质要求",
                    "、".join(_clean_text(x) for x in (qual_req.get("keywords") or []))
                    or "；".join(_clean_text(x) for x in (qual_req.get("excerpts") or [])[:4]),
                ]
            )
        pers_req = criteria.get("personnel_requirements") or {}
        if isinstance(pers_req, dict) and (pers_req.get("required_roles") or pers_req.get("social_security_months")):
            pp = []
            if pers_req.get("required_roles"):
                pp.append(f"岗位：{'、'.join(pers_req['required_roles'])}")
            if pers_req.get("social_security_months"):
                pp.append(f"社保：{pers_req['social_security_months']} 个月")
            s3_rows.append(["人员与社保要求", "；".join(pp)])
        cred_req = criteria.get("credit_requirements") or {}
        if isinstance(cred_req, dict) and cred_req.get("required_sites"):
            s3_rows.append(["信誉查询平台", "、".join(_clean_text(x) for x in cred_req["required_sites"])])
        for idx, d in enumerate((criteria.get("disqualification_excerpts") or [])[:15], 1):
            if _clean_text(d):
                s3_rows.append([f"废标红线摘录 #{idx}", _clean_text(d)])
    else:
        s3_rows.append(["说明", "本次审核未上传招标文件，仅执行标书自身一致性与红线排查。"])

    # Sheet 4: Summary & Coverage Boundaries
    s4_rows: list[list[Any]] = []
    s4_hdrs: set[int] = set()
    s4_rows.append(["【一、审标基本概览】"])
    s4_rows.append(["项目", "内容", "补充说明"])
    s4_hdrs.add(len(s4_rows))
    s4_rows.extend(
        [
            ["项目 / 审标标题", ctx["title"], f"审标版本 v{ctx['version_no']}"],
            ["原上传标书", ctx["original_filename"], f"格式 {ctx['source_format']}"],
            ["关联招标文件", ctx["tender_display"], f"最高限价：{ctx['ceiling_display']}"],
            ["审标时间 / 导出时间", ctx["created_at"] or ctx["exported_at"], f"导出于 {ctx['exported_at']}（系统 {ctx['app_version']}）"],
            ["问题统计", f"共 {ctx['total_findings']} 项", f"红线阻断 {ctx['blocker_count']} · 风险预警 {ctx['warning_count']} · 辅助提示 {ctx['info_count']}"],
            ["综合结论", ctx["headline"], "最终报价、签章与资格结论需经办人线下核定"],
        ]
    )

    s4_rows.append(["【二、未自动核实项与边界说明】"])
    s4_rows.append(["核查项", "状态", "原因与人工复核提示"])
    s4_hdrs.add(len(s4_rows))
    if ctx["unverified_items"]:
        for u in ctx["unverified_items"]:
            s4_rows.append([u["label"], u["state"], u["reason"]])
    else:
        s4_rows.append(["无未自动核实项", "正常", "本次已按既定流程完成各项自动核查（仍请人工终核原件）。"])

    s4_rows.append(["【三、已核对未见异常项】"])
    s4_rows.append(["核查项", "状态", "核查说明"])
    s4_hdrs.add(len(s4_rows))
    if ctx["passed_checks"]:
        for c in ctx["passed_checks"]:
            s4_rows.append([_clean_text(c.get("label") or c.get("check_id")), "未见异常", _clean_text(c.get("summary") or "未见异常")])
    else:
        s4_rows.append(["—", "—", "无单独归入未见异常的核查项"])

    return _build_audit_xlsx_bytes(
        [
            {
                "name": "1-待处理问题整改表",
                "title_banner": f"《{ctx['title']}》成品审标整改清单（v{ctx['version_no']} · 红线 {ctx['blocker_count']} / 预警 {ctx['warning_count']} / 提示 {ctx['info_count']}）",
                "rows": s1_rows,
                "widths": [7, 13, 16, 32, 18, 24, 30, 34, 40, 34, 28, 30, 14, 12],
                "header_rows": {1},
                "severity_col": 2,
                "freeze_row": 2,
                "enable_autofilter": True,
            },
            {
                "name": "2-业绩与证明明细",
                "title_banner": f"《{ctx['title']}》业绩、证照、信誉与人员社保核验明细（v{ctx['version_no']}）",
                "rows": s2_rows,
                "widths": [12, 34, 24, 16, 15, 22, 16, 36, 26],
                "header_rows": s2_header_rows,
                "severity_col": 7,
                "freeze_row": 0,
            },
            {
                "name": "3-招标对照条件",
                "title_banner": f"《{ctx['title']}》招标硬条件与废标条款摘录（v{ctx['version_no']}）",
                "rows": s3_rows,
                "widths": [24, 88],
                "header_rows": {1},
                "freeze_row": 2,
            },
            {
                "name": "4-审标概览与边界",
                "title_banner": f"《{ctx['title']}》审标概览、未核实边界与已核通过项（v{ctx['version_no']}）",
                "rows": s4_rows,
                "widths": [26, 22, 68],
                "header_rows": s4_hdrs,
                "freeze_row": 0,
            },
        ]
    )
