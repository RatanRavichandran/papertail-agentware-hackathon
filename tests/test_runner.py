"""The worker process, the kill switch, the scheduler and the commands.

Every claim, system and paper here is invented and labelled synthetic. The test
models in runner_helpers.py run inside the spawned worker process.
"""

import _thread
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from helpers import FakeModel, store_path
from runner_helpers import (
    CLAIM,
    harness,  # noqa: F401 - a fixture
    make_config,
    rows,
    started_calls,
    wait_for,
    wait_until_dead,
)

from evidencepulse import cli, pipeline
from evidencepulse import runner as runner_module
from evidencepulse.domain import (
    Budgets,
    Candidate,
    CandidateState,
    Decision,
    Refused,
    RunState,
)
from evidencepulse.gateway import Gateway
from evidencepulse.pipeline import Sources, run_pipeline
from evidencepulse.runner import (
    ConfigError,
    Runner,
    RunnerConfig,
    _FileLock,
    load_config,
    process_alive,
    read_api_key,
    schedule,
)
from evidencepulse.store import CONTROL_RUN, Store

ROOT = Path(__file__).resolve().parents[1]
STOP_TARGET = 2.0  # seconds: spec section 10


@pytest.fixture
def runners():
    """Runners made in a test; any worker left is stopped at the end."""
    made = []

    def make(config):
        runner = Runner(Store(config.database), config)
        made.append(runner)
        return runner

    yield make
    for runner in made:
        runner.close()


# --- the worker process ---


def test_worker_runs_in_own_process(tmp_path, runners):
    config = make_config(tmp_path)
    runner = runners(config)
    run_id = runner.trigger()
    assert runner.wait() == RunState.COMPLETED
    pid, method = (tmp_path / "worker.pid").read_text("utf-8").split()
    assert int(pid) != os.getpid()
    assert method == "spawn"
    store = Store(config.database)
    assert store.run_owner(run_id)[1] == int(pid)
    # The worker did the run's work: its paper was screened out and filed.
    assert rows(config.database, "SELECT status FROM paper_log") == [("excluded",)]
    assert not process_alive(int(pid))
    brief = config.output / f"run-{run_id}" / f"brief-run-{run_id}.md"
    assert brief.exists()
    # No lock file is left behind once the run is over.
    assert list(Path(f"{config.database}.locks").iterdir()) == []


def test_stop_mid_run(tmp_path, runners):
    config = make_config(tmp_path, "block")
    runner = runners(config)
    store = Store(config.database)
    run_id = runner.trigger()
    wait_for(lambda: started_calls(store, run_id), what="the blocking model call")
    pid = runner.worker_pid

    started = time.monotonic()
    assert runner.stop() == run_id
    elapsed = time.monotonic() - started
    assert elapsed < STOP_TARGET, f"stop took {elapsed:.2f} s"
    assert not process_alive(pid)

    assert store.run_state(run_id) == RunState.STOPPED
    assert store.halted()
    events = store.events(run_id)
    unknown = [e for e in events if e.decision == Decision.OUTCOME_UNKNOWN]
    assert [(e.action, e.arguments) for e in unknown] == [
        (c.action, c.arguments) for c in started_calls(store, run_id)
    ]
    halt = [e for e in events if e.action == "halt"]
    assert len(halt) == 1 and halt[0].actor == "human"
    control = [e for e in store.events(CONTROL_RUN) if e.action == "halt"]
    assert control[0].actor == "human" and control[0].arguments == {"stopped_run": run_id}

    # Nothing commits after the stop: no domain write, and only the stop's own
    # records follow the halt event.
    after = [e for e in events if e.seq > halt[0].seq]
    assert {e.actor for e in after} <= {"runner"}
    assert rows(config.database, "SELECT COUNT(*) FROM papers") == [(0,)]
    snapshot = rows(config.database, "SELECT COUNT(*) FROM events")
    time.sleep(1)
    assert rows(config.database, "SELECT COUNT(*) FROM events") == snapshot
    trace = config.output / f"run-{run_id}" / f"trace-run-{run_id}.jsonl"
    header = json.loads(trace.read_text("utf-8").splitlines()[0])
    assert header["state"] == "stopped" and header["synthetic"] is True


def test_stop_ends_the_workers_children_too(tmp_path, runners):
    """Like the PDF reader, a child of the worker must not outlive a stop."""
    config = make_config(tmp_path, "child")
    runner = runners(config)
    runner.trigger()
    child_file = tmp_path / "child.pid"
    wait_for(lambda: child_file.exists() and child_file.read_text("utf-8"), what="child")
    child = int(child_file.read_text("utf-8"))
    assert process_alive(child)
    started = time.monotonic()
    runner.stop()
    wait_for(lambda: not process_alive(child), timeout=STOP_TARGET, what="child to end")
    assert time.monotonic() - started < STOP_TARGET


def test_stop_beats_a_stuck_writer(tmp_path, runners):
    """A worker that holds the write lock cannot keep the stop waiting."""
    config = make_config(tmp_path, "hold_lock")
    runner = runners(config)
    store = Store(config.database)
    run_id = runner.trigger()
    wait_for((tmp_path / "lock.held").exists, what="the lock to be taken")
    pid = runner.worker_pid
    started = time.monotonic()
    assert runner.stop() == run_id
    assert time.monotonic() - started < STOP_TARGET
    assert not process_alive(pid)
    assert store.run_state(run_id) == RunState.STOPPED
    assert store.halted()


def test_crashed_worker_ends_its_run_and_the_scheduler_goes_on(tmp_path, runners):
    config = make_config(tmp_path, "crash")
    runner = runners(config)
    store = Store(config.database)
    lines = []
    assert schedule(runner, 0.1, max_runs=2, report=lines.append) == 2
    states = rows(config.database, "SELECT state FROM runs ORDER BY id")
    assert states == [("failed",), ("failed",)]
    for run_id in (1, 2):
        events = store.events(run_id)
        assert any(e.action == "worker_exit" and e.decision == Decision.FAILED for e in events)
        assert any(e.decision == Decision.OUTCOME_UNKNOWN for e in events)
    assert store.active_run() is None


