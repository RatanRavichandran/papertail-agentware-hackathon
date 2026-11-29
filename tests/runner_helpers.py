"""Test models and the harness for runner tests.

The models run inside the spawned worker process.

`make_model(config)` builds one from `config.model_options`:

- behaviour: "normal" (screens every paper out), "block" (screen never
  returns), "crash" (the worker process exits at once), "hold_lock" (screen
  takes the database write lock and never lets go), "child" (screen starts a
  child process, then blocks).
- pid_file: the worker writes its process ID and start method here.
- child_pid_file: for "child", the child's process ID is written here.
- lock_file: for "hold_lock", written once the lock is held.
- "stuck_in_brief", "stuck_in_trace", "trace_fails": the paper is screened out
  as in "normal", and the run's output writing misbehaves (see _patch_outputs).
- hang: where the worker gets stuck: "screen", "investigate" (the model's
  first step while it reads full text), "read_tool" (that step's tool),
  "inside_write" (file_paper has written some of its rows) or "before_commit"
  (file_paper has written all of them and is about to commit).
- reached_file: written once the worker is stuck.
- release_file: if this file appears, the stuck worker carries on.

`Harness` (fixture `harness`) starts such a run and measures what a stop leaves.

Every name and paper here is invented and labelled synthetic.
"""

import multiprocessing
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from evidencepulse.domain import (
    Claim,
    Condition,
    Decision,
    Setting,
    Step,
    Unit,
    Usage,
)
from evidencepulse.intake import content_hash
from evidencepulse.runner import Runner, RunnerConfig, process_alive
from evidencepulse.store import Store

NO_COST = Usage(input_tokens=1, output_tokens=1, cost_usd=0.0)
SYSTEM = "Synthetica-Runner"
CLAIM = Claim(
    id="SYNTH-RUN-1",
    wording="SYNTHETIC TEST CLAIM about an invented system.",
    system=SYSTEM,
    condition=Condition.REFERABLE_DR,
    setting=Setting.PRIMARY_CARE,
    threshold="manufacturer_default",
    unit=Unit.PATIENT,
    min_sensitivity=0.85,
)
PAPER = f"SYNTHETIC TEST FIXTURE\nInvented data, not a real study. {SYSTEM} was evaluated.\n"
FULL_TEXT = (
    "<pmc-articleset><article><body><sec><title>Methods</title>"
    "<p>SYNTHETIC TEST FIXTURE. Invented full text, not a real study.</p>"
    "</sec></body></article></pmc-articleset>"
)
HANG_POINTS = ("screen", "investigate", "read_tool", "inside_write", "before_commit")
# Every table that holds what a run found or decided.
DOMAIN_TABLES = (
    "claims", "claim_history", "papers", "results", "evidence", "tasks",
    "candidates", "watermarks", "paper_log", "investigations",
)


def _forever():
    while True:
        time.sleep(0.05)


def _stick(options):
    """Say where the worker is, then stay there until released, if ever."""
    Path(options["reached_file"]).write_text("reached", "utf-8")
    release = options.get("release_file")
    while not (release and Path(release).exists()):
        time.sleep(0.02)


class HelperModel:
    label = "mock"

    def __init__(self, config):
        self.options = dict(config.model_options)
        self.database = config.database
        self.max_seconds = 60.0

    def screen(self, text, claims):
        behaviour = self.options.get("behaviour", "normal")
        if behaviour == "block":
            _forever()
        if behaviour == "crash":
            os._exit(3)
        if behaviour == "hold_lock":
            db = sqlite3.connect(self.database, isolation_level=None)
            db.execute("BEGIN IMMEDIATE")
            Path(self.options["lock_file"]).write_text("held", "utf-8")
            _forever()
        if behaviour == "child":
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(120)"]
            )
            Path(self.options["child_pid_file"]).write_text(str(child.pid), "utf-8")
            _forever()
        hang = self.options.get("hang")
        if hang == "screen":
            _stick(self.options)
        # To be read further, a paper has to be screened in.
        if hang in ("investigate", "read_tool"):
            return True, "MOCK test answer: screened in", NO_COST
        return False, "MOCK test answer: screened out", NO_COST

    def extract(self, text, claims):
        return [], NO_COST  # nothing found: the full text is read next

    def investigate(self, text, claims, transcript):
        if self.options.get("hang") == "investigate":
            _stick(self.options)
        if '"call"' in transcript:
            return Step(tool="finish"), NO_COST
        return Step(tool="list_sections"), NO_COST


