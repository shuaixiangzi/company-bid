"""Separate response content from source review while preserving every obligation."""
from __future__ import annotations

import copy
import re

from .decision_trace import record_decision
from .storage import digest
from .slots import has_fill_marker
from .material_matching import _CERTIFICATE_KINDS
from .response_outline import (bidder_letter_echo, bill_of_quantities_child, chapter_topic, cover_heading,
                               format_key, format_keys, heading_or_pending, table_header_heading,
                               chapter_number, display_response_heading, technical_appendix_number)
from .writing_plan import _clean_writing_title


def _identity(prefix, value):
    return prefix + digest(value)[:20]


def _plain(text):
    return re.sub(r"\s+", "", text)


_FORMAT_BANNER = re.compile(r"第[一二三四五六七八九十百\d]+章[：:、.．]?(?:投标|响应)文件格式")
_SELF_DRAFT = re.compile(r"(?:格式\s*(?:自制|自拟)|承诺[书函]|情况说明)")
_SIGNATURE = re.compile(r"[（(](?:签[字章名署]|盖(?:单位|公)?章)(?:或(?:签[字章名署]|盖(?:单位|公)?章))?[）)]|"
                        r"(?:签[字章名署]|盖章|用印|项目名称|投标人|响应人)\s*[：:]\s*$|年\s*月\s*日\s*$")
_PROOF_DESTINATIONS = {
    "enterprise": (r"(?:投标人|响应人|供应商|公司|企业)?基本(?:情况|信息)(?:表)?", r"(?:资质|资格)(?:审查|证明|要求)?(?:资料|材料|表)"),
    "financial": (r"(?:近.{1,6})?财务(?:状况|情况|报表)(?:表|资料|材料)?", r"(?:近.{1,6})?财务审计(?:资料|材料|报告)?"),
    "performance": (r"(?:近年|近.{1,6}年)?(?:已?完成的?)?类似(?:项目|工程)(?:业绩|情况)?(?:表|资料|材料)?",
                    r"(?:企业|投标人|响应人)?业绩(?:情况|统计|一览|证明)?(?:表|资料|材料)?"
                    r"(?:[（(](?:后)?附(?:业绩|证明)材料[）)])?"),
    "bank": (r"(?:投标|响应)?保证金(?:凭证|证明|资料|材料)?", r"(?:投标人|响应人|供应商|企业)?基本情况(?:表)?"),
    "personnel": (r"项目管理机构(?:组成|人员)?(?:表|资料|材料)?", r"(?:主要|拟派|拟投入)?(?:人员|项目负责人|项目经理)简历(?:表)?"),
    "other": (r"其他(?:材料|资料)",),
}
_TECHNICAL_CHAPTER = re.compile(r"(?:(?:项目管理及)?技术(?:方案|标(?:文件)?|服务方案|部分|响应(?:文件)?)|施工组织设计|施工方案|实施方案)")
_QUALIFICATION_CHAPTER = re.compile(r"(?:资格审查|资格证明|资格)(?:资料|材料|文件)")
_QUALIFICATION_PREFACE = re.compile(r"(?:投标人|响应人|供应商)?资格(?:条件|要求)")
_REVIEW_INDEX = re.compile(r"(?:(?:初步|详细|初审|详审)?评审(?:应答|索引)|评标索引)表")
_GUARANTEE_OPTION = re.compile(r"保函|电汇|转账|保证保险|银行汇款|银行保函")
_COMMITMENT_STUB = re.compile(r"自拟承诺待补(?:[（(]原件第(?P<page>\d+)页[，,]\s*第\d+项[）)])?$")


def _consolidate_commitments(arranged, details, blocks, issues):
    """Fold adjacent small follow-up stubs from one source page into one H2."""
    output, moves = [], []
    pending = []
    chapter = None

    def flush():
        if len(pending) < 2:
            output.extend(section for _, section in pending)
        else:
            owner = pending[0][1]
            group = [section for _, section in pending]
            owner["title"] = "承诺函（自拟格式）"
            owner["start_on_new_page"] = False
            for key in ("requirement_refs", "source_refs", "nonwriting_requirement_refs"):
                owner[key] = list(dict.fromkeys(value for item in group for value in item[key]))
            combined = []
            for number, item in enumerate(group, 1):
                originals = item["fixed_content"] or [
                    {"kind": "paragraph", "text": details[rid]["text"], "source_refs": item["source_refs"]}
                    for rid in dict.fromkeys(item["requirement_refs"])]
                combined.extend({**original, "text": f"（{number}）{original['text']}" if index == 0 else original["text"]}
                                for index, original in enumerate(originals))
            owner["fixed_content"] = combined
            for _, section in pending[1:]:
                for issue in issues:
                    if issue["section_id"] == section["section_id"]:
                        issue["section_id"] = owner["section_id"]
                moves.append({"from_section_id": section["section_id"], "to_section_id": owner["section_id"]})
            output.append(owner)
        pending.clear()

    for section in arranged:
        if section["level"] == 1:
            chapter = section["section_id"]
        match = _COMMITMENT_STUB.search(section["title"])
        content = section["fixed_content"]
        if (chapter and match and section["level"] == 2 and section["render_body"] and
                not _section_has_output(section) and all(item["kind"] == "paragraph" for item in content)
                and len(content) <= 2 and sum(len(item["text"]) for item in content) < 1200):
            locations = {(block["source_id"], found[1]) for rid in section["requirement_refs"]
                         for cite in details[rid].get("citations", ()) for key in cite.get("block_ids") or [cite["block_id"]]
                         if (block := blocks.get(key)) and (found := re.match(r"pdf/page\[(\d+)\]", block["locator"]))}
            if not locations and match["page"] and len(section["source_refs"]) == 1:
                locations = {(section["source_refs"][0], match["page"])}
            if len(locations) == 1:
                key = (chapter, *next(iter(locations)))
                if pending and pending[-1][0] != key:
                    flush()
                pending.append((key, section))
                continue
        flush()
        output.append(section)
    flush()
    return output, moves


def _proof_topic(kind):
    if kind in {"financial_audit", "financial_audit_report"}:
        return "financial"
    if kind in {"bank_opening_permit", "bank_account_license"}:
        return "bank"
    if ((kind in _CERTIFICATE_KINDS and kind != "bank_account_license") or
            kind.startswith(("iso_", "corrosion_", "anti_corrosion_"))):
        return "enterprise"
    if kind.startswith("performance_") or kind == "historical_performance_package":
        return "performance"
    return {"personnel_proof_package": "personnel"}.get(kind)


