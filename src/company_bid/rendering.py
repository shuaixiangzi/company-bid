"""Editable documents assembled from a frozen package and explicit typography.

Reference-derived layout and OOXML compatibility decisions are documented in
our design records; no original signatures, prices or document package parts
are copied into a new bid.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections import Counter
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Inches, Pt, RGBColor
from PIL import Image

from .models import (AttachmentBlock, DocumentPackage, HeadingBlock, IssueBlock,
                     ListBlock, ParagraphBlock, TableBlock, file_sha256)
from .project_identity import clean_project_name
from .response_outline import cover_heading, display_response_heading, format_key, heading_or_pending, table_header_heading
from .slots import whole_cell_slot


class RenderingError(ValueError):
    """Input or assembly failed; no successful manifest is returned."""


def _typeface(r_pr, name, size=None):
    fonts = r_pr.get_or_add_rFonts()
    for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
        fonts.attrib.pop(qn(f"w:{attribute}"), None)
    for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn(f"w:{attribute}"), name)
    fonts.set(qn("w:hint"), "eastAsia")
    if size is not None:
        for tag in ("sz", "szCs"):
            element = r_pr.find(qn(f"w:{tag}"))
            if element is None:
                element = OxmlElement(f"w:{tag}")
                r_pr.append(element)
            element.set(qn("w:val"), str(round(size * 2)))


def _font(run, *, name="宋体", size=None, bold=None, color=None):
    run.font.name = name
    if size is not None:
        run.font.size = Pt(size)
    _typeface(run._element.get_or_add_rPr(), name, size)
    if bold is not None:
        run.bold = bold
    if color is not None:
        run.font.color.rgb = RGBColor.from_string(color)
    return run


def _indent(element, chars, size):
    properties = element.get_or_add_pPr()
    indent = properties.find(qn("w:ind"))
    if indent is None:
        indent = OxmlElement("w:ind")
        properties.append(indent)
    for tag in ("firstLine", "firstLineChars", "hanging", "hangingChars", "left", "leftChars", "right", "rightChars"):
        indent.attrib.pop(qn(f"w:{tag}"), None)
    indent.set(qn("w:firstLineChars"), str(round(chars * 100)))
    indent.set(qn("w:firstLine"), str(round(chars * size * 20)))
    indent.set(qn("w:left"), "0")
    indent.set(qn("w:right"), "0")


def _field(paragraph, instruction, placeholder="", *, font="宋体", size=12):
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    begin.set(qn("w:dirty"), "true")
    code = OxmlElement("w:instrText")
    code.set(qn("xml:space"), "preserve")
    code.text = f" {instruction} "
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    for element in (begin, code, separate):
        _font(paragraph.add_run(), name=font, size=size)._r.append(element)
    if placeholder:
        _font(paragraph.add_run(placeholder), name=font, size=size)
    _font(paragraph.add_run(), name=font, size=size)._r.append(end)


def _geometry(section, style):
    if style.page_size == "A4":
        section.page_width, section.page_height = Cm(21), Cm(29.7)
    else:
        section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = Cm(style.margin_cm)
    section.top_margin = section.bottom_margin = Cm(style.margin_cm)
    section.header_distance = Cm(style.header_cm)
    section.footer_distance = Cm(style.footer_cm)


def _page_furniture(section, style, *, numbered, start=None):
    section.different_first_page_header_footer = False
    section.header.is_linked_to_previous = False
    section.footer.is_linked_to_previous = False
    for part in (section.header, section.footer):
        for paragraph in part.paragraphs:
            paragraph.clear()
            _indent(paragraph._p, 0, style.body_pt)
    numbering = section._sectPr.find(qn("w:pgNumType"))
    if not numbered and numbering is not None:
        section._sectPr.remove(numbering)
    if numbered:
        footer = section.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _font(footer.add_run("第 "), name=style.font_family, size=10.5)
        _field(footer, "PAGE", font=style.font_family, size=10.5)
        _font(footer.add_run(" 页"), name=style.font_family, size=10.5)
        if numbering is None:
            numbering = OxmlElement("w:pgNumType")
            section._sectPr.insert_element_before(numbering, "w:cols", "w:docGrid")
        if start is None:
            numbering.attrib.pop(qn("w:start"), None)
        else:
            numbering.set(qn("w:start"), str(start))
        numbering.set(qn("w:fmt"), "decimal")


def _base_document(package, title):
    document = Document()
    style = package.style
    document.core_properties.title = title
    document.core_properties.subject = package.project.name
    document.core_properties.author = "公司内部标书制作系统"
    document.core_properties.comments = ""
    _geometry(document.sections[0], style)
    defaults = document.styles.element.find(qn("w:docDefaults"))
    if defaults is None:
        defaults = OxmlElement("w:docDefaults")
        document.styles.element.insert(0, defaults)
    r_default = defaults.find(qn("w:rPrDefault"))
    if r_default is None:
        r_default = OxmlElement("w:rPrDefault")
        defaults.append(r_default)
    r_pr = r_default.find(qn("w:rPr"))
    if r_pr is None:
        r_pr = OxmlElement("w:rPr")
        r_default.append(r_pr)
    _typeface(r_pr, style.font_family, style.body_pt)
    for name in ("Normal", "Title", "Subtitle", "Heading 1", "Heading 2", "Heading 3"):
        paragraph_style = document.styles[name]
        paragraph_style.font.name = style.font_family
        paragraph_style.font.color.rgb = RGBColor(0, 0, 0)
        size = style.body_pt
        if name.startswith("Heading"):
            size = style.heading_pt[int(name[-1]) - 1]
        elif name == "Title":
            size = style.cover_title_pt
        paragraph_style.font.size = Pt(size)
        _typeface(paragraph_style._element.get_or_add_rPr(), style.font_family, size)
        formatting = paragraph_style.paragraph_format
        formatting.space_before = formatting.space_after = Pt(0)
        formatting.line_spacing = style.body_line_spacing
        formatting.widow_control = True
        formatting.keep_with_next = name != "Normal"
        formatting.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY if name == "Normal" else WD_ALIGN_PARAGRAPH.LEFT
        _indent(paragraph_style._element, style.body_first_line_chars if name == "Normal" else 0, size)
        if name.startswith("Heading"):
            paragraph_style.font.bold = True
            if name == "Heading 1":
                formatting.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for border in list(paragraph_style._element.xpath("./w:pPr/w:pBdr")):
            border.getparent().remove(border)
    content_width = document.sections[0].page_width.cm - 2 * style.margin_cm
    for level in (1, 2, 3):
        name = f"TOC {level}"
        if name not in document.styles:
            document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
        toc_style = document.styles[name]
        toc_style.font.name = style.font_family
        toc_style.font.size = Pt(style.body_pt)
        toc_style.font.color.rgb = RGBColor(0, 0, 0)
        _typeface(toc_style._element.get_or_add_rPr(), style.font_family, style.body_pt)
        formatting = toc_style.paragraph_format
        formatting.line_spacing = style.body_line_spacing
        formatting.space_before = formatting.space_after = Pt(0)
        _indent(toc_style._element, 0, style.body_pt)
        formatting.left_indent = Cm((level - 1) * 0.74)
        formatting.tab_stops.add_tab_stop(Cm(content_width), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
    update = OxmlElement("w:updateFields")
    update.set(qn("w:val"), "true")
    document.settings.element.append(update)
    # Keep explicit soft-break lines readable inside justified editable prose.
    # This changes layout only; candidate text and paragraph order stay intact.
    compat = document.settings.element.find(qn("w:compat"))
    if compat is None:
        compat = OxmlElement("w:compat")
        document.settings.element.append(compat)
    no_expand = compat.find(qn("w:doNotExpandShiftReturn"))
    if no_expand is None:
        no_expand = OxmlElement("w:doNotExpandShiftReturn")
        compat.insert(0, no_expand)
    no_expand.set(qn("w:val"), "true")
    return document


def _plain(document, text, style, *, size=None, bold=False, align=WD_ALIGN_PARAGRAPH.LEFT, keep_next=False):
    paragraph = document.add_paragraph()
    _indent(paragraph._p, 0, style.body_pt)
    paragraph.alignment = align
    paragraph.paragraph_format.keep_with_next = keep_next
    _font(paragraph.add_run(text), name=style.font_family, size=size or style.body_pt, bold=bold)
    return paragraph


def _cover(document, package):
    style = package.style
    _page_furniture(document.sections[0], style, numbered=False)
    title = document.add_paragraph("投 标 文 件", "Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.paragraph_format.space_before = Pt(60)
    title.paragraph_format.space_after = Pt(84)
    title.paragraph_format.keep_with_next = False
    _font(title.runs[0], name=style.font_family, size=style.cover_title_pt, bold=True)
    project = _plain(document, f"项目名称：{package.project.name}", style, size=16, align=WD_ALIGN_PARAGRAPH.CENTER)
    project.paragraph_format.space_after = Pt(56)
    from .bidder_form_slots import frozen_tender_form_values

    sources = {item.source_id: item.model_dump() for item in package.sources}
    identity = frozen_tender_form_values((fact.model_dump() for fact in package.facts), sources)
    if number := identity.get("project_number"):
        project.paragraph_format.space_after = Pt(12)
        _plain(document, f"项目编号：{number}", style, size=14,
               align=WD_ALIGN_PARAGRAPH.CENTER).paragraph_format.space_after = Pt(44)
    _plain(document, f"投标人：{package.company.name}", style, size=14, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
    sign = _plain(document, "签字盖章按招标文件要求线下办理", style, size=14, align=WD_ALIGN_PARAGRAPH.CENTER)
    sign.paragraph_format.space_before = Pt(28)
    _plain(document, "日期：　　年　　月　　日", style, size=14,
           align=WD_ALIGN_PARAGRAPH.CENTER).paragraph_format.space_before = Pt(16)
    if package.issues:
        paragraph = _plain(document, "本文件含待补事项 详见配套待补清单", style, align=WD_ALIGN_PARAGRAPH.CENTER)
        paragraph.paragraph_format.space_before = Pt(24)
    if package.synthetic:
        paragraph = _plain(document, "合成测试样本 仅用于系统验证 不可用于投标", style, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
        _font(paragraph.runs[0], name=style.font_family, color="A80000")


def _issue_text(paragraph, issue, style, *, compact=False):
    marker = f"【待补 {issue.issue_id}】" if compact else issue.marker
    _font(paragraph.add_run(marker), name=style.font_family, size=style.body_pt, bold=True, color="A80000")


def _prescribed_cover(document, package, section):
    from .source_format_rendering import source_form_fills

    if section.native_format is not None:
        from .source_format_rendering import render_native_section
        render_native_section(document, package, section, cover=True)
        return
    style = package.style
    _page_furniture(document.sections[0], style, numbered=False)
    fills = source_form_fills(package, section, cover=True)
    split_title = any(isinstance(block, ParagraphBlock) and
                      re.fullmatch(r"(?:投标|响应)文件", re.sub(r"\s+", "", block.text))
                      for block in section.blocks)
    title = document.add_paragraph(style="Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.paragraph_format.space_before = Pt(60)
    title.paragraph_format.space_after = Pt(46 if split_title else 84)
    title.paragraph_format.keep_with_next = False
    if fills.get(-1):
        _cover_line_runs(title, section.title, fills[-1], style, 16, bold=True)
    else:
        _font(title.add_run(section.title), name=style.font_family,
              size=16 if split_title else style.cover_title_pt, bold=True)
    for index, block in enumerate(section.blocks):
        if isinstance(block, ParagraphBlock):
            main_title = split_title and re.fullmatch(r"(?:投标|响应)文件", re.sub(r"\s+", "", block.text))
            if main_title:
                paragraph = _plain(document, block.text, style, size=26, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
            else:
                meta_size = (16 if "项目名称" in block.text else 14) if split_title else style.cover_meta_pt
                paragraph = _plain(document, "", style, size=meta_size, align=WD_ALIGN_PARAGRAPH.CENTER)
                _cover_line_runs(paragraph, block.text, fills.get(index, ()), style, meta_size)
            paragraph.paragraph_format.space_after = Pt(56 if main_title else 18)
        elif isinstance(block, TableBlock):
            _render_table(document, block.table, {item.issue_id: item for item in package.issues},
                          style, show_title=False, display_fills=fills.get(index), source_grid=True)
    issues = {issue.issue_id: issue for issue in package.issues}
    issue_ids = list(dict.fromkeys(ref for block in section.blocks
                                  for ref in [*block.issue_refs, *([block.issue_id] if isinstance(block, IssueBlock) else [])]))
    if issue_ids:
        paragraph = _plain(document, "", style, align=WD_ALIGN_PARAGRAPH.CENTER)
        paragraph.paragraph_format.space_before = Pt(12)
        for index, issue_id in enumerate(issue_ids):
            if index:
                paragraph.add_run(" ")
            _issue_text(paragraph, issues[issue_id], style, compact=True)
        _plain(document, "详见待补清单同编号。", style, align=WD_ALIGN_PARAGRAPH.CENTER)
    if package.synthetic:
        paragraph = _plain(document, "合成测试样本 仅用于系统验证 不可用于投标", style,
                           bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
        _font(paragraph.runs[0], name=style.font_family, color="A80000")


def _cover_line_runs(paragraph, text, fills, style, size, *, bold=False):
    from .source_format_rendering import _underlined_run

    cursor = 0
    for start, end, value in fills:
        _font(paragraph.add_run(text[cursor:start]), name=style.font_family, size=size, bold=bold)
        _underlined_run(paragraph, value.rstrip(), 0, style.font_family, size, bold)
        if value.endswith(" "):
            _font(paragraph.add_run(" "), name=style.font_family, size=size, bold=bold)
        cursor = end
    _font(paragraph.add_run(text[cursor:]), name=style.font_family, size=size, bold=bold)


def _readable_source_widths(widths, table, merges, offset):
    # A wide merged cell already has more than one column of writing space.
    spanning = {(m.row + offset, m.column) for m in merges if m.col_span > 1}
    lengths = [max((len(row.cells[c].text) for r, row in enumerate(table.rows) if (r, c) not in spanning),
                   default=0) for c in range(len(widths))]
    targets = [index for index, width in enumerate(widths) if width < 1200 and lengths[index] > 80]
    donors = {i: width - 1200 for i, width in enumerate(widths) if width > 1200 and lengths[i] <= 80}
    for index in targets:
        needed = 1600 - widths[index]
        available = sum(donors.values())
        if available < needed:
            break
        remaining = needed
        for donor, capacity in donors.items():
            taken = min(capacity, round(remaining * capacity / available)) if available else 0
            widths[donor] -= taken
            donors[donor] -= taken
            remaining -= taken
            available -= capacity
        widths[index] += needed - remaining
    return widths


def _format_table(document, table, weights, style, header_rows=1, native_layout=None, *, source_grid=None):
    page = document.sections[-1]
    width_twips = round((page.page_width - page.left_margin - page.right_margin) / 635)
    total = sum(weights)
    if native_layout is not None:
        width_twips = round(sum(native_layout.column_widths_pt) * 20)
        widths = [round(width * 20) for width in native_layout.column_widths_pt]
    else:
        widths = [round(width_twips * weight / total) for weight in weights]
    widths[-1] += width_twips - sum(widths)
    if source_grid is not None:
        widths = _readable_source_widths(widths, table, source_grid.merges, int(source_grid.header_from_columns))
    table.autofit = False
    table_pr = table._tbl.tblPr
    table_width = table_pr.find(qn("w:tblW"))
    if table_width is None:
        table_width = OxmlElement("w:tblW")
        table_pr.append(table_width)
    table_width.set(qn("w:type"), "dxa")
    table_width.set(qn("w:w"), str(width_twips))
    for column, width in zip(table.columns, widths):
        column.width = Pt(width / 20)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        element = OxmlElement(f"w:{edge}")
        for attr, value in (("val", "single"), ("sz", "4"), ("color", style.table_border_color)):
            element.set(qn(f"w:{attr}"), value)
        borders.append(element)
    table_pr.append(borders)
    margins = OxmlElement("w:tblCellMar")
    for edge in ("top", "left", "bottom", "right"):
        margin = OxmlElement(f"w:{edge}")
        margin.set(qn("w:w"), "0" if native_layout is not None else "90")
        margin.set(qn("w:type"), "dxa")
        margins.append(margin)
    table_pr.append(margins)
    if native_layout is not None:
        indent = OxmlElement("w:tblInd")
        indent.set(qn("w:type"), "dxa")
        indent.set(qn("w:w"), str(round(native_layout.bbox[0] * 20)))
        table_pr.append(indent)
    for row_index, row in enumerate(table.rows):
        if all(len(cell.text) <= 180 and cell.text.count("\n") <= 5 for cell in row.cells):
            row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        if row_index < header_rows:
            repeat = OxmlElement("w:tblHeader")
            repeat.set(qn("w:val"), "true")
            row._tr.get_or_add_trPr().append(repeat)
        for column_index, cell in enumerate(row.cells):
            cell.width = Pt(widths[column_index] / 20)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            shade = OxmlElement("w:shd")
            shade.set(qn("w:fill"), "FFFFFF")
            cell._tc.get_or_add_tcPr().append(shade)
            for paragraph in cell.paragraphs:
                _indent(paragraph._p, 0, style.table_pt)
                paragraph.paragraph_format.space_after = paragraph.paragraph_format.space_before = Pt(0)
                paragraph.paragraph_format.line_spacing = style.body_line_spacing
                paragraph.paragraph_format.keep_with_next = row_index < header_rows
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER if row_index < header_rows else WD_ALIGN_PARAGRAPH.LEFT
                for run in paragraph.runs:
                    _font(run, name=style.font_family, size=style.table_pt, bold=True if row_index < header_rows else None)


def _render_table(document, spec, issues, style, *, show_title=True, native_layout=None, source_grid=False,
                  display_fills=None):
    from .source_format_rendering import filled_form_line

    display_fills = display_fills or {}
    if show_title:
        _plain(document, spec.title, style, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
    offset = int(spec.header_from_columns)
    table = document.add_table(rows=offset, cols=len(spec.columns))
    if spec.header_from_columns:
        for cell, label in zip(table.rows[0].cells, spec.columns):
            cell.text = label
    for r, values in enumerate(spec.rows):
        row = table.add_row()
        for c, (cell, value) in enumerate(zip(row.cells, values)):
            text = filled_form_line(value.text, display_fills.get((r, c), ()))
            for issue_id in value.issue_refs:
                text = re.sub(r"【待补\s+" + re.escape(issue_id) + r"(?:\s*[:：][^】]*)?】", "", text)
            cell.text = text.strip()
            if native_layout is None:
                for issue_id in value.issue_refs:
                    _issue_text(cell.paragraphs[0], issues[issue_id], style, compact=True)
    weights = spec.column_widths or ([1, 2.4] if len(spec.columns) == 2 else [1] * len(spec.columns))
    if spec.proposal_note is not None and not spec.column_widths:
        weights = [max(5, min(22, max(len(label), sorted(len(row[index].text) for row in spec.rows)[len(spec.rows) // 2])))
                   for index, label in enumerate(spec.columns)]
    _format_table(document, table, weights, style, spec.repeat_header_rows, native_layout,
                  source_grid=spec if source_grid or native_layout is not None else None)
    for merge in spec.merges:
        anchor = table.cell(merge.row + offset, merge.column)
        paragraph_count = len(anchor.paragraphs)
        merged = anchor.merge(table.cell(merge.row + merge.row_span - 1 + offset, merge.column + merge.col_span - 1))
        # python-docx appends the covered empty cells' paragraphs. They are
        # geometry, not source content, and otherwise inflate the form's row.
        for paragraph in merged.paragraphs[paragraph_count:]:
            if not paragraph.text:
                paragraph._p.getparent().remove(paragraph._p)
    paste_rows = set()
    for index, row in enumerate(table.rows):
        for cell in row.cells:
            if re.search(r"粘贴处|复印件粘贴|身份证复印件|证明粘贴", cell.text):
                paste_rows.add(index)
            if len(cell.text) > 180 or cell.text.count("\n") > 5:
                props = row._tr.trPr
                if props is not None and (keep := props.find(qn("w:cantSplit"))) is not None:
                    props.remove(keep)
            if index < spec.repeat_header_rows:
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.keep_with_next = True
    if native_layout is not None:
        from .source_format_rendering import native_font, _form_fill_spans, _underlined_run
        for row, height in zip(table.rows, native_layout.row_heights_pt):
            if row._tr.xpath("./w:trPr/w:cantSplit"):
                row.height, row.height_rule = Pt(height), WD_ROW_HEIGHT_RULE.AT_LEAST
        for cell_spec in native_layout.cells:
            cell = table.cell(cell_spec.row, cell_spec.column)
            cell.vertical_alignment = {"top": WD_CELL_VERTICAL_ALIGNMENT.TOP,
                "center": WD_CELL_VERTICAL_ALIGNMENT.CENTER, "bottom": WD_CELL_VERTICAL_ALIGNMENT.BOTTOM}[cell_spec.vertical_alignment]
            value = spec.rows[cell_spec.row][cell_spec.column]
            if cell_spec.underlines:
                paragraph = cell.paragraphs[0]
                paragraph.clear()
                cursor = 0
                text = value.text
                spans = [(rule.start, rule.end, rule.width_pt) for rule in cell_spec.underlines]
                for fill in reversed(display_fills.get((cell_spec.row, cell_spec.column), ())):
                    text, spans = _form_fill_spans(text, spans, fill)
                for start, end, width in sorted(spans):
                    _font(paragraph.add_run(text[cursor:start]), name=native_font(cell_spec.font_family),
                          size=cell_spec.font_size_pt, bold=cell_spec.bold)
                    _underlined_run(paragraph, text[start:end], width,
                                    native_font(cell_spec.font_family), cell_spec.font_size_pt, cell_spec.bold)
                    cursor = end
                _font(paragraph.add_run(text[cursor:]), name=native_font(cell_spec.font_family),
                      size=cell_spec.font_size_pt, bold=cell_spec.bold)
            for index, paragraph in enumerate(cell.paragraphs):
                paragraph.alignment = {"left": WD_ALIGN_PARAGRAPH.LEFT, "center": WD_ALIGN_PARAGRAPH.CENTER,
                    "right": WD_ALIGN_PARAGRAPH.RIGHT}[cell_spec.alignment]
                _indent(paragraph._p, 0, cell_spec.font_size_pt)
                pf = paragraph.paragraph_format
                pf.line_spacing = Pt(cell_spec.font_size_pt * 1.15)
                pf.space_before = Pt(cell_spec.top_inset_pt if index == 0 else 0.)
                pf.space_after = Pt(cell_spec.bottom_inset_pt if index == len(cell.paragraphs)-1 else 0.)
                pf.left_indent, pf.right_indent = Pt(cell_spec.left_inset_pt), Pt(cell_spec.right_inset_pt)
                snap = OxmlElement("w:snapToGrid")
                snap.set(qn("w:val"), "0")
                paragraph._p.get_or_add_pPr().append(snap)
                for run in paragraph.runs:
                    _font(run, name=native_font(cell_spec.font_family), size=cell_spec.font_size_pt, bold=cell_spec.bold)
            for identity in value.issue_refs:
                run = cell.paragraphs[0].add_run((" " if cell.paragraphs[0].text else "") + identity)
                _font(run, name=native_font(cell_spec.font_family), size=9, color="A80000")
    else:
        spacer = _plain(document, "", style)
        spacer.paragraph_format.space_after = Pt(3)
        spacer.paragraph_format.line_spacing = 0.3
    for index in paste_rows:
        row = table.rows[index]
        row.height = max(row.height or 0, Pt(220))
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    return table


def _clean_body_pagination(document):
    """Remove table spacers that can overflow immediately before forced paging."""
    body = document.element.body
    for paragraph in list(body):
        if paragraph.tag != qn("w:p"):
            continue
        previous, following = paragraph.getprevious(), paragraph.getnext()
        if following is None:
            continue
        section_end = following.tag == qn("w:sectPr") or bool(following.xpath("./w:pPr/w:sectPr"))
        page_break = following.xpath("./w:pPr/w:pageBreakBefore[not(@w:val='0' or @w:val='false' or @w:val='off')]")
        if (previous is not None and previous.tag == qn("w:tbl") and (section_end or page_break)
                and not paragraph.xpath("./w:pPr/w:sectPr | .//w:drawing | .//w:pict | .//w:object | .//w:fldChar | "
                                       ".//w:instrText | .//w:fldSimple | .//w:bookmarkStart | .//w:bookmarkEnd | .//w:br")
                and not "".join(paragraph.xpath(".//w:t/text()")).strip()):
            body.remove(paragraph)
        elif page_break and re.fullmatch(r"\s*【待补 M-\d+(?:[：:][^】]{0,40})?】\s*",
                                         "".join(paragraph.xpath(".//w:t/text()"))):
            paragraph.get_or_add_pPr().get_or_add_pageBreakBefore().val = True
            paragraph.pPr.get_or_add_keepNext().val = True
            page_break[0].getparent().remove(page_break[0])


def _validate_files(package):
    for source in package.sources:
        if not source.path.is_file():
            raise RenderingError(f"source file missing: {source.source_id}")
        if file_sha256(source.path) != source.sha256:
            raise RenderingError(f"source hash mismatch: {source.source_id}")
    for attachment in package.attachments:
        if attachment.path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            raise RenderingError(f"unsupported attachment format: {attachment.attachment_id}; M1 accepts PNG/JPEG only")
        if not attachment.path.is_file() or file_sha256(attachment.path) != attachment.sha256:
            raise RenderingError(f"attachment missing or hash mismatch: {attachment.attachment_id}")
        try:
            with Image.open(attachment.path) as image:
                image_format = image.format
                image.verify()
            expected = "PNG" if attachment.path.suffix.lower() == ".png" else "JPEG"
            if image_format != expected:
                raise RenderingError(f"attachment extension/content mismatch: {attachment.attachment_id}")
        except RenderingError:
            raise
        except Exception as exc:
            raise RenderingError(f"attachment unreadable: {attachment.attachment_id}") from exc


_PRINTED_PAGE_NUMBER = re.compile(r"\s*(?:第\s*)?\d{1,3}(?:\s*页)?\s*")


def response_heading_style(title, level, *parents):
    from .response_outline import REVIEW_ONLY_HEADINGS

    key = format_key(title)
    if (table_header_heading(title) or key in REVIEW_ONLY_HEADINGS or "原文与待核事项" in key or
            any(format_key(parent) in REVIEW_ONLY_HEADINGS for parent in parents) or key == "补充响应内容"):
        return None
    return f"Heading {level}"


def trailing_source_page_numbers(section, sources):
    if section.document_role != "response":
        return set()
    body = [(i, block) for i, block in enumerate(section.blocks)
            if not isinstance(block, (IssueBlock, AttachmentBlock))]
    ignored = set()
    for i, block in reversed(body[1:]):
        if (not isinstance(block, ParagraphBlock) or block.content_role != "neutral" or
                not _PRINTED_PAGE_NUMBER.fullmatch(block.text) or not block.source_refs or
                any(sources[ref].kind != "tender" for ref in block.source_refs)):
            break
        ignored.add(i)
    return ignored


_PERFORMANCE_CARD = re.compile(r"(?:(?:近年|近[一二三四五\d]+年)?(?:已)?完成的?)?类似(?:项目|工程)(?:情况|业绩)表")
_PERFORMANCE_CARD_FIELDS = {
    "项目名称": "project", "工程名称": "project", "标的名称": "project",
    "发包人名称": "owner", "发包人": "owner", "建设单位": "owner", "业主名称": "owner",
    "合同价格": "price", "合同金额": "price", "合同额": "price",
    "开工日期": "start", "开工时间": "start", "竣工日期": "finish", "竣工时间": "finish",
    "完工日期": "finish", "项目所在地": "location", "项目概况": "scope",
    "合同签订日期": "signed", "合同工期": "duration", "工程质量": "quality",
}
_CARD_PENDING = "【待经办核对】"


def _performance_card_field(text):
    label = re.sub(r"\s+", "", text).rstrip("：:")
    return _PERFORMANCE_CARD_FIELDS.get(re.sub(r"[（(](?:人民币)?(?:万元|元)[）)]$", "", label))


def _attachment_group(attachment):
    return ("bundle", attachment.bundle_id) if attachment.bundle_id else ("single", attachment.attachment_id)


_PERFORMANCE_SECTION = re.compile(r"业绩|类似(?:项目|工程)")
_AUDIT_YEAR = re.compile(r"(?:19|20)\d{2}")
_AUDIT_PAGES = (
    (r"审计报告[\s_-]*(?:首页|封面)|报告封面|^封面$|\baudit_(?:cover|first_page)\b", "审计报告封面"),
    (r"审计意见(?:签署|签字|签章)|报告(?:签署|签字|签章)|注册会计师(?:签字|签章)|\baudit_signature\b", "审计意见签署页"),
    (r"审计意见|审计报告(?:正文|内页)|^审计报告$|\baudit_(?:opinion|body)\b", "审计意见／正文"),
    (r"资产负债表|\bbalance_sheet\b", "资产负债表"),
    (r"利润表|损益表|\bincome_statement\b", "利润表"),
    (r"现金流量表|\bcash_flow(?:_statement)?\b", "现金流量表"),
    (r"报表附注|财务附注|^附注$|\bfinancial_notes\b", "报表附注"),
)
_AUDIT_ORDER = {"审计报告封面": 0, "审计意见／正文": 1, "审计意见签署页": 2, "资产负债表": 3,
                "利润表": 4, "现金流量表": 5, "报表附注": 6}


def _audit_page(attachment, sources):
    originals = [sources[ref] for ref in attachment.source_refs]
    if not (any(source.library_category == "financial_audit" for source in originals) or
            re.search(r"财务审计|审计报告|财务报表", attachment.title)):
        return None
    labels = [part.strip() for source in originals for part in re.findall(
              r"(?:页面/文件角色|page_role)[：:]\s*([^|；;]+)", source.library_summary or "")]
    labels.extend(source.title for source in originals)
    labels.extend(re.findall(r"页[：:]([^）)]+)", attachment.description.split("。")[0]))
    years = set(_AUDIT_YEAR.findall(" ".join([attachment.title, *labels])))
    if not years:
        years = {year for source in originals for year in re.findall(
            r"审计年度[：:]\s*((?:19|20)\d{2})", source.library_summary or "")}
    year = int(next(iter(years))) if len(years) == 1 else 0
    for label in labels:
        if title := next((title for pattern, title in _AUDIT_PAGES if re.search(pattern, label, re.I)), None):
            return year, _AUDIT_ORDER[title], title
    return year, len(_AUDIT_ORDER), "审计资料原件页"


def _ordered_audit_attachments(blocks, attachments, sources):
    details = {}
    for index, block in enumerate(blocks):
        if isinstance(block, AttachmentBlock) and (page := _audit_page(attachments[block.attachment_id], sources)):
            details[index] = page
    if not details:
        return blocks
    groups = {}
    for index in details:
        groups.setdefault(_attachment_group(attachments[blocks[index].attachment_id]), []).append(index)
    by_group = sorted(groups.values(), key=lambda indexes: (-max(details[i][0] for i in indexes), indexes[0]))
    ordered = [blocks[index] for group in by_group for index in sorted(group, key=lambda i: (details[i][1], i))]
    result = list(blocks)
    for index, block in zip(details, ordered, strict=True):
        result[index] = block
    return result


def _performance_attachment(attachment, sources):
    categories = {sources[ref].library_category for ref in attachment.source_refs if sources[ref].library_category}
    return not attachment.synthetic and all(
        sources[ref].kind in {"company_material", "attachment"} and
        sources[ref].provenance in {"original", "user_authorized_fact", "derived_from_bid"} for ref in attachment.source_refs
    ) and (categories == {"performance_contract"} or not categories and bool(
        re.search(r"类似(?:项目|工程)|工程合同|项目合同|业绩|竣工验收|交工验收|中标通知书", attachment.title)))


def _performance_card_layouts(package, sections, sources):
    from .response_outline import format_key

    attachments = {item.attachment_id: item for item in package.attachments}
    source_owners = {}
    for attachment in attachments.values():
        for ref in attachment.source_refs:
            source_owners.setdefault(ref, set()).add(_attachment_group(attachment))
    layouts = {}
    for section in sections:
        group_refs = {}
        for block in section.blocks:
            if not isinstance(block, AttachmentBlock):
                continue
            attachment = attachments[block.attachment_id]
            if _performance_attachment(attachment, sources):
                group_refs.setdefault(_attachment_group(attachment), set()).update(attachment.source_refs)
        if not group_refs:
            continue
        templates = []
        for block in section.blocks:
            if not isinstance(block, TableBlock):
                continue
            table = block.table
            if (table.header_from_columns or not _PERFORMANCE_CARD.fullmatch(format_key(table.title)) or
                    not any(sources[ref].kind == "tender" for ref in table.source_refs)):
                continue
            spans = {(m.row, m.column): m.col_span for m in table.merges}
            covered = {(r, c) for m in table.merges for r in range(m.row, m.row + m.row_span)
                       for c in range(m.column, m.column + m.col_span) if (r, c) != (m.row, m.column)}
            fields = {}
            disqualified = False
            for r, row in enumerate(table.rows):
                for c, cell in enumerate(row):
                    field = _performance_card_field(cell.text)
                    target = c + spans.get((r, c), 1)
                    if not field or target >= len(row) or (r, target) in covered:
                        continue
                    value = row[target]
                    if value.fact_refs or not whole_cell_slot(_PAGE_PENDING.sub("", value.text)):
                        disqualified = True
                    else:
                        fields[r, target] = field
            if not disqualified and "project" in fields.values() and len(set(fields.values())) >= 3:
                templates.append((table, fields))
        registered_groups = any(sources[ref].library_category == "performance_contract" or
                                sources[ref].provenance == "derived_from_bid"
                                for refs in group_refs.values() for ref in refs)
        summary_present = any(isinstance(block, TableBlock) and _PERFORMANCE_SECTION.search(block.table.title)
                              and _performance_summary_columns(block.table) for block in section.blocks)
        if not templates and registered_groups and (_PERFORMANCE_SECTION.search(section.title) or summary_present):
            from .models import TableSpec

            labels = ["项目名称", "发包人", "合同金额", "开工日期", "竣工日期", "工程质量", "附件索引"]
            template = TableSpec(table_id=f"{section.section_id}-performance-card", section_id=section.section_id,
                title="逐项目业绩核对卡", columns=["核对字段", "资料内容"], header_from_columns=False,
                repeat_header_rows=0, rows=[[{"text": label}, {"text": ""}] for label in labels],
                requirement_refs=section.requirement_refs,
                source_refs=list(dict.fromkeys(ref for refs in group_refs.values() for ref in sorted(refs))))
            templates.append((template, {(r, 1): _performance_card_field(label) or "attachment" for r, label in enumerate(labels)}))
        if len(templates) == 1:
            scoped = {group: {ref for ref in refs if source_owners[ref] == {group} and
                              sources[ref].provenance != "derived_from_bid"} for group, refs in group_refs.items()}
            layouts[section.section_id] = (*templates[0], scoped)
    return layouts


def _performance_proof_refs(attachment, package):
    group = _attachment_group(attachment)
    owned, unrelated = set(), set()
    for page in package.attachments:
        destination = owned if _attachment_group(page) == group else unrelated
        destination.update(page.source_refs)
    return owned, unrelated


def _performance_proof_label(attachment, package, number):
    refs, _ = _performance_proof_refs(attachment, package)
    derived = any(source.provenance == "derived_from_bid" and source.source_id in refs for source in package.sources)
    title = attachment.title + ("【原件待经办核对】" if derived else "")
    return title, f"详见后附第 {number} 组业绩证明（共 {attachment.page_count} 页）"


def _performance_values(package, proof_sources):
    values = {}
    for fact in package.facts:
        if (field := _performance_card_field(fact.label)) and set(fact.source_refs) <= proof_sources:
            if not re.search(r"待补|待核|[\r\n\t]", fact.value) and not whole_cell_slot(fact.value):
                values.setdefault(field, set()).add(fact.value)
    return {label: next(iter(candidates)) for label, candidates in values.items() if len(candidates) == 1}


def _filled_performance_card(layout, group, attachment, package, *, index_number=None):
    table, fields, proof_sources = layout
    values = _performance_values(package, proof_sources[group])
    rows = [row[:] for row in table.rows]
    number = list(proof_sources).index(group) + 1
    title, index = _performance_proof_label(attachment, package, index_number or number)
    for (r, c), field in fields.items():
        value = values.get(field, _CARD_PENDING)
        if field == "project":
            value = title
            if "原件待经办核对" not in title and field not in values and "attachment" not in fields.values():
                value += " " + _CARD_PENDING
        elif field == "attachment":
            value = index
        refs = rows[r][c].issue_refs if number == 1 else []
        rows[r][c] = rows[r][c].model_copy(update={"text": value, "issue_refs": refs})
    return table.model_copy(update={"rows": rows})


def _performance_summary_columns(spec):
    if len(spec.columns) < 3 or not re.search(r"统计表|一览表|汇总表|清单", spec.title):
        return None
    header_rows = int(spec.header_from_columns) or max(1, spec.repeat_header_rows)
    headers = [spec.columns] if spec.header_from_columns else [[cell.text for cell in row] for row in spec.rows[:header_rows]]
    sequence, project, proof, fields = None, None, None, {}
    for header in headers:
        for col, name in enumerate(header):
            label = re.sub(r"\s+", "", name).rstrip("：:")
            if label == "序号":
                sequence = col
            elif _performance_card_field(label) == "project":
                project = col
            elif re.search(r"附件|证明|索引|页码|备注", label):
                proof = col
            elif field := _performance_card_field(label):
                fields[col] = field
    if sequence is None or project is None:
        return None
    return header_rows - int(spec.header_from_columns), sequence, project, proof, fields


def _populate_performance_summary_table(spec, groups, package):
    from .models import TableCell

    layout = _performance_summary_columns(spec)
    if not layout or not groups:
        return spec
    if not _PERFORMANCE_SECTION.search(spec.title):
        return spec
    offset, sequence, project, proof, fields = layout
    body = spec.rows[offset:]
    if any(merge.row + merge.row_span > offset for merge in spec.merges) or any(
            (cell.fact_refs or not whole_cell_slot(_PAGE_PENDING.sub("", cell.text))) and not (
                c == sequence and re.fullmatch(r"\d+|[一二三四五六七八九十]", cell.text.strip()))
            for row in body for c, cell in enumerate(row)):
        return spec
    rows = [row[:] for row in spec.rows[:offset]]
    for number, attachment in enumerate(groups, 1):
        title, index = _performance_proof_label(attachment, package, number)
        values = [_CARD_PENDING] * len(spec.columns)
        values[sequence], values[project] = str(number), title
        owned, unrelated = _performance_proof_refs(attachment, package)
        verified = {source.source_id for source in package.sources if source.source_id in owned - unrelated
                    and source.provenance in {"original", "user_authorized_fact"}}
        fields_with_values = _performance_values(package, verified)
        for column, field in fields.items():
            values[column] = fields_with_values.get(field, _CARD_PENDING)
        if proof is None:
            values[project] += "\n" + index
        else:
            values[proof] = index
        previous = body[number - 1] if number <= len(body) else []
        rows.append([TableCell(text=value, issue_refs=previous[c].issue_refs if previous else [])
                     for c, value in enumerate(values)])
    rows.extend(body[len(groups):])
    return spec.model_copy(update={"rows": rows})


def _performance_summary_groups(package, sections, sources):
    attachments = {item.attachment_id: item for item in package.attachments}
    groups_by_parent, positions, parents = {}, {}, []
    for section in sections:
        while parents and parents[-1].level >= section.level:
            parents.pop()
        parent = next((item for item in reversed(parents)
                       if re.search(r"资格|业绩|证明材料", item.title)), section)
        positions[section.section_id] = parent.section_id
        groups = groups_by_parent.setdefault(parent.section_id, {})
        for block in section.blocks:
            if isinstance(block, AttachmentBlock) and _performance_attachment(
                    attachment := attachments[block.attachment_id], sources):
                groups.setdefault(_attachment_group(attachment), attachment)
        parents.append(section)
    return {section.section_id: list(groups_by_parent[positions[section.section_id]].values())
            for section in sections if _PERFORMANCE_SECTION.search(section.title) or any(
                isinstance(block, TableBlock) and _PERFORMANCE_SECTION.search(block.table.title)
                and _performance_summary_columns(block.table) for block in section.blocks)}


def _render_section_content(document, package, section, *, seen_attachment_groups=None,
                            generated_headings=None, index_tables=None, index_headings=None, parent_title="",
                            diagrams=(), performance_cards=None, performance_summary_groups=()):
    """Render the same editable content in its declared destination document."""
    from .source_format_rendering import filled_form_line, source_form_fills

    style = package.style
    issues = {issue.issue_id: issue for issue in package.issues}
    attachments = {item.attachment_id: item for item in package.attachments}
    if seen_attachment_groups is None:
        seen_attachment_groups = set()
    table_issue_ids = {ref for block in section.blocks if isinstance(block, TableBlock)
                       for row in block.table.rows for cell in row for ref in cell.issue_refs}
    fills = source_form_fills(package, section, parent_title=parent_title) if section.document_role == "response" else {}
    sources = {item.source_id: item for item in package.sources}
    ignored = trailing_source_page_numbers(section, sources)
    performance_notices = {block.issue_id for block in section.blocks if isinstance(block, IssueBlock)
                           and issues[block.issue_id].severity == "warning"
                           and re.search(r"业绩候选|历史业绩声明不能代替合同", issues[block.issue_id].action)}
    compact_notices = (performance_notices - table_issue_ids if len(performance_notices) > 1
                       and section.document_role == "response" and _PERFORMANCE_SECTION.search(section.title) else set())
    finance_section = bool(re.search(r"财务|审计报告", section.title))
    notice_printed = False
    diagrams_by_block = {}
    for diagram in diagrams:
        diagrams_by_block.setdefault(diagram[3].get("_after_block", len(section.blocks) - 1), []).append(diagram)
    prior_table = None
    blocks = _ordered_audit_attachments(section.blocks, attachments, sources)
    for index, block in enumerate(blocks):
        if index in ignored:
            continue
        if not isinstance(block, (TableBlock, IssueBlock)):
            prior_table = None
        if isinstance(block, HeadingBlock):
            heading_style = response_heading_style(block.text, block.level, section.title, parent_title)
            if section.document_role != "response":
                heading_style = f"Heading {block.level}"
            heading = document.add_paragraph(block.text, heading_style)
            if heading_style is None:
                for run in heading.runs:
                    run.bold = True
                continue
            if index_headings is not None:
                index_headings.append((section.section_id, heading, ()))
            if generated_headings is not None and block.requirement_refs:
                generated_headings.append((heading, block.requirement_refs, False))
        elif isinstance(block, ParagraphBlock):
            # Content provenance does not change the house body indentation.
            # Prescribed source geometry is rendered separately before this path.
            document.add_paragraph(filled_form_line(block.text, fills.get(index, ())))
        elif isinstance(block, ListBlock):
            for index, item in enumerate(block.items, 1):
                document.add_paragraph(f"（{index}）{item}" if block.ordered else f"• {item}")
        elif isinstance(block, TableBlock):
            if performance_cards and block.table.table_id == performance_cards[0].table_id:
                continue
            spec = _populate_performance_summary_table(block.table, performance_summary_groups, package)
            continuation = _continuation_header(prior_table, spec, sources)
            table = _render_table(document, spec, issues, style,
                                  show_title=not continuation and block.table.title != section.title,
                                  source_grid=bool(block.table.column_widths) and
                                  any(sources[ref].kind == "tender" for ref in block.table.source_refs),
                                  display_fills=fills.get(index))
            prior_table = _prepend_continuation_header(table, block.table, continuation)
            if index_tables is not None:
                index_tables.append((section.section_id, table, block.table))
            if block.table.proposal_note:
                _plain(document, block.table.proposal_note, style, size=style.table_pt)
        elif isinstance(block, IssueBlock):
            if block.issue_id in compact_notices:
                if not notice_printed:
                    summary = _plain(document, "本节业绩证明的适用条件待核对，逐项要求和材料来源见《待补清单》及《办理与诊断附录》（编号：",
                                     style, size=style.table_pt)
                    from .review_document import compact_issue_ids

                    for idx_notice, label in enumerate(compact_issue_ids(compact_notices)):
                        if idx_notice:
                            _font(summary.add_run("、"), name=style.font_family, size=style.table_pt)
                        _font(summary.add_run(label), name=style.font_family, size=style.table_pt, color="A80000")
                    _font(summary.add_run(f"，共 {len(compact_notices)} 项）。"), name=style.font_family, size=style.table_pt)
                    notice_printed = True
                continue
            if block.issue_id not in table_issue_ids:
                paragraph = _plain(document, "", style)
                issue = issues[block.issue_id]
                compact = finance_section and block.issue_id in performance_notices
                _issue_text(paragraph, issue, style, compact=compact)
                destination = "本清单" if section.document_role == "review" else "待补清单"
                action = "核对证明资料的原件及适用范围。" if compact else issue.action
                _font(paragraph.add_run(f" {action} 详见{destination}同编号。"), name=style.font_family, size=style.body_pt)
        elif isinstance(block, AttachmentBlock):
            attachment = attachments[block.attachment_id]
            group = _attachment_group(attachment)
            audit_page = _audit_page(attachment, sources)
            continuation = group in seen_attachment_groups
            previous = document.paragraphs[-1] if document.paragraphs else None
            page = document.sections[-1]
            max_width = page.page_width.pt - page.left_margin.pt - page.right_margin.pt
            max_height = page.page_height.pt - page.top_margin.pt - page.bottom_margin.pt
            caption_reserve = 12 if attachment.synthetic else 22  # Image spacing and paragraph line metrics.

            def caption_height(text, size):
                per_line = max(1, int(max_width // size))
                return ((len(text) + per_line - 1) // per_line or 1) * size * style.body_line_spacing + 4

            if not continuation:
                seen_attachment_groups.add(group)
                level = min(section.level + 1, 3)
                label = (f"{audit_page[0]}年度审计报告" if audit_page and audit_page[0] else attachment.title)
                if previous is not None and previous.text == label and previous.style.name.startswith("Heading"):
                    caption = previous
                    level = section.level
                else:
                    caption = document.add_paragraph(label, f"Heading {level}")
                    if index_headings is not None:
                        index_headings.append((section.section_id, caption, ()))
                    if previous is not None and previous.style.name.startswith("Heading"):
                        caption_reserve += caption_height(previous.text, style.heading_pt[section.level - 1])
                caption.paragraph_format.keep_with_next = True
                caption_reserve += caption_height(caption.text, style.heading_pt[level - 1])
                if audit_page:
                    _plain(document, audit_page[2], style, bold=True, keep_next=True)
                    caption_reserve += caption_height(audit_page[2], style.body_pt)
            else:
                cont_label = (f"{audit_page[2]}（原件第{attachment.page_index}/{attachment.page_count}页）"
                              if audit_page else f"{attachment.title}（第{attachment.page_index}/{attachment.page_count}页）")
                caption = _plain(document, cont_label, style, bold=True, keep_next=True)
                caption_reserve += caption_height(caption.text, style.body_pt)
            if attachment.synthetic:
                paragraph = _plain(document, "以下图片为合成测试用途，不是实际公司证明或证照。", style, bold=True, keep_next=True)
                _font(paragraph.runs[0], name=style.font_family, color="A80000")
                caption_reserve += caption_height(paragraph.text, style.body_pt)
                caption_reserve = max(caption_reserve, Cm(2 if continuation else 5).pt)
            if not continuation and performance_cards and group in performance_cards[2]:
                index_number = next((i for i, candidate in enumerate(performance_summary_groups, 1)
                                     if _attachment_group(candidate) == group), None)
                card = _filled_performance_card(performance_cards, group, attachment, package, index_number=index_number)
                _render_table(document, card, issues, style, show_title=False, source_grid=bool(card.column_widths))
                if "attachment" not in performance_cards[1].values():
                    _, pointer = _performance_proof_label(
                        attachment, package, index_number or list(performance_cards[2]).index(group) + 1)
                    _plain(document, pointer, style, size=style.table_pt, keep_next=True)
            with Image.open(attachment.path) as image:
                image_width, image_height = image.size
            scale = min(max_width / image_width, max(1, max_height - caption_reserve) / image_height)
            paragraph = _plain(document, "", style, align=WD_ALIGN_PARAGRAPH.CENTER)
            paragraph.paragraph_format.space_before = Pt(4)
            paragraph.paragraph_format.space_after = Pt(6)
            paragraph.paragraph_format.line_spacing = 1.0
            picture = paragraph.add_run().add_picture(str(attachment.path), width=Pt(image_width * scale), height=Pt(image_height * scale))
            picture._inline.docPr.set("descr", attachment.description)
        for issue_id in block.issue_refs:
            if issue_id in compact_notices or isinstance(block, IssueBlock) and issue_id == block.issue_id:
                continue  # The explicit issue block already includes its marker and action.
            _issue_text(_plain(document, "", style), issues[issue_id], style)
        if index in diagrams_by_block:
            _render_proposal_diagrams(document, style, diagrams_by_block.pop(index))
    for remaining in diagrams_by_block.values():
        _render_proposal_diagrams(document, style, remaining)


def _render_proposal_diagrams(document, style, diagrams):
    from .proposal_diagrams import SITE_LAYOUT_NOTE, render_site_layout_png

    page = document.sections[-1]
    text_width = page.page_width.pt - page.left_margin.pt - page.right_margin.pt
    for caption, renderer, labels, options in diagrams:
        png = renderer(labels, **{key: value for key, value in options.items() if key != "_after_block"})
        paragraph = _plain(document, "", style, align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
        paragraph.paragraph_format.space_before = Pt(6)
        paragraph.paragraph_format.line_spacing = 1.0
        picture = paragraph.add_run().add_picture(BytesIO(png), width=Pt(min(text_width, 432)))
        picture._inline.docPr.set("descr", caption)
        label = _plain(document, caption, style, size=style.table_pt, align=WD_ALIGN_PARAGRAPH.CENTER)
        label.paragraph_format.keep_together = True
        if renderer is render_site_layout_png:
            label.paragraph_format.keep_with_next = True
            _plain(document, SITE_LAYOUT_NOTE, style, size=style.table_pt, align=WD_ALIGN_PARAGRAPH.CENTER)


def _continuation_header(prior, spec, sources):
    if prior is None or spec.repeat_header_rows or spec.header_from_columns or spec.proposal_note:
        return None
    previous, header = prior
    if (previous.title != spec.title or len(previous.columns) != len(spec.columns) or not spec.rows or
            re.search(r"索引表|评审应答表", spec.title)):
        return None

    def origin(table):
        for ref in table.source_refs:
            source = sources[ref]
            match = re.match(r"pdf/page\[(\d+)\]/table\[", source.locator)
            if source.kind == "tender" and match:
                return source, int(match[1])
        return None, 0

    left, left_page = origin(previous)
    right, right_page = origin(spec)
    if left is None or right is None or left.path != right.path or left.sha256 != right.sha256 or right_page != left_page + 1:
        return None
    if not previous.column_widths or not spec.column_widths:
        return None
    if any(abs(a / sum(previous.column_widths) - b / sum(spec.column_widths)) > .025
           for a, b in zip(previous.column_widths, spec.column_widths, strict=True)):
        return None
    return header


def _prepend_continuation_header(table, spec, inherited):
    from copy import deepcopy

    if inherited:
        first = table.rows[0]._tr
        widths = [column.width for column in table.columns]
        for row in inherited:
            copy = deepcopy(row)
            column = 0
            for cell in copy.tc_lst:
                end = column + cell.grid_span
                cell.width = sum(widths[column:end])
                column = end
            first.addprevious(copy)
        return spec, inherited
    count = spec.repeat_header_rows
    if count and not spec.header_from_columns and not any(
            cell.issue_refs or cell.fact_refs for row in spec.rows[:count] for cell in row):
        return spec, tuple(row._tr for row in table.rows[:count])
    return None


def _heading_key(text):
    return " ".join(text.split())


def _heading_source_pages(requirements, sources):
    tender = [sources[ref] for item in requirements for ref in item.source_refs if sources[ref].kind == "tender"]
    if len({(item.path, item.sha256) for item in tender}) != 1:
        return ""
    ranges = set()
    for source in tender:
        # A scoped quotation can extend through a later physical PDF page.
        start = re.match(r"pdf/page\[(\d+)\](?=/|;|$)", source.locator)
        if start:
            first = int(start[1])
            end = re.search(r";\s*through=pdf/page\[(\d+)\](?=/|;|$)", source.locator)
            last = int(end[1]) if end else first
            if first > 0 and last >= first:
                ranges.add((first, last))
    spans = []
    for first, last in sorted(ranges):
        if spans and first <= spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], max(last, spans[-1][1]))
        else:
            spans.append((first, last))
    if not spans:
        return ""
    positions = "、".join(str(first) if first == last else f"{first}–{last}" for first, last in spans)
    return f"原件第{positions}页"


def _disambiguate_generated_headings(document, package, generated_headings):
    """Qualify repeated presentation labels before the Word TOC field reads them."""
    displayed = Counter(_heading_key(p.text) for p in document.paragraphs
                        if p.style.name in {"Heading 1", "Heading 2", "Heading 3"})
    requirements = {item.requirement_id: item for item in package.requirements}
    sources = {item.source_id: item for item in package.sources}
    repeated = []
    for paragraph, refs, section_heading in generated_headings:
        key = _heading_key(paragraph.text)
        if displayed[key] < 2:
            continue
        related = [requirements[ref] for ref in refs]
        # R-FORM carries the prescribed heading citation even for a form whose
        # native layout could not be rendered. A complete quotation is also kept.
        if any(_heading_key(item.text) == key or (section_heading and item.requirement_id.startswith("R-FORM-"))
               for item in related):
            continue
        repeated.append((paragraph, key, _heading_source_pages(related, sources)))

    by_location = Counter((key, location) for _, key, location in repeated)
    ordinals = Counter()
    used = set(displayed)
    for paragraph, key, location in repeated:
        suffix = f"（{location}）"
        counter_key = (key, location)
        if not location or by_location[counter_key] > 1 or _heading_key(paragraph.text + suffix) in used:
            prefix = f"{location}，" if location else ""
            while True:
                ordinals[counter_key] += 1
                suffix = f"（{prefix}第{ordinals[counter_key]}项）"
                if _heading_key(paragraph.text + suffix) not in used:
                    break
        paragraph.add_run(suffix)
        used.add(_heading_key(paragraph.text))


def _section_starts_page(section):
    if not (section.level == 1 or section.start_on_new_page):
        return False
    if any(block.kind in {"table", "attachment", "list"} for block in section.blocks):
        return True
    lines = [line.strip() for block in section.blocks if isinstance(block, ParagraphBlock)
             for line in block.text.splitlines() if line.strip()]
    if (sum(map(len, lines)) < 150 and
            all(re.search(r"待补|待核|待填|待确认|^(?:注|说明)[：:]", line) for line in lines)):
        return False
    if any(isinstance(block, ParagraphBlock) and block.content_role == "proposal" for block in section.blocks):
        return True
    return len(lines) > 1 or sum(len(line) for line in lines) >= 80


_INDEX_FACTOR = re.compile(r"(?:评[审标]|评分)(?:因素|项目|标准|内容)(?:名称|及标准)?")
_INDEX_PAGE = re.compile(r"(?:证明材料|投标文件|响应文件)?(?:所在|对应|索引|响应|应答)?页码(?:范围)?(?:[（(]页[）)])?")
_INDEX_PERSON_ROLE = re.compile(r"项目经理|项目负责人|技术负责人|安全负责人|质量负责人")
_INDEX_PROOF_TOPICS = (re.compile(r"业绩|类似(?:项目|工程)"), re.compile(r"资质|资格|证书"))
_INDEX_RESPONSE = re.compile(r"具体应答偏离情况|应答情况|响应情况|偏离情况|响应偏离情况|响应状态与核对说明")
_INDEX_DRAFT_PENDING = re.compile(r"报价唯一|(?:投标|响应)报价|(?:投标函|响应函).*签[字章]|签字盖章|"
                                  r"保证金|人员要求|人员资格|拟派|项目经理|项目负责人")
_INDEX_CANONICAL = (
    (r"(?:投标人|响应人|供应商)名称", r"(?:投标人|响应人|供应商)基本情况表"),
    (r"(?:投标|响应)文件格式|报价唯一|(?:投标|响应)报价", r"(?:投标函|响应函)及(?:投标函|响应函)附录"),
    (r"投标有效期|响应有效期", r"(?:(?:投标函|响应函)及)?(?:投标函|响应函)附录"),
    (r"建设工期|服务期限", r"(?:施工)?进度(?:保障(?:措施)?|计划)|(?:(?:投标函|响应函)及)?(?:投标函|响应函)附录"),
    (r"工程质量|质量标准", r"(?:工程)?质量(?:保障|保证|控制)(?:措施)?"),
    (r"投标内容|响应内容", r"投标函|响应函|施工组织设计"),
    (r"工期|质量标准|技术标准和要求|施工组织设计", r"施工组织设计|技术方案|技术服务方案"),
    (r"项目管理机构|人员要求", r"项目管理机构"),
)
_INDEX_QUOTE = re.compile(r"报价唯一|(?:投标|响应)报价")
_INDEX_TOPICS = tuple((re.compile(query), re.compile(destination)) for query, destination in (
    (r"营业执照|资质|安全生产许可证|基本情况", r"基本情况表?|资格审查资料|资质(?:证书|资料)|营业执照"),
    (r"财务|审计|资产负债", r"财务(?:状况|情况|审计)|审计报告"),
    (r"业绩|类似(?:项目|工程)", r"业绩|类似(?:项目|工程)"),
    (r"项目经理|项目负责人|项目管理机构|人员(?:配置|资格|简历)|组织机构", r"项目管理机构|项目(?:经理|负责人)|人员简历|组织机构"),
    (r"施工组织设计|施工方案|技术方案|技术响应|技术部分", r"施工组织设计|施工方案|技术方案|实施方案|技术响应"),
    (r"有效期", r"(?:投标函|响应函)附录|投标函|响应函"),
    (r"投标内容|响应内容", r"投标函|响应函|施工组织设计|技术方案"),
    (r"进度|工期|服务期限", r"进度|工期|投标函附录|响应函附录"),
    (r"安全|应急", r"安全(?:生产|保障|措施|管理|与应急)|应急"),
    (r"质量|检验", r"质量|检验"),
    (r"机械设备|机具|设备投入|设备配置", r"机械设备|机具|设备投入|设备配置"),
    (r"投标函|响应函", r"投标函|响应函"),
    (r"保证金", r"保证金"),
    (r"报价|清单", r"已标价|工程量清单|报价"),
    (r"信誉|信用", r"信誉|信用"),
    (r"其他(?:材料|资料)|承诺|情况说明", r"其他(?:材料|资料)|承诺|情况说明"),
))
_TECHNICAL_INDEX_CRITERIA = (
    re.compile(r"(?:项目)?(?:组织机构|机构设置|组织管理)(?:设置|配置|方案)?"),
    re.compile(r"(?:主要)?(?:施工|实施|技术|安装|作业)方案"),
    re.compile(r"(?:施工)?(?:进度|工期)(?:保障措施|保证措施|保障|计划|安排|控制)?"),
    re.compile(r"(?:机械)?设备(?:投入|配置|计划)|拟投入(?:机械)?机具"),
    re.compile(r"(?:施工)?安全(?:保障措施|保证措施|保障|措施|与应急|管理)"),
    re.compile(r"(?:工程)?质量(?:保障措施|保证措施|保障|措施|验收|控制)"),
)


def _technical_index_matches(labels, anchors, owner):
    """Prefer the actual criterion heading over its technical chapter or prose."""
    def criterion(text):
        head = re.split(r"[：:\t\n；;]", _index_key(text), maxsplit=1)[0]
        return next((number for number, pattern in enumerate(_TECHNICAL_INDEX_CRITERIA)
                     if pattern.fullmatch(head)), None)

    expected = {name for label in labels if (name := criterion(label)) is not None}
    if len(expected) != 1:
        return []
    matches = [(name, level, title) for sid, name, title, level in anchors if sid != owner and criterion(title) in expected]
    if not matches:
        return []
    best_level = min(level for _, level, _ in matches)
    matches = [(name, title) for name, level, title in matches if level == best_level]
    exact = [name for name, title in matches if title in {_index_key(label) for label in labels}]
    return exact if len(exact) == 1 else [name for name, _ in matches]


def _index_key(text):
    from .document_map import _bare_title

    return _bare_title(text).strip("：:。 ")


def _index_columns(spec):
    maximum = max(spec.repeat_header_rows, 1 if spec.header_from_columns else 2)
    offset = int(spec.header_from_columns)
    rows = ([spec.columns] if offset else []) + [[cell.text for cell in row] for row in spec.rows[:maximum - offset]]
    factors, criteria, pages, responses = set(), set(), set(), set()
    for index, row in enumerate(rows, 1):
        for col, text in enumerate(row):
            label = _index_key(text)
            if _INDEX_FACTOR.fullmatch(label) or label == "评审因素/评分项":
                (criteria if label.endswith("标准") else factors).add(col)
            if _INDEX_PAGE.fullmatch(label):
                pages.add(col)
            if _INDEX_RESPONSE.fullmatch(label):
                responses.add(col)
        if index >= spec.repeat_header_rows and (factors or criteria) and len(pages) == 1 and not (factors | criteria) & pages:
            return index, sorted(factors), sorted(criteria), next(iter(pages)), next(iter(responses)) if len(responses) == 1 else None
    return None


def _index_matches(labels, anchors, owner, proof_sections, subject_labels):
    labels = [_index_key(label) for label in labels if label.strip()]
    if not labels:
        return []
    topics = [(destination, [match.group() for label in labels for match in query.finditer(label)])
              for query, destination in _INDEX_TOPICS]
    roles = {role for label in subject_labels for role in _INDEX_PERSON_ROLE.findall(label)}
    personnel_topics = [topic for topic in _INDEX_PROOF_TOPICS if any(topic.search(label) for label in subject_labels)]
    if not roles and not any(re.search(r"人员(?:资格|资质|业绩)", label) for label in subject_labels):
        if any(_INDEX_QUOTE.fullmatch(label) for label in labels):
            targets = [bookmark for sid, bookmark, title, _ in anchors if sid != owner and title == "已标价工程量清单"]
            if len(targets) == 1:
                return targets
        for query, destination in _INDEX_CANONICAL:
            if any(re.fullmatch(query, label) for label in labels):
                targets = [bookmark for sid, bookmark, title, _ in anchors
                           if sid != owner and re.fullmatch(destination, title)]
                if len(targets) == 1:
                    return targets
                if not targets and any(re.fullmatch(r"(?:投标|响应)文件格式|报价唯一|(?:投标|响应)报价", label) for label in labels):
                    fallback = r"投标函|响应函"
                    if any("报价" in label for label in labels):
                        fallback += r"|已标价工程量清单"
                    targets = [bookmark for sid, bookmark, title, _ in anchors if sid != owner and re.fullmatch(fallback, title)]
                    if len(targets) == 1:
                        return targets
    if (roles or any(re.search(r"人员", label) for label in subject_labels)) and personnel_topics:
        anchors = [anchor for anchor in anchors if anchor[0] in proof_sections]
    scores = {}
    for section_id, bookmark, title, related in anchors:
        if (section_id == owner or not title or
                re.search(r"索引表|评审应答表|补充响应与待核事项", title)):
            continue
        for position, target in enumerate((title, *related)):
            if len(target) < 2 or (roles and (not all(role in target for role in roles) or
                                             not all(topic.search(target) for topic in personnel_topics))):
                continue
            exact = any(target == label for label in labels)
            contained = any(target in label for label in labels)
            chapter_stem = re.sub(r"[（(][^（）()]+[）)]$", "", target)
            chapter_match = position == 0 and chapter_stem != target and chapter_stem in labels
            score = 6 if exact else 5 if contained or chapter_match else 0
            if not score:
                for destination, hits in topics:
                    if hits and destination.search(target):
                        score = max(score, 4 if any(hit in target for hit in hits) else 3)
            if score:
                # Prefer a heading located at the material over a parent
                # whose match comes from an attachment or table further down.
                scores[bookmark] = max(scores.get(bookmark, 0), 4 * score - 2 * bool(position) + (section_id in proof_sections))
    best = max(scores.values(), default=0)
    winners = [name for name, score in scores.items() if score == best]
    if len(winners) > 1:
        matching = [(section_id, name, title) for section_id, name, title, _ in anchors if name in winners]
        matching_titles = [title for _, _, title in matching]
        stems = {re.sub(r"[（(][^（）()]+[）)]$", "", title) for title in matching_titles}
        # An index for an entire chapter may jump to the first substantive
        # alternative of that chapter without selecting a branch as applicable.
        if len(stems) == 1 and stems.intersection(labels) and all(title not in stems for title in matching_titles):
            return winners[:1]
        owners = {section_id for section_id, _, _ in matching}
        if len(owners) == 1:
            root = next(name for section_id, name, _, _ in anchors if section_id in owners)
            if root in winners:
                return [root]
    return winners


_PAGE_PENDING = re.compile(r"【待补(?:\s+M-\d+(?:\s*[:：][^】]*)?)?】")


def _index_draft(labels, target, evidence):
    label = " ".join(labels)
    if _INDEX_DRAFT_PENDING.search(label) or target is None:
        return None
    proof_titles, proposed, formatted, bidder_name, missing = evidence.get(target, ((), False, False, False, False))
    proofs = " ".join(proof_titles)
    if re.search(r"资质|资格", label) and re.search(r"营业执照|资质|资格证书|许可证|体系认证", proofs):
        shown = [title for title in proof_titles if re.search(r"营业执照|资质|资格证书|许可证|体系认证", title)]
        prefix = "已附" + "、".join(shown) + "扫描件"
    elif re.search(r"财务|审计", label) and re.search(r"审计|财务报表", proofs):
        prefix = "已附财务审计资料扫描件"
    elif re.search(r"业绩|类似(?:项目|工程)", label) and re.search(r"合同|验收|中标通知|业绩", proofs):
        shown = [title for title in proof_titles if re.search(r"合同|验收|中标通知|业绩", title)]
        prefix = "已附" + "、".join(shown[:3]) + "扫描件"
    elif re.search(r"(?:投标|响应)文件格式", label) and formatted:
        prefix = "已按招标文件指定章节格式编制"
    elif re.search(r"技术标准和要求|质量标准|工期|施工组织设计", label) and proposed:
        prefix = "已在技术方案章节编制拟实施响应"
    elif re.search(r"(?:投标人|响应人|供应商)名称", label) and bidder_name:
        prefix = "已按冻结公司资料填写投标人名称"
    elif missing and formatted:
        prefix = "已按指定格式编制章节"
    else:
        return None
    if missing:
        pending = "尚有证明或填报项待补" if proof_titles else "待补齐空白项"
        return f"{prefix}，{pending}（待补齐后复核）"
    return prefix + "（待经办复核）"


def _index_evidence(package, sections):
    attachments = {item.attachment_id: item for item in package.attachments}
    sources = {item.source_id: item for item in package.sources}
    facts = {item.fact_id: item for item in package.facts}
    missing_sections = {item.section_id for item in package.issues if item.severity == "missing"}
    evidence, parents = {}, []
    for section in sections:
        while parents and parents[-1].level >= section.level:
            parents.pop()
        titles, proposed, formatted, bidder_name = [], False, bool(section.native_format), False
        for block in section.blocks:
            if isinstance(block, AttachmentBlock):
                attachment = attachments[block.attachment_id]
                if not attachment.synthetic and any(sources[ref].kind == "company_material" and
                        sources[ref].provenance in {"original", "user_authorized_fact"} for ref in attachment.source_refs):
                    titles.append(attachment.title)
            elif isinstance(block, ParagraphBlock):
                proposed |= block.content_role == "proposal"
            elif isinstance(block, TableBlock):
                formatted |= any(sources[ref].kind == "tender" for ref in block.table.source_refs)
                bidder_name |= any(cell.text == package.company.name and
                                   any(facts[ref].value == cell.text for ref in cell.fact_refs)
                                   for row in block.table.rows for cell in row)
            formatted |= any(sources[ref].kind == "tender" for ref in block.source_refs)
        for destination in [*parents, section]:
            old_titles, old_proposed, old_formatted, old_name, old_missing = evidence.get(
                destination.section_id, ((), False, False, False, False))
            evidence[destination.section_id] = (tuple(dict.fromkeys([*old_titles, *titles])),
                                                old_proposed or proposed, old_formatted or formatted,
                                                old_name or bidder_name, old_missing or section.section_id in missing_sections)
        parents.append(section)
    return evidence


def _evaluation_factors(text):
    """Treat independently numbered scoring rows as separate navigation entries."""
    header = None
    rows = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.split("\t")]
        labelled = [i for i, cell in enumerate(cells) if _INDEX_FACTOR.fullmatch(cell)
                    and not cell.endswith("标准")]
        if labelled:
            header = labelled[0]
            continue
        if len(cells) > 1 and (re.fullmatch(r"\d+(?:\.\d+)*[、.]?", cells[0]) or header is not None):
            column = header if header is not None else 1
            if column < len(cells) and (label := cells[column]) and not re.fullmatch(r"合计|总计|小计", label):
                rows.append(label)
    if rows:
        yield from rows
        return
    parts = [part.strip() for part in re.split(r"[\t\n]", text)
             if part.strip() and not re.fullmatch(r"[\d.、．]+", part.strip())]
    if parts:
        label = next((part for part in parts if 1 < len(part) <= 48 and
                      not _INDEX_FACTOR.fullmatch(part) and not re.fullmatch(
                          r"(?:初步评审|商务(?:部分|详细)?评审|技术(?:部分|详细)?评审)(?:标准|表)?", part)),
                     parts[-1])
        if len(label) > 72:
            label = re.split(r"[：:。；]", label, maxsplit=1)[0][:72]
        if label and not _INDEX_FACTOR.fullmatch(label):
            yield label


def _render_synthesized_review_indexes(document, package, sections, indexed_tables):
    from .models import TableSpec
    from .response_outline import evaluation_category

    if any(isinstance(block, TableBlock) and (_index_columns(block.table) is not None or
               re.search(r"评[审标].{0,8}(?:索引|应答)表", block.table.title))
           for section in sections for block in section.blocks):
        return
    groups = {"preliminary": ("初步评审", []), "commercial": ("商务详细评审", []),
              "technical": ("技术详细评审", [])}
    seen = set()
    for requirement in package.requirements:
        category = requirement.evaluation_category
        if category is None and requirement.response_mode == "procedure":
            category = evaluation_category(requirement.text[:45])
        if category not in groups:
            continue
        for factor in _evaluation_factors(requirement.text):
            key = category, _index_key(factor)
            if not key[1] or key in seen:
                continue
            seen.add(key)
            groups[category][1].append((requirement, factor))
    if not seen:
        return
    _plain(document, "评审响应索引表", package.style, bold=True, keep_next=True)
    for key, (label, entries) in groups.items():
        if not entries:
            continue
        spec = TableSpec(table_id=f"evaluation-index-{key}", section_id=f"evaluation-index-{key}",
            title=label, columns=["评审类别", "评审因素/评分项", "响应状态与核对说明", "投标文件页码"],
            rows=[[{"text": label}, {"text": factor}, {"text": ""}, {"text": ""}] for _, factor in entries],
            requirement_refs=list(dict.fromkeys(item.requirement_id for item, _ in entries)),
            source_refs=list(dict.fromkeys(ref for item, _ in entries for ref in item.source_refs)),
            column_widths=[1.1, 2.7, 3.5, 1.2])
        table = _render_table(document, spec, {}, package.style, show_title=False)
        indexed_tables.append((spec.section_id, table, spec))


def _link_review_indexes(headings, tables, style, eligible, proof_sections, resolved_cells, evidence):
    anchors, technical_anchors = [], []
    for number, (section_id, heading, related) in enumerate(headings, 1):
        name = f"bid_sec_{number:03d}"
        start, end = OxmlElement("w:bookmarkStart"), OxmlElement("w:bookmarkEnd")
        start.set(qn("w:id"), str(number))
        start.set(qn("w:name"), name)
        end.set(qn("w:id"), str(number))
        heading._p.insert(1 if heading._p.pPr is not None else 0, start)
        heading._p.append(end)
        if section_id in eligible:
            title = _index_key(heading.text)
            anchors.append((section_id, name, title, tuple(map(_index_key, related))))
            if heading.style.name in {"Heading 2", "Heading 3"} and section_id not in proof_sections:
                technical_anchors.append((section_id, name, title, int(heading.style.name[-1])))
    for owner, table, spec in tables:
        columns = _index_columns(spec)
        if columns is None:
            continue
        header_rows, factors, criteria, page, response = columns
        synthesized = owner.startswith("evaluation-index-")
        preliminary = response is not None and bool(re.search(r"初步评审|初审",
            spec.title + " ".join(title for sid, _, title, _ in anchors if sid == owner)))
        offset = int(spec.header_from_columns)
        merged = {(row, column) for merge in spec.merges
                  for row in range(merge.row, merge.row + merge.row_span)
                  for column in range(merge.column, merge.column + merge.col_span)}

        def is_slot(row, column):
            cell = spec.rows[row][column]
            return (row, column) not in merged and not cell.fact_refs and whole_cell_slot(_PAGE_PENDING.sub("", cell.text))

        for index, row in enumerate(spec.rows):
            if index + offset < header_rows:
                continue
            factor_labels = [table.cell(index + offset, c).text for c in factors]
            criteria_labels = [table.cell(index + offset, c).text for c in criteria]
            subject_labels = factor_labels if any(_INDEX_PERSON_ROLE.search(label) for label in factor_labels) else criteria_labels
            matches = [] if preliminary or any(_INDEX_PERSON_ROLE.search(label) for label in subject_labels) else (
                _technical_index_matches([*factor_labels, *criteria_labels], technical_anchors, owner))
            if not matches:
                matches = _index_matches(factor_labels, anchors, owner, proof_sections, subject_labels)
            if not matches:
                matches = _index_matches(criteria_labels, anchors, owner, proof_sections, subject_labels)
            if len(matches) == 1 and is_slot(index, page):
                paragraph = table.cell(index + offset, page).paragraphs[0]
                paragraph.clear()
                _field(paragraph, f"PAGEREF {matches[0]} \\h", font=style.font_family, size=style.table_pt)
                resolved_cells.add((spec.table_id, index, page))
            if (preliminary or synthesized) and is_slot(index, response):
                target = next((sid for sid, name, _, _ in anchors if matches == [name]), None)
                draft = _index_draft([*factor_labels, *criteria_labels], target, evidence)
                paragraph = table.cell(index + offset, response).paragraphs[0]
                if synthesized:
                    if target is None:
                        status = "待核（详见待补清单）"
                        table.cell(index + offset, page).text = "待定位"
                    else:
                        status = ("待补/待核（详见待补清单）" if target not in evidence or evidence[target][-1]
                                  or _INDEX_DRAFT_PENDING.search(" ".join(factor_labels)) else "已定位响应，待经办核对")
                        if draft:
                            status = f"{draft}；{status}"
                    _font(paragraph.add_run(status), name=style.font_family, size=style.table_pt)
                    continue
                if draft or not row[response].issue_refs:
                    paragraph.clear()
                    _font(paragraph.add_run(draft or "【待补】"), name=style.font_family,
                          size=style.table_pt, color=None if draft else "A80000")
                    if draft and evidence[target][-1] and row[response].issue_refs:
                        _font(paragraph.add_run(" "), name=style.font_family, size=style.table_pt)
                        for idx_ref, issue_id in enumerate(row[response].issue_refs):
                            if idx_ref:
                                _font(paragraph.add_run(" "), name=style.font_family, size=style.table_pt)
                            _font(paragraph.add_run(f"【待补 {issue_id}】"), name=style.font_family,
                                  size=style.table_pt, color="A80000")
                elif "【待补" not in paragraph.text:
                    _font(paragraph.add_run(" 【待补】"), name=style.font_family, size=style.table_pt, color="A80000")
                if draft and not evidence[target][-1]:
                    resolved_cells.add((spec.table_id, index, response))


def _index_target_sections(sections):
    eligible, proofs, parents = set(), set(), []
    for section in sections:
        while parents and parents[-1].level >= section.level:
            parents.pop()
        if cover_heading(section.title):
            parents.clear()
            continue
        if any(re.fullmatch(destination, _index_key(section.title)) for _, destination in _INDEX_CANONICAL):
            eligible.add(section.section_id)
        if any(isinstance(b, (AttachmentBlock, ListBlock, TableBlock)) or
                isinstance(b, ParagraphBlock) and not heading_or_pending(b.text, section.title) for b in section.blocks):
            eligible.update(item.section_id for item in [*parents, section])
        if any(isinstance(b, AttachmentBlock) for b in section.blocks):
            proofs.add(section.section_id)
        parents.append(section)
    return eligible, proofs


def _review_after_page_refs(package, resolved_cells):
    """Keep a pending issue if any unresolved cell or other block still cites it."""
    if not resolved_cells:
        return package
    resolved, retained = set(), set()
    projected = {}
    for section in package.sections:
        for block in section.blocks:
            retained.update(block.issue_refs)
            if isinstance(block, TableBlock):
                rows = []
                for row, cells in enumerate(block.table.rows):
                    values = []
                    for column, cell in enumerate(cells):
                        if cell.issue_refs and (block.table.table_id, row, column) in resolved_cells:
                            resolved.update(cell.issue_refs)
                            cell = cell.model_copy(update={"issue_refs": []})
                        else:
                            retained.update(cell.issue_refs)
                        values.append(cell)
                    rows.append(values)
                if rows != block.table.rows:
                    projected[block.table.table_id] = block.model_copy(update={"table": block.table.model_copy(update={"rows": rows})})
    cleared = resolved - retained
    if not projected:
        return package
    sections = [section.model_copy(update={"blocks": [
        projected.get(block.table.table_id, block) if isinstance(block, TableBlock) else block
        for block in section.blocks if not isinstance(block, IssueBlock) or block.issue_id not in cleared]})
        for section in package.sections]
    return package.model_copy(update={"sections": sections,
        "issues": [issue for issue in package.issues if issue.issue_id not in cleared]})


def _render_bid(package):
    from .proposal_diagrams import select_bid_diagrams

    from .slots import structural_total_slots

    structural_cells = set()
    for section in package.sections:
        if section.document_role != "response":
            continue
        for block in section.blocks:
            if isinstance(block, TableBlock):
                spec = block.table
                rows = [[cell.text for cell in row] for row in spec.rows]
                offset = int(spec.header_from_columns)
                if offset:
                    rows.insert(0, spec.columns)
                structural_cells.update((spec.table_id, r - offset, c)
                                        for r, c in structural_total_slots(rows, spec.repeat_header_rows))
    package = _review_after_page_refs(package, structural_cells)
    document = _base_document(package, package.title)
    style = package.style
    cover_id = package.prescribed_cover_section_id
    if cover_id is None:
        _cover(document, package)
    else:
        _prescribed_cover(document, package, next(section for section in package.sections if section.section_id == cover_id))
    toc_page = document.add_section(WD_SECTION_START.NEW_PAGE)
    _geometry(toc_page, style)
    _page_furniture(toc_page, style, numbered=True, start=1)
    _plain(document, "目 录", style, size=style.heading_pt[0], bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
    _field(_plain(document, "", style), 'TOC \\o "1-3" \\h \\z \\u', "请在 Word 或 WPS 中更新目录字段以显示实际页码。", font=style.font_family, size=style.body_pt)
    body_page = document.add_section(WD_SECTION_START.NEW_PAGE)
    _geometry(body_page, style)
    _page_furniture(body_page, style, numbered=True)
    body_sections_seen = 0
    seen_attachment_groups = set()
    generated_headings = []
    index_tables, index_headings = [], []
    attachments = {item.attachment_id: item.title for item in package.attachments}
    native_page = False
    prior_partial = None
    body_sections = [section for section in package.sections if section.document_role == "response" and
                     section.render_body and section.section_id != cover_id]
    _render_synthesized_review_indexes(document, package, body_sections, index_tables)
    sources = {source.source_id: source for source in package.sources}
    diagrams = select_bid_diagrams(body_sections, sources, package.requirements)
    layouts = _performance_card_layouts(package, body_sections, sources)
    summaries = _performance_summary_groups(package, body_sections, sources)
    from .response_outline import REVIEW_ONLY_HEADINGS, technical_appendix_number

    outline = []
    appendix_headings = set()
    for section in body_sections:
        while outline and outline[-1].level >= section.level:
            outline.pop()
        diagnostic_parent = next((parent.title for parent in outline
                                  if format_key(parent.title) in REVIEW_ONLY_HEADINGS), "")
        parent_title = diagnostic_parent or (outline[-1].title if outline else "")
        outline.append(section)
        appendix = technical_appendix_number(section.title)
        duplicate_appendix = bool(appendix and (outline[0].section_id, appendix) in appendix_headings)
        if appendix:
            appendix_headings.add((outline[0].section_id, appendix))
        related = tuple(dict.fromkeys(block.table.title if isinstance(block, TableBlock) else attachments[block.attachment_id]
                        for block in section.blocks if isinstance(block, (TableBlock, AttachmentBlock))))
        if section.native_format is not None:
            layout = section.native_format
            card = layouts.get(section.section_id)
            scopes = getattr(layout, "page_scopes", ())
            partial = scopes[0] if len(scopes) == 1 and scopes[0].scope_kind == "partial_page" else None
            first = next((m for m in partial.members if m.role == "selected"), None) if partial else None
            append = bool(prior_partial and partial and first and
                          prior_partial[0] == layout.source_sha256 and prior_partial[1] == partial.physical_page and
                          prior_partial[2] + 1 == first.ordinal and section.level > 1 and not section.start_on_new_page)
            if body_sections_seen and not append:
                document.add_section(WD_SECTION_START.NEW_PAGE)
            from .source_format_rendering import render_native_section
            heading = render_native_section(document, package, section, append=append,
                previous_source_bottom=prior_partial[3] if append else None, index_tables=index_tables, parent_title=parent_title,
                omit_table_id=card[0].table_id if card else None,
                performance_summary_groups=summaries.get(section.section_id, ()))
            if duplicate_appendix:
                heading.style = "Normal"
            if heading.style.name.startswith("Heading"):
                index_headings.append((section.section_id, heading, related))
            fixed_count = sum(len(e.fixed_indices) if e.kind == "paragraph" else 1
                              for e in section.native_format.elements)
            remaining = [block for block in section.blocks[fixed_count:] if not isinstance(block, IssueBlock)]
            section_diagrams = diagrams.get(section.section_id, ())
            if remaining or section_diagrams:
                page = document.add_section(WD_SECTION_START.NEW_PAGE)
                _geometry(page, style)
                _page_furniture(page, style, numbered=True)
                continuation = section.model_copy(update={"blocks": remaining, "native_format": None})
                _render_section_content(document, package, continuation,
                                        seen_attachment_groups=seen_attachment_groups,
                                        generated_headings=generated_headings, index_tables=index_tables,
                                        index_headings=index_headings, parent_title=parent_title,
                                        diagrams=section_diagrams, performance_cards=card,
                                        performance_summary_groups=summaries.get(section.section_id, ()))
            body_sections_seen += 1
            native_page = not (remaining or section_diagrams)
            last = next((m for m in reversed(partial.members) if m.role == "selected"), None) if partial else None
            prior_partial = (layout.source_sha256, partial.physical_page, last.ordinal, partial.scope_bbox[3]) if partial and native_page else None
            continue
        prior_partial = None
        heading_starts_page = (
            not native_page and body_sections_seen > 0 and _section_starts_page(section)
        )
        if native_page:
            page = document.add_section(WD_SECTION_START.NEW_PAGE)
            _geometry(page, style)
            _page_furniture(page, style, numbered=True)
            native_page = False
        body_sections_seen += 1
        heading_style = None if duplicate_appendix else response_heading_style(section.title, section.level, parent_title)
        heading = document.add_paragraph(display_response_heading(section.title), heading_style)
        if heading_starts_page:
            # A break-only paragraph can overflow a full preceding page and leave a blank page.
            heading.paragraph_format.page_break_before = True
        if heading_style is None:
            for run in heading.runs:
                run.bold = True
        if heading_style:
            generated_headings.append((heading, section.requirement_refs, True))
            index_headings.append((section.section_id, heading, related))
        _render_section_content(document, package, section, seen_attachment_groups=seen_attachment_groups,
                                generated_headings=generated_headings, index_tables=index_tables,
                                index_headings=index_headings, parent_title=parent_title,
                                diagrams=diagrams.get(section.section_id, ()),
                                performance_cards=layouts.get(section.section_id),
                                performance_summary_groups=summaries.get(section.section_id, ()))
    eligible, proofs = _index_target_sections(body_sections)
    resolved_cells = set()
    _link_review_indexes(index_headings, index_tables, style, eligible, proofs, resolved_cells,
                         _index_evidence(package, body_sections))
    document.part._resolved_review_index_cells = resolved_cells | structural_cells
    _disambiguate_generated_headings(document, package, generated_headings)
    return document


def _source_quote_catalog(package):
    """Point repeated source text to its verbatim appendix, retaining extras."""
    requirements = {item.requirement_id: item.text for item in package.requirements}
    links, supplemental = {}, {}
    quotes = [(item.source_requirement, item.requirement_refs)
              for item in [*package.issues, *package.review_actions]]
    quotes.extend((context.text, []) for action in package.review_actions for context in action.source_scope_contexts)
    for text, refs in quotes:
        if text not in links:
            matching = [rid for rid, original in requirements.items() if text == original]
            if not matching:
                matching = [rid for rid, original in requirements.items() if text in original]
            if not matching and any(text == separator.join(requirements[ref] for ref in refs)
                                    for separator in ("\n", "；", "\n\n")):
                matching = list(refs)
            if matching:
                links[text] = f"见“响应要求”原文附录：{'、'.join(matching)}。"
            else:
                identity = f"SRCQ-{len(supplemental) + 1:03d}"
                supplemental[text] = {"quote_id": identity, "text": text, "requirement_refs": []}
                links[text] = f"见“补充来源原文”附录：{identity}。"
        if text in supplemental:
            supplemental[text]["requirement_refs"] = list(dict.fromkeys(
                [*supplemental[text]["requirement_refs"], *refs]))
    return {"links": links, "supplemental": list(supplemental.values())}


def _trace_appendix(document, package, source_quote_catalog=None):
    style = package.style
    document.add_page_break()
    document.add_paragraph("制作范围与来源追溯", "Heading 1")
    _plain(document, package.preparation_note, style)
    _plain(document, f"样式配置：{style.profile_id}。参考来源：{'、'.join(style.reference_source_refs) or '默认样式'}。", style)
    _plain(document, "下列编号对应冻结输入中的原件、定位和校验值。正文事实与技术拟实施方法分开记录。", style)

    def trace(text, *, bold=False, keep_next=False, size=None):
        paragraph = _plain(document, text, style, size=size or style.table_pt, bold=bold, keep_next=keep_next)
        paragraph.paragraph_format.space_after = Pt(4)
        paragraph.paragraph_format.line_spacing = 1.2
        return paragraph

    trace("文档位置与要求映射", bold=True, keep_next=True)
    for section in package.sections:
        destination = "投标正文" if section.document_role == "response" else "配套核对清单"
        trace(f"{section.section_id} {section.title}；位置 {destination}；要求 {'、'.join(section.requirement_refs)}。")
        if section.document_role == "review":
            trace("保留来源原文及待核事项，不计为已完成投标响应，也未认定满足。")
        if not section.render_body:
            trace("该项无需单独投标正文；办理或约束核对状态保留于清单，不代表已经满足。")
        for block in section.blocks:
            if isinstance(block, (HeadingBlock, TableBlock, AttachmentBlock)):
                if isinstance(block, HeadingBlock):
                    label = block.text
                elif isinstance(block, TableBlock):
                    label = f"表格 {block.table.table_id} {block.table.title}"
                else:
                    label = f"附件 {block.attachment_id}"
                trace(f"位置 {label}；要求 {'、'.join(block.requirement_refs) or '见所属章节'}。")
    trace("采用事实", bold=True, keep_next=True)
    used_fact_ids = set()
    for section in package.sections:
        if not section.render_body:
            continue
        for block in section.blocks:
            used_fact_ids.update(getattr(block, "fact_refs", []))
            if isinstance(block, TableBlock):
                used_fact_ids.update(ref for row in block.table.rows for cell in row for ref in cell.fact_refs)
    for fact in package.facts:
        if fact.fact_id in used_fact_ids:
            trace(f"{fact.fact_id} {fact.label}：{fact.value}；来源 {'、'.join(fact.source_refs)}。")
    if not used_fact_ids:
        trace("本次文档和表格没有采用来源事实值；未采用的资料保留在受控输入中。")
    groups = {}
    for source in package.sources:
        groups.setdefault(source.sha256, []).append(source)
    for group_index, (digest, sources) in enumerate(groups.items(), 1):
        trace(f"原件组 {group_index} 文件 {sources[0].path.name}", bold=True, keep_next=True)
        trace(f"SHA-256：{digest}", size=8, keep_next=True)
        for source in sources:
            trace(f"{source.source_id} {source.title}；定位：{source.locator}；来源类型：{source.provenance}。")
    trace("响应要求", bold=True, keep_next=True)
    for requirement in package.requirements:
        trace(f"{requirement.requirement_id} {requirement.text} 来源 {'、'.join(requirement.source_refs)}。")
    source_quote_catalog = source_quote_catalog or _source_quote_catalog(package)
    if source_quote_catalog["supplemental"]:
        trace("补充来源原文", bold=True, keep_next=True)
        for quote in source_quote_catalog["supplemental"]:
            trace(f"{quote['quote_id']} 对应要求 {'、'.join(quote['requirement_refs']) or '见事项来源定位'}：{quote['text']}")
    trace("实际装配附件", bold=True, keep_next=True)
    for attachment in package.attachments:
        destination = next(item.document_role for item in package.sections if item.section_id == attachment.section_id)
        trace(f"{attachment.attachment_id} {attachment.title}；{'正文' if destination == 'response' else '配套清单'}位置 {attachment.section_id}；来源 {'、'.join(attachment.source_refs)}。")
        trace(attachment.description)
        trace(f"装配图像 SHA-256：{attachment.sha256}", size=8)


def _render_issues(package):
    from .review_document import mark_summary_target, task_list_catalog, write_operator_summary
    from .operator_summary import build_operator_summary
    name = clean_project_name(package.project.name) or package.project.name
    title = f"{name} 待补清单"
    document = _base_document(package, title)
    style = package.style
    _page_furniture(document.sections[0], style, numbered=True, start=1)
    summary = build_operator_summary(package, task_list_catalog(package))
    bookmarks = write_operator_summary(document, package, summary, link_quotes=False)
    heading = document.add_paragraph(title, "Title")
    _font(heading.runs[0], name=style.font_family, size=18, bold=True)
    heading.paragraph_format.space_after = Pt(12)
    if package.synthetic:
        paragraph = _plain(document, "合成测试样本 仅用于系统验证 不可用于投标", style, bold=True)
        _font(paragraph.runs[0], name=style.font_family, color="A80000")
    _plain(document, f"项目名称：{name}", style)
    _plain(document, f"投标人：{package.company.name}", style)
    if package.issues:
        location_note = ("各待补编号按下列投标正文或配套清单位置查找。" if
                         any(section.document_role == "review" for section in package.sections) else
                         "正文和清单使用同一待补编号。")
        _plain(document, f"需线下补充的事项如下。{location_note}", style, bold=True)
    elif not package.review_actions and not any(section.document_role == "review" for section in package.sections):
        _plain(document, "本次未自动检出待补项。提交前仍须线下核对原件、报价及签字盖章。", style)
    titles = {section.section_id: section.title for section in package.sections}
    roles = {section.section_id: section.document_role for section in package.sections}
    source_quotes = _source_quote_catalog(package)
    for issue in package.issues:
        heading = document.add_paragraph(f"{issue.issue_id} {issue.title}", "Heading 2")
        mark_summary_target(heading, bookmarks, "issue", issue.issue_id)
        heading.paragraph_format.space_before = Pt(12)
        if roles[issue.section_id] == "review":
            _plain(document, f"配套清单位置：{titles[issue.section_id]}（{issue.section_id}）。在本清单中搜索同编号即可定位。", style)
        else:
            _plain(document, f"正文位置：{titles[issue.section_id]}（{issue.section_id}）。在投标文件中搜索同编号即可定位。", style)
        _plain(document, f"对应要求：{'、'.join(issue.requirement_refs)}", style)
        _plain(document, f"缺项原因：{issue.reason}", style)
        _plain(document, f"来源要求：{source_quotes['links'][issue.source_requirement]}", style)
        _plain(document, f"补充动作：{issue.action}", style)
    if package.review_actions:
        document.add_paragraph("待办理事项与待核验商业约束", "Heading 1")
        _plain(document, "以下保留招标来源规则，不属于公司事实、报价或履约承诺；无需单独正文不代表已经满足。", style)
        sources = {source.source_id: source for source in package.sources}
        for action in package.review_actions:
            label = "商业约束待核验" if action.kind == "commercial_constraint" else "程序事项待办理"
            status = "尚未核验" if action.status == "not_checked" else "待线下办理"
            heading = document.add_paragraph(f"{action.action_id} {label}", "Heading 2")
            mark_summary_target(heading, bookmarks, "action", action.action_id)
            _plain(document, f"状态：{status}；尚未认定满足。", style)
            _plain(document, f"对应要求：{'、'.join(action.requirement_refs)}", style)
            _plain(document, f"来源要求：{source_quotes['links'][action.source_requirement]}", style)
            _plain(document, f"办理或核对动作：{action.instruction}", style)
            if action.source_scope_status != "not_applicable":
                _plain(document, "适用范围尚未确定；该事项仅待线下核对，未据此判定正文、报价或资格。", style)
                for context in action.source_scope_contexts:
                    _plain(document, f"候选上层原文：{source_quotes['links'][context.text]}", style)
                    source = sources[context.source_ref]
                    _plain(document, f"上层来源定位：{context.source_ref}；{source.title}；{source.locator}", style)
            for ref in action.source_refs:
                source = sources[ref]
                _plain(document, f"来源定位：{ref}；{source.title}；{source.locator}", style)
    review_sections = [section for section in package.sections
                       if section.document_role == "review" and section.render_body]
    if review_sections:
        document.add_page_break()
        document.add_paragraph("来源原文与待核对内容", "Heading 1")
        _plain(document, "以下内容保留完整原文、表格和缺项，仅供配套核对；不计为正式投标响应，尚未认定满足。", style)
        seen_attachment_groups = set()
        for index, section in enumerate(review_sections):
            if index and section.start_on_new_page:
                document.add_page_break()
            document.add_paragraph(section.title, f"Heading {section.level}")
            _plain(document, f"核对位置：{section.section_id}；对应要求：{'、'.join(section.requirement_refs)}。", style)
            _render_section_content(document, package, section, seen_attachment_groups=seen_attachment_groups)
    _trace_appendix(document, package, source_quotes)
    return document


DIAGNOSTIC_MARKER = "诊断回放产物 · 仅供诊断核对 · 不可作为正式投标文件"


def _mark_diagnostic(document, package):
    """Mark the actual first page, including a source-prescribed cover."""
    document.core_properties.title = "【诊断回放】" + document.core_properties.title
    paragraph = document.paragraphs[0].insert_paragraph_before(DIAGNOSTIC_MARKER)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.keep_with_next = True
    _font(paragraph.runs[0], name=package.style.font_family, size=14, bold=True, color="A80000")
    for section in document.sections:
        for header in (section.header, section.first_page_header, section.even_page_header):
            header.is_linked_to_previous = False
            if any(paragraph.text == DIAGNOSTIC_MARKER for paragraph in header.paragraphs):
                continue
            paragraph = header.add_paragraph(DIAGNOSTIC_MARKER)
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _font(paragraph.runs[0], name=package.style.font_family, size=9, bold=True, color="A80000")


def render_package(package: DocumentPackage, output_dir: Path, *, diagnostic: bool = False,
                   review_document_mode: str = "full_trace", material_review_report=None, glyph_maps=None,
                   high_risk_findings=(), audit_scope_status="not_run", format_findings=()) -> dict:
    """Assemble the companion files completely and exclusively; never overwrite results.

    Pagination uses real Word fields. The caller must visually verify the
    target Word/WPS render. M1 embeds only verified PNG/JPEG attachment bytes.
    """
    package = DocumentPackage.model_validate(package.model_dump())
    if review_document_mode not in {"full_trace", "task_list", "layered"}:
        raise ValueError("REVIEW_DOCUMENT_MODE_INVALID")
    output_dir = Path(output_dir)
    prefix = "诊断回放-" if diagnostic else ""
    targets = {"bid_docx": output_dir / (prefix + "投标文件.docx"), "issues_docx": output_dir / (prefix + "待补清单.docx")}
    if review_document_mode == "layered":
        targets["review_appendix_docx"] = output_dir / (prefix + "办理与诊断附录.docx")
    if any(path.exists() for path in targets.values()):
        raise FileExistsError("output already exists; use a new immutable result directory")
    _validate_files(package)
    output_dir.mkdir(parents=True, exist_ok=True)
    published = []
    try:
        with tempfile.TemporaryDirectory(prefix=".render-", dir=output_dir) as staging:
            staged = {key: Path(staging) / path.name for key, path in targets.items()}
            bid = _render_bid(package)
            package = _review_after_page_refs(package, bid.part._resolved_review_index_cells)
            review_index = None
            documents = {"bid_docx": bid}
            if review_document_mode == "task_list":
                from .review_document import render_task_list
                issues, review_index = render_task_list(package, material_review_report=material_review_report,
                                                        glyph_maps=glyph_maps)
            elif review_document_mode == "layered":
                from .review_document import render_layered_review
                issues, appendix, review_index = render_layered_review(package, bid,
                    material_review_report=material_review_report, glyph_maps=glyph_maps,
                    high_risk_findings=high_risk_findings, audit_scope_status=audit_scope_status,
                    format_findings=format_findings, executive_front=True)
                documents["review_appendix_docx"] = appendix
            else:
                issues = _render_issues(package)
            documents["issues_docx"] = issues
            for key, document in documents.items():
                if diagnostic:
                    _mark_diagnostic(document, package)
                _clean_body_pagination(document)
                document.save(staged[key])
            for key, target in targets.items():
                with target.open("xb") as dest:
                    published.append(target)
                    with staged[key].open("rb") as source:
                        shutil.copyfileobj(source, dest)
                    dest.flush()
                    os.fsync(dest.fileno())
    except Exception:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    result = {key: {"path": str(path.resolve()), "sha256": file_sha256(path), "size_bytes": path.stat().st_size} for key, path in targets.items()}
    result["warnings"] = ["目录与页码使用 Word 字段。请在 Word/WPS 中更新全部字段并人工检查排版；不提供估算页码。", "来源定位、事实映射及制作范围见待补清单的追溯附录。"]
    result["attachment_count"] = len(package.attachments)
    result["issue_ids"] = [issue.issue_id for issue in package.issues]
    if review_index is not None:
        result["review_document_index"] = review_index
        result["warnings"][1] = "按编号核对待补与办理事项；完整来源原文见清单中的原文附录。"
    if review_document_mode == "layered":
        result["issue_ids"] = review_index["body_issue_ids"]
        result["warnings"][1] = "按正文编号核对主清单；完整原文和办理来源见《办理与诊断附录》。"
    return result
