"""Incremental model-authored Word documents for the isolated comparison."""
import difflib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from importlib.metadata import version as installed_version
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION_START
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.image.exceptions import UnrecognizedImageError
from docx.image.image import Image as DocxImage
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.section import Section
from docx.shared import Cm, Pt, RGBColor
from docx.table import Table
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from PIL import Image

from company_bid.models import DocumentStyle
from company_bid.rendering import (
    _base_document, _field, _font, _format_table, _geometry, _indent, _index_bookmark, _page_furniture, _plain,
    _typeface,
)

if __package__:
    from .guardrail import TODO_MARKER_RE
else:
    from guardrail import TODO_MARKER_RE

NAMES = {"bid": "投标文件", "issues": "待补清单", "appendix": "办理与诊断附录"}
SEMI_FINISHED_NAMES = {"bid": "投标文件", "issues": "待办与风险清单"}


def _is_semi_finished():
    return os.environ.get("DSH_BID_PUBLISH_MODE", "legacy") == "semi_finished"


def _active_names():
    return SEMI_FINISHED_NAMES if _is_semi_finished() else NAMES
KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,38}\Z")
_ANCHOR = r"[A-Za-z][A-Za-z0-9_]{0,38}"
REF = re.compile(rf"\[\[page:(?P<page>{_ANCHOR})\]\]|\[\[link:(?P<link>{_ANCHOR})\|(?P<label>[^\[\]\r\n]+)\]\]")
_INLINE_TEXT = re.compile(rf"{REF.pattern}|(?P<todo>{TODO_MARKER_RE.pattern})")
TYPES = {"title","heading","p","break","toc","table","source_table","source_section","evidence","group","issued_form","evidence_card","image_grid"}
TEXT_BLOCKS = {"title", "heading", "p"}
TABLE_BLOCKS = {"table", "source_table"}
GRAMMAR = (
    "逐章写入。blocks 是对象数组，每块 type 如下。title/heading/p 用 text，heading 可用 level 1–3，"
    "可选 align(left/center/right)、page_break_before，p 另可选 indent_chars(0–24 左缩进字符数)。break 换页，toc 插入真实目录域。"
    "table 用 rows(字符串二维数组)，可选 widths(相对列宽)、merges([[r0,c0,r1,c1]])、header_rows，分组横幅行可用 merges 跨列合并。"
    "证件粘贴位可用空字符串矩阵和 header_rows=0，min_row_height_cm 可设最小行高 0.3–6 厘米，内容较高时自动扩展。"
    "source_table 用 page,table(均从1开始)，可选 source_id（非主件 PDF）、fills([[零基行,零基列,文本]])、cell_edits([[零基行,零基列,原文子串before,替换文本after]])、append_rows([[各列文本]])、header_rows，保留原件网格及最小行高。"
    "原表 fills 只填纯空白格，不得覆盖普通非空格；cell_edits 只能填空白、下划线、括号占位提示、勾选、标签尾部或待办，不得改写固定文字、单位或既定数字（如30日内改90日内、万元改元，整句替换也不允许），多项编辑均按原文定位且不得改动先前加入的文字。"
    "DOCX 原表用 source_id + block（一基块号），不可同时传 page/table；空单元格按 bid_tender_docx 的 fillable_slots 零基坐标用 fills 填槽，含模板文字/空格/占位符的非空单元格用 cell_edits([[零基行,零基列,原文子串before,替换文本after]])精准原位替换（before 须在该格唯一命中，保留同格其余原文、各run、下划线、缩进、段落格式、待办高亮及字体边框）；行数超出原表空白行时直接用 append_rows 克隆原表数据行追加（勿另建样式不一致的普通 table 续表），禁止改写固定表头和改动几何；长列表原表自动跨页重复表头，键值表首行不作为表头，可用 header_rows 显式指定（0 为不重复）。"
    "source_section 用 source_id + start_block + end_block（均从1开始的纯段落区间，最多80段且不含表格），原样克隆招标 DOCX 固定信函/声明/承诺书及签章落款的原始段落样式、行距与右移缩进，可选 edits([[原文子串before,替换文本after]] 或 [[块号,before,after]]) 原位替换占位或空槽（受与 cell_edits 相同的固定文字/单位/数字保护和多项编辑原文定位约束，自动保留未改文字各run、下划线、缩进、原段落样式与红黄待办高亮），可选 page_break_before。"
    "显式 min_row_height_cm 可覆盖 table/source_table 的最小行高。"
    "table/source_table 未指定 header_rows 时，键值对表单默认不重复首行。"
    "table/source_table 可用布尔 landscape=true/false 控制 A4 横向页（≥7 列且内容拥挤的多列宽表默认自动切 A4 横向页，表后自动恢复竖向）。"
    "evidence 用 evidence_id、可选 caption，引入冻结原图；group 用 group_id、可选 caption，按原序装配。"
    "evidence_card 为带跨页自动重复表头的证明卡片框（如人员证照卡或业绩卡）：用 header_rows(1–4行字符串矩阵)、group_id 或 evidence_ids(不可同传) 或 placeholder，可选 repeat_header(默认 true)、widths、caption。"
    "image_grid 为多列并排贴图/空白粘贴框（如 2 列并排身份证正反面粘贴框）：用 columns(1–3,默认2)、cells([{label?,evidence_id?|evidence_ids?|group_id?,placeholder?}])，可选 min_row_height_cm(0.3–6)、caption。"
    "issued_form 用 source_id 复制内嵌 Word 原生段表，保留 PAGE/NUMPAGES/PAGEREF/TOC 域；"
    "其余域保留实际显示文字，模板键和空域转为红黄待办；可选 replacements 按域名或按文档顺序从 1 开始的待办域序号写入已核事实。"
    "含外部关系部件的表单仍须用 bid_tender_docx 核对原字段。"
    "任一块可给 anchor(字母开头的ASCII字母、数字、下划线，最长39)；"
    "在同一件文档正文或表格写 [[page:anchor]] 显示真实页码，[[link:anchor|显示文字]] 生成可点击内部链接。"
    "【待办-P0：…】至【待办-P3：…】会自动红字加粗并黄色高亮。"
    "章 key 自动成为书签。sources 可附定位引用供主审回查。"
)


def tool_specs():
    active = _active_names()
    text = {"type":"string"}
    role = {"type":"string","enum":list(active)}
    def tool(name, description, properties, required=()):
        return {"name":name,"description":description,"inputSchema":{"type":"object","properties":properties,
                "required":list(required),"additionalProperties":False}}
    publish_desc = (
        "执行零费用确定性半成品护栏核验（可刷新目录、书签页码、汇总与详表序号一致、禁止越权判资格/自评分/擅自承诺、已挂材料缺口同步至清单）。"
        "未通过会返回章节、问题及审查编号；通过后发布《投标文件》《待办与风险清单》两份不可变 Word 和回执。"
        if _is_semi_finished() else
        "独立复核三件中的资格判断、实际或预估得分和履约期限承诺。证据不足会返回章节、问题及审查编号。通过后发布不可变 Word 和文件回执。"
    )
    status_desc = (
        "查看两件章节写作进度（bid/issues）。可按 doc/key 取回单个章节，利于断点续写。"
        if _is_semi_finished() else
        "查看三件章节写作进度。可按 doc/key 取回单个章节，利于断点续写。"
    )
    return [
        tool("draft_write",GRAMMAR,{"doc":role,"key":dict(text,description="稳定章节ID"),
             "order":{"type":"integer"},"blocks":{"type":"array","items":{"type":"object","properties":{
                 "type":{"type":"string","enum":sorted(TYPES)},
                 "landscape":{"type":"boolean","description":"仅 table/source_table，使用 A4 横向页"},
                 "append_rows":{"type":"array","items":{"type":"array","items":text},
                                "description":"仅 source_table，在原件空白数据行填满后按原表行模板追加行（保持原件字体、列宽与跨页重复表头）"},
                 "cell_edits":{"type":"array","items":{"type":"array"},
                               "description":"仅 source_table，对非空模板格的占位/空槽做精准原位替换：[[零基行,零基列,原文子串before,替换文本after]]，before 须在该格原文唯一命中；只允许填空白、下划线、括号占位提示、勾选、标签尾部或待办，不得改固定文字/单位/既定数字，多项编辑不得改动先前加入文字，保留未改 run 与格式"},
                 "start_block":{"type":"integer","minimum":1,"description":"仅 source_section，起始 DOCX 段落块号（从 1 开始）"},
                 "end_block":{"type":"integer","minimum":1,"description":"仅 source_section，结束 DOCX 段落块号（含，纯段落区间最多 80 段）"},
                 "edits":{"type":"array","items":{"type":"array"},
                          "description":"仅 source_section，原位替换区间内占位/空槽：[[before,after]] 或 [[块号,before,after]]；只允许填空白、下划线、括号占位提示、勾选、标签尾部或待办，不得改固定文字/单位/既定数字，多项编辑按原文唯一命中且不得改动先前加入文字，保留未改 run 与段落格式"},
                 "indent_chars":{"type":"number","minimum":0,"maximum":24,
                                 "description":"仅 p，显式设置整段左缩进字符数（0–24，如落款右移）"},
                 "replacements":{"type":"object","additionalProperties":text,
                                 "description":"仅 issued_form，键为原表域名或从 1 开始的待办域序号，值为已核事实"},
                 "min_row_height_cm":{"type":"number","minimum":0.3,"maximum":6,
                                      "description":"table/source_table/image_grid 的显式最小行高（0.3–6 厘米），内容可撑高"},
                 "repeat_header":{"type":"boolean","description":"仅 evidence_card，跨页自动重复 header_rows（默认 true）"},
                 "columns":{"type":"integer","minimum":1,"maximum":3,"description":"仅 image_grid，并排列数（1–3，默认 2）"},
                 "cells":{"type":"array","description":"仅 image_grid，单元格数组 [{label?,evidence_id?|evidence_ids?|group_id?,placeholder?}]"}},
                 "required":["type"],"additionalProperties":True}},
             "sources":{"type":"array","items":text},"expected_revision":{"type":"integer"}},
             ("doc","key","order","blocks")),
        tool("draft_status",status_desc,
             {"doc":role,"key":text}),
        tool("draft_edit","按已保存章节的小段原文修订。block、row、column 从1开始；改表格时须同时给行列。before 须在目标段/格只出现一次，整组编辑一次保存。",
             {"doc":role,"key":text,"expected_revision":{"type":"integer","minimum":1},
              "edits":{"type":"array","minItems":1,"items":{"type":"object","additionalProperties":False,
                  "properties":{"block":{"type":"integer","minimum":1},"row":{"type":"integer","minimum":1},
                                "column":{"type":"integer","minimum":1},"before":text,"after":text},
                  "required":["block","before","after"]}}},("doc","key","expected_revision","edits")),
        tool("draft_review_findings","按审查编号分页读取发布核验发现的具体问题，按章修订后再次发布。",
             {"review_id":text,"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":40}},("review_id",)),
        tool("draft_publish",publish_desc,
             {"project_title":text},("project_title",)),
    ]


def _folder():
    root = Path(os.environ["DSH_BID_OUTPUT"]).resolve()
    if os.name == "nt" and len(str(root)) > 130:
        # Windows native rename and SQLite receive paths far beyond the
        # workspace's own length once release IDs and temp names are added.
        spelling = str(root)
        if spelling.startswith("\\\\") and not spelling.startswith("\\\\?\\"):
            root = Path("\\\\?\\UNC\\" + spelling[2:])
        elif not spelling.startswith("\\\\?\\"):
            root = Path("\\\\?\\" + spelling)
    root.mkdir(parents=True,exist_ok=True)
    return root


def _encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)


def _check_text(value):
    if not isinstance(value,str) or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]",value):
        raise ValueError("内容必须是有效文本")
    return value


def _check_block(block):
    if not isinstance(block,dict) or block.get("type") not in TYPES:
        raise ValueError("未知块类型。"+GRAMMAR)
    if "anchor" in block and not KEY.fullmatch(str(block["anchor"])):
        raise ValueError("anchor 无效")
    kind=block["type"]
    if "landscape" in block and (kind not in TABLE_BLOCKS or not isinstance(block["landscape"], bool)):
        raise ValueError("landscape 仅用于 table/source_table，取布尔值")
    if "indent_chars" in block:
        ic = block["indent_chars"]
        if kind != "p" or type(ic) not in (int, float) or not 0 <= ic <= 24:
            raise ValueError("indent_chars 仅用于 p，范围为 0–24 字符")
    if "min_row_height_cm" in block:
        height = block["min_row_height_cm"]
        if kind not in (TABLE_BLOCKS | {"image_grid"}) or type(height) not in (int, float) or not 0.3 <= height <= 6:
            raise ValueError("min_row_height_cm 仅用于 table/source_table/image_grid，范围为 0.3–6 厘米")
    if kind in TEXT_BLOCKS:
        _check_text(block.get("text"))
    if kind=="heading" and block.get("level",1) not in (1,2,3):
        raise ValueError("heading.level 取 1、2 或 3")
    if kind in TABLE_BLOCKS and "header_rows" in block:
        if type(block["header_rows"]) is not int or block["header_rows"] < 0:
            raise ValueError("table/source_table.header_rows 必须为非负整数")
    if kind=="table":
        rows=block.get("rows")
        if not isinstance(rows,list) or not rows or not isinstance(rows[0],list) or not rows[0]:
            raise ValueError("table.rows 需为非空矩阵")
        for row in rows:
            if not isinstance(row,list) or len(row)!=len(rows[0]):
                raise ValueError("每行列数应一致，可用 merges 合并")
            for cell in row:
                _check_text(cell)
    for k,field in (("group","group_id"),("evidence","evidence_id"),("issued_form","source_id")):
        if kind==k and not _check_text(block.get(field)):
            raise ValueError("缺少 "+field)
    if kind == "evidence_card":
        hrows = block.get("header_rows")
        if not isinstance(hrows, list) or not 1 <= len(hrows) <= 4 or not isinstance(hrows[0], list) or not 1 <= len(hrows[0]) <= 6:
            raise ValueError("evidence_card.header_rows 需为 1–4 行、1–6 列的非空字符串矩阵")
        ncols = len(hrows[0])
        for row in hrows:
            if not isinstance(row, list) or len(row) != ncols:
                raise ValueError("evidence_card.header_rows 每行列数应一致")
            for cell in row:
                _check_text(cell)
        if "repeat_header" in block and not isinstance(block["repeat_header"], bool):
            raise ValueError("evidence_card.repeat_header 必须为布尔值")
        if "caption" in block:
            _check_text(block["caption"])
        if "widths" in block:
            w = block["widths"]
            if not isinstance(w, list) or len(w) != ncols or not all(isinstance(x, (int, float)) and x > 0 for x in w):
                raise ValueError("evidence_card.widths 列宽数量或数值无效")
        has_group = "group_id" in block and block["group_id"] is not None
        has_eids = "evidence_ids" in block and block["evidence_ids"] is not None
        has_ph = "placeholder" in block and block["placeholder"] is not None
        if has_group and has_eids:
            raise ValueError("evidence_card 不可同时传 group_id 和 evidence_ids")
        if has_group and not _check_text(block["group_id"]).strip():
            raise ValueError("evidence_card.group_id 必须为非空文本")
        if has_eids:
            eids = block["evidence_ids"]
            if not isinstance(eids, list) or not 1 <= len(eids) <= 60 or not all(_check_text(x).strip() for x in eids):
                raise ValueError("evidence_card.evidence_ids 需为 1–60 项非空证据编号数组")
        if has_ph:
            _check_text(block["placeholder"])
        if not (has_group or has_eids or has_ph):
            raise ValueError("evidence_card 必须提供 group_id、evidence_ids 或 placeholder 之一")
    if kind == "image_grid":
        cols = block.get("columns", 2)
        if type(cols) is not int or not 1 <= cols <= 3:
            raise ValueError("image_grid.columns 取 1、2 或 3")
        if "caption" in block:
            _check_text(block["caption"])
        cells = block.get("cells")
        if not isinstance(cells, list) or not 1 <= len(cells) <= 12:
            raise ValueError("image_grid.cells 需为 1–12 项单元格对象数组")
        for cell in cells:
            if not isinstance(cell, dict):
                raise ValueError("image_grid.cells 每一项必须是对象")
            img_modes = sum(1 for k in ("evidence_id", "evidence_ids", "group_id") if cell.get(k) is not None)
            if img_modes > 1:
                raise ValueError("image_grid 单个格内仅允许指定 evidence_id、evidence_ids 或 group_id 之一")
            if "label" in cell and cell["label"] is not None:
                _check_text(cell["label"])
            if "placeholder" in cell and cell["placeholder"] is not None:
                _check_text(cell["placeholder"])
            if cell.get("evidence_id") is not None and not _check_text(cell["evidence_id"]).strip():
                raise ValueError("image_grid cell.evidence_id 必须非空")
            if cell.get("group_id") is not None and not _check_text(cell["group_id"]).strip():
                raise ValueError("image_grid cell.group_id 必须非空")
            if cell.get("evidence_ids") is not None:
                ceids = cell["evidence_ids"]
                if not isinstance(ceids, list) or not 1 <= len(ceids) <= 8 or not all(_check_text(x).strip() for x in ceids):
                    raise ValueError("image_grid cell.evidence_ids 需为 1–8 项非空证据编号数组")
            if not any(cell.get(k) for k in ("label", "placeholder", "evidence_id", "evidence_ids", "group_id")):
                raise ValueError("image_grid 单元格至少需提供 label、placeholder 或原图编号")
    if "replacements" in block:
        if kind != "issued_form":
            raise ValueError("replacements 仅用于 issued_form")
        _form_replacements(block)
    if "append_rows" in block:
        if kind != "source_table":
            raise ValueError("append_rows 仅用于 source_table")
        _append_rows(block)
    if "cell_edits" in block:
        if kind != "source_table":
            raise ValueError("cell_edits 仅用于 source_table")
        _source_cell_edits(block)
    if "edits" in block:
        if kind != "source_section":
            raise ValueError("edits 仅用于 source_section")
        _source_section_edits(block)
    if kind == "source_section":
        sb, eb = block.get("start_block"), block.get("end_block")
        if (not _check_text(block.get("source_id")).strip()
                or type(sb) is not int or type(eb) is not int
                or sb < 1 or eb < sb or eb - sb + 1 > 80
                or {"page", "table", "block", "rows", "fills", "cell_edits", "append_rows", "landscape"} & block.keys()):
            raise ValueError("source_section 需提供 source_id 及有效的纯段落块号范围 start_block..end_block（最多 80 段）")
        for target_blk, _, _ in _source_section_edits(block):
            if target_blk is not None and not (sb <= target_blk <= eb):
                raise ValueError("source_section.edits 中的块号超出 start_block..end_block 范围")
    if kind == "source_table":
        if "block" in block:
            if (not _check_text(block.get("source_id")) or type(block["block"]) is not int or block["block"] < 1
                    or {"page", "table", "landscape", "widths", "merges", "rows", "min_row_height_cm"} & block.keys()):
                raise ValueError("DOCX 原表使用 source_id 和从 1 开始的 block，保留原件表式及页面几何")
            fill_coords = set(_docx_fills(block))
            edit_coords = {(r, c) for r, c, _, _ in _source_cell_edits(block)}
            if fill_coords & edit_coords:
                raise ValueError("source_table 同一单元格不可同时出现在 fills 和 cell_edits 中")
        elif not all(isinstance(block.get(k), int) and block[k] > 0 for k in ("page", "table")):
            raise ValueError("page、table 从 1 开始")


def _append_rows(block):
    extra = block.get("append_rows", [])
    if not isinstance(extra, list):
        raise ValueError("source_table.append_rows 必须是二维字符串数组")
    if not extra:
        return []
    expected = None
    cleaned = []
    for row in extra:
        if not isinstance(row, list) or not row:
            raise ValueError("append_rows 的每一行必须是非空字符串数组")
        if expected is None:
            expected = len(row)
        elif len(row) != expected:
            raise ValueError("append_rows 的每行列数必须一致")
        cleaned.append([_check_text(cell) for cell in row])
    return cleaned


def _docx_fills(block):
    fills = block.get("fills", [])
    if not isinstance(fills, list):
        raise ValueError("DOCX 原表 fills 必须是零基行、零基列、文本的数组")
    cells = {}
    for fill in fills:
        if (not isinstance(fill, list) or len(fill) != 3 or type(fill[0]) is not int or type(fill[1]) is not int
                or min(fill[:2]) < 0 or tuple(fill[:2]) in cells):
            raise ValueError("DOCX 原表 fills 坐标必须有效且唯一")
        cells[tuple(fill[:2])] = _check_text(fill[2])
    return cells


def _source_cell_edits(block):
    edits = block.get("cell_edits", [])
    if not isinstance(edits, list):
        raise ValueError("source_table.cell_edits 必须是 [零基行, 零基列, before, after] 数组")
    cleaned = []
    for item in edits:
        if (not isinstance(item, list) or len(item) != 4
                or type(item[0]) is not int or type(item[1]) is not int or min(item[:2]) < 0):
            raise ValueError("source_table.cell_edits 每项必须为 [零基行, 零基列, before, after]")
        before = _check_text(item[2]).replace("\r\n", "\n")
        after = _check_text(item[3]).replace("\r\n", "\n")
        if not before:
            raise ValueError("source_table.cell_edits 的 before 必须为非空原文子串")
        cleaned.append((item[0], item[1], before, after))
    return cleaned


_PLACEHOLDER_CHARS = set("_＿﹍﹏*＊…")
_PLACEHOLDER_SUFFIX_RE = re.compile(
    r"(?<=[_＿﹍﹏*＊]{2})(?:项目|工程|名称|公司|单位|姓名|学校|专业)"
)
_UNIT_PLACEHOLDER_X_RE = re.compile(
    r"(?<![A-Za-z0-9])[xX](?=\s*(?:年|月|日|天|个|项|次|万元|元|%|％))"
)
_SLASH_CHOICE_RE = re.compile(
    r"(?:是/否|是／否|有/无|有／无|接受/不接受|同意/不同意|满足/不满足|具备/不具备|存在/不存在|含/不含|需要/不需要|偏离/无偏离)"
)
_EXAMPLE_LIST_ITEM_RE = re.compile(
    r"(?:^|[\n；;])\s*(?:(?:\d{1,2})[、.．]|[（(]\d{1,2}[）)])[^\n；;]{1,80}"
)
_MULTI_DIGIT_RE = re.compile(r"[\d０-９]{2,}")
_BARE_FIELD_END_RE = re.compile(
    r"(?:^|[：:\s\u3000\n])(?:资质等级|执业资格|技术职称|职称等级|专业等级|学历学位|工作年限|"
    r"项目名称|单位名称|公司名称|姓名|职务|岗位|职称|专业|学历|学位|年龄|性别|等级|编号|证号|日期|地址|电话|传真|邮编)\Z"
)
_CHECKBOX_CHARS = set("□☐☑☒✓✔√■▣◉○●")
_SOFT_PUNCT = set("，。；;、,.")
_UNIT_TOKENS = frozenset({
    "人民币", "美元", "欧元", "英镑", "日元", "港元", "万元", "亿元", "千元", "百元", "元", "角", "分",
    "年", "月", "日", "时", "分", "秒", "天", "级", "工作日", "台", "套", "件", "个", "人", "份", "项", "次",
    "家", "辆", "米", "吨", "千克", "公斤", "克", "升", "平方米", "立方米", "亩", "度", "%", "％",
})
_PAREN_RE = re.compile(r"[（(]([^（）()\r\n]{0,40})[）)]")
_PROMPT_NOUN_RE = re.compile(
    r".{0,8}?(?:名称|姓名|单位|公司|项目|编号|代码|日期|时间|地址|电话|传真|邮编|邮箱|账号|帐号|开户行|"
    r"开户银行|职务|岗位|专业|学校|学历|学位|职称|金额|报价|税率|比例|数量|型号|规格|内容|说明|备注|"
    r"意见|原因|用途|类别|类型|方式|地点|期限|天数|页码|附件|签字|签名|盖章|签章|公章|印章|标签|"
    r"标题|主题|事由|范围|标准|要求|性质|来源|状态|结果|等级|级别|规模|人数|年限|理由|依据|方案|"
    r"品牌|产地|厂家|制造商|联系人|账户|资质|证书|封面|正文|落款)"
)
_TEMPLATE_EDIT_ERROR = "模板编辑不得修改固定文字、单位或既定数字"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_DIGITS = frozenset("0123456789０１２３４５６７８９")
_SEAL_MARKER_RE = re.compile(r"(?:公章|盖章|签章|印章|签字|签名)")
_SLOT_ROLE_NOUNS = frozenset({
    "学校", "院校", "学院", "专业", "学历", "学位",
    "姓名", "职务", "岗位", "职称", "单位", "部门", "公司",
})
_SEAL_LABEL_RE = re.compile(
    r"(?:投标人|响应人|投标单位|响应单位|供应商|报价人|报价单位|申请人|承诺人|声明人|"
    r"竞标人|参选人|单位名称)\s*[：:]\s*[_\s\u3000]*\Z"
)


