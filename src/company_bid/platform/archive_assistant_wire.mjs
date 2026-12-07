// Budget and egress policy for the pinned SDK. This module runs before its CLI.
import { createHash, randomUUID } from 'node:crypto'
import { dirname, isAbsolute } from 'node:path'
import { appendFileSync, mkdirSync, readFileSync } from 'node:fs'
import { DatabaseSync } from 'node:sqlite'
import { setTimeout as delay } from 'node:timers/promises'

const defaultLimit = 150_000_000n
const inputPrice = 300n
const cachePrice = 6n
const outputPrice = 1200n
// Official DeepSeek Flash RMB rates in nano-CNY/token:
// Peak: ¥2.00 miss / ¥0.04 hit / ¥8.00 out; Off-peak (50% discount): ¥1.00 / ¥0.02 / ¥4.00.
const peakInputCny = 2000n
const peakCacheCny = 40n
const peakOutputCny = 8000n
const offPeakInputCny = 1000n
const offPeakCacheCny = 20n
const offPeakOutputCny = 4000n
const cnHolidays = new Set([
  '2026-01-01', '2026-01-02', '2026-01-03',
  '2026-02-15', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20', '2026-02-21', '2026-02-22', '2026-02-23',
  '2026-04-04', '2026-04-05', '2026-04-06',
  '2026-05-01', '2026-05-02', '2026-05-03', '2026-05-04', '2026-05-05',
  '2026-06-19', '2026-06-20', '2026-06-21',
  '2026-09-25', '2026-09-26', '2026-09-27',
  '2026-10-01', '2026-10-02', '2026-10-03', '2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07',
  '2027-01-01', '2027-01-02', '2027-01-03',
  '2027-02-05', '2027-02-06', '2027-02-07', '2027-02-08', '2027-02-09', '2027-02-10', '2027-02-11', '2027-02-12', '2027-02-13',
  '2027-04-03', '2027-04-04', '2027-04-05',
  '2027-05-01', '2027-05-02', '2027-05-03', '2027-05-04', '2027-05-05',
  '2027-06-09', '2027-09-15',
  '2027-10-01', '2027-10-02', '2027-10-03', '2027-10-04', '2027-10-05', '2027-10-06', '2027-10-07',
])
const beijingTierAt = ms => {
  if (!Number.isFinite(ms) || ms <= 0) return 'peak'
  const bj = new Date(ms + 8 * 3600 * 1000)
  const day = bj.getUTCDay()
  if (day === 0 || day === 6) return 'off_peak'
  const iso = bj.toISOString().slice(0, 10)
  const extra = (process.env.COMPANY_BID_DEEPSEEK_HOLIDAYS || '').split(',').map(s => s.trim()).filter(Boolean)
  if (cnHolidays.has(iso) || extra.includes(iso)) return 'off_peak'
  const hour = bj.getUTCHours()
  return ((hour >= 9 && hour < 12) || (hour >= 14 && hour < 18)) ? 'peak' : 'off_peak'
}
const tokenCostCny = (usage, startedMs) => {
  const miss = BigInt(usage.input_tokens + usage.cache_creation_input_tokens)
  const hit = BigInt(usage.cache_read_input_tokens)
  const out = BigInt(usage.output_tokens)
  const tier = beijingTierAt(startedMs)
  const peak = miss * peakInputCny + hit * peakCacheCny + out * peakOutputCny
  const actual = tier === 'off_peak'
    ? miss * offPeakInputCny + hit * offPeakCacheCny + out * offPeakOutputCny
    : peak
  const cacheSaved = hit * (tier === 'off_peak' ? (offPeakInputCny - offPeakCacheCny) : (peakInputCny - peakCacheCny))
  return {
    currency: 'CNY',
    pricing_tier: tier,
    settled_cny: asUsd(actual),
    peak_cny: asUsd(peak),
    off_peak_saved_cny: asUsd(peak - actual),
    cache_saved_cny: asUsd(cacheSaved),
  }
}
const tokenLimit = 256_000
const outputLimit = 8192
const official = 'https://api.deepseek.com/anthropic/v1/messages'
const fields = new Set(['model', 'system', 'messages', 'max_tokens', 'stream', 'tools', 'tool_choice',
  'temperature', 'top_p', 'top_k', 'stop_sequences', 'thinking', 'output_config'])
