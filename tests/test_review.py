"""Reviewer decisions: the task table of spec section 8, and what protects them.

Every claim, system, paper and PMID here is invented and labelled synthetic.
No test uses the network.
"""

import pytest
from fastapi.testclient import TestClient

from evidencepulse import api, review
from evidencepulse.domain import (
    Claim,
    ClaimStatus,
    Decision,
    Notice,
    Outcome,
    Paper,
    Refused,
    ReviewDecision,
    RunState,
    Setting,
    TaskKind,
)
from evidencepulse.fulltext import Section
from evidencepulse.pipeline import Sources
from evidencepulse.review import BadChoice, NoSuchTask, TaskClosed, decide_task
from evidencepulse.rules import claim_status
from evidencepulse.runner import load_config
from evidencepulse.store import CONTROL_RUN, Store

from helpers import (
    CLAIM,
    FakeFullText,
    FakeModel,
    FakePubMed,
    abstract,
    contesting,
    count,
    open_kinds,
    pubmed_paper,
    put,
    rows,
    run,
    status,
    supporting,
)
from test_api import HEADERS, make_project
from test_investigate import SECTIONS, TwoReadings, without_unit
from test_retries import PMID, Later, World

ACCEPT, DISMISS = ReviewDecision.ACCEPT, ReviewDecision.DISMISS
HOUR = __import__("datetime").timedelta(hours=1)


def a_task(store, kind, outcome=None, *, verified=True, claim=True):
    """A synthetic paper with one open task, and its evidence if `outcome`."""
    run_id = store.active_run()
    if run_id is None:
        run_id = store.start_run()
        store.finish_run(run_id, RunState.COMPLETED)
    _, result = contesting()
    number = count(store, "papers") + 1
    paper_id = store.add_paper(
        Paper(
            content_hash=f"synthetic-{number}",
            title="SYNTHETIC TEST PAPER",
            text="SYNTHETIC DOCUMENT TEXT",
            source="drop:x.txt",
            verified=verified,
            synthetic=True,
        )
    )
    claim_id = CLAIM.id if claim else None
    if outcome is not None:
        result_id = store.add_result(paper_id, result)
        store.link_evidence(
            CLAIM.id,
            result_id,
            outcome,
            verified=verified,
            proposed_outcome=None if verified else outcome,
        )
    task_id = store.add_task(
        kind,
        "SYNTHETIC DETAIL TEXT",
        run_id=run_id,
        paper_id=paper_id,
        claim_id=claim_id,
    )
    new = claim_status(store.claim_evidence(CLAIM.id), store.open_task_kinds(CLAIM.id))
    store.set_status(CLAIM.id, new, "synthetic setup", run_id)
    return task_id


def evidence(store):
    return rows(store, "SELECT outcome, verified, active FROM evidence ORDER BY id")


def task_states(store):
    return rows(store, "SELECT kind, state FROM tasks ORDER BY id")


# --- the task table, row by row ---


@pytest.mark.parametrize(
    "kind, outcome, decision, choice, after, link",
    [
        ("contests", "contests", ACCEPT, None, "contested", ("contests", 1, 1)),
        ("contests", "contests", DISMISS, None, "insufficient", ("contests", 1, 0)),
        ("possible_challenge", "possible_challenge", ACCEPT, None, "contested",
         ("contests", 1, 1)),
        ("possible_challenge", "possible_challenge", DISMISS, None, "insufficient",
         ("possible_challenge", 1, 0)),
        ("ambiguous", "ambiguous", ACCEPT, Outcome.SUPPORTING, "supported",
         ("supporting", 1, 1)),
        ("ambiguous", "ambiguous", ACCEPT, Outcome.CONTESTS, "contested",
         ("contests", 1, 1)),
        ("ambiguous", "ambiguous", DISMISS, None, "insufficient", ("ambiguous", 1, 0)),
        *(
            (kind, outcome, decision, None, "insufficient", (outcome, 1, 1))
            for kind, outcome in (
                ("incomplete", "incomplete"),
                ("cannot_compare", "cannot_compare"),
            )
            for decision in (ACCEPT, DISMISS)
        ),
    ],
)
def test_the_task_table(store, kind, outcome, decision, choice, after, link):
    task_id = a_task(store, TaskKind(kind), Outcome(outcome))
    before = status(store)

    new = decide_task(store, task_id, decision, choice)

    assert new == after == status(store)
    assert evidence(store) == [link]
    state = "accepted" if decision == ACCEPT else "dismissed"
    assert task_states(store) == [(kind, state)]
    if after != before:
        last = store.history(CLAIM.id)[-1]
        assert last.reason == f"reviewer {decision} task {task_id}"
        assert last.run_id == CONTROL_RUN
        assert (last.old_status, last.new_status) == (before, after)
    else:
        assert store.history(CLAIM.id)[-1].reason == "synthetic setup"
    [event] = store.events(CONTROL_RUN)
    assert (event.actor, event.action, event.decision) == (
        "human", "decide_task", Decision.COMPLETED
    )
    assert event.arguments == {
        "task_id": task_id, "decision": decision, "choice": choice
    }
    assert event.result == f"claim status {after}"


