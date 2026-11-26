"""Source-bound navigation and preparation text in native tender PDFs."""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from unicodedata import normalize

from .extraction import _hash
from .slots import has_fill_marker


_LINE = re.compile(r"pdf/page\[(\d+)\]/line\[(\d+)\]")
_PART = re.compile(r"第([一二三四五六七八九十]+|[1-9]\d*)(部分|章|节|篇)([^。；：:！？…]{2,90})")
_REGION = re.compile(r"(?:投标|响应|报价)文件(?:(?:编制)?要求(?:及|和|与))?(?:格式|组成)")
_NUMBERED = re.compile(r"([1-9]\d*)[.、]\s*(?!\d)(\S.*)")
_COMPOSITION = re.compile(r"(?:投标|响应|报价)文件(?:的)?(?:组成|构成)")
_INTRODUCTION = re.compile(r"(?:投标|响应|报价)文件(?:应)?(?:按|按照)(?:以下|下列)要求(?:进行)?编(?:写|制):")
_COMPOSITION_END = re.compile(
    r"(?:以上|上述)(?:目录|清单|文件构成)中(?:所)?涉及(?:到)?的(?:表单|表格)[,;。]"
    r"请?参(?:考|照)(?:以下|下列|后附)格式[,;。](?:不足之处|未提供格式的部分)(?:由)?"
    r"(?:投标人|响应人|报价人|供应商)自行编(?:制|写)。"
)
_PREPARATION = re.compile(
    r"对(?:投标|响应|报价|商务|技术)文件的?(?:编写|编制)要求|其(?:他|它)要求"
)
_FORMAT_TITLE = re.compile(
    r"(?:\d+(?:\.\d+)*[.、 ]+\s*)?[^。，,；;:：！？!?]{2,32}(?:表|函|书|证明|声明|承诺)"
    r"(?:\(格式自拟\))?"
)
_SELF_DRAFTED = re.compile(r"\((?:内容)?格式自拟\)$")
_TECHNICAL_REFERENCE = re.compile(r"(?:详见|参见|见)《([^《》]+)》([^。；;！？!?]{0,30})。")


def _text(text):
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _number(token):
    if token.isdecimal():
        return int(token)
    digits = {value: index for index, value in enumerate("一二三四五六七八九", 1)}
    if "十" not in token:
        return digits.get(token)
    parts = token.split("十")
    if len(parts) == 2 and all(not part or part in digits for part in parts):
        return 10 * digits.get(parts[0], 1) + digits.get(parts[1], 0)
    return None


def _native_line(block, units):
    match = _LINE.fullmatch(block.get("locator", ""))
    unit = units.get(block.get("unit_id"))
    if (not match or not unit or block.get("kind") != "paragraph" or block.get("origin") != "native"
            or block.get("read_disposition") or unit["page"] != block.get("page") or int(match[1]) != unit["page"]
            or not block.get("text", "").strip() or "\n" in block["text"] or "\r" in block["text"]):
        return None
    return int(match[2])


def _native_units(document):
    result = {}
    for unit in document.get("units", ()):
        coverage = unit.get("coverage", {})
        if (coverage.get("status") == "read" and coverage.get("origin") == "native"
                and not any(coverage.get(key) for key in ("error_code", "unread_objects", "unmapped_glyphs"))):
            result[unit["unit_id"]] = unit
    return result


def _complete_native_span(span, units, footer_ids):
    """Check the exact suffix and prefix of the original units at page joins."""
    if not span or any(_native_line(block, units) is None for block in span):
        return False
    by_unit = defaultdict(list)
    for block in span:
        by_unit[block["unit_id"]].append(block)
    pages = [values[0]["page"] for values in by_unit.values()]
    if pages != list(range(pages[0], pages[0] + len(pages))):
        return False
    expected_ordinal = span[0]["ordinal"]
    for index, (unit_id, values) in enumerate(by_unit.items()):
        source_blocks = units[unit_id]["blocks"]
        source_ids = [block["block_id"] for block in source_blocks]
        selected = [block["block_id"] for block in values]
        if selected[0] not in source_ids:
            return False
        start = source_ids.index(selected[0])
        end = start + len(selected)
        ordinals = [block["ordinal"] for block in values]
        lines = [_native_line(block, units) for block in values]
        if (source_ids[start:end] != selected or (index > 0 and (start or lines[0] != 0))
                or (index < len(pages) - 1 and not set(source_ids[end:]) <= footer_ids)
                or ordinals != list(range(expected_ordinal, expected_ordinal + len(ordinals)))
                or lines != list(range(lines[0], lines[0] + len(lines)))):
            return False
        expected_ordinal = ordinals[-1] + 1 + len(source_ids[end:])
    return True


