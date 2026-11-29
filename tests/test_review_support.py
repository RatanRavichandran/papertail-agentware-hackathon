"""Reviewer support: shared study, differences, task order and the task API.

Every claim, paper, trial number and dataset here is invented.
"""

import pytest
from fastapi.testclient import TestClient
from runner_helpers import CLAIM, make_config

from evidencepulse import api
from evidencepulse.domain import (
    Outcome,
    Paper,
    Result,
    ReviewDecision,
    RunState,
    TaskKind,
    differences,
    order_tasks,
    shared_study,
)
from evidencepulse.review import decide_task
from evidencepulse.store import Store

FIELDS = (
    "population",
    "dataset",
    "validation_method",
    "system_version",
    "reference_standard",
    "study_type",
)


@pytest.fixture(autouse=True)
def test_host(monkeypatch):
    monkeypatch.setattr(api, "ALLOWED_HOSTS", api.ALLOWED_HOSTS | {"testserver"})


def result(sensitivity=0.9, **described):
    """A result; each keyword is a description's value, quoted as "q <name>"."""
    return Result(
        system=CLAIM.system, condition=CLAIM.condition, setting=CLAIM.setting,
        threshold=CLAIM.threshold, unit=CLAIM.unit, category_quotes={},
        sensitivity={"value": sensitivity, "quote": f"sensitivity {sensitivity}"},
        **{
            name: {"value": value, "quote": f"q {name}"}
            for name, value in described.items()
        },
    )


# --- shared study or dataset ---


def test_the_same_registry_number_in_both_texts_is_a_shared_study():
    found = shared_study(
        result(), result(), "Registered as NCT01234567.", "(NCT01234567) was used"
    )
    assert found and "NCT01234567" in found


@pytest.mark.parametrize(
    "text_a, text_b",
    [
        ("NCT01234567", "NCT07654321"),
        ("NCT01234567", "no number"),
        ("NCT0123456", "NCT0123456"),  # seven digits
        ("NCT012345678", "NCT012345678"),  # nine digits
        ("XNCT01234567", "XNCT01234567"),
        ("", ""),
    ],
)
def test_no_shared_registry_number(text_a, text_b):
    assert shared_study(result(), result(), text_a, text_b) is None


def test_every_shared_registry_number_is_named_once():
    text = "NCT07654321, NCT01234567 and NCT07654321"
    found = shared_study(result(), result(), text, text)
    assert found.count("NCT07654321") == 1 and found.count("NCT01234567") == 1


def test_the_same_dataset_name_ignores_case_and_spacing():
    a = result(dataset="Invented  Eye\nSet")
    b = result(dataset=" invented eye set ")
    found = shared_study(a, b, "", "")
    assert found and "dataset" in found
    assert "invented" not in found.casefold()  # the model's words are not repeated


@pytest.mark.parametrize(
    "a, b",
    [
        ({"dataset": "Invented Set A"}, {"dataset": "Invented Set B"}),
        ({"dataset": "Invented Set A"}, {}),
        ({}, {}),
        ({"dataset": "  "}, {"dataset": ""}),
        ({"population": "adults"}, {"population": "adults"}),
    ],
)
def test_no_shared_dataset(a, b):
    assert shared_study(result(**a), result(**b), "", "") is None


def test_both_reasons_are_given_together():
    a = result(dataset="Invented Set")
    found = shared_study(a, a, "NCT01234567", "NCT01234567")
    assert "NCT01234567" in found and "dataset" in found


# --- differences ---


def test_differences_names_each_field_that_differs_in_order():
    a = result(**{name: f"one {name}" for name in FIELDS})
    b = result(**{name: f"two {name}" for name in FIELDS})
    assert differences(a, b) == list(FIELDS)


@pytest.mark.parametrize("name", FIELDS)
def test_differences_names_one_field_only(name):
    same = {field: "same" for field in FIELDS}
    assert differences(result(**same), result(**same | {name: "other"})) == [name]


