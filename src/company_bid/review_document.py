"""Readable task list with one complete source appendix and a private index."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, OrderedDict, defaultdict

from docx.enum.section import WD_SECTION_START
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

from .decision_trace import decisions_active, record_decision
from .signing_review import signing_exemption_clauses
from .storage import digest


_WRAPPERS = {
    "响应要求（招标原文）：", "响应表格要求（招标原文）：", "响应编写规则（招标原文，待核对）：",
    "关键条款全局约束（招标原文）：", "合同来源范围提示（招标原文）：", "合同条款原文（履约办理及来源待核对）：",
    "合同待约定原文（已读文本未给值）：", "合同来源范围及父条件（原文）：",
    "合同条款原文（履约及适用性待核对）：", "响应组成要求（招标原文）：", "关键条款全局规则（招标原文）：",
}

_ACTION_DISPLAY_REPLACEMENTS = (
    ("historical_proof_manual_review_wording_v1",
     "本次agent视觉查看不是用户核验；父文档页范围仍为未核实的登记关系。",
     "历史证明的本次适用性仍待核对；与人工标书的页码对应关系尚未核实。"),
)


def _display_action(action):
    """Translate only registered process wording; keep the source in the index."""
    changes=[]
    for rule,original,display in _ACTION_DISPLAY_REPLACEMENTS:
        count=action.count(original)
        if count:
            action=action.replace(original,display)
            changes.append({"field":"action","rule":rule,"original_text":original,
                            "display_text":display,"occurrences":count})
    return action,changes


_REASON_DISPLAY_REPLACEMENTS = (
    ("dictionary_stage_unsearched_wording_v1",
     "当前表达尚未完成可支持的材料检索，不能据此认定公司没有材料。",
     "词典阶段：当前表达未形成可用检索结果；后续目录补查见逐要求记录，不能据此认定公司没有材料。"),
)


def _display_reason(reason):
    """Relabel only the exact generated preamble; never edit source quotes."""
    changes = []
    for rule, original, display in _REASON_DISPLAY_REPLACEMENTS:
        if reason.startswith(original):
            reason = display + reason[len(original):]
            changes.append({"field": "reason", "rule": rule, "original_text": original,
                            "display_text": display, "occurrences": 1})
    return reason, changes


_NUMERIC_CONFLICT = "MATERIAL_OCR_NUMERIC_REFERENCE_MISMATCH"
_LINKED_OCR_SUCCESS = "所关联 OCR 状态保持执行成功（不代表字段准确）。"
_MATERIAL_HEADER_PREFIXES = ("词典阶段：", "已定位参保登记页，实际缴费依据待补", "按本项所附证书核对")


def _material_header_suffix(line):
    if line.startswith("【"):
        following = line.partition("】")[2]
        return next((prefix for prefix in _MATERIAL_HEADER_PREFIXES if following.startswith(prefix)), "")
    return ""


def _planning_review_unit(ctx):
    n3 = next((node for node in ctx._state["nodes"] if node["key"] == "N3"), None)
    if n3 is None or n3["status"] != "succeeded":
        return n3, None, None
    assembly = n3["units"].get("plan-assemble")
    if assembly is None or assembly["status"] != "succeeded":
        return n3, None, None
    report = ctx.executor._checkpoint_data(assembly).get("report")
    return n3, assembly, report


def material_review_report(ctx):
    """Read the completed N3 unit used by this run, even after an N6-only fork."""
    return _material_review_report(*_planning_review_unit(ctx))


def _material_review_report(n3, assembly, report):
    if not report:
        return None
    run_id = assembly["output_ref"]["path"].split("/")[1]
    failed = {}
    for unit_id, unit in n3["units"].items():
        if not unit_id.startswith("material-ocr-validation-") or unit["status"] != "failed":
            continue
        attempt = unit["attempts"][-1]
        if attempt["status"] == "failed" and attempt.get("error_code") == _NUMERIC_CONFLICT:
            failed[unit_id] = {"run_id": run_id, "unit_id": unit_id, "attempt_id": attempt["attempt_id"],
                               "status": "failed", "error_code": attempt["error_code"]}
    return {"changes": report.get("material_recall_issue_changes", []),
            "proof_groups": report.get("material_matching", {}).get("proof_groups", []),
            "validation_failures": failed}


_CATALOG_CONTEXT_WITHOUT_PROOF = {
    "skip_explicit_instruction_guard", "outside_material_recall_scope", "no_candidate_in_frozen_catalog",
}


def _catalog_context_without_proof(context):
    row = context["semantic_recall"]
    return (row["status"] in _CATALOG_CONTEXT_WITHOUT_PROOF
            and row.get("catalog_stage_status", row["status"]) in _CATALOG_CONTEXT_WITHOUT_PROOF
            and not any(row.get(key) for key in ("candidates", "condition_findings", "deterministic_group_ids",
                                                "catalog_stage_dictionary_candidate_group_ids"))
            and not context.get("current_content_matching", {}).get("candidate_group_ids")
            and not context.get("reviewed_page_candidates") and not context.get("proof_assembly_group_id")
            and not any(context["ocr_numeric_review"][key] for key in ("selected_unit_count", "pending_unit_count", "finding_count"))
            and not context["ocr_failure_review"]["failed_unit_count"]
            and not context["ocr_reading_scope"]["selected_unit_count"])


def _material_page_slot_annotations(report):
    """Authenticate catalog-only notes by replaying the frozen N3 producer."""
    from copy import deepcopy

    from .material_recall import annotate_material_issues
    from .rendering import _PRESCRIBED_BLANK_SLOT_REASON

    matching = report.get("material_matching")
    changes = report.get("material_recall_issue_changes", ())
    organization = report.get("response_organization") or {}
    if (not isinstance(matching, dict) or not isinstance(matching.get("proof_groups"), list)
            or not isinstance(changes, list) or not isinstance(organization, dict)):
        return {}
    changes = [item for item in changes if isinstance(item, dict) and isinstance(item.get("issue_id"), str)]
    counts = Counter(item["issue_id"] for item in changes)
    candidates = {}
    for change in changes:
        ident = change["issue_id"]
        if (counts[ident] != 1 or
                change.get("rule") != "append_scoped_stage_context_preserve_missing_conditions_and_provenance"):
            continue
        before, after = change.get("before"), change.get("after")
        if (isinstance(before, dict) and isinstance(after, dict) and before.get("issue_id") == ident
                and before.get("reason") == _PRESCRIBED_BLANK_SLOT_REASON
                and isinstance(before.get("requirement_refs"), list) and before["requirement_refs"]
                and {**before, "reason": after.get("reason")} == after):
            candidates[ident] = change
    if not candidates:
        return {}
    try:
        reproduced = annotate_material_issues([deepcopy(change["before"]) for change in candidates.values()], matching,
            proof_assembly=organization.get("proof_assembly", ()))
    except (KeyError, TypeError, ValueError):
        # An older or partial report may be readable without replaying as an annotation receipt.
        return {}
    return {change["issue_id"]: change["after"] for change in reproduced
            if change == candidates[change["issue_id"]]
            and all(_catalog_context_without_proof(context) for context in change["requirement_contexts"])}


def field_review_identity(ctx):
    """The immutable N5 artifact consumed by this render and its scope chain.

    A child run keeps the parent's checkpoint reference, so the path names the
    run that produced the package and the reference hash is the checkpoint file
    hash a field review receipt must name.  A receipt may name either that
    producer or a run between it and this run when that run inherits the very
    same artifact: the artifact identity is what makes the scope authentic, and
    every run in the chain is recorded so the consumer can say whose scope was
    used.
    """
    n5 = next((node for node in ctx._state["nodes"] if node["key"] == "N5"), None)
    if n5 is None or n5.get("status") != "succeeded":
        return None
    reference = n5.get("output_ref") or {}
    parts = str(reference.get("path", "")).split("/")
    if len(parts) < 2 or parts[0] != "runs" or not re.fullmatch(r"[0-9a-f]{32}", parts[1]):
        return None
    identity = {"parent_run": parts[1], "n5_sha256": reference.get("sha256")}
    chain = _inherited_n5_scopes(ctx, reference)
    if chain:
        identity["scope_runs"] = chain
    return identity


def _inherited_n5_scopes(ctx, reference):
    """Run ids above the producer that hold the same unmodified N5 artifact."""
    store = getattr(getattr(ctx, "executor", None), "store", None)
    run_id = ctx._state.get("parent_run_id")
    seen, chain = set(), []
    while store is not None and run_id and run_id not in seen:
        seen.add(run_id)
        try:
            ancestor = store.read_state(run_id)
        except Exception:  # the chain stops when an ancestor's state is unavailable
            break
        parent_n5 = next((node for node in ancestor.get("nodes", ()) if node.get("key") == "N5"), None)
        ancestor_ref = (parent_n5 or {}).get("output_ref") or {}
        if (ancestor_ref.get("artifact_id") != reference.get("artifact_id")
                or ancestor_ref.get("sha256") != reference.get("sha256")):
            break
        chain.append(run_id)
        run_id = ancestor.get("parent_run_id")
    return chain


def layered_review_inputs(ctx):
    planning_unit = _planning_review_unit(ctx)
    report = planning_unit[2] or {}
    audit = report.get("high_risk_audit") or {}
    inputs = {"material_review_report": _material_review_report(*planning_unit),
            "material_page_slot_annotations": _material_page_slot_annotations(report),
            "field_review_identity": field_review_identity(ctx),
            "high_risk_findings": audit.get("findings", ()), "audit_scope_status": audit.get("scope_status", "not_run"),
            "format_findings": report.get("format_review_findings", ())}
    if "platform_form_handoff" in report:
        inputs["platform_form_handoff"] = report["platform_form_handoff"]
    return inputs


def _numeric_conflict_evidence(unit, failed, sources):
    from .material_source_review import MaterialSourceReviewFailure, validate_material_source_review

    disposition = unit["disposition"]
    if (disposition["error_code"] != _NUMERIC_CONFLICT or
            disposition.get("schema_version") != "material-ocr-disposition.v1" or
            disposition["status"] != "reading_failed_pending_review" or
            disposition.get("source_review_authenticated") is not True or
            disposition["machine_text_adopted"] is not False or
            disposition["qualification_result"] != "not_determined" or
            disposition.get("source_review") != unit["source_review"] or
            digest(disposition) != unit["disposition_sha256"]):
        return None
    try:
        review = validate_material_source_review(unit["source_review"])
    except MaterialSourceReviewFailure:
        return None
    identity, ocr = disposition["identity"], review["ocr"]
    identity_hash = digest(identity)
    current = failed.get("material-ocr-validation-" + identity_hash[:24])
    source = sources.get(unit["source_id"])
    if (current is None or current["run_id"] != disposition.get("validation_run_id") or
            current["status"] != "failed" or current["error_code"] != disposition["error_code"] or
            identity_hash != disposition["identity_sha256"] or
            any(identity.get(key) != value for key, value in review["identity"].items()) or
            any(identity.get(key) != unit[key] for key in ("source_id", "source_sha256", "target", "format")) or
            identity["image_sha256"] != unit["ocr_image_sha256"] or
            source is None or source.kind != "company_material" or source.sha256 != identity["source_sha256"] or
            not set(unit["group_ids"]) <= {link["group_id"] for link in identity["group_bindings"]}):
        return None
    provenance = disposition["provenance"]
    if (review["field"]["disposition"] != "machine_error" or ocr["status"] != "succeeded" or
            ocr["run_id"] != disposition["origin_run_id"] or ocr["unit_id"] != disposition["origin_unit_id"] or
            any(ocr[key] != provenance.get(origin) for key, origin in (
                ("run_id", "origin_run_id"), ("node_key", "origin_node_key"),
                ("unit_id", "origin_unit_id"), ("response_sha256", "raw_response_sha256"))) or
            ocr["response_sha256"] != provenance.get("raw_response_snapshot", {}).get("sha256")):
        return None
    return {"source_identity": {**review["identity"], "target": unit["target"], "format": unit["format"]},
            "source_review_sha256": review["record_sha256"], "disposition_sha256": unit["disposition_sha256"],
            "historical_ocr": ocr, "current_validation": {**current, "disposition": disposition["status"],
                                                           "machine_text_adopted": False}}


def _display_source_review_status(issue, change, groups, failed, sources):
    """Relabel one generated field note only where the same proof failed current validation."""
    reason = issue["reason"]
    if (not failed or change is None or change["after"] != issue or
            change["rule"] != "append_scoped_stage_context_preserve_missing_conditions_and_provenance"):
        return reason, []
    prefix = change["before"]["reason"] + "\n"
    if not reason.startswith(prefix):
        return reason, []

    contexts = change["requirement_contexts"]
    rids = [context["requirement_id"] for context in contexts]
    if (rids != change["requirement_refs"] or len(rids) != len(set(rids)) or
            not set(rids) <= set(issue["requirement_refs"])):
        return reason, []

    from .material_recall import _ocr_failure_notes

    lines = reason[len(prefix):].splitlines(keepends=True)
    offsets = [len(prefix)]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    headers = [index for index, line in enumerate(lines) if _material_header_suffix(line)]
    changes = []
    for context in contexts:
        rid = context["requirement_id"]
        short = " ".join(context["original_requirement"].split())
        short = short[:36] + ("…" if len(short) > 36 else "")
        label = rid + ("｜" + short if short else "")
        matches = [index for index in headers if lines[index].startswith(f"【{label}】")]
        if len(matches) != 1:
            continue
        start = matches[0] + 1
        end = next((index for index in headers if index >= start), len(lines))
        for unit in context["ocr_failure_review"]["units"]:
            if unit["source_review"] is None or not unit["group_ids"] or not set(unit["group_ids"]) <= groups.keys():
                continue
            evidence = _numeric_conflict_evidence(unit, failed, sources)
            if evidence is None:
                continue
            earlier, review_line = _ocr_failure_notes({"failed_unit_count": 0, "units": [unit]}, groups)
            matching_pairs = [index for index in range(start, end - 1)
                              if lines[index].rstrip("\r\n") == earlier
                              and lines[index + 1].rstrip("\r\n") == review_line]
            if len(matching_pairs) != 1 or review_line.count(_LINKED_OCR_SUCCESS) != 1:
                continue
            left = offsets[matching_pairs[0] + 1] + review_line.index(_LINKED_OCR_SUCCESS)
            right = left + len(_LINKED_OCR_SUCCESS)
            display = ("历史 OCR 执行成功（当时返回转录）。该页当前原图字段校验失败"
                       f"（{evidence['current_validation']['error_code']}），失败转录未采用，仍待核对。")
            changes.append({"field": "reason", "rule": "material_ocr_historical_and_current_status_v1",
                            "original_text": _LINKED_OCR_SUCCESS, "display_text": display, "occurrences": 1,
                            "original_start": left, "original_end": right, "requirement_id": rid,
                            "group_ids": unit["group_ids"], **evidence})
    changes.sort(key=lambda item: item["original_start"])
    if len({item["original_start"] for item in changes}) != len(changes):
        return reason, []
    display_reason = reason
    for item in reversed(changes):
        display_reason = display_reason[:item["original_start"]] + item["display_text"] + display_reason[item["original_end"]:]
    return display_reason, changes


def _display_material_requirement_labels(reason, issue, catalog):
    """Replace exact generated line headers with existing source appendix IDs."""
    lines = reason.splitlines(keepends=True)
    changes, quote_ids = [], []
    for rid in dict.fromkeys(issue.requirement_refs):
        requirement = catalog["requirements"][rid]
        short = " ".join(requirement.text.split())
        short = short[:36] + ("…" if len(short) > 36 else "")
        original_label = f"【{rid}｜{short}】"
        qid = catalog["requirement_quote_ids"][rid]
        display_label = f"【{qid}｜{short}】"
        counts = {}
        for number, line in enumerate(lines):
            if line.startswith(original_label) and (prefix := _material_header_suffix(line)):
                lines[number] = display_label + line[len(original_label):]
                counts[prefix] = counts.get(prefix, 0) + 1
        for prefix, count in counts.items():
            quote_ids.append(qid)
            changes.append({"field": "reason", "rule": "material_requirement_header_source_id_v1",
                            "original_text": original_label + prefix, "display_text": display_label + prefix, "occurrences": count,
                            "requirement_id": rid, "quote_id": qid,
                            "source_refs": list(requirement.source_refs)})
    return "".join(lines), changes, list(dict.fromkeys(quote_ids))


def _body_quote(text):
    first, separator, rest = text.partition("\n")
    return rest if separator and rest and first in _WRAPPERS else text


def _excerpt_heading(title, requirement_refs, catalog):
    """Mark a demonstrably truncated source prefix, without completing it."""
    short = " ".join(title.split())
    if short and not short.endswith("…") and any(
        " ".join(catalog["requirements"][rid].text.split()).startswith(short)
        and len(" ".join(catalog["requirements"][rid].text.split())) > len(short)
        for rid in requirement_refs
    ):
        return title + "…（摘要，完整要求见原文附录）"
    return title


def _note_references(note_ids):
    """Compact only consecutive known IDs, preserving order and exact members."""
    numbers = [int(note_id.removeprefix("核对说明")) for note_id in dict.fromkeys(note_ids)]
    spans = []
    for number in numbers:
        if spans and number == spans[-1][-1] + 1:
            spans[-1].append(number)
        else:
            spans.append([number])
    return "、".join(f"核对说明{span[0]:03d}" + (f"～{span[-1]:03d}" if len(span)>1 else "")
                    for span in spans)


def shared_reason_catalog(rows, catalog):
    """Deduplicate exact complete generated lines; keep each occurrence in place.

    This is a reversible display projection, not a new material conclusion.
    Candidate notes must follow an authenticated, exact requirement header.
    Similar notes, embedded quotations and unrecognized scopes stay inline.
    """
    candidates = OrderedDict()
    prepared = {}
    for row in rows:
        issue = row["original_issue"]
        headers = [change for change in row["display_transformations"]
                   if change["rule"] == "material_requirement_header_source_id_v1"]
        original_lines = issue["reason"].splitlines()
        parts = []
        active = []
        offset = 0
        for line_number, raw_line in enumerate(row["display_reason"].splitlines(keepends=True)):
            text = raw_line.rstrip("\r\n")
            ending = raw_line[len(text):]
            if _material_header_suffix(text):
                active = []
            # Different original RIDs can intentionally share one readable
            # quote ID and heading. Bind this occurrence to its original line,
            # never to the set of IDs with the same displayed heading.
            original_line = original_lines[line_number] if line_number < len(original_lines) else ""
            matches = [change["requirement_id"] for change in headers
                       if original_line.startswith(change["original_text"])
                       and text.startswith(change["display_text"])]
            if matches:
                active = list(dict.fromkeys(matches)) if len(set(matches)) == 1 else []
            scope = None
            refs = list(active)
            if text.startswith("本条候选证明") and active:
                scope = "requirement_candidates"
            elif (active and text.startswith("候选证明“") and
                  text.endswith("；读取失败状态保留，需核对原图或补齐可读证明。") and
                  re.search(r"（MATERIAL_OCR_[A-Z0-9_]+）",text)):
                scope = "requirement_candidates"
            elif text.startswith("原件读取："):
                scope = "selected_material_reading_summary"
                refs = list(issue["requirement_refs"])
                active = []
            elif text.startswith("目录补查仅使用名称"):
                scope = "catalog_scope_limit"
                refs = list(issue["requirement_refs"])
                active = []
            source_refs = list(dict.fromkeys(
                source for rid in refs for source in catalog["requirements"][rid].source_refs))
            part = {"kind": "inline", "text": text, "line_ending": ending,
                    "start": offset, "end": offset + len(text)}
            if scope:
                part.update(scope=scope, requirement_refs=refs, source_refs=source_refs)
                candidates.setdefault((scope, text), []).append(
                    {"issue_id": row["issue_id"], "start": offset, "end": offset + len(text),
                     "requirement_refs": refs, "source_refs": source_refs})
            parts.append(part)
            offset += len(raw_line)
        assert offset == len(row["display_reason"])
        prepared[row["issue_id"]] = parts
    notes = []
    ids = {}
    for (scope, text), occurrences in candidates.items():
        if len({item["issue_id"] for item in occurrences}) < 2:
            continue
        note_id = f"核对说明{len(notes)+1:03d}"
        ids[(scope, text)] = note_id
        notes.append({"display_id": note_id, "scope": scope, "text": text,
                      "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                      "occurrences": occurrences})
    for row in rows:
        parts = prepared[row["issue_id"]]
        for part in parts:
            key = (part.get("scope"), part["text"])
            if key in ids:
                part["kind"] = "shared_note"
                part["note_id"] = ids[key]
        # Preserve exact text and offsets independently of the shortened prose.
        assert "".join(p["text"] + p["line_ending"] for p in parts) == row["display_reason"]
        display = []
        for part in parts:
            if part["kind"] == "shared_note":
                same_scope = (display and display[-1]["kind"] == "shared_notes"
                              and display[-1]["scope"] == part["scope"]
                              and display[-1]["requirement_refs"] == part["requirement_refs"])
                if not same_scope:
                    display.append({"kind": "shared_notes", "scope": part["scope"],
                                    "requirement_refs": part["requirement_refs"], "note_ids": [], "parts": []})
                display[-1]["note_ids"].append(part["note_id"])
                display[-1]["parts"].append(part)
            else:
                display.append({"kind": "inline", "text": part["text"], "parts": [part]})
        for segment in display:
            if segment["kind"] != "shared_notes":
                continue
            label = {"requirement_candidates": "本条证明读取仍待核对",
                     "selected_material_reading_summary": "整体读取范围与局限",
                     "catalog_scope_limit": "目录补查适用范围"}[segment["scope"]]
            segment["text"] = label + "：见" + _note_references(segment["note_ids"]) + "。"
        row["reason_segments"] = parts
        row["rendered_reason_segments"] = display
        row["rendered_reason"] = "\n".join(segment["text"] for segment in display)
        row["shared_note_ids"] = list(dict.fromkeys(p["note_id"] for p in parts if p["kind"] == "shared_note"))
    return notes


def _cell_position(row, column):
    return (f"第{row + 1}行" if row is not None else "") + (f"第{column + 1}列" if column is not None else "")


def _locator_position(locator, *, page=None, row=None, column=None):
    """Format native positions without inventing physical pages for DOCX."""
    table = re.search(r"/?table\[(\d+)\]", locator)
    blocks = re.findall(r"(?:^|/)block\[(\d+)\]", locator)
    paragraph = re.search(r"(?:^|/)(?:paragraph|p)\[(\d+)\]", locator)
    native_cell = re.search(r"/row\[(\d+)\](?:/cell\[(\d+)\])?", locator)
    if native_cell:
        if row is None:
            row = int(native_cell[1])
        if column is None and native_cell[2] is not None:
            column = int(native_cell[2])
    if page is not None:
        label = f"第{page}页"
    else:
        part = re.search(r"word/(header|footer)(\d+)\.xml", locator)
        label = (("页眉" if part[1] == "header" else "页脚") + part[2]) if part else ""
    if table:
        label += (" " if label else "") + f"表{int(table[1]) + 1}"
    elif blocks:
        name = "正文块" if "/body/" in locator and page is None else "块"
        label += (" " if label else "") + name + "/".join(str(int(block) + 1) for block in blocks)
    if row is not None or column is not None:
        label += (" " if label else "") + _cell_position(row, column)
    if paragraph and page is None:
        label += (" " if label else "") + f"第{int(paragraph[1]) + 1}段"
    return label


def _source_title(source):
    fallback = {"tender": "招标文件", "company_material": "公司材料", "reference_bid": "人工参考"}.get(source.kind, "原件")
    title = source.title or fallback
    return fallback if re.search(r"[a-f0-9]{20,}|\.local[/\\]|[A-Za-z]:[/\\]", title, re.IGNORECASE) else title


def _location(source):
    """Only reader-facing page/paragraph/table positions, never artifact paths."""
    locator=source.locator
    title=_source_title(source)
    pages=list(dict.fromkeys(int(x) for x in re.findall(r"pdf/page\[(\d+)\]",locator)))
    if pages:
        position="第"+"至".join(str(x) for x in pages)+"页"
        table=re.match(r"pdf/page\[\d+\]/table\[(\d+)\]",locator)
        if table:position+=f"，表{int(table[1])+1}"
        else:
            line=re.match(r"pdf/page\[\d+\]/line\[(\d+)\]",locator)
            if line:position+=f"，原文行{int(line[1])+1}"
        cells=re.search(r"(?:^|;)\s*cells=(.*?)(?:;|$)",locator)
        if cells:
            rows=list(dict.fromkeys(int(x)+1 for x in re.findall(r"(?:^|[:,])r(\d+)c",cells[1])))
            if rows:position+="，第"+"、".join(map(str,rows))+"行"
        return title+" "+position
    position = _locator_position(locator)
    return f"{title} {position}" if position else title


def task_list_catalog(package, *, include_source_contexts=False):
    sources={s.source_id:s for s in package.sources}
    requirements={r.requirement_id:r for r in package.requirements}
    quotes=OrderedDict()
    def add(text,refs):
        if text.strip():
            row=quotes.setdefault(text,{"source_refs":[]})
            row["source_refs"]=list(dict.fromkeys([*row["source_refs"],*refs]))
    def req_sources(refs):
        return list(dict.fromkeys(s for rid in refs for s in requirements[rid].source_refs))
    for r in package.requirements:
        add(r.text,r.source_refs)
        if include_source_contexts:
            for context in r.source_contexts:
                add(context.text, context.source_refs)
    for issue in package.issues:
        quote = issue.source_requirement
        exact = [rid for rid in issue.requirement_refs if requirements[rid].text == quote]
        if not exact:
            members = [rid for rid in issue.requirement_refs if requirements[rid].text in quote]
            if "；".join(dict.fromkeys(requirements[rid].text for rid in members)) == quote:
                exact = members
        add(quote, req_sources(exact or issue.requirement_refs))
    for action in package.review_actions:
        add(action.source_requirement,action.source_refs)
        for context in action.source_scope_contexts:add(context.text,[context.source_ref])
    for section in package.sections:
        if section.document_role != "review" or not section.render_body:continue
        for block in section.blocks:
            if block.kind == "paragraph":add(_body_quote(block.text),block.source_refs or req_sources(block.requirement_refs))
            elif block.kind == "list":
                for text in block.items:add(text,block.source_refs or req_sources(block.requirement_refs))
    # Containment is useful only within the same precise source scope. A short
    # repeated sentence in a different clause must keep its own original entry.
    parents=[];owner={}
    def scopes(text):
        return {ref for ref in quotes[text]["source_refs"] if len(re.findall(
            r"(?:^|;\s*)quote_sha256=[0-9a-f]{64}(?=;|$)",sources[ref].locator)) == 1}
    for text in sorted(quotes,key=lambda t:-len(t)):
        parent=next((p for p in parents if p.count(text)==1 and p.find(text)==p.rfind(text) and scopes(text)&scopes(p)),None)
        if parent is None:parents.append(text);parent=text
        owner[text]=parent
    order={text:i for i,text in enumerate(quotes)}
    parents.sort(key=lambda p:min(order[text] for text in quotes if owner[text]==p))
    ids={text:f"原文{i:03d}" for i,text in enumerate(parents,1)}
    entries=[]
    for parent in parents:
        children=[text for text in quotes if owner[text]==parent]
        refs=list(dict.fromkeys(ref for text in children for ref in quotes[text]["source_refs"]))
        entries.append({"display_id":ids[parent],"text":parent,"source_refs":refs,
            "locations":list(dict.fromkeys(_location(sources[ref]) for ref in refs)),
            "contained_quotes":[{"text":text,"start":parent.index(text),"end":parent.index(text)+len(text),"source_refs":quotes[text]["source_refs"]} for text in children]})
    return {"entries":entries,"quote_ids":{text:ids[owner[text]] for text in quotes},"requirements":requirements,
            "sources":sources,"requirement_quote_ids":{r.requirement_id:ids[owner[r.text]] for r in package.requirements}}


def mark_summary_target(paragraph, bookmarks, kind, key, *, run=None):
    number = bookmarks.get((kind, key))
    if number is None:
        return
    start = OxmlElement("w:bookmarkStart")
    start.set(qn("w:id"), str(number))
    start.set(qn("w:name"), f"bid_review_{number}")
    end = OxmlElement("w:bookmarkEnd")
    end.set(qn("w:id"), str(number))
    if run is None:
        paragraph._p.insert_element_before(start, "w:r")
        paragraph._p.append(end)
    else:
        run._r.addprevious(start)
        run._r.addnext(end)


def _summary_link(paragraph, label, number, style, *, size=None):
    from .rendering import _font
    link = OxmlElement("w:hyperlink")
    link.set(qn("w:anchor"), f"bid_review_{number}")
    # WPS also uses the explicit history flag when importing a local bookmark.
    link.set(qn("w:history"), "1")
    run = _font(paragraph.add_run(label), name=style.font_family, size=style.body_pt if size is None else size)
    run.underline = True
    link.append(run._r)
    paragraph._p.append(link)


def _summary_link_ranges(targets):
    """Group consecutive displayed numbers that refer to the same kind of entry."""
    groups = []
    previous = None
    for kind, key, label in targets:
        match = re.fullmatch(r"(.*?)([0-9]+)", label)
        identity = (kind, match[1], len(match[2])) if match else None
        ordinal = int(match[2]) if match else None
        if identity and previous == (identity, ordinal - 1):
            groups[-1].append((kind, key, label))
        else:
            groups.append([(kind, key, label)])
        previous = (identity, ordinal)
    return groups


def write_operator_summary(document, package, summary, *, link_quotes):
    """Keep the original detailed list on its own page; bookmarks survive repagination."""
    from .rendering import _font, _plain
    from .project_identity import clean_project_name
    bookmarks = {}
    if not summary["items"]:
        return bookmarks
    style = package.style
    document.add_paragraph("经办摘要", "Heading 1")
    _plain(document, clean_project_name(package.project.name) or package.project.name, style, keep_next=True)
    if package.synthetic:
        _plain(document, "合成测试样本，仅用于系统验证。", style, keep_next=True)
    _plain(document, summary["details_note"], style)
    action_labels = {a.action_id: f"办理{n:03d}" for n, a in enumerate(package.review_actions, 1)}
    for item in summary["items"]:
        document.add_paragraph(item["title"], "Heading 2")
        if item.get("contact"):
            _plain(document, "可联系　" + item["contact"], style, keep_next=True)
        for label, values in (("已有依据", item["available"]), ("需要办理", item["next_steps"]),
                              ("办理位置", item["destinations"])):
            if values:
                p = _plain(document, label + "　", style, keep_next=True)
                p.runs[0].bold = True
                separator = "、" if label == "办理位置" else ""
                _font(p.add_run(separator.join(values)), name=style.font_family, size=style.body_pt)
        p = _plain(document, "查阅　", style)
        targets = [("issue", key, key) for key in item["issue_ids"]]
        targets.extend(("action", key, action_labels[key]) for key in item["action_ids"])
        if link_quotes:
            targets.extend(("quote", key, key) for key in item["primary_quote_ids"])
        for pos, group in enumerate(_summary_link_ranges(targets)):
            if pos:
                p.add_run("、")
            for offset, (kind, key, label) in enumerate(group):
                if len(group) > 3 and 0 < offset < len(group) - 1:
                    continue
                if offset:
                    p.add_run(" 至 " if len(group) > 3 else "、")
                number = bookmarks.setdefault((kind, key), len(bookmarks) + 1)
                _summary_link(p, label, number, style)
    document.add_page_break()
    return bookmarks


def _business_action_source_location(source, action):
    if action.quotation_topic == "quantity_conflict" and (page := re.match(r"pdf/page\[(\d+)\]", source.locator)):
        # A mixed page quote can start above the measured item. The exact
        # item position follows the physical page in the destination cell.
        return f"{_source_title(source)} 物理第{page[1]}页"
    return _location(source)


def write_business_actions(document, package, actions):
    """Write every source-bound action as a usable row in the primary checklist."""
    if not actions:
        return
    from .rendering import _format_table

    style = package.style
    sources = {source.source_id: source for source in package.sources}
    task_issue_ids = {}
    for issue in package.issues:
        for number in re.findall(r"\bB-[0-9]+\b", issue.action):
            task_issue_ids.setdefault(number, []).append(issue.issue_id)
    document.add_paragraph("商务填报与递交事项", "Heading 1")
    table = document.add_table(rows=1, cols=4)
    for cell, label in zip(table.rows[0].cells, ("编号", "责任人与办理动作", "填写或递交位置", "招标依据与适用条件")):
        cell.text = label
    for action in actions:
        number, task, location, source = table.add_row().cells
        number.text = action.action_id
        task.text = "\n".join([action.contact, action.instruction, *("□ " + field for field in action.fields)])
        location.text = "\n".join(action.destinations)
        # Sharing the source requirement does not make a blank grid cell an
        # operator handoff. Print only markers with an explicit return reference.
        if linked := task_issue_ids.get(action.action_id):
            location.add_paragraph("对应待办 " + "、".join(compact_issue_ids(linked)))
        source.text = "\n".join([*dict.fromkeys(_business_action_source_location(sources[ref], action) for ref in action.source_refs),
                                 action.source_requirement])
        for quote, refs in action.source_contexts:
            source.add_paragraph("上级条件  " + "、".join(_location(sources[ref]) for ref in refs))
            source.add_paragraph(quote)
    _format_table(document, table, [1.0, 3.1, 1.8, 3.4], style)
    for row in table.rows[1:]:
        if max(len(cell.text) for cell in row.cells) <= 420 and not row._tr.xpath("./w:trPr/w:cantSplit"):
            row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
    caption = OxmlElement("w:tblCaption")
    caption.set(qn("w:val"), "business_actions_v1")
    table._tbl.tblPr.append(caption)


def render_task_list(package, *, material_review_report=None, glyph_maps=None, business_actions=()):
    from .rendering import _base_document, _font, _indent, _page_furniture, _render_table, _render_section_content, RenderingError
    from .project_identity import clean_project_name
    from .review_source_context import material_stage_display
    from .source_format_rendering import recover_review_source_tables, render_review_source_table
    doc=_base_document(package,"待补与办理清单")
    _page_furniture(doc.sections[0],package.style,numbered=True,start=1)
    catalog=task_list_catalog(package)
    sources=catalog["sources"];sections={s.section_id:s for s in package.sections}
    index={"mode":"task_list","schema_version":"review-document-index-v1","issues":[],"actions":[],"review_sections":[],
        "source_quotes":catalog["entries"],"requirement_quote_ids":catalog["requirement_quote_ids"],
        "source_index":[source.model_dump(mode="json") for source in package.sources]}
    report = material_review_report or {}
    review_changes = report.get("changes", [])
    material_changes = {change["issue_id"]: change for change in review_changes}
    material_groups = {group["group_id"]: group for group in report.get("proof_groups", [])}
    failed_validations = report.get("validation_failures", {})
    quote_compositions = {}
    for issue in package.issues:
        requirements = [catalog["requirements"][rid] for rid in issue.requirement_refs]
        components = tuple((requirement.text, tuple(requirement.source_refs)) for requirement in requirements)
        if "\t" in issue.source_requirement and len(components) > 1 and "；".join(text for text, _ in components) == issue.source_requirement:
            quote_compositions.setdefault(issue.source_requirement, set()).add(components)
        refs=list(dict.fromkeys(ref for rid in issue.requirement_refs for ref in catalog["requirements"][rid].source_refs))
        locs=list(dict.fromkeys(_location(sources[ref]) for ref in refs))
        qid=catalog["quote_ids"][issue.source_requirement]
        status="待核对" if issue.severity=="warning" else "待补"
        original_issue = issue.model_dump(mode="json")
        display_action,display_changes=_display_action(issue.action)
        display_reason,source_changes=_display_source_review_status(
            original_issue, material_changes.get(issue.issue_id), material_groups, failed_validations, sources)
        display_reason,reason_changes=_display_reason(display_reason)
        display_reason,label_changes,material_qids=_display_material_requirement_labels(display_reason,issue,catalog)
        display_reason,stage_changes,stage_qids=material_stage_display(display_reason,issue,catalog,review_changes)
        index["issues"].append({"display_id":issue.issue_id,"issue_id":issue.issue_id,"section_id":issue.section_id,
            "requirement_refs":issue.requirement_refs,"quote_ids":list(dict.fromkeys([qid,*material_qids,*stage_qids])),
            "source_refs":refs,"locations":locs,"severity":issue.severity,"status":status,
            "original_issue":original_issue,"display_reason":display_reason,"display_action":display_action,
            "display_transformations":display_changes+reason_changes+label_changes+stage_changes+source_changes})
    index["shared_reason_notes"]=shared_reason_catalog(index["issues"],catalog)
    issue_rows={row["issue_id"]:row for row in index["issues"]}
    index["section_heading_display"]=[]
    index["source_quote_layout"]=[]
    def paragraph(text="",*,bold=False,keep_next=False):
        p=doc.add_paragraph()
        p.alignment=WD_ALIGN_PARAGRAPH.LEFT
        pf=p.paragraph_format;pf.space_before=pf.space_after=Pt(0)
        pf.line_spacing=package.style.body_line_spacing;pf.keep_with_next=keep_next
        pf.widow_control=True;pf.keep_together=len(text)<=240
        _indent(p._p,0 if bold else package.style.body_first_line_chars,package.style.body_pt)
        _font(p.add_run(text),name=package.style.font_family,size=package.style.body_pt,bold=bold)
        return p
    def locations(refs):return list(dict.fromkeys(_location(sources[ref]) for ref in refs))
    def original(text):return catalog["quote_ids"][text]
    from .operator_summary import build_operator_summary
    index["operator_summary"] = build_operator_summary(package, catalog)
    bookmarks = write_operator_summary(doc, package, index["operator_summary"], link_quotes=True)
    doc.add_paragraph("待补与办理清单","Title")
    paragraph("项目：" + (clean_project_name(package.project.name) or package.project.name))
    paragraph("按编号核对待补资料、待确认事实和办理事项。原文集中列于后面的原文附录；已附材料不代表资格或评分已通过。")
    if index["shared_reason_notes"]:
        paragraph("重复的读取说明集中列在“核对说明”中，事项中的说明编号保留其原对应要求；请结合所在要求核对，不据此认定事实或资格。")
    if package.synthetic:paragraph("合成测试样本，仅用于系统验证。",bold=True)
    write_business_actions(doc, package, business_actions)
    doc.add_paragraph("待补事项","Heading 1")
    if not package.issues:paragraph("本次未列出待补事项；办理和来源核对仍见下文。")
    groups=OrderedDict()
    for issue in package.issues:groups.setdefault(issue.section_id,[]).append(issue)
    for sid,issues in groups.items():
        section=sections[sid]
        display_title=_excerpt_heading(section.title,section.requirement_refs,catalog)
        doc.add_paragraph(display_title,"Heading 2")
        index["section_heading_display"].append({"section_id":sid,"original_title":section.title,"display_title":display_title})
        if section.document_role=="review":paragraph("位置：配套核对内容；不作为已完成的投标响应。")
        for issue in issues:
            row=issue_rows[issue.issue_id]
            heading = paragraph(f"{issue.issue_id} {issue.title}（{row['status']}）",bold=True,keep_next=True)
            mark_summary_target(heading, bookmarks, "issue", issue.issue_id)
            for number,segment in enumerate(row["rendered_reason_segments"]):
                paragraph(("原因：" if number==0 else "")+segment["text"])
            paragraph("动作："+row["display_action"])
            paragraph(f"依据：{original(issue.source_requirement)}；"+"；".join(row["locations"]))
    doc.add_paragraph("办理与适用条件核对","Heading 1")
    paragraph("以下事项保留原文规定，尚未据此认定已办理、适用或满足。")
    for number,action in enumerate(package.review_actions,1):
        display=f"办理{number:03d}";kind="商业约束待核对" if action.kind=="commercial_constraint" else "程序事项待办理"
        status="尚未核验" if action.status=="not_checked" else "待线下办理"
        qids=list(dict.fromkeys([original(action.source_requirement),*(original(c.text) for c in action.source_scope_contexts)]))
        refs=list(dict.fromkeys([*action.source_refs,*(c.source_ref for c in action.source_scope_contexts)]));locs=locations(refs)
        section_ids=[sid for sid in sections if set(action.requirement_refs)&set(sections[sid].requirement_refs)]
        positions=list(dict.fromkeys(sections[sid].title for sid in section_ids
            if sections[sid].document_role=="response" and sections[sid].render_body)) or ["配套办理事项"]
        heading = paragraph(f"{display} {kind}（{status}）",bold=True,keep_next=True)
        mark_summary_target(heading, bookmarks, "action", action.action_id)
        paragraph("动作："+action.instruction)
        if action.source_scope_status!="not_applicable":paragraph("适用范围尚待确认，不据此判定正文、报价或资格。")
        paragraph("对应章节："+"；".join(positions))
        paragraph("依据："+"、".join(qids)+"；"+"；".join(locs))
        index["actions"].append({"display_id":display,"action_id":action.action_id,"requirement_refs":action.requirement_refs,
            "quote_ids":qids,"source_refs":refs,"locations":locs,"section_titles":positions,"section_ids":section_ids})
    review=[s for s in package.sections if s.document_role=="review" and s.render_body]
    if review:
        doc.add_paragraph("其他核对内容","Heading 1")
        paragraph("以下来源原文集中见附录，保留相关核对内容；不作为已完成的投标响应。")
        issues={i.issue_id:i for i in package.issues};seen=set()
        for sec in review:
            display_title=_excerpt_heading(sec.title,sec.requirement_refs,catalog)
            doc.add_paragraph(display_title,"Heading 2");qids=[];retained=[]
            index["section_heading_display"].append({"section_id":sec.section_id,"original_title":sec.title,"display_title":display_title})
            for block in sec.blocks:
                if block.kind=="paragraph":qids.append(original(_body_quote(block.text)))
                elif block.kind=="list":qids.extend(original(text) for text in block.items)
                elif block.kind=="issue":retained.append(block.issue_id)
                elif block.kind=="heading":paragraph(block.text,bold=True)
                elif block.kind=="table":_render_table(doc,block.table,issues,package.style)
                elif block.kind=="attachment":
                    _render_section_content(doc,package,sec.model_copy(update={"blocks":[block],"native_format":None}),seen_attachment_groups=seen)
            qids=list(dict.fromkeys(qids))
            if qids:paragraph("核对原文："+"、".join(qids))
            if retained:paragraph("相关待补："+"、".join(retained))
            index["review_sections"].append({"section_id":sec.section_id,"title":sec.title,"requirement_refs":sec.requirement_refs,"quote_ids":qids,"issue_ids":retained,
                "table_ids":[b.table.table_id for b in sec.blocks if b.kind=="table"],
                "attachment_ids":[b.attachment_id for b in sec.blocks if b.kind=="attachment"]})
    if index["shared_reason_notes"]:
        doc.add_page_break();doc.add_paragraph("核对说明","Heading 1")
        paragraph("以下完整说明按文字完全相同集中保留。每次引用的位置及对应要求不变；相同说明不表示不同要求或证明已通过核验。")
        for note in index["shared_reason_notes"]:
            paragraph(note["display_id"],bold=True,keep_next=True)
            paragraph(note["text"])
    doc.add_page_break();doc.add_paragraph("原文附录","Heading 1")
    paragraph("每段原文仅集中保留一次；事项中的原文编号可在本文件中直接搜索。")
    table_cache={}
    table_options = {} if glyph_maps is None else {"glyph_maps": glyph_maps}
    for entry in catalog["entries"]:
        heading = paragraph(entry["display_id"],bold=True,keep_next=True)
        mark_summary_target(heading, bookmarks, "quote", entry["display_id"])
        paragraph("；".join(entry["locations"]),keep_next=True)
        compositions = quote_compositions.get(entry["text"], ())
        options = {**table_options, "issue_components": next(iter(compositions))} if len(compositions) == 1 else table_options
        layout=recover_review_source_tables(entry["text"],entry["source_refs"],sources,table_cache,**options)
        if layout["status"]=="failed":
            raise RenderingError("REVIEW_SOURCE_TABLE_SOURCE_VALIDATION_FAILED")
        index["source_quote_layout"].append({"display_id":entry["display_id"],**layout})
        if layout["status"]=="unsupported":
            paragraph("表格布局待核：本段保留已读原文，尚未可靠恢复列及合并关系；金额、分值或条件对应须回原件核对。",bold=True)
        for fragment in layout["fragments"]:
            if fragment["kind"]=="table":
                render_review_source_table(doc,fragment,package.style)
            elif fragment["text"].strip():
                if fragment.get("layout_status")=="unsupported":
                    paragraph("以下片段的表格布局待核：原文完整保留，列及合并关系尚未可靠恢复，请回原件核对。",bold=True)
                paragraph(fragment["text"])
    return doc,index


_BODY_MARKER = re.compile(r"【待补\s+(M-[0-9]{3,})(?:\s*[:：][^】]*)?】")
_NATIVE_MARKER = re.compile(r"M-[0-9]{3,}")


def compact_issue_ids(ids):
    ordered = sorted(set(ids), key=lambda value: (value.rsplit("-", 1)[0], int(value.rsplit("-", 1)[-1])))
    groups = _summary_link_ranges([(value.split("-")[0], value, value) for value in ordered])
    return [group[0][2] if len(group) == 1 else group[0][2] + "～" + group[-1][2] for group in groups]


def _body_issue_ids(document, package):
    """Compare rendered markers with issue ownership before publishing either file."""
    from .rendering import RenderingError

    response_sections = {section.section_id for section in package.sections
                         if section.document_role == "response" and section.render_body}
    expected = {issue.issue_id for issue in package.issues if issue.section_id in response_sections}
    companion = getattr(document.part, "_companion_cover_issue_ids", frozenset())
    cover_owned = {issue.issue_id for issue in package.issues if issue.section_id == package.prescribed_cover_section_id}
    if companion - cover_owned:
        raise RenderingError("REVIEW_BODY_ISSUE_MARKER_MISMATCH")
    rendered, printed_brackets = set(), set()
    for paragraph in document.element.body.xpath(".//w:p"):
        printed_brackets.update(_BODY_MARKER.findall("".join(paragraph.xpath("./w:r/w:t/text()"))))
        for run in paragraph.xpath("./w:r[w:rPr/w:color[@w:val='A80000']]"):
            marker = "".join(run.xpath("./w:t/text()")).strip()
            span = re.fullmatch(r"M-(\d{3,})～M-(\d{3,})", marker)
            if span and int(span[1]) <= int(span[2]) and int(span[2]) - int(span[1]) < len(expected):
                rendered.update(f"M-{value:0{len(span[1])}d}" for value in range(int(span[1]), int(span[2]) + 1))
            elif _NATIVE_MARKER.fullmatch(marker):
                rendered.add(marker)
            else:
                rendered.update(_BODY_MARKER.findall(marker))
    if rendered | companion != expected or printed_brackets - rendered:
        raise RenderingError("REVIEW_BODY_ISSUE_MARKER_MISMATCH")
    return rendered


def _brief(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _table_slot_index(section):
    result = defaultdict(list)
    for block in section.blocks:
        if block.kind != "table":
            continue
        table = block.table
        for row_number, row in enumerate(table.rows, 1):
            row_blank = not any(re.sub(r"[\s\u3000]", "", cell.text) for cell in row)
            for column_number, (cell, label) in enumerate(zip(row, table.columns), 1):
                if cell.issue_refs:
                    if re.fullmatch(r"(?:第\s*\d+\s*列|(?:原列\s*|col|C)\d+)", label, re.I):
                        header_cells = [header[column_number - 1].text.strip() for header in
                                        table.rows[:table.repeat_header_rows] if not table.header_from_columns]
                        label = next((text for text in reversed(header_cells) if text), f"第{column_number}列")
                        if not table.repeat_header_rows and len(row) == 2 and column_number == 2:
                            field = row[0].text.strip()
                            if field and len(field) <= 24 and not row[0].issue_refs:
                                label = field
                    for issue_id in cell.issue_refs:
                        result[issue_id].append({"table_id": table.table_id, "table_title": table.title,
                            "row": row_number + int(table.header_from_columns), "column": column_number, "field": label,
                            "blank": row_blank})
    return result


def _business_wording(text):
    for original, display in (
        ("格式归属与原文结构待确认", "表格与格式核对"),
        ("原文结构待核", "表格与格式核对"),
        ("语义目录补查", "资料库复查"),
        ("目录补查", "资料库复查"),
        ("词典阶段", "资料库匹配"),
        ("冻结目录", "本次采用的资料库"),
        ("同源历史声明", "历史资料备注"),
        ("复用历史响应", "沿用既有资料核对结果"),
    ):
        text = text.replace(original, display)
    return text


def _layered_rows(package, catalog, detail_ids, report):
    from .operator_summary import contract_only_issue, contract_review, pending_bucket
    from .review_source_context import material_stage_display

    sections = {section.section_id: section for section in package.sections}
    requirements, sources = catalog["requirements"], catalog["sources"]
    counter = {"C": 0, "P": 0, "D": 0}

    def new_id(prefix):
        counter[prefix] += 1
        return f"{prefix}-{counter[prefix]:03d}"

    changes = {change["issue_id"]: change for change in report.get("changes", ())}
    groups = {group["group_id"]: group for group in report.get("proof_groups", ())}
    details, appendix_issues, actions = [], [], []
    contract_ids = {rid for section in package.sections if section.document_role == "review" and contract_review(section.title)
                    for rid in section.requirement_refs}
    section_order = {key: order for order, key in enumerate(sections)}
    slot_indexes = {sid: _table_slot_index(section) for sid, section in sections.items()}
    for issue in sorted(package.issues, key=lambda item: section_order[item.section_id]):
        section = sections[issue.section_id]
        original = issue.model_dump(mode="json")
        reason, source_changes = _display_source_review_status(original, changes.get(issue.issue_id), groups,
            report.get("validation_failures", {}), sources)
        reason, reason_changes = _display_reason(reason)
        reason, label_changes, material_qids = _display_material_requirement_labels(reason, issue, catalog)
        reason, stage_changes, stage_qids = material_stage_display(reason, issue, catalog, list(changes.values()))
        action, action_changes = _display_action(issue.action)
        refs = list(dict.fromkeys(ref for rid in issue.requirement_refs for ref in requirements[rid].source_refs))
        contexts = [context for rid in issue.requirement_refs for context in requirements[rid].source_contexts]
        slots = slot_indexes[section.section_id].get(issue.issue_id, [])
        in_details = issue.issue_id in detail_ids
        contract = contract_only_issue(issue, section) and all(rid in contract_ids for rid in issue.requirement_refs)
        trace_id = new_id("C" if contract and not in_details else "D")
        row = {"display_id": issue.issue_id if in_details else trace_id, "appendix_id": trace_id, "issue_id": issue.issue_id,
               "title": _business_wording(issue.title), "section_id": section.section_id,
               "section_title": _business_wording(section.title),
               "bucket": pending_bucket(issue, section, requirements), "severity": issue.severity,
               "reason": _business_wording(reason), "action": _business_wording(action),
               "diagnostic_reason": reason, "diagnostic_action": action, "slots": slots,
               "requirement_refs": issue.requirement_refs, "source_refs": refs,
               "source_quote": issue.source_requirement, "locations": list(dict.fromkeys(_location(sources[ref]) for ref in refs)),
               "quote_ids": list(dict.fromkeys([catalog["quote_ids"][issue.source_requirement], *material_qids, *stage_qids,
                                               *(catalog["quote_ids"][context.text] for context in contexts)])),
               "source_contexts": [context.model_dump(mode="json") for context in contexts],
               "original_issue": original, "transformations": source_changes + reason_changes + label_changes + stage_changes + action_changes}
        (details if in_details else appendix_issues).append(row)
    for action in package.review_actions:
        refs = list(dict.fromkeys([*action.source_refs, *(item.source_ref for item in action.source_scope_contexts)]))
        is_contract = all(rid in contract_ids for rid in action.requirement_refs)
        actions.append({"display_id": new_id("C" if is_contract else "P"), "action_id": action.action_id,
                        "requirement_refs": action.requirement_refs, "source_refs": refs, "source_quote": action.source_requirement,
                        "quote_ids": list(dict.fromkeys(catalog["quote_ids"][text] for text in
                            [action.source_requirement, *(item.text for item in action.source_scope_contexts)])),
                        "locations": list(dict.fromkeys(_location(sources[ref]) for ref in refs)),
                        "original_action": action.model_dump(mode="json")})
    return details, appendix_issues, actions, lambda: new_id("D")


def _layered_findings(items, bucket, prefix, catalog, sections):
    from .format_review import OCR_REVIEW
    from .high_risk_audit import SOURCE_REVIEW_PENDING
    from .rendering import RenderingError

    selected = [item for item in items if bucket != "risk" or item.get("status") in {
        SOURCE_REVIEW_PENDING, "critical_gap", "weakly_covered"}]
    if bucket == "risk" and decisions_active():
        for index, item in enumerate(items, 1):
            visible = item.get("status") in {SOURCE_REVIEW_PENDING, "critical_gap", "weakly_covered"}
            identity = item.get("display_id") or item.get("finding_id") or f"audit-input-{index}"
            record_decision("N6", "high_risk_checklist_selection", identity, "selected" if visible else "excluded",
                            "open_audit_finding" if visible else "status_outside_review_scope",
                            audit_status=item.get("status"), risk_type=item.get("risk_type"),
                            requirement_ids=item.get("requirement_refs", ()), source_refs=item.get("source_refs", ()),
                            source_block_ids=item.get("source_block_ids", ()))
    numbered = [(item, item.get("display_id") or item.get("finding_id") or f"{prefix}-{index:03d}")
                for index, item in enumerate(selected, 1)]
    if any(not isinstance(ident, str) or not re.fullmatch(prefix + r"-[0-9]{3,}", ident) for _, ident in numbered):
        raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
    original_ids = Counter(ident for _, ident in numbered)
    ordinary_ids = Counter(ident for item, ident in numbered if not item.get("ocr_review"))
    next_number = max((int(ident[len(prefix) + 1:]) for ident in original_ids), default=0) + 1
    result = []
    published_ids = set()
    ocr_source_pages = set()
    for item, ident in numbered:
        manual_risk = bucket == "risk" and item.get("status") == SOURCE_REVIEW_PENDING
        requirements = item.get("requirement_refs", ())
        reported_refs = item.get("source_refs", ())
        package_requirements = [catalog["requirements"][rid] for rid in requirements if rid in catalog["requirements"]]
        refs = list(dict.fromkeys([*(ref for ref in reported_refs if ref in catalog["sources"]),
                                   *(ref for requirement in package_requirements for ref in requirement.source_refs)]))
        frozen_positions = item.get("source_positions", item.get("locations", ()))
        ocr_review = item.get("ocr_review")
        if ocr_review:
            source_id = ocr_review["source_id"]
            if (bucket != "format" or refs != [source_id] or not frozen_positions or any(
                    not isinstance(position, dict) or position.get("source_id") != source_id or
                    position.get("page") != ocr_review["page"] or not position.get("unit_id") or
                    not position.get("locator") for position in frozen_positions)):
                raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
            page_key = (source_id, ocr_review["page"])
            location_keys = {(position["locator"], position.get("warning")) for position in frozen_positions}
            if page_key in ocr_source_pages or len(location_keys) != len(frozen_positions):
                raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
            ocr_source_pages.add(page_key)
            if original_ids[ident] > 1:
                # Older plans could append reader findings using a previous
                # count of the regular format findings. Keep both original
                # records and allocate a display-only ID after reserved IDs.
                if (ordinary_ids[ident] != 1 or original_ids[ident] != 2 or item.get("display_id")
                        or item.get("reason") != OCR_REVIEW or item.get("status") != "needs_human_confirm"):
                    raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
                ident = f"{prefix}-{next_number:03d}"
                next_number += 1
            if ident in published_ids:
                raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
            published_ids.add(ident)
            source_title = _source_title(catalog["sources"][source_id])
            locations = []
            for position in frozen_positions:
                locator = position["locator"]
                label = _locator_position(locator, page=position["page"])
                image = re.search(r"/image\[(\d+)\]$", locator)
                if image:
                    label += f" 嵌入图{int(image[1]) + 1}"
                locations.append(f"{source_title} {label}".strip())
            result.append({**item, "bucket": bucket, "display_id": ident, "locations": locations,
                           "source_positions": frozen_positions, "section_titles": [], "reported_source_refs": reported_refs,
                           "source_title": source_title})
            continue
        if ident in published_ids:
            raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
        published_ids.add(ident)
        reported_locations = [*item.get("source_locations", ()), *(value for value in frozen_positions if isinstance(value, str))]
        if manual_risk:
            if len(refs) != 1 or refs != list(reported_refs) or not frozen_positions or any(
                    not isinstance(pos, dict) or pos.get("source_id") != refs[0] or not pos.get("locator")
                    or pos.get("source_sha256") != catalog["sources"][refs[0]].sha256 for pos in frozen_positions):
                raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
            source_title = _source_title(catalog["sources"][refs[0]])
        else:
            source_title = "招标文件"
        for position in frozen_positions:
            if isinstance(position, dict):
                label = _locator_position(position.get("locator", ""), page=position.get("page"),
                                          row=position.get("row"), column=position.get("column"))
                if manual_risk:
                    line = re.search(r"/line\[(\d+)\]$", position["locator"])
                    if line:
                        label += f" 原文行{int(line[1]) + 1}"
                if label:
                    reported_locations.append(f"{source_title} {label.strip()}")
        locations = list(dict.fromkeys(reported_locations if manual_risk else
                                       [*reported_locations, *(_location(catalog["sources"][ref]) for ref in refs)]))
        position = item.get("physical_page")
        if position and f"招标文件 第{position}页" not in locations:
            locations.append(f"招标文件 第{position}页")
        title, quote, action = (item.get(key) for key in ("title", "quote", "action"))
        positioned_format = bucket == "format" and any(isinstance(position, dict) and position.get("locator")
                                                        and position.get("block_id") for position in frozen_positions)
        if not (title and (quote or positioned_format) and action and locations and (refs or item.get("source_block_ids"))):
            raise RenderingError("REVIEW_FINDING_SOURCE_UNAVAILABLE")
        section_ids = set(item.get("section_ids", ()))
        section_titles = list(dict.fromkeys([*(section.title for sid, section in sections.items()
            if sid in section_ids or (section.document_role == "response" and section.render_body and
                                      any(rid in requirements for rid in section.requirement_refs))),
            *(candidate["title"] for candidate in item.get("candidates", ()))]))
        result.append({**item, "bucket": bucket, "display_id": ident, "title": title, "quote": quote,
                       "action": action, "source_refs": refs, "locations": locations, "source_positions": frozen_positions,
                       "section_titles": section_titles, "reported_source_refs": reported_refs,
                       **({"source_title": source_title} if manual_risk else {})})
    return result


def _detail_groups(details):
    from .operator_summary import pending_group_key

    groups = {}
    for row in details:
        groups.setdefault(pending_group_key(row), []).append(row)
    return list(groups.values())


_COMPACT_RISK_ACTIONS = {
    "disqualification_gate": ("否决", "核否决条件和递交资料"),
    "business_completion_deadline": ("商务期限", "核工期和验收条件"),
    "qualification_requirement": ("资格", "核资格条件和证明"),
    "scoring_criterion": ("评分", "核分值和对应响应"),
    "quotation_or_price_cap": ("报价", "核计价口径和投标报价"),
    "personnel_or_social_security": ("人员社保", "逐岗核用工和证明"),
    "signing_or_authorization": ("签署授权", "核适用签章范围和授权"),
    "mandatory_certificate_or_screenshot": ("证件截图", "核证件及原图"),
}

_COMPACT_FORMAT_ACTIONS = {
    "对照招标原件和候选章节核对所属表式、原有填槽及证明位置。": "核表式、填槽和证明",
    "对照合同原件核对条款范围、待约定字段及适用条款。": "核条款范围和空栏",
    "对照条款原文确认字段或证明名称，再核对资料。": "核字段、证件名称和资料",
    "对照原件核对资格条件及相应的响应或证明位置。": "核资格和证明位置",
}


def _compact_front_table(document, table, widths, style):
    from .rendering import _format_table

    _format_table(document, table, widths, style)
    margins = table._tbl.tblPr.find(qn("w:tblCellMar"))
    for edge, padding in (("top", "2"), ("bottom", "2"), ("left", "65"), ("right", "65")):
        margins.find(qn(f"w:{edge}")).set(qn("w:w"), padding)
    for edge in table._tbl.tblPr.find(qn("w:tblBorders")):
        edge.set(qn("w:color"), "D9D9D9")
    for fill in table.rows[0]._tr.xpath("./w:tc/w:tcPr/w:shd"):
        fill.set(qn("w:fill"), "EEEEEE")
    for row in table.rows:
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.line_spacing = Pt(10.75)


def _page_range_label(pages):
    groups = _summary_link_ranges([("page", page, f"{page:05d}") for page in sorted(set(pages))])
    labels = [str(group[0][1]) if len(group) == 1 else f"{group[0][1]}–{group[-1][1]}" for group in groups]
    return _brief("第" + "、".join(labels) + "页", 18)


def _finding_location(item):
    # A table's row and column identify the actual scoring criterion, which a page
    # number or a citation to the whole table cannot do.
    for position in item.get("source_positions", ()):
        if not isinstance(position, dict):
            continue
        if position.get("page") is None or position.get("row") is not None:
            label = _locator_position(position.get("locator", ""), page=position.get("page"),
                                      row=position.get("row"), column=position.get("column"))
            if label:
                return label
    pages = {int(page) for location in item["locations"] for page in re.findall(r"第\s*(\d+)\s*页", location)}
    if not pages:
        location = item["locations"][0].removeprefix("招标文件 ")
        return _locator_position(location) or ("原件位置见附录" if location.startswith("word/") else _brief(location, 18))
    return _page_range_label(pages)


def _front_format_groups(findings, *, by_action=False):
    groups = {}
    for row in findings:
        if row["bucket"] == "format":
            # A single operator action can cover several diagnostic reasons.
            # The individual facts and locations remain attached to each F ID.
            key = (row["title"], row["action"], row.get("ocr_review", {}).get("source_id"))
            if by_action and not row.get("ocr_review"):
                key = ("标书经办人", _COMPACT_FORMAT_ACTIONS.get(row["action"], row["action"]))
            groups.setdefault(key, []).append(row)
    return list(groups.values())


def _front_risk_groups(findings):
    from .high_risk_audit import SOURCE_REVIEW_PENDING

    clauses = {}
    for item in findings:
        if item["status"] == SOURCE_REVIEW_PENDING:
            clauses[item["display_id"]] = [item]
            continue
        blocks = frozenset(item.get("source_block_ids", ()))
        quote = re.sub(r"\s+", "", unicodedata.normalize("NFKC", item["quote"]))
        coordinates = frozenset((pos.get("block_id"), pos.get("row"), pos.get("column"))
                                for pos in item.get("source_positions", ()) if isinstance(pos, dict)
                                and pos.get("row") is not None)
        # Whole-table block IDs alone cannot identify a clause or scoring row.
        key = (blocks, quote, coordinates) if blocks and quote else item["display_id"]
        clauses.setdefault(key, []).append(item)
    copies = {}
    # A repeated source clause can have different block IDs and offsets.
    # Numbered gates and scoring rows retain their independent positions.
    for key, matches in list(clauses.items()):
        sources = [row.get("structured_source") or {} for row in matches]
        if (not isinstance(key, tuple) or key[2] or
                any(source.get("basis") in {"enumerated_gate", "scoring_row"} for source in sources)):
            continue
        signature = (key[1], frozenset((row.get("status"), row.get("risk_type"), row["action"],
                      tuple(row.get("key_constraints", ())), _risk_summary(row)) for row in matches))
        if signature in copies:
            clauses[copies[signature]].extend(clauses.pop(key))
        else:
            copies[signature] = key
    groups = []
    current_gate_groups = {}
    for matches in clauses.values():
        item = matches[0]
        if len(matches) > 1:
            groups.append([{**item, "related_findings": matches}])
            continue
        source = item.get("structured_source") or {}
        key = source.get("group") if source.get("basis") == "enumerated_gate" else None
        group = current_gate_groups.get(key)
        if group is None or len(group) == 3:
            group = []
            groups.append(group)
            if key:
                current_gate_groups[key] = group
        group.append(item)
    return groups


_RISK_PREDICATE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|[％年月日天分时人次项份级档条周]|分钟|小时|工作日|万元|元)"
    r"|[A-Z]{1,8}[- ]?\d+|[一二三四五六七八九十]+级"
    r"|不得|无须|无需|禁止|否则|废标|否决|无效|不予|不接受|不符合|扣分|上限|限价|免于|必须"
)


def _risk_summary(item):
    source = item.get("structured_source") or {}
    quote = item.get("quote", "")
    exceptions = signing_exemption_clauses(quote) if item.get("risk_type") == "signing_or_authorization" else ()
    criterion = " ".join((source.get("criterion") or "；".join(exceptions)).split())
    clauses = [" ".join(clause.split()).strip("。；！？") for clause in re.split(r"[。；！？\n]+", quote) if clause.strip()]
    if not criterion:
        criterion = clauses[0] if clauses else item["title"]
    core = [clause for clause in clauses if clause not in criterion and _RISK_PREDICATE.search(clause)]
    if core:
        criterion = "；".join([criterion, *dict.fromkeys(core)])
    elif not source.get("criterion") and not exceptions:
        for clause in clauses[1:]:
            if len(criterion) + len(clause) + 1 > 125:
                break
            criterion += "；" + clause
    number = source.get("group_number")
    if number is not None:
        marker = str(number).strip()
        if marker.isdecimal():
            marker = f"（{marker}）"
        if not criterion.startswith(marker):
            criterion = marker + criterion
    point = source.get("point_value")
    if point is not None and re.fullmatch(r"\d+(?:\.\d+)?", str(point)):
        point = f"{point}分"
    if point and str(point) not in criterion:
        criterion = f"{criterion}（{point}）"
    for constraint in item.get("key_constraints", ()):
        label = " ".join(constraint.split())
        if label and label not in criterion:
            criterion += "；" + label
    return criterion


def _front_risk_table(document, groups, style):
    from .high_risk_audit import SOURCE_REVIEW_PENDING
    from .rendering import _font

    if not groups:
        return
    table = document.add_table(rows=1, cols=2)
    for cell, label in zip(table.rows[0].cells, ("编号及原文位置", "逐项核对要点与动作")):
        cell.text = label
    for group in groups:
        item = group[0]
        category, action = _COMPACT_RISK_ACTIONS.get(item.get("risk_type"), ("高危", item["action"]))
        destination, summary = table.add_row().cells
        identification = destination.paragraphs[0]
        criterion = summary.paragraphs[0]
        if item.get("related_findings"):
            related = item["related_findings"]
            members = [(_COMPACT_RISK_ACTIONS.get(row.get("risk_type"), ("高危", row["action"]))[0], row)
                       for row in related]
            ids = "、".join(row["display_id"] for _, row in members)
            roles = "／".join(dict.fromkeys(role for role, _ in members))
            _font(identification.add_run("□ " + ids), name=style.font_family, bold=True, color="A80000")
            locations = list(dict.fromkeys(_finding_location(row) for _, row in members))
            identification.add_run(f" {roles} " + _brief("、".join(filter(None, locations)), 48))
            summaries = list(dict.fromkeys(_risk_summary(row) for _, row in members))
            criterion.add_run("；".join(text for text in summaries if not any(
                text != other and text in other for other in summaries)))
            actions = {}
            for role, row in members:
                status = "疑似漏项" if row["status"] == "critical_gap" else "响应待核"
                actions.setdefault((role, status, _business_wording(row["action"]).rstrip("。")), []).append(row["display_id"])
            for (role, status, action), ids in actions.items():
                criterion.add_run(f"。{role}（{'、'.join(ids)}，{status}） {action}")
            continue
        if len(group) > 1:
            source = item["structured_source"]
            title = _brief(source.get("group_title") or "同组否决条件", 16)
            location = _finding_location({
                "locations": list(dict.fromkeys(loc for member in group for loc in member["locations"])),
                "source_positions": [pos for member in group for pos in member["source_positions"]],
            })
            identification.add_run(f"{title} {location}")
            for offset, member in enumerate(group):
                if offset:
                    criterion.add_run("；")
                _font(criterion.add_run("□ " + member["display_id"] + " "), name=style.font_family,
                      bold=True, color="A80000")
                criterion.add_run(_risk_summary(member))
            criterion.add_run("。逐项核查是否触发否决")
            continue
        _font(identification.add_run("□ " + item["display_id"]), name=style.font_family, bold=True, color="A80000")
        if item["status"] == SOURCE_REVIEW_PENDING:
            identification.add_run(f" {category}待核 {_brief(item['source_title'], 16)} {_finding_location(item)}")
            action = item["action"]
        else:
            identification.add_run(f" {category} {_finding_location(item)}")
        criterion.add_run(_risk_summary(item))
        source = item.get("structured_source") or {}
        if item["status"] != SOURCE_REVIEW_PENDING and category == "签署授权" and signing_exemption_clauses(item["quote"]):
            action = "核免签章范围及填报真实性"
        elif source.get("action"):
            action = " ".join(source["action"].split()).rstrip("。")
        criterion.add_run("。 " + _business_wording(action).rstrip("。"))
    _compact_front_table(document, table, [2.0, 6.65], style)


def _ocr_review_summary(group):
    images = sum(row["ocr_review"]["local_image_count"] for row in group)
    pages = sum(row["ocr_review"]["non_text_page_count"] for row in group)
    parts = []
    if images:
        parts.append(f"{images}处嵌入图")
    if pages:
        parts.append(f"{pages}页图像")
    return "、".join(parts) + "内容待核"


def _front_format_table(document, groups, style):
    from .rendering import _font

    if not groups:
        return
    table = document.add_table(rows=1, cols=2)
    for cell, label in zip(table.rows[0].cells, ("格式核对事项", "原文位置及附录编号")):
        cell.text = label
    for group in groups:
        item = group[0]
        action = _business_wording(_COMPACT_FORMAT_ACTIONS.get(item["action"], item["action"]))
        summary, target = table.add_row().cells
        ids = [member["display_id"] for member in group]
        spans = _summary_link_ranges([("appendix", ident, ident) for ident in ids])
        labels = "、".join(span[0][2] if len(span) == 1 else f"{span[0][2]} 至 {span[-1][2]}" for span in spans)
        locations = list(dict.fromkeys(location for member in group for location in member["locations"]))
        title = _business_wording(item["title"])
        if item.get("ocr_review"):
            title = _ocr_review_summary(group)
            pages = [row["ocr_review"]["page"] for row in group if row["ocr_review"]["page"] is not None]
            position = _page_range_label(pages) if pages else "图像位置见附录"
            location = _brief(item["source_title"], 24) + " " + position
            count = ""
        else:
            location = _finding_location(item if len(group) == 1 else {"locations": locations})
            count = f"（{len(group)}项）" if len(group) > 1 else ""
        description = summary.paragraphs[0]
        _font(description.add_run("□ " + _brief(title, 39 - len(count)) + count),
              name=style.font_family, bold=True)
        description.add_run("。" + _brief(action, 28))
        target.text = location + "　" + labels
    _compact_front_table(document, table, [3.75, 4.9], style)


def _executive_risk_groups(risk_groups):
    from .high_risk_audit import SOURCE_REVIEW_PENDING

    actions = {}
    for group in risk_groups:
        for row in group:
            for item in row.get("related_findings", [row]):
                role, action = _COMPACT_RISK_ACTIONS.get(item.get("risk_type"), ("高危", item["action"]))
                manual = item["status"] == SOURCE_REVIEW_PENDING
                if manual:
                    role = f"{role}待核 {_brief(item['source_title'], 19)}"
                    action = item["action"]
                elif role == "签署授权" and signing_exemption_clauses(item["quote"]):
                    action = "核免签章范围及填报真实性"
                actions.setdefault((role, _business_wording(action).strip("。"), item["display_id"] if manual else None), []).append(item)
    return [(role, action, items) for (role, action, _), items in actions.items()]


def _independent_blockers(package, risk_groups):
    requirements = {item.requirement_id: item for item in package.requirements}
    active = {section.section_id for section in package.sections if section.render_body and section.document_role == "response"}
    blockers = {issue.issue_id: issue for issue in package.issues if issue.section_id in active
                and issue.severity == "missing" and any(requirements[ref].mandatory for ref in issue.requirement_refs)}
    independent = set()
    audited = set()
    for group in risk_groups:
        for row in group:
            findings = [item for item in row.get("related_findings", [row]) if item["status"] == "critical_gap"]
            if findings:
                independent.add(("audit", row["display_id"]))
                audited.update(ref for item in findings for ref in item.get("requirement_refs", ()))
    referenced = {ref for issue in blockers.values() for ref in issue.requirement_refs if ref not in audited
                  and requirements[ref].mandatory and not ref.startswith("R-FORM-")}
    independent.update(("requirement", tuple(sorted(requirements[ref].source_refs)), requirements[ref].text.strip())
                       for ref in referenced)
    for issue in blockers.values():
        if all(ref.startswith("R-FORM-") for ref in issue.requirement_refs):
            independent.add(("form", issue.section_id))
    counts = Counter()
    for section in package.sections:
        if section.section_id not in active:
            continue
        for block in section.blocks:
            if block.kind == "table":
                counts.update(ref for row in block.table.rows for cell in row for ref in cell.issue_refs if ref in blockers)
    return len(independent), sum(max(1, counts[ref]) for ref in blockers), set(blockers)


def _executive_business_groups(items):
    trace = decisions_active()
    groups = {}
    for item in items:
        role = item.get("contact", "标书经办人")
        steps = item.get("next_steps") or [item["title"]]
        action = _business_wording(steps[-1] if item.get("slots") else " ".join(steps))
        key = role, re.sub(r"\s+|[。；;]+$", "", action)
        row = groups.setdefault(key, {"role": role, "action": action, "group_titles": [], "titles": [], "ids": []})
        if item.get("_group_title"):
            row["group_titles"].append(item["_group_title"])
        row["titles"].append(_business_wording(item["title"]))
        row["ids"].extend([*item.get("display_ids", ()), *item.get("action_display_ids", ())])
        if trace:
            row.setdefault("trace_items", []).append(item)
    return list(groups.values())


def write_executive_dashboard(document, package, business, *, risk_groups=(), audit_status="not_run",
                              platform_form_count=0, business_actions=()):
    from .operator_summary import quotation_signals
    from .rendering import _plain, _trace_word_position

    document.add_paragraph("经办行动总览", "Heading 1")
    style = package.style
    table_style = style.model_copy(update={"table_pt": 10.5})
    independent, slots, blockers = _independent_blockers(package, risk_groups)
    high_risk = sum(any(item["status"] == "critical_gap" for item in row.get("related_findings", [row]))
                    for group in risk_groups for row in group)
    others = sum(issue.severity == "missing" and issue.issue_id not in blockers for issue in package.issues)
    warnings = sum(issue.severity == "warning" for issue in package.issues)
    form_review = f"另有 {platform_form_count} 项原件表式待核。" if platform_form_count else ""
    audit_message = f"独立审计发现 {high_risk} 组高危缺口" if audit_status == "selected_scope_audited" else "独立审计范围见明细"
    table = document.add_table(rows=1, cols=2)
    for cell, label in zip(table.rows[0].cells, ("优先级", "经办动作")):
        cell.text = label
    for priority, action in (
        ("L1 阻断项", f"独立高危事项 {independent} 项（涉及 {slots} 处关联强制要求的表单与正文待补槽）。{audit_message}。"),
        ("L2 经办待填项", f"办理其余 {others} 处待补项；按下方分工补录并核对正文位置。"),
        ("L3 复核提示", f"复核 {warnings} 处提示及招标原件，具体条件和来源见明细。{form_review}"),
    ):
        left, right = table.add_row().cells
        left.text, right.text = priority, action
    _compact_front_table(document, table, [1.6, 6.4], table_style)
    write_business_actions(document, package, business_actions)

    assignments = _executive_business_groups(business)
    if assignments:
        _plain(document, "经办分工", style, bold=True, keep_next=True)
        table = document.add_table(rows=1, cols=2)
        for cell, label in zip(table.rows[0].cells, ("责任人", "办理事项")):
            cell.text = label
        for index, row in enumerate(assignments, 1):
            owner, tasks = table.add_row().cells
            owner.text = _brief(row["role"], 32)
            categories = list(dict.fromkeys(row.get("group_titles", ())))
            titles = list(dict.fromkeys(row["titles"]))
            prefix = f"【{'、'.join(categories[:2])}】" if categories else ""
            action_text = _brief(row["action"], 95)
            tasks.text = prefix + action_text
            if titles:
                tasks.paragraphs[0].add_run("\n" + _brief("、".join(titles[:2]), 56))
            if row["ids"]:
                tasks.paragraphs[0].add_run("\n" + "、".join(compact_issue_ids(row["ids"])))
            if trace_items := row.get("trace_items"):
                subject = f"business-dashboard:r{index}"
                shown_signals = quotation_signals(action_text)
                for item in trace_items:
                    expected = quotation_signals("".join(item.get("next_steps", ())))
                    record_decision("N6", "dashboard_business_action", subject,
                                    "folded" if len(trace_items) > 1 else "shown", "same_handler_and_action_grouped"
                                    if len(trace_items) > 1 else "executive_assignment",
                                    summary_key=item.get("key"), requirement_ids=item.get("requirement_ids", ()),
                                    source_refs=item.get("source_refs", ()), issue_ids=item.get("issue_ids", ()),
                                    action_ids=item.get("action_ids", ()), display_ids=item.get("display_ids", ()),
                                    action_truncated=action_text != " ".join(row["action"].split()),
                                    action_signals_shown=shown_signals,
                                    signals_without_action_wording=[signal for signal in expected if signal not in shown_signals])
                _trace_word_position(document, tasks._tc, "dashboard_saved_word", subject, text=(action_text,),
                                     row=index, column=1, display_ids=list(dict.fromkeys(row["ids"])))
        _compact_front_table(document, table, [2.4, 5.6], table_style)


def _layered_front(document, package, summary, risk_groups, format_groups, source_ids, *,
                   executive_front=False, performance_review=None, business_actions=()):
    from .operator_summary import quotation_signals
    from .rendering import _font, _plain, _trace_word_position
    from .project_identity import clean_project_name

    style = package.style
    table_style = style.model_copy(update={"table_pt": 10.5})
    bookmarks = {}

    def front_line(text, *, paragraph_style=None, keep_next=False):
        paragraph = (document.add_paragraph(text, paragraph_style) if paragraph_style else
                     _plain(document, text, style, keep_next=keep_next))
        paragraph.paragraph_format.line_spacing = 1.0
        return paragraph

    def ranges(paragraph, ids):
        targets = [("issue" if ident.startswith("M-") else "appendix", ident, ident) for ident in sorted(set(ids))]
        for index, group in enumerate(_summary_link_ranges(targets)):
            if index:
                paragraph.add_run("、")
            ends = [group[0], group[-1]] if len(group) > 3 else group
            for offset, (kind, ident, label) in enumerate(ends):
                if offset:
                    paragraph.add_run(" 至 " if len(group) > 3 else "、")
                if kind == "issue":
                    _summary_link(paragraph, label, bookmarks.setdefault((kind, ident), len(bookmarks) + 1), style,
                                  size=table_style.table_pt)
                else:
                    paragraph.add_run(label)

    def business_table(groups):
        table = document.add_table(rows=1, cols=2)
        for cell, label in zip(table.rows[0].cells, ("办理事项及分工", "对应章节及编号")):
            cell.text = label
        for title, items in groups:
            for offset, item in enumerate(items):
                task, target = table.add_row().cells
                briefing = task.paragraphs[0]
                if offset == 0 and title:
                    _font(briefing.add_run(title + "\n"), name=style.font_family, bold=True)
                _font(briefing.add_run("□ " + _brief(_business_wording(item["title"]), 62)), name=style.font_family, bold=True)
                if item.get("next_steps"):
                    steps = "　".join([item.get("contact", "标书经办人"), "".join(item["next_steps"])])
                    briefing.add_run("\n" + _brief(_business_wording(steps), 135))
                paragraph = target.paragraphs[0]
                if item.get("destinations"):
                    destinations = item["destinations"]
                    if item.get("platform_form_handoff"):
                        paragraph.add_run(_brief(destinations[0], 35) + "\n" + destinations[1] + "\n")
                    else:
                        paragraph.add_run(_brief(_business_wording("、".join(destinations)), 30) + "\n")
                ids = [*item.get("display_ids", ()), *item.get("action_display_ids", ())]
                ranges(paragraph, ids or [source_ids[qid] for qid in item.get("primary_quote_ids", ())])
        _compact_front_table(document, table, [3.4, 2.7], table_style)

    front_line("投标待补清单", paragraph_style="Title").paragraph_format.space_after = Pt(4)
    front_line(clean_project_name(package.project.name) or package.project.name, keep_next=True)
    if package.synthetic:
        front_line("合成测试样本，仅用于系统验证。", keep_next=True)
    if performance_review:
        groups = performance_review["groups"]
        scope = f"{len(groups)} 组已附业绩" if groups else "业绩凭证选取与补件"
        front_line(f"业绩经办｜{scope}，请查《办理与诊断附录》开头“业绩逐包核验”。")
    risk, *business, form = summary["sections"]
    platform_forms = [item for item in form["items"] if item.get("platform_form_handoff")]
    other_forms = [item for item in form["items"] if not item.get("platform_form_handoff")]
    if executive_front:
        write_executive_dashboard(document, package,
                                  [{**item, "_group_title": group["title"]} for group in [*business, {**form, "items": other_forms}]
                                   for item in group["items"]],
                                  risk_groups=risk_groups, audit_status=summary["audit_scope_status"],
                                  platform_form_count=len(platform_forms), business_actions=business_actions)
    else:
        write_business_actions(document, package, business_actions)
    front_line("经办必办总表", paragraph_style="Heading 1")
    front_line("先核对高危事项，再分工。M 编号跳转明细，其他编号查《办理与诊断附录》。")
    front_line(risk["title"], paragraph_style="Heading 2")
    if summary["audit_scope_status"] != "selected_scope_audited":
        message = ("本次未执行独立高危审计，请对照招标原件逐项核查。" if summary["audit_scope_status"] == "not_run" else
                   "本次审计仅覆盖部分来源，请对照招标原件逐项核查。")
        front_line(message, keep_next=True)
    elif not risk["items"]:
        front_line("本次清单未列出此类事项。")
    if executive_front and risk_groups:
        table = document.add_table(rows=1, cols=2)
        for cell, label in zip(table.rows[0].cells, ("编号及原文位置", "核查分工与动作")):
            cell.text = label
        for row_number, (role, action, items) in enumerate(_executive_risk_groups(risk_groups), 1):
            left, right = table.add_row().cells
            ids = "、".join(compact_issue_ids([item["display_id"] for item in items]))
            _font(left.paragraphs[0].add_run("□ " + ids), name=style.font_family, bold=True, color="A80000")
            positions = list(dict.fromkeys(filter(None, (_finding_location(item) for item in items))))
            left.paragraphs[0].add_run(" " + role + (" " + _brief("、".join(positions), 48) if positions else ""))
            summaries = list(dict.fromkeys(_risk_summary(item) for item in items))
            summary_excerpt = _brief("；".join(summaries[:2]), 102)
            summary_text = "；".join(filter(None, (action, summary_excerpt)))
            right.text = summary_text + ("。" if summary_text and not summary_text.endswith(("。", "！", "？", "…")) else "")
            if decisions_active():
                shown_signals = quotation_signals(summary_text)
                for item in items:
                    source_signals = quotation_signals(item["quote"] + " " + item["action"])
                    criterion = " ".join(_risk_summary(item).split())
                    original_action = _business_wording(item["action"]).strip("。")
                    before_limit = criterion in " ".join("；".join(summaries[:2]).split())
                    retained = criterion in summary_excerpt
                    original_action_shown = original_action in summary_text
                    reason = ("criterion_and_action_retained" if retained and original_action_shown else
                              "criterion_count_limit" if not before_limit else "criterion_length_limit" if not retained else
                              "generic_risk_type_action")
                    record_decision("N6", "high_risk_front_row", item["display_id"],
                                    "shown" if retained and original_action_shown else "compressed", reason,
                                    row=row_number, column=1, group_size=len(items), risk_type=item.get("risk_type"),
                                    audit_status=item["status"], requirement_ids=item.get("requirement_refs", ()),
                                    source_refs=item["source_refs"], source_block_ids=item.get("source_block_ids", ()),
                                    complete_criterion_shown=retained, source_action_text_shown=original_action_shown,
                                    distinct_criterion_count=len(summaries), criterion_limit=102, criterion_count_limit=2,
                                    source_wording_signals=source_signals, shown_wording_signals=shown_signals,
                                    signals_without_row_wording=[signal for signal in source_signals if signal not in shown_signals])
                    _trace_word_position(document, right._tc, "high_risk_front_saved_word", item["display_id"],
                                         text=(right.text,), row=row_number, column=1,
                                         requirement_ids=item.get("requirement_refs", ()))
        _compact_front_table(document, table, [3.2, 5.45], table_style)
    else:
        _front_risk_table(document, risk_groups, table_style)
    business_groups = [(group["title"], group["items"]) for group in business if group["items"]]
    form_issues = [item for item in other_forms if not any(ident.startswith("F-") for ident in item["display_ids"])]
    if form_issues:
        business_groups.append(("表格与格式办理", form_issues))
    if business_groups and not executive_front:
        front_line("按事项分工办理", paragraph_style="Heading 2")
        business_table(business_groups)
    if format_groups or platform_forms or not form_issues:
        front_line(form["title"], paragraph_style="Heading 2")
        if format_groups:
            _front_format_table(document, format_groups, table_style)
        elif not platform_forms:
            front_line("本次清单未列出此类事项。")
        if platform_forms:
            business_table([("平台填报待核", platform_forms)])
    return bookmarks


def _layered_details(document, package, groups, bookmarks, trace, *, cover_issue_ids=()):
    from .business_writing import CONDITION_PREFIX
    from .operator_summary import pending_table_scope, pending_table_slots
    from .rendering import _font, _format_table, _indent

    style = package.style
    document.add_paragraph("按投标文件章节核对待补明细", "Heading 1")
    detail_note = ("按章节定位待补位置，封面事项按原表办理。" if cover_issue_ids else "按编号定位正文。")
    document.add_paragraph(detail_note + "D 编号对应《办理与诊断附录》中的完整办理原因和招标原文。")
    if not groups:
        document.add_paragraph("本次投标正文暂无待补编号。")
        return
    table = document.add_table(rows=1, cols=3)
    for cell, label in zip(table.rows[0].cells,
                           ("办理编号" if cover_issue_ids else "正文编号", "章节及待补位置", "办理动作及附录")):
        cell.text = label
    section_id = None
    condition_issue_ids = {ref for section in package.sections for block in section.blocks if block.kind == "paragraph"
                           and block.text.startswith(CONDITION_PREFIX) for ref in block.issue_refs}
    for grouped in groups:
        first = grouped[0]
        numbers, location, action = table.add_row().cells
        row_ids = [row["display_id"] for row in grouped]
        slots = pending_table_slots(grouped)
        table_names = list(dict.fromkeys(slot["table_title"] for slot in slots))
        if first["section_id"] != section_id:
            section_id = first["section_id"]
            location.text = _brief(first["section_title"], 58) + ("（封面）" if first["issue_id"] in cover_issue_ids else "")
        if slots:
            from .operator_summary import deviation_label, deviation_table

            name = "、".join(_brief(title, 30) for title in table_names if title != first["section_title"])
            if table_names and all(deviation_table(title) for title in table_names) and all(
                    slot.get("blank") for slot in slots):
                content = (f"{name + '　' if name else ''}{deviation_label(table_names)}：是否提出偏离待经办人确认"
                           f"（原表 {len(slots)} 个空白格，未确认前不代填“无偏离”）")
            else:
                disposition = "待核" if first["severity"] == "warning" else "待填"
                content = f"{name + '　' if name else ''}本表共 {len(slots)} 处{disposition}"
                content += "　" + pending_table_scope(slots)
        else:
            content = _brief(first["title"], 54)
            if len(grouped) > 1:
                content += f"　共 {len(grouped)} 项"
        if location.text:
            location.add_paragraph(content)
        else:
            location.text = content
        if first["issue_id"] in condition_issue_ids:
            action.text = "待核　" + first["action"]
            location.add_paragraph("来源　" + "；".join(first["locations"]))
        elif slots and all(deviation_table(slot["table_title"]) and slot.get("blank") for slot in slots):
            action.text = ("待补　" + deviation_label(table_names) +
                           "：由经办人确认是否提出偏离；无偏离须经确认后填写并签章，本系统不代填“无偏离”。")
        elif "逐条件核对：" in first["action"]:
            action.text = ("待核　" if first["severity"] == "warning" else "待补　") + first["action"]
        else:
            action.text = ("待核　" if first["severity"] == "warning" else "待补　") + _brief(first["action"], 64)
        appendix = [row["appendix_id"] for row in grouped]
        appendix_ranges = _summary_link_ranges([("appendix", ident, ident) for ident in appendix])
        action.add_paragraph("、".join(f"{group[0][2]} 至 {group[-1][2]}" if len(group) > 2 else
                                      "、".join(item[2] for item in group) for group in appendix_ranges))
        ranges = _summary_link_ranges([("issue", ident, ident) for ident in sorted(row_ids)])
        for offset, span in enumerate(ranges):
            paragraph = numbers.add_paragraph() if offset else numbers.paragraphs[0]
            ends = (span[0], span[-1]) if slots and len(span) > 2 else span
            for index, (_, ident, label) in enumerate(ends):
                if index:
                    paragraph.add_run("～" if len(ends) < len(span) else "、")
                run = _font(paragraph.add_run(label), name=style.font_family, size=style.table_pt)
                mark_summary_target(paragraph, bookmarks, "issue", ident, run=run)
            for _, ident, _ in span[1:-1] if len(ends) < len(span) else ():
                mark_summary_target(paragraph, bookmarks, "issue", ident)
        trace.append({"section_id": first["section_id"], "issue_ids": row_ids, "appendix_ids": appendix,
                      "slots": slots, "requirement_refs": list(dict.fromkeys(rid for row in grouped for rid in row["requirement_refs"])),
                      "source_refs": list(dict.fromkeys(ref for row in grouped for ref in row["source_refs"]))})
    _format_table(document, table, [1.35, 2.35, 3.25], style)
    border = table._tbl.tblPr.find(qn("w:tblBorders"))
    for edge in border:
        edge.set(qn("w:color"), "D9D9D9")
    for index, row in enumerate(table.rows):
        if index == 0:
            for fill in row._tr.xpath("./w:tc/w:tcPr/w:shd"):
                fill.set(qn("w:fill"), "EEEEEE")
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                _indent(paragraph._p, 0, style.table_pt)


def _empty_source_table_summary(rows, header_rows):
    """Summarize a blank data grid while retaining its headings and dimensions."""
    from .slots import whole_cell_slot

    data = rows[header_rows:]
    if len(data) <= 4 or not all(whole_cell_slot(text) for row in data for text in row):
        return None
    return f"[原表共 {len(data)} 行空填报格，完整可编辑结构见投标主稿对应表格及原件来源]"


def _render_blank_source_grid(document, spec, style, summary, *, show_title=True):
    from .rendering import _render_table

    headers = max(0, spec.repeat_header_rows - int(spec.header_from_columns))
    summary_row = [{"text": summary}] + [{"text": ""} for _ in spec.columns[1:]]
    from .models import TableCell, TableMerge

    merges = [merge for merge in spec.merges if merge.row + merge.row_span <= headers]
    if len(spec.columns) > 1:
        merges.append(TableMerge(row=headers, column=0, row_span=1, col_span=len(spec.columns)))
    _render_table(document, spec.model_copy(update={"rows": [*spec.rows[:headers], [TableCell(**cell) for cell in summary_row]],
                                                   "merges": merges}), {}, style, show_title=show_title)


_PERFORMANCE_RULE_TOPIC = re.compile(r"业绩|(?:类似|同类)(?:项目|工程|合同)")
_PERFORMANCE_PERSON_TOPIC = re.compile(r"(?:项目经理|项目负责人|技术负责人|项目人员|主要人员|拟派人员)(?:的|个人)?(?:业绩|类似)")
_PERFORMANCE_PROOF_TERMS = {
    "contract": (r"合同(?:书|扫描件|复印件|主要页|首页|协议书|签(?:订|署)(?:时间|日期)|原件)|"
                 r"(?:项目|业绩|对应|相应|有效|服务)合同|合同(?=及|和|与|或|[、，。；]|$)", "合同"),
    "notice": (r"(?:中标|成交|中选)通知书", "通知书"),
    "acceptance": (r"验收(?:证明|文件|报告|记录|单|意见|检查意见|材料)|(?:竣工|交工)(?:[（(][^）)]*[）)])?验收", "验收材料"),
    "order": (r"订单", "订单"),
    "user": (r"用户(?:评价|证明)|业主(?:评价|证明)", "用户／业主证明"),
    "invoice": (r"(?:增值税)?发票", "发票"),
}
_PERFORMANCE_DATE_TERMS = {
    "contract": (r"合同(?:的)?(签订|签署)(?:的)?(?:时间|日期|之日)", "合同"),
    "notice": (r"(?:中标|成交|中选)通知书?(?:的)?(签发|出具)(?:的)?(?:时间|日期|之日)", "通知书"),
    "acceptance": (r"验收(?:文件|报告|证明|记录|单)?(?:的)?(签订|签署)(?:的)?(?:时间|日期|之日)", "验收文件"),
    "invoice": (r"发票(?:的)?(开具|开票)(?:的)?(?:时间|日期|之日)", "发票"),
}
_PERFORMANCE_PAGE_TERMS = {
    "cover": (r"合同(?:正文)?(?:首|封)页|合同封面", "首页"),
    "scope": (r"(?:服务|承包|委托|工作|施工)(?:内容|范围)(?:页)?", "范围页"),
    "signature": (r"(?:合同)?(?:签署|签字|签章|盖章)页", "签署页"),
    "main_content": (r"合同(?:的)?主要内容(?:相关)?页|主要内容相关页", "主要内容页"),
}
_PERFORMANCE_ACCEPTANCE_CHECKS = (
    (r"(?:参与)?验收的?单位(?:及|和|、)人员", "验收单位及人员"),
    (r"验收的?内容", "内容"),
    (r"验收的?结论", "结论"),
    (r"验收的?(?:时间|日期)", "时间"),
)
_PERFORMANCE_PATH_ROLES = {
    "contract": {"cover", "scope", "signature", "main_content", "contract"},
    "notice": {"notice"},
    "acceptance": {"acceptance"},
    "order": {"order"},
    "user": {"user"},
    "invoice": {"invoice"},
}


def _performance_path_relation(text, paths):
    if len(paths) < 2:
        return "single"
    proof_text = re.split(r"(?:时间|日期)(?:均)?(?:以|按)", text, maxsplit=1)[0]
    proof_text = re.sub(r"[（(][^（）()]*[）)]", "", proof_text)
    mentions = sorted((match.start(), match.end()) for kind in paths
                      if (match := re.search(_PERFORMANCE_PROOF_TERMS[kind][0], proof_text)))
    contract_details = r"(?:及|和|与|以及)(?:合同)?(?:服务范围|承包范围|首页|签署页|签字页|签章页)"
    gaps = [re.sub(contract_details, "", proof_text[left[1]:right[0]]) for left, right in zip(mentions, mentions[1:])]
    alternative = bool(re.search(r"之一|任选一[项种]|任一[项种]|择一", proof_text))
    alternatives = [bool(re.search(r"或", gap)) for gap in gaps]
    combinations = [bool(re.search(r"和|及|与|并(?:须|需|提|附)", gap)) for gap in gaps]
    joint = bool(re.search(r"同时(?:提供|提交|附)|一并(?:提供|提交|附)|(?:均|一并)(?:须|需)|缺一不可", proof_text))
    if len(mentions) == len(paths):
        if not joint and not any(combinations) and (alternative or all(alternatives)):
            return "alternative"
        if not alternative and not any(alternatives) and (joint or all(combinations)):
            return "joint"
    return "unresolved"


def _performance_review_rules(package, catalog, source_ids):
    from .performance_conditions import normalize_criterion, performance_clause, requirement_rows

    rules = []
    seen_texts = set()
    for requirement in package.requirements:
        # A scoring table is one requirement carrying several independent rows.
        # Split the rows from the frozen text before normalising: normalising
        # first removes the tabs the row split depends on, and an eight-hundred
        # character table then reads as one over-long clause and is skipped.
        rows = [(label, row_text) for label, row_text in requirement_rows(requirement.text)
                if performance_clause(normalize_criterion(row_text))]
        text = normalize_criterion(requirement.text)
        if not rows or text in seen_texts:
            continue
        topic = _PERFORMANCE_RULE_TOPIC.search(text)
        scoring = (requirement.evaluation_category in {"commercial", "technical"} or requirement.category == "commercial")
        if (not topic or _PERFORMANCE_PERSON_TOPIC.search(text[:topic.end()]) or
                requirement.response_mode in {"procedure", "fixed_text"} or
                scoring and not re.search(r"(?:得|加|扣)\d*分|[0-9]+分|评分", text) or
                not scoring and requirement.category != "qualification" or
                not all(catalog["sources"][ref].kind == "tender" for ref in requirement.source_refs)):
            continue
        # A filing heading or a user-evaluation list alone cannot establish qualification.
        if re.match(r"^(?:[（(]\d+[）)]|\d+[.、])?业绩[（(]包含有效业绩证明文件汇总", text):
            continue
        paths = [kind for kind, (pattern, _) in _PERFORMANCE_PROOF_TERMS.items() if any(
            not re.search(r"(?:不接受|不认可|不得以|不可用|不含|不包括)[^，。；、]{0,10}$", text[:match.start()])
            for match in re.finditer(pattern, text))]
        conditions = re.search(r"(?:至少|不少于|不低于|每增加|每有|每项)|(?:[一二两三四五六七八九十\d]+项.*业绩)", text)
        filing_only = re.search(r"汇总|一览表|统计表", text) and not re.search(r"(?:须|应|需|必须)(?:提供|提交)", text)
        if not conditions and (not paths or filing_only):
            continue
        dates = {kind: f"{label}{match[1]}日" for kind, (pattern, label) in _PERFORMANCE_DATE_TERMS.items()
                 if (match := re.search(pattern, text))}
        seen_texts.add(text)
        rules.append({"display_id": f"YQ-{len(rules) + 1:03d}", "kind": "评分" if scoring else "资格",
                      "requirement_id": requirement.requirement_id,
                      "appendix_id": source_ids[catalog["requirement_quote_ids"][requirement.requirement_id]],
                      "source_refs": requirement.source_refs,
                      "locations": list(dict.fromkeys(_location(catalog["sources"][ref]) for ref in requirement.source_refs)),
                      "text": requirement.text, "paths": paths, "path_relation": _performance_path_relation(text, paths),
                      "dates": dates,
                      "contract_pages": [kind for kind, (pattern, _) in _PERFORMANCE_PAGE_TERMS.items()
                                         if re.search(pattern, text)],
                      "acceptance_checks": [label for pattern, label in _PERFORMANCE_ACCEPTANCE_CHECKS
                                            if re.search(pattern, text)],
                      "rows": [label for label, _ in rows] if len(rows) > 1 else []})
    return rules


def _performance_page_label(attachment, sources):
    # Use only page-specific labels on a source bound to these very image bytes.
    direct = [source for source in sources if source.sha256 == attachment.sha256 and source.path == attachment.path]
    labels = {match.strip() for source in direct for match in re.findall(
        r"(?:页面/文件角色|page_role)[：:]\s*([^|；;]+)", source.library_summary or "")}
    if not labels:
        labels = {source.title[len(attachment.title):].strip(" －—-") for source in direct
                  if source.title.startswith(attachment.title + "－") or
                  source.title.startswith(attachment.title + "—") or
                  source.title.startswith(attachment.title + " - ")}
    if not labels and not attachment.bundle_id and direct:
        labels = {source.title for source in direct}
    if len(labels) != 1:
        return "页别待核", set(), {}
    label = labels.pop()
    if re.search(r"[a-f0-9]{20,}|\.local[/\\]|[A-Za-z]:[/\\]", label, re.IGNORECASE) or len(label) > 64:
        return "页别待核", set(), {}
    if re.search(r"未提供|无.{0,4}证明|申请|缺失|说明|示例|模板|目录", label):
        return label, set(), {}
    roles = {kind for kind, (pattern, _) in _PERFORMANCE_PAGE_TERMS.items() if re.search(pattern, label)}
    roles.update(kind for kind, (pattern, _) in _PERFORMANCE_PROOF_TERMS.items() if re.search(pattern, label))
    pending = {}
    # A library label such as “合同正文首页及委托范围” names two tender pages at
    # once.  A compound label can point at the page, but it cannot by itself
    # establish that the attached image is the tender's contract cover page.
    named = [kind for kind in _PERFORMANCE_PAGE_TERMS if kind in roles]
    if len(named) > 1:
        pending = {kind: "库内页签名同时含多个页角色，需受控复核确认" for kind in named}
        roles.difference_update(named)
        if not roles:
            roles.add("contract")
    if "user" in roles:
        return label, {"user"}, pending
    if roles & {"acceptance", "notice", "order", "invoice"}:
        roles.difference_update(_PERFORMANCE_PATH_ROLES["contract"])
    elif roles.intersection(_PERFORMANCE_PAGE_TERMS) or not roles and "合同" in label:
        roles.add("contract")
    return label, roles, pending


def _present_performance_page(page):
    """Label the depicted contract page with the same role in all documents."""
    label = page["label"]
    roles = set(page["roles"])
    pending = page.get("pending_roles", {})
    if "cover" in roles or ("cover" not in pending and not re.search(_PERFORMANCE_PAGE_TERMS["cover"][0], label)):
        return page
    actual = "合同范围页" if "scope" in roles else "合同页"
    if "cover" in pending:
        note = pending["cover"] or ""
        printed = re.search(r"印刷第\s*\d+(?:\s*/\s*\d+)?\s*页", note)
        detail = f"{printed[0]}；" if printed else ""
        pending_names = "合同首页、范围页" if "scope" in pending else "合同首页"
        actual += f"（{detail}{pending_names}待核）"
    return {**page, "label": actual}


def performance_group_pages(report):
    """Each condition report uses the same mounted group and page identities."""
    record = next(iter((report or {}).values()), {})
    return {item["group_key"]: {page["page_index"]: page for page in item["pages"]}
            for item in record.get("groups", ())}


def _performance_page_check(rule, pages):
    relation = rule["path_relation"]
    steps = []
    for kind in rule["paths"]:
        if kind == "contract":
            missing = [_PERFORMANCE_PAGE_TERMS[role][1] for role in rule["contract_pages"]
                       if not any(role in page["roles"] for page in pages)]
        else:
            missing = []
        found = [str(page["page_index"]) for page in pages if set(page["roles"]) & _PERFORMANCE_PATH_ROLES[kind]]
        label = _PERFORMANCE_PROOF_TERMS[kind][1]
        if found:
            step = f"{label}第{'、'.join(found)}页"
            if missing:
                step += f"，{'、'.join(missing)}未单列，翻图核实并补缺页"
            if kind == "acceptance":
                step += "，核是否为所要求的验收文件"
                if rule["acceptance_checks"]:
                    step += "及" + "、".join(rule["acceptance_checks"])
            if date := rule["dates"].get(kind):
                step += f"，核{date}"
        else:
            action = {"alternative": "如走此路径，翻图核实并补件", "joint": "本条要求并交，翻图核实并补件",
                      "single": "依本条原文翻图核实并补件", "unresolved": "回原文核联用或择一及补件范围"}[relation]
            step = f"未定位{label}页，{action}"
            if kind == "acceptance" and any("user" in page["roles"] for page in pages):
                step += "，用户证明另列"
        steps.append(step)
    if not steps:
        return "按本条原文核对凭证和条件。"
    header = {"alternative": "按原文择一路径。", "joint": "按原文并交。", "single": "",
              "unresolved": "凭证组合回原文核对。"}[relation]
    return header + "；".join(steps) + "。"


def _performance_condition_groups(package):
    """Group the frozen attachments that can carry performance evidence."""
    from .rendering import _attachment_group, _performance_attachment

    sources = {source.source_id: source for source in package.sources}
    grouped = {}
    for attachment in package.attachments:
        if not _performance_attachment(attachment, sources):
            continue
        key = _attachment_group(attachment)
        entry = grouped.setdefault(key, {"title": attachment.title, "notes": [], "pages": [],
                                         "page_count": attachment.page_count, "source_refs": set()})
        label, roles, pending = _performance_page_label(attachment, [sources[ref] for ref in attachment.source_refs])
        entry["pages"].append({"page_index": attachment.page_index, "label": label, "roles": sorted(roles),
                               "pending_roles": pending, "source_refs": attachment.source_refs,
                               "image_sha256": attachment.sha256})
        entry["source_refs"].update(attachment.source_refs)
        entry["notes"].extend(sources[ref].library_summary or "" for ref in attachment.source_refs)
    return grouped


def _compact_key(value):
    return re.sub(r"[\s_－—\-()（）]+", "", str(value))


def _source_subject_hint(source):
    """Read the frozen parent heading of a clause (DOCX block locator only)."""
    from docx import Document
    from docx.oxml.ns import qn

    if source is None or source.path.suffix.lower() != ".docx" or not source.path.exists():
        return None
    match = re.match(r"word/document\.xml/body/block\[(\d+)\]", source.locator or "")
    if not match:
        return None
    ordinal = int(match.group(1))
    document = Document(source.path)
    body = document.element.body
    for index in range(min(ordinal, len(body)) - 1, max(-1, ordinal - 18), -1):
        block = body[index]
        if block.tag != qn("w:p"):
            continue
        text = "".join(node.text or "" for node in block.iter(qn("w:t")))
        text = re.sub(r"\s+", "", text)
        if re.match(r"^\d+(?:\.\d+)*[、.]?(?:项目经理|项目负责人)", text):
            return "project_manager"
        if re.match(r"^\d+(?:\.\d+)*[、.]?(?:人员要求|人员资格)", text) or "拟派项目经理" in text:
            return "project_manager"
        if re.match(r"^\d+(?:\.\d+)*[、.]?(?:业绩要求|资格要求)", text):
            return "company"
    return None


def _receipt_scope(section, run_identity):
    """Which verified scope a receipt section belongs to, if any.

    The N5 checkpoint file hash must match exactly.  The named run may be the
    artifact's producer or a run that inherits that same immutable artifact; a
    receipt naming any other run is rejected whole.
    """
    if section["n5_sha256"] != str(run_identity.get("n5_sha256", "")).lower():
        return None
    declared = str(section["parent_run"])
    if declared == str(run_identity.get("parent_run", "")):
        return "n5_producer"
    if declared in set(run_identity.get("scope_runs") or ()):
        return "inherited_n5_scope"
    return None


def _receipt_rejection(section, run_identity):
    """Name the identity field that failed, so a receipt can be repaired."""
    declared = str(section["parent_run"])
    known = (declared == str(run_identity.get("parent_run", ""))
             or declared in set(run_identity.get("scope_runs") or ()))
    if not known:
        return "receipt_parent_run_mismatch"
    return "receipt_n5_sha256_mismatch"


def performance_condition_report(package, material_review_report=None, field_reviews=(), *, run_identity=None):
    """Evaluate each performance clause against the same frozen proof groups.

    The report is the single judgment shared by the bid review index, the
    appendix and the operator checklist.  It never changes qualification:
    every condition keeps its own status and evidence.

    ``run_identity`` is the actual producer of the frozen N5 package
    (``{"parent_run": ..., "n5_sha256": ...}``).  A field review receipt is a
    controlled input. When an identity is supplied, its matching sections must
    identify the frozen N5 checkpoint and an authorized run. Without an identity
    (offline diagnostics) the receipt is consumed but the report records that
    the run identity was not supplied.
    """
    from .performance_conditions import (evaluate, group_facts, normalize_criterion, parse_conditions,
                                         performance_clause, summarize)
    from .material_field_review import (apply_page_roles, facts as field_facts, section_pages_bound,
                                        validate as validate_field_review)
    from .project_questions import frozen_submission_deadline

    proof = {}
    for group in (material_review_report or {}).get("proof_groups", ()):
        kind = str(group.get("proof_kind", ""))
        if kind.startswith("performance") or kind == "historical_performance_package":
            proof.setdefault(_compact_key(group.get("title", "")), group)
    attachments = _performance_condition_groups(package)
    sources = {source.source_id: source for source in package.sources}
    deadline = frozen_submission_deadline(package.requirements, sources, sections=package.sections,
                                          synthetic=package.synthetic)
    reviews, rejected = [], []
    for record in field_reviews or ():
        try:
            reviews.append(validate_field_review(record))
        except ValueError as error:
            rejected.append({"reason": "invalid_receipt", "detail": str(error)[:160]})
    identity_status = "not_supplied" if run_identity is None else "supplied"
    appointments = {fact.value for fact in package.facts
                    if re.fullmatch(r"(?:当前|本项目)拟派(?:项目)?(?:负责人|经理)", fact.label)
                    and any(sources[ref].kind == "manual_input" for ref in fact.source_refs)}
    confirmed_person = next(iter(appointments)) if len(appointments) == 1 else None
    report = {}
    from .performance_conditions import requirement_rows

    for requirement in package.requirements:
        criterion = normalize_criterion(requirement.text)
        # A scoring table is one requirement carrying several independent rows.
        # Split the rows from the frozen text before normalising: normalising
        # first removes the tabs the row split depends on, and a long table once
        # exceeded the clause limit as a whole, so both scoring rows vanished
        # from the report instead of being reported as two rows.
        if not any(performance_clause(normalize_criterion(row))
                   for _, row in requirement_rows(requirement.text)):
            continue
        if requirement.response_mode in {"procedure", "fixed_text"}:
            continue
        if not (requirement.category in {"qualification", "commercial", "scoring", "technical"} or
                requirement.evaluation_category in {"commercial", "technical"}):
            continue
        if (requirement.evaluation_category in {"commercial", "technical"} or requirement.category == "commercial") and not re.search(
                r"(?:得|加|扣)\d*分|[0-9]+分|评分", criterion):
            continue
        hint_source = next((sources[ref] for ref in requirement.source_refs
                            if ref in sources and sources[ref].kind == "tender"), None)
        parsed = parse_conditions(requirement.text, subject_hint=_source_subject_hint(hint_source))
        # Keep every clause that states an explicit condition.  Only a count
        # condition makes a project countable; amount, period and credential
        # clauses still produce their own conclusions.
        if not any(condition["kind"] in {"count", "period", "amount", "credential", "person_identity", "owner_letter"}
                   for condition in parsed["conditions"]):
            continue
        _bind_performance_references(package, requirement, parsed, sources)
        evaluations = []
        for key, entry in attachments.items():
            facts = group_facts(entry["notes"], entry["title"], entry["pages"])
            matched = proof.get(_compact_key(entry["title"]))
            if matched is not None and not facts.get("year"):
                facts = group_facts(matched.get("maintained_notes", []), entry["title"], entry["pages"])
            page_hashes = {page["image_sha256"] for page in entry["pages"]}
            group_pages = entry["pages"]
            field_review, review_note, review_scope = None, "", ""
            for review in reviews:
                for section in review["sections"]:
                    if set(section["images"]) != page_hashes:
                        continue
                    if section.get("group_title") and _compact_key(section["group_title"]) != _compact_key(entry["title"]):
                        continue
                    if run_identity is not None:
                        scope = _receipt_scope(section, run_identity)
                        if scope is None:
                            review_note = review_note or _receipt_rejection(section, run_identity)
                            continue
                    if any(sources.get(ref) is None or sources[ref].sha256 != digest
                           for digest, image in section["images"].items() for ref in image["sources"]):
                        review_note = review_note or "receipt_source_hash_mismatch"
                        continue
                    if not section_pages_bound(section, group_pages, sources):
                        review_note = review_note or "receipt_page_order_mismatch"
                        continue
                    # An authenticated but empty segment can precede a useful
                    # one in the same receipt or a subsequent receipt.
                    candidate = field_facts(review, page_hashes, section=section)
                    if candidate:
                        field_review = candidate
                        review_scope = scope if run_identity is not None else ""
                        break
                if field_review:
                    break
            pages = group_pages
            if field_review:
                facts = {**facts, **field_review}
                pages = apply_page_roles(pages, field_review.get("role_decisions") or {})
            pages = [_present_performance_page(page) for page in pages]
            result = evaluate(parsed, facts, pages, confirmed_person=confirmed_person, deadline=deadline)
            evaluations.append({"group_key": key, "title": entry["title"], "facts": facts,
                                "pages": pages,
                                "field_review": (field_review or {}).get("field_review"),
                                "field_review_scope": review_scope or None,
                                "review_status": ("authenticated" if field_review and identity_status == "supplied"
                                                  else "consumed_without_run_identity" if field_review
                                                  else review_note or "not_applied"),
                                "result": result})
        report[requirement.requirement_id] = {
            "requirement_id": requirement.requirement_id, "text": requirement.text,
            "criterion": criterion,
            "parsed": parsed, "groups": evaluations,
            "field_review_identity": identity_status,
            "field_review_rejections": rejected,
            "summary": summarize(parsed, [{"facts": item["facts"], "result": item["result"]}
                                          for item in evaluations], attached_count=len(evaluations)),
        }
    return report


def _bind_performance_references(package, requirement, parsed, sources):
    """Resolve “证明材料同…” to a frozen target clause before evaluating."""
    from copy import deepcopy
    from .performance_conditions import normalize_criterion, parse_conditions as clause_conditions, performance_clause, requirement_rows

    references = [condition for condition in parsed["conditions"] if condition["kind"] == "reference"]
    if not references:
        return
    copied_kinds = {"credential", "period", "amount", "person_identity", "owner_letter"}
    candidates = []
    for other in package.requirements:
        if (other.requirement_id == requirement.requirement_id or other.category != "qualification"
                or other.response_mode in {"procedure", "fixed_text"}
                or not any(performance_clause(normalize_criterion(text)) for _, text in requirement_rows(other.text))):
            continue
        origin = next((sources[ref] for ref in other.source_refs if sources[ref].kind == "tender"
                       and sources[ref].provenance in {"original", "synthetic"}), None)
        if origin is None:
            continue
        for target_row in clause_conditions(other.text, subject_hint=_source_subject_hint(origin))["rows"]:
            conditions = target_row["conditions"]
            subject = next(condition["params"]["subject"] for condition in conditions if condition["kind"] == "subject")
            if any(condition["kind"] == "credential" for condition in conditions):
                candidates.append((other, target_row, subject))
    for reference in references:
        row_index = reference.get("row_index", 0)
        row = next(row for row in parsed["rows"] if row["index"] == row_index)
        row_conditions = row["conditions"]
        subject = next(condition["params"]["subject"] for condition in row_conditions if condition["kind"] == "subject")
        pool = [item for item in candidates if item[2] == subject]
        cited = re.search(r"第\s*(\d+(?:\.\d+)*)\s*条", reference["source_text"])
        if cited:
            number = cited.group(1)
            pool = [item for item in pool if re.match(rf"\s*{re.escape(number)}(?![.．]\d)(?!\d)",
                                                      item[1]["original_text"])]
        if len(pool) != 1:
            reference["params"].update(resolved=False, target_requirement_id=None)
            continue
        other, target_row, _ = pool[0]
        reference["params"].update(resolved=True, target_requirement_id=other.requirement_id,
                                   target_row_index=target_row["index"], target_source_refs=list(other.source_refs),
                                   target_text=target_row["original_text"][:160])
        for condition in target_row["conditions"]:
            kind = condition["kind"]
            if kind not in copied_kinds:
                continue
            if kind == "period":
                for current in row_conditions:
                    if current["kind"] == "period" and not current["params"].get("basis_explicit"):
                        if condition["params"].get("basis_explicit"):
                            current["params"].update(basis=condition["params"]["basis"][:], basis_explicit=True)
            if any(entry["kind"] == kind and entry["params"] == condition["params"] for entry in row_conditions):
                continue
            inherited = {**deepcopy(condition), "row_index": row_index, "row": reference.get("row", ""),
                         "source_refs": list(other.source_refs),
                         "condition_id": f"{reference['condition_id']}-REF-{condition['condition_id']}"}
            row_conditions.append(inherited)
            parsed["conditions"].append(inherited)
        if not row["credential_options"]:
            row["credential_options"] = deepcopy(target_row["credential_options"])
            row["credential_relation"] = target_row["credential_relation"]


def _acceptance_checks_text(entry):
    checks = entry.get("checks") or ()
    confirmed = entry.get("confirmed_checks") or []
    pending = [label for label in checks if label not in confirmed]
    text = "、".join(checks)
    text += "；" + ("原图已确认" + "、".join(confirmed) if confirmed else "均未在原图单独确认")
    if pending:
        text += "；待核" + "、".join(pending)
    return text


def _path_item_text(entry):
    """One adopted-route item, with the acceptance checks the tender names.

    The tender's acceptance route asks for the participating unit and people,
    the content, the conclusion and the time.  They are listed here so the
    checklist carries the same four points as the appendix instead of a bare
    page number.
    """
    text = f"{entry['label']}" + (f"第{'、'.join(str(page) for page in entry['pages'])}页"
                                  if entry["pages"] else "缺")
    if entry.get("item") == "acceptance" and entry.get("checks"):
        text += "（验收四项：" + _acceptance_checks_text(entry) + "）"
    return text


def _condition_path_line(record):
    """The adopted path and its page for each group, or the doubted page role."""
    lines = []
    adopted = set()
    acceptance = {}
    multiple = len(record.get("parsed", {}).get("rows", ())) > 1
    for item in record.get("groups", ()):
        for row in item["result"]["conditions"]:
            if row["kind"] != "credential":
                continue
            detail = row.get("path_detail") or {}
            prefix = f"{row['row']}：" if multiple and row.get("row") else ""
            row_index = row.get("row_index", 0)
            if _path_verdict(row) == "采用路径":
                chosen = next((path for path in detail.get("paths", ())
                               if path["option_id"] in _path_ids(row)), None)
                if chosen:
                    adopted.add((row_index, chosen["option_id"]))
                    items = "；".join(_path_item_text(entry) for entry in chosen["items"])
                    lines.append(f"{prefix}采用路径 {chosen['option_id']}：{items}")
            else:
                pending = {entry["label"]: entry["pending_page"]
                           for path in detail.get("paths", ()) if path["option_id"] in _path_ids(row)
                           for entry in path["items"] if entry.get("pending_page")}
                if pending:
                    lines.append(prefix + "页角色待核：" + "、".join(
                        f"{label}（第{page}页现附不能直接作该页）" for label, page in pending.items()))
            # Even when the route is not complete yet, an acceptance route asks
            # for the same four points; they belong to the operator's checklist,
            # not only to the appendix.  One line per route, with the most
            # specific confirmation the reviewed images reached.
            for path in detail.get("paths", ()):
                for entry in path.get("items", ()):
                    if entry.get("item") != "acceptance" or not entry.get("checks"):
                        continue
                    key = (row_index, path["option_id"])
                    previous = acceptance.get(key)
                    if previous is None or len(entry.get("confirmed_checks") or ()) > len(
                            previous[1].get("confirmed_checks") or ()):
                        acceptance[key] = (prefix, entry)
    for key, (prefix, entry) in acceptance.items():
        if key in adopted:
            continue
        lines.append(f"{prefix}路径 {key[1]} 验收四项：{_acceptance_checks_text(entry)}")
    return "；".join(dict.fromkeys(lines))


# Short condition names for the checklist, so a two-row scoring table does not
# repeat the whole count sentence once per row.
_CONDITION_NAMES = {"subject": "业绩主体", "period": "期间", "count": "项目数", "amount": "金额",
                    "scope": "业务范围", "person_identity": "项目经理身份",
                    "owner_letter": "建设单位证明", "reference": "交叉引用", "credential": "凭证"}


def _condition_outs(record):
    """The unconfirmed conditions, named once per scoring row."""
    multi = len(record.get("summary", {}).get("rows") or ()) > 1
    order = {condition["kind"]: position
             for position, condition in enumerate(record.get("parsed", {}).get("conditions", ()))}
    found = {}
    for item in record.get("groups", ()):
        for row in item["result"]["conditions"]:
            if row["status"] not in {"conflict", "insufficient"}:
                continue
            name = _CONDITION_NAMES.get(row["kind"], row["kind"])
            if multi and row.get("row"):
                name = f"{row['row']}：{name}"
            key = (row.get("row_index", 0), order.get(row["kind"], 99), name)
            found.setdefault(key, row["status"])
    return [(status, key[2]) for key, status in sorted(found.items())]


def _summary_labels(summary):
    """One count sentence per scoring row, with the shared package count hoisted.

    The attached-package number is the same for every row of one requirement, so
    repeating it per row only lengthens the checklist without adding anything.
    """
    labels = []
    for row in summary.get("rows") or [summary]:
        text = row.get("label") or summary.get("label", "")
        text = re.sub(r"已附\s*\d+\s*包[，,；;]?\s*", "", text).strip("；; ")
        if text:
            labels.append(text)
    return list(dict.fromkeys(labels))


def _condition_action(record):
    text = ""
    outs = _condition_outs(record)
    conflicts = [name for status, name in outs if status == "conflict"]
    missing = [name for status, name in outs if status == "insufficient"]
    if conflicts:
        text += ("；" if text else "") + "冲突：" + "、".join(dict.fromkeys(conflicts))[:160]
    elif missing:
        text += ("；" if text else "") + "待核：" + "、".join(dict.fromkeys(missing))[:160]
    if path_line := _condition_path_line(record):
        text += ("；" if text else "") + path_line
    return "逐条件核对：" + text + "。"


def _receipt_state_text(action, conditions):
    """Keep receipt actions that apply to this requirement's subjects and paths."""
    documents = {document for condition in conditions if condition["kind"] == "credential"
                 for option in condition["params"]["options"] for document in option["required"]}
    manager = any(condition["kind"] == "person_identity" or
                  condition["kind"] == "subject" and condition["params"].get("subject") == "project_manager"
                  for condition in conditions)
    actions = []
    for clause in re.split(r"[。；]", action):
        clause = clause.strip()
        if not clause or clause.startswith("此项限本包"):
            continue
        if "包内未见" in clause:
            clause = "包内未见" + clause.split("包内未见", 1)[1]
        if "invoice" not in documents:
            clause = re.sub(r"(?:实际)?(?:增值税)?发票或(?=合同)", "", clause)
            if "发票" in clause:
                continue
        if "acceptance" not in documents and "验收" in clause:
            continue
        if "contract_cover" not in documents and re.search(r"合同首页|合同印刷第\s*[1一]\s*页", clause):
            continue
        if not manager and re.search(r"拟派(?:人选|经理|人员)|(?:项目)?经理|任职", clause):
            continue
        actions.append(clause.replace("现附正文首页", "现附合同页"))
    return actions


