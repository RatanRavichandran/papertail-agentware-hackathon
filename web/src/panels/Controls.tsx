import { useRef, useState } from 'react'
import { ApiError, resumeSystem, startRun, stopSystem } from '../api.ts'
import type { State, StopAnswer } from '../api.ts'
import { clock } from '../text.ts'

type Notice = {
  tone: 'good' | 'warn' | 'bad'
  text: string
  saysHalted?: boolean // withdrawn once the system is seen not to be halted
}

const reason = (error: unknown) => (error instanceof Error ? error.message : 'unknown error')

function stopNotice(answer: StopAnswer): Notice {
  if (answer.halted !== true) {
    return { tone: 'bad', text: 'Stop not confirmed: the server did not report the system as halted.' }
  }
  const run = answer.stopped_run === null ? 'No run was active.' : `Run ${answer.stopped_run} stopped.`
  const worker =
    answer.worker_confirmed_ended === true
      ? 'Worker confirmed ended: yes.'
      : answer.worker_confirmed_ended === null
        ? 'No worker to confirm.'
        : 'Worker confirmed ended: NO (not confirmed).'
  return {
    tone: answer.worker_confirmed_ended === false ? 'bad' : 'good',
    text: `System halted. ${run} ${worker}`,
    saysHalted: true,
  }
}

function SystemStatus({ state, stale }: { state: State | null; stale: boolean }) {
  let kind = 'unknown'
  let text = 'STATE UNKNOWN'
  if (state?.halted) {
    kind = 'halted'
    text = 'HALTED'
  } else if (state && state.active_run !== null && state.orphaned) {
    kind = 'orphaned'
    text = `ORPHANED: run ${state.active_run} has no live process`
  } else if (state && state.active_run !== null) {
    kind = 'running'
    text = `RUNNING: run ${state.active_run}`
  } else if (state) {
    kind = 'idle'
    text = 'IDLE'
  }
  return (
    <span data-testid="system-status" className={`status status-${stale ? 'unknown' : kind}`}>
      {text}
      {stale && state ? ' (stale)' : ''}
    </span>
  )
}

interface Props {
  state: State | null
  stale: boolean
  onHalted: (halted: boolean) => void
  onRunRequested: () => void
  onChanged: () => void
}

export default function Controls({ state, stale, onHalted, onRunRequested, onChanged }: Props) {
  const [stopping, setStopping] = useState(false)
  const [busy, setBusy] = useState(false) // a run or resume request is waiting
  const [stopped, setStopped] = useState<Notice | null>(null)
  const [other, setOther] = useState<Notice | null>(null)
  // Never withdrawn: nothing done later shows that such a worker has ended.
  const [warnings, setWarnings] = useState<{ run: number | null; text: string }[]>([])
  // Counts the stops: an answer to a request made before the latest one is dropped.
  const stops = useRef(0)

  // A later reading (a resume from elsewhere) has overtaken the stop's answer.
  if (stopped?.saysHalted && state && !state.halted) setStopped(null)

  const running = state !== null && state.active_run !== null && !state.orphaned
  const canRun = state !== null && !stale && !state.halted && !running && !busy && !stopping
  const canResume = state !== null && state.halted && !busy && !stopping

  async function stop() {
    stops.current += 1
    setStopping(true)
    setOther(null)
    setStopped({ tone: 'warn', text: 'Stop sent. Waiting for the server to answer; not confirmed yet.' })
    let notice: Notice
    try {
      const answer = await stopSystem()
      notice = stopNotice(answer)
      if (answer.worker_confirmed_ended === false) {
        const run = answer.stopped_run
        const text =
          `Warning: the worker of run ${run ?? '(unknown)'} was not confirmed ended ` +
          `(stop answered at ${clock(new Date())}). It may still be alive; Resume does not check it.`
        // One for each run: the first says all there is to say.
        setWarnings((old) => (old.some((w) => w.run === run) ? old : [...old, { run, text }]))
      }
      if (answer.halted === true) onHalted(true)
    } catch (error) {
      const command = `python -m evidencepulse.cli stop --mode ${state?.mode ?? '<mode>'}`
      notice = {
        tone: 'bad',
        text: `Stop not confirmed: ${reason(error)}. Press Stop again, or run: ${command}`,
      }
    }
    setStopped({ ...notice, text: `${clock(new Date())} ${notice.text}` })
    setStopping(false)
    onChanged()
  }

  async function run() {
    const before = stops.current
    const outdated = () => stops.current !== before
    setBusy(true)
    setStopped(null)
    setOther({ tone: 'warn', text: 'Run requested. Waiting for the server.' })
    try {
      const answer = await startRun()
      if (!outdated()) {
        setOther(
          answer.run_id === null
            ? { tone: 'warn', text: 'Run requested; it is still starting. It will appear in the timeline.' }
            : { tone: 'good', text: `Run ${answer.run_id} started.` },
        )
        onRunRequested()
      }
    } catch (error) {
      const lead = error instanceof ApiError ? 'Run not started' : 'Run request not confirmed'
      if (!outdated()) setOther({ tone: 'bad', text: `${lead}: ${reason(error)}` })
    }
    setBusy(false)
    onChanged()
  }

  async function resume() {
    const before = stops.current
    const outdated = () => stops.current !== before
    setBusy(true)
    setOther(null)
    try {
      const answer = await resumeSystem()
      if (answer.halted !== false) throw new Error('the server still reports the system as halted')
      if (!outdated()) {
        setStopped(null)
        setOther({ tone: 'good', text: 'Resumed: runs may start again.' })
        onHalted(false)
      }
    } catch (error) {
      if (!outdated()) setOther({ tone: 'bad', text: `Resume not confirmed: ${reason(error)}` })
    }
    setBusy(false)
    onChanged()
  }

  return (
    <div className="controls">
      <div className="control-row">
        <SystemStatus state={state} stale={stale} />
        <button type="button" onClick={run} disabled={!canRun}>
          Run now
        </button>
        <button type="button" onClick={resume} disabled={!canResume}>
          Resume
        </button>
        {/* The kill switch: never hidden, and usable whatever else is known. */}
        <button type="button" className="stop" onClick={stop} disabled={stopping}>
          {stopping ? 'Stopping…' : 'Stop'}
        </button>
      </div>
      <div aria-live="assertive">
        {warnings.map(({ run, text }) => (
          <p key={String(run)} className="notice notice-bad">{text}</p>
        ))}
        {stopped && <p className={`notice notice-${stopped.tone}`}>{stopped.text}</p>}
        {other && <p className={`notice notice-${other.tone}`}>{other.text}</p>}
      </div>
    </div>
  )
}
