// Small parts used by several panels. All values are shown as text.
import { words } from './text.ts'

export function Badge({ kind }: { kind: string }) {
  return <span className={`badge badge-${kind}`}>{words(kind)}</span>
}

/** For what the server has not sent yet: never to be read as "there is none". */
export const NotLoaded = () => <p className="empty">Not loaded</p>

export const Synthetic =() => <span className="badge badge-synthetic">synthetic</span>

/** A link to PubMed, only for a digit-only PMID of a paper that is not synthetic. */
export function Pmid({ pmid, synthetic }: { pmid: string | null; synthetic: boolean }) {
  if (!pmid) return null
  if (synthetic || !/^[0-9]+$/.test(pmid)) return <span>PMID {pmid} (not linked)</span>
  return (
    <a href={`https://pubmed.ncbi.nlm.nih.gov/${pmid}/`} target="_blank" rel="noopener noreferrer">
      PMID {pmid}
    </a>
  )
}
