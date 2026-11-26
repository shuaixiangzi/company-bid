"""One source-bound resolution attempt per formatting or extraction question."""
from __future__ import annotations

from collections import defaultdict
import json
import re
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    finding_id: str
    action: Literal["bind_format_sections", "attach_to_neighbor_section", "mark_covered_by_existing_requirement",
                    "mark_contract_template_blank", "mark_instruction_or_illustration", "unresolved_needs_human"]
    target_ids: list[str] = Field(max_length=3)
    evidence_block_ids: list[str] = Field(max_length=16)
    confidence: Literal["high", "medium", "low"]
    rationale: str = Field(max_length=120)


class ResolutionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decisions: list[Decision] = Field(max_length=10)


_BATCH_SIZE = 10
_SECTION_ACTIONS = {"bind_format_sections", "attach_to_neighbor_section", "mark_instruction_or_illustration"}
_ROUTABLE = {"required_response_format_unresolved", "ambiguous_grounded_format_title",
             "joint_deviation_format_pair_unresolved", "numbered_quotation_format_pair_unresolved"}
_CONTRACT_REASONS = {"unresolved_source_review", "contract_scope_not_proven", "contract_review_scope_or_reading_not_proven"}
_CHINESE_NUMBER = "〇零一二三四五六七八九十百千"
_TITLE_PREFIX = re.compile(
    rf"^(?:第(?:\s*[{_CHINESE_NUMBER}0-9])+\s*(?:部分|章|节|篇)\s*|"
    rf"(?:附件|附表|附录)\s*[{_CHINESE_NUMBER}0-9]+\s*[：:.、]\s*|"
    rf"\(\s*[{_CHINESE_NUMBER}0-9]+\s*\)\s*|[{_CHINESE_NUMBER}]+\s*[、.]\s*|"
    r"\d{1,3}(?:\.\d+)*[、.:](?!\d)\s*|\d{1,3}(?:\.\d+)*\s+|"
    r"\d{1,3}(?:\.\d+)+(?!\d|米|千米|毫米|厘米|元|万元|吨|千克|公斤|人|次|日|月|年|天|小时|级)(?=[\u3400-\u9fff]))"
)
_SELF_AUTHORED_LABEL = r"\((?:内容)?(?:格式自拟|自拟格式|格式自定|自定格式|格式自行编制)\)"
_SELF_AUTHORED = re.compile(_SELF_AUTHORED_LABEL + r"$")
_SELF_AUTHORED_CLAUSE = re.compile(_SELF_AUTHORED_LABEL)
_CLAUSE_BREAK = re.compile(r"[。；;!?！？]+")
_DIRECTIVE = re.compile(r"(?:应当|应|须|必须|需|请|分别|同时|一并)(?:当)?(?:按[^，,。；;]{1,24})?"
                        r"(?:提交|提供|填写|填报|填列|编制|递交|出具|附上?|使用|制作)|(?:按|按照|依据|参照)(?:下列|以下|后附)")
_OBJECT_PREFIX = re.compile(r"(?:以下|下列|本次|本项目|本单位|本标|指定的|规定的|对应的|相应的|填好的|填写完整的|盖章的|签署的|一份|两份|[1-9]\d*份)*")
_CONFLICT = re.compile(r"(?:或(?:者)?|任意|任选|任一|择一|二者之一|备选|可选|若|如需|如适用|视情况|酌情|"
                       r"(?:不得|禁止|无需|无须|不必|不需(?:要)?|免于|免予)(?:提交|提供|填写|填报|附))")
_AND = re.compile(r"(?:和|及|以及|与|且|并|、|,|，|连同)+(?:应|须|同时|一并)?(?:提交|填写|填报|提供|递交|附上?)?")
_UNMAPPED_TAIL = re.compile(r"^(?:和|及|以及|与|、|连同|并附|另附|等(?:表|文件|资料|材料|$))")
_UNMAPPED_LEAD = re.compile(r"(?:和|及|以及|与|、|连同)$")
_CONTRACT_HEAD = re.compile(r"(?:拟签订的|采购|服务|施工|技术服务|工程|建设工程)?合同"
                            r"(?:条款(?:及格式)?|格式|模板|范本|文本|协议书|附件(?:[〇零一二三四五六七八九十百0-9]+)?(?:[:：].+)?|书)?")
_BLANK = re.compile(r"[_＿]{2,}|[（(][ \u3000\t]*[）)]")


