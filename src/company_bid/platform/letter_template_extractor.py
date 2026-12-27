"""AI-assisted extraction of a Company Letter / Commitment Template from a Word (.docx) snippet.

Users upload a 1–3 page historical commitment letter or declaration (.docx);
this module parses its clean text paragraphs and runs one bounded official
DeepSeek structured JSON call to generalize project-specific names into
standard placeholders ({{采购人名称}}, {{项目名称}}, {{项目编号}}, {{响应人名称}}, etc.)
so the user only reviews and saves.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from docx import Document
from pydantic import BaseModel, ConfigDict, Field

from .archive_assistant_provider import json_call
from .letter_templates import DEFAULT_SIGNOFF_LINES, LETTER_CATEGORIES

MAX_LETTER_SNIPPET_BYTES = 50 * 1024 * 1024
_MAX_PARAS = 80

_EXTRACT_INSTRUCTIONS = """你是招投标商务法务专家。用户上传了一份历史标书中的承诺书/声明/函件 Word 片段。
请将其提炼为一份可跨项目复用的「公司常用函件/承诺书模板」，把历史片段里的具体项目信息替换成标准占位变量，保留正式严谨的中文法律/商务措辞。

标准占位变量（按需使用）：
- `{{采购人名称}}`：历史稿中的具体招标人/采购人/甲方名称
- `{{项目名称}}`：历史稿中的具体项目名称
- `{{项目编号}}`：历史稿中的具体项目/采购编号
- `{{响应人名称}}`：历史稿中的投标人/响应人/公司名称（如青岛雅合科技发展有限公司）
- `{{法定代表人}}`、`{{项目经理姓名}}`、`{{证书编号}}`、`{{质保期}}`（如正文涉及）

要求：
1. `title`：简洁规范的函件名称（如“保密承诺书”“不拖欠施工人员工资承诺书”），去掉原稿里的章节序号前缀（如“（一）”“10.1”）。
2. `category`：优先从 `保密与廉洁`、`人员与在建`、`劳务与工资`、`信誉与合规`、`财务与资质`、`质量与服务`、`通用声明` 中选择最贴切的一项。
3. `salutation`：抬头称呼（如 `致：{{采购人名称}}`；若原文无抬头可留空）。
4. `body_text`：保留完整的正式承诺条文，每条换行分段，去掉具体历史日期/历史采购人名称/冗余括号尾缀（如 `（采购人名称）`），替换为标准占位变量。
5. `signoff_lines`：落款签章行数组（如 `["响应人（盖章）：{{响应人名称}}", "法定代表人或其委托代理人（签字）：", "____年__月__日"]`），把具体历史日期改为 `____年__月__日`。
6. `trigger_hint`：一句话说明“在什么招标场景（格式自拟）下选用本模板”。
7. `when_to_skip`：明确写清“若本次招标文件已给出固定格式或原段，必须以招标原件为准，跳过本模板”。
8. `adapt_notes`：提醒写标 AI 在引用本底稿时必须对照本次招标原文核补哪些可变要件（例如核查年限、指定查询网站、质保期等）。
9. `extraction_summary`：用 1~2 句大白话告诉用户从片段里提取了什么、泛化了哪些项目信息，方便人工快速复核。
"""


class ExtractedLetterTemplateOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=2, max_length=80)
    category: str = Field(default="通用声明", min_length=1, max_length=40)
    bid_types: list[str] = Field(default_factory=lambda: ["通用"], max_length=6)
    trigger_hint: str = Field(min_length=4, max_length=240)
    when_to_skip: str = Field(default="", max_length=400)
    salutation: str = Field(default="致：{{采购人名称}}", max_length=160)
    body_text: str = Field(min_length=10, max_length=6000)
    signoff_lines: list[str] = Field(default_factory=lambda: list(DEFAULT_SIGNOFF_LINES), max_length=8)
    adapt_notes: str = Field(default="", max_length=600)
    extraction_summary: str = Field(min_length=4, max_length=320)


def extract_docx_letter_text(docx_path: Path, *, filename: str = "letter.docx") -> dict[str, Any]:
    doc = Document(str(docx_path))
    lines: list[str] = []
    for p in doc.paragraphs:
        t = re.sub(r"[ \t\r]+", " ", p.text or "").strip()
        if t:
            lines.append(t)
    table_lines: list[str] = []
    for tbl in doc.tables[:4]:
        for row in tbl.rows[:12]:
            cells = [re.sub(r"\s+", " ", c.text or "").strip() for c in row.cells]
            joined = " | ".join(c for c in cells if c)
            if joined:
                table_lines.append(joined)
    truncated = max(0, len(lines) - _MAX_PARAS)
    return {
        "filename": filename,
        "paragraphs": lines[:_MAX_PARAS],
        "table_preview": table_lines[:20],
        "stats": {
            "paragraphs": len(lines),
            "tables": len(doc.tables),
            "truncated_paragraphs": truncated,
        },
    }


def extract_letter_template_from_docx(
    library,
    docx_path: Path,
    *,
    filename: str,
    user_hint: str = "",
) -> dict[str, Any]:
    digest = extract_docx_letter_text(docx_path, filename=filename)
    payload: dict[str, Any] = {"docx_letter_snippet": digest}
    hint = str(user_hint or "").strip()[:400]
    if hint:
        payload["user_hint"] = hint

    extracted = json_call(
        library,
        "letter_template_extract",
        payload,
        _EXTRACT_INSTRUCTIONS,
        ExtractedLetterTemplateOutput,
        max_tokens=3200,
    )
    cat = extracted.category.strip()
    if cat not in LETTER_CATEGORIES:
        cat = cat[:40] or "通用声明"
    signoff = [ln.strip()[:80] for ln in (extracted.signoff_lines or []) if str(ln).strip()] or list(DEFAULT_SIGNOFF_LINES)
    bid_types = list(dict.fromkeys(str(b).strip()[:24] for b in (extracted.bid_types or []) if str(b).strip())) or ["通用"]
    when_to_skip = extracted.when_to_skip.strip() or (
        "若本次招标文件已给出本承诺书/声明的固定格式或官方原段，必须无条件沿用招标原式，跳过本模板。"
    )
    return {
        "source_filename": filename,
        "extraction_summary": extracted.extraction_summary.strip()[:320],
        "document_stats": digest["stats"],
        "draft": {
            "title": extracted.title.strip()[:80],
            "category": cat,
            "bid_types": bid_types[:6],
            "enabled": True,
            "sort_order": 100,
            "trigger_hint": extracted.trigger_hint.strip()[:240],
            "when_to_skip": when_to_skip[:400],
            "salutation": extracted.salutation.strip()[:160],
            "body_text": extracted.body_text.strip()[:6000],
            "signoff_lines": signoff[:8],
            "adapt_notes": extracted.adapt_notes.strip()[:600],
        },
    }
