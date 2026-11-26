"""Locate qualification clauses and personnel form remarks in frozen N1."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property
import re

from .storage import digest


_CN = "一二三四五六七八九十百"
_NUMBERED = re.compile(r"^([1-9]\d{0,2}(?:[.．][1-9]\d{0,2})*)(?![.．]\d|\d)([.．、]\s*|\s+|)(\S.*)$")
_QUANTITY = re.compile(r"^(?:人|个|天|年|月|日|次|项|份|台|元|万元|米|吨)(?=$|[，、。；：！？,.;:!?）)\s]|[至以])")
_ASCII_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_CHAPTER = re.compile(rf"^第([1-9]\d*|[{_CN}]+)(章|节|部分|篇|卷)\s*(.+)$")
_CHINESE = re.compile(rf"^([{_CN}]+)[、.．]\s*(.+)$")
_TOC_LEADERS = re.compile(r"(?:[.·…．‥]\s*){3,}\d+\s*$")
_QUALIFICATION = re.compile(r"(?:(?:(?:投标|竞标|响应|应答|申请)人|供应商|投标方)(?:的)?)?(?:资格|资质)(?:条件|要求|标准)(?:(?:及|和)(?:审查办法|证明材料))?[：:]?")
_PERSON = re.compile(
    r"项目经理[（(](?:项目)?负责人[）)]|项目负责人[（(]项目经理[）)]|"
    r"项目(?:技术|安全|质量)?负责人|项目经理|(?:技术|安全|质量|施工|现场)负责人|"
    r"现场(?:工作)?人员|专职安全(?:管理人员|员)|检测人员|(?:项目组?|拟派)(?:主要)?人员"
)
_FORM = re.compile(r"[^。！？；：:]{0,28}(?:表|表格)(?:及[^。！？；：:]{1,12})?(?:[（(]续[）)])?")
_NOTE = re.compile(r"^\s*(?:备\s*注|注(?:释)?|说\s*明)(?:[（(]续[）)])?(?:\s*[：:]\s*|[^\S\r\n]*(?:[\r\n]+|$))")
_EVIDENCE = re.compile(r"资格|资质|学历|职称|经验|劳动合同|聘用合同|社保|社会保险|工作经历|业绩|证书|证明|承诺|人员信息|须|需|应当")
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
_ENUM = re.compile(rf"(?P<marker>[{_CIRCLED}]|[（(](?P<arabic>[1-9]\d*)[）)])")
_PRINTED_PAGE = re.compile(r"[-－—]?\s*(\d{1,4})\s*[-－—]?")
_PDF_LINE = re.compile(r"pdf/page\[\d+\]/line\[\d+\]")
_TERMINAL = re.compile(r"[。；;！？!?）)]\s*$")


def _compact(value):
    return re.sub(r"\s+", "", value)


@dataclass(frozen=True)
class _Line:
    block: dict
    page: int | None
    start: int = 0
    end: int = 0
    row: int | None = None
    col: int | None = None

    @property
    def value(self):
        text = self.block["text"] if self.row is None else self.block["rows"][self.row][self.col]
        return text[self.start:self.end]

    @property
    def kind(self):
        return self.block["kind"]

    @property
    def native(self):
        return (self.block.get("origin") == "native" and not self.block.get("read_disposition")
                and not self.block.get("illustration_source_use"))

    def reference(self, left=0, right=None):
        ref = {"block_id": self.block["block_id"], "page": self.page}
        if self.row is not None:
            ref.update(row=self.row, col=self.col)
        if self.end > self.start:
            ref.update(start_char=self.start + left, end_char=self.end if right is None else self.start + right)
        return ref


@dataclass(frozen=True)
class _SourceText:
    lines: list[_Line]

    @cached_property
    def layout(self):
        parts, offsets, previous, size = [], [], None, 0
        for line in self.lines:
            if previous is not None:
                gap = (line.block["text"][previous.end:line.start]
                       if previous.block is line.block and line.kind == "paragraph" else "\n")
                parts.append(gap)
                size += len(gap)
            value = line.value
            offsets.append((line, size, size + len(value)))
            parts.append(value)
            size += len(value)
            previous = line
        return "".join(parts), offsets

    @property
    def value(self):
        return self.layout[0]

    def excerpt(self, start, end):
        value = self.value
        while start < end and value[start].isspace():
            start += 1
        while end > start and value[end - 1].isspace():
            end -= 1
        refs = []
        for line, offset, stop in self.layout[1]:
            left, right = max(start, offset), min(end, stop)
            if left < right:
                ref = line.reference(left - offset, right - offset)
                if refs and refs[-1]["block_id"] == ref["block_id"] and line.row is None:
                    refs[-1]["end_char"] = ref["end_char"]
                else:
                    refs.append(ref)
        return value[start:end], refs


def _lines(document):
    lines = []
    for unit in document["units"]:
        ignored = {entry.get("locator") for entry in unit.get("coverage", {}).get("ignored_objects", [])
                   if isinstance(entry, dict) and entry.get("locator")}
        for block in unit["blocks"]:
            if block.get("locator") in ignored:
                block = {**block, "read_disposition": "ignored_by_reader"}
            page = unit.get("page")
            if block["kind"] != "paragraph":
                lines.append(_Line(block, page))
                continue
            for part in re.finditer(r"[^\r\n]+", block.get("text", "")):
                if part[0].strip():
                    lines.append(_Line(block, page, part.start(), part.end()))
    return lines


def _without_page_numbers(lines):
    pages = defaultdict(list)
    for i, line in enumerate(lines):
        if line.page is not None:
            pages[line.page].append(i)
    candidates, possible = {}, set()
    for page, indexes in pages.items():
        line = lines[indexes[-1]]
        if not line.native or line.kind != "paragraph":
            continue
        number, box = _PRINTED_PAGE.fullmatch(line.value.strip()), line.block.get("bbox")
        if (number and box and len(indexes) > 1 and _PDF_LINE.fullmatch(line.block.get("locator", ""))
                and line.start == 0 and line.end == len(line.block["text"])
                and box[1] > 650 and box[3] - box[1] <= 18 and box[2] - box[0] <= 60):
            possible.add(indexes[-1])
            previous_boxes = [lines[index].block.get("bbox") for index in indexes[:-1]]
            dashed = line.value.strip()[0] in "-－—" and line.value.strip()[-1] in "-－—"
            if all(previous and previous[3] < box[1] - (4 if dashed else 10) for previous in previous_boxes):
                candidates[page] = (indexes[-1], int(number[1]), box)
    footer_indexes = set()
    for page, (index, number, box) in candidates.items():
        family = [other for other, (_, printed, coords) in candidates.items()
                  if other - printed == page - number and abs(coords[1] - box[1]) <= 3
                  and abs(coords[0] + coords[2] - box[0] - box[2]) <= 16]
        if len(family) >= 3 and any(abs(page - other) == 1 for other in family):
            footer_indexes.add(index)
    return ([line for index, line in enumerate(lines) if index not in footer_indexes],
            {lines[index].block["block_id"] for index in possible - footer_indexes})


def _heading(value):
    text = value.strip()
    if _TOC_LEADERS.search(text):
        return None
    match = _numbered(text)
    if match:
        number = tuple(map(int, re.split("[.．]", match[1])))
        return ("number", number), text[match.start(3):]
    match = _CHAPTER.fullmatch(text)
    if match:
        return ("chapter", match[2], match[1]), match[3]
    match = _CHINESE.fullmatch(text)
    if match:
        return ("chinese", match[1]), match[2]
    return ("bare",), text


def _numbered(text):
    match = _NUMBERED.fullmatch(text.translate(_ASCII_DIGITS))
    if (match and (match[2] or "." in match[1] or "．" in match[1])
            and not match[3].startswith((".", "．", "、"))
            and not _QUANTITY.match(match[3])):
        return match
    return None


def _title(value):
    return (0 < len(value) <= 52 and not re.search(r"[。；;！？!?\n]", value)
            and not value.startswith(("须", "需", "应当", "应提供", "必须", "不得")))


def _boundary(current, other, title):
    if other[0] == "chapter" and current[0] != "chapter":
        return _title(title)
    if other[0] == current[0] == "chapter":
        return _title(title) and other[1] == current[1] and other != current
    if other[0] == current[0] == "number":
        number = current[1]
        return (_title(title) and len(other[1]) <= len(number)
                and other[1][:-1] == number[:len(other[1]) - 1] and other[1][-1] == number[len(other[1]) - 1] + 1)
    if other[0] == current[0] == "chinese":
        return _title(title) and other != current
    return False


def _subject(value):
    match = _PERSON.search(_compact(value))
    if not match:
        return ""
    role = match[0]
    if "项目经理" in role:
        return "项目经理"
    if role.startswith("项目") and role.endswith("负责人") and role != "项目负责人":
        return role[2:]
    return role


def _clause_subject(value):
    for index, line in enumerate(value.splitlines()[:2]):
        label = _compact(line)
        if index == 0 or label.endswith(("：", ":")):
            explicit = re.sub(r"^(?:本项目|拟任|拟派|拟投入|拟委任|适用人员(?:为|包括))", "", label)
            if _PERSON.match(label):
                return _subject(label)
            if _PERSON.match(explicit):
                return _subject(explicit)
    return ""


def _event(reason, pages, outcome="uncertain"):
    return {"reason": reason, "pages": sorted({page for page in pages if page is not None}), "outcome": outcome}


def _make_item(source_id, scope, key, kind, text, refs, *, section, subject="", condition=None, navigation=(),
               title=None, section_refs=None):
    result = {"item_id": "qual-" + digest([source_id, scope, key])[:24], "source_id": source_id, "kind": kind,
              "subject": subject, "section": section, "text": text, "refs": refs}
    if title is not None:
        result.update(title=title, section_refs=section_refs)
    if condition and condition[0]:
        result.update(condition=condition[0], condition_refs=condition[1])
    pages = [ref["page"] for ref in refs]
    events = list(navigation)
    if len(set(pages)) > 1 and not any(event["outcome"] == "uncertain" for event in events):
        events.append(_event("continuous_numbered_source_across_pages", pages, "resolved"))
    if events:
        result["navigation"] = events
    return result


def _top_level_markers(value, start):
    pairs = {"（": "）", "(": ")", "《": "》", "【": "】", "“": "”", "[": "]"}
    stack, offset = [], start
    for marker in _ENUM.finditer(value, start):
        for char in value[offset:marker.start("marker")]:
            if char in pairs:
                stack.append(pairs[char])
            elif stack and char == stack[-1]:
                stack.pop()
        prefix = value[start:marker.start("marker")].rstrip(" \t　")
        if not stack and (not prefix or prefix[-1] in "，,；;。:：\n\r"):
            yield marker
        offset = marker.end("marker")


def _join_conditions(first, second):
    if not first or not first[0]:
        return second
    if not second or not second[0]:
        return first
    return first[0] + "\n" + second[0], first[1] + second[1]


def _clause_items(source, start, identity, *, kind, subject="", navigation=(), condition=None):
    value = source.value
    markers = list(_top_level_markers(value, start))
    numbers = [int(marker["arabic"]) if marker["arabic"] else _CIRCLED.index(marker["marker"]) + 1 for marker in markers]
    if markers and (numbers != list(range(1, len(numbers) + 1))
                    or len({bool(marker["arabic"]) for marker in markers}) > 1):
        navigation = [*navigation, _event("unproven_subitem_numbering", [line.page for line in source.lines])]
        markers = []
    arguments = {**identity, "kind": kind, "navigation": navigation}
    if not markers:
        text, refs = source.excerpt(start, len(value))
        return [_make_item(**arguments, key="clause", text=text, refs=refs, subject=subject or _clause_subject(text),
                           condition=condition)]
    intro, intro_refs = source.excerpt(start, markers[0].start("marker"))
    subject = subject or _clause_subject(intro)
    results = []
    if intro and not re.fullmatch(r"[^。；;：:\n]{1,30}[：:]", intro):
        results.append(_make_item(**arguments, key="intro", text=intro, refs=intro_refs,
                                  subject=subject, condition=condition))
    condition = _join_conditions(condition, (intro, intro_refs))
    for index, marker in enumerate(markers):
        end = markers[index + 1].start("marker") if index + 1 < len(markers) else len(value)
        text, refs = source.excerpt(marker.end("marker"), end)
        if not refs:
            missing = _event("empty_numbered_subitem", [line.page for line in source.lines])
            results.append(_make_item(**{**arguments, "navigation": [*navigation, missing]}, key=index + 1,
                                      text=marker["marker"], refs=source.excerpt(*marker.span("marker"))[1],
                                      subject=subject, condition=condition))
        else:
            results.append(_make_item(**arguments, key=index + 1, text=text, refs=refs,
                                      subject=subject or _clause_subject(text), condition=condition))
    return results


def _page_events(lines, unread_pages):
    pages = sorted({line.page for line in lines if line.page is not None})
    if not pages:
        return []
    expected = set(range(pages[0], pages[-1] + 1))
    events = []
    if expected - set(pages):
        events.append(_event("physical_page_gap", expected - set(pages)))
    if expected & unread_pages:
        events.append(_event("read_coverage_requires_review", expected & unread_pages))
    return events


def _numbered_ranges(headings, first, stop, prefix):
    return [(index, number[1]) for index, (number, _) in headings.items() if first <= index < stop
            and number[0] == "number" and number[1][:-1] == prefix]


def _qualification_body(lines, headings, first, stop, prefix, identity, events, unresolved_footers, condition=None):
    children = _numbered_ranges(headings, first, stop, prefix)
    if children and [number[-1] for _, number in children] != list(range(1, len(children) + 1)):
        events = [*events, _event("qualification_clause_sequence_unproven", [line.page for line in lines[first:stop]])]
    if not children or children[0][0] > first:
        children.insert(0, (first, None))
    items = []
    parent_subject = _clause_subject(condition[0]) if condition else ""
    for position, (begin, number) in enumerate(children):
        end = children[position + 1][0] if position + 1 < len(children) else stop
        part = lines[begin:end]
        label = identity["section"]
        local = {**identity, "scope": (*identity["scope"], position)}
        if any(line.kind != "paragraph" or not line.native for line in part):
            event = _event("qualification_body_contains_unresolved_source", [line.page for line in part])
            fragments = []
            for line in part:
                if line.kind == "paragraph":
                    fragments.append(line)
                elif line.kind == "table":
                    fragments.extend(_cell(line.block, line.page, row, col) for row, values in enumerate(line.block["rows"])
                                     for col, value in enumerate(values) if value.strip())
            source = _SourceText(fragments)
            text, refs = source.excerpt(0, len(source.value))
            items.append(_make_item(**local, key="source", kind="qualification", text=text,
                                    refs=refs or [part[0].reference()], navigation=[*events, event]))
            continue
        offset = 0
        if number:
            match = _numbered(part[0].value.strip())
            offset = len(part[0].value) - len(part[0].value.lstrip()) + match.start(3)
            local["section"] = ".".join(map(str, number)) + " " + label
        part_events = list(events)
        possible = [line.page for line in part if line.block["block_id"] in unresolved_footers]
        if possible:
            part_events.append(_event("printed_page_number_unproven", possible))
        desc = _numbered_ranges(headings, begin + 1, end, number) if number else []
        if desc:
            before = _SourceText(lines[begin:desc[0][0]])
            intro = before.excerpt(offset, len(before.value))
            if len(before.lines) > 1 or not _title(intro[0]):
                items.extend(_clause_items(before, offset, local, kind="qualification", subject=parent_subject,
                                           navigation=part_events, condition=condition))
            items.extend(_qualification_body(lines, headings, desc[0][0], end, number,
                                             {**local, "section": label}, part_events, unresolved_footers,
                                             _join_conditions(condition, intro)))
        else:
            source = _SourceText(part)
            items.extend(_clause_items(source, offset, local, kind="qualification", subject=parent_subject,
                                       navigation=part_events, condition=condition))
    return items


def _qualification_sections(lines, headings, source_id, unread_pages, unresolved_footers):
    items = []
    scopes = Counter()
    covered_until = -1
    for index, (number, title) in headings.items():
        if index < covered_until or not _QUALIFICATION.fullmatch(_compact(title)):
            continue
        scopes[number, _compact(title)] += 1
        scope = ("section", number, _compact(title), scopes[number, _compact(title)])
        stop = next((j for j, (other, label) in headings.items() if j > index
                     and _boundary(number, other, label)), None)
        # An unsupported heading style does not establish the end of an obligation.
        if stop is None:
            anchor = lines[index]
            event = _event("qualification_section_end_unproven", [anchor.page])
            items.append(_make_item(source_id, scope, "scope", "qualification", anchor.value,
                                    [anchor.reference()], section=title, navigation=[event]))
            continue
        covered_until = stop
        events = _page_events(lines[index:stop + 1], unread_pages)
        if stop == index + 1:
            event = _event("qualification_section_has_no_body", [lines[index].page, lines[stop].page])
            items.append(_make_item(source_id, scope, "scope", "qualification", lines[index].value,
                                    [lines[index].reference()], section=title, navigation=[*events, event]))
            continue
        prefix = number[1] if number[0] == "number" else ()
        identity = {"source_id": source_id, "scope": scope, "section": title}
        items.extend(_qualification_body(lines, headings, index + 1, stop, prefix,
                                         identity, events, unresolved_footers))
    return items


def _cell(block, page, row, col):
    return _Line(block, page, 0, len(block["rows"][row][col]), row, col)


def _table_remarks(line):
    for row, values in enumerate(line.block["rows"]):
        if row in line.block.get("header_rows", []):
            continue
        for col, value in enumerate(values):
            mark = _NOTE.match(value)
            if not mark:
                continue
            if value[mark.end():].strip():
                yield _cell(line.block, line.page, row, col), mark.end(), ()
                continue
            cells = [_cell(line.block, line.page, row, index) for index in range(col + 1, len(values)) if values[index].strip()]
            if not cells and any(value.strip() for value in values[:col]):
                continue
            if len(cells) == 1:
                yield cells[0], 0, ()
            else:
                reason = "remark_column_relation_unproven" if cells else "remark_body_missing_or_blank"
                event = _event(reason, [line.page])
                for cell in cells or [_cell(line.block, line.page, row, col)]:
                    yield cell, 0, [event]


def _personnel_notes(lines, headings, source_id, unread_pages):
    items = []
    scopes = Counter()
    for index, line in enumerate(lines):
        heading = headings.get(index)
        if not heading:
            continue
        _, title = heading
        if not _FORM.fullmatch(_compact(title)) or not _subject(title) or re.search(r"评分|评审|打分", title):
            continue
        after = index + 1
        if after >= len(lines) or lines[after].kind != "table":
            continue
        table = lines[after]
        scopes[_compact(title)] += 1
        scope = ("form", _compact(title), scopes[_compact(title)])
        events = _page_events([line, table], unread_pages)
        if table.page != line.page:
            events.append(_event("form_title_table_page_relation_unproven", [line.page, table.page]))
        if not table.native:
            events.append(_event("personnel_table_is_not_native", [table.page]))
        identity = {"source_id": source_id, "section": title, "title": line.value, "section_refs": [line.reference()]}
        for rank, (cell, offset, notes) in enumerate(_table_remarks(table)):
            if not notes and not _EVIDENCE.search(_compact(cell.value[offset:])):
                continue
            navigation = [*events, *notes]
            if not _TERMINAL.search(cell.value) and after + 1 < len(lines) and lines[after + 1].kind == "table":
                next_table = lines[after + 1]
                navigation.append(_event("remark_continuation_grid_unproven", [table.page, next_table.page]))
            items.extend(_clause_items(_SourceText([cell]), offset, {**identity, "scope": (*scope, rank)},
                                       kind="qualification_note", subject=_subject(title), navigation=navigation))
        if after + 1 >= len(lines):
            continue
        first = lines[after + 1]
        mark = _NOTE.match(first.value) if first.kind == "paragraph" else None
        if not mark:
            continue
        note = [first]
        for continuation in lines[after + 2:]:
            if (continuation.kind != "paragraph" or not continuation.native or continuation.page != first.page
                    or _numbered(continuation.value.strip()) or _CHAPTER.fullmatch(continuation.value.strip())
                    or _NOTE.match(continuation.value) or _TERMINAL.search(note[-1].value)):
                break
            note.append(continuation)
        source = _SourceText(note)
        if not _EVIDENCE.search(_compact(source.value[mark.end():])):
            continue
        navigation = [*events, *_page_events(note, unread_pages)]
        if not first.native or first.page != table.page or not _TERMINAL.search(note[-1].value):
            navigation.append(_event("remark_text_end_or_table_relation_unproven", [table.page, first.page]))
        items.extend(_clause_items(source, mark.end(), {**identity, "scope": (*scope, "outside")},
                                   kind="qualification_note", subject=_subject(title), navigation=navigation))
    return items


def qualification_items(parsed) -> list[dict]:
    """Return source items in scope order. Uncertain items require source review.

    Character offsets are half-open within the frozen N1 paragraph or table
    cell. Block boundaries and extraction windows do not determine item IDs.
    Discovery is deliberately limited to structurally recognizable sections
    and personnel forms. An empty result cannot prove absence of obligations.
    """
    items = []
    for document in parsed["documents"]:
        if document["role"] != "tender":
            continue
        unread_pages = {unit["page"] for unit in document["units"] if unit.get("page") is not None
                        and (unit.get("coverage", {}).get("status", "read") != "read"
                             or unit.get("coverage", {}).get("unread_objects")
                             or unit.get("coverage", {}).get("unmapped_glyphs"))}
        lines, unresolved_footers = _without_page_numbers(_lines(document))
        headings = {index: heading for index, line in enumerate(lines) if line.native and line.kind == "paragraph"
                    and (heading := _heading(line.value))}
        source = document["source_id"]
        items.extend(_qualification_sections(lines, headings, source, unread_pages, unresolved_footers))
        items.extend(_personnel_notes(lines, headings, source, unread_pages))
    return items
