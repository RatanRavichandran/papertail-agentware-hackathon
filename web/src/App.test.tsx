import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App.tsx'

type Message = { data: string }

class FakeEventSource {
  static all: FakeEventSource[] = []
  static open() {
    return FakeEventSource.all.filter((s) => s.readyState !== 2)
  }
  url: string
  readyState = 0
  onopen: (() => void) | null = null
  onmessage: ((m: Message) => void) | null = null
  onerror: (() => void) | null = null
  private listeners: Record<string, (m: Message) => void> = {}
  constructor(url: string) {
    this.url = url
    FakeEventSource.all.push(this)
  }
  addEventListener(type: string, fn: (m: Message) => void) {
    this.listeners[type] = fn
  }
  close() {
    this.readyState = 2
  }
  send(event: object) {
    this.readyState = 1
    this.onmessage?.({ data: JSON.stringify(event) })
  }
  end(data: object) {
    this.listeners.end?.({ data: JSON.stringify(data) })
  }
}

const claim = {
  id: 'SANDBOX-ALPHA-1', wording: 'SYNTHETIC TEST CLAIM: invented', system: 'Synthetica-Alpha',
  aliases: [], condition: 'referable_dr', setting: 'primary_care', threshold: 'manufacturer_default',
  unit: 'patient', min_sensitivity: 0.85, min_specificity: 0.85, status: 'supported',
  synthetic: true, supporting: 2, contesting: 0,
}
const baseState = {
  mode: 'sandbox', synthetic: true, halted: false, active_run: null as number | null,
  orphaned: false,
  budgets: { max_new_papers: 25, max_model_calls: 100, max_seconds: 600, max_cost_usd: 0.5 },
  claims: [claim],
}
const runningRun = {
  id: 3, state: 'running', started: '2026-11-28T10:00:00+00:00', finished: null,
  elapsed_seconds: 4, cost_usd: 0, current_step: null, synthetic: true, orphaned: false,
}
const endedRun = (more: object = {}) => ({
  ...runningRun, state: 'completed', finished: runningRun.started, ...more,
})
const event = (seq: number, more: object = {}) => ({
  run_id: 3, seq, time: '2026-11-28T10:00:02.500000Z', actor: 'agent', action: 'model_screen',
  arguments: {}, decision: 'started', result: '', cost_usd: 0, ...more,
})
const paper = (more: object) => ({
  id: 1, pmid: null, pmcid: null, doi: null, content_hash: 'ab', title: 'A paper',
  source: 'pubmed', verified: true, synthetic: false, status: 'filed', ...more,
})

const noSupport = {
  compared: true, others: [], others_omitted: 0, warnings: [], warnings_omitted: 0,
  possible_reasons: [],
}

type Answer = { status?: number; body: unknown } | 'network'
type Reply = Answer | Promise<Answer> // a promise: the answer is held back
let replies: Record<string, Reply>
let calls: { method: string; url: string; headers: Record<string, string>; body?: unknown }[]

function serve(url: string, init: RequestInit = {}) {
  const method = init.method ?? 'GET'
  const sent = typeof init.body === 'string' ? JSON.parse(init.body) : undefined
  calls.push({ method, url, headers: { ...(init.headers as Record<string, string>) }, body: sent })
  const path = url.split('?')[0]
  const reply = replies[`${method} ${path}`] ?? (path.endsWith('/history') ? { body: [] } : undefined)
  if (reply === undefined) return Promise.reject(new Error(`unexpected ${method} ${url}`))
  return Promise.resolve(reply).then((answer) => {
    if (answer === 'network') throw new TypeError('Failed to fetch')
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 })
  })
}

const withState = (more: Partial<typeof baseState>) => {
  replies['GET /api/state'] = { body: { ...baseState, ...more } }
}
const running = () => {
  withState({ active_run: 3 })
  replies['GET /api/runs'] = { body: [runningRun] }
}
const button = (name: RegExp) => screen.getByRole('button', { name }) as HTMLButtonElement
const text = () => document.body.textContent ?? ''
const shows = (pattern: RegExp) => waitFor(() => expect(text()).toMatch(pattern))
const status = (id: 'system-status' | 'run-status') => screen.getByTestId(id).textContent ?? ''
const oneStream = async () => {
  await waitFor(() => expect(FakeEventSource.open()).toHaveLength(1))
  return FakeEventSource.open()[0]
}

