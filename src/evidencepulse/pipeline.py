"""The run as a LangGraph graph: discover, queue, then file each claimed paper.

    discover -> notices -> claim -> fetch -> next
    next -+-> intake -> screen -> extract -> verify -> investigate -> decide -> file
          |                                              file -> next
          +-> (no candidate left, first time) followup -> next
          +-> (no candidate left) END
    Any stage may route to `fail` (the paper failed) or straight to `file` (the
    paper is decided early: excluded, quarantined or already filed).

Every read and model call is a Gateway.call and every write a Gateway.write. A
paper is filed in one `file_paper` write that holds its paper, results,
evidence, tasks, claim statuses and the candidate's `done` state, so a failure
leaves nothing of it. Stored papers are checked for retraction notices before
the queue is worked, and the run's new papers after it (see notices.py). A claim
that a paper of the main loop challenges gets one follow-up round, whose new
papers go through the same stages (see followup.py). The follow-up step first
retries what earlier runs left unresolved: it repeats searches, and reads again
the full text of papers (`retry_full_text`).
`Stopped` and `BudgetExceeded` end the run's work; any other error fails only
the paper in hand.
"""

import hashlib
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from evidencepulse import intake
from evidencepulse.domain import (
    BudgetExceeded,
    Candidate,
    CandidateNote,
    CandidateState,
    Claim,
    ClaimChange,
    ClaimStatus,
    Decision,
    Evidence,
    EvidenceChange,
    IntakeItem,
    IntakeStatus,
    InvestigationNote,
    ModelError,
    Outcome,
    Paper,
    PaperNote,
    PaperRef,
    PubMedError,
    Refused,
    Rejection,
    RejectionNote,
    Result,
    RunState,
    RunSummary,
    SearchNote,
    SourceNote,
    Stopped,
    TaskKind,
    TaskNote,
)
from evidencepulse.followup import (
    CHALLENGES,
    MAX_FOLLOWUP_PAPERS,
    SearchSource,
    drop_retracted_challenges,
    record_challenge,
    record_unread,
    resolve,
    run_followup,
    run_retries,
    settle,
    start_retry,
    unfinished_followups,
    update_task,
)
from evidencepulse.fulltext import FullTextSource
from evidencepulse.gateway import MODEL_ACTIONS, Gateway, _clean
from evidencepulse.investigate import (
    Investigation,
    could_complete,
    investigate,
    merge_results,
    needs_full_text,
    verify_results,
)
from evidencepulse.ledger import claim_counts, open_task, paper_ref, update_statuses
from evidencepulse.model import Model, with_one_retry
from evidencepulse.notices import NoticeSource, check_notices, unfinished_checks
from evidencepulse.pubmed import DEFAULT_MAX_SECONDS, PubMed
from evidencepulse.report import (
    export_trace,
    not_final_path,
    retract_brief,
    write_brief,
)
from evidencepulse.rules import apply_provenance, compare, paper_outcome
from evidencepulse.store import ABANDON_ACTION, MAX_ATTEMPTS, MAX_RETRIES, Store
from evidencepulse.verify import verify_result

MODES = ("sandbox", "live")
FIRST_LOOKBACK = timedelta(days=365)  # the first search of a system
OVERLAP = timedelta(days=7)  # later searches start this long before the watermark
NOT_READ = frozenset({"time_budget", "byte_budget"})  # intake reasons: not a bad file
_MAX_ERROR = 300  # characters of an error kept with a candidate
_MAX_REASON = 500  # characters of a screening reason or a rejected value
_MAX_DETAIL = 2000  # characters of a task detail
# Tasks whose decision is about what a paper found, not only about its source.
_FINDING_TASKS = (TaskKind.CONTESTS, TaskKind.POSSIBLE_CHALLENGE, TaskKind.AMBIGUOUS)
_MAX_NAME = 200  # characters of a rejected file's name
_SAFE_MESSAGES = (ModelError, PubMedError, Refused)  # their messages hold no document
# A threshold that is a controlled word or a number, not free text.
_PLAIN_THRESHOLD = re.compile(
    r"manufacturer_default|not_stated|custom:\s*[0-9]{1,6}(\.[0-9]{1,6})?\s*%?"
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Sources:
    """What a run reads. Task 9 builds one per run.

    pubmed: one PubMed for the whole run, or None to skip PubMed. Live:
        `PubMed(HttpxTransport(), recordings=<new folder for this run>)`. Replay:
        `PubMed(ReplayTransport(<that folder>))`, which also needs the same claims
        (systems and aliases), the same watermarks and a `now` on the same day
        as the recorded run, because searches are keyed by aliases and days.
        Its `max_seconds` is set before every call to what the run has left.
    fulltext: where full text is read when an abstract is not comparable with a
        claim, or None to read none. Live: `PmcFullText(pubmed)`. Sandbox:
        `LocalFullText(folder)`.
    notices: where retraction and correction notices are read, or None to check
        none. Live: `LiveNotices(pubmed, crossref)`. Sandbox:
        `LocalNotices(path)`.
    followup: where further papers are searched when a claim is challenged, or
        None for no follow-up. Live: the run's `PubMed`. Sandbox:
        `LocalSearch(folder)`.
    drop_folder: a local folder read by `intake.read_folder` every run, or None.
    drop_synthetic: labels every drop-folder paper synthetic. True for sandbox
        fixtures and Trap Pack files; False for real documents.
    now: gives the time a search starts (timezone-aware). It is the search's
        `until` and becomes the watermark. It also dates and times the retries
        of unresolved investigations.
    watched: the IDs of the claims still watched, or None for every stored
        claim. It only ends the retries of the others.
    """

    pubmed: PubMed | None = None
    drop_folder: str | Path | None = None
    drop_synthetic: bool = False
    now: Callable[[], datetime] = _utc_now
    fulltext: FullTextSource | None = None
    notices: NoticeSource | None = None
    followup: SearchSource | None = None
    watched: Collection[str] | None = None


class _PaperFailed(Exception):
    """A paper cannot be processed; the message is safe to store."""


class _NotRead(_PaperFailed):
    """The paper's file was not read in this run for lack of time or bytes.

    It is not a failure: the candidate goes back to the queue with its attempt.
    """


@dataclass
class _Link:
    """Evidence to link from one paper to one claim."""

    claim: Claim
    result: int  # index into the paper's results
    outcome: Outcome
    proposed: Outcome | None
    task: TaskKind | None
    detail: str
    trusted: bool  # the source counts in this mode


@dataclass
class _Work:
    """One candidate on its way through the stages."""

    candidate: Candidate
    paper: Paper | None = None
    status: str = "filed"  # filed, excluded, quarantined or merged
    reason: str = ""
    done: bool = False  # decided early: go straight to `file`
    error: str | None = None
    not_read: bool = False  # with error: requeue, do not fail
    target: Paper | None = None  # stored unverified paper whose text is replaced
    merged_into: Paper | None = None  # already filed: nothing is added
    claimed_ids: str = ""  # identifiers a quarantined file claims
    claims: list[Claim] = field(default_factory=list)
    results: list[Result] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)
    links: list[_Link] = field(default_factory=list)
    screen_reason: str = ""  # why screening let it through: model text
    extracted: int = 0  # results the model returned, matching a system or not
    # (claim ID, task detail) for each named claim that got no result at all
    gaps: list[tuple[str, str]] = field(default_factory=list)
    read_by_model: bool = False
    investigation: Investigation | None = None
    found: int = 0  # new results that reading the full text gave


