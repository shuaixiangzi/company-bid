"""Independently reproduce a paid mapping's native table and factual read set."""
from math import isfinite

from ..storage import digest


class FormMappingScopeError(ValueError):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__("The form mapping read set is unproven.")


def _require(condition, evidence):
    if not condition:
        raise FormMappingScopeError(evidence)


def _one(items, evidence):
    values = list(items)
    _require(len(values) == 1, evidence)
    return values[0]


def _clean_reading(unit, *, whole_page):
    coverage = unit["coverage"]
    error_fields = ("error_code", "unread_objects", "unmapped_glyphs", "ignored_objects")
    if coverage["status"] != "read" or any(coverage.get(key) for key in error_fields):
        return False
    return not whole_page or (coverage["origin"] == "native" and not coverage.get("transformations")
                              and not coverage.get("warnings"))


def _page_geometry(document, unit, block, *, full_page=False):
    if document["format"] == "docx":
        _require(unit.get("page") is None, "form_mapping_page_geometry")
        return None
    page = unit.get("page")
    pages = document["page_geometry"]
    _require(document["format"] == "pdf" and type(page) is int and
             document["expected_units"] == len(document["units"]) == len(pages)
             and [read.get("page") for read in document["units"]] == list(range(1, len(pages) + 1))
             and 1 <= page <= len(pages), "form_mapping_page_geometry")
    geometry = pages[page - 1]
    bbox = block["bbox"]
    _require(len(geometry) == 4 and all(type(number) in (int, float) and isfinite(number) for number in geometry)
             and geometry[0] < geometry[2] and geometry[1] < geometry[3], "form_mapping_page_geometry")
    _require(bbox is None and full_page or isinstance(bbox, list) and len(bbox) == 4
             and all(type(number) in (int, float) and isfinite(number) for number in bbox)
             and geometry[0] <= bbox[0] < bbox[2] <= geometry[2]
             and geometry[1] <= bbox[1] < bbox[3] <= geometry[3], "form_mapping_page_geometry")
    return geometry


def _native_evidence(block, verified, *, whole_page=False):
    unit = verified.units[block["unit_id"]]
    _require(block["origin"] == "native" and not block.get("read_disposition")
             and _clean_reading(unit, whole_page=whole_page),
             "form_mapping_original_reading")
    return {"block_id": block["block_id"], "source_id": block["source_id"],
            "locator": block["locator"], "block_sha256": digest(block), "read_unit_sha256": digest(unit)}


def _table_owner(extracted, verified, table_id):
    chapter = _one((row for row in extracted["format_chapters"] if table_id in row["content_block_ids"]),
                   "form_mapping_prescribed_owner")
    _require(chapter["status"] == "prescribed", "form_mapping_prescribed_owner")
    referenced = set(chapter["requirement_refs"])
    related = [item for item in verified.requirements if item["requirement_id"] in referenced]
    _require({item["requirement_id"] for item in related} == referenced, "form_mapping_owner_requirements")
    ids = {chapter["citation"]["block_id"], *chapter["content_block_ids"]}
    for item in related:
        for citation in (*item["citations"], *item.get("equivalent_annex_citations", [])):
            ids.update(citation.get("block_ids") or [citation["block_id"]])
    document_map = verified.document_map or {}
    assignments = [row for row in document_map.get("format_block_assignments", []) if row["block_id"] == table_id]
    _require(len(assignments) <= 1, "form_mapping_prescribed_owner")
    section = None
    if assignments:
        assignment = assignments[0]
        original = _one((row for row in document_map["format_sections"]
                         if row["section_key"] == assignment["section_key"]), "form_mapping_prescribed_owner")
        _require(assignment["status"] == "in_section" and original["format_role"] == "prescribed_form_table"
                 and original["reading_incomplete"] is False, "form_mapping_prescribed_owner")
        for key in ("start_block_id", "end_block_id", "title_block_id"):
            ids.add(original[key])
        # Free-text map notes do not govern planning or table mapping.
        section = {key: value for key, value in original.items() if key != "notes"}
    return {
        "chapter": {key: value for key, value in chapter.items() if key != "requirement_indices"},
        "requirements": [{key: value for key, value in item.items() if key != "window_ids"} for item in related],
        "mapped_section": section,
    }, ids


