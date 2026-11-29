"""SQLite schema, transactions and queries."""

import json
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from evidencepulse.domain import (
    Candidate,
    CandidateState,
    Claim,
    ClaimStatus,
    Decision,
    Event,
    Evidence,
    EvidenceChange,
    HistoryEntry,
    Outcome,
    Paper,
    Refused,
    Result,
    RunState,
    TaskKind,
)

MAX_ATTEMPTS = 3
MAX_RETRIES = 2  # of an unresolved investigation (spec 7a)
# Events about the whole system, such as halt and resume, use this run ID.
# Real runs start at 1.
CONTROL_RUN = 0
# The event a new run gets for each candidate abandoned as it started.
ABANDON_ACTION = "abandon_candidate"
# How long halt() keeps trying for the write lock, unless told otherwise.
HALT_WAIT_SECONDS = 30.0
_HALT_POLL_SECONDS = 0.0005
# Pause after each transaction so a waiting halt() can take the lock. SQLite's
# lock is not a queue: a writer that begins again at once can shut others out.
# Must stay longer than the halt poll.
_WRITER_PAUSE_SECONDS = 0.003
# How long every other statement waits for a lock.
_BUSY_SECONDS = 30.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    data TEXT NOT NULL              -- Claim as JSON, without status
);
CREATE TABLE IF NOT EXISTS claim_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id TEXT NOT NULL REFERENCES claims(id),
    old_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    reason TEXT NOT NULL,
    run_id INTEGER NOT NULL,
    time TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS claim_history_no_update
