"""The one bounded follow-up search round for challenged claims (spec 7a).

Every claim, system, paper and PMID here is invented and labelled synthetic.
No test uses the network.
"""

import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from evidencepulse.domain import (
    Budgets,
    CandidateState,
    Condition,
    ModelError,
    ModelOutputError,
    Notice,
    PubMedError,
    Refused,
    RunState,
    SearchPage,
    Setting,
)
from evidencepulse.followup import (
    FOLLOWUP_LOOKBACK,
    MAX_FOLLOWUP_PAPERS,
    RETRY_AFTER,
    LocalSearch,
    Query,
    build_queries,
)
from evidencepulse.gateway import Gateway
from evidencepulse.model import HaikuModel, RecordedModel, query_document
from evidencepulse.pipeline import Sources, run_pipeline
from evidencepulse.pubmed import PubMed, Response
from evidencepulse.report import render_brief
from evidencepulse.runner import ConfigError, load_config
from evidencepulse.store import Store

from helpers import (
    ALIAS,
    CLAIM,
    NO_COST,
    START,
    SYSTEM,
    FakeModel,
    FakePubMed,
    abstract,
    contesting,
    count,
    mismatched,
    pubmed_paper,
    put,
    rows,
    run,
    status,
    supporting,
)

ROOT = Path(__file__).resolve().parent.parent
TRIGGER = "910000001"
SECOND = "910000002"
EXCLUDED = (
    ' NOT (review[pt] OR "systematic review"[pt] OR "meta-analysis"[pt]'
    " OR letter[pt] OR comment[pt] OR editorial[pt])"
)
# A second system, so that two claims can be challenged in one run.
OTHER = CLAIM.model_copy(
    update={"id": "SYNTH-2", "system": "Inventa-DR", "aliases": []}
)


def possible(tag="possible"):
    """Below the minimum, with an interval that reaches it."""
    return abstract(tag, 80.0, (70.0, 90.0), 91.0, (89.0, 93.0))


class FakeSearch:
    """Stands in for the follow-up search source."""

    def __init__(self, papers=(), fail=(), during_search=None):
        self.papers = list(papers)
        self.fail = set(fail)  # numbers of the searches that fail, from 1
        self.during_search = during_search
        self.max_seconds = 150.0
        self.searches: list[tuple[list[str], list[str], object, object]] = []
        self.fetches: list[list[str]] = []

    def search(self, aliases, since, until, groups):
        self.searches.append((list(aliases), list(groups), since, until))
        if self.during_search:
            self.during_search()
        if len(self.searches) in self.fail:
            raise PubMedError("synthetic search failure")
        ids = [
            p.pmid
            for p in self.papers
            if any(a.casefold() in p.text.casefold() for a in aliases)
        ]
        return SearchPage(pmids=ids, total=len(ids), truncated=False)

    def fetch(self, pmids):
        self.fetches.append(list(pmids))
        return [p for p in self.papers if p.pmid in pmids]


def paper(model, pmid, made, system=SYSTEM, **fields):
    """A synthetic PubMed record, with the fake model told what it holds."""
    text, result = made
    text = text.replace(SYSTEM, system)
    result = result.model_copy(update={"system": system})
    model.add(text, result)
    return pubmed_paper(pmid, text, **fields)


def hits(model, first, number, system=SYSTEM, made=supporting):
    return [
        paper(model, str(first + n), made(f"hit-{system}-{n}"), system=system)
        for n in range(number)
    ]


def go(store, model, found, first=contesting, **kwargs):
    """A run whose one discovered paper is `first`, with these follow-up hits."""
    trigger = paper(model, TRIGGER, first())
    source = found if isinstance(found, FakeSearch) else FakeSearch(found)
    sources = Sources(
        pubmed=FakePubMed([trigger]), followup=source, now=lambda: START
    )
    return run(store, sources, model, **kwargs), source


def investigations(store):
    return rows(
        store,
        "SELECT claim_id, run_id, tried, state, retries, next_retry IS NOT NULL"
        " FROM investigations ORDER BY id",
    )


def pending(run_id, claim_id=CLAIM.id):
    """Not searched yet, with no retry used and one scheduled."""
    return (claim_id, run_id, "[]", "pending", 0, 1)


def unresolved(summary):
    return render_brief(summary).split("## Unresolved")[1]


def sources_of(store):
    return dict(
        rows(store, "SELECT ref, state FROM candidates WHERE source = 'followup'")
    )


