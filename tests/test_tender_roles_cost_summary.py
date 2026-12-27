from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import time

import pytest

from company_bid import provider
from company_bid.deepseek_pricing import DEEPSEEK_PRICING_SOURCE, deepseek_cost_cny, legacy_usd_to_peak_cny
from company_bid.platform import quotas, semi_finished_runner, tender_file_roles
from company_bid.platform.quotas import RunBudget


_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 200,
    "total_tokens": 1200,
    "prompt_cache_hit_tokens": 400,
    "prompt_cache_miss_tokens": 600,
}


class _Span:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get_span_context(self):
        return type("_SpanContext", (), {"trace_id": 11, "span_id": 22})()


class _Ctx:
    def __init__(self):
        self.execution_config = {"platform_budget": {"max_model_calls": 5, "max_estimated_usd": "10"}}
        self.settlements = []

    def capture(self, *args, **kwargs):
        return {"status": "captured"}

    def reserve_call(self, *args, **kwargs):
        return None

    def call_span(self, metadata):
        return _Span()

    def call_event(self, *args, **kwargs):
        return None

    def settle_call_usage(self, *args, **kwargs):
        self.settlements.append((args, kwargs))
        return {"known_usage_cost_estimate_usd": "0.001"}


class _Slot:
    def __init__(self, raw_bytes):
        self.raw_bytes = raw_bytes

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.release()
        return False

    def transport(self, *args, **kwargs):
        return self.raw_bytes

    def timeout(self, seconds):
        return seconds

    def release(self):
        return None


def _response(usage):
    content = json.dumps({
        "file_roles": [
            {"source_id": "s1", "filename": "a.pdf", "role": "tender_main", "reason": "主文件"}
        ]
    }, ensure_ascii=False)
    return json.dumps({
        "id": "resp-1",
        "choices": [{"message": {"content": content}}],
        "usage": usage,
    }).encode("utf-8")


def _sdk_money():
    return {
        "provider_calls": 1,
        "known_usage_calls": 1,
        "unknown_usage_calls": 0,
        "estimated_cost_usd": "0.01",
        "known_usage_cost_estimate_usd": "0.01",
        "unknown_reserved_usd": "0",
        "estimated_cost_cny": "0.04",
        "known_usage_cost_cny": "0.04",
        "peak_list_cost_cny": "0.05",
        "off_peak_saved_cny": "0.01",
        "cache_saved_cny": "0.002",
        "peak_calls": 0,
        "off_peak_calls": 1,
        "cache_hit_tokens": 400,
        "cache_miss_tokens": 600,
        "output_tokens": 100,
        "pricing_basis": "deepseek_official_cny_with_discounts",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
    }


def _roles_known():
    return {
        "provider_calls": 1,
        "known_usage_calls": 1,
        "unknown_usage_calls": 0,
        "estimated_cost_usd": "0.005",
        "known_usage_cost_estimate_usd": "0.005",
        "unknown_reserved_usd": "0",
        "estimated_cost_cny": "0.04",
        "known_usage_cost_cny": "0.04",
        "peak_list_cost_cny": "0.04",
        "off_peak_saved_cny": "0",
        "cache_saved_cny": "0.003",
        "peak_calls": 1,
        "off_peak_calls": 0,
        "cache_hit_tokens": 100,
        "cache_miss_tokens": 200,
        "output_tokens": 50,
        "reserved_upper_usd": "0.02",
        "pricing_basis": "deepseek_official_cny_with_discounts",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
    }


def _roles_unknown():
    return {
        "provider_calls": 1,
        "known_usage_calls": 0,
        "unknown_usage_calls": 1,
        "estimated_cost_usd": "0.02",
        "known_usage_cost_estimate_usd": "0",
        "unknown_reserved_usd": "0.02",
        "estimated_cost_cny": "0.133333333",
        "known_usage_cost_cny": "0",
        "peak_list_cost_cny": "0.133333333",
        "off_peak_saved_cny": "0",
        "cache_saved_cny": "0",
        "peak_calls": 0,
        "off_peak_calls": 0,
        "cache_hit_tokens": 0,
        "cache_miss_tokens": 0,
        "output_tokens": 0,
        "reserved_upper_usd": "0.02",
        "pricing_basis": "legacy_peak_conversion",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
    }