def test_hung_worker_is_ended(tmp_path, runners):
    config = make_config(
        tmp_path, "block", budgets=Budgets(max_seconds=15), grace_seconds=1.0
    )
    runner = runners(config)
    store = Store(config.database)
    run_id = runner.trigger()
    pid = runner.worker_pid
    wait_for(lambda: started_calls(store, run_id), what="the blocking model call")
    started = time.monotonic()
    assert runner.wait() == RunState.FAILED
    assert time.monotonic() - started < 30
    assert not process_alive(pid)
    events = store.events(run_id)
    assert any(e.action == "worker_hung" for e in events)
    assert any(e.decision == Decision.OUTCOME_UNKNOWN for e in events)


# --- one run at a time, halt and resume ---


def write_toml(path: Path, config: RunnerConfig) -> Path:
    """A sandbox config file pointing at a test's database and folders."""
    def posix(p):
        return Path(p).as_posix()

    (path.parent / "recordings").mkdir(exist_ok=True)
    path.write_text(
        "\n".join(
            [
                'mode = "sandbox"',
                "[paths]",
                f'database = "{posix(config.database)}"',
                f'output = "{posix(config.output)}"',
                f'drop_folder = "{posix(config.drop_folder)}"',
                f'recordings = "{posix(path.parent / "recordings")}"',
                "[schedule]",
                "interval_seconds = 1",
                "[[claims]]",
                f'id = "{CLAIM.id}"',
                f'wording = "{CLAIM.wording}"',
                f'system = "{CLAIM.system}"',
                'condition = "referable_dr"',
                'setting = "primary_care"',
                'threshold = "manufacturer_default"',
                'unit = "patient"',
                "min_sensitivity = 0.85",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def run_cli(*args, timeout=60):
    environment = os.environ.copy()
    # Only src, as the README says; the spawned worker gets no PYTHONPATH help.
    environment.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, "-m", "evidencepulse.cli", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=ROOT,
        env=environment | {"PYTHONPATH": str(ROOT / "src")},
    )


def test_scheduler_respects_halt_and_single_run(tmp_path, runners):
    blocking = make_config(tmp_path, "block")
    first = runners(blocking)
    second = runners(make_config(tmp_path, "normal"))
    store = Store(blocking.database)
    run_id = first.trigger()
    wait_for(lambda: started_calls(store, run_id), what="the blocking model call")

    # A second runner, and a second process, may not start a run meanwhile,
    # and neither takes the live run for an orphan.
    with pytest.raises(Refused, match="still active"):
        second.trigger()
    assert second.recover() == []
    other = run_cli("run-now", "--mode", "sandbox", "--config",
                    str(write_toml(tmp_path / "sandbox.toml", blocking)))
    assert other.returncode == 2, other.stderr
    assert "still active" in other.stdout
    assert store.run_state(run_id) == RunState.RUNNING
    assert rows(blocking.database, "SELECT COUNT(*) FROM runs") == [(1,)]

    first.stop()
    # Halted: no run starts, manual or scheduled, until resume.
    with pytest.raises(Refused, match="halted"):
        second.trigger()
    lines = []
    assert schedule(second, 0.05, max_ticks=3, report=lines.append) == 0
    assert sum("halted" in line for line in lines) == 3
    assert rows(blocking.database, "SELECT COUNT(*) FROM runs") == [(1,)]

    second.resume()
    assert schedule(second, 0.05, max_runs=2, report=lines.append) == 2
    runs = rows(blocking.database, "SELECT id, state, started, finished FROM runs ORDER BY id")
    assert [r[1] for r in runs] == ["stopped", "completed", "completed"]
    assert runs[1][3] <= runs[2][2]  # one after the other, never together
    resumes = [e for e in store.events(CONTROL_RUN) if e.action == "resume"]
    assert resumes[0].actor == "human"


def test_halt_survives_a_restart(tmp_path, runners):
    config = make_config(tmp_path)
    runners(config).stop()
    reopened = runners(config)
    with pytest.raises(Refused, match="halted"):
        reopened.trigger()
    assert rows(config.database, "SELECT COUNT(*) FROM runs") == [(0,)]


# --- recovery ---


def test_recover_marks_interrupted(tmp_path, runners):
    config = make_config(tmp_path)
    store = Store(config.database)
    store.add_claim(CLAIM)
    # A run whose process is gone: its owner holds no lock any more.
    orphan = store.start_run(owner="0" * 32)
    store.queue_candidates([Candidate(key="drop:left", source="drop", ref="paper.txt")])
    store.claim_next(orphan)
    store.add_event(orphan, actor="agent", action="model_screen",
                    arguments={"content_hash": "x", "claim_ids": [CLAIM.id]},
                    decision=Decision.STARTED)

    runner = runners(config)
    assert runner.recover() == [orphan]
    assert store.run_state(orphan) == RunState.INTERRUPTED
    unknown = [e for e in store.events(orphan) if e.decision == Decision.OUTCOME_UNKNOWN]
    assert [e.action for e in unknown] == ["model_screen"]
    assert runner.recover() == []  # once only

    # The next run picks the unprocessed paper up.
    run_id = runner.trigger()
    assert runner.wait() == RunState.COMPLETED
    left = [c for c in store.candidates(CandidateState.QUEUED, CandidateState.PROCESSING,
                                        CandidateState.FAILED, CandidateState.DONE)
            if c.key == "drop:left"]
    assert left[0].run_id == run_id


ORPHAN_MAKER = """
import sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from runner_helpers import make_config
from evidencepulse.runner import Runner
from evidencepulse.store import Store
from pathlib import Path
config = make_config(Path(sys.argv[3]), "child")
runner = Runner(Store(config.database), config)
print(runner.trigger(), runner.worker_pid, flush=True)
time.sleep(120)
"""


def test_killed_parent_leaves_no_orphans_and_its_run_is_recovered(tmp_path, runners):
    """Ending the scheduler's process by force ends its worker and the worker's child."""
    environment = os.environ.copy()
    environment["__PYVENV_LAUNCHER__"] = sys.executable
    parent = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-c", ORPHAN_MAKER,
         str(ROOT / "src"), str(ROOT / "tests"), str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        run_id, worker = map(int, parent.stdout.readline().split())
        child_file = tmp_path / "child.pid"
        wait_for(lambda: child_file.exists() and child_file.read_text("utf-8"), what="child")
        child = int(child_file.read_text("utf-8"))
        parent.kill()
        parent.wait()
        wait_for(lambda: not process_alive(worker), timeout=STOP_TARGET, what="worker to end")
        wait_for(lambda: not process_alive(child), timeout=STOP_TARGET, what="child to end")
    finally:
        parent.kill()
    config = make_config(tmp_path)
    store = Store(config.database)
    assert store.run_state(run_id) == RunState.RUNNING  # nobody marked it
    assert runners(config).recover() == [run_id]
    assert store.run_state(run_id) == RunState.INTERRUPTED


# --- commands ---


def test_ctrl_c_stops_the_run(tmp_path, runners):
    # The time limit only keeps a broken test from hanging.
    config = make_config(tmp_path, "block", budgets=Budgets(max_seconds=60), grace_seconds=5)
    runner = runners(config)
    store = Store(config.database)

    def interrupt():
        own = Store(config.database)  # one Store per thread
        wait_for(lambda: own.active_run() and started_calls(own, own.active_run()),
                 what="the blocking model call")
        _thread.interrupt_main()

    threading.Thread(target=interrupt, daemon=True).start()
    lines = []
    assert cli.run_now(runner, report=lines.append) == 130
    assert store.run_state(1) == RunState.STOPPED
    assert store.halted()
    assert not process_alive(store.run_owner(1)[1])
    assert any("resume" in line for line in lines)


def test_cli_stop_and_resume(tmp_path):
    config = make_config(tmp_path)
    path = write_toml(tmp_path / "sandbox.toml", config)
    stopped = run_cli("stop", "--mode", "sandbox", "--config", str(path))
    assert stopped.returncode == 0, stopped.stderr
    assert "halted" in stopped.stdout.lower()
    store = Store(config.database)
    assert store.halted()
    resumed = run_cli("resume", "--mode", "sandbox", "--config", str(path))
    assert resumed.returncode == 0, resumed.stderr
    assert not store.halted()
    actions = [(e.actor, e.action) for e in store.events(CONTROL_RUN)]
    assert actions == [("human", "halt"), ("human", "resume")]


def test_cli_refuses_a_config_of_the_other_mode(tmp_path):
    path = write_toml(tmp_path / "sandbox.toml", make_config(tmp_path))
    done = run_cli("stop", "--mode", "live", "--config", str(path))
    assert done.returncode == 2
    assert "sandbox" in done.stdout


# --- sandbox and live configuration ---


def test_sandbox_demo(tmp_path, runners):
    """The committed sandbox config, fixtures and recordings, run for real."""
    config = load_config(
        ROOT / "config" / "watchlist.sandbox.toml",
        "sandbox",
        database=tmp_path / "sandbox.db",
        output=tmp_path / "out",
    )
    assert all("SYNTHETIC" in c.wording for c in config.claims)
    runner = runners(config)
    run_id = runner.trigger()
    assert runner.wait() == RunState.COMPLETED
    store = Store(config.database)
    papers = rows(
        config.database,
        "SELECT p.source, l.status FROM paper_log l JOIN papers p ON p.id = l.paper_id",
    )
    statuses = {source.removeprefix("drop:"): status for source, status in papers}
    assert statuses["hostile_instructions.md"] == "quarantined"
    outcomes = dict(rows(
        config.database,
        "SELECT p.source || ' ' || e.claim_id, e.outcome FROM evidence e"
        " JOIN results r ON r.id = e.result_id JOIN papers p ON p.id = r.paper_id",
    ))
    named = {key.split(" ")[0].removeprefix("drop:"): value for key, value in outcomes.items()}
    assert named == {
        "alpha_supporting.txt": "supporting",
        "beta_contesting.txt": "contests",
        "alpha_not_comparable.txt": "cannot_compare",
        "alpha_unit_in_full_text.txt": "supporting",
        # Found by the follow-up of the contested claim, in synthetic files.
        "sandbox:followup/999000001": "supporting",
        "sandbox:followup/999000002": "cannot_compare",
    }
    status = {c.id: c.status for c in store.claims()}
    assert status == {"SANDBOX-ALPHA-1": "supported", "SANDBOX-BETA-1": "contested"}
    folder = config.output / f"run-{run_id}"
    brief = (folder / f"brief-run-{run_id}.md").read_text("utf-8")
    assert "**Sandbox run.**" in brief and "mock" in brief
    header = json.loads((folder / f"trace-run-{run_id}.jsonl").read_text("utf-8").splitlines()[0])
    assert header["synthetic"] is True and header["model"] == "mock"
    full_text = brief.split("## Full text")[1].split("## ")[0]
    assert "alpha_unit_in_full_text.txt" in full_text
    assert "synthetic local full-text file" in full_text
    assert "list_sections, read_section s2, read_section s3, finish" in full_text
    events = store.events(run_id)
    started = [e.action for e in events if e.decision == "started"]
    assert started.count("model_investigate") == 4
    assert started.count("read_tool") == 3
    calls = sum(a.startswith("model_") for a in started)
    assert calls == 18 and started.count("model_choose_queries") == 1
    followed = brief.split("## Follow-up investigation")[1].split("\n## ")[0]
    assert "SANDBOX-BETA-1" in followed and "`all`, `validation`" in followed
    assert "synthetic local files; PubMed was not searched" in followed
    assert "`pmid:999000001`, `pmid:999000002`" in followed
    assert rows(config.database, "SELECT claim_id, tried FROM investigations") == [
        ("SANDBOX-BETA-1", '["all", "validation"]')
    ]
    # Left unresolved, with a retry scheduled: the claim is watched.
    assert rows(
        config.database,
        "SELECT state, retries, next_retry IS NOT NULL FROM investigations",
    ) == [("open", 0, 1)]
    searches = [e for e in events if e.action == "search_pubmed"]
    assert searches and all(e.arguments["local_files"] is True for e in searches)
    assert f"{calls} model calls" in runner.describe(run_id)
    assert f"Model calls: {calls};" in brief


def test_sandbox_second_run_retracts_the_contesting_paper(tmp_path, runners):
    """The synthetic notice in sandbox/notices.json appears from run 2 (ruling R4)."""
    config = load_config(
        ROOT / "config" / "watchlist.sandbox.toml",
        "sandbox",
        database=tmp_path / "sandbox.db",
        output=tmp_path / "out",
    )
    runner = runners(config)
    store = Store(config.database)

    def one_run():
        run_id = runner.trigger()
        assert runner.wait() == RunState.COMPLETED
        folder = config.output / f"run-{run_id}"
        return (folder / f"brief-run-{run_id}.md").read_text("utf-8")

    first = one_run()
    assert {c.id: c.status for c in store.claims()}["SANDBOX-BETA-1"] == "contested"
    assert not store.tasks("superseded")
    assert "Notices found: none" in first
    second = one_run()
    status = {c.id: c.status for c in store.claims()}
    # The follow-up's supporting paper is what still counts for the second claim.
    assert status == {"SANDBOX-ALPHA-1": "supported", "SANDBOX-BETA-1": "supported"}
    assert "No retry" not in second
    section = second.split("## Retraction check")[1].split("\n## ")[0]
    assert "synthetic notice" in section and "contested -> supported" in section
    assert [t["kind"] for t in store.tasks("superseded")] == ["contests"]
    retracted = [t for t in store.tasks("open") if t["kind"] == "retraction"]
    assert [t["claim_id"] for t in retracted] == ["SANDBOX-BETA-1"]
    header = json.loads(
        (config.output / "run-2" / "trace-run-2.jsonl").read_text("utf-8").splitlines()[0]
    )
    assert header["synthetic"] is True
    third = one_run()
    assert "Notices found: none" in third
    assert [c.new_status for c in store.history("SANDBOX-BETA-1")] == [
        "contested", "supported",
    ]
    # The retracted paper's investigation was closed, never retried.
    assert rows(config.database, "SELECT state, retries FROM investigations") == [
        ("resolved", 0)
    ]


def test_live_config_takes_no_notice_file(tmp_path):
    text = (ROOT / "config" / "watchlist.live.toml").read_text("utf-8")
    path = tmp_path / "config" / "watchlist.live.toml"
    path.parent.mkdir()
    path.write_text(text.replace("[paths]", '[paths]\nnotices = "x.json"'), "utf-8")
    with pytest.raises(ConfigError, match="PubMed and Crossref"):
        load_config(path, "live")


def test_sandbox_recordings_are_labelled_mock():
    files = sorted((ROOT / "sandbox" / "recordings").glob("*.json"))
    assert files
    for file in files:
        assert "MOCK" in json.loads(file.read_text("utf-8"))["label"]


def test_sandbox_claims_are_synthetic():
    sandbox = load_config(ROOT / "config" / "watchlist.sandbox.toml", "sandbox")
    live = load_config(ROOT / "config" / "watchlist.live.toml", "live")
    assert sandbox.claims and all(c.synthetic for c in sandbox.claims)
    assert live.claims and not any(c.synthetic for c in live.claims)


def test_a_plan1_database_without_synthetic_claims_is_accepted(tmp_path):
    """Ruling R1: the missing label is no difference, and nothing is rewritten."""
    config = make_config(tmp_path, claims=(CLAIM.model_copy(update={"synthetic": True}),))
    old = CLAIM.model_dump_json(exclude={"status", "synthetic"})
    with Store(config.database) as store:
        store._execute(
            "INSERT INTO claims (id, status, data) VALUES (?, ?, ?)",
            (CLAIM.id, "supported", old),
        )
        Runner(store, config)._sync_claims()
        [claim] = store.claims()
    assert (claim.status, claim.synthetic) == ("supported", False)
    assert rows(config.database, "SELECT data FROM claims") == [(old,)]


def test_a_changed_claim_is_still_refused(tmp_path):
    config = make_config(tmp_path)
    changed = CLAIM.model_copy(update={"min_sensitivity": 0.5, "synthetic": True})
    with Store(config.database) as store:
        store.add_claim(changed)
        with pytest.raises(ConfigError, match="differs"):
            Runner(store, config)._sync_claims()


def test_sandbox_and_live_use_separate_storage():
    sandbox = load_config(ROOT / "config" / "watchlist.sandbox.toml", "sandbox")
    live = load_config(ROOT / "config" / "watchlist.live.toml", "live")
    assert sandbox.database != live.database
    assert sandbox.output != live.output
    assert live.recordings is None and live.mode == "live"
    assert sandbox.fulltext == ROOT / "sandbox" / "fulltext" and live.fulltext is None


def test_live_mode_takes_no_local_full_text(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    text = (ROOT / "config" / "watchlist.live.toml").read_text("utf-8")
    path = folder / "live.toml"
    added = '[paths]' + chr(10) + 'fulltext = "sandbox/fulltext"'
    path.write_text(text.replace("[paths]", added), "utf-8")
    with pytest.raises(ConfigError, match="PubMed Central"):
        load_config(path, "live")


def test_live_watchlist_is_demo_configuration():
    live = load_config(ROOT / "config" / "watchlist.live.toml", "live")
    assert 2 <= len(live.claims) <= 3
    for claim in live.claims:
        assert "demo configuration" in claim.wording.lower()
        assert "not a clinical standard" in claim.wording.lower()


def test_a_config_must_match_its_mode():
    with pytest.raises(ConfigError, match="sandbox"):
        load_config(ROOT / "config" / "watchlist.sandbox.toml", "live")


def test_live_mode_refuses_to_start_without_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    config = load_config(
        ROOT / "config" / "watchlist.live.toml",
        "live",
        database=tmp_path / "live.db",
        output=tmp_path / "out",
        env_file=tmp_path / "missing.env",
    )
    runner = Runner(Store(config.database), config)
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        runner.trigger()
    assert rows(config.database, "SELECT COUNT(*) FROM runs") == [(0,)]


def test_read_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env = tmp_path / ".env"
    assert read_api_key(env) is None
    env.write_text('OTHER=1\nANTHROPIC_API_KEY="test-value-from-file"\n', "utf-8")
    assert read_api_key(env) == "test-value-from-file"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-value-from-environment")
    assert read_api_key(tmp_path / "missing.env") == "test-value-from-environment"
    assert read_api_key(env) == "test-value-from-file"  # .env first


# --- review round 1: no brief outlives an unfinished run; stops from elsewhere ---


def test_stop_during_the_brief_leaves_no_brief(tmp_path, runners):
    config = make_config(tmp_path, "stuck_in_brief")
    runner = runners(config)
    store = Store(config.database)
    run_id = runner.trigger()
    wait_for((tmp_path / "lock.held").exists, what="the brief to be under way")
    started = time.monotonic()
    assert runner.stop() == run_id
    assert time.monotonic() - started < STOP_TARGET
    assert store.run_state(run_id) == RunState.STOPPED
    folder = config.output / f"run-{run_id}"
    names = sorted(p.name for p in folder.iterdir())
    assert names == [f"trace-run-{run_id}.jsonl"]  # no brief, whole or partial
    assert "; brief:" not in runner.describe(run_id)


def test_stop_after_the_brief_relabels_it(tmp_path, runners):
    config = make_config(tmp_path, "stuck_in_trace")
    runner = runners(config)
    store = Store(config.database)
    run_id = runner.trigger()
    wait_for((tmp_path / "lock.held").exists, what="the trace export to be under way")
    assert runner.stop() == run_id
    assert store.run_state(run_id) == RunState.STOPPED
    folder = config.output / f"run-{run_id}"
    assert not (folder / f"brief-run-{run_id}.md").exists()
    relabelled = (folder / f"brief-run-{run_id}-not-final.md").read_text("utf-8")
    assert relabelled.startswith("**NOT FINAL.**")
    assert "Run state: stopped" in relabelled and "Run state: completed" not in relabelled
    assert list(folder.glob("*.partial")) == []
    assert "; brief:" not in runner.describe(run_id)


def test_failed_trace_export_after_the_brief(tmp_path, runners):
    config = make_config(tmp_path, "trace_fails")
    runner = runners(config)
    run_id = runner.trigger()
    assert runner.wait() == RunState.FAILED
    folder = config.output / f"run-{run_id}"
    assert not (folder / f"brief-run-{run_id}.md").exists()
    assert "Run state: failed" in (folder / f"brief-run-{run_id}-not-final.md").read_text("utf-8")
    header = json.loads((folder / f"trace-run-{run_id}.jsonl").read_text("utf-8").splitlines()[0])
    assert header["state"] == "failed"


OWNER = """
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from pathlib import Path
from runner_helpers import make_config
from evidencepulse.runner import Runner
from evidencepulse.store import Store
config = make_config(Path(sys.argv[3]), sys.argv[4])
runner = Runner(Store(config.database), config)
print(runner.trigger(), flush=True)
print(runner.wait(), flush=True)
"""


@pytest.mark.parametrize("behaviour", ["block", "hold_lock", "child"])
def test_stop_from_a_second_process(tmp_path, behaviour):
    """The owner supervises in one process; `stop` comes from another."""
    environment = os.environ.copy()
    environment["__PYVENV_LAUNCHER__"] = sys.executable
    owner = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-c", OWNER,
         str(ROOT / "src"), str(ROOT / "tests"), str(tmp_path), behaviour],
        stdout=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        run_id = int(owner.stdout.readline())
        config = make_config(tmp_path)
        store = Store(config.database)
        if behaviour == "hold_lock":
            wait_for((tmp_path / "lock.held").exists, what="the lock to be taken")
        else:
            wait_for(lambda: started_calls(store, run_id), what="the blocking model call")
        child = None
        if behaviour == "child":
            child_file = tmp_path / "child.pid"
            wait_for(lambda: child_file.exists() and child_file.read_text("utf-8"), what="child")
            child = int(child_file.read_text("utf-8"))
        worker = store.run_owner(run_id)[1]
        stopped = run_cli("stop", "--mode", "sandbox", "--config",
                          str(write_toml(tmp_path / "sandbox.toml", config)))
        final, _ = owner.communicate(timeout=30)
    finally:
        owner.kill()
    assert stopped.returncode == 0, stopped.stderr
    assert f"Run {run_id} stopped and its worker ended." in stopped.stdout
    assert final.strip() == "stopped"
    assert not process_alive(worker)
    if child is not None:
        wait_for(lambda: not process_alive(child), timeout=STOP_TARGET, what="child to end")
    assert store.run_state(run_id) == RunState.STOPPED
    assert store.halted()
    events = store.events(run_id)
    assert [e.actor for e in events if e.action == "halt"] == ["human"]
    assert not any(e.action == "worker_exit" for e in events)
    assert any(e.decision == Decision.OUTCOME_UNKNOWN for e in events)


# --- final review: a stop goes ahead when its request file cannot be written ---


def test_stop_proceeds_when_the_stop_request_cannot_be_written(
    tmp_path, runners, monkeypatch
):
    config = make_config(tmp_path, "hold_lock")
    owner = runners(config)
    other = runners(config)  # did not start the run, so it writes a stop request
    store = Store(config.database)
    run_id = owner.trigger()
    wait_for((tmp_path / "lock.held").exists, what="the lock to be taken")
    pid = owner.worker_pid
    real = Path.write_text
    refused = []

    def full_disk(self, *args, **kwargs):
        if self.name.endswith(".request"):
            refused.append(self.name)
            raise OSError("synthetic: no space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", full_disk)

    assert other.stop() == run_id

    assert refused, "the stop request was never attempted"
    assert not process_alive(pid)
    assert store.halted()
    assert store.run_state(run_id) == RunState.STOPPED
    assert [e.actor for e in store.events(run_id) if e.action == "halt"] == ["human"]


# --- the kill switch at every stage ---


@pytest.mark.parametrize("where", ["screen", "investigate", "inside_write", "before_commit"])
def test_stop_kills_worker_within_two_seconds(where, harness):
    pid = harness.start_and_wait_until(where)
    assert process_alive(pid)
    began = time.monotonic()
    harness.other_runner().stop()
    wait_until_dead(pid, timeout=STOP_TARGET)
    assert time.monotonic() - began < STOP_TARGET
    assert harness.state() == "stopped"
    assert harness.rows_committed_after_halt() == 0
    # The process that owns the run then finds it stopped and settles it.
    assert harness.owner.wait() == RunState.STOPPED
    assert harness.rows_committed_after_halt() == 0
    # No paper was filed, not even in part.
    for table in ("papers", "paper_log", "results", "evidence", "tasks"):
        assert rows(harness.config.database, f"SELECT COUNT(*) FROM {table}") == [(0,)], table
    assert not (harness.folder() / f"brief-run-{harness.run_id}.md").exists()


@pytest.mark.parametrize("where", ["screen", "investigate", "inside_write", "before_commit"])
def test_a_worker_that_outlives_the_halt_commits_nothing(where, harness):
    """The halt alone, with no process ended: the gateway holds on its own.

    A worker inside a write holds the lock, so the halt cannot be recorded until
    that write has committed; whatever follows it must be refused.
    """
    pid = harness.start_and_wait_until(where)
    with Store(harness.config.database) as halting:
        if where in ("inside_write", "before_commit"):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                halting.halt(wait=0.2, actor="human")
            harness.release.write_text("go", "utf-8")
            halting.halt(actor="human")
        else:
            halting.halt(actor="human")
            harness.release.write_text("go", "utf-8")
    wait_until_dead(pid, timeout=30.0)
    assert harness.rows_committed_after_halt() == 0
    events = harness.store.events(harness.run_id)
    halted_at = next(e.seq for e in events if e.action == "halt")
    after = [e for e in events if e.seq > halted_at and e.actor == "agent"]
    assert not any(e.decision == Decision.STARTED for e in after)
    # No brief was ever written, so none had to be relabelled.
    assert list(harness.folder().glob("brief-run-*")) == []
    # What committed before the halt stays; the second paper was never filed.
    filed = 1 if where in ("inside_write", "before_commit") else 0
    assert rows(harness.config.database, "SELECT COUNT(*) FROM papers") == [(filed,)]
    if where in ("screen", "investigate"):
        # The call that was under way is logged as it ended, then refused.
        assert [e.decision for e in after] == [Decision.COMPLETED, Decision.DENIED]


def test_stop_while_the_worker_starts(tmp_path, runners):
    """From elsewhere, before the worker has taken its lock; no one supervises."""
    config = make_config(tmp_path, "block")
    owner = runners(config)
    run_id = owner.trigger()
    pid = owner.worker_pid
    began = time.monotonic()
    assert runners(config).stop() == run_id
    # When stop returns, the worker it says it ended is gone.
    assert not process_alive(pid)
    assert time.monotonic() - began < STOP_TARGET
    assert owner.wait() == RunState.STOPPED
    assert started_calls(Store(config.database), run_id) == []


@pytest.mark.parametrize(
    "where, action",
    [
        ("screen", "model_screen"),
        ("investigate", "model_investigate"),
        ("read_tool", "read_tool"),
    ],
)
def test_inflight_call_is_logged_outcome_unknown(where, action, harness):
    harness.start_and_wait_until(where)
    harness.other_runner().stop()
    assert harness.owner.wait() == RunState.STOPPED
    events = harness.store.events(harness.run_id)
    [started] = [e for e in events if e.action == action and e.decision == Decision.STARTED]
    [unknown] = [e for e in events if e.decision == Decision.OUTCOME_UNKNOWN]
    assert (unknown.action, unknown.arguments) == (action, started.arguments)
    assert f"event {started.seq} " in unknown.result
    assert not any(
        e.action == action and e.decision in (Decision.COMPLETED, Decision.FAILED)
        for e in events
    )
    # Sandbox mode makes no network requests, and the log does not suggest one.
    assert "remote" not in unknown.result
    line = harness.owner.describe(harness.run_id)
    calls = sum(
        e.action.startswith("model_") and e.decision == Decision.STARTED for e in events
    )
    assert f"{calls} model calls" in line and "1 calls with outcome unknown" in line
    assert "; brief:" not in line
    trace = harness.folder() / f"trace-run-{harness.run_id}.jsonl"
    header, *logged = map(json.loads, trace.read_text("utf-8").splitlines())
    assert header["state"] == "stopped" and header["partial"] is True
    assert [e["action"] for e in logged if e["decision"] == "outcome_unknown"] == [action]


@pytest.mark.parametrize(
    "mode, action, remote",
    [
        ("live", "model_investigate", True),
        ("live", "fetch_fulltext", True),
        ("live", "read_tool", False),
        ("live", "read_drop_folder", False),
        ("sandbox", "model_investigate", False),
    ],
)
def test_outcome_unknown_speaks_of_a_remote_request_only_if_one_is_possible(
    tmp_path, runners, mode, action, remote
):
    config = make_config(tmp_path, mode=mode)
    store = Store(config.database)
    run_id = store.start_run(owner="0" * 32)
    store.add_event(run_id, actor="agent", action=action, arguments={},
                    decision=Decision.STARTED)
    assert runners(config).recover() == [run_id]
    [unknown] = [e for e in store.events(run_id) if e.decision == Decision.OUTCOME_UNKNOWN]
    assert ("a remote request may or may not have been made" in unknown.result) is remote


def test_halt_after_trace_export_leaves_no_completed_brief(store, tmp_path):
    """A direct run_pipeline, with no Runner to tidy up after it."""

    class HaltAfterTrace(Gateway):
        def write(self, action, args, fn):
            result = super().write(action, args, fn)
            if action == "export_trace":
                with Store(store_path(store)) as other:
                    other.halt(actor="human")
            return result

    run_id = store.start_run()
    out = tmp_path / "out"
    summary = run_pipeline(
        run_id, store, HaltAfterTrace(store, run_id), Sources(), FakeModel(), "sandbox",
        output_dir=out,
    )
    assert summary.state == RunState.STOPPED == store.run_state(run_id)
    assert summary.end_reason == f"run {run_id} is stopped"
    assert summary.partial is True
    assert not (out / f"brief-run-{run_id}.md").exists()
    assert summary.brief_path == str(out / f"brief-run-{run_id}-not-final.md")
    brief = (out / f"brief-run-{run_id}-not-final.md").read_text("utf-8")
    assert brief.startswith("**NOT FINAL.**")
    assert "Run state: stopped" in brief and "Run state: completed" not in brief
    trace = out / f"trace-run-{run_id}.jsonl"
    header, *logged = map(json.loads, trace.read_text("utf-8").splitlines())
    assert header["state"] == "stopped" and header["partial"] is True
    assert header["end_reason"] == summary.end_reason
    assert "halt" in [e["action"] for e in logged]


@pytest.mark.parametrize("broken", ["retract_brief", "export_trace"])
def test_a_stopped_run_stays_stopped_if_its_files_cannot_be_corrected(
    store, tmp_path, monkeypatch, broken
):
    def full_disk(*args, **kwargs):
        raise OSError("synthetic: no space left on device")

    class HaltAfterTrace(Gateway):
        def write(self, action, args, fn):
            result = super().write(action, args, fn)
            if action == "export_trace":
                with Store(store_path(store)) as other:
                    other.halt(actor="human")
                monkeypatch.setattr(pipeline, broken, full_disk)
            return result

    run_id = store.start_run()
    out = tmp_path / "out"
    summary = run_pipeline(
        run_id, store, HaltAfterTrace(store, run_id), Sources(), FakeModel(), "sandbox",
        output_dir=out,
    )
    assert summary.state == RunState.STOPPED == store.run_state(run_id)
    assert "could not be corrected (OSError)" in summary.end_reason
    # The path names the brief there is, whichever that is.
    name = "brief-run-{}.md" if broken == "retract_brief" else "brief-run-{}-not-final.md"
    assert summary.brief_path == str(out / name.format(run_id))
    assert Path(summary.brief_path).exists()
    assert Path(summary.trace_path).exists()


def test_a_stop_at_a_write_names_no_file_that_is_not_there(store, tmp_path):
    class HaltBeforeBrief(Gateway):
        def write(self, action, args, fn):
            if action == "write_brief":
                with Store(store_path(store)) as other:
                    other.halt(actor="human")
            return super().write(action, args, fn)

    run_id = store.start_run()
    summary = run_pipeline(
        run_id, store, HaltBeforeBrief(store, run_id), Sources(), FakeModel(), "sandbox",
        output_dir=tmp_path / "out",
    )
    assert summary.state == RunState.STOPPED
    assert summary.brief_path is None and summary.trace_path is None


# --- a stop before the worker's process ID is stored ---


def test_stop_before_the_worker_pid_is_stored(tmp_path, runners, monkeypatch):
    config = make_config(tmp_path, "block")
    owner = runners(config)
    reached = threading.Event()
    seen: dict = {}
    real = Store.set_worker_pid

    def held_back(store, run_id, pid):
        seen["pid"] = pid
        reached.set()
        time.sleep(0.4)  # the window, widened
        real(store, run_id, pid)
        time.sleep(0.4)  # and the owner is slow to go on

    def stop_from_elsewhere():
        assert reached.wait(30)
        with Store(config.database) as own:  # one Store per thread
            other = Runner(own, config)
            began = time.monotonic()
            seen["stopped"] = other.stop()
            seen["alive"] = process_alive(seen["pid"])
            seen["elapsed"] = time.monotonic() - began
            seen["confirmed"] = other.worker_confirmed_ended

    monkeypatch.setattr(Store, "set_worker_pid", held_back)
    stopper = threading.Thread(target=stop_from_elsewhere, daemon=True)
    stopper.start()
    run_id = owner.trigger()
    stopper.join(30)
    assert seen["stopped"] == run_id
    assert seen["alive"] is False
    assert seen["elapsed"] < STOP_TARGET
    assert seen["confirmed"] is True
    assert owner.wait() == RunState.STOPPED
    assert started_calls(Store(config.database), run_id) == []


def test_a_worker_is_not_released_into_a_stopped_run(tmp_path, runners, monkeypatch):
    """The halt alone, before the PID is stored: the owner ends the worker itself."""
    config = make_config(tmp_path, "block")
    owner = runners(config)
    real = Store.set_worker_pid

    def halted_first(store, run_id, pid):
        with Store(config.database) as other:
            other.halt(actor="human")
        real(store, run_id, pid)

    monkeypatch.setattr(Store, "set_worker_pid", halted_first)
    run_id = owner.trigger()
    pid = owner.worker_pid
    assert not process_alive(pid)  # before anyone waits for it
    assert not (tmp_path / "worker.pid").exists()  # it never began the run's work
    [start] = [e for e in Store(config.database).events(run_id) if e.action == "start_worker"]
    assert "not released" in start.result
    assert owner.wait() == RunState.STOPPED


# --- what `stop` says about the worker ---


def test_cli_stop_says_the_worker_ended_once_it_has(harness):
    pid = harness.start_and_wait_until("screen")
    lines = []
    assert cli.stop(harness.other_runner(), report=lines.append) == 0
    assert not process_alive(pid)
    assert f"Run {harness.run_id} stopped and its worker ended." in lines[0]
    assert "could not be confirmed" not in lines[0]


def test_cli_stop_does_not_claim_an_end_it_cannot_confirm(harness, monkeypatch):
    pid = harness.start_and_wait_until("screen")
    monkeypatch.setattr(runner_module, "_kill_pid", lambda pid: None)  # it fails
    other = harness.other_runner()
    lines = []
    assert cli.stop(other, report=lines.append) == 0
    assert process_alive(pid)
    assert other.worker_confirmed_ended is False
    assert harness.state() == "stopped" and harness.store.halted()
    assert (
        f"Run {harness.run_id} stopped, but its worker could not be confirmed ended."
        in lines[0]
    )
    assert "worker ended." not in lines[0]


def test_cli_stop_of_a_run_with_no_known_worker(tmp_path, runners):
    config = make_config(tmp_path)
    run_id = Store(config.database).start_run()  # no owner, so no process to check
    lines = []
    assert cli.stop(runners(config), report=lines.append) == 0
    assert f"Run {run_id} stopped, but its worker could not be confirmed" in lines[0]


def test_no_run_starts_while_halted_after_restart(harness, tmp_path):
    harness.start_and_wait_until("screen")
    harness.other_runner().stop()
    harness.owner.close()  # the process that ran it is done with it

    restarted = harness.other_runner()
    assert restarted.recover() == []
    with pytest.raises(Refused, match="halted"):
        restarted.trigger()
    lines = []
    assert schedule(restarted, 0.05, max_ticks=2, report=lines.append) == 0
    assert sum("halted" in line for line in lines) == 2
    # A new process, which has only what is on disk, refuses too.
    again = run_cli("run-now", "--mode", "sandbox", "--config",
                    str(write_toml(tmp_path / "sandbox.toml", harness.config)))
    assert again.returncode == 2, again.stderr
    assert "halted" in again.stdout
    assert rows(harness.config.database, "SELECT state FROM runs") == [("stopped",)]
    assert harness.rows_committed_after_halt() == 0


IDLE_OWNER = """
import sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from pathlib import Path
from runner_helpers import make_config
from evidencepulse.runner import Runner
from evidencepulse.store import Store
config = make_config(Path(sys.argv[3]), "block")
runner = Runner(Store(config.database), config)
print(runner.trigger(), runner.worker_pid, flush=True)
time.sleep(120)
"""


@contextlib.contextmanager
def idle_owner(tmp_path):
    """A process that owns a blocked run and does not supervise it.

    Yields it with the run's ID and the worker's PID, once the call is under way.
    It is killed on leaving.
    """
    environment = os.environ.copy()
    environment["__PYVENV_LAUNCHER__"] = sys.executable
    owner = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-c", IDLE_OWNER,
         str(ROOT / "src"), str(ROOT / "tests"), str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        run_id, worker = map(int, owner.stdout.readline().split())
        store = Store(make_config(tmp_path).database)
        wait_for(lambda: started_calls(store, run_id), what="the blocking model call")
        yield owner, run_id, worker
    finally:
        owner.kill()
        owner.wait()


def test_stale_lock_files_are_removed_at_start(tmp_path, runners):
    with idle_owner(tmp_path) as (_, orphan, worker):
        pass  # killed by force: it removes none of its files
    wait_until_dead(worker, timeout=STOP_TARGET)
    config = make_config(tmp_path)
    locks = Path(f"{config.database}.locks")
    assert len(list(locks.iterdir())) == 2  # the dead owner's and its worker's
    hour_ago = time.time() - 2 * 3600

    def left(name, age=hour_ago):
        path = locks / name
        path.write_text("human", "utf-8")
        os.utime(path, (age, age))
        return path

    # Left by processes that died before their run was recorded.
    left(f"owner-{'a' * 32}.lock")
    left(f"stop-{'a' * 32}.request")
    # Perhaps being taken right now: too new to judge.
    new = left(f"owner-{'b' * 32}.lock", time.time())
    unrelated = left("notes.txt")
    # Old, but held by a live process.
    held = _FileLock(locks / f"owner-{'c' * 32}.lock")
    assert held.acquire()
    os.utime(held.path, (hour_ago, hour_ago))
    kept = sorted([new.name, unrelated.name, held.path.name])
    try:
        runner = runners(config)
        runner.trigger()
        assert runner.wait() == RunState.COMPLETED
        assert sorted(p.name for p in locks.iterdir()) == kept
    finally:
        held.release()
    assert Store(config.database).run_state(orphan) == RunState.INTERRUPTED


def test_a_stop_is_settled_at_the_next_start_if_the_owner_died(tmp_path, runners):
    """Stop leaves a live owner to log its calls. The owner may die before it does."""
    config = make_config(tmp_path)

    def unknown(run_id):
        events = Store(config.database).events(run_id)
        return [e.action for e in events if e.decision == Decision.OUTCOME_UNKNOWN]

    with idle_owner(tmp_path) as (_, run_id, worker):
        runners(config).stop()
        wait_until_dead(worker, timeout=STOP_TARGET)
        assert runners(config).recover() == [] and unknown(run_id) == []  # it lives
    assert runners(config).recover() == []
    assert unknown(run_id) == ["model_screen"]
    assert Store(config.database).run_state(run_id) == RunState.STOPPED
    trace = config.output / f"run-{run_id}" / f"trace-run-{run_id}.jsonl"
    assert "outcome_unknown" in trace.read_text("utf-8")
    assert list(Path(f"{config.database}.locks").iterdir()) == []
    runners(config).recover()
    assert unknown(run_id) == ["model_screen"]  # once only
