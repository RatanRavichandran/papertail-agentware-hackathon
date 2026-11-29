import sqlite3
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from evidencepulse.domain import (
    Candidate,
    CandidateState,
    Claim,
    ClaimStatus,
    Described,
    Metric,
    Outcome,
    Paper,
    Result,
    TaskKind,
)
from evidencepulse.store import Store


@pytest.fixture
def path(tmp_path):
    return tmp_path / "evidence.db"


@pytest.fixture
def store(path):
    return Store(path)


def rows(path, sql):
    """Read committed rows through a separate connection."""
    db = sqlite3.connect(path)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def make_claim(**changes):
    fields = dict(
        id="claim-1",
        wording="SynthEye detects referable DR with sensitivity of at least 0.90.",
        system="SynthEye",
        aliases=["Synth-Eye"],
        condition="referable_dr",
        setting="primary_care",
        threshold="manufacturer_default",
        unit="patient",
        min_sensitivity=0.90,
    )
    return Claim(**(fields | changes))


def make_paper(**changes):
    fields = dict(
        pmid="12345",
        doi="10.1000/SynthEye.1",
        content_hash="hash-1",
        title="Synthetic study",
        text="Sensitivity was 87%.",
        source="drop_folder",
        verified=False,
        synthetic=True,
    )
    return Paper(**(fields | changes))


def make_result(**changes):
    fields = dict(
        system="SynthEye",
        condition="referable_dr",
        setting="primary_care",
        threshold="manufacturer_default",
        unit="patient",
        sensitivity=Metric(value=0.87, quote="Sensitivity was 87%."),
        category_quotes={"unit": "per-patient analysis"},
        sample_size=Described(value="100", quote="100 patients"),
    )
    return Result(**(fields | changes))


# Papers


def test_find_paper_matches_any_identifier(store):
    paper_id = store.add_paper(make_paper())
    expected = make_paper(id=paper_id)

    assert store.find_paper("12345", None, None) == expected
    assert store.find_paper(None, "10.1000/SynthEye.1", None) == expected
    assert store.find_paper(None, "10.1000/SYNTHEYE.1", None) == expected
    assert store.find_paper(None, "10.1000/syntheye.1", None) == expected
    assert store.find_paper(None, None, "hash-1") == expected
    assert store.find_paper("999", "10.1000/other", "hash-2") is None


def test_find_paper_ignores_missing_identifiers(store):
    store.add_paper(make_paper(pmid=None, doi=None))

    assert store.find_paper(None, None, None) is None
    assert store.find_paper("", "", "") is None


@pytest.mark.parametrize("text", ["", "  \n\t "])
def test_empty_text_never_matches_by_content_hash(store, text):
    paper_id = store.add_paper(make_paper(text=text, content_hash="empty-hash"))

    assert store.find_paper(None, None, "empty-hash") is None
    assert store.find_paper("999", None, "empty-hash") is None
    assert store.find_paper("12345", None, "empty-hash").id == paper_id


def test_papers_survive_reopening(store, path):
    paper_id = store.add_paper(make_paper())

    assert Store(path).find_paper("12345", None, None).id == paper_id


# Claims, results, evidence and tasks


def test_status_change_appends_history(store):
    store.add_claim(make_claim())

    store.set_status("claim-1", ClaimStatus.SUPPORTED, "first support", 1)
    store.set_status("claim-1", ClaimStatus.CONTESTED, "lower result", 2)

    history = store.history("claim-1")
    assert [(h.old_status, h.new_status, h.reason, h.run_id) for h in history] == [
        (ClaimStatus.INSUFFICIENT, ClaimStatus.SUPPORTED, "first support", 1),
        (ClaimStatus.SUPPORTED, ClaimStatus.CONTESTED, "lower result", 2),
    ]


def test_status_change_keeps_claim_wording(store, path):
    store.add_claim(make_claim())
    before = rows(path, "SELECT data FROM claims")

    store.set_status("claim-1", ClaimStatus.CONTESTED, "lower result", 1)

    assert rows(path, "SELECT data FROM claims") == before
    assert rows(path, "SELECT status FROM claims") == [("contested",)]


def test_status_of_unknown_claim_is_an_error(store):
    with pytest.raises(KeyError):
        store.set_status("missing", ClaimStatus.CONTESTED, "reason", 1)

    assert store.history("missing") == []