class _MappingInputs:
    def __init__(self):
        self.unit = None

    def run_unit(self, name, payload, perform):
        _require(self.unit is None, "form_mapping_wire_binding")
        self.unit = name, payload
        return {"fills": []}


def form_mapping_read_set(unit_id, body, frozen, config, verified):
    from ..extraction import _citation, _id, _raw_grid, _source_safe_skips
    from ..planning import _fact_index, _table_mapping
    from ..project_identity import derive_tender_form_identity

    parsed, extracted, manifest = (frozen[key] for key in ("parsed", "extracted", "manifest"))
    body_grid = {"rows": body["rows"], "merges": body["merges"]}
    candidates = []
    for block in verified.blocks.values():
        if block["kind"] != "table":
            continue
        rows, merges, _ = _raw_grid(block)
        widths = block.get("column_widths", [])
        grid_hash = digest({"rows": rows, "merges": merges, "column_widths": widths})
        if _id("form-map-", [block["block_id"], grid_hash]) == unit_id:
            _require(body_grid == {"rows": rows, "merges": merges} and body["grid_sha256"] == grid_hash,
                     "form_mapping_table_grid")
            candidates.append(block)
    table = _one(candidates, "form_mapping_table_grid")
    owner, ids = _table_owner(extracted, verified, table["block_id"])
    document = _one((doc for doc in verified.documents if doc["source_id"] == table["source_id"]),
                    "form_mapping_original_reading")
    geometry = _page_geometry(document, verified.units[table["unit_id"]], table)
    pages = [_native_evidence(verified.blocks[key], verified, whole_page=True) for key in sorted(ids)]

    facts = _fact_index(manifest, limited_tender_scope=bool(parsed["coverage"].get("diagnostic_pdf_range")))
    sources = {item["source_id"]: item for item in manifest["sources"]}
    roles = manifest["source_roles"]
    skips = _source_safe_skips(verified.blocks, verified.documents,
        readable_source_review=bool(extracted["window_config"].get("readable_source_review")))
    native_refs = {}

    def scoped_source(citation):
        checked = _citation(citation, verified.blocks, skips)
        key = _id("SCOPE-", checked)
        native_refs[key] = checked
        sources[key] = {**sources[checked["source_id"]], "source_id": key}
        return key

    derived, identity_report = derive_tender_form_identity(parsed, manifest, scoped_source, verified.document_map)
    project_name = next((fact for fact in derived if fact["label"] == "project_name"), None)
    if project_name:
        for fact in facts:
            if fact["fact_id"].startswith("F-INPUT-") and fact["label"] == "项目名称":
                fact.update(value=project_name["value"], source_refs=project_name["source_refs"])
    source_ids = {table["source_id"], *(item["source_id"] for item in pages)}
    evidence = {}
    for fact in facts:
        for ref in fact["source_refs"]:
            if ref in native_refs:
                citation = native_refs[ref]
                evidence[ref] = _native_evidence(verified.blocks[citation["block_id"]], verified)
                source_ids.add(citation["source_id"])
            else:
                _require(ref in sources, "form_mapping_fact_source")
                source_ids.add(ref)

    expected = {key: value for key, value in body.items() if key != "task_type"}
    fills = []
    # Scope is safe only if both guarded and unguarded routing produce exactly
    # the recorded request. This excludes ambiguous protection-mode contexts.
    for protect in (False, True):
        probe = _MappingInputs()
        fill, _ = _table_mapping(probe, table, facts, sources, roles, None, config, protect_bid_terms=protect)
        _require(probe.unit == (unit_id, expected), "form_mapping_wire_binding")
        fills.append(fill)
    _require(fills[0] == fills[1], "form_mapping_protection_mode")
    return {"form_owner": owner, "native_page_evidence": pages, "page_geometry": geometry,
            "fact_library": facts, "project_name_proof": identity_report["project_name"],
            "fact_citations": evidence, "source_ids": sorted(source_ids)}
