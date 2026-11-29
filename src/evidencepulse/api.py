"""The local API: state, live run monitoring, the run, stop and resume controls
and the reviewer's decisions.

It has no login: `serve` binds 127.0.0.1 only. Any web page open in the user's
browser can still send requests there, so every request passes `_Guard`:

- The Host header must name this computer. A page that points a name of its own
  at 127.0.0.1 (DNS rebinding) sends that name, and is refused (400).
- Anything but GET and HEAD needs the header `X-EvidencePulse: 1`, and an Origin
  header, if there is one, must be this server's own (403). A page of another
  site cannot send the header without a CORS preflight, and no CORS headers are
  ever sent, so it cannot read an answer either.
- No page may show this one in a frame, so a click cannot be stolen.

Each request opens its own Store and closes it. GET requests write nothing: a
run whose processes all died is reported as `orphaned`, and is marked
interrupted by `serve` as it starts, by POST /api/run or by the commands.

The server owns no run: POST /api/run starts the `run-now` command in a process
of its own and waits briefly to see that a run appears, and POST /api/stop is
the same kill switch as the `stop` command. A stop runs on threads of its own,
so no number of other requests can keep it waiting. Responses hold no key,
no document's full text and no free text of the model. Titles, quoted passages
and file names come from documents: show them as text only, never as markup.

At most MAX_STREAMS event streams are open at once, and none follows a run for
longer than the run may take. A browser's EventSource must close itself on the
stream's `end` message, or it connects again.
"""

import asyncio
import json
import mimetypes
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from evidencepulse.domain import (
    Claim,
    Decision,
    Event,
    Evidence,
    Outcome,
    Paper,
    PaperRef,
    Result,
    ReviewDecision,
    RunState,
    TaskKind,
    dataset_name,
    differences,
    order_tasks,
    registry_numbers,
    shared_reason,
)
from evidencepulse.review import (
    STATES,
    BadChoice,
    NoSuchTask,
    TaskClosed,
    decide_task,
)
from evidencepulse.runner import ConfigError, Runner, RunnerConfig
from evidencepulse.store import MAX_RETRIES, Store

# Names by which this computer may be addressed, with any port.
ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
HEADER = b"x-evidencepulse"
POLL_SECONDS = 0.25  # how often a stream looks for new events
# How long a stream of an ended run waits for the run's owner to finish with it,
# and how far past its time limit a stream follows a running one.
SETTLE_SECONDS = 10.0
MAX_STREAMS = 16
# Reviewer support, which a dashboard asks for every few seconds: the tasks, in
# their listed order, that are compared, and how much each comparison shows.
MAX_COMPARED = 20
MAX_OTHERS = 10  # other results a task is shown beside
MAX_WARNINGS = 10
START_SECONDS = 2.0  # how long POST /api/run waits to see the run appear
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_HOST = re.compile(r"([A-Za-z0-9.-]+)(?::[0-9]{1,5})?")
_EVENT_ID = re.compile(r"[0-9]{1,18}")
_PLAIN_NUMBER = re.compile(r"[0-9][0-9, ]{0,20}")
_LARGEST = 2**63 - 1  # the largest number the database holds
_SECURITY_HEADERS = (
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
)
_CHALLENGE_TASKS = (TaskKind.CONTESTS, TaskKind.POSSIBLE_CHALLENGE)
_CATEGORIES = ("condition", "setting", "threshold", "unit")
_METRICS = ("sensitivity", "specificity")
_DESCRIPTIONS = (
    "sample_size",
    "population",
    "reference_standard",
    "limitations",
    "study_type",
    "system_version",
    "dataset",
    "validation_method",
)

RunId = Annotated[int, PathParam(ge=1, le=_LARGEST)]
TaskId = Annotated[int, PathParam(ge=1, le=_LARGEST)]


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ReviewDecision
    choice: Literal["supporting", "contests"] | None = None