@pytest.mark.parametrize(
    "sql",
    ["UPDATE claim_history SET reason = 'rewritten'", "DELETE FROM claim_history"],
)
def test_history_is_append_only(store, path, sql):
    store.add_claim(make_claim())
    store.set_status("claim-1", ClaimStatus.SUPPORTED, "first support", 1)

    db = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute(sql)
    finally:
        db.close()

    assert [h.reason for h in store.history("claim-1")] == ["first support"]


def test_result_evidence_and_task_are_stored(store, path):
    store.add_claim(make_claim())
    paper_id = store.add_paper(make_paper())

    result_id = store.add_result(paper_id, make_result())
    store.link_evidence(
        "claim-1",
        result_id,
        Outcome.POSSIBLE_CHALLENGE,
        verified=False,
        proposed_outcome=Outcome.CONTESTS,
    )
    store.add_task(
        TaskKind.UNVERIFIED_SOURCE,
        "source not confirmed",
        run_id=7,
        paper_id=paper_id,
        claim_id="claim-1",
    )

    [(stored_paper, data)] = rows(path, "SELECT paper_id, data FROM results")
    assert stored_paper == paper_id
    assert Result.model_validate_json(data) == make_result()
    assert rows(
        path,
        "SELECT claim_id, result_id, outcome, proposed_outcome, verified, active"
        " FROM evidence",
    ) == [("claim-1", result_id, "possible_challenge", "contests", 0, 1)]
    assert rows(
        path, "SELECT kind, detail, run_id, paper_id, claim_id, state FROM tasks"
    ) == [("unverified_source", "source not confirmed", 7, paper_id, "claim-1", "open")]


def test_task_may_have_no_claim(store, path):
    paper_id = store.add_paper(make_paper())

    store.add_task(TaskKind.QUARANTINE, "instructions found", run_id=1, paper_id=paper_id)

    assert rows(path, "SELECT kind, claim_id FROM tasks") == [("quarantine", None)]


