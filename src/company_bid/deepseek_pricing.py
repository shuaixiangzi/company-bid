"""Official DeepSeek RMB (CNY) pricing and discount accounting.

The workbench uses DeepSeek exclusively as its external AI provider:
- Main LLM: ``deepseek-flash`` (DeepSeek-V4.1-Flash-1017)
- Document / material OCR: DeepSeek ``/v1/tools/ocr``

Official RMB published pricing (``https://api-docs.deepseek.com/zh-cn/quick_start/pricing``):
- ``deepseek-flash`` (CNY per 1,000,000 tokens):
  * Peak hours (Beijing UTC+8, Mon-Fri 09:00-12:00 & 14:00-18:00, excluding China statutory holidays):
    - Input (cache hit):  ¥0.04
    - Input (cache miss): ¥2.00
    - Output:             ¥8.00
  * Off-peak hours (50% discount — all other weekday hours, weekends all day, China statutory holidays all day):
    - Input (cache hit):  ¥0.02
    - Input (cache miss): ¥1.00
    - Output:             ¥4.00
- DeepSeek OCR API (``/v1/tools/ocr``):
  * Flat ¥1.50 per 1,000 pages (¥0.0015 / page), no peak/off-peak distinction.

Note on admission vs settlement:
- Pre-call budget reservations stay conservative at peak list prices so a call crossing
  the 08:59 -> 09:00 or 13:59 -> 14:00 Beijing boundary never exceeds its reservation.
- Post-call settlement applies the call's exact Beijing time tier (peak vs 50% off-peak)
  and exact cache-hit / cache-miss / output token counters.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
from typing import Any, Literal

DEEPSEEK_PRICING_SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing"
DEEPSEEK_PROVIDER_NAME = "deepseek"
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"

BEIJING_TZ = timezone(timedelta(hours=8))

# Exact published ratio between DeepSeek USD peak ($0.006/$0.30/$1.20) and RMB peak (¥0.04/¥2.00/¥8.00).
# Used ONLY as a conservative fallback when converting legacy USD-only records that lack raw wire logs.
DEEPSEEK_USD_TO_CNY_PEAK_RATIO = Decimal("20") / Decimal("3")

MILLION = Decimal("1000000")
OFF_PEAK_MULTIPLIER = Decimal("0.5")
OCR_PAGE_PRICE_CNY = Decimal("0.0015")

# Peak CNY per 1,000,000 tokens by model family.
MODEL_PEAK_CNY_RATES: dict[str, dict[str, Decimal]] = {
    "deepseek-flash": {
        "cache_hit": Decimal("0.04"),
        "cache_miss": Decimal("2.00"),
        "output": Decimal("8.00"),
    },
    "deepseek-v4-flash": {
        "cache_hit": Decimal("0.04"),
        "cache_miss": Decimal("2.00"),
        "output": Decimal("8.00"),
    },
    "deepseek-v4-pro": {
        "cache_hit": Decimal("0.30"),
        "cache_miss": Decimal("9.00"),
        "output": Decimal("27.00"),
    },
}


def _date_range(start_iso: str, end_iso: str) -> set[str]:
    cur = date.fromisoformat(start_iso)
    end = date.fromisoformat(end_iso)
    out: set[str] = set()
    while cur <= end:
        out.add(cur.isoformat())
        cur += timedelta(days=1)
    return out


# Official State Council China statutory holidays (全天享受 DeepSeek 空闲时段 5 折优惠):
# - 2026: 国办发明电〔2025〕7号
# - 2027: 国办发明电〔2026〕10号
CHINA_STATUTORY_HOLIDAYS: frozenset[str] = frozenset(
    # 2026
    _date_range("2026-01-01", "2026-01-03")
    | _date_range("2026-02-15", "2026-02-23")
    | _date_range("2026-04-04", "2026-04-06")
    | _date_range("2026-05-01", "2026-05-05")
    | _date_range("2026-06-19", "2026-06-21")
    | _date_range("2026-09-25", "2026-09-27")
    | _date_range("2026-10-01", "2026-10-07")
    # 2027
    | _date_range("2027-01-01", "2027-01-03")
    | _date_range("2027-02-05", "2027-02-13")
    | _date_range("2027-04-03", "2027-04-05")
    | _date_range("2027-05-01", "2027-05-05")
    | {"2027-06-09", "2027-09-15"}
    | _date_range("2027-10-01", "2027-10-07")
)


def _configured_holidays() -> frozenset[str]:
    extra_raw = os.environ.get("COMPANY_BID_DEEPSEEK_HOLIDAYS", "").strip()
    if not extra_raw:
        return CHINA_STATUTORY_HOLIDAYS
    extra = {item.strip() for item in extra_raw.split(",") if item.strip()}
    return CHINA_STATUTORY_HOLIDAYS | extra


def _to_beijing_datetime(at: datetime | int | float | str | None) -> datetime | None:
    if at is None:
        return None
    if isinstance(at, datetime):
        if at.tzinfo is None:
            return at.replace(tzinfo=timezone.utc).astimezone(BEIJING_TZ)
        return at.astimezone(BEIJING_TZ)
    if isinstance(at, (int, float)):
        if at <= 0:
            return None
        # Heuristic: values >= 1e11 are epoch milliseconds; smaller values are epoch seconds.
        seconds = float(at) / 1000.0 if at >= 100_000_000_000 else float(at)
        return datetime.fromtimestamp(seconds, tz=BEIJING_TZ)
    if isinstance(at, str):
        text = at.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc).astimezone(BEIJING_TZ)
        return parsed.astimezone(BEIJING_TZ)
    return None


def pricing_tier_at(at: datetime | int | float | str | None) -> Literal["peak", "off_peak"]:
    """Determine DeepSeek official peak vs off-peak (50% discount) tier in Beijing time.

    When ``at`` is unavailable or unparseable, conservatively returns ``"peak"``.
    """
    bj = _to_beijing_datetime(at)
    if bj is None:
        return "peak"
    # Weekends (Saturday=5, Sunday=6) are off-peak all day.
    if bj.weekday() >= 5:
        return "off_peak"
    # China statutory holidays are off-peak all day.
    if bj.date().isoformat() in _configured_holidays():
        return "off_peak"
    # Mon-Fri non-holiday peak windows: 09:00-12:00 and 14:00-18:00 Beijing time.
    if (9 <= bj.hour < 12) or (14 <= bj.hour < 18):
        return "peak"
    return "off_peak"


def extract_token_counts(usage: dict[str, Any] | None) -> tuple[int, int, int] | None:
    """Extract ``(cache_hit_tokens, cache_miss_tokens, output_tokens)`` from OpenAI or Anthropic usage dicts."""
    if not isinstance(usage, dict):
        return None
    # OpenAI / DeepSeek chat completions shape
    if "prompt_tokens" in usage and "completion_tokens" in usage:
        total = usage.get("prompt_tokens")
        hit = usage.get("prompt_cache_hit_tokens")
        miss = usage.get("prompt_cache_miss_tokens")
        output = usage.get("completion_tokens")
        if hit is None and miss is None and type(total) is int and total >= 0:
            hit, miss = 0, total
        if not all(type(x) is int and x >= 0 for x in (total, hit, miss, output)):
            return None
        if total != hit + miss:
            return None
        return hit, miss, output
    # Anthropic Messages shape (used by DeepSeek Harness SDK wire)
    if "input_tokens" in usage and "output_tokens" in usage:
        inp = usage.get("input_tokens")
        out = usage.get("output_tokens")
        hit = usage.get("cache_read_input_tokens", 0)
        create = usage.get("cache_creation_input_tokens", 0)
        if not all(type(x) is int and x >= 0 for x in (inp, out, hit, create)):
            return None
        return hit, inp + create, out
    return None


def deepseek_cost_cny(
    usage: dict[str, Any] | None,
    *,
    model: str = DEEPSEEK_DEFAULT_MODEL,
    at: datetime | int | float | str | None = None,
    force_peak: bool = False,
) -> dict[str, Any] | None:
    """Compute exact DeepSeek RMB cost including peak/off-peak 50% discount & cache-hit discount."""
    counts = extract_token_counts(usage)
    if counts is None:
        return None
    hit, miss, output = counts
    rates = MODEL_PEAK_CNY_RATES.get(model) or MODEL_PEAK_CNY_RATES[DEEPSEEK_DEFAULT_MODEL]
    tier: Literal["peak", "off_peak"] = "peak" if force_peak else pricing_tier_at(at)
    multiplier = Decimal("1") if tier == "peak" else OFF_PEAK_MULTIPLIER

    peak_cny = (hit * rates["cache_hit"] + miss * rates["cache_miss"] + output * rates["output"]) / MILLION
    actual_cny = peak_cny * multiplier
    off_peak_saved_cny = peak_cny - actual_cny
    tier_miss_rate = rates["cache_miss"] * multiplier
    tier_hit_rate = rates["cache_hit"] * multiplier
    cache_saved_cny = hit * (tier_miss_rate - tier_hit_rate) / MILLION
    peak_usd = peak_cny / DEEPSEEK_USD_TO_CNY_PEAK_RATIO

    return {
        "currency": "CNY",
        "provider": DEEPSEEK_PROVIDER_NAME,
        "model": model,
        "pricing_tier": tier,
        "discount_multiplier": str(multiplier),
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
        "output_tokens": output,
        "peak_cost_cny": peak_cny,
        "actual_cost_cny": actual_cny,
        "off_peak_saved_cny": off_peak_saved_cny,
        "cache_saved_cny": cache_saved_cny,
        "peak_cost_usd": peak_usd,
    }


def legacy_usd_to_peak_cny(usd: Decimal | int | float | str | None) -> Decimal | None:
    """Convert a legacy peak USD estimate to peak RMB using DeepSeek's exact 20/3 published ratio."""
    if usd is None:
        return None
    try:
        val = usd if isinstance(usd, Decimal) else Decimal(str(usd))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not val.is_finite() or val < 0:
        return None
    return (val * DEEPSEEK_USD_TO_CNY_PEAK_RATIO).quantize(Decimal("0.000000001"))


