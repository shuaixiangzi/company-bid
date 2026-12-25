"""AI-assisted Company Writing Habit extraction from uploaded Word (.docx) snippets.

Parses actual OOXML structure (headings, tables, repeating header rows, cell merges,
row heights, embedded image distribution, hyperlinks/PAGEREF fields, TODO highlights)
and runs a single bounded official DeepSeek structured JSON call so bid managers can
upload a 1–5 page Word snippet, review the auto-filled live A4 preview, and save.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Literal

from docx import Document
from docx.oxml.ns import qn
from pydantic import BaseModel, ConfigDict, Field

from .archive_assistant_provider import ArchiveAssistantError, json_call
from .writing_habits import PRECEDENCE_RULE_ZH, compile_visual_config

MAX_HABIT_SNIPPET_BYTES = 200 * 1024 * 1024
_MAX_DIGEST_BLOCKS = 80
_MAX_TABLE_ROWS = 14
_MAX_TABLE_COLS = 10

_HEADING_STYLE_RE = re.compile(r"^(?:Heading|标题)\s*(\d)$", re.IGNORECASE)
_VML_IMAGEDATA_TAG = "{urn:schemas-microsoft-com:vml}imagedata"

_JARGON_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("writing_preflight.required_docx_response_tables", "招标文件自带原表"),
    ("writing_preflight", "招标原件格式要求"),
    ("evidence_card", "跨页重复表头卡片框"),
    ("image_grid", "多列并排粘贴框"),
    ("source_table", "招标原表"),
    ("header_rows", "表头行"),
    ("repeat_header", "跨页重复表头"),
    ("min_row_height_cm", "粘贴格最小行高"),
)

_COMMON_CHAPTER_SCOPES = (
    "人员管理",
    "身份与授权",
    "企业业绩",
    "证照资质",
    "信誉情况",
    "财务审计",
    "评审索引",
    "报价清单",
    "技术方案",
    "通用",
)


class ExtractedCardColumn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    label: str = Field(min_length=1, max_length=24)
    sample: str = Field(default="", max_length=32)
    field_hint: str = Field(default="", max_length=48)


class ExtractedGridCell(BaseModel):
    model_config = ConfigDict(extra="ignore")
    label: str = Field(default="", max_length=40)
    placeholder: str = Field(default="", max_length=120)


class ExtractedSectionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=120)


class ExtractedVisualConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: Literal[
        "proof_card",
        "image_grid",
        "ordered_sections",
        "paired_layout",
        "index_links",
        "custom_rule",
    ]
    # proof_card
    columns: list[ExtractedCardColumn] = Field(default_factory=list, max_length=6)
    repeat_header: bool = True
    role_order: list[str] = Field(default_factory=list, max_length=12)
    missing_placeholder: str = Field(default="", max_length=160)
    # image_grid
    grid_columns: int = Field(default=2, ge=1, le=3)
    min_row_height_cm: float | int = Field(default=5.2, ge=1, le=6)
    cells: list[ExtractedGridCell] = Field(default_factory=list, max_length=12)
    # ordered_sections
    lead_section: str = Field(default="", max_length=100)
    one_heading_per_item: bool = True
    items: list[ExtractedSectionItem] = Field(default_factory=list, max_length=20)
    # paired_layout
    variant: Literal["resume_and_card", "performance_showcase"] = "performance_showcase"
    summary_columns: list[str] = Field(default_factory=list, max_length=10)
    item_prefix: str = Field(default="业绩", max_length=12)
    pair_detail_and_proof: bool = True
    prefill_known_facts: bool = True
    separate_buckets: bool = True
    # index_links
    link_granularity: Literal["subsection", "chapter"] = "subsection"
    keep_deviation_todo: bool = True
    # shared plain-Chinese note
    extra_notes: str = Field(default="", max_length=1200)


class ExtractedWritingHabitOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=2, max_length=80)
    chapter_scope: str = Field(min_length=1, max_length=40)
    bid_types: list[str] = Field(default_factory=lambda: ["通用"], max_length=8)
    trigger_hint: str = Field(min_length=4, max_length=240)
    when_to_skip: str = Field(min_length=4, max_length=400)
    visual_config: ExtractedVisualConfig
    extraction_summary: str = Field(min_length=4, max_length=320)


def _clean_text(text: str, max_len: int = 240) -> str:
    collapsed = re.sub(r"[ \t\r]+", " ", str(text or ""))
    collapsed = re.sub(r"\n{2,}", "\n", collapsed).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[:max_len] + "…"


def _sanitize_human_copy(text: str) -> str:
    out = str(text or "").strip()
    for bad, good in _JARGON_REPLACEMENTS:
        out = out.replace(bad, good)
    return out


def _element_image_count(elem) -> int:
    drawings = len(elem.findall(f".//{qn('w:drawing')}"))
    vml = len(elem.findall(f".//{_VML_IMAGEDATA_TAG}"))
    return drawings + vml


def _element_has_todo_highlight(elem) -> bool:
    for hi in elem.findall(f".//{qn('w:highlight')}"):
        val = (hi.get(qn("w:val")) or "").lower()
        if val in {"yellow", "red", "magenta"}:
            return True
    for clr in elem.findall(f".//{qn('w:color')}"):
        val = (clr.get(qn("w:val")) or "").upper()
        if val in {"C00000", "FF0000", "A80000", "D93025", "CC0000"}:
            return True
    return False


def _element_field_flags(elem) -> tuple[bool, bool, bool]:
    has_toc = False
    has_pageref = False
    for instr in elem.findall(f".//{qn('w:instrText')}"):
        txt = (instr.text or "").upper()
        if "PAGEREF" in txt:
            has_pageref = True
        if re.search(r"\bTOC\b", txt):
            has_toc = True
    has_hyperlink = bool(elem.findall(f".//{qn('w:hyperlink')}"))
    return has_toc, has_pageref, has_hyperlink


def _paragraph_visible_text(p_elem) -> str:
    parts: list[str] = []
    for node in p_elem.iter():
        if node.tag == qn("w:t") and node.text:
            parts.append(node.text)
        elif node.tag == qn("w:tab"):
            parts.append(" ")
        elif node.tag == qn("w:br"):
            parts.append("\n")
    return "".join(parts)


def _detect_heading_level(p_elem, styles_by_id: dict[str, str]) -> int | None:
    p_pr = p_elem.find(qn("w:pPr"))
    if p_pr is None:
        return None
    p_style = p_pr.find(qn("w:pStyle"))
    if p_style is not None:
        style_id = p_style.get(qn("w:val")) or ""
        for candidate in (style_id, styles_by_id.get(style_id, "")):
            m = _HEADING_STYLE_RE.match(candidate.strip())
            if m:
                return max(1, min(4, int(m.group(1))))
    outline = p_pr.find(qn("w:outlineLvl"))
    if outline is not None:
        val = outline.get(qn("w:val")) or ""
        if val.isdigit():
            lvl = int(val) + 1
            if 1 <= lvl <= 4:
                return lvl
    return None


def _extract_table_digest(tbl_elem) -> dict[str, Any]:
    trs = tbl_elem.findall(qn("w:tr"))
    grid = tbl_elem.find(qn("w:tblGrid"))
    grid_cols = len(grid.findall(qn("w:gridCol"))) if grid is not None else 0

    repeat_header_rows: list[int] = []
    row_heights_cm: list[float] = []
    rows_preview: list[dict[str, Any]] = []
    total_table_images = 0
    max_cols = grid_cols
    has_pageref_any = False
    has_hyperlink_any = False

    for r_idx, tr in enumerate(trs):
        tr_pr = tr.find(qn("w:trPr"))
        is_repeat = False
        height_cm: float | None = None
        if tr_pr is not None:
            if tr_pr.find(qn("w:tblHeader")) is not None:
                is_repeat = True
                repeat_header_rows.append(r_idx)
            tr_h = tr_pr.find(qn("w:trHeight"))
            if tr_h is not None and (tr_h.get(qn("w:val")) or "").isdigit():
                height_cm = round(int(tr_h.get(qn("w:val"))) / 567.0, 2)
                if height_cm > 0:
                    row_heights_cm.append(height_cm)

        tcs = tr.findall(qn("w:tc"))
        row_span_sum = 0
        cells_out: list[dict[str, Any]] = []
        for c_idx, tc in enumerate(tcs):
            tc_pr = tc.find(qn("w:tcPr"))
            col_span = 1
            v_merge: str | None = None
            if tc_pr is not None:
                gs = tc_pr.find(qn("w:gridSpan"))
                if gs is not None and (gs.get(qn("w:val")) or "").isdigit():
                    col_span = max(1, int(gs.get(qn("w:val"))))
                vm = tc_pr.find(qn("w:vMerge"))
                if vm is not None:
                    v_merge = vm.get(qn("w:val")) or "continue"
            row_span_sum += col_span
            img_cnt = _element_image_count(tc)
            total_table_images += img_cnt
            _, tc_pageref, tc_hlink = _element_field_flags(tc)
            has_pageref_any = has_pageref_any or tc_pageref
            has_hyperlink_any = has_hyperlink_any or tc_hlink

            if r_idx < _MAX_TABLE_ROWS and c_idx < _MAX_TABLE_COLS:
                cell_paras = [_paragraph_visible_text(p) for p in tc.findall(qn("w:p"))]
                cell_text = _clean_text("\n".join(t for t in cell_paras if t.strip()), max_len=160)
                cell_info: dict[str, Any] = {"text": cell_text}
                if col_span > 1:
                    cell_info["col_span"] = col_span
                if v_merge is not None:
                    cell_info["v_merge"] = v_merge
                if img_cnt > 0:
                    cell_info["image_count"] = img_cnt
                if not cell_text and img_cnt == 0 and v_merge != "continue":
                    cell_info["is_empty_box"] = True
                if tc_pageref:
                    cell_info["has_pageref"] = True
                if tc_hlink:
                    cell_info["has_hyperlink"] = True
                if _element_has_todo_highlight(tc):
                    cell_info["has_todo_highlight"] = True
                cells_out.append(cell_info)

        if row_span_sum > max_cols:
            max_cols = row_span_sum

        if r_idx < _MAX_TABLE_ROWS:
            row_info: dict[str, Any] = {"row_index": r_idx, "cells": cells_out}
            if is_repeat:
                row_info["is_repeat_header"] = True
            if height_cm is not None:
                row_info["height_cm"] = height_cm
            rows_preview.append(row_info)

    summary: dict[str, Any] = {
        "type": "table",
        "rows_count": len(trs),
        "cols_count": max_cols,
        "repeat_header_rows": repeat_header_rows,
        "image_count": total_table_images,
        "rows_preview": rows_preview,
    }
    if row_heights_cm:
        summary["max_row_height_cm"] = max(row_heights_cm)
    if has_pageref_any:
        summary["has_pageref"] = True
    if has_hyperlink_any:
        summary["has_hyperlink"] = True
    if len(trs) > _MAX_TABLE_ROWS:
        summary["truncated_rows"] = len(trs) - _MAX_TABLE_ROWS
    return summary


def extract_docx_habit_digest(docx_path: Path, *, filename: str = "snippet.docx") -> dict[str, Any]:
    """Extract a rich, bounded structural blueprint of an uploaded Word (.docx) snippet."""
    try:
        doc = Document(str(docx_path))
    except Exception as exc:
        raise ArchiveAssistantError(
            422,
            "habit_extract_unreadable_docx",
            "无法读取该 Word 文件，请在 Word / WPS 中重新另存为未加密的 .docx 后再上传。",
        ) from exc

    styles_by_id: dict[str, str] = {}
    try:
        for st in doc.styles:
            if st.style_id and st.name:
                styles_by_id[st.style_id] = st.name
    except Exception:
        pass

    blocks: list[dict[str, Any]] = []
    paragraph_count = 0
    table_count = 0
    repeat_header_tables = 0
    total_embedded_images = 0
    has_toc_field = False
    has_pageref_fields = False
    has_internal_hyperlinks = False
    truncated_blocks = 0

    for node in doc.element.body:
        if node.tag == qn("w:p"):
            text = _clean_text(_paragraph_visible_text(node), max_len=240)
            img_cnt = _element_image_count(node)
            p_toc, p_pageref, p_hlink = _element_field_flags(node)
            has_toc_field = has_toc_field or p_toc
            has_pageref_fields = has_pageref_fields or p_pageref
            has_internal_hyperlinks = has_internal_hyperlinks or p_hlink
            total_embedded_images += img_cnt

            if not text and img_cnt == 0 and not p_toc:
                continue
            paragraph_count += 1
            if len(blocks) >= _MAX_DIGEST_BLOCKS:
                truncated_blocks += 1
                continue
            lvl = _detect_heading_level(node, styles_by_id)
            blk: dict[str, Any] = {
                "type": "heading" if lvl is not None else "paragraph",
                "text": text,
            }
            if lvl is not None:
                blk["level"] = lvl
            if img_cnt > 0:
                blk["image_count"] = img_cnt
            if _element_has_todo_highlight(node):
                blk["has_todo_highlight"] = True
            if p_toc:
                blk["has_toc_field"] = True
            if p_pageref:
                blk["has_pageref"] = True
            if p_hlink:
                blk["has_hyperlink"] = True
            blocks.append(blk)

        elif node.tag == qn("w:tbl"):
            table_count += 1
            td = _extract_table_digest(node)
            total_embedded_images += int(td.get("image_count") or 0)
            if td.get("repeat_header_rows"):
                repeat_header_tables += 1
            if td.get("has_pageref"):
                has_pageref_fields = True
            if td.get("has_hyperlink"):
                has_internal_hyperlinks = True
            if len(blocks) >= _MAX_DIGEST_BLOCKS:
                truncated_blocks += 1
                continue
            blocks.append(td)

    if paragraph_count == 0 and table_count == 0 and total_embedded_images == 0:
        raise ArchiveAssistantError(
            422,
            "habit_extract_empty_docx",
            "上传的 Word 片段里没有可识别的正文、表格或图片，请检查文件内容后重新上传。",
        )

    return {
        "filename": filename,
        "stats": {
            "paragraphs": paragraph_count,
            "tables": table_count,
            "images": total_embedded_images,
            "repeat_header_tables": repeat_header_tables,
            "has_toc_field": has_toc_field,
            "has_pageref_fields": has_pageref_fields,
            "has_internal_hyperlinks": has_internal_hyperlinks,
            "truncated_blocks": truncated_blocks,
        },
        "blocks": blocks,
    }


_EXTRACT_INSTRUCTIONS = f"""你是资深中国招投标文件排版与编写规范分析专家。
用户上传了一段公司真实标书的 Word 片段（已解析为结构化大纲、表格行列、跨页重复表头标记、行高、贴图分布与链接域信息），希望你直接帮他总结提炼为一条可复用的「公司写标习惯」，自动填好可视化表单的全部字段，用户只需审核预览后点击保存即可。