def _source_identity(block):
    return {key: block[key] for key in ("block_id", "locator", "ordinal", "page", "unit_id")} | {
        "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest(),
    }


def _record(document, block, role, context, *, scope=(), handlers=(), **route):
    proof = {
        "rule": "native_format_navigation_v1",
        "role": role,
        "source_id": document["source_id"],
        "source_sha256": document["sha256"],
        "members": [_source_identity(block)],
        "container_members": [_source_identity(item) for item in context],
        "scope_members": [_source_identity(item) for item in scope],
        "routing": {key: value for key, value in route.items() if key != "reference_texts"},
    }
    if "reference_texts" in route:
        proof["routing"]["reference_texts_sha256"] = _hash(route["reference_texts"])
    return {"source_role": role, "role_proof": proof, "role_proof_sha256": _hash(proof),
            "scope_block_ids": [item["block_id"] for item in scope],
            "navigation_route": {"source_text": block["text"], **route},
            "instruction_requirements": list(handlers)}


def _contents_pages(document, body, units, protected, footer_ids):
    pages = defaultdict(list)
    by_title = defaultdict(list)
    for index, block in enumerate(body):
        pages[block.get("unit_id")].append(block)
        title = _text(block.get("text", ""))
        if (_PART.fullmatch(title) and _native_line(block, units) == 0 and index + 1 < len(body)
                and body[index + 1]["unit_id"] == block["unit_id"]):
            by_title[title].append(block)
    for values in pages.values():
        heading, *entries = values
        if (len(entries) < 2 or _text(heading.get("text", "")) not in {"目录", "总目录"}
                or _native_line(heading, units) != 0 or not _complete_native_span(values, units, footer_ids)
                or any(item["block_id"] in protected for item in values)
                or set(item["block_id"] for item in units[heading["unit_id"]]["blocks"]) - footer_ids
                != {item["block_id"] for item in values}):
            continue
        titles = [_text(item["text"]) for item in entries]
        labels = [_PART.fullmatch(title) for title in titles]
        if (not all(labels) or len({match[2] for match in labels}) != 1
                or [_number(match[1]) for match in labels] != list(range(1, len(entries) + 1))):
            continue
        targets = [[item for item in by_title[title] if item["page"] > heading["page"]] for title in titles]
        if not all(len(target) == 1 for target in targets):
            continue
        targets = [target[0] for target in targets]
        target_pages = [target["page"] for target in targets]
        if target_pages != sorted(set(target_pages)):
            continue
        yield heading["block_id"], _record(
            document, heading, "document_contents_heading", values, status="source_structure_confirmed",
            requirement_ids=[])
        for entry, target in zip(entries, targets, strict=True):
            yield entry["block_id"], _record(
                document, entry, "document_contents_entry", [*values, target], scope=(heading,),
                status="source_target_confirmed", target_block_id=target["block_id"], requirement_ids=[])


def _numbered(block):
    return _NUMBERED.fullmatch(normalize("NFKC", block.get("text", "").strip()))