@pytest.mark.parametrize("beijing_hour", [10, 20])
def test_billed_classifier_call_computes_cny_discount_and_cache_tokens(monkeypatch, beijing_hour):
    fixed = datetime(2026, 1, 5, beijing_hour, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
    monkeypatch.setattr(time, "time", lambda: fixed)
    ctx = _Ctx()
    monkeypatch.setattr(quotas, "work_slot", lambda *args, **kwargs: _Slot(_response(_USAGE)))

    parsed, usage, fallback = tender_file_roles._billed_classifier_call(
        ctx,
        lambda: None,
        {"model": provider.DEEPSEEK_DIRECT_MODEL, "messages": [], "max_tokens": 100},
        "sk-test-secret-123",
    )

    expected = deepseek_cost_cny(_USAGE, model=provider.DEEPSEEK_DIRECT_MODEL, at=fixed)
    assert parsed is not None and fallback is None
    assert len(ctx.settlements) == 1
    assert usage["provider_calls"] == 1
    assert usage["known_usage_calls"] == 1
    assert usage["unknown_usage_calls"] == 0
    assert usage["estimated_cost_usd"] == "0.001"
    assert Decimal(usage["estimated_cost_cny"]) == expected["actual_cost_cny"]
    assert Decimal(usage["known_usage_cost_cny"]) == expected["actual_cost_cny"]
    assert Decimal(usage["peak_list_cost_cny"]) == expected["peak_cost_cny"]
    assert Decimal(usage["off_peak_saved_cny"]) == expected["off_peak_saved_cny"]
    assert Decimal(usage["cache_saved_cny"]) == expected["cache_saved_cny"]
    assert usage["peak_calls"] == (1 if expected["pricing_tier"] == "peak" else 0)
    assert usage["off_peak_calls"] == (1 if expected["pricing_tier"] == "off_peak" else 0)
    assert usage["cache_hit_tokens"] == 400
    assert usage["cache_miss_tokens"] == 600
    assert usage["output_tokens"] == 200
    assert usage["pricing_basis"] == "deepseek_official_cny_with_discounts"


def test_billed_classifier_call_unknown_usage_uses_cny_upper_not_known(monkeypatch):
    fixed = datetime(2026, 1, 5, 10, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
    monkeypatch.setattr(time, "time", lambda: fixed)
    ctx = _Ctx()
    bad_usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "prompt_cache_hit_tokens": 99,
        "prompt_cache_miss_tokens": 0,
    }
    monkeypatch.setattr(quotas, "work_slot", lambda *args, **kwargs: _Slot(_response(bad_usage)))

    parsed, usage, fallback = tender_file_roles._billed_classifier_call(
        ctx,
        lambda: None,
        {"model": provider.DEEPSEEK_DIRECT_MODEL, "messages": [], "max_tokens": 100},
        "sk-test-secret-123",
    )

    assert parsed is not None and fallback is None
    assert ctx.settlements == []
    assert usage["provider_calls"] == 1
    assert usage["known_usage_calls"] == 0
    assert usage["unknown_usage_calls"] == 1
    upper_usd = Decimal(usage["estimated_cost_usd"])
    assert upper_usd == Decimal(usage["unknown_reserved_usd"]) == Decimal(usage["reserved_upper_usd"])
    assert Decimal(usage["known_usage_cost_estimate_usd"]) == 0
    assert Decimal(usage["estimated_cost_cny"]) == legacy_usd_to_peak_cny(upper_usd)
    assert Decimal(usage["known_usage_cost_cny"]) == 0
    assert Decimal(usage["peak_list_cost_cny"]) == legacy_usd_to_peak_cny(upper_usd)
    assert Decimal(usage["off_peak_saved_cny"]) == 0
    assert Decimal(usage["cache_saved_cny"]) == 0
    assert usage["peak_calls"] == usage["off_peak_calls"] == 0
    assert usage["cache_hit_tokens"] == usage["cache_miss_tokens"] == usage["output_tokens"] == 0
    assert usage["pricing_basis"] == "legacy_peak_conversion"


def test_roles_accounting_rejects_bad_values_and_deducts_budget():
    accounting = semi_finished_runner._tender_file_roles_accounting(_roles_known())
    assert accounting["provider_calls"] == 1
    budget = RunBudget(
        max_model_calls=3,
        max_ocr_pages=7,
        max_estimated_usd=Decimal("1.00"),
        max_execution_seconds=99,
    )
    deducted = semi_finished_runner._deduct_tender_file_roles_budget(budget, accounting)
    assert deducted.max_model_calls == 2
    assert deducted.max_estimated_usd == Decimal("0.995")
    assert deducted.max_ocr_pages == 7
    assert deducted.max_execution_seconds == 99

    bad_cases = [
        {**_roles_known(), "estimated_cost_usd": "oops"},
        {**_roles_known(), "known_usage_calls": 0},
        {**_roles_known(), "estimated_cost_cny": "-1"},
        {**_roles_known(), "known_usage_cost_cny": "0.03"},
        "not-a-dict",
    ]
    for bad in bad_cases:
        with pytest.raises(provider.ProviderFailure):
            semi_finished_runner._tender_file_roles_accounting(bad)


def test_merge_roles_money_accumulates_sdk_cny_discounts_and_tokens():
    sdk = _sdk_money()
    accounting = semi_finished_runner._tender_file_roles_accounting(_roles_known())
    merged = semi_finished_runner._merge_tender_file_roles_money(sdk, accounting)

    assert merged["provider_calls"] == 2
    assert merged["known_usage_calls"] == 2
    assert merged["unknown_usage_calls"] == 0
    assert merged["estimated_cost_usd"] == pytest.approx(0.015)
    assert merged["known_usage_cost_estimate_usd"] == pytest.approx(0.015)
    assert merged["unknown_reserved_usd"] == 0
    assert merged["estimated_cost_cny"] == pytest.approx(0.08)
    assert merged["known_usage_cost_cny"] == pytest.approx(0.08)
    assert merged["peak_list_cost_cny"] == pytest.approx(0.09)
    assert merged["off_peak_saved_cny"] == pytest.approx(0.01)
    assert merged["cache_saved_cny"] == pytest.approx(0.005)
    assert merged["peak_calls"] == 1
    assert merged["off_peak_calls"] == 1
    assert merged["cache_hit_tokens"] == 500
    assert merged["cache_miss_tokens"] == 800
    assert merged["output_tokens"] == 150
    assert sdk["provider_calls"] == 1

    summary = semi_finished_runner._cny_money_summary(merged, ocr_cny=Decimal("0.01"))
    assert summary["estimated_cost_cny"] == pytest.approx(0.08)
    assert summary["known_usage_cost_cny"] == pytest.approx(0.08)
    assert summary["peak_list_cost_cny"] == pytest.approx(0.09)
    assert summary["off_peak_saved_cny"] == pytest.approx(0.01)
    assert summary["cache_saved_cny"] == pytest.approx(0.005)
    assert summary["peak_calls"] == 1
    assert summary["off_peak_calls"] == 1
    assert summary["cache_hit_tokens"] == 500
    assert summary["cache_miss_tokens"] == 800
    assert summary["output_tokens"] == 150
    assert summary["total_cost_cny"] == pytest.approx(0.09)


def test_merge_roles_unknown_keeps_upper_separate_from_known_sdk_fields():
    accounting = semi_finished_runner._tender_file_roles_accounting(_roles_unknown())
    merged = semi_finished_runner._merge_tender_file_roles_money(_sdk_money(), accounting)

    assert merged["provider_calls"] == 2
    assert merged["known_usage_calls"] == 1
    assert merged["unknown_usage_calls"] == 1
    assert merged["estimated_cost_usd"] == pytest.approx(0.03)
    assert merged["known_usage_cost_estimate_usd"] == pytest.approx(0.01)
    assert merged["unknown_reserved_usd"] == pytest.approx(0.02)
    assert merged["estimated_cost_cny"] == pytest.approx(0.173333333)
    assert merged["known_usage_cost_cny"] == pytest.approx(0.04)
    assert merged["peak_list_cost_cny"] == pytest.approx(0.183333333)
    assert merged["off_peak_saved_cny"] == pytest.approx(0.01)
    assert merged["cache_saved_cny"] == pytest.approx(0.002)
    assert merged["peak_calls"] == 0
    assert merged["off_peak_calls"] == 1
    assert merged["cache_hit_tokens"] == 400
    assert merged["cache_miss_tokens"] == 600
    assert merged["output_tokens"] == 100


def test_no_role_calls_preserve_money_budget_and_summary():
    assert semi_finished_runner._tender_file_roles_accounting(None) is None
    assert semi_finished_runner._tender_file_roles_accounting({}) is None
    zero = {
        "provider_calls": 0,
        "known_usage_calls": 0,
        "unknown_usage_calls": 0,
        "estimated_cost_usd": "0",
        "known_usage_cost_estimate_usd": "0",
        "unknown_reserved_usd": "0",
        "reserved_upper_usd": "0",
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }
    assert semi_finished_runner._tender_file_roles_accounting(zero) is None

    budget = RunBudget(
        max_model_calls=3,
        max_ocr_pages=7,
        max_estimated_usd=Decimal("1.00"),
        max_execution_seconds=99,
    )
    assert semi_finished_runner._deduct_tender_file_roles_budget(budget, None) is budget

    sdk = _sdk_money()
    merged = semi_finished_runner._merge_tender_file_roles_money(sdk, None)
    assert merged is sdk
    assert semi_finished_runner._cny_money_summary(merged) == semi_finished_runner._cny_money_summary(sdk)
    assert semi_finished_runner._tender_file_roles_stats(None) == {
        "tender_file_roles_reserved_upper_usd": "0",
        "tender_file_roles_provider_calls": 0,
        "tender_file_roles_known_usage_calls": 0,
        "tender_file_roles_unknown_usage_calls": 0,
        "tender_file_roles_estimated_cost_usd": 0.0,
        "tender_file_roles_known_usage_cost_estimate_usd": 0.0,
        "tender_file_roles_unknown_reserved_usd": 0.0,
    }
