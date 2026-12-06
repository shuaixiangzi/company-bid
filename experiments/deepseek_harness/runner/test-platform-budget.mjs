import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { LOCAL_INPUT_LIMIT, readRows, startPlatformMeter } from './budget-v3.mjs';

const url = 'https://api.deepseek.com/anthropic/v1/messages';
const init = { body: JSON.stringify({ model: 'deepseek-flash', max_tokens: 200, messages: [] }) };
const usage = { input_tokens: 15, output_tokens: 9, cache_read_input_tokens: 12 };
const settle = fileURLToPath(new URL('./settle-platform.mjs', import.meta.url));

function isolated(t) {
    const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'sdk-budget-test-'));
    const fetch = globalThis.fetch;
    t.after(() => {
        globalThis.fetch = fetch;
        for (const name of fs.readdirSync(directory)) fs.unlinkSync(path.join(directory, name));
        fs.rmdirSync(directory);
    });
    return {
        directory,
        ledger: path.join(directory, 'provider-calls.jsonl'),
        append(name, row) { fs.appendFileSync(path.join(directory, name), JSON.stringify(row) + '\n'); },
        reservations() { return readRows(path.join(directory, 'reservations.jsonl')); },
        summary() {
            const result = spawnSync(process.execPath, [settle, directory], { encoding: 'utf8' });
            assert.equal(result.status, 0, result.stderr);
            return JSON.parse(result.stdout);
        },
    };
}

function meter(directory, ledger, overrides = {}) {
    startPlatformMeter({ deadline: Date.now() + 5000, limit_nanos: 1_000_000_000, max_calls: 8, output: directory, ...overrides }, ledger);
}

function completedTurnTrace(fixture) {
    const trace = (event, data) => fixture.append('sdk-trace.jsonl', { event, session_id: 'fixture', ...data });
    trace('prompt_intent', { prompt_sha256: 'a'.repeat(64) });
    trace('prompt_receipt', { messageId: 'message-1' });
    trace('turn/start', { turn: 1 });
    trace('turn/end', { turn: 1, finish_reason: 'completed' });
    trace('runtime_finished', { returncode: 0, finish_reason: 'completed' });
}

function dispatchReceipt(init, count) {
    return { call_id: `call-${count}`, phase: 'started', started_ms: Date.now(),
        max_output_tokens: JSON.parse(init.body).max_tokens };
}

function terminal(start, interrupted = false) {
    return { ...start, phase: 'completed', model_message_id: `message-${start.call_id}`,
        elapsed_ms: Date.now() - start.started_ms, stop_reason: 'tool_use', reader_interrupted: interrupted, usage };
}

function knownWire(fixture) {
    let calls = 0;
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        fixture.append('provider-calls.jsonl', terminal(start));
        return new Response();
    };
}

const requestBody = messages => ({ model: 'deepseek-flash', max_tokens: 200, messages });
const request = body => fetch(url, { body: JSON.stringify(body) });
const userText = content => ({ role: 'user', content });

test('reserves UTF-8 bytes and framing for multibyte tender text and exact-prefix extensions', async t => {
    const fixture = isolated(t);
    knownWire(fixture);
    meter(fixture.directory, fixture.ledger);
    const base = [userText('资格“响应”😀\n'), userText('现场人员'.repeat(2000))];
    const initial = requestBody(base);
    await request(initial);
    const newMessage = userText('核对情况与证明😀');
    await request(requestBody([...base, newMessage]));
    const changed = requestBody([base[0], userText('合同条款'.repeat(2000)), newMessage]);
    await request(changed);
    const changedHeader = { ...changed, system: '新商务系统提示' };
    await request(changedHeader);
    const [first, extension, replacement, newHeader] = fixture.reservations();
    const textBytes = value => Buffer.byteLength(JSON.stringify(value), 'utf8');
    assert.ok(textBytes(initial) > JSON.stringify(initial).length);
    assert.equal(first.input_bound, textBytes(initial) + 4096);
    assert.equal(extension.input_bound, usage.input_tokens + usage.cache_read_input_tokens + textBytes([newMessage]) + 2048);
    assert.ok(extension.input_bound < first.input_bound);
    assert.equal(replacement.input_bound, textBytes(changed) + 4096);
    assert.equal(newHeader.input_bound, textBytes(changedHeader) + 4096);
});