def canonical_format_title(title: str) -> str:
    """Normalize presentation prefixes and explicit self-drafting annotations only."""
    title = normalize("NFKC", title).strip()
    title = _TITLE_PREFIX.sub("", title, count=1).strip().rstrip(":：")
    if title.startswith("《") and title.endswith("》"):
        title = title[1:-1]
    return _SELF_AUTHORED.sub("", "".join(title.split())).casefold()


def _compact(text):
    return "".join(normalize("NFKC", text).split()).casefold()


def _explicitly_self_authored(title):
    return bool(_SELF_AUTHORED.search(_compact(title).rstrip(":：》")))


def _usable(block):
    return not (block.get("read_disposition") or block.get("illustration_source_use"))


def _range_by_section(document_map, blocks):
    sections = document_map.get("format_sections", [])
    indexed = defaultdict(list)
    for block in blocks.values():
        indexed[block["source_id"]].append(block)
    result = {}
    membership = {section["section_key"]: set() for section in sections}
    for section in sections:
        start = blocks.get(section["start_block_id"])
        end = blocks.get(section["end_block_id"])
        title = blocks.get(section["title_block_id"])
        if (not start or not end or not title or title["kind"] != "paragraph" or not _usable(title)
                or not start["source_id"] == title["source_id"] == end["source_id"]
                or not start["ordinal"] <= title["ordinal"] <= end["ordinal"]):
            continue
        keys = membership[section["section_key"]]
        keys.update(block["block_id"] for block in indexed[start["source_id"]]
                    if start["ordinal"] <= block["ordinal"] <= end["ordinal"] and _usable(block))
        ordered = sorted(keys, key=lambda key: blocks[key]["ordinal"])
        result[section["section_key"]] = {
            **section, "title": title["text"], "source_id": title["source_id"],
            "ordinal_start": start["ordinal"], "ordinal_end": end["ordinal"],
            "table_ids": [key for key in ordered if blocks[key]["kind"] == "table"],
            "body_ids": [key for key in ordered if key != title["block_id"] and blocks[key]["kind"] == "paragraph"
                         and blocks[key]["text"].strip()],
        }
    return result, membership


def _line_parts(text):
    return [part for raw in _CLAUSE_BREAK.split(text) if (part := _compact(raw))]


def _origin_clauses(item, origins, blocks):
    wanted = set(_line_parts(item["text"]))
    for citation in item.get("citations", ()):
        quoted = _compact(citation["quote"]) if citation.get("quote") else None
        for key in citation.get("block_ids") or [citation["block_id"]]:
            if key not in origins:
                continue
            block = blocks[key]
            if not _usable(block) or citation.get("source_id", block["source_id"]) != block["source_id"]:
                continue
            locator = citation.get("locator", block["locator"])
            if key == citation["block_id"] and locator != block["locator"] and not locator.startswith(block["locator"] + ";"):
                continue
            if block["kind"] == "paragraph":
                texts = [block["text"]]
            elif block["kind"] == "table":
                # The raw table grid is represented as TSV by N2. Cells are
                # inspected separately, even when the source uses a merged row.
                texts = [cell for row in block.get("rows", ()) for cell in row] or re.split(r"[\t\n]", block["text"])
            else:
                continue
            for text in texts:
                for source_clause in _line_parts(text):
                    for selected in sorted(wanted):
                        if selected in source_clause and (quoted is None or selected in quoted):
                            yield key, selected, source_clause


def _format_mentions(clause, by_title):
    spans = sorted((match.start(), match.end(), title) for title in by_title
                   for match in re.finditer(re.escape(title), clause))
    longest = []
    for start, stop, title in sorted(spans, key=lambda span: (span[0], -span[1])):
        if longest and start < longest[-1][1]:
            if stop > longest[-1][1]:
                return []
            continue
        longest.append((start, stop, title))
    return longest


def _compatible(mode, targets):
    roles = [target["format_role"] for target in targets]
    if mode == "table":
        return ("prescribed_form_table" in roles and all(
            target["table_ids"] if role == "prescribed_form_table" else role == "prescribed_letter" and target["body_ids"]
            for role, target in zip(roles, targets)))
    if mode == "fixed_text":
        return (roles == ["self_authored_commitment"] or
                all(role == "prescribed_letter" and target["body_ids"] for role, target in zip(roles, targets)))
    if mode == "factual_response":
        return all((role == "prescribed_form_table" and target["table_ids"]) or
                   (role == "prescribed_letter" and target["body_ids"]) for role, target in zip(roles, targets))
    return False


