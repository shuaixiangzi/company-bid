"""Derive bid identity fields from frozen, readable tender content."""
from __future__ import annotations

import re

from .decision_trace import record_decision
from .storage import digest
from .slots import has_fill_marker


_IDENTITY_LABELS = {
    "project_name": r"(?:招标|采购|工程)?项目(?:名称|全称)|工程名称",
    "purchaser_name": r"(?:招标人|采购人)(?:名称|全称)?",
}
_FILE_SUFFIX = re.compile(r"\s*\.(?:pdf|docx)\s*$", re.I)
_VERSION_SUFFIX = re.compile(r"[\s_-]*\d+(?:\.\d+){2,}(?:[-_]\d+)?\s*$")
_LABEL_PREFIX = r"\s*(?:\d+(?:\.\d+)*[、.．]?\s*)?"
_BUYER_CLAUSE = re.compile(r"(?:招\s*标\s*人|采\s*购\s*人)\s*为\s*([^，。；;,\n\t]{0,60})(?=[，。；;,\n\t]|$)")
_ORGANIZATION_END = re.compile(r"(?:公司|中心|院|学校|大学|分局|单位|委员会|管理处|政府|集团|事务所|办事处|馆|协会)$")
_AGENCY = re.compile(r"代理(?:机构|单位|人)")
_TITLE_SUFFIX = re.compile(r"(?:工程|项目|标的|采购|服务|设备|系统|改造|建设)(?:[（(][^（）()]+[）)])?$")
_BOUNDARY = re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章节篇]|"
                       r"[（(]?[一二三四五六七八九十\d]+(?:\.\d+)*[、.．)）]|[^：:，。]{1,24}[：:])")
_LATE_ZONE = re.compile(r"(?:第[一二三四五六七八九十百\d]+[章节篇][：:、.．\s]*)?(?:已标价)?(?:工程量清单|报价清单|合同条款(?:及格式)?|合同文本)(?:[（(].*[）)])?")
_PROJECT_ZONES = {"cover", "announcement", "notice", "instructions", "notice_or_bidder_info"}


def clean_project_name(value):
    return _VERSION_SUFFIX.sub("", _FILE_SUFFIX.sub("", value.strip())).strip(" _-")


def _label_match(text):
    return re.fullmatch(rf"{_LABEL_PREFIX}([^：:]+)[：:]\s*(.*?)\s*", text)


def _identity_text(block):
    return (block["kind"] in {"paragraph", "table"} and block.get("origin") in {"native", "ocr", "mixed"}
            and not block.get("read_disposition") and bool(block["text"].strip()))


def _bracket_balance(title):
    return sum(title.count(char) for char in "（(") - sum(title.count(char) for char in "）)")


def _wrapped_project_candidate(value, block, following_blocks, zone, zones):
    title, members = value, [block]
    best = (title, members[:])
    for following in following_blocks:
        if not _adjacent_paragraph(block, following, zone, zones):
            break
        text = following["text"].strip()
        if (_BOUNDARY.match(text) or _LATE_ZONE.fullmatch(text) or re.search(r"[：:。；;\n\t]", text) or
                re.match(r"^(?:本项目|招标范围|采购内容|评审办法|招标公告|投标人须知|项目概况|项目背景)", text)):
            break
        open_bracket = _bracket_balance(title) > 0
        if _TITLE_SUFFIX.search(title) and not open_bracket and not re.match(r"^[、（(]|^(?:及|与|和)", text):
            break
        title += text
        members.append(following)
        if _TITLE_SUFFIX.search(text) or (open_bracket and _bracket_balance(title) == 0):
            best = title, members[:]
    return best


def _adjacent_paragraph(block, following, zone, zones):
    return (_identity_text(following) and following["kind"] == "paragraph" and
            following.get("role") == block.get("role") and following.get("page") == block.get("page") and
            zones.get(following["block_id"]) == zone)


def _buyer_candidate(value, block, following):
    value = value.strip()
    if following is not None and not _ORGANIZATION_END.search(value):
        tail = re.split(r"[，。；;,\n\t]", following["text"].strip(), maxsplit=1)[0]
        if (tail and not _BOUNDARY.match(tail) and not _AGENCY.search(re.sub(r"\s+", "", tail)) and
                _ORGANIZATION_END.search(tail) and len(value + tail) <= 60):
            return value + tail, [block, following]
    return value, [block]