const usageKeys = ['input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens']
const integer = value => Number.isSafeInteger(value) && value >= 0
const hash = value => createHash('sha256').update(value).digest('hex')
const allowedTool = name => name === 'ask_user_question' || /^mcp__archive__[a-z][a-z0-9_]{0,95}$/.test(name)

// SQLite shares the exact Wave G schema/transaction protocol with Python MCP
// OCR and JSON calls. Ceiling fractions of a nanodollar are carried upward.
export function usdToNanos(value) {
  const match = /^\+?(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d{1,3}))?$/.exec(value)
  if (!match || !(match[1] || match[2]) || value.length > 90) throw Error('archive_budget_invalid')
  const exponent = Number(match[3] ?? 0) + 9 - (match[2] ?? '').length
  const digits = BigInt((match[1] || '0') + (match[2] ?? ''))
  if (exponent >= 0) return digits * 10n ** BigInt(exponent)
  const scale = 10n ** BigInt(-exponent)
  return (digits + scale - 1n) / scale
}

const asUsd = nanos => `${nanos / 1_000_000_000n}.${(nanos % 1_000_000_000n).toString().padStart(9, '0')}`

function connection(file) {
  mkdirSync(dirname(file), { recursive: true, mode: 0o700 })
  const db = new DatabaseSync(file)
  try {
    db.exec(`PRAGMA busy_timeout = 5000; PRAGMA synchronous = FULL;
      CREATE TABLE IF NOT EXISTS calls (call_id TEXT PRIMARY KEY, operation TEXT NOT NULL, reserved TEXT NOT NULL,
        charged_upper TEXT, state TEXT NOT NULL, evidence TEXT NOT NULL, created_at TEXT NOT NULL);`)
    return db
  } catch (error) {
    db.close()
    throw error
  }
}

function reserve(ledger, cap, call, inputBound, maximum) {
  const db = connection(ledger)
  let started = false
  try {
    db.exec('BEGIN IMMEDIATE')
    started = true
    const earlier = db.prepare('SELECT coalesce(charged_upper, reserved) AS usd FROM calls').all()
    const occupied = earlier.reduce((sum, row) => sum + usdToNanos(row.usd), 0n)
    const inputReserve = BigInt(inputBound) * inputPrice
    const room = cap - occupied - inputReserve
    if (room < outputPrice || Date.now() >= call.deadline_ms) throw Error('archive_budget_exceeded')
    const output = Math.min(maximum, Number(room / outputPrice))
    const upper = inputReserve + BigInt(output) * outputPrice
    const evidence = { ...call, input_bound: inputBound, max_output_tokens: output, reserved_usd: asUsd(upper) }
    db.prepare(`INSERT INTO calls VALUES (?, 'archive_harness_model', ?, NULL, 'reserved', ?, ?)`)
      .run(call.call_id, asUsd(upper), JSON.stringify(evidence), new Date().toISOString())
    db.exec('COMMIT')
    started = false
    return evidence
  } finally {
    if (started) db.exec('ROLLBACK')
    db.close()
  }
}

function finish(ledger, evidence, state, amount = null) {
  const db = connection(ledger)
  try {
    const result = db.prepare(`UPDATE calls SET state=?, charged_upper=?, evidence=?
      WHERE call_id=? AND state='reserved'`)
      .run(state, amount === null ? null : asUsd(amount), JSON.stringify(evidence), evidence.call_id)
    if (result.changes !== 1) throw Error('archive_wire_ledger_changed')
  } finally {
    db.close()
  }
}

function readPolicy(file) {
  const policy = JSON.parse(readFileSync(file, 'utf8'))
  if (!/^[a-f0-9]{32}$/.test(policy.turn_id ?? '') || !integer(policy.deadline_ms) || Date.now() >= policy.deadline_ms
      || !integer(policy.max_calls) || policy.max_calls < 1 || policy.max_calls > 14) throw Error('archive_turn_unavailable')
  return policy
}