def _is_paren_prompt(inner):
    s = inner.strip()
    if not s or re.search(r"[_＿﹍﹏*＊]", s) or re.fullmatch(r"[\s　]*", s):
        return True
    if _SEAL_MARKER_RE.search(s):
        return False
    if len(s) > 16 or re.search(r"[\d０-９]", s) or re.search(r"[，。；;,.!?！？]", s):
        return False
    if re.search(r"(?:填写|填报|请填|待填|此处|空缺|空白)", s):
        return True
    return bool(_PROMPT_NOUN_RE.fullmatch(s))


def _editable_mask(text):
    mask = [False] * len(text)
    for idx, char in enumerate(text):
        if char in _PLACEHOLDER_CHARS or char in _CHECKBOX_CHARS:
            mask[idx] = True
        elif char in _SOFT_PUNCT:
            if char in ".,，．":
                prev_digit = idx > 0 and text[idx - 1] in _DIGITS
                next_digit = idx + 1 < len(text) and text[idx + 1] in _DIGITS
                if prev_digit or next_digit:
                    continue
            mask[idx] = True
        elif char not in "\r\n" and char.isspace():
            mask[idx] = True
    for match in TODO_MARKER_RE.finditer(text):
        for idx in range(match.start(), match.end()):
            mask[idx] = True
    for match in _PAREN_RE.finditer(text):
        inner = match.group(1)
        if _is_paren_prompt(inner) or re.fullmatch(r"[\s　_＿﹍﹏*＊]*", inner):
            for idx in range(match.start(), match.end()):
                mask[idx] = True
    blank = r"[ \t\u3000\u00a0_＿﹍﹏*＊]"
    for match in re.finditer(rf"(?<={blank})[\u4e00-\u9fff]{{2,6}}(?={blank})", text):
        if match.group(0) in _SLOT_ROLE_NOUNS:
            for idx in range(match.start(), match.end()):
                mask[idx] = True
    for match in _PLACEHOLDER_SUFFIX_RE.finditer(text):
        for idx in range(match.start(), match.end()):
            mask[idx] = True
    for match in _UNIT_PLACEHOLDER_X_RE.finditer(text):
        for idx in range(match.start(), match.end()):
            mask[idx] = True
    for match in _SLASH_CHOICE_RE.finditer(text):
        for idx in range(match.start(), match.end()):
            mask[idx] = True
    # Continuous Chinese dash/rule blank lines (e.g. "——————", "──────") are pure typographic slots.
    for match in re.finditer(r"[—─━═－]{2,}", text):
        if match.start() > 0 and text[match.start() - 1] in _DIGITS and match.end() < len(text) and text[match.end()] in _DIGITS:
            continue
        for idx in range(match.start(), match.end()):
            mask[idx] = True
    # Enumerated placeholder example lists (e.g. "1、***项目，合同额***万元；2、***项目…")
    # where >=2 consecutive numbered items each carry placeholder markers and no real multi-digit figures.
    items = list(_EXAMPLE_LIST_ITEM_RE.finditer(text))
    run_items = []
    def _flush_example_run(run):
        if len(run) < 2:
            return
        start = run[0].start()
        if text[start] in "\n；;":
            start += 1
        end = run[-1].end()
        tail_m = re.match(r"[\s；;，,。]*[…\.]{2,}[\s；;，,。]*", text[end:])
        if tail_m:
            end += tail_m.end()
        for idx in range(start, end):
            mask[idx] = True

    for m in items:
        seg = m.group(0)
        has_ph = any(ch in _PLACEHOLDER_CHARS for ch in seg)
        # Strip leading index digits before checking for established multi-digit numbers
        body_no_idx = re.sub(r"^[\n；;\s]*(?:(?:\d{1,2})[、.．]|[（(]\d{1,2}[）)])", "", seg)
        has_real_num = bool(_MULTI_DIGIT_RE.search(body_no_idx))
        if has_ph and not has_real_num:
            if run_items and m.start() - run_items[-1].end() <= 4:
                run_items.append(m)
            else:
                _flush_example_run(run_items)
                run_items = [m]
        else:
            _flush_example_run(run_items)
            run_items = []
    _flush_example_run(run_items)
    return mask


def _is_todo_only_text(text):
    had_marker = bool(TODO_MARKER_RE.search(text) or REF.search(text))
    if not had_marker:
        return False
    rest = REF.sub("", TODO_MARKER_RE.sub("", text))
    rest = re.sub(r"[\s　，。；;、,.：:()（）\[\]【】\-—_]+", "", rest)
    return not rest


def _punct_only_output(text):
    return all(char in _SOFT_PUNCT or char.isspace() for char in text)


def _checkbox_only_output(text):
    if _is_todo_only_text(text):
        return True
    return (any(char in _CHECKBOX_CHARS for char in text)
            and all(char in _CHECKBOX_CHARS or char.isspace() or char in _SOFT_PUNCT for char in text))


def _seal_insertion_allowed(text, pos, inserted):
    if not inserted.strip() or _SEAL_MARKER_RE.search(inserted):
        return False
    match = _PAREN_RE.match(text, pos)
    if not match or not _SEAL_MARKER_RE.search(match.group(1)):
        return False
    return bool(_SEAL_LABEL_RE.search(text[:pos]))


_BLANK_RUN_CHARS = " \t\u3000\u00a0"


def _blank_run_bounds(text, start, end):
    if start > end or any(char not in _BLANK_RUN_CHARS for char in text[start:end]):
        return None
    left = start
    while left > 0 and text[left - 1] in _BLANK_RUN_CHARS:
        left -= 1
    right = end
    while right < len(text) and text[right] in _BLANK_RUN_CHARS:
        right += 1
    if right - left < 2:
        return None
    return left, right


def _paren_slot_prompt(text, pos):
    match = _PAREN_RE.match(text, pos)
    if not match:
        return False
    inner = match.group(1)
    return bool(
        _SEAL_MARKER_RE.search(inner)
        or _is_paren_prompt(inner)
        or re.fullmatch(r"[\s　_＿﹍﹏*＊]*", inner)
        or inner.strip() in _SLOT_ROLE_NOUNS
    )


def _spaced_slot_allowed(text, start, end, mark):
    bounds = _blank_run_bounds(text, start, end)
    if bounds is None:
        return False
    left, right = bounds
    if left > 0 and text[left - 1] in _DIGITS:
        return False
    if right < len(text) and text[right] in _DIGITS:
        return False
    if right < len(text) and any(text.startswith(unit, right) for unit in _UNIT_TOKENS):
        return True
    if left > 0 and text[left - 1] in "：:￥¥$":
        return True
    if _paren_slot_prompt(text, right):
        return True
    # Wide visual blank gap (>=4 half-width spaces, e.g. "    " or two full-width "　　")
    # inside Chinese prose is a deliberate fill-in-the-blank slot, distinct from 2-space label kerning.
    visual_width = sum(2 if ch == "\u3000" else 1 for ch in text[left:right])
    if visual_width >= 4:
        return True
    if mark:
        return bool((left > 0 and mark[left - 1]) or (right < len(text) and mark[right]))
    return False


def _insertion_allowed(text, mask, pos, inserted):
    if not inserted or _is_todo_only_text(inserted):
        return True
    if _seal_insertion_allowed(text, pos, inserted):
        return True
    if (pos < len(text) and text[pos] in "年月日"
            and (pos == 0 or text[pos - 1] in "：: \t\u3000\n，,。；;" or mask[pos - 1])
            and re.fullmatch(r"[0-9０-９〇零一二三四五六七八九十]{1,6}", inserted)):
        if pos > 0 and text[pos - 1].isspace():
            back = pos - 1
            while back >= 0 and text[back].isspace():
                back -= 1
            if back >= 0 and text[back] in _DIGITS:
                return False
        if text[pos] == "日" and pos + 1 < len(text) and text[pos + 1] in "内前后起止":
            return False
        return True
    adjacent = []
    if pos < len(text) and mask[pos]:
        adjacent.append(text[pos])
    if pos > 0 and mask[pos - 1]:
        adjacent.append(text[pos - 1])
    if adjacent:
        if all(char in _CHECKBOX_CHARS for char in adjacent):
            return _checkbox_only_output(inserted)
        if all(char in _SOFT_PUNCT for char in adjacent):
            return _punct_only_output(inserted)
        if all(char.isspace() for char in adjacent):
            if not inserted.strip() or "\n" in inserted or "\r" in inserted:
                return False
            return _spaced_slot_allowed(text, pos, pos, mask)
        return True
    if pos > 0 and text[pos - 1] in "：:" and (pos == len(text) or text[pos] not in _DIGITS):
        return True
    if ((pos == len(text) or text[pos] == "\n")
            and inserted.lstrip().startswith(("：", ":"))
            and _BARE_FIELD_END_RE.search(text[:pos])):
        return True
    return False


def _replacement_allowed(removed, inserted):
    if not removed:
        return True
    if _SLASH_CHOICE_RE.fullmatch(removed.strip()):
        sides = re.split(r"[/／]", removed.strip())
        return _is_todo_only_text(inserted) or inserted.strip() in sides
    if (any(char in _CHECKBOX_CHARS for char in removed)
            and all(char in _CHECKBOX_CHARS or char.isspace() for char in removed)):
        return _checkbox_only_output(inserted)
    if (any(char in _SOFT_PUNCT for char in removed)
            and all(char in _SOFT_PUNCT or char.isspace() for char in removed)):
        return _is_todo_only_text(inserted) or _punct_only_output(inserted)
    return True


def _template_diff_opcodes(before, after):
    """Align edits without stealing repeated newlines into an equal prefix."""
    n, m = len(before), len(after)
    max_suffix = min(n, m)
    suffix = 0
    while suffix < max_suffix and before[n - 1 - suffix] == after[m - 1 - suffix]:
        suffix += 1
    if suffix == max_suffix:
        suffix = 0
    prefix = 0
    while prefix < n - suffix and prefix < m - suffix and before[prefix] == after[prefix]:
        prefix += 1
    matcher = difflib.SequenceMatcher(
        None, before[prefix:n - suffix], after[prefix:m - suffix], autojunk=False
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            yield tag, prefix + i1, prefix + i2, prefix + j1, prefix + j2


def _validate_template_edit(before, after):
    """Reject edits that alter fixed template text, units, or established numbers.

    Callers should pass the complete original cell/paragraph as ``before`` and the
    complete resulting text as ``after`` so fixed context outside a short match is
    protected as well. Blank spaces/underscores/asterisks, parenthesized prompt
    hints, checkbox glyphs, label-tail insertions, calendar prefixes, and TODO
    markers are editable; fixed words, units, and numbers are not.
    """
    if not isinstance(before, str) or not isinstance(after, str):
        raise ValueError(_TEMPLATE_EDIT_ERROR)
    before = before.replace("\r\n", "\n")
    after = after.replace("\r\n", "\n")
    if before == after:
        return True
    mask = _editable_mask(before)
    if (_is_todo_only_text(after)
            and len(before.strip()) <= 48
            and not any(ch in _DIGITS for ch in before)
            and any(mask)
            and (re.search(r"[ \t\u3000\u00a0_＿﹍﹏*＊…]{2,}", before) or _PAREN_RE.search(before))):
        return True
    for tag, i1, i2, j1, j2 in _template_diff_opcodes(before, after):
        removed = before[i1:i2]
        inserted = after[j1:j2]
        if tag == "delete":
            if not all(mask[i1:i2]):
                raise ValueError(_TEMPLATE_EDIT_ERROR)
        elif tag == "insert":
            if not _insertion_allowed(before, mask, i1, inserted):
                raise ValueError(_TEMPLATE_EDIT_ERROR)
        elif tag == "replace":
            if not all(mask[i1:i2]) or not _replacement_allowed(removed, inserted):
                raise ValueError(_TEMPLATE_EDIT_ERROR)
            if (removed and all(char in _BLANK_RUN_CHARS for char in removed)
                    and inserted.strip() and not _is_todo_only_text(inserted)
                    and not _spaced_slot_allowed(before, i1, i2, mask)):
                raise ValueError(_TEMPLATE_EDIT_ERROR)
    return True


def _template_edit_hash(before: str, after: str) -> str:
    b = before.replace("\r\n", "\n")
    a = after.replace("\r\n", "\n")
    return hashlib.sha256((b + "\x00" + a).encode("utf-8")).hexdigest()


def _resolve_and_validate_text_edits(original_text, ops, *, deferred=None, approved_edits=None):
    spans = []
    for before, after, label in ops:
        hits = original_text.count(before)
        if hits == 0:
            raise ValueError(f"{label}未找到原文片段")
        if hits > 1:
            raise ValueError(f"{label}原文片段出现多次，请扩大 before 上下文")
        start = original_text.find(before)
        end = start + len(before)
        if any(start < e0 and s0 < end for s0, e0, *_ in spans):
            raise ValueError(f"{label}与同一处的其他编辑范围重叠")
        spans.append((start, end, before, after, label))
    final = original_text
    for start, end, _before, after, _label in sorted(spans, key=lambda item: item[0], reverse=True):
        final = final[:start] + after + final[end:]
    failure: tuple[str, ValueError] | None = None
    for start, end, _before, after, label in spans:
        candidate = original_text[:start] + after + original_text[end:]
        try:
            _validate_template_edit(original_text, candidate)
        except ValueError as exc:
            failure = (label, exc)
            break
    if failure is None and spans:
        try:
            _validate_template_edit(original_text, final)
        except ValueError as exc:
            failure = (spans[0][4], exc)
    if failure is not None:
        bad_label, exc = failure
        pair_hash = _template_edit_hash(original_text, final)
        if approved_edits and pair_hash in approved_edits:
            return spans, final
        if deferred is not None:
            deferred.append({
                "label": bad_label,
                "before": original_text,
                "after": final,
                "pair_hash": pair_hash,
                "fast_error": str(exc),
            })
            return spans, final
        raise ValueError(f"{bad_label}：{exc}") from exc
    return spans, final


def _minimal_replacement_ops(spans):
    ops = []
    for start, _end, before, after, _label in spans:
        matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            ops.append((start + i1, start + i2, after[j1:j2]))
    return sorted(ops, key=lambda item: (item[0], item[1]), reverse=True)


def _apply_plain_text_edits(original_text, ops, *, deferred=None, approved_edits=None):
    norm = original_text.replace("\r\n", "\n")
    if not ops:
        return norm
    _spans, final = _resolve_and_validate_text_edits(norm, ops, deferred=deferred, approved_edits=approved_edits)
    return final


def _apply_cell_edit_text(current_text: str, before: str, after: str, row: int, col: int) -> str:
    label = f"source_table.cell_edits 第{row}行第{col}列"
    return _apply_plain_text_edits(current_text, [(before, after, label)])


def _run_plain_text(run_elem):
    parts = []
    for child in run_elem:
        if child.tag == qn("w:t"):
            parts.append(child.text or "")
        elif child.tag == qn("w:tab"):
            parts.append("\t")
        elif child.tag in {qn("w:br"), qn("w:cr")}:
            parts.append("\n")
        elif child.tag in {qn("w:noBreakHyphen"), qn("w:softHyphen")}:
            parts.append("-")
    return "".join(parts)


def _paragraph_runs(p_elem):
    entries = []
    offset = 0
    for run_elem in p_elem.iter(qn("w:r")):
        text = _run_plain_text(run_elem)
        entries.append((run_elem, text, offset, offset + len(text)))
        offset += len(text)
    return entries


def _paragraph_plain_text(p_elem):
    return "".join(_run_plain_text(run_elem) for run_elem in p_elem.iter(qn("w:r")))


def _run_rpr(run_elem):
    rpr = run_elem.find(qn("w:rPr"))
    return deepcopy(rpr) if rpr is not None else None


def _append_run_text(run_elem, text):
    def flush(chars):
        if not chars:
            return
        value = "".join(chars)
        chars.clear()
        node = OxmlElement("w:t")
        node.text = value
        if value[:1].isspace() or value[-1:].isspace() or "  " in value or "\u3000" in value:
            node.set(_XML_SPACE, "preserve")
        run_elem.append(node)

    chars = []
    for char in text:
        if char == "\n":
            flush(chars)
            run_elem.append(OxmlElement("w:br"))
        elif char == "\t":
            flush(chars)
            run_elem.append(OxmlElement("w:tab"))
        else:
            chars.append(char)
    flush(chars)


def _write_run_text(run_elem, text):
    rpr = run_elem.find(qn("w:rPr"))
    for child in list(run_elem):
        if child is not rpr:
            run_elem.remove(child)
    _append_run_text(run_elem, text)


def _clone_run_with_text(run_elem, text):
    clone = deepcopy(run_elem)
    _write_run_text(clone, text)
    return clone


def _make_replacement_elements(text, template_rpr):
    if not text:
        return []
    tmp_p = OxmlElement("w:p")
    para = Paragraph(tmp_p, None)
    _add_text(para, text)
    for child in list(tmp_p):
        if child.tag == qn("w:r"):
            _apply_template_rpr(child, template_rpr, in_hyperlink=False)
        elif child.tag == qn("w:hyperlink"):
            for hrun in child.findall(qn("w:r")):
                _apply_template_rpr(hrun, template_rpr, in_hyperlink=True)
    return [child for child in list(tmp_p) if child.tag != qn("w:pPr")]


def _replace_paragraph_range(p_elem, start, end, after_text):
    entries = _paragraph_runs(p_elem)
    template_rpr = None
    if entries:
        chosen = None
        for run_elem, _text, gs, ge in entries:
            if gs <= start < ge:
                chosen = run_elem
                break
        if chosen is None and start == end:
            for run_elem, _text, gs, ge in entries:
                if gs <= start <= ge and ge > gs:
                    chosen = run_elem
                elif gs > start:
                    break
        if chosen is None:
            for run_elem, _text, gs, ge in entries:
                if ge > start:
                    chosen = run_elem
                    break
            if chosen is None:
                chosen = entries[-1][0]
        template_rpr = _run_rpr(chosen)
    else:
        template_rpr = _template_run_rpr(p_elem)
    replacements = _make_replacement_elements(after_text, template_rpr)
    if not entries:
        for elem in replacements:
            p_elem.append(elem)
        return
    anchor = None
    if start == end:
        placed = False
        for run_elem, text, gs, ge in entries:
            if ge < start:
                continue
            if gs > start or (gs == start and start < ge):
                anchor = run_elem
                placed = True
                break
            if gs < start < ge:
                suffix = _clone_run_with_text(run_elem, text[start - gs:])
                _write_run_text(run_elem, text[:start - gs])
                run_elem.addnext(suffix)
                anchor = suffix
                placed = True
                break
            if start == ge:
                anchor = run_elem.getnext()
                placed = True
                break
        if not placed:
            anchor = None
    else:
        first_idx = next((i for i, (_r, _t, _gs, ge) in enumerate(entries) if ge > start), None)
        last_idx = next((i for i in range(len(entries) - 1, -1, -1) if entries[i][2] < end), None)
        if first_idx is None or last_idx is None or first_idx > last_idx:
            anchor = None
        elif first_idx == last_idx:
            run_elem, text, gs, ge = entries[first_idx]
            prefix = text[:max(0, start - gs)] if gs < start else ""
            local_end = max(0, end - gs)
            suffix = text[local_end:] if ge > end else ""
            if prefix and suffix:
                suffix_el = _clone_run_with_text(run_elem, suffix)
                _write_run_text(run_elem, prefix)
                run_elem.addnext(suffix_el)
                anchor = suffix_el
            elif prefix:
                _write_run_text(run_elem, prefix)
                anchor = run_elem.getnext()
            elif suffix:
                _write_run_text(run_elem, suffix)
                anchor = run_elem
            else:
                anchor = run_elem.getnext()
                run_elem.getparent().remove(run_elem)
        else:
            first_r, first_t, first_gs, _first_ge = entries[first_idx]
            last_r, last_t, last_gs, last_ge = entries[last_idx]
            first_prefix = first_t[:start - first_gs] if first_gs < start else ""
            last_suffix = last_t[end - last_gs:] if end < last_ge else ""
            anchor = last_r if last_suffix else last_r.getnext()
            for r_mid, *_ in entries[first_idx + 1:last_idx]:
                if r_mid.getparent() is not None:
                    r_mid.getparent().remove(r_mid)
            if first_prefix:
                _write_run_text(first_r, first_prefix)
            else:
                first_r.getparent().remove(first_r)
            if last_suffix:
                _write_run_text(last_r, last_suffix)
            else:
                last_r.getparent().remove(last_r)
    if anchor is not None and anchor.getparent() is None:
        anchor = None
    if replacements:
        if anchor is not None:
            for elem in replacements:
                anchor.addprevious(elem)
        else:
            for elem in replacements:
                p_elem.append(elem)


_FILLER_RUN_CHARS = frozenset(" \t\u3000\u00a0_＿﹍﹏—─")
_UNDERSCORE_FILLER_CHARS = frozenset("_＿﹍﹏—─")


def _visual_half_width(text: str) -> int:
    visible = REF.sub(lambda m: m["label"] or "99", text or "")
    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in visible)


def _expand_paren_spans_over_prefix_filler(norm: str, spans: list) -> list:
    """When an edit replaces a pure parenthesized prompt like '（项目名称）', also consume an
    immediately preceding pure blank/underscore slot (e.g. '修改______（项目名称）' or '修改    （项目名称）')."""
    if not spans:
        return spans
    asc = sorted(spans, key=lambda item: (item[0], item[1]))
    out = []
    for start, end, before, after, label in asc:
        prev_end = out[-1][1] if out else 0
        if (
            start < end
            and after.strip()
            and "\n" not in after
            and _PAREN_RE.fullmatch(before.strip())
        ):
            filler_start = start
            while filler_start > prev_end and norm[filler_start - 1] in _FILLER_RUN_CHARS:
                filler_start -= 1
            prefix_filler = norm[filler_start:start]
            if len(prefix_filler) >= 4 and (
                sum(1 for ch in prefix_filler if ch in _UNDERSCORE_FILLER_CHARS) >= 2
                or _visual_half_width(prefix_filler) >= 6
            ):
                start = filler_start
                before = norm[start:end]
        out.append((start, end, before, after, label))
    return out


