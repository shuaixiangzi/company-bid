"""Reconstruct the original source batch for independent checklist extraction."""
from ..storage import digest
from .form_mapping_scope import FormMappingScopeError, _clean_reading, _page_geometry


def _require(condition, evidence):
    if not condition:
        raise FormMappingScopeError(evidence)


def high_risk_extraction_read_set(unit_id, payload, unit, audit, frozen, verified, provider_limit, ocr_page):
    from ..extraction import _source_safe_skips
    from ..high_risk_audit import (AUDIT_UNIT, AUDIT_VERSION, _COVERAGE_POLICY, _DEFAULT_INPUT_LIMIT, _extraction_payloads,
                                   _index_source, _scope)

    parsed = frozen["parsed"]
    blocks = _index_source(parsed)
    skips = _source_safe_skips(verified.blocks, verified.documents,
        readable_source_review=bool(frozen["extracted"]["window_config"].get("readable_source_review")))
    business, completion = set(), set()
    scope, _, excluded = _scope(blocks, verified.document_map, safe_skips=skips,
        hard_business_scope=business, completion_table_scope=completion)
    batches, _ = _extraction_payloads(blocks, scope, min(provider_limit, _DEFAULT_INPUT_LIMIT))
    # Older v8 audit units predate the completion-table annotation and its
    # coverage-policy field. Bind exactly the scope shape they actually froze.
    parts = [scope, sorted(business), sorted(excluded), sorted(skips)]
    if "coverage_policy" in audit:
        _require(audit["coverage_policy"] == _COVERAGE_POLICY, "high_risk_batch_inventory")
        parts.insert(2, sorted(completion))
    _require(audit["mode"] == "independent_provider" and audit["producer_version"] == AUDIT_VERSION
             and audit["source_sha256"] == digest(parsed)
             and audit["map_sha256"] == digest(verified.document_map)
             and audit["scope_sha256"] == digest(parts)
             and audit["request_sha256s"] == [digest(request) for request in batches], "high_risk_batch_inventory")
    batch = payload["batch"]
    _require(type(batch) is int and 1 <= batch <= len(batches) and payload == batches[batch - 1]
             and unit_id == f"{AUDIT_UNIT}-extract-{batch:02d}"
             and unit == {"producer_version": AUDIT_VERSION, "request_sha256": digest(payload)}, "high_risk_batch_binding")

    ids = list(dict.fromkeys(row[0] for row in payload["sources"]))
    documents = {item["source_id"]: item for item in verified.documents}
    evidence, source_ids = [], set()
    for block_id in ids:
        block = blocks[block_id]
        normalized = verified.blocks[block_id]
        reading = verified.units[normalized["unit_id"]]
        document = documents[block["source_id"]]
        _require(_clean_reading(reading, whole_page=False) and not normalized.get("read_disposition")
                 and block["origin"] in {"native", "ocr"}, "high_risk_original_reading")
        ocr = ocr_page(document, reading, block) if block["origin"] == "ocr" else None
        geometry = _page_geometry(document, reading, block, full_page=ocr is not None)
        evidence.append({"block_sha256": digest({key: value for key, value in block.items() if key != "ordinal"}),
            "unit_sha256": digest(reading), "geometry": geometry, "scope_role": scope[block_id],
            "business": block_id in business, "completion_scope": block_id in completion, "ocr": ocr})
        source_ids.add(document["source_id"])
    return {"blocks": evidence, "source_ids": sorted(source_ids)}