function requestBody(init, secrets) {
  if (typeof init?.body !== 'string' || secrets.some(secret => init.body.includes(secret))) throw Error('archive_wire_invalid')
  const body = JSON.parse(init.body)
  if (body?.model !== 'deepseek-flash' || body.stream !== true || !integer(body.max_tokens) || body.max_tokens === 0
      || !Array.isArray(body.messages) || Object.keys(body).some(name => !fields.has(name))) throw Error('archive_wire_invalid')
  const names = (body.tools ?? []).map(tool => tool.name)
  const compact = new Headers(init.headers).get('x-deepseek-harness-compact') === '1'
  if (names.some(name => typeof name !== 'string' || !allowedTool(name)) || (!compact && !names.length)) throw Error('archive_wire_tools')
  // Archive MCP passes text and internal IDs. Reject multimodal/offload
  // transport so no provider file upload can happen through this profile.
  for (const message of body.messages) {
    const blocks = Array.isArray(message.content) ? message.content : []
    if (blocks.some(block => block.type === 'image' || (block.type === 'tool_result'
      && Array.isArray(block.content) && block.content.some(child => child.type === 'image')))) throw Error('archive_wire_image')
  }
  const inputBound = Buffer.byteLength(init.body, 'utf8') + 4096
  if (inputBound > tokenLimit) throw Error('archive_wire_context')
  return { body, names, compact, inputBound }
}

async function observe(response, evidence) {
  const reader = response.body?.getReader()
  if (!reader) return { amount: null, trustSdk: false }
  const usage = {}
  const decoder = new TextDecoder()
  const digest = createHash('sha256')
  let pending = '', id = false, stop = false, stopReason = '', invalid = false, interrupted = false
  const consume = line => {
    if (!line.startsWith('data:')) return
    let event
    try { event = JSON.parse(line.slice(5)) } catch { invalid = true; return }
    if (event.type === 'message_start') {
      id = typeof event.message?.id === 'string' && Boolean(event.message.id)
      if (event.message?.model && event.message.model !== 'deepseek-flash') invalid = true
    }
    if (event.type === 'message_delta' && typeof event.delta?.stop_reason === 'string') stopReason = event.delta.stop_reason
    if (event.type === 'message_stop') stop = true
    if (event.type === 'error') invalid = true
    const reported = event.type === 'message_start' ? event.message?.usage : event.type === 'message_delta' ? event.usage : null
    if (reported) for (const key of [...usageKeys, 'total_tokens']) {
      if (Object.hasOwn(reported, key)) {
        if (!integer(reported[key])) invalid = true
        usage[key] = reported[key]
      }
    }
  }
  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      digest.update(value)
      const lines = (pending + decoder.decode(value, { stream: true })).split('\n')
      pending = lines.pop()
      for (const line of lines) consume(line)
      if (pending.length > 4 * 1024 * 1024) return { amount: null, trustSdk: false }
    }
    consume(pending + decoder.decode())
  } catch { interrupted = true }
  evidence.response_sha256 = digest.digest('hex')
  evidence.reader_interrupted = interrupted
  evidence.observer_end_ms = Date.now()
  evidence.wire_observed_usage = usage
  if (stopReason) evidence.wire_observed_stop = stopReason
  if (!invalid && (!id || !stop || interrupted)) return { amount: null, trustSdk: true }
  usage.cache_creation_input_tokens ??= 0
  if (invalid || !id || !stop || !['end_turn', 'tool_use', 'max_tokens', 'stop_sequence'].includes(stopReason)
      || usageKeys.some(key => !integer(usage[key]))) return { amount: null, trustSdk: false }
  const input = usage.input_tokens + usage.cache_read_input_tokens + usage.cache_creation_input_tokens
  if (!integer(input) || (usage.total_tokens !== undefined && usage.total_tokens !== input + usage.output_tokens)
      || input > evidence.input_bound || usage.output_tokens > evidence.max_output_tokens) return { amount: null, trustSdk: false }
  evidence.usage = usage
  evidence.stop_reason = stopReason
  return { amount: tokenCost(usage), trustSdk: false }
}

const tokenCost = usage => BigInt(usage.input_tokens + usage.cache_creation_input_tokens) * inputPrice
  + BigInt(usage.cache_read_input_tokens) * cachePrice + BigInt(usage.output_tokens) * outputPrice

