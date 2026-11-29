import pytest

from evidencepulse.domain import (
    Claim,
    ClaimStatus,
    Comparison,
    Described,
    Evidence,
    EvidenceChange,
    Metric,
    Outcome,
    Result,
    ReviewDecision,
    TaskKind,
)
from evidencepulse.rules import (
    apply_provenance,
    claim_status,
    compare,
    paper_outcome,
    resolve_task,
    wilson_interval,
)

CATEGORIES = {
    "condition": "referable_dr",
    "setting": "primary_care",
    "threshold": "manufacturer_default",
    "unit": "patient",
}


def claim(**changes) -> Claim:
    fields = {
        "id": "c1",
        "wording": "RetinaCheck detects referable DR in primary care.",
        "system": "RetinaCheck",
        "aliases": ["RC-AI"],
        "min_sensitivity": 0.90,
        **CATEGORIES,
    }
    return Claim(**(fields | changes))


def metric(value: float, **extra) -> Metric:
    return Metric(value=value, quote="q", **extra)


def result(**changes) -> Result:
    fields = {"system": "RetinaCheck", "category_quotes": {}, **CATEGORIES}
    return Result(**(fields | changes))


SUPPORTING = {"sensitivity": metric(0.95)}
CONTESTING = {"sensitivity": metric(0.80, successes=80, total=100)}
POSSIBLE = {"sensitivity": metric(0.87, successes=87, total=100)}
BOTH = {"min_sensitivity": 0.90, "min_specificity": 0.85}


@pytest.mark.parametrize(
    "sensitivity, outcome",
    [
        (metric(0.95), Outcome.SUPPORTING),
        (metric(0.90), Outcome.SUPPORTING),
        (metric(0.80, successes=80, total=100), Outcome.CONTESTS),
        (metric(0.87, successes=87, total=100), Outcome.POSSIBLE_CHALLENGE),
        (metric(0.80), Outcome.POSSIBLE_CHALLENGE),
        (metric(0.80, ci_low=0.70, ci_high=0.90), Outcome.POSSIBLE_CHALLENGE),
        (metric(0.80, ci_low=0.70, ci_high=0.89), Outcome.CONTESTS),
        (None, Outcome.INCOMPLETE),
    ],
)
def test_rule_table(sensitivity, outcome):
    found = compare(claim(), result(sensitivity=sensitivity))

    assert found == Comparison(outcome=outcome, mismatched_fields=())


def test_specificity_only_claim_ignores_sensitivity():
    wanted = claim(min_sensitivity=None, min_specificity=0.85)

    met = result(sensitivity=metric(0.10), specificity=metric(0.85))
    below = result(sensitivity=metric(0.99), specificity=metric(0.50))

    assert compare(wanted, met).outcome == Outcome.SUPPORTING
    assert compare(wanted, below).outcome == Outcome.POSSIBLE_CHALLENGE


@pytest.mark.parametrize(
    "interval, counts, outcome",
    [
        # The counts alone would contest; the reported interval reaches 0.90.
        ((0.70, 0.92), (80, 100), Outcome.POSSIBLE_CHALLENGE),
        # The counts alone would reach 0.90; the reported interval stays below.
        ((0.80, 0.89), (87, 100), Outcome.CONTESTS),
    ],
)
def test_reported_interval_beats_counts(interval, counts, outcome):
    value = counts[0] / counts[1]
    sensitivity = metric(
        value,
        ci_low=interval[0],
        ci_high=interval[1],
        successes=counts[0],
        total=counts[1],
    )

    assert compare(claim(), result(sensitivity=sensitivity)).outcome == outcome


@pytest.mark.parametrize(
    "field, value",
    [
        ("condition", "any_dr"),
        ("condition", "not_stated"),
        ("setting", "eye_clinic"),
        ("setting", "not_stated"),
        ("threshold", "custom:0.5"),
        ("threshold", "not_stated"),
        ("unit", "eye"),
        ("unit", "not_stated"),
    ],
)
def test_mismatch(field, value):
    found = compare(claim(), result(**SUPPORTING, **{field: value}))

    assert found == Comparison(
        outcome=Outcome.CANNOT_COMPARE, mismatched_fields=(field,)
    )


@pytest.mark.parametrize("field", ["condition", "setting", "threshold", "unit"])
def test_not_stated_never_matches_even_itself(field):
    unstated = {field: "not_stated"}

    found = compare(claim(**unstated), result(**SUPPORTING, **unstated))

    assert found == Comparison(
        outcome=Outcome.CANNOT_COMPARE, mismatched_fields=(field,)
    )