test('counts an inline source image by its allowance and includes tool schema text verbatim', async t => {
    const fixture = isolated(t);
    knownWire(fixture);
    meter(fixture.directory, fixture.ledger);
    const source = { type: 'base64', media_type: 'image/png', data: 'a'.repeat(300000) };
    const message = image => userText([{ type: 'tool_result', tool_use_id: 'ocr', content: [image] }]);
    const image = { type: 'image', source };
    const imageDescription = { type: 'image', source: { ...source, data: '原件摘录'.repeat(1000) } };
    const body = { ...requestBody([message(image)]), tools: [{ name: 'fixture', input_schema: imageDescription }] };
    await request(body);
    const { data: _data, ...imageMetadata } = source;
    const reduced = { ...body, messages: [message({ ...image, source: imageMetadata })] };
    assert.equal(fixture.reservations()[0].input_bound, Buffer.byteLength(JSON.stringify(reduced), 'utf8') + 4096 + 1600);
});

for (const withPrefix of [false, true]) {
    test(`denies oversized multibyte input before dispatch ${withPrefix ? 'with' : 'without'} a settled prefix`, async t => {
        const fixture = isolated(t);
        knownWire(fixture);
        meter(fixture.directory, fixture.ledger);
        const base = withPrefix ? [userText('原招标书')] : [];
        if (withPrefix) await request(requestBody(base));
        const oversized = requestBody([...base, userText('标书'.repeat(161000))]);
        assert.ok(JSON.stringify(oversized).length < LOCAL_INPUT_LIMIT);
        assert.ok(Buffer.byteLength(JSON.stringify(oversized), 'utf8') > LOCAL_INPUT_LIMIT);
        await assert.rejects(request(oversized), /stopped by its budget/);
        assert.equal(fixture.reservations().length, withPrefix ? 1 : 0);
        const summary = fixture.summary();
        assert.equal(summary.provider_calls, withPrefix ? 1 : 0);
        assert.equal(summary.unstarted_reservations, 0);
        assert.equal(summary.budget_stop_reason, 'input_context_limit');
    });
}

test('allows large cached-prefix sessions above 256k tokens within the 1M Flash window and budget cap', async t => {
    const fixture = isolated(t);
    let calls = 0;
    const largeUsage = { input_tokens: 200, output_tokens: 150, cache_read_input_tokens: 260_000 };
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        fixture.append('provider-calls.jsonl', { ...terminal(start), usage: largeUsage });
        return new Response();
    };
    meter(fixture.directory, fixture.ledger);
    const largeBase = [userText('标书'.repeat(45000))];
    await request(requestBody(largeBase));
    await request(requestBody([...largeBase, userText('最终发稿确认')]));
    completedTurnTrace(fixture);
    assert.equal(calls, 2);
    const reservations = fixture.reservations();
    assert.equal(reservations.length, 2);
    assert.ok(reservations[0].input_bound > 256_000 && reservations[0].input_bound < LOCAL_INPUT_LIMIT);
    assert.ok(reservations[1].input_bound > 256_000 && reservations[1].input_bound < LOCAL_INPUT_LIMIT);
    const summary = fixture.summary();
    assert.equal(summary.reconciled, true);
    assert.equal(summary.budget_stop_reason, null);
    assert.equal(summary.provider_calls, 2);
    assert.ok(summary.maximum_admission_usd <= 1.0);
});

test('non-retryable unknown usage stops the next provider dispatch immediately', async t => {
    const fixture = isolated(t);
    let calls = 0;
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        fixture.append('provider-calls.jsonl', { ...start, phase: 'http_error', http_status: 400 });
        return new Response('', { status: 400 });
    };
    meter(fixture.directory, fixture.ledger);
    await fetch(url, init);
    await assert.rejects(fetch(url, init), /stopped by its budget/);
    assert.equal(calls, 1);
    const summary = fixture.summary();
    assert.equal(summary.reconciled, false);
    assert.equal(summary.unknown_usage_calls, 1);
    assert.equal(summary.unstarted_reservations, 0);
    assert.equal(summary.in_flight_calls, 0);
    assert.equal(summary.budget_stop_reason, 'unknown_dispatched_usage');
    assert.ok(summary.unknown_reserved_usd > 0);
});