def _section_has_output(section):
    return any(section[field] for field in ("table_refs", "attachment_refs", "writing_tasks", "fact_refs"))


def _substantive_format_ids(formal):
    substantive, parents = set(), []
    for section in formal:
        if _REVIEW_INDEX.fullmatch(format_key(section["title"])):
            parents.clear()
        while parents and parents[-1]["level"] >= section["level"]:
            parents.pop()
        if _section_has_output(section) or any(
                not heading_or_pending(item.get("text", ""), section["title"]) for item in section["fixed_content"]):
            substantive.update(s["section_id"] for s in [*parents, section])
        parents.append(section)
    return substantive


def _can_review_source(texts):
    return all(not has_fill_marker(text) and not any(_SIGNATURE.search(line) for line in text.splitlines())
               for text in texts)


def _displayable_format_sections(sections, formats, blocks, covers):
    """Identify structural banners and heading-only TOC echoes before routing."""
    formal = [section for section in sections if section["section_id"] in formats and
              section["section_id"] not in covers and section["render_body"] and
              section.get("document_role", "response") == "response"]
    substantive = _substantive_format_ids(formal)
    echoes = set()
    later = set()
    for section in reversed(formal):
        sid = section["section_id"]
        chapter = formats[sid]
        key = format_key(section["title"])
        source = chapter.get("citation", {}).get("source_id")
        keys = {(source, candidate) for candidate in format_keys(section["title"])}
        body = [blocks[bid] for bid in chapter.get("content_block_ids", []) if bid in blocks]
        texts = [item.get("text", "") for item in section["fixed_content"]]
        short_echo = all(heading_or_pending(text, section["title"]) for text in texts)
        banner = bool(_FORMAT_BANNER.fullmatch(_plain(section["title"])) or key == "目录")
        toc_entries = [line.strip() for text in texts for line in text.splitlines() if line.strip()]
        if (sid not in substantive and
                all(item.get("kind") == "paragraph" for item in body) and
                ((short_echo and (keys & later or covers and cover_heading(section["title"]))) or
                 (banner and _can_review_source(texts) and all(
                    len(line) <= 70 and (format_key(line) in {key, "目录"} or
                    any((source, k) in later for k in format_keys(line)) or re.search(r"[.．·…]{2,}\s*\d+$", line))
                    for line in toc_entries)))):
            echoes.add(sid)
        elif sid in substantive or any(item.get("kind") != "paragraph" for item in body):
            later.update(keys)
    return [s for s in formal if s["section_id"] not in echoes], echoes


def _proof_display_labels(attachment_ids, actual, candidate=None):
    """Name only the exact attached objects, never other same-RID material."""
    origins = []
    for aid in attachment_ids:
        item = actual[aid]
        title = item.get("title", "").strip()
        if not title:
            continue
        key = (item.get("bundle_id") or aid, title)
        origin = next((row for row in origins if (row["bundle_id"], row["title"]) == key), None)
        if origin is None:
            origin = {"title": title, "bundle_id": key[0], "attachment_ids": [], "source_refs": [],
                      "label_source": "attachment.title"}
            origins.append(origin)
        origin["attachment_ids"].append(aid)
        origin["source_refs"] = list(dict.fromkeys([*origin["source_refs"], *item.get("source_refs", [])]))
    if not origins and candidate:
        field = "title" if candidate.get("title") else "basis.maintained_title"
        title = candidate.get("title") or candidate.get("basis", {}).get("maintained_title", "")
        if title.strip():
            origins.append({"title": title.strip(), "bundle_id": candidate.get("group_id"),
                "attachment_ids": list(attachment_ids), "source_refs": list(candidate.get("source_refs", [])),
                "label_source": "assembly_candidate." + field})
    return list(dict.fromkeys(row["title"] for row in origins)), origins


def _proof_label_prefix(labels):
    return "已附证明：" + "；".join("“" + value + "”" for value in labels) + "。" if labels else ""


def _relocate_material_preamble(main, subgroups, format_sections, blocks, known, add_refs, *, pending=None):
    """Keep a proven 'other materials' introduction with its own subheading."""
    target = subgroups.get("其他")
    if target is None:
        return []
    result = []
    for section in main:
        chapter = format_sections.get(section["section_id"], {})
        ids = chapter.get("content_block_ids", [])
        anchors = [i for i, bid in enumerate(ids) if blocks[bid]["text"] == target["title"]]
        if len(anchors) != 1:
            continue
        tail = [blocks[bid] for bid in ids[anchors[0] + 1:]]
        if (not tail or not tail[0]["text"].startswith("其中单位负责人")
                or not tail[-1]["text"].endswith(("格式如下：", "格式如下:"))):
            continue
        anchor = blocks[ids[anchors[0]]]
        scope = [anchor, *tail]
        positions = [re.fullmatch(r"pdf/page\[(\d+)\]/line\[(\d+)\]", b["locator"]) for b in scope]
        if (not all(positions) or len({b["source_id"] for b in scope}) != 1
                or any(b.get("origin") != "native" or b.get("read_disposition") or b["kind"] != "paragraph" for b in scope)):
            continue
        page, start = map(int, positions[0].groups())
        if any((int(p[1]), int(p[2])) != (page, start + i) for i, p in enumerate(positions)):
            continue
        following = [f for f in format_sections.values() if f["title"] == "单位负责人为同一人或存在控股、管理关系的单位情况说明"
                     and f.get("content_block_ids")]
        following = [f for f in following if (b := blocks[f["content_block_ids"][0]])["source_id"] == anchor["source_id"]
                     and b["locator"].startswith(f"pdf/page[{page+1}]/") and b["text"] == f["title"]]
        if len(following) != 1:
            continue
        moved, conflict = [], None
        for source in tail:
            matches = [item for item in section["fixed_content"] if item["kind"] == "paragraph" and item["text"] == source["text"]]
            if len(matches) != 1:
                conflict = "MATERIAL_PREAMBLE_SOURCE_OWNER_AMBIGUOUS"
                break
            moved.append(matches[0])
        if conflict is None and (target["fixed_content"] or section["fixed_content"][-len(moved):] != moved):
            conflict = "MATERIAL_PREAMBLE_ORDER_CONFLICT"
        if conflict:
            if pending is None:
                raise ValueError(conflict)
            pending.append({"from_section_id": section["section_id"], "to_section_id": target["section_id"],
                "source_heading_block_id": anchor["block_id"], "source_block_ids": [b["block_id"] for b in tail],
                "error_code": conflict, "status": "original_placement_pending_review"})
            continue
        target["fixed_content"] = moved
        section["fixed_content"] = section["fixed_content"][:-len(moved)]
        target["source_refs"] = list(dict.fromkeys([*target["source_refs"], *(ref for item in moved for ref in item["source_refs"])]))
        refs = [rid for rid in section["requirement_refs"] if all(b["text"] in known[rid]["text"] for b in tail)]
        add_refs(target, refs)
        result.append({"from_section_id": section["section_id"], "to_section_id": target["section_id"],
            "source_heading_block_id": anchor["block_id"], "source_block_ids": [b["block_id"] for b in tail],
            "following_format_id": following[0]["format_id"], "requirement_refs": refs,
            "before_after_content_sha256": digest(moved), "rule": "contiguous_other_materials_introduction_v1"})
    return result


