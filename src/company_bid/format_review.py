"""Source-preserving dispositions for a readable tender with unresolved structure."""
from __future__ import annotations


CORRUPT_FORMAT_FINDINGS = frozenset({
    "format_anchor_is_page_footer", "requirement_anchor_is_page_footer",
    "reviewed_format_source_mismatch", "reviewed_letter_continuation_mismatch",
    "reviewed_format_scope_mismatch", "reviewed_format_source_incomplete",
    "prescribed_cover_source_incomplete",
})

READABLE_CONTRACT_REVIEW = frozenset({
    "contract_scope_not_proven", "contract_review_scope_or_reading_not_proven",
    "contract_review_source_or_boundary_not_proven", "contract_pending_source_overlaps_technical_or_writing",
    "derived_source_span_not_proven", "contract_review_complete_source_not_proven",
})

READABLE_COVER_OMISSION = "prescribed_cover_extraction_omitted"
OCR_REVIEW = "source_image_ocr_review"

_OCR_WARNINGS = {"ocr_local_image_degraded": "LOCAL_IMAGE_OCR_UNCONFIRMED",
                 "ocr_page_non_text_degraded": "PAGE_OCR_NON_TEXT_UNCONFIRMED"}


def ocr_review_findings(documents, *, offset):
    """Collect confirmed reader dispositions without interpreting image contents."""
    findings = []
    for document in documents:
        if document["role"] not in {"tender", "project_supplement"}:
            continue
        source_id = document["source_id"]
        pages = {}
        for unit in document["units"]:
            coverage = unit["coverage"]
            if (coverage["status"] not in {"read", "empty"} or
                    any(coverage.get(key) for key in ("unread_objects", "unmapped_glyphs", "error_code"))):
                continue
            warnings = set(coverage.get("warnings", []))
            for change in coverage.get("transformations", []):
                kind, locator, error = (change.get(key) for key in ("kind", "locator", "error_code"))
                if (kind not in _OCR_WARNINGS or change.get("disposition") != "needs_human_source_check" or
                        not isinstance(locator, str) or not isinstance(error, str) or
                        not (locator == unit["locator"] or locator.startswith(unit["locator"] + "/")) or
                        f"{_OCR_WARNINGS[kind]}:{locator}:{error}" not in warnings):
                    continue
                page = unit.get("page")
                pages.setdefault(page, {}).setdefault((kind, locator), {
                    "source_id": source_id, "unit_id": unit["unit_id"], "page": page, "locator": locator,
                    "warning": _OCR_WARNINGS[kind], "error_code": error})
        for page, by_object in pages.items():
            locations = list(by_object.values())
            findings.append({"finding_id": f"F-{offset + len(findings) + 1:03d}", "reason": OCR_REVIEW,
                             "status": "needs_human_confirm", "title": "原件图像内容待核",
                             "action": "请人工对照原件核对。", "quote": "", "source_refs": [source_id],
                             "locations": locations, "ocr_review": {"source_id": source_id, "page": page,
                                 "local_image_count": sum(kind == "ocr_local_image_degraded" for kind, _ in by_object),
                                 "non_text_page_count": int(any(kind == "ocr_page_non_text_degraded" for kind, _ in by_object))}})
    return findings