def test_case_spacing_and_quotes_are_no_difference():
    a = result(population="Adults  With\nDiabetes")
    b = result(population="adults with diabetes")
    b.population.quote = "another quote"
    assert differences(a, b) == []


def test_a_field_one_side_does_not_state_is_not_a_difference():
    assert differences(result(population="adults"), result()) == []


def test_other_fields_are_not_compared():
    a = result(0.9, sample_size="10", limitations="one")
    b = result(0.5, sample_size="20", limitations="two")
    assert differences(a, b) == []


# --- task order ---

ORDER = [
    "retraction", "contests", "possible_challenge", "ambiguous", "unverified_source",
    "quarantine", "correction", "unreadable_file", "incomplete", "cannot_compare",
]


def task(task_id, kind, claim_id="C"):
    return {"id": task_id, "kind": kind, "claim_id": claim_id}


def ids(tasks):
    return [t["id"] for t in order_tasks(tasks)]


def test_every_task_kind_has_a_place():
    assert set(ORDER) == {str(kind) for kind in TaskKind}
    tasks = [task(i, kind) for i, kind in enumerate(reversed(ORDER), start=1)]
    assert [t["kind"] for t in order_tasks(tasks)] == ORDER


def test_tasks_of_one_kind_keep_their_age_order():
    assert ids([task(2, "contests"), task(1, "contests")]) == [1, 2]


def test_tasks_are_grouped_by_claim_the_most_urgent_claim_first():
    tasks = [
        task(1, "cannot_compare", "A"),
        task(2, "contests", "B"),
        task(3, "quarantine", None),
        task(4, "retraction", "A"),
        task(5, "cannot_compare", "B"),
        task(6, "incomplete", "C"),
        task(7, "unreadable_file", None),
    ]
    assert ids(tasks) == [4, 1, 2, 5, 3, 7, 6]


def test_equally_urgent_claims_are_not_interleaved():
    tasks = [
        task(1, "contests", "B"), task(2, "contests", "A"),
        task(3, "incomplete", "B"), task(4, "incomplete", "A"),
    ]
    assert ids(tasks) == [2, 4, 1, 3]


# --- the task API ---

SECRET = "MODEL FREE TEXT"


def add(store, run_id, name, outcome, found, text="", kind=None, **link):
    """A filed paper with one linked result, and a task for it if `kind`."""
    paper_id = store.add_paper(
        Paper(content_hash=name, title=f"SYNTHETIC {name}", text=text,
              source=f"drop:{name}.txt", verified=True, synthetic=True)
    )
    store.link_evidence(
        CLAIM.id, store.add_result(paper_id, found), outcome,
        **{"verified": True} | link,
    )
    if kind:
        store.add_task(kind, "d", run_id=run_id, paper_id=paper_id, claim_id=CLAIM.id)
    return paper_id


def client_for(config, tmp_path):
    return TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))


def snapshot(config):
    with Store(config.database) as store:
        return list(store._db.iterdump())


@pytest.fixture
def config(tmp_path):
    config = make_config(tmp_path)
    with Store(config.database) as store:
        store.add_claim(CLAIM)
    return config


def test_a_task_shows_other_results_warnings_and_possible_reasons(config, tmp_path):
    described = {
        "dataset": f"{SECRET} set", "population": f"{SECRET} adults",
    }
    with Store(config.database) as store:
        run_id = store.start_run()
        first = add(store, run_id, "first", Outcome.SUPPORTING, result(**described),
                    text="NCT01234567")
        new = add(
            store, run_id, "new", Outcome.CONTESTS,
            result(0.5, **described | {"population": f"{SECRET} children"}),
            text="Trial NCT01234567.", kind=TaskKind.CONTESTS,
        )
    before = snapshot(config)
    response = client_for(config, tmp_path).get("/api/tasks")
    assert snapshot(config) == before  # nothing is written, no status changes
    assert SECRET not in response.text
    [found] = response.json()
    [other] = found["others"]
    assert other["paper"]["paper_id"] == first != new
    assert found["compared"] is True and found["warnings_omitted"] == 0
    assert other["paper"]["synthetic"] is True and "text" not in other["paper"]
    assert other["result"]["outcome"] == "supporting"
    assert other["result"]["verified"] is True
    assert other["result"]["details"]["population"] == {"quote": "q population"}
    assert found["others_omitted"] == 0
    [warning] = found["warnings"]
    assert warning.startswith(f"Paper {first}: ")
    assert "NCT01234567" in warning and "dataset" in warning
    assert found["possible_reasons"] == [{"paper_id": first, "fields": ["population"]}]


