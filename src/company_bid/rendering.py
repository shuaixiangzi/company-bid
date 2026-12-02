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
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION_START
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Inches, Pt, RGBColor, Twips
from docx.text.paragraph import Paragraph
from lxml import etree
from PIL import Image

from .decision_trace import decisions_active, record_decision
from .models import (AttachmentBlock, DocumentPackage, HeadingBlock, IssueBlock,
                     ListBlock, ParagraphBlock, TableBlock, TableCell, TableSpec, file_sha256)
from .project_identity import clean_project_name
from .response_outline import (cover_heading, display_response_heading, evaluation_category, format_key,
                               heading_or_pending, table_header_heading)
from .slots import whole_cell_slot


class RenderingError(ValueError):
    """Input or assembly failed; no successful manifest is returned."""


def _verify_business_action_rows(path, actions):
    """Read the operator's actual task cells before publishing the staged checklist."""
    if not actions:
        return []
    with ZipFile(path) as archive:
        body = etree.fromstring(archive.read("word/document.xml")).find(qn("w:body"))

    def cell_text(cell):
        return "".join(run.text or "" for run in cell.iter(qn("w:t")))

    def compact(text):
        return re.sub(r"\s+", "", text)

    expected = {action.action_id: action for action in actions}
    if len(expected) != len(actions):
        raise RenderingError("商务办理编号重复。")
    saved = {}
    for block, table in enumerate(body):
        if table.tag != qn("w:tbl"):
            continue
        caption = table.find(f"{qn('w:tblPr')}/{qn('w:tblCaption')}")
        if caption is None or caption.get(qn("w:val")) != "business_actions_v1":
            continue
        rows = table.findall(qn("w:tr"))
        for row_index, row in enumerate(rows[1:], 1):
            cells = [cell_text(cell) for cell in row.findall(qn("w:tc"))]
            ident = cells[0].strip() if cells else ""
            if len(cells) != 4 or ident not in expected or ident in saved:
                raise RenderingError("已保存的商务办理表行数、列或编号与来源清单不符。")
            action = expected[ident]
            task, destination, source = map(compact, cells[1:])
            required_task = [action.contact, action.instruction, *action.fields]
            task_ok = all(compact(text) and compact(text) in task for text in required_task)
            destination_ok = bool(action.destinations) and all(
                compact(text) and compact(text) in destination for text in action.destinations)
            source_ok = bool(compact(action.source_requirement)) and compact(action.source_requirement) in source
            contexts_ok = all(compact(text) and compact(text) in source for text, _ in action.source_contexts)
            locator = f"word/document.xml/body/block[{block}]/tr[{row_index}]"
            detail = {"artifact_role": "issues_docx", "business_action_id": ident,
                      "requirement_id": action.requirement_id, "source_refs": list(action.source_refs),
                      "ooxml_locator": locator, "row_index_basis": "zero_based_table_row",
                      "task_fields_present": task_ok, "destinations_present": destination_ok,
                      "source_requirement_present": source_ok, "source_contexts_present": contexts_ok}
            verified = task_ok and destination_ok and source_ok and contexts_ok
            record_decision("N6", "business_action_saved_word", ident, "verified" if verified else "unverified",
                            "saved_task_cells_match" if verified else "saved_task_cells_incomplete", **detail)
            if not verified:
                raise RenderingError(f"已保存的商务办理行缺少动作、位置或招标依据（{ident}）。")
            saved[ident] = detail
    for ident in expected.keys() - saved.keys():
        action = expected[ident]
        record_decision("N6", "business_action_saved_word", ident, "unverified", "saved_task_row_absent",
                        artifact_role="issues_docx", requirement_id=action.requirement_id,
                        source_refs=list(action.source_refs))
    if expected.keys() != saved.keys():
        raise RenderingError("待补清单遗漏已识别的商务办理行。")
    return [saved[action.action_id] for action in actions]


def _trace_word_position(document, element, rule, subject, *, text=(), bookmarks=(), **details):
    if decisions_active():
        positions = getattr(document.part, "_decision_word_positions", None)
        if positions is None:
            positions = document.part._decision_word_positions = []
        positions.append((element, rule, subject, tuple(text), tuple(bookmarks), details))


def _trace_saved_word(document, path, role):
    """Resolve decisions against the serialized document without adding OOXML markers."""
    positions = getattr(document.part, "_decision_word_positions", ())
    if not positions:
        return
    body = document.element.body
    target_names = {name for _, _, _, _, names, _ in positions for name in names}
    targets = {node.get(qn("w:name")): node.getparent() for node in body.iter(qn("w:bookmarkStart"))
               if node.get(qn("w:name")) in target_names}
    needed = {element for element, *_ in positions} | set(targets.values())
    ancestors = needed | {parent for element in needed for parent in element.iterancestors()}
    with ZipFile(path) as archive:
        saved_body = etree.fromstring(archive.read("word/document.xml")).find(qn("w:body"))
    located = {}

    def walk(original, saved, locator):
        if original.tag != saved.tag:
            return
        if original in needed:
            located[original] = saved, locator
        for index, (child, serialized) in enumerate(zip(original, saved)):
            if child in ancestors:
                name = etree.QName(child).localname if original is not body else "block"
                walk(child, serialized, f"{locator}/{name}[{index}]")

    if saved_body is not None:
        walk(body, saved_body, "word/document.xml/body")
    for element, rule, subject, expected_text, names, details in positions:
        saved, locator = located.get(element, (None, None))
        observe_text_state = details.pop("observe_text_state", False)
        serialized_text = ""
        if saved is not None and (expected_text or observe_text_state):
            serialized_text = "\n".join("".join(node.text or "" for node in paragraph.iter(qn("w:t")))
                                        for paragraph in saved.iter(qn("w:p")))
        actual_fields = ([node.text.strip() for node in saved.iter(qn("w:instrText")) if node.text]
                         if saved is not None and names else [])
        verified_targets = {}
        for name in names:
            target, position = located.get(targets.get(name), (None, None))
            if target is not None and any(node.get(qn("w:name")) == name for node in target.iter(qn("w:bookmarkStart"))):
                verified_targets[name] = {"ooxml_locator": position,
                                          "contains_drawing": next(target.iter(qn("w:drawing")), None) is not None}
        normalized = re.sub(r"\s+", "", serialized_text)
        if observe_text_state:
            details["saved_text_state"] = "unknown" if saved is None else "nonempty" if normalized else "empty"
            details["saved_field_present"] = (next(saved.iter(qn("w:instrText")), None) is not None
                                              if saved is not None else None)
        text_matches = [bool(value.strip()) and re.sub(r"\s+", "", value) in normalized for value in expected_text]
        verified = (saved is not None and all(text_matches) and len(verified_targets) == len(names)
                    and all(any(field.split()[0:2] == ["PAGEREF", name] for field in actual_fields) for name in names))
        if saved is not None and saved.tag == qn("w:tbl"):
            details["saved_row_count"] = len(saved.findall(qn("w:tr")))
            grid = saved.find(qn("w:tblGrid"))
            details["saved_column_count"] = len(grid) if grid is not None else None
        record_decision("N6", rule, subject, "verified" if verified else "unverified",
                        ("saved_ooxml_match" if expected_text or names else "saved_ooxml_location_present")
                        if verified else "saved_ooxml_evidence_missing",
                        artifact_role=role, ooxml_locator=locator, ooxml_index_basis="zero_based_child_index",
                        word_wps_page="unknown", expected_text_matches=text_matches,
                        target_bookmarks=list(names), verified_targets=verified_targets, **details)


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


_SIGNATURE_ANCHOR = re.compile(r"(?:响\s*应\s*人|投\s*标\s*人|供\s*应\s*商|应\s*答\s*人)\s*[:：]|"
                               r"(?:响\s*应\s*人|投\s*标\s*人)\s*(?:公\s*章|代\s*表\s*签\s*字|签\s*字|盖\s*章)|"
                               r"法\s*定\s*代\s*表\s*人|委\s*托\s*代\s*理\s*人|授\s*权\s*代\s*表")
_SIGNATURE_FIELD = re.compile(r"(?:地\s*址|网\s*址|电\s*话|传\s*真|邮\s*政\s*编\s*码|联\s*系\s*方\s*式)\s*[:：]")
_DATE_ONLY_LINE = re.compile(r"(?:年\s*月\s*日|日\s*期\s*[:：].*|.{0,10}年\s*\d{0,2}\s*月\s*\d{0,2}\s*日)")


def _keep_signature_cluster(paragraph, text):
    """Keep the issuer identity, signature and date on one page.

    A tender letter ends with the issuer, its representative, contact details
    and the date.  They are separate paragraphs in the original form, so Word
    may leave the seal line alone at the bottom of a page.  Chaining them keeps
    the signing block readable without moving any content.
    """
    value = " ".join((text or "").split())
    if not value:
        return
    if _DATE_ONLY_LINE.fullmatch(value):
        paragraph.paragraph_format.keep_with_next = False
    elif _SIGNATURE_ANCHOR.search(value) or _SIGNATURE_FIELD.fullmatch(value):
        paragraph.paragraph_format.keep_with_next = True


def _geometry(section, style):
    section.orientation = WD_ORIENT.PORTRAIT
    if style.page_size == "A4":
        section.page_width, section.page_height = Cm(21), Cm(29.7)
    else:
        section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = Cm(style.margin_cm)
    section.top_margin = section.bottom_margin = Cm(style.margin_cm)
    section.header_distance = Cm(style.header_cm)
    section.footer_distance = Cm(style.footer_cm)