@pytest.mark.parametrize("decision", [ACCEPT, DISMISS])
@pytest.mark.parametrize("kind", ["quarantine", "correction", "retraction"])
def test_acknowledged_tasks_have_no_status_effect(store, kind, decision):
    task_id = a_task(store, TaskKind(kind))
    history = store.history(CLAIM.id)
    assert decide_task(store, task_id, decision) == ClaimStatus.INSUFFICIENT
    assert store.history(CLAIM.id) == history
    assert store.open_task_count() == 0


def test_a_task_without_a_claim_returns_none(store):
    task_id = a_task(store, TaskKind.QUARANTINE, claim=False)
    assert decide_task(store, task_id, ACCEPT) is None
    assert store.task(task_id)["state"] == "accepted"
    assert store.events(CONTROL_RUN)[-1].result == "None"


# --- unverified sources ---


@pytest.mark.parametrize(
    "proposed, after, follows",
    [
        ("supporting", "supported", []),
        ("contests", "contested", ["contests"]),
        ("incomplete", "insufficient", ["incomplete"]),
        ("possible_challenge", "awaiting_review", ["possible_challenge"]),
        ("ambiguous", "awaiting_review", ["ambiguous"]),
    ],
)
def test_accepting_an_unverified_source_counts_the_proposed_outcome(
    store, proposed, after, follows
):
    task_id = a_task(
        store, TaskKind.UNVERIFIED_SOURCE, Outcome(proposed), verified=False
    )
    assert status(store) == "awaiting_review"
    assert decide_task(store, task_id, ACCEPT) == after
    assert evidence(store) == [(proposed, 1, 1)]
    # Every outcome that has a task in the rule table gets it now.
    assert open_kinds(store) == follows
    opened = [task["id"] for task in store.tasks("open")]
    said = f"claim status {after}" + "".join(f"; opened task {i}" for i in opened)
    assert store.events(CONTROL_RUN)[-1].result == said


@pytest.mark.parametrize(
    "proposed, decision, choice, after",
    [
        ("possible_challenge", ACCEPT, None, "contested"),
        ("possible_challenge", DISMISS, None, "insufficient"),
        ("contests", ACCEPT, None, "contested"),
        ("contests", DISMISS, None, "insufficient"),
        ("ambiguous", ACCEPT, Outcome.SUPPORTING, "supported"),
        ("incomplete", DISMISS, None, "insufficient"),
    ],
)
def test_the_task_that_follows_an_accepted_source_can_be_decided(
    store, proposed, decision, choice, after
):
    first = a_task(
        store, TaskKind.UNVERIFIED_SOURCE, Outcome(proposed), verified=False
    )
    decide_task(store, first, ACCEPT)
    [task] = store.tasks("open")
    assert task["kind"] == proposed
    assert task["run_id"] == CONTROL_RUN  # a decision opened it, not a run
    assert (task["paper_id"], task["claim_id"]) == (1, CLAIM.id)
    assert decide_task(store, task["id"], decision, choice) == after


def test_dismissing_an_unverified_source_removes_the_evidence(store):
    task_id = a_task(
        store, TaskKind.UNVERIFIED_SOURCE, Outcome.CONTESTS, verified=False
    )
    assert decide_task(store, task_id, DISMISS) == ClaimStatus.INSUFFICIENT
    assert evidence(store) == [("contests", 0, 0)]
    assert open_kinds(store) == []


def test_a_decision_touches_only_its_own_paper(store):
    first = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    assert decide_task(store, first, DISMISS) == ClaimStatus.CONTESTED
    assert [active for _, _, active in evidence(store)] == [0, 1]


# --- refusals ---


