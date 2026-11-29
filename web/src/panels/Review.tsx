import { useState } from 'react'
import { ApiError, decideTask } from '../api.ts'
import type { Choice, Decision, Metric, Task, TaskResult } from '../api.ts'
import { Badge, NotLoaded, Pmid, Synthetic } from '../format.tsx'
import { words } from '../text.ts'

const percent = (value: number) => `${(value * 100).toFixed(1)}%`

function figures(metric: Metric) {
  let text = percent(metric.value)
  if (metric.ci_low !== undefined && metric.ci_high !== undefined) {
    text += ` (CI ${percent(metric.ci_low)} to ${percent(metric.ci_high)})`
  }
  if (metric.successes !== undefined && metric.total !== undefined) {
    text += `, ${metric.successes} of ${metric.total}`
  }
  return text
}

function Quoted({ label, quote }: { label: string; quote: string | null }) {
  return (
    <div className="quoted">
      <span className="quoted-label">{label}</span>
      {quote === null ? <span className="muted">no quote</span> : <blockquote>{quote}</blockquote>}
    </div>
  )
}

function Outcome({ result }: { result: TaskResult }) {
  return (
    <>
      <Badge kind={result.outcome} />
      {result.proposed_outcome && ` · proposed: ${words(result.proposed_outcome)}`}
      {!result.verified && ' · not counted: the source is unverified'}
    </>
  )
}

function Result({ result }: { result: TaskResult }) {
  return (
    <div>
      <p>
        Outcome: <Outcome result={result} />
      </p>
      <p className="muted">System named: {result.system}</p>
      {Object.entries(result.metrics).map(([name, metric]) => (
        <Quoted key={name} label={`${words(name)}: ${figures(metric)}`} quote={metric.quote} />
      ))}
      <details>
        <summary>Conditions and study details, with quotes</summary>
        {Object.entries(result.categories).map(([name, item]) => (
          <Quoted key={name} label={`${words(name)}: ${words(item.value)}`} quote={item.quote} />
        ))}
        {Object.entries(result.details).map(([name, item]) => (
          <Quoted
            key={name}
            label={item.value === undefined ? words(name) : `${words(name)}: ${item.value}`}
            quote={item.quote}
          />
        ))}
      </details>
    </div>
  )
}

// The study details, in the order the comparison lists them.
const DETAILS = [
  'sample_size', 'population', 'reference_standard', 'limitations', 'study_type',
  'system_version', 'dataset', 'validation_method',
]

/** One field of one result, with its quote; undefined if it holds none. */
type Field = (result: TaskResult) => { value?: string; quote: string | null } | undefined

const metric = (name: string): Field => (result) => {
  const found = result.metrics[name]
  return found && { value: figures(found), quote: found.quote }
}
const category = (name: string): Field => (result) => {
  const found = result.categories[name]
  return found && { value: words(found.value), quote: found.quote }
}
const detail = (name: string): Field => (result) => result.details[name]

function rows(results: TaskResult[]): [string, Field][] {
  const all: [string, Field][] = [
    ...['sensitivity', 'specificity'].map((n): [string, Field] => [n, metric(n)]),
    ...['condition', 'setting', 'threshold', 'unit'].map((n): [string, Field] => [n, category(n)]),
    ...DETAILS.map((n): [string, Field] => [n, detail(n)]),
  ]
  // A field that no result holds gets no row.
  return all.filter(([, field]) => results.some((result) => field(result) !== undefined))
}

function Cell({ found }: { found: ReturnType<Field> }) {
  if (found === undefined) return <span className="muted">not recorded</span>
  return (
    <>
      {found.value !== undefined && <div>{found.value}</div>}
      {found.quote === null ? (
        <span className="muted">no quote</span>
      ) : (
        <blockquote>{found.quote}</blockquote>
      )}
    </>
  )
}