def test_links_to_missing_rows_are_refused(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.add_result(999, make_result())
    with pytest.raises(sqlite3.IntegrityError):
        store.link_evidence("missing", 999, Outcome.SUPPORTING, verified=True)


# Transactions


def test_transaction_rolls_back(store, path):
    store.add_claim(make_claim())

    with pytest.raises(RuntimeError):
        with store.transaction():
            paper_id = store.add_paper(make_paper())
            result_id = store.add_result(paper_id, make_result())
            store.link_evidence("claim-1", result_id, Outcome.CONTESTS, verified=True)
            store.set_status("claim-1", ClaimStatus.CONTESTED, "lower result", 1)
            store.add_task(TaskKind.CONTESTS, "check", run_id=1, claim_id="claim-1")
            store.queue_candidates([Candidate(key="pmid:1", source="pubmed", ref="1")])
            store.set_watermark("SynthEye", datetime(2026, 11, 28, tzinfo=timezone.utc))
            raise RuntimeError("boom")

    for table in ("papers", "results", "evidence", "claim_history", "tasks",
                  "candidates", "watermarks"):
        assert rows(path, f"SELECT COUNT(*) FROM {table}") == [(0,)], table
    assert rows(path, "SELECT status FROM claims") == [("insufficient",)]


def test_transaction_takes_the_write_lock_at_once(store, path):
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        with store.transaction():
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
    finally:
        other.close()


def test_nested_transaction_joins_the_outer_one(store, path):
    with pytest.raises(RuntimeError):
        with store.transaction():
            with store.transaction():
                store.add_paper(make_paper())
            raise RuntimeError("after the inner block")

    assert rows(path, "SELECT COUNT(*) FROM papers") == [(0,)]


def test_nested_transaction_commits_with_the_outer_one(store, path):
    with store.transaction():
        with store.transaction():
            store.add_paper(make_paper())
        assert rows(path, "SELECT COUNT(*) FROM papers") == [(0,)]

    assert rows(path, "SELECT COUNT(*) FROM papers") == [(1,)]


def test_store_is_usable_after_a_rollback(store, path):
    with pytest.raises(RuntimeError):
        with store.transaction():
            raise RuntimeError("boom")

    with store.transaction():
        store.add_paper(make_paper())

    assert rows(path, "SELECT COUNT(*) FROM papers") == [(1,)]


def test_caught_inner_block_failure_undoes_only_that_block(store, path):
    with store.transaction():
        store.add_paper(make_paper(title="before"))
        with pytest.raises(RuntimeError):
            with store.transaction():
                store.add_paper(make_paper(title="inner"))
                raise RuntimeError("boom")
        store.add_paper(make_paper(title="after"))

    assert rows(path, "SELECT title FROM papers ORDER BY id") == [
        ("before",), ("after",),
    ]


def test_caught_status_failure_leaves_no_status_change(store, path):
    store.add_claim(make_claim())

    with store.transaction():
        store.add_paper(make_paper())
        # The history insert fails after the claim row has been updated.
        with pytest.raises(sqlite3.IntegrityError):
            store.set_status("claim-1", ClaimStatus.CONTESTED, None, 1)

    assert rows(path, "SELECT status FROM claims") == [("insufficient",)]
    assert store.history("claim-1") == []
    assert rows(path, "SELECT COUNT(*) FROM papers") == [(1,)]


def test_caught_queue_failure_queues_none_of_the_batch(store, path):
    broken = candidate(2).model_copy(update={"ref": None})

    with store.transaction():
        store.queue_candidates([candidate(0)])
        with pytest.raises(sqlite3.IntegrityError):
            store.queue_candidates([candidate(1), broken])

    assert rows(path, "SELECT key FROM candidates") == [("pmid:0",)]


def make_sqlite_roll_back_on_insert(path, table):
    """Make an insert into `table` end the whole transaction, as a full disk can."""
    db = sqlite3.connect(path)
    try:
        db.execute(
            f"CREATE TRIGGER fail_{table} BEFORE INSERT ON {table}"
            " BEGIN SELECT RAISE(ROLLBACK, 'forced failure'); END"
        )
    finally:
        db.close()


def enter_nested_block(store):
    with store.transaction():
        pass


@pytest.mark.parametrize(
    "later_write",
    [
        lambda store: store.add_paper(make_paper()),
        lambda store: store.set_watermark(
            "SynthEye", datetime(2026, 11, 28, tzinfo=timezone.utc)
        ),
        lambda store: store.queue_candidates([candidate(1)]),
        enter_nested_block,
    ],
    ids=["single-statement", "upsert", "multi-statement", "nested-block"],
)
def test_no_write_after_sqlite_rolled_the_transaction_back(store, path, later_write):
    make_sqlite_roll_back_on_insert(path, "tasks")

    with pytest.raises(sqlite3.OperationalError, match="rolled back"):
        with store.transaction():
            store.add_paper(make_paper())
            with pytest.raises(sqlite3.IntegrityError, match="forced failure"):
                store.add_task(TaskKind.QUARANTINE, "detail", run_id=1)
            with pytest.raises(sqlite3.OperationalError, match="rolled back"):
                later_write(store)

    for table in ("papers", "tasks", "watermarks", "candidates"):
        assert rows(path, f"SELECT COUNT(*) FROM {table}") == [(0,)], table


@pytest.mark.parametrize("nested", [False, True])
def test_outer_block_fails_if_sqlite_rolled_it_back(store, path, nested):
    store.add_claim(make_claim())
    make_sqlite_roll_back_on_insert(path, "claim_history")

    with pytest.raises(sqlite3.OperationalError, match="rolled back"):
        with store.transaction():
            with pytest.raises(sqlite3.IntegrityError, match="forced failure"):
                if nested:
                    with store.transaction():
                        store.set_status("claim-1", ClaimStatus.CONTESTED, "r", 1)
                else:
                    store.set_status("claim-1", ClaimStatus.CONTESTED, "r", 1)

    assert rows(path, "SELECT status FROM claims") == [("insufficient",)]
    # The store is usable again once the failed block has ended.
    store.add_paper(make_paper())
    assert rows(path, "SELECT COUNT(*) FROM papers") == [(1,)]


def test_inner_block_fails_if_its_transaction_was_rolled_back(store, path):
    make_sqlite_roll_back_on_insert(path, "tasks")

    with pytest.raises(sqlite3.OperationalError, match="rolled back"):
        with store.transaction():
            with pytest.raises(sqlite3.OperationalError, match="rolled back"):
                with store.transaction():
                    with pytest.raises(sqlite3.IntegrityError):
                        store.add_task(TaskKind.QUARANTINE, "detail", run_id=1)


# Queue


def candidate(number, ref=None):
    return Candidate(key=f"pmid:{number}", source="pubmed", ref=ref or str(number))


def test_backlog_order_and_retries(store, path):
    # Keys are deliberately not in sorted order: age decides, not the key.
    assert store.queue_candidates([candidate(9), candidate(1)]) == 2
    assert store.queue_candidates([candidate(9, ref="changed")]) == 0

    first = store.claim_next(1)
    assert first == Candidate(
        key="pmid:9",
        source="pubmed",
        ref="9",
        state=CandidateState.PROCESSING,
        attempts=1,
        run_id=1,
    )
    assert store.finish_candidate("pmid:9", CandidateState.FAILED, "boom") == "failed"

    second = store.claim_next(1)
    assert second.key == "pmid:1"
    assert store.finish_candidate("pmid:1", CandidateState.DONE) == "done"
    assert store.claim_next(1) is None

    retry = store.claim_next(2)
    assert (retry.key, retry.attempts, retry.last_error, retry.run_id) == (
        "pmid:9", 2, "boom", 2,
    )
    assert store.finish_candidate("pmid:9", CandidateState.FAILED, "boom 2") == "failed"
    assert store.claim_next(2) is None

    last = store.claim_next(3)
    assert (last.key, last.attempts) == ("pmid:9", 3)
    assert store.finish_candidate("pmid:9", CandidateState.FAILED, "boom 3") == "abandoned"
    assert store.claim_next(4) is None
    assert rows(path, "SELECT key, state, attempts, last_error FROM candidates ORDER BY key") == [
        ("pmid:1", "done", 1, None),
        ("pmid:9", "abandoned", 3, "boom 3"),
    ]


def test_queuing_a_finished_key_does_not_reopen_it(store):
    store.queue_candidates([candidate(1)])
    store.claim_next(1)
    store.finish_candidate("pmid:1", CandidateState.DONE)

    store.queue_candidates([candidate(1)])

    assert store.claim_next(2) is None


def test_processing_candidate_is_not_offered_again(store):
    store.queue_candidates([candidate(1)])
    store.claim_next(1)

    assert store.claim_next(2) is None


def test_new_candidates_always_start_queued_and_unused(store):
    store.queue_candidates(
        [candidate(1).model_copy(update={"state": CandidateState.DONE, "attempts": 3})]
    )

    claimed = store.claim_next(1)
    assert (claimed.key, claimed.attempts) == ("pmid:1", 1)


def test_finishing_an_unknown_candidate_is_an_error(store):
    with pytest.raises(KeyError):
        store.finish_candidate("pmid:404", CandidateState.DONE)


# Watermarks


def test_watermark_is_kept_per_system(store, path):
    first = datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc)
    later = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)

    assert store.get_watermark("SynthEye") is None
    store.set_watermark("SynthEye", first)
    store.set_watermark("OtherEye", first)
    store.set_watermark("SynthEye", later)

    assert Store(path).get_watermark("SynthEye") == later
    assert store.get_watermark("OtherEye") == first


