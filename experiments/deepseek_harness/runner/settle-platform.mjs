import path from 'node:path';
import { nanos, peakCost, readRows } from './budget-v3.mjs';
import { settledUsage } from './settled-usage.mjs';

const [directory] = process.argv.slice(2);
const wire = readRows(path.join(directory, 'provider-calls.jsonl'));
const trace = readRows(path.join(directory, 'sdk-trace.jsonl'));
const reservations = readRows(path.join(directory, 'reservations.jsonl'));
const started = wire.filter(row => row.phase === 'started');
const terminal = new Map();
let mismatch = new Set(started.map(row => row.call_id)).size !== started.length || started.length > reservations.length
    || wire.some(row => ['blocked_unexpected_request', 'blocked_unexpected_destination'].includes(row.phase));
for (const row of wire) {
    if (row.phase === 'started' || !row.call_id) continue;
    if (terminal.has(row.call_id)) mismatch = true;
    terminal.set(row.call_id, row);
}
let known = 0;
let unknown = 0;
let knownNanos = 0;
let unknownNanos = 0;
let overReservation = false;
for (const [i, reserve] of reservations.entries()) {
    const start = started[i];
    const end = start && terminal.get(start.call_id);
    const usage = settledUsage(end, trace, wire);
    if (reserve.index !== i || !Number.isSafeInteger(reserve.reserved_nanos) || reserve.reserved_nanos <= 0
        || (start && reserve.max_output !== start.max_output_tokens)) mismatch = true;
    if (usage) {
        known++;
        const cost = peakCost(usage);
        knownNanos += cost;
        if (cost > reserve.reserved_nanos) overReservation = true;
    } else {
        unknown++;
        unknownNanos += reserve.reserved_nanos;
    }
}
const finished = trace.filter(row => row.event === 'runtime_finished').at(-1);
process.stdout.write(JSON.stringify({
    provider_calls: started.length,
    known_usage_calls: known,
    unknown_usage_calls: unknown,
    estimated_cost_usd: (knownNanos + unknownNanos) / nanos,
    known_usage_cost_estimate_usd: knownNanos / nanos,
    unknown_reserved_usd: unknownNanos / nanos,
    reconciled: !mismatch,
    over_reservation: overReservation,
    completed_turn: finished?.returncode === 0 && finished?.finish_reason === 'completed',
}));