@dataclass
class _Run:
    run_id: int
    store: Store
    gateway: Gateway
    sources: Sources
    model: Model
    mode: str
    summary: RunSummary
    claims: list[Claim] = field(default_factory=list)
    before: dict[str, tuple[ClaimStatus, int, int]] = field(default_factory=dict)
    causes: dict[str, dict[int, PaperRef]] = field(default_factory=dict)
    drop_items: dict[str, IntakeItem] = field(default_factory=dict)
    read_drops: dict[str, str] = field(default_factory=dict)  # key -> path, as read
    # By candidate source (pubmed or followup), then PMID.
    fetched: dict[tuple[str, str], Paper] = field(default_factory=dict)
    fetch_errors: dict[str, str] = field(default_factory=dict)  # by source
    # Claim ID -> the first paper of the main loop that challenged it, and the
    # ID of the investigation row written with that paper.
    triggers: dict[str, PaperRef] = field(default_factory=dict)
    investigations: dict[str, int] = field(default_factory=dict)
    # Claim ID -> every paper of the main loop that challenged it, in order.
    challengers: dict[str, list[PaperRef]] = field(default_factory=dict)
    followed: bool = False  # the one follow-up round has started
    leftover: int = 0  # follow-up candidates of earlier runs claimed by this one
    retried: set[str] = field(default_factory=set)  # claims whose searches ran again
    retried_papers: int = 0  # follow-up papers taken by this run's retries
    pending: list[Candidate] = field(default_factory=list)
    checked: set[int] = field(default_factory=set)  # every source answered
    # Paper ID -> (why its retraction check did not finish, partly checked).
    unchecked: dict[int, tuple[str, bool]] = field(default_factory=dict)


class _State(TypedDict):
    run: Any  # _Run, shared by every node
    work: Any  # _Work or None


# --- small helpers ---


def _describe(error: Exception) -> str:
    """What is stored about an error: never a message that could quote a document."""
    if isinstance(error, _PaperFailed):
        text = str(error)
    elif isinstance(error, _SAFE_MESSAGES):
        text = f"{type(error).__name__}: {error}"
    else:
        text = type(error).__name__
    return text[:_MAX_ERROR] or type(error).__name__


def _named(claim: Claim, text: str) -> bool:
    """Whether the text names the claim's system or one of its aliases."""
    for name in (claim.system, *claim.aliases):
        if name.strip() and re.search(
            rf"(?<!\w){re.escape(name.strip())}(?!\w)", text, re.IGNORECASE
        ):
            return True
    return False


def _systems(claims: list[Claim]) -> dict[str, list[str]]:
    """Each watched system with its names, in claim order, without repeats."""
    systems: dict[str, dict[str, None]] = {}
    for claim in claims:
        names = systems.setdefault(claim.system, {claim.system: None})
        names.update(dict.fromkeys(a for a in claim.aliases if a.strip()))
    return {system: list(names) for system, names in systems.items()}


def _metric_text(name: str, result: Result, minimum: float | None) -> str:
    metric = getattr(result, name)
    if metric is None:
        return f"{name} not reported" + (
            f" (minimum {minimum:.3f})" if minimum is not None else ""
        )
    text = f"{name} {metric.value:.3f}"
    if metric.ci_low is not None and metric.ci_high is not None:
        text += f" (95% CI {metric.ci_low:.3f}-{metric.ci_high:.3f})"
    if minimum is not None:
        text += f" against minimum {minimum:.3f}"
    return text


def _detail(claim: Claim, outcome: Outcome, proposed, fields, result: Result) -> str:
    if outcome == Outcome.CANNOT_COMPARE:
        return (
            "Cannot compare: these fields differ from the claim or are not stated: "
            + ", ".join(fields or ("unknown",))
            + "."
        )
    metrics = "; ".join(
        _metric_text(name, result, minimum)
        for name, minimum in (
            ("sensitivity", claim.min_sensitivity),
            ("specificity", claim.min_specificity),
        )
    )
    if proposed is not None:
        return (
            f"Source not verified; outcome if accepted: {proposed}. {metrics}."
        )
    return f"{outcome}: {metrics}."


def _representative(claim: Claim, results: list[Result], outcome: Outcome) -> int:
    """The result to link for a paper's outcome on a claim."""
    outcomes = [compare(claim, r).outcome for r in results]
    for index, found in enumerate(outcomes):
        if found == outcome:
            return index
    for index, found in enumerate(outcomes):  # ambiguous: any comparable result
        if found not in (Outcome.EXCLUDED, Outcome.CANNOT_COMPARE):
            return index
    return next(i for i, found in enumerate(outcomes) if found != Outcome.EXCLUDED)


# --- discovery ---


def _discover(run: _Run) -> None:
    systems = _systems(run.claims) if run.sources.pubmed is not None else {}
    # Listed as not reached until each is: a budget may end the run in between.
    run.summary.not_searched = list(systems)
    run.summary.drop_not_read = run.sources.drop_folder is not None
    for system, aliases in systems.items():
        _search(run, system, aliases)
    if run.sources.drop_folder is not None:
        _read_drop_folder(run)


def _search(run: _Run, system: str, aliases: list[str]) -> None:
    store, gateway, pubmed = run.store, run.gateway, run.sources.pubmed
    until = run.sources.now()
    mark = store.get_watermark(system)
    since = until - FIRST_LOOKBACK if mark is None else mark - OVERLAP
    note = SearchNote(system=system, since=since, until=until)
    run.summary.searches.append(note)
    run.summary.not_searched.remove(system)

    def search():
        pubmed.max_seconds = min(DEFAULT_MAX_SECONDS, gateway.seconds_left)
        return pubmed.search(aliases, since, until)

    args = {"aliases": aliases, "since": since, "until": until}
    try:
        page = gateway.call("search_pubmed", args, search)
    except (PubMedError, ValueError, OSError, Refused) as error:
        note.error = _describe(error)
        return
    note.found, note.truncated = len(page.pmids), page.truncated
    note.unmatched, note.unmatched_other = page.unmatched, page.unmatched_other
    found = [Candidate(key=f"pmid:{p}", source="pubmed", ref=p) for p in page.pmids]
    note.queued = gateway.write(
        "queue_candidates",
        {"keys": [c.key for c in found]},
        lambda: store.queue_candidates(found),
    )
    if not page.truncated:  # only a complete search moves the watermark
        gateway.write(
            "set_watermark",
            {"system": system, "time": until},
            lambda: store.set_watermark(system, until),
        )
    # Only now: a stop or budget limit above leaves the search marked unfinished.
    note.completed = True