beforeEach(() => {
  calls = []
  FakeEventSource.all = []
  replies = {
    'GET /api/state': { body: baseState },
    'GET /api/runs': { body: [] },
    'GET /api/tasks': { body: [] },
    'GET /api/papers': { body: [] },
    'GET /api/audit': { body: [] },
  }
  vi.stubGlobal('fetch', vi.fn(serve))
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('dashboard', () => {
  it('shows a synthetic banner in sandbox mode', async () => {
    render(<App />)
    expect(await screen.findByText(/SYNTHETIC SANDBOX DATA/)).toBeTruthy()
    expect(text()).toMatch(/mock model/i)
  })

  it('shows no sandbox banner in live mode', async () => {
    withState({ mode: 'live', synthetic: false, claims: [] })
    render(<App />)
    await shows(/live mode/i)
    expect(text()).not.toMatch(/SYNTHETIC SANDBOX DATA|mock model/i)
  })

  it('stop button posts with the header and shows halted', async () => {
    running()
    replies['POST /api/stop'] = { body: { halted: true, stopped_run: 3, worker_confirmed_ended: true } }
    render(<App />)
    await shows(/Run 3/)
    withState({ halted: true })
    fireEvent.click(button(/^stop$/i))
    await shows(/System halted\. Run 3 stopped\. Worker confirmed ended: yes/)
    const post = calls.find((c) => c.method === 'POST')!
    expect(post.url).toBe('/api/stop')
    expect(post.headers['X-EvidencePulse']).toBe('1')
    expect(status('system-status')).toMatch(/HALTED/)
  })

  it.each([
    [{ halted: true, stopped_run: 3, worker_confirmed_ended: false }, /Worker confirmed ended: NO \(not confirmed\)/],
    [{ halted: true, stopped_run: null, worker_confirmed_ended: null }, /No run was active\. No worker to confirm/],
  ])('shows exactly what the stop answer says: %o', async (body, expected) => {
    replies['POST /api/stop'] = { body }
    withState({ halted: true })
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(expected)
    expect(text()).not.toMatch(/Worker confirmed ended: yes/)
  })

  it.each<[string, Reply]>([
    ['a 503', { status: 503, body: { detail: 'the database is busy or cannot be used; try again' } }],
    ['a network failure', 'network'],
    ['an answer that is not halted', { body: { halted: false, stopped_run: null, worker_confirmed_ended: null } }],
  ])('says stop not confirmed after %s', async (_name, reply) => {
    replies['POST /api/stop'] = reply
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(/stop not confirmed/i)
    expect(text()).not.toMatch(/System halted/)
    expect(button(/^stop$/i).disabled).toBe(false)
  })

  it('says stop not confirmed when no answer comes', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    vi.stubGlobal('fetch', vi.fn((url: string, init: RequestInit = {}) => {
      if (url !== '/api/stop') return serve(url, init)
      return new Promise((_resolve, reject) => {
        init.signal!.addEventListener('abort', () => reject(new DOMException('', 'AbortError')))
      })
    }))
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(/waiting for the server/i)
    expect(text()).not.toMatch(/System halted/)
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    await shows(/stop not confirmed/i)
  })

  it('keeps Stop usable before anything has loaded', () => {
    replies['GET /api/state'] = 'network'
    render(<App />)
    expect(button(/^stop$/i).disabled).toBe(false)
    expect(button(/run now/i).disabled).toBe(true)
  })

  it('disables Run now while halted or running', async () => {
    withState({ halted: true })
    const first = render(<App />)
    await waitFor(() => expect(status('system-status')).toMatch(/HALTED/))
    expect(button(/run now/i).disabled).toBe(true)
    expect(button(/resume/i).disabled).toBe(false)
    first.unmount()
    running()
    render(<App />)
    await waitFor(() => expect(status('system-status')).toMatch(/RUNNING/))
    expect(button(/run now/i).disabled).toBe(true)
    expect(button(/resume/i).disabled).toBe(true)
  })

  it('allows Run now when idle, and says when a run is still starting', async () => {
    replies['POST /api/run'] = { status: 202, body: { requested: true, mode: 'sandbox', run_id: null } }
    render(<App />)
    await waitFor(() => expect(button(/run now/i).disabled).toBe(false))
    fireEvent.click(button(/run now/i))
    await shows(/still starting/i)
    expect(calls.find((c) => c.method === 'POST')!.headers['X-EvidencePulse']).toBe('1')
  })

  it.each([400, 409, 500])('shows why a run did not start (%i)', async (code) => {
    replies['POST /api/run'] = { status: code, body: { detail: `reason ${code}` } }
    render(<App />)
    await waitFor(() => expect(button(/run now/i).disabled).toBe(false))
    fireEvent.click(button(/run now/i))
    await shows(new RegExp(`Run not started.*reason ${code}`))
  })

  it('resumes with the header', async () => {
    withState({ halted: true })
    replies['POST /api/resume'] = { body: { halted: false } }
    render(<App />)
    await waitFor(() => expect(status('system-status')).toMatch(/HALTED/))
    withState({})
    fireEvent.click(button(/resume/i))
    await shows(/Resumed/)
    expect(calls.find((c) => c.method === 'POST')!.headers['X-EvidencePulse']).toBe('1')
  })

  it('adds streamed events to the timeline with decision and cost', async () => {
    running()
    render(<App />)
    const source = await oneStream()
    expect(source.url).toBe('/api/runs/3/stream')
    act(() => {
      source.send(event(1))
      source.send(event(2, { decision: 'completed', result: 'relevant true', cost_usd: 0.0012 }))
      source.send(event(2, { decision: 'completed', result: 'relevant true', cost_usd: 0.0012 }))
      source.send(event(3, {
        action: 'read_tool', decision: 'denied', result: 'Refused: no',
        arguments: { tool: 'read_section', section_id: 's2', path: 'C:\\Users\\someone\\drop' },
      }))
    })
    const rows = within(screen.getByRole('list', { name: /run timeline/i })).getAllByRole('listitem')
    expect(rows).toHaveLength(3)
    expect(rows[1].textContent).toMatch(/model_screen.*completed.*relevant true/)
    expect(rows[1].textContent).toContain('US$0.0012')
    expect(rows[1].textContent).toContain('+2.5 s')
    expect(rows[2].textContent).toMatch(/read_section.*denied|denied.*read_section/)
    expect(rows[2].textContent).not.toContain('someone')
    expect(screen.getByTestId('run-cost').textContent).toContain('US$0.0012')
    expect(status('run-status')).toMatch(/LIVE/)
  })

  it('closes the stream on end and shows how the run ended', async () => {
    running()
    render(<App />)
    const source = await oneStream()
    withState({ halted: true })
    replies['GET /api/runs'] = { body: [endedRun({ state: 'stopped' })] }
    act(() => source.end({ run_id: 3, state: 'stopped', orphaned: false }))
    expect(FakeEventSource.open()).toHaveLength(0)
    expect(status('run-status')).toMatch(/stopped/i)
    expect(status('run-status')).not.toMatch(/LIVE/)
  })

  it('never shows an orphaned run as live', async () => {
    withState({ active_run: 3, orphaned: true })
    replies['GET /api/runs'] = { body: [{ ...runningRun, orphaned: true }] }
    render(<App />)
    const source = await oneStream()
    expect(status('run-status')).toMatch(/orphaned/i)
    act(() => source.end({ run_id: 3, state: 'running', orphaned: true }))
    expect(status('run-status')).toMatch(/orphaned/i)
    expect(status('run-status')).not.toMatch(/LIVE/)
    expect(status('system-status')).toMatch(/ORPHANED/)
    expect(status('system-status')).not.toMatch(/RUNNING/)
    expect(button(/run now/i).disabled).toBe(false)
  })

  it('reads the events again once an orphaned run is marked interrupted', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    withState({ active_run: 3, orphaned: true })
    replies['GET /api/runs'] = { body: [{ ...runningRun, orphaned: true }] }
    render(<App />)
    const first = await oneStream()
    act(() => first.end({ run_id: 3, state: 'running', orphaned: true }))
    withState({})
    replies['GET /api/runs'] = { body: [endedRun({ state: 'interrupted' })] }
    await act(() => vi.advanceTimersByTimeAsync(5000))
    const second = await oneStream()
    expect(second).not.toBe(first)
    act(() => second.end({ run_id: 3, state: 'interrupted', orphaned: false }))
    expect(status('run-status')).toMatch(/interrupted/i)
    expect(FakeEventSource.all).toHaveLength(2)
  })

  it('keeps at most one stream open', async () => {
    running()
    replies['GET /api/runs'] = { body: [runningRun, endedRun({ id: 2 })] }
    render(<App />)
    await oneStream()
    fireEvent.change(screen.getByLabelText(/show run/i), { target: { value: '2' } })
    await waitFor(() => expect(FakeEventSource.open().map((s) => s.url)).toEqual(['/api/runs/2/stream']))
  })

  it('opens a new stream after the server refuses one', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    running()
    render(<App />)
    const refused = await oneStream()
    act(() => {
      refused.close()
      refused.onerror?.()
    })
    expect(status('run-status')).not.toMatch(/LIVE/)
    await act(() => vi.advanceTimersByTimeAsync(5000))
    expect(FakeEventSource.open()).toHaveLength(1)
    expect(FakeEventSource.open()[0]).not.toBe(refused)
  })

  it('renders paper text as text, never as HTML', async () => {
    const title = '<img src=x onerror=1>'
    replies['GET /api/papers'] = { body: [paper({ title })] }
    replies['GET /api/tasks'] = {
      body: [{
        id: 1, kind: 'contests', detail: '<b>detail</b>', state: 'open', run_id: 1,
        created: '2026-11-28T10:00:00+00:00', claim,
        paper: { paper_id: 1, pmid: null, source: 'drop:x.txt', title, verified: false, synthetic: true },
        result: {
          system: 'S', categories: { unit: { value: 'patient', quote: '<script>q</script>' } },
          metrics: { sensitivity: { value: 0.7, quote: 'sensitivity was <i>70%</i>', ci_low: 0.65, ci_high: 0.75 } },
          details: {}, outcome: 'contests', proposed_outcome: null, verified: false,
        },
        ...noSupport,
      }],
    }
    render(<App />)
    await waitFor(() => expect(screen.getAllByText(title)).toHaveLength(2))
    expect(text()).toContain('<b>detail</b>')
    expect(text()).toContain('<script>q</script>')
    expect(text()).toContain('sensitivity was <i>70%</i>')
    expect(document.querySelector('img, script, b, i')).toBeNull()
  })

  it('links to PubMed only for digit-only PMIDs of papers that are not synthetic', async () => {
    replies['GET /api/papers'] = {
      body: [
        paper({ id: 1, pmid: '12345' }),
        paper({ id: 2, pmid: '12345/../evil' }),
        paper({ id: 3, pmid: 'javascript:alert(1)' }),
        paper({ id: 4, pmid: '999', synthetic: true }),
      ],
    }
    render(<App />)
    await shows(/999/)
    expect(screen.getAllByRole('link').map((a) => a.getAttribute('href'))).toEqual([
      'https://pubmed.ncbi.nlm.nih.gov/12345/',
    ])
  })

  it('shows claim history and the audit log', async () => {
    replies['GET /api/claims/SANDBOX-ALPHA-1/history'] = {
      body: [{
        claim_id: claim.id, old_status: 'insufficient', new_status: 'supported',
        reason: 'run 1 filed paper 2', run_id: 1, time: '2026-11-28T10:00:00Z',
      }],
    }
    replies['GET /api/audit'] = { body: [event(1, { run_id: 0, action: 'resume', actor: 'human' })] }
    render(<App />)
    await shows(/run 1 filed paper 2/)
    await waitFor(() => {
      const log = screen.getByRole('table', { name: /audit log/i })
      expect(log.textContent).toMatch(/human.*resume/)
    })
  })

  it('says when the server cannot be reached', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    replies['GET /api/papers'] = { body: [paper({ title: 'Kept title' })] }
    render(<App />)
    await shows(/Kept title/)
    expect(text()).not.toMatch(/stale/i)
    for (const key of Object.keys(replies)) replies[key] = 'network'
    await act(() => vi.advanceTimersByTimeAsync(5000))
    await shows(/Cannot reach the server.*stale/i)
    expect(text()).toContain('Kept title')
    expect(button(/run now/i).disabled).toBe(true)
    expect(button(/^stop$/i).disabled).toBe(false)
  })
})