def _tender_identity_documents(parsed, manifest, hash_error, field_scope):
    from .extraction import PlanningError

    sources = {item["source_id"]: item for item in manifest["sources"] if item["kind"] == "tender"}
    roles = manifest.get("source_roles", {})
    primary = {source_id for source_id in manifest.get("project", {}).get("source_refs", ())
               if source_id in sources and roles.get(source_id, "tender") == "tender"}
    for document in parsed["documents"]:
        source_id = document["source_id"]
        if document.get("role") != "tender" or source_id not in sources:
            continue
        if document["sha256"] != sources[source_id]["sha256"]:
            record_decision("N3", "identity_source_scope", source_id, "failed", hash_error,
                            field_scope=field_scope, manifest_sha256=sources[source_id]["sha256"],
                            parsed_sha256=document["sha256"])
            raise PlanningError(hash_error)
        # A unique tender reference on the frozen project identifies its primary original.
        if len(primary) != 1 or source_id in primary:
            record_decision("N3", "identity_source_scope", source_id, "searched",
                            "unique_primary_tender" if len(primary) == 1 else "no_unique_primary_tender",
                            field_scope=field_scope, source_sha256=document["sha256"])
            yield document
        else:
            record_decision("N3", "identity_source_scope", source_id, "excluded", "different_primary_tender",
                            field_scope=field_scope, source_sha256=document["sha256"], primary_source_ids=sorted(primary))