// A native finish chunk plus its matching usage chunk is stronger than a
// possibly interrupted fetch-clone observer. Require a unique same-turn SDK
// step, a tight local timestamp window, and no competing provider dispatch.
export function reconcileArchiveUsage(call, protocol, wire) {
  if (call.http_status !== 200 || call.compaction || !integer(call.started_ms) || !integer(call.observer_end_ms)
      || call.observer_end_ms < call.started_ms || !call.turn_id || !call.call_id) return null
  const rows = protocol.filter(entry => entry.turn_id === call.turn_id)
  const starts = rows.filter(entry => entry.event === 'step/start' && integer(entry.time_ms) && entry.time_ms <= call.started_ms
    && integer(entry.turn) && integer(entry.step) && integer(entry.seq))
    .sort((first, second) => second.time_ms - first.time_ms || second.seq - first.seq)
  const [step] = starts
  if (!step) return null
  const receipts = rows.filter(entry => entry.event === 'sdk_terminal_receipt' && entry.turn === step.turn && entry.step === step.step)
  if (receipts.length !== 1) return null
  const [receipt] = receipts
  if (!integer(receipt.seq) || receipt.seq <= step.seq || !integer(receipt.time_ms) || receipt.time_ms < call.started_ms
      || Math.abs(receipt.time_ms - call.observer_end_ms) > 1000 || !['end_turn', 'tool_use'].includes(receipt.stop_reason)) return null
  if (rows.some(entry => ['step/start', 'assistant/attempt', 'llm/retry', 'llm/retry-started'].includes(entry.event)
      && entry.seq > step.seq && entry.seq < receipt.seq)) return null
  if (wire.some(entry => entry.phase === 'started' && entry.call_id !== call.call_id && entry.turn_id === call.turn_id
      && entry.started_ms >= step.time_ms && entry.started_ms <= receipt.time_ms)) return null
  const usage = receipt.usage
  if (!usageKeys.every(key => integer(usage?.[key])) || !integer(usage.total_tokens)) return null
  const input = usage.input_tokens + usage.cache_read_input_tokens + usage.cache_creation_input_tokens
  const observed = call.wire_observed_usage ?? {}
  if (usage.total_tokens !== input + usage.output_tokens || input > call.input_bound || usage.output_tokens > call.max_output_tokens
      || (call.wire_observed_stop && call.wire_observed_stop !== receipt.stop_reason)
      || usageKeys.some(key => observed[key] !== undefined && (key === 'output_tokens' && !call.wire_observed_stop
        ? observed[key] > usage[key] : observed[key] !== usage[key]))) return null
  const amount = tokenCost(usage)
  if (amount > usdToNanos(call.reserved_usd)) return null
  return { amount, usage, stopReason: receipt.stop_reason, receiptSeq: receipt.seq, stepSeq: step.seq }
}

function completedRows(path) {
  if (!path) return []
  try { return readFileSync(path, 'utf8').split('\n').slice(0, -1).filter(Boolean).map(JSON.parse) }
  catch { return [] }
}

