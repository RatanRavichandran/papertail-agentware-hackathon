import { useEffect, useRef, useState } from 'react'
import { streamUrl } from '../api.ts'
import type { AuditEvent, Run, State, StreamEnd } from '../api.ts'
import { Badge, NotLoaded } from '../format.tsx'
import { clock, eventCost, shortHashes, summary, usd, words } from '../text.ts'

const RETRY_MS = 3_000
const CLOSED = 2 // EventSource.CLOSED: the browser will not try again

type Connection = 'connecting' | 'open' | 'reconnecting' | 'refused'

interface Followed {
  runId: number | null
  events: AuditEvent[]
  end: StreamEnd | null
  connection: Connection
}

const nothing = (runId: number | null): Followed => ({
  runId, events: [], end: null, connection: 'connecting',
})

/**
 * One run's events as they happen. At most one stream is open: the server allows
 * few, and a browser allows few connections, which the Stop button needs too.
 */
function useRunStream(run: Run | undefined, runId: number | null) {
  const [followed, setFollowed] = useState<Followed>(nothing(null))
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    if (runId === null) return
    let retry: ReturnType<typeof setTimeout> | undefined
    const change = (update: (old: Followed) => Followed) =>
      setFollowed((old) => update(old.runId === runId ? old : nothing(runId)))
    change((old) => ({ ...old, end: null, connection: 'connecting' }))
    const source = new EventSource(streamUrl(runId))
    source.onopen = () => change((old) => ({ ...old, connection: 'open' }))
    source.onmessage = (message) => {
      const event = JSON.parse(message.data) as AuditEvent
      // A new stream starts from the first event again.
      change((old) => ({
        ...old,
        connection: 'open',
        events: event.seq > (old.events.at(-1)?.seq ?? 0) ? [...old.events, event] : old.events,
      }))
    }
    source.addEventListener('end', (message) => {
      source.close() // or the browser would connect again
      const end = JSON.parse((message as MessageEvent<string>).data) as StreamEnd
      change((old) => ({ ...old, end }))
    })
    source.onerror = () => {
      const refused = source.readyState === CLOSED
      change((old) => ({ ...old, connection: refused ? 'refused' : 'reconnecting' }))
      if (refused) retry = setTimeout(() => setAttempt((n) => n + 1), RETRY_MS)
    }
    return () => {
      clearTimeout(retry)
      source.close()
    }
  }, [runId, attempt])

  const current = followed.runId === runId ? followed : nothing(runId)

  // A run seen to have ended another way than the stream said (an orphaned run
  // since marked interrupted) has events that are not here yet: follow it again.
  if (current.end && run && run.state !== 'running' && run.state !== current.end.state) {
    setFollowed({ ...current, end: null, connection: 'connecting' })
    setAttempt((n) => n + 1)
  }

  return current
}

function runLabel(run: Run) {
  return run.orphaned ? 'orphaned' : words(run.state)
}

function status(
  run: Run | undefined, active: boolean, orphanedNow: boolean, followed: Followed, stale: boolean,
): { kind: string; text: string } {
  const { end, connection } = followed
  const orphan = { kind: 'orphaned', text: 'ORPHANED: no live process, not running' }
  if (end) {
    if (end.orphaned) return orphan
    if (end.state === 'running') {
      return { kind: 'unknown', text: 'No longer followed: still recorded as running, not live' }
    }
    return { kind: end.state, text: words(end.state).toUpperCase() }
  }
  if (run?.orphaned || orphanedNow) return orphan
  if (run && run.state !== 'running') return { kind: run.state, text: words(run.state).toUpperCase() }
  if (!run && !active) return { kind: 'unknown', text: 'Loading' }
  if (stale) return { kind: 'unknown', text: 'STALE: was running when last seen' }
  if (connection === 'open') return { kind: 'running', text: 'LIVE' }
  if (connection === 'refused') {
    return { kind: 'unknown', text: 'Running; live stream unavailable, trying again' }
  }
  return { kind: 'unknown', text: 'Running; connecting to the live stream' }
}

interface Props {
  state: State | null
  runs: Run[] | null // null: not loaded
  chosen: number | null // null: follow the latest run
  onChoose: (runId: number | null) => void
  stale: boolean
}