def _format_binding(finding, sections, requirements, blocks, evidence=None, target_keys=None):
    refs = finding["requirement_refs"]
    if finding["reason"] not in _ROUTABLE or len(refs) != 1 or refs[0] not in requirements:
        return None
    item = requirements[refs[0]]
    hint = item.get("format_title") or ""
    origins = set(finding["source_block_ids"])
    proposals = defaultdict(set)
    manual = set()
    for origin, clause, source_clause in _origin_clauses(item, origins, blocks):
        by_title = defaultdict(list)
        for key, section in sections.items():
            title = canonical_format_title(section["title"])
            if len(title) >= 3 and section["source_id"] == blocks[origin]["source_id"]:
                by_title[title].append(key)
        spans = _format_mentions(clause, by_title)
        if not 1 <= len(spans) <= 3 or any(len(by_title[title]) != 1 for _, _, title in spans):
            continue
        titles = [title for _, _, title in spans]
        requested = {title for _, _, title in _format_mentions(_compact(item["text"]), by_title)}
        if requested - set(titles):
            continue
        raw_spans = _format_mentions(source_clause, by_title)
        if [title for _, _, title in raw_spans] != titles:
            continue
        before = source_clause[:raw_spans[0][0]].rstrip("《“\"")
        after = source_clause[raw_spans[-1][1]:].lstrip("》”\"")
        if _UNMAPPED_TAIL.match(after) or _UNMAPPED_LEAD.search(before):
            continue
        targets = tuple(by_title[title][0] for _, _, title in spans)
        hinted = {title for _, _, title in _format_mentions(canonical_format_title(hint), by_title)}
        if len(set(targets)) != len(targets) or hinted - set(titles):
            continue
        selected = [sections[key] for key in targets]
        if any(value.get("reading_incomplete") for value in selected):
            continue
        ordered_sections = sorted(selected, key=lambda section: section["ordinal_start"])
        if any(left["ordinal_end"] >= right["ordinal_start"] for left, right in zip(ordered_sections, ordered_sections[1:])):
            continue
        declared_heading = len(targets) == 1 and origin == selected[0]["title_block_id"]
        masked = source_clause
        for _, _, title in spans:
            masked = masked.replace(title, "")
        if _CONFLICT.search(masked):
            continue
        directive = list(_DIRECTIVE.finditer(before))
        if not declared_heading and not (directive and _OBJECT_PREFIX.fullmatch(before[directive[-1].end():])):
            continue
        if not all(_AND.fullmatch(clause[left[1]:right[0]].strip("《》“”\"")) for left, right in zip(spans, spans[1:])):
            continue
        if _compatible(item["response_mode"], selected):
            proposals[targets].add(origin)
            if (_explicitly_self_authored(hint) or _SELF_AUTHORED_CLAUSE.search(masked) or
                    any(value["format_role"] == "self_authored_commitment" or _explicitly_self_authored(value["title"])
                        for value in selected)):
                manual.add(targets)
    if len(proposals) != 1:
        return None
    (targets, origins), = proposals.items()
    if target_keys is not None and set(targets) != set(target_keys):
        return None
    if evidence is not None and not evidence.intersection(origins):
        return None
    bound = []
    for key in targets:
        section = sections[key]
        title = section["title_block_id"]
        native_body = section["table_ids"] if section["format_role"] == "prescribed_form_table" else section["body_ids"]
        cited_body = [value for value in native_body if evidence is None or value in evidence]
        if evidence is not None and (title not in evidence or (len(targets) > 1 and not cited_body)):
            return None
        bound.append({"section_key": key, "title_block_id": title,
                      "evidence_block_ids": [title, *cited_body[:1]], "format_role": section["format_role"]})
    order = lambda key: blocks[key]["ordinal"]
    return {"requirement_id": refs[0], "target_section_keys": list(targets), "targets": bound,
            "origin_block_ids": sorted(origins, key=order), "requires_manual_review": targets in manual}


def _contract_blank(finding, document_map, blocks):
    if finding["reason"] not in _CONTRACT_REASONS or not finding["source_block_ids"]:
        return None
    origins = [blocks[key] for key in finding["source_block_ids"]]
    if any(block["kind"] != "paragraph" or not _usable(block) for block in origins):
        return None
    for zone in document_map.get("document_zones", ()):
        if zone["zone_role"] not in {"contract_terms", "contract_annex"} or zone.get("reading_incomplete"):
            continue
        heading = blocks.get(zone["start_block_id"])
        end = blocks.get(zone["end_block_id"])
        if (not heading or not end or not heading["source_id"] == end["source_id"] or heading["kind"] != "paragraph"
                or not _usable(heading) or not _CONTRACT_HEAD.fullmatch(canonical_format_title(heading["text"]))):
            continue
        if not all(block["source_id"] == heading["source_id"] and heading["ordinal"] < block["ordinal"] <= end["ordinal"]
                   for block in origins):
            continue
        markers = [{"block_id": block["block_id"], "locator": block["locator"], "start": match.start(), "end": match.end()}
                   for block in origins for match in _BLANK.finditer(block["text"])
                   if re.search(r"[\u3400-\u9fffA-Za-z]", block["text"])]
        if {item["block_id"] for item in markers} == set(finding["source_block_ids"]):
            return {"zone_id": zone["zone_id"], "heading_block_id": heading["block_id"], "markers": markers}
    return None


