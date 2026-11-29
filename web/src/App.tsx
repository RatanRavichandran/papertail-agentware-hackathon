import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, get } from './api.ts'
import type { AuditEvent, HistoryEntry, Paper, Run, State, Task } from './api.ts'
import { clock } from './text.ts'
import Audit from './panels/Audit.tsx'
import Claims from './panels/Claims.tsx'
import Controls from './panels/Controls.tsx'
import Library from './panels/Library.tsx'
import Review from './panels/Review.tsx'
import Timeline from './panels/Timeline.tsx'

const RUNNING_MS = 1_000
const IDLE_MS = 3_000

/** null, or no entry in `history`: not loaded, which is not the same as empty. */
interface Data {
  state: State | null
  runs: Run[] | null
  tasks: Task[] | null
  papers: Paper[] | null
  audit: AuditEvent[] | null
  history: Record<string, HistoryEntry[]>
}

const NOTHING: Data = { state: null, runs: null, tasks: null, papers: null, audit: null, history: {} }

/**
 * Everything but the live events, read again and again. One request at a time,
 * so that connections stay free for the live stream and the Stop button.
 */
function useServerData() {
  const [data, setData] = useState<Data>(NOTHING)
  const [problem, setProblem] = useState<string | null>(null)
  const [updated, setUpdated] = useState<Date | null>(null)
  const [round, setRound] = useState(0)
  const reading = useRef<AbortController>(null)

  useEffect(() => {
    const cancel = new AbortController()
    reading.current = cancel
    let timer: ReturnType<typeof setTimeout> | undefined
    let delay = IDLE_MS

    const load = <T,>(url: string) => get<T>(url, cancel.signal)
    function keep(part: Partial<Data>) {
      cancel.signal.throwIfAborted() // an answer from before an action is outdated
      setData((old) => ({ ...old, ...part }))
    }

    async function read() {
      try {
        const state = await load<State>('/api/state')
        keep({ state })
        delay = state.active_run !== null && !state.orphaned ? RUNNING_MS : IDLE_MS
        keep({ runs: await load<Run[]>('/api/runs') })
        keep({ tasks: await load<Task[]>('/api/tasks?state=open') })
        keep({ papers: await load<Paper[]>('/api/papers') })
        keep({ audit: await load<AuditEvent[]>('/api/audit?limit=200') })
        for (const claim of state.claims) {
          const url = `/api/claims/${encodeURIComponent(claim.id)}/history`
          const entries = await load<HistoryEntry[]>(url)
          cancel.signal.throwIfAborted()
          setData((old) => ({ ...old, history: { ...old.history, [claim.id]: entries } }))
        }
        setProblem(null)
        setUpdated(new Date())
      } catch (error) {
        if (cancel.signal.aborted) return
        setProblem(
          error instanceof ApiError
            ? `The server answered with an error: ${error.message}.`
            : 'Cannot reach the server.',
        )
      }
      if (!cancel.signal.aborted) timer = setTimeout(read, delay)
    }

    read()
    return () => {
      cancel.abort()
      clearTimeout(timer)
    }
  }, [round])

  /** Read again now, taking nothing more from the reading in progress. */
  const refresh = useCallback(() => {
    reading.current?.abort()
    setRound((n) => n + 1)
  }, [])
  /** What a stop or resume answer said, before the next reading shows it. */
  const setHalted = useCallback(
    (halted: boolean) =>
      setData((old) => ({ ...old, state: old.state && { ...old.state, halted } })),
    [],
  )
  return { data, problem, updated, refresh, setHalted }
}

function Banner({ state }: { state: State | null }) {
  if (state?.mode === 'sandbox') {
    return (
      <p className="banner">
        <strong>SYNTHETIC SANDBOX DATA</strong> Invented systems and papers. Mock model: recorded
        responses, not a real model. Nothing here is a real finding.
      </p>
    )
  }
  if (state?.synthetic) {
    return (
      <p className="banner">
        <strong>SYNTHETIC OR MOCK DATA</strong> Not all of what is shown is real.
      </p>
    )
  }
  return null
}

export default function App() {
  const { data, problem, updated, refresh, setHalted } = useServerData()
  const [chosen, setChosen] = useState<number | null>(null)
  const { state } = data
  const stale = problem !== null

  return (
    <>
      <div className="top">
        <header className="title">
          <h1>EvidencePulse</h1>
          <span className="muted">
            {state ? `${state.mode} mode` : 'mode unknown'}
            {updated && ` · last updated ${clock(updated)}`}
          </span>
        </header>
        <Banner state={state} />
        {problem && (
          <p className="problem" role="alert">
            {problem}{' '}
            {updated
              ? `What is shown below is stale (last full update ${clock(updated)}).`
              : 'Nothing was fully loaded; anything shown may be stale.'}
          </p>
        )}
        <Controls
          state={state}
          stale={stale}
          onHalted={setHalted}
          onRunRequested={() => setChosen(null)}
          onChanged={refresh}
        />
      </div>
      <main className={stale ? 'outdated' : ''}>
        <div className="live">
          <Timeline state={state} runs={data.runs} chosen={chosen} onChoose={setChosen} stale={stale} />
          <Claims claims={state?.claims ?? null} history={data.history} />
        </div>
        <Review tasks={data.tasks} stale={stale} onChanged={refresh} />
        <Library papers={data.papers} />
        <Audit events={data.audit} />
      </main>
    </>
  )
}