def _absorb_adjacent_blank_filler(norm: str, ops: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Trim redundant right-adjacent blank/underline filler so inline slot fills keep the original line width."""
    if not ops:
        return ops
    asc = sorted(ops, key=lambda item: (item[0], item[1]))
    adjusted: list[tuple[int, int, str]] = []
    n = len(norm)
    for idx, (start, end, after) in enumerate(asc):
        next_start = asc[idx + 1][0] if idx + 1 < len(asc) else n
        new_end = end
        # Pure insertion right before a long blank/underline filler run
        # (e.g. "投标人：" -> "投标人：青岛雅合..." right before "                           （盖单位章）")
        if start == end and after.strip() and "\n" not in after:
            filler_end = end
            while filler_end < next_start and norm[filler_end] in _FILLER_RUN_CHARS:
                filler_end += 1
            filler_len = filler_end - end
            filler_w = _visual_half_width(norm[end:filler_end])
            if filler_len >= 4 and filler_w >= 4:
                added_w = _visual_half_width(after)
                keep_w = 2 if (filler_end < n and norm[filler_end] not in "\r\n") else 0
                target_consume = max(0, min(added_w, filler_w - keep_w))
                consumed = 0
                pos = end
                while pos < filler_end and consumed < target_consume:
                    ch_w = 2 if unicodedata.east_asian_width(norm[pos]) in {"W", "F"} else 1
                    if consumed + ch_w > filler_w - keep_w:
                        break
                    consumed += ch_w
                    pos += 1
                new_end = pos
        adjusted.append((start, new_end, after))
    return sorted(adjusted, key=lambda item: (item[0], item[1]), reverse=True)


def _apply_surgical_paragraph_edits(p_elem, original_text, ops, *, deferred=None, approved_edits=None):
    norm = original_text.replace("\r\n", "\n")
    if not ops:
        return
    spans, _final = _resolve_and_validate_text_edits(norm, ops, deferred=deferred, approved_edits=approved_edits)
    spans = _expand_paren_spans_over_prefix_filler(norm, spans)
    for start, end, after in _absorb_adjacent_blank_filler(norm, _minimal_replacement_ops(spans)):
        _replace_paragraph_range(p_elem, start, end, after)


def _replace_cell_cross_paragraph_range(paras, ps, ls, pe, le, after_text):
    p0, p1 = paras[ps], paras[pe]
    if ps == pe:
        _replace_paragraph_range(p0, ls, le, after_text)
        return
    _replace_paragraph_range(p0, ls, len(_paragraph_plain_text(p0)), "")
    _replace_paragraph_range(p1, 0, le, "")
    for p_mid in paras[ps + 1:pe]:
        parent = p_mid.getparent()
        if parent is not None:
            parent.remove(p_mid)
    lines = after_text.split("\n")
    if len(lines) == 1:
        end0 = len(_paragraph_plain_text(p0))
        _replace_paragraph_range(p0, end0, end0, after_text)
        for child in list(p1):
            if child.tag != qn("w:pPr"):
                p0.append(child)
        parent = p1.getparent()
        if parent is not None:
            parent.remove(p1)
        return
    end0 = len(_paragraph_plain_text(p0))
    _replace_paragraph_range(p0, end0, end0, lines[0])
    p1_ppr = p1.find(qn("w:pPr"))
    for line in lines[1:-1]:
        new_p = OxmlElement("w:p")
        if p1_ppr is not None:
            new_p.append(deepcopy(p1_ppr))
        p1.addprevious(new_p)
        if line:
            _replace_paragraph_range(new_p, 0, 0, line)
    if lines[-1]:
        _replace_paragraph_range(p1, 0, 0, lines[-1])


def _apply_docx_cell_edits(cell_tc, ops, *, deferred=None, approved_edits=None):
    paras = cell_tc.findall(qn("w:p"))
    if not paras:
        p = OxmlElement("w:p")
        cell_tc.append(p)
        paras = [p]
    para_texts = [_paragraph_plain_text(p).replace("\r\n", "\n") for p in paras]
    offsets = []
    parts = []
    cursor = 0
    for idx, text in enumerate(para_texts):
        offsets.append((idx, cursor, cursor + len(text)))
        parts.append(text)
        cursor += len(text)
        if idx < len(para_texts) - 1:
            parts.append("\n")
            cursor += 1
    full_text = "".join(parts)
    label_ops = [
        (before, after, f"source_table.cell_edits 第{row}行第{column}列")
        for row, column, before, after in ops
    ]
    spans, _final = _resolve_and_validate_text_edits(
        full_text, label_ops, deferred=deferred, approved_edits=approved_edits
    )

    def locate(pos):
        for pi, (_idx, p_start, p_end) in enumerate(offsets):
            if p_start <= pos <= p_end:
                return pi, pos - p_start
        return None

    for start, end, after in _minimal_replacement_ops(spans):
        ps, ls = locate(start)
        pe, le = locate(end)
        if ps == pe:
            _replace_paragraph_range(paras[ps], ls, le, after)
        else:
            _replace_cell_cross_paragraph_range(paras, ps, ls, pe, le, after)


def _source_section_edits(block):
    edits = block.get("edits", [])
    if not isinstance(edits, list):
        raise ValueError("source_section.edits 必须是 [before, after] 或 [块号, before, after] 数组")
    cleaned = []
    for item in edits:
        if isinstance(item, list) and len(item) == 2:
            target_blk = None
            before = _check_text(item[0]).replace("\r\n", "\n")
            after = _check_text(item[1]).replace("\r\n", "\n")
        elif isinstance(item, list) and len(item) == 3 and type(item[0]) is int and item[0] >= 1:
            target_blk = item[0]
            before = _check_text(item[1]).replace("\r\n", "\n")
            after = _check_text(item[2]).replace("\r\n", "\n")
        else:
            raise ValueError("source_section.edits 每项必须为 [before, after] 或 [块号, before, after]")
        if not before:
            raise ValueError("source_section.edits 的 before 必须为非空原文子串")
        cleaned.append((target_blk, before, after))
    return cleaned


def _form_key(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def _form_replacements(block):
    replacements = block.get("replacements", {})
    if not isinstance(replacements, dict):
        raise ValueError("replacements 必须为以原表域名或待办域序号为键的对象")
    result = {}
    for key, value in replacements.items():
        key = _form_key(_check_text(key))
        value = _check_text(value)
        if not key or key in result or not value.strip():
            raise ValueError("replacements 的键必须有效且唯一，已核值必须为非空文本")
        result[key] = value
    return result


def _style_todo_run(run, *, keep_color=False):
    run.bold = True
    if not keep_color:
        # A source run can carry an Office text fill that WPS prioritizes
        # over w:color when it saves the refreshed copy.
        properties = run._r.get_or_add_rPr()
        for fill in properties.findall(qn("w14:textFill")):
            properties.remove(fill)
        run.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
    run.font.highlight_color = WD_COLOR_INDEX.YELLOW
    return run


def _add_ref(p, match, *, todo=False):
    if anchor := match["page"]:
        _field(p, f"PAGEREF {anchor} \\h", placeholder="更新页码")
        if todo and len(p.runs) >= 2:
            _style_todo_run(p.runs[-2])
    elif anchor := match["link"]:
        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("w:anchor"), anchor)
        # WPS preserves a visited-history link as an internal field when exporting PDF.
        hyperlink.set(qn("w:history"), "1")
        run = Run(OxmlElement("w:r"), p)
        run.text = match["label"]
        run.underline = True
        run.font.color.rgb = RGBColor(0x05, 0x63, 0xC1)
        if todo:
            _style_todo_run(run, keep_color=True)
        hyperlink.append(run._r)
        p._p.append(hyperlink)


def _add_text(p, text):
    start = 0
    for match in _INLINE_TEXT.finditer(text):
        if match.start() > start:
            p.add_run(text[start:match.start()])
        if match["page"] or match["link"]:
            _add_ref(p, match)
        else:
            todo_text = match["todo"]
            sub_start = 0
            for ref in REF.finditer(todo_text):
                if ref.start() > sub_start:
                    _style_todo_run(p.add_run(todo_text[sub_start:ref.start()]))
                _add_ref(p, ref, todo=True)
                sub_start = ref.end()
            if sub_start < len(todo_text):
                _style_todo_run(p.add_run(todo_text[sub_start:]))
        start = match.end()
    if start < len(text):
        p.add_run(text[start:])


def _wide_table_weights(rows):
    def extent(text):
        visible = REF.sub(lambda match: match["label"] or "999", text)
        return max((sum(2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
                        for char in line.strip()) for line in visible.splitlines()), default=0)

    weights = []
    for header, *values in zip(*rows):
        if header.strip() in {"序号", "编号", "序"}:
            weights.append(6)
            continue
        lengths = sorted(extent(value) for value in values if value.strip())
        typical = lengths[(len(lengths) - 1) * 3 // 4] if lengths else 0
        # Give prose columns room while keeping every label column readable.
        weights.append(min(28, max(10, extent(header), typical)))
    return weights


def _keep_rows_whole(body):
    for row in body.iter(qn("w:tr")):
        properties = row.get_or_add_trPr()
        no_split = properties.find(qn("w:cantSplit"))
        if no_split is None:
            no_split = OxmlElement("w:cantSplit")
            properties.insert_element_before(no_split, "w:trHeight", "w:tblHeader", "w:tblCellSpacing",
                                             "w:jc", "w:hidden", "w:ins", "w:del", "w:trPrChange")
        no_split.attrib.pop(qn("w:val"), None)


def _keep_short_fixed_table(table, section):
    # A compact fixed form can start on the next page as one unit. Large forms
    # can still paginate between rows and preserve explicit source page breaks.
    rows = table.rows
    if not 2 <= len(rows) <= 6 or table._tbl.xpath(".//w:pageBreakBefore | .//w:br[@w:type='page'] | .//w:tbl | .//w:vMerge"):
        return
    height = 0
    for row in rows:
        text = [value for cell in row.cells for value in _rendered_paragraphs(cell._tc)]
        if max(map(len, text), default=0) > 90:
            return
        lines = max((len(cell.paragraphs) for cell in row.cells), default=1)
        height += max(row.height.pt if row.height is not None else 0, 28 * lines)
    available = (section.page_height - section.top_margin - section.bottom_margin) / 12700
    if height > available * .45:
        return
    for row in rows[:-1]:
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.keep_with_next = True


_SERIAL_HEADER = {"序号", "编号", "序"}
_PURE_SERIAL_CELL = re.compile(r"(?:\d+(?:[.．]\d+)*|[一二三四五六七八九十]+)[、.．)）]?")
_SUMMARY_CELL = re.compile(r"(?:合计|总计|小计|总分|总得分)")
_CHAPTER_HEADING_RE = re.compile(r"^第[一二三四五六七八九十\d]+章(?:\s|$|[：:、.])")
_SUBSECTION_HEADING_RE = re.compile(r"^\d+\.\d+(?:\.\d+)*(?:\s|$|[：:、.])")
_REVIEW_INDEX_HEADING_RE = re.compile(r"(?:评审|评分|评标)(?:索引|导航|对照)")
_WIDE_PORTRAIT_MARGIN_CM = 2.0
_MIN_PORTRAIT_MARGIN_CM = 1.5
_TWIPS_PER_CM = 1440.0 / 2.54
_EMU_PER_CM = 360000.0


def _auto_group_banner_rows(rows, header_rows, explicit_merges):
    """Detect unmerged full-width section banner rows inside multi-column data tables."""
    if not rows or len(rows[0]) < 3 or header_rows <= 0:
        return []
    body = rows[header_rows:]
    if not any(any((cell or "").strip() for cell in row[1:]) for row in body):
        return []
    merged_rows = {r for r0, _, r1, _ in explicit_merges for r in range(r0, r1 + 1)}
    serial_first = (rows[0][0] or "").strip() in _SERIAL_HEADER
    banners = []
    for idx in range(header_rows, len(rows)):
        if idx in merged_rows:
            continue
        row = rows[idx]
        first = (row[0] or "").strip()
        if not first or any((cell or "").strip() for cell in row[1:]):
            continue
        if _PURE_SERIAL_CELL.fullmatch(first) or _SUMMARY_CELL.fullmatch(first):
            continue
        if len(first) >= 4 or (serial_first and len(first) >= 2):
            banners.append(idx)
    return banners


def _docx_table_width_cm(source_table):
    """Return (width_cm, is_percent) for a Word table element."""
    tbl_w = source_table.find(f"./{qn('w:tblPr')}/{qn('w:tblW')}")
    w_type = tbl_w.get(qn("w:type")) if tbl_w is not None else None
    grid = source_table.find(qn("w:tblGrid"))
    grid_cols = [
        int(col.get(qn("w:w"))) / _TWIPS_PER_CM
        for col in (grid.findall(qn("w:gridCol")) if grid is not None else ())
        if (col.get(qn("w:w")) or "").isdigit()
    ]
    grid_sum = sum(grid_cols)
    if w_type == "dxa" and (tbl_w.get(qn("w:w")) or "").isdigit():
        explicit = int(tbl_w.get(qn("w:w"))) / _TWIPS_PER_CM
        if explicit > 0:
            return (max(explicit, grid_sum) if grid_sum else explicit), False
    if grid_sum > 0:
        return grid_sum, w_type == "pct"
    return None, w_type == "pct"


def _portrait_a4_geometry(default_geometry, source_section, table_width_cm, is_percent):
    """Return unified A4 portrait geometry only when a source table exceeds default text width."""
    a4_w, a4_h, def_l, def_r, def_t, def_b, _ = default_geometry
    default_text_cm = (a4_w - def_l - def_r) / _EMU_PER_CM
    if table_width_cm is not None and table_width_cm <= default_text_cm + 0.05:
        return None
    src_geom = _issued_form_geometry(source_section) if source_section is not None else None
    src_lr_cm = min(src_geom[2], src_geom[3]) / _EMU_PER_CM if src_geom is not None else _WIDE_PORTRAIT_MARGIN_CM
    if table_width_cm is None or is_percent or table_width_cm <= (a4_w / _EMU_PER_CM) - 2 * _WIDE_PORTRAIT_MARGIN_CM + 0.05:
        lr_cm = max(_MIN_PORTRAIT_MARGIN_CM, min(_WIDE_PORTRAIT_MARGIN_CM, round(src_lr_cm, 1)))
    else:
        needed_cm = ((a4_w / _EMU_PER_CM) - table_width_cm) / 2.0
        lr_cm = max(_MIN_PORTRAIT_MARGIN_CM, min(_WIDE_PORTRAIT_MARGIN_CM, int(needed_cm * 10) / 10.0))
    tb_cm = min(def_t / _EMU_PER_CM, _WIDE_PORTRAIT_MARGIN_CM)
    lr, tb = Cm(lr_cm), Cm(tb_cm)
    return (a4_w, a4_h, lr, lr, tb, tb, 0)


def _is_top_level_chapter_heading(block):
    if block.get("type") != "heading" or block.get("level", 1) != 1:
        return False
    text = (block.get("text") or "").strip()
    return not _SUBSECTION_HEADING_RE.match(text)


def _is_review_index_chapter(key, blocks):
    if key in {"review_index", "review", "index", "navigation", "eval_index"}:
        return True
    first = next((b for b in blocks if b.get("type") in {"heading", "title"}), None)
    return bool(first and _REVIEW_INDEX_HEADING_RE.search(first.get("text") or ""))


def _heading_stem(text):
    cleaned = re.sub(r"[（(][^（）()]*[）)]", "", text or "")
    return re.sub(r"[\s　:：—\-–_、，,。.；;]+", "", cleaned).strip()


def _is_orphan_duplicate_heading(role, chapters, ch_index, blocks, block_index):
    """Detect an empty trailing heading duplicated by the immediately following chapter's first heading."""
    if role != "bid" or len(blocks) < 2 or block_index != len(blocks) - 1:
        return False
    block = blocks[block_index]
    if block.get("type") != "heading":
        return False
    next_first = next((nxt[0] for _, nxt in chapters[ch_index + 1:] if nxt), None)
    if not next_first or next_first.get("type") != "heading":
        return False
    stem = _heading_stem(block.get("text"))
    return bool(stem) and stem == _heading_stem(next_first.get("text"))


def _table(d,block,style,*,force_landscape=None,approved_edits=None):
    source_table = block["type"] == "source_table"
    options = block
    if source_table:
        import knowledge
        locator = {"source_id": block["source_id"]} if "source_id" in block else {}
        native=knowledge.tender_table(block["page"],block["table"],**locator)
        template_rows = native["rows"]
        rows = deepcopy(template_rows)
        for i,j,text in block.get("fills",[]):
            if not (0<=i<len(rows) and 0<=j<len(rows[i])):
                raise ValueError(f"填表坐标超界：{i},{j}")
            original_cell = template_rows[i][j] or ""
            if original_cell.strip():
                raise ValueError("PDF 原表 fills 仅可填写空白单元格，不得改写固定文字（非空模板格请用 cell_edits 原位替换）")
            rows[i][j]=_check_text(text)
        pdf_edits_by_cell = {}
        for i, j, before, after in _source_cell_edits(block):
            if not (0 <= i < len(rows) and 0 <= j < len(rows[i])):
                raise ValueError(f"cell_edits 坐标超界：{i},{j}")
            if any(isinstance(f, (list, tuple)) and len(f) >= 2 and f[0] == i and f[1] == j
                   for f in block.get("fills", [])):
                raise ValueError("source_table 同一单元格不可同时出现在 fills 和 cell_edits 中")
            pdf_edits_by_cell.setdefault((i, j), []).append(
                (before, after, f"source_table.cell_edits 第{i}行第{j}列")
            )
        for (i, j), ops in pdf_edits_by_cell.items():
            rows[i][j] = _apply_plain_text_edits(template_rows[i][j] or "", ops, approved_edits=approved_edits)
        extra_rows = _append_rows(block)
        options = {**native, **block}
        if extra_rows:
            ncols_pdf = len(rows[0])
            if len(extra_rows[0]) != ncols_pdf:
                raise ValueError(f"PDF 原表 append_rows 列数（{len(extra_rows[0])}）与原表（{ncols_pdf}）不一致")
            summary_tail = len(rows) >= 3 and _is_summary_row_cells(rows[-1])
            insert_at = len(rows) - 1 if summary_tail else len(rows)
            rows = rows[:insert_at] + extra_rows + rows[insert_at:]
            if summary_tail and options.get("merges"):
                delta = len(extra_rows)
                options["merges"] = [
                    [r0 + (delta if r0 >= insert_at else 0), c0, r1 + (delta if r1 >= insert_at else 0), c1]
                    for r0, c0, r1, c1 in options["merges"]
                ]
            if native.get("row_heights_cm"):
                h_src = list(native["row_heights_cm"])
                tpl_h = h_src[insert_at - 1] if 0 < insert_at <= len(h_src) else h_src[-1]
                options["row_heights_cm"] = h_src[:insert_at] + [tpl_h] * len(extra_rows) + h_src[insert_at:]
    else:
        template_rows = rows = block["rows"]
    n=len(rows[0])
    if "header_rows" in block:
        header_rows = block["header_rows"]
    else:
        label = "".join((template_rows[0][0] or "").split()).strip("：:")
        header_name = re.split(r"[（(]", label, maxsplit=1)[0]
        list_header = label.startswith(("序号", "编号", "优先级", "条款", "评审条款", "评审项", "字段")) or header_name in {
            "项目", "项目类别", "项目分类",
        }
        form_field = "序号" not in label and any(field in label for field in (
            "姓名", "响应人名称", "投标人名称", "单位名称", "项目名称", "法定代表人",
        ))
        key_value_form = (n == 2 and not list_header) or (source_table and (n == 1 or len(rows) == 1 or form_field))
        header_rows = 0 if key_value_form else 1
    t=d.add_table(rows=len(rows),cols=n)
    for i,row in enumerate(rows):
        for j,value in enumerate(row):
            _add_text(t.cell(i,j).paragraphs[0],value or "")
    wide = n >= 7
    widths = options.get("widths") or (_wide_table_weights(rows) if wide and not source_table else [1] * n)
    if len(widths)!=n or not all(isinstance(x,(int,float)) and x>0 for x in widths):
        raise ValueError("列宽数量或数值无效")
    landscape = _landscape_table(block) if force_landscape is None else bool(force_landscape)
    table_options = {"table_pt": 9} if wide else {}
    if landscape:
        table_options["body_line_spacing"] = 1.0
    table_style = style.model_copy(update=table_options) if table_options else style
    _format_table(d,t,widths,table_style,header_rows=header_rows,tight_cells=wide or landscape)
    heights = options.get("row_heights_cm", []) if source_table else []
    if "min_row_height_cm" in block:
        heights = [block["min_row_height_cm"]] * len(rows)
    for row, height in zip(t.rows, heights):
        row.height = Cm(height)
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    for i, row in enumerate(t.rows):
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                for link in paragraph.hyperlinks:
                    for run in link.runs:
                        _font(run, name=table_style.font_family, size=table_style.table_pt,
                              bold=True if i < header_rows else None)
    explicit_merges = list(options.get("merges", []))
    auto_banners = [] if source_table else _auto_group_banner_rows(rows, header_rows, explicit_merges)
    for r,c,r2,c2 in explicit_merges:
        if not(0<=r<=r2<len(rows) and 0<=c<=c2<n):
            raise ValueError("合并范围越界")
        if not source_table:
            lead = (rows[r][c] or "").strip()
            if lead:
                covered = [(rr, cc) for rr in range(r, r2 + 1) for cc in range(c, c2 + 1) if (rr, cc) != (r, c)]
                tail_vals = [(rows[rr][cc] or "").strip() for rr, cc in covered if (rows[rr][cc] or "").strip()]
                repeated_sub = (
                    r == r2 and len(tail_vals) >= 1 and len(set(tail_vals)) == 1
                    and tail_vals[0] in lead and not REF.search(tail_vals[0])
                )
                for rr, cc in covered:
                    val = (rows[rr][cc] or "").strip()
                    if val and not REF.search(val) and (val == lead or repeated_sub):
                        t.cell(rr, cc).text = ""
        merged = t.cell(r,c).merge(t.cell(r2,c2))
        if not source_table:
            for extra in list(merged.paragraphs[1:]):
                if not extra.text.strip():
                    extra._p.getparent().remove(extra._p)
            if r == r2 and c == 0 and c2 == n - 1 and r >= header_rows and len(merged.paragraphs) == 1:
                banner_p = merged.paragraphs[0]
                banner_p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                banner_p.paragraph_format.keep_with_next = True
                for run in banner_p.runs:
                    _font(run, name=table_style.font_family, size=table_style.table_pt, bold=True)
    for r in auto_banners:
        merged = t.cell(r, 0).merge(t.cell(r, n - 1))
        for extra in list(merged.paragraphs[1:]):
            if not extra.text.strip():
                extra._p.getparent().remove(extra._p)
        banner_p = merged.paragraphs[0]
        banner_p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        banner_p.paragraph_format.keep_with_next = True
        for run in banner_p.runs:
            _font(run, name=table_style.font_family, size=table_style.table_pt, bold=True)
    _keep_rows_whole(t._tbl)
    if source_table:
        _keep_short_fixed_table(t, d.sections[-1])
    return t.cell(0,0).paragraphs[0]


_WORD_IMAGE_MAX_EDGE_PX = 1800
_WORD_IMAGE_JPEG_QUALITY = 82
_WORD_IMAGE_MIN_SAVING_RATIO = 0.85


def _prepare_word_image(data: bytes) -> tuple[bytes, int, int]:
    """Compress embedded Word scan copies without mutating frozen archive originals.

    Uses max 1800px long edge (~223 DPI at 20.5cm print height) and 4:4:4 JPEG (q=82)
    so red official seals and fine contract digits stay sharp while cutting ~80% bloat.
    """
    with Image.open(BytesIO(data)) as img:
        orig_w, orig_h = img.size
        needs_resize = max(orig_w, orig_h) > _WORD_IMAGE_MAX_EDGE_PX
        # Skip tiny icons/line-art that don't need downscaling.
        if not needs_resize and len(data) < 64 * 1024:
            return data, orig_w, orig_h
        if img.mode == "L":
            prepared = img.copy()
        elif img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, mask=rgba.getchannel("A"))
            prepared = canvas
        else:
            prepared = img.convert("RGB")
        if needs_resize:
            prepared.thumbnail((_WORD_IMAGE_MAX_EDGE_PX, _WORD_IMAGE_MAX_EDGE_PX), Image.Resampling.LANCZOS)
        out_w, out_h = prepared.size
        save_kwargs = {"format": "JPEG", "quality": _WORD_IMAGE_JPEG_QUALITY, "optimize": True}
        if prepared.mode == "RGB":
            save_kwargs["subsampling"] = 0
        try:
            buf = BytesIO()
            prepared.save(buf, **save_kwargs)
        except OSError:
            # High-entropy scans can exceed libjpeg's in-memory MAXBLOCK with optimize=True.
            try:
                buf = BytesIO()
                prepared.save(buf, **{**save_kwargs, "optimize": False})
            except OSError:
                return data, orig_w, orig_h
        candidate = buf.getvalue()
        if len(candidate) <= len(data) * _WORD_IMAGE_MIN_SAVING_RATIO:
            return candidate, out_w, out_h
        if needs_resize:
            png_buf = BytesIO()
            prepared.save(png_buf, format="PNG", optimize=True)
            resized_png = png_buf.getvalue()
            if len(resized_png) < len(data):
                return resized_png, out_w, out_h
        return data, orig_w, orig_h