def organize_response(sections, requirements, details, formats, blocks, issues, attachments,
                      manifest, material_report, *, preserve_grounded=False, unresolved_response_refs=(),
                      rule_source_refs=(), preserved_format_headings=None, preserved_review_sections=()):
    """Change presentation, never eligibility or the original requirement text.

    A review-only obligation always receives an explicit response-side pending
    marker. Original sections, sources and individual issues stay in the review.
    """
    known = {r["requirement_id"]: r for r in requirements}
    # Keep the format section's original application identity.
    from .extraction import _id
    format_sections = {_id("SEC-", f["format_id"]): f for f in formats}
    cover_ids = {section_id for section_id, chapter in format_sections.items()
                 if chapter.get("source_role") == "prescribed_cover"}
    format_sections.update(preserved_format_headings or {})
    before = {s["section_id"]: copy.deepcopy(s) for s in sections}
    main, review, changes, new_sections = [], [], [], []

    def marker(section, refs, title, reason, action, severity="missing"):
        item = {"issue_id": f"M-{len(issues) + 1:03d}", "section_id": section["section_id"],
            "requirement_refs": list(dict.fromkeys(refs)), "title": title, "reason": reason,
            "action": action, "severity": severity,
            "source_requirement": "\n".join(known[r]["text"] for r in dict.fromkeys(refs))}
        issues.append(item)
        return item["issue_id"]

    def add_refs(section, refs):
        section["requirement_refs"] = list(dict.fromkeys([*section["requirement_refs"], *refs]))
        section["source_refs"] = list(dict.fromkeys([*section["source_refs"],
            *(ref for rid in refs for ref in known[rid]["source_refs"])]))
        written = {ref for task in section["writing_tasks"] for ref in task["requirement_refs"]}
        section["nonwriting_requirement_refs"] = list(dict.fromkeys([*section["nonwriting_requirement_refs"],
            *(ref for ref in section["requirement_refs"] if ref not in written)]))

    def create(key, title, refs, level=1):
        value = {"section_id": _identity("SEC-", ["response-organization-v1", key]),
            "title": title, "document_role": "response", "kind": "facts", "requirement_refs": [],
            "source_refs": [], "fact_refs": [], "table_refs": [], "attachment_refs": [], "writing_tasks": [],
            "fixed_content": [], "nonwriting_requirement_refs": [], "level": level,
            "start_on_new_page": False, "render_body": True}
        add_refs(value, refs);new_sections.append(value)
        return value

    formal, format_echoes = _displayable_format_sections(sections, format_sections, blocks, cover_ids)
    letters = [s for s in formal if re.match(r"(?:投标函|响应函)", chapter_topic(s["title"]))]
    letter = next((s for s in letters if re.fullmatch(r"投标函|响应函", chapter_topic(s["title"]))), None)
    if letter is None and letters:
        letter = letters[0]
    if letter:
        format_echoes.update(s["section_id"] for s in sections if s not in letters and not _section_has_output(s)
            and (bidder_letter_echo(s["title"]) or bidder_letter_echo("\n".join(
                item.get("text", "") for item in s["fixed_content"]))))

    def formal_destination(topic):
        for pattern in _PROOF_DESTINATIONS.get(topic, ()):
            matches = [s for s in formal if re.fullmatch(pattern, chapter_topic(s["title"]))]
            if matches:
                if len(matches) == 1:
                    return matches[0]
                if topic == "bank":
                    permit = [s for s in matches if any(re.search(r"开户许可证|基本存款账户信息", item.get("text", ""))
                                                         for item in s["fixed_content"])]
                    if len(permit) == 1:
                        return permit[0]
                    continue
                return None
        return None

    destinations_by_topic = {topic: formal_destination(topic) for topic in _PROOF_DESTINATIONS}
    other = destinations_by_topic["other"]
    backbone_ids = {s["section_id"] for s in destinations_by_topic.values() if s is not None}
    groups = [*material_report.get("proof_groups", []), *material_report.get("assembly_candidates", [])]
    proof_topics = {}
    for group in groups:
        topic = _proof_topic(group.get("proof_kind") or group.get("basis", {}).get("proof_kind") or "")
        if topic:
            for aid in group["attachment_ids"]:
                proof_topics.setdefault(aid, set()).add(topic)
    section_by_id = {section["section_id"]: section for section in sections}
    bundles = {}
    for item in attachments:
        bundles.setdefault(item.get("bundle_id") or item["attachment_id"], []).append(item)
    proof_moves, proof_routes = [], {}
    moved_requirements, cross_references = {}, {}
    for items in bundles.values():
        owners = {item["section_id"] for item in items}
        topics = {topic for item in items for topic in proof_topics.get(item["attachment_id"], ())}
        bundle_id = items[0].get("bundle_id") or items[0]["attachment_id"]
        if len(owners) != 1 or len(topics) != 1:
            record_decision("N3", "proof_bundle_relocation", bundle_id, "retained",
                            "bundle_owner_not_unique" if len(owners) != 1 else "proof_topic_not_unique",
                            owner_section_ids=sorted(owners), proof_topics=sorted(topics))
            continue
        old = section_by_id[owners.pop()]
        topic = topics.pop()
        target = destinations_by_topic.get(topic)
        if target is old or target is None or (old["section_id"] in format_sections and
                                               topic not in {"financial", "bank"}):
            record_decision("N3", "proof_bundle_relocation", bundle_id, "retained",
                            "already_at_designated_owner" if target is old else "no_unique_formal_destination" if target is None
                            else "existing_prescribed_format_owner_protected", proof_topic=topic,
                            owner_section_id=old["section_id"], target_section_id=target["section_id"] if target else None)
            continue
        ids = [item["attachment_id"] for item in items]
        refs = list(dict.fromkeys(rid for item in items for rid in item["requirement_refs"]))
        add_refs(target, refs)
        old["attachment_refs"] = [aid for aid in old["attachment_refs"] if aid not in ids]
        target["attachment_refs"].extend(ids)
        for item in items:
            item["section_id"] = target["section_id"]
            proof_routes[item["attachment_id"]] = target
            key = ("证明材料见“" + old["title"] + "”章节。", tuple(item["source_refs"]))
            cross_references.setdefault(key, set()).add(target["title"])
        for rid in refs:
            moved_requirements.setdefault((old["section_id"], rid), set()).add(target["section_id"])
        proof_moves.append({"from_section_id": old["section_id"], "to_section_id": target["section_id"],
                            "attachment_ids": ids, "requirement_refs": refs})
        record_decision("N3", "proof_bundle_relocation", bundle_id, "moved", "unique_formal_destination_for_proof_topic",
                        proof_topic=topic, **proof_moves[-1])
    for item in issues:
        owner = section_by_id.get(item["section_id"], {})
        if any(owner.get(field) for field in ("table_refs", "writing_tasks", "fact_refs")):
            continue
        destinations = [moved_requirements.get((item["section_id"], rid), set()) for rid in item["requirement_refs"]]
        if destinations and len(destinations[0]) == 1 and all(ids == destinations[0] for ids in destinations):
            former_section_id = item["section_id"]
            item["section_id"] = next(iter(destinations[0]))
            record_decision("N3", "proof_pending_route", item["issue_id"], "moved", "all_issue_requirements_follow_relocated_proof",
                            from_section_id=former_section_id, to_section_id=item["section_id"],
                            requirement_refs=item["requirement_refs"])

    declarations = []
    for section in sections:
        old_role = section.get("document_role", "response")
        sid = section["section_id"]
        chapter = format_sections.get(sid)
        texts = [item.get("text", "") for item in section["fixed_content"]]
        for item in section["fixed_content"]:
            destinations = cross_references.get((item.get("text", ""), tuple(item["source_refs"])), set())
            if len(destinations) == 1:
                item["text"] = "证明材料见“" + next(iter(destinations)) + "”章节。"
        refs = section["requirement_refs"]
        quotes = [known[rid]["text"] for rid in refs]
        has_output = _section_has_output(section)
        is_format_navigation = bool(chapter and chapter.get("source_role") == "response_navigation")
        declaration = (other is not None and section["render_body"] and
                       not has_output and sid not in cover_ids and sid not in backbone_ids and
                       (not chapter or chapter.get("self_authored_scope") or chapter.get("status") == "not_prescribed") and
                       (_SELF_DRAFT.search(section["title"]) or any(_SELF_DRAFT.search(text) for text in quotes)))
        rule_only_format = (any(rid in rule_source_refs for rid in refs) and
                            all(rid.startswith("R-FORM-") or rid in rule_source_refs for rid in refs))
        review_quote = (not has_output and sid not in cover_ids and sid not in backbone_ids and not declaration and
                        (not chapter or rule_only_format) and
                        not any(rid.startswith("R-REVIEW-") for rid in refs) and
                        _can_review_source([*texts, *quotes]) and
                        (backbone_ids or any((sid, rid) in moved_requirements or rid in rule_source_refs for rid in refs)))
        keep_original = section["fixed_content"] and any(
            rid in unresolved_response_refs or known[rid]["response_mode"] == "factual_response"
            for rid in section["requirement_refs"])
        preserve = (preserve_grounded or backbone_ids) and section["render_body"] and (has_output or keep_original
            or any(rid.startswith("R-REVIEW-") for rid in section["requirement_refs"]))
        contract_review = (preserve_grounded and not chapter and not has_output and
                           "原文与待核事项" in section["title"] and
                           all(text.startswith(("合同条款", "合同原文")) for text in texts))
        if old_role == "review" or contract_review:
            section["document_role"] = "review"
            review.append(section)
            role_basis = "previously_routed_to_review" if old_role == "review" else "contract_source_review_only"
        elif sid in format_echoes or is_format_navigation or review_quote or (
                table_header_heading(section["title"]) and not has_output):
            section["document_role"] = "review"
            review.append(section)
            role_basis = ("duplicated_format_heading" if sid in format_echoes else
                          "source_format_navigation" if is_format_navigation else
                          "supported_source_quote_for_review" if review_quote else "table_header_without_response_content")
        elif declaration:
            title = re.sub(r"[（(]格式\s*(?:自制|自拟)[）)]", "", section["title"]).strip()
            if re.search(r"单位负责人", title) and re.search(r"控股|管理关系", title):
                number = re.match(r"^[（(][一二三四五六七八九十\d]+[）)]", title)
                title = (number[0] if number else "") + "单位负责人与控股管理关系情况说明"
            fallback = "情况说明" if "情况说明" in title else "承诺函" if "承诺函" in title else "自拟承诺待补"
            title = _clean_writing_title(title, fallback)
            section.update(document_role="response", title=title if len(title) <= 30 else fallback,
                           level=min(3, other["level"] + 1), start_on_new_page=False)
            if not section["fixed_content"] and not any(item["section_id"] == sid for item in issues):
                marker(section, refs, "自拟响应待补", "已定位招标要求，待核实公司情况及本次适用范围。",
                       "根据真实、可追溯的信息编写并按招标要求签署。")
            declarations.append(section)
            role_basis = "self_drafted_declaration_in_other_materials"
        elif chapter or section["writing_tasks"] or preserve:
            section["document_role"] = "response"
            if chapter and re.match(r"^\d+\s+\S", chapter["title"]):
                section["level"] = 1
            main.append(section)
            role_basis = ("source_format_section" if chapter else "writing_task" if section["writing_tasks"]
                          else "preserved_grounded_content")
        elif section["render_body"]:
            section["document_role"] = "review"
            review.append(section)
            role_basis = "visible_section_without_response_route"
        else:
            # Non-visible procedure records remain available to the checklist.
            section["document_role"] = "review"
            review.append(section)
            role_basis = "non_visible_procedure_record"
        record_decision("N3", "section_document_role", sid, section["document_role"], role_basis,
                        previous_role=old_role, render_body=section["render_body"], source_refs=section["source_refs"],
                        requirement_refs=section["requirement_refs"])
        if section["document_role"] != old_role:
            changes.append({"section_id": section["section_id"], "from": old_role, "to": section["document_role"],
                            "requirement_refs": section["requirement_refs"]})

    families = [s for s in main if format_sections.get(s["section_id"], {}).get("source_derivation", {}).get("kind")
                == "native_material_family_prefix"]
    family = families[0] if len(families) == 1 else None
    subgroups, relocations = {}, []
    if family:
        chapter = format_sections[family["section_id"]]
        for bid in chapter["source_derivation"]["sibling_block_ids"]:
            block = blocks[bid]
            match = re.fullmatch(r"\s*(\d+\.\d+)[、,.．]?\s*(资质|业绩|财务要求|信誉要求|人员要求|其他)材料[：:]?\s*", block["text"])
            if not match:
                continue
            topic = {"财务要求": "财务", "信誉要求": "信誉", "人员要求": "人员"}.get(match[2], match[2])
            refs = [rid for rid, item in details.items() if _plain(item["text"]) == _plain(block["text"])]
            section = create([family["section_id"], bid], block["text"].strip(), refs or family["requirement_refs"], 2)
            subgroups[topic] = section
        # Reassign the native material subheadings that an earlier flat format
        # continuation placed after the performance table. Text itself is exact.
        heading_texts = {_plain(s["title"]): s for s in subgroups.values()}
        for section in main:
            retained = []
            for item in section["fixed_content"]:
                target = heading_texts.get(_plain(item.get("text", ""))) if item["kind"] == "paragraph" else None
                if target is None:
                    retained.append(item)
                else:
                    target["source_refs"] = list(dict.fromkeys([*target["source_refs"], *item["source_refs"]]))
                    relocations.append({"from_section_id": section["section_id"], "to_section_id": target["section_id"],
                                        "source_refs": item["source_refs"], "text_sha256": digest(item["text"])})
            section["fixed_content"] = retained

    preamble_pending = []
    preamble_relocations = _relocate_material_preamble(main, subgroups, format_sections, blocks, known, add_refs,
        pending=preamble_pending if preserve_grounded else None)
    for pending in preamble_pending:
        section = next(s for s in main if s["section_id"] == pending["from_section_id"])
        pending["issue_id"] = marker(section, section["requirement_refs"], "原文说明归属待核",
            "说明段落的归属或顺序未能唯一核实，原段落继续保留在现有章节。",
            "对照原件标题、说明和相邻表格，确认说明段落的归属及顺序。", "warning")

    def topic_for(text):
        if re.search(r"业绩|历史项目|项目合同|中标通知|验收文件", text):return "业绩"
        if re.search(r"人员|项目负责人|项目经理|身份证|社会保险|职称|CP[234]", text):return "人员"
        if re.search(r"财务|审计|资产负债|资信", text):return "财务"
        if re.search(r"信誉|信用|诉讼|仲裁|行贿|黑名单|事故", text):return "信誉"
        if re.search(r"资质|营业执照|法人资格|质量管理体系认证|证书", text):return "资质"
        return "其他"

    outline_moves = []
    formal_ids = {s["section_id"] for s in formal}
    technical = [s for s in main if s["section_id"] in formal_ids and s["level"] == 1 and
                 _TECHNICAL_CHAPTER.fullmatch(chapter_topic(s["title"]))]
    if not technical:
        technical = [s for s in main if s["level"] == 1 and _TECHNICAL_CHAPTER.fullmatch(chapter_topic(s["title"]))]
    if not technical:
        technical = [s for s in main if s["section_id"] in formal_ids and s["level"] == 2 and
                     _TECHNICAL_CHAPTER.fullmatch(chapter_topic(s["title"]))]
    qualification = [s for s in main if s["section_id"] in formal_ids and s["level"] == 1 and
                     _QUALIFICATION_CHAPTER.fullmatch(chapter_topic(s["title"]))]
    trailing = []
    children = {}

    def nest(section, parent, reason):
        main.remove(section)
        section.update(level=min(3, parent["level"] + 1), start_on_new_page=False)
        children.setdefault(parent["section_id"], []).append(section)
        outline_moves.append({"section_id": section["section_id"], "parent_section_id": parent["section_id"]})
        record_decision("N3", "response_outline_parent", section["section_id"], "nested", reason,
                        parent_section_id=parent["section_id"], level=section["level"])

    boq = None
    for section in main:
        if re.fullmatch(r"(?:已标价)?工程量清单", chapter_topic(section["title"])):
            boq = section
        elif boq and bill_of_quantities_child(section["title"]):
            section.update(level=min(3, boq["level"] + 1), start_on_new_page=False)
            outline_moves.append({"section_id": section["section_id"], "parent_section_id": boq["section_id"]})
            record_decision("N3", "response_outline_parent", section["section_id"], "nested", "bill_of_quantities_child_heading",
                            parent_section_id=boq["section_id"], level=section["level"])
        elif section["level"] == 1:
            boq = None

    if len(qualification) == 1:
        for section in main[:]:
            key = format_key(section["title"])
            if section is qualification[0]:
                continue
            financial_clause = re.match(r"财务(?:要求|条件)[：:]", key)
            if financial_clause and section["section_id"] not in formal_ids:
                section["title"] = display_response_heading(section["title"])
            if financial_clause or re.match(r"关联关系(?:说明|情况)", key) or (
                    section["level"] == 1 and re.match(r"财务(?:状况|情况|审计)", key)):
                nest(section, qualification[0], "qualification_chapter_financial_or_affiliation_section")

    # Move stray non-format contract subclauses (e.g. "4.4 乙方开户银行...") out of top-level H1s.
    for section in main[:]:
        if (section["level"] == 1 and section["section_id"] not in formal_ids
                and section["section_id"] not in cover_ids and not section["writing_tasks"]
                and not section["attachment_refs"]
                and re.match(r"^\s*\d+\.\d+\s*(?:甲方|乙方|发包人|承包人|双方)", section["title"])):
            main.remove(section)
            section["document_role"] = "review"
            review.append(section)
            changes.append({"section_id": section["section_id"], "from": "response", "to": "review",
                            "requirement_refs": section["requirement_refs"]})
            record_decision("N3", "section_document_role", section["section_id"], "review", "stray_contract_subclause",
                            previous_role="response", requirement_refs=section["requirement_refs"])

    if technical:
        latest_technical = None
        top_level = None
        for section in main[:]:
            tasks = section["writing_tasks"]
            if technical_appendix_number(section["title"]):
                if section["section_id"] not in formal_ids:
                    section["title"] = display_response_heading(section["title"])
                target = latest_technical or technical[0]
                if top_level is not target or section["level"] != 2:
                    nest(section, target, "numbered_technical_appendix")
                section.update(level=2, start_on_new_page=False)
                continue
            if section["level"] == 1:
                top_level = section
            if section in technical:
                latest_technical = section
            if (len(technical) == 1 and section["section_id"] not in formal_ids and tasks and all(
                    known[rid]["category"] == "technical" for task in tasks for rid in task["requirement_refs"])):
                nest(section, technical[0], "unique_technical_parent_for_writing_tasks")

    first_chapter = next((i for i, s in enumerate(main) if s["section_id"] in formal_ids and s["level"] == 1), 0)
    for section in main[:first_chapter]:
        if section["section_id"] in cover_ids or _REVIEW_INDEX.fullmatch(format_key(section["title"])):
            continue
        categories = {known[rid]["category"] for rid in section["requirement_refs"] if not rid.startswith("R-FORM-")}
        if len(qualification) == 1 and (categories == {"qualification"} or
                                       _QUALIFICATION_PREFACE.fullmatch(format_key(section["title"]))):
            nest(section, qualification[0], "qualification_preface_before_first_formal_chapter")
        elif _section_has_output(section):
            main.remove(section)
            trailing.append(section)
        else:
            main.remove(section)
            section["document_role"] = "review"
            review.append(section)
            changes.append({"section_id": section["section_id"], "from": "response", "to": "review",
                            "requirement_refs": section["requirement_refs"]})
            record_decision("N3", "section_document_role", section["section_id"], "review", "preface_without_response_output",
                            previous_role="response", requirement_refs=section["requirement_refs"])

    def _excludes_quotation(rid: str) -> bool:
        return any(ctx.get("operator") == "exclude_commercial_quotation"
                   for ctx in known[rid].get("source_contexts", ()))

    summary_groups = {}
    trailing_tech = [s for s in trailing if any(_excludes_quotation(rid) for rid in s["requirement_refs"])]
    trailing_general = [s for s in trailing if s not in trailing_tech]
    for key, group_sections in (("技术补充响应与待核事项", trailing_tech), ("补充响应与待核事项", trailing_general)):
        if not group_sections:
            continue
        refs = list(dict.fromkeys(rid for section in group_sections for rid in section["requirement_refs"]))
        parent = summary_groups[key] = create(key, key, refs)
        marker(parent, refs, key, "补充栏目保留已采用资料及原文。", "核对以下各栏目及其来源后完成响应。", "warning")
        for section in group_sections:
            section.update(level=2, start_on_new_page=False)
            outline_moves.append({"section_id": section["section_id"], "parent_section_id": parent["section_id"]})
            record_decision("N3", "response_outline_parent", section["section_id"], "nested", "supplemental_section_group",
                            parent_section_id=parent["section_id"], level=section["level"])
    response_ids = {s["section_id"] for s in [*main, *declarations, *trailing, *(s for group in children.values() for s in group)]}
    for section in review:
        for rid in section["requirement_refs"]:
            if known[rid]["response_mode"] == "procedure":
                continue
            detail = details.get(rid, known[rid])
            # Contract source is never moved into a company qualification slot.
            contract = bool(re.search(r"合同条款|原文与待核事项|合同条款原文", section["title"] + "\n" +
                "\n".join(i.get("text", "")[:60] for i in section["fixed_content"])))
            qualification = known[rid]["category"] == "qualification" and not contract
            topic = topic_for(detail["text"])
            target = letter if section["section_id"] in format_echoes and bidder_letter_echo(
                section["title"] + "\n" + "\n".join(item.get("text", "") for item in section["fixed_content"])) else None
            destination_rule = "letter_echo"
            if target is None:
                target = subgroups.get(topic) if qualification else None
                destination_rule = "qualification_material_subgroup"
            if target is None and qualification and topic == "财务":
                target = destinations_by_topic["financial"]
                destination_rule = "formal_financial_destination"
            if target is None:
                target = next((s for s in main if s["section_id"] in moved_requirements.get((section["section_id"], rid), ())), None)
                destination_rule = "relocated_proof_destination"
            if target is None:
                key = ("技术补充响应与待核事项" if _excludes_quotation(rid)
                       else "合同条款响应待核事项" if contract else "补充响应与待核事项")
                if key not in summary_groups:
                    summary_groups[key] = create(key, key, [rid])
                target = summary_groups[key]
                destination_rule = ("supplemental_technical_review" if _excludes_quotation(rid) else
                                    "contract_source_review" if contract else "supplemental_response_review")
            add_refs(target, [rid])
            response_ids.add(target["section_id"])
            record_decision("N3", "response_pending_destination", rid, "routed", destination_rule,
                            from_section_id=section["section_id"], to_section_id=target["section_id"])

    # One response marker per destination; detailed original issues remain
    # separate in the review document and in the immutable plan.
    review_refs = {rid for s in review for rid in s["requirement_refs"]
                   if known[rid]["response_mode"] != "procedure"}
    pending_links = []
    moved_destinations = {sid for ids in moved_requirements.values() for sid in ids}
    proof_destinations = [target for target in main if target["section_id"] in moved_destinations or
                          target is destinations_by_topic["financial"]]
    for target in [*subgroups.values(), *summary_groups.values(), *proof_destinations, *([letter] if letter else [])]:
        refs = [rid for rid in target["requirement_refs"] if rid in review_refs]
        if refs:
            iid = marker(target, refs, target["title"].rstrip("：:") + "待核对及补充",
                "本栏目仍有待补资料、待确认事实或适用条件；详细原文、逐项缺项及来源保存在配套核对清单。",
                "核对本栏目实际资料与全部招标条件，补齐对应缺项后线下完成响应；不得将已有候选材料视为资格通过。")
            pending_links.append({"section_id": target["section_id"], "requirement_refs": refs, "issue_id": iid})

    # Move complete proof packages into the response, retaining every actual
    # originating requirement and an explicit applicability warning.
    supplied = {a["attachment_id"]: a for a in manifest.get("attachments", [])}
    adopted = {a["attachment_id"]: a for a in attachments}
    assembly = []
    for candidate in material_report.get("assembly_candidates", []):
        rid = candidate["requirement_id"]
        if rid not in known:
            record_decision("N3", "proof_response_assembly", rid, "not_placed", "requirement_not_in_response_plan",
                            group_id=candidate.get("group_id"), source_refs=candidate.get("source_refs", []))
            continue
        text = details.get(rid, known[rid])["text"]
        relocated = {proof_routes[aid]["section_id"] for aid in candidate["attachment_ids"] if aid in proof_routes}
        proof_topic = _proof_topic(candidate.get("basis", {}).get("proof_kind") or "")
        subgroup_key = {"enterprise": "资质", "financial": "财务", "performance": "业绩", "personnel": "人员"}.get(proof_topic)
        target = (section_by_id[next(iter(relocated))] if len(relocated) == 1 else
                  (subgroups.get(subgroup_key) if subgroup_key else subgroups.get(topic_for(text))) or family)
        if target is None and not any(aid in adopted for aid in candidate["attachment_ids"]):
            target = destinations_by_topic.get(proof_topic)
        if target is None:
            targets = [s for s in main if rid in s["requirement_refs"] and s["section_id"] not in cover_ids]
            if len(targets) != 1:
                record_decision("N3", "proof_response_assembly", rid, "not_placed",
                                "no_eligible_response_destination" if not targets else "response_destination_not_unique",
                                group_id=candidate.get("group_id"), attachment_ids=candidate["attachment_ids"],
                                candidate_section_ids=[section["section_id"] for section in targets],
                                source_refs=candidate.get("source_refs", []))
                continue
            target = targets[0]
        add_refs(target, [rid])
        response_ids.add(target["section_id"])
        placed = []
        for aid in candidate["attachment_ids"]:
            original = supplied[aid]
            if aid in adopted and adopted[aid]["section_id"] in response_ids:
                owner = section_by_id.get(adopted[aid]["section_id"])
                if owner is None:
                    owner = next(s for s in new_sections if s["section_id"] == adopted[aid]["section_id"])
                add_refs(owner, [rid]);adopted[aid]["requirement_refs"] = list(dict.fromkeys([*adopted[aid]["requirement_refs"], rid]))
                placed.append(aid)
                continue
            for old in [*sections, *new_sections]:
                old["attachment_refs"] = [ref for ref in old["attachment_refs"] if ref != aid]
            old_refs = adopted[aid]["requirement_refs"] if aid in adopted else []
            add_refs(target, old_refs)
            value = {**copy.deepcopy(original), "section_id": target["section_id"],
                     "requirement_refs": list(dict.fromkeys([*old_refs, rid]))}
            if aid in adopted:
                attachments.remove(adopted[aid])
            attachments.append(value);adopted[aid] = value
            target["attachment_refs"] = list(dict.fromkeys([*target["attachment_refs"], aid]));placed.append(aid)
        if placed:
            labels, label_origins = _proof_display_labels(placed, adopted, candidate)
            title = "已附证明的适用条件仍待核对"
            reason = _proof_label_prefix(labels) + "按已维护来源装配完整证明包；没有据此认定资格合格、获得评分或确定本次人员派任。"
            action = "；".join(candidate.get("pending_checks", [])) or "核对原件、日期、等级及本次适用范围。"
            existing = next((item for item in issues if item["requirement_refs"] == [rid]
                and item["title"] == "证明材料适用性待核对" and item["severity"] == "warning"), None)
            if existing:
                existing.update(section_id=target["section_id"], title=title, reason=reason, action=action)
                iid = existing["issue_id"]
            else:
                iid = marker(target, [rid], title, reason, action, "warning")
            assembly.append({**candidate, "response_section_id": target["section_id"], "issue_id": iid,
                             "display_labels": labels, "display_label_provenance": label_origins,
                             "qualification_result": "not_determined"})
            record_decision("N3", "proof_response_assembly", rid, "associated", "source_bound_proof_package",
                            group_id=candidate.get("group_id"), attachment_ids=placed, destination_section_id=target["section_id"],
                            actual_owner_section_ids=sorted({adopted[aid]["section_id"] for aid in placed}),
                            issue_id=iid, source_refs=list(dict.fromkeys(ref for aid in placed for ref in adopted[aid]["source_refs"])),
                            qualification_result="not_determined")

    lookup_reclassifications = []
    assembled_by_requirement = {}
    for row in assembly:
        assembled_by_requirement.setdefault(row["requirement_id"], []).extend(row["attachment_ids"])
    for item in issues:
        refs = item["requirement_refs"]
        if (item["title"] != "所需证明附件未能唯一匹配" or not refs
                or not all(assembled_by_requirement.get(ref) for ref in refs)):
            continue
        ids = list(dict.fromkeys(aid for ref in refs for aid in assembled_by_requirement[ref]))
        if any(aid not in adopted for aid in ids):
            continue
        labels, label_origins = _proof_display_labels(ids, adopted)
        previous = {key: item[key] for key in ("title", "reason", "action", "severity")}
        item.update(title="已附证明的适用条件仍待核对", severity="warning",
            reason=_proof_label_prefix(labels) + "后续资料匹配已按来源装配证明页；此前通用检索未能唯一匹配不再代表当前没有附件。资格、有效期及本次适用性仍未确定。",
            action="对照正文实际证明包核对招标条件、原件、有效期及人员安排；有缺项时线下补齐，不能仅因已附证明而认定满足。")
        lookup_reclassifications.append({"issue_id": item["issue_id"], "requirement_refs": list(refs),
            "previous": previous, "current": {key: item[key] for key in previous}, "attachment_ids": ids,
            "display_labels": labels, "display_label_provenance": label_origins,
            "qualification_result": "not_determined"})

    appendix_placements = []
    performance = subgroups.get("业绩")
    if performance and performance["attachment_refs"]:
        # A source caption explicitly orders the table before its evidence.
        # Preserve the parent heading and all original requirement identities;
        # move only the complete ordered proof references to that table's tail.
        candidates = []
        for section in main:
            chapter = format_sections.get(section["section_id"], {})
            title = chapter.get("title", "")
            ids = chapter.get("content_block_ids", [])
            if (re.fullmatch(r"(?:响应人|投标人)业绩统计表[（(]后附业绩材料[）)]", _plain(title))
                    and ids and blocks.get(ids[0], {}).get("text") == title
                    and section["title"] == title and not section["writing_tasks"]
                    and any(item["kind"] == "table_ref" for item in section["fixed_content"])):
                candidates.append(section)
        placement = {"from_section_id": performance["section_id"],
                     "source_instruction": "table_before_appended_performance_proofs",
                     "status": "not_relocated", "candidate_section_ids": [s["section_id"] for s in candidates]}
        if len(candidates) == 1:
            target = candidates[0]
            ordered = list(performance["attachment_refs"])
            if any(adopted[aid]["section_id"] != performance["section_id"] for aid in ordered):
                raise ValueError("PERFORMANCE_APPENDIX_OWNER_CONFLICT")
            if target["attachment_refs"]:
                if not preserve_grounded:
                    raise ValueError("PERFORMANCE_APPENDIX_OWNER_CONFLICT")
                issue_id = marker(performance, performance["requirement_refs"], "业绩表与证明排列待核",
                    "业绩表已有关联附件，两个来源明确的证明包分别保留在原章节。",
                    "按原件表后附证明的要求核对两个证明包及对应表行，再调整附件顺序。", "warning")
                placement.update(status="original_placement_pending_review", to_section_id=target["section_id"],
                    attachment_ids=ordered, issue_id=issue_id, error_code="PERFORMANCE_APPENDIX_OWNER_CONFLICT",
                    qualification_result="not_determined")
            else:
                for aid in ordered:
                    adopted[aid]["section_id"] = target["section_id"]
                    add_refs(target, adopted[aid]["requirement_refs"])
                target["attachment_refs"] = ordered
                performance["attachment_refs"] = []
                for row in assembly:
                    if row["response_section_id"] == performance["section_id"]:
                        row["original_response_section_id"] = performance["section_id"]
                        row["response_section_id"] = target["section_id"]
                placement.update(status="relocated_after_prescribed_table", to_section_id=target["section_id"],
                    attachment_ids=ordered, source_block_id=format_sections[target["section_id"]]["content_block_ids"][0],
                    qualification_result="not_determined")
        appendix_placements.append(placement)

    for section in review:
        if (section["render_body"] and not any((section["fixed_content"], section["fact_refs"],
                section["table_refs"], section["attachment_refs"], section["writing_tasks"])) and
                not any(i["section_id"] == section["section_id"] for i in issues)):
            section["fixed_content"] = [{"kind": "paragraph", "text": known[rid]["text"],
                                         "source_refs": known[rid]["source_refs"]} for rid in section["requirement_refs"]]

    # Keep original fixed table titles and order inside their native parent.
    arranged = []
    family_children = [s for s in main if family and s is not family and
                       s["level"] > 1 and formats and
                       any(word in s["title"] for word in ("业绩统计表", "单位负责人为同一人"))]
    for section in main:
        if section in family_children:
            continue
        arranged.append(section)
        if section is family:
            for topic, subgroup in subgroups.items():
                if not subgroup["attachment_refs"] and not any(i["section_id"] == subgroup["section_id"] for i in issues):
                    marker(subgroup, subgroup["requirement_refs"], subgroup["title"].rstrip("：:") + "待补",
                           "材料栏目已读取，尚无完整可采用资料。", "补充本栏目实际资料并核对适用条件。")
                arranged.append(subgroup)
                for child in family_children:
                    if (topic == "业绩" and "业绩统计表" in child["title"]) or (topic == "其他" and "单位负责人为同一人" in child["title"]):
                        child["level"] = 3;arranged.append(child)
            arranged.extend(s for s in family_children if s not in arranged)
    if declarations:
        position = arranged.index(other) + 1
        while position < len(arranged) and arranged[position]["level"] > other["level"]:
            position += 1
        arranged[position:position] = declarations
    for parent_id, nested in children.items():
        parent = section_by_id[parent_id]
        position = arranged.index(parent) + 1
        while position < len(arranged) and arranged[position]["level"] > parent["level"]:
            position += 1
        arranged[position:position] = nested
    arranged.extend(summary_groups.values())
    for key, group_sections in (("技术补充响应与待核事项", trailing_tech), ("补充响应与待核事项", trailing_general)):
        if group_sections:
            position = arranged.index(summary_groups[key]) + 1
            arranged[position:position] = group_sections
    grouped_review = []
    if preserve_grounded:
        issue_sections = {item["section_id"] for item in issues}
        saved_review, groups = [], {}
        for section in review:
            if (section["render_body"] or section["section_id"] in issue_sections or
                    section["section_id"] in preserved_review_sections or any(
                    known[rid]["response_mode"] != "procedure" for rid in section["requirement_refs"])):
                saved_review.append(section)
                continue
            category = tuple(sorted({known[rid]["category"] for rid in section["requirement_refs"]}))
            owner = groups.get(category)
            if owner is None:
                owner = {**section, "title": "招标程序及商务约束待核对"}
                groups[category] = owner
                saved_review.append(owner)
            else:
                owner["requirement_refs"] = list(dict.fromkeys([*owner["requirement_refs"], *section["requirement_refs"]]))
                owner["source_refs"] = list(dict.fromkeys([*owner["source_refs"], *section["source_refs"]]))
                owner["nonwriting_requirement_refs"] = list(dict.fromkeys([
                    *owner["nonwriting_requirement_refs"], *section["nonwriting_requirement_refs"]]))
                grouped_review.append({"from_section_id": section["section_id"], "to_section_id": owner["section_id"],
                                       "requirement_refs": section["requirement_refs"]})
        review = saved_review
    guarantee_groups = {}
    for section in arranged:
        title = format_key(section["title"])
        number = chapter_number(section["title"])
        if section["level"] == 1 and number and "保证金" in title and _GUARANTEE_OPTION.search(title):
            guarantee_groups.setdefault(number, []).append(section)
    for number, options in guarantee_groups.items():
        methods = {_GUARANTEE_OPTION.search(option["title"])[0] for option in options}
        if len(methods) < 2:
            continue
        parent = create(["guarantee-options", number], f"{number}、投标保证金（适用方式待经办确认）",
                        [rid for option in options for rid in option["requirement_refs"]])
        position = arranged.index(options[0])
        branches = []
        for option in options:
            index = arranged.index(option)
            end = next((i for i in range(index + 1, len(arranged)) if arranged[i]["level"] == 1), len(arranged))
            branches.extend(arranged[index:end])
        overlapping = {branch["section_id"] for branch in branches}
        arranged[:] = [section for section in arranged if section["section_id"] not in overlapping]
        for branch in branches:
            branch.update(level=min(3, branch["level"] + 1), start_on_new_page=False)
        arranged[position:position] = [parent, *branches]
        marker(parent, parent["requirement_refs"], "投标保证金适用方式待确认",
               "招标指定格式提供多种保证金方式。", "按实际办理方式保留对应表式并核对凭证、签署和递交条件。")
    arranged, grouped_commitments = _consolidate_commitments(arranged, details, blocks, issues)
    sections[:] = [*arranged, *review]
    return {"rule": "explicit_response_review_organization_v1", "role_changes": changes,
            "native_heading_relocations": relocations, "response_pending_links": pending_links,
            "native_preamble_relocations": preamble_relocations,
            **({"native_preamble_pending": preamble_pending} if preamble_pending else {}),
            "proof_assembly": assembly, "section_order": [s["section_id"] for s in sections],
            "format_echo_section_ids": sorted(format_echoes), "proof_relocations": proof_moves,
            "outline_moves": outline_moves,
            "grouped_commitment_sections": grouped_commitments,
            "declaration_section_ids": [s["section_id"] for s in declarations],
            "appendix_placements": appendix_placements,
            "lookup_issue_reclassifications": lookup_reclassifications,
            "grouped_review_sections": grouped_review,
            "source_sections_preserved": all(key in {s["section_id"] for s in sections} |
                {row["from_section_id"] for row in grouped_review} for key in before),
            "satisfaction_status": "not_determined"}