def derive_tender_form_identity(parsed, manifest, scoped_source, document_map=None):
    """Prefer explicit project-level facts and retain the original member citations."""
    candidates = {label: {} for label in _IDENTITY_LABELS}
    for document in _tender_identity_documents(parsed, manifest, "PROJECT_IDENTITY_SOURCE_CHANGED", "tender_form"):
        ordered = [b["block_id"] for unit in document["units"] for b in unit["blocks"]]
        positions = {block_id: i for i, block_id in enumerate(ordered)}
        zones = {}
        for zone in (document_map or {}).get("document_zones", ()):
            start, end = positions.get(zone["start_block_id"]), positions.get(zone["end_block_id"])
            if start is not None and end is not None:
                zones.update(dict.fromkeys(ordered[start:end + 1], zone["zone_role"]))
        early = True
        for unit in document["units"]:
            if unit.get("coverage", {}).get("status") != "read":
                continue
            for index, block in enumerate(unit["blocks"]):
                if not _identity_text(block):
                    continue
                if block["kind"] == "paragraph" and _LATE_ZONE.fullmatch(re.sub(r"\s+", "", block["text"])):
                    early = False
                zone = zones.get(block["block_id"])
                following = next(iter(unit["blocks"][index + 1:index + 2]), None)
                if following is not None and not _adjacent_paragraph(block, following, zone, zones):
                    following = None
                for label, aliases in _IDENTITY_LABELS.items():
                    supplied = []
                    if block["kind"] == "paragraph":
                        match = _label_match(block["text"].strip())
                        key = re.sub(r"\s+", "", match[1]) if match else ""
                        if match and re.fullmatch(aliases, key):
                            value, members = match[2], [block]
                            if label == "project_name" and key != "工程名称":
                                value, members = _wrapped_project_candidate(value, block, unit["blocks"][index + 1:index + 4],
                                                                            zone, zones)
                            elif label == "purchaser_name":
                                value, members = _buyer_candidate(value, block, following)
                            supplied.append((key, value, members))
                        if label == "project_name" and not supplied and following is not None and (
                                unit.get("page") == 1 or zone in _PROJECT_ZONES or early and zone is None):
                            next_compact = re.sub(r"\s+", "", following["text"])
                            if (re.fullmatch(r"(?:招标|询比采购|竞争性谈判|竞争性磋商|采购)文件", next_compact)
                                    or re.match(r"^[（(]?项目编号[：:]", next_compact)):
                                title_cand = re.sub(r"(?<=[\u4e00-\u9fff0-9])\s+(?=[\u4e00-\u9fff0-9])", "", block["text"].strip())
                                if (4 <= len(title_cand) <= 80 and not re.match(r"^(?:第[一二三四五六七八九十\d]+[章节篇]|[一二三四五六七八九十\d]+[、.．])", title_cand)
                                        and not re.search(r"[：:；;。，,]|公告|文件$", title_cand)):
                                    supplied.append(("封面标题", title_cand, [block]))
                        if label == "purchaser_name" and (zone in _PROJECT_ZONES or early and zone is None):
                            for match in _BUYER_CLAUSE.finditer(block["text"]):
                                value, members = _buyer_candidate(match[1], block, following if match.end() == len(block["text"]) else None)
                                supplied.append(("招标人", value, members))
                    else:
                        header_rows = set(block.get("header_rows", ()))
                        supplied = [(key, value, [block]) for r_idx, row in enumerate(block.get("rows", ()))
                                    if r_idx not in header_rows
                                    for raw_key, value in zip(row, row[1:])
                                    if re.fullmatch(aliases, key := re.sub(r"\s+", "", raw_key).rstrip("：:"))]
                    for key, item, members in supplied:
                        value = clean_project_name(item) if label == "project_name" else item.strip()
                        if (not 2 <= len(value) <= 120 or has_fill_marker(value) or
                                re.search(r"待补|待核|同上|详见|[：:；;。\r\n\t]|及其|^[_＿（(]|[/／]", value) or
                                re.search(r"单位名称|联系(?:人|方式)|地址|盖章|签字|联系电话", value) or
                                re.fullmatch(r"发包人(?:名称)?|建设单位|业主(?:名称)?|招标人(?:名称)?|采购人(?:名称)?|"
                                             r"项目负责人|服务日期|合同额|施工地点|工程地点|备注", re.sub(r"\s+", "", value)) or
                                label == "purchaser_name" and (_AGENCY.search(re.sub(r"\s+", "", value)) or
                                                                re.search(r"[,，]", value))):
                            record_decision("N3", "tender_identity_candidate", label, "rejected",
                                            "recognized_source_label_value_failed_admission",
                                            source_label=key, value_preview=value[:120], zone=zone,
                                            source_id=block["source_id"], block_ids=[member["block_id"] for member in members],
                                            locator=block["locator"])
                            continue
                        zone_rank = 2 if key == "工程名称" else 0 if zone in _PROJECT_ZONES or early and zone is None else 1
                        rank = (zone_rank, any(member["origin"] != "native" for member in members))
                        bucket = candidates[label].setdefault(rank, {}).setdefault(value, [])
                        for member in members:
                            citation = {field: member[field] for field in ("source_id", "block_id", "locator")}
                            citation["quote"] = member["text"]
                            if citation not in bucket:
                                bucket.append(citation)
    facts, report = [], {}
    for label, ranked in candidates.items():
        best_rank = min(ranked) if ranked else None
        values = dict(ranked[best_rank]) if ranked else {}
        if len(values) > 1:
            # Collapse wrapped prefix/suffix fragments into their unambiguous full form.
            longest = max(values, key=len)
            long_norm = re.sub(r"\s+", "", longest)
            if all(long_norm.endswith(re.sub(r"\s+", "", other)) or long_norm.startswith(re.sub(r"\s+", "", other))
                   for other in values):
                merged_cites = []
                for cites in values.values():
                    for cite in cites:
                        if cite not in merged_cites:
                            merged_cites.append(cite)
                values = {longest: merged_cites}
        report[label] = {"status": "source_proven" if len(values) == 1 else "ambiguous" if values else "not_found",
                         "citations": [item for citations in values.values() for item in citations]}
        if len(ranked) > 1:
            report[label]["lower_priority_citations"] = [item for rank in sorted(ranked)[1:]
                for citations in ranked[rank].values() for item in citations]
        if len(values) == 1:
            value, citations = next(iter(values.items()))
            facts.append({"fact_id": "F-TENDER-FORM-" + digest([label, citations])[:20], "label": label, "value": value,
                          "source_refs": list(dict.fromkeys(scoped_source(citation) for citation in citations))})
        for rank, candidates_at_rank in sorted(ranked.items()):
            for value, citations in candidates_at_rank.items():
                if rank != best_rank:
                    outcome, reason = "not_selected", "lower_source_priority"
                elif len(values) != 1:
                    outcome, reason = "pending", "conflicting_values_at_same_priority"
                elif value in values:
                    outcome, reason = "selected", "unique_value_at_best_source_priority"
                else:
                    outcome, reason = "merged", "wrapped_prefix_or_suffix_of_selected_value"
                record_decision("N3", "tender_identity_candidate", label, outcome, reason, value_preview=value,
                                rank=list(rank), sources=[{k: cite[k] for k in ("source_id", "block_id", "locator")}
                                                          for cite in citations])
        chosen = facts[-1] if len(values) == 1 else {}
        record_decision("N3", "tender_identity_field", label, report[label]["status"],
                        "unique_best_value" if chosen else "ambiguous_best_values" if values else "no_admissible_source_value",
                        fact_id=chosen.get("fact_id"), source_refs=chosen.get("source_refs", []))
    return facts, report