def test_every_mismatched_field_is_named():
    found = compare(claim(), result(unit="image", condition="any_dr"))

    assert found.mismatched_fields == ("condition", "unit")


def test_custom_thresholds_match_only_when_written_alike():
    wanted = claim(threshold="custom:0.5")

    same = result(**SUPPORTING, threshold="custom:0.5")
    other = result(**SUPPORTING, threshold="custom:0.6")

    assert compare(wanted, same).outcome == Outcome.SUPPORTING
    assert compare(wanted, other).mismatched_fields == ("threshold",)


@pytest.mark.parametrize(
    "system", ["RetinaCheck", "retinacheck", "RC-AI", "rc-ai", " RC-AI "]
)
def test_system_and_aliases_match_ignoring_case(system):
    found = compare(claim(), result(**SUPPORTING, system=system))

    assert found.outcome == Outcome.SUPPORTING


@pytest.mark.parametrize("system", ["OtherSystem", "RetinaCheck 2", "RC", ""])
def test_another_system_is_excluded(system):
    # A differing field must not turn it into cannot_compare.
    found = compare(claim(), result(system=system, unit="eye"))

    assert found == Comparison(outcome=Outcome.EXCLUDED, mismatched_fields=())


@pytest.mark.parametrize(
    "sensitivity, specificity, outcome",
    [
        (0.95, None, Outcome.INCOMPLETE),
        (None, 0.90, Outcome.INCOMPLETE),
        (None, None, Outcome.INCOMPLETE),
        (0.95, 0.90, Outcome.SUPPORTING),
        ("contests", 0.90, Outcome.CONTESTS),
        (0.95, "contests", Outcome.CONTESTS),
        ("contests", None, Outcome.CONTESTS),
        ("contests", "possible", Outcome.CONTESTS),
        ("possible", "contests", Outcome.CONTESTS),
        ("possible", None, Outcome.POSSIBLE_CHALLENGE),
        (None, "possible", Outcome.POSSIBLE_CHALLENGE),
        (0.95, "possible", Outcome.POSSIBLE_CHALLENGE),
    ],
)
def test_two_minimums(sensitivity, specificity, outcome):
    def make(value):
        if value is None:
            return None
        if value == "contests":
            return metric(0.50, ci_low=0.40, ci_high=0.60)
        if value == "possible":
            return metric(0.50)
        return metric(value)

    found = compare(
        claim(**BOTH),
        result(sensitivity=make(sensitivity), specificity=make(specificity)),
    )

    assert found.outcome == outcome


@pytest.mark.parametrize(
    "interval",
    [
        {"ci_low": 0.50, "ci_high": 0.70},  # entirely below the value
        {"ci_low": 0.82, "ci_high": 0.89},  # entirely above the value
        {"ci_low": 0.89, "ci_high": 0.50},  # reversed
        {"ci_high": 0.85},  # half an interval
        {"ci_low": 0.70},
    ],
)
def test_bad_interval_ignored(interval):
    alone = result(sensitivity=metric(0.80, **interval))
    # With the interval ignored, the counts give the bound: about 0.867.
    counted = result(
        sensitivity=metric(0.80, successes=80, total=100, **interval)
    )

    assert compare(claim(), alone).outcome == Outcome.POSSIBLE_CHALLENGE
    assert compare(claim(), counted).outcome == Outcome.CONTESTS


@pytest.mark.parametrize(
    "interval",
    [{"ci_low": 0.80, "ci_high": 0.89}, {"ci_low": 0.70, "ci_high": 0.80}],
)
def test_interval_may_end_at_the_value(interval):
    found = compare(claim(), result(sensitivity=metric(0.80, **interval)))

    assert found.outcome == Outcome.CONTESTS


@pytest.mark.parametrize(
    "value, successes, total",
    [
        (0.80, 70, 100),  # ratio far from the value
        (0.80, 806, 1000),  # ratio 0.006 away
        (0.80, 794, 1000),
        (0.80, 120, 100),  # more successes than patients
        (0.80, 0, 0),
        (0.0, 0, 0),
        (0.80, 80, None),
        (0.80, None, 100),
    ],
)
def test_unusable_counts_ignored(value, successes, total):
    sensitivity = metric(value, successes=successes, total=total)

    found = compare(claim(), result(sensitivity=sensitivity))

    assert found.outcome == Outcome.POSSIBLE_CHALLENGE


