"""Project independently reviewed personnel clauses onto authenticated N3 citations."""
from collections import defaultdict

from .personnel_role_scope import qualification_role_review
from .source_item_review import _citation_ranges, _covers, _eligible, _ids, _key, _unresolved
from .storage import digest


def _native_text(source_id, refs, blocks):
    fragments = []
    for ref in refs:
        block = blocks.get(ref["block_id"])
        if (not block or block["source_id"] != source_id or block.get("page") != ref["page"]
                or block.get("origin") != "native" or block.get("illustration_source_use") or block.get("read_disposition")):
            return None
        value = block["text"]
        if "row" in ref:
            row, col = ref["row"], ref["col"]
            if (block["kind"] != "table" or not 0 <= row < len(block["rows"])
                    or not 0 <= col < len(block["rows"][row])):
                return None
            value = block["rows"][row][col]
        start, end = ref.get("start_char"), ref.get("end_char")
        if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start < end <= len(value):
            return None
        fragments.append(value[start:end])
    return "\n".join(fragments)


def build_personnel_source_items(review, native_blocks, scoped_source, requirements):
    scope_reviews = {item["item_id"]: notice for item in review["items"]
                     if (notice := qualification_role_review(item))}
    items = [item for item in review["items"] if item.get("subject") or item["item_id"] in scope_reviews]
    needed = {ref["block_id"] for item in items for field in ("refs", "condition_refs")
              for ref in item.get(field, [])}
    index = defaultdict(list)
    for req in requirements:
        for cite in req["citations"]:
            if needed.isdisjoint(_ids(cite)) or any(native_blocks[b]["source_id"] != cite["source_id"] for b in _ids(cite)):
                continue
            for key, interval in _citation_ranges(cite, native_blocks).items():
                index[key].append((req, cite, interval))

    def bindings(item, refs, permitted):
        hits, citations = defaultdict(list), {}
        for ref in refs:
            key = _key(ref)
            for req, cite, span in index[key]:
                if (permitted(req) and cite["source_id"] == item["source_id"]
                        and span[0] < ref["end_char"] and ref["start_char"] < span[1]):
                    hits[key].append((req, span))
                    citations[req["requirement_id"], digest(cite)] = cite
        if not _covers(refs, hits):
            return [], []
        ids = list(dict.fromkeys(rid for rid, _ in sorted(citations)))
        sources = list(dict.fromkeys(scoped_source(citations[key]) for key in sorted(citations)))
        return ids, sources

    projected = []
    for item in items:
        source_id, refs = item["source_id"], item["refs"]
        conditions = item.get("condition_refs", [])
        allowed = set(item["requirement_ids"])
        if item["kind"] == "qualification_note" and item["source_status"] == "other_use_only":
            allowed.update(row["requirement_id"] for row in item["other_routes"]
                           if row["category"] == "fixed_table" and row["response_mode"] == "table")
        ids, sources, condition_sources = [], [], []
        scope_review = scope_reviews.get(item["item_id"])
        exact = _native_text(source_id, refs, native_blocks) == item["text"]
        safe = not _unresolved(item) and item["role_scope_status"] in {"matched", "not_reported"} and exact
        if safe and item["source_status"] in {"covered", "other_use_only"}:
            ids, sources = bindings(item, refs, lambda req: req["requirement_id"] in allowed)
        if scope_review and exact:
            ids, sources = bindings(item, refs, lambda req: req["requirement_id"] in item["source_links"])
        if safe and conditions and _native_text(source_id, conditions, native_blocks) == item.get("condition"):
            _, condition_sources = bindings(item, conditions, lambda req: _eligible(item, req))
        # Missing context remains visible to the qualification reviewer. Other
        # handlers must never turn a partial or unresolved fragment into a duty.
        if item["kind"] != "qualification" and (not sources or item["context_status"] == "partially_or_not_cited"):
            continue
        projected.append({
            "item_id": item["item_id"], "kind": item["kind"], "source_id": source_id,
            "subject": item["subject"], "subjects": item.get("subjects", [item["subject"]]),
            "section": item.get("section", ""), "text": item["text"], "condition": item.get("condition"),
            "requirement_ids": ids, "source_refs": sources, "condition_refs": condition_sources,
            "native_refs": refs, "native_condition_refs": conditions,
            "span_id": digest([source_id, refs]), "condition_span_id": digest([source_id, conditions]) if conditions else "",
            "source_status": item["source_status"], "context_status": item["context_status"],
            "role_scope_status": item["role_scope_status"],
            **({"role_review": scope_review} if scope_review and exact else {}),
        })
    return projected