class Child(Protocol):
    """A started command. subprocess.Popen is one."""

    def poll(self) -> int | None:
        """Its exit code, or None while it lives."""
        ...


class _Stream(StreamingResponse):
    """A stream that calls `done` however it ends, even if it never began."""

    def __init__(self, content, done: Callable[[], None]):
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store"},
        )
        self._done = done

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._done()


class _Guard:
    """Refuse foreign Host names and cross-site writes, before any route."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # there are no websockets
            return await send({"type": "websocket.close", "code": 1008})

        async def guarded(message):
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), *_SECURITY_HEADERS]
                message = {**message, "headers": headers}
            await send(message)

        refusal = _refusal(scope)
        if refusal is not None:
            status, detail = refusal
            response = JSONResponse({"detail": detail}, status_code=status)
            return await response(scope, receive, guarded)
        await self.app(scope, receive, guarded)


def _refusal(scope) -> tuple[int, str] | None:
    """The status and reason to refuse a request with, or None to let it through."""

    def values(name: bytes) -> list[str]:
        return [v.decode("latin-1") for k, v in scope["headers"] if k.lower() == name]

    hosts = values(b"host")
    match = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
    if match is None or match[1].lower() not in ALLOWED_HOSTS:
        return 400, "this server answers only to 127.0.0.1 and localhost"
    if scope["method"] in _SAFE_METHODS:
        return None
    if values(HEADER) != ["1"]:
        return 403, "the X-EvidencePulse: 1 header is needed"
    origins = values(b"origin")
    own = f"http://{hosts[0]}".lower()
    if origins and (len(origins) != 1 or origins[0].lower() != own):
        return 403, "requests from other sites are refused"
    return None


def _spawn_process(command: list[str]) -> Child:
    """Start a command that lives on by itself, able to import this package."""
    package = str(Path(__file__).resolve().parents[1])
    paths = [package, os.environ.get("PYTHONPATH", "")]
    environment = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, paths))}
    # A group of its own: Ctrl+C in the server's console must not halt the run.
    if sys.platform == "win32":
        apart = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        apart = {"start_new_session": True}
    process = subprocess.Popen(
        command, env=environment, stdin=subprocess.DEVNULL, **apart
    )
    # Reaps it as soon as it exits.
    threading.Thread(target=process.wait, daemon=True).start()
    return process


# --- what the routes answer ---


def _claim_json(claim: Claim, sandbox: bool) -> dict[str, Any]:
    # The mode decides too: older databases hold sandbox claims unlabelled.
    return claim.model_dump(mode="json") | {"synthetic": sandbox or claim.synthetic}


def _claims(store: Store, config: RunnerConfig) -> list[Claim]:
    """The stored claims, and the configured ones that no run has stored yet."""
    configured = {c.id: c for c in config.claims}
    found = {c.id: c for c in store.claims()}
    for claim_id, claim in found.items():
        if claim_id in configured and configured[claim_id].synthetic:
            found[claim_id] = claim.model_copy(update={"synthetic": True})
    return [found[key] if key in found else configured[key]
            for key in sorted(found.keys() | configured.keys())]


def _claim_state(store: Store, claim: Claim, sandbox: bool) -> dict[str, Any]:
    counted = [e for e in store.claim_evidence(claim.id) if e.active and e.verified]
    return _claim_json(claim, sandbox) | {
        "supporting": sum(e.outcome == Outcome.SUPPORTING for e in counted),
        "contesting": sum(e.outcome == Outcome.CONTESTS for e in counted),
    }


def _run_json(
    store: Store, run: dict[str, Any], synthetic: bool, orphaned: bool
) -> dict[str, Any]:
    events = store.events(run["id"])
    steps = [
        e.action for e in events if e.decision in (Decision.STARTED, Decision.COMPLETED)
    ]
    end = run["finished"] or datetime.now(timezone.utc)
    return {
        "id": run["id"],
        "state": run["state"],
        "started": run["started"].isoformat(),
        "finished": run["finished"] and run["finished"].isoformat(),
        "elapsed_seconds": max(0.0, (end - run["started"]).total_seconds()),
        "cost_usd": sum(e.cost_usd for e in events),
        "current_step": steps[-1] if steps else None,
        "synthetic": synthetic,
        "orphaned": orphaned,
    }


def _latest_run(store: Store) -> int:
    runs = store.runs()
    return runs[0]["id"] if runs else 0


def _config_problem(config: RunnerConfig, error: ConfigError) -> str:
    """Why a run cannot start, without this computer's folder names."""
    text = str(error)
    for path, name in (
        (config.env_file, "the project's .env file"),
        (config.recordings, "the recordings folder"),
        (config.database, "the database"),
    ):
        if path is not None:
            text = text.replace(str(path), name)
    return text