def _picture(d,item,caption,*,page_break_before=False,max_height_cm=20.0):
    import knowledge
    raw,_=knowledge.evidence_image(item)
    data, w, h = _prepare_word_image(raw)
    if caption:
        label=d.add_paragraph()
        _add_text(label, caption)
        label.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _indent(label._p, 0, 12)
        label.paragraph_format.keep_with_next=True
    p=d.add_paragraph()
    p.alignment=WD_ALIGN_PARAGRAPH.CENTER
    _indent(p._p, 0, 12)
    if page_break_before:
        (label if caption else p).paragraph_format.page_break_before=True
    p.add_run().add_picture(BytesIO(data),width=Cm(min(15.7,max_height_cm*w/h)))
    return p


def _strip_cant_split(tr_element):
    tr_pr = tr_element.find(qn("w:trPr"))
    if tr_pr is None:
        return
    for node in list(tr_pr.findall(qn("w:cantSplit"))):
        tr_pr.remove(node)


def _evidence_card(d, block, style, *, page_break_before=False):
    """Render a reusable proof card with cross-page repeating header rows (e.g. 姓名|职务 + scans)."""
    import knowledge

    card_style = style or DocumentStyle()
    caption_p = None
    if block.get("caption"):
        caption_p = d.add_paragraph()
        _add_text(caption_p, block["caption"])
        caption_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _indent(caption_p._p, 0, card_style.body_pt)
        caption_p.paragraph_format.keep_with_next = True
        if page_break_before:
            caption_p.paragraph_format.page_break_before = True

    eids: list[str] = []
    if block.get("group_id"):
        pages = knowledge.evidence_group(block["group_id"])
        if not pages and not block.get("placeholder"):
            raise ValueError("证据组为空")
        eids = [p["evidence_id"] for p in pages]
    elif block.get("evidence_ids"):
        eids = list(block["evidence_ids"])

    hrows = block["header_rows"]
    ncols = len(hrows[0])
    repeat = block.get("repeat_header", True)
    t = d.add_table(rows=len(hrows) + 1, cols=ncols)
    for r_idx, row in enumerate(hrows):
        for c_idx, val in enumerate(row):
            _add_text(t.cell(r_idx, c_idx).paragraphs[0], val or "")
    widths = block.get("widths") or [1] * ncols
    _format_table(d, t, widths, card_style, header_rows=len(hrows) if repeat else 0)
    # Bold only the label row (row 0); keep row 1+ centered regular so value rows stay clean like real bids.
    for r_idx in range(1, len(hrows)):
        for cell in t.rows[r_idx].cells:
            for paragraph in cell.paragraphs:
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                for run in paragraph.runs:
                    _font(run, name=card_style.font_family, size=card_style.table_pt, bold=False)

    body_row = t.rows[len(hrows)]
    # CRITICAL: allow the image container row to split cleanly across pages while header_rows repeats!
    _strip_cant_split(body_row._tr)
    body_cell = t.cell(len(hrows), 0).merge(t.cell(len(hrows), ncols - 1)) if ncols > 1 else t.cell(len(hrows), 0)
    for extra in list(body_cell.paragraphs[1:]):
        if not extra.text.strip():
            extra._p.getparent().remove(extra._p)

    used_first = False
    for eid in eids:
        raw, _ = knowledge.evidence_image(eid)
        data, w, h = _prepare_word_image(raw)
        p = body_cell.paragraphs[0] if not used_first else body_cell.add_paragraph()
        used_first = True
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _indent(p._p, 0, card_style.table_pt)
        p.paragraph_format.space_before = Pt(3)
        p.paragraph_format.space_after = Pt(4)
        p.add_run().add_picture(BytesIO(data), width=Cm(min(14.8, 18.0 * w / h)))

    if block.get("placeholder"):
        p = body_cell.paragraphs[0] if not used_first else body_cell.add_paragraph()
        used_first = True
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _indent(p._p, 0, card_style.table_pt)
        p.paragraph_format.space_before = Pt(6)
        p.paragraph_format.space_after = Pt(6)
        _add_text(p, block["placeholder"])
        if not eids:
            body_row.height = Cm(4.2)
            body_row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST

    anchor_p = caption_p if caption_p is not None else t.cell(0, 0).paragraphs[0]
    if page_break_before and caption_p is None:
        anchor_p.paragraph_format.page_break_before = True
    return anchor_p


def _image_grid(d, block, style, *, page_break_before=False):
    """Render a multi-column image or blank paste-box grid (e.g. side-by-side ID cards)."""
    import knowledge

    grid_style = style or DocumentStyle()
    caption_p = None
    if block.get("caption"):
        caption_p = d.add_paragraph()
        _add_text(caption_p, block["caption"])
        caption_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _indent(caption_p._p, 0, grid_style.body_pt)
        caption_p.paragraph_format.keep_with_next = True
        if page_break_before:
            caption_p.paragraph_format.page_break_before = True

    cols = int(block.get("columns", 2))
    cells = block["cells"]
    nrows = (len(cells) + cols - 1) // cols
    t = d.add_table(rows=nrows, cols=cols)
    _format_table(d, t, [1] * cols, grid_style, header_rows=0)
    col_max_w_cm = max(4.2, (15.0 / cols) - 0.5)
    explicit_h = block.get("min_row_height_cm")
    row_has_image = [False] * nrows

    for idx, spec in enumerate(cells):
        r, c = divmod(idx, cols)
        cell = t.cell(r, c)
        used_first = False
        if spec.get("label"):
            lp = cell.paragraphs[0]
            used_first = True
            lp.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _indent(lp._p, 0, grid_style.table_pt)
            lp.paragraph_format.space_before = Pt(2)
            lp.paragraph_format.space_after = Pt(3)
            _add_text(lp, spec["label"])
            for run in lp.runs:
                _font(run, name=grid_style.font_family, size=grid_style.table_pt, bold=True)

        eids: list[str] = []
        if spec.get("evidence_id"):
            eids = [spec["evidence_id"]]
        elif spec.get("evidence_ids"):
            eids = list(spec["evidence_ids"])
        elif spec.get("group_id"):
            eids = [p["evidence_id"] for p in knowledge.evidence_group(spec["group_id"])]

        max_h_cm = 8.5 if len(eids) >= 2 else 11.0
        for eid in eids:
            row_has_image[r] = True
            raw, _ = knowledge.evidence_image(eid)
            data, w, h = _prepare_word_image(raw)
            ip = cell.paragraphs[0] if not used_first else cell.add_paragraph()
            used_first = True
            ip.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _indent(ip._p, 0, grid_style.table_pt)
            ip.paragraph_format.space_before = Pt(2)
            ip.paragraph_format.space_after = Pt(3)
            ip.add_run().add_picture(BytesIO(data), width=Cm(min(col_max_w_cm, max_h_cm * w / h)))

        if spec.get("placeholder"):
            pp = cell.paragraphs[0] if not used_first else cell.add_paragraph()
            used_first = True
            pp.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _indent(pp._p, 0, grid_style.table_pt)
            pp.paragraph_format.space_before = Pt(4)
            pp.paragraph_format.space_after = Pt(4)
            _add_text(pp, spec["placeholder"])

    for r_idx, row in enumerate(t.rows):
        if explicit_h is not None:
            row.height = Cm(float(explicit_h))
            row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        elif not row_has_image[r_idx]:
            row.height = Cm(5.0)
            row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST

    anchor_p = caption_p if caption_p is not None else t.cell(0, 0).paragraphs[0]
    if page_break_before and caption_p is None:
        anchor_p.paragraph_format.page_break_before = True
    return anchor_p


def _field_instructions(body):
    """Read simple fields and join complex field codes in document order."""
    instruction_text = qn("w:instrText")
    simple_field = qn("w:fldSimple")
    field_character = qn("w:fldChar")
    stack = []
    for element in body.iter(instruction_text, simple_field, field_character):
        if element.tag == instruction_text:
            if stack and stack[-1] is not None:
                stack[-1].append(element.text or "")
            elif element.text and element.text.strip():
                yield element.text
        elif element.tag == simple_field:
            yield element.get(qn("w:instr"), "")
        else:
            kind = element.get(qn("w:fldCharType"))
            if kind == "begin":
                stack.append([])
            elif stack and kind in {"separate", "end"}:
                chunks = stack[-1] if kind == "separate" else stack.pop()
                if chunks is not None:
                    yield "".join(chunks)
                if kind == "separate":
                    stack[-1] = None
    for chunks in stack:
        if chunks is not None:
            yield "".join(chunks)


_FIELD_CONTROL = qn("w:fldChar")
_FIELD_INSTRUCTION = qn("w:instrText")
_SIMPLE_FIELD = qn("w:fldSimple")
_FIELD_TYPE = qn("w:fldCharType")
_FIELD_TEXT = {qn("w:" + name) for name in ("t", "tab", "br", "cr", "noBreakHyphen", "softHyphen", "sym")}
_FIELD_OBJECTS = {qn(name) for name in ("w:drawing", "w:object", "w:pict", "m:oMath", "m:oMathPara")}
_FIELD_CONTENT = _FIELD_TEXT | _FIELD_OBJECTS | {qn("w:delText")}
_SAFE_FORM_FIELDS = {"PAGE", "NUMPAGES", "PAGEREF", "TOC"}
_FORM_FIELD_NAME = re.compile(r'^\s*[A-Za-z]+\s+(?:"([^"]+)"|([^\s\\]+))')
_FORM_PLACEHOLDER = "【待办-P2：核填原表字段】"


def _safe_form_field(instruction):
    command = re.match(r"\s*([A-Za-z]+)(?=\s|\\|$)", instruction)
    return command is not None and command[1].upper() in _SAFE_FORM_FIELDS


@dataclass(eq=False)
class _FormField:
    hidden_by: tuple
    code: list[str] = field(default_factory=list)
    controls: list = field(default_factory=list)
    cached: list = field(default_factory=list)
    wrapper: object | None = None
    separator: bool = False
    closed: bool = False
    nested_code: bool = False
    nested_result: bool = False

    @property
    def supported(self):
        return (self.closed and not self.hidden_by
                and not self.nested_code and _safe_form_field("".join(self.code)))

    def placeholder_name(self):
        if not self.closed or self.hidden_by or self.supported or self.nested_result:
            return None
        if any(node.tag in _FIELD_OBJECTS or node.tag == qn("w:sym") for node in self.cached):
            return None
        shown = _form_key("".join(_field_result_text(node) for node in self.cached))
        match = _FORM_FIELD_NAME.match("".join(self.code))
        name = _form_key(match[1] or match[2]) if match else ""
        if not shown or shown == name or re.fullmatch(r"input[0-9]+", shown):
            return name
        return None

    def insertion_anchor(self):
        if self.cached:
            return next((node for node in self.cached if node.tag == qn("w:t")), self.cached[0])
        if self.wrapper is not None:
            return self.wrapper
        return next((node for node in self.controls if node.get(_FIELD_TYPE) == "separate"), self.controls[-1])


def _field_result_text(node):
    if node.tag == qn("w:t"):
        return node.text or ""
    if node.tag in {qn("w:tab"), qn("w:br"), qn("w:cr")}:
        return " "
    if node.tag in {qn("w:noBreakHyphen"), qn("w:softHyphen")}:
        return "-"
    return ""


def _write_form_field(anchor, replacement, *, todo):
    # Insert at the original cached value, keeping surrounding text even when
    # the input producer used the same w:r for field controls and visible text.
    if anchor.tag == _SIMPLE_FIELD:
        run = OxmlElement("w:r")
        if (cached_run := anchor.find(qn("w:r"))) is not None and cached_run.rPr is not None:
            run.append(deepcopy(cached_run.rPr))
        anchor.append(run)
    else:
        original_run = anchor.getparent()
        if original_run is None or original_run.tag != qn("w:r"):
            raise ValueError("原表域没有可安全写入的显示位置")
        run = OxmlElement("w:r")
        if original_run.rPr is not None:
            run.append(deepcopy(original_run.rPr))
        earlier = [node for node in original_run[:original_run.index(anchor)] if node is not original_run.rPr]
        if earlier:
            prefix = OxmlElement("w:r")
            prefix.attrib.update(original_run.attrib)
            if original_run.rPr is not None:
                prefix.append(deepcopy(original_run.rPr))
            prefix.extend(earlier)
            original_run.addprevious(prefix)
        original_run.addprevious(run)
    display = Run(run, None)
    display.text = replacement
    if todo:
        _style_todo_run(display)


def _flatten_form_fields(body, replacements=None, *, filled_cells=()):
    """Keep supported fields and visible results, marking invalid cached placeholders."""
    fields, stack, cached_content, remove = [], [], [], []
    simple = {}
    for node in body.iter():
        tag = node.tag
        if tag == _SIMPLE_FIELD or tag == _FIELD_CONTROL and node.get(_FIELD_TYPE) == "begin":
            for parent in node.iterancestors(_SIMPLE_FIELD):
                simple[parent].nested_result = True
            for parent in stack:
                if parent.separator:
                    parent.nested_result = True
        if tag == _FIELD_CONTROL:
            kind = node.get(_FIELD_TYPE)
            if kind == "begin":
                if stack and not stack[-1].separator:
                    stack[-1].nested_code = True
                current = _FormField(tuple(parent for parent in stack if not parent.separator))
                current.controls.append(node)
                fields.append(current)
                stack.append(current)
            elif not stack or kind not in {"separate", "end"}:
                remove.append(node)
            elif kind == "end":
                current = stack.pop()
                current.controls.append(node)
                current.closed = True
            elif stack[-1].separator:
                remove.append(node)
            else:
                stack[-1].controls.append(node)
                stack[-1].separator = True
        elif tag == _FIELD_INSTRUCTION:
            if stack and not stack[-1].separator:
                stack[-1].code.append(node.text or "")
                stack[-1].controls.append(node)
            else:
                remove.append(node)
        elif tag == _SIMPLE_FIELD:
            hidden_by = tuple(parent for parent in stack if not parent.separator)
            if hidden_by:
                stack[-1].nested_code = True
            item = _FormField(hidden_by, [node.get(qn("w:instr"), "")], wrapper=node, closed=True)
            simple[node] = item
            fields.append(item)
        elif tag in _FIELD_CONTENT and (stack or simple):
            owners = tuple(stack) + tuple(simple[parent] for parent in node.iterancestors(_SIMPLE_FIELD))
            if owners:
                cached_content.append((node, owners, tuple(parent for parent in stack if not parent.separator)))
        elif tag in {qn("w:delInstrText"), qn("w:fldData"), qn("w:ffData")}:
            remove.append(node)

    for item in fields:
        if not item.supported:
            remove.extend(item.controls)
    for node, owners, in_code in cached_content:
        # Only a delimited code region can distinguish results from display.
        if any(owner.separator for owner in in_code):
            remove.append(node)
        elif node.tag != qn("w:delText"):
            for owner in owners:
                if owner.wrapper is not None or owner.separator and owner not in in_code:
                    owner.cached.append(node)

    replacements = replacements or {}
    pending = [(item, name) for item in fields if (name := item.placeholder_name()) is not None]
    used = set()
    for ordinal, (item, name) in enumerate(pending, start=1):
        anchor = item.insertion_anchor()
        if any(cell in filled_cells for cell in anchor.iterancestors(qn("w:tc"))):
            continue
        keys = replacements.keys() & {name, str(ordinal)}
        if len(keys) > 1:
            raise ValueError(f"replacements 对待办域 {ordinal} 同时指定了域名和序号")
        used.update(keys)
        display = replacements[next(iter(keys))] if keys else _FORM_PLACEHOLDER
        _write_form_field(anchor, display, todo=TODO_MARKER_RE.fullmatch(display) is not None)
        remove.extend(node for node in item.cached if node.tag == qn("w:t"))
    if replacements.keys() - used:
        raise ValueError("replacements 指向不存在的待办域")
    for node in remove:
        if (parent := node.getparent()) is not None:
            parent.remove(node)
    for node, item in reversed(simple.items()):
        if item.supported:
            continue
        parent = node.getparent()
        offset = parent.index(node)
        for child in list(node):
            parent.insert(offset, child)
            offset += 1
        parent.remove(node)


def _form_table_separator():
    # WPS merges adjacent table elements on save. A blank, one-twip
    # separator keeps both source grids intact in the editable copy.
    separator = OxmlElement("w:p")
    spacing = OxmlElement("w:spacing")
    for name, value in (("before", "0"), ("after", "0"), ("line", "1"), ("lineRule", "exact")):
        spacing.set(qn("w:" + name), value)
    separator.get_or_add_pPr().append(spacing)
    return separator


def _keep_form_tables_separate(body):
    for table in body.iter(qn("w:tbl")):
        previous = table.getprevious()
        if previous is not None and previous.tag == table.tag:
            table.addprevious(_form_table_separator())


_EXTERNAL_REL_ATTRS = (qn("r:id"), qn("r:embed"), qn("r:link"))
_VML_IMAGEDATA = "{urn:schemas-microsoft-com:vml}imagedata"
_SAFE_IMAGE_REL_ATTRS = {
    qn("a:blip"): (qn("r:embed"),),
    _VML_IMAGEDATA: (qn("r:id"), qn("r:embed")),
}
_DRAWING_ID_TAGS = (qn("wp:docPr"), qn("pic:cNvPr"))
_P_SECT_PR = f"./{qn('w:pPr')}/{qn('w:sectPr')}"


def _has_external_rel(element):
    return any(
        isinstance(node.tag, str) and any(attr in node.attrib for attr in _EXTERNAL_REL_ATTRS)
        for node in element.iter()
    )


def _clonable_image_blob(node, attr, original):
    """Return raster image bytes when (node, attr) references an internal image part in ``original``."""
    if original is None or attr not in _SAFE_IMAGE_REL_ATTRS.get(node.tag, ()):
        return None
    rid = node.get(attr)
    if not rid:
        return None
    try:
        rel = original.part.rels.get(rid)
    except AttributeError:
        return None
    if rel is None or rel.is_external or rel.reltype != RT.IMAGE:
        return None
    try:
        raw = rel.target_part.blob
    except (AttributeError, KeyError, OSError, ValueError):
        return None
    if not raw:
        return None
    try:
        DocxImage.from_blob(raw)
        return raw
    except UnrecognizedImageError:
        try:
            with Image.open(BytesIO(raw)) as loaded:
                buf = BytesIO()
                loaded.save(buf, format="PNG")
                converted = buf.getvalue()
            DocxImage.from_blob(converted)
            return converted
        except Exception:
            return None
    except Exception:
        return None


def _has_unsupported_rel(element, original=None):
    """Return True if ``element`` references any external/non-image relationship that cannot be safely cloned."""
    for node in element.iter():
        if not isinstance(node.tag, str):
            continue
        for attr in _EXTERNAL_REL_ATTRS:
            if attr in node.attrib and _clonable_image_blob(node, attr, original) is None:
                return True
    return False


def _clone_embedded_images(element, original, document):
    """Copy internal raster images referenced inside ``element`` into ``document`` and remap rIds/drawing IDs."""
    remapped = {}
    for node in element.iter():
        if not isinstance(node.tag, str):
            continue
        for attr in _SAFE_IMAGE_REL_ATTRS.get(node.tag, ()):
            if attr not in node.attrib:
                continue
            rid = node.get(attr)
            if rid not in remapped:
                blob = _clonable_image_blob(node, attr, original)
                if blob is None:
                    raise ValueError("该 DOCX 原表无法安全装配，请核对表格块或外部关系部件")
                new_rid, _ = document.part.get_or_add_image(BytesIO(blob))
                remapped[rid] = new_rid
            node.set(attr, remapped[rid])
    id_nodes = [node for node in element.iter() if node.tag in _DRAWING_ID_TAGS and "id" in node.attrib]
    if id_nodes:
        next_id = document.part.next_id
        for node in id_nodes:
            node.set("id", str(next_id))
            next_id += 1


def _strip_outline_levels(element):
    """Strip w:outlineLvl so cloned source-form paragraphs and table cells never pollute the bid TOC."""
    for node in list(element.iter(qn("w:outlineLvl"))):
        if (parent := node.getparent()) is not None:
            parent.remove(node)


_STANDARD_DOCX_FONTS = frozenset({
    "宋体", "simsun", "新宋体", "nsimsun", "黑体", "simhei", "楷体", "kaiti",
    "仿宋", "fangsong", "微软雅黑", "microsoft yahei", "等线", "dengxian",
    "times new roman", "arial", "calibri", "cambria", "symbol", "wingdings",
    "wingdings 2", "segoe ui symbol",
})


def _sanitize_missing_fonts(element, fallback_font: str) -> None:
    """Replace obscure/proprietary fonts (e.g. 方正仿宋简体) with fallback_font to avoid WPS missing-font alerts."""
    if not fallback_font:
        return
    for rfonts in element.iter(qn("w:rFonts")):
        changed = False
        for attr in ("ascii", "hAnsi", "eastAsia", "cs"):
            key = qn(f"w:{attr}")
            val = rfonts.get(key)
            if val and val.strip().lower() not in _STANDARD_DOCX_FONTS:
                rfonts.set(key, fallback_font)
                changed = True
        if changed:
            for theme in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
                rfonts.attrib.pop(qn(f"w:{theme}"), None)


