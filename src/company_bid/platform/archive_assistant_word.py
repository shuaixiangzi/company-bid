"""Deterministic company archive excerpts in editable Word format."""

from __future__ import annotations

import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO
from math import ceil
from typing import Literal
from zipfile import ZipFile

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.table import Table, _Row
from PIL import Image

from ..models import DocumentStyle
from ..rendering import _font, _format_table, _geometry, _indent
from .archive_assistant_provider import ArchiveAssistantError


ArchiveField = Literal[
    "seq", "title", "owner", "amount", "sign_year", "sign_date", "service_scope", "person_name",
    "certificate", "certificate_level", "certificate_no", "issuing_authority", "social_security",
    "audit_year", "audit_firm", "valid_through", "missing_gaps", "blank_pending",
]
FIELD_LABELS = {
    "seq": "序号", "title": "档案名称", "owner": "业主或采购单位", "amount": "合同金额（万元）",
    "sign_year": "签订年份", "sign_date": "签订日期", "service_scope": "服务或许可范围",
    "person_name": "人员姓名", "certificate": "证书名称", "certificate_level": "资质或职称等级",
    "certificate_no": "证书编号", "issuing_authority": "发证机关", "social_security": "社保时段",
    "audit_year": "审计年度", "audit_firm": "会计师事务所", "valid_through": "有效期至",
    "missing_gaps": "缺件或待核事项", "blank_pending": "待补",
}
_FIELD_ALIASES = {
    "seq": ("序号", "序次", "no.", "no"),
    "title": ("档案名称", "套包名称", "项目名称", "工程名称", "合同名称", "业绩名称", "项目标题", "项目"),
    "owner": ("业主", "采购单位", "采购人", "建设单位", "委托单位", "甲方", "发包人", "发包单位"),
    "amount": ("合同金额", "合同额", "合同价", "项目金额", "成交金额", "金额", "价款"),
    "sign_year": ("签订年份", "签约年份", "合同年度", "签订年度", "签约年度", "年份"),
    "sign_date": ("签订日期", "签订时间", "签约日期", "签署日期", "签署时间", "合同日期", "合同时间"),
    "service_scope": ("服务或许可范围", "服务范围", "服务内容", "主要内容", "工作内容", "工程内容", "合同范围", "许可范围", "项目内容"),
    "person_name": ("人员姓名", "姓名", "人员名称"),
    "certificate": ("证书名称", "资格证书", "职称证书", "执业证书", "相关证书", "证书"),
    "certificate_level": ("资质或职称等级", "证书等级", "资质等级", "职称等级", "职称", "级别", "等级"),
    "certificate_no": ("证书编号", "证书号码", "证书号", "证件号"),
    "issuing_authority": ("发证机关", "发证机构", "发证单位", "颁发机构", "颁证机构"),
    "social_security": ("社保时段", "社保覆盖期", "缴费月份", "社保月份", "缴费时段", "社保证明", "社保"),
    "audit_year": ("审计年度", "审计年份", "会计年度"),
    "audit_firm": ("会计师事务所", "审计机构", "审计单位"),
    "valid_through": ("有效期至", "有效期", "到期日", "到期日期"),
    "missing_gaps": ("缺件或待核事项", "缺件", "缺项", "缺失资料", "待补", "待核事项"),
}
_TABLES = {
    "performance_contract": ("业绩汇总表", ("seq", "title", "owner", "sign_year", "sign_date", "amount", "service_scope"),
                             (6, 21, 16, 9, 11, 14, 23)),
    "personnel_social_security": ("人员汇总表", ("seq", "title", "person_name", "certificate", "certificate_level", "social_security"),
                                  (5, 24, 12, 26, 13, 20)),
    "qualification_certificate": ("资质和证照清单", ("seq", "title", "certificate_no", "certificate_level",
                                                      "issuing_authority", "valid_through"), (5, 26, 19, 12, 22, 16)),
    "financial_audit": ("审计报告清单", ("seq", "title", "audit_year", "audit_firm"), (6, 37, 13, 44)),
    "other": ("其他档案清单", ("seq", "title", "service_scope"), (6, 45, 49)),
}
_PENDING = "【待补】"
_BLOCKING_CELL_TAGS = frozenset(qn(f"w:{name}") for name in (
    "bookmarkStart", "bookmarkEnd", "drawing", "pict", "object", "tbl", "sdt", "hyperlink", "fldChar", "fldSimple",
    "footnoteReference", "endnoteReference", "commentRangeStart", "commentRangeEnd", "commentReference", "ins", "del",
))


@dataclass(frozen=True)
class ExportRow:
    seq: int
    title: str
    category: str
    facts: dict
    known_gaps: list[str]


def _native_tables(document):
    return [Table(element, document) for element in document.element.body.iter(qn("w:tbl"))]