def _read_drop_folder(run: _Run) -> None:
    gateway, folder = run.gateway, run.sources.drop_folder
    synthetic = run.sources.drop_synthetic

    def read():
        budget = min(intake.READ_TIME_BUDGET_SECONDS, gateway.seconds_left)
        return intake.read_folder(folder, synthetic, time_budget=budget)

    args = {"path": str(folder), "synthetic": synthetic}
    try:
        items = gateway.call("read_drop_folder", args, read)
    except (OSError, Refused) as error:
        run.summary.drop_folder_error = _describe(error)
        run.summary.drop_not_read = False  # reported as an error instead
        return
    run.summary.drop_not_read = False
    found, rejected = [], []
    for item in items:
        if item.status == IntakeStatus.FAILED:
            note = SourceNote(source=item.source, reason=item.reason)
            if item.reason in NOT_READ:
                run.summary.not_read.append(note)
            else:
                run.summary.unreadable.append(note)
                rejected.append(note)
            continue
        key = f"drop:{item.paper.content_hash}"
        if key not in run.drop_items:
            run.drop_items[key] = item
            found.append(Candidate(key=key, source="drop", ref=item.source))
    run.read_drops = {c.key: c.ref for c in found}
    if found:
        run.gateway.write(
            "queue_candidates",
            {"keys": [c.key for c in found]},
            lambda: run.store.queue_candidates(found),
        )
    if rejected:
        gateway.write(
            "record_rejections",
            {"files": len(rejected)},
            lambda: _record_rejections(run, rejected),
        )


def _shown_name(path: str) -> str:
    """A rejected file's name as events and tasks may hold it.

    Whoever made the file chose the name, so one that reads as an instruction is
    replaced by a short hash that still tells files apart.
    """
    words = re.sub(r"[-_.,/]+", " ", path)
    if intake.detect_injection(path) or intake.detect_injection(words):
        digest = hashlib.sha256(path.encode("utf-8", "replace")).hexdigest()[:12]
        return f"name withheld {digest}"
    return _clean(path, _MAX_NAME)


def _record_rejections(run: _Run, rejected: list[SourceNote]) -> None:
    """An audit event for each rejected file, and a review task if none is open."""
    synthetic = run.sources.drop_synthetic
    for note in rejected:
        name = _shown_name(note.source)
        run.store.add_event(
            run.run_id,
            actor="intake",
            action="reject_file",
            arguments={"file": name, "synthetic": synthetic},
            decision=Decision.DENIED,
            result=note.reason,
        )
        detail = (
            f"Drop-folder file {name!r} was rejected ({note.reason}); nothing in "
            "it was used."
        )
        if synthetic:
            detail += " Synthetic file."
        open_task(
            run, run.summary.tasks, TaskKind.UNREADABLE_FILE, detail, None, None,
            by_detail=True,
        )


def _check_stored(run: _Run) -> None:
    check_notices(run, run.store.papers())


def _check_filed(run: _Run) -> None:
    """Check the papers this run filed, before it reports what they changed."""
    filed = {n.paper.paper_id for n in run.summary.papers if n.status != "merged"}
    due = filed - run.checked - run.unchecked.keys()
    check_notices(run, [p for p in run.store.papers() if p.id in due], final=True)


def _claim(run: _Run) -> None:
    """Take up to the paper budget's worth of candidates from the queue.

    Of follow-up candidates left from earlier runs, at most MAX_FOLLOWUP_PAPERS.
    """
    for _ in range(run.gateway.budgets.max_new_papers):
        full = run.leftover >= MAX_FOLLOWUP_PAPERS
        candidate = run.gateway.write(
            "update_candidate",
            {"state": CandidateState.PROCESSING},
            lambda: run.store.claim_next(run.run_id, "followup" if full else None),
        )
        if candidate is None:
            break
        run.pending.append(candidate)
        run.leftover += candidate.source == "followup"


def _fetch(run: _Run) -> None:
    """Fetch the claimed PubMed and follow-up candidates, one call for each."""
    _fetch_from(run, "pubmed", run.sources.pubmed, "PubMed")
    _fetch_from(run, "followup", run.sources.followup, "the follow-up source")


def _fetch_from(run: _Run, kind: str, source: Any, name: str) -> None:
    pmids = [
        c.ref
        for c in run.pending
        if c.source == kind and not _verified_copy(run, c.ref)
    ]
    if not pmids:
        return
    gateway = run.gateway
    if source is None:
        run.fetch_errors[kind] = f"{name} is not available in this run"
        return

    def fetch():
        source.max_seconds = min(DEFAULT_MAX_SECONDS, gateway.seconds_left)
        return source.fetch(pmids)

    args = {"pmids": pmids}
    if getattr(source, "synthetic", False):
        args["local_files"] = True
    try:
        papers = gateway.call("fetch_records", args, fetch)
    except (PubMedError, ValueError, OSError, Refused) as error:
        run.fetch_errors[kind] = _describe(error)
        return
    run.fetch_errors.pop(kind, None)  # an earlier failure is not about these
    run.fetched.update({(kind, p.pmid): p for p in papers})


def _follow_up(run: _Run) -> None:
    """The one follow-up step: set aside challenges by retracted papers, retry
    what is due, then search for this run's challenges, take the new papers and
    fetch them.
    """
    run.followed = True
    drop_retracted_challenges(run)
    run_retries(run, retry_full_text)
    run_followup(run)
    _fetch(run)


def _verified_copy(run: _Run, pmid: str) -> Paper | None:
    """A stored paper with this PMID whose text came from PubMed or Crossref."""
    return next((p for p in run.store.find_papers(pmid, None, None) if p.verified), None)


# --- the stages of one paper ---


def _intake(run: _Run, work: _Work) -> None:
    """Get the paper, run the input checks and find any stored copy."""
    candidate = work.candidate
    if candidate.source in ("pubmed", "followup"):
        stored = _verified_copy(run, candidate.ref)
        if stored is not None:
            _merge(work, stored, "already filed from a verified source")
            return
        if candidate.source in run.fetch_errors:
            raise _PaperFailed(run.fetch_errors[candidate.source])
        paper = run.fetched.get((candidate.source, candidate.ref))
        if paper is None:
            raise _PaperFailed("PubMed returned no record for this PMID")
        # fetch does not look for instructions; the detector runs here.
        flags = intake.detect_injection(f"{paper.title}\n{paper.text}")
        reason = "injection: " + ", ".join(flags) if flags else ""
    elif candidate.source == "drop":
        item = run.drop_items.get(candidate.key)
        if item is None:
            if any(n.source == candidate.ref for n in run.summary.not_read):
                raise _NotRead("not read in this run (time or size budget)")
            raise _PaperFailed("the drop-folder file is gone or has changed")
        paper, reason = item.paper, item.reason
        flags = item.status == IntakeStatus.QUARANTINED
    else:
        raise _PaperFailed("unknown candidate source")
    work.paper = paper

    if flags:
        _quarantine(work, reason)
        if not paper.verified:
            return
    matches = run.store.find_papers(paper.pmid, paper.doi, paper.content_hash)
    verified = [m for m in matches if m.verified]
    # A retracted paper adds nothing again, and its stored text is never replaced.
    retracted = [m for m in matches if run.store.is_retracted(m.id)]
    if retracted and not flags:
        _merge(work, retracted[0], "already filed and retracted; nothing is added")
        return
    unverified = [m for m in matches if not m.verified and m not in retracted]
    if paper.verified and unverified:
        work.target = unverified[0]  # verified text wins (Review Focus 5)
    if flags:  # hostile verified text: stored and reported, never read further
        return
    if verified:
        _merge(work, verified[0], "already filed; the stored verified text is kept")
        return
    if unverified and not paper.verified:
        _merge(work, unverified[0], "already filed from another drop-folder file")
        return
    if not paper.text.strip():
        work.status, work.reason, work.done = "excluded", "no_abstract", True