def personnel_issue_content(route, item, attachments):
    by_id = {row["attachment_id"]: row for row in attachments}
    pages = list(dict.fromkeys(str(ref["page"]) for ref in item["native_refs"] if ref.get("page") is not None))
    location = "第 " + "、".join(pages) + " 页" if pages else ""
    reason = "招标原文" + location + "：" + item["text"]
    action = route["action"]
    for candidate in route["candidates"]:
        ids = candidate["attachment_ids"]
        placed = [aid for aid in ids if aid in by_id]
        action += (f" {candidate['person_name']}的{candidate['certificate_label']}候选原件"
                   f"（{candidate['evidence_ref']}，附件 {', '.join(ids)}）待核。")
        if placed:
            sections = list(dict.fromkeys(by_id[aid]["section_id"] for aid in placed))
            action += "已附页见 " + "、".join(sections) + "。"
    severity = "missing" if route["kind"] == "personnel_roster" and not route["candidates"] else "warning"
    return reason, action, severity


def personnel_scope_notices(items):
    return [{"item_id": item["item_id"], "kind": "role_scope_review", "title": item["role_review"]["title"],
             "action": item["role_review"]["reason"], "requirement_ids": item["requirement_ids"],
             "source_refs": item["source_refs"], "native_refs": item["native_refs"], "roles": item["role_review"]["roles"],
             "source_text": item["text"], "candidates": []}
            for item in items if item.get("role_review")]


def register_personnel_proof_issues(routes, items, sections, tables, attachments, issues, issue,
                                   *, create_pending_section=None):
    by_id = {row["item_id"]: row for row in items}
    pending = None
    for route in routes:
        locations = defaultdict(list)
        original_locations = {}
        for rid in route["requirement_ids"]:
            owners = [s for s in sections if s.get("render_body", True) and rid in s["requirement_refs"]]
            if pending is not None:
                owners = [section for section in owners if section is not pending]
            if not owners:
                if create_pending_section is None:
                    if route["kind"] == "role_scope_review":
                        route.setdefault("unplaced_requirement_ids", []).append(rid)
                        continue
                    raise ValueError("PERSONNEL_PROOF_SECTION_MISSING")
                route.setdefault("unplaced_requirement_ids", []).append(rid)
                originals = [s for s in sections if s is not pending and rid in s["requirement_refs"]]
                original_locations[rid] = [s["section_id"] for s in originals]
                sources = [*route["source_refs"], *(ref for s in originals for ref in s["source_refs"])]
                if pending is None:
                    pending = create_pending_section("personnel-proof-pending-placement", "人员证明归属待核", [])
                if rid not in pending["requirement_refs"]:
                    pending["requirement_refs"].append(rid)
                pending["source_refs"] = list(dict.fromkeys([*pending["source_refs"], *sources]))
                owner = pending
            else:
                table_owners = {t["section_id"] for t in tables if rid in t["requirement_refs"]}
                owner = min(owners, key=lambda s: (s.get("document_role", "response") != "response",
                            route["kind"] == "personnel_roster" and s["section_id"] not in table_owners,
                            len(s["requirement_refs"])))
            locations[owner["section_id"]].append(rid)
        reason, action, severity = personnel_issue_content(route, by_id[route["item_id"]], attachments)
        route["issue_locations"] = []
        for section_id, rids in locations.items():
            owner = next(s for s in sections if s["section_id"] == section_id)
            if owner is pending:
                marker = issue(owner, rids, route["title"], "人员证明对应的响应章节待确认。" + reason,
                    "对照原文与现有章节核实归属，再逐项办理。" + action)
            else:
                marker = issue(owner, rids, route["title"], reason, action)
            issues[-1]["severity"] = severity
            location = {"issue_id": marker, "section_id": section_id, "requirement_ids": rids}
            if owner is pending:
                location.update(status="pending_section_assignment", original_section_ids_by_requirement={
                    rid: original_locations[rid] for rid in rids})
            route["issue_locations"].append(location)
