import path from 'node:path';
import { exceedsReservation, nanos, pairCalls, peakCost, readRows } from './budget-v3.mjs';
import { settledUsage } from './settled-usage.mjs';

const [directory] = process.argv.slice(2);
const rows = name => readRows(path.join(directory, name), { complete: true });
const wire = rows('provider-calls.jsonl');
const trace = rows('sdk-trace.jsonl');
const reservations = rows('reservations.jsonl');
const budgetStops = rows('budget-stop.jsonl');
const { pairs, started, mismatch } = pairCalls(wire, reservations);
let known = 0;
const unreserved = Math.max(0, started - reservations.length);
let unknown = unreserved;
let inFlight = 0;
let unstarted = 0;
let knownNanos = 0;
let unknownNanos = 0;
let unstartedNanos = 0;
let maxAdmissionNanos = 0;
let overReservation = false;
let priorMismatch = false;
for (const { reservation, start, end } of pairs) {
    const reserved = Number.isSafeInteger(reservation.reserved_nanos) && reservation.reserved_nanos > 0
        ? reservation.reserved_nanos : 0;
    if (reservation.prior_peak_nanos !== knownNanos) priorMismatch = true;
    maxAdmissionNanos = Math.max(maxAdmissionNanos, knownNanos + reserved);
    if (!start) {
        unstarted++;
        unstartedNanos += reserved;
        continue;
    }
    const usage = settledUsage(end, trace, wire);
    if (usage) {
        known++;
        knownNanos += peakCost(usage);
        if (exceedsReservation(usage, reservation)) overReservation = true;
    } else {
        unknown++;
        if (!end) inFlight++;
        unknownNanos += reserved;
    }
}
const events = event => trace.filter(row => row.event === event);
const [intent] = events('prompt_intent');
const [receipt] = events('prompt_receipt');
const [turnStart] = events('turn/start');
const [turnEnd] = events('turn/end');
const [finished] = events('runtime_finished');
const oneTurn = ['prompt_intent', 'prompt_receipt', 'turn/start', 'turn/end', 'runtime_finished']
    .every(event => events(event).length === 1);
const completedTurn = oneTurn && /^[a-f0-9]{64}$/.test(intent.prompt_sha256)
    && typeof receipt.messageId === 'string' && receipt.messageId.length > 0
    && [intent, receipt, turnStart, turnEnd, finished].every(row => row.session_id === finished.session_id)
    && trace.indexOf(intent) < trace.indexOf(receipt) && trace.indexOf(receipt) < trace.indexOf(finished)
    && trace.indexOf(intent) < trace.indexOf(turnStart) && trace.indexOf(turnStart) < trace.indexOf(turnEnd)
    && trace.indexOf(turnEnd) < trace.indexOf(finished)
    && Number.isSafeInteger(turnStart.turn) && turnStart.turn === turnEnd.turn
    && turnEnd.finish_reason === 'completed' && finished.returncode === 0 && finished.finish_reason === 'completed';
process.stdout.write(JSON.stringify({
    provider_calls: started,
    known_usage_calls: known,
    unknown_usage_calls: unknown,
    in_flight_calls: inFlight,
    unreserved_calls: unreserved,
    unstarted_reservations: unstarted,
    estimated_cost_usd: (knownNanos + unknownNanos + unstartedNanos) / nanos,
    known_usage_cost_estimate_usd: knownNanos / nanos,
    unknown_reserved_usd: unknownNanos / nanos,
    unstarted_reserved_usd: unstartedNanos / nanos,
    maximum_admission_usd: maxAdmissionNanos / nanos,
    reconciled: !mismatch && !priorMismatch && unstarted === 0 && known === started,
    budget_stop_reason: budgetStops[0]?.reason ?? (budgetStops.length ? 'invalid_stop' : null),
    over_reservation: overReservation,
    completed_turn: completedTurn,
}));
