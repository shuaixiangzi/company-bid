import { appendFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'

// Observation and egress checks only. The published Harness still builds,
// sends, interprets, and retries its own model requests.
const send = globalThis.fetch
const ledger = process.env.DSH_COMPARISON_HTTP_LEDGER
const namespace = process.env.DSH_COMPARISON_MCP_NAMESPACE
const numericUsageKeys = [
  'input_tokens', 'output_tokens', 'cache_creation_input_tokens',
  'cache_read_input_tokens', 'cache_creation', 'reasoning_tokens',
  'total_tokens', 'prompt_tokens', 'completion_tokens',
]

function record(row) {
  appendFileSync(ledger, JSON.stringify({ at: new Date().toISOString(), ...row }) + '\n')
}

function collectUsage(target, reported) {
  for (const key of numericUsageKeys) {
    const value = reported?.[key]
    if (Number.isFinite(value)) target[key] = value
  }
}

async function observeStream(response, info) {
  const reader = response.body?.getReader()
  if (!reader) return record({ ...info, phase: 'missing_body' })
  const decoder = new TextDecoder()
  const usage = {}
  let messageId
  let returnedModel
  let stopReason
  let pending = ''
  let stopped = false
  let providerError = false
  let readerInterrupted = false
  function observeLine(line) {
    if (!line.startsWith('data:')) return
    let event
    try { event = JSON.parse(line.slice(5).trim()) } catch { return }
    if (event.type === 'message_start') {
      messageId = event.message?.id
      returnedModel = event.message?.model
      collectUsage(usage, event.message?.usage)
    }
    if (event.type === 'message_delta') {
      stopReason = event.delta?.stop_reason ?? stopReason
      collectUsage(usage, event.usage)
    }
    if (event.type === 'message_stop') stopped = true
    if (event.type === 'error') providerError = true
  }
  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      pending += decoder.decode(value, { stream: true })
      const lines = pending.split('\n')
      pending = lines.pop()
      for (const line of lines) observeLine(line)
      if (stopped) {
        void reader.cancel().catch(() => {})
        break
      }
    }
    if (!stopped) observeLine(pending + decoder.decode())
  } catch {
    readerInterrupted = true
  }
  const completed = !providerError && (stopped || typeof stopReason === 'string')
  record({
    ...info, phase: completed ? 'completed' : 'stream_interrupted',
    model_message_id: messageId, returned_model: returnedModel, stop_reason: stopReason,
    message_stopped: stopped, reader_interrupted: readerInterrupted,
    elapsed_ms: Date.now() - info.started_ms, usage,
  })
}

globalThis.fetch = async function fetchObserved(input, init) {
  const url = new URL(input instanceof Request ? input.url : input)
  const method = init?.method ?? (input instanceof Request ? input.method : 'GET')
  const listing = method === 'GET' && url.pathname === '/models'
  const messages = method === 'POST' && url.pathname === '/anthropic/v1/messages'
  if (url.origin === 'https://api.deepseek.com' && url.pathname.startsWith('/anthropic/v1/files')) {
    record({ phase: 'file_storage_blocked_inline_fallback' })
    throw new Error('The comparison permits images inline without persistent remote files')
  }
  if (url.origin !== 'https://api.deepseek.com' || url.search || (!listing && !messages)) {
    record({ phase: 'blocked_unexpected_destination' })
    throw new Error('The comparison only permits the official DeepSeek model endpoint')
  }
  if (listing) return send(input, init)

  const body = JSON.parse(init.body)
  const names = (body.tools ?? []).map(tool => tool.name)
  const images = (body.messages ?? []).flatMap(message => message.content ?? [])
    .flatMap(block => block.type === 'tool_result' ? (block.content ?? []) : [block])
    .filter(block => block.type === 'image')
  const compaction = new Headers(init.headers).get('x-deepseek-harness-compact') === '1'
  const allowed = name => typeof name === 'string' && name.startsWith(`mcp__${namespace}__`)
  const suppliedKeys = Object.keys(body)
  const blockedKeys = suppliedKeys.filter(key => ![
    'model', 'system', 'messages', 'max_tokens', 'stream', 'tools', 'tool_choice',
    'temperature', 'top_p', 'top_k', 'stop_sequences', 'thinking', 'output_config',
  ].includes(key))
  if ((!compaction && names.length === 0) || names.some(name => !allowed(name)) || blockedKeys.length > 0) {
    record({ phase: 'blocked_unexpected_request', tools: names, extra_fields: blockedKeys })
    throw new Error('The comparison requires only the configured MCP tools and model fields')
  }

  const info = {
    call_id: randomUUID(), started_ms: Date.now(), model: body.model,
    tools: names, compaction, thinking: body.thinking?.type, effort: body.output_config?.effort,
    inline_images: images.filter(block => block.source?.type === 'base64').length,
    file_images: images.filter(block => block.source?.type === 'file').length,
    max_output_tokens: body.max_tokens,
  }
  record({ ...info, phase: 'started' })
  try {
    const response = await send(input, init)
    info.http_status = response.status
    info.request_id = response.headers.get('request-id') ?? response.headers.get('x-request-id')
    if (response.ok) {
      if (!response.headers.get('content-type')?.includes('text/event-stream')) {
        record({ ...info, phase: 'non_stream_response', elapsed_ms: Date.now() - info.started_ms })
      } else {
        void observeStream(response.clone(), info)
      }
    } else {
      record({ ...info, phase: 'http_error', elapsed_ms: Date.now() - info.started_ms })
    }
    return response
  } catch (error) {
    record({ ...info, phase: 'transport_error', elapsed_ms: Date.now() - info.started_ms })
    throw error
  }
}
