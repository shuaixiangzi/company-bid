"""Prove the source scope of a self-authored commitment in a native PDF."""
from __future__ import annotations

import hashlib
import re

from .extraction import PlanningError, _citation, _heading_level
from .pdf_running_chrome import source_safe_skips
from .storage import digest


RULE = "native_pdf_self_authored_commitment_v1"

_TITLE = re.compile(
    r"(?:(?:\d{1,3}|[一二三四五六七八九十百]+)[、.．]\s*)?"
    r"[^。；;！？!?:：()（）\d]{0,32}(?:承诺书|承诺函|声明书|声明函|保证书)\s*"
    r"[（(]\s*(?:格式自拟|自拟格式|格式自定|自定格式)\s*[）)]"
)
_INTRODUCER = re.compile(r"(?:(?:我|本)(?:公司|方|单位))?(?:承诺|声明|保证)(?:如下)?\s*[:：]")
_SALUTATION = re.compile(r"[^。；;！!？?：:\n]{2,90}[:：]")
_ITEM = re.compile(r"([1-9]\d{0,2})([、.．])\s*(\S.*)")
_SEAL = re.compile(
    r"(?:投标人|响应人|供应商|承包商|承包人|报价人|法定代表人|法人代表|授权代表|委托代理人)"
    r"[：:]\s*[_＿﹍﹎—\s]*[（(]"
    r"(?:盖(?:单位章|公章|章)|加盖(?:单位)?公章|签[字章]|签名|签字(?:或|并)盖章)[）)]"
)
_DATE = re.compile(r"(?:日期\s*[:：])?[_＿﹍﹎—\s]*年[_＿﹍﹎—\s]*月[_＿﹍﹎—\s]*日")
_FORM_LABEL = re.compile(r"(?:表|函|书|说明|要求|资料|材料|方案|章节|声明|承诺|证明|清单|目录|条款|部分)(?:[（(][^（）()]+[）)])?$")
_SENTENCE_END = re.compile(r"[。；;！？!?．.]\s*[”’」』）)]*$")
_LINE = re.compile(r"pdf/page\[(\d+)\]/line\[(\d+)\]")


def is_self_authored_commitment_title(text: str) -> bool:
    text = text.strip()
    return bool(_TITLE.fullmatch(text) and not re.search(r"不得|禁止|无需|无须|不许|不应|范例|样例", text))


def _read_native_page(unit: dict) -> bool:
    coverage = unit.get("coverage", {})
    return (unit.get("locator") == f"pdf/page[{unit.get('page')}]" and
            coverage.get("status") == "read" and coverage.get("origin") == "native" and
            not any(coverage.get(key) for key in ("unread_objects", "unmapped_glyphs", "ignored_objects", "error_code")))


def _native_line(block: dict, unit: dict, source_id: str) -> bool:
    match = _LINE.fullmatch(block["locator"])
    index = block.get("unit_ordinal")
    if (not match or block.get("kind") != "paragraph" or block.get("origin") != "native" or
            block.get("read_disposition") or block.get("source_id") != source_id or
            block.get("unit_id") != unit["unit_id"] or int(match[1]) != block.get("page") or
            block.get("page") != unit.get("page") or type(index) is not int or not 0 <= index < len(unit["blocks"]) or
            not block["text"].strip() or "\n" in block["text"] or "\r" in block["text"]):
        return False
    original = unit["blocks"][index]
    return all(block[key] == original.get(key) for key in ("block_id", "locator", "kind", "text", "bbox", "source_id", "origin"))


def _exact_citation(citation: dict, owned: dict[str, dict]) -> bool:
    ids = citation.get("block_ids") or [citation["block_id"]]
    if citation.get("clause_id") or citation.get("table_row_id") or any(key not in owned for key in ids):
        return False
    wire = {key: citation[key] for key in ("source_id", "block_id", "locator", "quote")}
    try:
        rebuilt = _citation({**wire, "block_ids": ids}, owned)
    except PlanningError:
        return False
    return (all(citation.get(key) == rebuilt[key] for key in (
            "basis", "start", "end", "end_locator", "quote_sha256", "unit_id", "page", "pages", "skipped_block_ids")) and
            rebuilt["quote"] == "\n".join(owned[key]["text"] for key in ids))