def _resolve_style_prop(style_map, style_id, prop_fn):
    seen = set()
    cur = style_id
    while cur and cur not in seen and cur in style_map:
        seen.add(cur)
        el = style_map[cur]
        val = prop_fn(el)
        if val is not None:
            return val
        based = el.find(qn("w:basedOn"))
        cur = based.get(qn("w:val")) if based is not None else None
    return None


def _is_centered_letter_title(p_elem, original_style_map) -> bool:
    """Detect standalone centered large/bold letter headings inside cloned source_section so their title size is kept."""
    txbx_tag = qn("w:txbxContent")
    texts = []
    explicit_sizes = []
    explicit_bolds = []
    for run in p_elem.findall(f".//{qn('w:r')}"):
        if next(run.iterancestors(txbx_tag), None) is not None:
            continue
        r_text = "".join(t.text or "" for t in run.findall(qn("w:t")))
        if not r_text.strip():
            continue
        texts.append(r_text)
        rpr = run.find(qn("w:rPr"))
        if rpr is not None:
            sz = rpr.find(qn("w:sz"))
            if sz is not None and (sz.get(qn("w:val")) or "").isdigit():
                explicit_sizes.append(int(sz.get(qn("w:val"))))
            b_el = rpr.find(qn("w:b"))
            if b_el is not None:
                explicit_bolds.append((b_el.get(qn("w:val")) or "1").lower() not in {"0", "false", "off"})
    plain = "".join(texts).strip()
    if not plain or len(plain) > 36 or "\n" in plain or plain.endswith(("。", "；", ";", "：", ":")):
        return False
    ppr = p_elem.find(qn("w:pPr"))
    jc = None
    pstyle = None
    if ppr is not None:
        jc_el = ppr.find(qn("w:jc"))
        if jc_el is not None:
            jc = jc_el.get(qn("w:val"))
        ps_el = ppr.find(qn("w:pStyle"))
        if ps_el is not None:
            pstyle = ps_el.get(qn("w:val"))
    if jc is None and pstyle:
        jc = _resolve_style_prop(
            original_style_map, pstyle,
            lambda el: (el.find(f"./{qn('w:pPr')}/{qn('w:jc')}").get(qn("w:val"))
                        if el.find(f"./{qn('w:pPr')}/{qn('w:jc')}") is not None else None),
        )
    if jc != "center":
        return False
    if explicit_sizes and max(explicit_sizes) >= 28:
        return True
    style_sz = _resolve_style_prop(
        original_style_map, pstyle,
        lambda el: (int(el.find(f"./{qn('w:rPr')}/{qn('w:sz')}").get(qn("w:val")))
                    if (el.find(f"./{qn('w:rPr')}/{qn('w:sz')}") is not None
                        and (el.find(f"./{qn('w:rPr')}/{qn('w:sz')}").get(qn("w:val")) or "").isdigit())
                    else None),
    ) if pstyle else None
    if style_sz is not None and style_sz >= 28:
        return True
    is_bold = (bool(explicit_bolds) and all(explicit_bolds)) or (
        not explicit_bolds and bool(pstyle and _resolve_style_prop(
            original_style_map, pstyle,
            lambda el: ((el.find(f"./{qn('w:rPr')}/{qn('w:b')}").get(qn("w:val")) or "1").lower() not in {"0", "false", "off"}
                        if el.find(f"./{qn('w:rPr')}/{qn('w:b')}") is not None else None),
        ))
    )
    return bool(is_bold and len(plain) <= 28)


def _normalize_cloned_section_typography(wrapper, original, style) -> None:
    """Unify cloned source_section body typography (font, body pt, 1.5x line spacing) to company default
    while preserving paragraph indents, alignment, underline, highlights, centered title sizes, and textbox layout."""
    if style is None:
        return
    font_family = style.font_family
    body_pt = style.body_pt
    line_val = str(round(style.body_line_spacing * 240))
    orig_styles = {
        el.get(qn("w:styleId")): el
        for el in original.styles.element.findall(qn("w:style"))
        if el.get(qn("w:styleId"))
    }
    txbx_tag = qn("w:txbxContent")
    for p_elem in list(wrapper):
        if p_elem.tag != qn("w:p"):
            continue
        is_title = _is_centered_letter_title(p_elem, orig_styles)
        plain = "".join(
            t.text or "" for t in p_elem.findall(f".//{qn('w:r')}/{qn('w:t')}")
            if next(t.iterancestors(txbx_tag), None) is None
        ).strip()
        ppr = p_elem.get_or_add_pPr()
        if plain and not is_title:
            spacing = ppr.get_or_add_spacing()
            cur_rule = (spacing.get(qn("w:lineRule")) or "").lower()
            cur_line = spacing.get(qn("w:line")) or ""
            is_tiny_exact_spacer = cur_rule == "exact" and cur_line.isdigit() and int(cur_line) < 100
            if not is_tiny_exact_spacer:
                spacing.set(qn("w:line"), line_val)
                spacing.set(qn("w:lineRule"), "auto")
        # Normalize paragraph default rPr and direct/hyperlink runs outside textboxes
        p_rpr = ppr.find(qn("w:rPr"))
        if p_rpr is None:
            p_rpr = OxmlElement("w:rPr")
            ppr.append(p_rpr)
        _typeface(p_rpr, font_family, None if is_title else body_pt)
        for run in p_elem.findall(f".//{qn('w:r')}"):
            if next(run.iterancestors(txbx_tag), None) is not None:
                continue
            rpr = run.get_or_add_rPr()
            keep_sz = is_title or rpr.find(qn("w:vertAlign")) is not None
            _typeface(rpr, font_family, None if keep_sz else body_pt)
        for txbx in p_elem.iter(txbx_tag):
            _sanitize_missing_fonts(txbx, font_family)


def _copy_form_styles(document, source, body, *, fallback_font=None):
    """Isolate inherited source formatting from the main document's styles."""
    original = source.styles.element
    target = document.styles.element
    style_id, attr = qn("w:styleId"), qn("w:val")
    styles = {item.get(style_id): item for item in original.findall(qn("w:style")) if item.get(style_id)}
    prefix = "CBForm" + hashlib.sha256(original.xml.encode()).hexdigest()[:16]
    aliases = {key: f"{prefix}S{index}" for index, key in enumerate(styles)}
    defaults = {item.get(qn("w:type")): key for key, item in styles.items()
                if item.get(qn("w:default")) in {"1", "true", "on"}}
    installed = {item.get(style_id) for item in target.findall(qn("w:style"))}

    def import_style(key):
        if key not in styles:
            return None
        alias = aliases[key]
        if alias in installed:
            return alias
        installed.add(alias)
        copy = deepcopy(styles[key])
        if _has_external_rel(copy):
            raise ValueError("该原表样式含外部部件，需使用原表工具逐表装配")
        copy.set(style_id, alias)
        copy.set(qn("w:customStyle"), "1")
        copy.attrib.pop(qn("w:default"), None)
        if (style_name := copy.find(qn("w:name"))) is None:
            style_name = OxmlElement("w:name")
            copy.insert(0, style_name)
        style_name.set(attr, alias)
        for name in ("basedOn", "next", "link"):
            if (reference := copy.find(qn("w:" + name))) is not None:
                if inherited := import_style(reference.get(attr)):
                    reference.set(attr, inherited)
                else:
                    copy.remove(reference)
        if copy.get(qn("w:type")) == "paragraph" and copy.find(qn("w:basedOn")) is None:
            _form_root_defaults(copy, original)
        _strip_outline_levels(copy)
        if fallback_font:
            _sanitize_missing_fonts(copy, fallback_font)
        target.append(copy)
        return alias

    for tag in ("pStyle", "rStyle", "tblStyle"):
        for reference in list(body.iter(qn("w:" + tag))):
            if alias := import_style(reference.get(attr)):
                reference.set(attr, alias)
            elif tag == "pStyle" and (parent := reference.getparent()) is not None:
                parent.remove(reference)
    if default_paragraph := import_style(defaults.get("paragraph")):
        for paragraph in body.iter(qn("w:p")):
            props = paragraph.get_or_add_pPr()
            if props.pStyle is None:
                props.get_or_add_pStyle().val = default_paragraph
    if default_table := import_style(defaults.get("table")):
        for table in body.iter(qn("w:tbl")):
            if table.tblPr.find(qn("w:tblStyle")) is None:
                table.tblPr.get_or_add_tblStyle().val = default_table


def _form_root_defaults(style, source_styles):
    source_ppr = source_styles.find("./" + qn("w:docDefaults") + "/" + qn("w:pPrDefault") + "/" + qn("w:pPr"))
    source_rpr = source_styles.find("./" + qn("w:docDefaults") + "/" + qn("w:rPrDefault") + "/" + qn("w:rPr"))
    ppr, rpr = style.get_or_add_pPr(), style.get_or_add_rPr()
    for target, defaults in ((ppr, source_ppr), (rpr, source_rpr)):
        if defaults is None:
            continue
        for node in defaults:
            if (current := target.find(node.tag)) is None:
                target.append(deepcopy(node))
            elif not len(node):
                for name, value in node.attrib.items():
                    if name not in current.attrib:
                        current.set(name, value)
    spacing, ind = ppr.get_or_add_spacing(), ppr.get_or_add_ind()
    for name, value in {"before": "0", "after": "0", "line": "240", "lineRule": "auto"}.items():
        if spacing.get(qn("w:" + name)) is None:
            spacing.set(qn("w:" + name), value)
    if not any(ind.get(qn("w:" + name)) is not None for name in ("firstLine", "firstLineChars", "hanging", "hangingChars")):
        ind.set(qn("w:firstLine"), "0")
        ind.set(qn("w:firstLineChars"), "0")


def _issued_form_document(source_id):
    if __package__:
        from . import knowledge
    else:
        import knowledge
    return Document(BytesIO(knowledge.tender_docx_bytes(source_id)))


def _docx_table_block(source_id, block):
    if __package__:
        from . import knowledge
    else:
        import knowledge
    return knowledge.docx_table_block(source_id, block)


def _docx_section_blocks(source_id, start_block, end_block):
    if __package__:
        from . import knowledge
    else:
        import knowledge
    return knowledge.docx_section_blocks(source_id, start_block, end_block)


_FOOTER_NOTE_CELL = re.compile(r"^(?:备注|注|说明)\s*[:：]?$")


def _is_summary_row_cells(cells) -> bool:
    first = next((str(c or "").strip() for c in cells if str(c or "").strip()), "")
    if not first:
        return False
    compact = re.sub(r"\s+", "", first)
    return bool(_SUMMARY_CELL.search(compact) or _FOOTER_NOTE_CELL.fullmatch(compact))


def _docx_append_target(tbl_elem, expected_cols: int) -> tuple[int, int] | None:
    """Return (template_row_idx, insert_before_idx) if tbl_elem can safely clone a data row for expected_cols."""
    trs = tbl_elem.findall(qn("w:tr"))
    if len(trs) < 2:
        return None
    last_texts = ["".join(tc.itertext()).strip() for tc in trs[-1].findall(qn("w:tc"))]
    if len(trs) >= 3 and _is_summary_row_cells(last_texts):
        tpl_idx, ins_idx = len(trs) - 2, len(trs) - 1
    else:
        tpl_idx, ins_idx = len(trs) - 1, len(trs)
    if tpl_idx < 1:
        return None
    tpl_tr = trs[tpl_idx]
    tcs = tpl_tr.findall(qn("w:tc"))
    if len(tcs) != expected_cols:
        return None
    # Never clone a row participating in vertical merges or nested tables
    if tpl_tr.xpath(".//w:vMerge | .//w:tbl"):
        return None
    return tpl_idx, ins_idx


def _ensure_docx_tbl_header(tr_elem):
    tr_pr = tr_elem.get_or_add_trPr()
    if tr_pr.find(qn("w:tblHeader")) is None:
        hdr = OxmlElement("w:tblHeader")
        tr_pr.insert_element_before(
            hdr, "w:tblCellSpacing", "w:jc", "w:hidden", "w:ins", "w:del", "w:trPrChange",
        )


def _docx_row_header_cells(tr_elem):
    cells = []
    for tc in tr_elem.findall(qn("w:tc")):
        tc_pr = tc.find(qn("w:tcPr"))
        span, vmerge = 1, None
        if tc_pr is not None:
            grid_span = tc_pr.find(qn("w:gridSpan"))
            if grid_span is not None and (grid_span.get(qn("w:val")) or "").isdigit():
                span = max(1, int(grid_span.get(qn("w:val"))))
            v_merge = tc_pr.find(qn("w:vMerge"))
            if v_merge is not None:
                vmerge = (v_merge.get(qn("w:val")) or "continue").lower()
        cells.append(("".join(tc.itertext()).strip(), span, vmerge))
    return cells


def _docx_is_list_header_row(cells):
    if sum(span for _, span, _ in cells) < 2:
        return False
    texts = [text for text, _, _ in cells if text]
    if not texts:
        return False
    label = "".join(texts[0].split()).strip("：:")
    head = re.split(r"[（(]", label, maxsplit=1)[0]
    if "序号" not in label and any(word in label for word in (
            "姓名", "响应人名称", "投标人名称", "单位名称", "项目名称", "法定代表人")):
        return False
    return (
        label.startswith(("序号", "编号", "序", "优先级", "条款", "评审条款", "评审项",
                          "评审项目", "评审因素", "评分项", "评分因素", "字段",
                          "设备名称", "货物名称", "产品名称", "材料名称", "品目"))
        or head in {"项目", "项目类别", "项目分类", "设备", "货物", "产品", "材料"}
    )


def _docx_repeat_header_rows(block, trs, extra_row_count=0):
    if not trs:
        return 0
    if "header_rows" in block:
        count = block["header_rows"]
        return min(count, len(trs)) if type(count) is int and count > 0 else 0
    if not extra_row_count and len(trs) + extra_row_count < 4:
        return 0
    infos = [_docx_row_header_cells(tr) for tr in trs[:4]]
    ncols = max((sum(span for _, span, _ in cells) for cells in infos), default=0)
    if ncols < 2:
        return 0
    marker = next((i for i, cells in enumerate(infos) if _docx_is_list_header_row(cells)), None)
    if marker is None:
        return 0
    for cells in infos[:marker]:
        if any(vmerge == "continue" for _, _, vmerge in cells) or not any(span > 1 for _, span, _ in cells):
            return 0
    header_rows = marker + 1
    active = set()
    for cells in infos[:header_rows]:
        pos = 0
        for _, span, vmerge in cells:
            if vmerge == "restart":
                active.update(range(pos, pos + span))
            pos += span
    for cells in infos[header_rows:]:
        if header_rows >= 4:
            break
        continued, restarts, pos = set(), set(), 0
        for _, span, vmerge in cells:
            cols = set(range(pos, pos + span))
            if vmerge == "restart":
                restarts.update(cols)
            elif vmerge == "continue":
                continued.update(cols)
            pos += span
        if not continued & active:
            break
        active = (continued & active) | restarts
        header_rows += 1
    return header_rows


def _clear_cloned_tr_for_fill(tr_elem):
    for tc in tr_elem.findall(qn("w:tc")):
        ps = tc.findall(qn("w:p"))
        if not ps:
            p = OxmlElement("w:p")
            tc.append(p)
            ps = [p]
        first_p = ps[0]
        for extra_p in ps[1:]:
            tc.remove(extra_p)
        p_pr = first_p.find(qn("w:pPr"))
        # Preserve run formatting from template row onto paragraph default rPr when missing
        if p_pr is None or p_pr.find(qn("w:rPr")) is None:
            tpl_rpr = first_p.find(f".//{qn('w:r')}/{qn('w:rPr')}")
            if tpl_rpr is not None:
                if p_pr is None:
                    p_pr = OxmlElement("w:pPr")
                    first_p.insert(0, p_pr)
                p_pr.append(deepcopy(tpl_rpr))
        for child in list(first_p):
            if child.tag != qn("w:pPr"):
                first_p.remove(child)


def _prepared_docx_table(block, original, native, *, document=None, deferred=None, approved_edits=None):
    _check_block(block)
    source_table = original.element.body[native["body_index"]]
    if source_table.tag != qn("w:tbl") or _has_unsupported_rel(source_table, original):
        raise ValueError("该 DOCX 原表无法安全装配，请核对表格块或外部关系部件")
    copy = deepcopy(source_table)
    allowed = {(slot["row"], slot["column"]) for slot in native["fillable_slots"]}
    fills = _docx_fills(block)
    if not fills.keys() <= allowed:
        raise ValueError("DOCX 原表 fills 只能填写空槽 fillable_slots；非空模板格请用 cell_edits 原位替换")
    cell_edits = _source_cell_edits(block)
    extra_rows = _append_rows(block)
    table = Table(copy, original)

    # Map each logical cell anchor (row, col) -> cell so cell_edits cannot target merge interiors
    tc_owner = {}
    anchor_cells = {}
    for r_i, source_row in enumerate(table.rows):
        for c_offset, cell in enumerate(source_row.cells):
            c_i = source_row.grid_cols_before + c_offset
            if cell._tc not in tc_owner:
                tc_owner[cell._tc] = (r_i, c_i)
                anchor_cells[(r_i, c_i)] = cell

    fill_cells = {}
    for (row, column), text in fills.items():
        source_row = table.rows[row]
        cell = source_row.cells[column - source_row.grid_cols_before]
        fill_cells[cell._tc] = (cell, text)

    edits_by_tc = {}
    for row, column, before, after in cell_edits:
        cell = anchor_cells.get((row, column))
        if cell is None:
            raise ValueError(f"DOCX 原表 cell_edits 坐标 ({row},{column}) 越界或落入合并格内部")
        edits_by_tc.setdefault(cell._tc, (cell, []))[1].append((row, column, before, after))

    all_targeted = {**fill_cells, **{tc: pair for tc, pair in edits_by_tc.items()}}
    _flatten_form_fields(copy, filled_cells=all_targeted)
    _keep_form_tables_separate(copy)

    for cell, text in fill_cells.values():
        if (any(value.strip() for value in _rendered_paragraphs(cell._tc))
                or any(_field_instructions(cell._tc)) or cell._tc.xpath(".//w:tbl | .//w:drawing | .//w:object | .//w:pict")):
            raise ValueError("DOCX 原表填槽含原文或图表，无法安全写入")
        lines = text.split("\n")
        _add_text(cell.paragraphs[0], lines[0])
        for extra_line in lines[1:]:
            _add_text(cell.add_paragraph(), extra_line)

    for cell, ops in edits_by_tc.values():
        if any(_field_instructions(cell._tc)) or cell._tc.xpath(".//w:tbl | .//w:drawing | .//w:object | .//w:pict"):
            raise ValueError("DOCX 原表目标单元格含域或图表，无法通过 cell_edits 改写")
        _apply_docx_cell_edits(cell._tc, ops, deferred=deferred, approved_edits=approved_edits)
    copy_trs = copy.findall(qn("w:tr"))
    for tr_elem in copy_trs[:_docx_repeat_header_rows(block, copy_trs, len(extra_rows))]:
        _ensure_docx_tbl_header(tr_elem)
    if extra_rows:
        target = _docx_append_target(source_table, len(extra_rows[0]))
        if target is None:
            raise ValueError("DOCX 原表 append_rows 列数与数据行模板不一致，或末行含纵向合并无法追加")
        tpl_idx, ins_idx = target
        src_tpl_tr = source_table.findall(qn("w:tr"))[tpl_idx]
        anchor_tr = copy_trs[ins_idx] if ins_idx < len(copy_trs) else None
        for row_vals in extra_rows:
            new_tr = deepcopy(src_tpl_tr)
            _clear_cloned_tr_for_fill(new_tr)
            if anchor_tr is not None:
                anchor_tr.addprevious(new_tr)
            else:
                copy.append(new_tr)
        # Populate appended rows via python-docx Table wrapper so _add_text handles TODO & link highlights
        expanded_table = Table(copy, original)
        for offset, row_vals in enumerate(extra_rows):
            row_obj = expanded_table.rows[ins_idx + offset]
            for c_idx, val in enumerate(row_vals):
                _add_text(row_obj.cells[c_idx].paragraphs[0], val)
    _keep_rows_whole(copy)
    _strip_outline_levels(copy)
    if document is not None:
        _clone_embedded_images(copy, original, document)
    return copy


def _template_run_rpr(p_elem):
    picked = None
    for run in p_elem.findall(qn("w:r")):
        rpr = run.find(qn("w:rPr"))
        if rpr is not None and any((t.text or "").strip() for t in run.findall(qn("w:t"))):
            picked = deepcopy(rpr)
            break
    if picked is None:
        for run in p_elem.findall(qn("w:r")):
            rpr = run.find(qn("w:rPr"))
            if rpr is not None:
                picked = deepcopy(rpr)
                break
    if picked is None:
        p_pr = p_elem.find(qn("w:pPr"))
        if p_pr is not None and (p_rpr := p_pr.find(qn("w:rPr"))) is not None:
            picked = deepcopy(p_rpr)
    if picked is not None:
        for hl in list(picked.findall(qn("w:highlight"))):
            if (hl.get(qn("w:val")) or "").lower() == "none":
                picked.remove(hl)
    return picked


def _apply_template_rpr(run_elem, tpl_rpr, *, in_hyperlink=False):
    if tpl_rpr is None:
        return
    existing = run_elem.find(qn("w:rPr"))
    is_todo = existing is not None and existing.find(qn("w:highlight")) is not None
    if existing is None and not in_hyperlink:
        run_elem.insert(0, deepcopy(tpl_rpr))
        return
    merged = deepcopy(tpl_rpr)
    if is_todo or in_hyperlink:
        for tag in ("w:color", "w:b", "w:bCs", "w:highlight", "w:shd", "w:u", "w14:textFill"):
            for node in list(merged.findall(qn(tag))):
                merged.remove(node)
    if existing is not None:
        run_elem.remove(existing)
    run_elem.insert(0, merged)
    run_obj = Run(run_elem, None)
    if in_hyperlink:
        run_obj.underline = True
        run_obj.font.color.rgb = RGBColor(0x05, 0x63, 0xC1)
    if is_todo:
        _style_todo_run(run_obj, keep_color=in_hyperlink)


def _rewrite_cloned_paragraph(p_elem, original, new_text):
    tpl_rpr = _template_run_rpr(p_elem)
    for child in list(p_elem):
        if child.tag != qn("w:pPr"):
            p_elem.remove(child)
    para = Paragraph(p_elem, original)
    _add_text(para, new_text)
    if tpl_rpr is not None:
        for child in p_elem:
            if child.tag == qn("w:r"):
                _apply_template_rpr(child, tpl_rpr, in_hyperlink=False)
            elif child.tag == qn("w:hyperlink"):
                for hrun in child.findall(qn("w:r")):
                    _apply_template_rpr(hrun, tpl_rpr, in_hyperlink=True)