def _quarantine(work: _Work, reason: str) -> None:
    work.status, work.reason, work.done = "quarantined", reason, True
    paper = work.paper
    if not paper.verified:
        # A hostile file's identifiers are kept out of the papers table, so
        # they can never stand for the real paper.
        claimed = [f"PMID {paper.pmid}" if paper.pmid else "", paper.doi or ""]
        work.claimed_ids = " and ".join(c for c in claimed if c)
        work.paper = paper.model_copy(update={"pmid": None, "doi": None})


def _merge(work: _Work, stored: Paper, reason: str) -> None:
    work.merged_into, work.status, work.reason, work.done = stored, "merged", reason, True


def _model_call(run: _Run, action: str, work: _Work, ask: Callable):
    """One model task, each attempt its own gateway call, with the time left."""
    args = {
        "content_hash": work.paper.content_hash,
        "claim_ids": [c.id for c in work.claims],
    }

    def attempt():
        run.model.max_seconds = run.gateway.seconds_left
        return ask(work.paper.text, work.claims)

    work.read_by_model = True
    return with_one_retry(lambda: run.gateway.call(action, args, attempt))


def _screen(run: _Run, work: _Work) -> None:
    named = [c for c in run.claims if _named(c, f"{work.paper.title}\n{work.paper.text}")]
    if not named:
        work.status, work.reason, work.done = "excluded", "names no watched system", True
        return
    work.claims = named
    relevant, reason, _ = _model_call(run, "model_screen", work, run.model.screen)
    if not relevant:
        work.status, work.done = "excluded", True
        work.reason = f"not an accuracy evaluation of a watched system: {reason}"
        work.reason = work.reason[:_MAX_REASON]
    else:
        work.screen_reason = reason[:_MAX_REASON]


def _extract(run: _Run, work: _Work) -> None:
    work.results, _ = _model_call(run, "model_extract", work, run.model.extract)
    work.extracted = len(work.results)


def _verify(run: _Run, work: _Work) -> None:
    work.results, rejected = verify_results(work.results, work.claims, work.paper.text)
    work.rejections += rejected


def _investigate(run: _Run, work: _Work) -> None:
    """Read full text if the abstract's results lack something a claim needs."""
    source, paper = run.sources.fulltext, work.paper
    # Only text that can count in this mode is worth reading further.
    eligible = paper.verified or (run.mode == "sandbox" and paper.synthetic)
    if source is None or not eligible:
        return
    if not needs_full_text(work.claims, work.results):
        return
    found = work.investigation = investigate(
        paper, work.claims, source, run.gateway, run.model, work.results
    )
    if found.quarantine:
        work.results = []  # nothing from this paper is used
        _quarantine(work, found.quarantine)
        return
    work.results, work.found = merge_results(work.claims, work.results, found.results)
    # Numbered after the abstract's results, and said to come from the later step.
    work.rejections += [
        r.model_copy(
            update={
                "result": r.result + work.extracted,
                "reason": f"after reading full text: {r.reason}",
            }
        )
        for r in found.rejections
    ]


def _logged_value(rejection: Rejection) -> str:
    """The rejected value as the audit event may hold it.

    Numbers and controlled values are stored. Anything else is the model's free
    text, which can quote the document, so only its length is.
    """
    name, value = rejection.field.partition(".")[0], rejection.value
    if name in ("sensitivity", "specificity", "condition", "setting", "unit"):
        return value
    if name == "threshold" and _PLAIN_THRESHOLD.fullmatch(value):
        return value
    return f"free text of {len(value)} characters, not stored here"


def _logged_reason(rejection: Rejection) -> str:
    """The reason as the audit event may hold it: no free text, no secrets."""
    reason = rejection.reason
    # The one reason that repeats model text: a custom threshold that is not a number.
    if rejection.field == "threshold" and not _PLAIN_THRESHOLD.fullmatch(rejection.value):
        reason = re.sub(r"(?s)(?<=a threshold of ).*", "that value was used", reason)
    return _clean(reason)


def _no_result(work: _Work) -> None:
    """Say that no extracted result concerns any watched system in the text."""
    if work.candidate.source in ("pubmed", "followup"):
        where, unchecked = "abstract", "full text not checked"
    else:
        where = "drop-folder file's text"
        unchecked = "nothing beyond that file was checked"
    if work.investigation is not None:
        unchecked = (
            "full text not available"
            if work.investigation.unavailable
            else "see what was tried"
        )

    def say(systems: str) -> str:
        if not work.extracted:
            found = f"no sensitivity/specificity for {systems} found in the {where}"
        else:
            found = (
                f"no sensitivity/specificity matched to {systems}: {work.extracted} "
                f"result(s) extracted from the {where}, none naming it or an alias"
            )
        return f"{found}; {unchecked}"

    work.gaps = [(c.id, say(c.system)) for c in work.claims]
    work.reason = say(", ".join(_systems(work.claims)))


def _decide(run: _Run, work: _Work) -> None:
    if not work.results:  # screened in, yet nothing to compare with any claim
        _no_result(work)
        return
    paper = work.paper
    # Live mode never counts synthetic data; R3: synthetic_sandbox is sandbox
    # mode with a synthetic paper.
    trusted = paper.verified and (run.mode == "sandbox" or not paper.synthetic)
    synthetic_sandbox = run.mode == "sandbox" and paper.synthetic
    for claim in work.claims:
        comparison = paper_outcome(claim, work.results)
        if comparison.outcome == Outcome.EXCLUDED:
            continue
        outcome, proposed, task = apply_provenance(comparison, trusted, synthetic_sandbox)
        index = _representative(claim, work.results, comparison.outcome)
        detail = _detail(
            claim, outcome, proposed, comparison.mismatched_fields, work.results[index]
        )
        if task == TaskKind.CANNOT_COMPARE:
            detail = _with_tried(detail, work)
        counts = trusted or synthetic_sandbox
        work.links.append(
            _Link(claim, index, outcome, proposed, task, detail, trusted=counts)
        )


def _with_tried(detail: str, work: _Work) -> str:
    """A cannot_compare detail with what was tried to complete the comparison."""
    if work.investigation is not None:
        tried = "; ".join(work.investigation.tried)
        detail = f"{detail.rstrip('.')}. Tried: {tried}."
    return detail[:_MAX_DETAIL]


def _file(run: _Run, work: _Work) -> None:
    """File the paper in one write, then note it in the summary."""
    key = work.candidate.key
    paper = work.merged_into or work.paper
    tasks: list[TaskNote] = []
    challenged: dict[str, int] = {}  # claim ID -> new investigation row
    challenges: set[str] = set()  # claim IDs this paper challenges
    filed = run.gateway.write(
        "file_paper",
        {"candidate_key": key, "content_hash": paper.content_hash},
        lambda: _file_rows(run, work, tasks, challenged, challenges),
    )
    paper_id, causes = filed
    ref = paper_ref(work.merged_into or work.paper, paper_id)
    status = work.status
    if work.target is not None and status == "filed":
        status = "replaced"
    run.summary.papers.append(
        PaperNote(
            candidate=key,
            paper=ref,
            status=status,
            reason=work.reason,
            screen_reason=work.screen_reason,
            outcomes={link.claim.id: link.outcome for link in work.links},
        )
    )
    for note in tasks:
        note.paper = ref
    if status == "replaced":  # new identifiers: its retraction check is due again
        run.checked.discard(paper_id)
        run.unchecked.pop(paper_id, None)
    run.summary.tasks += tasks
    if work.investigation is not None:
        run.summary.investigations.append(
            InvestigationNote(
                paper=ref, tried=work.investigation.tried, found=work.found
            )
        )
    run.summary.rejections += [
        RejectionNote(paper=ref, **r.model_dump()) for r in work.rejections
    ]
    for claim_id in causes:
        run.causes.setdefault(claim_id, {})[paper_id] = ref
    for claim_id, row in challenged.items():
        run.triggers[claim_id], run.investigations[claim_id] = ref, row
    for claim_id in challenges:
        run.challengers.setdefault(claim_id, []).append(ref)