核心要求：
1. 【泛化复用，绝不照抄旧项目死数据】用户上传的是某份具体标书里的样例片段。你必须提炼出“适用于公司后续同类标书的通用排版/编写习惯”，绝不要把旧项目的具体项目名称、具体金额、招标人、旧合同编号或公司具体联系信息写死到规则正文里；表头样例值（sample）请用简洁通用示例（如 张三 / 项目经理）供预览展示。
2. 【第一导向原则】{PRECEDENCE_RULE_ZH} 因此 `when_to_skip` 必须写明在本次招标文件已有原表、固定粘贴框或明确不同要求时如何退让，绝不与招标文件冲突。
3. 【零程序员黑话】面向投标经办人填写的所有中文字段（`title`、`chapter_scope`、`trigger_hint`、`when_to_skip`、`extra_notes`、`extraction_summary`）严禁出现任何代码变量名或英文技术词（如 `evidence_card`、`image_grid`、`source_table`、`writing_preflight`、`header_rows`、`repeat_header`、`JSON` 等），必须全部使用通俗清晰的中文业务语言。
4. 【准确匹配 6 种可视化样式模板 `visual_config.kind`】：
   - `proof_card`（跨页重复表头卡片框）：当片段核心是“顶部 1～4 行表头（尤其带 `repeat_header_rows` 跨页重复标记，如 姓名|职务 + 人名|拟任职务）+ 下方合并格连续粘贴多张扫描原件”的卡片表格时选用。务必准确还原表头各列 `columns`（`label`/`sample`/`field_hint`）、`repeat_header` 开关、若有多个岗位先后出现则抽出 `role_order`。`missing_placeholder` 仅用于缺扫描件时插入贴图格的红黄待办占位符（如 `【待办-P1：补齐该人员近三个月社保证明或劳动合同扫描件】`），若无需强调可留空字符串 `""`，严禁写成操作说明书！
   - `image_grid`（多列并排粘贴框）：当片段核心是 1～3 列并排贴图格或空白粘贴框（如授权委托书/法人证明里的左右双列身份证正反面粘贴框、多张小型证照并排格）时选用。准确提取 `grid_columns`（1～3）、每个粘贴格的 `label` 与缺图待办 `placeholder`（格式如 `【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】`）。`min_row_height_cm` 为空白粘贴格保底高度（限定 2.5～6.0）：若原表未显式设粘贴格行高或 `max_row_height_cm` 小于 2.5（例如仅为文字签字行高度），身份证类请默认取 `5.2`，普通证照取 `5.0`。
   - `ordered_sections`（分项子标题排序清单）：当片段呈现“可选引导小节（如信用承诺函/财务声明）+ 按固定重要度或查验网站顺序逐项单设子标题摆放证照、截图或财务文件”时选用。完整提取 `lead_section`、`one_heading_per_item` 与 `items`（每项含 `title` 和精简 `note`）。
   - `paired_layout`（成套排布）：
     * 若片段为“人员简历表紧邻该人跨页证照卡片框”，选 `variant="resume_and_card"`，按实际判断 `pair_detail_and_proof` 与 `prefill_known_facts`；
     * 若片段为“业绩汇总总表 + 按编号（如业绩1/业绩2）逐项放单项目情况表与合同扫描件”，选 `variant="performance_showcase"`，准确提取汇总表列名 `summary_columns` 与编号前缀 `item_prefix`（如 `业绩`）。
   - `index_links`（评审索引精准跳转）：当片段为评审索引表/应答目录表，且包含 `has_pageref` 或 `has_hyperlink` 页码跳转域时选用。注意：即使旧标书已填好“完全响应，无偏离”，AI 生成初稿时仍须遵守事实边界，默认将 `keep_deviation_todo` 设为 `true`（留经办核对偏离栏）。
   - `custom_rule`（自定义文字规范）：当片段属于上述 5 类之外的写标规范（如报价函/投标函附录排版、封面排布、承诺函特定口径、偏差表填写习惯、报价清单汇总规则、技术方案分节表式）时选用，在 `extra_notes` 中用 3～6 条简洁清晰的中文写明可复用的排版结构与编写规范（不得照抄旧项目的具体数字、项目名或招标人）。
