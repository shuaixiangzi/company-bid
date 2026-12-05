"""Incremental model-authored Word documents for the isolated comparison."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from copy import deepcopy
from importlib.metadata import version as installed_version
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION_START
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from docx.text.run import Run
from PIL import Image

from company_bid.models import DocumentStyle
from company_bid.rendering import (
    _base_document, _field, _font, _format_table, _geometry, _indent, _index_bookmark, _page_furniture, _plain,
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
TYPES = {"title","heading","p","break","toc","table","source_table","evidence","group","issued_form"}
TEXT_BLOCKS = {"title", "heading", "p"}
TABLE_BLOCKS = {"table", "source_table"}
GRAMMAR = (
    "逐章写入。blocks 是对象数组，每块 type 如下。title/heading/p 用 text，heading 可用 level 1–3，"
    "可选 align(left/center/right)、page_break_before。break 换页，toc 插入真实目录域。"
    "table 用 rows(字符串二维数组)，可选 widths(相对列宽)、merges([[r0,c0,r1,c1]])、header_rows。"
    "证件粘贴位可用空字符串矩阵和 header_rows=0，min_row_height_cm 可设最小行高 0.3–6 厘米，内容较高时自动扩展。"
    "source_table 用 page,table(均从1开始)，可选 source_id（非主件 PDF）、fills([[零基行,零基列,文本]])、header_rows，保留原件网格及最小行高。"
    "显式 min_row_height_cm 可覆盖 table/source_table 的最小行高。"
    "table/source_table 未指定 header_rows 时，键值对表单默认不重复首行。"
    "table/source_table 可用布尔 landscape=true 切换至 A4 横向页，适合原件横表或内容较宽的表。"
    "evidence 用 evidence_id、可选 caption，引入冻结原图；group 用 group_id、可选 caption，按原序装配。"
    "issued_form 用 source_id 复制内嵌 Word 原生段表，仅允许 PAGE/NUMPAGES/PAGEREF/TOC 域；"
    "遇外部模板域时，用 bid_tender_docx 读取原字段后以 table 块按原列重排。"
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
                 "min_row_height_cm":{"type":"number","minimum":0.3,"maximum":6,
                                      "description":"table/source_table 的显式最小行高（厘米），内容可撑高"}},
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
    if "min_row_height_cm" in block:
        height = block["min_row_height_cm"]
        if kind not in TABLE_BLOCKS or type(height) not in (int, float) or not 0.3 <= height <= 6:
            raise ValueError("min_row_height_cm 仅用于 table/source_table，范围为 0.3–6 厘米")
    if kind in TEXT_BLOCKS:
        _check_text(block.get("text"))
    if kind=="heading" and block.get("level",1) not in (1,2,3):
        raise ValueError("heading.level 取 1、2 或 3")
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
    if kind=="source_table" and not all(isinstance(block.get(k),int) and block[k]>0 for k in ("page","table")):
        raise ValueError("page、table 从 1 开始")


def _add_text(p,text):
    start = 0
    for match in _INLINE_TEXT.finditer(text):
        if match.start() > start:
            p.add_run(text[start:match.start()])
        if anchor := match["page"]:
            _field(p, f"PAGEREF {anchor} \\h", placeholder="更新页码")
        elif anchor := match["link"]:
            hyperlink = OxmlElement("w:hyperlink")
            hyperlink.set(qn("w:anchor"), anchor)
            # WPS preserves a visited-history link as an internal field when exporting PDF.
            hyperlink.set(qn("w:history"), "1")
            run = Run(OxmlElement("w:r"), p)
            run.text = match["label"]
            run.underline = True
            run.font.color.rgb = RGBColor(0x05, 0x63, 0xC1)
            hyperlink.append(run._r)
            p._p.append(hyperlink)
        else:
            run = p.add_run(match["todo"])
            run.bold = True
            run.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
            run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        start = match.end()
    if start < len(text):
        p.add_run(text[start:])


def _table(d,block,style):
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
            rows[i][j]=_check_text(text)
        options = {**native, **block}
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
    widths=options.get("widths") or [1]*n
    if len(widths)!=n or not all(isinstance(x,(int,float)) and x>0 for x in widths):
        raise ValueError("列宽数量或数值无效")
    wide = n >= 7
    landscape = _landscape_table(block)
    table_options = {"table_pt": 9} if wide else {}
    if landscape:
        table_options["body_line_spacing"] = 1.0
    table_style = style.model_copy(update=table_options) if table_options else style
    _format_table(d,t,widths,table_style,header_rows=header_rows,tight_cells=wide or landscape)
    heights = native.get("row_heights_cm", []) if source_table else []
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
    for r,c,r2,c2 in options.get("merges",[]):
        if not(0<=r<=r2<len(rows) and 0<=c<=c2<n):
            raise ValueError("合并范围越界")
        t.cell(r,c).merge(t.cell(r2,c2))
    return t.cell(0,0).paragraphs[0]


def _picture(d,item,caption,*,page_break_before=False,max_height_cm=20.0):
    import knowledge
    data,_=knowledge.evidence_image(item)
    with Image.open(BytesIO(data)) as img:
        w,h=img.size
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


def _block(d,b,style,*,toc_heading=False,evidence_page_break=False):
    kind=b["type"]
    if kind in TABLE_BLOCKS:
        return _table(d,b,style)
    if kind=="evidence":
        return _picture(d,b["evidence_id"],b.get("caption",""),page_break_before=evidence_page_break,
                        max_height_cm=20.5 if evidence_page_break else 18.5)
    if kind=="group":
        import knowledge
        pages=knowledge.evidence_group(b["group_id"])
        if not pages:
            raise ValueError("证据组为空")
        first=_picture(d,pages[0]["evidence_id"],b.get("caption",""),page_break_before=evidence_page_break,
                       max_height_cm=20.5 if evidence_page_break else 18.5)
        for page in pages[1:]:
            _picture(d,page["evidence_id"],"",page_break_before=True,max_height_cm=20.5)
        return first
    if kind=="issued_form":
        import knowledge
        original=Document(BytesIO(knowledge.tender_docx_bytes(b["source_id"])))
        for instruction in _field_instructions(original.element.body):
            command = re.match(r"\s*([A-Za-z]+)(?=\s|\\|$)", instruction)
            if command is None or command[1].upper() not in {"PAGE", "NUMPAGES", "PAGEREF", "TOC"}:
                raise ValueError(
                    "该随附 Word 含外部模板域（如 AUTOTEXT/DOCPROPERTY），直接嵌入会导致 WPS 刷新报错；"
                    "请用 bid_tender_docx 读取原字段后以 table 块按原列重排"
                )
        p=d.add_paragraph(b.get("caption",""))
        for element in original.element.body:
            if element.tag==qn("w:sectPr"):
                continue
            if element.xpath(".//*[@r:id or @r:embed or @r:link]"):
                raise ValueError("该原表含外部部件，需使用原表工具逐表装配")
            d.element.body.sectPr.addprevious(deepcopy(element))
        return p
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


def _landscape_table(block):
    return block["type"] in TABLE_BLOCKS and block.get("landscape") is True


def _short_table_note(block):
    return (block["type"] == "p" and not block.get("page_break_before")
            and 0 < len(block["text"]) <= 260 and not REF.search(block["text"]))


def _block_wants_landscape(blocks, index):
    block = blocks[index]
    kind = block["type"]
    if kind in TABLE_BLOCKS:
        return _landscape_table(block)
    if kind == "heading":
        next_index = index + 1
        while next_index < len(blocks) and blocks[next_index]["type"] == "heading":
            next_index += 1
        if next_index < len(blocks) and _short_table_note(blocks[next_index]):
            next_index += 1
        return next_index < len(blocks) and _landscape_table(blocks[next_index])
    if kind == "p" and index > 0 and _short_table_note(block):
        previous = blocks[index - 1]
        return _landscape_table(previous) or (previous["type"] == "heading" and index + 1 < len(blocks)
                                              and _landscape_table(blocks[index + 1]))
    return False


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
    if landscape:
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width, section.page_height = Cm(29.7), Cm(21)


def _render(role,chapters,target,title,names=None):
    active_names = names or _active_names()
    style=DocumentStyle()
    d=_base_document(SimpleNamespace(style=style,project=SimpleNamespace(name=title)),active_names[role])
    _page_furniture(d.sections[0],style,numbered=True,start=1)
    anchors=set()
    index=1
    landscape = False
    previous_break = None
    previous_cover = False
    for key,blocks in chapters:
        if not blocks:
            continue
        cover_break = (previous_cover and previous_break is None and blocks[0]["type"] != "break"
                       and not blocks[0].get("page_break_before"))
        cover_break_before_evidence = cover_break and blocks[0]["type"] in {"evidence", "group"}
        if cover_break and not cover_break_before_evidence:
            previous_break = d.add_page_break()
        cover_chapter = key == "cover"
        previous_cover = cover_chapter
        toc_chapter = key == "toc" or any(b["type"] == "toc" for b in blocks)
        cover_layout = _cover_layout(blocks, style, title, d.sections[-1]) if cover_chapter else {}
        for i,b in enumerate(blocks):
            kind = b["type"]
            wants_landscape = _block_wants_landscape(blocks, i)
            section_started = kind != "break" and wants_landscape != landscape
            if section_started:
                _table_section(d, style, wants_landscape, previous_break)
                landscape = wants_landscape
            page_break = (b.get("page_break_before") or i == 0 and cover_break_before_evidence) and not section_started
            evidence = kind in {"evidence", "group"}
            toc_heading = toc_chapter and kind == "heading" and "".join(b["text"].split()) == "目录"
            if page_break and kind not in TEXT_BLOCKS and not evidence:
                d.add_page_break()
            p=_block(d,b,style,toc_heading=toc_heading,evidence_page_break=bool(evidence and page_break))
            previous_break = p if kind == "break" else None
            if kind in {"heading", "p"} and wants_landscape:
                if kind == "p" and i > 0 and _landscape_table(blocks[i - 1]):
                    p.paragraph_format.keep_together = True
                else:
                    p.paragraph_format.keep_with_next = True
            if i in cover_layout and not toc_heading:
                _cover_text(p, b, style, cover_layout[i])
            elif not toc_heading and b.get("compact") and kind in TEXT_BLOCKS:
                p.paragraph_format.space_before = Pt(0)
                p.paragraph_format.space_after = Pt(4)
                p.paragraph_format.line_spacing = 1.15
            if cover_chapter or toc_chapter:
                _indent(p._p, 0, style.body_pt)
            if page_break and kind in TEXT_BLOCKS:
                p.paragraph_format.page_break_before=True
            names_here=[key] if i==0 else []
            if b.get("anchor") and b["anchor"] not in names_here:
                names_here.append(b["anchor"])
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
    return {"schema": schema, "content_sha256": _digest([title, docs]),
            "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "code_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
            "libraries": {name: installed_version(name) for name in libraries}}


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


def _publish(db, args):
    active = _active_names()
    title = _check_text(args["project_title"]).strip()
    if not title:
        raise ValueError("缺少项目名称")
    docs = _documents(db)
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
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        stage=Path(tmp)/"package"
        if _is_semi_finished():
            result = _review_release(manifest, docs, root, title)
            review_id = _save_review(root, binding, result)
            if not result["passed"]:
                brief = _show_findings({"review_id": review_id, "limit": 12})
                raise ValueError("核验未通过，文档尚未发布。可按 review_id 调用 draft_review_findings 查阅全部原因。"
                                 + _encode(brief))
            if not dest.exists():
                stage.mkdir()
                for role in active:
                    try:
                        _render(role,docs[role],stage/(active[role]+".docx"),title,names=active)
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
                brief = _show_findings({"review_id": review_id, "limit": 6})
                raise ValueError("核验未通过，文档尚未发布。可按 review_id 调用 draft_review_findings 查阅全部原因。"
                                 + _encode(brief))
        db.execute("BEGIN IMMEDIATE")
        if docs != _documents(db) or binding["manifest_sha256"] != hashlib.sha256(manifest.read_bytes()).hexdigest():
            raise ValueError("审查期间草稿或来源已改变，请重新发布当前稿")
        if not dest.exists():
            files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in stage.glob("*.docx")}
            (stage / "receipt.json").write_text(_encode({"version":version,"files":files,
                                                        "claim_review_id": review_id, "binding": binding}),encoding="utf-8")
            stage.rename(dest)
    receipt = json.loads((dest/"receipt.json").read_bytes())
    recorded = _review_record(receipt["claim_review_id"])
    if (receipt.get("binding") != binding or receipt.get("version") != version
            or recorded["binding"] != binding or not recorded["review"]["passed"]
            or any(receipt["files"].get(name + ".docx") != hashlib.sha256((dest / (name + ".docx")).read_bytes()).hexdigest()
                   for name in active.values())):
        raise ValueError("发布回执完整性校验失败")
    return receipt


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
