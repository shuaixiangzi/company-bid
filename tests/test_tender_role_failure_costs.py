"""Failure-cost reconciliation between classifier model calls and SDK reservations."""
from decimal import Decimal
from types import SimpleNamespace

from company_bid.deepseek_pricing import DEEPSEEK_PRICING_SOURCE, legacy_usd_to_peak_cny
from company_bid.platform import run_api_m3


def _costs(monkeypatch, sdk, ocr, models, recalc=None, progress=None):
    db = SimpleNamespace(semi_finished_cost_records=lambda *_: (sdk, ocr, models))
    monkeypatch.setattr(run_api_m3, "recalculate_run_cny", lambda *_: recalc)
    row = {"project_id": "project", "run_id": "run"}
    snapshot = {"nodes": [{"key": "SEMI_FINISHED", "attempts": []}]}
    return run_api_m3._failure_costs(
        db, SimpleNamespace(root="unused"), "owner", row, snapshot, progress or {"counts": {}}
    )


def _model(usd, status="known_usage_cost_estimate"):
    return {"known_usage_cost_estimate_usd": usd, "settlement_status": status}


def test_failure_costs_without_classification_unchanged(monkeypatch):
    model_cny = legacy_usd_to_peak_cny(Decimal("0.031"))
    result = _costs(monkeypatch, {"settled_usd": Decimal("0.031")}, [], [])
    assert result == {
        "currency": "CNY",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
        "pricing_basis": "legacy_peak_conversion",
        "model_settled_usd": "0.031",
        "model_settled_cny": str(model_cny),
        "model_peak_cny": str(model_cny),
        "off_peak_saved_cny": "0",
        "cache_saved_cny": "0",
        "peak_calls": 0,
        "off_peak_calls": 0,
        "ocr_billed_pages": 0,
        "ocr_estimated_cny": "0",
        "ocr_reserved_cny": "0.0000",
        "ocr_reserved_usd": "0",
        "ocr_unconfirmed_calls": 0,
        "total_settled_cny": str(model_cny),
    }


def test_failure_costs_adds_known_classification_to_sdk_exact_cny(monkeypatch):
    recalc = {"known_usage_cost_cny": "0.35", "peak_list_cost_cny": "0.40",
              "off_peak_saved_cny": "0.05", "cache_saved_cny": "0.01",
              "peak_calls": 2, "off_peak_calls": 1, "pricing_basis": "deepseek_official_cny"}
    result = _costs(monkeypatch, {"settled_usd": Decimal("0.05")}, [], [_model(Decimal("0.02"))], recalc)
    extra = legacy_usd_to_peak_cny(Decimal("0.02"))
    assert result["model_settled_usd"] == str(Decimal("0.07"))
    assert result["model_settled_cny"] == str(Decimal("0.35") + extra)
    assert result["model_peak_cny"] == str(Decimal("0.40") + extra)
    assert result["off_peak_saved_cny"] == "0.05" and result["cache_saved_cny"] == "0.01"
    assert (result["peak_calls"], result["off_peak_calls"]) == (2, 1)
    assert result["pricing_basis"] == "deepseek_official_cny+classification_legacy_peak_conversion"
    assert result["total_settled_cny"] == str(Decimal("0.35") + extra)
    assert result["ocr_billed_pages"] == 0 and result["ocr_reserved_cny"] == "0.0000"


def test_failure_costs_converts_combined_without_sdk_recalc(monkeypatch):
    result = _costs(monkeypatch, {"settled_usd": Decimal("0.01")}, [], [_model(Decimal("0.02"))])
    assert result["model_settled_usd"] == str(Decimal("0.03"))
    assert result["model_settled_cny"] == str(legacy_usd_to_peak_cny(Decimal("0.03")))
    assert result["pricing_basis"] == "legacy_peak_conversion+classification_legacy_peak_conversion"


def test_failure_costs_unknown_classification_or_sdk_stays_unsettled(monkeypatch):
    recalc = {"known_usage_cost_cny": "0.10", "peak_list_cost_cny": "0.10",
              "off_peak_saved_cny": "0", "cache_saved_cny": "0",
              "peak_calls": 1, "off_peak_calls": 0, "pricing_basis": "deepseek_official_cny"}
    unknown_classification = _costs(
        monkeypatch, {"settled_usd": Decimal("0.03")}, [],
        [_model(Decimal("0.01"), "reserved_unknown_actual_cost")], recalc,
    )
    unsettled_sdk = _costs(monkeypatch, {"settled_usd": None}, [], [_model(Decimal("0.01"))], recalc)
    for result in (unknown_classification, unsettled_sdk):
        assert result["pricing_basis"] == "unsettled"
        assert result["model_settled_usd"] is None and result["model_settled_cny"] is None
        assert result["total_settled_cny"] is None