def _patch_outputs(behaviour, lock_file):
    """Make the worker's brief or trace export get stuck or fail.

    Both run inside a gateway write, so a stuck one holds the write lock.
    - stuck_in_brief: half a brief is in its temporary file, then it blocks.
    - stuck_in_trace: the brief is written; the trace export blocks.
    - trace_fails: the brief is written; the trace export raises OSError.
    """
    from evidencepulse import pipeline

    def stuck_brief(summary, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(f"{path}.partial").write_text("# EvidencePulse reading brief, half", "utf-8")
        Path(lock_file).write_text("held", "utf-8")
        _forever()

    def stuck_trace(*args, **kwargs):
        Path(lock_file).write_text("held", "utf-8")
        _forever()

    def failing_trace(*args, **kwargs):
        raise OSError("synthetic disk failure")

    if behaviour == "stuck_in_brief":
        pipeline.write_brief = stuck_brief
    elif behaviour == "stuck_in_trace":
        pipeline.export_trace = stuck_trace
    elif behaviour == "trace_fails":
        pipeline.export_trace = failing_trace


def _patch_stages(options):
    """Make the worker stick at a point outside the model's answers."""
    hang = options.get("hang")
    if hang == "read_tool":
        from evidencepulse import investigate

        run_tool = investigate._run_tool

        def stuck_tool(*args):
            _stick(options)
            return run_tool(*args)

        investigate._run_tool = stuck_tool
    if hang not in ("inside_write", "before_commit"):
        return
    log_paper, execute = Store.log_paper, Store._execute

    def logging(store, *args, **kwargs):
        log_paper(store, *args, **kwargs)  # the paper and its log are written
        if hang == "inside_write":
            _stick(options)
        else:
            store.filing = True

    def executing(store, sql, *args):
        if sql == "COMMIT" and getattr(store, "filing", False):
            store.filing = False
            _stick(options)
        return execute(store, sql, *args)

    Store.log_paper, Store._execute = logging, executing


def make_model(config):
    _patch_stages(config.model_options)
    _patch_outputs(config.model_options.get("behaviour"), config.model_options.get("lock_file"))
    pid_file = config.model_options.get("pid_file")
    if pid_file:
        method = multiprocessing.get_start_method()
        Path(pid_file).write_text(f"{os.getpid()} {method}", "utf-8")
    return HelperModel(config)


# --- for the tests, run in the test process ---


def make_config(tmp_path, behaviour="normal", **changes) -> RunnerConfig:
    drop = tmp_path / "drop"
    drop.mkdir(exist_ok=True)
    (drop / "paper.txt").write_text(PAPER, encoding="utf-8", newline="\n")
    options = {
        "behaviour": behaviour,
        "pid_file": str(tmp_path / "worker.pid"),
        "child_pid_file": str(tmp_path / "child.pid"),
        "lock_file": str(tmp_path / "lock.held"),
    }
    values = dict(
        mode="sandbox",
        database=tmp_path / "ep.db",
        output=tmp_path / "out",
        drop_folder=drop,
        recordings=None,
        claims=(CLAIM,),
        model_factory="runner_helpers:make_model",
        model_options=options,
    )
    values |= changes
    return RunnerConfig(**values)


def wait_for(condition, timeout=60.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def wait_until_dead(pid, timeout):
    wait_for(lambda: not process_alive(pid), timeout=timeout, what=f"process {pid} to end")


def started_calls(store, run_id, action="model_screen"):
    return [
        e for e in store.events(run_id) if e.action == action and e.decision == Decision.STARTED
    ]


def rows(path, sql, params=()):
    db = sqlite3.connect(path)
    try:
        return db.execute(sql, params).fetchall()
    finally:
        db.close()


def _watch_writes_after_halt(path):
    """Record every domain row written while the system is halted.

    The triggers run in whichever process writes, and what they record commits or
    rolls back with the write they watch.
    """
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE after_halt (what TEXT NOT NULL)")
        for table in DOMAIN_TABLES:
            for verb in ("INSERT", "UPDATE", "DELETE"):
                db.execute(
                    f"CREATE TRIGGER watch_{table}_{verb} AFTER {verb} ON {table} "
                    "WHEN EXISTS (SELECT 1 FROM halt) "
                    f"BEGIN INSERT INTO after_halt VALUES ('{verb} {table}'); END"
                )
        db.commit()
    finally:
        db.close()


class Harness:
    """A run of two papers stuck at a chosen point of the first.

    It measures what a stop leaves behind.
    """

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.reached = tmp_path / "reached"
        self.release = tmp_path / "release"
        self.config = None
        self.run_id = None
        self.pid = None
        self.owner = None
        self.store = None
        self._runners = []

    def start_and_wait_until(self, where) -> int:
        """Start a run, wait until its worker is stuck there, return its PID."""
        assert where in HANG_POINTS, where
        full_text = self.tmp_path / "fulltext"
        full_text.mkdir()
        (full_text / f"{content_hash(PAPER)}.xml").write_text(FULL_TEXT, "utf-8")
        config = make_config(self.tmp_path, fulltext=full_text)
        # A second paper, so that work is left after the point the worker is at.
        second = config.drop_folder / "second.txt"
        second.write_text(PAPER + "A second invented paper.\n", "utf-8", newline="\n")
        config.model_options.update(
            hang=where, reached_file=str(self.reached), release_file=str(self.release)
        )
        self.config = config
        self.store = Store(config.database)
        _watch_writes_after_halt(config.database)
        self.owner = self.other_runner()
        self.run_id = self.owner.trigger()
        self.pid = self.owner.worker_pid
        wait_for(self.reached.exists, what=f"the worker to reach {where}")
        return self.pid

    def other_runner(self) -> Runner:
        """Another Runner on the same database, as a separate command would have."""
        runner = Runner(Store(self.config.database), self.config)
        self._runners.append(runner)
        return runner

    def state(self) -> str:
        return self.store.run_state(self.run_id)

    def rows_committed_after_halt(self) -> int:
        assert self.store.halted()
        return len(rows(self.config.database, "SELECT what FROM after_halt"))

    def folder(self) -> Path:
        return self.config.output / f"run-{self.run_id}"

    def close(self):
        """End every worker this harness started."""
        for runner in self._runners:
            runner.close()
        if self.pid is not None:
            wait_until_dead(self.pid, timeout=10.0)


@pytest.fixture
def harness(tmp_path):
    made = Harness(tmp_path)
    yield made
    made.close()