def refused(store, error, task_id, decision, choice=None):
    before = (evidence(store), task_states(store), store.history(CLAIM.id))
    with pytest.raises(error) as caught:
        decide_task(store, task_id, decision, choice)
    assert (evidence(store), task_states(store), store.history(CLAIM.id)) == before
    event = store.events(CONTROL_RUN)[-1]
    assert event.decision == Decision.DENIED
    assert "SYNTHETIC" not in event.result and "SYNTHETIC" not in str(caught.value)
    return str(caught.value)


@pytest.mark.parametrize("first", [ACCEPT, DISMISS])
def test_a_second_decision_is_refused(store, first):
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    decide_task(store, task_id, first)
    for second in (ACCEPT, DISMISS):
        assert "already" in refused(store, TaskClosed, task_id, second)


def test_a_superseded_task_is_refused(store):
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    store.deactivate_paper(1)
    assert "superseded" in refused(store, TaskClosed, task_id, ACCEPT)


def test_an_unknown_task_is_refused(store):
    refused(store, NoSuchTask, 99, ACCEPT)


@pytest.mark.parametrize(
    "kind, decision, choice",
    [
        ("ambiguous", ACCEPT, None),
        ("ambiguous", ACCEPT, Outcome.INCOMPLETE),
        ("ambiguous", DISMISS, Outcome.SUPPORTING),
        ("contests", ACCEPT, Outcome.CONTESTS),
    ],
)
def test_a_wrong_choice_is_refused(store, kind, decision, choice):
    task_id = a_task(store, TaskKind(kind), Outcome(kind))
    refused(store, BadChoice, task_id, decision, choice)


def test_an_unknown_decision_is_refused(store):
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    with pytest.raises(Refused):
        decide_task(store, task_id, "delete")
    assert open_kinds(store) == ["contests"]


# --- the write itself ---


def test_a_decision_is_allowed_while_halted(store):
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    store.halt()
    decide_task(store, task_id, DISMISS)
    assert store.halted() and status(store) == "insufficient"


def test_a_failed_decision_leaves_nothing_behind(store, monkeypatch):
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)

    def fail(*args):
        raise OSError("synthetic failure")

    monkeypatch.setattr(store, "set_status", fail)
    with pytest.raises(OSError):
        decide_task(store, task_id, DISMISS)
    assert open_kinds(store) == ["contests"] and evidence(store) == [("contests", 1, 1)]
    assert [e.decision for e in store.events(CONTROL_RUN)] == [Decision.FAILED]


def test_a_decision_during_an_active_run_commits_at_once(store, drop):
    model = FakeModel()
    model.add(put(drop, "a.txt", contesting()[0]), contesting()[1])
    run(store, Sources(drop_folder=drop, drop_synthetic=True), model)
    [task] = store.tasks("open")
    put(drop, "b.txt", supporting()[0])
    model.add(supporting()[0], supporting()[1])
    seen = []

    def decide():
        if seen:
            return
        path = rows(store, "PRAGMA database_list")[0][2]
        with Store(path) as other:
            assert other.active_run() is not None
            decide_task(other, task["id"], DISMISS)
        # Committed: another connection sees all of it while the run goes on.
        seen.append((status(store), task_states(store), evidence(store)[0]))

    model.on_screen = decide
    summary = run(store, Sources(drop_folder=drop, drop_synthetic=True), model)
    assert seen == [
        ("insufficient", [("contests", "dismissed")], ("contests", 1, 0))
    ]
    assert summary.state == RunState.COMPLETED
    assert status(store) == "supported"
    assert task_states(store) == [("contests", "dismissed")]


# --- the agent never undoes a decision ---


def contested_by_a_file(store, drop, synthetic=True):
    model = FakeModel()
    model.add(put(drop, "a.txt", contesting()[0]), contesting()[1])
    sources = Sources(drop_folder=drop, drop_synthetic=synthetic)
    run(store, sources, model)
    [task] = store.tasks("open")
    return model, sources, task


@pytest.mark.parametrize("decision", [ACCEPT, DISMISS])
def test_later_runs_keep_a_decision(store, drop, decision):
    model, sources, task = contested_by_a_file(store, drop)
    decided = decide_task(store, task["id"], decision)
    history = store.history(CLAIM.id)
    for _ in range(2):
        run(store, sources, model)
    assert status(store) == decided
    assert store.history(CLAIM.id) == history
    assert count(store, "tasks") == 1


class OneNotice:
    def __init__(self, kind):
        self.kind = kind

    def check(self, papers):
        return [
            Notice(kind=self.kind, source="sandbox", paper_id=p.id, reference="unstated")
            for p in papers
        ], []


