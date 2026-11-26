"""Source-preserving dispositions for a readable tender with unresolved structure."""
from __future__ import annotations


CORRUPT_FORMAT_FINDINGS = frozenset({
    "format_anchor_is_page_footer", "requirement_anchor_is_page_footer",
    "reviewed_format_source_mismatch", "reviewed_letter_continuation_mismatch",
    "reviewed_format_scope_mismatch", "reviewed_format_source_incomplete",
    "prescribed_cover_source_incomplete",
})


def format_review_findings(errors, blocks, requirements, formats, windows):
    """Resolve each finding to frozen N1 locations without choosing a disputed owner."""
    requirements = {item["requirement_id"]: item for item in requirements}
    formats = {item["format_id"]: item for item in formats}
    windows = {item["window_id"]: item for item in windows}
    findings = []
    seen = set()
    for row in errors:
        rid = row.get("requirement_id")
        format_ids = list(dict.fromkeys([*row.get("format_ids", []), *([row["format_id"]] if row.get("format_id") else [])]))
        citations = row.get("citations") or ([row["citation"]] if row.get("citation") else [])
        if not citations and rid in requirements:
            citations = requirements[rid]["citations"]
        ids = {key for key in [row.get("block_id"), *row.get("block_ids", []), *row.get("instruction_block_ids", [])]
               if key in blocks}
        ids.update(key for citation in citations for key in (citation.get("block_ids") or [citation["block_id"]]) if key in blocks)
        if not ids and row.get("window_id") in windows:
            ids.update(block["block_id"] for block in windows[row["window_id"]]["blocks"])
        candidates = [{"format_id": key, "title": formats[key]["title"],
                       "block_id": formats[key]["citation"]["block_id"],
                       "locator": formats[key]["citation"]["locator"]} for key in format_ids if key in formats]
        if not ids:
            ids.update(candidate["block_id"] for candidate in candidates)
        ids = sorted(ids, key=lambda key: blocks[key]["ordinal"])
        basis = (row["reason"], rid, tuple(ids), tuple(format_ids))
        if basis in seen:
            continue
        seen.add(basis)
        locations = [{field: blocks[key].get(field) for field in ("block_id", "source_id", "locator", "page", "kind", "text", "image_ref")}
                     for key in ids]
        findings.append({"finding_id": f"F-{len(findings) + 1:03d}", "reason": row["reason"], "status": "needs_human_confirm",
                         "title": "对应表式待确认" if rid else "格式归属与原文结构待确认",
                         "action": "对照招标原件和候选章节核对所属表式、原有填槽及证明位置。",
                         "requirement_refs": [rid] if rid else [], "section_ids": [], "source_refs": [],
                         "source_block_ids": ids, "locations": locations, "candidates": candidates,
                         "quote": "\n".join(location["text"] for location in locations if location["text"].strip())})
    return findings


def unowned_format_groups(findings, owned, blocks):
    """Keep contiguous orphaned material in source order and within a document."""
    orphaned = {key for item in findings if item["reason"] in {
        "unassigned_format_block", "unextracted_format_heading", "document_map_unmapped_format_block",
        "format_content_outside_structural_boundary", "unread_editable_format_image",
        "self_authored_commitment_scope_unresolved", "format_region_has_no_grounded_chapter",
        "unresolved_source_review",
    } for key in item["source_block_ids"] if key not in owned}
    groups = []
    for key in sorted(orphaned, key=lambda key: blocks[key]["ordinal"]):
        block = blocks[key]
        previous = groups[-1][-1] if groups else None
        if (previous is None or blocks[previous]["source_id"] != block["source_id"] or
                blocks[previous]["ordinal"] + 1 != block["ordinal"]):
            groups.append([])
        groups[-1].append(key)
    return groups
