import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from evidencepulse import store as store_module
from evidencepulse.domain import (
    BudgetExceeded,
    Budgets,
    Candidate,
    CandidateState,
    Decision,
    Paper,
    Refused,
    RunState,
    SearchPage,
    Stopped,
    TaskKind,
    Usage,
)
from evidencepulse.gateway import (
    HUMAN_ACTIONS,
    NOTICE_RESERVE_SECONDS,
    READ_ACTIONS,
    WRITE_ACTIONS,
    Gateway,
    OutputFileArgs,
    human_write,
)
from evidencepulse.store import CONTROL_RUN, Store

NOW = datetime(2026, 11, 28, tzinfo=timezone.utc)

VALID_ARGS = {
    "search_pubmed": {
        "aliases": ["SynthEye"],
        "since": NOW - timedelta(days=7),
        "until": NOW,
    },
    "fetch_records": {"pmids": ["12345", "678"]},
    "read_drop_folder": {"path": "drop/inbox", "synthetic": True},
    "model_screen": {"content_hash": "hash-1", "claim_ids": ["claim-1"]},
    "model_extract": {"content_hash": "hash-1", "claim_ids": ["claim-1"]},
    "model_investigate": {"content_hash": "hash-1", "claim_ids": ["claim-1"]},
    "model_choose_queries": {"claim_id": "claim-1", "query_ids": ["all"]},
    "record_investigation": {"claim_id": "claim-1", "paper_id": 1, "tried": ["all"]},
    "record_rejections": {"files": 1},
    "reschedule_investigation": {
        "investigation_id": 1,
        "tried": ["all"],
        "state": "open",
        "next_retry": NOW,
        "reason": "scheduled",
    },
    "read_tool": {
        "content_hash": "hash-1",
        "tool": "read_section",
        "section_id": "s2",
        "query_chars": 0,
    },
    "fetch_fulltext": {"content_hash": "hash-1", "pmcid": "PMC12345"},
    "record_notice_checks": {"paper_ids": [1, 2]},
    "fetch_notices": {"paper_ids": [1, 2]},
    "apply_notice": {"paper_id": 1, "kind": "retraction", "reference": "pmid:12345"},
    "file_paper": {"candidate_key": "pmid:12345", "content_hash": "hash-1"},
    "link_evidence": {
        "claim_id": "claim-1",
        "result_id": 1,
        "outcome": "contests",
        "verified": False,
        "proposed_outcome": "contests",
    },
    "set_claim_status": {
        "claim_id": "claim-1",
        "status": "contested",
        "reason": "one contesting result",
    },
    "create_task": {
        "kind": "ambiguous",
        "detail": "results disagree",
        "paper_id": 1,
        "claim_id": "claim-1",
    },
    "queue_candidates": {"keys": ["pmid:12345"]},
    "update_candidate": {"key": "pmid:12345", "state": "failed", "error": "boom"},
    "set_watermark": {"system": "SynthEye", "time": NOW},
    "write_brief": {"path": "briefs/run-1.md"},
    "export_trace": {"path": "traces/run-1.jsonl"},
}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "evidence.db"


@pytest.fixture
def store(path):
    return Store(path)


@pytest.fixture
def run_id(store):
    return store.start_run()


