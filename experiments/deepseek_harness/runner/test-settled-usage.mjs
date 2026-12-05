import assert from 'node:assert/strict'
import test from 'node:test'
import { settledUsage } from './settled-usage.mjs'

const usage = {
  input_tokens: 15,
  output_tokens: 9,
  cache_read_input_tokens: 12,
  cache_creation_input_tokens: 0,
}
const sdkUsage = {
  inputTokens: 15,
  outputTokens: 9,
  cacheReadTokens: 12,
  cacheWriteTokens: 0,
  totalTokens: 36,
}
const row = {
  phase: 'completed',
  call_id: 'call-1',
  started_ms: 1019,
  elapsed_ms: 941,
  model_message_id: 'message-1',
  stop_reason: 'tool_use',
  reader_interrupted: true,
  usage,
}
const stepStart = { event: 'step/start', seq: 51, time_ms: 1000, turn: 0, step: 1 }
const receipt = {
  ...stepStart, event: 'assistant/message', seq: 55, time_ms: 1962, usage: sdkUsage, interrupted: false,
}

test('settles a complete provider stream using its terminal counters', () => {
  assert.deepEqual(settledUsage({ ...row, reader_interrupted: false }), usage)
})

test('settles a completed stream whose reader stopped after message_stop even without an SDK receipt', () => {
  assert.deepEqual(settledUsage({ ...row, reader_interrupted: true, message_stopped: true }, [stepStart]), usage)
  assert.equal(settledUsage({ ...row, reader_interrupted: true, message_stopped: false }, [stepStart]), null)
})

test('uses a matching SDK receipt when the observer stopped reading after final usage', () => {
  const providers = [{ call_id: row.call_id, phase: 'started', started_ms: row.started_ms }, row]
  assert.deepEqual(settledUsage(row, [stepStart, receipt], providers), usage)
})

test('handles a receipt already logged before a late observer terminal and adjacent calls', () => {
  const trace = [
    { ...stepStart, seq: 40, time_ms: 800, step: 0 },
    { ...receipt, seq: 45, time_ms: 995, step: 0 },
    stepStart,
    receipt,
    { ...stepStart, seq: 60, time_ms: 2000, step: 2 },
    { ...receipt, seq: 65, time_ms: 2110, step: 2 },
  ]
  const delayed = { ...row, elapsed_ms: 1100 }
  const providers = [
    { call_id: 'call-0', phase: 'started', started_ms: 810 },
    { call_id: 'call-2', phase: 'started', started_ms: 2005 },
    delayed,
  ]
  assert.deepEqual(settledUsage(delayed, trace, providers), usage)
})

test('rejects missing, interrupted, inconsistent, and ambiguous SDK receipts', () => {
  assert.equal(settledUsage(row, [stepStart]), null)
  assert.equal(settledUsage(row, [stepStart, { ...receipt, interrupted: true }]), null)
  assert.equal(settledUsage(row, [stepStart, { ...receipt, usage: { ...sdkUsage, totalTokens: 35 } }]), null)
  assert.equal(settledUsage(row, [stepStart, { ...receipt, usage: { ...sdkUsage, cacheReadTokens: 11, inputTokens: 16 } }]), null)
  assert.equal(settledUsage(row, [stepStart, receipt, { ...receipt, seq: 56 }]), null)
  assert.equal(settledUsage(row, [stepStart, { ...receipt, time_ms: 4000 }]), null)
  assert.equal(settledUsage(row, [stepStart, receipt], [{ call_id: 'competing', started_ms: 1040 }]), null)
  assert.equal(settledUsage(row, [stepStart, { ...stepStart, event: 'llm/retry-started', seq: 53 }, receipt]), null)
})

test('rejects an earlier receipt even when its usage matches the new request', () => {
  const nextStep = { ...stepStart, seq: 60, time_ms: 2050, step: 2 }
  const nextCall = { ...row, call_id: 'call-2', started_ms: 2055, elapsed_ms: 85 }
  assert.equal(settledUsage(nextCall, [stepStart, receipt, nextStep], [row, nextCall]), null)
})

test('leaves attempts with incomplete provider evidence unsettled', () => {
  const trace = [stepStart, receipt]
  for (const fields of [
    { phase: 'started' },
    { phase: 'stream_interrupted' },
    { stop_reason: ' ' },
    { model_message_id: '' },
    { reader_interrupted: undefined },
    { usage: { ...usage, output_tokens: undefined } },
    { usage: { ...usage, output_tokens: 0 } },
    { usage: { ...usage, cache_read_input_tokens: -1 } },
    { usage: { ...usage, total_tokens: 37 } },
  ]) {
    assert.equal(settledUsage({ ...row, ...fields }, trace), null)
  }
})