def _file_rows(
    run: _Run,
    work: _Work,
    tasks: list[TaskNote],
    challenged: dict[str, int],
    challenges: set[str],
) -> tuple[int, set[str]]:
    """Everything one paper writes. Runs inside the file_paper transaction."""
    store, gateway, run_id = run.store, run.gateway, run.run_id
    before = {c.id: claim_counts(run.store, c) for c in store.claims()}
    # Read before replace_paper stops the old text's evidence counting.
    kept = _kept_decisions(run, work)
    for claim_id in kept:
        said = f"a reviewer's decision on the same finding is kept for claim {claim_id}"
        work.reason = "; ".join(filter(None, (work.reason, said)))
    if work.merged_into is not None:
        paper_id = work.merged_into.id
        detail = f"{work.reason} (candidate from {work.candidate.source})"
        store.log_paper(paper_id, run_id, "merged", detail)
    else:
        if work.target is not None:
            paper_id = work.target.id
            store.replace_paper(paper_id, work.paper)
            store.log_paper(
                paper_id, run_id, "replaced",
                f"verified text from {work.paper.source} replaced unverified text",
            )
        else:
            paper_id = store.add_paper(work.paper)
        model = run.model.label if work.read_by_model else ""
        screening = f"screening: {work.screen_reason}" if work.screen_reason else ""
        reason = "; ".join(filter(None, (work.reason, screening)))
        store.log_paper(paper_id, run_id, work.status, reason, model)

    result_ids = [store.add_result(paper_id, r) for r in work.results]
    for link in work.links:
        decided = kept.get(link.claim.id)
        if decided is not None:  # filed as the reviewer left it, with no new task
            link.outcome, link.task = decided.outcome, None
        _file_link(run, tasks, link, paper_id, result_ids[link.result])
        dismissed = decided is not None and not decided.active
        if dismissed:
            store.apply_change(paper_id, link.claim.id, EvidenceChange(active=False))
        # A follow-up paper never starts a follow-up, in this run or a later
        # one, and neither does evidence that does not count.
        starts = (
            work.candidate.source != "followup"
            and not dismissed
            and link.trusted
            and link.outcome in CHALLENGES
        )
        if starts:
            challenges.add(link.claim.id)
        if starts and link.claim.id not in run.triggers:
            # Recorded now, so that it is kept if the round never runs.
            challenged[link.claim.id] = record_challenge(run, link.claim.id, paper_id)
    for claim_id, detail in work.gaps:  # a task with no evidence row
        detail = _with_tried(detail, work)
        open_task(run, tasks, TaskKind.CANNOT_COMPARE, detail, paper_id, claim_id)
    if work.status == "quarantined":
        detail = _quarantine_detail(work.reason)
        if work.claimed_ids:
            detail += f" The file claims {work.claimed_ids}; that is not trusted."
        open_task(run, tasks, TaskKind.QUARANTINE, detail[:2000], paper_id, None)
    if work.investigation is not None and work.investigation.unread:
        _record_unread_claims(run, work, paper_id)
    _log_rejections(run, paper_id, work.rejections)
    update_statuses(run, f"run {run_id} filed paper {paper_id}")
    gateway.write(
        "update_candidate",
        {"state": CandidateState.DONE, "key": work.candidate.key},
        lambda: store.finish_candidate(work.candidate.key, CandidateState.DONE),
    )
    # The paper caused a change to each claim whose status or counts it moved.
    causes = {
        c.id for c in store.claims() if claim_counts(store, c) != before.get(c.id)
    }
    return paper_id, causes


def _kept_decisions(run: _Run, work: _Work) -> dict[str, Evidence]:
    """By claim ID, the evidence as a reviewer left it, for each claim about which
    the replacing text reports the very finding that was decided on.

    A decision about the source alone is not one about a finding: verified text
    answers that question itself. A different finding is judged afresh.
    """
    if work.target is None:
        return {}
    store, paper_id = run.store, work.target.id
    old = [result for _, result in store.paper_results(paper_id)]
    kept = {}
    for link in work.links:
        claim = link.claim
        decided = any(
            store.has_decided_task(kind, paper_id, claim.id) for kind in _FINDING_TASKS
        )
        if not (decided and link.trusted and link.proposed is None):
            continue
        if _finding(claim, work.results) != _finding(claim, old):
            continue
        found = store.linked_result(claim.id, paper_id, True) or store.linked_result(
            claim.id, paper_id, False
        )
        if found is not None:
            kept[claim.id] = found[0]
    return kept


def _finding(claim: Claim, results: list[Result]) -> set[tuple]:
    """What a paper's comparable results report on a claim: fields and values."""
    return {
        (
            r.condition,
            r.setting,
            r.threshold,
            r.unit,
            r.sensitivity and r.sensitivity.value,
            r.specificity and r.specificity.value,
        )
        for r in results
        if compare(claim, r).outcome
        not in (Outcome.EXCLUDED, Outcome.CANNOT_COMPARE)
    }


def _file_link(
    run: _Run, tasks: list[TaskNote], link: _Link, paper_id: int, result_id: int
) -> None:
    """Link one result as evidence and open its task. Runs inside file_paper."""
    # An outcome that is not comparable has no proposal, whatever the source.
    verified = link.proposed is None and link.trusted
    args = {
        "claim_id": link.claim.id,
        "result_id": result_id,
        "outcome": link.outcome,
        "verified": verified,
        "proposed_outcome": link.proposed,
    }
    run.gateway.write(
        "link_evidence",
        args,
        lambda: run.store.link_evidence(
            link.claim.id,
            result_id,
            link.outcome,
            verified=verified,
            proposed_outcome=link.proposed,
        ),
    )
    if link.task is not None:
        open_task(run, tasks, link.task, link.detail, paper_id, link.claim.id)


def _quarantine_detail(reason: str) -> str:
    return f"Instruction-like text found ({reason}); never used as evidence."


def _record_unread_claims(run: _Run, work: _Work, paper_id: int) -> None:
    """Schedule another reading for each claim the paper cannot be compared with
    only for want of what its full text might state.
    """
    waiting = {claim_id for claim_id, _ in work.gaps} | {
        link.claim.id for link in work.links if link.outcome == Outcome.CANNOT_COMPARE
    }
    for claim in work.claims:
        if claim.id in waiting and could_complete(claim, work.results):
            record_unread(run, claim.id, paper_id)


def _log_rejections(run: _Run, paper_id: int, rejections: list[Rejection]) -> None:
    """An audit event for each rejected value (spec section 6). Inside a write."""
    for rejection in rejections:
        run.store.add_event(
            run.run_id,
            actor="verifier",
            action="verify_value",
            arguments={
                "paper_id": paper_id,
                "field": rejection.field,
                "result": rejection.result,
                "value": _logged_value(rejection),
            },
            decision=Decision.DENIED,
            result=_logged_reason(rejection),
        )