# Domain rules


@pytest.mark.parametrize(
    "field, value",
    [
        *[("condition", v) for v in ("referable_dr", "more_than_mild_dr",
                                     "vision_threatening_dr", "any_dr", "not_stated")],
        *[("setting", v) for v in ("primary_care", "eye_clinic", "community_screening",
                                   "retrospective_dataset", "other", "not_stated")],
        *[("threshold", v) for v in ("manufacturer_default", "custom:0.5", "not_stated")],
        *[("unit", v) for v in ("patient", "eye", "image", "not_stated")],
    ],
)
def test_controlled_values_are_accepted(field, value):
    assert getattr(make_result(**{field: value}), field) == value


@pytest.mark.parametrize(
    "field, value",
    [
        ("condition", "glaucoma"),
        ("setting", "hospital"),
        ("threshold", "default"),
        ("threshold", "custom:"),
        ("threshold", "custom:   "),
        ("unit", "visit"),
    ],
)
def test_other_values_are_rejected(field, value):
    with pytest.raises(ValidationError):
        make_result(**{field: value})


@pytest.mark.parametrize(
    "changes",
    [{"value": 87}, {"value": -0.1}, {"ci_low": 80}, {"ci_high": 1.5},
     {"successes": -1}, {"total": -1}],
)
def test_metrics_must_be_fractions_and_counts(changes):
    with pytest.raises(ValidationError):
        Metric(**({"value": 0.87, "quote": "87%"} | changes))


def test_claim_minimums_must_be_fractions():
    with pytest.raises(ValidationError):
        make_claim(min_sensitivity=90)
    with pytest.raises(ValidationError):
        make_claim(min_specificity=-0.1)


def test_claim_needs_at_least_one_minimum():
    with pytest.raises(ValidationError):
        make_claim(min_sensitivity=None, min_specificity=None)

    assert make_claim(min_sensitivity=None, min_specificity=0.8).min_specificity == 0.8


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        make_result(action="delete_paper")
    with pytest.raises(ValidationError):
        Metric(value=0.5, quote="50%", note="extra")