def _receipt_actions(review, scopes):
    actions = {}
    for state in review.get("states", ()):
        for label, conditions in scopes:
            for action in _receipt_state_text(state["action"], conditions):
                actions.setdefault(f"{state['label']}：{action}", []).append(label)
    return [f"{action}（{'、'.join(dict.fromkeys(labels))}）" if len(set(labels)) < len(scopes) else action
            for action, labels in actions.items()]


def _receipt_scopes(label, conditions):
    rows = {}
    for condition in conditions:
        rows.setdefault((condition.get("row_index", 0), condition.get("row", "")), []).append(condition)
    return [(f"{label} {row_label}" if len(rows) > 1 and row_label else label, items)
            for (_, row_label), items in rows.items()]


def apply_performance_condition_issues(package, report):
    """Carry the shared condition judgment into the operator issues."""
    if not report:
        return package
    issues = []
    for issue in package.issues:
        record = next((report[rid] for rid in issue.requirement_refs if rid in report), None)
        if record is None or not re.search(r"业绩|证明|适用条件", issue.title + issue.action):
            issues.append(issue)
            continue
        line = "逐条件核对：" + record["summary"].get("label", "未识别数量条件") + "。"
        reason = issue.reason if line in issue.reason else (issue.reason + " " + line).strip()
        action_line = "逐条件核对：见本清单“业绩条件结论”。"
        action = issue.action if action_line in issue.action else (issue.action + " " + action_line).strip()
        issues.append(issue.model_copy(update={"reason": reason, "action": action}))
    if all(issue is updated for issue, updated in zip(package.issues, issues)):
        return package
    return package.model_copy(update={"issues": issues})