export function installArchiveWire({ ledger, policy, trace, protocol, cap: limit, secrets = [] }, send = globalThis.fetch) {
  if (![ledger, policy, trace].every(value => typeof value === 'string' && isAbsolute(value))) throw Error('archive_wire_configuration')
  const cap = limit === undefined ? defaultLimit : usdToNanos(limit)
  let activeTurn, calls = 0, failed = false, settlement = Promise.resolve(), queue = Promise.resolve()
  const record = evidence => appendFileSync(trace, `${JSON.stringify({ at: new Date().toISOString(), ...evidence })}\n`, { flush: true, mode: 0o600 })
  const block = (code, turn) => { record({ phase: 'blocked', code, turn_id: turn }); throw Error(code) }

  globalThis.fetch = async (input, init) => {
    // A separate model catalogue is frozen in the overlay, so the SDK never
    // needs discovery. No redirects, upload, shell, proxy or generic egress.
    let url
    try { url = new URL(input instanceof Request ? input.url : input) }
    catch { return block('archive_wire_destination') }
    if (url.href !== official || (init?.method ?? (input instanceof Request ? input.method : null)) !== 'POST')
      return block('archive_wire_destination')
    const dispatch = queue.then(async () => {
      await settlement
      let turn, parsed, reservation
      try {
        turn = readPolicy(policy)
        if (turn.turn_id !== activeTurn) { activeTurn = turn.turn_id; calls = 0; failed = false }
        if (failed || calls >= turn.max_calls) throw Error('archive_wire_call_limit')
        parsed = requestBody(init, secrets.filter(Boolean))
        const call = { ...turn, call_id: randomUUID(), model: 'deepseek-flash', automatic_retries: 0, started_ms: Date.now(),
          tool_count: parsed.names.length, compaction: parsed.compact }
        reservation = reserve(ledger, cap, call, parsed.inputBound, Math.min(parsed.body.max_tokens, outputLimit))
      } catch (error) {
        failed = true
        const code = /^archive_[a-z_]+$/.test(error.message) ? error.message : 'archive_wire_unavailable'
        return block(code, turn?.turn_id)
      }
      calls++
      const body = JSON.stringify({ ...parsed.body, max_tokens: reservation.max_output_tokens })
      reservation.request_sha256 = hash(body)
      record({ phase: 'started', ...reservation })
      const finalize = (state, amount = null) => {
        if (state !== 'completed') failed = true
        if (state === 'completed' && reservation.usage) {
          Object.assign(reservation, tokenCostCny(reservation.usage, reservation.started_ms))
        }
        finish(ledger, reservation, state, amount)
        record({ phase: state, ...reservation, charged_upper_usd: amount === null ? null : asUsd(amount) })
      }
      let response
      try { response = await send(input, { ...init, body, redirect: 'manual' }) }
      catch { finalize('transport_unknown'); throw Error('archive_wire_transport') }
      reservation.http_status = response.status
      const requestId = response.headers.get('request-id') ?? response.headers.get('x-request-id')
      if (requestId) reservation.request_id_sha256 = hash(requestId)
      if (!response.ok || !response.headers.get('content-type')?.includes('text/event-stream')) {
        finalize(response.ok ? 'response_invalid' : 'http_error')
      } else {
        settlement = observe(response.clone(), reservation).then(async ({ amount, trustSdk }) => {
          if (amount === null && trustSdk && protocol) {
            record({ phase: 'usage_observer_incomplete', ...reservation })
            for (let i = 0; i < 30 && Date.now() < reservation.deadline_ms; i++) {
              const reconciled = reconcileArchiveUsage(reservation, completedRows(protocol), completedRows(trace))
              if (reconciled) {
                reservation.usage = reconciled.usage
                reservation.stop_reason = reconciled.stopReason
                reservation.sdk_receipt_seq = reconciled.receiptSeq
                reservation.sdk_step_seq = reconciled.stepSeq
                reservation.settlement_source = 'pinned_sdk_terminal_receipt'
                amount = reconciled.amount
                break
              }
              await delay(40)
            }
          }
          if (amount === null || amount > usdToNanos(reservation.reserved_usd)) finalize('usage_unknown')
          else finalize('completed', amount)
        }).catch(() => { failed = true })
      }
      return response
    })
    queue = dispatch.then(() => {}, () => {})
    return dispatch
  }
}

if (process.env.COMPANY_BID_ARCHIVE_WIRE_POLICY) {
  if (process.platform !== 'win32' && process.env.COMPANY_BID_ARCHIVE_HOST_PID) {
    const parent = Number(process.env.COMPANY_BID_ARCHIVE_HOST_PID)
    const check = () => { if (process.ppid !== parent) process.kill(-process.pid, 'SIGKILL') }
    check()
    setInterval(check, 1000).unref()
  }
  installArchiveWire({
    ledger: process.env.COMPANY_BID_ARCHIVE_WIRE_LEDGER,
    policy: process.env.COMPANY_BID_ARCHIVE_WIRE_POLICY,
    trace: process.env.COMPANY_BID_ARCHIVE_WIRE_TRACE,
    protocol: process.env.COMPANY_BID_ARCHIVE_PROTOCOL_TRACE,
    cap: process.env.COMPANY_BID_ASSISTANT_MAX_USD,
    secrets: [process.env.DEEPSEEK_API_KEY, process.env.COMPANY_BID_M2_DSN, process.env.COMPANY_BID_ARCHIVE_DB_PASSWORD],
  })
}
