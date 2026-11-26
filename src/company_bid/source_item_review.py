"""Compare independently located tender duties with N2 selections and model claims."""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import re
import unicodedata

from .qualification_source_items import qualification_items
from .staff_scoring_source_items import staff_scoring_items
from .storage import digest


REVIEW_KEY = "source_item_review"
CLAIMS_POLICY = "source_item_role_claims"
POLICY_VERSION = "source_items_v1"
CATALOG = "source_items_to_review"
CLAIMS = "source_item_scopes"


def discover_source_items(parsed, *, safe_skips=None):
    items = [*qualification_items(parsed, safe_skips=safe_skips), *staff_scoring_items(parsed, safe_skips=safe_skips)]
    if len({item["item_id"] for item in items}) != len(items):
        raise ValueError("SOURCE_ITEM_ID_COLLISION")
    return items


def bind_review_items(windows, items):
    owners = {b["block_id"]: w for w in windows for b in w["blocks"]}
    blocks = {b["block_id"]: b for w in windows for b in w["blocks"]}
    for item in items:
        if not item.get("subject") or _unresolved(item):
            continue
        entry = {k: item[k] for k in ("item_id", "kind", "text", "refs")}
        for field in ("condition", "condition_refs", "subject_refs", "section_refs"):
            if item.get(field):
                entry[field] = item[field]
        # Titles and source fragments supply context. Never supply the checker's answer.
        if item.get("section"):
            entry["section"] = item["section"]
        context = []
        for ref in [*item.get("subject_refs", []), *item.get("section_refs", []), *item.get("condition_refs", [])]:
            source = blocks.get(ref["block_id"])
            if not source or "start_char" not in ref or "end_char" not in ref:
                continue
            value = source["rows"][ref["row"]][ref["col"]] if "row" in ref else source["text"]
            context.append({"ref": ref, "text": value[ref["start_char"]:ref["end_char"]]})
        if context:
            entry["scope_context"] = context
        addressed = {owners[r["block_id"]]["window_id"]: owners[r["block_id"]] for r in item["refs"]}
        for owner in addressed.values():
            owner.setdefault(CATALOG, []).append(entry)


def claim_schema():
    return {"type": "array", "description": "对列出的原文逐项给出适用岗位的原文名称及本响应中处理该项的要求序号（从0起）。共同备注列出所有适用岗位。无法确定可留空。",
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["item_id", "subjects", "requirement_indices"],
                      "properties": {"item_id": {"type": "string"},
                                     "subjects": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                                     "requirement_indices": {"type": "array", "uniqueItems": True,
                                                             "items": {"type": "integer", "minimum": 0}}}}}


def valid_claims(claims, catalog, candidates):
    if not isinstance(claims, list) or not isinstance(candidates, list) or len(claims) > len(catalog):
        return False
    available = {row["item_id"] for row in catalog}
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {"item_id", "subjects", "requirement_indices"}:
            return False
        identity, subjects, indices = claim["item_id"], claim["subjects"], claim["requirement_indices"]
        if not isinstance(identity, str) or identity not in available:
            return False
        available.remove(identity)
        if (not isinstance(subjects, list) or any(not isinstance(s, str) or not s.strip() for s in subjects)
                or len(set(subjects)) != len(subjects) or not isinstance(indices, list)
                or any(type(i) is not int or not 0 <= i < len(candidates) for i in indices)
                or len(set(indices)) != len(indices)):
            return False
    return True


def _parts(block):
    if block["kind"] != "table":
        yield (block["block_id"], None, None), block["text"], 0
        return
    offset = 0
    for r, row in enumerate(block["rows"]):
        for c, value in enumerate(row):
            yield (block["block_id"], r, c), value, offset
            offset += len(value) + 1


def _ids(cite):
    return tuple(cite.get("block_ids") or [cite["block_id"]])


def _citation_ranges(cite, blocks):
    """Resolve exact, half-open character intervals within individual paragraphs/cells."""
    ids = _ids(cite)
    quote = cite["quote"]
    if hashlib.sha256(quote.encode()).hexdigest() != cite["quote_sha256"]:
        return {}
    if cite.get("table_row_id"):
        parts = cite.get("table_row_parts", [])
        rows = [(p["block_id"], p["row"], blocks[p["block_id"]]["rows"][p["row"]]) for p in parts]
        if not rows or "\n".join("\t".join(values) for _, _, values in rows) != quote:
            return {}
        return {(b, r, c): (0, len(value)) for b, r, values in rows for c, value in enumerate(values) if value}
    full = "\n".join(blocks[b]["text"] for b in ids)
    start = full.find(quote)
    if start < 0 or full.find(quote, start + 1) >= 0:
        return {}
    stop = start + len(quote)
    ranges, offset = {}, 0
    for b in ids:
        for key, value, base in _parts(blocks[b]):
            left = offset + base
            a, z = max(start, left) - left, min(stop, left + len(value)) - left
            if a < z:
                ranges[key] = (a, z)
        offset += len(blocks[b]["text"]) + 1
    return ranges