5. 【严格区分 `chapter_scope` 与 `bid_types`】：
   - `chapter_scope` 是**适用章节**，优先从以下选取一项：{"、".join(_COMMON_CHAPTER_SCOPES)}（若都不贴合可用 2～8 字中文章节名）。
   - `bid_types` 是**适用标书类型**（如 `["通用"]`、`["施工工程"]`、`["技术服务"]`、`["货物采购"]`）：绝大多数公司写标习惯跨标类通用，直接填 `["通用"]` 即可！严禁把章节名（如 `人员管理`、`信誉情况`）填进 `bid_types`，也不要同时列出 `通用` 与工程/服务/货物。
6. 【`extra_notes` 保持精干不重复】：当 `visual_config.kind` 不是 `custom_rule` 时，`extra_notes` 只补充上面结构化控件**表达不了的额外注意点**（1～2 句以内，例如“表头职务须与机构组成表一致”“签字盖章块保持在同一页不拆断”），不要把已经填在上面控件里的列名、跨页重复开关或排序清单再复述一遍。
7. 如果 payload 中包含 `user_hint`（用户补充说明），务必优先按用户指明的重点进行聚焦提炼。
8. `extraction_summary` 用 1～2 句简洁中文向用户说明“从上传 Word 里识别到了什么结构、为什么选中该样式模板”，方便用户一眼核对。"""


def normalize_extracted_habit(
    raw: ExtractedWritingHabitOutput,
    *,
    filename: str,
    stats: dict[str, Any],
) -> dict[str, Any]:
    """Convert strict LLM extraction output into canonical visual_config + compiled AI fields."""
    vc_raw = raw.visual_config
    kind = vc_raw.kind
    extra_notes = _sanitize_human_copy(vc_raw.extra_notes)

    if kind == "proof_card":
        cols = [
            {
                "label": _sanitize_human_copy(c.label)[:24],
                "sample": _sanitize_human_copy(c.sample)[:32],
                "field_hint": _sanitize_human_copy(c.field_hint)[:48],
            }
            for c in vc_raw.columns
            if _sanitize_human_copy(c.label)
        ][:6]
        if not cols:
            cols = [
                {"label": "姓名", "sample": "王力志", "field_hint": "拟派人员姓名"},
                {"label": "职务", "sample": "项目经理", "field_hint": "本次投标拟任职务"},
            ]
        raw_ph = _sanitize_human_copy(vc_raw.missing_placeholder)[:160]
        if raw_ph and not any(tok in raw_ph for tok in ("待办", "待补", "待核", "【")):
            raw_ph = f"【待办-P1：{raw_ph}】"[:160]
        visual_config: dict[str, Any] = {
            "kind": "proof_card",
            "columns": cols,
            "repeat_header": bool(vc_raw.repeat_header),
            "role_order": [_sanitize_human_copy(r)[:40] for r in vc_raw.role_order if _sanitize_human_copy(r)][:12],
            "missing_placeholder": raw_ph,
            "extra_notes": extra_notes,
        }
    elif kind == "image_grid":
        cols_n = max(1, min(3, int(vc_raw.grid_columns or 2)))
        min_h = round(max(2.5, min(6.0, float(vc_raw.min_row_height_cm or 5.2))), 1)
        cells = [
            {
                "label": _sanitize_human_copy(c.label)[:40],
                "placeholder": _sanitize_human_copy(c.placeholder)[:120],
            }
            for c in vc_raw.cells
            if _sanitize_human_copy(c.label) or _sanitize_human_copy(c.placeholder)
        ][:12]
        if not cells:
            cells = [
                {"label": "正面扫描件", "placeholder": "【待办-P0：粘贴扫描件正面复印件并盖公章】"},
                {"label": "反面扫描件", "placeholder": "【待办-P0：粘贴扫描件反面复印件并盖公章】"},
            ]
        visual_config = {
            "kind": "image_grid",
            "columns": cols_n,
            "min_row_height_cm": min_h,
            "cells": cells,
            "extra_notes": extra_notes,
        }
    elif kind == "ordered_sections":
        items = [
            {
                "title": _sanitize_human_copy(it.title)[:80],
                "note": _sanitize_human_copy(it.note)[:120],
            }
            for it in vc_raw.items
            if _sanitize_human_copy(it.title)
        ][:20]
        visual_config = {
            "kind": "ordered_sections",
            "lead_section": _sanitize_human_copy(vc_raw.lead_section)[:100],
            "one_heading_per_item": bool(vc_raw.one_heading_per_item),
            "items": items,
            "extra_notes": extra_notes,
        }
    elif kind == "paired_layout":
        if vc_raw.variant == "resume_and_card":
            visual_config = {
                "kind": "paired_layout",
                "variant": "resume_and_card",
                "pair_detail_and_proof": bool(vc_raw.pair_detail_and_proof),
                "prefill_known_facts": bool(vc_raw.prefill_known_facts),
                "extra_notes": extra_notes,
            }
        else:
            sum_cols = [_sanitize_human_copy(c)[:24] for c in vc_raw.summary_columns if _sanitize_human_copy(c)][:10]
            if not sum_cols:
                sum_cols = ["序号", "项目名称", "委托人/发包人", "合同金额", "签订/服务时间", "备注"]
            visual_config = {
                "kind": "paired_layout",
                "variant": "performance_showcase",
                "summary_columns": sum_cols,
                "item_prefix": _sanitize_human_copy(vc_raw.item_prefix)[:12] or "业绩",
                "pair_detail_and_proof": bool(vc_raw.pair_detail_and_proof),
                "separate_buckets": bool(vc_raw.separate_buckets),
                "extra_notes": extra_notes,
            }
    elif kind == "index_links":
        visual_config = {
            "kind": "index_links",
            "link_granularity": vc_raw.link_granularity,
            "keep_deviation_todo": bool(vc_raw.keep_deviation_todo),
            "extra_notes": extra_notes,
        }
    else:
        visual_config = {
            "kind": "custom_rule",
            "extra_notes": extra_notes or _sanitize_human_copy(raw.trigger_hint),
        }

    guidance, block_types, example_json = compile_visual_config(
        visual_config,
        fallback_guidance=extra_notes,
    )

    when_to_skip = _sanitize_human_copy(raw.when_to_skip)
    if not when_to_skip:
        when_to_skip = "若本次招标文件已提供专用原表、固定粘贴框或明确规定了其他摆放方式与顺序，必须无条件以招标文件为准，跳过本习惯。"

    chapter_scope = _sanitize_human_copy(raw.chapter_scope)[:40] or "通用"
    scope_names = set(_COMMON_CHAPTER_SCOPES) - {"通用"}
    scope_names.add(chapter_scope)
    scope_names.discard("通用")
    raw_bid_types = [
        _sanitize_human_copy(b)[:24]
        for b in (raw.bid_types or [])
        if _sanitize_human_copy(b) and _sanitize_human_copy(b) not in scope_names
    ]
    bid_types = list(dict.fromkeys(raw_bid_types)) or ["通用"]
    if "通用" in bid_types and len(bid_types) > 1:
        bid_types = ["通用"]

    return {
        "source_filename": filename,
        "extraction_summary": _sanitize_human_copy(raw.extraction_summary)[:320],
        "document_stats": {
            "paragraphs": int(stats.get("paragraphs") or 0),
            "tables": int(stats.get("tables") or 0),
            "images": int(stats.get("images") or 0),
            "repeat_header_tables": int(stats.get("repeat_header_tables") or 0),
            "truncated_blocks": int(stats.get("truncated_blocks") or 0),
        },
        "draft": {
            "title": _sanitize_human_copy(raw.title)[:80],
            "chapter_scope": chapter_scope,
            "bid_types": bid_types[:8],
            "enabled": True,
            "sort_order": 100,
            "trigger_hint": _sanitize_human_copy(raw.trigger_hint)[:240],
            "when_to_skip": when_to_skip[:400],
            "guidance": guidance,
            "block_types": block_types,
            "example_json": example_json,
            "visual_config": visual_config,
        },
    }


def extract_writing_habit_from_docx(
    library,
    docx_path: Path,
    *,
    filename: str,
    user_hint: str = "",
) -> dict[str, Any]:
    """Parse an uploaded .docx snippet and call DeepSeek once to pre-fill a WritingHabit draft."""
    digest = extract_docx_habit_digest(docx_path, filename=filename)
    payload: dict[str, Any] = {
        "docx_structure": digest,
    }
    hint = str(user_hint or "").strip()[:400]
    if hint:
        payload["user_hint"] = hint

    # Compact JSON representation sent to official DeepSeek direct API via archive_assistant_provider.json_call
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) > 36000:
        # Trim block list further if a very dense table snippet exceeded compact prompt target
        trimmed = dict(digest)
        trimmed["blocks"] = list(digest["blocks"][:35])
        trimmed["stats"] = {**digest["stats"], "truncated_for_prompt": True}
        payload["docx_structure"] = trimmed

    extracted = json_call(
        library,
        "writing_habit_extract",
        payload,
        _EXTRACT_INSTRUCTIONS,
        ExtractedWritingHabitOutput,
        max_tokens=4000,
    )
    return normalize_extracted_habit(extracted, filename=filename, stats=digest["stats"])