/** An answer that arrives when the test says so. */
function held() {
  let answer!: (reply: Answer) => void
  const reply = new Promise<Answer>((resolve) => (answer = resolve))
  return { reply, arrive: (value: Answer) => act(async () => answer(value)) }
}
const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)))
const stat = (name: RegExp) =>
  screen.getByText(name, { selector: 'dt' }).nextElementSibling!.textContent
const panel = (heading: RegExp) =>
  screen.getByRole('heading', { level: 2, name: heading }).closest('section')!.textContent ?? ''

describe('a Stop outranks older requests', () => {
  const stopped = (confirmed: boolean) => ({
    body: { halted: true, stopped_run: 3, worker_confirmed_ended: confirmed },
  })

  it.each<[string, Answer, RegExp]>([
    ['unconfirmed worker', stopped(false), /Worker confirmed ended: NO \(not confirmed\)/],
    ['failed stop', 'network', /Stop not confirmed/],
  ])('keeps the stop result when an older Resume answers late (%s)', async (_name, stop, kept) => {
    withState({ halted: true })
    const resume = held()
    replies['POST /api/resume'] = resume.reply
    replies['POST /api/stop'] = stop
    render(<App />)
    await waitFor(() => expect(button(/resume/i).disabled).toBe(false))
    fireEvent.click(button(/resume/i))
    fireEvent.click(button(/^stop$/i))
    await shows(kept)
    await resume.arrive({ body: { halted: false } })
    await settle()
    expect(text()).toMatch(kept)
    expect(text()).not.toMatch(/Resumed/)
    expect(status('system-status')).toMatch(/HALTED/)
  })

  it('says nothing about an older Resume that fails late', async () => {
    withState({ halted: true })
    const resume = held()
    replies['POST /api/resume'] = resume.reply
    replies['POST /api/stop'] = stopped(true)
    render(<App />)
    await waitFor(() => expect(button(/resume/i).disabled).toBe(false))
    fireEvent.click(button(/resume/i))
    fireEvent.click(button(/^stop$/i))
    await shows(/System halted/)
    await resume.arrive('network')
    await settle()
    expect(text()).not.toMatch(/Resume not confirmed/)
    expect(button(/resume/i).disabled).toBe(false)
  })

  it.each<[string, Answer]>([
    ['still starting', { status: 202, body: { requested: true, mode: 'sandbox', run_id: null } }],
    ['started', { status: 202, body: { requested: true, mode: 'sandbox', run_id: 9 } }],
    ['refused', { status: 409, body: { detail: 'late refusal' } }],
  ])('drops an older Run answer that says %s', async (_name, late) => {
    const run = held()
    replies['POST /api/run'] = run.reply
    replies['POST /api/stop'] = stopped(true)
    render(<App />)
    await waitFor(() => expect(button(/run now/i).disabled).toBe(false))
    fireEvent.click(button(/run now/i))
    withState({ halted: true })
    fireEvent.click(button(/^stop$/i))
    await shows(/System halted/)
    await run.arrive(late)
    await settle()
    expect(text()).toMatch(/System halted/)
    expect(text()).not.toMatch(/Run requested|still starting|Run 9 started|late refusal/)
  })

  it('withdraws "System halted" once a later reading shows the system not halted', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    withState({ halted: true })
    replies['POST /api/stop'] = stopped(true)
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(/System halted/)
    await act(() => vi.advanceTimersByTimeAsync(5000))
    expect(text()).toMatch(/System halted/)
    withState({ halted: false })
    await act(() => vi.advanceTimersByTimeAsync(5000))
    await waitFor(() => expect(text()).not.toMatch(/System halted/))
    expect(status('system-status')).toMatch(/IDLE/)
  })

  it('keeps "Stop not confirmed" when a later reading shows the system not halted', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    replies['POST /api/stop'] = 'network'
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(/Stop not confirmed/)
    await act(() => vi.advanceTimersByTimeAsync(5000))
    expect(text()).toMatch(/Stop not confirmed/)
  })
})