def _prepared_docx_section(block, original, section_info, *, document=None, deferred=None, approved_edits=None):
    _check_block(block)
    entries = section_info["blocks"]
    if not entries:
        raise ValueError("source_section 区间为空")
    wrapper = OxmlElement("w:body")
    cloned = []
    break_only_blocks = set()
    for entry in entries:
        src_p = original.element.body[entry["body_index"]]
        if src_p.tag != qn("w:p"):
            raise ValueError("该 DOCX 原段含外部部件或非段落元素，无法通过 source_section 安全克隆")
        p_copy = deepcopy(src_p)
        has_page_br = bool(p_copy.xpath(".//w:br[@w:type='page']"))
        for br in list(p_copy.xpath(".//w:br[@w:type='page'] | .//w:lastRenderedPageBreak")):
            if (parent := br.getparent()) is not None:
                parent.remove(br)
        p_pr = p_copy.find(qn("w:pPr"))
        if p_pr is not None:
            for tag in (qn("w:pageBreakBefore"), qn("w:sectPr")):
                for node in list(p_pr.findall(tag)):
                    p_pr.remove(node)
        # Validate relationships AFTER stripping w:sectPr so section-break header/footer references
        # (which are never copied into the target bid) do not falsely block cloning.
        if _has_unsupported_rel(p_copy, original):
            raise ValueError("该 DOCX 原段含外部部件或非段落元素，无法通过 source_section 安全克隆")
        if has_page_br and not Paragraph(p_copy, original).text.strip() and not p_copy.xpath(".//w:drawing | .//w:object | .//w:pict"):
            break_only_blocks.add(entry["block"])
        wrapper.append(p_copy)
        cloned.append((entry["block"], p_copy))

    _flatten_form_fields(wrapper)
    _strip_outline_levels(wrapper)

    edits = _source_section_edits(block)
    if edits:
        original_texts = {
            blk_no: _paragraph_plain_text(p_el).replace("\r\n", "\n") for blk_no, p_el in cloned
        }
        ops_by_block = {}
        for target_blk, before, after in edits:
            if target_blk is not None:
                if target_blk not in original_texts:
                    raise ValueError(f"source_section.edits 块号 {target_blk} 不在所选区间内")
                hits = original_texts[target_blk].count(before)
                if hits == 0:
                    raise ValueError(f"source_section.edits 第 {target_blk} 块未找到原文片段")
                if hits > 1:
                    raise ValueError(f"source_section.edits 第 {target_blk} 块原文片段出现多次，请扩大 before 上下文")
                ops_by_block.setdefault(target_blk, []).append(
                    (before, after, f"source_section.edits 第 {target_blk} 块")
                )
            else:
                matched_blocks = [
                    (blk_no, txt.count(before))
                    for blk_no, txt in original_texts.items() if txt.count(before) > 0
                ]
                total_hits = sum(cnt for _, cnt in matched_blocks)
                if total_hits == 0:
                    raise ValueError("source_section.edits 未在所选区间找到原文片段")
                if total_hits > 1:
                    raise ValueError("source_section.edits 原文片段在区间内出现多次，请改用 [块号, before, after] 或扩大 before 上下文")
                hit_blk = matched_blocks[0][0]
                ops_by_block.setdefault(hit_blk, []).append(
                    (before, after, f"source_section.edits 第 {hit_blk} 块")
                )
        cloned_by_block = {blk_no: p_el for blk_no, p_el in cloned}
        for blk_no, ops in ops_by_block.items():
            p_el = cloned_by_block[blk_no]
            if any(_field_instructions(p_el)) or p_el.xpath(".//w:tbl | .//w:drawing | .//w:object | .//w:pict"):
                raise ValueError(f"source_section 第 {blk_no} 块含域或图表，无法通过 edits 改写")
            _apply_surgical_paragraph_edits(
                p_el, original_texts[blk_no], ops, deferred=deferred, approved_edits=approved_edits
            )
            break_only_blocks.discard(blk_no)

    # Drop leading/trailing pure page-break spacer paragraphs so cloning never creates stray blank pages.
    while len(cloned) > 1 and cloned[0][0] in break_only_blocks:
        _, drop_el = cloned.pop(0)
        wrapper.remove(drop_el)
    while len(cloned) > 1 and cloned[-1][0] in break_only_blocks:
        _, drop_el = cloned.pop()
        wrapper.remove(drop_el)

    if document is not None:
        _clone_embedded_images(wrapper, original, document)
    return wrapper


def _copy_docx_section(document, block, original, section_info, *, page_break_before=False, style=None, approved_edits=None):
    wrapper = _prepared_docx_section(block, original, section_info, document=document, approved_edits=approved_edits)
    fallback_font = style.font_family if style is not None else None
    _copy_form_styles(document, original, wrapper, fallback_font=fallback_font)
    _normalize_cloned_section_typography(wrapper, original, style)
    end = document.element.body.sectPr
    inserted = []
    for element in list(wrapper):
        if element.tag == qn("w:p"):
            end.addprevious(element)
            inserted.append(element)
    if not inserted:
        p = document.add_paragraph("")
    else:
        p = Paragraph(inserted[0], document)
    if page_break_before:
        p.paragraph_format.page_break_before = True
    return p


def _prepared_issued_form(block, original, *, document=None):
    _check_block(block)
    body = deepcopy(original.element.body)
    for element in body:
        if element.tag != qn("w:sectPr") and _has_unsupported_rel(element, original):
            raise ValueError("该原表含外部部件，需使用原表工具逐表装配")
    _flatten_form_fields(body, _form_replacements(block))
    _keep_rows_whole(body)
    _keep_form_tables_separate(body)
    _strip_outline_levels(body)
    if document is not None:
        for element in body:
            if element.tag != qn("w:sectPr"):
                _clone_embedded_images(element, original, document)
    return body


def _rendered_paragraphs(body):
    for paragraph in body.iter(qn("w:p")):
        yield "".join(_field_result_text(node) for node in paragraph.iter(*_FIELD_TEXT)
                      if next(node.iterancestors(qn("w:p")), None) is paragraph
                      and next(node.iterancestors(qn("w:del")), None) is None)


def rendered_form_paragraph_texts(block, *, docx_bytes, native=None, section_info=None):
    """Expose the same frozen source text and user fills that reach the Word body."""
    original = Document(BytesIO(docx_bytes))
    if block["type"] == "issued_form":
        body = _prepared_issued_form(block, original)
    elif block["type"] == "source_section":
        body = _prepared_docx_section(block, original, section_info)
    else:
        body = _prepared_docx_table(block, original, native)
    return list(_rendered_paragraphs(body))


def _scale_docx_table_to_section(tbl_elem, section):
    """Proportionally expand a portrait-width copied DOCX table to fill an A4 landscape section."""
    if section.orientation != WD_ORIENT.LANDSCAPE:
        return
    usable_twips = int(round((section.page_width.pt - section.left_margin.pt - section.right_margin.pt) * 20))
    if usable_twips <= 0:
        return
    grid = tbl_elem.find(qn("w:tblGrid"))
    if grid is None:
        return
    grid_cols = grid.findall(qn("w:gridCol"))
    raw_widths = [int(col.get(qn("w:w"))) for col in grid_cols if (col.get(qn("w:w")) or "").isdigit()]
    if len(raw_widths) != len(grid_cols) or not raw_widths:
        return
    total_raw = sum(raw_widths)
    if total_raw <= 0 or total_raw >= usable_twips * 0.85:
        return
    scale = usable_twips / total_raw
    scaled = [max(240, int(round(w * scale))) for w in raw_widths]
    diff = usable_twips - sum(scaled)
    if diff != 0:
        scaled[-1] = max(240, scaled[-1] + diff)
    for col, new_w in zip(grid_cols, scaled):
        col.set(qn("w:w"), str(new_w))
    tbl_pr = tbl_elem.find(qn("w:tblPr"))
    if tbl_pr is not None:
        tbl_w = tbl_pr.find(qn("w:tblW"))
        if tbl_w is not None and tbl_w.get(qn("w:type")) != "pct":
            tbl_w.set(qn("w:w"), str(usable_twips))
            tbl_w.set(qn("w:type"), "dxa")
    for tr in tbl_elem.findall(qn("w:tr")):
        tr_pr = tr.find(qn("w:trPr"))
        cursor = 0
        if tr_pr is not None:
            gb = tr_pr.find(qn("w:gridBefore"))
            if gb is not None and (gb.get(qn("w:val")) or "").isdigit():
                cursor = int(gb.get(qn("w:val")))
        for tc in tr.findall(qn("w:tc")):
            tc_pr = tc.find(qn("w:tcPr"))
            span = 1
            if tc_pr is not None:
                gs = tc_pr.find(qn("w:gridSpan"))
                if gs is not None and (gs.get(qn("w:val")) or "").isdigit():
                    span = max(1, int(gs.get(qn("w:val"))))
            if cursor + span <= len(scaled):
                cell_w = sum(scaled[cursor:cursor + span])
                if tc_pr is not None:
                    tc_w = tc_pr.find(qn("w:tcW"))
                    if tc_w is not None and tc_w.get(qn("w:type")) != "pct":
                        tc_w.set(qn("w:w"), str(cell_w))
                        tc_w.set(qn("w:type"), "dxa")
            cursor += span


def _copy_docx_table(document, block, original, native, *, style=None, approved_edits=None):
    copy = _prepared_docx_table(block, original, native, document=document, approved_edits=approved_edits)
    fallback_font = style.font_family if style is not None else None
    _copy_form_styles(document, original, copy, fallback_font=fallback_font)
    if fallback_font:
        _sanitize_missing_fonts(copy, fallback_font)
    _keep_form_table_line_height(document, original)
    _scale_docx_table_to_section(copy, document.sections[-1])
    end = document.element.body.sectPr
    if (previous := end.getprevious()) is not None and previous.tag == copy.tag:
        end.addprevious(_form_table_separator())
    end.addprevious(copy)
    table = Table(copy, document)
    _keep_short_fixed_table(table, document.sections[-1])
    return table.rows[0].cells[0].paragraphs[0]


def _keep_form_table_line_height(document, source):
    # OOXML applies this layout compatibility option to the whole document.
    # Preserve the requirement when an imported form relies on it, without
    # copying unrelated source settings or changing any WPS user options.
    flag = qn("w:adjustLineHeightInTable")
    compat = qn("w:compat")
    original = source.settings.element.find(f"./{compat}/{flag}")
    if original is None or original.get(qn("w:val"), "1") not in {"1", "true", "on"}:
        return
    settings = document.settings.element
    target = settings.find(compat)
    if target is None:
        target = OxmlElement("w:compat")
        settings.append(target)
    if (existing := target.find(flag)) is not None:
        existing.set(qn("w:val"), "1")
    else:
        successor = target.find(qn("w:useFELayout"))
        if successor is None:
            successor = target.find(qn("w:compatSetting"))
        if successor is None:
            target.append(deepcopy(original))
        else:
            successor.addprevious(deepcopy(original))


