import type { AuditEvent } from '../api.ts'
import { Badge, NotLoaded } from '../format.tsx'
import { clock, eventCost, shortHashes, summary } from '../text.ts'

export default function Audit({ events }: { events: AuditEvent[] | null }) {
  return (
    <section className="panel">
      <h2>Audit log{events && ` (newest ${events.length} events)`}</h2>
      {events === null ? (
        <NotLoaded />
      ) : events.length === 0 ? (
        <p className="empty">No events recorded yet.</p>
      ) : (
        <div className="scroll">
          <table aria-label="Audit log">
            <thead>
              <tr>
                <th>Time</th><th>Run</th><th>Actor</th><th>Action</th><th>Decision</th>
                <th>Details</th><th>Cost</th>
              </tr>
            </thead>
            <tbody>
              {events.map((event) => (
                <tr key={`${event.run_id}-${event.seq}`}>
                  <td>{clock(event.time)}</td>
                  {/* Run 0 holds what a person does outside any run. */}
                  <td>{event.run_id || 'none'}</td>
                  <td>{event.actor}</td>
                  <td>{event.action}</td>
                  <td><Badge kind={event.decision} /></td>
                  <td>
                    {summary(event.arguments)}
                    {event.result && <div className="muted">Result: {shortHashes(event.result)}</div>}
                  </td>
                  <td>{eventCost(event)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