describe('what is not loaded is not shown as empty', () => {
  const SAYS_EMPTY =
    /No claims|No run yet|No open review|\(0 open\)|\(0 papers\)|No papers|newest 0|No events recorded|No changes recorded/

  it('before anything has loaded', async () => {
    for (const key of Object.keys(replies)) replies[key] = 'network'
    render(<App />)
    await shows(/Cannot reach the server/)
    expect(text()).not.toMatch(SAYS_EMPTY)
    for (const heading of [/run timeline/i, /claims/i, /review queue/i, /library/i, /audit log/i]) {
      expect(panel(heading)).toMatch(/Not loaded/)
    }
  })

  it('for the parts that failed, while others loaded', async () => {
    replies['GET /api/tasks'] = { status: 503, body: { detail: 'busy' } }
    render(<App />)
    await shows(/busy/)
    expect(panel(/run timeline/i)).toMatch(/No run yet/)
    expect(panel(/claims/i)).toMatch(/Synthetica-Alpha.*Status historyNot loaded/)
    expect(panel(/review queue/i)).toMatch(/Not loaded/)
    expect(panel(/library/i)).toMatch(/Not loaded/)
    expect(panel(/audit log/i)).toMatch(/Not loaded/)
    expect(text()).not.toMatch(/\(0 open\)|No changes recorded|No papers/)
  })

  it('says empty once an empty answer has arrived', async () => {
    render(<App />)
    await shows(/No changes recorded/)
    expect(panel(/review queue/i)).toMatch(/\(0 open\)/)
    expect(text()).not.toMatch(/Not loaded/)
  })
})