def _independent_heading(block: dict, title: str, anchors: dict) -> bool:
    text = block["text"].strip()
    other = anchors.get(block["block_id"])
    if other is not None:
        return other["title"].strip() == text
    level = _heading_level(text)
    if level == 0:
        return True
    current, following = _ITEM.fullmatch(title), _ITEM.fullmatch(text)
    return bool(level is not None and current and following and int(following[1]) == int(current[1]) + 1 and
                following[2] == current[2] and _FORM_LABEL.search(following[3]))


def _members_and_slots(members: list[dict]) -> dict | None:
    """Recognize complete consecutive obligations, ending at blank signing fields."""
    if len(members) < 5 or not _DATE.fullmatch(members[-1]["text"].strip()):
        return None
    sign_start = len(members) - 1
    while sign_start > 1 and _SEAL.fullmatch(members[sign_start - 1]["text"].strip()):
        sign_start -= 1
    if sign_start == len(members) - 1:
        return None
    start = 1 if _INTRODUCER.fullmatch(members[1]["text"].strip()) else 2
    if (start >= sign_start or not _INTRODUCER.fullmatch(members[start]["text"].strip()) or
            start == 2 and not _SALUTATION.fullmatch(members[1]["text"].strip())):
        return None

    items, marker = [], None
    for block in members[start + 1:sign_start]:
        text = block["text"].strip()
        item = _ITEM.fullmatch(text)
        if item:
            if (int(item[1]) != len(items) + 1 or marker not in (None, item[2]) or
                    _FORM_LABEL.search(item[3]) or items and not _SENTENCE_END.search(items[-1][-1]["text"])):
                return None
            items.append([block])
            marker = item[2]
        elif not items or _heading_level(text) is not None or _SENTENCE_END.search(items[-1][-1]["text"]):
            return None
        else:
            items[-1].append(block)
    if not items or not _SENTENCE_END.search(items[-1][-1]["text"]):
        return None
    return {"salutation_block_id": members[1]["block_id"] if start == 2 else None,
            "introducer_block_id": members[start]["block_id"],
            "numbered_items": [{"number": number, "block_ids": [block["block_id"] for block in item]}
                               for number, item in enumerate(items, 1)],
            "seal_block_ids": [block["block_id"] for block in members[sign_start:-1]],
            "date_block_id": members[-1]["block_id"]}


def _boundary_is_adjacent(document: dict, unit: dict, last: dict, following: dict | None, safe_skips=None) -> bool:
    """Check the unfiltered N1 reading at the boundary, including omitted blocks."""
    tail = unit["blocks"][last["unit_ordinal"] + 1:]
    if following is not None and following["unit_id"] == unit["unit_id"]:
        first = next((block for block in tail if safe_skips is None or block["block_id"] not in safe_skips), None)
        return bool(first and first["block_id"] == following["block_id"] and
                    _native_line(following, unit, document["source_id"]))
    units = document["units"]
    position = units.index(unit)
    if following is None:
        if position != len(units) - 1:
            return False
    else:
        if position + 1 >= len(units):
            return False
        next_unit = units[position + 1]
        first = next((block for block in next_unit["blocks"]
                      if safe_skips is None or block["block_id"] not in safe_skips), None)
        if (not _read_native_page(next_unit) or next_unit.get("page") != unit["page"] + 1 or
                not first or following["block_id"] != first["block_id"] or
                not _native_line(following, next_unit, document["source_id"])):
            return False
    if not tail:
        return True
    if safe_skips is None:
        native_blocks = {block["block_id"]: {**block, "page": entry.get("page")}
                         for entry in units for block in entry["blocks"]}
        safe_skips = source_safe_skips(native_blocks)
    return all(block["block_id"] in safe_skips for block in tail)


