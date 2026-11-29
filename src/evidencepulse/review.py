"""A reviewer's decisions on review tasks (spec section 8, the task table).

A decision is a person's write: one transaction through `human_write`, allowed
while the system is halted and while a run is active. Nothing a run does later
reopens the task. What it changed stops counting only if the paper is retracted
or quarantined, or verified text with another finding replaces an unverified file.

Refusal messages are stored in the audit log: they hold task numbers and fixed
words only, never text of a document or of the model.
"""

from evidencepulse.domain import (
    ClaimStatus,
    Decided,
    Outcome,
    Refused,
    ReviewDecision,
    TaskKind,
)
from evidencepulse.gateway import human_write
from evidencepulse.rules import claim_status, resolve_task, task_kind
from evidencepulse.store import CONTROL_RUN, Store

# The state a task gets from each decision.
STATES = {ReviewDecision.ACCEPT: "accepted", ReviewDecision.DISMISS: "dismissed"}


class NoSuchTask(Refused):
    """There is no task with this ID."""


class TaskClosed(Refused):
    """The task was already decided, or superseded."""


class BadChoice(Refused):
    """The choice is missing, not allowed or not one of the two outcomes."""


def decide_task(
    store: Store,
    task_id: int,
    decision: ReviewDecision,
    choice: Outcome | None = None,
) -> ClaimStatus | None:
    """Accept or dismiss an open task and return its claim's status afterwards.

    None for a task without a claim. `choice` is supporting or contests, needed
    to accept an ambiguous task and refused otherwise. Raises NoSuchTask,
    TaskClosed, BadChoice, or Refused for arguments that fit no schema; nothing
    changes then.
    """
    args = {"task_id": task_id, "decision": decision, "choice": choice}
    done = human_write(
        store,
        "decide_task",
        args,
        lambda: _decide(store, task_id, ReviewDecision(decision), choice),
    )
    return done.status


def _decide(
    store: Store, task_id: int, decision: ReviewDecision, choice: Outcome | None
) -> Decided:
    """Runs inside the decide_task transaction."""
    task = store.task(task_id)
    if task is None:
        raise NoSuchTask(f"there is no task {task_id}")
    if task["state"] != "open":
        raise TaskClosed(f"task {task_id} is already {task['state']}")
    kind = TaskKind(task["kind"])
    try:
        change = resolve_task(kind, decision, choice)
    except ValueError as error:  # its messages are fixed words
        raise BadChoice(f"task {task_id}: {error}") from None
    store.close_task(task_id, STATES[decision])
    claim_id, paper_id = task["claim_id"], task["paper_id"]
    if claim_id is None:
        return Decided(None)
    opened = None
    if paper_id is not None:
        store.apply_change(paper_id, claim_id, change)
        if kind == TaskKind.UNVERIFIED_SOURCE and decision == ReviewDecision.ACCEPT:
            opened = _open_outcome_task(store, task)
    old = next(c.status for c in store.claims() if c.id == claim_id)
    new = claim_status(
        store.claim_evidence(claim_id), store.open_task_kinds(claim_id)
    )
    if new != old:
        reason = f"reviewer {decision} task {task_id}"
        store.set_status(claim_id, new, reason, CONTROL_RUN)
    return Decided(new, opened)


def _open_outcome_task(store: Store, task: dict) -> int | None:
    """Open the rule table's task, if it has one, for the outcome of an accepted
    source: without it that outcome could never be decided.

    A decision opens it, not a run, so it is filed under CONTROL_RUN.
    """
    claim_id, paper_id = task["claim_id"], task["paper_id"]
    found = store.linked_result(claim_id, paper_id, True)
    if found is None:
        return None
    outcome = found[0].outcome
    kind = task_kind(outcome)
    if kind is None or store.has_open_task(kind, paper_id, claim_id):
        return None
    detail = (
        f"The source was accepted in task {task['id']}; the outcome {outcome} now "
        f"needs a decision. {task['detail']}"
    )[:2000]
    return store.add_task(
        kind, detail, run_id=CONTROL_RUN, paper_id=paper_id, claim_id=claim_id
    )