def append_performance_condition_summary(document, report, style=None, *, table_style=None):
    """Append a requirement-ID-indexed summary to the operator checklist."""
    if not report:
        return
    from .models import DocumentStyle
    from .rendering import _format_table

    document.add_paragraph("业绩条件结论（与附录同一判断）", style or "Heading 2")
    document.add_paragraph("原图见主稿“业绩证明页索引”，逐包依据见《办理与诊断附录》业绩逐包核验。")
    table = document.add_table(rows=1, cols=3)
    for cell, text in zip(table.rows[0].cells, ("要求编号", "材料组、条件与计数", "办理事项")):
        cell.text = text
    reviews = {}
    for requirement_id, record in report.items():
        summary = record["summary"]
        labels = _summary_labels(summary)
        for item in record.get("groups", ()):
            if review := item.get("field_review"):
                group = reviews.setdefault(item["group_key"], {"title": item["title"], "review": review, "scopes": []})
                group["scopes"].extend(_receipt_scopes(requirement_id, record["parsed"]["conditions"]))
        # The counts and the row labels are already in the middle column; the
        # action column lists only what is still unconfirmed, once per row, so a
        # two-row scoring table does not print the same sentence twice.
        row = table.add_row().cells
        row[0].text = requirement_id
        counts = "；".join(dict.fromkeys(labels))
        row[1].text = counts if counts.startswith("已附") else f"已附 {summary.get('attached_count', 0)} 包；{counts}"
        row[2].text = _condition_action(record)
    _format_table(document, table, [1.5, 2.5, 4.3], table_style or DocumentStyle())
    for group in reviews.values():
        if actions := _receipt_actions(group["review"], group["scopes"]):
            title = document.add_paragraph(f"原图核验事项　{group['title']}")
            title.paragraph_format.keep_with_next = True
            for action in actions:
                document.add_paragraph(action)


