// Both timestamps come from the local Harness process. Allow a small gap at
// stream settlement because the SDK and the cloned fetch body settle separately.
const settlementSkewMs = 1000

const usageFields = [
  ['input_tokens', 'inputTokens'],
  ['output_tokens', 'outputTokens'],
  ['cache_read_input_tokens', 'cacheReadTokens'],
  ['cache_creation_input_tokens', 'cacheWriteTokens'],
]

const count = value => Number.isSafeInteger(value) && value >= 0
const nonempty = value => typeof value === 'string' && value.trim().length > 0

function tokenTotal(usage, fields, reportedTotal) {
  if (!fields.every(field => count(usage[field]))) return null
  const total = fields.reduce((sum, field) => sum + usage[field], 0)
  return count(total) && (reportedTotal === undefined || reportedTotal === total) ? total : null
}

function matchesUsage(receipt, usage, total) {
  if (receipt.interrupted !== false || !receipt.usage) return false
  const sdkUsage = receipt.usage
  return usageFields.every(([wire, sdk]) => {
    // The SDK can omit optional cache counters. Omission only confirms zero.
    const optional = sdk === 'cacheReadTokens' || sdk === 'cacheWriteTokens'
    const value = optional && sdkUsage[sdk] === undefined ? 0 : sdkUsage[sdk]
    return value === usage[wire]
  }) && (sdkUsage.totalTokens === undefined || sdkUsage.totalTokens === total)
}

function matchingReceipt(row, traceRows, providerRows) {
  const start = row.started_ms
  if (!count(start) || !count(row.elapsed_ms) || row.compaction === true) return null
  const end = start + row.elapsed_ms
  const stepStarts = traceRows.filter(event => event.event === 'step/start'
    && count(event.time_ms) && event.time_ms <= start && count(event.seq)
    && count(event.turn) && count(event.step))
    .sort((first, second) => second.time_ms - first.time_ms || second.seq - first.seq)
  const [stepStart, previousStep] = stepStarts
  if (!stepStart || (previousStep && previousStep.session_id !== stepStart.session_id)) return null

  const inSession = event => event.session_id === stepStart.session_id
  const inStep = event => inSession(event) && event.turn === stepStart.turn && event.step === stepStart.step
  const receipts = traceRows.filter(event => event.event === 'assistant/message' && inStep(event))
  if (receipts.length !== 1) return null
  const [receipt] = receipts
  if (!count(receipt.seq) || receipt.seq <= stepStart.seq || !count(receipt.time_ms)
    || receipt.time_ms < start || Math.abs(receipt.time_ms - end) > settlementSkewMs) return null

  const anotherStep = traceRows.some(event => event.event === 'step/start' && inSession(event)
    && event.seq > stepStart.seq && event.seq < receipt.seq)
  const anotherAttempt = traceRows.some(event => inSession(event) && event.seq > stepStart.seq
    && event.seq < receipt.seq && ['assistant/attempt', 'llm/retry', 'llm/retry-started'].includes(event.event))
  if (anotherStep || anotherAttempt) return null

  // A delayed observer terminal row can follow the next request's start. The
  // SDK receipt closes the model part of this step, so that request is separate.
  const competingRequest = providerRows.some(other => nonempty(other.call_id)
    && other.call_id !== row.call_id && other.compaction !== true && count(other.started_ms)
    && other.started_ms >= stepStart.time_ms && other.started_ms <= receipt.time_ms)
  return competingRequest ? null : receipt
}

/** Return the billed token counters once a provider call has credible terminal usage. */
export function settledUsage(row, traceRows = [], providerRows = []) {
  if (row?.phase !== 'completed' || !nonempty(row.call_id) || !nonempty(row.model_message_id)
    || !nonempty(row.stop_reason) || !row.usage) return null

  const usage = Object.fromEntries(usageFields.map(([field]) => [field, row.usage[field]]))
  // DeepSeek Messages currently does not charge for cache creation separately.
  if (usage.cache_creation_input_tokens === undefined) usage.cache_creation_input_tokens = 0
  const total = tokenTotal(usage, Object.keys(usage), row.usage.total_tokens)
  if (total === null) return null
  if (row.reader_interrupted === false) return usage
  if (row.reader_interrupted !== true || usage.output_tokens === 0) return null
  if (row.message_stopped === true) return usage

  const receipt = matchingReceipt(row, traceRows, providerRows)
  return receipt && matchesUsage(receipt, usage, total) ? usage : null
}