def test_a_retraction_stops_accepted_evidence_and_keeps_the_decision(store, drop):
    model, sources, task = contested_by_a_file(store, drop)
    decide_task(store, task["id"], ACCEPT)
    run(store, Sources(notices=OneNotice("retraction")), model)
    assert status(store) == "insufficient"
    assert task_states(store) == [("contests", "accepted"), ("retraction", "open")]
    assert [active for _, _, active in evidence(store)] == [0]
    retraction = store.tasks("open")[0]
    decide_task(store, retraction["id"], DISMISS)
    run(store, Sources(notices=OneNotice("retraction")), model)
    assert status(store) == "insufficient" and open_kinds(store) == []


def test_a_correction_after_a_decision_reopens_nothing(store, drop):
    model, sources, task = contested_by_a_file(store, drop)
    decide_task(store, task["id"], DISMISS)
    run(store, Sources(notices=OneNotice("correction")), model)
    # The dismissed evidence links no claim, so the correction task has none.
    assert task_states(store) == [("contests", "dismissed"), ("correction", "open")]
    assert status(store) == "insufficient"


@pytest.mark.parametrize("decision", [ACCEPT, DISMISS])
def test_a_closed_unreadable_file_task_is_not_opened_again(store, drop, decision):
    (drop / "broken.pdf").write_bytes(b"SYNTHETIC not a pdf")
    sources = Sources(drop_folder=drop, drop_synthetic=True)
    run(store, sources, FakeModel())
    [task] = store.tasks("open")
    assert task["kind"] == "unreadable_file"
    decide_task(store, task["id"], decision)
    run(store, sources, FakeModel())
    assert count(store, "tasks") == 1
    (drop / "other.pdf").write_bytes(b"SYNTHETIC not a pdf either")
    run(store, sources, FakeModel())
    assert open_kinds(store) == ["unreadable_file"]


def readings(second=None):
    """An abstract without a unit, and what its full text then gives."""
    text, first, complete = without_unit()
    if second == "contesting":
        quote = "sensitivity was 50.0% (95% CI, 40.0%-60.0%)"
        text = text.replace(first.sensitivity.quote, quote)
        low = first.sensitivity.model_copy(
            update={"value": 0.5, "ci_low": 0.4, "ci_high": 0.6, "quote": quote}
        )
        first = first.model_copy(update={"sensitivity": low})
        complete = complete.model_copy(update={"sensitivity": low})
    return text, first, complete


class Deciding(Later):
    """A full-text source during whose reading a reviewer may close the task."""

    def __init__(self, store, decision):
        super().__init__()
        self.store, self.decision = store, decision
        self.claim = None  # only this claim's task, if set

    def sections(self, paper):
        found = super().sections(paper)
        if len(self.calls) > 1 and self.decision is not None:  # a retry
            path = rows(self.store, "PRAGMA database_list")[0][2]
            with Store(path) as other:
                for task in other.tasks("open"):
                    if task["kind"] == "cannot_compare" and self.claim in (
                        None, task["claim_id"]
                    ):
                        decide_task(other, task["id"], self.decision)
        return found


def acknowledged(store, decision, when, second=None):
    """A first run without the unit; the task is closed `before` the retry or
    `during` its reading.
    """
    text, first, complete = readings(second)
    model = TwoReadings(text, first, [complete])
    source = Deciding(store, decision if when == "during" else None)
    world = World(store, model=model, fulltext=source)
    world.go(papers=[pubmed_paper(PMID, text)])
    assert open_kinds(store) == ["cannot_compare"]
    if when == "before":
        [task] = store.tasks("open")
        decide_task(store, task["id"], decision)
    world.full = source
    return world


def state_of(decision):
    return "accepted" if decision == ACCEPT else "dismissed"


EYE = [*SECTIONS, Section("s2", "Results", "Sensitivity was also analysed per eye.")]
MOMENTS = pytest.mark.parametrize("moment", ["before", "during"])
BOTH = pytest.mark.parametrize("decision", [ACCEPT, DISMISS])


@BOTH
@MOMENTS
def test_a_retry_files_what_it_finds_after_an_acknowledgement(
    store, decision, moment
):
    world = acknowledged(store, decision, moment, "contesting")
    world.full.sections_now = SECTIONS

    summary = world.go(after=24 * HOUR)

    assert task_states(store) == [
        ("cannot_compare", state_of(decision)), ("contests", "open")
    ]
    assert evidence(store) == [("cannot_compare", 1, 0), ("contests", 1, 1)]
    assert status(store) == "contested"
    assert [n.outcomes for n in summary.papers] == [{CLAIM.id: "contests"}]
    assert [t.kind for t in summary.tasks] == ["contests"]
    assert world.table("state, retries") == [("resolved", 1)]


