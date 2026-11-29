import type { ClaimState, HistoryEntry } from '../api.ts'
import { Badge, NotLoaded, Synthetic } from '../format.tsx'
import { clock, words } from '../text.ts'

const minimum = (value: number | null) => (value === null ? 'none' : `at least ${(value * 100).toFixed(1)}%`)

interface Props {
  claims: ClaimState[] | null // null: not loaded
  history: Record<string, HistoryEntry[]>
}

export default function Claims({ claims, history }: Props) {
  return (
    <section className="panel">
      <h2>Claims</h2>
      {claims === null && <NotLoaded />}
      {claims?.length === 0 && <p className="empty">No claims to show.</p>}
      {claims?.map((claim) => (
        <article key={claim.id} className="card">
          <p className="card-head">
            <strong>{claim.system}</strong>
            <Badge kind={claim.status} />
            {claim.synthetic && <Synthetic />}
          </p>
          <p className="muted">{claim.id}</p>
          <p>{claim.wording}</p>
          <p>
            Sensitivity {minimum(claim.min_sensitivity)}; specificity {minimum(claim.min_specificity)}.
          </p>
          <p className="muted">
            {words(claim.condition)} · {words(claim.setting)} · per {words(claim.unit)} · threshold{' '}
            {words(claim.threshold)}
          </p>
          <p>
            Counted evidence: {claim.supporting} supporting, {claim.contesting} contesting
          </p>
          <h3>Status history</h3>
          {!history[claim.id] ? (
            <NotLoaded />
          ) : history[claim.id].length ? (
            <ul className="history">
              {history[claim.id].map((entry, index) => (
                <li key={index}>
                  {clock(entry.time)} · run {entry.run_id}: {words(entry.old_status)} →{' '}
                  {words(entry.new_status)} ({entry.reason})
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">No changes recorded.</p>
          )}
        </article>
      ))}
    </section>
  )
}