def _performance_review(package, bid, catalog, source_ids, material_review_report=None, condition_report=None,
                        field_reviews=()):
    from .rendering import _attachment_group, _performance_attachment

    rules = _performance_review_rules(package, catalog, source_ids)
    conditions = condition_report if condition_report is not None else performance_condition_report(
        package, material_review_report, field_reviews)
    reviewed_pages = performance_group_pages(conditions)
    for rule in rules:
        record = conditions.get(rule["requirement_id"])
        if record:
            rule["condition_summary"] = record["summary"]
            rule["conditions"] = record["parsed"]["conditions"]
            rows = {}
            for condition in record["parsed"]["conditions"]:
                label = condition.get("row") or ""
                rows.setdefault((condition.get("row_index", 0), label), []).append(condition)
            rule["condition_rows"] = [{"row": label, "conditions": items}
                                      for (_, label), items in sorted(rows.items())]
    candidates = {}
    for attachment in package.attachments:
        candidates.setdefault(_attachment_group(attachment), []).append(attachment)
    candidates = {key: entries for key, entries in candidates.items()
                  if all(_performance_attachment(page, catalog["sources"]) for page in entries)}
    embedded = set()
    if candidates:
        image_hashes = {}
        for shape in bid.inline_shapes:
            drawing = shape._inline
            for relation in drawing.xpath(".//a:blip/@r:embed"):
                if relation not in image_hashes:
                    image_hashes[relation] = hashlib.sha256(bid.part.related_parts[relation].blob).hexdigest()
                embedded.add((image_hashes[relation], drawing.docPr.get("descr")))
    located = {}
    attachments = {page.attachment_id: page for page in package.attachments}
    for section in package.sections:
        if section.document_role != "response" or not section.render_body:
            continue
        for block in section.blocks:
            if block.kind != "attachment":
                continue
            attachment = attachments[block.attachment_id]
            key = _attachment_group(attachment)
            if key in candidates and (attachment.sha256, attachment.description) in embedded:
                located.setdefault(key, []).append((attachment, section))
    groups = []
    for key, entries in located.items():
        pages, linked, section_titles = [], set(), []
        for page, section in sorted(entries, key=lambda entry: entry[0].page_index):
            reviewed = reviewed_pages.get(key, {}).get(page.page_index)
            if reviewed is None or reviewed.get("image_sha256") != page.sha256:
                label, roles, pending = _performance_page_label(page, [catalog["sources"][ref] for ref in page.source_refs])
                reviewed = _present_performance_page({"label": label, "roles": sorted(roles), "pending_roles": pending})
            pages.append({"page_index": page.page_index, "label": reviewed["label"], "roles": reviewed["roles"],
                          "pending_roles": reviewed["pending_roles"],
                          "attachment_id": page.attachment_id, "source_refs": page.source_refs,
                          "section_id": section.section_id, "section_title": section.title})
            linked.update(page.requirement_refs)
            if section.title not in section_titles:
                section_titles.append(section.title)
        attachment, _ = entries[0]
        checks = []
        receipt, receipt_scopes = None, []
        for rule in rules:
            check = {"requirement_id": rule["requirement_id"], "rule_display_id": rule["display_id"],
                     "kind": rule["kind"], "associated": rule["requirement_id"] in linked,
                     "instruction": _performance_page_check(rule, pages)}
            record = conditions.get(rule["requirement_id"])
            if record:
                evaluated = next((item for item in record["groups"]
                                  if item["group_key"] == key), None)
                if evaluated:
                    check["conditions"] = evaluated["result"]["conditions"]
                    check["eligible"] = evaluated["result"]["eligible"]
                    check["field_review"] = evaluated.get("field_review")
                    if check["field_review"]:
                        receipt = check["field_review"]
                        receipt_scopes.extend(_receipt_scopes(rule["display_id"], record["parsed"]["conditions"]))
                    if len(record["parsed"].get("rows", ())) > 1:
                        check["instruction"] = "按本表评分行分别核对凭证、日期和适用主体。"
            checks.append(check)
        groups.append({"display_id": f"YJ-{len(groups) + 1:03d}", "group_kind": key[0], "group_id": key[1],
                       "title": attachment.title, "section_titles": section_titles,
                       "page_count": attachment.page_count, "pages": pages,
                       "checks": checks, "reviewed_fields": receipt["fields"] if receipt else [],
                       "review_actions": _receipt_actions(receipt, receipt_scopes) if receipt else []})
    return {"rules": rules, "groups": groups, "qualification_result": "not_determined"} if rules or groups else None


