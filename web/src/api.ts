// The local API (src/evidencepulse/api.py): its shapes and its calls.
// Every string it returns can come from a document: render it as text only.

export interface Claim {
  id: string
  wording: string
  system: string
  condition: string
  setting: string
  threshold: string
  unit: string
  min_sensitivity: number | null
  min_specificity: number | null
  status: string
  synthetic: boolean
}

export interface ClaimState extends Claim {
  supporting: number
  contesting: number
}

export interface State {
  mode: string
  synthetic: boolean
  halted: boolean
  active_run: number | null
  orphaned: boolean // about active_run: no live process owns it
  budgets: {
    max_new_papers: number
    max_model_calls: number
    max_seconds: number
    max_cost_usd: number
  }
  claims: ClaimState[]
}

export interface HistoryEntry {
  claim_id: string
  old_status: string
  new_status: string
  reason: string
  run_id: number
  time: string
}

export interface Run {
  id: number
  state: string
  started: string
  finished: string | null
  elapsed_seconds: number
  cost_usd: number
  current_step: string | null
  synthetic: boolean
  orphaned: boolean
}

export interface AuditEvent {
  run_id: number
  seq: number
  time: string
  actor: string
  action: string
  arguments: Record<string, unknown>
  decision: string
  result: string
  cost_usd: number
}

export interface StreamEnd {
  run_id: number
  state: string
  orphaned: boolean
  settled: boolean // false: the server stopped waiting, and events may still be added
}

export interface PaperRef {
  paper_id: number | null
  pmid: string | null
  source: string
  title: string
  verified: boolean
  synthetic: boolean
}

export interface Metric {
  value: number
  quote: string
  ci_low?: number
  ci_high?: number
  successes?: number
  total?: number
}

export interface TaskResult {
  system: string
  categories: Record<string, { value: string; quote: string | null }>
  metrics: Record<string, Metric>
  details: Record<string, { quote: string; value?: string }>
  outcome: string
  proposed_outcome: string | null
  verified: boolean // false: the source is unverified, so it does not count yet
}

export interface Task {
  id: number
  kind: string
  detail: string
  state: string
  run_id: number
  created: string
  claim: Claim | null
  paper: PaperRef | null
  result: TaskResult | null
  // Beside the result: other papers' current results for the claim.
  compared: boolean // false: not computed, so the lists below say nothing
  others: { paper: PaperRef; result: TaskResult }[]
  others_omitted: number
  warnings: string[] // possibly the same study or data
  warnings_omitted: number
  possible_reasons: { paper_id: number; fields: string[] }[]
}

export interface Paper {
  id: number
  pmid: string | null
  title: string
  source: string
  verified: boolean
  synthetic: boolean
  status: string | null
}

export interface StopAnswer {
  halted: boolean
  stopped_run: number | null
  worker_confirmed_ended: boolean | null
}

export interface RunAnswer {
  requested: boolean
  mode: string
  run_id: number | null // null: still starting
}

export interface DecisionAnswer {
  task_id: number
  state: string
  claim_status: string | null // null: the task has no claim
}

/** The server answered, but with an error status. */
export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

/** No usable answer came from the server. */
export class Unreachable extends Error {}

const GET_TIMEOUT_MS = 8_000
// The server may retry a halt for 30 s while the database is busy.
const POST_TIMEOUT_MS = 40_000

async function request<T>(url: string, init: RequestInit, timeout: number, cancel?: AbortSignal): Promise<T> {
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (cancel?.aborted) abort()
  cancel?.addEventListener('abort', abort)
  const timer = setTimeout(abort, timeout)
  try {
    let response: Response
    let body: unknown
    try {
      response = await fetch(url, { ...init, cache: 'no-store', signal: controller.signal })
      body = await response.json().catch(() => undefined)
    } catch {
      throw new Unreachable(controller.signal.aborted ? 'no answer in time' : 'the request failed')
    }
    if (!response.ok) {
      const detail = (body as { detail?: unknown } | undefined)?.detail
      throw new ApiError(
        response.status,
        typeof detail === 'string' ? detail : `the server answered ${response.status}`,
      )
    }
    if (body === undefined) throw new Unreachable('the answer could not be read')
    return body as T
  } finally {
    clearTimeout(timer)
    cancel?.removeEventListener('abort', abort)
  }
}

export function get<T>(url: string, cancel?: AbortSignal): Promise<T> {
  return request<T>(url, {}, GET_TIMEOUT_MS, cancel)
}

function post<T>(url: string, body?: object): Promise<T> {
  // The server refuses a POST without this header.
  const headers: Record<string, string> = { 'X-EvidencePulse': '1' }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const init = { method: 'POST', headers, body: body && JSON.stringify(body) }
  return request<T>(url, init, POST_TIMEOUT_MS)
}

export const startRun = () => post<RunAnswer>('/api/run')
export const stopSystem = () => post<StopAnswer>('/api/stop')
export const resumeSystem = () => post<{ halted: boolean }>('/api/resume')
export type Decision = 'accept' | 'dismiss'
export type Choice = 'supporting' | 'contests' // only to accept an ambiguous task
export const decideTask = (taskId: number, decision: Decision, choice: Choice | null) =>
  post<DecisionAnswer>(`/api/tasks/${taskId}/decision`, { decision, choice })
export const streamUrl = (runId: number) => `/api/runs/${runId}/stream`