@pytest.mark.parametrize(
    "mine, theirs, opposed",
    [
        (Outcome.CONTESTS, Outcome.SUPPORTING, True),
        (Outcome.POSSIBLE_CHALLENGE, Outcome.SUPPORTING, True),
        (Outcome.AMBIGUOUS, Outcome.SUPPORTING, True),
        (Outcome.AMBIGUOUS, Outcome.CONTESTS, True),
        (Outcome.CONTESTS, Outcome.CONTESTS, False),
        (Outcome.CONTESTS, Outcome.POSSIBLE_CHALLENGE, False),
        (Outcome.INCOMPLETE, Outcome.SUPPORTING, False),
        (Outcome.CONTESTS, Outcome.CANNOT_COMPARE, False),
    ],
)
def test_reasons_are_given_only_against_a_result_that_disagrees(
    config, tmp_path, mine, theirs, opposed
):
    with Store(config.database) as store:
        run_id = store.start_run()
        add(store, run_id, "other", theirs, result(population="one"))
        add(store, run_id, "new", mine, result(population="two"),
            kind=TaskKind.CONTESTS)
    [found] = client_for(config, tmp_path).get("/api/tasks").json()
    assert len(found["others"]) == 1
    assert bool(found["possible_reasons"]) is opposed


def test_a_decided_outcome_is_compared_not_the_proposed_one(config, tmp_path):
    """An unverified ambiguous paper: its source is accepted, then the ambiguous
    task is accepted as supporting. It no longer disagrees with a supporting one.
    """
    with Store(config.database) as store:
        run_id = store.start_run()
        other = add(store, run_id, "other", Outcome.SUPPORTING,
                    result(population="one"), kind=TaskKind.CORRECTION)
        new = add(store, run_id, "new", Outcome.AMBIGUOUS, result(population="two"),
                  kind=TaskKind.UNVERIFIED_SOURCE, verified=False,
                  proposed_outcome=Outcome.AMBIGUOUS)
        store.finish_run(run_id, RunState.COMPLETED)
    client = client_for(config, tmp_path)

    def open_tasks():
        return {t["kind"]: t for t in client.get("/api/tasks").json()}

    # Still ambiguous, the source only accepted or not: they disagree.
    assert open_tasks()["unverified_source"]["possible_reasons"] == [
        {"paper_id": other, "fields": ["population"]}
    ]
    with Store(config.database) as store:
        decide_task(store, 2, ReviewDecision.ACCEPT)
        [opened] = [t for t in store.tasks("open") if t["kind"] == "ambiguous"]
        assert opened["paper_id"] == new
        decide_task(store, opened["id"], ReviewDecision.ACCEPT, Outcome.SUPPORTING)
    [against_it] = open_tasks().values()
    [shown] = against_it["others"]
    assert shown["result"]["outcome"] == "supporting"
    assert shown["result"]["proposed_outcome"] == "ambiguous"
    assert against_it["possible_reasons"] == []
    closed = client.get("/api/tasks?state=accepted").json()
    assert len(closed) == 2
    for task in closed:
        assert task["compared"] is True and task["possible_reasons"] == []


def not_compared(task):
    assert task["compared"] is False
    assert task["others"] == task["warnings"] == task["possible_reasons"] == []
    assert task["others_omitted"] == task["warnings_omitted"] == 0