def _path_ids(condition):
    """The path IDs a credential conclusion actually adopted or must decide on."""
    detail = condition.get("path_detail") or {}
    if option := detail.get("selected_option_id") or detail.get("evaluated_option_id"):
        return {option}
    return {item["option_id"] for item in detail.get("paths", ())}


def _path_verdict(condition):
    detail = condition.get("path_detail") or {}
    if detail.get("selected_option_id"):
        return "采用路径"
    if detail.get("evaluated_option_id"):
        return "核对路径"
    return "待补路径"


def _write_performance_review(document, section, style):
    from .rendering import _format_table, _plain

    document.add_paragraph("业绩逐包核验", "Heading 1")
    _plain(document, "按本标段原文分别核资格与评分。页别为档案定位，须翻原图核对凭证、签署、主体、项目范围和时点，并核是否重复计项。", style)
    for rule in section["rules"]:
        locations = "；".join(rule["locations"])
        _plain(document, f"{rule['kind']} {rule['display_id']}｜{locations}｜原文 {rule['appendix_id']}",
               style, bold=True, keep_next=True)
        _plain(document, rule["text"].replace("\t", "　"), style, size=style.table_pt)
        if rule.get("condition_summary"):
            _plain(document, "逐条件核对（共用判断）　已附 " +
                   str(rule["condition_summary"].get("attached_count", 0)) + " 包；" +
                   "；".join(_summary_labels(rule["condition_summary"])), style,
                   bold=True, keep_next=True)
            condition_rows = rule.get("condition_rows") or [{"row": "", "conditions": rule.get("conditions", ())}]
            for entry in condition_rows:
                if entry["row"]:
                    _plain(document, f"评分行：{entry['row']}", style, size=style.table_pt, bold=True,
                           keep_next=True)
                for condition in entry["conditions"]:
                    _plain(document, condition["label"], style, size=style.table_pt)
    if not section["groups"]:
        _plain(document, "本次主稿未定位到已附的业绩证明组。请依原文选择待核原件。", style)
        return
    _plain(document, "按《投标文件》所列章节和证明组标题翻查。页码为组内顺序；未关联到本包的条款须先核适用性。", style, keep_next=True)
    table = document.add_table(rows=1, cols=3)
    for cell, title in zip(table.rows[0].cells, ("项目／证明组", "已附页（组内顺序）", "逐条待核")):
        cell.text = title
    for group in section["groups"]:
        group_cell, pages, action = table.add_row().cells
        section_titles = group["section_titles"]
        group_cell.text = f"{group['display_id']}　{group['title']}\n主稿 {'、'.join(section_titles)}"
        if len(group["pages"]) != group["page_count"]:
            group_cell.add_paragraph(f"定位到 {len(group['pages'])}/{group['page_count']} 页，核对其余页。")
        pages.text = "\n".join(f"{page['page_index']}/{group['page_count']}　{page['label']}" +
                               (f"（{page['section_title']}）" if len(section_titles) > 1 else "")
                               for page in group["pages"])
        for offset, check in enumerate(group["checks"]):
            paragraph = action.add_paragraph() if offset else action.paragraphs[0]
            scope = "适用待核" if not check["associated"] else "附件已关联"
            conditions = check.get("conditions", ())
            paragraph.add_run(f"{check['kind']} {check['rule_display_id']}（{scope}）")
            if not any(condition.get("path_detail") for condition in conditions):
                paragraph.add_run(f"\n{check['instruction']}")
            for condition in conditions:
                evidence = "、".join(f"第{page['page_index']}页{page['label']}" for page in condition.get("evidence", ()))
                status = condition.get("status_label", "")
                paragraph.add_run(f"\n{condition['label']}　{status}　{condition['reason']}" +
                                  (f"（{evidence}）" if evidence else ""))
                path_detail = condition.get("path_detail") or {}
                for path_item in path_detail.get("paths", ()):
                    if path_item["option_id"] not in _path_ids(condition):
                        continue
                    paragraph.add_run("\n　" + _path_verdict(condition) + " " + path_item["option_id"] + "：" + "；".join(
                        f"{item['label']}" + (f"第{'、'.join(str(page) for page in item['pages'])}页" if item["pages"]
                                              else ("待核（第%s页现附不能直接作该页）" % item["pending_page"]
                                                    if item.get("pending_page") else "缺"))
                        for item in path_item["items"]))
        if not group["checks"]:
            action.text = "待定位适用的业绩条款，按原文逐项核凭证与条件。"
    _format_table(document, table, [2.7, 2.5, 4.5], style)
    for group in section["groups"]:
        if not (group.get("reviewed_fields") or group.get("review_actions")):
            continue
        _plain(document, f"原图复核　{group['display_id']} {group['title']}", style, bold=True, keep_next=True)
        for item in group["reviewed_fields"]:
            _plain(document, f"组内第{item['page']}页　{item['label']}：{item['value']}", style, size=style.table_pt)
        for action in group["review_actions"]:
            _plain(document, action, style, size=style.table_pt)