@pytest.mark.parametrize(
    "value, successes, total",
    [
        (0.80, 805, 1000),  # exactly 0.005 away
        (0.80, 795, 1000),
        (0.865, 87, 100),  # exactly 0.005, but not in floating point
    ],
)
def test_counts_within_rounding_are_used(value, successes, total):
    sensitivity = metric(value, successes=successes, total=total)
    wanted = claim(min_sensitivity=0.95)

    found = compare(wanted, result(sensitivity=sensitivity))

    assert found.outcome == Outcome.CONTESTS


@pytest.mark.parametrize(
    "successes, total, low, high",
    [
        (80, 100, 0.71117, 0.86663),
        (87, 100, 0.79019, 0.92243),
        (0, 10, 0.0, 0.27754),
        (10, 10, 0.72246, 1.0),
    ],
)
def test_wilson_interval(successes, total, low, high):
    assert wilson_interval(successes, total) == pytest.approx((low, high), abs=1e-4)


def test_wilson_interval_ends_are_exact():
    for total in range(1, 200):
        assert wilson_interval(total, total)[1] == 1.0
        assert wilson_interval(0, total)[0] == 0.0


@pytest.mark.parametrize("successes, total", [(0, 0), (11, 10), (-1, 10)])
def test_wilson_interval_rejects_impossible_counts(successes, total):
    with pytest.raises(ValueError):
        wilson_interval(successes, total)


@pytest.mark.parametrize(
    "rows",
    [
        [SUPPORTING, CONTESTING],
        [CONTESTING, SUPPORTING],
        [CONTESTING, POSSIBLE],
        [SUPPORTING, {}],  # supporting and incomplete
        [SUPPORTING, SUPPORTING, POSSIBLE],
    ],
)
def test_paper_outcome_disagreement_is_ambiguous(rows):
    found = paper_outcome(claim(), [result(**row) for row in rows])

    assert found == Comparison(outcome=Outcome.AMBIGUOUS, mismatched_fields=())


@pytest.mark.parametrize(
    "row, outcome",
    [
        (SUPPORTING, Outcome.SUPPORTING),
        (CONTESTING, Outcome.CONTESTS),
        (POSSIBLE, Outcome.POSSIBLE_CHALLENGE),
        ({}, Outcome.INCOMPLETE),
    ],
)
def test_paper_outcome_agreement_keeps_the_outcome(row, outcome):
    found = paper_outcome(claim(), [result(**row), result(**row, system="rc-ai")])

    assert found == Comparison(outcome=outcome, mismatched_fields=())


def test_paper_outcome_none_comparable():
    rows = [
        result(**SUPPORTING, unit="eye", setting="eye_clinic"),
        result(**CONTESTING, unit="image", condition="any_dr"),
        result(system="OtherSystem", threshold="not_stated"),
    ]

    found = paper_outcome(claim(), rows)

    assert found == Comparison(
        outcome=Outcome.CANNOT_COMPARE,
        mismatched_fields=("condition", "setting", "unit"),
    )


def test_paper_outcome_uses_the_comparable_result():
    rows = [
        result(**CONTESTING, unit="eye"),
        result(**SUPPORTING),
        result(**CONTESTING, system="OtherSystem"),
    ]

    found = paper_outcome(claim(), rows)

    assert found == Comparison(outcome=Outcome.SUPPORTING, mismatched_fields=())


@pytest.mark.parametrize("rows", [[], [result(system="OtherSystem")]])
def test_paper_outcome_excluded_when_none_names_the_system(rows):
    assert paper_outcome(claim(), rows) == Comparison(outcome=Outcome.EXCLUDED)


@pytest.mark.parametrize(
    "field",
    [
        "system_version",
        "dataset",
        "population",
        "study_type",
        "validation_method",
    ],
)
@pytest.mark.parametrize("row", [SUPPORTING, CONTESTING, POSSIBLE])
def test_descriptive_fields_do_not_affect_matching(field, row):
    first = result(**row, **{field: Described(value="one", quote="q")})
    second = result(**row, **{field: Described(value="two", quote="q")})
    bare = result(**row)

    assert compare(claim(), first) == compare(claim(), bare)
    assert compare(claim(), second) == compare(claim(), bare)
    assert paper_outcome(claim(), [first, second, bare]) == compare(claim(), bare)


def evidence(outcome, *, verified=True, active=True) -> Evidence:
    return Evidence(outcome=outcome, verified=verified, active=active)


