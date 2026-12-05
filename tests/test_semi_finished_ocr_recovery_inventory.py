"""Check current-policy complements to an explicitly frozen recovery."""

from hashlib import sha256
from types import SimpleNamespace

import pytest

from company_bid.platform import tender_ocr
from company_bid.platform.tender_ocr_recovery import _check_inventory, _preflight_current_caches, freeze_origin
from company_bid.provider import ProviderFailure
from company_bid.storage import LocalStore, atomic_json

from test_archive_assistant_provider import _official_tender_receipt
from test_semi_finished_tender_ocr import _scan_pdf


def test_legacy_recovery_freezes_against_a_tender_hash_without_file_metadata():
    source = "a" * 64
    initial = {"manifest": {"sources": [{"source_id": "tender", "sha256": source}], "source_roles": {"tender": "tender"}}}
    selection = {"source_sha256": source, "origin_run_ids": ["2" * 32, "1" * 32]}
    assert freeze_origin(selection, initial) == {**selection, "origin_run_ids": ["1" * 32, "2" * 32]}


def test_single_source_automatic_plan_can_select_an_explicit_embedded_pdf():
    from company_bid.platform.tender_embedded_intake import ORIGINS_KEY, child_source_id

    parent, child = "a" * 64, "b" * 64
    row = {"source_id": "tender-p", "sha256": parent, "path": "main.pdf"}
    origin = {"parent_input_id": "p", "parent_input_version": 1, "parent_source_id": row["source_id"],
              "parent_sha256": parent, "child_source_id": child_source_id(child), "sha256": child,
              "filename": "annex.pdf", "aliases": [], "size_bytes": 100, "format": "pdf"}
    initial = {"manifest": {"sources": [row], "source_roles": {row["source_id"]: "tender"}}, ORIGINS_KEY: [origin]}
    selection = {"source_sha256": child, "origin_run_id": "1" * 32}
    assert freeze_origin(selection, initial) == selection
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID"):
        freeze_origin(selection, {"manifest": initial["manifest"]})


def test_recovery_accepts_current_supplement_cache_but_blocks_orphan_or_old_intents(tmp_path):
    pdf = tmp_path / "supplement.pdf"
    _scan_pdf(pdf, native=False, scans=1)
    with tender_ocr.pdf_pages(pdf, lambda: None, render=True) as (_, pages):
        page = next(pages)
    image = tmp_path / "scan.png"
    image.write_bytes(page.png)
    store = LocalStore(tmp_path)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store))
    text, receipt = _official_tender_receipt(SimpleNamespace(store=store), image, sha256(page.png).hexdigest())
    config = tender_ocr.ocr_configuration()
    source = sha256(pdf.read_bytes()).hexdigest()
    key = {**receipt["key"], "source_sha256": source}
    # Make the original request’s corpus identity match the independently rendered PDF.
    old_request = store.read_json(receipt["request_ref"])
    request = {**old_request, "identity": tender_ocr._identity(key), "purchase_key": tender_ocr.digest(key)}
    receipt = {**receipt, "key": key, "request_ref": store.put_json(receipt["run_id"], "capture", request)}
    intent = {"schema_version": tender_ocr._INTENT, "key": key, "run_id": receipt["run_id"],
              "call_id": receipt["call_id"], "simulated": False, "input_hash": request["body_sha256"]}
    cache_path, intent_path, _ = tender_ocr._paths(store, key, False)
    atomic_json(cache_path, receipt)
    scope = {source: {}}
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID"):
        _check_inventory(store, scope, config, lambda: None)
    atomic_json(intent_path, intent)

    accepted = _check_inventory(store, scope, config, lambda: None)
    row = {"path": str(pdf), "sha256": source, "role": "project_supplement"}
    verified = _preflight_current_caches(ctx, row, config, lambda: None, accepted[source], {})
    assert verified == {1: (receipt, text)}
    assert tender_ocr._read_page(ctx, row, page, tmp_path, config, "deepseek", lambda: None,
                                credential=None, recovered=verified[1]) == (receipt, text, "cached")

    historical_key = {**key, "engine_fingerprint_sha256": tender_ocr.ocr_configuration(version=3)["engine_fingerprint_sha256"]}
    _, historical_intent, _ = tender_ocr._paths(store, historical_key, False)
    atomic_json(historical_intent, {**intent, "key": historical_key})
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID"):
        _check_inventory(store, scope, config, lambda: None)
