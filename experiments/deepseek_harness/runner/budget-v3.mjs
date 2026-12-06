// Platform's fresh-session form of the Wave D budget-v3 meter. The meter
// inherits its peak prices, token bounds, reservation ordering and fail-closed
// settlement contract. Admission does not assume a cache hit.
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import { settledUsage } from './settled-usage.mjs';

export const nanos = 1_000_000_000;
export const MAX_PLATFORM_SDK_USD = 1.00;
export const DEFAULT_MAX_TRANSIENT_FAILURES = 3;
export const RETRYABLE_HTTP_STATUSES = new Set([408, 429, 500, 502, 503, 504, 529]);
const inputPrice = 300;
const cachedPrice = 6;
const outputPrice = 1200;
// DeepSeek Flash official context window is 1,048,576 tokens (minus 32,768 max output).
// Keep a generous safety margin below 1M so large multi-attachment tenders can finish
// or trigger SDK compaction while cost_limit continues to enforce MAX_PLATFORM_SDK_USD.
export const LOCAL_INPUT_LIMIT = 960_000;
const localInputLimit = LOCAL_INPUT_LIMIT;
const outputLimit = 32_768;
const initialFrameAllowance = 4096;
const extensionFrameAllowance = 2048;
const imageAllowance = 1600;
export const peakCost = usage => inputPrice * (usage.input_tokens + usage.cache_creation_input_tokens)
    + cachedPrice * usage.cache_read_input_tokens + outputPrice * usage.output_tokens;
const inputTokens = usage => usage.input_tokens + usage.cache_creation_input_tokens + usage.cache_read_input_tokens;

export function exceedsReservation(usage, reservation) {
    return inputTokens(usage) > reservation.input_bound || usage.output_tokens > reservation.max_output
        || peakCost(usage) > reservation.reserved_nanos;
}

export function classifyUnsettled(end) {
    if (!end) return 'in_flight';
    if (end.phase === 'http_error' && RETRYABLE_HTTP_STATUSES.has(end.http_status) && !end.model_message_id) {
        return 'unbilled_transient';
    }
    if (end.phase === 'transport_error' || end.phase === 'stream_interrupted'
        || end.phase === 'missing_body' || end.phase === 'completed') {
        return 'ambiguous_transient';
    }
    return 'non_retryable';
}

export function readRows(file, { complete = false } = {}) {
    if (!fs.existsSync(file)) return [];
    const content = fs.readFileSync(file, 'utf8');
    if (complete && content && !content.endsWith('\n')) throw new Error('Incomplete final SDK ledger row');
    return content.split('\n').slice(0, -1).filter(Boolean).map(JSON.parse);
}

const positive = value => Number.isSafeInteger(value) && value > 0;
const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');

export function pairCalls(wire, reservations) {
    const started = new Map();
    const terminals = new Map();
    let mismatch = false;
    for (const row of wire) {
        if (row.phase === 'started') {
            if (typeof row.call_id !== 'string' || !row.call_id || started.has(row.call_id)) mismatch = true;
            started.set(row.call_id, row);
        } else if (row.call_id) {
            if (!started.has(row.call_id) || terminals.has(row.call_id)) mismatch = true;
            terminals.set(row.call_id, row);
        } else if (['blocked_unexpected_request', 'blocked_unexpected_destination'].includes(row.phase)) {
            mismatch = true;
        }
    }
    const starts = [...started.values()];
    if (starts.length > reservations.length) mismatch = true;
    const pairs = reservations.map((reservation, index) => {
        const start = starts[index];
        if (reservation.index !== index || !positive(reservation.input_bound) || reservation.input_bound > localInputLimit
            || !positive(reservation.max_output) || reservation.max_output > outputLimit
            || !Number.isSafeInteger(reservation.prior_peak_nanos) || reservation.prior_peak_nanos < 0
            || reservation.reserved_nanos !== reservation.input_bound * inputPrice + reservation.max_output * outputPrice
            || (start && reservation.max_output !== start.max_output_tokens)) mismatch = true;
        return { reservation, start, end: start && terminals.get(start.call_id) };
    });
    return { pairs, started: starts.length, mismatch };
}