def format_review_findings(errors, blocks, requirements, formats, windows, *, safe_skips=None):
    """Resolve each finding to frozen N1 locations without choosing a disputed owner."""
    requirements = {item["requirement_id"]: item for item in requirements}
    formats = {item["format_id"]: item for item in formats}
    windows = {item["window_id"]: item for item in windows}
    safe_skips = safe_skips or {}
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
        if ids and not ids.difference(safe_skips):
            continue
        ids.difference_update(safe_skips)
        candidates = [candidate for candidate in candidates if candidate["block_id"] not in safe_skips]
        ids = sorted(ids, key=lambda key: blocks[key]["ordinal"])
        candidate_review = row.get("candidate_source_review_pending") is True
        basis = (row["reason"], rid, tuple(ids), tuple(format_ids), candidate_review)
        if basis in seen:
            continue
        seen.add(basis)
        locations = [{field: blocks[key].get(field) for field in ("block_id", "source_id", "locator", "page", "kind", "text", "image_ref")}
                     for key in ids]
        title, action = ("对应表式待确认" if rid else "格式归属与原文结构待确认",
                         "对照招标原件和候选章节核对所属表式、原有填槽及证明位置。")
        if row["reason"] in READABLE_CONTRACT_REVIEW:
            title, action = "合同原文范围待核", "对照合同原件核对条款范围、待约定字段及适用条款。"
        elif row["reason"] == "ungrounded_label_review":
            title, action = "证明或字段检索词待核", "对照条款原文确认字段或证明名称，再核对资料。"
        elif row["reason"] == "qualification_source_review":
            title, action = "资格条件原文待复核", "对照原件核对资格条件及相应的响应或证明位置。"
        elif row["reason"] == READABLE_COVER_OMISSION:
            title, action = "指定封面格式待核", "按原件核对封面版式、填写项与签章位置。"
        budget_review = row["reason"] == "unresolved_source_review" and row.get("input_budget_reason") == "request_input_budget_limit"
        if budget_review:
            title, action = "原文超出单次提取容量，待人工核对", "对照完整原文确认要求、适用条件及响应位置。"
        if candidate_review:
            title, action = "原文要求与响应位置待核", "对照完整原文核对适用条件，并确认正文、表格或证明落点。"
        findings.append({"finding_id": f"F-{len(findings) + 1:03d}", "reason": row["reason"], "status": "needs_human_confirm",
                         "title": title, "action": action,
                         "requirement_refs": [rid] if rid else [], "section_ids": [], "source_refs": [],
                         "source_block_ids": ids, "locations": locations, "candidates": candidates,
                         **({"input_budget_reason": row["input_budget_reason"]} if budget_review else {}),
                         **({"candidate_source_review_pending": True} if candidate_review else {}),
                         "quote": "\n".join(location["text"] for location in locations if location["text"].strip())})
    return findings


def is_orphan_finding(item):
    return item["reason"] in {
        "unassigned_format_block", "unextracted_format_heading", "document_map_unmapped_format_block",
        "format_content_outside_structural_boundary", "unread_editable_format_image",
        "self_authored_commitment_scope_unresolved", "format_region_has_no_grounded_chapter",
        "unresolved_source_review", "heading_only_constraint_review", READABLE_COVER_OMISSION,
    } and item.get("input_budget_reason") != "request_input_budget_limit" and not item.get("candidate_source_review_pending")


def unowned_format_groups(findings, owned, blocks, *, safe_skips=None):
    """Keep contiguous orphaned material in source order and within a document."""
    orphaned = {key for item in findings if is_orphan_finding(item)
        for key in item["source_block_ids"] if key not in owned and key not in (safe_skips or {})}
    groups = []
    for key in sorted(orphaned, key=lambda key: blocks[key]["ordinal"]):
        block = blocks[key]
        previous = groups[-1][-1] if groups else None
        if (previous is None or blocks[previous]["source_id"] != block["source_id"] or
                blocks[previous]["ordinal"] + 1 != block["ordinal"]):
            groups.append([])
        groups[-1].append(key)
    return groups


def retain_unplaced_findings(findings, placed):
    """Keep independent findings and the unplaced side of a mixed finding."""
    for item in findings:
        if not is_orphan_finding(item) or item["requirement_refs"] or not placed.intersection(item["source_block_ids"]):
            yield item
            continue
        ids = [key for key in item["source_block_ids"] if key not in placed]
        if ids:
            locations = [location for location in item["locations"] if location["block_id"] in ids]
            yield {**item, "source_block_ids": ids, "locations": locations,
                   "quote": "\n".join(location["text"] for location in locations if location["text"].strip())}