@BOTH
@MOMENTS
def test_a_retry_files_support_after_an_acknowledgement(store, decision, moment):
    world = acknowledged(store, decision, moment)
    world.full.sections_now = SECTIONS
    world.go(after=24 * HOUR)
    assert task_states(store) == [("cannot_compare", state_of(decision))]
    assert evidence(store)[-1] == ("supporting", 1, 1)
    assert status(store) == "supported"


@BOTH
@MOMENTS
def test_a_reading_that_cannot_compare_opens_nothing_after_an_acknowledgement(
    store, decision, moment
):
    world = acknowledged(store, decision, moment)
    world.full.sections_now = EYE
    history = store.history(CLAIM.id)

    summary = world.go(after=24 * HOUR)

    assert summary.state == RunState.COMPLETED and len(world.full.calls) == 2
    assert task_states(store) == [("cannot_compare", state_of(decision))]
    assert evidence(store) == [("cannot_compare", 1, 1)]
    assert store.history(CLAIM.id) == history and summary.tasks == []
    assert world.table("state") == [("resolved",)]
    assert "task_updated" not in reschedules(store, summary)


def reschedules(store, summary):
    return [
        e.arguments["reason"]
        for e in store.events(summary.run_id)
        if e.action == "reschedule_investigation"
    ]


@BOTH
@MOMENTS
def test_an_acknowledgement_does_not_cancel_the_retries(store, decision, moment):
    world = acknowledged(store, decision, moment, "contesting")
    summary = world.go(after=24 * HOUR)  # the full text is still unavailable
    closed = [("cannot_compare", state_of(decision))]
    assert task_states(store) == closed and summary.tasks == []
    assert world.table("state, retries") == [("open", 1)]
    assert [n.claim_id for n in summary.unresolved_investigations] == [CLAIM.id]
    world.full.decision = None
    world.full.sections_now = SECTIONS
    world.go(after=48 * HOUR)
    assert task_states(store) == [*closed, ("contests", "open")]
    assert status(store) == "contested"


def test_a_claim_not_compared_stays_closed_beside_one_that_is(store):
    text, first, complete = readings()
    eye = CLAIM.model_copy(update={"id": "SYNTH-3", "setting": Setting.EYE_CLINIC})
    store.add_claim(eye)
    model = TwoReadings(text, first, [complete])
    source = Deciding(store, ACCEPT)
    world = World(store, model=model, fulltext=source)
    world.go(papers=[pubmed_paper(PMID, text)])
    source.sections_now = SECTIONS

    world.go(after=24 * HOUR)

    assert rows(store, "SELECT claim_id, state FROM tasks ORDER BY claim_id") == [
        (CLAIM.id, "accepted"), ("SYNTH-3", "accepted")
    ]
    assert status(store) == "supported"


# --- verified text replacing a file that a reviewer judged ---


def judged_file_then_pubmed(store, drop, answer, decisions, verified_answer=None):
    """An unverified synthetic file, decided on, then the verified PubMed record."""
    text, result = answer
    head = f"PMID: {PMID}\n"
    file_text = put(drop, "a.txt", head + text)
    model = FakeModel()
    model.add(file_text, result)
    run(store, Sources(drop_folder=drop, drop_synthetic=True), model)
    for decision in decisions:
        [task] = store.tasks("open")
        decide_task(store, task["id"], decision)
    stored = store.papers()[0]
    assert stored.pmid == PMID and not stored.verified
    new_text, new_result = verified_answer or answer
    new_text = "SYNTHETIC TEST FIXTURE verified record\n" + new_text
    model.add(new_text, new_result)
    pubmed = FakePubMed([pubmed_paper(PMID, new_text)])
    return run(store, Sources(pubmed=pubmed), model)


def possible(tag="possible"):
    return abstract(tag, 80.0, (70.0, 90.0), 91.0, (89.0, 93.0))


def test_replacement_keeps_a_dismissal_of_the_same_finding(store, drop):
    summary = judged_file_then_pubmed(store, drop, contesting(), [DISMISS])
    assert store.papers()[0].verified
    assert status(store) == "insufficient"
    assert task_states(store) == [("contests", "dismissed")]
    assert evidence(store) == [("contests", 1, 0), ("contests", 1, 0)]
    assert summary.followups == []
    assert "reviewer" in summary.papers[0].reason