def _text_row(row, column_count):
    cells = [""] * row.grid_cols_before + [cell.text.strip() for cell in row.cells]
    return (cells + [""] * column_count)[:column_count]


def _header_depth(table):
    count = 0
    for row in table.rows:
        props = row._tr.trPr
        repeat = props.find(qn("w:tblHeader")) if props is not None else None
        if repeat is None or repeat.get(qn("w:val")) in {"0", "false", "off"}:
            break
        count += 1
    if count:
        return count
    if len(table.rows) > 1 and len(table.columns) > 1:
        first, second = table.rows[0], table.rows[1]
        if len(first._tr.tc_lst) == 1 and len(second._tr.tc_lst) > 1:
            return 2
    return min(len(table.rows), 1)


def inspect_tables(document):
    result = []
    for index, table in enumerate(_native_tables(document)):
        columns = len(table.columns)
        rows = len(table.rows)
        if not columns or not rows:
            result.append({"table_index": index, "column_count": columns, "row_count": rows,
                           "headers": [""] * columns, "sample_rows": []})
            continue
        header_count = _header_depth(table)
        headings = [_text_row(row, columns) for row in table.rows[:header_count]]
        headers = [next((row[col] for row in reversed(headings) if row[col]), "") for col in range(columns)]
        samples = [_text_row(row, columns) for row in table.rows[header_count:header_count + 3]]
        result.append({"table_index": index, "column_count": columns, "row_count": rows,
                       "headers": headers, "sample_rows": samples})
    return result


_PENDING_HEADER_HINTS = (
    "联系电话", "电话", "手机", "传真", "邮箱", "电子邮箱", "联系地址", "通信地址",
    "联系人", "页码", "不可替换", "是否可替换", "备注",
)


def suggest_field(header: str) -> ArchiveField:
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", header).casefold())
    bare = re.sub(r"\([^)]*\)", "", normalized).strip("：:/、")
    if not bare:
        return "blank_pending"
    if any(hint in bare for hint in _PENDING_HEADER_HINTS):
        return "blank_pending"
    matches = ((len(alias), field) for field, aliases in _FIELD_ALIASES.items() for alias in aliases
               if bare == alias or len(alias) >= 3 and alias in bare)
    return max(matches, default=(0, "blank_pending"))[1]


def _value(record: ExportRow, field: ArchiveField, header: str) -> str:
    if field == "seq":
        return str(record.seq)
    if field == "title":
        return record.title
    if field == "missing_gaps":
        return "；".join(record.known_gaps) if record.known_gaps else "未登记缺件"
    value = record.facts.get(field)
    if value is None or value == "" or value == []:
        return _PENDING
    if field == "amount":
        amount = Decimal(str(value))
        if "万元" in header:
            return format(amount, "f")
        if "元" in header:
            sign, digits, exponent = amount.as_tuple()
            yuan = Decimal((sign, digits, exponent + 4))
            whole, _, fraction = format(yuan, "f").partition(".")
            return whole + "." + fraction.ljust(2, "0")
        return f"{amount:f} 万元"
    if isinstance(value, list):
        return "、".join(str(item) for item in value)
    return str(value)


def _paragraph(document, text, size, *, bold=False, centered=False, keep_next=False):
    paragraph = document.add_paragraph()
    fmt = paragraph.paragraph_format
    _indent(paragraph._p, 0, size)
    fmt.space_before = fmt.space_after = Pt(0)
    fmt.line_spacing = 1.5
    fmt.keep_with_next = keep_next
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER if centered else WD_ALIGN_PARAGRAPH.LEFT
    _font(paragraph.add_run(text), size=size, bold=bold, color="000000")
    return paragraph


def _default_document(title, records):
    groups = {}
    for record in records:
        category = {"business_license": "qualification_certificate"}.get(record.category, record.category)
        groups.setdefault(category if category in _TABLES else "other", []).append(record)
    document = Document()
    style = DocumentStyle()
    section = document.sections[0]
    _geometry(section, style)
    if any(len(_TABLES[category][1]) >= 7 for category in groups):
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width, section.page_height = section.page_height, section.page_width
    _paragraph(document, title, style.heading_pt[0], bold=True, centered=True, keep_next=True)
    for category, values in groups.items():
        heading, fields, widths = _TABLES[category]
        _paragraph(document, heading, style.heading_pt[1], bold=True, keep_next=True)
        table = document.add_table(rows=1, cols=len(fields))
        headers = ["项目名称" if field == "title" and category == "performance_contract" else FIELD_LABELS[field]
                   for field in fields]
        for cell, header in zip(table.rows[0].cells, headers):
            cell.text = header
        for record in values:
            for cell, field, header in zip(table.add_row().cells, fields, headers):
                cell.text = _value(record, field, header)
        _format_table(document, table, widths, style)
    return document