def started(store, run_id, action):
    return [
        e for e in store.events(run_id) if e.action == action and e.decision == "started"
    ]


# --- the queries ---


def test_queries_are_built_from_the_claim_alone():
    queries = build_queries(CLAIM)
    assert [q.id for q in queries] == ["all", "condition", "setting", "validation"]
    assert all(q.aliases == [SYSTEM, ALIAS] and q.label for q in queries)
    by_id = {q.id: q.groups for q in queries}
    assert by_id["all"] == []
    assert by_id["validation"] == ['"validation" OR "diagnostic accuracy"']
    assert "referable diabetic retinopathy" in by_id["condition"][0]
    assert "primary care" in by_id["setting"][0]
    assert FOLLOWUP_LOOKBACK == timedelta(days=1825)


def test_every_stated_condition_and_setting_has_a_constant_group():
    for condition in Condition:
        ids = [
            q.id
            for q in build_queries(CLAIM.model_copy(update={"condition": condition}))
        ]
        assert ("condition" in ids) == (condition != Condition.NOT_STATED)
    for setting in Setting:
        ids = [
            q.id for q in build_queries(CLAIM.model_copy(update={"setting": setting}))
        ]
        named = setting not in (Setting.NOT_STATED, Setting.OTHER)
        assert ("setting" in ids) == named


def test_queries_use_only_claim_fields(store, tmp_path):
    model = FakeModel()
    text, result = contesting("needle", head="NEEDLE system search for NEEDLE.\n")
    model.add(text, result)
    trigger = pubmed_paper(TRIGGER, text, title="NEEDLE title")
    found = [
        paper(model, "920000001", supporting("n2", head="NEEDLE\n"), title="NEEDLE")
    ]
    source = FakeSearch(found)
    sources = Sources(pubmed=FakePubMed([trigger]), followup=source, now=lambda: START)
    summary = run(store, sources, model, out=tmp_path)

    assert len(source.searches) == 4
    expected = build_queries(CLAIM)
    assert [(s[0], s[1]) for s in source.searches] == [
        (q.aliases, q.groups) for q in expected
    ]
    assert "NEEDLE" not in json.dumps([s[:2] for s in source.searches])
    [(claim, offered)] = model.choices
    assert "NEEDLE" not in query_document(claim, offered)
    events = store.events(summary.run_id)
    assert "NEEDLE" not in json.dumps([e.model_dump(mode="json") for e in events])


def test_pubmed_ands_each_group_through_the_character_filter():
    sent = []

    def transport(url, data, timeout):
        sent.append(parse_qs(data.decode("ascii"))["term"][0])
        return Response(
            200,
            b"<eSearchResult><Count>0</Count><IdList></IdList></eSearchResult>",
        )

    pubmed = PubMed(transport, sleep=lambda seconds: None)
    pubmed.search([SYSTEM, ALIAS], START - timedelta(days=1), START)
    pubmed.search(
        [SYSTEM],
        START - timedelta(days=1),
        START,
        ['"validation" OR "diagnostic accuracy"', 'primary care"[au] OR x*'],
    )
    assert sent[0] == (
        f'("{SYSTEM}"[Title/Abstract] OR "{ALIAS}"[Title/Abstract]){EXCLUDED}'
    )
    # The outer parentheses make NOT apply to everything that was ANDed.
    assert sent[1] == (
        f'(("{SYSTEM}"[Title/Abstract]) AND '
        '("validation"[Title/Abstract] OR "diagnostic accuracy"[Title/Abstract]) AND '
        f'("primary care au"[Title/Abstract] OR "x"[Title/Abstract])){EXCLUDED}'
    )
    with pytest.raises(ValueError):
        pubmed.search([SYSTEM], START, START, ['"*"'])


# --- the model's choice ---