def test_replacement_keeps_an_acceptance_of_the_same_finding(store, drop):
    judged_file_then_pubmed(store, drop, possible(), [ACCEPT])
    assert status(store) == "contested"
    assert task_states(store) == [("possible_challenge", "accepted")]
    assert evidence(store)[-1] == ("contests", 1, 1)


def test_replacement_keeps_a_dismissal_that_followed_an_accepted_source(store, drop):
    text, result = contesting()
    file_text = put(drop, "a.txt", f"PMID: {PMID}\n{text}")
    model = FakeModel()
    model.add(file_text, result)
    run(store, Sources(drop_folder=drop), model)
    for decision, kind in ((ACCEPT, "unverified_source"), (DISMISS, "contests")):
        [task] = store.tasks("open")
        assert task["kind"] == kind
        decide_task(store, task["id"], decision)
    new_text = "SYNTHETIC TEST FIXTURE verified record\n" + text
    model.add(new_text, result)
    pubmed = FakePubMed([pubmed_paper(PMID, new_text)])
    run(store, Sources(pubmed=pubmed), model)
    assert store.papers()[0].verified
    assert status(store) == "insufficient" and open_kinds(store) == []


def test_replacement_with_another_finding_is_judged_afresh(store, drop):
    other = abstract("other", 60.0, (55.0, 65.0), 90.0, (88.0, 92.0))
    judged_file_then_pubmed(store, drop, contesting(), [DISMISS], other)
    assert status(store) == "contested"
    assert task_states(store) == [("contests", "dismissed"), ("contests", "open")]


# --- the API ---


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "ALLOWED_HOSTS", api.ALLOWED_HOSTS | {"testserver"})
    path = make_project(tmp_path / "project")
    config = load_config(path, "sandbox")
    client = TestClient(api.create_app(config, path))
    with Store(config.database) as store:
        store.add_claim(CLAIM)
        yield client, store


def post(client, task_id, body, headers=HEADERS):
    return client.post(f"/api/tasks/{task_id}/decision", json=body, headers=headers)


def test_the_api_records_a_decision(served):
    client, store = served
    task_id = a_task(store, TaskKind.AMBIGUOUS, Outcome.AMBIGUOUS)
    response = post(client, task_id, {"decision": "accept", "choice": "contests"})
    assert response.status_code == 200
    assert response.json() == {
        "task_id": task_id, "state": "accepted", "claim_status": "contested"
    }
    assert status(store) == "contested"
    assert client.get("/api/tasks?state=open").json() == []
    [event] = store.events(CONTROL_RUN)
    assert (event.actor, event.action) == ("human", "decide_task")


def test_a_dismissed_task_still_shows_its_result(served):
    client, store = served
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)
    response = post(client, task_id, {"decision": "dismiss", "choice": None})
    assert response.json()["state"] == "dismissed"
    [task] = client.get("/api/tasks?state=dismissed").json()
    assert task["result"]["outcome"] == "contests"


def test_the_api_refuses(served):
    client, store = served
    task_id = a_task(store, TaskKind.AMBIGUOUS, Outcome.AMBIGUOUS)
    accept = {"decision": "accept"}
    assert post(client, task_id, accept, headers={}).status_code == 403
    assert post(client, task_id, accept).status_code == 422  # no choice
    assert post(client, 99, accept).status_code == 404
    for body in (
        {},
        {"decision": "delete"},
        {"decision": "accept", "choice": "incomplete"},
        {"decision": "accept", "choice": "supporting", "extra": 1},
    ):
        assert post(client, task_id, body).status_code == 422
    assert post(client, 0, accept).status_code == 422
    assert post(client, 2**64, accept).status_code == 422
    assert open_kinds(store) == ["ambiguous"]
    assert post(client, task_id, {"decision": "dismiss"}).status_code == 200
    again = post(client, task_id, {"decision": "dismiss"})
    assert again.status_code == 409 and "already dismissed" in again.json()["detail"]


def test_the_api_says_busy_when_nothing_was_written(served, monkeypatch):
    import sqlite3

    client, store = served
    task_id = a_task(store, TaskKind.CONTESTS, Outcome.CONTESTS)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(api, "decide_task", locked)
    assert post(client, task_id, {"decision": "accept"}).status_code == 503
    assert review.decide_task is decide_task