# --- reading a stored paper's full text again ---


def retry_full_text(run: _Run, investigation: dict) -> bool:
    """Read again the full text of a paper that could not be compared.

    `investigation` is a due `fulltext` row; the one reading serves every such row
    of its paper. It goes through `investigate`, so the injection detector and
    every check of a first reading apply. What becomes comparable is added, with
    its evidence, in one `file_paper` write, which also retires the paper's
    cannot_compare for that claim. A claim still not comparable gets a new task
    that says what was tried, unless a reviewer closed its task: acknowledging
    it does not stop the retries, but it is never asked again. Nothing here
    starts a follow-up. `Stopped` and `BudgetExceeded` pass through; any other
    error fails this reading alone.

    Returns False, with the paper's rows closed, if its text cannot count in this
    mode, so that nothing was read.
    """
    store = run.store
    paper_id = investigation["paper_id"]
    paper = next(p for p in store.papers() if p.id == paper_id)
    rows = [
        row
        for row in store.investigations("pending", "open")
        if row["kind"] == "fulltext"
        and row["paper_id"] == paper_id
        and row["run_id"] < run.run_id
        and row["retries"] < MAX_RETRIES
    ]
    # As for a first reading: only text that can count in this mode.
    if not (paper.verified or (run.mode == "sandbox" and paper.synthetic)):
        for row in rows:
            resolve(run, row, "not_eligible")
        return False
    now = run.sources.now()
    for row in rows:
        start_retry(run, row, now)
    note = InvestigationNote(paper=paper_ref(paper), retry=rows[0]["retries"])
    run.summary.investigations.append(note)
    try:
        _read_again(run, paper, rows, note)
    except (Stopped, BudgetExceeded):
        raise
    except Exception as error:
        note.tried.append(f"the retry failed: {_describe(error)}")
    return True


def _with_pmcid(run: _Run, paper: Paper) -> Paper:
    """The paper with the PMCID its PubMed record may have gained since.

    Only that identifier is taken from the record: the stored text stays.
    """
    source = run.sources.pubmed
    if paper.pmcid or source is None or not paper.pmid:
        return paper
    if not (paper.verified and paper.source.startswith("pubmed")):
        return paper

    def fetch():
        source.max_seconds = min(DEFAULT_MAX_SECONDS, run.gateway.seconds_left)
        return source.fetch([paper.pmid])

    try:
        records = run.gateway.call("fetch_records", {"pmids": [paper.pmid]}, fetch)
    except (PubMedError, ValueError, OSError, Refused):
        return paper
    pmcid = next((r.pmcid for r in records if r.pmid == paper.pmid), None)
    return paper.model_copy(update={"pmcid": pmcid}) if pmcid else paper


def _read_again(
    run: _Run, paper: Paper, rows: list[dict], note: InvestigationNote
) -> None:
    store = run.store
    named = [c for c in run.claims if _named(c, f"{paper.title}\n{paper.text}")]
    targets = [c for c in named if c.id in {row["claim_id"] for row in rows}]
    # Only results that the stored text itself bears out: a replaced paper still
    # holds the results of the text it had before.
    stored = [
        (result_id, result)
        for result_id, result in store.paper_results(paper.id)
        if verify_result(result, paper.text)[0] == result
    ]
    old = [result for _, result in stored]
    current = _with_pmcid(run, paper)
    found = investigate(
        current, named, run.sources.fulltext, run.gateway, run.model, old
    )
    note.tried = found.tried
    work = _Work(
        Candidate(key=f"retry:{paper.id}", source="retry", ref=str(paper.id)),
        paper=current,
        claims=targets,
        investigation=found,
    )
    if found.quarantine:
        _quarantine_stored(run, work, rows)
        return
    work.results, note.found = merge_results(named, old, found.results)
    work.rejections = [
        r.model_copy(
            update={
                "result": r.result + len(old),
                "reason": f"after reading full text again: {r.reason}",
            }
        )
        for r in found.rejections
    ]
    if work.results:
        _decide(run, work)
    details = {
        x.claim.id: x.detail
        for x in work.links
        if x.outcome == Outcome.CANNOT_COMPARE
    }
    work.links = [x for x in work.links if x.outcome != Outcome.CANNOT_COMPARE]
    compared = {link.claim.id for link in work.links}
    # Done with: the claims now compared, or all of them once the text was read.
    done = [r for r in rows if r["claim_id"] in compared or not found.unread]
    stale = _stale_tasks(run, work, rows, compared, details)
    waiting = _waiting(run, paper.id)  # a closed task is not written about
    stale = {claim_id: said for claim_id, said in stale.items() if claim_id in waiting}
    if work.links:
        _file_again(run, work, stored, done, stale)
    else:
        _close_uncompared(run, work, rows, done, stale)
    run.summary.rejections += [
        RejectionNote(paper=note.paper, **r.model_dump()) for r in work.rejections
    ]


def _stale_tasks(
    run: _Run,
    work: _Work,
    rows: list[dict],
    compared: set[str],
    details: dict[str, str],
) -> dict[str, str]:
    """By claim ID, a new task detail for each claim still not comparable whose
    open task is out of date.

    It is if the text was read, which may change what differs, or if it does not
    say what this reading tried. `details` are those of the claims for which the
    paper has a result.
    """
    paper_id, found = work.paper.id, work.investigation
    shown = {
        task["claim_id"]: task["detail"]
        for task in run.store.tasks("open")
        if task["paper_id"] == paper_id and task["kind"] == TaskKind.CANNOT_COMPARE
    }
    claims = {claim.id: claim for claim in work.claims}
    steps = "; ".join(found.tried)
    stale = {}
    for claim_id in (row["claim_id"] for row in rows):
        if claim_id in compared or claim_id not in claims:
            continue
        if found.unread and steps in shown.get(claim_id, ""):
            continue
        stale[claim_id] = details.get(claim_id) or _with_tried(
            "Cannot compare: no sensitivity/specificity result for "
            f"{claims[claim_id].system} was found in this paper.",
            work,
        )
    return stale


def _waiting(run: _Run, paper_id: int) -> set[str]:
    """The claims for which the paper's cannot_compare task is open."""
    return {
        task["claim_id"]
        for task in run.store.tasks("open")
        if task["paper_id"] == paper_id and task["kind"] == TaskKind.CANNOT_COMPARE
    }


def _replace_task(
    run: _Run, tasks: list[TaskNote], paper_id: int, claim_id: str, detail: str
) -> None:
    """Supersede an open cannot_compare task and open one with this detail.

    Runs inside a write, so a reviewer's decision cannot slip in: a task that is
    no longer open stays as it was left, and nothing is opened.
    """
    if claim_id not in _waiting(run, paper_id):
        return
    run.store.supersede_comparison_task(paper_id, claim_id)
    open_task(run, tasks, TaskKind.CANNOT_COMPARE, detail, paper_id, claim_id)


def _close_uncompared(
    run: _Run, work: _Work, rows: list[dict], done: list[dict], stale: dict[str, str]
) -> None:
    """Write a reading that made nothing comparable.

    Each claim's new task goes in one write with the update of its row. What
    verification rejected goes with the first closing: values are rejected only
    from text that was read, so then there is a row to close.
    """
    paper = work.paper
    tasks: list[TaskNote] = []
    for row in rows:

        def also(claim_id=row["claim_id"], first=row in done[:1]) -> None:
            if claim_id in stale:
                _replace_task(run, tasks, paper.id, claim_id, stale[claim_id])
            if first:
                _log_rejections(run, paper.id, work.rejections)

        if row in done:
            resolve(run, row, "full_text_read", also)
        elif row["claim_id"] in stale:
            update_task(run, row, also)
    for task in tasks:
        task.paper = paper_ref(paper)
    run.summary.tasks += tasks


