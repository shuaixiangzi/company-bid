// Platform's fresh-session form of the Wave D budget-v3 meter. The meter
// inherits its peak prices, token bounds, reservation ordering and fail-closed
// settlement contract. Admission does not assume a cache hit.
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import { settledUsage } from './settled-usage.mjs';

export const nanos = 1_000_000_000;
const inputPrice = 300;
const cachedPrice = 6;
const outputPrice = 1200;
const contextLimit = 256_000;
const outputLimit = 32_768;
export const peakCost = usage => inputPrice * (usage.input_tokens + usage.cache_creation_input_tokens)
    + cachedPrice * usage.cache_read_input_tokens + outputPrice * usage.output_tokens;

export function readRows(file) {
    if (!fs.existsSync(file)) return [];
    return fs.readFileSync(file, 'utf8').split('\n').slice(0, -1).filter(Boolean).map(JSON.parse);
}

const positive = value => Number.isSafeInteger(value) && value > 0;
const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');

function measure(value) {
    let images = 0;
    const length = JSON.stringify(value, (_key, item) => {
        if (item?.type !== 'image' || !item.source) return item;
        images++;
        const { data: _data, ...source } = item.source;
        return { ...item, source };
    }).length;
    return length + images * 1600;
}

function describe(body) {
    const { messages, max_tokens: _max, ...header } = body;
    return { headerHash: digest(header), messageHashes: messages.map(digest) };
}

function inputBound(body, current, previous) {
    if (!previous) return Math.min(contextLimit, measure(body) + 4096);
    let shared = 0;
    const last = previous.description;
    while (shared < last.messageHashes.length && last.messageHashes[shared] === current.messageHashes[shared]) shared++;
    const { messages, max_tokens: _max, ...header } = body;
    const changed = messages.slice(shared);
    const delta = !shared || last.headerHash !== current.headerHash ? measure({ ...header, messages: changed })
        : changed.length ? measure(changed) : 0;
    const priorLength = previous.usage.input_tokens + previous.usage.cache_read_input_tokens
        + previous.usage.cache_creation_input_tokens + previous.usage.output_tokens;
    return Math.min(contextLimit, priorLength + delta + 2048);
}

export function startPlatformMeter(config, ledger) {
    const { deadline, limit_nanos: limit, max_calls: maxCalls, output } = config;
    if (![deadline, limit, maxCalls].every(positive) || limit > 0.20 * nanos || !path.isAbsolute(output || '')
        || !path.isAbsolute(ledger || '')) {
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
        let started;
        let terminal;
        for (let i = 0; i < 50; i++) {
            wireRows = readRows(ledger);
            started = wireRows.filter(row => row.phase === 'started');
            terminal = new Map(wireRows.filter(row => row.call_id && row.phase !== 'started')
                .map(row => [row.call_id, row]));
            if (started.every(row => terminal.has(row.call_id))) break;
            await delay(20);
        }
        if (started.length !== reservations.length || new Set(started.map(row => row.call_id)).size !== started.length) {
            stop('reservation_reconciliation');
        }
        let trace = readRows(traceFile);
        let occupied = 0;
        let previous;
        for (const [i, start] of started.entries()) {
            const reservation = reservations[i];
            if (!positive(reservation.reserved_nanos) || reservation.max_output !== start.max_output_tokens) {
                stop('reservation_reconciliation');
            }
            const end = terminal.get(start.call_id);
            let usage = settledUsage(end, trace, wireRows);
            if (!usage && end?.phase === 'completed' && end.reader_interrupted === true) {
                for (let wait = 0; wait < 20 && !usage; wait++) {
                    await delay(50);
                    trace = readRows(traceFile);
                    usage = settledUsage(end, trace, wireRows);
                }
            }
            if (usage && peakCost(usage) > reservation.reserved_nanos) stop('usage_exceeds_reservation');
            occupied += usage ? peakCost(usage) : reservation.reserved_nanos;
            if (usage) previous = { usage, description: descriptions[i] };
        }
        return { occupied, previous };
    }

    async function reserve(init) {
        if (fs.existsSync(stopFile)) throw new Error('Platform SDK session is already stopped');
        if (Date.now() >= deadline) stop('wall_clock');
        const reservations = readRows(reserveFile);
        if (reservations.length >= maxCalls) stop('call_limit');
        const publishes = readRows(toolsFile).filter(row => row.tool === 'draft_publish');
        if (publishes.length >= 4 && publishes.slice(-4).every(row => !row.ok)) stop('publish_limit');
        let body;
        try { body = JSON.parse(init?.body); } catch { stop('invalid_request'); }
        if (body?.model !== 'deepseek-flash' || !positive(body.max_tokens) || !Array.isArray(body.messages)) {
            stop('invalid_request');
        }
        const { occupied, previous } = await account(reservations);
        const description = describe(body);
        const bound = inputBound(body, description, previous);
        const available = Math.floor((limit - occupied - bound * inputPrice) / outputPrice);
        if (available < 1) stop('cost_limit');
        if (Date.now() >= deadline) stop('wall_clock');
        const max = Math.min(body.max_tokens, outputLimit, available);
        append(reserveFile, { index: descriptions.length, input_bound: bound, max_output: max,
            reserved_nanos: bound * inputPrice + max * outputPrice, prior_peak_nanos: occupied,
            soft_warning: occupied >= Math.min(limit, 0.12 * nanos) });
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
