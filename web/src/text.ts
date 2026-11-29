// Shared text formatting.

/** "cannot_compare" as "cannot compare". */
export const words = (value: string) => value.replaceAll('_', ' ')

export const usd = (value: number) => `US$${value.toFixed(4)}`

export const clock = (time: string | Date) => new Date(time).toLocaleTimeString([], { hour12: false })

const LONG_HEX = /\b[0-9a-f]{20,}\b/g
const MAX_VALUE = 90

/** Long hashes cut to their first characters. */
export const shortHashes = (text: string) => text.replace(LONG_HEX, (hex) => `${hex.slice(0, 8)}…`)

function short(key: string, value: unknown): string {
  if (Array.isArray(value)) {
    return value.length > 3 ? `${value.length} items` : value.map((v) => short(key, v)).join(', ')
  }
  let text = typeof value === 'object' ? JSON.stringify(value) : String(value)
  // A path names folders of this computer: show its last part only.
  if (key === 'path') text = text.split(/[\\/]/).filter(Boolean).pop() ?? ''
  text = shortHashes(text)
  return text.length > MAX_VALUE ? `${text.slice(0, MAX_VALUE)}…` : text
}

/** An event's arguments on one line, without empty values. */
export function summary(args: Record<string, unknown>): string {
  return Object.entries(args)
    .filter(([key, value]) => value !== null && value !== '' && !(key === 'query_chars' && value === 0))
    .map(([key, value]) => `${words(key)}: ${short(key, value)}`)
    .join(' · ')
}

/**
 * What a model call is known to have cost. A call that failed or never reported
 * back may have been charged, so no amount is shown for it.
 */
export function eventCost(event: { action: string; decision: string; cost_usd: number }): string {
  if (event.cost_usd > 0) return usd(event.cost_usd)
  if (!event.action.startsWith('model_')) return ''
  if (event.decision === 'completed') return usd(0)
  return event.decision === 'failed' || event.decision === 'outcome_unknown' ? 'cost unknown' : ''
}