def _prelude(body, index, anchors, protected, units, footer_ids):
    heading = body[index]
    intro = index + 3
    if intro >= len(body) or _native_line(heading, units) != 0:
        return None
    composition, opening = body[index + 1:index + 3]
    label = _numbered(composition)
    if not label or label[1] != "1" or not _COMPOSITION.fullmatch(_text(label[2])):
        return None
    if not _INTRODUCTION.fullmatch(_text(opening.get("text", ""))):
        return None
    end = next((pos for pos in range(intro, len(body)) if body[pos]["block_id"] in protected
                or _PART.fullmatch(_text(body[pos].get("text", "")))), None)
    if end is None:
        return None
    boundary = body[end]
    if (boundary["block_id"] not in anchors or _native_line(boundary, units) != 0
            or not _complete_native_span(body[index:end + 1], units, footer_ids)):
        return None
    closing = next((pos for pos in range(intro, end) if _COMPOSITION_END.fullmatch(_text(body[pos]["text"]))), None)
    if closing is None or closing - intro < 2:
        return None
    entries = body[intro:closing]
    labels = [_numbered(item) for item in entries]
    paragraphs = body[closing + 1:end]
    if (not all(labels) or [int(match[1]) for match in labels] != list(range(1, len(labels) + 1))
            or any(len(match[2]) > 60 or re.search(r"[。；;！!？?]", match[2]) or has_fill_marker(match[2])
                   for match in labels) or not paragraphs):
        return None
    groups = []
    for block in paragraphs:
        match = _numbered(block)
        if match and _PREPARATION.fullmatch(_text(match[2])):
            if int(match[1]) != len(groups) + 2:
                return None
            groups.append((block, []))
        elif not groups:
            return None
        else:
            groups[-1][1].append(block)
    if not groups or any(not children for _, children in groups):
        return None
    return (composition, opening, entries, body[closing], groups, end)


def _verified_handlers(requirements, span, source_id, *, complete_span=False):
    """Match exact whole-line selections and keep their existing N2 response mode."""
    ids = [block["block_id"] for block in span]
    positions = {key: index for index, key in enumerate(ids)}
    result = defaultdict(list)
    for requirement in requirements:
        mode = requirement.get("response_mode")
        if (mode not in {"procedure", "writing"} or (complete_span and mode != "procedure")
                or requirement.get("format_status") != "not_prescribed" or requirement.get("format_title")):
            continue
        for citation in requirement.get("citations", ()):
            selected = citation.get("block_ids") or [citation.get("block_id")]
            if (citation.get("source_id") != source_id or citation.get("clause_id") or citation.get("table_row_id")
                    or selected[0] not in positions or (complete_span and selected != ids)):
                continue
            start = positions[selected[0]]
            values = span[start:start + len(selected)]
            if (selected != ids[start:start + len(selected)] or selected[0] != citation.get("block_id")
                    or values[0]["locator"] != citation.get("locator")):
                continue
            quote = "\n".join(block["text"] for block in values)
            if (quote != citation.get("quote") or quote != requirement.get("text")
                    or citation.get("start") != 0 or citation.get("end") != len(quote)
                    or citation.get("end_locator") != values[-1]["locator"]
                    or citation.get("quote_sha256") != hashlib.sha256(quote.encode()).hexdigest()):
                continue
            handler = {"requirement_id": requirement["requirement_id"], "response_mode": mode}
            for key in selected:
                if handler not in result[key]:
                    result[key].append(handler)
    return result


def _composition_destinations(body, start, anchors, entries):
    by_number = defaultdict(list)
    occurrences = defaultdict(list)
    for block in body[start:]:
        if _PART.fullmatch(_text(block.get("text", ""))):
            break
        match = _numbered(block)
        if not match or block.get("kind") != "paragraph":
            continue
        number, title = int(match[1]), _text(match[2])
        occurrences[number, _SELF_DRAFTED.sub("", title)].append(block["block_id"])
        chapter = anchors.get(block["block_id"])
        if chapter:
            by_number[number].append((block, chapter, title))
    for entry in entries:
        match = _numbered(entry)
        candidates = by_number[int(match[1])]
        if len(candidates) != 1:
            yield {"status": "destination_needs_source_review"}
            continue
        target, chapter, title = candidates[0]
        entry_title = _text(match[2])
        if (_SELF_DRAFTED.sub("", title) != entry_title or
                occurrences[int(match[1]), entry_title] != [target["block_id"]]):
            yield {"status": "destination_needs_source_review", "candidate_format_id": chapter["format_id"]}
            continue
        yield {"status": "source_target_confirmed", "target_block_id": target["block_id"],
               "target_format_id": chapter["format_id"],
               "target_role": "self_drafting_source" if _SELF_DRAFTED.search(title) else "format_source"}


