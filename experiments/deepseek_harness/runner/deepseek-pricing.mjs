// Official DeepSeek RMB (CNY) pricing & Beijing-time peak/off-peak (50% discount) helper.
// Mirrors src/company_bid/deepseek_pricing.py bit-for-bit.
//
// Official RMB published pricing (https://api-docs.deepseek.com/zh-cn/quick_start/pricing):
// - deepseek-flash (CNY per 1,000,000 tokens):
//   * Peak (Beijing UTC+8, Mon-Fri 09:00-12:00 & 14:00-18:00, excluding China statutory holidays):
//       cache_hit  = ¥0.04 (40 nano-CNY / token)
//       cache_miss = ¥2.00 (2000 nano-CNY / token)
//       output     = ¥8.00 (8000 nano-CNY / token)
//   * Off-peak (50% discount — all other weekday hours, weekends all day, China statutory holidays all day):
//       cache_hit  = ¥0.02 (20 nano-CNY / token)
//       cache_miss = ¥1.00 (1000 nano-CNY / token)
//       output     = ¥4.00 (4000 nano-CNY / token)

export const CNY_NANOS = 1_000_000_000;
export const PEAK_INPUT_CNY_NANOS = 2000;
export const PEAK_CACHE_CNY_NANOS = 40;
export const PEAK_OUTPUT_CNY_NANOS = 8000;
export const OFF_PEAK_INPUT_CNY_NANOS = 1000;
export const OFF_PEAK_CACHE_CNY_NANOS = 20;
export const OFF_PEAK_OUTPUT_CNY_NANOS = 4000;
export const DEEPSEEK_PRICING_SOURCE = 'https://api-docs.deepseek.com/zh-cn/quick_start/pricing';

function dateRange(startIso, endIso) {
    const out = [];
    const cur = new Date(`${startIso}T00:00:00Z`);
    const end = new Date(`${endIso}T00:00:00Z`);
    while (cur <= end) {
        out.push(cur.toISOString().slice(0, 10));
        cur.setUTCDate(cur.getUTCDate() + 1);
    }
    return out;
}

// Official State Council China statutory holidays:
// - 2026: 国办发明电〔2025〕7号
// - 2027: 国办发明电〔2026〕10号
const BASE_HOLIDAYS = new Set([
    ...dateRange('2026-01-01', '2026-01-03'),
    ...dateRange('2026-02-15', '2026-02-23'),
    ...dateRange('2026-04-04', '2026-04-06'),
    ...dateRange('2026-05-01', '2026-05-05'),
    ...dateRange('2026-06-19', '2026-06-21'),
    ...dateRange('2026-09-25', '2026-09-27'),
    ...dateRange('2026-10-01', '2026-10-07'),
    ...dateRange('2027-01-01', '2027-01-03'),
    ...dateRange('2027-02-05', '2027-02-13'),
    ...dateRange('2027-04-03', '2027-04-05'),
    ...dateRange('2027-05-01', '2027-05-05'),
    '2027-06-09',
    '2027-09-15',
    ...dateRange('2027-10-01', '2027-10-07'),
]);

function holidaySet() {
    const raw = (process.env.COMPANY_BID_DEEPSEEK_HOLIDAYS || '').trim();
    if (!raw) return BASE_HOLIDAYS;
    const merged = new Set(BASE_HOLIDAYS);
    for (const part of raw.split(',')) {
        const s = part.trim();
        if (s) merged.add(s);
    }
    return merged;
}

function toEpochMs(at) {
    if (typeof at === 'number' && Number.isFinite(at) && at > 0) {
        return at >= 100_000_000_000 ? at : at * 1000;
    }
    if (typeof at === 'string' && at.trim()) {
        const parsed = Date.parse(at);
        if (Number.isFinite(parsed)) return parsed;
    }
    return null;
}

/** Return 'peak' or 'off_peak' (50% discount) in Beijing time (UTC+8). */
export function pricingTierAt(at) {
    const ms = toEpochMs(at);
    if (ms === null) return 'peak';
    // Shift UTC ms by +8h and read UTC fields to obtain Beijing wall-clock time without OS TZ dependency.
    const bj = new Date(ms + 8 * 3600 * 1000);
    const day = bj.getUTCDay(); // 0=Sun, 6=Sat
    if (day === 0 || day === 6) return 'off_peak';
    const isoDate = bj.toISOString().slice(0, 10);
    if (holidaySet().has(isoDate)) return 'off_peak';
    const hour = bj.getUTCHours();
    if ((hour >= 9 && hour < 12) || (hour >= 14 && hour < 18)) return 'peak';
    return 'off_peak';
}

/** Compute exact nano-CNY breakdown for one DeepSeek Flash call. */
export function deepseekFlashCostNanosCny(usage, at) {
    const hit = Number(usage.cache_read_input_tokens ?? usage.prompt_cache_hit_tokens ?? 0);
    const miss = usage.prompt_cache_miss_tokens !== undefined
        ? Number(usage.prompt_cache_miss_tokens)
        : Number(usage.input_tokens ?? 0) + Number(usage.cache_creation_input_tokens ?? 0);
    const out = Number(usage.output_tokens ?? usage.completion_tokens ?? 0);
    const tier = pricingTierAt(at);
    const peakNanos = miss * PEAK_INPUT_CNY_NANOS + hit * PEAK_CACHE_CNY_NANOS + out * PEAK_OUTPUT_CNY_NANOS;
    const actualNanos = tier === 'off_peak'
        ? miss * OFF_PEAK_INPUT_CNY_NANOS + hit * OFF_PEAK_CACHE_CNY_NANOS + out * OFF_PEAK_OUTPUT_CNY_NANOS
        : peakNanos;
    const offPeakSavedNanos = peakNanos - actualNanos;
    const tierMissRate = tier === 'off_peak' ? OFF_PEAK_INPUT_CNY_NANOS : PEAK_INPUT_CNY_NANOS;
    const tierHitRate = tier === 'off_peak' ? OFF_PEAK_CACHE_CNY_NANOS : PEAK_CACHE_CNY_NANOS;
    const cacheSavedNanos = hit * (tierMissRate - tierHitRate);
    return {
        tier,
        hit,
        miss,
        out,
        peakNanos,
        actualNanos,
        offPeakSavedNanos,
        cacheSavedNanos,
    };
}

/** Convert peak USD nanos (300/6/1200) to peak RMB nanos (2000/40/8000): exact 20/3 ratio. */
export function peakUsdNanosToPeakCnyNanos(usdNanos) {
    return Math.ceil((usdNanos * 20) / 3);
}