def _file_again(
    run: _Run,
    work: _Work,
    stored: list[tuple[int, Result]],
    done: list[dict],
    stale: dict[str, str],
) -> None:
    """Add what a second reading made comparable, in one file_paper write."""
    store, paper = run.store, work.paper
    reason = "full text read on a retry"
    tasks: list[TaskNote] = []

    def write() -> None:
        ids = []
        for result in work.results:
            known = next((i for i, old in stored if old == result), None)
            ids.append(store.add_result(paper.id, result) if known is None else known)
        store.set_pmcid(paper.id, paper.pmcid)
        for link in work.links:
            store.supersede_comparison(paper.id, link.claim.id)
            _file_link(run, tasks, link, paper.id, ids[link.result])
        for claim_id, detail in stale.items():
            _replace_task(run, tasks, paper.id, claim_id, detail)
        for row in done:
            resolve(run, row, "paper_compared")
        _log_rejections(run, paper.id, work.rejections)
        store.log_paper(paper.id, run.run_id, "filed", reason, run.model.label)

    outcomes = {link.claim.id: link.outcome for link in work.links}
    _write_again(run, work, write, tasks, "filed", reason, outcomes)


def _quarantine_stored(run: _Run, work: _Work, rows: list[dict]) -> None:
    """Full text read on a retry holds instructions: stop using the paper."""
    store, paper = run.store, work.paper
    reason = work.investigation.quarantine
    tasks: list[TaskNote] = []

    def write() -> None:
        store.deactivate_paper(paper.id)
        store.log_paper(paper.id, run.run_id, "quarantined", reason)
        detail = _quarantine_detail(reason)
        open_task(run, tasks, TaskKind.QUARANTINE, detail, paper.id, None)
        for row in rows:
            resolve(run, row, "paper_quarantined")

    _write_again(run, work, write, tasks, "quarantined", reason, {})


def _write_again(
    run: _Run,
    work: _Work,
    rows: Callable[[], None],
    tasks: list[TaskNote],
    status: str,
    reason: str,
    outcomes: dict[str, Outcome],
) -> None:
    """One file_paper write about a stored paper, then its note in the summary.

    The paper is listed with the run's papers, so that the end retraction check
    covers it.
    """
    store, paper = run.store, work.paper

    def write() -> set[str]:
        before = {c.id: claim_counts(store, c) for c in store.claims()}
        rows()
        update_statuses(run, f"run {run.run_id} read paper {paper.id} again")
        return {
            c.id for c in store.claims() if claim_counts(store, c) != before.get(c.id)
        }

    args = {"candidate_key": work.candidate.key, "content_hash": paper.content_hash}
    causes = run.gateway.write("file_paper", args, write)
    ref = paper_ref(paper)
    run.unchecked.pop(paper.id, None)  # unanswered at the start: asked again
    run.summary.papers.append(
        PaperNote(
            candidate=work.candidate.key,
            paper=ref,
            status=status,
            reason=reason,
            outcomes=outcomes,
        )
    )
    for task in tasks:
        task.paper = ref
    run.summary.tasks += tasks
    for claim_id in causes:
        run.causes.setdefault(claim_id, {})[paper.id] = ref


def _fail(run: _Run, work: _Work) -> None:
    candidate, error = work.candidate, work.error
    if work.not_read:
        run.gateway.write(
            "update_candidate",
            {"state": CandidateState.QUEUED, "key": candidate.key},
            lambda: run.store.requeue_candidate(candidate.key),
        )
        return
    state = run.gateway.write(
        "update_candidate",
        {"state": CandidateState.FAILED, "key": candidate.key, "error": error},
        lambda: run.store.finish_candidate(candidate.key, CandidateState.FAILED, error),
    )
    note = CandidateNote(
        key=candidate.key,
        source=candidate.source,
        ref=candidate.ref,
        state=state,
        attempts=candidate.attempts,
        error=error,
    )
    summary = run.summary
    (summary.abandoned if state == CandidateState.ABANDONED else summary.failed).append(note)


# --- the graph ---

_STAGES = ("intake", "screen", "extract", "verify", "investigate", "decide")
_STAGE_FUNCTIONS = {
    "intake": _intake,
    "screen": _screen,
    "extract": _extract,
    "verify": _verify,
    "investigate": _investigate,
    "decide": _decide,
    "file": _file,
}


def _run_node(fn: Callable[[_Run], None]):
    def node(state: _State) -> dict:
        fn(state["run"])
        return {}

    return node


def _stage_node(fn: Callable[[_Run, _Work], None]):
    """A stage of one paper. An error fails that paper alone."""

    def node(state: _State) -> dict:
        work = state["work"]
        try:
            fn(state["run"], work)
        except (Stopped, BudgetExceeded):
            raise
        except Exception as error:
            work.error = _describe(error)
            work.not_read = isinstance(error, _NotRead)
        return {}

    return node


def _next(state: _State) -> dict:
    pending = state["run"].pending
    return {"work": _Work(pending.pop(0)) if pending else None}


def _route_next(state: _State) -> str:
    if state["work"] is not None:
        return "intake"
    return END if state["run"].followed else "followup"


def _route_after(following: str):
    def route(state: _State) -> str:
        work = state["work"]
        if work.error:
            return "fail"
        return "file" if work.done else following

    return route


def _graph():
    graph = StateGraph(_State)
    graph.add_node("discover", _run_node(_discover))
    graph.add_node("notices", _run_node(_check_stored))
    graph.add_node("claim", _run_node(_claim))
    graph.add_node("fetch", _run_node(_fetch))
    graph.add_node("next", _next)
    graph.add_node("followup", _run_node(_follow_up))
    for name, fn in _STAGE_FUNCTIONS.items():
        graph.add_node(name, _stage_node(fn))
    graph.add_node("fail", lambda state: _fail(state["run"], state["work"]) or {})
    graph.add_edge(START, "discover")
    graph.add_edge("discover", "notices")
    graph.add_edge("notices", "claim")
    graph.add_edge("claim", "fetch")
    graph.add_edge("fetch", "next")
    graph.add_conditional_edges("next", _route_next, ["intake", "followup", END])
    graph.add_edge("followup", "next")
    for name, following in zip(_STAGES, (*_STAGES[1:], "file")):
        graph.add_conditional_edges(name, _route_after(following), [following, "file", "fail"])
    graph.add_conditional_edges(
        "file", lambda s: "fail" if s["work"].error else "next", ["fail", "next"]
    )
    graph.add_edge("fail", "next")
    return graph.compile()


_GRAPH = _graph()


# --- the run ---