export default function Timeline({ state, runs, chosen, onChoose, stale }: Props) {
  const latest = Math.max(state?.active_run ?? 0, runs?.[0]?.id ?? 0)
  const runId = chosen ?? (latest || null)
  const run = runs?.find((r) => r.id === runId)
  const followed = useRunStream(run, runId)
  const { events } = followed

  const list = useRef<HTMLOListElement>(null)
  const atEnd = useRef(true) // keep showing the newest unless the reader scrolled up
  useEffect(() => {
    atEnd.current = true
  }, [runId])
  useEffect(() => {
    if (list.current && atEnd.current) list.current.scrollTop = list.current.scrollHeight
  }, [events.length])

  const active = runId !== null && state?.active_run === runId
  const shown = status(run, active, active && !!state?.orphaned, followed, stale)
  const started = run ? Date.parse(run.started) : events[0] ? Date.parse(events[0].time) : 0
  const offset = (time: string) => `+${(Math.max(0, Date.parse(time) - started) / 1000).toFixed(1)} s`
  // Whether every event of the run's record is here, which only a settled end
  // says. Until then a count is only a lower bound, and with no event at all
  // there is nothing to count.
  const known = events.length > 0
  const complete = known && followed.end?.settled === true
  const count = (n: number) => (!known ? 'unknown' : complete ? `${n}` : `at least ${n}`)
  const calls = events.filter((e) => e.decision === 'started')
  const modelCalls = calls.filter((e) => e.action.startsWith('model_')).length
  const toolCalls = calls.filter((e) => e.action === 'read_tool').length
  const denied = events.filter((e) => e.decision === 'denied').length
  const step =
    events.findLast((e) => e.decision === 'started' || e.decision === 'completed')?.action ??
    run?.current_step ?? (run ? 'none yet' : 'unknown')
  const mock = run?.synthetic === true
  // An orphaned run's clock means nothing: show where its record ends.
  const lost = shown.kind === 'orphaned'
  // The server's sum and the events' sum can each be behind the other.
  const spent = Math.max(run?.cost_usd ?? 0, events.reduce((sum, e) => sum + e.cost_usd, 0))
  // The sum is final only with all events here and every call's cost reported.
  const final = complete && !lost && !events.some((e) => eventCost(e) === 'cost unknown')
  const cost = !run && !known ? 'unknown' : `${final ? '' : 'at least '}${usd(spent)}`
  const elapsed = lost || !run
    ? events.length ? `last record ${offset(events[events.length - 1].time)}` : 'unknown'
    : `${run.elapsed_seconds.toFixed(1)} s`

  return (
    <section className="panel timeline">
      <header className="panel-head">
        <h2>Run timeline</h2>
        {runs !== null && runs.length > 0 && (
          <label>
            Show run{' '}
            <select value={chosen ?? ''} onChange={(e) => onChoose(Number(e.target.value) || null)}>
              <option value="">Latest (follow)</option>
              {runs.map((r) => (
                <option key={r.id} value={r.id}>
                  Run {r.id}: {runLabel(r)}, {clock(r.started)}
                </option>
              ))}
            </select>
          </label>
        )}
      </header>

      {runId === null ? (
        runs === null ? <NotLoaded /> : <p className="empty">No run yet.</p>
      ) : (
        <>
          <p className="run-line">
            <strong>Run {runId}</strong>
            <span data-testid="run-status" className={`status status-${shown.kind}`}>{shown.text}</span>
            {mock && <span className="badge badge-synthetic">mock model, synthetic</span>}
          </p>
          <dl className="stats">
            <div><dt>Step</dt><dd>{step}</dd></div>
            <div><dt>Elapsed</dt><dd>{elapsed}</dd></div>
            <div>
              <dt>{mock ? 'Cost (mock)' : 'Cost'}</dt>
              <dd data-testid="run-cost">
                {cost}{state ? ` of ${usd(state.budgets.max_cost_usd)}` : ''}
              </dd>
            </div>
            <div>
              <dt>Model calls</dt>
              <dd>
                {count(modelCalls)}
                {known && state ? ` of ${state.budgets.max_model_calls}` : ''}
              </dd>
            </div>
            <div><dt>Investigator tool calls</dt><dd>{count(toolCalls)}</dd></div>
            <div><dt>Denied by gateway</dt><dd>{count(denied)}</dd></div>
          </dl>
          <ol
            className="events"
            aria-label="Run timeline"
            ref={list}
            onScroll={(e) => {
              const box = e.currentTarget
              atEnd.current = box.scrollHeight - box.scrollTop - box.clientHeight < 40
            }}
          >
            {events.map((event) => (
              <li key={event.seq} className={`event event-${event.decision}`}>
                <div className="event-line">
                  <span className="when">{offset(event.time)}</span>
                  <span className="actor">{event.actor}</span>
                  <span className="action">
                    {event.action}
                    {typeof event.arguments.tool === 'string' &&
                      ` → ${event.arguments.tool} ${String(event.arguments.section_id ?? '')}`}
                  </span>
                  <Badge kind={event.decision} />
                  <span className="cost">{eventCost(event)}</span>
                </div>
                <div className="event-detail">{summary(event.arguments)}</div>
                {event.result && <div className="event-result">Result: {shortHashes(event.result)}</div>}
              </li>
            ))}
          </ol>
          {events.length === 0 && <p className="empty">No events received yet.</p>}
        </>
      )}
    </section>
  )
}
