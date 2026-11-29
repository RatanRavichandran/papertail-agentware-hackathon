"""Writes and counts that filing a paper and applying a notice share.

`run` is a pipeline run: its store, gateway and run_id are used.
"""

from evidencepulse.domain import (
    Claim,
    ClaimStatus,
    Outcome,
    Paper,
    PaperRef,
    TaskKind,
    TaskNote,
)
from evidencepulse.rules import claim_status
from evidencepulse.store import Store


def paper_ref(paper: Paper, paper_id: int | None = None) -> PaperRef:
    return PaperRef(
        paper_id=paper_id if paper_id is not None else paper.id,
        pmid=paper.pmid,
        source=paper.source,
        title=paper.title,
        verified=paper.verified,
        synthetic=paper.synthetic,
    )


def claim_counts(store: Store, claim: Claim) -> tuple[ClaimStatus, int, int]:
    """Status and the counted supporting and contesting evidence of a claim."""
    counted = [e for e in store.claim_evidence(claim.id) if e.active and e.verified]
    return (
        ClaimStatus(claim.status),
        sum(e.outcome == Outcome.SUPPORTING for e in counted),
        sum(e.outcome == Outcome.CONTESTS for e in counted),
    )


def open_task(
    run,
    tasks: list[TaskNote],
    kind: TaskKind,
    detail: str,
    paper_id: int | None,
    claim_id: str | None,
    *,
    by_detail: bool = False,
) -> None:
    """Open a task unless one of this kind is open for this paper and claim.

    With `by_detail`, only one that also says the same counts, open or closed by
    a reviewer: what is found again in every run is not asked about again.
    """
    store = run.store
    if store.has_open_task(kind, paper_id, claim_id, detail if by_detail else None):
        return
    if by_detail and store.has_decided_task(kind, paper_id, claim_id, detail):
        return
    args = {"kind": kind, "detail": detail, "paper_id": paper_id, "claim_id": claim_id}
    run.gateway.write(
        "create_task",
        args,
        lambda: store.add_task(
            kind, detail, run_id=run.run_id, paper_id=paper_id, claim_id=claim_id
        ),
    )
    tasks.append(TaskNote(kind=kind, detail=detail, claim_id=claim_id))


def update_statuses(run, reason: str) -> None:
    """Recompute every claim's status from its evidence and open tasks."""
    store = run.store
    for claim in store.claims():
        new = claim_status(store.claim_evidence(claim.id), store.open_task_kinds(claim.id))
        if new != claim.status:
            run.gateway.write(
                "set_claim_status",
                {"claim_id": claim.id, "status": new, "reason": reason},
                lambda: store.set_status(claim.id, new, reason, run.run_id),
            )