class Clock:
    """Seconds since the epoch, moved by hand."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock(store, run_id):
    return Clock(store.run_started(run_id).timestamp())


@pytest.fixture
def gateway(store, run_id, clock):
    return Gateway(store, run_id, Budgets(), clock=clock)


class Spy:
    """A callable that records whether the gateway ran it."""

    def __init__(self, result=None):
        self.calls = 0
        self.result = result

    def __call__(self):
        self.calls += 1
        return self.result


def method(gateway, action):
    return gateway.call if action in READ_ACTIONS else gateway.write


def run(gateway, action, fn=None, args=None):
    fn = fn or Spy()
    return method(gateway, action)(
        action, VALID_ARGS[action] if args is None else args, fn
    )


def rows(path, sql):
    db = sqlite3.connect(path)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def denied(store, run_id):
    return [e for e in store.events(run_id) if e.decision == Decision.DENIED]


def add_task(store, run_id):
    return store.add_task(TaskKind.AMBIGUOUS, "detail", run_id=run_id)


# Allowlist and argument schemas


def test_allowlist_is_exactly_the_planned_actions():
    assert set(READ_ACTIONS) == {
        "search_pubmed",
        "fetch_records",
        "read_drop_folder",
        "model_screen",
        "model_extract",
        "fetch_fulltext",
        "model_investigate",
        "model_choose_queries",
        "read_tool",
        "fetch_notices",
    }
    assert set(WRITE_ACTIONS) == {
        "apply_notice",
        "record_notice_checks",
        "file_paper",
        "link_evidence",
        "set_claim_status",
        "create_task",
        "queue_candidates",
        "update_candidate",
        "set_watermark",
        "record_investigation",
        "reschedule_investigation",
        "record_rejections",
        "write_brief",
        "export_trace",
    }


@pytest.mark.parametrize("action", sorted(VALID_ARGS))
def test_every_allowed_action_runs_with_valid_arguments(
    store, run_id, gateway, action
):
    fn = Spy("value")
    assert run(gateway, action, fn) == "value"
    assert fn.calls == 1
    last = store.events(run_id)[-1]
    assert (last.action, last.decision) == (action, Decision.COMPLETED)
    json.dumps(last.arguments)


@pytest.mark.parametrize("action", sorted(VALID_ARGS))
def test_extra_field_refused_for_every_action(store, run_id, gateway, action):
    fn = Spy()
    with pytest.raises(Refused):
        run(gateway, action, fn, VALID_ARGS[action] | {"url": "https://x.example"})
    assert fn.calls == 0
    assert [e.action for e in denied(store, run_id)] == [action]


@pytest.mark.parametrize(
    "args",
    [
        {"pmids": "https://evil.example/steal"},
        {"pmids": ["https://evil.example/steal"]},
        {"pmids": "12345"},
        {"pmids": [12345]},
        {"pmids": ("12345",)},
        {"pmids": {"12345"}},
        {"pmids": ["12345\n"]},
        {"pmids": ["١٢٣"]},
        {"pmids": []},
        {"pmids": ["1"] * 501},
        {"pmids": ["12345"], "url": "https://evil.example"},
        {},
        None,
        ["12345"],
        "12345",
    ],
)
def test_bad_arguments_refused(store, run_id, gateway, args):
    fn = Spy()
    with pytest.raises(Refused):
        gateway.call("fetch_records", args, fn)
    assert fn.calls == 0
    [event] = denied(store, run_id)
    assert event.action == "fetch_records"
    assert len(store.events(run_id)) == 1


@pytest.mark.parametrize(
    "action, change",
    [
        ("search_pubmed", {"since": "2026-11-01T00:00:00+00:00"}),
        ("search_pubmed", {"since": datetime(2026, 11, 1)}),
        ("search_pubmed", {"since": NOW + timedelta(days=1)}),
        ("search_pubmed", {"aliases": "SynthEye"}),
        ("search_pubmed", {"aliases": []}),
        ("read_drop_folder", {"path": "https://evil.example/papers"}),
        ("read_drop_folder", {"synthetic": "yes"}),
        ("model_screen", {"content_hash": "a whole document with spaces"}),
        ("model_extract", {"claim_ids": []}),
        ("fetch_fulltext", {"pmcid": "12345"}),
        ("fetch_fulltext", {"pmcid": "https://evil.example/PMC1"}),
        ("fetch_fulltext", {"pmcid": "PMC1" + chr(10)}),
        ("fetch_fulltext", {"content_hash": "a whole document with spaces"}),
        ("file_paper", {"candidate_key": ""}),
        ("link_evidence", {"result_id": "1"}),
        ("link_evidence", {"result_id": True}),
        ("link_evidence", {"verified": 1}),
        ("link_evidence", {"outcome": "deleted"}),
        ("set_claim_status", {"status": "proven"}),
        ("set_claim_status", {"reason": "x" * 2001}),
        ("create_task", {"kind": "send_email"}),
        ("create_task", {"paper_id": 0}),
        ("queue_candidates", {"keys": "pmid:1"}),
        ("update_candidate", {"state": "deleted"}),
        ("update_candidate", {"key": None}),
        ("update_candidate", {"state": "processing"}),
        ("set_watermark", {"time": 0}),
        ("write_brief", {"path": "file://host/brief.md"}),
        ("export_trace", {"path": 5}),
    ],
)
def test_wrong_values_refused(store, run_id, gateway, action, change):
    fn = Spy()
    with pytest.raises(Refused):
        run(gateway, action, fn, VALID_ARGS[action] | change)
    assert fn.calls == 0
    assert len(denied(store, run_id)) == 1


def test_update_candidate_claims_without_a_key(store, run_id, gateway):
    store.queue_candidates([Candidate(key="pmid:1", source="pubmed", ref="1")])
    claimed = gateway.write(
        "update_candidate", {"state": "processing"}, lambda: store.claim_next(run_id)
    )
    assert claimed.key == "pmid:1"
    assert "pmid:1" in store.events(run_id)[-1].result


@pytest.mark.parametrize("action", ["delete_paper", "send_email"])
@pytest.mark.parametrize("kind", ["call", "write"])
def test_unknown_action_refused(store, run_id, gateway, action, kind):
    fn = Spy()
    with pytest.raises(Refused):
        getattr(gateway, kind)(action, {"id": 1}, fn)
    assert fn.calls == 0
    [event] = denied(store, run_id)
    assert event.action == action


def test_write_action_cannot_run_as_a_call(store, run_id, gateway):
    fn = Spy()
    with pytest.raises(Refused):
        gateway.call("file_paper", VALID_ARGS["file_paper"], fn)
    with pytest.raises(Refused):
        gateway.write("model_screen", VALID_ARGS["model_screen"], fn)
    assert fn.calls == 0
    assert len(denied(store, run_id)) == 2


def test_call_cannot_run_inside_a_write(store, run_id, gateway):
    """A remote call under the write lock would make a stop wait for it."""
    fn = Spy()

    def writing():
        add_task(store, run_id)
        run(gateway, "model_screen", fn)

    with pytest.raises(Refused):
        run(gateway, "file_paper", writing)
    assert fn.calls == 0
    assert rows(store_path(store), "SELECT * FROM tasks") == []
    assert [e.action for e in denied(store, run_id)] == ["model_screen"]


def store_path(store):
    return store._db.execute("PRAGMA database_list").fetchone()["file"]


@pytest.mark.parametrize("action", ["fetch_records", "file_paper"])
def test_gateway_refuses_a_callers_transaction(store, run_id, gateway, action):
    """Events logged there could be rolled back by the caller."""
    fn = Spy()
    with pytest.raises(RuntimeError):
        with store.transaction():
            run(gateway, action, fn)
    assert fn.calls == 0


# Writes, calls and events


def test_write_commits_rows_and_event_together(path, store, run_id, gateway):
    assert run(gateway, "create_task", lambda: add_task(store, run_id)) == 1
    assert rows(path, "SELECT COUNT(*) FROM tasks") == [(1,)]
    [event] = store.events(run_id)
    assert (event.run_id, event.seq, event.actor) == (run_id, 1, "agent")
    assert event.action == "create_task"
    assert event.arguments["detail"] == "results disagree"
    assert event.decision == Decision.COMPLETED
    assert event.result == "1"
    assert event.cost_usd == 0
    assert event.time.tzinfo is not None


def test_failed_write_leaves_no_rows_and_logs_failure(
    path, store, run_id, gateway
):
    def fail():
        add_task(store, run_id)
        raise ValueError("secret document text")

    with pytest.raises(ValueError):
        run(gateway, "file_paper", fail)
    assert rows(path, "SELECT * FROM tasks") == []
    [event] = store.events(run_id)
    assert (event.action, event.decision) == ("file_paper", Decision.FAILED)
    assert event.result == "ValueError"


def test_call_logs_started_before_fn_runs(path, store, run_id, gateway):
    seen = []

    def fn():
        seen.extend(rows(path, "SELECT action, decision FROM events"))
        return [1, 2]

    run(gateway, "fetch_records", fn)
    assert seen == [("fetch_records", "started")]
    events = store.events(run_id)
    assert [(e.seq, e.decision) for e in events] == [
        (1, Decision.STARTED),
        (2, Decision.COMPLETED),
    ]
    assert events[0].arguments == events[1].arguments == {"pmids": ["12345", "678"]}
    assert events[1].result == "list of 2"


def test_failed_call_logs_failure(store, run_id, gateway):
    def fn():
        raise TimeoutError("slow")

    with pytest.raises(TimeoutError):
        run(gateway, "fetch_records", fn)
    assert [(e.decision, e.result) for e in store.events(run_id)] == [
        (Decision.STARTED, ""),
        (Decision.FAILED, "TimeoutError"),
    ]


def test_interrupted_call_is_left_unfinished(store, run_id, gateway):
    def fn():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(gateway, "fetch_records", fn)
    assert [e.decision for e in store.events(run_id)] == [Decision.STARTED]


def test_events_never_store_document_text_or_keys(path, store, run_id, gateway):
    document = "Sensitivity was 87%. " * 500
    key = "sk-ant-api03-AAAABBBBCCCCDDDD"
    ncbi = "0123456789abcdef0123456789abcdef0123"

    gateway.call("fetch_records", VALID_ARGS["fetch_records"], lambda: [document])
    gateway.call("fetch_records", VALID_ARGS["fetch_records"], lambda: document)
    with pytest.raises(RuntimeError):
        gateway.call(
            "fetch_records",
            VALID_ARGS["fetch_records"],
            lambda: (_ for _ in ()).throw(RuntimeError(document + key)),
        )
    for args in (
        {"pmids": ["1"], "text": document},
        {"pmids": key},
        {key: "1", "api_key=" + ncbi: "1"},
    ):
        with pytest.raises(Refused):
            gateway.call("fetch_records", args, Spy())
    with pytest.raises(Refused):
        gateway.call(key, {}, Spy())
    gateway.write(
        "update_candidate",
        {
            "key": "pmid:1",
            "state": "failed",
            "error": f"GET /efetch?api_key={ncbi}&id=1 Bearer abc.def {key} "
            + "y" * 1800,
        },
        Spy(),
    )

    stored = json.dumps(rows(path, "SELECT * FROM events"))
    assert key not in stored
    assert ncbi not in stored
    assert "abc.def" not in stored
    assert document[:600] not in stored
    assert "y" * 600 not in stored
    assert "[redacted]" in stored


def test_events_are_append_only(path, store, run_id, gateway):
    run(gateway, "create_task")
    before = rows(path, "SELECT * FROM events")
    db = sqlite3.connect(path)
    values = "'t', 'x', 'x', '{}', 'completed', 'forged', 0"
    columns = "time, actor, action, arguments, decision, result, cost_usd"
    attempts = (
        "UPDATE events SET result = 'forged'",
        "DELETE FROM events",
        f"INSERT OR REPLACE INTO events (id, run_id, seq, {columns})"
        f" VALUES (1, 99, 99, {values})",
        f"INSERT OR REPLACE INTO events (run_id, seq, {columns})"
        f" VALUES ({run_id}, 1, {values})",
        f"REPLACE INTO events (id, run_id, seq, {columns})"
        f" VALUES (1, {run_id}, 1, {values})",
        f"INSERT INTO events (run_id, seq, {columns})"
        f" VALUES ({run_id}, 1, {values})"
        " ON CONFLICT (run_id, seq) DO UPDATE SET result = 'forged'",
        f"INSERT INTO events (id, run_id, seq, {columns})"
        f" VALUES (-1, 99, 99, {values})",
    )
    try:
        for sql in attempts:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)
            db.rollback()
    finally:
        db.close()
    assert rows(path, "SELECT * FROM events") == before
    run(gateway, "create_task")
    assert [e.seq for e in store.events(run_id)] == [1, 2]


def test_sequence_numbers_are_per_run(store, run_id, gateway):
    run(gateway, "create_task")
    store.finish_run(run_id, RunState.COMPLETED)
    second = store.start_run()
    run(Gateway(store, second, Budgets()), "create_task")
    assert [e.seq for e in store.events(second)] == [1]


# Runs, stop and halt


def test_no_commit_after_halt(path, store, run_id, gateway):
    assert Store(path).halt() == run_id
    fn = Spy()

    def writing():
        fn()
        add_task(store, run_id)

    with pytest.raises(Stopped):
        run(gateway, "file_paper", writing)
    assert fn.calls == 0
    assert rows(path, "SELECT * FROM tasks") == []
    [event] = denied(store, run_id)
    assert event.action == "file_paper"


@pytest.mark.parametrize("action", sorted(VALID_ARGS))
def test_nothing_is_allowed_after_a_stop(store, run_id, gateway, action):
    store.halt()
    fn = Spy()
    with pytest.raises(Stopped):
        run(gateway, action, fn)
    assert fn.calls == 0
    assert len(denied(store, run_id)) == 1


@pytest.mark.parametrize(
    "state", [s for s in RunState if s != RunState.RUNNING]
)
def test_finished_run_allows_nothing(store, run_id, gateway, state):
    store.finish_run(run_id, state)
    fn = Spy()
    with pytest.raises(Stopped):
        run(gateway, "write_brief", fn)
    assert fn.calls == 0


def test_stop_during_a_call_discards_the_result(path, store, run_id, gateway):
    def fn():
        Store(path).halt()
        return SimpleNamespace(usage=SimpleNamespace(cost_usd=0.25))

    with pytest.raises(Stopped):
        run(gateway, "model_screen", fn)
    assert gateway.cost_usd == 0.25
    assert [(e.decision, e.cost_usd) for e in store.events(run_id)] == [
        (Decision.STARTED, 0),
        (Decision.COMPLETED, 0.25),
        (Decision.DENIED, 0),
    ]


def test_halt_blocks_new_runs_until_resume(path, store, run_id):
    assert not store.halted()
    assert store.halt() == run_id
    assert store.run_state(run_id) == RunState.STOPPED
    assert store.active_run() is None
    with pytest.raises(Refused):
        store.start_run()
    reopened = Store(path)
    assert reopened.halted()
    with pytest.raises(Refused):
        reopened.start_run()
    assert reopened.halt() is None  # halting twice is harmless
    reopened.resume()
    assert not store.halted()
    assert store.run_state(run_id) == RunState.STOPPED
    second = store.start_run()
    assert second != run_id
    assert store.active_run() == second


def test_only_one_active_run(path, store, run_id):
    with pytest.raises(Refused):
        Store(path).start_run()
    store.finish_run(run_id, RunState.COMPLETED)
    assert Store(path).start_run() == run_id + 1


def test_finish_run_never_overrides_a_stop(store, run_id):
    store.halt()
    assert store.finish_run(run_id, RunState.COMPLETED) == RunState.STOPPED
    assert store.run_state(run_id) == RunState.STOPPED


def test_finish_run_rejects_running_and_unknown_runs(store, run_id):
    with pytest.raises(ValueError):
        store.finish_run(run_id, RunState.RUNNING)
    with pytest.raises(ValueError):
        store.finish_run(run_id, "done")
    with pytest.raises(KeyError):
        store.finish_run(999, RunState.FAILED)
    with pytest.raises(KeyError):
        store.run_state(999)
    assert store.run_state(run_id) == RunState.RUNNING


def test_halt_is_atomic(path, store, run_id):
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TRIGGER fail_halt BEFORE INSERT ON halt"
        " BEGIN SELECT RAISE(ABORT, 'no'); END"
    )
    db.close()
    with pytest.raises(sqlite3.IntegrityError):
        store.halt()
    assert store.run_state(run_id) == RunState.RUNNING


def test_store_opens_and_reads_while_another_writes(path, store, run_id):
    with store.transaction():
        add_task(store, run_id)
        started = time.monotonic()
        other = Store(path)
        assert other.run_state(run_id) == RunState.RUNNING
        assert time.monotonic() - started < 1


def test_halt_waits_for_a_write_in_progress(path, store, run_id):
    holding = threading.Event()

    def hold():
        writer = Store(path)
        with writer.transaction():
            add_task(writer, run_id)
            holding.set()
            time.sleep(0.5)

    thread = threading.Thread(target=hold)
    thread.start()
    assert holding.wait(5)
    assert store.halt() == run_id
    # The write that held the lock committed before the stop was recorded.
    assert rows(path, "SELECT COUNT(*) FROM tasks") == [(1,)]
    thread.join()


def test_halt_wait_is_bounded(path, store, run_id, monkeypatch):
    monkeypatch.setattr(store_module, "HALT_WAIT_SECONDS", 0.3)
    other = Store(path)
    with other.transaction():
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            store.halt()
        assert 0.3 <= time.monotonic() - started < 3
    # The connection is still usable, with its normal wait restored.
    assert store._db.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    assert store.halt() == run_id


WRITER = """
import sys, time
from evidencepulse.domain import Stopped, TaskKind
from evidencepulse.gateway import Gateway
from evidencepulse.store import Store