@pytest.mark.parametrize("how", ["dismissed", "superseded"])
def test_evidence_that_is_no_longer_active_is_not_compared(config, tmp_path, how):
    with Store(config.database) as store:
        run_id = store.start_run()
        add(store, run_id, "other", Outcome.SUPPORTING, result(population="one"),
            text="NCT01234567")
        new = add(store, run_id, "new", Outcome.CONTESTS, result(population="two"),
                  text="NCT01234567", kind=TaskKind.CONTESTS)
        store.finish_run(run_id, RunState.COMPLETED)
        if how == "dismissed":
            decide_task(store, 1, ReviewDecision.DISMISS)
        else:  # as a retraction does
            store.deactivate_paper(new)
    [task] = client_for(config, tmp_path).get(f"/api/tasks?state={how}").json()
    assert task["result"]["outcome"] == "contests"  # still shown
    not_compared(task)


# --- bounds ---


def many(config, count, text="NCT01234567"):
    """`count` papers on one claim, each with a contests task."""
    with Store(config.database) as store:
        run_id = store.start_run()
        return [
            add(store, run_id, f"p{i}", Outcome.CONTESTS, result(dataset="Set"),
                text=f"{text} paper {i}", kind=TaskKind.CONTESTS)
            for i in range(count)
        ]


def test_only_the_first_tasks_in_the_order_are_compared(config, tmp_path):
    many(config, api.MAX_COMPARED + 3)
    with Store(config.database) as store:  # the newest task, but listed first
        store.add_task(TaskKind.RETRACTION, "d", run_id=1, paper_id=1,
                       claim_id=CLAIM.id)
    found = client_for(config, tmp_path).get("/api/tasks").json()
    assert api.MAX_COMPARED == 20 and len(found) == 24
    assert found[0]["kind"] == "retraction"
    assert all(t["compared"] is True and t["others"] for t in found[:20])
    for task in found[20:]:
        assert task["result"] is not None
        not_compared(task)


def test_warnings_are_cut_and_counted(config, tmp_path):
    many(config, api.MAX_WARNINGS + 4)
    task = client_for(config, tmp_path).get("/api/tasks").json()[0]
    assert api.MAX_WARNINGS == 10
    assert len(task["warnings"]) == 10 and task["warnings_omitted"] == 3
    assert task["warnings"][0].startswith("Paper 2: ")


def test_each_paper_is_read_for_a_study_once_in_a_request(
    config, tmp_path, monkeypatch
):
    papers = many(config, 30)
    texts, results = [], []
    numbers, dataset = api.registry_numbers, api.dataset_name

    def count_text(text):
        texts.append(text)
        return numbers(text)

    def count_result(found):
        results.append(found)
        return dataset(found)

    monkeypatch.setattr(api, "registry_numbers", count_text)
    monkeypatch.setattr(api, "dataset_name", count_result)
    client = client_for(config, tmp_path)
    client.get("/api/tasks")
    assert len(texts) == len(set(texts)) == len(results) == len(papers)
    client.get("/api/tasks")  # nothing is kept between requests
    assert len(texts) == 2 * len(papers)


def test_claim_results_are_read_only_for_claims_that_are_compared(
    config, tmp_path, monkeypatch
):
    many(config, api.MAX_COMPARED)
    second = CLAIM.model_copy(update={"id": "ZZ-SECOND"})
    with Store(config.database) as store:
        store.add_claim(second)
        store.add_task(TaskKind.CANNOT_COMPARE, "d", run_id=1, paper_id=1,
                       claim_id=second.id)
    read, asked = Store.claim_results, []

    def noted(self, claim_id):
        asked.append(claim_id)
        return read(self, claim_id)

    monkeypatch.setattr(Store, "claim_results", noted)
    client_for(config, tmp_path).get("/api/tasks")
    assert asked == [CLAIM.id]