def test_history_cannot_be_replaced(path, store):
    store.add_claim(make_claim())
    store.set_status("claim-1", ClaimStatus.SUPPORTED, "first", 1)
    before = rows(path, "SELECT * FROM claim_history")
    db = sqlite3.connect(path)
    columns = "claim_id, old_status, new_status, reason, run_id, time"
    values = "'claim-1', 'insufficient', 'contested', 'forged', 9, 't'"
    try:
        for verb in ("INSERT OR REPLACE", "REPLACE", "INSERT OR IGNORE"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    f"{verb} INTO claim_history (id, {columns}) VALUES (1, {values})"
                )
            db.rollback()
    finally:
        db.close()
    assert rows(path, "SELECT * FROM claim_history") == before
    store.set_status("claim-1", ClaimStatus.CONTESTED, "second", 2)
    assert len(store.history("claim-1")) == 2


def test_candidate_queued_after_last_attempt_is_abandoned(store):
    store.queue_candidates([Candidate(key="a", source="pubmed", ref="1")])
    for run_id in (1, 2, 3):
        store.claim_next(run_id)
        stored = store.finish_candidate("a", CandidateState.QUEUED)
    assert stored == CandidateState.ABANDONED
    assert store.claim_next(4) is None


# Task 8 additions: lookups and verified text replacing unverified text


def test_find_papers_returns_every_match_oldest_first(store):
    first = store.add_paper(make_paper(doi=None))
    second = store.add_paper(make_paper(pmid=None, doi="10.1000/X", content_hash="h2"))
    found = store.find_papers("12345", "10.1000/x", "none")
    assert [p.id for p in found] == [first, second]
    assert store.find_papers(None, None, None) == []


def test_find_papers_skips_a_quarantined_unverified_paper(store):
    hostile = store.add_paper(make_paper())
    store.log_paper(hostile, 1, "quarantined", "injection: ignore_instructions")
    assert store.find_papers("12345", None, "hash-1") == []
    verified = store.add_paper(make_paper(verified=True))
    store.log_paper(verified, 1, "quarantined", "injection: ignore_instructions")
    assert [p.id for p in store.find_papers("12345", None, None)] == [verified]


def test_replace_paper_deactivates_old_evidence_and_closes_tasks(store, path):
    store.add_claim(make_claim())
    paper_id = store.add_paper(make_paper())
    result_id = store.add_result(paper_id, make_result())
    store.link_evidence("claim-1", result_id, Outcome.SUPPORTING, verified=True)
    store.add_task(TaskKind.INCOMPLETE, "detail", run_id=1, paper_id=paper_id,
                   claim_id="claim-1")
    new = make_paper(text="Verified text.", content_hash="h9", source="pubmed",
                     verified=True)

    assert store.replace_paper(paper_id, new) == ["claim-1"]
    assert store.find_paper("12345", None, None) == new.model_copy(update={"id": paper_id})
    assert rows(path, "SELECT active FROM evidence") == [(0,)]
    assert rows(path, "SELECT state FROM tasks") == [("superseded",)]
    assert store.open_task_kinds("claim-1") == []
    assert store.claim_evidence("claim-1")[0].active is False
    with pytest.raises(KeyError):
        store.replace_paper(999, new)


def test_paper_log_is_append_only(store, path):
    paper_id = store.add_paper(make_paper())
    store.log_paper(paper_id, 1, "filed", "", "mock")
    assert store.paper_log(paper_id)[0]["model"] == "mock"
    db = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE paper_log SET status = 'x'")
    db.close()


def test_claims_and_candidates_are_read_back(store):
    store.add_claim(make_claim())
    store.set_status("claim-1", ClaimStatus.SUPPORTED, "r", 1)
    assert [(c.id, c.status) for c in store.claims()] == [("claim-1", "supported")]
    store.queue_candidates([candidate(1), candidate(2)])
    assert [c.key for c in store.candidates(CandidateState.QUEUED)] == ["pmid:1", "pmid:2"]
    assert store.candidates(CandidateState.DONE) == []
    assert store.has_open_task(TaskKind.QUARANTINE, None, None) is False


def test_requeue_candidate_gives_the_attempt_back(store):
    store.queue_candidates([candidate(1)])
    store.claim_next(1)
    assert store.requeue_candidate("pmid:1") == CandidateState.QUEUED
    assert [(c.state, c.attempts) for c in store.candidates(CandidateState.QUEUED)] == [
        (CandidateState.QUEUED, 0)
    ]
    with pytest.raises(KeyError):
        store.requeue_candidate("pmid:2")