describe('run counters', () => {
  const counters = [/^Model calls$/, /^Investigator tool calls$/, /^Denied by gateway$/]
  const refuse = (source: FakeEventSource) =>
    act(() => {
      source.close()
      source.onerror?.()
    })

  it('are unknown before any event arrives, and when the stream is refused', async () => {
    running()
    render(<App />)
    const source = await oneStream()
    await shows(/Run 3: running/)
    for (const name of counters) expect(stat(name)).toBe('unknown')
    refuse(source)
    for (const name of counters) expect(stat(name)).toBe('unknown')
  })

  it('are marked partial until the stream has ended', async () => {
    running()
    render(<App />)
    const source = await oneStream()
    act(() => source.send(event(1)))
    expect(stat(/^Model calls$/)).toBe('at least 1 of 100')
    expect(stat(/^Denied by gateway$/)).toBe('at least 0')
    refuse(source)
    expect(stat(/^Denied by gateway$/)).toBe('at least 0')
    expect(stat(/^Cost/)).toMatch(/^at least US\$0\.0000/)
  })

  it('are exact once the stream has ended with the run', async () => {
    running()
    render(<App />)
    const source = await oneStream()
    act(() => source.send(event(1)))
    replies['GET /api/runs'] = { body: [endedRun()] }
    act(() => source.end({ run_id: 3, state: 'completed', orphaned: false, settled: true }))
    expect(stat(/^Model calls$/)).toBe('1 of 100')
    expect(stat(/^Denied by gateway$/)).toBe('0')
    expect(stat(/^Cost/)).toMatch(/^US\$0\.0000/)
  })

  it.each([false, undefined])('stay partial after an end that is not settled (%s)', async (settled) => {
    replies['GET /api/runs'] = { body: [endedRun({ state: 'stopped', cost_usd: 0.02 })] }
    render(<App />)
    const source = await oneStream()
    await shows(/Run 3: stopped/)
    act(() => source.send(event(1)))
    act(() => source.end({ run_id: 3, state: 'stopped', orphaned: false, settled }))
    expect(stat(/^Model calls$/)).toBe('at least 1 of 100')
    expect(stat(/^Denied by gateway$/)).toBe('at least 0')
    expect(stat(/^Cost/)).toMatch(/^at least US\$0\.0200/)
  })

  it('stay unknown when the stream gave up on a running run without events', async () => {
    running()
    render(<App />)
    const source = await oneStream()
    act(() => source.end({ run_id: 3, state: 'running', orphaned: false }))
    for (const name of counters) expect(stat(name)).toBe('unknown')
  })

  it.each([
    [0.02, 0.001, 'US$0.0200'],
    [0.001, 0.03, 'US$0.0300'],
  ])('shows the larger cost (run %f, events %f)', async (fromRun, fromEvent, shown) => {
    withState({ active_run: 3 })
    replies['GET /api/runs'] = { body: [{ ...runningRun, cost_usd: fromRun }] }
    render(<App />)
    const source = await oneStream()
    await shows(/Run 3: running/)
    act(() => source.send(event(1, { decision: 'completed', cost_usd: fromEvent })))
    expect(stat(/^Cost/)).toContain(shown)
  })

  it.each([
    [false, true, 'Cost (mock)'],
    [true, false, 'Cost'],
  ])('labels mock by the run (state %s, run %s)', async (ofState, ofRun, label) => {
    withState({ synthetic: ofState, mode: 'live', active_run: 3 })
    replies['GET /api/runs'] = { body: [{ ...runningRun, synthetic: ofRun }] }
    render(<App />)
    await shows(/Run 3: running/)
    expect(screen.getByText(/^Cost/, { selector: 'dt' }).textContent).toBe(label)
    expect(/mock model/.test(panel(/run timeline/i))).toBe(ofRun)
  })

  it('shows no amount for a model call whose cost is not known', async () => {
    running()
    const lost = event(1, { decision: 'outcome_unknown' })
    const denied = event(2, { decision: 'denied' })
    const failed = event(3, { decision: 'failed' })
    replies['GET /api/audit'] = { body: [failed, denied, lost] }
    render(<App />)
    const source = await oneStream()
    act(() => [lost, denied, failed].forEach((e) => source.send(e)))
    const rows = within(screen.getByRole('list', { name: /run timeline/i })).getAllByRole('listitem')
    expect(rows[0].textContent).toContain('cost unknown')
    expect(rows[2].textContent).toContain('cost unknown')
    for (const row of rows) expect(row.textContent).not.toContain('US$')
    expect(rows[1].textContent).not.toContain('cost unknown')
    const log = await screen.findByRole('table', { name: /audit log/i })
    expect(log.textContent).toContain('cost unknown')
    expect(log.textContent).not.toContain('US$')
    expect(stat(/^Cost/)).toMatch(/^at least /)
  })
})