@pytest.mark.parametrize(
    "items, tasks, status",
    [
        ([], [], ClaimStatus.INSUFFICIENT),
        ([evidence(Outcome.SUPPORTING)], [], ClaimStatus.SUPPORTED),
        (
            [evidence(Outcome.SUPPORTING), evidence(Outcome.CONTESTS)],
            [TaskKind.POSSIBLE_CHALLENGE],
            ClaimStatus.CONTESTED,
        ),
        (
            [evidence(Outcome.CONTESTS)]
            + [evidence(Outcome.SUPPORTING) for _ in range(5)],
            [],
            ClaimStatus.CONTESTED,
        ),
        (
            [evidence(Outcome.SUPPORTING)],
            [TaskKind.POSSIBLE_CHALLENGE],
            ClaimStatus.AWAITING_REVIEW,
        ),
        (
            [evidence(Outcome.SUPPORTING)],
            [TaskKind.AMBIGUOUS],
            ClaimStatus.AWAITING_REVIEW,
        ),
        (
            [evidence(Outcome.SUPPORTING)],
            [TaskKind.UNVERIFIED_SOURCE],
            ClaimStatus.AWAITING_REVIEW,
        ),
        ([], [TaskKind.AMBIGUOUS], ClaimStatus.AWAITING_REVIEW),
        # Evidence still undecided needs review whether or not a task is listed.
        (
            [evidence(Outcome.SUPPORTING), evidence(Outcome.POSSIBLE_CHALLENGE)],
            [],
            ClaimStatus.AWAITING_REVIEW,
        ),
        (
            [evidence(Outcome.SUPPORTING), evidence(Outcome.AMBIGUOUS)],
            [],
            ClaimStatus.AWAITING_REVIEW,
        ),
        (
            [evidence(Outcome.SUPPORTING)],
            [
                TaskKind.CANNOT_COMPARE,
                TaskKind.INCOMPLETE,
                TaskKind.QUARANTINE,
                TaskKind.CORRECTION,
                TaskKind.RETRACTION,
                TaskKind.CONTESTS,
            ],
            ClaimStatus.SUPPORTED,
        ),
        (
            [evidence(Outcome.INCOMPLETE), evidence(Outcome.CANNOT_COMPARE)],
            [TaskKind.CANNOT_COMPARE, TaskKind.INCOMPLETE],
            ClaimStatus.INSUFFICIENT,
        ),
        ([evidence(Outcome.EXCLUDED)], [], ClaimStatus.INSUFFICIENT),
    ],
)
def test_status_precedence(items, tasks, status):
    assert claim_status(items, tasks) == status


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome.SUPPORTING,
        Outcome.CONTESTS,
        Outcome.POSSIBLE_CHALLENGE,
        Outcome.AMBIGUOUS,
    ],
)
@pytest.mark.parametrize("flag", ["active", "verified"])
def test_inactive_and_unverified_evidence_does_not_count(outcome, flag):
    ignored = evidence(outcome, **{flag: False})

    assert claim_status([ignored], []) == ClaimStatus.INSUFFICIENT
    assert (
        claim_status([ignored, evidence(Outcome.SUPPORTING)], [])
        == ClaimStatus.SUPPORTED
    )


def test_status_accepts_one_pass_iterables():
    items = iter([evidence(Outcome.SUPPORTING)])
    tasks = iter([TaskKind.AMBIGUOUS])

    assert claim_status(items, tasks) == ClaimStatus.AWAITING_REVIEW


COMPARABLE = [
    (Outcome.SUPPORTING, None),
    (Outcome.CONTESTS, TaskKind.CONTESTS),
    (Outcome.POSSIBLE_CHALLENGE, TaskKind.POSSIBLE_CHALLENGE),
    (Outcome.AMBIGUOUS, TaskKind.AMBIGUOUS),
    (Outcome.INCOMPLETE, TaskKind.INCOMPLETE),
]
NOT_COMPARABLE = [
    (Outcome.CANNOT_COMPARE, TaskKind.CANNOT_COMPARE),
    (Outcome.EXCLUDED, None),
]


@pytest.mark.parametrize("outcome, task", COMPARABLE + NOT_COMPARABLE)
@pytest.mark.parametrize(
    "verified, synthetic_sandbox", [(True, False), (False, True), (True, True)]
)
def test_provenance_of_counting_evidence(outcome, task, verified, synthetic_sandbox):
    found = apply_provenance(
        Comparison(outcome=outcome), verified, synthetic_sandbox
    )

    assert found == (outcome, None, task)