test('allows bounded transient retries with conservative accounting and enforces the ceiling', async t => {
    const fixture = isolated(t);
    assert.throws(() => startPlatformMeter({
        deadline: Date.now() + 5000, limit_nanos: 1_000_000_001, max_calls: 5, output: fixture.directory,
    }, fixture.ledger), /Invalid platform SDK budget configuration/);

    let calls = 0;
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        if (calls === 1) {
            fixture.append('provider-calls.jsonl', { ...start, phase: 'http_error', http_status: 503 });
            return new Response('', { status: 503 });
        }
        if (calls === 2) {
            fixture.append('provider-calls.jsonl', { ...start, phase: 'stream_interrupted' });
            return new Response();
        }
        if (calls === 3) {
            fixture.append('provider-calls.jsonl', { ...terminal(start, true), message_stopped: true });
            return new Response();
        }
        fixture.append('provider-calls.jsonl', terminal(start));
        return new Response();
    };
    meter(fixture.directory, fixture.ledger);
    await fetch(url, init);
    await fetch(url, init);
    await fetch(url, init);
    await fetch(url, init);
    completedTurnTrace(fixture);
    assert.equal(calls, 4);
    const reservations = fixture.reservations();
    assert.equal(reservations[1].prior_peak_nanos, 0);
    assert.equal(reservations[2].prior_peak_nanos, reservations[1].reserved_nanos);
    const summary = fixture.summary();
    assert.equal(summary.reconciled, true);
    assert.equal(summary.provider_calls, 4);
    assert.equal(summary.known_usage_calls, 2);
    assert.equal(summary.unknown_usage_calls, 1);
    assert.equal(summary.unbilled_transient_calls, 1);
    assert.equal(summary.ambiguous_transient_calls, 1);
    assert.equal(summary.transient_retry_calls, 2);
    assert.ok(summary.estimated_cost_usd > summary.known_usage_cost_estimate_usd);
    assert.ok(summary.maximum_admission_usd <= 1.0);
});

test('stops once transient failures exceed the bounded retry cap', async t => {
    const fixture = isolated(t);
    let calls = 0;
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        fixture.append('provider-calls.jsonl', { ...start, phase: 'transport_error' });
        throw new Error('Synthetic transport failure');
    };
    meter(fixture.directory, fixture.ledger, { max_transient_failures: 2 });
    await assert.rejects(fetch(url, init), /Synthetic transport failure/);
    await assert.rejects(fetch(url, init), /Synthetic transport failure/);
    await assert.rejects(fetch(url, init), /Synthetic transport failure/);
    await assert.rejects(fetch(url, init), /stopped by its budget/);
    assert.equal(calls, 3);
    const summary = fixture.summary();
    assert.equal(summary.reconciled, false);
    assert.equal(summary.unknown_usage_calls, 3);
    assert.equal(summary.ambiguous_transient_calls, 3);
    assert.equal(summary.budget_stop_reason, 'transient_retry_limit');
});

test('stops on reported input above the reservation even when cache pricing keeps the estimate lower', async t => {
    const fixture = isolated(t);
    let calls = 0;
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        fixture.append('provider-calls.jsonl', { ...terminal(start), usage: { ...usage, cache_read_input_tokens: 5000 } });
        return new Response();
    };
    meter(fixture.directory, fixture.ledger);
    await fetch(url, init);
    await assert.rejects(fetch(url, init), /stopped by its budget/);
    assert.equal(calls, 1);
    const summary = fixture.summary();
    assert.equal(summary.known_usage_calls, 1);
    assert.equal(summary.over_reservation, true);
    assert.equal(summary.budget_stop_reason, 'usage_exceeds_reservation');
    assert.ok(summary.estimated_cost_usd < summary.maximum_admission_usd);
});

test('waits for the prior stream and its delayed SDK receipt before making a second dispatch', async t => {
    const fixture = isolated(t);
    let calls = 0;
    globalThis.fetch = async (_url, payload) => {
        const start = dispatchReceipt(payload, ++calls);
        fixture.append('provider-calls.jsonl', start);
        if (calls === 1) {
            const step = { event: 'step/start', session_id: 'fixture', seq: 1, time_ms: start.started_ms - 1, turn: 1, step: 1 };
            fixture.append('sdk-trace.jsonl', step);
            setTimeout(() => fixture.append('provider-calls.jsonl', terminal(start, true)), 70);
            setTimeout(() => fixture.append('sdk-trace.jsonl', {
                ...step, event: 'assistant/message', seq: 2, time_ms: Date.now(), interrupted: false,
                usage: { inputTokens: 15, outputTokens: 9, cacheReadTokens: 12 },
            }), 140);
        } else {
            fixture.append('provider-calls.jsonl', terminal(start));
        }
        return new Response();
    };
    meter(fixture.directory, fixture.ledger);
    await fetch(url, init);
    const pending = fetch(url, init);
    assert.equal(calls, 1);
    await pending;
    assert.equal(calls, 2);
    assert.equal(fixture.summary().known_usage_calls, 2);
    assert.equal(fixture.summary().reconciled, true);
});