describe('a worker not confirmed ended', () => {
  const answer = (confirmed: boolean | null, run: number | null = 3) => ({
    body: { halted: true, stopped_run: run, worker_confirmed_ended: confirmed },
  })
  const WARNING = /worker of run 3 was not confirmed ended.*may still be alive/

  async function stopUnconfirmed() {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    withState({ halted: true })
    replies['POST /api/stop'] = answer(false)
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(WARNING)
  }

  it('is still warned about after a later reading shows the system not halted', async () => {
    await stopUnconfirmed()
    withState({ halted: false })
    await act(() => vi.advanceTimersByTimeAsync(5000))
    await waitFor(() => expect(text()).not.toMatch(/System halted/))
    expect(text()).toMatch(WARNING)
  })

  it('is still warned about after Resume and Run now here', async () => {
    await stopUnconfirmed()
    replies['POST /api/resume'] = { body: { halted: false } }
    replies['POST /api/run'] = { status: 202, body: { requested: true, mode: 'sandbox', run_id: 4 } }
    await waitFor(() => expect(button(/resume/i).disabled).toBe(false))
    withState({ halted: false })
    fireEvent.click(button(/resume/i))
    await shows(/Resumed/)
    expect(text()).toMatch(WARNING)
    await waitFor(() => expect(button(/run now/i).disabled).toBe(false))
    fireEvent.click(button(/run now/i))
    await shows(/Run 4 started/)
    expect(text()).toMatch(WARNING)
  })

  it('is still warned about after another Stop finds no run', async () => {
    await stopUnconfirmed()
    replies['POST /api/stop'] = answer(null, null)
    fireEvent.click(button(/^stop$/i))
    await shows(/No worker to confirm/)
    expect(text()).toMatch(WARNING)
  })

  it('is warned about once for each run', async () => {
    await stopUnconfirmed()
    const warned = () => text().match(/was not confirmed ended \(stop/g)
    const again = async (run: number) => {
      replies['POST /api/stop'] = answer(false, run)
      await waitFor(() => expect(button(/^stop$/i).disabled).toBe(false))
      await act(() => vi.advanceTimersByTimeAsync(2000)) // a later time of day
      fireEvent.click(button(/^stop$/i))
      await shows(new RegExp(`System halted\\. Run ${run} stopped`))
    }
    await again(3)
    expect(warned()).toHaveLength(1)
    await again(5)
    expect(warned()).toHaveLength(2)
  })

  it.each([true, null])('gives no warning when the answer says %s', async (confirmed) => {
    withState({ halted: true })
    replies['POST /api/stop'] = answer(confirmed)
    render(<App />)
    fireEvent.click(button(/^stop$/i))
    await shows(/System halted/)
    expect(text()).not.toMatch(/may still be alive/)
  })
})

describe('the cost of an ended run', () => {
  it('is only a lower bound until all its events are here', async () => {
    replies['GET /api/runs'] = { body: [endedRun({ cost_usd: 0.02 })] }
    render(<App />)
    const source = await oneStream()
    await shows(/Run 3: completed/)
    expect(stat(/^Cost/)).toMatch(/^at least US\$0\.0200/)
    act(() => source.send(event(1)))
    expect(stat(/^Cost/)).toMatch(/^at least US\$0\.0200/)
    act(() => {
      source.close()
      source.onerror?.()
    })
    expect(stat(/^Cost/)).toMatch(/^at least US\$0\.0200/)
  })

  it('is final once a settled end follows the events', async () => {
    replies['GET /api/runs'] = { body: [endedRun({ cost_usd: 0.02 })] }
    render(<App />)
    const source = await oneStream()
    await shows(/Run 3: completed/)
    act(() => source.send(event(1)))
    act(() => source.end({ run_id: 3, state: 'completed', orphaned: false, settled: true }))
    expect(stat(/^Cost/)).toMatch(/^US\$0\.0200/)
  })

  it('is not final after a settled end with no event', async () => {
    replies['GET /api/runs'] = { body: [endedRun({ cost_usd: 0.02 })] }
    render(<App />)
    const source = await oneStream()
    await shows(/Run 3: completed/)
    act(() => source.end({ run_id: 3, state: 'completed', orphaned: false, settled: true }))
    expect(stat(/^Cost/)).toMatch(/^at least US\$0\.0200/)
    expect(stat(/^Model calls$/)).toBe('unknown')
    expect(stat(/^Denied by gateway$/)).toBe('unknown')
  })
})

describe('review decisions', () => {
  const task = (more: object = {}) => ({
    id: 4, kind: 'contests', detail: 'A detail', state: 'open', run_id: 1,
    created: '2026-11-28T10:00:00+00:00', claim, paper: null, result: null, ...noSupport,
    ...more,
  })
  const PATH = 'POST /api/tasks/4/decision'
  const decided = (state: string, claim_status: string | null = 'contested') => ({
    body: { task_id: 4, state, claim_status },
  })
  const queue = (...tasks: object[]) => {
    replies['GET /api/tasks'] = { body: tasks }
  }
  const posts = () => calls.filter((c) => c.method === 'POST')
  async function shown(more: object = {}) {
    queue(task(more))
    render(<App />)
    await waitFor(() => expect(button(/dismiss/i).disabled).toBe(false))
  }

  it.each([
    [/^accept$/i, 'accept', 'accepted'],
    [/^dismiss$/i, 'dismiss', 'dismissed'],
  ])('sends %s with the header and says what the server recorded', async (name, decision, state) => {
    await shown()
    replies[PATH] = decided(state)
    queue()
    fireEvent.click(button(name))
    await shows(new RegExp(`Task 4 ${state}\\. Claim status: contested`))
    await shows(/No open review tasks/)
    const [post] = posts()
    expect(post.url).toBe('/api/tasks/4/decision')
    expect(post.headers['X-EvidencePulse']).toBe('1')
    expect(post.headers['Content-Type']).toBe('application/json')
    expect(post.body).toEqual({ decision, choice: null })
  })

  it.each([
    [/accept as supporting/i, 'supporting'],
    [/accept as contesting/i, 'contests'],
  ])('asks which outcome an ambiguous task has: %s', async (name, choice) => {
    await shown({ kind: 'ambiguous' })
    expect(screen.queryByRole('button', { name: /^accept$/i })).toBeNull()
    replies[PATH] = decided('accepted')
    fireEvent.click(button(name))
    await shows(/Task 4 accepted/)
    expect(posts()[0].body).toEqual({ decision: 'accept', choice })
  })

  it.each(['incomplete', 'cannot_compare', 'quarantine', 'correction', 'retraction', 'unreadable_file'])(
    'says that closing a %s task changes no status',
    async (kind) => {
      await shown({ kind })
      expect(panel(/review queue/i)).toMatch(/neither choice changes the claim status/i)
    },
  )

  it('says no such thing about a contests task', async () => {
    await shown()
    expect(panel(/review queue/i)).not.toMatch(/neither choice changes/i)
  })

  it('sends one decision at a time and claims nothing before the answer', async () => {
    await shown()
    const answer = held()
    replies[PATH] = answer.reply
    fireEvent.click(button(/^accept$/i))
    fireEvent.click(button(/^dismiss$/i))
    await shows(/Task 4: decision sent.*not confirmed yet/)
    expect(button(/^accept$/i).disabled).toBe(true)
    expect(button(/^dismiss$/i).disabled).toBe(true)
    expect(posts()).toHaveLength(1)
    expect(text()).not.toMatch(/Task 4 accepted/)
    queue()
    await answer.arrive(decided('accepted'))
    await shows(/Task 4 accepted/)
  })

  it('keeps the buttons off while the queue still lists a decided task', async () => {
    await shown()
    replies[PATH] = decided('accepted')
    fireEvent.click(button(/^accept$/i))
    await shows(/Task 4 accepted/)
    await settle()
    expect(button(/^accept$/i).disabled).toBe(true)
    expect(button(/^dismiss$/i).disabled).toBe(true)
  })

  it.each([404, 409, 422, 503])('says a decision answered with %i was not recorded', async (code) => {
    await shown()
    replies[PATH] = { status: code, body: { detail: `reason ${code}` } }
    fireEvent.click(button(/^accept$/i))
    await shows(new RegExp(`Task 4: decision not recorded: reason ${code}`))
    expect(text()).not.toMatch(/Task 4 accepted/)
    await waitFor(() => expect(button(/^accept$/i).disabled).toBe(false))
  })

  it.each<[string, Reply]>([
    ['a network failure', 'network'],
    ['a 500', { status: 500, body: {} }],
    ['another state', decided('open')],
    ['another task', { body: { task_id: 9, state: 'accepted', claim_status: null } }],
  ])('says a decision is not confirmed after %s', async (_name, reply) => {
    await shown()
    replies[PATH] = reply
    fireEvent.click(button(/^accept$/i))
    await shows(/Task 4: decision not confirmed/)
    expect(text()).not.toMatch(/Task 4 accepted/)
  })

  it('keeps what it said after the task has left the queue', async () => {
    await shown()
    replies[PATH] = 'network'
    queue()
    fireEvent.click(button(/^accept$/i))
    await shows(/No open review tasks/)
    expect(text()).toMatch(/Task 4: decision not confirmed/)
  })

  it('says which task a review decision opened, not a run', async () => {
    queue(task({ run_id: 0 }))
    render(<App />)
    await shows(/Task 4 \u00b7 opened by a review decision/)
    expect(panel(/review queue/i)).not.toMatch(/run 0/)
  })

  it('names no claim status for a task without a claim', async () => {
    await shown({ kind: 'quarantine', claim: null })
    replies[PATH] = decided('accepted', null)
    fireEvent.click(button(/^accept$/i))
    await shows(/Task 4 accepted\./)
    expect(text()).not.toMatch(/Claim status:/)
  })

  it('may decide while the system is halted, but not on stale data', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    withState({ halted: true })
    await shown()
    replies['GET /api/state'] = 'network'
    await act(() => vi.advanceTimersByTimeAsync(5000))
    await shows(/stale/i)
    expect(button(/^accept$/i).disabled).toBe(true)
    expect(button(/^dismiss$/i).disabled).toBe(true)
  })
})