def _key(ref):
    return ref["block_id"], ref.get("row"), ref.get("col")


def _unresolved(item):
    return bool(item.get("unresolved") or any(n.get("outcome") in {"unresolved", "uncertain"}
                                              for n in item.get("navigation", [])))


def _covers(refs, indexed):
    """A set of source-anchored selections may cover a split qualification clause."""
    for ref in refs:
        start, end = ref.get("start_char"), ref.get("end_char")
        if start is None or end is None:
            return False
        cursor = start
        for left, right in sorted(span for row, span in indexed.get(_key(ref), [])):
            if left > cursor:
                break
            cursor = max(cursor, right)
            if cursor >= end:
                break
        if cursor < end:
            return False
    return bool(refs)


def _meaning(req):
    return (req["response_mode"], req.get("format_title"), tuple(req.get("required_fact_labels", [])),
            tuple(req.get("attachment_keywords", [])), tuple(req.get("reference_keywords", [])))


def _citation_identity(cite):
    return (cite["source_id"], _ids(cite), cite.get("clause_id"), cite.get("table_row_id"),
            cite.get("start"), cite.get("end"), cite["quote_sha256"])


def _original_links(results):
    """Link a normalized selection to an actual answer only with matching selectors or a proved row projection."""
    links = defaultdict(list)
    claims = defaultdict(list)
    for result in results:
        raw = result.get("raw_model_candidate") or {}
        window_id = result["window_id"]
        for claim in raw.get(CLAIMS, []):
            claims[claim["item_id"]].append((window_id, claim))
        checked_result = result["validated"]
        rejected = {row["candidate_index"] for row in checked_result.get("candidate_source_review", {}).get("rejected_candidates", [])
                    if row["candidate_type"] == "requirement"}
        candidates = [(index, item) for index, item in enumerate(raw.get("requirements", [])) if index not in rejected]
        validated = checked_result["requirements"]
        if len(candidates) != len(validated):
            # A split/merge needs its own proven lineage before crediting an original assertion.
            continue
        changes = {c["requirement_index"]: c for c in result.get("scoring_row_source_resolution", {}).get("changes", [])}
        for (idx, original), checked in zip(candidates, validated, strict=True):
            source = original["citation"]
            category = original["category"]
            change = changes.get(idx)
            if change and change["original_citation"] == source:
                source = change["citation"]
                category = change["category"]
            ids = tuple(source.get("block_ids") or [source.get("block_id")])
            cite = checked["citation"]
            removed = {key for warning in cite.get("source_review_warnings", [])
                       if warning["reason"] == "safe_running_chrome_removed_from_citation" for key in warning["block_ids"]}
            ids = tuple(key for key in ids if key not in removed)
            if (_ids(cite) != ids or cite.get("clause_id") != source.get("clause_id")
                    or cite.get("table_row_id") != source.get("table_row_id")
                    or ("quote" in source and source["quote"] != cite["quote"])
                    or category != checked["category"] or original.get("mandatory", True) != checked["mandatory"]
                    or _meaning(original) != _meaning(checked)):
                continue
            key = (window_id, _citation_identity(cite), category, checked["mandatory"], _meaning(checked))
            links[key].append((window_id, idx, original))
    return links, claims


_CERT_CODE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,12}[0-9]+)(?=级|类|证书|资质)")
_MATERIAL_WORDS = re.compile(r"劳动合同|退休证明|返聘劳务合同|职称证书|社保公章|工伤|养老|失业|证件扫描件|加盖公章")
_ROLE_NAME = r"(?:项目经理|(?:项目|技术|现场|施工|质量|安全)?负责人|(?:技术|现场|施工|质量|安全)员)"
_ROLE_ALIAS = re.compile(rf"(?<![\u4e00-\u9fff])({_ROLE_NAME})\(({_ROLE_NAME})\)")


