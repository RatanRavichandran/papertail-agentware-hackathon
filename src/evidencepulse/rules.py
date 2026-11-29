"""Comparison outcomes and claim status. Pure functions: no I/O.

The model only extracts values; the outcomes are decided here.
"""

from collections.abc import Iterable
from math import sqrt

from evidencepulse.domain import (
    THRESHOLD_NOT_STATED,
    Claim,
    ClaimStatus,
    Comparison,
    Condition,
    Evidence,
    EvidenceChange,
    Metric,
    Outcome,
    Result,
    ReviewDecision,
    Setting,
    TaskKind,
    Unit,
)

_Z = 1.96  # for a 95% interval
# Counts must give the value, allowing for rounding to a whole percent.
_COUNT_TOLERANCE = 0.005
_FLOAT_NOISE = 1e-9

# The fields that must match, each with the value that never does.
_MATCHED_FIELDS = {
    "condition": Condition.NOT_STATED,
    "setting": Setting.NOT_STATED,
    "threshold": THRESHOLD_NOT_STATED,
    "unit": Unit.NOT_STATED,
}

# A claim with several minimums takes the first of these that any metric gives.
_WORST_FIRST = (
    Outcome.CONTESTS,
    Outcome.POSSIBLE_CHALLENGE,
    Outcome.INCOMPLETE,
    Outcome.SUPPORTING,
)

# The review task the rule table opens for an outcome, if any.
_TASKS = {
    Outcome.CONTESTS: TaskKind.CONTESTS,
    Outcome.POSSIBLE_CHALLENGE: TaskKind.POSSIBLE_CHALLENGE,
    Outcome.AMBIGUOUS: TaskKind.AMBIGUOUS,
    Outcome.INCOMPLETE: TaskKind.INCOMPLETE,
    Outcome.CANNOT_COMPARE: TaskKind.CANNOT_COMPARE,
}

# Outcomes of a result that was comparable with the claim.
_COMPARABLE = (*_WORST_FIRST, Outcome.AMBIGUOUS)

# Evidence or an open task of these kinds waits for a reviewer.
_UNDECIDED = (Outcome.POSSIBLE_CHALLENGE, Outcome.AMBIGUOUS)
_REVIEW_TASKS = (
    TaskKind.POSSIBLE_CHALLENGE,
    TaskKind.AMBIGUOUS,
    TaskKind.UNVERIFIED_SOURCE,
)


def wilson_interval(successes: int, total: int) -> tuple[float, float]:
    """The 95% Wilson score interval. ValueError for impossible counts."""
    if total <= 0 or not 0 <= successes <= total:
        raise ValueError(f"no interval for {successes} successes out of {total}")
    share = successes / total
    spread = _Z * _Z / total
    centre = share + spread / 2
    half = _Z * sqrt(share * (1 - share) / total + spread / (4 * total))
    # At either end the bound is exactly 0 or 1, which rounding could miss.
    low = 0.0 if successes == 0 else (centre - half) / (1 + spread)
    high = 1.0 if successes == total else (centre + half) / (1 + spread)
    return low, high


def _upper_bound(metric: Metric) -> float | None:
    """From the reported interval, else from the counts, else unknown.

    An interval or counts that do not fit the value are ignored.
    """
    low, high = metric.ci_low, metric.ci_high
    if low is not None and high is not None and low <= metric.value <= high:
        return high
    successes, total = metric.successes, metric.total
    if successes is None or total is None or total == 0 or successes > total:
        return None
    if abs(successes / total - metric.value) > _COUNT_TOLERANCE + _FLOAT_NOISE:
        return None
    return wilson_interval(successes, total)[1]


def _metric_outcome(metric: Metric | None, minimum: float) -> Outcome:
    if metric is None:
        return Outcome.INCOMPLETE
    if metric.value >= minimum:
        return Outcome.SUPPORTING
    bound = _upper_bound(metric)
    if bound is not None and bound < minimum:
        return Outcome.CONTESTS
    return Outcome.POSSIBLE_CHALLENGE


def _name(system: str) -> str:
    return " ".join(system.split()).casefold()


def compare(claim: Claim, result: Result) -> Comparison:
    """Compare one result with one claim.

    A result for another system is excluded. A matched field that differs or is
    not stated gives cannot_compare.
    """
    if _name(result.system) not in {_name(n) for n in (claim.system, *claim.aliases)}:
        return Comparison(outcome=Outcome.EXCLUDED)
    mismatched = tuple(
        field
        for field, not_stated in _MATCHED_FIELDS.items()
        if getattr(result, field) != getattr(claim, field)
        or getattr(result, field) == not_stated
    )
    if mismatched:
        return Comparison(
            outcome=Outcome.CANNOT_COMPARE, mismatched_fields=mismatched
        )
    outcomes = {
        _metric_outcome(metric, minimum)
        for metric, minimum in (
            (result.sensitivity, claim.min_sensitivity),
            (result.specificity, claim.min_specificity),
        )
        if minimum is not None
    }
    return Comparison(outcome=next(o for o in _WORST_FIRST if o in outcomes))