def _layered_appendix(document, package, catalog, index, next_id, glyph_maps, source_ids, *, quotation_actions=()):
    from .rendering import RenderingError, _plain, _render_section_content, _render_table, _trace_word_position
    from .source_format_rendering import recover_review_source_tables, render_review_source_table
    from .project_identity import clean_project_name

    style = package.style
    def paragraph(text, *, bold=False, keep_next=False):
        return _plain(document, text, style, bold=bold, keep_next=keep_next)

    def heading(label, title):
        return paragraph(f"{label}　{title}", bold=True, keep_next=True)

    def provenance(row):
        if row.get("requirement_refs"):
            paragraph("要求编号　" + "、".join(row["requirement_refs"]), keep_next=True)
        quote_ids = row.get("quote_ids", ())
        if quote_ids:
            paragraph("原文索引　" + "、".join(source_ids[ident] for ident in quote_ids), keep_next=True)
        paragraph("；".join(row["locations"]))

    printed_sources = {}
    originals = defaultdict(set)
    for source in catalog["sources"].values():
        if ";" not in source.locator:
            originals[(source.path, source.sha256)].add(source.source_id)

    def catalog_quote_positions(entry):
        quote_hash = hashlib.sha256(entry["text"].encode()).hexdigest()
        positions = set()
        for ref in entry["source_refs"]:
            source = catalog["sources"][ref]
            locator, *fields = source.locator.split("; ")
            if ("quote_sha256=" + quote_hash not in fields or
                    any(field.startswith("cells=") or field.startswith("through=") and field != "through=" + locator
                        for field in fields)):
                continue
            identities = originals[(source.path, source.sha256)]
            if len(identities) == 1:
                positions.add((next(iter(identities)), locator))
        return frozenset(positions)

    def quote_anchor(key):
        previous = printed_sources.get(key)
        if previous:
            paragraph(f"同上引文 [{previous}]")
        else:
            label = f"SRC-{len(printed_sources) + 1:03d}"
            printed_sources[key] = label
            paragraph(f"[{label}]", bold=True, keep_next=True)
        return printed_sources[key], previous is None

    def slot_positions(row):
        return "、".join(f"第{slot['row']}行第{slot['column']}列" for slot in row["slots"])

    document.add_paragraph("办理与诊断附录", "Title")
    paragraph(clean_project_name(package.project.name) or package.project.name)
    if package.synthetic:
        paragraph("合成测试样本，仅用于系统验证。", keep_next=True)
    paragraph("本文件保留合同约定、程序办理及完整来源。请按主清单编号回查；附件、判定和适用条件仍需人工核对。")
    if index.get("performance_review"):
        _write_performance_review(document, index["performance_review"], style)
    if quotation_actions:
        document.add_paragraph("报价原表与采购口径回查", "Heading 1")
        for action in quotation_actions:
            heading(action.action_id, "、".join(action.destinations))
            paragraph("原件位置　" + "、".join(dict.fromkeys(_business_action_source_location(catalog["sources"][ref], action)
                                                           for ref in action.source_refs)),
                      keep_next=True)
            paragraph(action.source_requirement)
            if action.quotation_topic == "scoring_base":
                paragraph("\n".join(action.fields))
                paragraph(action.instruction)
    if index.get("platform_form_handoff"):
        document.add_paragraph("原表平台填报与签章", "Heading 1")
        for form in index["platform_form_handoff"]["forms"]:
            heading(form["display_id"], form["display_title"])
            paragraph(form["location"], keep_next=True)
            paragraph(form["action"])
            for field in form["fields"]:
                label = field["label"] or "字段名待对照"
                signature = f"（原文标明{field['seal_wording']}）" if field["seal_wording"] else ""
                label_location = f"，标签在{field['label_location']}" if field["label_location"] else ""
                paragraph(f"{label}{signature}　{field['location']}{label_location}")
    issues = [*index["issues"], *index["appendix_issues"]]
    issue_labels = {row["issue_id"]: row["appendix_id"] for row in issues}
    for title, prefix in (("合同待约定与履约提示", "C-"), ("招标程序与适用条件核对", "P-"),
                          ("办理明细与资料核验", "D-")):
        document.add_paragraph(title, "Heading 1")
        if prefix == "C-":
            paragraph("以下事项属于合同待约定或履约阶段核对。")
        selected = [row for row in issues if row["appendix_id"].startswith(prefix)]
        selected_actions = [row for row in index["actions"] if row["display_id"].startswith(prefix)]
        if not (selected or selected_actions):
            paragraph("本次未列出此类事项。")
        shared_issues = {}
        for group in _detail_groups(selected):
            for row in group:
                key = (group[0]["issue_id"], row["diagnostic_reason"], row["diagnostic_action"])
                shared_issues.setdefault(key, []).append(row)
        for group in shared_issues.values():
            row = group[0]
            shared_table = len(group) > 3 and row["slots"]
            for member in group[:1] if shared_table else group:
                heading(member["appendix_id"], row["slots"][0]["table_title"] if shared_table else member["title"])
                provenance(member)
                position = "位置　" + member["section_title"]
                if member["issue_id"] in index.get("cover_issue_ids", ()):
                    position += f"（封面） · {member['display_id']}"
                if member["slots"] and not shared_table:
                    position += f" · {member['display_id']} {slot_positions(member)}"
                paragraph(position)
                paragraph(member["diagnostic_reason"])
                paragraph(member["diagnostic_action"])
            if shared_table:
                for offset in range(0, len(group), 4):
                    entries = []
                    for member in group[offset:offset + 4]:
                        indexes = "、".join(source_ids[ident] for ident in member["quote_ids"])
                        labels = "／".join(dict.fromkeys([member["display_id"], member["appendix_id"]]))
                        entries.append(f"{labels} {slot_positions(member)}（{indexes}）")
                    paragraph("；".join(entries))
        for row in selected_actions:
            label = heading(row["display_id"], "待线下办理" if row["original_action"]["status"] == "pending_manual" else "适用条件待核")
            provenance(row)
            if row["original_action"]["source_scope_status"] != "not_applicable":
                paragraph("适用范围尚待确认。").paragraph_format.keep_with_next = True
            paragraph(row["original_action"]["instruction"])
            _trace_word_position(document, label._p, "review_action_appendix_saved_word", row["action_id"],
                                 text=(row["display_id"],), requirement_ids=row.get("requirement_refs", ()),
                                 display_id=row["display_id"], appendix_group=prefix)
    if index["findings"]:
        document.add_paragraph("高危事项与格式待核来源", "Heading 1")
        for row in index["findings"]:
            title = row["title"]
            if title.strip().rstrip("。") == row.get("quote", "").strip().rstrip("。"):
                title = _COMPACT_RISK_ACTIONS.get(row.get("risk_type"), ("招标原文核对", ""))[0]
            label = heading(row["display_id"], title)
            provenance(row)
            if row.get("ocr_review") or not row["quote"]:
                paragraph(_ocr_review_summary([row]) if row.get("ocr_review") else "请按位置核对原件图像或空栏。")
            else:
                positions = frozenset((pos.get("source_id") or pos.get("block_id"), pos["locator"])
                                      for pos in row["source_positions"] if isinstance(pos, dict) and pos.get("locator"))
                positions = positions or frozenset((ref, catalog["sources"][ref].locator) for ref in row["source_refs"])
                positions = positions or frozenset((key, tuple(row["locations"])) for key in row.get("source_block_ids", ()))
                key = (positions, row["quote"]) if positions else (row["display_id"], row["quote"])
                row["source_quote_anchor"], first = quote_anchor(key)
                if first:
                    paragraph(row["quote"])
            if row.get("key_constraints"):
                paragraph("约束　" + "、".join(row["key_constraints"]))
            if row["section_titles"]:
                paragraph("相关章节　" + "、".join(row["section_titles"]))
            paragraph(row["action"])
            if row["bucket"] == "risk":
                _trace_word_position(document, label._p, "high_risk_appendix_saved_word", row["display_id"],
                                     text=(row["display_id"],), requirement_ids=row.get("requirement_refs", ()),
                                     source_quote_anchor=row.get("source_quote_anchor"), source_refs=row["source_refs"])
    review = [section for section in package.sections if section.document_role == "review" and section.render_body]
    if review:
        document.add_paragraph("补充核对内容", "Heading 1")
        seen = set()
        for section in review:
            label = next_id()
            heading(label, _excerpt_heading(section.title, section.requirement_refs, catalog))
            quotes, refs, tables, attachments, grids = [], [], [], [], []
            for block in section.blocks:
                refs.extend(block.issue_refs)
                if block.kind == "paragraph":
                    quotes.append(catalog["quote_ids"][_body_quote(block.text)])
                elif block.kind == "list":
                    quotes.extend(catalog["quote_ids"][text] for text in block.items)
                elif block.kind == "issue":
                    refs.append(block.issue_id)
                elif block.kind == "heading":
                    paragraph(block.text, bold=True)
                elif block.kind == "attachment":
                    attachments.append(block.attachment_id)
                    _render_section_content(document, package, section.model_copy(update={"blocks": [block.model_copy(update={"issue_refs": []})],
                                                                                          "native_format": None}),
                                            seen_attachment_groups=seen)
                elif block.kind == "table":
                    tables.append(block.table.table_id)
                    rows = []
                    for row in block.table.rows:
                        values = []
                        for cell in row:
                            refs.extend(cell.issue_refs)
                            text = _BODY_MARKER.sub("", cell.text).strip()
                            labels = "、".join(issue_labels[ref] for ref in cell.issue_refs)
                            values.append(cell.model_copy(update={"issue_refs": [], "text": " ".join(filter(None, (text, labels)))}))
                        rows.append(values)
                    spec = block.table
                    original = [[_BODY_MARKER.sub("", cell.text).strip() for cell in row] for row in spec.rows]
                    if spec.header_from_columns:
                        original.insert(0, spec.columns)
                    summary = _empty_source_table_summary(original, max(int(spec.header_from_columns), spec.repeat_header_rows))
                    grids.append({"table_id": spec.table_id, "row_count": len(original),
                                  "column_count": len(spec.columns), "compacted_empty_data": bool(summary)})
                    if summary:
                        _render_blank_source_grid(document, spec.model_copy(update={"rows": rows}), style, summary)
                    else:
                        _render_table(document, spec.model_copy(update={"rows": rows}), {}, style)
            quote_ids = list(dict.fromkeys(quotes))
            ids = list(dict.fromkeys(refs))
            index["review_sections"].append({"display_id": label, "section_id": section.section_id, "title": section.title,
                   "requirement_refs": section.requirement_refs, "quote_ids": quote_ids, "issue_ids": ids,
                   "appendix_ids": [issue_labels[ident] for ident in ids], "table_ids": tables, "original_grids": grids,
                   "attachment_ids": attachments})
            if quote_ids:
                paragraph("原文索引　" + "、".join(source_ids[ident] for ident in quote_ids))
            if ids:
                paragraph("相关编号　" + "、".join(issue_labels[ident] for ident in ids))
    document.add_paragraph("原文摘录与来源定位", "Heading 1").paragraph_format.page_break_before = True
    table_cache = {}
    compositions = {}
    for row in issues:
        quote = row["source_quote"]
        components = tuple((catalog["requirements"][rid].text, tuple(catalog["requirements"][rid].source_refs))
                           for rid in row["requirement_refs"])
        if "\t" in quote and len(components) > 1 and "；".join(text for text, _ in components) == quote:
            compositions.setdefault(quote, set()).add(components)
    for entry in catalog["entries"]:
        ident = entry["display_id"]
        entry["appendix_id"] = source_ids[ident]
        heading(source_ids[ident], ident)
        paragraph("；".join(entry["locations"]), keep_next=True)
        options = {"glyph_maps": glyph_maps} if glyph_maps is not None else {}
        items = compositions.get(entry["text"], ())
        if len(items) == 1:
            options["issue_components"] = next(iter(items))
        layout = recover_review_source_tables(entry["text"], entry["source_refs"], catalog["sources"], table_cache, **options)
        if layout["status"] == "failed":
            raise RenderingError("REVIEW_SOURCE_TABLE_SOURCE_VALIDATION_FAILED")
        index["source_quote_layout"].append({"display_id": ident, "appendix_id": source_ids[ident], **layout})
        key = (catalog_quote_positions(entry), entry["text"])
        if key in printed_sources and not layout["proofs"]:
            entry["source_quote_anchor"], _ = quote_anchor(key)
            continue
        for fragment in layout["fragments"]:
            if fragment["kind"] == "table":
                proof = fragment["proof"]
                grid = "\n".join("\t".join(row) for row in fragment["rows"])
                key = (proof["native_source_id"], proof["source_sha256"], proof["locator"],
                       tuple(proof["source_rows"]), grid)
                fragment["source_quote_anchor"], first = quote_anchor(key)
                if first:
                    render_review_source_table(document, fragment, style)
            elif fragment["text"].strip():
                if fragment.get("layout_status") == "unsupported":
                    paragraph("以下片段保留完整原文。表格列及合并关系待回原件核对。", bold=True)
                paragraph(fragment["text"])


