"""Use verified structural ranges without using their labels as tender facts."""
from collections import defaultdict


def window_map_context(window, document_map, blocks):
    ids = {item["block_id"] for item in window["blocks"]}
    if not ids:
        return {}
    low = min(blocks[key]["ordinal"] for key in ids)
    high = max(blocks[key]["ordinal"] for key in ids)

    def intersect(item):
        start, end = blocks[item["start_block_id"]], blocks[item["end_block_id"]]
        return start["source_id"] == window["source_id"] and start["ordinal"] <= high and end["ordinal"] >= low

    return {
        "zones": [{key: item[key] for key in ("zone_role", "start_block_id", "end_block_id")}
                  for item in document_map["document_zones"] if intersect(item)],
        "format_sections": [{**{key: item[key] for key in ("section_key", "format_role", "title_block_id")},
                             "title": blocks[item["title_block_id"]]["text"]}
                            for item in document_map["format_sections"] if intersect(item)],
        "illustration_blocks": [row for row in document_map["illustration_blocks"] if row["block_id"] in ids],
        "table_note_bindings": [row for row in document_map["table_note_bindings"] if row["table_block_id"] in ids
                                or ids.intersection(row["note_block_ids"])],
    }


def add_map_format_sections(document_map, planned, ledger, blocks, requirements, make_citation, identity):
    """Accept new format scopes only where they do not take over an existing source shape."""
    keys_by_section = defaultdict(list)
    for row in document_map["format_block_assignments"]:
        keys_by_section[row["section_key"]].append(row["block_id"])
    owners = {key: chapter for chapter in planned
              for key in [chapter["citation"]["block_id"], *chapter["content_block_ids"]]}
    ledger_by_id = {entry["block_id"]: entry for entry in ledger}
    reserved = {entry["block_id"] for entry in ledger if entry["status"] == "prescribed_cover_pending_review"}
    illustration_ids = {row["block_id"] for row in document_map["illustration_blocks"]}
    illustration_ids.update(key for key, block in blocks.items() if block.get("illustration_source_use"))
    targets = {}
    notes = defaultdict(list)
    for binding in document_map["table_note_bindings"]:
        notes[binding["table_block_id"]].extend(binding["note_block_ids"])
    for mapped in document_map["format_sections"]:
        role = mapped["format_role"]
        anchor = mapped["title_block_id"]
        if mapped["reading_incomplete"] or anchor in illustration_ids:
            continue
        if anchor in owners:
            chapter = owners[anchor]
            if chapter["citation"]["block_id"] == anchor:
                targets[mapped["section_key"]] = chapter["format_id"]
                has_table = any(blocks[key]["kind"] == "table" for key in chapter["content_block_ids"])
                if not has_table or role == "prescribed_form_table":
                    chapter["document_map_role"] = role
                    chapter["document_map_allows_writing"] = mapped["allows_free_technical_writing"]
            continue
        keys = sorted(set([anchor, *keys_by_section[mapped["section_key"]]]) - illustration_ids,
                      key=lambda key: blocks[key]["ordinal"])
        if any(key in owners or key in reserved for key in keys):
            continue
        if role in {"instruction_or_composition", "illustration_example"}:
            # Existing structural guards or the source review section retain these
            # blocks. They do not become a bidder statement or response template.
            continue
        title = blocks[anchor]["text"].strip()
        if not title or blocks[anchor]["kind"] != "paragraph" or len(title) > 120:
            continue
        if role == "prescribed_form_table" and not any(blocks[key]["kind"] == "table" for key in keys):
            continue
        if role == "prescribed_letter" and not any(blocks[key]["kind"] == "paragraph" and
                key != anchor and blocks[key]["text"].strip() for key in keys):
            continue
        if role in {"self_authored_commitment", "evidence_paste_area", "self_drafted_technical"} and any(
                blocks[key]["kind"] == "table" for key in keys):
            continue
        refs = [item["requirement_id"] for item in requirements if
                any(set(citation.get("block_ids") or [citation["block_id"]]).intersection(keys) for citation in item["citations"])
                and (role != "self_drafted_technical" or item["response_mode"] == "writing")
                and (role != "evidence_paste_area" or item["response_mode"] == "attachment")]
        format_id = identity("MAP-FORM-", [anchor, keys])
        chapter = {"format_id": format_id, "title": title, "level": 2 if mapped["parent_section_key"] else 1,
                   "citation": make_citation(blocks[anchor]), "content_block_ids": keys,
                   "status": "prescribed" if role in {"prescribed_form_table", "prescribed_letter"} else "not_prescribed",
                   "requirement_refs": refs, "document_map_role": role, "document_map_section_key": mapped["section_key"],
                   "document_map_allows_writing": mapped["allows_free_technical_writing"]}
        targets[mapped["section_key"]] = format_id
        planned.append(chapter)
        for key in keys:
            block = blocks[key]
            owners[key] = chapter
            if key not in ledger_by_id:
                ledger_by_id[key] = {"source_id": block["source_id"], "block_id": key, "locator": block["locator"], "kind": block["kind"]}
                ledger.append(ledger_by_id[key])
            ledger_by_id[key].update(status="chapter_boundary" if key == anchor else "document_map_content",
                                     format_id=format_id)
        for table_id in keys:
            for note in notes[table_id]:
                if note in ledger_by_id and note in keys:
                    ledger_by_id[note]["document_map_note_for"] = table_id
    return targets, owners