test('distinguishes an undelivered reservation from a dispatched request awaiting terminal usage', async t => {
    const fixture = isolated(t);
    const reserve = { index: 0, input_bound: 10, max_output: 20, reserved_nanos: 27000, prior_peak_nanos: 0 };
    fixture.append('reservations.jsonl', reserve);
    let summary = fixture.summary();
    assert.equal(summary.reconciled, false);
    assert.equal(summary.unstarted_reservations, 1);
    assert.equal(summary.unknown_usage_calls, 0);
    assert.equal(summary.unstarted_reserved_usd, 0.000027);
    fixture.append('provider-calls.jsonl', dispatchReceipt({ body: JSON.stringify({ max_tokens: 20 }) }, 1));
    summary = fixture.summary();
    assert.equal(summary.reconciled, false);
    assert.equal(summary.unstarted_reservations, 0);
    assert.equal(summary.unknown_usage_calls, 1);
    assert.equal(summary.in_flight_calls, 1);
    assert.equal(summary.unknown_reserved_usd, 0.000027);
    fs.appendFileSync(fixture.ledger, '{"phase":"completed"');
    assert.throws(() => readRows(fixture.ledger, { complete: true }), /Incomplete final SDK ledger row/);
    assert.equal(readRows(fixture.ledger).length, 1);
});

test('requires an SDK prompt receipt and a single completed turn', t => {
    const fixture = isolated(t);
    const trace = (event, data) => fixture.append('sdk-trace.jsonl', { event, session_id: 'fixture', ...data });
    trace('prompt_intent', { prompt_sha256: 'a'.repeat(64) });
    trace('turn/start', { turn: 1 });
    trace('turn/end', { turn: 1, finish_reason: 'completed' });
    trace('runtime_finished', { returncode: 0, finish_reason: 'completed' });
    assert.equal(fixture.summary().completed_turn, false);
    trace('prompt_receipt', { messageId: 'message-1' });
    assert.equal(fixture.summary().completed_turn, false);
    const traceFile = path.join(fixture.directory, 'sdk-trace.jsonl');
    const rows = readRows(traceFile);
    fs.writeFileSync(traceFile, [...rows.slice(0, -2), rows.at(-1), rows.at(-2)]
        .map(row => JSON.stringify(row) + '\n').join(''));
    assert.equal(fixture.summary().completed_turn, true);
    trace('turn/start', { turn: 2 });
    assert.equal(fixture.summary().completed_turn, false);
});

test('stops immediately on internal publish tool_error without letting the model retry', async t => {
    const fixture = isolated(t);
    knownWire(fixture);
    meter(fixture.directory, fixture.ledger);
    fixture.append('tool-events.private.jsonl', {
        tool: 'draft_publish', ok: false, publish_outcome: { kind: 'tool_error', internal_error: true },
    });
    await assert.rejects(fetch(url, init), /stopped by its budget/);
    assert.equal(fixture.summary().budget_stop_reason, 'publish_internal_error');
});

test('stops early on stagnant identical finding_signature after 3 publish attempts', async t => {
    const fixture = isolated(t);
    knownWire(fixture);
    meter(fixture.directory, fixture.ledger);
    fixture.append('tool-events.private.jsonl', {
        tool: 'draft_publish', ok: false, publish_outcome: { kind: 'guardrail_rejected', finding_signature: 'sig-1' },
    });
    fixture.append('tool-events.private.jsonl', {
        tool: 'draft_publish', ok: false, publish_outcome: { kind: 'guardrail_rejected', finding_signature: 'sig-2' },
    });
    await fetch(url, init);
    fixture.append('tool-events.private.jsonl', {
        tool: 'draft_publish', ok: false, publish_outcome: { kind: 'guardrail_rejected', finding_signature: 'sig-2' },
    });
    await assert.rejects(fetch(url, init), /stopped by its budget/);
    assert.equal(fixture.summary().budget_stop_reason, 'publish_limit');
});

test('allows up to 6 distinct guardrail_rejected attempts before hitting publish_limit', async t => {
    const fixture = isolated(t);
    knownWire(fixture);
    meter(fixture.directory, fixture.ledger);
    for (let i = 1; i <= 5; i++) {
        fixture.append('tool-events.private.jsonl', {
            tool: 'draft_publish', ok: false, publish_outcome: { kind: 'guardrail_rejected', finding_signature: `sig-${i}` },
        });
    }
    await fetch(url, init);
    fixture.append('tool-events.private.jsonl', {
        tool: 'draft_publish', ok: false, publish_outcome: { kind: 'guardrail_rejected', finding_signature: 'sig-6' },
    });
    await assert.rejects(fetch(url, init), /stopped by its budget/);
    assert.equal(fixture.summary().budget_stop_reason, 'publish_limit');
});