def paper_outcome(claim: Claim, results: Iterable[Result]) -> Comparison:
    """One comparison for all of a paper's results.

    Comparable results decide it, and are ambiguous if they disagree. With none,
    cannot_compare names every field that differed in any result for the system.
    """
    named = [
        found
        for found in (compare(claim, result) for result in results)
        if found.outcome != Outcome.EXCLUDED
    ]
    if not named:
        return Comparison(outcome=Outcome.EXCLUDED)
    outcomes = {c.outcome for c in named if c.outcome != Outcome.CANNOT_COMPARE}
    if len(outcomes) > 1:
        return Comparison(outcome=Outcome.AMBIGUOUS)
    if outcomes:
        return Comparison(outcome=outcomes.pop())
    mismatched = {field for c in named for field in c.mismatched_fields}
    return Comparison(
        outcome=Outcome.CANNOT_COMPARE,
        mismatched_fields=tuple(f for f in _MATCHED_FIELDS if f in mismatched),
    )


def apply_provenance(
    comparison: Comparison, verified: bool, synthetic_sandbox: bool
) -> tuple[Outcome, Outcome | None, TaskKind | None]:
    """Return (outcome, proposed_outcome, task_kind) for a paper's comparison.

    `synthetic_sandbox` means sandbox mode and a synthetic paper. A comparable
    outcome from any other unverified source is only proposed: proposed_outcome
    is set, the evidence must be stored as unverified, and the task asks a
    reviewer to accept the source.
    """
    outcome = comparison.outcome
    if verified or synthetic_sandbox or outcome not in _COMPARABLE:
        return outcome, None, _TASKS.get(outcome)
    return outcome, outcome, TaskKind.UNVERIFIED_SOURCE


def task_kind(outcome: Outcome) -> TaskKind | None:
    """The review task the rule table opens for an outcome, if any."""
    return _TASKS.get(outcome)


def claim_status(
    evidence: Iterable[Evidence], open_tasks: Iterable[TaskKind]
) -> ClaimStatus:
    """A claim's status from its evidence and the kinds of its open tasks.

    Only active, verified evidence counts.
    """
    counted = {item.outcome for item in evidence if item.active and item.verified}
    if Outcome.CONTESTS in counted:
        return ClaimStatus.CONTESTED
    if any(o in counted for o in _UNDECIDED) or any(
        kind in _REVIEW_TASKS for kind in open_tasks
    ):
        return ClaimStatus.AWAITING_REVIEW
    if Outcome.SUPPORTING in counted:
        return ClaimStatus.SUPPORTED
    return ClaimStatus.INSUFFICIENT


def resolve_task(
    task_kind: TaskKind,
    decision: ReviewDecision,
    choice: Outcome | None = None,
) -> EvidenceChange:
    """What a reviewer's decision changes in the task's evidence.

    `choice` is supporting or contests, required to accept an ambiguous task and
    refused otherwise. ValueError for that and for unknown values.
    """
    kind = TaskKind(task_kind)
    decision = ReviewDecision(decision)
    choosing = kind == TaskKind.AMBIGUOUS and decision == ReviewDecision.ACCEPT
    if choosing and choice not in (Outcome.SUPPORTING, Outcome.CONTESTS):
        raise ValueError("accepting an ambiguous task needs supporting or contests")
    if not choosing and choice is not None:
        raise ValueError("only accepting an ambiguous task takes a choice")

    if kind not in (
        TaskKind.CONTESTS,
        TaskKind.POSSIBLE_CHALLENGE,
        TaskKind.AMBIGUOUS,
        TaskKind.UNVERIFIED_SOURCE,
    ):
        return EvidenceChange()  # acknowledged
    if decision == ReviewDecision.DISMISS:
        return EvidenceChange(active=False)
    if kind == TaskKind.POSSIBLE_CHALLENGE:
        return EvidenceChange(outcome=Outcome.CONTESTS)
    if kind == TaskKind.UNVERIFIED_SOURCE:
        return EvidenceChange(verified=True)
    if kind == TaskKind.AMBIGUOUS:
        return EvidenceChange(outcome=choice)
    return EvidenceChange()  # an accepted contests task stays contesting