def _platform_form_position(locator):
    position = _locator_position(locator.split("/row[", 1)[0])
    note = re.match(r"word/(footnotes|endnotes|comments)\.xml/note\[(\d+)\]", locator)
    if note:
        part = {"footnotes": "脚注", "endnotes": "尾注", "comments": "批注"}[note[1]]
        position = f"{part}{note[2]} {position}"
    tokens = re.findall(r"/(row|cell|nested-table|paragraph|field)\[(\d+)\]", locator)
    nouns = {"row": "行", "cell": "列", "nested-table": "内表", "paragraph": "段", "field": "填报位"}
    return position + "".join(f" 第{int(number) + 1}{nouns[token]}" for token, number in tokens)


def _platform_label_position(field):
    label = field["label_locator"]
    if label is None:
        return None
    paragraph = field["locator"].rsplit("/field[", 1)[0]
    if label == paragraph:
        return "本段"
    cell = re.fullmatch(r"(.*/row\[\d+\])/cell\[(\d+)\]", label)
    if cell and paragraph.startswith(cell[1] + "/cell["):
        return f"同一行第{int(cell[2]) + 1}列"
    return _platform_form_position(label)


def _platform_form_review(package, report, actions):
    """Authenticate the N3 handoff against the N5 originals before display."""
    from .rendering import RenderingError

    if report is None:
        return None
    payload = {key: value for key, value in report.items() if key != "report_sha256"}
    if (payload.get("schema_version") != "platform-form-handoff-v1" or
            payload.get("status") != "pending_platform_input" or digest(payload) != report.get("report_sha256")):
        raise RenderingError("PLATFORM_FORM_REPORT_INVALID")
    sources = {source.source_id: source for source in package.sources}
    start = sum(item["display_id"].startswith("P-") for item in actions)
    forms = []
    for number, form in enumerate(payload["forms"], start + 1):
        source = sources.get(form["source_id"])
        if (source is None or source.kind != "tender" or source.provenance != "original" or
                source.sha256 != form["source_sha256"]):
            raise RenderingError("PLATFORM_FORM_SOURCE_MISMATCH")
        fields = [{**field, "location": _platform_form_position(field["locator"]),
                   "label_location": _platform_label_position(field)}
                  for field in form["fields"]]
        labels = list(dict.fromkeys(field["label"] for field in fields if field["label"]))
        seals = list(dict.fromkeys(field["seal_wording"] for field in fields if field["seal_wording"]))
        action = "取得招标原模板。PDF 内嵌模板可在本项目“招标文件原件”的“PDF 内嵌附件”下载。按本次投标编制工具或招标原件核对并填报。"
        if seals:
            action += "按原文核对并办理" + "、".join(seals) + "。"
        action += "在编制工具中核对本次适用范围和上传位置。" if form["title"] else "请核对原件表式及字段归属。"
        display_title = f"《{form['title']}》" if form["title"] else "原件表式归属待核"
        position = _platform_form_position(form["heading_locator"]) if form["heading_locator"] else fields[0]["location"]
        forms.append({**form, "display_id": f"P-{number:03d}", "action": action, "labels": labels, "fields": fields,
                      "display_title": display_title, "location": _source_title(source) + " " + position})
    return {"schema_version": "platform-form-handoff-index-v1", "status": payload["status"],
            "planning_report_sha256": report["report_sha256"], "forms": forms}