def _block(d,b,style,*,toc_heading=False,evidence_page_break=None,original_form=None,native_form=None,section_info=None,force_landscape=None,approved_edits=None):
    kind=b["type"]
    if kind == "source_table" and "block" in b:
        _check_block(b)
        original = original_form if original_form is not None else _issued_form_document(b["source_id"])
        native = native_form if native_form is not None else _docx_table_block(b["source_id"], b["block"])
        return _copy_docx_table(d, b, original, native, style=style, approved_edits=approved_edits)
    if kind == "source_section":
        _check_block(b)
        original = original_form if original_form is not None else _issued_form_document(b["source_id"])
        sec_info = section_info if section_info is not None else _docx_section_blocks(b["source_id"], b["start_block"], b["end_block"])
        pb = bool(b.get("page_break_before")) if evidence_page_break is None else bool(evidence_page_break)
        return _copy_docx_section(d, b, original, sec_info, page_break_before=pb, style=style, approved_edits=approved_edits)
    if kind in TABLE_BLOCKS:
        return _table(d,b,style,force_landscape=force_landscape,approved_edits=approved_edits)
    if kind=="evidence":
        return _picture(d,b["evidence_id"],b.get("caption",""),page_break_before=bool(evidence_page_break),
                        max_height_cm=20.5 if evidence_page_break else 18.5)
    if kind=="group":
        import knowledge
        pages=knowledge.evidence_group(b["group_id"])
        if not pages:
            raise ValueError("证据组为空")
        first=_picture(d,pages[0]["evidence_id"],b.get("caption",""),page_break_before=bool(evidence_page_break),
                       max_height_cm=20.5 if evidence_page_break else 18.5)
        for page in pages[1:]:
            _picture(d,page["evidence_id"],"",page_break_before=True,max_height_cm=20.5)
        return first
    if kind == "evidence_card":
        pb = bool(b.get("page_break_before")) if evidence_page_break is None else bool(evidence_page_break)
        return _evidence_card(d, b, style, page_break_before=pb)
    if kind == "image_grid":
        pb = bool(b.get("page_break_before")) if evidence_page_break is None else bool(evidence_page_break)
        return _image_grid(d, b, style, page_break_before=pb)
    if kind=="issued_form":
        original = original_form if original_form is not None else _issued_form_document(b["source_id"])
        body = _prepared_issued_form(b, original, document=d)
        fallback_font = style.font_family if style is not None else None
        _copy_form_styles(d, original, body, fallback_font=fallback_font)
        if fallback_font:
            _sanitize_missing_fonts(body, fallback_font)
        _keep_form_table_line_height(d, original)
        caption = b.get("caption", "")
        p = None
        if caption:
            p = d.add_paragraph(caption)
            p.paragraph_format.keep_with_next = True
        first_p = None
        for element in list(body):
            if element.tag != qn("w:sectPr"):
                d.element.body.sectPr.addprevious(element)
                if first_p is None:
                    if element.tag == qn("w:p"):
                        first_p = Paragraph(element, d)
                    elif element.tag == qn("w:tbl"):
                        tbl_obj = Table(element, d)
                        if tbl_obj.rows and tbl_obj.rows[0].cells and tbl_obj.rows[0].cells[0].paragraphs:
                            first_p = tbl_obj.rows[0].cells[0].paragraphs[0]
            if element.tag == qn("w:tbl"):
                _keep_short_fixed_table(Table(element, d), d.sections[-1])
        return p if p is not None else (first_p if first_p is not None else d.add_paragraph(""))
    if kind=="break":
        return d.add_page_break()
    if toc_heading:
        p = _plain(d, b["text"], style, size=style.heading_pt[0], bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
        p.paragraph_format.space_after = Pt(8)
        return p
    p=d.add_paragraph()
    if kind=="toc":
        _field(p,r'TOC \o "1-3" \h \z \u',placeholder="更新目录")
        return p
    if kind=="title":
        p.style="Title"
    elif kind=="heading":
        p.style=f"Heading {b.get('level',1)}"
    _add_text(p,b["text"])
    align={"left":WD_ALIGN_PARAGRAPH.LEFT,"center":WD_ALIGN_PARAGRAPH.CENTER,"right":WD_ALIGN_PARAGRAPH.RIGHT}
    if "align" in b:
        p.alignment=align[b["align"]]
        if b["align"] in {"center", "right"}:
            _indent(p._p, 0, style.body_pt)
    if kind == "p" and "indent_chars" in b:
        _indent(p._p, 0, style.body_pt)
        p.paragraph_format.left_indent = Pt(float(b["indent_chars"]) * style.body_pt)
    return p


_COVER_SIGNOFF = re.compile(
    r"^(?:响应人|响应单位|投标人|投标单位|供应商|报价人|报价单位|法定代表人|法定代理人|"
    r"委托代理人|授权代表|日期|[_＿]+年)|年.{0,5}月.{0,5}日$"
)
_COVER_FIELD = re.compile(r"^(?:项目编号|招标编号|采购编号|标段编号|标段号|标包号|包号|标段|标包)[：:]")


def _cover_layout(blocks, style, project_title, section):
    """Keep the issued line order while distributing the cover's three text groups."""
    title = "".join(project_title.split())
    lines = []
    for index, block in enumerate(blocks):
        if block["type"] not in TEXT_BLOCKS:
            continue
        raw = block["text"]
        text = "".join(raw.split())
        note = block["type"] == "p" and text.startswith(("说明：", "说明:"))
        main = re.fullmatch(r"(?:投标|响应|报价|应答)文件(?:[（(][^）)]+[）)])?", text)
        project = text == title or (block["type"] == "title" and not main and len(text) > 12)
        if main or (block["type"] == "title" and not project and len(text) <= 12):
            size, spacing, bold, group = 46, 1.15, True, "title"
        elif project:
            size, spacing, bold, group = 22, 1.3, True, "title"
        elif note:
            size, spacing, bold, group = style.body_pt, 1.15, False, "note"
        else:
            size, spacing, bold = 16, 1.5, False
            group = "signoff" if _COVER_SIGNOFF.search(text) else "meta"
            if _COVER_FIELD.search(text):
                group = "meta"
        lines.append((index, raw, size, spacing, bold, group))
    if not lines:
        return {}

    width = section.page_width.pt - section.left_margin.pt - section.right_margin.pt
    height = section.page_height.pt - section.top_margin.pt - section.bottom_margin.pt
    line_heights = []
    for _, text, size, spacing, _, _ in lines:
        visible = REF.sub(lambda match: match["label"] or "00", text)
        count = sum(max(1, int((sum(1 if unicodedata.east_asian_width(char) in "WF" else 0.58
                                    for char in line) * size) // width) + 1) for line in visible.split("\n"))
        line_heights.append(count * size * (spacing + 0.22))
    free = max(0, height - sum(line_heights) - 38)
    gaps = [0.0] * len(lines)
    if lines[0][-1] == "title":
        gaps[0] = min(64, free)
    first_meta = next((i for i, line in enumerate(lines) if line[-1] == "meta"), None)
    if first_meta is not None and first_meta > 0:
        gaps[first_meta] = min(40, max(0, free - sum(gaps)))
    first_signoff = next((i for i, line in enumerate(lines) if line[-1] == "signoff"), None)
    if first_signoff is not None:
        target = height * 0.56
        before_signoff = sum(line_heights[:first_signoff]) + sum(gaps[:first_signoff])
        gaps[first_signoff] = min(max(0, target - before_signoff), max(0, free - sum(gaps)))
    return {
        index: (size, spacing, bold, group == "note", gaps[i], 8 if group == "title" else 3)
        for i, (index, _, size, spacing, bold, group) in enumerate(lines)
    }


def _cover_text(paragraph, block, style, layout):
    size, spacing, bold, note, before, after = layout
    if not note:
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif "align" not in block:
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    formatting = paragraph.paragraph_format
    formatting.space_before, formatting.space_after = Pt(before), Pt(after)
    formatting.line_spacing = spacing
    formatting.keep_with_next = False
    formatting.keep_together = True
    for run in paragraph.runs:
        _font(run, name=style.font_family, size=size, bold=True if bold else None)


_AUTO_LANDSCAPE_MIN_COLS = 7
_AUTO_LANDSCAPE_MIN_CJK_WIDTH = 55.0
_AUTO_LANDSCAPE_COL_CAP = 16.0


def _cjk_cell_width(text) -> float:
    visible = REF.sub(lambda match: match["label"] or "999", str(text or ""))
    return max(
        (sum(1.0 if unicodedata.east_asian_width(ch) in {"W", "F"} else 0.55 for ch in line.strip())
         for line in visible.splitlines()),
        default=0.0,
    )


def _rows_want_auto_landscape(rows) -> bool:
    """Return True for genuinely crowded >=7-column multi-column list tables (never merged KV forms or sparse tables)."""
    if not isinstance(rows, list) or len(rows) < 2 or not isinstance(rows[0], list):
        return False
    ncols = len(rows[0])
    if ncols < _AUTO_LANDSCAPE_MIN_COLS:
        return False
    # Reject key-value forms built on merged grid columns (e.g. 公司基本情况表 with 2-4 visible cells per header row)
    header_density = max(
        (sum(1 for cell in row if str(cell or "").strip()) for row in rows[:2] if isinstance(row, list)),
        default=0,
    )
    if header_density < _AUTO_LANDSCAPE_MIN_COLS:
        return False
    col_max = [
        max((_cjk_cell_width(row[c]) for row in rows if isinstance(row, list) and c < len(row)), default=0.0)
        for c in range(ncols)
    ]
    capped_sum = sum(min(w, _AUTO_LANDSCAPE_COL_CAP) for w in col_max)
    return capped_sum >= _AUTO_LANDSCAPE_MIN_CJK_WIDTH


def _landscape_table(block):
    return block["type"] in TABLE_BLOCKS and block.get("landscape") is True


def _short_table_note(block):
    return (block["type"] == "p" and not block.get("page_break_before")
            and 0 < len(block["text"]) <= 260 and not REF.search(block["text"]))


def _block_wants_landscape(blocks, index, *, is_landscape=_landscape_table):
    block = blocks[index]
    kind = block["type"]
    if kind in TABLE_BLOCKS:
        return is_landscape(block)
    if kind == "heading":
        next_index = index + 1
        while next_index < len(blocks) and blocks[next_index]["type"] == "heading":
            next_index += 1
        if next_index < len(blocks) and _short_table_note(blocks[next_index]):
            next_index += 1
        return next_index < len(blocks) and is_landscape(blocks[next_index])
    if kind == "p" and index > 0 and _short_table_note(block):
        previous = blocks[index - 1]
        if is_landscape(previous):
            return True
        if previous["type"] == "heading" and index + 1 < len(blocks) and is_landscape(blocks[index + 1]):
            return True
        # Pull a short table title/caption after a break or intro paragraph onto the landscape table page
        if (previous["type"] == "break" and index + 1 < len(blocks) and is_landscape(blocks[index + 1])):
            return True
        if (previous["type"] == "p" and len(block["text"]) <= 80
                and index + 1 < len(blocks) and is_landscape(blocks[index + 1])):
            return True
        # Bridge two consecutive short notes/captions between two back-to-back landscape tables
        if (_short_table_note(previous) and index >= 2 and is_landscape(blocks[index - 2])
                and index + 1 < len(blocks) and is_landscape(blocks[index + 1])):
            return True
    return False


_FORM_GEOMETRY = ("page_width", "page_height", "left_margin", "right_margin",
                  "top_margin", "bottom_margin", "gutter")
_DOC_GRID = qn("w:docGrid")


def _response_form_for_position(blocks, index):
    """Return (form_block, role) where role is 'self', 'intro', or 'trailing'."""
    block = blocks[index]
    kind = block["type"]
    if kind in {"source_table", "issued_form"}:
        return block, "self"
    if kind not in {"heading", "p"} or (kind == "p" and not _short_table_note(block)):
        return None, None
    next_index = index + 1
    if kind == "heading":
        while next_index < len(blocks) and blocks[next_index]["type"] == "heading":
            if blocks[next_index].get("page_break_before"):
                return None, None
            next_index += 1
        if next_index < len(blocks) and _short_table_note(blocks[next_index]):
            next_index += 1
    if (next_index < len(blocks) and blocks[next_index]["type"] in {"source_table", "issued_form"}
            and not blocks[next_index].get("page_break_before")):
        return blocks[next_index], "intro"
    if kind == "p":
        prev_index = index - 1
        total_chars = len(block["text"])
        while prev_index >= 0 and _short_table_note(blocks[prev_index]) and total_chars <= 260:
            total_chars += len(blocks[prev_index]["text"])
            prev_index -= 1
        if (prev_index >= 0 and total_chars <= 260
                and blocks[prev_index]["type"] in {"source_table", "issued_form"}):
            return blocks[prev_index], "trailing"
    return None, None


def _uses_word_geometry(block):
    return block["type"] == "issued_form" or (block["type"] == "source_table" and "block" in block)


def _word_source_section(document, native):
    if native is not None:
        for element in list(document.element.body)[native["body_index"] + 1:]:
            if (section := element.find(_P_SECT_PR)) is not None:
                return Section(section, document.part)
    return document.sections[-1]


def _geometry_values(section):
    return tuple(getattr(section, name) for name in _FORM_GEOMETRY)


def _issued_form_geometry(section):
    # Copy only page geometry, never the source header/footer relationships.
    # The source page box governs the table's relative widths and wrapping.
    width, height, left, right, top, bottom, gutter = _geometry_values(section)
    if any(value is None for value in (width, height, left, right, top, bottom)):
        return None
    gutter = gutter or 0
    if (not all(Cm(3) <= value <= Cm(60) for value in (width, height))
            or min(left, right, top, bottom, gutter) < 0
            or left + right + gutter + Cm(1) > width or top + bottom + Cm(1) > height):
        return None
    return width, height, left, right, top, bottom, gutter


def _use_doc_grid(section, grid):
    sectpr = section._sectPr
    if (old := sectpr.find(_DOC_GRID)) is not None:
        sectpr.remove(old)
    if grid is not None:
        sectpr.insert_element_before(deepcopy(grid), "w:printerSettings", "w:sectPrChange")


def _table_section(document, style, landscape, previous_break):
    if len(document.element.body) == 1:
        section = document.sections[-1]
    else:
        section = document.add_section(WD_SECTION_START.NEW_PAGE)
        separator = document.paragraphs[-1]
        if previous_break is not None:
            # Reuse a standalone page break so its bookmarks stay in place and only one page is advanced.
            for page_break in previous_break._p.xpath("./w:r/w:br[@w:type='page']"):
                page_break.getparent().remove(page_break)
            previous_break._p.get_or_add_pPr().append(separator._p.pPr.sectPr)
            separator._p.getparent().remove(separator._p)
            separator = previous_break
        formatting = separator.paragraph_format
        formatting.space_before = formatting.space_after = Pt(0)
        formatting.line_spacing = Pt(1)
        formatting.keep_with_next = formatting.keep_together = False
        _page_furniture(section, style, numbered=True)
    _geometry(section, style)
    section.gutter = Pt(0)
    if landscape:
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width, section.page_height = Cm(29.7), Cm(21)


_SIGNOFF_ENTITY_RE = re.compile(
    r"^(?:响应人|响应单位|投标人|投标单位|供应商|报价人|报价单位|申请人|承诺人|声明人|竞标人|参选人|比选申请人|"
    r"法定代表人|企业法定代表人|单位负责人|委托代理人|授权代理人|授权委托人|授权代表|被授权人|签字代表)"
    r"(?:\s*(?:名称|全称|或其委托代理人|或授权代表|或委托代理人|或授权代理人))?"
    r"(?:\s*[（(][^）)\n]{1,16}[）)])*"
    r"(?:\s*[：:]|\s*$)"
)
_SIGNOFF_AUX_RE = re.compile(
    r"^(?:(?:签署|投标|响应|报价|填写|落款)?日期|地\s*址|电\s*话|传\s*真|邮\s*编|邮政编码|网\s*址|"
    r"电子邮箱|邮\s*箱|开户银行|银行账号|联系人|联系电话|手\s*机)(?:\s*[（(][^）)\n]{1,10}[）)])*\s*[：:]"
    r"|^[_＿\s\d零〇一二三四五六七八九十]{0,8}年[_＿\s\d一二三四五六七八九十]{0,6}月[_＿\s\d一二三四五六七八九十]{0,6}日$"
    r"|^[（(](?:盖(?:单位)?(?:公)?章|签字(?:或盖章)?|盖章)[）)]$"
)
_TRAILING_NOTE_RE = re.compile(r"^(?:注|备注|说明|附注|填写说明|温馨提示)[：:]")
_FORM_OR_PROOF_TYPES = frozenset({
    "table", "source_table", "issued_form", "image_grid", "evidence", "group", "evidence_card",
})


def _norm_signoff_line(text: str) -> str:
    return re.sub(r"[\s\u3000]+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def _is_signoff_entity_line(text: str) -> bool:
    s = _norm_signoff_line(text)
    if not (2 <= len(s) <= 80) or REF.search(s):
        return False
    return bool(_SIGNOFF_ENTITY_RE.match(s))


def _is_signoff_aux_line(text: str) -> bool:
    s = _norm_signoff_line(text)
    if not (2 <= len(s) <= 80) or REF.search(s):
        return False
    return bool(_SIGNOFF_AUX_RE.match(s))


def _is_signoff_candidate_p(block: dict, *, require_unaligned: bool = True) -> tuple[bool, bool]:
    """Return (is_candidate, has_entity_line) for a formal signoff `p` block."""
    if block.get("type") != "p":
        return False, False
    if require_unaligned and ("align" in block or "indent_chars" in block):
        return False, False
    raw = (block.get("text") or "").strip()
    if not raw or REF.search(raw):
        return False, False
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines or len(lines) > 8:
        return False, False
    has_entity = False
    for ln in lines:
        if _is_signoff_entity_line(ln):
            has_entity = True
        elif not _is_signoff_aux_line(ln):
            return False, False
    return True, has_entity


def _detect_signoff_clusters(blocks: list[dict], *, require_unaligned: bool = True) -> dict[int, tuple[bool, bool]]:
    """Map block index -> (is_first, is_last) for contiguous formal signoff/contact/date clusters."""
    clusters: dict[int, tuple[bool, bool]] = {}
    idx = 0
    total = len(blocks)
    while idx < total:
        ok, has_ent = _is_signoff_candidate_p(blocks[idx], require_unaligned=require_unaligned)
        if not ok:
            idx += 1
            continue
        run = [idx]
        run_has_entity = has_ent
        end = idx + 1
        while end < total and len(run) < 8:
            ok2, has_ent2 = _is_signoff_candidate_p(blocks[end], require_unaligned=require_unaligned)
            if not ok2:
                break
            run.append(end)
            run_has_entity = run_has_entity or has_ent2
            end += 1
        # Either 2..8 consecutive signoff paragraphs, or a single multi-line signoff paragraph.
        single_multiline = (
            len(run) == 1
            and len([ln for ln in (blocks[run[0]].get("text") or "").splitlines() if ln.strip()]) >= 2
        )
        if run_has_entity and (len(run) >= 2 or single_multiline):
            for pos, blk_i in enumerate(run):
                clusters[blk_i] = (pos == 0, pos == len(run) - 1)
        idx = end
    return clusters


def _source_section_ends_with_signoff(section_info: dict) -> bool:
    non_empty = [
        _norm_signoff_line(item.get("text") or "")
        for item in section_info.get("blocks", [])
        if (item.get("text") or "").strip()
    ]
    if not non_empty:
        return False
    tail = non_empty[-6:]
    entity_hits = sum(1 for ln in tail if _is_signoff_entity_line(ln))
    aux_hits = sum(1 for ln in tail if _is_signoff_aux_line(ln))
    if entity_hits < 1 or (entity_hits + aux_hits) < 2:
        return False
    last = tail[-1]
    return bool(_is_signoff_entity_line(last) or _is_signoff_aux_line(last) or _TRAILING_NOTE_RE.match(last))


def _is_trailing_note_or_todo(block: dict) -> bool:
    if block.get("type") != "p":
        return False
    txt = (block.get("text") or "").strip()
    if not txt:
        return True
    if _TRAILING_NOTE_RE.match(txt):
        return True
    stripped = TODO_MARKER_RE.sub("", txt).strip(" 。，,;；:：()（）")
    return not stripped


def _subsection_profile(
    blocks: list[dict],
    heading_index: int,
    signoff_indices: set[int],
    section_signoff_indices: set[int],
) -> tuple[bool, bool]:
    """Return (has_form_or_proof, has_signoff) inside the subtree owned by blocks[heading_index]."""
    level = blocks[heading_index].get("level", 1)
    has_form_or_proof = False
    has_signoff = False
    for j in range(heading_index + 1, len(blocks)):
        blk = blocks[j]
        if blk.get("type") == "heading" and blk.get("level", 1) <= level:
            break
        if blk.get("type") in _FORM_OR_PROOF_TYPES:
            has_form_or_proof = True
        if j in signoff_indices or j in section_signoff_indices:
            has_signoff = True
        if has_form_or_proof and has_signoff:
            break
    return has_form_or_proof, has_signoff


def _render(role,chapters,target,title,names=None,approved_edits=None):
    active_names = names or _active_names()
    style=DocumentStyle()
    d=_base_document(SimpleNamespace(style=style,project=SimpleNamespace(name=title)),active_names[role])
    _page_furniture(d.sections[0],style,numbered=True,start=1)
    anchors=set()
    index=1
    landscape = False
    form_layout = None
    default_grid = deepcopy(d.sections[0]._sectPr.find(_DOC_GRID))
    default_geometry = _geometry_values(d.sections[0])
    default_grid_key = tuple(sorted(default_grid.attrib.items())) if default_grid is not None else None
    forms = {}
    word_tables = {}
    word_sections = {}

    def _load_word_form(block):
        source_id = block["source_id"]
        if source_id not in forms:
            forms[source_id] = _issued_form_document(source_id)
        orig = forms[source_id]
        nat = None
        if "block" in block:
            ref = (source_id, block["block"])
            if ref not in word_tables:
                word_tables[ref] = _docx_table_block(*ref)
            nat = word_tables[ref]
        return orig, nat

    def _load_word_section(block):
        source_id = block["source_id"]
        if source_id not in forms:
            forms[source_id] = _issued_form_document(source_id)
        orig = forms[source_id]
        ref = (source_id, block["start_block"], block["end_block"])
        if ref not in word_sections:
            word_sections[ref] = _docx_section_blocks(*ref)
        return orig, word_sections[ref]

    def _norm_hdr_cell(value):
        return re.sub(r"[\s　]+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()

    def _headers_match(src_hdr, cont_hdr):
        if len(src_hdr) != len(cont_hdr) or len(src_hdr) < 3:
            return False
        s_norm = [_norm_hdr_cell(c) for c in src_hdr]
        c_norm = [_norm_hdr_cell(c) for c in cont_hdr]
        if sum(1 for c in s_norm if c) < 3:
            return False
        matched = sum(1 for a, b in zip(s_norm, c_norm) if a and a == b)
        return matched >= max(3, len(s_norm) - 1)

    def _is_continuation_bridge(blk):
        if blk.get("anchor"):
            return False
        if blk["type"] == "break":
            return True
        if blk["type"] == "p":
            txt = (blk.get("text") or "").strip()
            if 0 < len(txt) <= 80 and not REF.search(txt) and any(
                k in txt for k in ("续表", "续）", "续)", "与上表", "同上表", "接上表", "下接")
            ):
                return True
        return False

    def _merge_adjacent_source_continuations(raw_blocks):
        """Absorb matching adjacent continuation `table` blocks into the preceding `source_table` as append_rows."""
        merged = []
        idx = 0
        total = len(raw_blocks)
        while idx < total:
            blk = raw_blocks[idx]
            if blk["type"] != "source_table":
                merged.append(blk)
                idx += 1
                continue
            src_rows = None
            docx_tbl_el = None
            if "block" in blk:
                try:
                    orig_doc, nat_tbl = _load_word_form(blk)
                    src_rows = nat_tbl.get("rows")
                    docx_tbl_el = orig_doc.element.body[nat_tbl["body_index"]]
                except Exception:
                    src_rows = None
            else:
                try:
                    import knowledge
                    locator = {"source_id": blk["source_id"]} if "source_id" in blk else {}
                    src_rows = knowledge.tender_table(blk["page"], blk["table"], **locator).get("rows")
                except Exception:
                    src_rows = None
            if not src_rows or len(src_rows) < 2 or not src_rows[0]:
                merged.append(blk)
                idx += 1
                continue
            ncols = len(src_rows[0])
            if docx_tbl_el is not None and _docx_append_target(docx_tbl_el, ncols) is None:
                merged.append(blk)
                idx += 1
                continue

            cur = blk
            extra = list(cur.get("append_rows", []))
            scan = idx + 1
            while scan < total:
                probe = scan
                bridges = 0
                while probe < total and bridges < 2 and _is_continuation_bridge(raw_blocks[probe]):
                    probe += 1
                    bridges += 1
                if probe >= total:
                    break
                nxt = raw_blocks[probe]
                if (nxt["type"] == "table" and not nxt.get("anchor") and not nxt.get("merges")
                        and isinstance(nxt.get("rows"), list) and len(nxt["rows"]) >= 2
                        and _headers_match(src_rows[0], nxt["rows"][0])):
                    extra.extend(nxt["rows"][1:])
                    scan = probe + 1
                else:
                    break
            if scan > idx + 1:
                cur = {**cur, "append_rows": extra}
            merged.append(cur)
            idx = scan
        return merged

    previous_break = None
    previous_cover = False
    previous_toc = False
    previous_review_index = False
    previous_was_evidence = False
    seen_evidence_in_section = False
    after_signed_doc = False
    seen_form_or_proof_in_section = False
    seen_content_in_section = False
    prev_heading_level = None
    has_previous_chapter = False
    carried_anchors = []
    for ch_index, (key, raw_blocks) in enumerate(chapters):
        if not raw_blocks:
            continue
        blocks = _merge_adjacent_source_continuations(raw_blocks)
        cover_break = (previous_cover and previous_break is None and blocks[0]["type"] != "break"
                       and not blocks[0].get("page_break_before"))
        cover_break_before_evidence = cover_break and blocks[0]["type"] in {"evidence", "group"}
        if cover_break and not cover_break_before_evidence:
            previous_break = d.add_page_break()
        toc_break = (previous_toc and previous_break is None and blocks[0]["type"] != "break"
                     and not blocks[0].get("page_break_before"))
        chapter_break = (
            role == "bid" and has_previous_chapter and previous_break is None
            and blocks[0]["type"] != "break" and not blocks[0].get("page_break_before")
            and (previous_review_index or _is_top_level_chapter_heading(blocks[0]))
        )
        if cover_break or toc_break or chapter_break:
            seen_evidence_in_section = False
            after_signed_doc = False
            seen_form_or_proof_in_section = False
            seen_content_in_section = False
            prev_heading_level = None
        def _load_pdf_table_rows(block):
            try:
                import knowledge
                locator = {"source_id": block["source_id"]} if "source_id" in block else {}
                native_pdf = knowledge.tender_table(block["page"], block["table"], **locator)
            except Exception:
                return None
            rows = deepcopy(native_pdf["rows"])
            for r_i, c_i, text in block.get("fills", []):
                if 0 <= r_i < len(rows) and 0 <= c_i < len(rows[r_i]):
                    rows[r_i][c_i] = text
            if block.get("append_rows"):
                rows.extend(block["append_rows"])
            return rows

        effective_landscape_cache = {}

        def _effective_landscape(blk):
            if blk["type"] not in TABLE_BLOCKS:
                return False
            if "landscape" in blk:
                return blk["landscape"] is True
            bid_id = id(blk)
            if bid_id in effective_landscape_cache:
                return effective_landscape_cache[bid_id]
            result = False
            if blk["type"] == "table":
                result = _rows_want_auto_landscape(blk.get("rows"))
            elif "block" in blk:
                try:
                    _orig, nat = _load_word_form(blk)
                except Exception:
                    nat = None
                if nat is not None and nat.get("rows"):
                    rows = deepcopy(nat["rows"])
                    for r_i, c_i, text in blk.get("fills", []):
                        if 0 <= r_i < len(rows) and 0 <= c_i < len(rows[r_i]):
                            rows[r_i][c_i] = text
                    if blk.get("append_rows"):
                        rows.extend(blk["append_rows"])
                    result = _rows_want_auto_landscape(rows)
            else:
                rows = _load_pdf_table_rows(blk)
                if rows is not None:
                    result = _rows_want_auto_landscape(rows)
            effective_landscape_cache[bid_id] = result
            return result

        # Apply portrait A4 wide-table margins to the entire chapter instead of splitting
        # before/after each embedded source_table, and never leak US Letter into an A4 bid.
        chapter_portrait_geometry = None
        for candidate in blocks:
            if not _uses_word_geometry(candidate):
                continue
            if candidate["type"] == "source_table" and _effective_landscape(candidate):
                continue
            cand_orig, cand_nat = _load_word_form(candidate)
            cand_sec = _word_source_section(cand_orig, cand_nat)
            cand_geom = _issued_form_geometry(cand_sec)
            if cand_geom is not None and cand_geom[0] > cand_geom[1]:
                continue
            if candidate["type"] == "source_table" and cand_nat is not None:
                src_tbl = cand_orig.element.body[cand_nat["body_index"]]
                tbl_w_cm, is_pct = _docx_table_width_cm(src_tbl)
                port_geom = _portrait_a4_geometry(default_geometry, cand_sec, tbl_w_cm, is_pct)
            else:
                port_geom = _portrait_a4_geometry(default_geometry, cand_sec, None, False)
            if port_geom is not None and (
                chapter_portrait_geometry is None or port_geom[2] < chapter_portrait_geometry[2]
            ):
                chapter_portrait_geometry = port_geom
        chapter_portrait_layout = (
            (chapter_portrait_geometry, default_grid_key) if chapter_portrait_geometry is not None else None
        )
        cover_chapter = key == "cover"
        previous_cover = cover_chapter
        toc_chapter = key == "toc" or any(b["type"] == "toc" for b in blocks)
        previous_toc = toc_chapter
        is_review_index = _is_review_index_chapter(key, blocks) and not toc_chapter and not cover_chapter
        previous_review_index = is_review_index
        has_previous_chapter = True
        after_toc_in_chapter = False
        if cover_chapter or toc_chapter:
            seen_evidence_in_section = False
            after_signed_doc = False
            seen_form_or_proof_in_section = False
            seen_content_in_section = False
            prev_heading_level = None
        cover_layout = _cover_layout(blocks, style, title, d.sections[-1]) if cover_chapter else {}
        signoff_clusters = (
            _detect_signoff_clusters(blocks, require_unaligned=True)
            if role == "bid" and not cover_chapter and not toc_chapter else {}
        )
        signoff_break_clusters = (
            _detect_signoff_clusters(blocks, require_unaligned=False)
            if role == "bid" and not cover_chapter and not toc_chapter else {}
        )
        signoff_indices = set(signoff_break_clusters)
        section_signoff_indices = set()
        if role == "bid" and not cover_chapter and not toc_chapter:
            for s_idx, s_blk in enumerate(blocks):
                if s_blk["type"] == "source_section":
                    try:
                        _, s_info = _load_word_section(s_blk)
                        if _source_section_ends_with_signoff(s_info):
                            section_signoff_indices.add(s_idx)
                    except Exception:
                        pass
        for i,b in enumerate(blocks):
            if _is_orphan_duplicate_heading(role, chapters, ch_index, blocks, i):
                orphan_anchor = b.get("anchor")
                if orphan_anchor and orphan_anchor != key and orphan_anchor not in anchors and orphan_anchor not in carried_anchors:
                    carried_anchors.append(orphan_anchor)
                continue
            render_block = ({**b, "type": "heading", "level": 1}
                            if role == "bid" and is_review_index and i == 0 and b["type"] == "title"
                            else b)
            kind = render_block["type"]
            form_block, form_role = _response_form_for_position(blocks, i)
            original = None
            native = None
            section_info = None
            source_geometry = None
            source_grid = None
            if kind == "source_section":
                original, section_info = _load_word_section(render_block)
            elif form_block and _uses_word_geometry(form_block):
                original, native = _load_word_form(form_block)
                source_section = _word_source_section(original, native)
                source_geometry = _issued_form_geometry(source_section)
                if source_geometry is not None and source_geometry[0] > source_geometry[1]:
                    source_grid = source_section._sectPr.find(_DOC_GRID)
            if source_geometry is not None and source_geometry[0] > source_geometry[1]:
                desired_geometry = source_geometry
                grid = source_grid
                desired_layout = (desired_geometry, tuple(sorted(grid.attrib.items())) if grid is not None else None)
                wants_landscape = True
            elif _block_wants_landscape(blocks, i, is_landscape=_effective_landscape):
                desired_geometry = None
                grid = default_grid
                desired_layout = None
                wants_landscape = True
            else:
                desired_geometry = chapter_portrait_geometry
                grid = default_grid
                desired_layout = chapter_portrait_layout
                wants_landscape = False
            section_started = kind != "break" and (wants_landscape != landscape or desired_layout != form_layout)
            if section_started:
                _table_section(d, style, wants_landscape, previous_break)
                section = d.sections[-1]
                _use_doc_grid(section, grid)
                if desired_geometry is not None:
                    for attribute, value in zip(_FORM_GEOMETRY, desired_geometry):
                        setattr(section, attribute, value)
                landscape = wants_landscape
                form_layout = desired_layout
            same_chapter_toc_break = (after_toc_in_chapter and previous_break is None
                                      and kind in {"heading", "table", "source_table", "issued_form"}
                                      and not b.get("page_break_before"))
            after_evidence_heading_break = (
                role == "bid" and (previous_was_evidence or seen_evidence_in_section) and kind == "heading"
                and previous_break is None and not b.get("page_break_before")
            )
            after_evidence_table_break = (
                role == "bid" and not cover_chapter and not toc_chapter
                and previous_was_evidence and previous_break is None and not b.get("page_break_before")
                and (
                    kind in TABLE_BLOCKS
                    or (
                        kind == "p"
                        and not _is_trailing_note_or_todo(b)
                        and len((b.get("text") or "").strip()) <= 60
                        and i + 1 < len(blocks)
                        and blocks[i + 1]["type"] in TABLE_BLOCKS
                    )
                )
            )
            after_signed_heading_break = (
                role == "bid" and not cover_chapter and not toc_chapter
                and after_signed_doc and kind == "heading"
                and previous_break is None and not b.get("page_break_before")
            )
            business_subform_break = False
            if (role == "bid" and not cover_chapter and not toc_chapter
                    and kind == "heading" and previous_break is None and not b.get("page_break_before")):
                cur_level = render_block.get("level", 1)
                sub_has_form, sub_has_signoff = _subsection_profile(
                    blocks, i, signoff_indices, section_signoff_indices,
                )
                if seen_form_or_proof_in_section and (sub_has_form or sub_has_signoff):
                    business_subform_break = True
                elif (seen_content_in_section and sub_has_signoff
                      and (prev_heading_level is None or cur_level <= prev_heading_level)):
                    business_subform_break = True
            inline_chapter_break = (
                role == "bid" and not cover_chapter and not toc_chapter
                and i > 0 and kind == "heading" and _is_top_level_chapter_heading(render_block)
                and previous_break is None and not b.get("page_break_before")
            )
            page_break = (b.get("page_break_before")
                          or i == 0 and (cover_break_before_evidence or toc_break or chapter_break)
                          or same_chapter_toc_break
                          or after_evidence_heading_break
                          or after_evidence_table_break
                          or after_signed_heading_break
                          or business_subform_break
                          or inline_chapter_break) and not section_started
            if kind == "toc":
                after_toc_in_chapter = True
            elif kind == "break" or page_break or section_started or same_chapter_toc_break:
                after_toc_in_chapter = False
            self_page_break = kind in {"evidence", "group", "evidence_card", "image_grid", "source_section"}
            toc_heading = toc_chapter and kind == "heading" and "".join(b["text"].split()) == "目录"
            if page_break and kind not in TEXT_BLOCKS and not self_page_break:
                d.add_page_break()
            p=_block(d,render_block,style,toc_heading=toc_heading,evidence_page_break=bool(self_page_break and page_break),
                     original_form=original if (form_role == "self" or kind == "source_section") else None,
                     native_form=native if form_role == "self" else None,
                     section_info=section_info,
                     force_landscape=wants_landscape if kind in TABLE_BLOCKS else None,
                     approved_edits=approved_edits)
            previous_break = p if kind == "break" else None
            if kind in {"break", "heading"}:
                previous_was_evidence = False
                seen_evidence_in_section = False
                after_signed_doc = False
                seen_form_or_proof_in_section = False
                seen_content_in_section = False
                prev_heading_level = render_block.get("level", 1) if kind == "heading" else None
            else:
                if kind in {"evidence", "group", "evidence_card"}:
                    previous_was_evidence = True
                    seen_evidence_in_section = True
                elif not (previous_was_evidence and _is_trailing_note_or_todo(b)):
                    previous_was_evidence = False
                if (i in signoff_break_clusters and signoff_break_clusters[i][1]) or i in section_signoff_indices:
                    after_signed_doc = True
                elif not (after_signed_doc and _is_trailing_note_or_todo(b)):
                    if kind in _FORM_OR_PROOF_TYPES or kind == "source_section" or (kind == "p" and not _is_trailing_note_or_todo(b)):
                        after_signed_doc = False
                if kind in _FORM_OR_PROOF_TYPES:
                    seen_form_or_proof_in_section = True
                if kind in _FORM_OR_PROOF_TYPES or kind == "source_section" or (kind == "p" and (b.get("text") or "").strip()):
                    seen_content_in_section = True
            if kind in {"heading", "p"} and form_role == "intro":
                p.paragraph_format.keep_together = True
                p.paragraph_format.keep_with_next = True
            elif kind == "p" and form_role == "trailing" and wants_landscape:
                p.paragraph_format.keep_together = True
            elif kind in {"heading", "p"} and wants_landscape:
                if kind == "p" and i > 0 and _effective_landscape(blocks[i - 1]):
                    p.paragraph_format.keep_together = True
                else:
                    p.paragraph_format.keep_with_next = True
            if i in cover_layout and not toc_heading:
                _cover_text(p, b, style, cover_layout[i])
            elif i in signoff_clusters and not cover_chapter and not toc_chapter and form_role != "intro":
                is_first_sig, is_last_sig = signoff_clusters[i]
                _indent(p._p, 0, style.body_pt)
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                p.paragraph_format.left_indent = Cm(7.2)
                p.paragraph_format.keep_together = True
                if is_first_sig:
                    p.paragraph_format.space_before = Pt(14)
                if not is_last_sig:
                    p.paragraph_format.keep_with_next = True
            elif not toc_heading and b.get("compact") and kind in TEXT_BLOCKS:
                p.paragraph_format.space_before = Pt(0)
                p.paragraph_format.space_after = Pt(4)
                p.paragraph_format.line_spacing = 1.15
            if cover_chapter or toc_chapter:
                _indent(p._p, 0, style.body_pt)
            if page_break and kind in TEXT_BLOCKS:
                p.paragraph_format.page_break_before=True
            names_here=[key] if i==0 else []
            if i == 0 and carried_anchors:
                for carried in carried_anchors:
                    if carried not in names_here:
                        names_here.append(carried)
                carried_anchors.clear()
            anchor = b.get("anchor")
            if anchor and anchor not in names_here and not (i > 0 and anchor == key):
                names_here.append(anchor)
            for name in names_here:
                if name in anchors:
                    raise ValueError("书签重名 "+name)
                _index_bookmark(p,index,name)
                anchors.add(name)
                index+=1
    targets = set(d.element.body.xpath(".//w:hyperlink/@w:anchor"))
    for instruction in _field_instructions(d.element.body):
        match = re.match(r'\s*PAGEREF\s+(?:"([^"]+)"|([^\s\\]+))', instruction, re.IGNORECASE)
        if match:
            targets.add(match[1] or match[2])
    bookmark_names = set(d.element.body.xpath(".//w:bookmarkStart/@w:name"))
    if targets - bookmark_names:
        raise ValueError("本件缺书签 " + ", ".join(sorted(targets - bookmark_names)))
    for table_elem in d.element.body.iter(qn("w:tbl")):
        _strip_outline_levels(table_elem)
    d.save(target)
    with ZipFile(target) as z:
        if z.testzip() is not None:
            raise ValueError("Word ZIP 无效")


def _documents(db):
    active = _active_names()
    docs={role:[] for role in active}
    for role,key,body in db.execute("SELECT role,key,body FROM chapters ORDER BY role,position,key"):
        if role in docs:
            docs[role].append((key,json.loads(body)["blocks"]))
    return docs


def _digest(value):
    return hashlib.sha256(_encode(value).encode()).hexdigest()


def _edit(db, args):
    role, key = args["doc"], args["key"]
    current = db.execute("SELECT rev,body FROM chapters WHERE role=? AND key=?", (role,key)).fetchone()
    if not current or args["expected_revision"] != current[0]:
        raise ValueError("章节版本已变化或不存在，请用 draft_status 获取当前修订号")
    payload = json.loads(current[1])
    edits = args["edits"]
    if not isinstance(edits, list) or not edits:
        raise ValueError("至少需要一处修订")
    def index(value, items):
        if type(value) is not int or not 1 <= value <= len(items):
            raise ValueError("修订位置超出段落或单元格范围")
        return value - 1
    for edit in edits:
        block = payload["blocks"][index(edit["block"], payload["blocks"])]
        kind = block["type"]
        if kind == "table":
            rows = block["rows"]
            container = rows[index(edit.get("row"), rows)]
            field = index(edit.get("column"), container)
        else:
            if "row" in edit or "column" in edit or kind not in {"heading","p","title","group","evidence","issued_form"}:
                raise ValueError("此位置需要通过 draft_write 修改完整章节或原表填槽")
            container = block
            field = "text" if kind in {"p","heading","title"} else "caption"
        before, after = _check_text(edit["before"]), _check_text(edit["after"])
        current_text = container.get(field, "") if isinstance(container, dict) else container[field]
        if not before or current_text.count(before) != 1:
            raise ValueError("原文在指定位置没有唯一匹配，尚未保存任何修改")
        container[field] = current_text.replace(before, after, 1)
    body = _encode(payload)
    revision = current[0]
    if body != current[1]:
        revision += 1
        db.execute("UPDATE chapters SET body=?, rev=? WHERE role=? AND key=?", (body,revision,role,key))
    return {"doc":role,"key":key,"revision":revision,"edits":len(edits)}


def _review_release(manifest, docs, root, title):
    if _is_semi_finished():
        if __package__:
            from . import guardrail
        else:
            import guardrail
        return guardrail.verify_semi_finished(manifest, docs, root, title)
    if __package__:
        from . import claim_review
    else:
        import claim_review
    return claim_review.review_release(manifest, docs, root, title)


def _release_binding(title, docs, manifest):
    from company_bid import rendering
    libraries = ("python-docx", "pdfplumber", "pypdf", "Pillow", "pypdfium2")
    if _is_semi_finished():
        from company_bid.platform import tender_ocr

        files = [Path(__file__), Path(__file__).with_name("guardrail.py"),
                 Path(__file__).with_name("package_index.py"),
                 Path(__file__).with_name("knowledge.py"), Path(__file__).with_name("freeze_blind.py"),
                 Path(rendering.__file__), Path(tender_ocr.__file__)]
        schema = "bid.semi-finished-release.v1"
    else:
        files = [Path(__file__), Path(__file__).with_name("claim_review.py"),
                 Path(__file__).with_name("knowledge.py"), Path(__file__).with_name("freeze_blind.py"),
                 Path(rendering.__file__)]
        schema = "bid.claim-reviewed-release.v1"
    write_scope = os.environ.get("DSH_BID_WRITE_SCOPE", "business_only")
    write_scope = write_scope.strip() if isinstance(write_scope, str) else ""
    if write_scope not in ("business_only", "business_plus_tech_l1"):
        write_scope = "business_only"
    binding = {"schema": schema, "content_sha256": _digest([title, docs]),
               "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
               "code_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
               "libraries": {name: installed_version(name) for name in libraries}}
    if write_scope == "business_plus_tech_l1":
        binding["write_scope"] = "business_plus_tech_l1"
    return binding


def _review_record(key):
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("审查编号无效")
    path = _folder() / "claim-receipts" / (key + ".json")
    if not path.is_file():
        raise ValueError("此项目没有对应的审查记录")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != key:
        raise ValueError("审查记录哈希不一致")
    return json.loads(raw)


def _show_findings(args):
    key = args["review_id"]
    offset = args.get("offset", 0)
    limit = args.get("limit", 12)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 40:
        raise ValueError("审查分页参数无效")
    result = _review_record(key)["review"]
    findings = result["findings"]
    return {"review_id": key, "passed": result["passed"], "total": len(findings),
            "findings": findings[offset:offset + limit]}


def _save_review(root, binding, result):
    if (not isinstance(result, dict) or type(result.get("passed")) is not bool
            or not isinstance(result.get("findings"), list)
            or (result["passed"] and result["findings"])):
        raise ValueError("独立核验未返回可认证结论，草稿已保留")
    record = {"binding": binding, "review": result}
    review_id = _digest(record)
    target = root / "claim-receipts" / (review_id + ".json")
    target.parent.mkdir(exist_ok=True)
    raw = _encode(record).encode()
    # Publish complete files in one rename. Readers can only see the final bytes.
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            source = Path(temp) / "record.json"
            source.write_bytes(raw)
            os.replace(source, target)
    if target.read_bytes() != raw:
        raise ValueError("审查记录内容不一致")
    return review_id


def _guardrail_module():
    if __package__:
        from . import guardrail
        return guardrail
    import guardrail
    return guardrail


class GuardrailRejected(ValueError):
    """A published review exists and can be located by its immutable ID."""

    def __init__(self, review_id, limit):
        self.review_id = review_id
        record = _review_record(review_id)["review"]
        findings = record.get("findings", [])
        guardrail = _guardrail_module()
        tiers = guardrail.summarize_tiers(findings)
        self.tier_counts = record.get("tier_counts") or tiers["counts"]
        self.hard_count = int(self.tier_counts.get("hard", 0))
        self.soft_count = int(self.tier_counts.get("soft_high_risk", 0)) + int(self.tier_counts.get("soft_warning", 0))
        self.degradable = self.hard_count == 0 and bool(findings)
        self.signature = record.get("findings_signature") or guardrail.findings_signature(findings)
        brief = _show_findings({"review_id": review_id, "limit": limit})
        brief["tier_counts"] = self.tier_counts
        super().__init__("核验未通过，文档尚未发布。可按 review_id 调用 draft_review_findings 查阅全部原因。"
                         + _encode(brief))


def _sanitize_degraded_text(text):
    """Neutralize [[page:...]] / [[link:...|...]] examples inside guardrail diagnostic messages
    so fallback rendering of `issues.docx` never turns doc examples into live Word PAGEREF/hyperlinks.
    """
    raw = str(text or "")
    return REF.sub(lambda m: f"[{m.group(0)[2:-2]}]", raw)


def _degraded_issues_chapter(tiers, existing_keys=()):
    blocks = [{"type": "heading", "level": 1, "text": "发稿检查未自动消解项（需人工复核）"}]
    high = tiers["soft_high_risk"]
    warn = tiers["soft_warning"]
    if high:
        blocks.append({"type": "heading", "level": 2, "text": "P0 高危未自动消解项（废标风险，定稿前逐项核对）"})
        blocks.append({
            "type": "p",
            "text": f"【待办-P0：本次为带高危警示保底出稿，共 {len(high)} 项官方原表或关键商业条款未自动消解，关联废标风险，定稿前务必逐项核对并补齐原表！】",
        })
        rows = [["序号", "级别", "规则", "章节/位置", "问题说明", "建议处理"]]
        for idx, item in enumerate(high, 1):
            loc = _sanitize_degraded_text(f"{item.get('key') or ''} ({item.get('location') or ''})".strip())
            rows.append([str(idx), "P0 高危", _sanitize_degraded_text(item.get("rule")), loc,
                         _sanitize_degraded_text(item.get("issue")), _sanitize_degraded_text(item.get("action"))])
        blocks.append({"type": "table", "rows": rows, "header_rows": 1})
    if warn:
        blocks.append({"type": "heading", "level": 2, "text": "P2 软性提示未自动消解项（请人工复核确认）"})
        blocks.append({
            "type": "p",
            "text": f"【待办-P2：另有 {len(warn)} 项软性格式或评审索引提示未在自动修订轮次内消解，请人工复核确认。】",
        })
        rows = [["序号", "级别", "规则", "章节/位置", "问题说明", "建议处理"]]
        for idx, item in enumerate(warn, 1):
            loc = _sanitize_degraded_text(f"{item.get('key') or ''} ({item.get('location') or ''})".strip())
            rows.append([str(idx), "软性提示", _sanitize_degraded_text(item.get("rule")), loc,
                         _sanitize_degraded_text(item.get("issue")), _sanitize_degraded_text(item.get("action"))])
        blocks.append({"type": "table", "rows": rows, "header_rows": 1})
    taken = set(existing_keys)
    key = "guardrail_unresolved"
    suffix = 2
    while key in taken:
        key = f"guardrail_unresolved_{suffix}"
        suffix += 1
    return (key, blocks)


def _unresolved_summary(tiers):
    guardrail = _guardrail_module()
    return {
        "tier_counts": dict(tiers["counts"]),
        "items": [
            {
                "tier": guardrail.rule_tier(item.get("rule")),
                "rule": str(item.get("rule") or ""),
                "doc": str(item.get("doc") or ""),
                "key": str(item.get("key") or ""),
                "issue": str(item.get("issue") or "")[:300],
                "action": str(item.get("action") or "")[:300],
            }
            for item in [*tiers["soft_high_risk"], *tiers["soft_warning"]][:30]
        ],
    }


def _publish(db, args, *, allow_degraded=False):
    active = _active_names()
    title = _check_text(args["project_title"]).strip()
    if not title:
        raise ValueError("缺少项目名称")

    def _bid_has_body(chapters):
        for _, blocks in chapters:
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "p":
                    if str(block.get("text") or "").strip():
                        return True
                elif kind == "table":
                    rows = block.get("rows") or []
                    if any(str(cell or "").strip() for row in rows if isinstance(row, list) for cell in row):
                        return True
                elif kind in {"source_table", "source_section", "issued_form", "evidence",
                              "group", "evidence_card", "image_grid"}:
                    return True
        return False

    def _apply_missing_issues_fallback(source_docs):
        if not (allow_degraded and _is_semi_finished() and source_docs.get("bid")
                and not source_docs.get("issues")):
            return source_docs, False
        guardrail = _guardrail_module()
        fallback_blocks = [
            {"type": "heading", "level": 1, "text": "待办与风险清单（保底生成）"},
            {"type": "heading", "level": 2, "text": "P0 必须人工核对（原稿缺少待办与风险清单）"},
            {"type": "table", "header_rows": 1, "rows": [
                ["序号", "核对事项", "处理要求"],
                ["1", "补齐待办与风险清单",
                 "原稿未提供待办与风险清单章节。请经办对照《投标文件》与招标原件，逐项补齐并核对 P0～P3 待办、风险、报价、签章与人员事项。"],
            ]},
            {"type": "p", "text": guardrail.TODO_CLEAR_NOTICE},
        ]
        return {**source_docs, "issues": [("auto_intro", fallback_blocks)]}, True

    docs = _documents(db)
    if _is_semi_finished() and docs.get("bid") and not _bid_has_body(docs["bid"]):
        raise ValueError("《投标文件》仅有标题、目录或空章节，缺少正文内容，不能发布或保底出稿")
    docs, missing_issues_fallback = _apply_missing_issues_fallback(docs)
    if not all(docs.values()):
        missing = "、".join(active[r] for r, ch in docs.items() if not ch)
        raise ValueError(f"需先保存全部文档章节后才能发布（缺少：{missing}）")
    db.commit()  # Long PDF, verifier and Word operations may run concurrently with editing.
    root = _folder()
    manifest_path = os.environ.get("DSH_BID_MANIFEST")
    if not manifest_path or not Path(manifest_path).is_file():
        raise ValueError("缺少冻结来源清单，无法独立核验")
    manifest = Path(manifest_path)
    binding = _release_binding(title, docs, manifest)
    version = _digest(binding)
    base=root/"releases"
    base.mkdir(exist_ok=True)
    dest=base/version
    degraded_mode = False
    unresolved = None
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        stage=Path(tmp)/"package"
        if _is_semi_finished():
            result = _review_release(manifest, docs, root, title)
            if missing_issues_fallback:
                guardrail = _guardrail_module()
                findings = list(result.get("findings", []))
                if not any(item.get("rule") == "empty_checklist" and item.get("doc") == "issues" for item in findings):
                    findings.append({
                        "doc": "issues", "key": "auto_intro", "location": "document", "rule": "empty_checklist",
                        "matched": "保底生成",
                        "issue": "原稿未提供《待办与风险清单》，本次仅保底生成 P0 核对项并带警示出稿，不能视为已完成实质清单。",
                        "action": "补编 P0～P3 实质待办与风险清单，逐项核对后再重新发布。",
                    })
                tiers = guardrail.summarize_tiers(findings)
                result = {
                    **result,
                    "passed": False,
                    "findings": findings,
                    "tier_counts": tiers["counts"],
                    "degradable": tiers["degradable"],
                    "findings_signature": guardrail.findings_signature(findings),
                }
            review_id = _save_review(root, binding, result)
            render_docs = docs
            if not result["passed"]:
                guardrail = _guardrail_module()
                tiers = guardrail.summarize_tiers(result.get("findings", []))
                if not (allow_degraded and tiers["degradable"]):
                    raise GuardrailRejected(review_id, 12)
                degraded_mode = True
                unresolved = _unresolved_summary(tiers)
                render_docs = {
                    **docs,
                    "issues": [_degraded_issues_chapter(tiers, existing_keys=(k for k, _ in docs["issues"])), *docs["issues"]],
                }
            if not dest.exists():
                stage.mkdir()
                approved_hashes = frozenset(result.get("approved_template_edit_hashes") or ())
                clean_summary = None
                try:
                    if __package__:
                        from . import clean_room as _clean_room
                    else:
                        import clean_room as _clean_room
                    render_docs, clean_summary = _clean_room.clean_bid_docs(render_docs, root=root)
                except Exception:
                    clean_summary = None
                for role in active:
                    try:
                        if approved_hashes:
                            _render(role,render_docs[role],stage/(active[role]+".docx"),title,names=active,
                                    approved_edits=approved_hashes)
                        else:
                            _render(role,render_docs[role],stage/(active[role]+".docx"),title,names=active)
                    except (KeyError,ValueError,IndexError,TypeError) as exc:
                        raise ValueError(f"{role} 出稿失败：{exc}") from exc
        else:
            if not dest.exists():
                stage.mkdir()
                for role in active:
                    try:
                        _render(role,docs[role],stage/(active[role]+".docx"),title,names=active)
                    except (KeyError,ValueError,IndexError,TypeError) as exc:
                        raise ValueError(f"{role} 出稿失败：{exc}") from exc
            result = _review_release(manifest, docs, root, title)
            review_id = _save_review(root, binding, result)
            if not result["passed"]:
                raise GuardrailRejected(review_id, 6)
        db.execute("BEGIN IMMEDIATE")
        current_docs = _documents(db)
        current_docs, _ = _apply_missing_issues_fallback(current_docs)
        if docs != current_docs or binding["manifest_sha256"] != hashlib.sha256(manifest.read_bytes()).hexdigest():
            raise ValueError("审查期间草稿或来源已改变，请重新发布当前稿")
        if not dest.exists():
            files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in stage.glob("*.docx")}
            payload = {"version": version, "files": files, "claim_review_id": review_id, "binding": binding}
            if degraded_mode:
                payload["guardrail_mode"] = "degraded_with_warnings"
                payload["unresolved_summary"] = unresolved
            (stage / "receipt.json").write_text(_encode(payload), encoding="utf-8")
            stage.rename(dest)
    receipt = json.loads((dest/"receipt.json").read_bytes())
    recorded = _review_record(receipt["claim_review_id"])
    review_ok = bool(recorded["review"].get("passed"))
    if not review_ok and allow_degraded and receipt.get("guardrail_mode") == "degraded_with_warnings":
        tiers = _guardrail_module().summarize_tiers(recorded["review"].get("findings", []))
        review_ok = bool(tiers["degradable"])
    if (receipt.get("binding") != binding or receipt.get("version") != version
            or recorded["binding"] != binding or not review_ok
            or any(receipt["files"].get(name + ".docx") != hashlib.sha256((dest / (name + ".docx")).read_bytes()).hexdigest()
                   for name in active.values())):
        raise ValueError("发布回执完整性校验失败")
    return receipt


def publish_current(project_title: str, *, allow_degraded: bool = True) -> dict:
    """Zero-LLM host-side publish of the current frozen draft.sqlite (with optional soft-warning degradation)."""
    db = sqlite3.connect(_folder() / "draft.sqlite", timeout=120)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
        db.execute("BEGIN IMMEDIATE")
        receipt = _publish(db, {"project_title": project_title}, allow_degraded=allow_degraded)
        db.commit()
        return receipt
    finally:
        db.close()


def call(name,args):
    if name=="draft_review_findings":
        return [{"type":"text","text":_encode(_show_findings(args))}]
    active = _active_names()
    db=sqlite3.connect(_folder()/"draft.sqlite",timeout=120)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
        db.execute("BEGIN IMMEDIATE")
        role=args.get("doc")
        if role is not None and role not in active:
            raise ValueError("doc 应为 " + "/".join(active))
        if name=="draft_write":
            key=args["key"]
            if not KEY.fullmatch(key) or not args["blocks"] or not isinstance(args["order"],int):
                raise ValueError("请给有效的 key、整数 order 和非空 blocks")
            for b in args["blocks"]:
                _check_block(b)
            body=_encode({"blocks":args["blocks"],"sources":args.get("sources",[])})
            old=db.execute("SELECT rev,position,body FROM chapters WHERE role=? AND key=?",(role,key)).fetchone()
            rev=old[0] if old else 0
            if not old or (args["order"],body)!=old[1:]:
                if args.get("expected_revision",0)!=rev:
                    raise ValueError(f"章节已存在或版本过期；请先读取当前章节，并提供 expected_revision={rev}")
                rev+=1
                db.execute("INSERT OR REPLACE INTO chapters VALUES (?,?,?,?,?)",(role,key,args["order"],body,rev))
            result={"doc":role,"key":key,"revision":rev,"blocks":len(args["blocks"])}
        elif name=="draft_edit":
            result=_edit(db, args)
        elif name=="draft_publish":
            result=_publish(db,args)
        elif name=="draft_status":
            rows=db.execute("SELECT role,key,position,rev,body FROM chapters ORDER BY role,position,key")
            result=[{"doc":r,"key":k,"order":p,"revision":v,**(json.loads(body) if args.get("key")==k else {})}
                    for r,k,p,v,body in rows if (not role or r==role) and (not args.get("key") or args["key"]==k)]
        else:
            raise ValueError("未知撰写工具")
        db.commit()
        return [{"type":"text","text":_encode(result)}]
    finally:
        db.close()