@pytest.mark.parametrize("outcome, _", COMPARABLE)
def test_provenance(outcome, _):
    found = apply_provenance(Comparison(outcome=outcome), False, False)

    assert found == (outcome, outcome, TaskKind.UNVERIFIED_SOURCE)


@pytest.mark.parametrize("outcome, task", NOT_COMPARABLE)
def test_provenance_leaves_results_that_are_not_comparable(outcome, task):
    found = apply_provenance(Comparison(outcome=outcome), False, False)

    assert found == (outcome, None, task)


@pytest.mark.parametrize(
    "synthetic_sandbox, status",
    [(True, ClaimStatus.CONTESTED), (False, ClaimStatus.AWAITING_REVIEW)],
)
def test_synthetic_sandbox_evidence_counts(synthetic_sandbox, status):
    outcome, proposed, task = apply_provenance(
        Comparison(outcome=Outcome.CONTESTS), False, synthetic_sandbox
    )
    item = evidence(outcome, verified=proposed is None)

    assert claim_status([item], [task]) == status


NO_CHANGE = EvidenceChange()
STOP_COUNTING = EvidenceChange(active=False)


@pytest.mark.parametrize(
    "kind, decision, choice, change",
    [
        ("contests", "accept", None, NO_CHANGE),
        ("contests", "dismiss", None, STOP_COUNTING),
        (
            "possible_challenge",
            "accept",
            None,
            EvidenceChange(outcome=Outcome.CONTESTS),
        ),
        ("possible_challenge", "dismiss", None, STOP_COUNTING),
        (
            "ambiguous",
            "accept",
            "supporting",
            EvidenceChange(outcome=Outcome.SUPPORTING),
        ),
        (
            "ambiguous",
            "accept",
            "contests",
            EvidenceChange(outcome=Outcome.CONTESTS),
        ),
        ("ambiguous", "dismiss", None, STOP_COUNTING),
        ("incomplete", "accept", None, NO_CHANGE),
        ("incomplete", "dismiss", None, NO_CHANGE),
        ("cannot_compare", "accept", None, NO_CHANGE),
        ("cannot_compare", "dismiss", None, NO_CHANGE),
        ("quarantine", "accept", None, NO_CHANGE),
        ("quarantine", "dismiss", None, NO_CHANGE),
        ("correction", "accept", None, NO_CHANGE),
        ("correction", "dismiss", None, NO_CHANGE),
        ("retraction", "accept", None, NO_CHANGE),
        ("retraction", "dismiss", None, NO_CHANGE),
        ("unverified_source", "accept", None, EvidenceChange(verified=True)),
        ("unverified_source", "dismiss", None, STOP_COUNTING),
    ],
)
def test_resolve_task(kind, decision, choice, change):
    found = resolve_task(
        TaskKind(kind),
        ReviewDecision(decision),
        None if choice is None else Outcome(choice),
    )

    assert found == change
    # Plain strings, as an interface would send them, mean the same.
    assert resolve_task(kind, decision, choice) == change


@pytest.mark.parametrize(
    "kind, decision, choice",
    [
        ("ambiguous", "accept", None),
        ("ambiguous", "accept", "possible_challenge"),
        ("ambiguous", "accept", "ambiguous"),
        ("ambiguous", "dismiss", "supporting"),
        ("contests", "accept", "supporting"),
        ("unverified_source", "accept", "contests"),
        ("contests", "approve", None),
        ("contests", "", None),
        ("unknown", "accept", None),
    ],
)
def test_resolve_task_refuses_a_bad_decision(kind, decision, choice):
    with pytest.raises(ValueError):
        resolve_task(kind, decision, choice)


@pytest.mark.parametrize(
    "outcome, status",
    [
        (Outcome.SUPPORTING, ClaimStatus.SUPPORTED),
        (Outcome.CONTESTS, ClaimStatus.CONTESTED),
        (Outcome.POSSIBLE_CHALLENGE, ClaimStatus.AWAITING_REVIEW),
        (Outcome.AMBIGUOUS, ClaimStatus.AWAITING_REVIEW),
        (Outcome.INCOMPLETE, ClaimStatus.INSUFFICIENT),
    ],
)
def test_accepting_unverified_source_applies_the_rule_table(outcome, status):
    pending = evidence(outcome, verified=False)
    change = resolve_task(TaskKind.UNVERIFIED_SOURCE, ReviewDecision.ACCEPT)

    accepted = pending.model_copy(update=change.model_dump(exclude_none=True))

    assert claim_status([accepted], []) == status