/** The task's result beside the other results for its claim, field by field. */
function Comparison({ task, result }: { task: Task; result: TaskResult }) {
  if (!task.compared) {
    return (
      <p className="muted">
        Comparison with other results was not computed for this task: only the first 20 tasks listed
        are compared. Differences and common studies are unknown here.
      </p>
    )
  }
  const columns = [
    { key: 'task', name: `This task: paper ${task.paper?.paper_id}`, paper: task.paper, result },
    ...task.others.map((other) => ({
      key: String(other.paper.paper_id),
      name: `Paper ${other.paper.paper_id}`,
      ...other,
    })),
  ]
  return (
    <>
      {task.warnings.map((warning) => (
        <p key={warning} className="notice notice-warn">{warning} This warning changes no status.</p>
      ))}
      {task.warnings_omitted > 0 && (
        <p className="muted">Warnings not shown here: {task.warnings_omitted} more.</p>
      )}
      {task.possible_reasons.length > 0 && (
        <div className="reasons">
          <p className="quoted-label">
            Where results disagree: possible reasons, not established causes
          </p>
          <ul>
            {task.possible_reasons.map(({ paper_id, fields }) => (
              <li key={paper_id}>Paper {paper_id}: {fields.map(words).join(', ')}</li>
            ))}
          </ul>
          <p className="muted">
            Code compared the model&apos;s recorded wording, which is not shown or checked: the same
            thing in other words is listed too. Read the quotes.
          </p>
        </div>
      )}
      {task.others.length === 0 ? (
        <p className="muted">No other paper has evidence for this claim now.</p>
      ) : (
        <details>
          <summary>Side by side with other results for this claim ({task.others.length})</summary>
          <div className="scroll">
            <table className="compare" aria-label={`Task ${task.id} comparison`}>
              <thead>
                <tr>
                  <th>Field</th>
                  {columns.map((column) => (
                    <th key={column.key}>
                      {column.name} {column.paper?.synthetic && <Synthetic />}
                      <div className="muted">{column.paper?.title}</div>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                <tr>
                  <th>outcome</th>
                  {columns.map(({ key, result }) => (
                    <td key={key}>
                      <Outcome result={result} />
                    </td>
                  ))}
                </tr>
                {rows(columns.map((column) => column.result)).map(([name, field]) => (
                  <tr key={name}>
                    <th>{words(name)}</th>
                    {columns.map((column) => (
                      <td key={column.key}>
                        <Cell found={field(column.result)} />
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {task.others_omitted > 0 && (
            <p className="muted">Not shown here: {task.others_omitted} more results for this claim.</p>
          )}
          <p className="muted">
            A missing warning does not show that studies are independent: only trial registry numbers
            in the stored texts and recorded dataset names are matched.
          </p>
        </details>
      )}
    </>
  )
}

/** Tasks by claim, keeping the server's order. */
function byClaim(tasks: Task[]) {
  const groups = new Map<string | null, Task[]>()
  for (const task of tasks) {
    const id = task.claim?.id ?? null
    groups.set(id, [...(groups.get(id) ?? []), task])
  }
  return [...groups]
}

// Tasks whose decision changes what counts for a claim (spec section 8).
const CHANGES_EVIDENCE = ['contests', 'possible_challenge', 'ambiguous', 'unverified_source']

type Notice = { tone: 'good' | 'warn' | 'bad'; text: string; waiting?: boolean }

async function send(taskId: number, decision: Decision, choice: Choice | null): Promise<Notice> {
  const state = decision === 'accept' ? 'accepted' : 'dismissed'
  try {
    const answer = await decideTask(taskId, decision, choice)
    if (answer.task_id !== taskId || answer.state !== state) {
      throw new Error('the answer did not report this decision')
    }
    const claim = answer.claim_status ? ` Claim status: ${words(answer.claim_status)}.` : ''
    return { tone: 'good', text: `Task ${taskId} ${state}.${claim}` }
  } catch (error) {
    // A refusal, or a busy database: the server says that nothing was written.
    const refused = error instanceof ApiError && (error.status < 500 || error.status === 503)
    const lead = refused ? 'not recorded' : 'not confirmed'
    const reason = error instanceof Error ? error.message : 'unknown error'
    return { tone: 'bad', text: `Task ${taskId}: decision ${lead}: ${reason}` }
  }
}

function Buttons({ task, disabled, decide }: {
  task: Task
  disabled: boolean
  decide: (decision: Decision, choice: Choice | null) => void
}) {
  const button = (label: string, decision: Decision, choice: Choice | null = null) => (
    <button type="button" disabled={disabled} onClick={() => decide(decision, choice)}>
      {label}
    </button>
  )
  return (
    <>
      <div className="control-row">
        {task.kind === 'ambiguous' ? (
          <>
            {button('Accept as supporting', 'accept', 'supporting')}
            {button('Accept as contesting', 'accept', 'contests')}
          </>
        ) : (
          button('Accept', 'accept')
        )}
        {button('Dismiss', 'dismiss')}
      </div>
      {!CHANGES_EVIDENCE.includes(task.kind) && (
        <p className="muted">Acknowledgement only: neither choice changes the claim status.</p>
      )}
    </>
  )
}

interface Props {
  tasks: Task[] | null
  stale: boolean // what is shown may be out of date: nothing is decided on it
  onChanged: () => void
}

export default function Review({ tasks, stale, onChanged }: Props) {
  // By task ID. Kept here, so that it is still said once the task has gone.
  const [notices, setNotices] = useState<Record<number, Notice>>({})
  const say = (id: number, notice: Notice) => setNotices((old) => ({ ...old, [id]: notice }))

  async function decide(id: number, decision: Decision, choice: Choice | null) {
    const sent = `Task ${id}: decision sent. Waiting for the server; not confirmed yet.`
    say(id, { tone: 'warn', text: sent, waiting: true })
    say(id, await send(id, decision, choice))
    onChanged()
  }

  const closed = (id: number) => notices[id]?.waiting || notices[id]?.tone === 'good'
  return (
    <section className="panel">
      <h2>Review queue{tasks && ` (${tasks.length} open)`}</h2>
      <div aria-live="polite">
        {Object.entries(notices).map(([id, { tone, text }]) => (
          <p key={id} className={`notice notice-${tone}`}>{text}</p>
        ))}
      </div>
      {tasks === null && <NotLoaded />}
      {tasks?.length === 0 && <p className="empty">No open review tasks.</p>}
      {byClaim(tasks ?? []).map(([claimId, group]) => (
        <div key={claimId ?? ''}>
          <h3>
            {claimId === null ? 'No claim' : `Claim ${claimId}`}: {group.length} open{' '}
            {group.length === 1 ? 'task' : 'tasks'}
          </h3>
          <div className="cards">
            {group.map((task) => (
              <article key={task.id} className="card">
                <p className="card-head">
                  <Badge kind={task.kind} />
                  <span>
                    Task {task.id} ·{' '}
                    {task.run_id === 0 ? 'opened by a review decision' : `run ${task.run_id}`}
                  </span>
                  {(task.paper?.synthetic || task.claim?.synthetic) && <Synthetic />}
                </p>
                <p>{task.detail}</p>
                {task.claim && <p className="muted">Claim {task.claim.id} ({task.claim.system})</p>}
                {task.paper && (
                  <>
                    <p className="paper-title">{task.paper.title}</p>
                    <p className="muted">
                      {task.paper.source} · {task.paper.verified ? 'verified source' : 'unverified source'}{' '}
                      <Pmid pmid={task.paper.pmid} synthetic={task.paper.synthetic} />
                    </p>
                  </>
                )}
                {task.result && <Result result={task.result} />}
                {task.result && <Comparison task={task} result={task.result} />}
                <Buttons
                  task={task}
                  disabled={stale || closed(task.id)}
                  decide={(decision, choice) => decide(task.id, decision, choice)}
                />
              </article>
            ))}
          </div>
        </div>
      ))}
    </section>
  )
}