def _compare_roles(item, reported, expected):
    if _unresolved(item) or not expected:
        return "source_scope_unresolved"
    def normalize(value):
        return "".join(unicodedata.normalize("NFKC", value).split())
    context = "\n".join(normalize(item.get(k, "")) for k in ("title", "section", "condition", "text"))
    reported, expected = [normalize(s) for s in reported], [normalize(s) for s in expected]
    aliases = {role: {role} for role in expected}
    for outer, inner in _ROLE_ALIAS.findall(context):
        for role in expected:
            if outer == role:
                aliases[role].add(inner)
            elif inner == role:
                aliases[role].add(outer)
    converted = []
    for role in reported:
        matches = [name for name, names in aliases.items() if role in names]
        if len(matches) != 1:
            return "role_mismatch"
        converted.extend(matches)
    return "matched" if set(converted) == set(expected) else "role_mismatch"


def _material_hints(text, labels):
    # These are original tokens that can be tested against retrieval labels. Other
    # terms or instructions can still be verified by source coverage and role checks.
    folded = "".join(text.split())
    terms = sorted(set(_CERT_CODE.findall(folded) + _MATERIAL_WORDS.findall(folded)))
    labels = ["".join(label.split()) for label in labels]
    def mentioned(term):
        if term.isascii():
            pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])")
            return any(pattern.search(label) for label in labels)
        return any(term in label for label in labels)
    return {"present": [t for t in terms if mentioned(t)], "missing": [t for t in terms if not mentioned(t)]}


def _page_lookup(item, findings, pages, required_refs):
    """Read neighboring native blocks of this tender. An identical passage elsewhere is a lead only."""
    anchor_pages = {ref["page"] for ref in item["refs"] if isinstance(ref.get("page"), int)}
    if not anchor_pages:
        return {"reason": findings, "pages": [], "outcome": "physical_pages_unavailable"}
    wanted = anchor_pages | {min(anchor_pages) - 1, max(anchor_pages) + 1}
    read = {p: pages[item["source_id"], p] for p in sorted(wanted) if (item["source_id"], p) in pages}
    source_keys = {_key(r) for r in item["refs"]}
    known_ids = {b["block_id"] for values in read.values() for b in values}
    context = [ref for ref in required_refs if ref["block_id"] in known_ids]
    alternate = []
    needle = "".join(item["text"].split()).rstrip("。；;")
    if len(needle) >= 8:
        for p, values in read.items():
            for b in values:
                for key, value, _ in _parts(b):
                    if key not in source_keys and needle in "".join(value.split()):
                        ref = {"page": p, "block_id": key[0]}
                        if key[1] is not None:
                            ref.update(row=key[1], col=key[2])
                        alternate.append(ref)
    return {"reason": findings, "pages": list(read), "scope_refs": context, "other_literal_locations": alternate,
            "outcome": "other_occurrence_requires_scope_check" if alternate else "no_additional_literal_source"}


def _eligible(item, row):
    if item["kind"].startswith("staff_score"):
        return row["category"] in {"technical", "commercial"} and not row["mandatory"]
    if item["kind"] == "qualification_note":
        return row["category"] in {"qualification", "technical"} and row["response_mode"] != "procedure"
    return row["category"] == "qualification" and row["mandatory"]


def _role_check(item, roles, claims, bound, spans, refs, context_status):
    if not claims:
        return "not_reported" if roles else "not_person_specific"
    selections = defaultdict(list)
    all_scoped = True
    for window, statement in claims:
        if not statement["subjects"]:
            all_scoped = False
            continue
        linked = [(window, index) for index in statement["requirement_indices"]]
        if not linked or any(location not in bound for location in linked):
            return "unlinked_claim"
        if context_status == "partially_or_not_cited":
            return "source_scope_unresolved"
        comparison = _compare_roles(item, statement["subjects"], roles)
        if comparison != "matched":
            return comparison
        for location in linked:
            for key, span in spans[location].items():
                selections[key].append((location, span))
    if not all_scoped:
        return "not_reported"
    return "matched" if _covers(refs, selections) else "incomplete_claim_source"