store = Store(sys.argv[1])
run_id, hold = int(sys.argv[2]), float(sys.argv[3])
gateway = Gateway(store, run_id)

def writing():
    store.add_task(TaskKind.AMBIGUOUS, "busy", run_id=run_id)
    time.sleep(hold)

count, deadline = 0, time.monotonic() + 60
try:
    while time.monotonic() < deadline:
        gateway.write("create_task", {"kind": "ambiguous", "detail": "busy"}, writing)
        count += 1
        if count == 3:
            print("ready", flush=True)
except Stopped:
    print("stopped", flush=True)
"""


@pytest.mark.parametrize("hold", [0.0, 0.05, 0.3])
def test_halt_wins_against_a_competing_writer(path, store, run_id, hold):
    """A second process writes back to back, holding the lock almost always."""
    source = Path(store_module.__file__).parents[1]
    worker = subprocess.Popen(
        [sys.executable, "-c", WRITER, str(path), str(run_id), str(hold)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ | {"PYTHONPATH": str(source)},
    )
    try:
        assert worker.stdout.readline().strip() == "ready"
        for _ in range(5):
            halting = Store(path)
            started = time.monotonic()
            halting.halt()
            assert time.monotonic() - started < hold + 1
            if _ == 0:
                committed = rows(path, "SELECT COUNT(*) FROM tasks")
        output, errors = worker.communicate(timeout=20)
    finally:
        worker.kill()
        worker.wait()
    assert output.strip() == "stopped", errors
    assert worker.returncode == 0, errors
    assert store.run_state(run_id) == RunState.STOPPED
    assert rows(path, "SELECT COUNT(*) FROM tasks") == committed


# Budgets


def test_default_budgets():
    assert Budgets().model_dump() == {
        "max_new_papers": 25,
        "max_model_calls": 100,
        "max_seconds": 600,
        "max_cost_usd": 0.50,
    }


def assert_only_closing_actions(gateway):
    for action in VALID_ARGS:
        fn = Spy()
        if action in ("write_brief", "export_trace"):
            run(gateway, action, fn)
            assert fn.calls == 1
        else:
            with pytest.raises(BudgetExceeded):
                run(gateway, action, fn)
            assert fn.calls == 0


def test_budgets_model_calls(store, run_id, gateway):
    fn = Spy()
    for number in range(100):
        run(gateway, ("model_screen", "model_extract")[number % 2], fn)
    assert gateway.exhausted is None
    run(gateway, "fetch_records", fn)  # other reads are not model calls
    with pytest.raises(BudgetExceeded):
        run(gateway, "model_screen", fn)
    assert fn.calls == 101
    assert gateway.exhausted
    assert denied(store, run_id)[-1].action == "model_screen"
    assert_only_closing_actions(gateway)


def test_failed_model_calls_count(gateway):
    def fail():
        raise ValueError

    for _ in range(100):
        with pytest.raises(ValueError):
            run(gateway, "model_screen", fail)
    with pytest.raises(BudgetExceeded):
        run(gateway, "model_screen")


def test_budgets_new_papers(store, run_id, gateway):
    fn = Spy()
    for _ in range(25):
        run(gateway, "file_paper", fn)
    run(gateway, "create_task", fn)
    with pytest.raises(BudgetExceeded):
        run(gateway, "file_paper", fn)
    assert fn.calls == 26
    assert denied(store, run_id)[-1].action == "file_paper"
    assert_only_closing_actions(gateway)


def test_rolled_back_papers_do_not_count(gateway):
    def fail():
        raise ValueError

    def nested_then_fail():
        run(gateway, "file_paper")
        raise ValueError

    def catching():
        with pytest.raises(ValueError):
            run(gateway, "file_paper", fail)

    for _ in range(30):
        with pytest.raises(ValueError):
            run(gateway, "file_paper", fail)
        with pytest.raises(ValueError):
            run(gateway, "create_task", nested_then_fail)
        run(gateway, "create_task", catching)
    for _ in range(25):
        run(gateway, "file_paper")
    with pytest.raises(BudgetExceeded):
        run(gateway, "file_paper")


def test_nesting_cannot_pass_the_paper_limit(store, run_id, clock):
    gateway = Gateway(store, run_id, Budgets(max_new_papers=1), clock=clock)
    inner = Spy()
    with pytest.raises(BudgetExceeded):
        run(gateway, "file_paper", lambda: run(gateway, "file_paper", inner))
    assert inner.calls == 0


def test_budgets_elapsed_time(store, run_id, gateway, clock):
    fn = Spy()
    clock.now += 600
    run(gateway, "fetch_records", fn)
    clock.now += 0.001
    with pytest.raises(BudgetExceeded):
        run(gateway, "fetch_records", fn)
    assert fn.calls == 1
    assert denied(store, run_id)[-1].action == "fetch_records"
    assert_only_closing_actions(gateway)


def usage(cost):
    return SimpleNamespace(input_tokens=1, output_tokens=1, cost_usd=cost)


@pytest.mark.parametrize(
    "result",
    [
        SimpleNamespace(usage=usage(0.2)),
        (True, "relevant", usage(0.2)),
        ([], usage(0.2)),
    ],
    ids=["result.usage", "screen tuple", "extract tuple"],
)
def test_cost_is_read_from_the_result(store, run_id, gateway, result):
    assert run(gateway, "model_screen", Spy(result)) is result
    assert gateway.cost_usd == 0.2
    assert store.events(run_id)[-1].cost_usd == 0.2


def test_cost_is_read_from_the_error(store, run_id, gateway):
    class ModelOutputError(Exception):
        usage = SimpleNamespace(cost_usd=0.3)

    def fn():
        raise ModelOutputError

    for _ in range(2):
        with pytest.raises(ModelOutputError):
            run(gateway, "model_extract", fn)
    assert gateway.cost_usd == pytest.approx(0.6)
    assert store.events(run_id)[-1].cost_usd == 0.3
    with pytest.raises(BudgetExceeded):
        run(gateway, "model_extract")


def test_budgets_cost(store, run_id, gateway):
    run(gateway, "model_screen", Spy((True, "yes", usage(0.25))))
    run(gateway, "model_screen", Spy((True, "yes", usage(0.25))))
    run(gateway, "file_paper")  # exactly 0.50 is not over
    crossing = (True, "yes", usage(0.001))
    # The call that crosses the limit has been paid for, so its result is kept.
    assert run(gateway, "model_screen", Spy(crossing)) is crossing
    assert gateway.exhausted
    fn = Spy()
    with pytest.raises(BudgetExceeded):
        run(gateway, "file_paper", fn)
    assert fn.calls == 0
    assert denied(store, run_id)[-1].action == "file_paper"
    assert_only_closing_actions(gateway)


@pytest.mark.parametrize("cost", [float("nan"), float("inf"), -1.0, "0.1"])
def test_unusable_cost_exhausts_the_budget(store, run_id, gateway, cost):
    run(gateway, "model_screen", Spy(SimpleNamespace(usage=usage(cost))))
    assert gateway.cost_usd == 0
    with pytest.raises(BudgetExceeded):
        run(gateway, "model_screen")


def test_stop_beats_budget_exhaustion(store, run_id, gateway, clock):
    clock.now += 601
    store.halt()
    with pytest.raises(Stopped):
        run(gateway, "write_brief")


# Denials and rollback


def test_denial_survives_rollback(path, store, run_id, gateway):
    def writing():
        add_task(store, run_id)
        gateway.write("delete_paper", {}, Spy())

    with pytest.raises(Refused):
        run(gateway, "file_paper", writing)
    assert rows(path, "SELECT * FROM tasks") == []
    assert [(e.action, e.decision) for e in Store(path).events(run_id)] == [
        ("delete_paper", Decision.DENIED),
        ("file_paper", Decision.FAILED),
    ]


def test_denial_survives_a_later_failure(store, run_id, gateway):
    def writing():
        with pytest.raises(Refused):
            gateway.write("send_email", {}, Spy())
        run(gateway, "create_task")
        raise ValueError

    with pytest.raises(ValueError):
        run(gateway, "file_paper", writing)
    # The nested write was rolled back, so only the denial and failure remain.
    assert [(e.action, e.decision) for e in store.events(run_id)] == [
        ("send_email", Decision.DENIED),
        ("file_paper", Decision.FAILED),
    ]


def test_caught_denial_is_logged_when_the_write_commits(store, run_id, gateway):
    def writing():
        with pytest.raises(Refused):
            gateway.write("send_email", {}, Spy())

    run(gateway, "file_paper", writing)
    assert [(e.action, e.decision) for e in store.events(run_id)] == [
        ("file_paper", Decision.COMPLETED),
        ("send_email", Decision.DENIED),
    ]


# Leftover candidates


def candidate_rows(path):
    return rows(path, "SELECT key, state, attempts FROM candidates ORDER BY id")


def queue(store, *keys):
    store.queue_candidates([Candidate(key=k, source="pubmed", ref=k) for k in keys])


def use_attempts(store, number):
    """Fail the oldest candidate this many times, in earlier runs."""
    for _ in range(number):
        run_id = store.start_run()
        claimed = store.claim_next(run_id)
        store.finish_candidate(claimed.key, CandidateState.FAILED)
        store.finish_run(run_id, RunState.COMPLETED)


@pytest.mark.parametrize(
    "end, earlier, expected",
    [
        (RunState.STOPPED, 0, ("queued", 0)),
        (RunState.STOPPED, 2, ("queued", 2)),
        (RunState.BUDGET_EXHAUSTED, 0, ("queued", 0)),
        (RunState.BUDGET_EXHAUSTED, 2, ("queued", 2)),
        (RunState.INTERRUPTED, 0, ("queued", 1)),
        (RunState.INTERRUPTED, 1, ("queued", 2)),
        (RunState.INTERRUPTED, 2, ("abandoned", 3)),
        # Not named by the brief: treated like a crash.
        (RunState.FAILED, 0, ("queued", 1)),
        (RunState.FAILED, 2, ("abandoned", 3)),
        (RunState.COMPLETED, 0, ("queued", 1)),
    ],
)
def test_leftover_candidates_released(path, store, end, earlier, expected):
    queue(store, "a", "untouched")
    use_attempts(store, earlier)
    run_id = store.start_run()
    assert store.claim_next(run_id).key == "a"
    if end == RunState.STOPPED:
        store.halt()
        store.resume()
    else:
        store.finish_run(run_id, end)
    # Nothing is released until the next run starts.
    assert candidate_rows(path)[0][1] == "processing"
    second = store.start_run()
    assert candidate_rows(path) == [("a", *expected), ("untouched", "queued", 0)]
    claimed = store.claim_next(second)
    assert claimed.key == ("untouched" if expected[0] == "abandoned" else "a")


def test_release_leaves_none_processing(path, store, run_id):
    queue(store, "a", "b", "c")
    for _ in range(3):
        store.claim_next(run_id)
    store.finish_run(run_id, RunState.INTERRUPTED)
    store.start_run()
    assert [row[1] for row in candidate_rows(path)] == ["queued"] * 3


def test_refused_start_releases_nothing(path, store, run_id):
    queue(store, "a")
    store.claim_next(run_id)
    with pytest.raises(Refused):
        store.start_run()
    store.halt()
    with pytest.raises(Refused):
        store.start_run()
    assert candidate_rows(path) == [("a", "processing", 1)]


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer abc.def.ghi",
        "authorization=Basic abc.def.ghi",
        '{"x-api-key": "abc.def.ghi"}',
        "ANTHROPIC_API_KEY=abc.def.ghi",
    ],
)
def test_credential_headers_are_redacted(path, store, run_id, gateway, text):
    run(
        gateway,
        "update_candidate",
        args=VALID_ARGS["update_candidate"] | {"error": text},
    )
    stored = json.dumps(rows(path, "SELECT * FROM events"))
    assert "abc.def" not in stored
    assert "[redacted]" in stored


def test_long_field_names_are_cut_everywhere(path, store, run_id, gateway):
    name = "z" * 5000
    with pytest.raises(Refused):
        gateway.call("fetch_records", {"pmids": ["1"], name: 1}, Spy())
    assert "z" * 101 not in json.dumps(rows(path, "SELECT * FROM events"))


# Budgets belong to the run, not to one Gateway object


def test_a_second_gateway_stays_exhausted(path, store, run_id, clock):
    budgets = Budgets(max_model_calls=1)
    first = Gateway(store, run_id, budgets, clock=clock)
    run(first, "model_screen")
    with pytest.raises(BudgetExceeded):
        run(first, "model_screen")
    second = Gateway(Store(path), run_id, budgets, clock=clock)
    assert second.exhausted == first.exhausted
    assert_only_closing_actions(second)


def test_a_second_gateway_counts_earlier_model_calls(store, run_id, clock):
    budgets = Budgets(max_model_calls=3)
    first = Gateway(store, run_id, budgets, clock=clock)
    run(first, "model_screen")

    def fail():
        raise ValueError

    with pytest.raises(ValueError):
        run(first, "model_extract", fail)
    run(first, "fetch_records")
    second = Gateway(store, run_id, budgets, clock=clock)
    assert second.exhausted is None
    run(second, "model_screen")
    fn = Spy()
    with pytest.raises(BudgetExceeded):
        run(second, "model_screen", fn)
    assert fn.calls == 0


def test_a_second_gateway_counts_only_committed_papers(store, run_id, clock):
    budgets = Budgets(max_new_papers=3)
    first = Gateway(store, run_id, budgets, clock=clock)

    def fail():
        raise ValueError

    def nested_then_fail():
        run(first, "file_paper")
        raise ValueError

    run(first, "file_paper")
    run(first, "create_task", lambda: run(first, "file_paper"))
    for action, fn in (("file_paper", fail), ("create_task", nested_then_fail)):
        with pytest.raises(ValueError):
            run(first, action, fn)
    second = Gateway(store, run_id, budgets, clock=clock)
    run(second, "file_paper")
    with pytest.raises(BudgetExceeded):
        run(second, "file_paper")


def test_a_second_gateway_adds_up_earlier_cost(store, run_id, gateway, clock):
    class ModelOutputError(Exception):
        usage = SimpleNamespace(cost_usd=0.1)

    def fail():
        raise ModelOutputError

    run(gateway, "model_screen", Spy((True, "yes", usage(0.3))))
    with pytest.raises(ModelOutputError):
        run(gateway, "model_extract", fail)
    second = Gateway(store, run_id, Budgets(), clock=clock)
    assert second.cost_usd == pytest.approx(0.4)
    assert second.exhausted is None
    run(second, "model_screen", Spy((True, "yes", usage(0.2))))
    third = Gateway(store, run_id, Budgets(), clock=clock)
    assert third.exhausted
    assert_only_closing_actions(third)


def test_a_second_gateway_remembers_an_unusable_cost(store, run_id, gateway, clock):
    run(gateway, "model_screen", Spy(SimpleNamespace(usage=usage(float("nan")))))
    second = Gateway(store, run_id, Budgets(), clock=clock)
    assert second.exhausted
    assert_only_closing_actions(second)


def test_a_late_gateway_measures_time_from_the_run_start(store, run_id, clock):
    clock.now += 599
    gateway = Gateway(store, run_id, Budgets(), clock=clock)
    clock.now += 1
    run(gateway, "fetch_records")
    clock.now += 0.001
    with pytest.raises(BudgetExceeded):
        run(gateway, "fetch_records")


@pytest.mark.parametrize("age, over", [(590, False), (601, True)])
def test_default_clock_measures_from_the_run_start(path, store, run_id, age, over):
    started = datetime.now(timezone.utc) - timedelta(seconds=age)
    db = sqlite3.connect(path)
    with db:
        db.execute(
            "UPDATE runs SET started = ? WHERE id = ?", (started.isoformat(), run_id)
        )
    db.close()
    gateway = Gateway(store, run_id)
    assert bool(gateway.exhausted) == over


def test_another_runs_events_do_not_count(store, run_id, clock):
    budgets = Budgets(max_model_calls=1, max_new_papers=1)
    first = Gateway(store, run_id, budgets, clock=clock)
    run(first, "file_paper")
    run(first, "model_screen", Spy(SimpleNamespace(usage=usage(0.4))))
    with pytest.raises(BudgetExceeded):
        run(first, "model_screen")
    store.finish_run(run_id, RunState.BUDGET_EXHAUSTED)
    later = store.start_run()
    clock.now = store.run_started(later).timestamp()
    second = Gateway(store, later, budgets, clock=clock)
    assert (second.exhausted, second.cost_usd) == (None, 0)
    run(second, "file_paper")
    run(second, "model_screen")


# Final review: result summaries that say something and quote nothing

SECRET_TEXT = "Sensitivity was 87%. sk-ant-api03-AAAABBBBCCCCDDDD"


@pytest.mark.parametrize("truncated, word", [(False, "false"), (True, "true")])
def test_search_result_is_summarised(store, run_id, gateway, truncated, word):
    page = SearchPage(pmids=["1", "2"], total=2 + truncated, truncated=truncated)
    run(gateway, "search_pubmed", lambda: page)
    assert store.events(run_id)[-1].result == f"found 2, truncated {word}"


@pytest.mark.parametrize("relevant, word", [(True, "true"), (False, "false")])
def test_screening_result_is_summarised_without_the_reason(
    store, run_id, gateway, relevant, word
):
    usage = Usage(input_tokens=1, output_tokens=1, cost_usd=0.0)
    run(gateway, "model_screen", lambda: (relevant, SECRET_TEXT, usage))
    last = store.events(run_id)[-1]
    assert last.result == f"relevant {word}"
    assert "Sensitivity" not in json.dumps([e.arguments for e in store.events(run_id)])


def test_unexpected_screening_result_stays_a_type_and_count(store, run_id, gateway):
    run(gateway, "model_screen", lambda: (SECRET_TEXT, SECRET_TEXT))
    assert store.events(run_id)[-1].result == "tuple of 2"


@pytest.mark.parametrize("action", ["fetch_records", "read_drop_folder"])
def test_reads_keep_their_counts(store, run_id, gateway, action):
    run(gateway, action, lambda: [SECRET_TEXT, SECRET_TEXT, SECRET_TEXT])
    assert store.events(run_id)[-1].result == "list of 3"


# Human writes


@pytest.fixture
def human_action(monkeypatch):
    """A test-only entry on the (still empty) human allowlist."""
    monkeypatch.setitem(HUMAN_ACTIONS, "test_action", OutputFileArgs)
    return "test_action"


def test_the_human_allowlist_is_empty():
    assert list(HUMAN_ACTIONS) == ["decide_task"]


def test_human_write_refuses_unknown_action(store):
    with pytest.raises(Refused):
        human_write(store, "delete_paper", {}, lambda: None)
    assert store.events(0)[-1].decision == Decision.DENIED


@pytest.mark.parametrize("action", sorted(VALID_ARGS))
def test_human_write_refuses_every_agent_action(store, action):
    fn = Spy()
    with pytest.raises(Refused):
        human_write(store, action, VALID_ARGS[action], fn)
    assert fn.calls == 0
    assert [e.action for e in denied(store, CONTROL_RUN)] == [action]


def test_the_agent_gateway_refuses_a_human_action(store, run_id, gateway, human_action):
    for method_ in (gateway.call, gateway.write):
        with pytest.raises(Refused):
            method_(human_action, {"path": "x"}, Spy())


def test_a_human_denial_stores_no_values(store):
    with pytest.raises(Refused):
        human_write(
            store, "delete_paper", {"detail": "sk-synthetic-secret-1234"}, Spy()
        )
    [event] = store.events(CONTROL_RUN)
    assert event.actor == "human"
    assert event.arguments == {"rejected_fields": {"detail": "str"}}
    assert event.result.startswith("Refused: ")


def test_human_write_commits_with_its_event(store, run_id, human_action):
    done = human_write(
        store,
        human_action,
        {"path": "api_key=synthetic-value"},
        lambda: add_task(store, run_id),
        actor="reviewer",
    )
    assert done == 1 and store.open_task_count() == 1
    [event] = store.events(CONTROL_RUN)
    assert (event.actor, event.action, event.decision) == (
        "reviewer",
        human_action,
        Decision.COMPLETED,
    )
    assert event.arguments == {"path": "[redacted]"}
    assert event.result == "1"
    assert store.events(run_id) == []


def test_human_write_is_allowed_while_halted(store, run_id, human_action):
    store.halt()
    human_write(store, human_action, {"path": "x"}, lambda: add_task(store, run_id))
    assert store.halted() and store.open_task_count() == 1
    assert store.events(CONTROL_RUN)[-1].decision == Decision.COMPLETED


def test_human_write_refuses_bad_arguments(store, human_action):
    fn = Spy()
    with pytest.raises(Refused, match="extra_forbidden"):
        human_write(store, human_action, {"path": "x", "url": "y"}, fn)
    with pytest.raises(Refused, match="mapping"):
        human_write(store, human_action, ["x"], fn)
    assert fn.calls == 0
    assert [e.decision for e in store.events(CONTROL_RUN)] == [Decision.DENIED] * 2


def test_a_failed_human_write_leaves_only_its_failure(store, run_id, human_action):
    def fail():
        add_task(store, run_id)
        raise ValueError("synthetic failure")

    with pytest.raises(ValueError, match="synthetic"):
        human_write(store, human_action, {"path": "x"}, fail)
    assert store.open_task_count() == 0
    [event] = store.events(CONTROL_RUN)
    assert (event.decision, event.result) == (Decision.FAILED, "ValueError")


def test_human_write_refuses_an_outside_transaction(store, human_action):
    fn = Spy()
    with pytest.raises(RuntimeError):
        with store.transaction():
            human_write(store, human_action, {"path": "x"}, fn)
    assert fn.calls == 0


# --- the investigator's actions ---


@pytest.mark.parametrize(
    "change",
    [
        {"tool": "finish"},
        {"tool": "fetch_url"},
        {"url": "https://elsewhere.invalid"},
        {"pmid": "12345"},
        {"pmcid": "PMC12345"},
        {"section_id": "https://elsewhere.invalid"},
        {"section_id": "a section of text"},
        {"query": "model free text"},
        {"query_chars": 201},
        {"query_chars": -1},
        {"query_chars": "5"},
        {"content_hash": "a whole document with spaces"},
    ],
)
def test_read_tool_takes_no_url_or_other_paper(gateway, change):
    fn = Spy()
    with pytest.raises(Refused):
        run(gateway, "read_tool", fn, {**VALID_ARGS["read_tool"], **change})
    assert fn.calls == 0


def test_investigator_steps_use_the_model_budget_and_tools_do_not(store, run_id):
    gateway = Gateway(store, run_id, Budgets(max_model_calls=1))
    run(gateway, "read_tool")
    assert gateway.model_calls_left == 1
    run(gateway, "model_investigate")
    run(gateway, "read_tool")
    assert gateway.model_calls_left == 0
    assert Gateway(store, run_id, Budgets(max_model_calls=1)).model_calls_left == 0
    with pytest.raises(BudgetExceeded):
        run(gateway, "model_investigate")


def test_a_tool_result_is_only_counted_in_the_event(store, run_id, gateway):
    run(gateway, "read_tool", Spy(SECRET_TEXT))
    completed = store.events(run_id)[-1]
    assert completed.result == f"str of {len(SECRET_TEXT)} characters"


# The reserve for the retraction check of the run's own papers


@pytest.fixture
def over_budget(store, run_id, clock):
    """A used-up run that filed paper 1 itself; paper 2 is from an earlier run."""
    for number, status in ((1, "filed"), (2, "merged")):
        paper_id = store.add_paper(
            Paper(content_hash=f"synthetic-{number}", title="SYNTHETIC", text="SYNTHETIC",
                  source="drop:a.txt", verified=False, synthetic=True)
        )
        store.log_paper(paper_id, run_id, status, "")
    gateway = Gateway(store, run_id, Budgets(max_seconds=10), clock=clock)
    clock.now += 11
    return gateway


def notice(paper_id):
    return {"paper_id": paper_id, "kind": "retraction", "reference": "unstated"}


def task(paper_id, kind="retraction"):
    return {"kind": kind, "detail": "SYNTHETIC", "paper_id": paper_id, "claim_id": None}


def refused_for_budget(method, action, args):
    fn = Spy()
    with pytest.raises(BudgetExceeded):
        method(action, args, fn)
    assert fn.calls == 0


def test_without_the_reserve_a_used_up_run_checks_nothing(over_budget):
    refused_for_budget(over_budget.call, "fetch_notices", {"paper_ids": [1]})
    refused_for_budget(over_budget.write, "apply_notice", notice(1))


def test_the_reserve_covers_this_runs_papers_only(over_budget):
    over_budget.open_notice_reserve()
    refused_for_budget(over_budget.call, "fetch_notices", {"paper_ids": [1, 2]})
    refused_for_budget(over_budget.write, "apply_notice", notice(2))
    refused_for_budget(over_budget.write, "create_task", task(1))
    refused_for_budget(over_budget.call, "model_screen", VALID_ARGS["model_screen"])
    refused_for_budget(over_budget.write, "record_notice_checks", {"paper_ids": [1]})
    assert over_budget.call("fetch_notices", {"paper_ids": [1]}, Spy("ok")) == "ok"

    def apply():
        over_budget.write("create_task", task(1), Spy())
        refused = []
        for args in (task(2), task(1, "contests")):
            try:
                over_budget.write("create_task", args, Spy())
            except BudgetExceeded:
                refused.append(args)
        assert len(refused) == 2
        over_budget.write("set_claim_status", VALID_ARGS["set_claim_status"], Spy())
        return "applied"

    assert over_budget.write("apply_notice", notice(1), apply) == "applied"
    refused_for_budget(over_budget.write, "set_claim_status", VALID_ARGS["set_claim_status"])


def test_the_reserve_ends_and_cannot_be_opened_again(over_budget, clock):
    over_budget.open_notice_reserve()
    clock.now += NOTICE_RESERVE_SECONDS + 1
    over_budget.open_notice_reserve()
    refused_for_budget(over_budget.call, "fetch_notices", {"paper_ids": [1]})
    refused_for_budget(over_budget.write, "apply_notice", notice(1))


def test_a_stop_beats_the_reserve(store, run_id, over_budget):
    over_budget.open_notice_reserve()
    store.halt()
    for method, action, args in (
        (over_budget.call, "fetch_notices", {"paper_ids": [1]}),
        (over_budget.write, "apply_notice", notice(1)),
    ):
        with pytest.raises(Stopped):
            method(action, args, Spy())