def _editable_row(row, columns):
    cells = row._tr.tc_lst
    return (row.grid_cols_before == row.grid_cols_after == 0 and len(cells) == columns
            and all(cell.grid_span == 1 and cell.vMerge is None for cell in cells)
            and not any(item.tag in _BLOCKING_CELL_TAGS for item in row._tr.iter()))


def _blank_data_row(row, mappings):
    return all(not cell.text.strip() or cell.text.strip() == _PENDING
               or field == "seq" and cell.text.strip().isdecimal()
               for cell, field in zip(row.cells, mappings))


def _fill_cell(cell, text):
    paragraphs = cell.paragraphs
    first_run = next(iter(paragraphs[0].runs), None)
    for paragraph in paragraphs:
        for run in paragraph.runs:
            run.text = ""
    if first_run is None:
        first_run = paragraphs[0].add_run()
    first_run.text = text


def _populate_template(document, table_index, mappings, records):
    tables = _native_tables(document)
    if table_index >= len(tables):
        raise ArchiveAssistantError(422, "archive_template_table_invalid", "指定参考表不存在，请重新选择。")
    table = tables[table_index]
    columns = len(table.columns)
    if not columns or not len(table.rows) or columns != len(mappings):
        raise ArchiveAssistantError(422, "archive_template_columns_invalid", "确认的映射必须覆盖参考表的每一列。")
    headers = inspect_tables(document)[table_index]["headers"]
    header_count = _header_depth(table)
    data_rows = list(table.rows[header_count:])
    editable = [row for row in data_rows if _editable_row(row, columns)]
    blanks = [row for row in editable if _blank_data_row(row, mappings)]
    sample = next(iter(reversed(blanks or editable)), None)
    if sample is None and _editable_row(table.rows[header_count - 1], columns):
        sample = table.rows[header_count - 1]
    anchor = blanks[-1] if blanks else data_rows[-1] if data_rows else table.rows[header_count - 1]
    for index, record in enumerate(records):
        if index < len(blanks):
            row = blanks[index]
        elif sample is not None:
            clone = deepcopy(sample._tr)
            if clone.trPr is not None and (repeat := clone.trPr.find(qn("w:tblHeader"))) is not None:
                clone.trPr.remove(repeat)
            anchor._tr.addnext(clone)
            row = anchor = _Row(clone, table)
        else:
            row = table.add_row()
        for cell, field, header in zip(row.cells, mappings, headers):
            _fill_cell(cell, _value(record, field, header))


def _append_image(document, caption, content):
    section = document.sections[-1]
    width = (section.page_width or Cm(21)) - sum(
        value if value is not None else Cm(2.5) for value in (section.left_margin, section.right_margin)
    )
    height = (section.page_height or Cm(29.7)) - sum(
        value if value is not None else Cm(2.5) for value in (section.top_margin, section.bottom_margin)
    )
    if width > 0:
        lines = ceil(len(caption) * Pt(10.5) / width)
        height -= Pt(16 * lines + 16)
    if width <= 0 or height <= 0:
        raise ArchiveAssistantError(422, "archive_template_page_invalid", "参考格式末节的可打印空间不足，请核对页面设置。")
    with Image.open(BytesIO(content)) as image:
        factor = min(width / image.width, height / image.height)
        picture_width, picture_height = round(factor * image.width), round(factor * image.height)
    label = _paragraph(document, caption, 10.5, centered=True, keep_next=True)
    label.paragraph_format.page_break_before = True
    paragraph = _paragraph(document, "", 10.5, centered=True)
    paragraph.paragraph_format.line_spacing = 1.0
    paragraph.runs[0].add_picture(BytesIO(content), width=picture_width, height=picture_height)


def render_docx(title, rows, *, template, table_index, mappings, pictures, include_gap_note, output_path=None):
    if template is None:
        document = _default_document(title, rows)
    else:
        document = template
        _populate_template(document, table_index, mappings, rows)
    for caption, content in pictures:
        _append_image(document, caption, content)
    if include_gap_note and any(row.known_gaps for row in rows):
        _paragraph(document, "缺件核对提醒", 15, bold=True, keep_next=True)
        for row in rows:
            if row.known_gaps:
                note = "；".join(row.known_gaps)
                _paragraph(document, f"{row.seq} {row.title}　{note}", 12)
    if output_path is not None:
        document.save(str(output_path))
        with ZipFile(output_path) as package:
            if "word/document.xml" not in package.namelist() or package.testzip() is not None:
                raise ArchiveAssistantError(500, "archive_export_invalid", "生成的 Word 压缩包未通过完整性校验。")
        return None
    output = BytesIO()
    document.save(output)
    with ZipFile(output) as package:
        if "word/document.xml" not in package.namelist() or package.testzip() is not None:
            raise ArchiveAssistantError(500, "archive_export_invalid", "生成的 Word 压缩包未通过完整性校验。")
    return output.getvalue()
