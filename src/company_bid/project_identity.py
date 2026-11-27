"""Derive bid identity fields from frozen native tender text."""
from __future__ import annotations

import re

from .storage import digest
from .slots import has_fill_marker


_IDENTITY_LABELS = {
    "project_name": r"(?:招标|采购|工程)?项目(?:名称|全称)|工程名称",
    "purchaser_name": r"(?:招标人|采购人)(?:名称|全称)?",
}
_FILE_SUFFIX = re.compile(r"\s*\.(?:pdf|docx)\s*$", re.I)
_VERSION_SUFFIX = re.compile(r"[\s_-]*\d+(?:\.\d+){2,}(?:[-_]\d+)?\s*$")


def clean_project_name(value):
    return _VERSION_SUFFIX.sub("", _FILE_SUFFIX.sub("", value.strip())).strip(" _-")


def derive_tender_form_identity(parsed, manifest, scoped_source):
    """Create source-cited facts only for a single, explicit native value."""
    from .extraction import PlanningError

    sources = {item["source_id"]: item for item in manifest["sources"]}
    candidates = {label: {} for label in _IDENTITY_LABELS}
    for document in parsed["documents"]:
        source = sources.get(document["source_id"])
        if document.get("role") != "tender" or not source or source["kind"] != "tender":
            continue
        if document["sha256"] != source["sha256"]:
            raise PlanningError("PROJECT_IDENTITY_SOURCE_CHANGED")
        for unit in document["units"]:
            for block in unit["blocks"]:
                if (block["kind"] not in {"paragraph", "table"} or block.get("origin") != "native" or
                        block.get("read_disposition") or not block["text"].strip()):
                    continue
                for label, aliases in _IDENTITY_LABELS.items():
                    if block["kind"] == "paragraph":
                        match = re.fullmatch(rf"\s*(?:\d+(?:\.\d+)*[、.．]?\s*)?(?:{aliases})\s*[：:]\s*(.+?)\s*",
                                             block["text"])
                        supplied = [match[1]] if match else []
                    else:
                        supplied = [value.strip() for row in block.get("rows", ())
                                    for key, value in zip(row, row[1:])
                                    if re.fullmatch(rf"(?:{aliases})[：:]?", key.strip())]
                    for item in supplied:
                        value = clean_project_name(item) if label == "project_name" else item.strip()
                        if (not 2 <= len(value) <= 120 or has_fill_marker(value) or
                                re.search(r"待补|待核|同上|详见|[：:；;。\r\n\t]|及其|^[_＿（(]|[/／]", value) or
                                re.search(r"单位名称|联系(?:人|方式)|地址|盖章|签字|联系电话", value)):
                            continue
                        citation = {key: block[key] for key in ("source_id", "block_id", "locator")}
                        candidates[label].setdefault(value, []).append({**citation, "quote": block["text"]})
    facts, report = [], {}
    for label, values in candidates.items():
        report[label] = {"status": "source_proven" if len(values) == 1 else "ambiguous" if values else "not_found",
                         "citations": [item for citations in values.values() for item in citations]}
        if len(values) == 1:
            value, citations = next(iter(values.items()))
            facts.append({"fact_id": "F-TENDER-FORM-" + digest([label, citations])[:20], "label": label, "value": value,
                          "source_refs": list(dict.fromkeys(scoped_source(citation) for citation in citations))})
    return facts, report


def derive_project_number(parsed, manifest, facts, scoped_source):
    from .extraction import PlanningError
    sources = {source["source_id"]: source for source in manifest["sources"]}
    members = []
    for document in parsed["documents"]:
        source = sources.get(document["source_id"])
        if document.get("role") != "tender" or not source or source["kind"] != "tender":
            continue
        if document["sha256"] != source["sha256"]:
            raise PlanningError("PROJECT_NUMBER_SOURCE_CHANGED")
        for unit in document["units"]:
            for block in unit["blocks"]:
                if (block["kind"] != "paragraph" or block.get("origin") != "native"
                        or block.get("read_disposition")):
                    continue
                text = block["text"]
                if (text.startswith("（") and text.endswith("）")) or (text.startswith("(") and text.endswith(")")):
                    text = text[1:-1]
                match = re.fullmatch(r"项目编号[：:]\s*([A-Za-z0-9][A-Za-z0-9._/-]{2,127})", text)
                if not match or not any(c.isdigit() for c in match[1]):
                    continue
                members.append({"source_id": document["source_id"], "block_id": block["block_id"],
                    "locator": block["locator"], "quote": block["text"], "value": match[1],
                    "source_sha256": source["sha256"]})
    values = {member["value"] for member in members}
    report = {"rule": "explicit_native_project_number_v1", "members": members,
              "status": "not_found" if not members else "source_conflict" if len(values) != 1 else "source_proven"}
    if len(values) != 1:
        if values:
            raise PlanningError("PROJECT_NUMBER_SOURCE_CONFLICT")
        return [], report
    value = next(iter(values))
    existing = [fact for fact in facts if fact["label"] == "项目编号"]
    if any(fact["value"] != value for fact in existing):
        raise PlanningError("PROJECT_NUMBER_FACT_CONFLICT")
    citations = [{key: member[key] for key in ("source_id", "block_id", "locator", "quote")} for member in members]
    fact = {"fact_id": "F-PROJECT-NUMBER-" + digest(members)[:20], "label": "项目编号", "value": value,
            "source_refs": list(dict.fromkeys(scoped_source(citation) for citation in citations))}
    report.update(fact_id=fact["fact_id"], source_refs=fact["source_refs"], value_sha256=digest(value))
    return [fact], report
