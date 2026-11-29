"""Source-backed read sets for already dispatched planning requests."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from company_bid.extraction import _index
from company_bid.high_risk_audit import (AUDIT_UNIT, AUDIT_VERSION, _COVERAGE_POLICY, _extraction_payloads,
    _index_source, _scope)
from company_bid.planning import _fact_index, _table_mapping
from company_bid.platform.form_mapping_scope import FormMappingScopeError, _MappingInputs, form_mapping_read_set
from company_bid.platform.high_risk_reuse_scope import high_risk_extraction_read_set
from company_bid.storage import digest


def original():
    heading = {"block_id": "heading", "source_id": "T", "kind": "paragraph", "origin": "native",
               "locator": "pdf/page[1]/line[0]", "bbox": [30, 30, 120, 40],
               "text": "具备有效营业执照并签字盖章"}
    table = {"block_id": "table", "source_id": "T", "kind": "table", "origin": "native",
             "locator": "pdf/page[1]/table[0]", "bbox": [30, 50, 180, 200],
             "rows": [["公司名称", "", ""]], "merges": [], "column_widths": [50, 50, 50], "text": ""}
    tender = {"source_id": "T", "sha256": digest("tender"), "kind": "tender"}
    material = {"source_id": "M", "sha256": digest("material"), "kind": "company_material"}
    document = {**tender, "role": "tender", "format": "pdf", "expected_units": 1,
                "page_geometry": [[0, 0, 600, 800]],
                "units": [{"unit_id": "first-page", "source_id": "T", "page": 1, "locator": "pdf/page[1]",
                           "coverage": {"status": "read", "origin": "native"},
                           "blocks": [heading, table]}]}
    manifest = {"sources": [tender, material], "source_roles": {"T": "tender", "M": "company_material"},
                "project": {"name": "试验项目", "source_refs": ["T"]},
                "company": {"name": "试验公司", "source_refs": ["M"]},
                "facts": [{"fact_id": "company-name", "label": "公司名称", "value": "试验公司", "source_refs": ["M"]}]}
    parsed = {"coverage": {"required_complete": True}, "documents": [document]}
    extracted = {"format_chapters": [{"status": "prescribed", "content_block_ids": ["table"],
                    "citation": {"block_id": "heading"}, "requirement_refs": []}], "window_config": {}}
    return {"parsed": parsed, "extracted": extracted, "manifest": manifest}


def verified(frozen):
    blocks, units, documents = _index(frozen["parsed"], frozen["manifest"])
    return SimpleNamespace(blocks=blocks, units=units, documents=documents, document_map=None, requirements=[])


@pytest.mark.parametrize("defect", [None, "new_table", "wrong_grid", "ocr", "unknown_extent", "unread", "no_form_owner", "changed_value"])
def test_form_read_set_reconstructs_facts_slot_policies_and_native_extent(defect):
    frozen = original()
    proof = verified(frozen)
    manifest = frozen["manifest"]
    probe = _MappingInputs()
    _table_mapping(probe, proof.blocks["table"], _fact_index(manifest),
        {item["source_id"]: item for item in manifest["sources"]}, manifest["source_roles"], None, {})
    unit, mapping = probe.unit
    body = {**mapping, "task_type": "map_form_fields"}
    baseline = form_mapping_read_set(unit, body, frozen, {}, proof)
    assert baseline["source_ids"] == ["M", "T"]
    assert baseline["native_page_evidence"]
    if defect is None:
        return
    if defect == "new_table":
        unit = "form-map-unknown"
    elif defect == "wrong_grid":
        body["grid_sha256"] = digest("wrong")
    elif defect == "ocr":
        proof.units["first-page"]["coverage"]["origin"] = "ocr"
    elif defect == "unknown_extent":
        proof.blocks["table"]["bbox"] = None
    elif defect == "unread":
        proof.units["first-page"]["coverage"]["unread_objects"] = ["unread"]
    elif defect == "no_form_owner":
        frozen["extracted"]["format_chapters"].clear()
    else:
        manifest["facts"][0]["value"] = "不同公司"
        manifest["company"]["name"] = "不同公司"
        changed = form_mapping_read_set(unit, body, frozen, {}, proof)
        assert changed != baseline and changed["native_page_evidence"] == baseline["native_page_evidence"]
        return
    with pytest.raises(FormMappingScopeError):
        form_mapping_read_set(unit, body, frozen, {}, proof)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("defect", [None, "rewritten_quote", "wrong_scope", "wrong_batch", "unread_page"])
def test_high_risk_batch_binds_frozen_scope_and_original_coordinates(legacy, defect):
    frozen = original()
    proof = verified(frozen)
    rows = _index_source(frozen["parsed"])
    business, completion = set(), set()
    scope, _, excluded = _scope(rows, None, hard_business_scope=business, completion_table_scope=completion)
    packets, _ = _extraction_payloads(rows, scope, 24000)
    raw, = packets
    parts = [scope, sorted(business), sorted(excluded), []]
    if not legacy:
        parts.insert(2, sorted(completion))
    audit = {"producer_version": AUDIT_VERSION, "mode": "independent_provider", "source_sha256": digest(frozen["parsed"]),
             "map_sha256": digest(None), "scope_sha256": digest(parts), "request_sha256s": [digest(raw)]}
    if not legacy:
        audit["coverage_policy"] = _COVERAGE_POLICY
    name = f"{AUDIT_UNIT}-extract-01"
    payload = deepcopy(raw)
    if defect == "rewritten_quote":
        payload["sources"][0][-1] = "不同引文"
    elif defect == "wrong_scope":
        audit["scope_sha256"] = digest("other scope")
    elif defect == "wrong_batch":
        name = f"{AUDIT_UNIT}-extract-02"
    elif defect == "unread_page":
        proof.units["first-page"]["coverage"]["unmapped_glyphs"] = ["unresolved"]
    unit = {"producer_version": AUDIT_VERSION, "request_sha256": digest(payload)}

    def forbid_ocr(*args):
        pytest.fail("Native evidence must not request OCR.")

    args = (name, payload, unit, audit, frozen, proof, 24000, forbid_ocr)
    if defect is None:
        result = high_risk_extraction_read_set(*args)
        assert result["source_ids"] == ["T"] and result["blocks"]
    else:
        with pytest.raises(FormMappingScopeError):
            high_risk_extraction_read_set(*args)