def _paper_ref(paper: Paper, sandbox: bool) -> dict[str, Any]:
    ref = PaperRef(
        paper_id=paper.id,
        pmid=paper.pmid,
        source=paper.source,
        title=paper.title,
        verified=paper.verified,
        synthetic=sandbox or paper.synthetic,
    )
    return ref.model_dump(mode="json")


def _result_json(result: Result) -> dict[str, Any]:
    """A stored result's quoted values.

    Verification checks quotes and figures, not the words of a description, so a
    description gives its quote alone. A sample size that is only a number was
    checked against its quote, so it stays.
    """
    details = {}
    for name in _DESCRIPTIONS:
        item = getattr(result, name)
        if item is not None:
            details[name] = {"quote": item.quote}
            if name == "sample_size" and _PLAIN_NUMBER.fullmatch(item.value):
                details[name]["value"] = item.value
    return {
        "system": result.system,
        "categories": {
            name: {
                "value": str(getattr(result, name)),
                "quote": result.category_quotes.get(name),
            }
            for name in _CATEGORIES
        },
        "metrics": {
            name: metric.model_dump(mode="json", exclude_none=True)
            for name in _METRICS
            if (metric := getattr(result, name)) is not None
        },
        "details": details,
    }


def _linked(
    store: Store, task: dict[str, Any]
) -> tuple[Evidence, Outcome | None, Result] | None:
    """The result behind a task about a claim and a paper, if it linked one."""
    if task["claim_id"] is None or task["paper_id"] is None:
        return None
    # Superseded or dismissed, the evidence no longer counts; else it still does.
    # A dismissed correction is only acknowledged: its evidence is kept.
    kept = task["kind"] == TaskKind.CORRECTION
    active = task["state"] != "superseded" and (task["state"] != "dismissed" or kept)
    return store.linked_result(task["claim_id"], task["paper_id"], active)


def _link_json(
    link: Evidence, proposed: Outcome | None, result: Result
) -> dict[str, Any]:
    return _result_json(result) | {
        "outcome": link.outcome,
        "proposed_outcome": proposed,
        "verified": link.verified,
    }


def _opposed(first: Outcome, second: Outcome) -> bool:
    """Whether two outcomes disagree: one challenges what the other supports, or
    a paper that does both meets one that does either.
    """
    challenges = (Outcome.CONTESTS, Outcome.POSSIBLE_CHALLENGE)
    against = {
        Outcome.SUPPORTING: (*challenges, Outcome.AMBIGUOUS),
        Outcome.AMBIGUOUS: (*challenges, Outcome.SUPPORTING),
    }
    return second in against.get(first, ()) or first in against.get(second, ())


class _Studies:
    """What a shared-study warning looks at, worked out once in a request."""

    def __init__(self, papers: dict[int, Paper]):
        self._papers = papers
        self._numbers: dict[int, frozenset[str]] = {}  # by paper ID
        self._datasets: dict[tuple[str, int], str] = {}  # by claim and paper ID

    def of(
        self, claim_id: str, paper_id: int, result: Result
    ) -> tuple[frozenset[str], str]:
        if paper_id not in self._numbers:
            self._numbers[paper_id] = registry_numbers(self._papers[paper_id].text)
        if (claim_id, paper_id) not in self._datasets:
            self._datasets[claim_id, paper_id] = dataset_name(result)
        return self._numbers[paper_id], self._datasets[claim_id, paper_id]