def _verify(decision, finding, source_ids, sections, membership, requirements, blocks, document_map):
    evidence = set(decision.evidence_block_ids)
    origins = set(finding["source_block_ids"])
    targets = decision.target_ids
    if (decision.confidence == "low" or decision.action == "unresolved_needs_human" or not evidence or
            not evidence <= source_ids or not evidence.intersection(origins) or len(set(targets)) != len(targets)
            or len(evidence) != len(decision.evidence_block_ids)):
        return {}
    if decision.action == "bind_format_sections":
        binding = _format_binding(finding, sections, requirements, blocks, evidence, targets)
        if binding:
            should_bind = decision.confidence == "high" and not binding["requires_manual_review"]
            return {"binding": binding, "disposition": "bind" if should_bind else "needs_human_confirm"}
        return {}
    if decision.confidence != "high":
        return {}
    if decision.action in _SECTION_ACTIONS:
        if len(targets) != 1 or targets[0] not in sections or not evidence.intersection(membership[targets[0]]):
            return {}
        section = sections[targets[0]]
        if section.get("reading_incomplete"):
            return {}
        if decision.action == "mark_instruction_or_illustration":
            if section["format_role"] in {"instruction_or_composition", "illustration_example"} and origins <= membership[targets[0]]:
                return {"disposition": "apply_advisory"}
        if decision.action == "attach_to_neighbor_section":
            if origins <= membership[targets[0]]:
                return {"disposition": "apply_advisory"}
            end = blocks[section["end_block_id"]]
            candidates = sorted((blocks[key] for key in origins), key=lambda block: block["ordinal"])
            if (section["format_role"] == "prescribed_letter" and end.get("unit_id") and len(candidates) <= 3 and
                    all(block["kind"] == "paragraph" and block["source_id"] == end["source_id"] and
                        block.get("unit_id") == end["unit_id"] and block["ordinal"] == end["ordinal"] + offset and _usable(block)
                        and block["text"] and not block["text"].lstrip().startswith(("第", "一、", "二、", "三、"))
                        for offset, block in enumerate(candidates, 1))):
                return {"disposition": "apply_advisory"}
    if decision.action == "mark_covered_by_existing_requirement" and len(targets) == 1:
        requirement = requirements.get(targets[0])
        if (requirement and requirement["response_mode"] != "procedure" and finding["quote"].strip()
                    and finding["quote"] in requirement["text"] and origins <= {
                        key for citation in requirement["citations"]
                        for key in citation.get("block_ids") or [citation["block_id"]]}):
            return {"disposition": "apply_advisory"}
    if decision.action == "mark_contract_template_blank" and not targets and origins <= evidence:
        blank = _contract_blank(finding, document_map, blocks)
        if blank:
            return {"contract_blank": blank, "disposition": "contract_blank_pending_value"}
    return {}


def _source_resolution(finding, document_map, sections, requirements, blocks):
    binding = _format_binding(finding, sections, requirements, blocks)
    if binding:
        evidence = list(dict.fromkeys([binding["origin_block_ids"][0], *(key for target in binding["targets"]
                                                        for key in target["evidence_block_ids"])]))
        return {"candidate": {"action": "bind_format_sections", "target_ids": binding["target_section_keys"],
                              "evidence_block_ids": evidence, "confidence": "high"},
                "disposition": "needs_human_confirm" if binding["requires_manual_review"] else "bind", "binding": binding}
    blank = _contract_blank(finding, document_map, blocks)
    if blank:
        return {"candidate": {"action": "mark_contract_template_blank", "target_ids": [],
                              "evidence_block_ids": finding["source_block_ids"], "confidence": "high"},
                "disposition": "contract_blank_pending_value", "contract_blank": blank}
    return None