describe('reviewer support', () => {
  const ref = (paper_id: number, title: string) => ({
    paper_id, pmid: null, source: 'drop:x.txt', title, verified: true, synthetic: true,
  })
  const result = (value: number, outcome: string, more: object = {}) => ({
    system: 'S', categories: { unit: { value: 'patient', quote: 'per patient' } },
    metrics: { sensitivity: { value, quote: `sensitivity was ${value}` } },
    details: { population: { quote: `population of ${outcome}` } },
    outcome, proposed_outcome: null, verified: true, ...more,
  })
  const task = (id: number, more: object = {}) => ({
    id, kind: 'contests', detail: 'A detail', state: 'open', run_id: 1,
    created: '2026-11-28T10:00:00+00:00', claim, paper: ref(2, 'New paper'),
    result: result(0.7, 'contests'), ...noSupport, ...more,
  })
  const compared = {
    others: [{ paper: ref(1, '<i>Old paper</i>'), result: result(0.9, 'supporting', { details: {} }) }],
    warnings: ['Paper 1: both texts carry NCT01234567.'],
    possible_reasons: [{ paper_id: 1, fields: ['population'] }],
  }
  async function shown(...tasks: object[]) {
    replies['GET /api/tasks'] = { body: tasks }
    render(<App />)
    await shows(new RegExp(`Review queue \\(${tasks.length} open\\)`))
  }

  it('shows the new result beside the others, field by field, as text', async () => {
    await shown(task(4, compared))
    const table = screen.getByRole('table', { name: /task 4 comparison/i })
    const rows = within(table).getAllByRole('row').map((row) => row.textContent ?? '')
    expect(rows[0]).toMatch(/This task: paper 2.*Paper 1.*<i>Old paper<\/i>/)
    expect(rows.find((r) => r.startsWith('sensitivity'))).toMatch(/70\.0%.*90\.0%/)
    expect(rows.find((r) => r.startsWith('population'))).toMatch(/population of contests.*not recorded/)
    expect(rows.find((r) => r.startsWith('outcome'))).toMatch(/contests.*supporting/)
  })

  it('labels differences as possible reasons, not established causes', async () => {
    await shown(task(4, compared))
    expect(panel(/review queue/i)).toMatch(/possible reasons, not established causes/i)
    expect(panel(/review queue/i)).toMatch(/Paper 1: population/)
  })

  it('shows a shared-study warning and says it changes no status', async () => {
    await shown(task(4, compared))
    expect(panel(/review queue/i)).toMatch(/NCT01234567.*changes no status/i)
  })

  it('claims no reason and no warning where the server gives none', async () => {
    await shown(task(4, { others: compared.others }))
    expect(panel(/review queue/i)).not.toMatch(/possible reasons|NCT|shared/i)
  })

  it('says how many other results are left out', async () => {
    await shown(task(4, { ...compared, others_omitted: 3 }))
    expect(panel(/review queue/i)).toMatch(/Not shown here: 3 more/i)
  })

  it('says there is nothing to compare with only when there is a result', async () => {
    await shown(task(4))
    expect(panel(/review queue/i)).toMatch(/No other paper has evidence for this claim now/i)
    cleanup()
    await shown(task(5, { result: null }))
    expect(panel(/review queue/i)).not.toMatch(/No other paper/i)
  })

  it('says a comparison was not computed, never that there is nothing', async () => {
    await shown(task(4, { compared: false }))
    expect(panel(/review queue/i)).toMatch(/not computed for this task.*first 20/i)
    expect(panel(/review queue/i)).not.toMatch(
      /no other paper|no differences|possible reasons|side by side/i,
    )
    expect(screen.queryByRole('table', { name: /comparison/i })).toBeNull()
  })

  it('says how many warnings are left out', async () => {
    await shown(task(4, { ...compared, warnings_omitted: 5 }))
    expect(panel(/review queue/i)).toMatch(/Warnings not shown here: 5 more/i)
  })

  it('groups tasks by claim in the order the server gives', async () => {
    const other = { ...claim, id: 'SANDBOX-BETA-1' }
    await shown(
      task(4, { claim: other }), task(7, { claim: other }), task(5),
      task(6, { claim: null, result: null, kind: 'quarantine' }),
    )
    const headings = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)
    expect(headings.filter((h) => /task/i.test(h ?? ''))).toEqual([
      'Claim SANDBOX-BETA-1: 2 open tasks',
      'Claim SANDBOX-ALPHA-1: 1 open task',
      'No claim: 1 open task',
    ])
  })
})