function measure(messages, body) {
    let images = 0;
    function countImage(block) {
        if (block?.type !== 'image' || !block.source) return block;
        images++;
        if (block.source.type !== 'base64' || typeof block.source.data !== 'string') return block;
        const { data: _data, ...source } = block.source;
        return { ...block, source };
    }
    const measuredMessages = messages.map(message => {
        if (!Array.isArray(message?.content)) return message;
        const content = message.content.map(block => block?.type === 'tool_result' && Array.isArray(block.content)
            ? { ...block, content: block.content.map(countImage) } : countImage(block));
        return { ...message, content };
    });
    const encoded = JSON.stringify(body ? { ...body, messages: measuredMessages } : measuredMessages);
    return Buffer.byteLength(encoded, 'utf8') + images * imageAllowance;
}

function describe(body) {
    const { messages, max_tokens: _max, ...header } = body;
    return { headerHash: digest(header), messageHashes: messages.map(digest) };
}

function inputBound(body, current, previous) {
    const last = previous?.description;
    if (!last || last.headerHash !== current.headerHash
        || !last.messageHashes.every((hash, index) => hash === current.messageHashes[index])) {
        return measure(body.messages, body) + initialFrameAllowance;
    }
    const added = body.messages.slice(last.messageHashes.length);
    return inputTokens(previous.usage) + (added.length ? measure(added) : 0) + extensionFrameAllowance;
}

