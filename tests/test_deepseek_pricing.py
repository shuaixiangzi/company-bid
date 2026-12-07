"""Tests for official DeepSeek RMB (CNY) pricing with peak/off-peak 50% and cache-hit discounts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from company_bid.deepseek_pricing import (
    BEIJING_TZ,
    OCR_PAGE_PRICE_CNY,
    deepseek_cost_cny,
    legacy_usd_to_peak_cny,
    pricing_tier_at,
    recalculate_session_cny,
)


def _bj(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BEIJING_TZ)


def test_beijing_peak_and_off_peak_windows():
    # Monday 2026-12-07 (normal workday)
    assert pricing_tier_at(_bj(2026, 12, 7, 8, 59)) == "off_peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 9, 0)) == "peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 11, 59)) == "peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 12, 0)) == "off_peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 13, 59)) == "off_peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 14, 0)) == "peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 17, 59)) == "peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 18, 0)) == "off_peak"
    assert pricing_tier_at(_bj(2026, 12, 7, 23, 30)) == "off_peak"
    # Weekend all day off-peak (Saturday 2026-12-05 & Sunday 2026-12-06)
    assert pricing_tier_at(_bj(2026, 12, 5, 10, 30)) == "off_peak"
    assert pricing_tier_at(_bj(2026, 12, 6, 15, 0)) == "off_peak"
    # China statutory holidays all day off-peak (even on weekdays)
    assert pricing_tier_at(_bj(2026, 5, 1, 10, 0)) == "off_peak"   # Labor Day Fri
    assert pricing_tier_at(_bj(2026, 10, 1, 15, 0)) == "off_peak"  # National Day Thu
    assert pricing_tier_at(_bj(2027, 2, 8, 10, 0)) == "off_peak"   # Spring Festival Mon
    assert pricing_tier_at(_bj(2027, 6, 9, 10, 0)) == "off_peak"   # Dragon Boat Wed
    # Missing timestamp conservatively defaults to peak
    assert pricing_tier_at(None) == "peak"


def test_custom_holiday_env_override(monkeypatch):
    # Tuesday 2028-01-04 normally peak at 10:00 CST
    dt = _bj(2028, 1, 4, 10, 0)
    assert pricing_tier_at(dt) == "peak"
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_HOLIDAYS", "2028-01-04")
    assert pricing_tier_at(dt) == "off_peak"


def test_deepseek_flash_exact_cny_peak_and_off_peak_openai_and_anthropic():
    # 1M cache hit + 1M cache miss + 1M output
    openai_usage = {
        "prompt_tokens": 2_000_000,
        "prompt_cache_hit_tokens": 1_000_000,
        "prompt_cache_miss_tokens": 1_000_000,
        "completion_tokens": 1_000_000,
    }
    anthropic_usage = {
        "input_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "cache_creation_input_tokens": 0,
        "output_tokens": 1_000_000,
    }

    # Peak: 0.04 + 2.00 + 8.00 = ¥10.04; cache saves 1M * (2.00 - 0.04) = ¥1.96
    peak = deepseek_cost_cny(openai_usage, at=_bj(2026, 12, 7, 10, 0))
    assert peak is not None
    assert peak["pricing_tier"] == "peak"
    assert peak["peak_cost_cny"] == Decimal("10.04")
    assert peak["actual_cost_cny"] == Decimal("10.04")
    assert peak["off_peak_saved_cny"] == Decimal("0.00")
    assert peak["cache_saved_cny"] == Decimal("1.96")

    # Off-peak (50% discount): 0.02 + 1.00 + 4.00 = ¥5.02; off-peak saves ¥5.02; cache saves ¥0.98
    off = deepseek_cost_cny(anthropic_usage, at=_bj(2026, 12, 7, 8, 30))
    assert off is not None
    assert off["pricing_tier"] == "off_peak"
    assert off["peak_cost_cny"] == Decimal("10.04")
    assert off["actual_cost_cny"] == Decimal("5.02")
    assert off["off_peak_saved_cny"] == Decimal("5.02")
    assert off["cache_saved_cny"] == Decimal("0.98")


def test_legacy_usd_to_peak_cny_exact_ratio():
    assert legacy_usd_to_peak_cny("0.30") == Decimal("2.000000000")
    assert legacy_usd_to_peak_cny("0.006") == Decimal("0.040000000")
    assert legacy_usd_to_peak_cny("1.20") == Decimal("8.000000000")
    assert legacy_usd_to_peak_cny("0.000225") == OCR_PAGE_PRICE_CNY


def test_recalculate_session_cny_mixed_peak_and_off_peak(tmp_path: Path):
    wire = tmp_path / "provider-calls.jsonl"
    peak_ms = int(_bj(2026, 12, 7, 9, 40).timestamp() * 1000)
    off_ms = int(_bj(2026, 12, 7, 8, 38).timestamp() * 1000)
    rows = [
        {
            "phase": "completed",
            "model": "deepseek-flash",
            "started_ms": peak_ms,
            "usage": {"input_tokens": 100_000, "cache_read_input_tokens": 500_000, "cache_creation_input_tokens": 0, "output_tokens": 10_000},
        },
        {
            "phase": "completed",
            "model": "deepseek-flash",
            "started_ms": off_ms,
            "usage": {"input_tokens": 100_000, "cache_read_input_tokens": 500_000, "cache_creation_input_tokens": 0, "output_tokens": 10_000},
        },
    ]
    wire.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    res = recalculate_session_cny(wire)
    assert res is not None
    assert res["peak_calls"] == 1
    assert res["off_peak_calls"] == 1
    # Single call peak cost = 0.20 + 0.02 + 0.08 = ¥0.30; off-peak = ¥0.15; total = ¥0.45
    assert Decimal(res["peak_list_cost_cny"]) == Decimal("0.60")
    assert Decimal(res["known_usage_cost_cny"]) == Decimal("0.45")
    assert Decimal(res["off_peak_saved_cny"]) == Decimal("0.15")


def test_python_and_js_pricing_parity():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not found in PATH")
    js_path = Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness" / "runner" / "deepseek-pricing.mjs"
    cases = [
        (_bj(2026, 12, 7, 9, 39), {"input_tokens": 22_576, "cache_read_input_tokens": 189_312, "cache_creation_input_tokens": 0, "output_tokens": 16_532}),
        (_bj(2026, 12, 7, 8, 38), {"input_tokens": 105_440, "cache_read_input_tokens": 7_066_752, "cache_creation_input_tokens": 0, "output_tokens": 67_581}),
        (_bj(2026, 10, 1, 10, 0), {"input_tokens": 50_000, "cache_read_input_tokens": 200_000, "cache_creation_input_tokens": 0, "output_tokens": 12_000}),
        (_bj(2026, 12, 6, 15, 0), {"input_tokens": 112_975, "cache_read_input_tokens": 11_707_264, "cache_creation_input_tokens": 0, "output_tokens": 104_938}),
    ]
    payload = [{"ms": int(dt.timestamp() * 1000), "usage": u} for dt, u in cases]
    script = f"""
import {{ deepseekFlashCostNanosCny, CNY_NANOS }} from {json.dumps(js_path.as_uri())};
const cases = {json.dumps(payload)};
console.log(JSON.stringify(cases.map(c => deepseekFlashCostNanosCny(c.usage, c.ms))));
"""
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    js_results = json.loads(proc.stdout)
    for (dt, u), js in zip(cases, js_results, strict=True):
        py = deepseek_cost_cny(u, at=dt)
        assert py is not None
        assert js["tier"] == py["pricing_tier"]
        assert Decimal(js["actualNanos"]) / Decimal(1_000_000_000) == py["actual_cost_cny"]
        assert Decimal(js["peakNanos"]) / Decimal(1_000_000_000) == py["peak_cost_cny"]
        assert Decimal(js["offPeakSavedNanos"]) / Decimal(1_000_000_000) == py["off_peak_saved_cny"]
        assert Decimal(js["cacheSavedNanos"]) / Decimal(1_000_000_000) == py["cache_saved_cny"]