def _comparison_json(
    task: dict[str, Any],
    mine: tuple[Evidence, Outcome | None, Result] | None,
    results: list[tuple[int, Evidence, Outcome | None, Result]],
    papers: dict[int, Paper],
    studies: _Studies,
    sandbox: bool,
) -> dict[str, Any]:
    """A task's result beside the other papers' active results for its claim.

    All by code (spec section 8, reviewer support). `compared` is false, and the
    rest empty, without a result whose evidence is still active. At most
    MAX_WARNINGS warnings, and MAX_OTHERS results with the reasons about them,
    are listed; the rest are counted.
    """
    compared = mine is not None and mine[0].active
    claim_id, paper_id = task["claim_id"], task["paper_id"]
    others = [r for r in results if r[0] != paper_id] if compared else []
    warnings, reasons = [], []
    for other_id, _, _, other in others:
        warning = shared_reason(
            studies.of(claim_id, paper_id, mine[2]),
            studies.of(claim_id, other_id, other),
        )
        if warning is not None:
            warnings.append(f"Paper {other_id}: {warning}")
    # Results that could not be compared with the claim are the first cut.
    others.sort(key=lambda row: (row[1].outcome == Outcome.CANNOT_COMPARE, row[0]))
    shown = others[:MAX_OTHERS]
    for other_id, link, proposed, other in shown:
        # By the outcome as it now is: a reviewer's decision changes it, and
        # the proposed outcome stays as filed.
        if _opposed(mine[0].outcome, link.outcome):
            fields = differences(mine[2], other)
            if fields:
                reasons.append({"paper_id": other_id, "fields": fields})
    return {
        "compared": compared,
        "others": [
            {
                "paper": _paper_ref(papers[other_id], sandbox),
                "result": _link_json(link, proposed, other),
            }
            for other_id, link, proposed, other in shown
        ],
        "others_omitted": len(others) - len(shown),
        "warnings": warnings[:MAX_WARNINGS],
        "warnings_omitted": max(0, len(warnings) - MAX_WARNINGS),
        "possible_reasons": reasons,
    }


def _retry_json(
    investigations: list[dict[str, Any]], task: dict[str, Any]
) -> dict[str, Any] | None:
    """The retries of what an open task waits for, if any were recorded."""
    if task["state"] != "open":
        return None
    if task["kind"] == TaskKind.CANNOT_COMPARE:
        kind, paper = "fulltext", task["paper_id"]
    elif task["kind"] in _CHALLENGE_TASKS:
        kind, paper = "search", None  # one investigation covers the claim
    else:
        return None
    found = [
        row
        for row in investigations
        if row["kind"] == kind
        and row["claim_id"] == task["claim_id"]
        and paper in (None, row["paper_id"])
    ]
    if not found:
        return None
    # The oldest live one is the one that is retried; else the last given up.
    live = [row for row in found if row["state"] != "exhausted"]
    row = live[0] if live else found[-1]
    next_retry = row["next_retry"]
    return {
        "next_retry": next_retry and next_retry.isoformat(),
        "retries_used": row["retries"],
        "max_retries": MAX_RETRIES,
    }


def _message(event: Event) -> str:
    return f"id: {event.seq}\ndata: {event.model_dump_json()}\n\n"


# --- the app ---


def web_dist(config_path: Path) -> Path:
    """Where the built dashboard is expected, for this watchlist file."""
    return config_path.parent.parent / "web" / "dist"