export function startPlatformMeter(config, ledger) {
    const { deadline, limit_nanos: limit, max_calls: maxCalls, output } = config;
    const maxTransient = config.max_transient_failures ?? DEFAULT_MAX_TRANSIENT_FAILURES;
    if (![deadline, limit, maxCalls].every(positive) || limit > MAX_PLATFORM_SDK_USD * nanos
        || !Number.isSafeInteger(maxTransient) || maxTransient < 0 || maxTransient > DEFAULT_MAX_TRANSIENT_FAILURES
        || !path.isAbsolute(output || '') || !path.isAbsolute(ledger || '')) {
        throw new Error('Invalid platform SDK budget configuration');
    }
    const parent = path.dirname(ledger);
    const traceFile = path.join(parent, 'sdk-trace.jsonl');
    const reserveFile = path.join(parent, 'reservations.jsonl');
    const stopFile = path.join(parent, 'budget-stop.jsonl');
    const toolsFile = path.join(output, 'tool-events.private.jsonl');
    const descriptions = [];
    const wire = globalThis.fetch;
    const append = (file, row) => fs.appendFileSync(file, JSON.stringify(row) + '\n', { flush: true });

    function stop(reason) {
        append(stopFile, { reason, at: new Date().toISOString() });
        throw new Error('Platform SDK stopped by its budget, wall clock or publish limit');
    }

    async function account(reservations) {
        let wireRows;
        let pairs;
        for (;;) {
            wireRows = readRows(ledger);
            const matched = pairCalls(wireRows, reservations);
            if (matched.mismatch) stop('reservation_reconciliation');
            if (matched.started !== reservations.length) stop('reservation_without_dispatch');
            pairs = matched.pairs;
            if (pairs.every(({ end }) => end)) break;
            if (Date.now() >= deadline) stop('in_flight_at_deadline');
            await delay(20);
        }
        let trace = readRows(traceFile);
        let occupied = 0;
        let transientFailures = 0;
        let previous;
        for (const { reservation, end } of pairs) {
            let usage = settledUsage(end, trace, wireRows);
            if (!usage && end.phase === 'completed' && end.reader_interrupted === true) {
                for (let wait = 0; wait < 20 && !usage && Date.now() < deadline; wait++) {
                    await delay(50);
                    trace = readRows(traceFile);
                    usage = settledUsage(end, trace, wireRows);
                }
            }
            if (usage) {
                if (exceedsReservation(usage, reservation)) stop('usage_exceeds_reservation');
                occupied += peakCost(usage);
                previous = { usage, description: descriptions[reservation.index] };
                continue;
            }
            const kind = classifyUnsettled(end);
            if (kind === 'non_retryable' || kind === 'in_flight') stop('unknown_dispatched_usage');
            transientFailures++;
            if (transientFailures > maxTransient) {
                stop(maxTransient === 0 ? 'unknown_dispatched_usage' : 'transient_retry_limit');
            }
            if (kind === 'ambiguous_transient') occupied += reservation.reserved_nanos;
        }
        return { occupied, previous };
    }

    async function reserve(init) {
        if (fs.existsSync(stopFile)) throw new Error('Platform SDK session is already stopped');
        if (Date.now() >= deadline) stop('wall_clock');
        const reservations = readRows(reserveFile);
        if (reservations.length >= maxCalls) stop('call_limit');
        const publishes = readRows(toolsFile).filter(row => row.tool === 'draft_publish');
        const lastPublish = publishes.length ? publishes[publishes.length - 1] : null;
        if (lastPublish && !lastPublish.ok && lastPublish.publish_outcome?.kind === 'tool_error'
            && lastPublish.publish_outcome?.internal_error === true) {
            stop('publish_internal_error');
        }
        const maxPublishAttempts = Number.isInteger(config.max_publish_attempts) && config.max_publish_attempts >= 1
            ? config.max_publish_attempts : 6;
        if (publishes.length >= maxPublishAttempts && publishes.slice(-maxPublishAttempts).every(row => !row.ok)) {
            stop('publish_limit');
        }
        if (publishes.length >= 3) {
            const recent = publishes.slice(-2);
            const sigA = recent[0]?.publish_outcome?.finding_signature;
            const sigB = recent[1]?.publish_outcome?.finding_signature;
            if (!recent[0].ok && !recent[1].ok && typeof sigA === 'string' && sigA.length > 0 && sigA === sigB) {
                stop('publish_limit');
            }
        }
        let body;
        try { body = JSON.parse(init?.body); } catch { stop('invalid_request'); }
        if (body?.model !== 'deepseek-flash' || !positive(body.max_tokens) || !Array.isArray(body.messages)) {
            stop('invalid_request');
        }
        const { occupied, previous } = await account(reservations);
        const description = describe(body);
        const bound = inputBound(body, description, previous);
        if (bound > localInputLimit) stop('input_context_limit');
        const available = Math.floor((limit - occupied - bound * inputPrice) / outputPrice);
        if (available < 1) stop('cost_limit');
        if (Date.now() >= deadline) stop('wall_clock');
        const max = Math.min(body.max_tokens, outputLimit, available);
        append(reserveFile, { index: descriptions.length, input_bound: bound, max_output: max,
            reserved_nanos: bound * inputPrice + max * outputPrice, prior_peak_nanos: occupied,
            soft_warning: occupied >= Math.floor(limit * 0.6) });
        descriptions.push(description);
        return max === body.max_tokens ? init : { ...init, body: JSON.stringify({ ...body, max_tokens: max }) };
    }

    // Only serialise admission through the wire observer's synchronous started
    // event. SDK consumption and settlement of each response remain unchanged.
    let dispatch = Promise.resolve();
    globalThis.fetch = async function fetchBudgeted(input, init) {
        const url = new URL(input instanceof Request ? input.url : input);
        if (url.origin !== 'https://api.deepseek.com' || url.pathname !== '/anthropic/v1/messages') return wire(input, init);
        const launch = dispatch.then(async () => ({ response: wire(input, await reserve(init)) }));
        dispatch = launch.then(() => {}, () => {});
        const { response } = await launch;
        return response;
    };
}

// Importing the helper in the settlement subprocess has no side effects.
if (process.env.BID_PLATFORM_BUDGET) {
    const config = JSON.parse(fs.readFileSync(process.env.BID_PLATFORM_BUDGET, 'utf8'));
    startPlatformMeter(config, process.env.DSH_COMPARISON_HTTP_LEDGER);
}