def _preparation_routes(document, prep, heading, context, requirements):
    section, children = prep
    verified = _verified_handlers(requirements, [section, *children], document["source_id"])
    handlers = verified[section["block_id"]]
    yield section["block_id"], _record(
        document, section, "response_preparation_heading", context, scope=(heading,), handlers=handlers,
        status="source_structure_confirmed", requirement_ids=[item["requirement_id"] for item in handlers])
    # Use the complete source selection to retain wrapped references. A match
    # labels a citation to technical content, with an open destination review.
    references = {}
    requirement_by_id = {item["requirement_id"]: item for item in requirements}
    for block in children:
        handlers = verified[block["block_id"]]
        if (not handlers or has_fill_marker(block["text"])
                or _FORMAT_TITLE.fullmatch(normalize("NFKC", block["text"].strip()))):
            continue
        for item in handlers:
            rid = item["requirement_id"]
            if rid not in references:
                references[rid] = ([match[0] for match in _TECHNICAL_REFERENCE.finditer(requirement_by_id[rid]["text"])]
                                   if "技术文件" in section["text"] else [])
        reference_texts = list(dict.fromkeys(quote for item in handlers for quote in references[item["requirement_id"]]))
        fields = {"status": "pending_business_review"}
        if reference_texts:
            fields = {"status": "destination_needs_source_review", "reference_texts": reference_texts}
        yield block["block_id"], _record(
            document, block, "response_preparation_instruction", context, scope=(heading, section),
            handlers=handlers, requirement_ids=[item["requirement_id"] for item in handlers], **fields)


def discover_format_navigation(
    document: dict, body: list[dict], *, format_chapters=(), requirements=(), footer_block_ids=(),
) -> dict[str, dict]:
    """Find additive roles; unproved source remains available to format validation."""
    if document.get("format") != "pdf" or any(block["source_id"] != document["source_id"] for block in body):
        return {}
    units = _native_units(document)
    footer_ids = set(footer_block_ids)
    by_id = {block["block_id"]: block for block in body}
    anchors, protected = {}, set()
    for chapter in format_chapters:
        citation = chapter["citation"]
        if citation["source_id"] == document["source_id"]:
            protected.update([citation["block_id"], *chapter["content_block_ids"]])
            block = by_id.get(citation["block_id"])
            if (block and citation.get("locator") == block["locator"]
                    and chapter["status"] == "prescribed" and _native_line(block, units) is not None
                    and _text(block["text"]) == _text(chapter["title"])):
                anchors[block["block_id"]] = chapter
    roles = dict(_contents_pages(document, body, units, protected, footer_ids))
    for index, heading in enumerate(body):
        part = _PART.fullmatch(_text(heading.get("text", "")))
        if not part or not _REGION.fullmatch(part[3]) or heading["block_id"] in roles or heading["block_id"] in protected:
            continue
        prelude = _prelude(body, index, anchors, protected, units, footer_ids)
        if prelude is None:
            continue
        composition, opening, entries, closing, groups, stop = prelude
        span = [composition, opening, *entries, closing]
        context = [heading, composition, opening, closing, *(item for item, _ in groups), body[stop]]
        matched = _verified_handlers(requirements, span, document["source_id"], complete_span=True)
        for block in [composition, opening, closing]:
            role = "response_composition_heading" if block is composition else "response_composition_instruction"
            handlers = matched[block["block_id"]]
            if not handlers and block is not composition:
                continue
            roles[block["block_id"]] = _record(
                document, block, role, context, scope=(heading,), handlers=handlers,
                status="source_structure_confirmed" if handlers else "destination_needs_source_review",
                requirement_ids=[item["requirement_id"] for item in handlers])
        destinations = _composition_destinations(body, stop, anchors, entries)
        for block, fields in zip(entries, destinations, strict=True):
            handlers = matched[block["block_id"]]
            target = by_id.get(fields.get("target_block_id"))
            roles[block["block_id"]] = _record(
                document, block, "response_composition_entry", [*context, *([target] if target else [])],
                scope=(heading, composition), handlers=handlers,
                requirement_ids=[item["requirement_id"] for item in handlers], **fields)
        for group in groups:
            roles.update(_preparation_routes(document, group, heading, context, requirements))
    return roles