def create_app(
    config: RunnerConfig,
    config_path: Path,
    *,
    spawn: Callable[[list[str]], Child] | None = None,
) -> FastAPI:
    """The API for one mode's database.

    `config_path` is the watchlist file `config` was read from: POST /api/run
    passes it to `run-now`, which `spawn` (default: a new process) starts,
    returning a handle on it. `app.state.open_streams()` counts the open streams.
    The built dashboard in `web/dist` of the project folder (the folder above the
    watchlist's) is served at / if it is there when the app is made.
    """
    config_path = Path(config_path).resolve()
    spawn = spawn or _spawn_process
    sandbox = config.mode == "sandbox"
    mock = sandbox or config.model_factory is not None
    config.database.parent.mkdir(parents=True, exist_ok=True)
    # The documentation pages would load scripts from another site.
    app = FastAPI(title="EvidencePulse", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.add_middleware(_Guard)
    # The other routes share one pool of threads, which they can fill.
    stopping = ThreadPoolExecutor(max_workers=4, thread_name_prefix="stop")
    # A decision may wait for the write lock: not on the threads the reads use.
    deciding = ThreadPoolExecutor(max_workers=2, thread_name_prefix="decide")
    starting = threading.Lock()  # one POST /api/run checks and spawns at a time
    pending: list[tuple[Child, int]] = []  # the last child, and the run before it
    counting = threading.Lock()
    streams = 0
    app.state.open_streams = lambda: streams

    def count_stream(change: int) -> bool:
        """Take (1) or give back (-1) a stream's place. False if all are taken."""
        nonlocal streams
        with counting:
            if streams + change > MAX_STREAMS:
                return False
            streams += change
            return True

    @app.exception_handler(sqlite3.OperationalError)
    async def busy(request: Request, error: sqlite3.OperationalError):
        # Nothing is claimed to have happened; the message could name paths.
        return JSONResponse(
            {"detail": "the database is busy or cannot be used; try again"},
            status_code=503,
        )

    def find_run(store: Store, run_id: int) -> dict[str, Any]:
        for run in store.runs():
            if run["id"] == run_id:
                return run
        raise HTTPException(404, f"there is no run {run_id}")

    @app.get("/api/state")
    def state():
        with Store(config.database) as store:
            claims = _claims(store, config)
            active = store.active_run()
            return {
                "mode": config.mode,
                "synthetic": mock or any(c.synthetic for c in claims),
                "halted": store.halted(),
                "active_run": active,
                "orphaned": active is not None
                and Runner(store, config).orphaned(active),
                "budgets": config.budgets.model_dump(),
                "claims": [_claim_state(store, c, sandbox) for c in claims],
            }

    @app.get("/api/claims/{claim_id}/history")
    def history(claim_id: str):
        with Store(config.database) as store:
            if all(c.id != claim_id for c in _claims(store, config)):
                raise HTTPException(404, "there is no such claim")
            return store.history(claim_id)

    def show_run(store: Store, run: dict[str, Any]) -> dict[str, Any]:
        running = run["state"] == RunState.RUNNING
        lost = running and Runner(store, config).orphaned(run["id"])
        return _run_json(store, run, mock, lost)

    @app.get("/api/runs")
    def runs():
        with Store(config.database) as store:
            return [show_run(store, run) for run in store.runs()]

    @app.get("/api/runs/{run_id}")
    def one_run(run_id: RunId):
        with Store(config.database) as store:
            return show_run(store, find_run(store, run_id))

    @app.get("/api/runs/{run_id}/events")
    def events(run_id: RunId, after: Annotated[int, Query(ge=0, le=_LARGEST)] = 0):
        with Store(config.database) as store:
            find_run(store, run_id)
            return store.events_after(run_id, after)

    def open_run(run_id: int) -> Store:
        # Used by one worker thread at a time, so it may move between them.
        store = Store(config.database, same_thread=False)
        try:
            find_run(store, run_id)
        except BaseException:
            store.close()
            raise
        return store

    @app.get("/api/runs/{run_id}/stream")
    async def stream(
        run_id: RunId,
        request: Request,
        last_event_id: Annotated[str | None, Header()] = None,
    ):
        if not count_stream(1):
            raise HTTPException(
                503, "too many event streams are open; close one and try again"
            )
        try:
            store = await run_in_threadpool(open_run, run_id)
        except BaseException:
            count_stream(-1)
            raise

        def done() -> None:
            store.close()
            count_stream(-1)

        given = last_event_id or ""
        start = int(given) if _EVENT_ID.fullmatch(given) else 0
        return _Stream(follow(store, run_id, start, request), done)

    async def follow(
        store: Store, run_id: int, last: int, request: Request
    ) -> AsyncIterator[str]:
        runner = Runner(store, config)
        give_up = None  # when to stop waiting for an ended run's owner

        def poll() -> tuple[list[Event], dict[str, Any] | None]:
            """The new events, and what to end with if the stream is over.

            `settled` in the end is false if the stream stopped waiting: events
            may then still be added to the run.
            """
            nonlocal give_up
            run_state = store.run_state(run_id)
            lost = settled = False
            if run_state != RunState.RUNNING:
                give_up = give_up or time.monotonic() + SETTLE_SECONDS
                settled = runner.settled(run_id)
                over = settled or time.monotonic() >= give_up
            else:
                lost = runner.orphaned(run_id)
                age = datetime.now(timezone.utc) - store.run_started(run_id)
                limit = config.budgets.max_seconds + config.grace_seconds
                over = lost or age.total_seconds() > limit + SETTLE_SECONDS
            # Read after the check, so nothing recorded before it is missed.
            events = store.events_after(run_id, last)
            end = {
                "run_id": run_id, "state": run_state, "orphaned": lost, "settled": settled,
            }
            return events, end if over else None

        while not await request.is_disconnected():
            events, end = await run_in_threadpool(poll)
            for event in events:
                last = event.seq
                yield _message(event)
            if end is not None:
                yield f"event: end\ndata: {json.dumps(end)}\n\n"
                return
            await asyncio.sleep(POLL_SECONDS)

    @app.get("/api/tasks")
    def tasks(state: Annotated[str, Query(pattern=r"^[a-z_]{1,30}$")] = "open"):
        with Store(config.database) as store:
            claims = {c.id: c for c in _claims(store, config)}
            listed = order_tasks(store.tasks(state))
            first = {t["claim_id"] for t in listed[:MAX_COMPARED]} - {None}
            # By claim ID: read once for all of its tasks.
            results = {claim_id: store.claim_results(claim_id) for claim_id in first}
            # Read last: no paper is ever removed, so every one named above is
            # here, even one that a running run has just filed.
            papers = {p.id: p for p in store.papers()}
            investigations = store.investigations("pending", "open", "exhausted")
            studies = _Studies(papers)
            found = []
            for place, task in enumerate(listed):
                claim = claims.get(task["claim_id"])
                paper = papers.get(task["paper_id"])
                shown = {
                    name: task[name]
                    for name in ("id", "kind", "detail", "state", "run_id", "created")
                }
                shown["claim"] = claim and _claim_json(claim, sandbox)
                shown["paper"] = paper and _paper_ref(paper, sandbox)
                mine = _linked(store, task)
                shown["result"] = mine and _link_json(*mine)
                shown["retry"] = _retry_json(investigations, task)
                shown |= _comparison_json(
                    task,
                    mine if place < MAX_COMPARED else None,
                    results.get(task["claim_id"], []),
                    papers,
                    studies,
                    sandbox,
                )
                found.append(shown)
            return found

    def decide_now(task_id: int, body: DecisionBody) -> dict[str, Any]:
        choice = None if body.choice is None else Outcome(body.choice)
        with Store(config.database) as store:
            try:
                status = decide_task(store, task_id, body.decision, choice)
            except NoSuchTask as refusal:
                raise HTTPException(404, str(refusal)) from None
            except TaskClosed as refusal:
                raise HTTPException(409, str(refusal)) from None
            except BadChoice as refusal:
                raise HTTPException(422, str(refusal)) from None
        state = STATES[body.decision]
        return {"task_id": task_id, "state": state, "claim_status": status}

    @app.post("/api/tasks/{task_id}/decision")
    async def decision(task_id: TaskId, body: DecisionBody):
        return await asyncio.get_running_loop().run_in_executor(
            deciding, decide_now, task_id, body
        )

    @app.get("/api/papers")
    def papers():
        with Store(config.database) as store:
            found = []
            for paper in store.papers():
                # Only the status: a log's reason can hold the model's words.
                # A correction does not change what a run decided about it.
                log = [
                    row
                    for row in store.paper_log(paper.id)
                    if row["status"] != "corrected"
                ]
                found.append(
                    paper.model_dump(mode="json", exclude={"text"})
                    | {
                        "synthetic": sandbox or paper.synthetic,
                        # A later log row never hides a retraction.
                        "status": "retracted"
                        if store.is_retracted(paper.id)
                        else (log[-1]["status"] if log else None),
                    }
                )
            return found

    @app.get("/api/audit")
    def audit(limit: Annotated[int, Query(ge=1, le=1000)] = 200):
        with Store(config.database) as store:
            return store.latest_events(limit)

    def refuse_if_blocked(store: Store, prefix: str = "") -> None:
        if store.halted():
            raise HTTPException(409, f"{prefix}the system is halted; resume it first")
        active = store.active_run()
        if active is not None:
            raise HTTPException(409, f"{prefix}run {active} is still active")

    @app.post("/api/run", status_code=202)
    def run():
        command = [
            sys.executable, "-m", "evidencepulse.cli", "run-now",
            "--mode", config.mode, "--config", str(config_path),
        ]
        with Store(config.database) as store:
            runner = Runner(store, config)
            # Not waited for: a waiting request would keep a thread of the pool.
            if not starting.acquire(blocking=False):
                raise HTTPException(409, "a run is still starting")
            try:
                runner.recover()  # a dead process's run is not active
                refuse_if_blocked(store)
                if pending:
                    child, before = pending[0]
                    if child.poll() is None and _latest_run(store) <= before:
                        raise HTTPException(409, "a run is still starting")
                try:
                    runner.check_ready()
                except ConfigError as error:
                    raise HTTPException(400, _config_problem(config, error)) from None
                before = _latest_run(store)
                child = spawn(command)
                pending[:] = [(child, before)]
            finally:
                starting.release()
            give_up = time.monotonic() + START_SECONDS
            while True:
                # The child first: a run it made before it exited is then seen.
                code = child.poll()
                latest = _latest_run(store)
                if latest > before:
                    return {"requested": True, "mode": config.mode, "run_id": latest}
                if code is not None:
                    refuse_if_blocked(store, "the run did not start: ")
                    raise HTTPException(
                        500,
                        f"the run did not start (exit code {code}); "
                        "the server's console says why",
                    )
                if time.monotonic() >= give_up:  # still starting
                    return {"requested": True, "mode": config.mode, "run_id": None}
                time.sleep(0.05)

    def stop_now() -> dict[str, Any]:
        with Store(config.database) as store:
            runner = Runner(store, config)
            stopped = runner.stop(actor="human")
            return {
                "halted": store.halted(),
                "stopped_run": stopped,
                # True: seen to be gone. False: not confirmed. None: no worker.
                "worker_confirmed_ended": runner.worker_confirmed_ended,
            }

    @app.post("/api/stop")
    async def stop():
        return await asyncio.get_running_loop().run_in_executor(stopping, stop_now)

    @app.post("/api/resume")
    def resume():
        with Store(config.database) as store:
            Runner(store, config).resume(actor="human")
            return {"halted": store.halted()}

    dist = web_dist(config_path)
    if dist.is_dir():
        # Windows can map these to types that a browser will not run.
        mimetypes.add_type("text/javascript", ".js")
        mimetypes.add_type("text/css", ".css")
        app.mount("/", StaticFiles(directory=dist, html=True), name="web")
    return app