BEFORE UPDATE ON claim_history
BEGIN SELECT RAISE(ABORT, 'claim_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS claim_history_no_delete
BEFORE DELETE ON claim_history
BEGIN SELECT RAISE(ABORT, 'claim_history is append-only'); END;
-- REPLACE removes the old row without firing the delete trigger.
CREATE TRIGGER IF NOT EXISTS claim_history_no_replace
BEFORE INSERT ON claim_history
WHEN EXISTS (SELECT 1 FROM claim_history WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'claim_history is append-only'); END;
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pmid TEXT,
    doi TEXT COLLATE NOCASE,
    content_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    verified INTEGER NOT NULL,
    synthetic INTEGER NOT NULL,
    pmcid TEXT
);
CREATE INDEX IF NOT EXISTS papers_pmid ON papers(pmid);
CREATE INDEX IF NOT EXISTS papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS papers_content_hash ON papers(content_hash);
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    data TEXT NOT NULL              -- Result as JSON
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id TEXT NOT NULL REFERENCES claims(id),
    result_id INTEGER NOT NULL REFERENCES results(id),
    outcome TEXT NOT NULL,
    proposed_outcome TEXT,
    verified INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    run_id INTEGER NOT NULL,
    paper_id INTEGER REFERENCES papers(id),
    claim_id TEXT REFERENCES claims(id),
    state TEXT NOT NULL DEFAULT 'open',
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,   -- queue age
    key TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    ref TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    run_id INTEGER
);
CREATE TABLE IF NOT EXISTS paper_log (   -- what each run decided about a paper
    -- id > 0: an unassigned id reads as -1 in the BEFORE INSERT trigger.
    id INTEGER PRIMARY KEY AUTOINCREMENT CHECK (id > 0),
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    run_id INTEGER NOT NULL,
    status TEXT NOT NULL,   -- filed, excluded, quarantined, replaced, merged,
                            -- retracted, corrected
    reason TEXT NOT NULL,
    model TEXT NOT NULL,            -- label of the model that read it, or ''
    time TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS paper_log_no_update
BEFORE UPDATE ON paper_log
BEGIN SELECT RAISE(ABORT, 'paper_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS paper_log_no_delete
BEFORE DELETE ON paper_log
BEGIN SELECT RAISE(ABORT, 'paper_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS paper_log_no_replace
BEFORE INSERT ON paper_log
WHEN EXISTS (SELECT 1 FROM paper_log WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'paper_log is append-only'); END;
CREATE TABLE IF NOT EXISTS notice_checks (   -- when a paper was last asked about
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id),
    run_id INTEGER NOT NULL         -- the last run whose sources were asked
);
CREATE TABLE IF NOT EXISTS investigations (   -- follow-up searches made
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id TEXT NOT NULL REFERENCES claims(id),
    paper_id INTEGER NOT NULL REFERENCES papers(id),  -- whose result started it
    run_id INTEGER NOT NULL,
    tried TEXT NOT NULL,            -- JSON list of the query IDs that ran
    state TEXT NOT NULL,            -- pending (no search ran), open, resolved
                                    -- or exhausted (no retry left)
    retries INTEGER NOT NULL DEFAULT 0,
    next_retry TEXT,                -- null: no retry is scheduled
    -- search: a challenged claim. fulltext: a paper that cannot be compared
    -- with the claim because its full text was not read.
    kind TEXT NOT NULL DEFAULT 'search'
);
CREATE TABLE IF NOT EXISTS watermarks (
    system TEXT PRIMARY KEY,
    time TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    state TEXT NOT NULL,
    started TEXT NOT NULL,
    finished TEXT
);
CREATE TABLE IF NOT EXISTS run_owners (   -- which process started a run
    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
    token TEXT NOT NULL,            -- names the owner's and worker's lock files
    worker_pid INTEGER
);
CREATE TABLE IF NOT EXISTS halt (   -- a row here means halted
    id INTEGER PRIMARY KEY CHECK (id = 1),
    time TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    -- id > 0: an unassigned id reads as -1 in the BEFORE INSERT trigger.
    id INTEGER PRIMARY KEY AUTOINCREMENT CHECK (id > 0),
    run_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    time TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    arguments TEXT NOT NULL,        -- JSON object
    decision TEXT NOT NULL,
    result TEXT NOT NULL,
    cost_usd REAL NOT NULL,
    UNIQUE (run_id, seq)
);
CREATE TRIGGER IF NOT EXISTS events_no_update
BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete
BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_replace
BEFORE INSERT ON events
WHEN EXISTS (
    SELECT 1 FROM events
    WHERE id = NEW.id OR (run_id = NEW.run_id AND seq = NEW.seq)
)
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
"""

_CANDIDATE_COLUMNS = "key, source, ref, state, attempts, last_error, run_id"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _link(row: sqlite3.Row) -> tuple[Evidence, Outcome | None, Result]:
    """An evidence row joined with its result."""
    link = Evidence(
        outcome=row["outcome"], verified=row["verified"], active=row["active"]
    )
    proposed = row["proposed_outcome"]
    return (
        link,
        None if proposed is None else Outcome(proposed),
        Result.model_validate_json(row["data"]),
    )


class Store:
    """One SQLite connection. Use a separate Store in each thread and process.

    With `same_thread=False` other threads may use it too: the caller must then
    see to it that only one uses it at a time.
    """

    def __init__(self, path: str | Path, *, same_thread: bool = True):
        # isolation_level=None: transactions are only the ones opened here.
        self._db = sqlite3.connect(
            path,
            timeout=_BUSY_SECONDS,
            isolation_level=None,
            check_same_thread=same_thread,
        )
        self._db.row_factory = sqlite3.Row
        # Write-ahead log: readers never block the writer, nor it them.
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)
        self._in_block = False  # inside an outermost transaction() block
        self._migrate()

    def close(self) -> None:
        """Close the connection. The store cannot be used afterwards."""
        self._db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *error: object) -> None:
        self.close()

    def _migrate(self) -> None:
        """Add the columns that a database made by an earlier version lacks."""

        added = (
            ("papers", "pmcid", "TEXT"),
            ("investigations", "kind", "TEXT NOT NULL DEFAULT 'search'"),
        )

        def missing(table: str, name: str) -> bool:
            columns = self._execute(f"PRAGMA table_info({table})").fetchall()
            return all(column["name"] != name for column in columns)

        for table, name, definition in added:
            if not missing(table, name):
                continue  # the usual case: no write lock is needed
            with self.transaction():
                if missing(table, name):  # another process may just have added it
                    self._execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                    )

    def _execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
        """Run one statement. All queries must go through here.

        SQLite can end a transaction by itself, for example when the disk is
        full. A later statement inside the block would then commit on its own,
        so it is refused.
        """
        if self._in_block and not self._db.in_transaction:
            raise sqlite3.OperationalError(
                "the transaction was rolled back; nothing more can run in this block"
            )
        return self._db.execute(sql, parameters)

    @property
    def in_transaction(self) -> bool:
        """Whether a transaction() block is open on this store."""
        return self._in_block

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Hold the write lock; commit on success, roll back on any exception.

        Re-entrant: an inner block joins the outer transaction, which alone
        commits. An inner block that raises undoes only its own writes, so a
        caller may catch the error and carry on. If SQLite has rolled back the
        whole transaction, the outer block fails even if that error was caught.
        """
        if self._in_block:
            # Savepoint names may repeat: each refers to the innermost one.
            self._execute("SAVEPOINT nested")
            try:
                yield
                self._execute("RELEASE nested")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK TO nested")
                    self._db.execute("RELEASE nested")
                raise
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            with self._outer_block():
                yield
        finally:
            time.sleep(_WRITER_PAUSE_SECONDS)

    @contextmanager
    def _outer_block(self) -> Iterator[None]:
        """Commit or roll back a transaction that has just begun."""
        self._in_block = True
        try:
            yield
            self._execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        finally:
            self._in_block = False

    # Runs and the system halt

    def start_run(self, owner: str | None = None) -> int:
        """Release leftover candidates and start a run.

        A leftover that has used its last attempt is abandoned, and the new run
        gets an event saying so, for its brief.

        `owner` is a token naming the lock files of the process that owns the
        run (see runner.py). Raises Refused while the system is halted or
        another run is active.
        """
        with self.transaction():
            if self.halted():
                raise Refused("the system is halted; resume it first")
            active = self.active_run()
            if active is not None:
                raise Refused(f"run {active} is still active")
            abandoned = self._release_candidates()
            run_id = self._execute(
                "INSERT INTO runs (state, started) VALUES (?, ?)",
                (RunState.RUNNING, _now()),
            ).lastrowid
            if owner is not None:
                self._execute(
                    "INSERT INTO run_owners (run_id, token) VALUES (?, ?)",
                    (run_id, owner),
                )
            for key in abandoned:
                self.add_event(
                    run_id,
                    actor="store",
                    action=ABANDON_ACTION,
                    arguments={"key": key},
                    decision=Decision.COMPLETED,
                    result="the run ended during the last attempt",
                )
            return run_id

    def set_worker_pid(self, run_id: int, pid: int) -> None:
        """Record the process ID of the worker doing an owned run."""
        with self.transaction():
            self._execute(
                "UPDATE run_owners SET worker_pid = ? WHERE run_id = ?", (pid, run_id)
            )

    def run_owner(self, run_id: int) -> tuple[str, int | None] | None:
        """The owner token and worker process ID of a run, or None if unowned."""
        row = self._execute(
            "SELECT token, worker_pid FROM run_owners WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else (row["token"], row["worker_pid"])

    def ended_run_owners(self) -> dict[str, int]:
        """The owner token of every run that has ended, with the run's ID."""
        found = self._execute(
            "SELECT o.token, r.id FROM run_owners o JOIN runs r ON r.id = o.run_id"
            " WHERE r.state != ?",
            (RunState.RUNNING,),
        )
        return {row["token"]: row["id"] for row in found}

    def active_run(self) -> int | None:
        row = self._execute(
            "SELECT id FROM runs WHERE state = ?", (RunState.RUNNING,)
        ).fetchone()
        return None if row is None else row["id"]

    def run_state(self, run_id: int) -> RunState:
        """KeyError if there is no such run."""
        row = self._execute(
            "SELECT state FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return RunState(row["state"])

    def runs(self) -> list[dict[str, Any]]:
        """Every run, newest first: id, state, started and finished (or None)."""
        found = self._execute(
            "SELECT id, state, started, finished FROM runs ORDER BY id DESC"
        )
        return [
            {
                "id": row["id"],
                "state": RunState(row["state"]),
                "started": datetime.fromisoformat(row["started"]),
                "finished": row["finished"] and datetime.fromisoformat(row["finished"]),
            }
            for row in found
        ]

    def run_started(self, run_id: int) -> datetime:
        """KeyError if there is no such run."""
        row = self._execute(
            "SELECT started FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return datetime.fromisoformat(row["started"])

    def finish_run(self, run_id: int, state: RunState) -> RunState:
        """End a running run and return the state that is stored.

        A run that has already ended keeps its state, so a stop is never
        overwritten.
        """
        state = RunState(state)
        if state == RunState.RUNNING:
            raise ValueError("a run cannot be finished as running")
        with self.transaction():
            current = self.run_state(run_id)
            if current != RunState.RUNNING:
                return current
            self._execute(
                "UPDATE runs SET state = ?, finished = ? WHERE id = ?",
                (state, _now(), run_id),
            )
            return state

    def halt(self, wait: float | None = None, actor: str | None = None) -> int | None:
        """Stop the active run and block new runs, in one transaction.

        Returns the ID of the run that was stopped, if there was one. Waits up
        to `wait` seconds (default HALT_WAIT_SECONDS) for a write in progress,
        then raises sqlite3.OperationalError. With `actor`, the halt is also
        recorded as an audit event, in the same transaction, under CONTROL_RUN
        and under the stopped run. Do not call inside transaction().
        """
        self._begin_urgently(HALT_WAIT_SECONDS if wait is None else wait)
        with self._outer_block():
            active = self.active_run()
            if active is not None:
                self.finish_run(active, RunState.STOPPED)
            self._execute(
                "INSERT INTO halt (id, time) VALUES (1, ?)"
                " ON CONFLICT (id) DO NOTHING",
                (_now(),),
            )
            if actor is not None:
                result = "no run was active" if active is None else f"run {active} stopped"
                for run_id in (CONTROL_RUN, active):
                    if run_id is not None:
                        self.add_event(
                            run_id,
                            actor=actor,
                            action="halt",
                            arguments={"stopped_run": active},
                            decision=Decision.COMPLETED,
                            result=result,
                        )
            return active

    def resume(self, actor: str | None = None) -> None:
        """Allow new runs again. Stopped runs stay stopped.

        With `actor`, the resume is recorded as an audit event under CONTROL_RUN.
        """
        with self.transaction():
            was_halted = self.halted()
            self._execute("DELETE FROM halt")
            if actor is not None:
                self.add_event(
                    CONTROL_RUN,
                    actor=actor,
                    action="resume",
                    arguments={},
                    decision=Decision.COMPLETED,
                    result="was halted" if was_halted else "was not halted",
                )

    def halted(self) -> bool:
        return self._execute("SELECT 1 FROM halt").fetchone() is not None

    def _begin_urgently(self, wait: float) -> None:
        """Take the write lock, trying far more often than SQLite would.

        SQLite's own waiting backs off to 100 ms between tries and so can miss
        every gap another writer leaves.
        """
        deadline = time.monotonic() + wait
        self._db.execute("PRAGMA busy_timeout = 0")
        try:
            while True:
                try:
                    self._db.execute("BEGIN IMMEDIATE")
                    return
                except sqlite3.OperationalError as error:
                    # The low byte is the primary result code.
                    busy = error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
                    if not busy or time.monotonic() >= deadline:
                        raise
                time.sleep(_HALT_POLL_SECONDS)
        finally:
            self._db.execute(f"PRAGMA busy_timeout = {int(_BUSY_SECONDS * 1000)}")

    # Audit events

    def add_event(
        self,
        run_id: int,
        *,
        actor: str,
        action: str,
        arguments: dict[str, Any],
        decision: Decision,
        result: str = "",
        cost_usd: float = 0.0,
    ) -> int:
        """Append an event and return its sequence number within the run.

        Values are stored as given: callers must leave out document text and
        secrets.
        """
        with self.transaction():
            seq = self._execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
            self._execute(
                "INSERT INTO events (run_id, seq, time, actor, action, arguments,"
                " decision, result, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    seq,
                    _now(),
                    actor,
                    action,
                    json.dumps(arguments),
                    decision,
                    result,
                    cost_usd,
                ),
            )
            return seq

    def events(self, run_id: int) -> list[Event]:
        """A run's audit events in sequence order."""
        return self.events_after(run_id, 0)

    def events_after(self, run_id: int, seq: int) -> list[Event]:
        """A run's audit events with a sequence number above `seq`, in order."""
        return self._read_events(
            "WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, seq)
        )

    def latest_events(self, limit: int) -> list[Event]:
        """The newest audit events of all runs and of CONTROL_RUN, newest first."""
        return self._read_events("ORDER BY id DESC LIMIT ?", (limit,))

    def _read_events(self, condition: str, parameters: tuple) -> list[Event]:
        found = self._execute(
            "SELECT run_id, seq, time, actor, action, arguments, decision, result,"
            f" cost_usd FROM events {condition}",
            parameters,
        )
        return [
            Event(**(dict(row) | {"arguments": json.loads(row["arguments"])}))
            for row in found
        ]

    # Claims

    def add_claim(self, claim: Claim) -> str:
        self._execute(
            "INSERT INTO claims (id, status, data) VALUES (?, ?, ?)",
            (claim.id, claim.status, claim.model_dump_json(exclude={"status"})),
        )
        return claim.id

    def set_status(
        self, claim_id: str, status: ClaimStatus, reason: str, run_id: int
    ) -> None:
        """Change a claim's status and append the change to its history."""
        with self.transaction():
            row = self._execute(
                "SELECT status FROM claims WHERE id = ?", (claim_id,)
            ).fetchone()
            if row is None:
                raise KeyError(claim_id)
            self._execute(
                "UPDATE claims SET status = ? WHERE id = ?", (status, claim_id)
            )
            self._execute(
                "INSERT INTO claim_history"
                " (claim_id, old_status, new_status, reason, run_id, time)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (claim_id, row["status"], status, reason, run_id, _now()),
            )

    def claims(self) -> list[Claim]:
        """All claims with their current status, in ID order."""
        found = self._execute("SELECT status, data FROM claims ORDER BY id")
        return [
            Claim(**json.loads(row["data"]), status=row["status"]) for row in found
        ]

    def claim_evidence(self, claim_id: str) -> list[Evidence]:
        """What the claim's status depends on: every evidence link to it."""
        found = self._execute(
            "SELECT outcome, verified, active FROM evidence WHERE claim_id = ?"
            " ORDER BY id",
            (claim_id,),
        )
        return [Evidence(**dict(row)) for row in found]

    def open_task_kinds(self, claim_id: str) -> list[TaskKind]:
        found = self._execute(
            "SELECT kind FROM tasks WHERE claim_id = ? AND state = 'open' ORDER BY id",
            (claim_id,),
        )
        return [TaskKind(row["kind"]) for row in found]

    def open_task_count(self) -> int:
        return self._execute("SELECT COUNT(*) FROM tasks WHERE state = 'open'").fetchone()[0]

    def has_open_task(
        self,
        kind: TaskKind,
        paper_id: int | None,
        claim_id: str | None,
        detail: str | None = None,
    ) -> bool:
        """Whether an open task of this kind exists for this paper and claim.

        With `detail`, only one with exactly that detail counts.
        """
        row = self._execute(
            "SELECT 1 FROM tasks WHERE kind = ? AND paper_id IS ? AND claim_id IS ?"
            " AND state = 'open' AND (? IS NULL OR detail = ?)",
            (kind, paper_id, claim_id, detail, detail),
        ).fetchone()
        return row is not None

    def history(self, claim_id: str) -> list[HistoryEntry]:
        """A claim's status changes, oldest first."""
        found = self._execute(
            "SELECT claim_id, old_status, new_status, reason, run_id, time"
            " FROM claim_history WHERE claim_id = ? ORDER BY id",
            (claim_id,),
        )
        return [HistoryEntry(**dict(row)) for row in found]

    # Papers, results, evidence and tasks

    def add_paper(self, paper: Paper) -> int:
        """Insert a paper and return its new ID. Any ID on `paper` is ignored."""
        fields = paper.model_dump(exclude={"id"})
        columns = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cursor = self._execute(
            f"INSERT INTO papers ({columns}) VALUES ({marks})", tuple(fields.values())
        )
        return cursor.lastrowid

    def papers(self) -> list[Paper]:
        """Every stored paper, oldest first."""
        found = self._execute("SELECT * FROM papers ORDER BY id")
        return [Paper(**dict(row)) for row in found]

    def find_paper(
        self, pmid: str | None, doi: str | None, content_hash: str | None
    ) -> Paper | None:
        """The first paper matching the PMID, else the DOI, else the content hash.

        Missing identifiers are skipped. DOIs ignore case. A paper with empty
        text never matches by content hash.
        """
        lookups = (
            ("pmid = ?", pmid),
            ("doi = ?", doi),
            (
                "content_hash = ?"
                " AND trim(text, char(9, 10, 11, 12, 13, 32)) != ''",
                content_hash,
            ),
        )
        for condition, value in lookups:
            if not value:
                continue
            row = self._execute(
                f"SELECT * FROM papers WHERE {condition} ORDER BY id LIMIT 1", (value,)
            ).fetchone()
            if row is not None:
                return Paper(**dict(row))
        return None

    def find_papers(
        self, pmid: str | None, doi: str | None, content_hash: str | None
    ) -> list[Paper]:
        """Every paper matching the PMID, the DOI or the content hash, oldest first.

        Rules as in find_paper. An unverified paper that was quarantined never
        matches: its text must not stand for any other paper.
        """
        conditions, values = [], []
        if pmid:
            conditions.append("pmid = ?")
            values.append(pmid)
        if doi:
            conditions.append("doi = ?")
            values.append(doi)
        if content_hash:
            conditions.append(
                "(content_hash = ? AND trim(text, char(9, 10, 11, 12, 13, 32)) != '')"
            )
            values.append(content_hash)
        if not conditions:
            return []
        found = self._execute(
            f"SELECT * FROM papers WHERE ({' OR '.join(conditions)})"
            " AND NOT (verified = 0 AND EXISTS (SELECT 1 FROM paper_log"
            " WHERE paper_log.paper_id = papers.id AND status = 'quarantined'))"
            " ORDER BY id",
            tuple(values),
        )
        return [Paper(**dict(row)) for row in found]

    def replace_paper(self, paper_id: int, paper: Paper) -> list[str]:
        """Give a stored paper new identifiers, labels and text (ruling R5).

        For verified text replacing unverified text. The evidence from the old
        text stops counting and its open tasks are closed as superseded. Returns
        the IDs of the claims whose evidence stopped counting.
        """
        fields = paper.model_dump(exclude={"id"})
        with self.transaction():
            cursor = self._execute(
                "UPDATE papers SET "
                + ", ".join(f"{name} = ?" for name in fields)
                + " WHERE id = ?",
                (*fields.values(), paper_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(paper_id)
            return self.deactivate_paper(paper_id)

    def active_claims(self, paper_id: int) -> list[str]:
        """The IDs of the claims for which a paper has active evidence."""
        found = self._execute(
            "SELECT DISTINCT claim_id FROM evidence WHERE active = 1"
            " AND result_id IN (SELECT id FROM results WHERE paper_id = ?)"
            " ORDER BY claim_id",
            (paper_id,),
        )
        return [row["claim_id"] for row in found]

    def deactivate_paper(self, paper_id: int) -> list[str]:
        """Stop a paper's evidence counting and close its open tasks as superseded.

        Returns the IDs of the claims whose evidence stopped counting. Claim
        statuses are not recomputed here.
        """
        with self.transaction():
            claims = self.active_claims(paper_id)
            self._execute(
                "UPDATE evidence SET active = 0 WHERE result_id IN"
                " (SELECT id FROM results WHERE paper_id = ?)",
                (paper_id,),
            )
            self._execute(
                "UPDATE tasks SET state = 'superseded'"
                " WHERE paper_id = ? AND state = 'open'",
                (paper_id,),
            )
            return claims

    def log_paper(
        self, paper_id: int, run_id: int, status: str, reason: str, model: str = ""
    ) -> None:
        """Append what a run decided about a paper, and which model read it."""
        self._execute(
            "INSERT INTO paper_log (paper_id, run_id, status, reason, model, time)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (paper_id, run_id, status, reason, model, _now()),
        )

    def paper_log(self, paper_id: int) -> list[dict[str, Any]]:
        """A paper's log entries, oldest first."""
        found = self._execute(
            "SELECT run_id, status, reason, model, time FROM paper_log"
            " WHERE paper_id = ? ORDER BY id",
            (paper_id,),
        )
        return [dict(row) for row in found]

    def is_retracted(self, paper_id: int) -> bool:
        """Whether a retraction notice has been applied to this paper."""
        row = self._execute(
            "SELECT 1 FROM paper_log WHERE paper_id = ? AND status = 'retracted'",
            (paper_id,),
        ).fetchone()
        return row is not None

    def papers_filed(self, run_id: int) -> set[int]:
        """The papers this run filed or replaced; merged candidates add none."""
        found = self._execute(
            "SELECT paper_id FROM paper_log WHERE run_id = ?"
            " AND status IN ('filed', 'excluded', 'quarantined', 'replaced')",
            (run_id,),
        )
        return {row["paper_id"] for row in found}

    def record_notice_checks(self, paper_ids: list[int], run_id: int) -> None:
        """Note that the notice sources were asked about these papers."""
        with self.transaction():
            for paper_id in paper_ids:
                self._execute(
                    "INSERT INTO notice_checks (paper_id, run_id) VALUES (?, ?)"
                    " ON CONFLICT (paper_id) DO UPDATE SET run_id = excluded.run_id",
                    (paper_id, run_id),
                )

    def last_notice_checks(self) -> dict[int, int]:
        """For each paper ever asked about, the last run that asked."""
        found = self._execute("SELECT paper_id, run_id FROM notice_checks")
        return {row["paper_id"]: row["run_id"] for row in found}

    def paper_results(self, paper_id: int) -> list[tuple[int, Result]]:
        """Every result stored for a paper, with its ID, oldest first."""
        found = self._execute(
            "SELECT id, data FROM results WHERE paper_id = ? ORDER BY id", (paper_id,)
        )
        return [(row["id"], Result.model_validate_json(row["data"])) for row in found]

    def set_pmcid(self, paper_id: int, pmcid: str | None) -> None:
        self._execute("UPDATE papers SET pmcid = ? WHERE id = ?", (pmcid, paper_id))

    def supersede_comparison(self, paper_id: int, claim_id: str) -> None:
        """Retire a paper's cannot_compare for a claim: it can now be compared.

        Its evidence stops counting and its open task is closed as superseded.
        """
        with self.transaction():
            self._execute(
                "UPDATE evidence SET active = 0 WHERE claim_id = ? AND outcome = ?"
                " AND result_id IN (SELECT id FROM results WHERE paper_id = ?)",
                (claim_id, Outcome.CANNOT_COMPARE, paper_id),
            )
            self.supersede_comparison_task(paper_id, claim_id)

    def supersede_comparison_task(self, paper_id: int, claim_id: str) -> None:
        """Close a paper's open cannot_compare task for a claim as superseded."""
        self._execute(
            "UPDATE tasks SET state = 'superseded' WHERE paper_id = ?"
            " AND claim_id = ? AND kind = ? AND state = 'open'",
            (paper_id, claim_id, TaskKind.CANNOT_COMPARE),
        )

    def add_result(self, paper_id: int, result: Result) -> int:
        cursor = self._execute(
            "INSERT INTO results (paper_id, data) VALUES (?, ?)",
            (paper_id, result.model_dump_json()),
        )
        return cursor.lastrowid

    def link_evidence(
        self,
        claim_id: str,
        result_id: int,
        outcome: Outcome,
        *,
        verified: bool,
        proposed_outcome: Outcome | None = None,
    ) -> int:
        """Link a result to a claim as active evidence."""
        cursor = self._execute(
            "INSERT INTO evidence"
            " (claim_id, result_id, outcome, proposed_outcome, verified)"
            " VALUES (?, ?, ?, ?, ?)",
            (claim_id, result_id, outcome, proposed_outcome, verified),
        )
        return cursor.lastrowid

    def add_task(
        self,
        kind: TaskKind,
        detail: str,
        *,
        run_id: int,
        paper_id: int | None = None,
        claim_id: str | None = None,
    ) -> int:
        """Open a review task."""
        cursor = self._execute(
            "INSERT INTO tasks (kind, detail, run_id, paper_id, claim_id, created)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (kind, detail, run_id, paper_id, claim_id, _now()),
        )
        return cursor.lastrowid

    def tasks(self, state: str) -> list[dict[str, Any]]:
        """Review tasks in this state, oldest first, as stored."""
        found = self._execute(
            "SELECT id, kind, detail, run_id, paper_id, claim_id, state, created"
            " FROM tasks WHERE state = ? ORDER BY id",
            (state,),
        )
        return [dict(row) for row in found]

    def task(self, task_id: int) -> dict[str, Any] | None:
        """One review task as stored, or None."""
        row = self._execute(
            "SELECT id, kind, detail, run_id, paper_id, claim_id, state, created"
            " FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        return None if row is None else dict(row)

    def close_task(self, task_id: int, state: str) -> None:
        """Move an open task to this state. KeyError if there is no open one."""
        cursor = self._execute(
            "UPDATE tasks SET state = ? WHERE id = ? AND state = 'open'",
            (state, task_id),
        )
        if cursor.rowcount != 1:
            raise KeyError(task_id)

    def has_decided_task(
        self,
        kind: TaskKind,
        paper_id: int | None,
        claim_id: str | None,
        detail: str | None = None,
    ) -> bool:
        """Whether a reviewer closed a task of this kind for this paper and claim.

        With `detail`, only one with exactly that detail counts.
        """
        row = self._execute(
            "SELECT 1 FROM tasks WHERE kind = ? AND paper_id IS ? AND claim_id IS ?"
            " AND state IN ('accepted', 'dismissed') AND (? IS NULL OR detail = ?)",
            (kind, paper_id, claim_id, detail, detail),
        ).fetchone()
        return row is not None

    def apply_change(
        self, paper_id: int, claim_id: str, change: EvidenceChange
    ) -> None:
        """Change the evidence of this paper that still counts for this claim."""
        if change == EvidenceChange():
            return
        self._execute(
            "UPDATE evidence SET outcome = COALESCE(?, outcome),"
            " verified = COALESCE(?, verified), active = COALESCE(?, active)"
            " WHERE claim_id = ? AND active = 1"
            " AND result_id IN (SELECT id FROM results WHERE paper_id = ?)",
            (change.outcome, change.verified, change.active, claim_id, paper_id),
        )

    def linked_result(
        self, claim_id: str, paper_id: int, active: bool
    ) -> tuple[Evidence, Outcome | None, Result] | None:
        """The newest evidence linking a result of this paper to this claim.

        Only links that do (or, with `active` false, do not) still count are
        looked at. Returns the link, its proposed outcome and the result.
        """
        row = self._execute(
            "SELECT e.outcome, e.proposed_outcome, e.verified, e.active, r.data"
            " FROM evidence e JOIN results r ON r.id = e.result_id"
            " WHERE e.claim_id = ? AND r.paper_id = ? AND e.active = ?"
            " ORDER BY e.id DESC LIMIT 1",
            (claim_id, paper_id, active),
        ).fetchone()
        return None if row is None else _link(row)

    def claim_results(
        self, claim_id: str
    ) -> list[tuple[int, Evidence, Outcome | None, Result]]:
        """For each paper with active evidence for the claim, its newest such link:
        paper ID, link, proposed outcome and result. By paper ID.
        """
        found = self._execute(
            "SELECT r.paper_id, e.outcome, e.proposed_outcome, e.verified, e.active,"
            " r.data FROM evidence e JOIN results r ON r.id = e.result_id"
            " WHERE e.claim_id = ? AND e.active = 1 ORDER BY e.id",
            (claim_id,),
        )
        newest = {row["paper_id"]: row for row in found}
        return [(paper_id, *_link(row)) for paper_id, row in sorted(newest.items())]

    # Follow-up investigations

    def add_investigation(
        self,
        claim_id: str,
        trigger_paper_id: int,
        run_id: int,
        tried: list[str],
        *,
        kind: str = "search",
        next_retry: datetime | None = None,
    ) -> int:
        """Record something unresolved, what was searched and when to retry.

        A `search` record (a challenged claim) with nothing tried yet is
        `pending`, otherwise `open`. A `fulltext` record is always `open`.
        """
        cursor = self._execute(
            "INSERT INTO investigations"
            " (claim_id, paper_id, run_id, tried, state, kind, next_retry)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                claim_id,
                trigger_paper_id,
                run_id,
                json.dumps(tried),
                "open" if tried or kind == "fulltext" else "pending",
                kind,
                None if next_retry is None else next_retry.isoformat(),
            ),
        )
        return cursor.lastrowid

    def open_investigation(self, investigation_id: int, tried: list[str]) -> None:
        """Record the searches that ran for a pending investigation."""
        cursor = self._execute(
            "UPDATE investigations SET tried = ?, state = 'open' WHERE id = ?",
            (json.dumps(tried), investigation_id),
        )
        if cursor.rowcount != 1:
            raise KeyError(investigation_id)

    def investigations(self, *states: str) -> list[dict[str, Any]]:
        """Investigations in any of these states, oldest first.

        `tried` is a list and `next_retry` a time or None.
        """
        marks = ", ".join("?" for _ in states)
        found = self._execute(
            "SELECT id, claim_id, paper_id, run_id, tried, state, retries,"
            f" next_retry, kind FROM investigations WHERE state IN ({marks})"
            " ORDER BY id",
            states,
        )
        rows = [dict(row) for row in found]
        for row in rows:
            row["tried"] = json.loads(row["tried"])
            if row["next_retry"] is not None:
                row["next_retry"] = datetime.fromisoformat(row["next_retry"])
        return rows

    def due_investigations(self, now: datetime) -> list[dict[str, Any]]:
        """Those with a retry left whose time has come, longest due first."""
        due = [
            row
            for row in self.investigations("pending", "open")
            if row["retries"] < MAX_RETRIES
            and row["next_retry"] is not None
            and row["next_retry"] <= now
        ]
        return sorted(due, key=lambda row: (row["next_retry"], row["id"]))

    def reschedule_investigation(
        self,
        investigation_id: int,
        tried: list[str],
        next_retry: datetime | None,
        state: str,
        *,
        used_retry: bool = False,
    ) -> None:
        """Set an investigation's searches, next retry and state.

        With `used_retry`, one more of its retries is counted. KeyError if unknown.
        """
        cursor = self._execute(
            "UPDATE investigations SET tried = ?, next_retry = ?, state = ?,"
            " retries = retries + ? WHERE id = ?",
            (
                json.dumps(tried),
                None if next_retry is None else next_retry.isoformat(),
                state,
                int(used_retry),
                investigation_id,
            ),
        )
        if cursor.rowcount != 1:
            raise KeyError(investigation_id)

    # Queue

    def queue_candidates(self, items: Iterable[Candidate]) -> int:
        """Queue unknown keys and return how many were new.

        Only key, source and ref are taken from each item.
        """
        added = 0
        with self.transaction():
            for item in items:
                cursor = self._execute(
                    "INSERT INTO candidates (key, source, ref) VALUES (?, ?, ?)"
                    " ON CONFLICT (key) DO NOTHING",
                    (item.key, item.source, item.ref),
                )
                added += cursor.rowcount
        return added

    def claim_next(
        self, run_id: int, exclude_source: str | None = None
    ) -> Candidate | None:
        """Take the oldest candidate this run may try, and count the attempt.

        Candidates from `exclude_source` are passed over.
        """
        with self.transaction():
            row = self._execute(
                "SELECT id FROM candidates"
                " WHERE state IN (?, ?) AND attempts < ? AND run_id IS NOT ?"
                " AND source IS NOT ? ORDER BY id LIMIT 1",
                (
                    CandidateState.QUEUED,
                    CandidateState.FAILED,
                    MAX_ATTEMPTS,
                    run_id,
                    exclude_source,
                ),
            ).fetchone()
            if row is None:
                return None
            self._execute(
                "UPDATE candidates SET state = ?, attempts = attempts + 1, run_id = ?"
                " WHERE id = ?",
                (CandidateState.PROCESSING, run_id, row["id"]),
            )
            claimed = self._execute(
                f"SELECT {_CANDIDATE_COLUMNS} FROM candidates WHERE id = ?",
                (row["id"],),
            ).fetchone()
            return Candidate(**dict(claimed))

    def claim_keys(self, run_id: int, keys: list[str]) -> list[Candidate]:
        """Take these candidates, in this order, and count the attempt.

        One that is unknown, or that this run may not try (see claim_next), is
        left out.
        """
        claimed = []
        with self.transaction():
            for key in keys:
                cursor = self._execute(
                    "UPDATE candidates"
                    " SET state = ?, attempts = attempts + 1, run_id = ?"
                    " WHERE key = ? AND state IN (?, ?) AND attempts < ?"
                    " AND run_id IS NOT ?",
                    (
                        CandidateState.PROCESSING,
                        run_id,
                        key,
                        CandidateState.QUEUED,
                        CandidateState.FAILED,
                        MAX_ATTEMPTS,
                        run_id,
                    ),
                )
                if cursor.rowcount:
                    row = self._execute(
                        f"SELECT {_CANDIDATE_COLUMNS} FROM candidates WHERE key = ?",
                        (key,),
                    ).fetchone()
                    claimed.append(Candidate(**dict(row)))
        return claimed

    def candidates(self, *states: CandidateState) -> list[Candidate]:
        """Candidates in any of these states, oldest first."""
        marks = ", ".join("?" for _ in states)
        found = self._execute(
            f"SELECT {_CANDIDATE_COLUMNS} FROM candidates WHERE state IN ({marks})"
            " ORDER BY id",
            tuple(states),
        )
        return [Candidate(**dict(row)) for row in found]

    def requeue_candidate(self, key: str) -> CandidateState:
        """Put a claimed candidate back in the queue and give its attempt back.

        For one that could not be tried at all, such as a file the run had no
        time to read. KeyError if unknown.
        """
        with self.transaction():
            cursor = self._execute(
                "UPDATE candidates SET state = ?, attempts = max(attempts - 1, 0)"
                " WHERE key = ?",
                (CandidateState.QUEUED, key),
            )
            if cursor.rowcount != 1:
                raise KeyError(key)
            return CandidateState.QUEUED

    def finish_candidate(
        self, key: str, state: CandidateState, error: str | None = None
    ) -> CandidateState:
        """Record how an attempt ended and return the state that was stored.

        Failing or requeuing after the last allowed attempt is stored as
        abandoned, because such a candidate would never be offered again.
        """
        with self.transaction():
            row = self._execute(
                "SELECT attempts FROM candidates WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                raise KeyError(key)
            retry = state in (CandidateState.QUEUED, CandidateState.FAILED)
            if retry and row["attempts"] >= MAX_ATTEMPTS:
                state = CandidateState.ABANDONED
            self._execute(
                "UPDATE candidates SET state = ?, last_error = ? WHERE key = ?",
                (state, error, key),
            )
            return state

    def _release_candidates(self) -> list[str]:
        """Requeue candidates that an ended run left in processing.

        A stop or a budget limit gives the attempt back. Any other ending keeps
        it, so a paper that crashes the run cannot do so for ever: after the
        last attempt it is abandoned, and its key returned. Call only inside a
        transaction, when no run is active.
        """
        self._execute(
            "UPDATE candidates SET state = ?, attempts = max(attempts - 1, 0)"
            " WHERE state = ?"
            " AND run_id IN (SELECT id FROM runs WHERE state IN (?, ?))",
            (
                CandidateState.QUEUED,
                CandidateState.PROCESSING,
                RunState.STOPPED,
                RunState.BUDGET_EXHAUSTED,
            ),
        )
        abandoned = [
            row["key"]
            for row in self._execute(
                "SELECT key FROM candidates WHERE state = ? AND attempts >= ?"
                " ORDER BY id",
                (CandidateState.PROCESSING, MAX_ATTEMPTS),
            ).fetchall()
        ]
        self._execute(
            "UPDATE candidates SET state = ?, last_error = ?"
            " WHERE state = ? AND attempts >= ?",
            (
                CandidateState.ABANDONED,
                "the run ended during the last attempt",
                CandidateState.PROCESSING,
                MAX_ATTEMPTS,
            ),
        )
        self._execute(
            "UPDATE candidates SET state = ? WHERE state = ?",
            (CandidateState.QUEUED, CandidateState.PROCESSING),
        )
        return abandoned

    # Discovery watermarks

    def get_watermark(self, system: str) -> datetime | None:
        row = self._execute(
            "SELECT time FROM watermarks WHERE system = ?", (system,)
        ).fetchone()
        return None if row is None else datetime.fromisoformat(row["time"])

    def set_watermark(self, system: str, time: datetime) -> None:
        self._execute(
            "INSERT INTO watermarks (system, time) VALUES (?, ?)"
            " ON CONFLICT (system) DO UPDATE SET time = excluded.time",
            (system, time.isoformat()),
        )