def render_layered_review(package, bid, *, material_review_report=None, material_field_review=(), glyph_maps=None, high_risk_findings=(),
                          audit_scope_status="not_run", format_findings=(), executive_front=False,
                          platform_form_handoff=None, business_actions=(), field_review_identity=None, condition_report=None):
    from .operator_summary import build_layered_summary
    from .rendering import _base_document, _geometry, _page_furniture, _typeface

    body_ids = _body_issue_ids(bid, package)
    cover_ids = getattr(bid.part, "_companion_cover_issue_ids", frozenset()) - body_ids
    catalog = task_list_catalog(package, include_source_contexts=True)
    report = material_review_report or {}
    details, appendix_issues, actions, next_id = _layered_rows(package, catalog, body_ids | cover_ids, report)
    sections = {section.section_id: section for section in package.sections}
    findings = [*_layered_findings(high_risk_findings, "risk", "G", catalog, sections),
                *_layered_findings(format_findings, "format", "F", catalog, sections)]
    format_groups = _front_format_groups(findings, by_action=executive_front)
    summary = build_layered_summary(package, catalog, details, appendix_issues, actions, findings)
    platform_forms = _platform_form_review(package, platform_form_handoff, actions)
    if platform_forms:
        format_section = next(group for group in summary["sections"] if group["key"] == "format")
        for form in platform_forms["forms"]:
            fields = "原表字段 " + _brief("、".join(form["labels"]), 48) + "。" if form["labels"] else "字段名称待对照。"
            title = form["display_title"] + "填报待核" if form["title"] else form["display_title"]
            format_section["items"].append({"title": title, "display_ids": [form["display_id"]],
                                            "contact": "标书经办人", "next_steps": [fields, form["action"]],
                                            "destinations": [form["location"], "《办理与诊断附录》原表平台填报与签章"],
                                            "platform_form_handoff": True})
    summary["audit_scope_status"] = audit_scope_status
    risk_groups = _front_risk_groups(summary["sections"][0]["items"])
    index = {"mode": "layered", "schema_version": "review-document-index-v2", "operator_summary": summary,
             "body_issue_ids": [row["issue_id"] for row in details if row["issue_id"] in body_ids], "issues": details,
             "appendix_issues": appendix_issues, "actions": actions, "findings": findings,
             "front_risk_groups": [[member["display_id"] for row in group
                                    for member in row.get("related_findings", [row])] for group in risk_groups],
             "front_format_groups": [[row["display_id"] for row in group] for group in format_groups],
             "detail_groups": [], "requirement_quote_ids": catalog["requirement_quote_ids"],
             "requirements": [item.model_dump(mode="json") for item in package.requirements],
             "source_index": [source.model_dump(mode="json") for source in package.sources],
             "source_quotes": catalog["entries"], "review_sections": [], "source_quote_layout": [],
             "material_review_report": report}
    if cover_ids:
        index["cover_issue_ids"] = sorted(cover_ids)
    if platform_forms:
        index["platform_form_handoff"] = platform_forms
    main = _base_document(package, "投标待补清单")
    appendix = _base_document(package, "办理与诊断附录")
    for document in (main, appendix):
        title = document.styles["Title"]
        _typeface(title._element.get_or_add_rPr(), package.style.font_family, 24)
        title.paragraph_format.space_after = Pt(8)
        _page_furniture(document.sections[0], package.style, numbered=True, start=1)
    source_ids = {entry["display_id"]: next_id() for entry in catalog["entries"]}
    if condition_report is None:
        condition_report = performance_condition_report(package, report, material_field_review,
                                                        run_identity=field_review_identity)
    performance_review = _performance_review(package, bid, catalog, source_ids,
                                             material_review_report=report,
                                             condition_report=condition_report,
                                             field_reviews=material_field_review)
    index["performance_condition_report"] = {
        rid: {"summary": record["summary"], "identity": record.get("field_review_identity"),
              "rejections": record.get("field_review_rejections", [])}
        for rid, record in condition_report.items()}
    if performance_review:
        index["performance_review"] = performance_review
    front = main.sections[0]
    front.top_margin = min(front.top_margin, max(Cm(1.8), front.header_distance + Cm(0.3)))
    front.bottom_margin = min(front.bottom_margin, max(Cm(2.25), front.footer_distance + Cm(0.5)))
    bookmarks = _layered_front(main, package, summary, risk_groups, format_groups, source_ids,
                               executive_front=executive_front, performance_review=performance_review,
                               business_actions=business_actions)
    detail_page = main.add_section(WD_SECTION_START.NEW_PAGE)
    separator = main.paragraphs[-1].paragraph_format
    separator.space_before = separator.space_after = Pt(0)
    separator.line_spacing = Pt(1)
    _geometry(detail_page, package.style)
    _page_furniture(detail_page, package.style, numbered=True)
    _layered_details(main, package, _detail_groups(details), bookmarks, index["detail_groups"], cover_issue_ids=cover_ids)
    _layered_appendix(appendix, package, catalog, index, next_id, glyph_maps, source_ids,
                      quotation_actions=tuple(action for action in business_actions if action.quotation_topic))
    return main, appendix, index