def resolve_format_findings(ctx, findings, document_map, blocks, requirements, *, call_json=None, max_calls=6,
                            deterministic=False):
    if type(max_calls) is not int or not 0 <= max_calls <= 6:
        raise ValueError("BOUNDED_RESOLVER_CONFIGURATION_INVALID")
    if not findings:
        return []
    if (call_json is None or not max_calls) and not deterministic:
        return []
    sections, membership = _range_by_section(document_map, blocks)
    requirements = {item["requirement_id"]: item for item in requirements}
    results, pending = [], []
    for finding in findings:
        resolution = _source_resolution(finding, document_map, sections, requirements, blocks) if deterministic else None
        if resolution:
            identity = finding["finding_id"]
            results.append({"finding_id": identity, "verified": True, "basis": "deterministic_source", **resolution,
                            "candidate": {"finding_id": identity, "rationale": "原件明确定位", **resolution["candidate"]}})
        else:
            pending.append(finding)
    if not pending or call_json is None or not max_calls:
        return results
    max_chars = getattr(call_json, "options", {}).get("max_input_chars", 24000)
    if type(max_chars) is not int or not 0 < max_chars <= 100000:
        raise ValueError("BOUNDED_RESOLVER_INPUT_LIMIT_INVALID")
    context_by_page = defaultdict(list)
    for block in blocks.values():
        page = block.get("page")
        context_by_page[block["source_id"], page if isinstance(page, int) else block["ordinal"]].append(block)
    for offset in range(0, min(len(pending), _BATCH_SIZE * max_calls), _BATCH_SIZE):
        batch = pending[offset:offset + _BATCH_SIZE]
        questions = []
        for item in batch:
            scope = {}
            for key in item["source_block_ids"]:
                block = blocks[key]
                page = block.get("page")
                position = page if isinstance(page, int) else block["ordinal"]
                for nearby in range(max(0, position - 2), position + 3):
                    scope.update((value["block_id"], value) for value in context_by_page[block["source_id"], nearby])
            scope = sorted(scope.values(), key=lambda block: (
                block["block_id"] not in item["source_block_ids"],
                not any(block["block_id"] == section["title_block_id"] for section in sections.values()), block["ordinal"]))
            questions.append({"finding_id": item["finding_id"], "reason": item["reason"], "quote": item["quote"][:800],
                "source_block_ids": item["source_block_ids"],
                "context": [{"block_id": value["block_id"], "locator": value["locator"], "kind": value["kind"],
                             "text": value["text"][:80]} for value in scope[:16]],
                "related_requirements": [{"requirement_id": key, "text": requirements[key]["text"][:300]}
                                         for key in item["requirement_refs"] if key in requirements]})
        name = f"n3-bounded-resolver-{offset // _BATCH_SIZE + 1:02d}"
        payload = {"schema_version": "bounded-resolver-v1", "questions": questions,
            "format_sections": [{key: section[key] for key in ("section_key", "title", "format_role", "title_block_id")}
                                for section in sections.values()],
            "task_instructions": "逐项依据所列原文定位处置，只返回可核对的原始ID。联立表式需列出每个表式标题和其表格或函正文的原始ID，同时引用列明这些表式的要求原文。无法证明时标 unresolved_needs_human。",
            "output_contract": ResolutionBatch.model_json_schema()}
        def chars():
            return len(json.dumps({**payload, "task_type": "resolve_format_ambiguity"}, ensure_ascii=False))

        # The allowed evidence is exactly what survives the projection. If a
        # frozen provider limit cannot fit even the projected schema, keep all
        # questions pending without making a doomed external request.
        while chars() > max_chars and any(question["context"] for question in questions):
            max(questions, key=lambda question: len(question["context"]))["context"].pop()
        if chars() > max_chars:
            results.extend({"finding_id": item["finding_id"], "candidate": None, "verified": False,
                            "reason": "bounded_input_does_not_fit"} for item in batch)
            continue
        scopes = {question["finding_id"]: {row["block_id"] for row in question["context"]} for question in questions}

        def execute():
            def validate(value):
                return ResolutionBatch.model_validate(value).model_dump(mode="json")

            value = call_json(ctx, "resolve_format_ambiguity", name, payload, validate)
            decisions = ResolutionBatch.model_validate(value).decisions
            indexed = defaultdict(list)
            for decision in decisions:
                indexed[decision.finding_id].append(decision)
            records = []
            for item in batch:
                identity = item["finding_id"]
                candidates = indexed[identity]
                candidate = candidates[0] if len(candidates) == 1 else None
                proof = _verify(candidate, item, scopes[identity], sections, membership, requirements, blocks,
                                document_map) if candidate else {}
                records.append({"finding_id": identity, "candidate": candidate.model_dump(mode="json") if candidate else None,
                                "verified": bool(proof), **proof})
            return {"decisions": records}

        results.extend(ctx.run_unit(name, payload, execute)["decisions"])
    return results