def prove_self_authored_commitment(chapter: dict, body: list[dict], anchors: dict, document: dict,
                                 requirements: list[dict], *, safe_skips=None) -> dict | None:
    """Verify an exact frozen N2 citation against one complete native commitment.

    The bounded rule covers single-page native letters with numbered obligations
    and blank signing fields. The next source heading is outside the letter even
    if the N2 format inventory omitted it. A proof grants no company assertion.
    """
    title = chapter["title"].strip()
    citation = chapter["citation"]
    source_id, source_hash = document["source_id"], document["sha256"]
    if (not is_self_authored_commitment_title(title) or chapter.get("status") != "prescribed" or document.get("format") != "pdf" or
            document.get("role") != "tender" or citation["source_id"] != source_id or
            not re.fullmatch(r"[0-9a-f]{64}", source_hash) or source_hash == "0" * 64 or
            document.get("expected_units", len(document["units"])) != len(document["units"])):
        return None
    ids = chapter["content_block_ids"]
    if not ids or ids != citation.get("block_ids") or citation["block_id"] != ids[0]:
        return None
    start = next((index for index, block in enumerate(body) if block["block_id"] == ids[0]), None)
    if start is None:
        return None
    end = start + len(ids)
    members = body[start:end]
    if (ids != [block["block_id"] for block in members] or title != members[0]["text"].strip() or
            any(key in anchors for key in ids[1:])):
        return None
    unit = next((unit for unit in document["units"] if unit["unit_id"] == members[0]["unit_id"]), None)
    if unit is None or not _read_native_page(unit) or any(not _native_line(block, unit, source_id) for block in members):
        return None
    if any(right["unit_ordinal"] != left["unit_ordinal"] + 1 or
           int(_LINE.fullmatch(right["locator"])[2]) != int(_LINE.fullmatch(left["locator"])[2]) + 1
           for left, right in zip(members, members[1:])):
        return None
    roles = _members_and_slots(members)
    following = body[end] if end < len(body) else None
    if (roles is None or following is not None and (following.get("source_id") != source_id or
            following.get("kind") != "paragraph" or following.get("origin") != "native" or
            following.get("read_disposition") or not _independent_heading(following, title, anchors)) or
            not _boundary_is_adjacent(document, unit, members[-1], following, safe_skips)):
        return None
    owned = {block["block_id"]: block for block in members}
    if not _exact_citation(citation, owned):
        return None
    refs = chapter["requirement_refs"]
    matching = [item for item in requirements if item["requirement_id"] in refs]
    linked = {item["requirement_id"]: item for item in matching}
    if not refs or len(matching) != len(linked) or set(refs) != set(linked) or len(refs) != len(linked):
        return None
    if any(item.get("response_mode") != "fixed_text" or item.get("format_status") not in {"prescribed", "not_prescribed"} or
           item.get("format_title") and item["format_title"].strip() != title or not item["citations"] or
           any(item["text"] != quote["quote"] or not _exact_citation(quote, owned) for quote in item["citations"])
           for item in linked.values()):
        return None
    if not any(quote.get("block_ids") == ids and quote["quote"] == citation["quote"]
               for item in linked.values() for quote in item["citations"]):
        return None

    def member(block: dict) -> dict:
        return {**{key: block[key] for key in ("block_id", "locator", "page", "ordinal", "unit_id", "unit_ordinal", "bbox")},
                "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest()}

    proof = {"rule": RULE, "format_id": chapter["format_id"], "source_id": source_id,
             "source_sha256": source_hash, "title_block_id": ids[0], "content_block_ids": list(ids), **roles,
             "members": [member(block) for block in members],
             "following_block_id": following["block_id"] if following is not None else None,
             "following_member": member(following) if following is not None else None,
             "n2_format_sha256": digest(chapter), "requirement_refs": list(refs),
             "n2_requirements_sha256": digest([linked[ref] for ref in refs]),
             "satisfaction_status": "not_determined"}
    return {**proof, "proof_sha256": digest(proof)}