def test_evidence_that_stopped_counting_is_not_shown(config, tmp_path):
    with Store(config.database) as store:
        run_id = store.start_run()
        gone = add(store, run_id, "gone", Outcome.SUPPORTING, result(),
                   text="NCT01234567")
        store.deactivate_paper(gone)
        add(store, run_id, "new", Outcome.CONTESTS, result(), text="NCT01234567",
            kind=TaskKind.CONTESTS)
    [found] = client_for(config, tmp_path).get("/api/tasks").json()
    assert found["others"] == found["warnings"] == found["possible_reasons"] == []


def test_a_task_without_a_result_compares_nothing(config, tmp_path):
    with Store(config.database) as store:
        run_id = store.start_run()
        add(store, run_id, "other", Outcome.SUPPORTING, result())
        store.add_task(TaskKind.UNREADABLE_FILE, "d", run_id=run_id)
    [found] = client_for(config, tmp_path).get("/api/tasks").json()
    assert found["others"] == found["warnings"] == found["possible_reasons"] == []
    assert found["others_omitted"] == 0
    assert found["compared"] is False


def test_a_long_comparison_is_cut_and_says_so_but_keeps_every_warning(config, tmp_path):
    with Store(config.database) as store:
        run_id = store.start_run()
        shared = add(store, run_id, "unread", Outcome.CANNOT_COMPARE, result(),
                     text="NCT01234567")
        for i in range(api.MAX_OTHERS):
            add(store, run_id, f"other{i}", Outcome.SUPPORTING, result())
        add(store, run_id, "new", Outcome.CONTESTS, result(), text="NCT01234567",
            kind=TaskKind.CONTESTS)
    [found] = client_for(config, tmp_path).get("/api/tasks").json()
    assert len(found["others"]) == api.MAX_OTHERS and found["others_omitted"] == 1
    # Results that could not be compared come last, so they are cut first.
    assert shared not in [o["paper"]["paper_id"] for o in found["others"]]
    assert found["warnings"][0].startswith(f"Paper {shared}: ")


def test_each_other_paper_appears_once_with_its_newest_link(config, tmp_path):
    with Store(config.database) as store:
        run_id = store.start_run()
        paper = add(store, run_id, "other", Outcome.CANNOT_COMPARE, result(0.1))
        store.link_evidence(
            CLAIM.id, store.add_result(paper, result(0.8)), Outcome.SUPPORTING,
            verified=True,
        )
        add(store, run_id, "new", Outcome.CONTESTS, result(), kind=TaskKind.CONTESTS)
    [found] = client_for(config, tmp_path).get("/api/tasks").json()
    [other] = found["others"]
    assert other["result"]["metrics"]["sensitivity"]["value"] == 0.8


def test_the_task_api_orders_tasks(config, tmp_path):
    with Store(config.database) as store:
        run_id = store.start_run()
        add(store, run_id, "a", Outcome.CANNOT_COMPARE, result(),
            kind=TaskKind.CANNOT_COMPARE)
        store.add_task(TaskKind.UNREADABLE_FILE, "d", run_id=run_id)
        add(store, run_id, "b", Outcome.CONTESTS, result(), kind=TaskKind.CONTESTS)
    found = client_for(config, tmp_path).get("/api/tasks").json()
    assert [t["kind"] for t in found] == [
        "contests", "cannot_compare", "unreadable_file",
    ]


def test_a_paper_filed_while_the_tasks_are_read_is_compared_too(
    config, tmp_path, monkeypatch
):
    """A running run may file a paper between the reads of one request."""
    with Store(config.database) as store:
        run_id = store.start_run()
        add(store, run_id, "new", Outcome.CONTESTS, result(), kind=TaskKind.CONTESTS)
    read = Store.claim_results
    filed = []

    def file_then_read(self, claim_id):
        with Store(config.database) as other:
            filed.append(add(other, run_id, "late", Outcome.SUPPORTING, result()))
        return read(self, claim_id)

    monkeypatch.setattr(Store, "claim_results", file_then_read)
    response = client_for(config, tmp_path).get("/api/tasks")
    assert response.status_code == 200
    [found] = response.json()
    assert [o["paper"]["paper_id"] for o in found["others"]] == filed