def _quantize_cny(val: Decimal) -> str:
    # Keep up to 9 decimal places stripped of trailing noise (at least 2 decimals for readability).
    q = val.quantize(Decimal("0.000000001"))
    text = format(q, "f").rstrip("0")
    if text.endswith("."):
        return text + "00"
    if "." in text and len(text.split(".")[1]) == 1:
        return text + "0"
    return text


def recalculate_session_cny(provider_calls_path: Path, *, default_model: str = DEEPSEEK_DEFAULT_MODEL) -> dict[str, Any] | None:
    """Recompute exact per-call discounted RMB from an immutable ``provider-calls.jsonl`` ledger."""
    if not provider_calls_path.is_file():
        return None
    try:
        lines = provider_calls_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    actual_cny = Decimal(0)
    peak_cny = Decimal(0)
    off_peak_saved_cny = Decimal(0)
    cache_saved_cny = Decimal(0)
    peak_calls = 0
    off_peak_calls = 0
    known_calls = 0
    hit_total = miss_total = out_total = 0

    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("phase") != "completed":
            continue
        usage = row.get("usage")
        if not isinstance(usage, dict):
            continue
        ts = row.get("started_ms") or row.get("at")
        model = str(row.get("model") or default_model)
        calc = deepseek_cost_cny(usage, model=model, at=ts)
        if calc is None:
            continue
        known_calls += 1
        actual_cny += calc["actual_cost_cny"]
        peak_cny += calc["peak_cost_cny"]
        off_peak_saved_cny += calc["off_peak_saved_cny"]
        cache_saved_cny += calc["cache_saved_cny"]
        hit_total += calc["cache_hit_tokens"]
        miss_total += calc["cache_miss_tokens"]
        out_total += calc["output_tokens"]
        if calc["pricing_tier"] == "off_peak":
            off_peak_calls += 1
        else:
            peak_calls += 1

    if known_calls == 0:
        return None

    return {
        "currency": "CNY",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
        "pricing_basis": "deepseek_official_cny_with_discounts",
        "known_usage_calls": known_calls,
        "peak_calls": peak_calls,
        "off_peak_calls": off_peak_calls,
        "cache_hit_tokens": hit_total,
        "cache_miss_tokens": miss_total,
        "output_tokens": out_total,
        "known_usage_cost_cny": _quantize_cny(actual_cny),
        "peak_list_cost_cny": _quantize_cny(peak_cny),
        "off_peak_saved_cny": _quantize_cny(off_peak_saved_cny),
        "cache_saved_cny": _quantize_cny(cache_saved_cny),
    }