# Final review: paper_log is as protected as history and events


def test_paper_log_cannot_be_replaced_or_deleted(store, path):
    paper_id = store.add_paper(make_paper())
    store.log_paper(paper_id, 1, "filed", "", "mock")
    before = rows(path, "SELECT * FROM paper_log")
    db = sqlite3.connect(path)
    columns = "paper_id, run_id, status, reason, model, time"
    values = f"{paper_id}, 9, 'quarantined', 'forged', '', 't'"
    try:
        for verb in ("INSERT OR REPLACE", "REPLACE", "INSERT OR IGNORE"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"{verb} INTO paper_log (id, {columns}) VALUES (1, {values})")
            db.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"INSERT INTO paper_log (id, {columns}) VALUES (-1, {values})")
        db.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM paper_log")
    finally:
        db.close()
    assert rows(path, "SELECT * FROM paper_log") == before
    store.log_paper(paper_id, 2, "merged", "")
    assert len(store.paper_log(paper_id)) == 2


# Plan 2: migration, closing and deactivating a paper


def old_database(path):
    """A plan 1 database: its papers table has no pmcid. One synthetic row."""
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pmid TEXT,
            doi TEXT COLLATE NOCASE,
            content_hash TEXT NOT NULL,
            title TEXT NOT NULL,
            text TEXT NOT NULL,
            source TEXT NOT NULL,
            verified INTEGER NOT NULL,
            synthetic INTEGER NOT NULL
        );
        INSERT INTO papers
            (pmid, doi, content_hash, title, text, source, verified, synthetic)
        VALUES ('111', NULL, 'old-hash', 'old row', 'SYNTHETIC old text', 'pubmed', 1, 1);
        """
    )
    db.close()


def test_plan1_database_migrates(tmp_path):
    old_database(tmp_path / "old.db")
    with Store(tmp_path / "old.db") as store:
        paper = store.find_paper("111", None, None)
        added = store.add_paper(make_paper(pmid="222", pmcid="PMC222"))
    assert paper.title == "old row" and paper.pmcid is None
    with Store(tmp_path / "old.db") as store:  # opening again changes nothing
        found = store.find_paper("222", None, None)
    assert (found.id, found.pmcid) == (added, "PMC222")


@pytest.mark.parametrize(
    "pmcid", ["123", "PMC", "pmc123", "PMC1234567890", "PMC12a", "PMC1\n", ""]
)
def test_a_paper_refuses_a_malformed_pmcid(pmcid):
    with pytest.raises(ValidationError):
        make_paper(pmcid=pmcid)


def test_a_closed_store_cannot_be_used(path):
    with Store(path) as store:
        store.add_claim(make_claim())
    with pytest.raises(sqlite3.ProgrammingError):
        store.claims()
    store.close()  # closing twice is harmless


def test_the_context_manager_closes_after_an_error(path):
    with pytest.raises(RuntimeError, match="synthetic"):
        with Store(path) as store:
            raise RuntimeError("synthetic failure")
    with pytest.raises(sqlite3.ProgrammingError):
        store.claims()


def test_deactivate_paper(store, path):
    store.add_claim(make_claim(id="C1"))
    paper = make_paper()
    paper_id = store.add_paper(paper)
    result_id = store.add_result(paper_id, make_result())
    store.link_evidence("C1", result_id, Outcome.SUPPORTING, verified=True)
    store.add_task(TaskKind.INCOMPLETE, "detail", run_id=1, paper_id=paper_id,
                   claim_id="C1")
    other_id = store.add_paper(make_paper(pmid="999", doi=None, content_hash="h2"))
    other_result = store.add_result(other_id, make_result())
    store.link_evidence("C1", other_result, Outcome.CONTESTS, verified=True)
    store.add_task(TaskKind.CONTESTS, "other", run_id=1, paper_id=other_id,
                   claim_id="C1")

    assert store.deactivate_paper(paper_id) == ["C1"]

    assert rows(path, "SELECT active FROM evidence ORDER BY id") == [(0,), (1,)]
    assert rows(path, "SELECT state FROM tasks ORDER BY id") == [
        ("superseded",),
        ("open",),
    ]
    # The paper itself is left as it was.
    assert store.find_paper("12345", None, None) == paper.model_copy(
        update={"id": paper_id}
    )
    assert store.deactivate_paper(paper_id) == []  # nothing was still counting