def derive_project_number(parsed, manifest, facts, scoped_source, *, degrade=False):
    from .bidder_form_slots import PROJECT_NUMBER_LABEL
    from .extraction import PlanningError
    members = []
    for document in _tender_identity_documents(parsed, manifest, "PROJECT_NUMBER_SOURCE_CHANGED", "project_number"):
        for unit in document["units"]:
            if unit.get("coverage", {}).get("status", "read") != "read":
                continue
            for block in unit["blocks"]:
                if block.get("origin") != "native" or block.get("read_disposition"):
                    continue
                original = block["text"]
                candidates = []
                if block["kind"] == "paragraph":
                    candidates.append(original.strip())
                elif block["kind"] == "table":
                    spans = {(item["row"], item["column"]): item["col_span"] for item in block.get("merges", ())}
                    for r, row in enumerate(block.get("rows", ())):
                        for c, label in enumerate(row):
                            target = c + spans.get((r, c), 1)
                            if target < len(row) and re.fullmatch(
                                    PROJECT_NUMBER_LABEL, re.sub(r"\s+", "", label).rstrip("：:")):
                                candidates.append(f"{label.rstrip('：:')}：{row[target]}")
                for text in candidates:
                    if (text.startswith("（") and text.endswith("）")) or (text.startswith("(") and text.endswith(")")):
                        text = text[1:-1]
                    label, separator, value = text.replace(":", "：", 1).partition("：")
                    text = re.sub(r"\s+", "", label) + separator + value
                    match = re.fullmatch(rf"{PROJECT_NUMBER_LABEL}\s*[：:]\s*([A-Za-z0-9][A-Za-z0-9._/-]{{2,127}})", text.strip())
                    if not match or not any(c.isdigit() for c in match[1]):
                        if separator and re.fullmatch(PROJECT_NUMBER_LABEL, text.split("：", 1)[0]):
                            record_decision("N3", "tender_identity_candidate", "project_number", "rejected",
                                            "explicit_native_number_value_failed_pattern",
                                                value_preview=value.strip()[:128], source_id=document["source_id"],
                                            locator=block["locator"], block_ids=[block["block_id"]])
                        continue
                    members.append({"source_id": document["source_id"], "block_id": block["block_id"],
                        "locator": block["locator"], "quote": original, "value": match[1],
                        "source_sha256": document["sha256"]})
    values = {member["value"] for member in members}
    report = {"rule": "explicit_native_project_number_v1", "members": members,
              "status": "not_found" if not members else "source_conflict" if len(values) != 1 else "source_proven"}
    for member in members:
        record_decision("N3", "tender_identity_candidate", "project_number",
                        "eligible" if len(values) == 1 else "pending",
                        "explicit_native_project_number" if len(values) == 1 else "conflicting_native_project_numbers",
                        value_preview=member["value"],
                        source={key: member[key] for key in ("source_id", "block_id", "locator", "source_sha256")})
    if len(values) != 1:
        record_decision("N3", "tender_identity_field", "project_number", report["status"],
                        "conflicting_native_values" if members else "no_admissible_native_value",
                        source_member_count=len(members))
        if values and not degrade:
            raise PlanningError("PROJECT_NUMBER_SOURCE_CONFLICT")
        return [], report
    value = next(iter(values))
    existing = [fact for fact in facts if fact["label"] in {"项目编号", "project_number"}]
    conflicts = [fact for fact in existing if fact["value"] != value]
    for conflict in conflicts:
        record_decision("N3", "project_number_existing_fact", conflict.get("fact_id") or "project_number", "rejected",
                        "conflicts_with_unique_tender_number", source_refs=conflict.get("source_refs", []),
                        input_value_preview=conflict["value"][:128], tender_value_preview=value)
    if conflicts:
        if not degrade:
            raise PlanningError("PROJECT_NUMBER_FACT_CONFLICT")
        report["status"] = "fact_conflict"
    citations = [{key: member[key] for key in ("source_id", "block_id", "locator", "quote")} for member in members]
    fact = {"fact_id": "F-TENDER-FORM-" + digest(["project_number", members])[:20], "label": "project_number", "value": value,
            "source_refs": list(dict.fromkeys(scoped_source(citation) for citation in citations))}
    report.update(fact_id=fact["fact_id"], source_refs=fact["source_refs"], value_sha256=digest(value))
    record_decision("N3", "tender_identity_field", "project_number", "selected",
                    "unique_native_tender_value_over_conflicting_input" if conflicts else "unique_native_tender_value",
                    fact_id=fact["fact_id"], source_refs=fact["source_refs"], value_sha256=report["value_sha256"],
                    conflicting_fact_ids=[item["fact_id"] for item in conflicts if item.get("fact_id")])
    return [fact], report