def run_pipeline(
    run_id: int,
    store: Store,
    gateway: Gateway,
    sources: Sources,
    model: Model,
    mode: str,
    *,
    output_dir: str | Path | None = None,
) -> RunSummary:
    """Do one run's work and end the run.

    `gateway` is the run's only Gateway. `model` is any `Model` (RecordedModel
    in sandbox mode, HaikuModel live); its `label` is stored with what it read.
    `mode` is "sandbox" (synthetic papers count fully, labelled synthetic) or
    "live" (only verified, non-synthetic text counts).

    With `output_dir`, the brief (`brief-run-<id>.md`) and the trace
    (`trace-run-<id>.jsonl`) are written there, also after a budget stop, when
    they are marked partial. The run is then finished as completed or
    budget_exhausted. After a stop nothing more is committed and the summary's
    state is stopped. A brief written by then is relabelled not final, and a
    stop that lands after both files are written has the trace written again
    with the stopped state; if either cannot be done, `end_reason` says so. The
    summary names only files that exist. Any other error finishes the run as
    failed and is raised.
    """
    try:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        summary = RunSummary(
            run_id=run_id, mode=mode, model=model.label, state=RunState.RUNNING
        )
        run = _Run(run_id, store, gateway, sources, model, mode, summary)
        return _execute(run, output_dir)
    except BaseException as error:
        # Whatever went wrong, the run must not stay running: that would refuse
        # every later run. A stopped run keeps its state (finish_run ignores it).
        try:
            state = store.finish_run(run_id, RunState.FAILED)
            if output_dir is not None:  # a brief written before this says otherwise
                retract_brief(Path(output_dir) / f"brief-run-{run_id}.md", state)
        except Exception as finishing:
            error.add_note(
                f"finishing run {run_id} as failed also failed: "
                f"{type(finishing).__name__}"
            )
        raise


def _out_of_budget(summary: RunSummary, error: BudgetExceeded) -> RunState:
    summary.partial, summary.end_reason = True, str(error)
    return RunState.BUDGET_EXHAUSTED


def _execute(run: _Run, output_dir: str | Path | None) -> RunSummary:
    """The run's work, outputs and ending. Errors other than a stop propagate."""
    store, summary = run.store, run.summary
    final = RunState.COMPLETED
    try:
        run.claims = store.claims()
        run.before = {c.id: claim_counts(run.store, c) for c in run.claims}
        papers = run.gateway.budgets.max_new_papers + MAX_FOLLOWUP_PAPERS
        limit = 20 + 10 * (papers + 1)
        try:
            _GRAPH.invoke({"run": run, "work": None}, {"recursion_limit": limit})
        except BudgetExceeded as error:
            final = _out_of_budget(summary, error)
        # Also after a budget stop: a filed paper must not count if retracted.
        try:
            _check_filed(run)
            # Close what the run resolved. A used-up budget leaves it to the next.
            if not run.gateway.exhausted:
                settle(run)
        except BudgetExceeded as error:
            if final == RunState.COMPLETED:
                final = _out_of_budget(summary, error)
    except Stopped as stop:
        summary.state, summary.end_reason = RunState.STOPPED, str(stop)
        return summary
    _complete(run)
    summary.state = final
    try:
        if output_dir is not None:
            _write_outputs(run, Path(output_dir))
    except Stopped as stop:
        summary.state, summary.end_reason = RunState.STOPPED, str(stop)
        # The brief may already be written, saying the run completed.
        _correct_outputs(run, rewrite_trace=False)
        return summary
    summary.state = store.finish_run(run.run_id, final)
    if summary.state != final:  # ended elsewhere, after the outputs were written
        summary.partial = True
        summary.end_reason = f"run {run.run_id} is {summary.state}"
        if output_dir is not None:
            _correct_outputs(run, rewrite_trace=True)
    return summary


def _correct_outputs(run: _Run, rewrite_trace: bool) -> None:
    """Make the files of a run that was ended elsewhere say how it ended.

    It commits nothing. A file that cannot be corrected does not change how the
    run ended: the summary's end_reason says that it was not.
    """
    summary = run.summary
    brief = Path(summary.brief_path)

    def cannot(what: str, error: OSError) -> None:
        summary.end_reason += (
            f"; its {what} could not be corrected ({type(error).__name__})"
        )

    try:
        retract_brief(brief, summary.state)
    except OSError as error:
        cannot("brief", error)
    if rewrite_trace:
        try:
            export_trace(run.run_id, summary.trace_path, run.store, summary)
        except OSError as error:
            cannot("trace", error)
    written = [path for path in (brief, not_final_path(brief)) if path.exists()]
    summary.brief_path = str(written[0]) if written else None
    if not Path(summary.trace_path).exists():
        summary.trace_path = None


def _complete(run: _Run) -> None:
    """Fill in what the summary reports about the store after the run."""
    store, summary = run.store, run.summary
    for claim in store.claims():
        after = claim_counts(run.store, claim)
        before = run.before.get(claim.id, (ClaimStatus.INSUFFICIENT, 0, 0))
        if after != before:
            summary.claim_changes.append(
                ClaimChange(
                    claim_id=claim.id,
                    system=claim.system,
                    status_before=before[0],
                    status_after=after[0],
                    supporting_before=before[1],
                    supporting_after=after[1],
                    contesting_before=before[2],
                    contesting_after=after[2],
                    papers=list(run.causes.get(claim.id, {}).values()),
                )
            )
        if claim.status in (ClaimStatus.CONTESTED, ClaimStatus.AWAITING_REVIEW):
            summary.unresolved_claims[claim.id] = claim.status
    unfinished_checks(run)
    unfinished_followups(run)
    _add_abandoned_at_start(run)
    known = {c.key for c in store.candidates(*CandidateState)}
    summary.not_queued = [ref for key, ref in run.read_drops.items() if key not in known]
    waiting = store.candidates(
        CandidateState.QUEUED, CandidateState.PROCESSING, CandidateState.FAILED
    )
    tried = {n.key for n in summary.failed}
    summary.still_queued = [
        CandidateNote(
            key=c.key,
            source=c.source,
            ref=c.ref,
            state=c.state,
            attempts=c.attempts,
            error=c.last_error,
        )
        for c in waiting
        if c.key not in tried
        # One left processing by a budget stop gets its attempt back next run.
        and (c.attempts < MAX_ATTEMPTS or c.state == CandidateState.PROCESSING)
    ]
    summary.open_tasks = store.open_task_count()
    summary.model_calls = sum(
        e.action in MODEL_ACTIONS and e.decision == Decision.STARTED
        for e in store.events(run.run_id)
    )
    summary.cost_usd = run.gateway.cost_usd


def _add_abandoned_at_start(run: _Run) -> None:
    """List the candidates that were abandoned as this run started."""
    keys = {
        e.arguments["key"]
        for e in run.store.events(run.run_id)
        if e.action == ABANDON_ACTION
    }
    run.summary.abandoned += [
        CandidateNote(
            key=c.key,
            source=c.source,
            ref=c.ref,
            state=c.state,
            attempts=c.attempts,
            error=c.last_error,
        )
        for c in run.store.candidates(CandidateState.ABANDONED)
        if c.key in keys
    ]


def _write_outputs(run: _Run, folder: Path) -> None:
    summary = run.summary
    brief = folder / f"brief-run-{run.run_id}.md"
    trace = folder / f"trace-run-{run.run_id}.jsonl"
    summary.brief_path, summary.trace_path = str(brief), str(trace)
    run.gateway.write("write_brief", {"path": str(brief)}, lambda: write_brief(summary, brief))
    run.gateway.write(
        "export_trace",
        {"path": str(trace)},
        lambda: export_trace(run.run_id, trace, run.store, summary),
    )
