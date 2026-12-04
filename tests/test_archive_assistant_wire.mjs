import assert from 'node:assert/strict'
import { appendFileSync, mkdtempSync, readFileSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { setTimeout as delay } from 'node:timers/promises'
import test from 'node:test'
import { installArchiveWire, reconcileArchiveUsage, usdToNanos } from '../src/company_bid/platform/archive_assistant_wire.mjs'

const endpoint = 'https://api.deepseek.com/anthropic/v1/messages'
const turn = 'a'.repeat(32)
const secret = 'fixture-credential-never-persisted'
const body = (tool = 'mcp__archive__archive_search') => JSON.stringify({ model: 'deepseek-flash', stream: true,
  max_tokens: 100, messages: [{ role: 'user', content: 'Synthetic prompt' }], tools: [{ name: tool }] })

function fixture(t, send, enableReceipt = false) {
  const directory = mkdtempSync(join(tmpdir(), 'archive-wire-'))
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original; rmSync(directory, { recursive: true, force: true }) })
  const ledger = join(directory, 'ledger.sqlite3'), policy = join(directory, 'policy.json'), trace = join(directory, 'wire.jsonl')
  const protocol = enableReceipt ? join(directory, 'protocol.jsonl') : undefined
  writeFileSync(policy, JSON.stringify({ turn_id: turn, deadline_ms: Date.now() + 15000, max_calls: 4, max_tool_steps: 3 }))
  installArchiveWire({ ledger, policy, trace, protocol, cap: '.15', secrets: [secret] }, send)
  return { ledger, policy, trace, protocol }
}

function sse({ complete = true } = {}) {
  const events = [
    { type: 'message_start', message: { id: 'synthetic', model: 'deepseek-flash',
      usage: { input_tokens: 16, cache_read_input_tokens: 4, output_tokens: 1 } } },
    { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 5 } },
    ...(complete ? [{ type: 'message_stop' }] : []),
  ]
  return new Response(events.map(v => `data: ${JSON.stringify(v)}\n\n`).join(''), { headers: { 'content-type': 'text/event-stream' } })
}

async function row(file) {
  for (let attempt = 0; attempt < 100; attempt++) {
    const db = new DatabaseSync(file)
    try {
      const result = db.prepare("SELECT * FROM calls WHERE operation='archive_harness_model'").get()
      if (result?.state !== 'reserved') return result
    } finally { db.close() }
    await delay(10)
  }
  assert.fail('The mock wire did not finish settlement')
}

test('reserves before the official transport and settles real integer counters', async t => {
  let attempts = 0
  const { ledger, trace } = fixture(t, async (_url, init) => {
    attempts++
    const db = new DatabaseSync(ledger)
    try { assert.equal(db.prepare('SELECT state FROM calls').get().state, 'reserved') }
    finally { db.close() }
    assert.equal(init.redirect, 'manual')
    return sse()
  })
  await (await fetch(endpoint, { method: 'POST', body: body() })).text()
  const result = await row(ledger)
  assert.equal(result.charged_upper, '0.000010824')
  assert.equal(result.state, 'completed')
  assert.equal(attempts, 1)
  const evidence = JSON.parse(result.evidence)
  assert.equal(evidence.turn_id, turn)
  assert.equal(evidence.automatic_retries, 0)
  assert.match(evidence.request_sha256, /^[a-f0-9]{64}$/)
  assert.match(evidence.response_sha256, /^[a-f0-9]{64}$/)
  const log = readFileSync(trace, 'utf8')
  assert(!log.includes(secret) && !log.includes('Synthetic prompt'))
})

test('an unknown stream keeps the reservation and blocks another automatic attempt', async t => {
  let attempts = 0
  const { ledger } = fixture(t, async () => { attempts++; return sse({ complete: false }) })
  await (await fetch(endpoint, { method: 'POST', body: body() })).text()
  await assert.rejects(fetch(endpoint, { method: 'POST', body: body() }), /archive_wire_call_limit/)
  const result = await row(ledger)
  assert.equal(result.state, 'usage_unknown')
  assert.equal(result.charged_upper, null)
  assert.equal(attempts, 1)
})

test('recovers the interrupted observer through one exact pinned-SDK terminal receipt', async t => {
  const { ledger, protocol, trace } = fixture(t, async () => {
    appendFileSync(protocol, `${JSON.stringify({ event: 'sdk_terminal_receipt', turn_id: turn, time_ms: Date.now(),
      seq: 2, turn: 1, step: 1, stop_reason: 'end_turn', usage: { input_tokens: 16, output_tokens: 5,
        cache_read_input_tokens: 4, cache_creation_input_tokens: 0, total_tokens: 25 } })}\n`)
    return sse({ complete: false })
  }, true)
  writeFileSync(protocol, `${JSON.stringify({ event: 'step/start', turn_id: turn, time_ms: Date.now() - 1, seq: 1, turn: 1, step: 1 })}\n`)
  await (await fetch(endpoint, { method: 'POST', body: body() })).text()
  const result = await row(ledger)
  assert.equal(result.charged_upper, '0.000010824')
  assert.equal(JSON.parse(result.evidence).settlement_source, 'pinned_sdk_terminal_receipt')
  assert.match(readFileSync(trace, 'utf8'), /usage_observer_incomplete/)

  const states = readFileSync(protocol, 'utf8').trim().split('\n').map(JSON.parse)
  const evidence = JSON.parse(result.evidence)
  assert(reconcileArchiveUsage(evidence, states, []))
  assert.equal(reconcileArchiveUsage(evidence, [...states, states[1]], []), null)
  assert.equal(reconcileArchiveUsage({ ...evidence, compaction: true }, states, []), null)
  assert.equal(reconcileArchiveUsage(evidence, states, [{ phase: 'started', turn_id: turn, call_id: 'competing',
    started_ms: evidence.started_ms }]), null)
})

test('shared existing OCR reservations count against the wave limit before dispatch', async t => {
  const { ledger } = fixture(t, () => assert.fail('Budget exhaustion must stop before dispatch'))
  const db = new DatabaseSync(ledger)
  try {
    db.exec('CREATE TABLE calls(call_id TEXT PRIMARY KEY,operation TEXT,reserved TEXT,charged_upper TEXT,state TEXT,evidence TEXT,created_at TEXT)')
    db.prepare('INSERT INTO calls VALUES(?, ?, ?, ?, ?, ?, ?)').run('ocr', 'archive_ocr', '0.149', null, 'reserved', '{}', '')
  } finally { db.close() }
  await assert.rejects(fetch(endpoint, { method: 'POST', body: body() }), /archive_budget_exceeded/)
  assert.equal(usdToNanos('1E-10'), 1n)
})

test('rejects alternate tools, credentials and egress', async t => {
  fixture(t, () => assert.fail('Rejected traffic must not leave the process'))
  await assert.rejects(fetch('https://api.deepseek.com/models'), /archive_wire_destination/)
  await assert.rejects(fetch('https://example.test/anthropic/v1/messages', { method: 'POST', body: body() }), /archive_wire_destination/)
  await assert.rejects(fetch(endpoint, { method: 'POST', body: body('bash') }), /archive_wire_tools/)
  const active = JSON.parse(body().replace('Synthetic prompt', secret))
  // Reinstall to give the malformed credential its own fresh turn.
  fixture(t, () => assert.fail('Credential-shaped body must be blocked'))
  await assert.rejects(fetch(endpoint, { method: 'POST', body: JSON.stringify(active) }), /archive_wire_invalid/)
})