def _switch_table_page(document, style, layout, *, empty_section=False):
    if empty_section:
        page = document.sections[-1]
    else:
        page = document.add_section(WD_SECTION_START.NEW_PAGE)
        # A normal-height empty section break can create an otherwise blank
        # page after a complete table. Keep only the required section marker.
        separator = document.paragraphs[-1].paragraph_format
        separator.space_before = separator.space_after = Pt(0)
        separator.line_spacing = Pt(1)
        separator.keep_with_next = separator.keep_together = False
    _geometry(page, style)
    if layout is not None:
        page.orientation = WD_ORIENT.LANDSCAPE
        page.page_width, page.page_height = Pt(layout.width_pt), Pt(layout.height_pt)
        # A measured page reproduces a printed form that already fills its own
        # page.  The default header/footer bands are wider than the source's, so
        # they would push the last rows onto a second page; keep only the band
        # the page number needs.
        page.header_distance = Pt(14.17)
        page.footer_distance = Pt(20)
        # The dedicated page keeps the measured source size.  When the measured
        # rows cannot fit inside the normal top/bottom margins, reserve a narrow
        # band instead of squeezing the very table the page was measured for.
        heights = tuple(getattr(layout, "row_heights_pt", ()) or ())
        table_height = sum(heights) if heights else 0
        if table_height and table_height > layout.height_pt - 2 * style.margin_cm * 28.35:
            page.top_margin = page.bottom_margin = Pt(14.17)
        grid_width = round((layout.width_pt - layout.left_margin_pt - layout.right_margin_pt) * 20)
        left_margin = round(layout.left_margin_pt * 20)
        page.left_margin = Twips(left_margin)
        page.right_margin = Twips(page.page_width.twips - left_margin - grid_width)
    _page_furniture(page, style, numbered=True)
    return layout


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
    from .prescribed_pdf_cover import render_pdf_cover
    from .source_format_rendering import source_form_fills

    if section.native_format is not None:
        from .source_format_rendering import render_native_section
        render_native_section(document, package, section, cover=True)
        return
    style = package.style
    fills = source_form_fills(package, section, cover=True)
    if render_pdf_cover(document, package, section, fills):
        record_decision("N6", "cover_rendering", section.section_id, "mounted", "verified_pdf_cover_renderer",
                        requirement_ids=section.requirement_refs)
        return
    _page_furniture(document.sections[0], style, numbered=False)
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
    _trace_word_position(document, title._p, "source_form_saved_word", f"{section.section_id}:title",
                         text=(value.strip() for _, _, value in fills.get(-1, ())), section_id=section.section_id,
                         block_index=-1, requirement_ids=section.requirement_refs, render_path="cover_title")
    for index, block in enumerate(section.blocks):
        if isinstance(block, ParagraphBlock):
            main_title = split_title and re.fullmatch(r"(?:投标|响应)文件", re.sub(r"\s+", "", block.text))
            if main_title:
                paragraph = _plain(document, block.text, style, size=26, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
            else:
                meta_size = (16 if "项目名称" in block.text else 14) if split_title else style.cover_meta_pt
                paragraph = _plain(document, "", style, size=meta_size, align=WD_ALIGN_PARAGRAPH.CENTER)
                _cover_line_runs(paragraph, block.text, fills.get(index, ()), style, meta_size)
            if fills.get(index):
                _trace_word_position(document, paragraph._p, "source_form_saved_word", f"{section.section_id}:b{index}",
                                     text=(value.strip() for _, _, value in fills[index]), section_id=section.section_id,
                                     block_index=index, render_path="cover_line")
            paragraph.paragraph_format.space_after = Pt(56 if main_title else 18)
        elif isinstance(block, TableBlock):
            _render_table(document, block.table, {item.issue_id: item for item in package.issues},
                          style, show_title=False, display_fills=fills.get(index), source_grid=True, trace_source_grid=True)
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


def _format_table(document, table, weights, style, header_rows=1, native_layout=None, *, source_grid=None,
                  source_widths_pt=(), tight_cells=False):
    page = document.sections[-1]
    width_twips = round((page.page_width - page.left_margin - page.right_margin) / 635)
    total = sum(weights)
    measured_widths = native_layout.column_widths_pt if native_layout is not None else source_widths_pt
    if measured_widths:
        width_twips = round(sum(measured_widths) * 20)
        widths = [round(width * 20) for width in measured_widths]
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
        # A dedicated page reproduces measured row heights.  Cell margins are
        # added on top of those heights by the renderer, so a measured form that
        # fills its printed page exactly grows by a few points per row and spills
        # onto a second page.  The measured page therefore keeps no extra margin.
        margin.set(qn("w:w"), "0" if native_layout is not None or tight_cells else "90")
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


_PENDING_SYMBOL = "△"


def _place_pending_markers(document, spec, pending_cells, issues, style, *, source_grid=False):
    """Mark a pending cell without letting the marker dictate the table geometry.

    A ten-column bill table has cells narrower than one ten-character marker, so
    the marker wrapped one character per line and made every row as tall as the
    marker itself.  A cell that cannot hold the marker keeps an editable blank
    plus one red symbol; the table is followed by one compact list mapping every
    symbol back to its checklist id, row and column, so the operator can still
    return to the exact cell.  Wide cells keep the inline marker unchanged.

    A prescribed source grid is measured from the printed page it must reproduce,
    so a marker that wraps onto a second line there also grows the row past the
    page break: one line stays inline, anything longer becomes the symbol.
    """
    deferred = []
    wide = len(spec.columns) >= 8
    for cell, markers, row, column in pending_cells:
        width = cell.width.pt if cell.width is not None else 0
        label = "、".join(f"【待补 {marker}】" for marker in markers)
        # Only a wide grid (a bill of quantities, a priced analysis table) trades
        # the inline marker for the symbol: those cells are narrower than one
        # marker and used to wrap it one character per line.  A narrower table
        # keeps the inline marker, where it wraps at most a couple of lines.
        lines = len(label) * (style.table_pt or 9) / max(width, 1)
        limit = 2 if wide else (1 if source_grid else float("inf"))
        if lines <= limit:
            for marker in markers:
                # The marker is written after the table geometry pass, so it sets
                # the table's own size itself instead of the body size.
                paragraph = cell.paragraphs[0]
                _font(paragraph.add_run(f"【待补 {marker}】"), name=style.font_family,
                      size=style.table_pt, bold=True, color="A80000")
            continue
        _font(cell.paragraphs[0].add_run(_PENDING_SYMBOL), name=style.font_family,
              size=style.table_pt, bold=True, color="A80000")
        deferred.append((row, column, markers))
    return deferred


def _deferred_marker_note(document, spec, deferred, style):
    """One line per table row listing the pending ids behind the red symbols."""
    header = [cell.text for cell in spec.rows[0]] if spec.rows else list(spec.columns)
    columns = list(spec.columns) if spec.header_from_columns else header
    by_row = {}
    for row, column, markers in deferred:
        by_row.setdefault(row, []).append((column, markers))
    lead = _plain(document, "本表红色△为可编辑空格，对应待补清单：", style, size=style.table_pt)
    lead.paragraph_format.space_before = Pt(3)
    for position, (row, entries) in enumerate(sorted(by_row.items())):
        name = ""
        first = spec.rows[row][0].text.strip() if spec.rows and spec.rows[row] else ""
        if 0 < len(first) <= 18 and not _PAGE_PENDING.search(first):
            name = f"「{first}」"
        paragraph = _plain(document, f"第{row + 1}行{name}：", style, size=style.table_pt)
        paragraph.paragraph_format.space_before = Pt(0)
        for index, (column, markers) in enumerate(entries):
            if index:
                _font(paragraph.add_run("；"), name=style.font_family, size=style.table_pt)
            for offset, marker in enumerate(markers):
                if offset:
                    _font(paragraph.add_run("、"), name=style.font_family, size=style.table_pt)
                # Every id stays its own red marker run: the published body check
                # compares rendered markers with issue ownership, and a symbol in
                # the cell must not hide the id it stands for.
                _font(paragraph.add_run(marker), name=style.font_family, size=style.table_pt,
                      bold=True, color="A80000")
            column_label = columns[column].strip() if column < len(columns) else f"第{column + 1}列"
            column_label = _PAGE_PENDING.sub("", column_label)[:12] or f"第{column + 1}列"
            _font(paragraph.add_run(f"（{column_label}）"), name=style.font_family, size=style.table_pt)


_TABLE_CAPTION = re.compile(
    r"^\s*表\s*[\d一二三四五六七八九十]|^\s*(?:工程名称|项目名称|标段名称|项目编号|金额单位|单位)\s*[：:]")


def _keeps_with_following_table(blocks, index):
    """A caption and its column-header preamble belong to the table below it.

    WPS (and Word before a tall first row) may otherwise leave the caption alone
    at the bottom of one page and start the table on the next, which is what put
    the bill-of-quantities caption on a page without its table.  Only a short
    caption-like paragraph followed by at most two more caption lines and then a
    table is treated this way, so ordinary prose pagination is unchanged.
    """
    text = blocks[index].text.strip()
    if text and not _TABLE_CAPTION.match(text):
        return False
    for block in blocks[index + 1:index + 4]:
        if isinstance(block, TableBlock):
            return True
        if isinstance(block, ParagraphBlock):
            if block.text.strip() and not _TABLE_CAPTION.match(block.text.strip()):
                return False
            continue
        return False
    return False


def _render_table(document, spec, issues, style, *, show_title=True, native_layout=None, source_grid=False,
                  display_fills=None, preserve_source_widths=False, paste_area=None, grouped_issue_refs=(),
                  trace_source_grid=False, tight_cells=False, compact_markers=False, suppressed_issue_refs=()):
    from .source_format_rendering import filled_form_line, render_paste_area

    display_fills = display_fills or {}
    if show_title:
        _plain(document, spec.title, style, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
    offset = int(spec.header_from_columns)
    table = document.add_table(rows=offset, cols=len(spec.columns))
    if spec.header_from_columns:
        for cell, label in zip(table.rows[0].cells, spec.columns):
            cell.text = label
    pending_cells = []
    for r, values in enumerate(spec.rows):
        row = table.add_row()
        for c, (cell, value) in enumerate(zip(row.cells, values)):
            text = filled_form_line(value.text, display_fills.get((r, c), ()))
            for issue_id in value.issue_refs:
                text = re.sub(r"【待补\s+" + re.escape(issue_id) + r"(?:\s*[:：][^】]*)?】", "", text)
            cell.text = text.strip()
            if native_layout is None:
                markers = [issue_id for issue_id in value.issue_refs
                           if issue_id not in grouped_issue_refs and issue_id not in suppressed_issue_refs]
                if markers:
                    pending_cells.append((cell, markers, r, c))
    weights = spec.column_widths or ([1, 2.4] if len(spec.columns) == 2 else [1] * len(spec.columns))
    if spec.proposal_note is not None and not spec.column_widths:
        weights = [max(5, min(22, max(len(label), sorted(len(row[index].text) for row in spec.rows)[len(spec.rows) // 2])))
                   for index, label in enumerate(spec.columns)]
    source_widths = ()
    page = document.sections[-1]
    if paste_area is not None and sum(paste_area.column_widths_pt) <= page.page_width.pt:
        source_widths = paste_area.column_widths_pt
    _format_table(document, table, weights, style, spec.repeat_header_rows, native_layout,
                  source_grid=spec if not source_widths and not preserve_source_widths and
                  (source_grid or native_layout is not None) else None, source_widths_pt=source_widths,
                  tight_cells=tight_cells)
    deferred_markers = _place_pending_markers(document, spec, pending_cells, issues, style,
                                              source_grid=compact_markers)
    for merge in spec.merges:
        anchor = table.cell(merge.row + offset, merge.column)
        paragraph_count = len(anchor.paragraphs)
        merged = anchor.merge(table.cell(merge.row + merge.row_span - 1 + offset, merge.column + merge.col_span - 1))
        # python-docx appends the covered empty cells' paragraphs. They are
        # geometry, not source content, and otherwise inflate the form's row.
        for paragraph in merged.paragraphs[paragraph_count:]:
            if not paragraph.text:
                paragraph._p.getparent().remove(paragraph._p)
    for index, row in enumerate(table.rows):
        for cell in row.cells:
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
    if paste_area is not None:
        render_paste_area(table, page, paste_area, preserve_width=bool(source_widths))
    if deferred_markers:
        _deferred_marker_note(document, spec, deferred_markers, style)
    if decisions_active() and (trace_source_grid or source_grid or native_layout is not None or preserve_source_widths or display_fills):
        _trace_word_position(document, table._tbl, "source_grid_saved_word", spec.table_id,
                             section_id=spec.section_id, source_refs=spec.source_refs, requirement_ids=spec.requirement_refs,
                             row_count=len(spec.rows), column_count=len(spec.columns), merge_count=len(spec.merges),
                             native_layout=native_layout is not None, preserve_source_widths=preserve_source_widths,
                             paste_area=paste_area is not None, grouped_issue_count=len(grouped_issue_refs))
        blank_adjacent_cells = {(r, c) for r, cells in enumerate(spec.rows) for c, cell in enumerate(cells)
                                if c > 0 and not cell.text.strip() and cells[c - 1].text.strip()
                                } if trace_source_grid or native_layout is not None else set()
        traced = set(display_fills) | blank_adjacent_cells | {(r, c) for r, cells in enumerate(spec.rows)
                                                              for c, cell in enumerate(cells) if cell.fact_refs}
        grid = table._cells if traced else ()
        width = len(spec.columns)
        for row, column in sorted(traced):
            source_cell = spec.rows[row][column]
            expected = [value.strip() for _, _, value in display_fills.get((row, column), ())]
            if not expected and source_cell.fact_refs:
                expected = [source_cell.text.strip()]
            _trace_word_position(document, grid[(row + offset) * width + column]._tc, "source_form_saved_word",
                                 f"{spec.table_id}:r{row}c{column}", text=expected, section_id=spec.section_id,
                                 table_id=spec.table_id, row=row, column=column, prebound_fact_ids=source_cell.fact_refs,
                                 issue_ids=source_cell.issue_refs, requirement_ids=spec.requirement_refs,
                                 observe_text_state=True, input_cell_empty=not source_cell.text.strip())
    return table


def _keep_table_captions(document):
    """Chain a table caption and its preamble to the table in the saved body.

    WPS ignores paragraph keep-with-next when the following table's first row is
    taller than the remaining space unless the chain reaches the table row, and
    a caption paragraph alone stays behind.  Marking the caption-like paragraphs
    directly before each table (up to three, allowing blank spacers) keeps the
    caption, the “工程名称/第 N 页” preamble and the grid on one page.
    """
    from docx.text.paragraph import Paragraph

    body = document.element.body
    for table in body.iter(qn("w:tbl")):
        previous = table.getprevious()
        for _ in range(3):
            if previous is None or previous.tag != qn("w:p"):
                break
            text = re.sub(r"\s+", "", "".join(previous.xpath(".//w:t/text()")))
            if not text:
                previous = previous.getprevious()
                continue
            if not _TABLE_CAPTION.match(text):
                break
            Paragraph(previous, document.part).paragraph_format.keep_with_next = True
            previous = previous.getprevious()


def _carry_captions_into_table_section(document):
    """Keep a caption with a table that starts on its own section page.

    A dedicated table page is a new section, and a section break always starts a
    new page.  The caption and its “工程名称/第 N 页” preamble were emitted
    before the break, so they stayed on the previous page no matter what
    keep-with-next said.  Moving them after the break puts them inside the table's
    own section, immediately above the grid.
    """
    body = document.element.body
    carrier = None
    for element in reversed(list(body)):
        if element.tag == qn("w:p") and element.xpath("./w:pPr/w:sectPr"):
            carrier = element
            break
    if carrier is None:
        return
    captions, previous = [], carrier.getprevious()
    while previous is not None and previous.tag == qn("w:p"):
        text = re.sub(r"\s+", "", "".join(previous.xpath(".//w:t/text()")))
        if text and not _TABLE_CAPTION.match(text):
            break
        captions.append(previous)
        previous = previous.getprevious()
    anchor = carrier
    for element in reversed(captions):
        element.getparent().remove(element)
        anchor.addnext(element)
        anchor = element
        # The caption rides on the measured page, so it must not push the grid
        # past the page bottom the way body spacing would: the printed page has
        # its own tight title-to-table distance.
        props = element.find(qn("w:pPr"))
        if props is None:
            props = OxmlElement("w:pPr")
            element.insert(0, props)
        spacing = props.find(qn("w:spacing"))
        if spacing is None:
            spacing = OxmlElement("w:spacing")
            props.append(spacing)
        spacing.set(qn("w:before"), "0")
        spacing.set(qn("w:after"), "0")
        spacing.set(qn("w:line"), "240")
        spacing.set(qn("w:lineRule"), "auto")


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
            record_decision("N6", "frozen_source_integrity", source.source_id, "rejected", "source_file_missing",
                            source_ref=source.source_id)
            raise RenderingError(f"source file missing: {source.source_id}")
        if file_sha256(source.path) != source.sha256:
            record_decision("N6", "frozen_source_integrity", source.source_id, "rejected", "source_hash_mismatch",
                            source_ref=source.source_id)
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
    stripped = title.strip()
    contract_clause = (level >= 2 and len(stripped) > 28 and re.search(r"[。；;，,]", stripped)
                       and re.match(r"^[（(]\d+[）)]\s*(?:甲方|乙方|发包人|承包人)"
                                    r"[^。；;，,]{0,12}?(?:应(?![急用答对变力届聘诉])|须|必须|不得|有权|有义务)",
                                    stripped))
    if (table_header_heading(title) or key in REVIEW_ONLY_HEADINGS or "原文与待核事项" in key or
            any(format_key(parent) in REVIEW_ONLY_HEADINGS for parent in parents) or key == "补充响应内容" or
            contract_clause):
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
_PERFORMANCE_AMOUNT_UNIT = re.compile(r"[（(](?:人民币)?(万元|元)[）)]$")


def _performance_card_field(text):
    label = re.sub(r"\s+", "", text).rstrip("：:")
    return _PERFORMANCE_CARD_FIELDS.get(_PERFORMANCE_AMOUNT_UNIT.sub("", label))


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


def _performance_card_layouts(package, sections, sources, summaries=None):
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
        summary_present = bool(summaries and summaries.get(section.section_id))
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


def _performance_values(package, proof_sources, *, field_for=_performance_card_field, price_unit=None):
    values = {}
    for fact in package.facts:
        if ((field := field_for(fact.label)) is None or not set(fact.source_refs) <= proof_sources or
                re.search(r"待(?:经办)?(?:补|核|确认|填)|[\r\n\t]", fact.value) or whole_cell_slot(fact.value)):
            continue
        if field == "price" and price_unit:
            value_unit = re.search(r"(万元|元)$", fact.value)
            label_unit = _PERFORMANCE_AMOUNT_UNIT.search(re.sub(r"\s+", "", fact.label).rstrip("：:"))
            units = {match[1] for match in (value_unit, label_unit) if match}
            if units != {price_unit}:
                continue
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
            value = _performance_project_name(values, title)
        elif field == "attachment":
            value = index
        refs = rows[r][c].issue_refs if number == 1 else []
        rows[r][c] = rows[r][c].model_copy(update={"text": value, "issue_refs": refs})
    return table.model_copy(update={"rows": rows})


_PERFORMANCE_SUMMARY_EXCLUDED = re.compile(
    r"报价|工程量清单|施工(?:计划|进度)|进度计划|拟(?:派|投入|实施)|正在施工|在建|新承接|未完成|偏离|评审|无需|免交"
)
_PERFORMANCE_SUMMARY_OTHER_FIELDS = {"项目负责人": "leader", "服务地点": "location", "服务日期": "service_date"}
_PERFORMANCE_ATTACHMENT_INDEX = re.compile(r"(?:(?:对应)?附件|(?:相关|业绩)?证明(?:材料|文件)?|佐证材料)索引")
_PERFORMANCE_SUMMARY_PROOF = re.compile(r"附件(?:页码)?|(?:相关|业绩)?证明(?:材料|文件|页码)?|佐证材料|(?:对应)?页码|索引")
_PERFORMANCE_SEQUENCE = re.compile(r"\d+|[一二三四五六七八九十]+")
_PERFORMANCE_SUMMARY_LIMIT = re.compile(
    r"(?:^|[\n。；;])\s*(?:本表(?:所列|填报)?(?:业绩|项目|行数)?|(?:类似(?:项目|工程))?业绩(?:项目|条目)?(?:数量)?)"
    r"\s*[：:]?\s*(?:最多|至多|限(?:填报?|报|列)|只(?:填报?|报|列)|不(?:得)?超过)\s*"
    r"(?:填报|填写|列出)?\s*(\d{1,3}|[零一二三四五六七八九十两]{1,3})\s*[项个组条宗行]"
    r"(?!\s*(?:证明|材料|附件|原件|复印件))"
)
_PERFORMANCE_NUMERALS = "零一二三四五六七八九"


def _performance_summary_title(text):
    title = re.sub(r"\s+", "", text)
    return bool(_PERFORMANCE_SECTION.search(title) and not _PERFORMANCE_SUMMARY_EXCLUDED.search(title) and
                re.search(r"业绩表|统计表|一览表|汇总表|情况表|清单", title))


def _performance_project_name(values, title):
    if "project" in values and "原件待经办核对" not in title:
        return values["project"]
    return title if "原件待经办核对" in title else f"{title} {_CARD_PENDING}"


def _performance_summary_field(text):
    label = re.sub(r"\s+", "", text).rstrip("：:")
    return _PERFORMANCE_SUMMARY_OTHER_FIELDS.get(label) or _performance_card_field(label)


def _performance_summary_columns(spec):
    if len(spec.columns) < 3 or spec.proposal_note is not None or _PERFORMANCE_SUMMARY_EXCLUDED.search(spec.title):
        return None
    offset = 0 if spec.header_from_columns else max(1, spec.repeat_header_rows)
    headers = [spec.columns] if spec.header_from_columns else [[cell.text for cell in row] for row in spec.rows[:offset]]
    labels, columns = {}, {}
    for header in headers:
        for col, name in enumerate(header):
            label = re.sub(r"\s+", "", name).rstrip("：:")
            if re.search(r"报价|单价|计量单位|工程量|计划(?:开工|完工|竣工|工期|进度)|税率", label):
                return None
            if label == "序号":
                field = "sequence"
            elif _PERFORMANCE_ATTACHMENT_INDEX.fullmatch(label) or _PERFORMANCE_SUMMARY_PROOF.fullmatch(label):
                field = "proof"
            else:
                field = _performance_summary_field(label)
            if field is None:
                continue
            if (field in columns and columns[field] != col) or (col in labels and labels[col] != (field, label)):
                return None
            columns[field], labels[col] = col, (field, label)
    if not {"sequence", "project"} <= columns.keys() or len(columns) < 3:
        return None
    return offset, columns, labels, headers


def _performance_summary_rendering(spec, summaries, package, *, allow_extension=False, completed=None):
    from .models import TableCell

    plan = summaries.get(spec.table_id) if summaries else None
    if plan is None:
        return spec, {}, 0
    groups, limit = plan
    offset, columns, labels, _ = _performance_summary_columns(spec)
    sequence = columns["sequence"]
    body = spec.rows[offset:]
    if any(merge.row + merge.row_span > offset for merge in spec.merges) or any(
            cell.fact_refs or (not whole_cell_slot(_PAGE_PENDING.sub("", cell.text)) and not (
                c == sequence and _PERFORMANCE_SEQUENCE.fullmatch(cell.text.strip())))
            for row in body for c, cell in enumerate(row)):
        return spec, {}, len(groups)
    scheduled = groups if limit is None else groups[:limit]
    extra_count = len(scheduled) - len(body)
    if extra_count > 0 and body and allow_extension and all(
            whole_cell_slot(_PAGE_PENDING.sub("", row[sequence].text)) or row[sequence].text.strip() == str(number)
            for number, row in enumerate(body, 1)):
        extra = [[TableCell() for _ in spec.columns] for _ in range(extra_count)]
        spec = spec.model_copy(update={"rows": [*spec.rows, *extra]})
        body = spec.rows[offset:]
    price_unit = _PERFORMANCE_AMOUNT_UNIT.search(labels[columns["price"]][1]) if "price" in columns else None
    fills = {}
    for row_index, (row, (number, attachment)) in enumerate(zip(body, scheduled), offset):
        title, index = _performance_proof_label(attachment, package, number)
        owned, unrelated = _performance_proof_refs(attachment, package)
        verified = {source.source_id for source in package.sources if source.source_id in owned - unrelated
                    and source.provenance in {"original", "user_authorized_fact"}}
        facts = _performance_values(package, verified, field_for=_performance_summary_field,
                                    price_unit=price_unit[1] if price_unit else None)
        values = {col: facts.get(field, _CARD_PENDING) for field, col in columns.items()}
        if _PERFORMANCE_SEQUENCE.fullmatch(row[sequence].text.strip()):
            values.pop(sequence)
        else:
            values[sequence] = str(row_index - offset + 1)
        values[columns["project"]] = _performance_project_name(facts, title)
        if "proof" in columns:
            values[columns["proof"]] = index
        else:
            values[columns["project"]] += "\n" + index
        for col, value in values.items():
            if value != row[col].text:
                fills[row_index, col] = [(0, len(row[col].text), value)]
                if completed is None or not row[col].issue_refs or not whole_cell_slot(row[col].text):
                    continue
                if col == sequence:
                    completed[row_index, col] = None
                elif (col == columns.get("proof") and number == row_index - offset + 1 and
                      _PERFORMANCE_ATTACHMENT_INDEX.fullmatch(labels[col][1])):
                    completed[row_index, col] = attachment
    return spec, fills, len(groups) - min(len(body), len(scheduled))


def _performance_summary_overflow(document, style, count):
    _plain(document, f"本表以外另附 {count} 组业绩证明，详见本节后附材料。", style, size=style.table_pt)


def _performance_summary_requirement(text, headers):
    """Accept a table caption followed by the same complete quoted header."""
    # The source TSV can contain physical wrap breaks inside individual cells.
    # Permit those breaks between known characters while keeping every tab boundary.
    space = r"[^\S\t]*"
    def cell_pattern(label):
        characters = [re.escape(char) for char in label if not char.isspace()]
        return space + space.join(characters) + space if characters else space

    header = re.compile(r"\n".join(r"\t".join(map(cell_pattern, row)) for row in headers) + r"(?=\n|$)")
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "\t" not in line and len(line) <= 100 and _performance_summary_title(line):
            if header.match("\n".join(lines[index + 1:])):
                return True
    return False


def _performance_summary_requirement_source(table, requirement, sources):
    for table_ref in table.source_refs:
        table_source = sources[table_ref]
        table_anchor = table_source.locator.split(";", 1)[0].strip()
        for requirement_ref in requirement.source_refs:
            source = sources[requirement_ref]
            if source.kind != "tender" or (source.path, source.sha256) != (table_source.path, table_source.sha256):
                continue
            anchor, *parts = [part.strip() for part in source.locator.split(";")]
            if table_anchor == anchor or f"through={table_anchor}" in parts:
                return True
    return False


def _performance_summary_limit(texts):
    limits = []
    for text in texts:
        for raw in _PERFORMANCE_SUMMARY_LIMIT.findall(text):
            if raw.isdecimal():
                limits.append(int(raw))
                continue
            tens, separator, ones = raw.replace("两", "二").partition("十")
            if not separator:
                limits.append(_PERFORMANCE_NUMERALS.find(tens) if len(tens) == 1 else 0)
            elif len(tens) <= 1 and len(ones) <= 1 and "十" not in ones:
                limits.append(10 * (_PERFORMANCE_NUMERALS.index(tens) if tens else 1) +
                              (_PERFORMANCE_NUMERALS.index(ones) if ones else 0))
            else:
                limits.append(0)
    return min(limits, default=None)


def _performance_summary_groups(package, sections, sources):
    attachments = {item.attachment_id: item for item in package.attachments}
    requirements = {item.requirement_id: item for item in package.requirements}
    summaries = {}
    for section in sections:
        if section.document_role != "response" or _PERFORMANCE_SUMMARY_EXCLUDED.search(section.title):
            continue
        groups = {}
        for index, block in enumerate(section.blocks):
            if not isinstance(block, AttachmentBlock):
                continue
            attachment = attachments[block.attachment_id]
            if (_performance_attachment(attachment, sources) and
                    not any(sources[ref].synthetic for ref in attachment.source_refs)):
                groups.setdefault(_attachment_group(attachment), []).append((index, attachment))
        if not groups:
            continue
        for index, block in enumerate(section.blocks):
            if not isinstance(block, TableBlock):
                continue
            table = block.table
            layout = _performance_summary_columns(table)
            if not layout or not all(sources[ref].kind == "tender" and sources[ref].provenance in {"original", "synthetic"}
                                     for ref in table.source_refs):
                continue
            refs = set(table.requirement_refs) & set(section.requirement_refs)
            bound = {ref for ref in refs if _performance_summary_requirement_source(table, requirements[ref], sources)}
            quoted = {ref for ref in bound if requirements[ref].response_mode in {"table", "fixed_text"} and
                      _performance_summary_requirement(requirements[ref].text, layout[3])}
            if not _performance_summary_title(table.title) and not (quoted and format_key(table.title) == format_key(section.title)):
                continue
            eligible = []
            for number, pages in enumerate(groups.values(), 1):
                first = pages[0][1]
                if (len(pages) == first.page_count and all(position > index and
                        set(page.requirement_refs) & (quoted or refs) for position, page in pages)):
                    eligible.append((number, first))
            if eligible:
                limit = _performance_summary_limit(requirements[ref].text for ref in bound)
                summaries.setdefault(section.section_id, {})[table.table_id] = eligible, limit
    return summaries


def _completed_performance_slots(package, sections, summaries, cards):
    if not summaries:
        return {}
    issues = {item.issue_id: item for item in package.issues}
    attachments = {item.attachment_id: item for item in package.attachments}
    resolved = {}
    for section in sections:
        section_summaries = summaries.get(section.section_id)
        if not section_summaries:
            continue
        card = cards.get(section.section_id)
        pages = {}
        for block in section.blocks:
            if isinstance(block, AttachmentBlock):
                page = attachments[block.attachment_id]
                pages.setdefault(_attachment_group(page), []).append(page.page_index)
        for block in section.blocks:
            if not isinstance(block, TableBlock) or (card and block.table.table_id == card[0].table_id):
                continue
            spec = block.table
            if spec.table_id not in section_summaries:
                continue
            completed = {}
            # Any extra rows added during display have no issue references in the frozen table.
            _performance_summary_rendering(spec, section_summaries, package, completed=completed)
            for (row, col), proof in completed.items():
                if proof and pages[_attachment_group(proof)] != list(range(1, proof.page_count + 1)):
                    continue
                # The prescribed-table planner gives its individual blank cells this issue contract.
                # Other issues can cite the same cell while still needing an original or an action.
                title = f"{spec.title}原表第{row + 1 + int(spec.header_from_columns)}行第{col + 1}列待填写"
                refs = {issue.issue_id for ref in spec.rows[row][col].issue_refs if
                        (issue := issues[ref]).title == title and issue.section_id == section.section_id and
                        issue.severity == "missing" and set(issue.requirement_refs) == set(spec.requirement_refs) and
                        issue.reason in {"原表空白格无唯一、允许使用的明确事实值。", "原表字段与空白格的对应建议未通过原文标签校验。"} and
                        issue.action == "补充本项目明确输入；保持原表标签、单位和行列结构。"}
                if refs:
                    resolved[spec.table_id, row, col] = refs
    return resolved


_RECORD_NAME_COLUMNS = {"记录名称", "表单名称", "记录/交接事项"}
_RECORD_FIELDS_COLUMNS = {"必填字段", "记录字段", "填写字段", "采集字段"}
_RECORD_USE_COLUMNS = {"记录用途", "填写用途", "填写要求", "填报要求", "填写与交接", "交付去向与放行条件"}
_RECORD_COMPANIONS = re.compile(
    r"(?:^|[，。；：！？,;:])(?:同时|另外|另|并)?配套(?:使用|编制|填写|填报|设置|建立)?([^，。；：！？,;:\n]+)"
)
_RECORD_ACTION = re.compile(
    r"(?:^|[，。；：！？,;:])(?:逐项|现场|当场|按[^，。；：！？,;:]+)?"
    r"(?:填写|填报|填录|填入|登记|录入|记录于|记入|移交|签收|归档|继续跟踪|"
    r"随[^，。；：！？,;:]+(?:归档|移交)|经[^，。；：！？,;:]+(?:确认|复核)后[^，。；：！？,;:]*(?:归档|移交|跟踪))"
)
_RECORD_UNRELATED_SCOPE = re.compile(r"评分|评审|评标|履约事项|履约管理|履约待核|合同条款|合同履约|合同附件")
_SOURCE_RECORD_NAME = re.compile(
    r"(?:^|[，。；：！？,;:])(?:应|须|需|必须)?(?:现场|逐项)?(?:填写|填报|填录|填入|记录于)《([^《》]+)》"
)
_PRESCRIBED_RECORD_FORMAT = re.compile(
    r"(?:按(?:照)?|依(?:据|照)|参照|采用|使用)[^。；;]{0,12}(?:附件|附表)[^。；;]{0,20}(?:格式|表式|样式|模板)"
    r"|(?:格式|表式|样式|模板)(?:应)?(?:见|详见|按|以)[^。；;]{0,12}(?:附件|附表)"
    r"|(?:按(?:照)?|依(?:据|照))[^。；;]{0,12}(?:附件|附表)[^。；;]{0,12}(?:填写|填报|填制)"
)
_WRITTEN_RECORD_USE = re.compile(
    r"(?:填写|填报|填入|登记于|记录于)《([^《》]{2,30})》|《([^《》]{2,30})》(现场|逐项|实施时)?(?:填写|填报|填录)"
)
_WRITTEN_RECORD_FIELDS = re.compile(r"(?:^|[。；，:：])(?:该表)?字段(?:至少)?(?:包括|为)[：:]?([^。；，！？,;\n]+)")
_RECORD_FIELD_BRIDGE = re.compile(r"(?:[，。；](?:保持|确保|不得|应保留)[^《》表、。；，]{1,25}){0,3}")
_RECORD_GUIDE = re.compile(r"按(?:照)?《([^《》]{2,36}(?:手册|作业指导书|作业规程))》")


def _record_name(text):
    return re.sub(r"\s+", "", text).removesuffix("（拟用样表）").strip("《》")


def _record_scopes(section, parent_titles):
    """Keep proposal text and guidance tables within their own heading range."""
    headings = []
    blocks = []
    for block in section.blocks:
        if not isinstance(block, HeadingBlock):
            blocks.append(block)
            continue
        if blocks:
            yield (*parent_titles, section.title, *(heading.text for heading in headings)), blocks
        while headings and headings[-1].level >= block.level:
            headings.pop()
        headings.append(block)
        blocks = []
    if blocks:
        yield (*parent_titles, section.title, *(heading.text for heading in headings)), blocks


def _companion_record_refs(blocks):
    companions = {}
    for block in blocks:
        if not isinstance(block, ParagraphBlock) or block.content_role != "proposal" or block.fact_refs or block.issue_refs:
            continue
        for names in _RECORD_COMPANIONS.findall(block.text):
            for item in re.split(r"、(?![^《]*》)", names):
                parts = re.split(r"[及和与](?![^《]*》)", item)
                # An unquoted conjunction can be part of the name. It only
                # joins entries when each side is itself a complete title.
                if not all(re.search(r"(?:表|表单|记录|清单|台账|单|报告)$", _record_name(part)) for part in parts):
                    parts = [item]
                for part in parts:
                    companions.setdefault(_record_name(part), []).append(block)
    return companions


def _record_sample_tables(section, requirements, sources, prescribed_names, existing_names, parent_titles):
    """Project named record rosters without adding facts or modifying the frozen package."""
    if section.document_role != "response":
        return
    existing_titles = {_record_name(block.table.title) for block in section.blocks if isinstance(block, TableBlock)}
    source_forms = {}
    auxiliary_sources = {}
    for requirement in requirements:
        key = requirement.requirement_id
        if key not in section.requirement_refs or requirement.category != "technical" or requirement.response_mode != "writing":
            continue
        text = re.sub(r"\s+", "", requirement.text)
        tender_refs = {ref for ref in requirement.source_refs
                       if sources[ref].kind == "tender" and sources[ref].provenance in {"original", "synthetic"}}
        if not tender_refs:
            continue
        prescribed = _PRESCRIBED_RECORD_FORMAT.search(text)
        names = _SOURCE_RECORD_NAME.findall(text)
        if names and not prescribed:
            source_forms[key] = (names, tender_refs)
        if not prescribed and not requirement.evaluation_category and not evaluation_category(text[:45]):
            auxiliary_sources[key] = tender_refs

    candidates = {}
    for scope_index, (headings, blocks) in enumerate(_record_scopes(section, parent_titles)):
        companions = {} if any(_RECORD_UNRELATED_SCOPE.search(title) for title in headings) else _companion_record_refs(blocks)
        for block in blocks:
            if not isinstance(block, TableBlock):
                continue
            spec = block.table
            if spec.proposal_note is None or spec.merges or not spec.header_from_columns:
                continue
            labels = [label.replace("／", "/") for label in spec.columns]
            names = [i for i, label in enumerate(labels) if label in _RECORD_NAME_COLUMNS]
            fields = [i for i, label in enumerate(labels) if label in _RECORD_FIELDS_COLUMNS]
            uses = [i for i, label in enumerate(labels) if label in _RECORD_USE_COLUMNS]
            if len(names) != 1 or len(fields) != 1:
                continue
            for row_index, row in enumerate(spec.rows, 1):
                name_cell, fields_cell = row[names[0]], row[fields[0]]
                name = name_cell.text.strip()
                name_key = _record_name(name)
                if not name_key or name_key in prescribed_names or name_key in existing_titles:
                    continue
                matching = {req: refs.intersection(spec.source_refs) for req, (titles, refs) in source_forms.items()
                            if req in spec.requirement_refs and name_key in titles}
                matching = {req: refs for req, refs in matching.items() if refs}
                auxiliary = not matching
                explicit_use = True
                if auxiliary:
                    if (not spec.proposal_note or name_key in existing_names or name_key not in companions or
                            not set(spec.requirement_refs).issubset(auxiliary_sources) or
                            any(_RECORD_UNRELATED_SCOPE.search(label) for label in [spec.title, *labels])):
                        continue
                    explicit_use = (len(uses) == 1 and not row[uses[0]].issue_refs and not row[uses[0]].fact_refs and
                                    bool(_RECORD_ACTION.search(row[uses[0]].text)))
                    for paragraph in companions[name_key]:
                        for req in spec.requirement_refs:
                            refs = auxiliary_sources[req].intersection(spec.source_refs, paragraph.source_refs)
                            if req in paragraph.requirement_refs and refs:
                                matching.setdefault(req, set()).update(refs)
                if not matching:
                    continue
                columns = [label.strip() for label in re.split(r"[、，,]", fields_cell.text)]
                valid = (explicit_use and 2 <= len(columns) <= 8 and len(set(columns)) == len(columns) and
                         all(len(label) <= 12 and label.isalpha() for label in columns) and
                         all(not cell.fact_refs and not cell.issue_refs for cell in (name_cell, fields_cell)))
                sample = TableSpec(
                    table_id=f"{spec.table_id}-RECORD-{row_index}", section_id=section.section_id,
                    title=f"{name_key if auxiliary else name}（拟用样表）", columns=columns,
                    rows=[[TableCell() for _ in columns] for _ in range(2)],
                    requirement_refs=list(matching), source_refs=sorted(set().union(*matching.values())),
                    column_widths=[max(5, len(label) + 1) for label in columns],
                ) if valid else None
                candidates.setdefault(name_key, []).append((scope_index, spec.table_id, sample, auxiliary))

    for name_key, group in candidates.items():
        scope, table_id, sample, auxiliary = group[0]
        if sample is None or any(other is None or extra != auxiliary or (auxiliary and other_scope != scope) or
               (other.columns, other.requirement_refs, other.source_refs) !=
               (sample.columns, sample.requirement_refs, sample.source_refs)
               for other_scope, _, other, extra in group):
            yield name_key, table_id, None, auxiliary
        else:
            yield name_key, table_id, sample, auxiliary


def _native_section_remainder(section):
    count = sum(len(element.fixed_indices) if element.kind == "paragraph" else 1
                for element in section.native_format.elements)
    return [block for block in section.blocks[count:] if not isinstance(block, IssueBlock)]


def _bid_record_samples(sections, requirements, sources):
    tables = [block.table for section in sections for block in section.blocks if isinstance(block, TableBlock)]
    existing_names = {_record_name(table.title) for table in tables}
    prescribed_names = {_record_name(table.title) for table in tables if table.proposal_note is None}
    for requirement in requirements:
        text = re.sub(r"\s+", "", requirement.text)
        if requirement.response_mode == "table" or _PRESCRIBED_RECORD_FORMAT.search(text):
            prescribed_names.update(re.findall(r"《([^《》]+)》", text))

    by_name = {}
    parents = []
    for section in sections:
        while parents and parents[-1].level >= section.level:
            parents.pop()
        parent_titles = [parent.title for parent in parents]
        parents.append(section)
        if section.native_format is not None:
            section = section.model_copy(update={"blocks": _native_section_remainder(section)})
        for name, table_id, sample, auxiliary in _record_sample_tables(
                section, requirements, sources, prescribed_names, existing_names, parent_titles):
            by_name.setdefault(name, []).append((table_id, sample, auxiliary))

    result = {}
    for group in by_name.values():
        for table_id, sample, auxiliary in group:
            if sample is not None and (not auxiliary or len(group) == 1):
                result.setdefault(table_id, []).append((sample, auxiliary))
    return result


def _written_record_fields(paragraph):
    text = re.sub(r"\s+", "", paragraph)
    matches = set()
    for mention in _WRITTEN_RECORD_USE.finditer(text):
        name = mention[1] or mention[2]
        if not re.fullmatch(r"[\u3400-\u9fff]{2,30}(?:表|表单|记录|清单|台账)", name):
            continue
        if re.search(r"(?:无需|不需要?|不必|不要|不得|禁止|暂不)(?:现场|逐项)?$", text[max(0, mention.start() - 8):mention.start()]):
            continue
        tail = text[mention.end():mention.end() + 500]
        fields = _WRITTEN_RECORD_FIELDS.search(tail)
        if fields is None or not _RECORD_FIELD_BRIDGE.fullmatch(tail[:fields.start()]):
            continue
        labels = fields[1].split("、")
        # A final conjunction closes the enumeration. Internal paired labels
        # such as measurement/value or equipment name/identity stay intact.
        if len(labels) > 1 and labels[-1].count("和") == 1:
            labels[-1:] = labels[-1].split("和")
        if (2 <= len(labels) <= 20 and len(labels) == len(set(labels))
                and all(re.fullmatch(r"[\u3400-\u9fff]{2,18}", label) and not re.fullmatch(
                    r"[零一二三四五六七八九十百千万]+(?:天|次|项|人|秒|度|米|月|号)", label) for label in labels)):
            matches.add((name, tuple(labels)))
    return matches


def _written_bid_record_samples(sections, requirements, sources, existing_samples):
    """Use a named native requirement and a same-task narrative field declaration."""
    from hashlib import sha256

    used_names = {_record_name(block.table.title) for section in sections for block in section.blocks
                  if isinstance(block, TableBlock)}
    used_names.update(_record_name(sample.title) for choices in existing_samples.values() for sample, _ in choices)
    definitions = {}
    for requirement in requirements:
        text = re.sub(r"\s+", "", requirement.text)
        if requirement.response_mode == "table" or _PRESCRIBED_RECORD_FORMAT.search(text):
            used_names.update(re.findall(r"《([^《》]+)》", text))
            continue
        if requirement.category != "technical" or requirement.response_mode != "writing":
            continue
        names = _SOURCE_RECORD_NAME.findall(text)
        digest = sha256(requirement.text.encode()).hexdigest()
        refs = [ref for ref in requirement.source_refs if (source := sources[ref]).kind == "tender"
                and source.provenance in {"original", "synthetic"}
                and re.search(r"(?:^|;\s*)quote_sha256=" + digest + r"(?=;|$)", source.locator)]
        if names and refs:
            definitions[requirement.requirement_id] = (names, refs, tuple(dict.fromkeys(_RECORD_GUIDE.findall(text))))

    candidates = {}
    parents = []
    for section in sections:
        while parents and parents[-1].level >= section.level:
            parents.pop()
        parents.append(section)
        if section.document_role != "response" or any(_RECORD_UNRELATED_SCOPE.search(item.title) for item in parents):
            continue
        headings = []
        indices = {id(block): index for index, block in enumerate(section.blocks)}
        blocks = _native_section_remainder(section) if section.native_format else section.blocks
        for block in blocks:
            index = indices[id(block)]
            if isinstance(block, HeadingBlock):
                while headings and headings[-1][1].level >= block.level:
                    headings.pop()
                headings.append((index, block))
                continue
            if (not isinstance(block, ParagraphBlock) or block.content_role != "proposal" or block.fact_refs or block.issue_refs
                    or len(block.requirement_refs) != 1 or any(_RECORD_UNRELATED_SCOPE.search(b.text) for _, b in headings)):
                continue
            rid, = block.requirement_refs
            if rid not in definitions or rid not in section.requirement_refs:
                continue
            names, refs, guides = definitions[rid]
            matches = [ref for ref in refs if ref in block.source_refs]
            if not matches:
                continue
            # A descendant heading belongs to the same first scoped task. Go
            # no further than this exact section, heading branch and requirement.
            branch = next((position for position, h in headings if rid in h.requirement_refs), None)
            for name, fields in _written_record_fields(block.text):
                if name in names and name not in used_names:
                    candidates.setdefault(name, []).append(
                        (section.section_id, branch, rid, index, block, matches, guides, fields))

    rendered, evidence = {}, []
    for name, choices in candidates.items():
        if len({item[:3] for item in choices}) != 1:
            continue
        section_id, _, rid, index, block, refs, guides, fields = min(choices, key=lambda item: (-len(item[-1]), item[3]))
        # Identical and ordered subset restatements cannot drop fields from a
        # complete declaration. Disagreement retains the existing source text.
        if any(tuple(field for field in fields if field in other) != other for *_, other in choices):
            continue
        rows = [[TableCell(text=field), TableCell()] for field in fields]
        if len(rows) % 2:
            rows.append([TableCell(), TableCell()])
        data_rows = [left + right for left, right in zip(rows[::2], rows[1::2], strict=True)]
        sample = TableSpec(table_id=f"{section_id}-WRITTEN-RECORD-{index}", section_id=section_id,
                           title=f"{name}（拟用样表）", columns=["拟定字段", "实际填写"] * 2,
                           rows=data_rows, requirement_refs=[rid], source_refs=refs,
                           column_widths=[1, 1.35, 1, 1.35])
        context = "实施时按采购人确认表式和现场数据填写。"
        if guides:
            titles = "、".join(f"《{guide}》" for guide in guides)
            context = f"实施前向采购人核对{titles}及是否另有专表，必要时索取。" + context
        rendered.setdefault(id(block), []).append((sample, context))
        evidence.append({"table_id": sample.table_id, "title": sample.title, "section_id": section_id,
                         "proposal_block_index": index, "proposal_sha256": sha256(block.text.encode()).hexdigest(),
                         "source_refs": refs, "requirement_id": rid, "fields": list(fields),
                         "record_values": "pending_site_input"})
    return rendered, evidence


def _keep_written_record_together(document, table, title, note, style):
    """Keep a compact editable form and its exact instructions on one page."""
    from math import ceil

    page = document.sections[-1]
    width = page.page_width.pt - page.left_margin.pt - page.right_margin.pt
    height = page.page_height.pt - page.top_margin.pt - page.bottom_margin.pt

    def lines(text, width_pt, size_pt):
        characters = max(1, int(width_pt / size_pt))
        return sum(ceil(max(1, len(line)) / characters) for line in text.split("\n"))

    # A whole CJK glyph per character and the physical cell padding make the
    # estimate conservative. Keep ordinary row breaks when the form is tall.
    line_height = max(20, style.table_pt * style.body_line_spacing)
    grid_height = sum(max(row.height.pt if row.height else 0, 10 + line_height * max(
        lines(cell.text, cell.width.pt - 9, style.table_pt) for cell in row.cells)) for row in table.rows)
    context_height = 18 + line_height * lines(title, width, style.body_pt)
    if note is not None:
        context_height += line_height * lines(note.text, width, style.table_pt)
    if grid_height + context_height > height:
        return
    for row in table.rows if note is not None else list(table.rows)[:-1]:
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.keep_with_next = True
    if note is not None:
        # The shared renderer puts a short spacer between the grid and the note.
        spacer = table._tbl.getnext()
        spacer.get_or_add_pPr().get_or_add_keepNext().val = True
        note.paragraph_format.keep_together = True


def _render_inspection_records(document, group, issues, style):
    if flow := group.flow_table():
        table = _render_table(document, flow, issues, style)
        for row in table.rows:
            for i in range(1, len(row.cells), 2):
                cell = row.cells[i]
                borders = OxmlElement("w:tcBorders")
                for edge in ("top", "left", "bottom", "right"):
                    border = OxmlElement(f"w:{edge}")
                    border.set(qn("w:val"), "nil")
                    borders.append(border)
                cell._tc.get_or_add_tcPr().append(borders)
    _plain(document, "分对象检查记录（拟用）", style, bold=True,
           align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
    _plain(document, f"按采购人确认的表式、检查条件和判据执行，按对象填写后归入《{group.main_record}》。"
                     "出现异常时按相应对象记录中的条件办理。",
           style, size=style.table_pt, keep_next=True)
    for spec, evidence in zip(group.records, group.evidence, strict=True):
        table = _render_table(document, spec, issues, style)
        for row in list(table.rows)[1:-1]:
            row.height, row.height_rule = Pt(25), WD_ROW_HEIGHT_RULE.AT_LEAST
        description = OxmlElement("w:tblDescription")
        description.set(qn("w:val"), "本节拟用分对象记录。方法、字段、异常去向见 "
                        f"{evidence['proposal_table_id']} 第 {evidence['proposal_row']} 行。采购依据 "
                        + "、".join([*spec.requirement_refs, *spec.source_refs]))
        table._tbl.tblPr.append(description)
        _keep_written_record_together(document, table, spec.title, None, style)


def _insert_tax_slots(package):
    """Give the VAT amount an editable place beside a form that only has totals.

    A prescribed quote form may ask for the tax-exclusive and tax-inclusive
    totals only, while the pricing clause requires the bidder to state the VAT
    amount as well.  The original grid keeps both of its amount slots untouched;
    one clearly attributed, editable tax line is added after the grid so the
    required figure has a place to be written.
    """
    wanted = next((requirement for requirement in package.requirements
                   if re.search(r"增值税税额|增值税额|税额", requirement.text)
                   and re.search(r"列明|注明|填写|单列|包括", requirement.text)), None)
    if wanted is None:
        return package
    changed = False
    sections = []
    for section in package.sections:
        blocks, insert_at = list(section.blocks), None
        for index, block in enumerate(blocks):
            if not isinstance(block, TableBlock):
                continue
            title = f"{block.table.title} {section.title}"
            # The main quote form carries the bidder's headline price; a detail
            # or summary sheet repeats parts of it and takes no second tax line.
            if re.search(r"分项|明细|分析|汇总", title) or not re.search(r"报价|价格", title):
                continue
            grid = " ".join(cell.text for row in block.table.rows for cell in row)
            if not (re.search(r"含增值税|含税", grid) and re.search(r"不(?:包含|含)增值税|不含税", grid)):
                continue
            if re.search(r"税额|税金", grid):
                continue
            insert_at = index + 1
        if insert_at is not None:
            line = "增值税税额（按采购报价要求单列）：（大写）＿＿＿＿＿＿＿＿元；（小写）＿＿＿＿＿＿元。"
            blocks.insert(insert_at, ParagraphBlock(kind="paragraph", text=line,
                                                    requirement_refs=(wanted.requirement_id,)))
            changed = True
        sections.append(section.model_copy(update={"blocks": blocks}))
    if not changed:
        return package
    if decisions_active():
        record_decision("N6", "tax_slot_insertion", wanted.requirement_id, "inserted", "vat_amount_slot_missing",
                        requirement_ids=[wanted.requirement_id])
    return package.model_copy(update={"sections": sections})


def _render_section_content(document, package, section, *, seen_attachment_groups=None,
                            generated_headings=None, index_tables=None, index_headings=None, parent_title="",
                            diagrams=(), performance_cards=None, performance_summary_groups=(),
                            landscape_tables=None, table_page=None, paste_areas=None, signing_lines=None,
                            record_samples=None, written_record_samples=None, inspection_records=None, index_proofs=None,
                            quote_samples=None, quote_values=None, quote_seal=None, platform_copy=False,
                            inline_outline=None, quiet_outline=False, mounted_letter_terms=None, quotation_worksheets=None):
    """Render the same editable content in its declared destination document."""
    from .commitment_notice_rendering import inline_confirmation_issue
    from .review_index_targets import FilledLetterTerm
    from .source_format_rendering import filled_form_line, render_issuer_quote_seal, render_signing_line, source_form_fills

    style = package.style
    issues = {issue.issue_id: issue for issue in package.issues}
    attachments = {item.attachment_id: item for item in package.attachments}
    # A section that prints a tender's own fixed form reproduces that page: its
    # declaration lines keep the printed form's tight spacing and its grid keeps
    # no extra cell margin, so the whole form stays on the page the tender used.
    fixed_forms = {requirement.requirement_id for requirement in package.requirements
                   if requirement.category == "fixed_table"}
    prescribed_form = any(isinstance(block, TableBlock) and bool(block.table.column_widths) and
                          any(ref in fixed_forms for ref in block.table.requirement_refs)
                          for block in section.blocks)
    if seen_attachment_groups is None:
        seen_attachment_groups = set()
    table_issue_ids = {ref for block in section.blocks if isinstance(block, TableBlock)
                       for row in block.table.rows for cell in row for ref in cell.issue_refs}
    letter_terms = {} if mounted_letter_terms is not None else None
    fills = (source_form_fills(package, section, parent_title=parent_title, letter_terms=letter_terms)
             if section.document_role == "response" else {})
    sources = {item.source_id: item for item in package.sources}
    commitment_notice = None
    if not fills.get(0) and (section.section_id, 0) not in (signing_lines or {}):
        commitment_notice = inline_confirmation_issue(package, section, issues, sources)
    ignored = trailing_source_page_numbers(section, sources)
    performance_notices = {block.issue_id for block in section.blocks if isinstance(block, IssueBlock)
                           and issues[block.issue_id].severity == "warning"
                           and re.search(r"业绩候选|历史业绩声明不能代替合同", issues[block.issue_id].action)}
    compact_notices = (performance_notices - table_issue_ids if len(performance_notices) > 1
                       and section.document_role == "response" and _PERFORMANCE_SECTION.search(section.title) else set())
    finance_section = bool(re.search(r"财务|审计报告", section.title))
    notice_printed = False
    grouped_signing_ids = ()
    signing_notice_printed = False
    diagrams_by_block = {}
    for diagram in diagrams:
        diagrams_by_block.setdefault(diagram[3].get("_after_block", len(section.blocks) - 1), []).append(diagram)
    prior_table = None
    blocks = _ordered_audit_attachments(section.blocks, attachments, sources)
    for index, block in enumerate(blocks):
        if index in ignored:
            continue
        if table_page is not None and not isinstance(block, TableBlock) and (
                not isinstance(block, IssueBlock) or block.issue_id not in table_issue_ids and
                (block.issue_id not in compact_notices or not notice_printed)):
            table_page = _switch_table_page(document, style, None)
        if not isinstance(block, (TableBlock, IssueBlock)):
            prior_table = None
        if isinstance(block, HeadingBlock):
            heading_style = None if quiet_outline else response_heading_style(block.text, block.level, section.title, parent_title)
            heading_text = block.text
            if section.document_role != "response":
                heading_style = f"Heading {block.level}"
            elif re.search(r"[.．·…]{2,}[ \t]*\d+\s*$", heading_text):
                # Explicit TOC leaders can be removed from generated headings, but
                # a line retained from a prescribed response or quote keeps its text.
                quoted = any(item.requirement_id in block.requirement_refs and (
                    item.requirement_id.startswith("R-FORM-") or heading_text in item.text.splitlines()
                ) for item in package.requirements)
                if not quoted:
                    heading_text = re.sub(r"[ \t]*[.．·…]{2,}[ \t]*\d+\s*$", "", heading_text)
            heading = document.add_paragraph(heading_text, heading_style)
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
            outline_heading = (inline_outline or {}).get((section.section_id, index))
            if outline_heading is not None:
                heading = document.add_paragraph(outline_heading.title, f"Heading {outline_heading.level}")
                if index_headings is not None:
                    index_headings.append((section.section_id, heading, ()))
                continue
            replacements = fills.get(index, ())
            measured_signing = (signing_lines or {}).get((section.section_id, index))
            if (measured_signing is not None and blocks[index] is section.blocks[index] and
                    render_signing_line(document, measured_signing, original=block.text, package=package,
                                        section_title=section.title, fills=replacements)):
                if decisions_active():
                    _trace_word_position(document, document.paragraphs[-1]._p, "source_form_saved_word",
                                         f"{section.section_id}:b{index}", text=(value.strip() for _, _, value in replacements),
                                         section_id=section.section_id, block_index=index, render_path="measured_signing",
                                         source_refs=block.source_refs)
                continue
            if (quote_seal is not None and index == quote_seal["block_index"] and blocks[index] is section.blocks[index]
                    and render_issuer_quote_seal(document, quote_seal, style)):
                grouped_signing_ids = quote_seal["grouped_issue_ids"]
                document.part._issuer_quote_seals.append({"section_id": section.section_id, **quote_seal})
            elif index == 0 and commitment_notice is not None:
                paragraph = document.add_paragraph(block.text + "详见《待补清单》")
                _font(paragraph.add_run(commitment_notice.issue_id), name=style.font_family, size=style.body_pt, color="A80000")
                paragraph.add_run("。")
            else:
                paragraph = document.add_paragraph(filled_form_line(block.text, replacements))
                if prescribed_form:
                    # The printed form's own line spacing wins over the house
                    # 1.5-line default when the tender supplies the layout.
                    paragraph.paragraph_format.line_spacing = 1.0
                _keep_signature_cluster(paragraph, block.text)
                if _keeps_with_following_table(section.blocks, index):
                    paragraph.paragraph_format.keep_with_next = True
                if letter_terms:
                    mounted_letter_terms.extend(FilledLetterTerm(paragraph, *term) for term in letter_terms.get(index, ()))
                if replacements or block.fact_refs:
                    expected = [value.strip() for _, _, value in replacements] or [block.text.strip()]
                    _trace_word_position(document, paragraph._p, "source_form_saved_word", f"{section.section_id}:b{index}",
                                         text=expected, section_id=section.section_id, block_index=index, render_path="plain_paragraph",
                                         source_refs=block.source_refs, prebound_fact_ids=block.fact_refs,
                                         requirement_ids=block.requirement_refs or section.requirement_refs)
            for sample, context in (written_record_samples or {}).get(id(block), ()):
                table = _render_table(document, sample, issues, style)
                for row in table.rows[1:]:
                    row.height, row.height_rule = Pt(27), WD_ROW_HEIGHT_RULE.AT_LEAST
                description = OxmlElement("w:tblDescription")
                description.set(qn("w:val"), "记录名称见原件，字段由本节拟用方案明示。原件依据 " +
                                "、".join([*sample.requirement_refs, *sample.source_refs]))
                table._tbl.tblPr.append(description)
                note = _plain(document, context, style, size=style.table_pt)
                _keep_written_record_together(document, table, sample.title, note, style)
        elif isinstance(block, ListBlock):
            for index, item in enumerate(block.items, 1):
                document.add_paragraph(f"（{index}）{item}" if block.ordered else f"• {item}")
        elif isinstance(block, TableBlock):
            if performance_cards and block.table.table_id == performance_cards[0].table_id:
                continue
            layout = landscape_tables.get(block.table.table_id) if landscape_tables else None
            if table_page != layout:
                table_page = _switch_table_page(document, style, layout)
                _carry_captions_into_table_section(document)
            display_table, summary_fills, overflow = _performance_summary_rendering(
                block.table, performance_summary_groups, package, allow_extension=True)
            project_caption = ""
            if quotation_worksheets is not None:
                from .quotation_forms import quotation_grid_display

                sheet = quotation_worksheets.get(block.table.table_id)
                display_table, project_caption, quotation_cells = quotation_grid_display(display_table, sheet, sources)
                if project_caption:
                    if block.table.title != section.title:
                        _plain(document, block.table.title, style, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
                    _plain(document, project_caption, style, size=style.table_pt, keep_next=True)
                if quotation_cells:
                    document.part._quotation_slot_cells.update((block.table.table_id, row, col) for row, col in quotation_cells)
                    rows = [[cell.model_copy(update={"issue_refs": []}) if (row, col) in quotation_cells else cell
                             for col, cell in enumerate(cells)] for row, cells in enumerate(display_table.rows)]
                    display_table = display_table.model_copy(update={"rows": rows})
                    record_decision("N6", "quotation_grid_display", block.table.table_id, "projected",
                                    "issued_workbook_analysis_entry" if project_caption else "bill_separator_and_reserved_rows",
                                    section_id=section.section_id, quotation_cells=len(quotation_cells),
                                    source_refs=[sheet.source_ref] if sheet else block.table.source_refs)
            grouped = (quote_samples or {}).get(block.table.table_id, ())
            deviation = _deviation_grid(block.table, sources)
            if deviation:
                grouped = (*grouped, *deviation["issue_ids"])
            suppressed = ()
            if layout is not None:
                # A spare line of the measured printed page keeps its blank cells
                # and gets no marker, so the form still ends where its source
                # page ends.  The issue is dropped from the checklist as well.
                spare = _spare_row_issues(display_table)
                if spare:
                    suppressed = tuple(sorted(spare))
                    document.part._structural_slot_issues = (
                        set(getattr(document.part, "_structural_slot_issues", ())) | spare)
            if platform_copy:
                display_table = _platform_copy_grid(document, display_table, style)
            issuer_fills = {(row, col): [(0, len(block.table.rows[row][col].text), proof["text"])]
                            for (row, col), proof in (quote_values or {}).get(block.table.table_id, {}).items()}
            continuation = _continuation_header(prior_table, block.table, sources)
            tender_table = any(sources[ref].kind == "tender" for ref in block.table.source_refs)
            table = _render_table(document, display_table, issues, style,
                                  show_title=not project_caption and not continuation and block.table.title != section.title,
                                  source_grid=bool(block.table.column_widths) and tender_table,
                                  display_fills={**fills.get(index, {}), **summary_fills, **issuer_fills},
                                  preserve_source_widths=bool(summary_fills) or layout is not None,
                                  paste_area=(paste_areas or {}).get(block.table.table_id),
                                  grouped_issue_refs=grouped, trace_source_grid=tender_table and section.document_role == "response",
                                  suppressed_issue_refs=suppressed, tight_cells=layout is not None or prescribed_form,
                                  compact_markers=layout is not None)
            if grouped and not deviation:
                from .review_document import compact_issue_ids

                note = _plain(document, "按本表原注填写实际分项和报价，逐项办理见《待补清单》（", style, size=style.table_pt)
                for position, label in enumerate(compact_issue_ids(grouped)):
                    if position:
                        note.add_run("、")
                    _font(note.add_run(label), name=style.font_family, size=style.table_pt, color="A80000")
                note.add_run("）。")
            if deviation:
                from .review_document import compact_issue_ids

                note = _plain(document, f"{deviation['label']}：原表空白行是否提出偏离由经办人确认（", style,
                              size=style.table_pt, keep_next=False)
                for position, label in enumerate(compact_issue_ids(deviation["issue_ids"])):
                    if position:
                        note.add_run("、")
                    _font(note.add_run(label), name=style.font_family, size=style.table_pt, color="A80000")
                note.add_run("）；未确认前不代填“无偏离”，签署与日期位置保留。")
            if prescribed_form and layout is None:
                # The form's own blank lines are spaces to fill, not text: keep
                # them at one compact line so the declaration and the signature
                # stay on the page the tender printed them on.
                for row in table.rows[1:]:
                    if not any(cell.text.strip() for cell in row.cells):
                        row.height, row.height_rule = Pt(18), WD_ROW_HEIGHT_RULE.EXACTLY
            if layout is not None:
                table.alignment = WD_TABLE_ALIGNMENT.CENTER
                for row, height in zip(table.rows, layout.row_heights_pt):
                    # A spare row the printed form ends with is blank; it can keep
                    # the exact height instead of growing the page it must fit.
                    if not any(cell.text.strip() for cell in row.cells):
                        row.height, row.height_rule = Pt(min(height, 18)), WD_ROW_HEIGHT_RULE.EXACTLY
                    else:
                        row.height, row.height_rule = Pt(height), WD_ROW_HEIGHT_RULE.AT_LEAST
                    if layout.line_spacing_pt is not None:
                        for cell in row.cells:
                            for paragraph in cell.paragraphs:
                                pf = paragraph.paragraph_format
                                pf.line_spacing = Pt(layout.line_spacing_pt)
                                pf.line_spacing_rule = WD_LINE_SPACING.AT_LEAST
            prior_table = _prepend_continuation_header(table, block.table, continuation)
            if index_tables is not None:
                index_tables.append((section.section_id, table, block.table))
            if overflow:
                _performance_summary_overflow(document, style, overflow)
            if block.table.proposal_note:
                _plain(document, block.table.proposal_note, style, size=style.table_pt)
            samples = (record_samples or {}).get(block.table.table_id, ())
            for sample, auxiliary in samples:
                if auxiliary:
                    _plain(document, "本技术方案拟用辅助记录，供实施时填写。", style, size=style.table_pt, keep_next=True)
                record_table = _render_table(document, sample, issues, style)
                for row in record_table.rows[1:]:
                    row.height, row.height_rule = Pt(24), WD_ROW_HEIGHT_RULE.AT_LEAST
                description = OxmlElement("w:tblDescription")
                basis = ("名称和字段见本节拟用记录指导表。相关原件依据 " if auxiliary else
                         "记录名称见原件。表列为本方案拟用字段，见本节指导表。原件依据 ")
                description.set(qn("w:val"), basis +
                                "、".join([*sample.requirement_refs, *sample.source_refs]))
                record_table._tbl.tblPr.append(description)
            if group := (inspection_records or {}).get(block.table.table_id):
                _render_inspection_records(document, group, issues, style)
        elif isinstance(block, IssueBlock):
            if commitment_notice is not None and block.issue_id == commitment_notice.issue_id:
                continue
            if block.issue_id in grouped_signing_ids:
                if not signing_notice_printed:
                    from .review_document import compact_issue_ids

                    paragraph = _plain(document, "原表签署及用印见《待补清单》（", style, size=style.table_pt)
                    for position, label in enumerate(compact_issue_ids(grouped_signing_ids)):
                        if position:
                            paragraph.add_run("、")
                        _font(paragraph.add_run(label), name=style.font_family, size=style.table_pt, color="A80000")
                    paragraph.add_run("）。")
                    signing_notice_printed = True
                continue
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
                summaries = performance_summary_groups or {}
                index_number = next((i for entries, _ in summaries.values() for i, candidate in entries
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
            if index_proofs is not None:
                index_proofs.append((attachment, paragraph))
        for issue_id in block.issue_refs:
            if issue_id in compact_notices or isinstance(block, IssueBlock) and issue_id == block.issue_id:
                continue  # The explicit issue block already includes its marker and action.
            _issue_text(_plain(document, "", style), issues[issue_id], style)
        if index in diagrams_by_block:
            if table_page is not None:
                table_page = _switch_table_page(document, style, None)
            _render_proposal_diagrams(document, style, diagrams_by_block.pop(index))
    if diagrams_by_block and table_page is not None:
        table_page = _switch_table_page(document, style, None)
    for remaining in diagrams_by_block.values():
        _render_proposal_diagrams(document, style, remaining)
    return table_page


def _render_proposal_diagrams(document, style, diagrams):
    from .proposal_diagrams import SITE_LAYOUT_NOTE, render_site_layout_png

    page = document.sections[-1]
    text_width = page.page_width.pt - page.left_margin.pt - page.right_margin.pt
    for caption, renderer, labels, options in diagrams:
        if progress := options.get("_editable_progress"):
            table, note = progress
            _plain(document, note, style, keep_next=True)
            _plain(document, "T0 为原文约定的起算事件。按日历日填写各阶段起止、历时和并行或衔接，核对招标要求的终点是否在总工期内。",
                   style, keep_next=True)
            _render_table(document, table, {}, style)
            continue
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
    (r"(?:投标人|响应人|供应商)名称|营业执照", r"(?:企业|投标人|响应人|供应商|公司)基本情况(?:表)?"),
    (r"资质(?:要求|条件)|资格(?:要求|条件)", r"(?:企业|投标人|响应人|供应商|公司)基本情况(?:表)?|资格审查(?:资料|材料)|资质(?:资料|证明材料)"),
    (r"(?:投标|响应)文件格式|报价唯一|(?:投标|响应)报价|报价要求", r"(?:投标函|响应函)及(?:投标函|响应函)附录|报价表"),
    (r"投标有效期|响应有效期", r"(?:投标函|响应函)附录|(?:投标函|响应函)及(?:投标函|响应函)附录"),
    (r"建设工期|服务期限", r"(?:工程|施工)?进度(?:计划与控制措施|保障(?:措施)?|计划)|(?:投标函|响应函)附录"),
    (r"工程质量|质量标准", r"(?:工程)?质量(?:保障|保证|管理体系与保证|控制)(?:措施)?"),
    (r"投标内容|响应(?:文件)?内容", r"投标函|响应函|承诺函|报价表"),
    (r"工期|质量标准|技术标准和要求|施工组织设计", r"施工组织设计|技术(?:服务)?方案"),
    (r"项目管理机构|人员要求", r"项目管理机构(?:设置)?"),
    (r"(?:投标单位|响应人)?业绩(?:要求)?", r"(?:近年完成的)?类似(?:项目|工程)情况表|资格审查(?:资料|材料)"),
    (r"财务(?:要求|状况)", r"(?:近年)?财务状况(?:表|证明材料)"),
    (r"(?:投标函|响应函)签字[、和及]?盖章", r"投标函|响应函"),
    (r"(?:投标|响应)文件签字[、和及]?盖章", r"投标函|响应函|法人代表授权书|授权委托书"),
)
_INDEX_QUOTE = re.compile(r"报价唯一|(?:投标|响应)报价|报价要求")
_INDEX_SERVICE_PERIOD = re.compile(r"(?:项目)?服务期(?:限)?")
_INDEX_ALL_SIGNATURES = re.compile(r"(?:投标|响应|应答)文件(?:的)?(?:签字[、和及]?盖章|签章)")
_INDEX_ALL_CONTENT = re.compile(r"(?:投标|响应|应答)文件内容")
_INDEX_PERSONNEL_PROOFS = re.compile(r"(?:拟派|项目组|项目)?人员(?:要求|资格|资质|配置(?:情况)?|证明)")
_INDEX_SPECIFIC_PROOF = re.compile(r"营业执照|安全生产许可证|(?:质量|环境|职业健康安全)(?:管理)?体系认证|"
                                   r"(?:注册|登记)证书|审计报告|财务报表|中标通知书|验收报告|社保证明")
_INDEX_PROOF_LABEL = re.compile(r"[\u3400-\u9fff]{2,16}(?:许可证|资质证书|资格证书)")
_INDEX_TOPICS = tuple((re.compile(query), re.compile(destination)) for query, destination in (
    (r"营业执照|资质|基本情况", r"(?:企业|公司|投标人|响应人)基本情况表?|资格审查(?:资料|材料)|资质(?:证书|资料)|营业执照"),
    (r"财务|审计|资产负债", r"财务(?:状况|情况|审计)(?:表|证明材料)?|审计报告"),
    (r"业绩|类似(?:项目|工程)", r"业绩|类似(?:项目|工程)|资格审查(?:资料|材料)"),
    (r"项目经理|项目负责人|项目管理机构|人员(?:配置|资格|简历)|组织机构", r"项目管理机构(?:设置)?|项目(?:经理|负责人)|人员简历|组织机构"),
    (r"施工组织设计|施工方案|技术方案|技术措施|技术响应|技术部分", r"施工组织设计|施工方案|技术(?:服务)?方案|实施方案|技术依据|技术响应"),
    (r"有效期", r"(?:投标函|响应函)附录|投标函|响应函"),
    (r"投标内容|响应(?:文件)?内容", r"投标函|响应函|承诺函|施工组织设计|技术(?:服务)?方案"),
    (r"进度|工期|服务期限", r"进度|工期|投标函附录|响应函附录"),
    (r"安全|应急", r"安全(?:生产|保障|措施|管理|与应急)|应急"),
    (r"质量|检验", r"质量|检验"),
    (r"机械设备|机具|设备投入|设备配置", r"机械设备|机具|设备投入|设备配置"),
    (r"投标函|响应函|签字盖章", r"投标函|响应函|法人代表授权书|授权委托书"),
    (r"保证金", r"保证金"),
    (r"报价|清单", r"已标价|工程量清单|报价表?"),
    (r"信誉|信用", r"信誉|信用|承诺函"),
    (r"其他(?:材料|资料|要求)|承诺|情况说明", r"其他(?:材料|资料)|承诺|情况说明|资格审查(?:资料|材料)"),
))
_TECHNICAL_INDEX_CRITERIA = (
    re.compile(r"(?:项目管理|项目)?(?:组织机构|机构设置|组织管理)(?:设置|配置|方案)?"),
    re.compile(r"(?:主要)?(?:施工|实施|技术|安装|作业)(?:方案|服务方案)(?:[及与]技术措施)?"),
    re.compile(r"(?:工程|施工)?(?:进度|工期)(?:计划[及与](?:控制)?措施|保障措施|保证措施|保障|计划|安排|控制)?"),
    re.compile(r"(?:机械)?设备(?:投入|配置|计划)|拟投入(?:机械)?机具"),
    re.compile(r"(?:施工)?安全(?:保障措施|保证措施|保障|措施|与应急|管理|方案|生产(?:管理|措施|保证措施))"),
    re.compile(r"(?:工程)?质量(?:管理体系[及与]保证措施|保障措施|保证措施|保障|措施|验收|控制)"),
)


def _technical_index_matches(labels, anchors, owner, bound_sections=()):
    """Prefer the actual criterion heading over its technical chapter or prose."""
    def criterion(text):
        head = _index_key(re.split(r"[：:\t\n；;]", text, maxsplit=1)[0])
        head = re.sub(r"[（(]\d+(?:\.\d+)?分[）)]$", "", head)
        return next((number for number, pattern in enumerate(_TECHNICAL_INDEX_CRITERIA)
                     if pattern.fullmatch(head)), None)

    expected = {name for label in labels if (name := criterion(label)) is not None}
    if len(expected) != 1:
        return []
    matches = [(sid, name, level, title) for sid, name, title, level in anchors
               if sid != owner and criterion(title) in expected]
    if not matches:
        return []
    exact = [match for match in matches if match[3] in {_index_key(label) for label in labels}]
    matches = exact or matches
    bound = [match for match in matches if match[0] in bound_sections]
    matches = bound or matches
    best_level = min(level for _, _, level, _ in matches)
    return [name for _, name, level, _ in matches if level == best_level]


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


def _index_named_proofs(labels):
    names = set()
    for label in labels:
        key = _index_key(label)
        matches = _INDEX_SPECIFIC_PROOF.findall(key)
        names.update(matches or ([key] if _INDEX_PROOF_LABEL.fullmatch(key) else []))
    return names


def _index_matches(labels, anchors, owner, proof_sections, subject_labels, *, synthesized=False, bound_sections=(),
                   decision=None):
    def selected(strategy, result, **details):
        if decision is not None:
            decision.update(strategy=strategy, candidate_count=len(result), bookmarks=result[:12], **details)
        return result

    labels = [_index_key(label) for label in labels if label.strip()]
    if not labels:
        return selected("empty_label", [])
    topics = [(destination, [match.group() for label in labels for match in query.finditer(label)])
              for query, destination in _INDEX_TOPICS]
    roles = {role for label in subject_labels for role in _INDEX_PERSON_ROLE.findall(label)}
    personnel_topics = [topic for topic in _INDEX_PROOF_TOPICS if any(topic.search(label) for label in subject_labels)]
    specific_proofs = _index_named_proofs(subject_labels or labels)
    # A related caption can establish where a requested named proof is filed.
    # A company or personnel heading alone cannot establish the same location.
    if specific_proofs and (synthesized or specific_proofs != {"营业执照"}):
        prior_count = len(anchors)
        anchors = [anchor for anchor in anchors if all(any(proof in target for target in (anchor[2], *anchor[3]))
                                                       for proof in specific_proofs)]
        if decision is not None:
            decision.update(proof_name_filter=True, proof_name_filter_rejected=prior_count-len(anchors))
    elif specific_proofs and decision is not None:
        decision["proof_name_filter"] = False
        decision["proof_name_filter_reason"] = "prescribed_business_license_exception"
    if not roles and not any(re.search(r"人员(?:资格|资质|业绩)", label) for label in subject_labels):
        if any(_INDEX_QUOTE.fullmatch(label) for label in labels):
            targets = [bookmark for sid, bookmark, title, _ in anchors if sid != owner and title == "已标价工程量清单"]
            if len(targets) == 1:
                return selected("unique_priced_bill_of_quantities", targets)
        for canonical_index, (query, destination) in enumerate(_INDEX_CANONICAL):
            if any(re.fullmatch(query, label) for label in labels):
                if synthesized and any(_INDEX_QUOTE.fullmatch(label) or re.fullmatch(r"(?:投标|响应)文件格式", label)
                                       for label in labels):
                    continue
                candidates = [(sid, bookmark) for sid, bookmark, title, _ in anchors
                              if sid != owner and re.fullmatch(destination, title)]
                targets = [name for _, name in candidates]
                if len(targets) == 1:
                    return selected("unique_canonical_heading", targets, canonical_rule_index=canonical_index)
                bound = [name for sid, name in candidates if sid in bound_sections]
                if len(bound) == 1:
                    return selected("requirement_bound_canonical_heading", bound, canonical_rule_index=canonical_index,
                                    tied_bookmarks=targets[:12], tied_candidate_count=len(targets))
                if not targets and any(re.fullmatch(r"(?:投标|响应)文件格式|报价唯一|(?:投标|响应)报价", label) for label in labels):
                    fallback = r"投标函|响应函"
                    if any("报价" in label for label in labels):
                        fallback += r"|已标价工程量清单"
                    targets = [bookmark for sid, bookmark, title, _ in anchors if sid != owner and re.fullmatch(fallback, title)]
                    if len(targets) == 1:
                        return selected("unique_letter_or_priced_bill_fallback", targets, canonical_rule_index=canonical_index)
    if (roles or any(re.search(r"人员", label) for label in subject_labels)) and personnel_topics:
        anchors = [anchor for anchor in anchors if anchor[0] in proof_sections]
    scores = {}
    score_rules = {} if decision is not None else None
    for section_id, bookmark, title, related in anchors:
        if (section_id == owner or not title or
                re.search(r"索引表|评审应答表|补充响应与待核事项", title)):
            continue
        for position, target in enumerate((title, *related)):
            if len(target) < 2 or (roles and (not all(role in target for role in roles) or
                                             not all(topic.search(target) for topic in personnel_topics))):
                continue
            exact = any(target == label for label in labels)
            # A system-built row may use a related or contained heading only
            # inside the section its own requirement is bound to.
            local = not synthesized or section_id in bound_sections
            contained = local and any(len(target) >= 4 and target in label for label in labels)
            chapter_stem = re.sub(r"[（(][^（）()]+[）)]$", "", target)
            chapter_match = local and position == 0 and chapter_stem != target and chapter_stem in labels
            score = 6 if exact else 5 if contained or chapter_match else 0
            strategy = "exact" if exact else "contained" if contained else "chapter_stem" if chapter_match else None
            if not score and specific_proofs and all(proof in target for proof in specific_proofs):
                score = 4
                strategy = "named_proof"
            if not score:
                for destination, hits in topics:
                    if local and hits and destination.search(target):
                        score = max(score, 4 if any(hit in target for hit in hits) else 3)
                        strategy = "related_topic"
            if score:
                # Prefer a heading located at the material over a parent
                # whose match comes from an attachment or table further down.
                weighted_score = 4 * score - 2 * bool(position) + (section_id in proof_sections)
                if weighted_score > scores.get(bookmark, 0):
                    scores[bookmark] = weighted_score
                    if score_rules is not None:
                        score_rules[bookmark] = {"strategy": strategy, "match_basis": "related_content" if position else "heading"}
    best = max(scores.values(), default=0)
    winners = [name for name, score in scores.items() if score == best]
    if decision is not None:
        decision.update(scored_candidate_count=len(scores), top_score=best,
                        scored_candidates=[{"bookmark": bookmark, "score": scores[bookmark], **score_rules[bookmark]}
                                           for bookmark in sorted(scores, key=scores.get, reverse=True)[:12]])
    if len(winners) > 1:
        supported = [name for sid, name, _, _ in anchors if name in winners and sid in bound_sections]
        if len(supported) == 1:
            return selected("requirement_bound_score_tie", supported, tied_candidate_count=len(winners))
        if synthesized:
            return selected("score_tie_preserved", winners)
        matching = [(section_id, name, title) for section_id, name, title, _ in anchors if name in winners]
        matching_titles = [title for _, _, title in matching]
        stems = {re.sub(r"[（(][^（）()]+[）)]$", "", title) for title in matching_titles}
        # An index for an entire chapter may jump to the first substantive
        # alternative of that chapter without selecting a branch as applicable.
        if len(stems) == 1 and stems.intersection(labels) and all(title not in stems for title in matching_titles):
            return selected("first_substantive_alternative", winners[:1], tied_candidate_count=len(winners))
        owners = {section_id for section_id, _, _ in matching}
        if len(owners) == 1:
            root = next(name for section_id, name, _, _ in anchors if section_id in owners)
            if root in winners:
                return selected("common_section_root", [root], tied_candidate_count=len(winners))
    return selected("unique_weighted_match" if len(winners) == 1 else "score_tie_preserved" if winners else "no_match", winners)


_PAGE_PENDING = re.compile(r"【待补(?:\s+M-\d+(?:\s*[:：][^】]*)?)?】")


def _index_draft(labels, target, evidence):
    label = " ".join(labels)
    if _INDEX_DRAFT_PENDING.search(label) or target is None:
        return None
    proof_titles, proposed, formatted, bidder_name, missing = evidence.get(target, ((), False, False, False, False))
    proofs = " ".join(proof_titles)
    named_proofs = _index_named_proofs(labels)
    if named_proofs:
        shown = [title for title in proof_titles if any(proof in title for proof in named_proofs)]
        if not shown:
            return None
        prefix = "已附" + "、".join(shown) + "扫描件"
        missing |= any(not any(proof in title for title in shown) for proof in named_proofs)
    elif re.search(r"资质|资格", label) and re.search(r"营业执照|资质|资格证书|许可证|体系认证|专业承包", proofs):
        shown = [title for title in proof_titles if re.search(r"营业执照|资质|资格证书|许可证|体系认证|专业承包", title)]
        prefix = "已附" + "、".join(shown) + "扫描件"
    elif re.search(r"财务|审计", label) and re.search(r"审计|财务报表", proofs):
        prefix = "已附财务审计资料扫描件"
    elif re.search(r"业绩|类似(?:项目|工程)", label) and re.search(r"合同|验收|中标通知|业绩", proofs):
        shown = [title for title in proof_titles if re.search(r"合同|验收|中标通知|业绩", title)]
        prefix = "已附" + "、".join(shown[:3]) + "扫描件"
    elif re.search(r"(?:投标|响应)文件格式", label) and formatted:
        prefix = "已编制所定位章节，指定格式待复核"
    elif re.search(r"技术标准和要求|质量标准|工期|施工组织设计", label) and proposed:
        prefix = "已在技术方案章节编制拟实施响应"
    elif re.search(r"(?:投标人|响应人|供应商)名称", label) and bidder_name:
        prefix = "已按冻结公司资料填写投标人名称"
    elif missing and formatted:
        prefix = "已保留所定位章节"
    else:
        return None
    if missing:
        pending = "尚有证明或填报项待补" if proof_titles else "待补齐空白项"
        return f"{prefix}，{pending}（待补齐后复核）"
    return prefix + "（待经办复核）"


def _index_evidence(package, sections):
    from .business_writing import CONDITION_PREFIX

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
            if isinstance(block, ParagraphBlock) and block.text.startswith(CONDITION_PREFIX):
                continue
            if isinstance(block, AttachmentBlock):
                attachment = attachments[block.attachment_id]
                if not attachment.synthetic and any(sources[ref].kind == "company_material" and not sources[ref].synthetic and
                        sources[ref].provenance in {"original", "user_authorized_fact"} for ref in attachment.source_refs):
                    titles.append(attachment.title)
            elif isinstance(block, (ParagraphBlock, ListBlock)):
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


_EVALUATION_GROUP = re.compile(
    r"(?:(?:初步|形式|资格性?|符合性|响应性)(?:审查|评审)|初审|详细评审|"
    r"(?:商务|技术|报价|价格)(?:部分)?(?:详细)?(?:评审|评分))"
    r"(?:因素|项目|内容|标准|办法|细则)?(?:及标准)?(?:前附)?表?(?:[（(]\d+(?:\.\d+)?分[）)])?"
)
_EVALUATION_COLUMN = re.compile(r"(?:评审|评标|评分|打分)(?:因素|项目?|内容|指标)(?:名称)?|因素名称|分项名称|分项")
_EVALUATION_NUMBER = re.compile(r"\d+(?:[.．]\d+)*[.)）．、]?")
_EVALUATION_HEADING_NUMBER = re.compile(r"^(?:\d+(?:[.．]\d+)+(?![\d.．])\s*[、.]?|\d+[.．、)）]|"
                                        r"[（(][\d一二三四五六七八九十]+[）)]|[一二三四五六七八九十]+[、.．])\s*")
_EVALUATION_SUMMARY = re.compile(
    r"(?:评[审标]|评分)(?:办法|程序|方法|步骤|标准|原则|计算|说明|结果|报告|类型)|"
    r"(?:分值|权重)(?:构成|设置|计算|汇总)(?:(?:及|与)评分标准)?|"
    r"(?:评[审标]|(?:投标|响应)?报价|价格).{0,12}计算(?:方法|说明|规则|公式)?|"
    r"(?:报价|价格)(?:得分|分数)|(?:授标|定标)(?:原则|办法|规则)|"
    r"(?:说明|备注|计算(?:公式|说明|方法|规则))|(?:合计|总计|小计|满分|总分)(?:\d+(?:\.\d+)?分?)?"
)
_EVALUATION_PRICING_METHOD = re.compile(r"(?:报价|价格)(?:方式|分值|评审|评分)(?:标准|办法|说明)?")
_EVALUATION_RULE = re.compile(
    r"^(?:按(?:照|本|下|招标|采购)|见|详见|投标人应|响应人应|供应商应|评[委标审]委员会|"
    r"评[审标]小组|评[审标]时|(?:本次|本项目|本次评审).{0,5}采用|必须|应当|不得|"
    r"每(?:项|个|增加|提供)|若|否则)"
)


def _evaluation_label(text):
    key = _index_key(text)
    if (not 1 < len(key) <= 42 or re.search(r"[。；;，,：:！？!?]", key) or
            _EVALUATION_NUMBER.fullmatch(key) or _EVALUATION_GROUP.fullmatch(key) or
            _EVALUATION_SUMMARY.fullmatch(key) or _EVALUATION_COLUMN.fullmatch(key) or
            re.match(r"^[（(]?\d+[）)]|^\d+(?:\.\d+)?(?:分|%)$", text) or _EVALUATION_RULE.search(key)):
        return None
    return text.strip()


def _evaluation_table_entries(lines):
    header_column = header_width = None
    pending = None
    wrapped = []
    detail = []
    for line in lines:
        if "\t" not in line:
            if pending is not None and detail:
                detail.append(line.strip())
            elif pending is not None and re.fullmatch(r"[\u3400-\u9fff]{1,12}", line.strip()):
                wrapped.append(line.strip())
            else:
                wrapped.clear()
            continue
        cells = [cell.strip() for cell in line.split("\t")]
        column_names = [_index_key(cell) for cell in cells]
        headers = [i for i, key in enumerate(column_names) if _EVALUATION_COLUMN.fullmatch(key)]
        if re.fullmatch(r"(?:合计|总计|小计)(?:\d+(?:\.\d+)?分?)?", column_names[0]):
            if pending:
                yield pending, "\n".join(detail)
            pending = header_column = header_width = None
            wrapped.clear()
            detail.clear()
            continue
        if len(headers) == 1 and any(key in {"序号", "条款号", "分值", "评审标准", "评分标准", "评分说明"}
                                     for key in column_names):
            if pending:
                yield pending, "\n".join(detail)
            header_column, header_width = headers[0], len(cells)
            pending = None
            wrapped.clear()
            detail.clear()
            continue
        numbered = bool(_EVALUATION_NUMBER.fullmatch(cells[0]))
        aligned = header_column is not None and len(cells) == header_width and (not cells[0] or header_column == 0)
        merged_continuation = header_column is None and len(cells) == 4 and not any(cells[:2]) and bool(cells[3])
        if not (numbered or aligned or merged_continuation):
            if pending is not None and detail:
                detail.append("。".join(cell for cell in cells if cell))
            elif pending is not None and re.fullmatch(r"[\u3400-\u9fff]{1,12}", cells[0]) and any(cells[1:]):
                # A wrapped factor ends at the next tab, where the points or rule starts.
                joined = "".join([pending, *wrapped, cells[0]])
                if label := _evaluation_label(joined):
                    pending = label
                    detail.extend(cell for cell in cells[1:] if cell)
            wrapped.clear()
            continue
        if pending:
            yield pending, "\n".join(detail)
        pending = None
        wrapped.clear()
        detail.clear()
        column = header_column if header_column is not None else 1
        if column < len(cells) and (not cells[column] or _EVALUATION_GROUP.fullmatch(_index_key(cells[column]))):
            # A preliminary table may place a vertically merged category before its actual factor.
            if column + 2 < len(cells):
                column += 1
        if column >= len(cells) and numbered and header_column == 2 and len(cells) == 2:
            pending = ""  # the category sits on this line, with the factor on the next tabbed line
        elif column < len(cells) and (label := _evaluation_label(cells[column])):
            pending = label
            detail.extend(cell for cell in cells[column + 1:] if cell)
    if pending:
        yield pending, "\n".join(detail)


def _evaluation_entries(text):
    """Read named factors without converting scoring instructions into index rows."""
    lines = [line for line in text.splitlines() if line.strip()]
    if any("\t" in line for line in lines):
        yield from _evaluation_table_entries(lines)
        return
    for index, line in enumerate(lines):
        heading = _EVALUATION_HEADING_NUMBER.sub("", line.strip(), count=1)
        title, *detail = re.split(r"[：:]", heading, maxsplit=1)
        if not detail and re.search(r"[。；;，,！？!?、]", title):
            continue
        if (index == 0 or heading != line.strip() or detail) and (label := _evaluation_label(title)):
            yield label, detail[0] if detail else ""


_PRICE_EVALUATION_SCOPE = re.compile(
    r"(?:投标|响应|应答)?(?:报价|价格)(?:部分|项)?(?:详细)?(?:评审|评分)(?:因素及标准|因素|项目|标准)?"
    r"(?:前附)?表?(?:\(\d+(?:\.\d+)?分\))?"
)
_PRICE_CATEGORY = re.compile(r"(?:报价|价格)(?:部分)?|" + _PRICE_EVALUATION_SCOPE.pattern)
_PRICE_FACTOR = re.compile(
    r"(?:(?P<total>(?:最终|有效)?(?:投标|响应|应答)?(?:不含税|含税)?(?:总报价|报价总额|报价|总价)|投标价|响应价)|"
    r"(?P<detail>分项(?:报价|价格|单价))|价格|评审价|评标价|折扣率|报价折扣率|费率|综合单价|"
    r"(?:材料|人工|服务|货物|设备|安装|施工)(?:报价|总价|单价|费率))"
    r"(?:评分|得分|分值)?(?:\([^()]{1,60}\))?"
)
# A prose clause that happens to say “投标报价得分” names the scoring formula,
# not a scored row; only a scored grid may label its factor with 评分/得分.
_PRICE_FACTOR_STRICT = re.compile(
    r"(?:(?P<total>(?:最终|有效)?(?:投标|响应|应答)?(?:不含税|含税)?(?:总报价|报价总额|报价|总价)|投标价|响应价)|"
    r"(?P<detail>分项(?:报价|价格|单价))|价格|评审价|评标价|折扣率|报价折扣率|费率|综合单价|"
    r"(?:材料|人工|服务|货物|设备|安装|施工)(?:报价|总价|单价|费率))(?:\([^()]{1,60}\))?"
)
_PRICE_POINTS = re.compile(r"(?P<value>\d+(?:\.\d+)?)分?")
_PRICE_PROSE_ENTRY = re.compile(r"(?P<factor>.+?)\((?P<value>\d+(?:\.\d+)?)分\)(?:[:：].+)?")
_PRICE_BASIS = re.compile(r"(?:评标|评审)?基准价|基准报价|最低(?:有效)?(?:投标|响应)?报价|"
                          r"评标价|评审价|(?:价格|报价)(?:差额|差率|偏差)|折扣率")
_PRICE_SCORING_RELATION = re.compile(
    rf"(?:报价|价格|投标价|响应价|评标价|评审价|折扣率)(?:得分|评分|计分)(?:[:：=＝]|按|依据|采用|计算)"
    rf"|(?:按|以|依据)[^。；]{{0,32}}(?:{_PRICE_BASIS.pattern})[^。；]{{0,24}}(?:得分|评分|计分)"
)
_OTHER_SCORING_RELATION = re.compile(r"(?:资格|资质|技术|商务|业绩|人员|质量|工期|进度|服务方案|团队)"
                                     r"(?:部分|项)?(?:得分|评分|计分)")


def _price_key(text):
    return _index_key(text).replace("（", "(").replace("）", ")")


def _price_table_columns(header):
    factors = [i for i, label in enumerate(header) if _EVALUATION_COLUMN.fullmatch(label)]
    points = [i for i, label in enumerate(header) if label in {"分值", "标准分", "满分", "最高分", "评分分值"}]
    categories = [i for i, label in enumerate(header) if label in {"评审类别", "评分类别", "评审分类", "评审部分"}]
    rules = [i for i, label in enumerate(header) if label in {"评审标准", "评分标准", "评分说明", "评分规则", "标准"}]
    return factors, points, categories, rules


def _price_table_cells(lines, header, score_column):
    # Original grid citations use tabs between cells and preserve source line wraps within cells.
    buffered = ""
    for line in lines:
        first = line.partition("\t")[0].strip()
        if "\t" not in line and (_EVALUATION_GROUP.fullmatch(_index_key(line)) or _PRICE_EVALUATION_SCOPE.fullmatch(_price_key(line))):
            break
        complete = buffered.count("\t") == len(header) - 1
        next_row = "\t" in line and (complete or (header[0] in {"序号", "条款号"} and _EVALUATION_NUMBER.fullmatch(first)))
        if buffered and (next_row or (complete and score_column == len(header) - 1)):
            yield buffered.split("\t")
            buffered = ""
        if buffered or "\t" in line:
            buffered = f"{buffered}\n{line}" if buffered else line
    if buffered:
        yield buffered.split("\t")


def _price_table_rows(lines, scoped):
    for index, line in enumerate(lines):
        header = [_index_key(cell) for cell in line.split("\t")]
        factors, points, categories, rules = _price_table_columns(header)
        if len(factors) == len(points) == len(rules) == 1 and (scoped or len(categories) == 1):
            break
    else:
        return

    def row(cells):
        if len(cells) != len(header):
            return None
        category = _price_key(cells[categories[0]]) if len(categories) == 1 else ""
        if (category and not _PRICE_CATEGORY.fullmatch(category)) or (not category and not scoped):
            return None
        label = "".join(cells[factors[0]].split())
        score = _PRICE_POINTS.fullmatch(cells[points[0]].strip())
        if score and cells[rules[0]].strip() and _PRICE_FACTOR.fullmatch(_price_key(label)):
            return label, cells[rules[0]].strip(), score["value"]
        return None

    for cells in _price_table_cells(lines[index + 1:], header, points[0]):
        if result := row(cells):
            yield result


def _untitled_native_price_rows(text, cell_inventory):
    """Recover a pure pricing grid without relying on a heading outside the source table."""
    lines = text.split("\n")
    raw_header = lines[0].split("\t")
    header = [_index_key(cell) for cell in raw_header]
    factors, points, categories, rules = _price_table_columns(header)
    if categories or not len(factors) == len(points) == len(rules) == 1:
        return []
    rows = list(_price_table_cells(lines[1:], header, points[0]))
    grid = [raw_header, *rows]
    if (any(len(row) != len(header) for row in rows) or "\n".join("\t".join(row) for row in grid) != text or
            tuple((r, c) for r, row in enumerate(grid) for c, cell in enumerate(row) if cell) != cell_inventory):
        return []
    results = []
    for row in rows:
        factor = "".join(row[factors[0]].split())
        rule = row[rules[0]].strip()
        score = _PRICE_POINTS.fullmatch(row[points[0]].strip())
        if score and not rule and factor in {"合计", "总计", "小计", "满分", "总分"}:
            continue
        compact_rule = re.sub(r"\s+", "", rule)
        if (not score or not _PRICE_FACTOR.fullmatch(_price_key(factor)) or not _PRICE_BASIS.search(compact_rule) or
                not _PRICE_SCORING_RELATION.search(compact_rule) or _OTHER_SCORING_RELATION.search(compact_rule)):
            # Without a scope marker, a mixed or ambiguous table stays with its existing categories.
            return []
        results.append((factor, rule, score["value"]))
    return results


def _price_evaluation_rows(text, scoped):
    lines = [line for line in text.splitlines() if line.strip()]
    if any("\t" in line for line in lines):
        yield from _price_table_rows(lines, scoped)
    elif scoped:
        for line in lines[1:]:
            key = _price_key(_EVALUATION_HEADING_NUMBER.sub("", line.strip(), count=1))
            if _EVALUATION_GROUP.fullmatch(_index_key(line)) or _PRICE_EVALUATION_SCOPE.fullmatch(key):
                break
            if (entry := _PRICE_PROSE_ENTRY.fullmatch(key)) and _PRICE_FACTOR_STRICT.fullmatch(entry["factor"]):
                label = re.split(r"[（(]\d+(?:\.\d+)?分[）)]", _EVALUATION_HEADING_NUMBER.sub("", line.strip()), maxsplit=1)[0]
                yield label.strip(), "", entry["value"]


def _render_synthesized_review_indexes(document, package, sections, indexed_tables, proof_rows=None):
    from .review_index_targets import quoted_native_grid_cells, quoted_tender_origins

    existing = next((block.table for section in sections for block in section.blocks
                     if isinstance(block, TableBlock) and (_index_columns(block.table) is not None or
               re.search(r"评[审标].{0,8}(?:索引|应答)表", block.table.title))
                     ), None)
    if existing is not None:
        record_decision("N6", "synthesized_review_index", existing.table_id, "skipped", "prescribed_index_preempts_synthesis",
                        section_id=existing.section_id, requirement_ids=existing.requirement_refs, source_refs=existing.source_refs)
        return
    groups = {"preliminary": ("初步评审", []), "price": ("价格详细评审", []), "commercial": ("商务详细评审", []),
              "technical": ("技术详细评审", [])}
    sources = {item.source_id: item for item in package.sources}
    price_rows = {}
    for requirement in package.requirements:
        heading = requirement.text.lstrip().partition("\n")[0]
        scoped = bool(_PRICE_EVALUATION_SCOPE.fullmatch(_price_key(heading)))
        if (rows := list(_price_evaluation_rows(requirement.text, scoped))) and quoted_tender_origins(
                requirement.text, requirement.source_refs, sources):
            price_rows[requirement.requirement_id] = rows
            groups["price"][1].append(requirement)
        elif not scoped and (inventory := quoted_native_grid_cells(requirement.text, requirement.source_refs, sources)):
            if rows := _untitled_native_price_rows(requirement.text, inventory):
                price_rows[requirement.requirement_id] = rows
                groups["price"][1].append(requirement)
                continue
        if scoped:
            continue
        category = requirement.evaluation_category
        if category is None and requirement.response_mode == "procedure":
            category = evaluation_category(requirement.text[:45])
        if category not in groups:
            continue
        groups[category][1].append(requirement)
    if not any(items for _, items in groups.values()):
        return
    rendered = False
    bindings = {}
    for key, (label, requirements) in groups.items():
        entries = {}
        criteria = {}
        standard_points = {}
        for requirement in requirements:
            has_original = any(sources[ref].kind == "tender" and sources[ref].provenance in {"original", "synthetic"}
                               for ref in requirement.source_refs)
            prices = price_rows.get(requirement.requirement_id, [])
            price_keys = {_price_key(factor) for factor, _, _ in prices}
            parsed = prices if key == "price" else ((factor, rule, None) for factor, rule in _evaluation_entries(requirement.text)
                if _price_key(factor) not in price_keys)
            for factor, criterion, points in parsed:
                factor_key = _price_key(factor) if key == "price" else _index_key(factor)
                if key == "technical" and _EVALUATION_PRICING_METHOD.fullmatch(factor_key):
                    continue
                if points is not None:
                    standard_points.setdefault(factor_key, set()).add(points)
                _, items = entries.setdefault(factor_key, (factor, []))
                if requirement not in items:
                    items.append(requirement)
                if has_original:
                    criteria.setdefault(factor_key, []).append((requirement.requirement_id, criterion))
        if not entries:
            continue
        if not rendered:
            _plain(document, "评审响应索引表", package.style, bold=True, keep_next=True)
            rendered = True
        rows = list(entries.values())

        def response(factor_key):
            if key != "price":
                return ""
            points = standard_points[factor_key]
            score_label = f"标准分{next(iter(points))}分" if len(points) == 1 else "标准分待核"
            return f"{score_label}，报价待经办复核"

        spec = TableSpec(table_id=f"evaluation-index-{key}", section_id=f"evaluation-index-{key}",
            title=label, columns=["评审类别", "评审因素/评分项", "响应状态与核对说明", "投标文件页码"],
            rows=[[{"text": label}, {"text": factor}, {"text": response(factor_key)}, {"text": ""}]
                  for factor_key, (factor, _) in entries.items()],
            requirement_refs=list(dict.fromkeys(item.requirement_id for _, reqs in rows for item in reqs)),
            source_refs=list(dict.fromkeys(ref for _, reqs in rows for item in reqs for ref in item.source_refs)),
            column_widths=[1.1, 2.7, 3.5, 1.2])
        table = _render_table(document, spec, {}, package.style, show_title=False)
        indexed_tables.append((spec.section_id, table, spec))
        bindings[spec.table_id] = [{item.requirement_id for item in reqs} for _, reqs in rows]
        if proof_rows is not None:
            proof_rows[spec.table_id] = [criteria.get(factor_key, []) for factor_key in entries]
    return bindings


def _index_bookmark(paragraph, number, name):
    start, end = OxmlElement("w:bookmarkStart"), OxmlElement("w:bookmarkEnd")
    start.set(qn("w:id"), str(number))
    start.set(qn("w:name"), name)
    end.set(qn("w:id"), str(number))
    paragraph._p.insert(1 if paragraph._p.pPr is not None else 0, start)
    paragraph._p.append(end)


def _mounted_index_page_markers(cell, issue_refs):
    """Recognize the editable page slot as it was actually rendered."""
    paragraphs = cell.paragraphs
    if len(paragraphs) != 1 or cell._tc.xpath(".//w:instrText | .//w:fldSimple | .//w:drawing"):
        return None
    paragraph = paragraphs[0]
    labels = {_PENDING_SYMBOL: None}
    for ref in issue_refs:
        labels.update({ref: ref, f"【待补 {ref}】": ref})
    markers, remaining = [], []
    for run in paragraph.runs:
        label = run.text.strip()
        if label in labels and str(run.font.color.rgb) == "A80000":
            markers.append((run._r, labels[label]))
        else:
            remaining.append(run.text)
    if not whole_cell_slot("".join(remaining)) or paragraph.hyperlinks:
        return None
    return markers


_PRESCRIBED_BLANK_SLOT_REASON = "原表空白格无唯一、允许使用的明确事实值。"


def _prescribed_page_slot_issues(spec, row, column, issues, material_page_slot_annotations):
    position = row + 1 + int(spec.header_from_columns)
    title = f"{spec.title}原表第{position}行第{column + 1}列待填写"
    return {ref for ref in spec.rows[row][column].issue_refs if (issue := issues[ref]).title == title
            and issue.section_id == spec.section_id and issue.severity == "missing"
            and set(issue.requirement_refs) == set(spec.requirement_refs)
            and (issue.reason == _PRESCRIBED_BLANK_SLOT_REASON
                 or issue.model_dump(mode="json") == material_page_slot_annotations.get(ref))
            and issue.action == "补充本项目明确输入；保持原表标签、单位和行列结构。"}


def _independent_slot_issue_block(block, section_id, issue):
    return (section_id != issue.section_id or block.source_refs or block.fact_refs or
            set(block.requirement_refs) - set(issue.requirement_refs))


def _link_review_indexes(document, headings, tables, style, eligible, proof_sections, empty_headings, resolved_cells, evidence,
                         bindings, sections, package, proof_rows, mounted_proofs, quote_values=None, *, mounted_index_slots,
                         separate_proof_indexes, material_page_slot_annotations,
                         mounted_letter_terms=(), performance_report=None):
    from .review_proof_navigation import (mounted_company_proofs, mounted_proof_indexes,
                                         mounted_system_certificates, person_performance_index_kind,
                                         proof_index_kind, qualification_bindings,
                                         requires_mounted_company_proof, write_mounted_proof_index)
    from .review_index_targets import PrescribedIndexTargets, letter_term_index_field

    requirements_by_section = {section.section_id: set(section.requirement_refs) for section in sections}
    sources = {item.source_id: item for item in package.sources}
    form_targets = PrescribedIndexTargets(package.requirements, sources, tables, quote_values, mounted_letter_terms) if bindings else None
    proof_names, form_names = {}, {}
    proof_indexes = mounted_proof_indexes(mounted_proofs, sources, performance_report=performance_report) if tables else {}
    trace = decisions_active()
    requirements_by_id = {item.requirement_id: item for item in package.requirements}
    issues_by_id = {item.issue_id: item for item in package.issues}
    proof_by_paragraph = {paragraph: item for item, paragraph in mounted_proofs} if trace else {}
    index_bookmarks = {}
    index_slot_projections = {}
    table_occurrences = Counter(block.table.table_id for section in package.sections for block in section.blocks
                                if isinstance(block, TableBlock))
    independent_issues = {block.issue_id for section in package.sections for block in section.blocks
                          if isinstance(block, IssueBlock) and (block.issue_id in block.issue_refs or
                              _independent_slot_issue_block(block, section.section_id, issues_by_id[block.issue_id]))}
    next_id = max((int(node.get(qn("w:id"))) for node in document.element.xpath(
        ".//w:bookmarkStart | .//w:bookmarkEnd")), default=0) + 1

    def reserve_bookmark(prefix):
        nonlocal next_id
        number = next_id
        next_id += 1
        return number, f"{prefix}_{number:03d}"

    def mark(paragraph, prefix):
        number, name = reserve_bookmark(prefix)
        _index_bookmark(paragraph, number, name)
        return name

    def proof_bookmark(paragraph):
        if paragraph not in proof_names:
            proof_names[paragraph] = mark(paragraph, "bid_proof")
        return proof_names[paragraph]

    anchors, technical_anchors = [], []
    for section_id, heading, related in headings:
        name = mark(heading, "bid_sec")
        title = _index_key(heading.text)
        if section_id in eligible and title not in empty_headings.get(section_id, ()):
            anchors.append((section_id, name, title, tuple(map(_index_key, related))))
            if heading.style.name in {"Heading 1", "Heading 2", "Heading 3"} and section_id not in proof_sections:
                technical_anchors.append((section_id, name, title, int(heading.style.name[-1])))
    section_by_bookmark = {name: sid for sid, name, _, _ in anchors}
    for owner, table, spec in tables:
        columns = _index_columns(spec)
        if columns is None:
            if trace and re.search(r"评[审标].{0,8}(?:索引|应答)表", spec.title):
                record_decision("N6", "review_index_table", spec.table_id, "skipped", "index_columns_unresolved",
                                section_id=owner, requirement_ids=spec.requirement_refs, source_refs=spec.source_refs)
            continue
        header_rows, factors, criteria, page, response = columns
        row_bindings = (bindings or {}).get(spec.table_id)
        source_rows = proof_rows.get(spec.table_id)
        synthesized = row_bindings is not None
        native_original = not synthesized and any(sources[ref].kind == "tender" and
                     sources[ref].provenance in {"original", "synthetic"} for ref in spec.source_refs)
        preliminary = response is not None and bool(re.search(r"初步评审|初审",
            spec.title + " ".join(title for sid, _, title, _ in anchors if sid == owner)))
        offset = int(spec.header_from_columns)
        traced_table_cells = table._cells if trace else ()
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
            subject_labels = [*factor_labels, *criteria_labels]
            original_factors = [row[c].text for c in factors if not row[c].fact_refs]
            if synthesized:
                row_sources = source_rows[index]
            elif native_original:
                detail = "；".join(row[c].text for c in criteria if not row[c].fact_refs)
                row_sources = [(ref, detail) for ref in spec.requirement_refs]
            else:
                row_sources = ()
            subject = f"{spec.table_id}:r{index}c{page}"
            linked = []
            attempts = []
            if trace:
                page_slot = is_slot(index, page)

                def trace_row(strategy, *, candidates=(), response_state="not_applicable", **details):
                    paragraph = traced_table_cells[(index + offset) * len(spec.columns) + page].paragraphs[0]
                    status = ("linked" if linked else "protected" if not page_slot else
                              "ambiguous" if len(candidates) > 1 else "unresolved")
                    slot_issues = list(dict.fromkeys(ident for cell in row for ident in cell.issue_refs))
                    reqs = sorted(row_bindings[index]) if synthesized else list(dict.fromkeys(
                        [ref for ident in slot_issues if ident in issues_by_id
                         for ref in issues_by_id[ident].requirement_refs] or spec.requirement_refs))
                    row_refs = ([ref for rid in reqs for ref in requirements_by_id[rid].source_refs]
                                if synthesized else spec.source_refs)
                    record_decision("N6", "review_index_row", subject, status, strategy,
                                    section_id=owner, table_id=spec.table_id, row=index, column=page,
                                    response_column=response, response_state=response_state,
                                    page_slot=page_slot, synthesized=synthesized, original_grid=native_original,
                                    requirement_ids=reqs, source_refs=list(dict.fromkeys(row_refs)),
                                    chosen_targets=[{"section_id": section_by_bookmark.get(name), "bookmark": name}
                                                    for name in linked],
                                    candidate_bookmarks=list(candidates[:12]), candidate_count=len(candidates),
                                    attempts=attempts, issue_ids=row[page].issue_refs, **details)
                    shown = "待定位" if "待定位" in paragraph.text else "全文核对" if "全文核对" in paragraph.text else ""
                    _trace_word_position(document, paragraph._p, "review_index_saved_word", subject,
                                         text=(shown,) if shown else (), bookmarks=linked, row=index, column=page,
                                         page_field_status=status, table_id=spec.table_id, section_id=owner)

            if synthesized and owner == "evaluation-index-price":
                factor = _PRICE_FACTOR.fullmatch(_price_key(original_factors[0]))
                targets = form_targets.locate(row_sources, (factor.lastgroup,)) if factor.lastgroup else []
                if not targets and factor.lastgroup == "total":
                    # The scoring clause and the priced summary sheet are two
                    # different issued files; the sheet's own “以此进行价格评分”
                    # row is the base column the operator must fill and check.
                    base = form_targets.price_scoring_base()
                    if base is not None:
                        targets = [base]
                paragraph = table.cell(index + offset, page).paragraphs[0]
                if targets:
                    field = targets[0].paragraph
                    name = form_names.setdefault(field, f"bid_form_{len(form_names) + 1:03d}")
                    _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                    linked.append(name)
                else:
                    _font(paragraph.add_run("待定位"), name=style.font_family, size=style.table_pt)
                if trace:
                    trace_row("price_prescribed_form" if targets else "price_prescribed_form_target_missing",
                              form_role=factor.lastgroup)
                continue
            bound_sections = {sid for sid, refs in requirements_by_section.items()
                              if refs & row_bindings[index]} if synthesized else ()
            proof_kind = proof_index_kind(original_factors, row_sources)
            person_proof = False
            if proof_kind is None and synthesized:
                # A manager's personal performance row is not a company-proof
                # row, but the attached contract pages are still the only place
                # it can be checked, so it points at the same page index.
                proof_kind = person_performance_index_kind(original_factors, row_sources)
                person_proof = proof_kind is not None
            if proof_kind in proof_indexes and is_slot(index, page):
                page_cell = table.cell(index + offset, page)
                markers = (_mounted_index_page_markers(page_cell, row[page].issue_refs)
                           if len(table.rows) == len(spec.rows) + offset else None)
                if markers is None:
                    if trace:
                        trace_row("mounted_proof_index_page_slot_unavailable", proof_index_kind=proof_kind)
                    continue
                if proof_kind not in index_bookmarks:
                    index_bookmarks[proof_kind] = reserve_bookmark("bid_attachment_index")
                _, name = index_bookmarks[proof_kind]
                eligible_issues = (_prescribed_page_slot_issues(spec, index, page, issues_by_id, material_page_slot_annotations)
                                   - independent_issues
                                   if native_original and owner == spec.section_id and table_occurrences[spec.table_id] == 1
                                   else set())
                paragraph = page_cell.paragraphs[0]
                paragraph.clear()
                _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                linked.append(name)
                removed = set()
                for marker, ref in markers:
                    if ref in eligible_issues:
                        removed.add(ref)
                    else:
                        paragraph._p.append(marker)
                if removed:
                    index_slot_projections.setdefault(proof_kind, {})[spec.table_id, index, page] = removed
                if response is not None and (preliminary or synthesized) and is_slot(index, response):
                    paragraph = table.cell(index + offset, response).paragraphs[0]
                    if not row[response].issue_refs:
                        paragraph.clear()
                    else:
                        paragraph.add_run(" ")
                    _font(paragraph.add_run(
                        "已附证明页见索引；项目经理个人业绩与任职证明待逐包核对（详见待补清单）" if person_proof
                        else "已附证明页见索引，适用条件待核"), name=style.font_family, size=style.table_pt)
                if trace:
                    trace_row("mounted_proof_index", proof_index_kind=proof_kind,
                              response_state="source_proof_applicability_pending" if response is not None
                              and (preliminary or synthesized) and is_slot(index, response) else "not_written")
                continue
            family_proofs = mounted_system_certificates(original_factors, mounted_proofs, sources) if synthesized else []
            if family_proofs and is_slot(index, page):
                paragraph = table.cell(index + offset, page).paragraphs[0]
                paragraph.clear()
                for position, (kind, image) in enumerate(family_proofs):
                    if position:
                        _font(paragraph.add_run("、"), name=style.font_family, size=style.table_pt)
                    name = proof_bookmark(image)
                    _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                    linked.append(name)
                resolved_cells.add((spec.table_id, index, page))
                if response is not None and (preliminary or synthesized) and is_slot(index, response):
                    response_paragraph = table.cell(index + offset, response).paragraphs[0]
                    if not row[response].issue_refs:
                        response_paragraph.clear()
                    status = ("已附" + "、".join(kind for kind, _ in family_proofs) +
                              "体系证书原件（见页码列）；有效期、认证范围与发证机构待核（详见待补清单）")
                    _font(response_paragraph.add_run(status), name=style.font_family, size=style.table_pt)
                if trace:
                    trace_row("mounted_system_certificate_family", proof_count=len(family_proofs),
                              proof_kinds=[kind for kind, _ in family_proofs],
                              response_state="source_proof_applicability_pending")
                continue
            qualification_rules = (qualification_bindings(original_factors, row_sources, requirements_by_id, sources)
                                   if synthesized else {})
            direct_proofs = mounted_company_proofs(original_factors, row_sources, mounted_proofs,
                                                  sources, package.company.name,
                                                  qualification_rules=qualification_rules) if row_sources else []
            if direct_proofs:
                if is_slot(index, page):
                    paragraph = table.cell(index + offset, page).paragraphs[0]
                    paragraph.clear()
                    for position, image in enumerate(dict.fromkeys(image for _, image in direct_proofs)):
                        if position:
                            _font(paragraph.add_run("、"), name=style.font_family, size=style.table_pt)
                        name = proof_bookmark(image)
                        _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                        linked.append(name)
                    # The page field indicates a mounted original. Any open business
                    # issue already associated with the prescribed cell remains open.
                    if not row[page].issue_refs:
                        resolved_cells.add((spec.table_id, index, page))
                if response is not None and (preliminary or synthesized) and is_slot(index, response):
                    paragraph = table.cell(index + offset, response).paragraphs[0]
                    names = "、".join(name for name, _ in direct_proofs)
                    status = (f"已附{names}扫描件（待经办复核）" if not synthesized else
                              "已定位所附原件，适用条件及其余要求待核（详见待补清单）")
                    if not row[response].issue_refs:
                        paragraph.clear()
                    else:
                        _font(paragraph.add_run(" "), name=style.font_family, size=style.table_pt)
                    _font(paragraph.add_run(status), name=style.font_family, size=style.table_pt)
                if trace:
                    trace_row("mounted_company_proof", proof_count=len(direct_proofs),
                              qualification_requirement_ids=sorted({rid for _, image in direct_proofs
                                  for rid in proof_by_paragraph[image].requirement_refs if rid in qualification_rules}),
                              attachment_ids=list(dict.fromkeys(proof_by_paragraph[image].attachment_id
                                                               for _, image in direct_proofs if image in proof_by_paragraph)),
                              response_state="source_proof_applicability_pending" if response is not None
                              and (preliminary or synthesized) and is_slot(index, response) else "not_written")
                continue
            if synthesized and len(original_factors) == 1:
                label = _index_key(original_factors[0])
                letter_field = letter_term_index_field(label) if preliminary else None
                targets, status, page_hint = [], None, "待定位"
                direct_names = []
                checklist_suffix = "（详见待补清单）"
                special = None
                if owner != "evaluation-index-technical" and _INDEX_QUOTE.fullmatch(label):
                    special = "quotation_prescribed_form"
                    roles = ("total",) if label == "报价唯一" else ("total", "detail")
                    targets = form_targets.locate(row_sources, roles)
                    status = ("按原表填报及核对报价" if targets else "报价原表位置待核")
                elif letter_field and (target := form_targets.locate_letter_term(letter_field, row_sources)):
                    special = "issuer_term_in_prescribed_letter"
                    targets = [target]
                    status, checklist_suffix = "已按采购原件填入原函，见对应页", ""
                elif preliminary and _INDEX_SERVICE_PERIOD.fullmatch(label):
                    special = "period_prescribed_form"
                    targets = form_targets.locate(row_sources, ("period",))
                    status = "服务期限响应位置待核"
                    if targets:
                        status = "原表服务期限栏待填写及复核" if targets[0].pending else "原表服务期限栏待经办复核"
                        if (is_slot(index, page) and not row[response].issue_refs
                                and form_targets.issuer_filled_period(targets[0], row_sources)):
                            status = "已按采购原件填入报价表，见对应页"
                            checklist_suffix = ""
                            special = "issuer_period_in_prescribed_form"
                elif letter_field and form_targets.owns_letter_term(letter_field):
                    special = "prescribed_letter_term_unresolved"
                    status = "原函对应字段待核"
                elif preliminary and _INDEX_ALL_SIGNATURES.fullmatch(label):
                    special = "whole_document_signing_review"
                    status, page_hint = "逐处核对整份文件签署与用印", "全文核对"
                elif preliminary and _INDEX_ALL_CONTENT.fullmatch(label):
                    special = "whole_document_content_review"
                    status, page_hint = "核对整份文件及商务、技术响应", "全文核对"
                elif _INDEX_PERSONNEL_PROOFS.fullmatch(label):
                    # The personnel chapter exists and is the only place the
                    # proof is filed; link it and keep the proofs pending.
                    person_targets = _index_matches(subject_labels, anchors, owner, proof_sections, subject_labels,
                                                    synthesized=True, bound_sections=bound_sections)
                    if len(person_targets) == 1:
                        special = "personnel_section_with_pending_proof"
                        direct_names = person_targets
                        status = "人员安排见本节；证书、劳动合同、社保待补（详见待补清单）"
                        checklist_suffix = ""
                    else:
                        special = "manual_personnel_proof_review"
                        status = "人员安排及证明待补/待核"
                if status:
                    if is_slot(index, page):
                        paragraph = table.cell(index + offset, page).paragraphs[0]
                        if direct_names:
                            paragraph.clear()
                            for position, name in enumerate(direct_names):
                                if position:
                                    _font(paragraph.add_run("、"), name=style.font_family, size=style.table_pt)
                                _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                                linked.append(name)
                            resolved_cells.add((spec.table_id, index, page))
                        elif targets:
                            paragraph.clear()
                            for position, (field, _) in enumerate(targets):
                                name = form_names.setdefault(field, f"bid_form_{len(form_names) + 1:03d}")
                                if position:
                                    _font(paragraph.add_run("、"), name=style.font_family, size=style.table_pt)
                                _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                                linked.append(name)
                            resolved_cells.add((spec.table_id, index, page))
                        else:
                            _font(paragraph.add_run(page_hint), name=style.font_family, size=style.table_pt)
                    if response is not None and is_slot(index, response):
                        paragraph = table.cell(index + offset, response).paragraphs[0]
                        _font(paragraph.add_run(status + checklist_suffix), name=style.font_family, size=style.table_pt)
                    if trace:
                        trace_row(special, response_state="review_action" if response is not None and is_slot(index, response)
                                  else "not_written", form_target_count=len(targets), external_page_hint=page_hint == "全文核对")
                    continue
            technical = not preliminary and (not synthesized or owner == "evaluation-index-technical")
            matches = []
            mounted_proof_required = bool(proof_kind) or requires_mounted_company_proof(original_factors, row_sources)
            if not mounted_proof_required:
                if technical and not any(_INDEX_PERSON_ROLE.search(label) for label in subject_labels):
                    matches = _technical_index_matches(subject_labels, technical_anchors, owner, bound_sections)
                    if trace:
                        attempts.append({"input": "technical_criterion", "strategy": "ranked_technical_heading",
                                         "candidate_count": len(matches), "bookmarks": matches[:12]})
                # A technical row asks for the bidder's own measures.  A section
                # that only files a company certificate is never that answer, so
                # the fallback for a technical row searches only real technical
                # headings instead of every anchored section.
                pool = ([(sid, name, title, ()) for sid, name, title, _ in technical_anchors]
                        if technical else anchors)
                for label_kind, labels in (("factor", factor_labels), ("criterion", criteria_labels)):
                    if matches:
                        break
                    attempt = {"input": label_kind} if trace else None
                    matches = _index_matches(labels, pool, owner, proof_sections, subject_labels,
                                             synthesized=synthesized, bound_sections=bound_sections, decision=attempt)
                    if trace:
                        attempts.append(attempt)
            strategy = ("mounted_proof_required_without_target" if mounted_proof_required else
                        attempts[-1]["strategy"] if attempts else "index_label_match")
            if (len(matches) == 1 or (synthesized and 1 < len(matches) <= 3)) and is_slot(index, page):
                paragraph = table.cell(index + offset, page).paragraphs[0]
                paragraph.clear()
                for position, name in enumerate(matches[:3]):
                    if position:
                        _font(paragraph.add_run("、"), name=style.font_family, size=style.table_pt)
                    _field(paragraph, f"PAGEREF {name} \\h", font=style.font_family, size=style.table_pt)
                    linked.append(name)
                resolved_cells.add((spec.table_id, index, page))
            response_state = "not_written"
            if response is not None and (preliminary or synthesized) and is_slot(index, response):
                target = section_by_bookmark.get(matches[0]) if len(matches) == 1 else None
                draft = _index_draft([*factor_labels, *criteria_labels], target, evidence)
                paragraph = table.cell(index + offset, response).paragraphs[0]
                if synthesized:
                    if target is None:
                        status = ("技术措施待编（本阶段技术正文留空，不得以证书页代替）；待核（详见待补清单）"
                                  if technical else "待核（详见待补清单）")
                        placeholder = table.cell(index + offset, page).paragraphs[0]
                        _font(placeholder.add_run("待编" if technical else "待定位"),
                              name=style.font_family, size=style.table_pt)
                    else:
                        status = ("待补/待核（详见待补清单）" if target not in evidence or evidence[target][-1]
                                  or _INDEX_DRAFT_PENDING.search(" ".join(factor_labels)) else "已定位响应，待经办核对")
                        if draft:
                            status = f"{draft}；{status}"
                    _font(paragraph.add_run(status), name=style.font_family, size=style.table_pt)
                    if trace:
                        trace_row(strategy, candidates=matches, response_state="draft_written" if draft else "pending_or_located")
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
                response_state = "draft_written" if draft else "pending_marker"
            if trace:
                trace_row(strategy, candidates=matches, response_state=response_state)
    for position, (kind, (number, name)) in enumerate(index_bookmarks.items()):
        write_mounted_proof_index(document, kind, proof_indexes[kind], style, package=package,
                                  title_bookmark=lambda paragraph: _index_bookmark(paragraph, number, name),
                                  image_bookmark=proof_bookmark,
                                  start_on_new_page=separate_proof_indexes and position == 0)
        mounted_index_slots.update(index_slot_projections.get(kind, {}))
    for paragraph, name in form_names.items():
        _index_bookmark(paragraph, next_id, name)
        next_id += 1


def _index_target_sections(sections):
    from .business_writing import CONDITION_PREFIX

    eligible, proofs, parents = set(), set(), []
    empty_headings = {}
    for section in sections:
        while parents and parents[-1].level >= section.level:
            parents.pop()
        if cover_heading(section.title):
            parents.clear()
            continue
        active_headings, inner_headings, populated = [], set(), set()
        substantive = bool(section.native_format)
        for block in section.blocks:
            if isinstance(block, HeadingBlock):
                while active_headings and active_headings[-1].level >= block.level:
                    active_headings.pop()
                active_headings.append(block)
                inner_headings.add(_index_key(block.text))
            elif (isinstance(block, (AttachmentBlock, ListBlock, TableBlock)) or
                  isinstance(block, ParagraphBlock) and not block.text.startswith(CONDITION_PREFIX) and not heading_or_pending(
                      block.text, active_headings[-1].text if active_headings else section.title)):
                substantive = True
                populated.update(_index_key(heading.text) for heading in active_headings)
        empty_headings[section.section_id] = inner_headings - populated - {_index_key(section.title)}
        if substantive:
            eligible.update(item.section_id for item in [*parents, section])
        if any(isinstance(b, AttachmentBlock) for b in section.blocks):
            proofs.add(section.section_id)
        parents.append(section)
    return eligible, proofs, empty_headings


def _review_after_page_refs(package, resolved_cells, *, performance_slots=None, self_check_slots=None,
                            mounted_index_slots=None):
    """Keep a pending issue if any unresolved cell or other block still cites it."""
    if not resolved_cells and not performance_slots and not self_check_slots and not mounted_index_slots:
        return package
    performance_slots = performance_slots or {}
    self_check_slots = self_check_slots or {}
    mounted_index_slots = mounted_index_slots or {}
    slot_ids = {ref for slots in (performance_slots, self_check_slots, mounted_index_slots)
                for refs in slots.values() for ref in refs}
    slot_issues = {item.issue_id: item for item in package.issues if item.issue_id in slot_ids}
    resolved, retained = set(), set()
    projected = {}
    for section in package.sections:
        for block in section.blocks:
            retained.update(block.issue_refs)
            if (isinstance(block, IssueBlock) and (issue := slot_issues.get(block.issue_id)) and
                    _independent_slot_issue_block(block, section.section_id, issue)):
                retained.add(block.issue_id)
            if isinstance(block, TableBlock):
                rows = []
                for row, cells in enumerate(block.table.rows):
                    values = []
                    for column, cell in enumerate(cells):
                        coordinate = (block.table.table_id, row, column)
                        removable = (cell.issue_refs if coordinate in resolved_cells else
                                     set(performance_slots.get(coordinate, ())) | self_check_slots.get(coordinate, set()) |
                                     mounted_index_slots.get(coordinate, set()))
                        remaining = [ref for ref in cell.issue_refs if ref not in removable]
                        if remaining != cell.issue_refs:
                            resolved.update(set(cell.issue_refs).difference(remaining))
                            if decisions_active():
                                record_decision("N6", "checklist_slot", f"{block.table.table_id}:r{row}c{column}",
                                                "references_removed", "resolved_page_index" if coordinate in resolved_cells
                                                or coordinate in mounted_index_slots else
                                                "performance_slot_projection" if coordinate in performance_slots else "authenticated_projection",
                                                table_id=block.table.table_id, section_id=section.section_id, row=row, column=column,
                                                requirement_ids=block.table.requirement_refs,
                                                removed_issue_ids=[ref for ref in cell.issue_refs if ref not in remaining],
                                                retained_issue_ids=remaining)
                            cell = cell.model_copy(update={"issue_refs": remaining})
                        retained.update(remaining)
                        values.append(cell)
                    rows.append(values)
                if rows != block.table.rows:
                    projected[block.table.table_id] = block.model_copy(update={"table": block.table.model_copy(update={"rows": rows})})
    cleared = resolved - retained
    if decisions_active():
        for ident in sorted(resolved):
            record_decision("N6", "checklist_issue_retention", ident, "removed" if ident in cleared else "retained",
                            "all_references_resolved" if ident in cleared else "other_references_open")
    if not projected:
        return package
    sections = [section.model_copy(update={"blocks": [
        projected.get(block.table.table_id, block) if isinstance(block, TableBlock) else block
        for block in section.blocks if not isinstance(block, IssueBlock) or block.issue_id not in cleared]})
        for section in package.sections]
    return package.model_copy(update={"sections": sections,
        "issues": [issue for issue in package.issues if issue.issue_id not in cleared]})


def _spare_row_issues(table):
    """待补 issues that only mark a spare, unlabelled line of a printed sheet.

    A prescribed grid often ends with empty lines the bidder may add rows to (the
    summary sheet, the other-fees sheet).  Those lines are part of the printed
    form, not company facts: the cells stay editable, but each cell must not
    become a待补 item, and the markers must not be written into the line because
    they are what makes a one-page source form spill onto a second page.  The
    caller applies this only to a page measured from the printed original, where
    a reserved line is genuinely part of the page rather than a field to fill.
    """
    rows = table.rows
    if len(rows) < 3 or len(table.columns) < 2:
        return set()
    header = max(1, int(table.header_from_columns), int(table.repeat_header_rows or 0))
    dropped, filled = set(), False
    for index, row in enumerate(rows):
        empty = not any((cell.text or "").strip() for cell in row)
        if index < header or not empty:
            filled = filled or not empty
            continue
        if not filled or sum(1 for cell in row if cell.issue_refs) < 2:
            continue
        dropped.update(ref for cell in row for ref in cell.issue_refs)
    return dropped


def _drop_slot_issues(package, dropped):
    """Keep a form's spare lines blank and editable instead of listing them as待補."""
    if not dropped:
        return package
    sections, changed = [], False
    for section in package.sections:
        blocks = []
        for block in section.blocks:
            if isinstance(block, IssueBlock) and block.issue_id in dropped:
                changed = True
                continue
            if isinstance(block, TableBlock) and any(ref in dropped for row in block.table.rows
                                                     for cell in row for ref in cell.issue_refs):
                rows = [[cell.model_copy(update={"issue_refs": [ref for ref in cell.issue_refs
                                                                if ref not in dropped]})
                         for cell in row] for row in block.table.rows]
                block = block.model_copy(update={"table": block.table.model_copy(update={"rows": rows})})
                changed = True
            blocks.append(block)
        sections.append(section.model_copy(update={"blocks": blocks}))
    if not changed:
        return package
    if decisions_active():
        for ident in sorted(dropped):
            record_decision("N6", "structural_blank_slot", ident, "removed", "unlabelled_spare_grid_row")
    return package.model_copy(update={"sections": sections,
                                      "issues": [issue for issue in package.issues
                                                 if issue.issue_id not in dropped]})


def _platform_copy_grid(document, spec, style):
    if len(spec.columns) != 2 or spec.header_from_columns or spec.merges or not spec.column_widths:
        return spec
    labels = [row[0].text for row in spec.rows]
    if not all(re.fullmatch(r"[\u3400-\u9fff]{2,8}[：:]", label) for label in labels):
        return spec
    page = document.sections[-1]
    available = page.page_width.pt - page.left_margin.pt - page.right_margin.pt
    label_width = max(len(label) for label in labels) * style.table_pt + 10
    label_ratio = min(.4, max(label_width / available, spec.column_widths[0] / sum(spec.column_widths)))
    return spec.model_copy(update={"column_widths": [label_ratio, 1 - label_ratio]})


_DOCX_BODY_ORDINAL = re.compile(r"word/document\.xml/body/block\[(\d+)\](?:/|;|$)")
_ISSUER_FORMAT_CHAPTER = re.compile(r"第[一二三四五六七八九十\d]+[章篇部分]+(?:投标|响应|应答)文件(?:格式|编制格式|模板)")
_NUMBERED_CHAPTER = re.compile(r"^(?:第[一二三四五六七八九十\d]+[章篇]|[一二三四五六七八九十\d]+[、.．])\s*\S")
_NUMBERED_SUBCHAPTER = re.compile(r"^[（(][一二三四五六七八九十\d]+[）)]\s*\S")
_ISSUER_CONTRACT_HEADING = re.compile(r"第[一二三四五六七八九十\d]+[章篇](?:合同|协议)(?:及主要条款|条款|文本|格式|文件|及其格式|条款及格式)?")
_ISSUER_CHAPTER = re.compile(r"第[一二三四五六七八九十\d]+[章篇](?:(?:招标|采购|询比)公告|"
                             r"(?:投标|响应|应答)人须知|评审办法|评分办法|采购人要求|合同(?:及主要条款|条款|文本))$")
_CHINESE_DIGITS = "零一二三四五六七八九"


@dataclass(frozen=True)
class _BidderHeading:
    ordinal: int
    title: str
    level: int


def _docx_heading_level(paragraph):
    props = paragraph._p.find(qn("w:pPr"))
    if props is not None and (outline := props.find(qn("w:outlineLvl"))) is not None:
        return {"0": 1, "1": 2}.get(outline.get(qn("w:val")))
    return {"Heading1": 1, "Heading2": 2}.get(paragraph.style.style_id)


def _docx_list_labels(document):
    """Read unambiguous single-level list labels in source document order."""
    from docx.opc.constants import RELATIONSHIP_TYPE

    numbering = document.part.part_related_by(RELATIONSHIP_TYPE.NUMBERING).element if any(
        rel.reltype == RELATIONSHIP_TYPE.NUMBERING for rel in document.part.rels.values()) else None
    if numbering is None:
        return {}
    value = lambda node, name: node.find(qn("w:" + name))
    definitions = {}
    for num in numbering.findall(qn("w:num")):
        abstract = value(num, "abstractNumId")
        if abstract is None or value(num, "lvlOverride") is not None:
            continue
        levels = numbering.xpath(f'w:abstractNum[@w:abstractNumId="{abstract.val}"]/w:lvl')
        if len(levels) != 1 or levels[0].get(qn("w:ilvl")) != "0":
            continue
        start, form, text = (value(levels[0], key) for key in ("start", "numFmt", "lvlText"))
        if start is None or form is None or text is None:
            continue
        start, form, text = (item.get(qn("w:val")) for item in (start, form, text))
        if (start and start.isdecimal() and form in {"chineseCounting", "decimal"}
                and text and re.fullmatch(r"(?:第%1[章篇]|%1[、.．]|[（(]%1[）)])", text)):
            definitions[num.numId] = (int(start), form, text)
    result, counts = {}, Counter()
    # A hidden restart in a table or content control makes the printed label
    # ambiguous. Count every numbering occurrence from the actual body tree.
    ordinal_by_element = {child: ordinal for ordinal, child in enumerate(document.element.body)}
    for paragraph in document.element.body.iter(qn("w:p")):
        props = value(paragraph, "pPr")
        numbering_props = value(props, "numPr") if props is not None else None
        if numbering_props is None or (number_id := value(numbering_props, "numId")) is None:
            continue
        key = number_id.val
        if key not in definitions:
            continue
        level = value(numbering_props, "ilvl")
        if level is not None and level.val != 0:
            continue
        start, form, text = definitions[key]
        ordinal = ordinal_by_element.get(paragraph)
        number = start + counts[key]
        counts[key] += 1
        if ordinal is None or form == "chineseCounting" and not 0 < number < 100:
            continue
        numeral = str(number)
        if form == "chineseCounting":
            tens, units = divmod(number, 10)
            numeral = ((_CHINESE_DIGITS[tens] if tens > 1 else "") + "十" if tens else "")
            numeral += _CHINESE_DIGITS[units] if units else ""
        result[ordinal] = text.replace("%1", numeral)
    return result


def _verified_bidder_headings(document, cover_ordinal):
    """Require a prescribed response wrapper and a TOC corroborated by its body."""
    paragraphs = {i: Paragraph(block, document._body) for i, block in enumerate(document.element.body)
                  if block.tag == qn("w:p")}
    lines = [(i, " ".join(p.text.split())) for i, p in paragraphs.items() if p.text.strip()]
    wrappers = [i for i, text in lines if i < cover_ordinal and _ISSUER_FORMAT_CHAPTER.fullmatch(re.sub(r"\s", "", text))]
    if len(wrappers) != 1:
        return (), 0
    remaining = [(i, text) for i, text in lines if i > cover_ordinal]
    for start, (_, text) in enumerate(remaining):
        if re.sub(r"\s", "", text) != "目录":
            continue
        entries = []
        for ordinal, entry in remaining[start + 1:]:
            if (not _NUMBERED_CHAPTER.match(entry) or _docx_heading_level(paragraphs[ordinal]) == 1
                    or entry in [title for _, title in entries]):
                break
            entries.append((ordinal, entry))
        if len(entries) < 2:
            continue
        entries_titles = {title for _, title in entries}
        stop = next((i for i, text in remaining if i > entries[-1][0] and text not in entries_titles and
                     _docx_heading_level(paragraphs[i]) == 1 and _ISSUER_CHAPTER.fullmatch(re.sub(r"\s", "", text))),
                    len(document.element.body))
        source = [(i, text) for i, text in remaining if entries[-1][0] < i < stop]
        body = []
        for _, title in entries:
            matches = [i for i, text in source if text == title and _docx_heading_level(paragraphs[i]) == 1]
            if len(matches) != 1:
                break
            body.append(_BidderHeading(matches[0], title, 1))
        if len(body) != len(entries) or body != sorted(body, key=lambda heading: heading.ordinal):
            continue
        labels = _docx_list_labels(document)
        for i, text in source:
            if i <= body[0].ordinal or any(heading.ordinal == i for heading in body):
                continue
            level = _docx_heading_level(paragraphs[i])
            if level == 2 and (i in labels or _NUMBERED_SUBCHAPTER.match(text)):
                body.append(_BidderHeading(i, labels.get(i, "") + text, level))
            elif (i in labels and level == 1 and i > body[len(entries) - 1].ordinal and
                  _NUMBERED_CHAPTER.match(labels[i] + text)):
                body.append(_BidderHeading(i, labels[i] + text, level))
            elif level == 1 and len(text) <= 45 and re.search(r"(?:承诺|声明|情况说明)(?:书|函)?[：:]?$", text):
                body.append(_BidderHeading(i, text, 2))
            elif re.fullmatch(r"(?:主动|专项|诚信|廉洁)?(?:声明|承诺|声明承诺)(?:函|书)?[：:]", text):
                body.append(_BidderHeading(i, text, 3))
        return tuple(sorted(body, key=lambda heading: heading.ordinal)), stop
    return (), 0


@dataclass(frozen=True)
class _BidderOutline:
    package: DocumentPackage
    before_sections: dict
    inline: dict
    continuation_sections: frozenset
    quiet_sections: frozenset
    evidence: dict


def _project_bidder_outline(package):
    """Reconcile only an independently verified bidder outline at export time."""
    empty = _BidderOutline(package, {}, {}, frozenset(), frozenset(), {})
    sections = {section.section_id: section for section in package.sections}
    cover = sections.get(package.prescribed_cover_section_id)
    if cover is None or cover.native_format is not None:
        return empty
    sources = {source.source_id: source for source in package.sources}
    requirements = {item.requirement_id: item for item in package.requirements}

    def requirement_sources(section):
        return {ref for identifier in section.requirement_refs for ref in requirements[identifier].source_refs}

    def ordinal(ref):
        match = _DOCX_BODY_ORDINAL.match(sources[ref].locator)
        return int(match[1]) if match else None

    def original_tender(ref):
        return sources[ref].kind == "tender" and sources[ref].provenance == "original"

    cover_refs = sorted(ref for ref in requirement_sources(cover) if original_tender(ref) and ordinal(ref) is not None)
    if not cover_refs or len({(sources[ref].path, sources[ref].sha256) for ref in cover_refs}) != 1:
        return empty
    source = sources[cover_refs[0]]
    if source.path.suffix.lower() != ".docx":
        return empty
    cover_ordinal = min(ordinal(ref) for ref in cover_refs)
    data = source.path.read_bytes()
    if sha256(data).hexdigest() != source.sha256:
        raise RenderingError("BIDDER_OUTLINE_SOURCE_HASH_MISMATCH")
    source_document = Document(BytesIO(data))
    headings, scope_end = _verified_bidder_headings(source_document, cover_ordinal)
    if not headings:
        return empty

    def local_ordinals(refs):
        return {ordinal(ref) for ref in refs if original_tender(ref) and sources[ref].path == source.path
                and sources[ref].sha256 == source.sha256 and ordinal(ref) is not None
                and ordinal(ref) < len(source_document.element.body)}

    def block_sources(block):
        return block.table.source_refs if isinstance(block, TableBlock) else block.source_refs

    first = headings[0].ordinal
    source_lines = {i: Paragraph(block, source_document._body).text for i, block in enumerate(source_document.element.body)
                    if block.tag == qn("w:p")}
    if re.sub(r"\s+", "", source_lines.get(cover_ordinal, "")) != re.sub(r"\s+", "", cover.title):
        return empty
    issuer_headings = [i for i, text in source_lines.items() if i < cover_ordinal and
                       re.match(r"^第[一二三四五六七八九十\d]+[章篇]", text.strip()) and
                       _docx_heading_level(Paragraph(source_document.element.body[i], source_document._body)) == 1]
    issuer_contract = [(start, stop) for start, stop in zip(issuer_headings, issuer_headings[1:]) if
                       _ISSUER_CONTRACT_HEADING.fullmatch(re.sub(r"\s", "", source_lines[start]))]
    technical = [heading for heading in headings if heading.level == 1 and
                 re.search(r"施工方案|技术(?:部分|文件|方案|响应)", format_key(heading.title))]
    finance = [heading for heading in headings if re.search(r"财务状况|财务报表|审计报告", format_key(heading.title))]
    other_material = [heading for heading in headings if heading.level == 1 and
                      format_key(heading.title) in {"其他材料", "其他资料"}]
    placements, projected, inline, review_reasons = {}, {}, {}, {}

    def owner(position):
        return next(heading for heading in reversed(headings) if heading.ordinal <= position)

    def chapter(position):
        return next(heading for heading in reversed(headings) if heading.ordinal <= position and heading.level == 1)

    def source_content(block):
        return isinstance(block, TableBlock) or isinstance(block, ParagraphBlock) and block.content_role == "neutral"

    # A restored form can coexist with a flat copy of the same text. Require
    # each actual source position in the copy's citation span to be represented.
    coverage = {}
    for section in package.sections:
        if section.document_role != "response" or section is cover:
            continue
        for block in section.blocks:
            if source_content(block) and (isinstance(block, TableBlock) or "\n" not in block.text):
                for position in local_ordinals(block_sources(block)):
                    if (isinstance(block, TableBlock) and source_document.element.body[position].tag == qn("w:tbl") or
                            isinstance(block, ParagraphBlock) and re.sub(r"\s+", "", block.text) ==
                            re.sub(r"\s+", "", source_lines.get(position, ""))):
                        coverage.setdefault(position, set()).add(section.section_id)

    def copied_source_content(section, anchor):
        paragraphs = [block for block in section.blocks if isinstance(block, ParagraphBlock)]
        if not paragraphs or any(not isinstance(block, (ParagraphBlock, IssueBlock)) for block in section.blocks):
            return False
        for block in paragraphs:
            if (block.content_role != "neutral" or len(block.source_refs) != 1 or
                    not (positions := local_ordinals(block.source_refs))):
                return False
            (position,) = positions
            ref = sources[block.source_refs[0]]
            through = re.search(r"; through=word/document\.xml/body/block\[(\d+)\](?:;|$)", ref.locator)
            stop = int(through[1]) if through and "\n" in block.text else position
            if not first <= position <= stop < scope_end or owner(stop) != anchor:
                return False
            required = [i for i in range(position, stop + 1) if i != anchor.ordinal and
                        (source_lines.get(i, "").strip() or source_document.element.body[i].tag == qn("w:tbl"))]
            if not required or any(not (coverage.get(i, set()) - {section.section_id}) for i in required):
                return False
        return True

    for section in package.sections:
        if section is cover or section.document_role != "response" or not section.render_body:
            continue
        refs = requirement_sources(section)
        direct = {ref for block in section.blocks if source_content(block) for ref in block_sources(block)}
        local = local_ordinals(refs | direct)
        body = {position for position in local if first <= position < scope_end}
        direct_body = {position for position in local_ordinals(direct) if first <= position < scope_end}
        exact_titles = {position for position in body if position == owner(position).ordinal and
                        format_key(section.title) == format_key(owner(position).title)}
        issue_only = all(isinstance(block, IssueBlock) for block in section.blocks)
        consistent_issue_scope = (body and issue_only and body == local and
                                  len({owner(position) for position in body}) == 1)
        applicant_content = any(isinstance(block, AttachmentBlock) or block.fact_refs or
                                isinstance(block, (ParagraphBlock, ListBlock)) and block.content_role == "proposal"
                                for block in section.blocks)
        all_technical = bool(section.requirement_refs) and all(
            requirements[rid].category == "technical" and requirements[rid].response_mode == "writing"
            for rid in section.requirement_refs)
        technical_support = bool(refs) and not applicant_content and all(original_tender(ref) and
            sources[ref].path != source.path for ref in refs) and re.fullmatch(
                r"拟投入(?:的)?(?:人员|物资设备|设备|主要设备|机具|劳动力)", format_key(section.title))
        free_commitment = not applicant_content and bool(section.requirement_refs) and all(
            requirements[rid].category == "qualification" and requirements[rid].response_mode == "fixed_text" and
            re.search(r"格式[\s：:]*(?:自行(?:拟定|编制)|自[拟制定])", requirements[rid].text)
            for rid in section.requirement_refs)
        if section.native_format is not None:
            continue
        if direct_body or exact_titles or consistent_issue_scope:
            candidate = exact_titles or direct_body or body
            position = min(candidate)
            anchor = owner(position)
            bound_inline = {}
            for index, block in enumerate(section.blocks):
                if isinstance(block, ParagraphBlock) and block.content_role == "neutral":
                    for heading in headings:
                        if (heading.ordinal in local_ordinals(block.source_refs) and heading != anchor
                                and format_key(heading.title) == format_key(block.text)):
                            bound_inline[index] = heading
            foreign_owners = {owner(p) for p in direct_body} - {anchor, *bound_inline.values()}
            if (foreign_owners and (not exact_titles or any(chapter(other.ordinal) != chapter(anchor.ordinal)
                                                          for other in foreign_owners))) or any(
                    heading.level == 1 for heading in bound_inline.values()):
                continue
            if copied_source_content(section, anchor):
                projected[section.section_id] = section.model_copy(update={"document_role": "review"})
                review_reasons[section.section_id] = "source_content_already_at_prescribed_destination"
                continue
            placements[section.section_id] = (anchor, position, "prescribed_body")
            inline.update({(section.section_id, index): heading for index, heading in bound_inline.items()})
        elif len(technical) == 1 and (all_technical or technical_support):
            placements[section.section_id] = (technical[0], 10**9, "technical_response")
        elif len(other_material) == 1 and free_commitment:
            placements[section.section_id] = (other_material[0], 10**9, "self_authored_commitment")
        elif (len(finance) == 1 and section.requirement_refs and any(isinstance(block, AttachmentBlock) for block in section.blocks) and
              all(requirements[rid].response_mode == "attachment" and re.search(r"财务|审计", requirements[rid].text)
                  for rid in section.requirement_refs)):
            placements[section.section_id] = (finance[0], 10**9, "financial_proof")
            projected[section.section_id] = section.model_copy(update={"title": "财务状况证明材料", "level": 3})
        elif (local and max(local) < first and all(local_ordinals((ref,)) for ref in refs | direct) and
              (not applicant_content or not any(isinstance(block, (TableBlock, AttachmentBlock)) for block in section.blocks)
               and any(all(start <= position < stop for position in local) for start, stop in issuer_contract))):
            projected[section.section_id] = section.model_copy(update={"document_role": "review"})
            review_reasons[section.section_id] = "issuer_content_before_bidder_body"

    quote_anchors = [head for head in headings if head.level == 2 and
                     re.fullmatch(r"(?:投标|响应)?报价", format_key(head.title))]
    if len(quote_anchors) == 1:
        anchor = quote_anchors[0]
        quote_notes = [re.sub(r"\s", "", text) for position, text in source_lines.items()
                       if anchor.ordinal <= position < scope_end and owner(position) == anchor]
        response = [section for section in package.sections if section.document_role == "response"]
        for index, section in enumerate(response):
            title = format_key(section.title)
            if (not re.fullmatch(r"工程量清单(?:报价表)?|(?:投标|响应|分项|分部分项工程)报价(?:汇总|明细)?表", title)
                    or not any(re.search(r"(?:格式见|格式详见)(?:所附|附件)?[《“]?" + re.escape(title), text)
                               for text in quote_notes)):
                continue
            root_refs = {ref for block in section.blocks if source_content(block) for ref in block_sources(block)}
            origin = {(sources[ref].path, sources[ref].sha256) for ref in root_refs
                      if original_tender(ref) and sources[ref].path != source.path}
            if len(origin) != 1 or section.section_id in placements:
                continue
            (attachment_identity,) = origin
            group = [section]
            for child in response[index + 1:]:
                if child.level <= section.level:
                    break
                tables = [block.table for block in child.blocks if isinstance(block, TableBlock)]
                if (not tables or any(not any(original_tender(ref) and (sources[ref].path, sources[ref].sha256) == attachment_identity
                                              for ref in table.source_refs) for table in tables)):
                    break
                group.append(child)
            if len(group) == 1:
                continue
            for item in group:
                placements[item.section_id] = (anchor, anchor.ordinal, "referenced_quotation_attachment")
                projected[item.section_id] = item.model_copy(update={"level": 3})

    by_id = lambda section: projected.get(section.section_id, section)
    ranks = {section.section_id: number for number, section in enumerate(package.sections)}
    selected = sorted(placements, key=lambda key: (placements[key][0].ordinal, placements[key][1], ranks[key]))
    if not selected:
        return empty
    before, seen, continuation, quiet, ordered = {}, set(inline.values()), set(), set(), []
    for identifier in selected:
        section = by_id(sections[identifier])
        anchor, _, reason = placements[identifier]
        parents = [head for head in headings if head.level == 1 and head.ordinal <= anchor.ordinal]
        targets = list(dict.fromkeys([parents[-1], anchor]))
        displays_anchor = False
        for target in targets:
            if target in seen:
                continue
            seen.add(target)
            if target is anchor and format_key(section.title) == format_key(anchor.title):
                section = section.model_copy(update={"title": anchor.title, "level": anchor.level})
                displays_anchor = True
            else:
                before.setdefault(identifier, []).append(target)
        if reason in {"technical_response", "self_authored_commitment"} and not displays_anchor:
            quiet.add(identifier)
            section = section.model_copy(update={"level": 2, "start_on_new_page": False})
        elif not displays_anchor:
            if reason == "prescribed_body" and (format_key(section.title).startswith("补充响应") or
                  format_key(section.title) == format_key(anchor.title)):
                continuation.add(identifier)
                section = section.model_copy(update={"level": min(anchor.level + 1, 3), "start_on_new_page": False})
            elif reason == "prescribed_body":
                section = section.model_copy(update={"level": min(anchor.level + 1, 3)})
        ordered.append(section)
    retained = [by_id(section) for section in package.sections if section.section_id not in placements]
    projected_package = package.model_copy(update={"sections": [*ordered, *retained]})
    evidence = {"basis": "native_docx_bidder_toc_confirmed_by_body_v1", "source_ref": source.source_id,
                "source_sha256": source.sha256,
                "headings": [{"title": item.title, "level": item.level,
                              "locator": f"word/document.xml/body/block[{item.ordinal}]"} for item in headings],
                "review_sections": [{"section_id": key, "reason": reason} for key, reason in review_reasons.items()],
                "placed_sections": [{"section_id": identifier, "heading_locator": f"word/document.xml/body/block[{placements[identifier][0].ordinal}]",
                                     "reason": placements[identifier][2]} for identifier in selected]}
    if decisions_active():
        for item in evidence["review_sections"]:
            identifier = item["section_id"]
            record_decision("N6", "bidder_outline.section", identifier, "review", item["reason"],
                            source_refs=sorted(requirement_sources(sections[identifier])))
        for item in evidence["placed_sections"]:
            identifier = item["section_id"]
            record_decision("N6", "bidder_outline.section", identifier, "placed", item["reason"],
                            source_ref=source.source_id, locator=item["heading_locator"])
    return _BidderOutline(projected_package, before, inline, frozenset(continuation), frozenset(quiet), evidence)


def _render_bid(package, *, high_risk_findings=(), quote_samples=None, quote_values=None, quote_seals=None, platform_copies=None,
                bidder_outline=None, performance_report=None, quotation_worksheets=None, material_page_slot_annotations=None):
    from .prescribed_self_check import prescribed_self_checks, project_prescribed_score_indexes, self_check_false_slot_issues
    from .proposal_diagrams import select_bid_diagrams, use_editable_progress_table
    from .source_format_rendering import prescribed_response_tables

    from .slots import structural_total_slots

    outline_prefixes = bidder_outline.before_sections if bidder_outline else {}
    continuation_sections = bidder_outline.continuation_sections if bidder_outline else frozenset()
    quiet_sections = bidder_outline.quiet_sections if bidder_outline else frozenset()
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
    cover_id = package.prescribed_cover_section_id
    body_sections = [section for section in package.sections if section.document_role == "response" and
                     section.render_body and section.section_id != cover_id]
    sources = {source.source_id: source for source in package.sources}
    summaries = _performance_summary_groups(package, body_sections, sources)
    layouts = _performance_card_layouts(package, body_sections, sources, summaries)
    performance_slots = _completed_performance_slots(package, body_sections, summaries, layouts)
    self_checks = {fill.table_id: fill for fill in prescribed_self_checks(package, body_sections, sources)}
    self_check_slots = self_check_false_slot_issues(self_checks.values(), body_sections, package.issues)
    package = _review_after_page_refs(package, set(), performance_slots=performance_slots,
                                      self_check_slots=self_check_slots)
    package, score_indexes = project_prescribed_score_indexes(package)
    score_heights = {item.spec.table_id: item.heights for item in score_indexes}
    document = _base_document(package, package.title)
    document.part._issuer_quote_seals = []
    document.part._quotation_slot_cells = set()
    style = package.style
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
    mounted_proofs, proof_rows, mounted_letter_terms = [], {}, []
    attachments = {item.attachment_id: item.title for item in package.attachments}
    native_page = False
    prior_partial = None
    body_sections = [section for section in package.sections if section.document_role == "response" and
                     section.render_body and section.section_id != cover_id]
    last_section = body_sections[-1] if body_sections else None
    ends_with_pending_items = (last_section is not None and last_section.native_format is None and
                              not last_section.start_on_new_page and bool(last_section.blocks) and
                              all(isinstance(block, IssueBlock) for block in last_section.blocks))
    record_samples = _bid_record_samples(body_sections, package.requirements, sources)
    written_record_samples, written_record_proofs = _written_bid_record_samples(
        body_sections, package.requirements, sources, record_samples)
    from .object_inspection_records import object_inspection_records

    inspection_records = object_inspection_records(body_sections, package.requirements, written_record_proofs)
    index_bindings = _render_synthesized_review_indexes(document, package, body_sections, index_tables, proof_rows)
    diagrams = select_bid_diagrams(body_sections, sources, package.requirements)
    use_editable_progress_table(package, sources, diagrams, high_risk_findings)
    landscape_tables, paste_areas, signing_lines = prescribed_response_tables(body_sections, sources)
    table_page = None
    from .response_outline import REVIEW_ONLY_HEADINGS, technical_appendix_number

    outline = []
    appendix_headings = set()
    for section in body_sections:
        prefixes = outline_prefixes.get(section.section_id, ())
        visible_top = section.section_id not in continuation_sections
        for prefix in prefixes:
            while outline and outline[-1].level >= prefix.level:
                outline.pop()
            outline.append(prefix)
        if visible_top:
            while outline and outline[-1].level >= section.level:
                outline.pop()
        diagnostic_parent = next((parent.title for parent in outline
                                  if format_key(parent.title) in REVIEW_ONLY_HEADINGS), "")
        parent_title = diagnostic_parent or (outline[-1].title if outline else "")
        if visible_top:
            outline.append(section)
        appendix = technical_appendix_number(section.title)
        # Page headings use the same in-document chapter instance even if the
        # chapter begins with a projected source heading.
        root = outline[0] if outline else section
        root_key = f"source:{root.ordinal}" if isinstance(root, _BidderHeading) else root.section_id
        duplicate_appendix = bool(appendix and (root_key, appendix) in appendix_headings)
        if appendix:
            appendix_headings.add((root_key, appendix))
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
            table_page = None
            from .source_format_rendering import render_native_section
            heading = render_native_section(document, package, section, append=append,
                previous_source_bottom=prior_partial[3] if append else None, index_tables=index_tables, parent_title=parent_title,
                omit_table_id=card[0].table_id if card else None,
                performance_summary_groups=summaries.get(section.section_id, ()))
            if duplicate_appendix:
                heading.style = "Normal"
            if heading.style.name.startswith("Heading"):
                index_headings.append((section.section_id, heading, related))
            remaining = _native_section_remainder(section)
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
                                        performance_summary_groups=summaries.get(section.section_id, ()),
                                        record_samples=record_samples, written_record_samples=written_record_samples,
                                        inspection_records=inspection_records,
                                        index_proofs=mounted_proofs)
            body_sections_seen += 1
            native_page = not (remaining or section_diagrams)
            last = next((m for m in reversed(partial.members) if m.role == "selected"), None) if partial else None
            prior_partial = (layout.source_sha256, partial.physical_page, last.ordinal, partial.scope_bbox[3]) if partial and native_page else None
            continue
        prior_partial = None
        first = section.blocks[0] if section.blocks else None
        card = layouts.get(section.section_id)
        initial_table_page = (landscape_tables.get(first.table.table_id) if isinstance(first, TableBlock) and
                              (not card or first.table.table_id != card[0].table_id) else None)
        heading_starts_page = (
            not native_page and table_page == initial_table_page and body_sections_seen > 0 and _section_starts_page(section)
        )
        if table_page != initial_table_page:
            table_page = _switch_table_page(document, style, initial_table_page,
                                            empty_section=not body_sections_seen and not index_tables)
            native_page = False
        elif native_page:
            page = document.add_section(WD_SECTION_START.NEW_PAGE)
            _geometry(page, style)
            _page_furniture(page, style, numbered=True)
            native_page = False
        body_sections_seen += 1
        heading_style = None if duplicate_appendix else response_heading_style(section.title, section.level, parent_title)
        platform_copy = section.section_id in (platform_copies or {})
        heading_title = display_response_heading(section.title) + ("（展示副本）" if platform_copy else "")
        for offset, prefix in enumerate(prefixes):
            heading = document.add_paragraph(prefix.title, f"Heading {prefix.level}")
            index_headings.append((section.section_id, heading, related))
            if offset == 0 and body_sections_seen > 1 and (heading_starts_page or prefix.level == 1):
                heading.paragraph_format.page_break_before = True
        if visible_top:
            if section.section_id in quiet_sections:
                heading_style = None
            heading = document.add_paragraph(heading_title, heading_style)
            if heading_starts_page and not prefixes:
                # A break-only paragraph can overflow a full preceding page and leave a blank page.
                heading.paragraph_format.page_break_before = True
            if heading_style is None:
                for run in heading.runs:
                    run.bold = True
            if section is last_section and ends_with_pending_items:
                heading.paragraph_format.keep_with_next = True
            if heading_style:
                generated_headings.append((heading, section.requirement_refs, True))
                index_headings.append((section.section_id, heading, related))
        if platform_copy:
            _plain(document, "从招标项目附件取得原表，按本次投标编制工具核对填报、签章及上传位置。",
                   style, size=style.table_pt, keep_next=True)
        table_page = _render_section_content(document, package, section, seen_attachment_groups=seen_attachment_groups,
                                generated_headings=generated_headings, index_tables=index_tables,
                                index_headings=index_headings, parent_title=parent_title,
                                diagrams=diagrams.get(section.section_id, ()),
                                performance_cards=layouts.get(section.section_id),
                                performance_summary_groups=summaries.get(section.section_id, ()),
                                landscape_tables=landscape_tables, table_page=table_page,
                                paste_areas=paste_areas, signing_lines=signing_lines,
                                record_samples=record_samples, written_record_samples=written_record_samples,
                                inspection_records=inspection_records,
                                index_proofs=mounted_proofs, quote_samples=quote_samples, quote_values=quote_values,
                                quote_seal=(quote_seals or {}).get(section.section_id),
                                platform_copy=platform_copy, inline_outline=bidder_outline.inline if bidder_outline else None,
                                quiet_outline=section.section_id in quiet_sections, mounted_letter_terms=mounted_letter_terms,
                                quotation_worksheets=quotation_worksheets)
    eligible, proofs, empty_headings = _index_target_sections(body_sections)
    resolved_cells, mounted_index_slots = set(), {}
    _link_review_indexes(document, index_headings, index_tables, style, eligible, proofs, empty_headings, resolved_cells,
                         _index_evidence(package, body_sections), index_bindings, body_sections, package, proof_rows,
                         mounted_proofs, quote_values, mounted_index_slots=mounted_index_slots,
                         separate_proof_indexes=not ends_with_pending_items,
                         material_page_slot_annotations=material_page_slot_annotations or {},
                         mounted_letter_terms=mounted_letter_terms, performance_report=performance_report)
    for _, table, spec in index_tables:
        if heights := score_heights.get(spec.table_id):
            for row, height in zip(table.rows, heights, strict=True):
                row.height = Pt(height)
                row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        if fill := self_checks.get(spec.table_id):
            offset = len(table.rows) - len(spec.rows)
            if not offset:
                header = table.rows[0]
                props = header._tr.get_or_add_trPr()
                if props.find(qn("w:tblHeader")) is None:
                    props.append(OxmlElement("w:tblHeader"))
                for cell in header.cells:
                    for paragraph in cell.paragraphs:
                        paragraph.paragraph_format.keep_with_next = True
            for row, text in fill.slot_text.items():
                paragraph = table.cell(row + offset, 1).paragraphs[0]
                gap = " " if paragraph.text else ""
                run = paragraph.add_run(text + gap)
                _font(run, name=style.font_family, size=style.table_pt)
                first = paragraph._p.pPr
                paragraph._p.insert(1 if first is not None else 0, run._r)
    document.part._resolved_review_index_cells = resolved_cells | structural_cells
    document.part._resolved_mounted_index_slots = mounted_index_slots
    document.part._resolved_performance_slots = performance_slots
    document.part._resolved_self_check_slots = self_check_slots
    document.part._prescribed_self_check_proofs = [fill.evidence() for fill in self_checks.values()]
    document.part._prescribed_score_indexes = score_indexes
    document.part._written_record_sample_proofs = written_record_proofs
    document.part._inspection_record_proofs = [proof for group in inspection_records.values() for proof in group.evidence]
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


def _render_issues(package, *, business_actions=()):
    from .review_document import mark_summary_target, task_list_catalog, write_business_actions, write_operator_summary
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
    write_business_actions(document, package, business_actions)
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


def _compact_text(value):
    return re.sub(r"[\s\u3000]+", "", value or "")


def _expected_form_rows(section):
    """Rows a section's own frozen source text says the original form has."""
    rows = []
    for block in section.blocks:
        if block.kind != "paragraph":
            continue
        for line in block.text.splitlines():
            if "\t" not in line:
                continue
            cells = [cell.strip() for cell in line.split("\t")]
            if len(cells) >= 2:
                rows.append(cells)
    return rows


def _saved_word_tables(path):
    """Read body-order headings and tables from the serialized document."""
    document = Document(path)
    items, heading = [], ""
    for block in document.element.body:
        if block.tag == qn("w:p"):
            paragraph = Paragraph(block, document._body)
            if paragraph.style is not None and paragraph.style.name.startswith("Heading"):
                heading = _compact_text(paragraph.text)
            continue
        if block.tag == qn("w:tbl"):
            items.append(("table", heading, block))
    tables = []
    for _, heading_text, block in items:
        signature = _grid_signature(block)
        rows = []
        for row in block.findall(qn("w:tr")):
            cells = []
            for cell in row.findall(qn("w:tc")):
                cells.append("".join(node.text or "" for node in cell.iter(qn("w:t"))))
            rows.append(cells)
        tables.append({"heading": heading_text, "rows": rows, "signature": signature})
    return tables


def _remove_issue_markers(document, issue_ids):
    """Remove the body notice of an issue the saved Word itself answered."""
    removed = []
    body = document.element.body
    for paragraph in list(body.iter(qn("w:p"))):
        if paragraph.getparent() is not body:
            continue
        text = "".join(node.text or "" for node in paragraph.iter(qn("w:t")))
        if any(f"【待补 {ident}：" in text or f"【待补 {ident}】" in text for ident in issue_ids):
            body.remove(paragraph)
            removed.append(text[:60])
    return removed


def _locator_ordinal(source):
    match = re.match(r"word/document\.xml/body/block\[(\d+)\]", source.locator or "")
    return int(match.group(1)) if match else None


def _source_identity(package, refs):
    sources = {source.source_id: source for source in package.sources}
    return [(sources[ref].path, sources[ref].sha256, _locator_ordinal(sources[ref]))
            for ref in refs if ref in sources and sources[ref].kind == "tender"]


def _heading_chapter(path, ordinal):
    """If the block is a Heading paragraph, return its chapter block range."""
    from docx.text.paragraph import Paragraph

    if ordinal is None or not Path(path).exists():
        return None
    document = Document(path)
    body = document.element.body
    if ordinal >= len(body) or body[ordinal].tag != qn("w:p"):
        return None
    paragraph = Paragraph(body[ordinal], document._body)
    if paragraph.style is None or not paragraph.style.name.startswith("Heading"):
        return None
    stop = len(body)
    for index in range(ordinal + 1, len(body)):
        if body[index].tag != qn("w:p"):
            continue
        candidate = Paragraph(body[index], document._body)
        if candidate.style is not None and candidate.style.name.startswith("Heading"):
            stop = index
            break
    return ordinal, stop


def _fixed_rows_match(expected_rows, actual):
    """Coordinate-wise fixed cells: transposing labels and values must fail."""
    if len(expected_rows) != len(actual):
        return None
    if any(len(expect) != len(row) for expect, row in zip(expected_rows, actual)):
        return None
    matched = 0
    for expect, row in zip(expected_rows, actual):
        for column, value in enumerate(expect):
            if not value or not value.strip():
                continue
            if _compact_text(value) != row[column]:
                return None
            matched += 1
    return matched


def _grid_signature(table):
    """Row/column merge shape of a native table, in document order."""
    signature = []
    for row in table.findall(qn("w:tr")):
        for cell in row.findall(qn("w:tc")):
            properties = cell.find(qn("w:tcPr"))
            span, merge = 1, None
            if properties is not None:
                grid_span = properties.find(qn("w:gridSpan"))
                if grid_span is not None:
                    span = int(grid_span.get(qn("w:val"), 1))
                vertical = properties.find(qn("w:vMerge"))
                if vertical is not None:
                    merge = vertical.get(qn("w:val")) or "continue"
            signature.append((span, merge))
    return signature


def _source_table_rows(package, refs):
    """Read the original table grid from the frozen DOCX block, not the plan."""
    sources = {source.source_id: source for source in package.sources}
    for ref in refs:
        source = sources.get(ref)
        if source is None or source.path.suffix.lower() != ".docx" or not source.path.exists():
            continue
        if sha256(source.path.read_bytes()).hexdigest() != source.sha256:
            continue
        ordinal = _locator_ordinal(source)
        if ordinal is None:
            continue
        document = Document(source.path)
        body = document.element.body
        if ordinal >= len(body) or body[ordinal].tag != qn("w:tbl"):
            continue
        rows = []
        for row in body[ordinal].findall(qn("w:tr")):
            cells = []
            for cell in row.findall(qn("w:tc")):
                cells.append("".join(node.text or "" for node in cell.iter(qn("w:t"))))
            rows.append(cells)
        if rows:
            return {"rows": rows, "signature": _grid_signature(body[ordinal])}
    return None


def _block_source_refs(block):
    return list(getattr(block, "source_refs", ())) if block.kind != "table" else list(block.table.source_refs)


def _reconcile_section_content_issues(package, document, path):
    """Bind the saved table to the target's source block and fixed cells.

    The rendered table's own source cannot authorise itself: allowed sources
    come from the target requirement and the section's non-table content.  When
    the target source is a heading, the candidate block must lie inside that
    chapter, which separates another chapter of the same file.  Fixed cells are
    compared by coordinate so swapped labels and values keep the issue.
    """
    candidates = [issue for issue in package.issues
                  if issue.action.startswith("补充该章节原始格式") or issue.title == "指定章节内容待补"]
    if not candidates:
        return package, []
    tables = _saved_word_tables(path)
    sections = {section.section_id: section for section in package.sections}
    requirements = {item.requirement_id: item for item in package.requirements}
    resolved, records = set(), []
    for issue in candidates:
        section = sections.get(issue.section_id)
        if section is None:
            continue
        heading = _compact_text(section.title)
        under = [table for table in tables if table["heading"] and (
            table["heading"] == heading or heading.startswith(table["heading"]) and len(table["heading"]) >= 6)]
        if not under:
            continue
        target_refs = [ref for rid in issue.requirement_refs if rid in requirements
                       for ref in requirements[rid].source_refs]
        target = _source_identity(package, target_refs)
        section_refs = [ref for block in section.blocks if block.kind != "table"
                        for ref in getattr(block, "source_refs", ())]
        allowed = {(entry[0], entry[1]) for entry in [*target, *_source_identity(package, section_refs)]}
        chapters = [bounds for entry in target if (bounds := _heading_chapter(entry[0], entry[2]))]
        for table in under:
            actual = [[_compact_text(cell) for cell in row] for row in table["rows"]]
            for other in package.sections:
                native = [block for block in other.blocks if block.kind == "table" and any(
                    (entry[0], entry[1]) in allowed for entry in _source_identity(package, block.table.source_refs))]
                for block in other.blocks:
                    if native and block.kind != "table":
                        # A native table of the same frozen source controls the
                        # geometry; a tab transcription cannot overrule it.
                        continue
                    if block.kind == "table":
                        refs = list(block.table.source_refs)
                        evidence = _source_table_rows(package, refs)
                        if evidence is None:
                            continue
                        expected_rows = evidence["rows"]
                        if evidence["signature"] != table["signature"]:
                            continue
                    else:
                        expected_rows = _expected_form_rows(other)
                        refs = list(block.source_refs)
                        if not expected_rows or block.kind != "paragraph":
                            continue
                    identity = _source_identity(package, refs)
                    if not identity or any((entry[0], entry[1]) not in allowed for entry in identity):
                        continue
                    if chapters:
                        ordinals = {entry[2] for entry in identity if entry[2] is not None}
                        if not any(bounds[0] <= ordinal < bounds[1] for bounds in chapters for ordinal in ordinals):
                            continue
                    matched = _fixed_rows_match(expected_rows, actual)
                    if matched is None or matched < 3:
                        continue
                    resolved.add(issue.issue_id)
                    records.append({"issue_id": issue.issue_id, "section_id": section.section_id,
                                    "content_section_id": other.section_id, "heading": table["heading"],
                                    "row_count": len(actual), "column_count": len(actual[0]),
                                    "fixed_cells_checked": matched,
                                    "first_column_labels": [row[0] for row in actual]})
                    record_decision("N6", "section_content_saved_word", issue.issue_id, "resolved",
                                    "same_source_original_table_present", section_id=section.section_id,
                                    content_section_id=other.section_id, row_count=len(actual),
                                    column_count=len(actual[0]), fixed_cells_checked=matched,
                                    heading=table["heading"])
                    break
                if issue.issue_id in resolved:
                    break
            if issue.issue_id in resolved:
                break
        if issue.issue_id not in resolved:
            record_decision("N6", "section_content_saved_word", issue.issue_id, "retained",
                            "no_same_source_table_under_heading")
    if not resolved:
        return package, records
    removed = _remove_issue_markers(document, resolved)
    if removed:
        document.save(path)
    return package.model_copy(update={"issues": [issue for issue in package.issues
                                                 if issue.issue_id not in resolved]}), records


def _deviation_grid(spec, sources):
    """A blank deviation/offset form that must be decided as one stance."""
    title = spec.title or ""
    header = [cell.text for cell in spec.rows[0]] if spec.rows else []
    text = title + " " + " ".join(header)
    if not re.search(r"(?:商务|合同|技术|规格)[^，。；]{0,10}(?:偏离|偏差)表", text):
        return None
    if not any(re.fullmatch(r"\s*(?:偏离|偏差)(?:情况)?\s*", cell) for cell in header):
        return None
    start = min(spec.repeat_header_rows, len(spec.rows) - 1)

    def blank(text):
        return not re.sub(r"[\s\u3000]", "", text or "")

    blank_cells, filled_cells = [], []
    for row in range(start, len(spec.rows)):
        if all(blank(cell.text) for cell in spec.rows[row]):
            blank_cells.extend((row, column) for column, cell in enumerate(spec.rows[row]) if cell.issue_refs)
        else:
            filled_cells.extend((row, column) for column, cell in enumerate(spec.rows[row]) if cell.issue_refs)
    if len(blank_cells) < 4:
        return None
    label = "商务偏离" if re.search(r"商务|合同", title) else "技术偏离"
    return {"label": label, "cells": blank_cells, "filled_cells": filled_cells,
            "issue_ids": list(dict.fromkeys(ref for row, column in blank_cells
                                            for ref in spec.rows[row][column].issue_refs))}


def render_package(package: DocumentPackage, output_dir: Path, *, diagnostic: bool = False,
                   review_document_mode: str = "full_trace", material_review_report=None, material_field_review=(),
                   field_review_identity=None, material_page_slot_annotations=None,
                   glyph_maps=None,
                   high_risk_findings=(), audit_scope_status="not_run", format_findings=(), platform_form_handoff=None) -> dict:
    """Assemble the companion files completely and exclusively; never overwrite results.

    Pagination uses real Word fields. The caller must visually verify the
    target Word/WPS render. M1 embeds only verified PNG/JPEG attachment bytes.
    """
    from dataclasses import asdict

    from .operator_summary import project_business_actions, project_business_issue_display
    from .prescribed_self_check import project_prescribed_score_indexes
    from .quotation_forms import issued_quotation_sheets
    from .source_format_rendering import issuer_quotation_projection, platform_form_display_sections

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
    bidder_outline = _project_bidder_outline(package)
    package = bidder_outline.package
    worksheet_failures = []
    quotation_worksheets = issued_quotation_sheets(package, failures=worksheet_failures)
    business_actions = project_business_actions(package, quotation_worksheets=quotation_worksheets,
                                                quotation_worksheet_failures=worksheet_failures)
    package, historical_business_issues = project_business_issue_display(package, business_actions)
    package = _insert_tax_slots(package)
    condition_report = None
    if review_document_mode == "layered":
        from .review_document import apply_performance_condition_issues, performance_condition_report

        condition_report = performance_condition_report(package, material_review_report,
                                                        material_field_review,
                                                        run_identity=field_review_identity)
        package = apply_performance_condition_issues(package, condition_report)
    platform_forms = ()
    platform_copies = {}
    if review_document_mode == "layered" and platform_form_handoff is not None:
        from .review_document import _platform_form_review

        platform_forms = _platform_form_review(package, platform_form_handoff, ())["forms"]
        platform_copies = platform_form_display_sections(package, platform_forms)
    quote_fills, quote_samples, quote_seals = issuer_quotation_projection(package, platform_forms)
    # Only Word values are projected. Review links and the checklist continue
    # to authenticate the original, still-blank prescribed grid.
    quote_values = {}
    for (table_id, row, column), proof in quote_fills.items():
        quote_values.setdefault(table_id, {})[row, column] = proof
    package = _review_after_page_refs(package, set(),
        self_check_slots={key: {proof["issue_id"]} for key, proof in quote_fills.items()})
    output_dir.mkdir(parents=True, exist_ok=True)
    published = []
    try:
        with tempfile.TemporaryDirectory(prefix=".render-", dir=output_dir) as staging:
            staged = {key: Path(staging) / path.name for key, path in targets.items()}
            bid = _render_bid(package, high_risk_findings=high_risk_findings, quote_samples=quote_samples,
                              quote_values=quote_values, quote_seals=quote_seals, platform_copies=platform_copies,
                              bidder_outline=bidder_outline, performance_report=condition_report,
                              quotation_worksheets=quotation_worksheets,
                              material_page_slot_annotations=material_page_slot_annotations)
            # The checklist must follow the table that was actually saved, not
            # the plan that predates an export-time outline projection.
            bid.save(staged["bid_docx"])
            package, section_content_records = _reconcile_section_content_issues(package, bid, staged["bid_docx"])
            package = _drop_slot_issues(package, set(getattr(bid.part, "_structural_slot_issues", ())))
            package = _review_after_page_refs(package, bid.part._resolved_review_index_cells | bid.part._quotation_slot_cells,
                                              performance_slots=bid.part._resolved_performance_slots,
                                              self_check_slots=bid.part._resolved_self_check_slots,
                                              mounted_index_slots=bid.part._resolved_mounted_index_slots)
            package, _ = project_prescribed_score_indexes(package, bid.part._prescribed_score_indexes)
            review_index = None
            documents = {"bid_docx": bid}
            if review_document_mode == "task_list":
                from .review_document import render_task_list
                issues, review_index = render_task_list(package, material_review_report=material_review_report,
                                                        glyph_maps=glyph_maps, business_actions=business_actions)
            elif review_document_mode == "layered":
                from .review_document import render_layered_review
                issues, appendix, review_index = render_layered_review(package, bid,
                    material_review_report=material_review_report, material_field_review=material_field_review,
                    glyph_maps=glyph_maps,
                    high_risk_findings=high_risk_findings, audit_scope_status=audit_scope_status,
                    format_findings=format_findings, executive_front=True, platform_form_handoff=platform_form_handoff,
                    business_actions=business_actions, field_review_identity=field_review_identity,
                    condition_report=condition_report)
                documents["review_appendix_docx"] = appendix
            else:
                issues = _render_issues(package, business_actions=business_actions)
            if business_actions:
                if review_index is None:
                    review_index = {"mode": review_document_mode, "schema_version": "review-document-index-v2"}
                review_index["business_actions"] = [asdict(action) for action in business_actions]
            if historical_business_issues:
                review_index["business_issue_display_originals"] = historical_business_issues
            if section_content_records:
                if review_index is None:
                    review_index = {"mode": review_document_mode, "schema_version": "review-document-index-v2"}
                review_index["section_content_reconciliation"] = section_content_records
            if review_document_mode == "layered":
                from .review_document import append_performance_condition_summary
                append_performance_condition_summary(issues, condition_report, table_style=package.style)
            documents["issues_docx"] = issues
            for key, document in documents.items():
                if diagnostic:
                    _mark_diagnostic(document, package)
                _clean_body_pagination(document)
                _keep_table_captions(document)
                document.save(staged[key])
                _trace_saved_word(document, staged[key], key)
            verified_actions = _verify_business_action_rows(staged["issues_docx"], business_actions)
            if verified_actions and review_index is not None:
                review_index["business_action_word_rows"] = verified_actions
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
        if bidder_outline.evidence:
            review_index["bidder_outline"] = bidder_outline.evidence
        if bid.part._written_record_sample_proofs:
            review_index["written_record_samples"] = bid.part._written_record_sample_proofs
        if bid.part._inspection_record_proofs:
            review_index["object_inspection_records"] = bid.part._inspection_record_proofs
        if bid.part._prescribed_self_check_proofs:
            review_index["prescribed_self_check"] = bid.part._prescribed_self_check_proofs
        if bid.part._prescribed_score_indexes:
            review_index["prescribed_score_indexes"] = [item.evidence for item in bid.part._prescribed_score_indexes]
        if quote_fills:
            review_index["issuer_quotation_fills"] = [
                {"table_id": table_id, "row": row, "column": column, **proof}
                for (table_id, row, column), proof in quote_fills.items()]
        if quote_samples:
            review_index["grouped_quotation_sample_issues"] = [
                {"table_id": table_id, "issue_ids": sorted(markers)} for table_id, markers in quote_samples.items()]
        if bid.part._issuer_quote_seals:
            review_index["issuer_quotation_seals"] = bid.part._issuer_quote_seals
        if platform_copies:
            review_index["platform_form_display_copies"] = [
                {"section_id": section_id, "source_id": form["source_id"], "source_sha256": form["source_sha256"]}
                for section_id, form in platform_copies.items()]
        result["review_document_index"] = review_index
        result["warnings"][1] = "按编号核对待补与办理事项；完整来源原文见清单中的原文附录。"
    if review_document_mode == "layered":
        cover_ids = review_index.get("cover_issue_ids", ())
        result["issue_ids"] = [*review_index["body_issue_ids"], *cover_ids]
        result["warnings"][1] = ("按办理编号核对主清单，完整原文和办理来源见《办理与诊断附录》。" if cover_ids else
                                 "按正文编号核对主清单；完整原文和办理来源见《办理与诊断附录》。")
    return result