def review_source_items(items, requirements, results, blocks, *, role_claims_requested=False):
    """Use only frozen tender source, original model selections and validated N2 requirements."""
    raw_links, claims = _original_links(results)
    needed = {r["block_id"] for item in items for field in ("refs", "subject_refs", "section_refs", "condition_refs")
              for r in item.get(field, [])}
    by_location = defaultdict(list)
    pages = defaultdict(list)
    for block in blocks.values():
        if (block.get("origin") == "native" and block.get("page") is not None and not block.get("read_disposition")
                and not block.get("illustration_source_use") and block["kind"] in {"table", "paragraph"}):
            pages[block["source_id"], block["page"]].append(block)
    originals = defaultdict(dict)
    original_ranges = {}
    for req in requirements:
        for cite in req["citations"]:
            if needed.isdisjoint(_ids(cite)):
                continue
            ranges = _citation_ranges(cite, blocks)
            for key, span in ranges.items():
                by_location[key].append((req, span))
            for w in req["window_ids"]:
                key = (w, _citation_identity(cite), req["category"], req["mandatory"], _meaning(req))
                for win, i, original in raw_links.get(key, []):
                    originals[req["requirement_id"]][win, i] = original
                    original_ranges[win, i] = ranges

    reviewed = []
    for item in items:
        refs = item["refs"]
        locations, relevant = defaultdict(list), {}
        for ref in refs:
            key = _key(ref)
            start, end = ref.get("start_char", 0), ref.get("end_char", 0)
            for req, span in by_location.get(key, []):
                if _eligible(item, req) and span[0] < end and span[1] > start:
                    locations[key].append((req, span))
                    relevant[req["requirement_id"]] = req
        source_links = {req["requirement_id"]: req for ref in refs for req, span in by_location.get(_key(ref), [])
                        if span[0] < ref.get("end_char", 0) and span[1] > ref.get("start_char", 0)}
        status = ("covered" if _covers(refs, locations) else "other_use_only" if _covers(refs, by_location)
                  else "partial" if relevant else "missing")
        findings = [] if status == "covered" else ["primary_source_" + status]
        if _unresolved(item):
            findings.append("source_context_unresolved")
        context_refs = [*item.get("section_refs", []), *item.get("condition_refs", []), *item.get("subject_refs", [])]
        context_status = "not_needed"
        if context_refs:
            conditions = item.get("condition_refs", [])
            operative = {key: [(req, span) for req, span in by_location.get(key, []) if _eligible(item, req)]
                         for key in map(_key, conditions)}
            context_status = ("covered" if _covers(context_refs, by_location) and (not conditions or _covers(conditions, operative))
                              else "partially_or_not_cited")
            if context_status != "covered":
                findings.append("parent_condition_or_subject_not_cited")
        bound = {k: raw for rid in relevant for k, raw in originals[rid].items()
                 if any((s := original_ranges[k].get(_key(ref))) and s[0] < ref.get("end_char", 0)
                        and s[1] > ref.get("start_char", 0) for ref in refs)}
        roles = item.get("subjects", [item["subject"]] if item.get("subject") else [])
        item_claims = claims[item["item_id"]]
        role_status = _role_check(item, roles, item_claims, bound, original_ranges, refs, context_status)
        if roles and role_status != "matched":
            findings.append("role_scope_" + role_status)
        addressed = item_claims and all(c["subjects"] and c["requirement_indices"] for _, c in item_claims)
        if role_claims_requested and item.get("subject") and not _unresolved(item) and not addressed:
            findings.append("requested_source_item_not_addressed")
        hints = _material_hints(item["text"], [label for raw in bound.values() for label in raw.get("attachment_keywords", [])])
        if hints["missing"] and bound:
            findings.append("material_terms_absent_from_model_hints")
        if relevant and not bound:
            findings.append("original_candidate_link_unproved")
        if any(raw["category"] != req["category"] for rid, req in relevant.items() for raw in originals[rid].values()):
            findings.append("model_category_changed_in_validation")
        lookup = _page_lookup(item, findings, pages, context_refs) if findings else None
        other_routes = [{"requirement_id": rid, "category": req["category"], "response_mode": req["response_mode"],
                         "attachment_keywords": req.get("attachment_keywords", [])} for rid, req in sorted(source_links.items())
                        if rid not in relevant]
        reviewed.append({**item, "source_status": status, "requirement_ids": sorted(relevant), "source_links": sorted(source_links),
                         "other_routes": other_routes,
                         "adjacent_check": lookup, "context_status": context_status,
                         "role_scope_status": role_status,
                         "model_claims": [{"window_id": w, **c} for w, c in item_claims],
                         "model_candidates": [{"window_id": w, "candidate_index": i, "category": raw["category"]}
                                              for (w, i), raw in sorted(bound.items())],
                         "material_hints": hints, "findings": findings})
    counts = {"items": len(reviewed), "by_kind": dict(Counter(i["kind"] for i in reviewed)),
              "by_source_status": dict(Counter(i["source_status"] for i in reviewed)),
              "by_role_scope_status": dict(Counter(i["role_scope_status"] for i in reviewed)),
              "findings": dict(Counter(f for i in reviewed for f in i["findings"]))}
    return {"schema_version": POLICY_VERSION, "scope": ["qualification_sections", "personnel_form_notes", "staff_scoring_rows"],
            "exhaustive": False, "status": ("not_detected" if not reviewed else "needs_review" if counts["findings"]
                                          else "checked_in_scope"), "source_item_digest": digest(items),
            "items": reviewed, "counts": counts}