def _find_run_provider_calls(store_root: Path, run_id: str, snapshot: dict[str, Any] | None = None) -> Path | None:
    """Locate the immutable ``provider-calls.jsonl`` for a semi-finished run if present on disk."""
    candidates: list[Path] = []
    if isinstance(snapshot, dict):
        for node in snapshot.get("nodes") or ():
            if node.get("key") != "SEMI_FINISHED":
                continue
            for attempt in reversed(node.get("attempts") or ()):
                for cap in attempt.get("captures") or ():
                    ref = cap.get("ref") or {}
                    p = ref.get("path")
                    if isinstance(p, str) and "provider-calls.jsonl" in p:
                        full = store_root / p
                        if full.is_file():
                            candidates.append(full)
    if candidates:
        return candidates[0]

    # Resolve work_id via semi-finished-progress.json or deterministic digest([run_id, attempt_id])[:24]
    work_ids: list[str] = []
    progress_file = store_root / "runs" / run_id / "semi-finished-progress.json"
    if progress_file.is_file():
        try:
            saved = json.loads(progress_file.read_text(encoding="utf-8"))
            wid = saved.get("work_id")
            if isinstance(wid, str) and wid and all(ch in "0123456789abcdef" for ch in wid.lower()):
                work_ids.append(wid)
        except (OSError, ValueError):
            pass
    if isinstance(snapshot, dict):
        try:
            from .storage import digest as _storage_digest
            for node in snapshot.get("nodes") or ():
                if node.get("key") == "SEMI_FINISHED":
                    for attempt in reversed(node.get("attempts") or ()):
                        aid = attempt.get("attempt_id")
                        if isinstance(aid, str) and aid:
                            work_ids.append(_storage_digest([run_id, aid])[:24])
        except Exception:
            pass
    work_ids.append(run_id[:24])

    for wid in dict.fromkeys(work_ids):
        sess_dir = store_root / "dsh" / wid / "sdk" / "sessions"
        if sess_dir.is_dir():
            found = sorted(sess_dir.glob("*/provider-calls.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)
            if found:
                return found[0]
    return None


def recalculate_run_cny(store_root: Path, run_id: str, snapshot: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Recompute exact discounted RMB breakdown for a semi-finished run from its wire ledger."""
    wire_path = _find_run_provider_calls(store_root, run_id, snapshot)
    if wire_path is None:
        return None
    return recalculate_session_cny(wire_path)
