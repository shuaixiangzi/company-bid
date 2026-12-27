"""Deterministic P0-P3 checklist parser for published semi-finished issues_docx."""

from __future__ import annotations

from io import BytesIO
import re
import unicodedata

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

_PRIORITY = re.compile(r"(?<![A-Za-z0-9])P([0-3])(?![A-Za-z0-9])", re.I)
_HEADING_LEVEL = re.compile(r"^Heading\s+(\d+)$", re.I)
_LIST_ITEM_RE = re.compile(r"^(P[0-3][-－]?\d+|[0-9]+[.)、]|[•·-])\s*(.+)$")
_SEQ_HEADER_TOKENS = frozenset({"#", "序", "序号", "编号", "条号", "项号", "no", "no."})


def _clean_cell_text(text: str) -> str:
    return "\n".join(line.strip() for line in (text or "").splitlines() if line.strip())


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _unique_row_cells(row) -> list[str]:
    values: list[str] = []
    seen_tc = set()
    for cell in row.cells:
        tc_id = id(cell._tc)
        if tc_id in seen_tc:
            continue
        seen_tc.add(tc_id)
        values.append(_clean_cell_text(cell.text))
    return values


def extract_priority_details(content: bytes) -> dict:
    """Extract structured P0-P3 checklist items, subgroups, notes, and accurate counts."""
    word = Document(BytesIO(content))
    sections = {f"P{i}": {"title": "", "notes": [], "items": []} for i in range(4)}
    intro: list[str] = []
    current: str | None = None
    current_level: int | None = None
    subgroup = ""
    seen_any_section = False
    legacy_degraded = False
    legacy_level: int | None = None
    legacy_priority_hint: str | None = None

    for element in word.element.body:
        if element.tag == qn("w:p"):
            paragraph = Paragraph(element, word._body)
            text = _clean_cell_text(paragraph.text)
            if not text:
                continue
            style_name = paragraph.style.name if paragraph.style is not None else ""
            level_match = _HEADING_LEVEL.match(style_name)
            if level_match or style_name.startswith("Heading"):
                level = int(level_match.group(1)) if level_match else 1
                match = _PRIORITY.search(_nfkc(text))
                if match is not None and len(text) < 80:
                    current = "P" + match[1]
                    current_level = level
                    subgroup = ""
                    seen_any_section = True
                    legacy_degraded = False
                    legacy_level = None
                    legacy_priority_hint = None
                    if not sections[current]["title"]:
                        sections[current]["title"] = text
                elif _nfkc(text).strip().startswith("发稿检查未自动消解项"):
                    legacy_degraded = True
                    legacy_level = level
                    legacy_priority_hint = None
                    current = None
                    current_level = None
                    subgroup = ""
                elif current is not None and current_level is not None and level > current_level:
                    subgroup = text
                elif legacy_degraded and legacy_level is not None and level > legacy_level:
                    subgroup = text
                elif current_level is None or level <= current_level:
                    current = None
                    current_level = None
                    subgroup = ""
                    legacy_degraded = False
                    legacy_level = None
                    legacy_priority_hint = None
                continue
            if legacy_degraded and (marker := re.match(r"^\s*【待办-(P[0-3])[：:]", _nfkc(text))):
                legacy_priority_hint = marker.group(1)
                continue
            if _nfkc(text).strip().startswith("发稿检查未自动消解项") and len(text) < 80:
                legacy_degraded = True
                legacy_level = None
                legacy_priority_hint = None
                current = None
                current_level = None
                subgroup = ""
                continue
            if not seen_any_section:
                if style_name != "Title" and not legacy_degraded:
                    intro.append(text)
                continue
            if current is None:
                continue
            item_match = _LIST_ITEM_RE.match(_nfkc(text))
            if item_match:
                items = sections[current]["items"]
                marker = item_match.group(1).rstrip(".)、-－")
                body_text = text[item_match.start(2):].strip()
                items.append({
                    "id": f"{current}-{len(items) + 1}",
                    "code": marker if marker and marker not in {"•", "·"} else str(len(items) + 1),
                    "title": body_text or text,
                    "subgroup": subgroup,
                    "fields": [],
                })
            else:
                sections[current]["notes"].append(text)
        elif element.tag == qn("w:tbl"):
            table = Table(element, word._body)
            rows = list(table.rows)
            if len(rows) < 2:
                continue
            headers = _unique_row_cells(rows[0])
            col0 = _nfkc(headers[0]).strip().lower() if headers else ""
            has_seq_col = len(headers) >= 2 and (
                col0 in _SEQ_HEADER_TOKENS or col0.startswith(("序号", "编号"))
            )
            if current is not None:
                items = sections[current]["items"]
                for row in rows[1:]:
                    cells = _unique_row_cells(row)
                    if not any(cells):
                        continue
                    if has_seq_col:
                        code = cells[0] or str(len(items) + 1)
                        title = cells[1] if len(cells) > 1 and cells[1] else (cells[0] or f"事项 {len(items) + 1}")
                        start_col = 2
                    else:
                        code = str(len(items) + 1)
                        title = cells[0] or f"事项 {len(items) + 1}"
                        start_col = 1
                    fields = []
                    for idx in range(start_col, len(cells)):
                        val = cells[idx]
                        if not val:
                            continue
                        label = headers[idx] if idx < len(headers) and headers[idx] else f"列 {idx + 1}"
                        fields.append({"label": label, "value": val})
                    items.append({
                        "id": f"{current}-{len(items) + 1}",
                        "code": code,
                        "title": title,
                        "subgroup": subgroup,
                        "fields": fields,
                    })
            elif legacy_degraded:
                header_texts = [_nfkc(header).strip() for header in headers]
                level_idx = next((idx for idx, header in enumerate(header_texts)
                                  if "级别" in header or "优先级" in header), None)
                if level_idx is None or not any(
                    any(term in header for term in ("规则", "章节", "位置", "问题说明", "建议处理"))
                    for header in header_texts
                ):
                    continue
                legacy_seq_col = bool(has_seq_col)
                for row in rows[1:]:
                    cells = _unique_row_cells(row)
                    if not any(cells) or level_idx >= len(cells):
                        continue
                    level_text = _nfkc(cells[level_idx]).strip()
                    priority_match = _PRIORITY.search(level_text)
                    if priority_match is not None:
                        priority = "P" + priority_match[1]
                    elif "高危" in level_text or "废标" in level_text:
                        priority = "P0"
                    elif "软性" in level_text or "提示" in level_text:
                        priority = "P2"
                    else:
                        priority = legacy_priority_hint
                    if priority not in ("P0", "P1", "P2", "P3"):
                        continue
                    items = sections[priority]["items"]
                    if legacy_seq_col:
                        code = cells[0] or str(len(items) + 1)
                        title = cells[1] if len(cells) > 1 and cells[1] else (cells[0] or f"事项 {len(items) + 1}")
                        start_col = 2
                    else:
                        code = str(len(items) + 1)
                        title = cells[0] or f"事项 {len(items) + 1}"
                        start_col = 1
                    fields = []
                    for idx in range(start_col, len(cells)):
                        val = cells[idx]
                        if not val:
                            continue
                        label = header_texts[idx] if idx < len(header_texts) and header_texts[idx] else f"列 {idx + 1}"
                        fields.append({"label": label, "value": val})
                    items.append({
                        "id": f"{priority}-{len(items) + 1}",
                        "code": code,
                        "title": title,
                        "subgroup": subgroup,
                        "fields": fields,
                    })
                    seen_any_section = True

    counts = {key: len(sections[key]["items"]) for key in ("P0", "P1", "P2", "P3")}
    return {"intro": intro, "counts": counts, "sections": sections}


def priority_counts(content: bytes) -> dict:
    """Count actionable rows or list paragraphs from the published checklist."""
    return extract_priority_details(content)["counts"]