def _answer(ids):
    return {
        "id": "msg_synthetic",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": json.dumps({"query_ids": ids})}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


class Client:
    def __init__(self, answer):
        from anthropic.types import Message

        self.messages = self
        self.requests = []
        self._answer = Message.model_validate(answer)

    def create(self, **request):
        self.requests.append(request)
        return self._answer


def test_choose_queries_ignores_unknown_ids_and_hides_the_claims_aim(tmp_path):
    client = Client(_answer(["validation", "delete_everything", "all", "validation"]))
    model = HaikuModel("synthetic-key", tmp_path, client=client)
    queries = build_queries(CLAIM)
    chosen, usage = model.choose_queries(CLAIM, queries)
    assert chosen == ["validation", "all"] and usage.cost_usd > 0
    [request] = client.requests
    message = request["messages"][0]["content"]
    assert SYSTEM in message and "validation" in message
    assert CLAIM.wording not in message and "0.85" not in message
    assert "tools" not in request
    # The recording replays by the claim's searches alone.
    again, _ = RecordedModel(tmp_path).choose_queries(CLAIM, queries)
    assert again == chosen


# --- triggers ---


@pytest.mark.parametrize("first", [contesting, possible])
def test_a_challenging_paper_starts_one_follow_up(store, first):
    model = FakeModel()
    found = hits(model, 920000001, 2)
    summary, source = go(store, model, found, first=first)
    assert summary.state == RunState.COMPLETED
    assert len(started(store, summary.run_id, "model_choose_queries")) == 1
    assert [s[2:] for s in source.searches] == [
        (START - FOLLOWUP_LOOKBACK, START)
    ] * 4
    assert source.fetches == [["920000001", "920000002"]]
    assert sources_of(store) == {"920000001": "done", "920000002": "done"}
    assert count(store, "papers") == 3
    [note] = summary.followups
    assert note.claim_id == CLAIM.id and note.completed
    assert note.chosen == ["all", "condition", "setting", "validation"]
    assert note.candidates == ["pmid:920000001", "pmid:920000002"]
    assert note.paper.pmid == TRIGGER
    [row] = rows(
        store,
        "SELECT claim_id, paper_id, run_id, tried, state, retries, next_retry"
        " FROM investigations",
    )
    assert row == (
        CLAIM.id,
        note.paper.paper_id,
        summary.run_id,
        '["all", "condition", "setting", "validation"]',
        "open",
        0,
        (START + RETRY_AFTER).isoformat(),
    )


def test_two_challenging_papers_start_one_follow_up_for_the_claim(store, drop):
    model = FakeModel()
    model.add(put(drop, "also.txt", contesting("also")[0]), contesting("also")[1])
    trigger = paper(model, TRIGGER, contesting())
    source = FakeSearch()
    sources = Sources(
        pubmed=FakePubMed([trigger]),
        drop_folder=drop,
        drop_synthetic=True,
        followup=source,
    )
    summary = run(store, sources, model)
    assert len(summary.followups) == 1 and len(source.searches) == 4
    assert count(store, "investigations") == 1


@pytest.mark.parametrize("first", [supporting, mismatched])
def test_other_outcomes_start_no_follow_up(store, first):
    model = FakeModel()
    summary, source = go(store, model, hits(model, 920000001, 1), first=first)
    assert source.searches == [] and summary.followups == []
    assert model.choices == [] and count(store, "investigations") == 0


def test_an_uncounted_source_starts_no_follow_up(store, drop):
    """Live mode: an unverified drop file only proposes a challenge."""
    model = FakeModel()
    model.add(put(drop, "contest.txt", contesting()[0]), contesting()[1])
    source = FakeSearch()
    summary = run(
        store, Sources(drop_folder=drop, followup=source), model, mode="live"
    )
    assert summary.papers[0].outcomes == {CLAIM.id: "contests"}
    assert source.searches == [] and summary.followups == []


# --- limits ---


def test_at_most_five_new_papers_per_run(store, tmp_path):
    store.add_claim(OTHER)
    model = FakeModel()
    triggers = [
        paper(model, TRIGGER, contesting("one")),
        paper(model, "910000002", contesting("two"), system=OTHER.system),
    ]
    found = [
        *hits(model, 920000001, 9),
        *hits(model, 930000001, 9, system=OTHER.system),
    ]
    source = FakeSearch(found)
    sources = Sources(pubmed=FakePubMed(triggers), followup=source)
    summary = run(store, sources, model, out=tmp_path)

    assert summary.state == RunState.COMPLETED and MAX_FOLLOWUP_PAPERS == 5
    taken = sources_of(store)
    assert len(taken) == 5 and set(taken.values()) == {"done"}
    assert count(store, "papers") == 7
    # The two claims take turns, so neither is crowded out.
    assert [len(n.candidates) for n in summary.followups] == [3, 2]
    assert sum(map(len, source.fetches)) == 5


def test_one_round_only_and_follow_up_papers_start_none(store):
    store.add_claim(OTHER)
    model = FakeModel()
    # The follow-up finds a contesting paper, also for a claim not yet challenged.
    found = [
        paper(model, "920000001", contesting("again")),
        paper(model, "920000002", contesting("other"), system=OTHER.system),
    ]
    both = found[1].text + f"\nAlso mentions {SYSTEM}."
    model.answers[both] = model.answers.pop(found[1].text)
    found[1] = pubmed_paper("920000002", both)
    summary, source = go(store, model, found)
    assert [n.claim_id for n in summary.followups] == [CLAIM.id]
    assert len(source.searches) == 4 and len(model.choices) == 1
    assert count(store, "papers") == 3
    assert {c.id: c.status for c in store.claims()}[OTHER.id] == "contested"
    assert count(store, "investigations") == 1


def test_a_follow_up_candidate_of_a_later_run_starts_none(store):
    model = FakeModel()
    found = [paper(model, "920000001", contesting("late"))]
    source = FakeSearch(found)
    store.queue_candidates(
        [_candidate("920000001")]
    )
    sources = Sources(followup=source)
    summary = run(store, sources, model)
    assert source.fetches == [["920000001"]]
    assert summary.papers[0].outcomes == {CLAIM.id: "contests"}
    assert source.searches == [] and summary.followups == []


def _candidate(pmid):
    from evidencepulse.domain import Candidate

    return Candidate(key=f"pmid:{pmid}", source="followup", ref=pmid)


def test_leftover_follow_up_papers_count_against_the_five(store):
    model = FakeModel()
    left = hits(model, 940000001, 4)
    store.queue_candidates([_candidate(p.pmid) for p in left])
    new = hits(model, 920000001, 4)
    source = FakeSearch([*left, *new])
    trigger = paper(model, TRIGGER, contesting())
    sources = Sources(pubmed=FakePubMed([trigger]), followup=source)
    summary = run(store, sources, model)
    assert [n.candidates for n in summary.followups] == [["pmid:920000001"]]
    assert len(sources_of(store)) == 5


def test_leftovers_that_fill_the_room_leave_the_follow_up_pending(store):
    model = FakeModel()
    left = hits(model, 940000001, 5)
    store.queue_candidates([_candidate(p.pmid) for p in left])
    source = FakeSearch(left)
    trigger = paper(model, TRIGGER, contesting())
    sources = Sources(pubmed=FakePubMed([trigger]), followup=source)
    summary = run(store, sources, model)
    assert source.searches == [] and summary.followups[0].skipped
    assert investigations(store) == [pending(summary.run_id)]


def test_a_run_claims_at_most_five_follow_up_candidates(store):
    """Leftovers of several earlier runs do not add up past the limit."""
    model = FakeModel()
    left = hits(model, 940000001, 8)
    store.queue_candidates([_candidate(p.pmid) for p in left])
    later = paper(model, "910000009", supporting("later"))
    source = FakeSearch(left)
    sources = Sources(pubmed=FakePubMed([later]), followup=source)
    summary = run(store, sources, model)

    assert source.fetches == [[p.pmid for p in left[:5]]]
    states = sources_of(store)
    assert [states[p.pmid] for p in left] == ["done"] * 5 + ["queued"] * 3
    # Candidates queued behind the held-back ones are still worked.
    assert count(store, "papers") == 6
    assert [n.ref for n in summary.still_queued] == [p.pmid for p in left[5:]]
    run(store, sources, model)
    assert set(sources_of(store).values()) == {"done"}


def test_a_stop_after_the_challenge_is_filed_keeps_the_record(store):
    """The row is written with the paper, long before the round."""
    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    other = paper(model, "910000002", supporting())
    screens = []

    def stop_at_second():
        screens.append(1)
        if len(screens) == 2:
            store.halt()

    model.on_screen = stop_at_second
    source = FakeSearch()
    sources = Sources(pubmed=FakePubMed([trigger, other]), followup=source)
    summary = run(store, sources, model)
    assert summary.state == RunState.STOPPED and source.searches == []
    assert investigations(store) == [pending(summary.run_id)]


def test_the_record_is_written_with_the_paper_or_not_at_all(store, monkeypatch):
    def broken(*args):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(store, "finish_candidate", _fail_when_done(store, broken))
    model = FakeModel()
    summary, source = go(store, model, [])
    assert [n.key for n in summary.failed] == [f"pmid:{TRIGGER}"]
    assert count(store, "papers") == 0 and investigations(store) == []
    assert source.searches == [] and summary.followups == []


def _fail_when_done(store, broken):
    real = store.finish_candidate

    def finish(key, state, error=None):
        if state == CandidateState.DONE:
            broken()
        return real(key, state, error)

    return finish


def test_a_budget_stop_during_the_round_keeps_unrun_claims_pending(store):
    store.add_claim(OTHER)
    model = FakeModel()
    triggers = [
        paper(model, TRIGGER, contesting("one")),
        paper(model, "910000002", contesting("two"), system=OTHER.system),
    ]
    sources = Sources(pubmed=FakePubMed(triggers), followup=FakeSearch())
    # Two papers use four calls; the first claim's choice is the fifth.
    summary = run(store, sources, model, budgets=Budgets(max_model_calls=5))
    assert summary.state == RunState.BUDGET_EXHAUSTED
    assert [(row[0], row[3]) for row in investigations(store)] == [
        (CLAIM.id, "open"),
        (OTHER.id, "pending"),
    ]
    text = unresolved(summary)
    assert f"claim `{OTHER.id}` has not run" in text
    assert f"claim `{CLAIM.id}` has not run" not in text


def test_a_later_brief_still_lists_a_pending_follow_up(store):
    model = FakeModel()
    first, _ = go(store, model, [], budgets=Budgets(max_new_papers=1))
    # Before the retry is due.
    sources = Sources(followup=FakeSearch(), now=lambda: START)
    second = run(store, sources, model)
    assert second.followups == []
    [note] = second.unresolved_investigations
    assert (note.claim_id, note.run_id) == (CLAIM.id, first.run_id)
    assert "has not run" in unresolved(second)


def test_support_never_erases_a_contest(store):
    model = FakeModel()
    summary, _ = go(store, model, hits(model, 920000001, 5))
    assert status(store) == "contested"
    [change] = summary.claim_changes
    assert (change.supporting_after, change.contesting_after) == (5, 1)
    assert summary.unresolved_claims == {CLAIM.id: "contested"}


def test_watermark_unchanged(store):
    model = FakeModel()
    summary, _ = go(store, model, hits(model, 920000001, 2))
    assert store.get_watermark(SYSTEM) == START
    assert len(started(store, summary.run_id, "search_pubmed")) == 5
    marks = [
        e
        for e in store.events(summary.run_id)
        if e.action == "set_watermark" and e.decision == "completed"
    ]
    assert len(marks) == 1  # discovery's own


def test_known_papers_are_not_counted_as_new(store):
    model = FakeModel()
    found = hits(model, 920000001, 8)
    # Already filed (a stored verified paper) and already in the queue's history.
    store.add_paper(found[0])
    store.queue_candidates([_candidate(found[1].pmid)])
    with store.transaction():
        store.finish_candidate(f"pmid:{found[1].pmid}", CandidateState.DONE)
    # The trigger paper is found again too.
    trigger = paper(model, TRIGGER, contesting())
    source = FakeSearch([trigger, *found])
    sources = Sources(pubmed=FakePubMed([trigger]), followup=source)
    summary = run(store, sources, model)
    [note] = summary.followups
    assert note.candidates == [f"pmid:{p.pmid}" for p in found[2:7]]
    assert [s.new for s in note.searches] == [6, 6, 6, 6]
    assert [s.found for s in note.searches] == [9, 9, 9, 9]


def test_a_full_paper_budget_skips_the_follow_up_cleanly(store, tmp_path):
    model = FakeModel()
    summary, source = go(
        store,
        model,
        hits(model, 920000001, 2),
        budgets=Budgets(max_new_papers=1),
        out=tmp_path,
    )
    assert summary.state == RunState.COMPLETED and not summary.partial
    assert source.searches == [] and model.choices == []
    [note] = summary.followups
    assert "paper budget" in note.skipped and not note.completed
    assert "paper budget" in render_brief(summary)
    assert investigations(store) == [pending(summary.run_id)]
    assert "has not run" in unresolved(summary) and CLAIM.id in unresolved(summary)


def test_the_paper_budget_limits_the_new_papers(store):
    model = FakeModel()
    summary, _ = go(
        store, model, hits(model, 920000001, 4), budgets=Budgets(max_new_papers=3)
    )
    assert summary.state == RunState.COMPLETED
    assert sorted(sources_of(store)) == ["920000001", "920000002"]


def test_a_budget_stop_before_the_follow_up_says_it_did_not_run(store, tmp_path):
    model = FakeModel()
    summary, source = go(
        store,
        model,
        hits(model, 920000001, 2),
        budgets=Budgets(max_model_calls=2),
        out=tmp_path,
    )
    assert summary.state == RunState.BUDGET_EXHAUSTED and source.searches == []
    [note] = summary.followups
    assert not note.completed and "ended before" in note.skipped
    assert investigations(store) == [pending(summary.run_id)]
    assert "has not run" in unresolved(summary)
    brief = Path(summary.brief_path).read_text("utf-8")
    section = brief.split("## Follow-up investigation")[1].split("\n## ")[0]
    assert CLAIM.id in section and "ended before" in section
    assert "Follow-up investigation (follow-ups not finished)" in brief


# --- failures and stops ---


def test_stop_between_search_and_processing(store):
    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    found = hits(model, 920000001, 3)
    source = FakeSearch(found, during_search=lambda: store.halt())
    sources = Sources(pubmed=FakePubMed([trigger]), followup=source)
    summary = run(store, sources, model)
    assert summary.state == RunState.STOPPED
    assert count(store, "papers") == 1 and sources_of(store) == {}
    assert investigations(store) == [pending(summary.run_id)]
    assert len(source.searches) == 1 and source.fetches == []


def test_stop_after_queueing_files_nothing_and_releases_the_candidates(store):
    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    found = hits(model, 920000001, 2)

    class StopAtFetch(FakeSearch):
        def fetch(self, pmids):
            store.halt()
            return super().fetch(pmids)

    sources = Sources(pubmed=FakePubMed([trigger]), followup=StopAtFetch(found))
    summary = run(store, sources, model)
    assert summary.state == RunState.STOPPED and count(store, "papers") == 1
    assert [row[3] for row in investigations(store)] == ["open"]
    assert set(sources_of(store).values()) == {"processing"}
    store.resume()
    store.start_run()
    assert set(sources_of(store).values()) == {"queued"}


@pytest.mark.parametrize(
    "choice",
    [
        [],
        ["junk", "drop table"],
        ModelError("synthetic failure"),
        ModelOutputError("synthetic bad output", usage=NO_COST),
    ],
)
def test_invalid_choice_runs_all_names_query(store, tmp_path, choice):
    model = FakeModel(choose=choice)
    summary, source = go(store, model, hits(model, 920000001, 1), out=tmp_path)
    assert summary.state == RunState.COMPLETED
    assert [(s[0], s[1]) for s in source.searches] == [([SYSTEM, ALIAS], [])]
    [note] = summary.followups
    assert note.chosen == ["all"] and note.fallback and note.completed
    assert "no usable choice" in Path(summary.brief_path).read_text("utf-8")
    assert "drop table" not in json.dumps(
        [e.model_dump(mode="json") for e in store.events(summary.run_id)]
    )


def test_a_chosen_query_is_the_only_one_run(store):
    model = FakeModel(choose=["validation", "nonsense"])
    summary, source = go(store, model, [])
    assert [s[1] for s in source.searches] == [
        ['"validation" OR "diagnostic accuracy"']
    ]
    assert summary.followups[0].chosen == ["validation"]
    assert not summary.followups[0].fallback


def test_a_failed_search_is_reported_and_the_others_still_run(store, tmp_path):
    model = FakeModel()
    source = FakeSearch(hits(model, 920000001, 1), fail={2})
    summary, _ = go(store, model, source, out=tmp_path)
    assert summary.state == RunState.COMPLETED and count(store, "papers") == 2
    [note] = summary.followups
    assert note.searches[1].error and not note.searches[1].completed
    assert note.chosen == ["all", "condition", "setting", "validation"]
    [row] = investigations(store)
    assert row[2:4] == ('["all", "setting", "validation"]', "open")
    brief = Path(summary.brief_path).read_text("utf-8")
    assert "synthetic search failure" in brief


def test_a_failed_fetch_fails_the_follow_up_papers_only(store):
    model = FakeModel()

    class NoFetch(FakeSearch):
        def fetch(self, pmids):
            raise PubMedError("synthetic fetch failure")

    summary, _ = go(store, model, NoFetch(hits(model, 920000001, 2)))
    assert summary.state == RunState.COMPLETED
    assert [n.key for n in summary.failed] == ["pmid:920000001", "pmid:920000002"]
    assert status(store) == "contested"


def test_without_a_source_nothing_is_searched_and_the_brief_says_so(store):
    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    summary = run(store, Sources(pubmed=FakePubMed([trigger])), model)
    assert summary.followups == [] and model.choices == []
    assert "No follow-up search is set up" in render_brief(summary)
    assert investigations(store) == [pending(summary.run_id)]
    assert "has not run" in unresolved(summary)


def test_follow_up_papers_are_in_the_end_retraction_check(store):
    class Retracts:
        def check(self, papers):
            return [
                Notice(
                    kind="retraction",
                    source="pubmed",
                    paper_id=p.id,
                    reference="pmid:900000099",
                )
                for p in papers
                if p.pmid == "920000001"
            ], []

    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    sources = Sources(
        pubmed=FakePubMed([trigger]),
        followup=FakeSearch(hits(model, 920000001, 1)),
        notices=Retracts(),
    )
    summary = run(store, sources, model)
    assert summary.checked == 2 and summary.not_checked == []
    assert [n.applied for n in summary.notices] == [True]
    assert summary.claim_changes[0].supporting_after == 0


class Notices:
    """Reports a retraction of these PMIDs, and notes what each check asked."""

    def __init__(self, retracted=(), silent_first=False):
        self.retracted = set(retracted)
        self.silent_first = silent_first  # no usable answer at the first check
        self.asked: list[list[str]] = []

    def check(self, papers):
        self.asked.append(sorted(p.pmid for p in papers))
        if self.silent_first and len(self.asked) == 1:
            return [], [p.id for p in papers]
        return [
            Notice(
                kind="retraction",
                source="pubmed",
                paper_id=p.id,
                reference="pmid:900000099",
            )
            for p in papers
            if p.pmid in self.retracted
        ], []


def challenged_run(store, notices, triggers, **kwargs):
    """A run that discovers these challenging papers, with a notice source."""
    model = FakeModel()
    papers = [paper(model, pmid, contesting(pmid)) for pmid in triggers]
    source = FakeSearch(hits(model, 920000001, 1))
    sources = Sources(
        pubmed=FakePubMed(papers),
        followup=source,
        notices=notices,
        now=lambda: START,
    )
    return run(store, sources, model, **kwargs), source, model


def test_an_already_retracted_new_paper_starts_no_follow_up(store, tmp_path):
    notices = Notices(retracted=[TRIGGER])
    summary, source, model = challenged_run(store, notices, [TRIGGER], out=tmp_path)
    assert summary.state == RunState.COMPLETED
    assert source.searches == [] and model.choices == []
    assert sources_of(store) == {}
    [note] = summary.followups
    assert note.skipped == "the paper that challenged the claim is retracted"
    assert notices.asked == [[TRIGGER]]  # not asked a second time as the run ends
    assert summary.checked == 1 and summary.not_checked == []
    assert [n.applied for n in summary.notices] == [True]
    assert status(store) == "insufficient"
    [row] = investigations(store)
    assert row[3] == "resolved"
    assert summary.unresolved_investigations == []
    brief = Path(summary.brief_path).read_text("utf-8")
    assert "the paper that challenged the claim is retracted" in brief


def test_another_challenger_starts_the_follow_up_if_the_first_is_retracted(store):
    notices = Notices(retracted=[TRIGGER])
    summary, source, _ = challenged_run(store, notices, [TRIGGER, SECOND])
    assert len(source.searches) == 4
    [note] = summary.followups
    assert note.completed and note.paper.pmid == SECOND
    assert sorted(sources_of(store)) == ["920000001"]
    assert notices.asked == [[TRIGGER, SECOND], ["920000001"]]
    assert [row[3] for row in investigations(store)] == ["resolved", "open"]


def test_a_check_that_got_no_answer_is_asked_again_as_the_run_ends(store):
    notices = Notices(silent_first=True)
    summary, source, _ = challenged_run(store, notices, [TRIGGER])
    assert len(source.searches) == 4
    assert notices.asked == [[TRIGGER], sorted([TRIGGER, "920000001"])]
    assert summary.checked == 2 and summary.not_checked == []


def test_a_run_without_a_follow_up_source_checks_only_as_it_ends(store):
    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    notices = Notices()
    run(store, Sources(pubmed=FakePubMed([trigger]), notices=notices), model)
    assert notices.asked == [[TRIGGER]]


def test_the_gateway_logs_query_ids_only(store):
    model = FakeModel()
    summary, _ = go(store, model, [])
    events = store.events(summary.run_id)
    [choose] = [e for e in events if e.action == "model_choose_queries"][:1]
    assert choose.arguments == {
        "claim_id": CLAIM.id,
        "query_ids": ["all", "condition", "setting", "validation"],
    }
    noted, recorded = [e for e in events if e.action == "record_investigation"]
    assert noted.arguments["tried"] == []
    assert recorded.arguments["tried"] == [
        "all",
        "condition",
        "setting",
        "validation",
    ]
    searches = [
        e for e in events if e.action == "search_pubmed" and e.decision == "started"
    ]
    assert "query_id" not in searches[0].arguments  # discovery's
    assert [e.arguments["query_id"] for e in searches[1:]] == recorded.arguments["tried"]
    assert summary.model_calls == 3  # screen, extract, choose
    run_id = store.start_run()
    gateway = Gateway(store, run_id)
    with pytest.raises(Refused):
        gateway.write(
            "record_investigation",
            {"claim_id": CLAIM.id, "paper_id": 1, "tried": ["a sentence of text"]},
            lambda: None,
        )


# --- the sandbox's local source ---


def test_local_search_reads_synthetic_files_and_ignores_dates(tmp_path):
    (tmp_path / "search.json").write_text(
        json.dumps(
            {
                "synthetic": True,
                "label": "SYNTHETIC TEST FIXTURE",
                "papers": [
                    {"pmid": "999000001", "title": "Invented validation",
                     "text": f"SYNTHETIC: {SYSTEM} validation."},
                    {"pmid": "999000002", "title": "Invented note",
                     "text": f"SYNTHETIC: {ALIAS} note."},
                    {"pmid": "999000003", "title": "Invented other",
                     "text": "SYNTHETIC: another system, validation."},
                ],
            }
        ),
        "utf-8",
    )
    source = LocalSearch(tmp_path)
    names = [SYSTEM, ALIAS]
    page = source.search(names, START, START, [])
    assert page.pmids == ["999000001", "999000002"] and not page.truncated
    grouped = source.search(names, START, START, ['"validation" OR "diagnostic accuracy"'])
    assert grouped.pmids == ["999000001"]
    [found] = source.fetch(["999000002", "999000009"])
    assert found.pmid == "999000002" and found.synthetic and not found.verified
    assert found.source == "sandbox:followup/999000002"


@pytest.mark.parametrize("body", [None, "not json", '{"synthetic": false, "label": "x", "papers": []}'])
def test_an_unusable_local_file_is_a_failed_search(store, tmp_path, body):
    if body is not None:
        (tmp_path / "search.json").write_text(body, "utf-8")
    model = FakeModel()
    trigger = paper(model, TRIGGER, contesting())
    sources = Sources(pubmed=FakePubMed([trigger]), followup=LocalSearch(tmp_path))
    summary = run(store, sources, model)
    assert summary.state == RunState.COMPLETED
    assert all(s.error for s in summary.followups[0].searches)
    assert investigations(store) == [pending(summary.run_id)]


def test_local_follow_up_events_and_brief_say_the_files_are_synthetic(store, tmp_path):
    (tmp_path / "search.json").write_text(
        json.dumps(
            {
                "synthetic": True,
                "label": "SYNTHETIC TEST FIXTURE",
                "papers": [
                    {"pmid": "999000001", "title": "Invented", "text": supporting("local")[0]}
                ],
            }
        ),
        "utf-8",
    )
    model = FakeModel()
    model.add(*supporting("local"))
    trigger = paper(model, TRIGGER, contesting())
    sources = Sources(pubmed=FakePubMed([trigger]), followup=LocalSearch(tmp_path))
    summary = run(store, sources, model, out=tmp_path / "out")
    events = store.events(summary.run_id)
    local = [
        e for e in events
        if e.action in ("search_pubmed", "fetch_records") and "local_files" in e.arguments
    ]
    assert len(local) >= 5 and all(e.arguments["local_files"] is True for e in local)
    brief = Path(summary.brief_path).read_text("utf-8")
    assert "synthetic local files; PubMed was not searched" in brief
    assert summary.followups[0].local


def test_only_sandbox_mode_takes_a_follow_up_folder(tmp_path):
    sandbox = load_config(ROOT / "config" / "watchlist.sandbox.toml", "sandbox")
    assert sandbox.followup == ROOT / "sandbox" / "followup"
    text = (ROOT / "config" / "watchlist.live.toml").read_text("utf-8")
    path = tmp_path / "config" / "watchlist.live.toml"
    path.parent.mkdir()
    path.write_text(text.replace("[paths]", '[paths]\nfollowup = "x"'), "utf-8")
    with pytest.raises(ConfigError, match="PubMed"):
        load_config(path, "live")
