import type { Paper } from '../api.ts'
import { Badge, NotLoaded, Pmid, Synthetic } from '../format.tsx'

export default function Library({ papers }: { papers: Paper[] | null }) {
  return (
    <section className="panel">
      <h2>Library{papers && ` (${papers.length} papers)`}</h2>
      {papers === null ? (
        <NotLoaded />
      ) : papers.length === 0 ? (
        <p className="empty">No papers filed yet.</p>
      ) : (
        <div className="scroll">
          <table aria-label="Library">
            <thead>
              <tr>
                <th>#</th><th>Title</th><th>Source</th><th>PubMed</th><th>Trust</th><th>Status</th>
              </tr>
            </thead>
            <tbody>
              {papers.map((paper) => (
                <tr key={paper.id}>
                  <td>{paper.id}</td>
                  <td>{paper.title}</td>
                  <td>{paper.source}</td>
                  <td><Pmid pmid={paper.pmid} synthetic={paper.synthetic} /></td>
                  <td>
                    {paper.verified ? 'verified' : 'unverified'} {paper.synthetic && <Synthetic />}
                  </td>
                  <td>{paper.status && <Badge kind={paper.status} />}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
