"""One bounded follow-up search round for claims a new paper challenged (spec 7a).

Code builds the searches from a claim's fields and the constants here: no text of
a paper or of the model ever writes one. The model only picks which of them run.
At most MAX_FOLLOWUP_PAPERS new papers are then queued and claimed, and the
pipeline puts them through the same stages as any other paper. Their results
start no further follow-up, and no watermark moves.

Each challenge is stored as a `pending` investigation with the paper that made
it (`record_challenge`). The round opens it with the searches that ran; one that
never ran stays `pending`. A paper that cannot be compared because its full text
was not read is stored as a `fulltext` investigation (`record_unread`).

Unresolved investigations are retried by later runs, RETRY_AFTER apart and at
most MAX_RETRIES times (`run_retries`, the first part of the follow-up step). A
retry is counted as it starts, so one that a stop or a crash cuts short is used
up; one that cannot start in a run is not counted and stays due. `settle` closes
investigations: `resolved` once there is nothing left to resolve (or an older one
covers it), `exhausted` once the retries are used.

`run` is the pipeline's run. Every search and model call is a Gateway.call and
every write a Gateway.write.
"""

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from evidencepulse.domain import (
    Candidate,
    CandidateState,
    Claim,
    ClaimStatus,
    Condition,
    FollowupNote,
    FollowupSearch,
    ModelError,
    Outcome,
    Paper,
    PubMedError,
    Query,
    Refused,
    SearchPage,
    Setting,
    TaskKind,
    UnresolvedNote,
)
from evidencepulse.intake import content_hash
from evidencepulse.investigate import MIN_MODEL_CALLS_LEFT
from evidencepulse.ledger import paper_ref
from evidencepulse.model import with_one_retry
from evidencepulse.notices import check_before_follow_up
from evidencepulse.pubmed import DEFAULT_MAX_SECONDS
from evidencepulse.store import MAX_RETRIES

MAX_FOLLOWUP_PAPERS = 5  # new papers a run takes, over all its follow-ups
FOLLOWUP_LOOKBACK = timedelta(days=1825)  # how far back every follow-up searches
UNRESOLVED = (ClaimStatus.CONTESTED, ClaimStatus.AWAITING_REVIEW)
CHALLENGES = (Outcome.CONTESTS, Outcome.POSSIBLE_CHALLENGE)
RETRY_AFTER = timedelta(hours=24)  # then at most MAX_RETRIES retries
MAX_FILE_BYTES = 1024 * 1024  # of the sandbox's search file

# The only terms besides the claim's names: one group for each condition and
# setting. A value without an entry gets no search of its own.
_CONDITION_GROUPS = {
    Condition.REFERABLE_DR: '"referable diabetic retinopathy" OR "referable DR"',
    Condition.MORE_THAN_MILD_DR: (
        '"more than mild diabetic retinopathy" OR "more-than-mild" OR "mtmDR"'
    ),
    Condition.VISION_THREATENING_DR: (
        '"vision-threatening diabetic retinopathy" OR "sight-threatening" OR "vtDR"'
    ),
    Condition.ANY_DR: '"any diabetic retinopathy" OR "diabetic retinopathy"',
}
_SETTING_GROUPS = {
    Setting.PRIMARY_CARE: '"primary care" OR "general practice" OR "family practice"',
    Setting.EYE_CLINIC: '"eye clinic" OR "ophthalmology clinic"',
    Setting.COMMUNITY_SCREENING: (
        '"community screening" OR "community-based screening"'
    ),
    Setting.RETROSPECTIVE_DATASET: '"retrospective" OR "dataset"',
}
_VALIDATION_GROUP = '"validation" OR "diagnostic accuracy"'


def build_queries(claim: Claim) -> list[Query]:
    """The follow-up searches for a claim; the first is the names alone."""
    names = [name for name in (claim.system, *claim.aliases) if name.strip()]
    names = list(dict.fromkeys(names))
    wanted = (
        ("all", "The system's names only", []),
        (
            "condition",
            "The names and the claim's condition",
            [_CONDITION_GROUPS.get(claim.condition)],
        ),
        (
            "setting",
            "The names and the claim's setting",
            [_SETTING_GROUPS.get(claim.setting)],
        ),
        ("validation", "The names and validation or accuracy", [_VALIDATION_GROUP]),
    )
    return [
        Query(id=query_id, label=label, aliases=names, groups=groups)
        for query_id, label, groups in wanted
        if None not in groups
    ]


# --- sources ---


class SearchSource(Protocol):
    """PubMed, or what stands in for it. Failures are PubMedError, OSError or
    ValueError. A source of synthetic files sets `synthetic` to True.
    """

    def search(
        self,
        aliases: list[str],
        since: datetime,
        until: datetime,
        groups: Sequence[str],
    ) -> SearchPage: ...

    def fetch(self, pmids: list[str]) -> list[Paper]: ...


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    pmid: str
    title: str
    text: str


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    synthetic: Literal[True]
    label: str
    papers: list[_Record]


class LocalSearch:
    """Synthetic search results and papers from `search.json`, for the sandbox.

    A paper matches if its title or text holds one of the names and, for each
    group, one of its terms. Dates are ignored. Its papers are synthetic and
    unverified. A missing or unusable file is an OSError or a ValueError.
    """

    synthetic = True

    def __init__(self, directory: str | Path):
        self.path = Path(directory) / "search.json"

    def _records(self) -> list[_Record]:
        with self.path.open("rb") as file:
            body = file.read(MAX_FILE_BYTES + 1)
        if len(body) > MAX_FILE_BYTES:
            raise ValueError("the search file is too large")
        return _File.model_validate_json(body).papers

    def search(
        self,
        aliases: list[str],
        since: datetime,
        until: datetime,
        groups: Sequence[str] = (),
    ) -> SearchPage:
        wanted = [aliases] + [group.split(" OR ") for group in groups]
        found = []
        for record in self._records():
            text = f"{record.title}\n{record.text}".casefold()
            if all(
                any(term.strip(' "').casefold() in text for term in terms)
                for terms in wanted
            ):
                found.append(record.pmid)
        return SearchPage(pmids=found, total=len(found), truncated=False)

    def fetch(self, pmids: list[str]) -> list[Paper]:
        records = {record.pmid: record for record in self._records()}
        return [
            Paper(
                pmid=pmid,
                content_hash=content_hash(records[pmid].text),
                title=records[pmid].title,
                text=records[pmid].text,
                source=f"sandbox:followup/{pmid}",
                verified=False,
                synthetic=True,
            )
            for pmid in pmids
            if pmid in records
        ]


# --- the round inside a run ---


def _choose(run, claim: Claim, note: FollowupNote) -> list[Query]:
    """The searches the model picks; the names-only one if it picks none."""
    offered = build_queries(claim)
    args = {"claim_id": claim.id, "query_ids": [q.id for q in offered]}

    def attempt():
        run.model.max_seconds = run.gateway.seconds_left
        return run.model.choose_queries(claim, offered)

    try:
        ids, _ = with_one_retry(
            lambda: run.gateway.call("model_choose_queries", args, attempt)
        )
        chosen = [query for query in offered if query.id in ids]
    except ModelError:
        chosen = []
    if not chosen:
        chosen, note.fallback = offered[:1], True
    note.chosen = [query.id for query in chosen]
    return chosen


def _is_new(run, pmid: str, known: set[str]) -> bool:
    """Neither ever queued nor filed from a verified source."""
    if f"pmid:{pmid}" in known:
        return False
    return not any(p.verified for p in run.store.find_papers(pmid, None, None))


def _search(run, query: Query, note: FollowupNote, known: set[str]) -> list[str]:
    """Run one search and return the PMIDs that are new."""
    source, gateway = run.sources.followup, run.gateway
    until = run.sources.now()
    since = until - FOLLOWUP_LOOKBACK
    search = FollowupSearch(query_id=query.id)
    note.searches.append(search)

    def ask():
        source.max_seconds = min(DEFAULT_MAX_SECONDS, gateway.seconds_left)
        return source.search(query.aliases, since, until, query.groups)

    args = {
        "aliases": query.aliases,
        "since": since,
        "until": until,
        "query_id": query.id,
    }
    if note.local:
        args["local_files"] = True
    try:
        page = gateway.call("search_pubmed", args, ask)
    except (PubMedError, ValueError, OSError, Refused) as error:
        # Only these two kinds have messages that cannot quote a file's content.
        safe = isinstance(error, (PubMedError, Refused))
        search.error = type(error).__name__ + (f": {error}" if safe else "")
        return []
    new = [pmid for pmid in page.pmids if _is_new(run, pmid, known)]
    search.found, search.new = len(page.pmids), len(new)
    search.truncated, search.completed = page.truncated, True
    return new


def _take_turns(found: list[list[str]], room: int) -> list[list[str]]:
    """Up to `room` different PMIDs, one list's next after another's."""
    taken: list[list[str]] = [[] for _ in found]
    waiting = [iter(pmids) for pmids in found]
    seen: set[str] = set()
    more = True
    while more and len(seen) < room:
        more = False
        for pmids, mine in zip(waiting, taken):
            if len(seen) >= room:
                break
            pmid = next((p for p in pmids if p not in seen), None)
            if pmid is not None:
                seen.add(pmid)
                mine.append(pmid)
                more = True
    return taken


def _known(run) -> set[str]:
    return {c.key for c in run.store.candidates(*CandidateState)}


def _room(run) -> int:
    """How many more follow-up papers this run may take, retried ones included."""
    left = run.gateway.papers_left - len(run.pending)
    return max(0, min(MAX_FOLLOWUP_PAPERS - run.leftover - run.retried_papers, left))


def _queue(run, taken: list[list[str]]) -> None:
    """Queue these new PMIDs and claim them for this run."""
    candidates = [
        Candidate(key=f"pmid:{pmid}", source="followup", ref=pmid)
        for pmids in taken
        for pmid in pmids
    ]
    if not candidates:
        return
    keys = [c.key for c in candidates]
    run.gateway.write(
        "queue_candidates",
        {"keys": keys},
        lambda: run.store.queue_candidates(candidates),
    )
    run.pending += run.gateway.write(
        "update_candidate",
        {"state": CandidateState.PROCESSING},
        lambda: run.store.claim_keys(run.run_id, keys),
    )


def drop_retracted_challenges(run) -> None:
    """Check the papers that challenged a claim, before anything is searched.

    A new paper that is already retracted starts no follow-up. The claim's next
    challenger of this run that is not retracted starts it instead; with none,
    the follow-up is listed as skipped. `Stopped` and `BudgetExceeded` pass
    through. With a budget already used up nothing is asked: no search can start.
    """
    source = run.sources.followup
    if source is None or not run.triggers or run.gateway.exhausted:
        return
    check_before_follow_up(
        run, {ref.paper_id for refs in run.challengers.values() for ref in refs}
    )
    for claim_id, first in list(run.triggers.items()):
        if not run.store.is_retracted(first.paper_id):
            continue
        del run.triggers[claim_id], run.investigations[claim_id]
        other = next(
            (
                ref
                for ref in run.challengers[claim_id]
                if not run.store.is_retracted(ref.paper_id)
            ),
            None,
        )
        if other is None:
            run.summary.followups.append(
                FollowupNote(
                    claim_id=claim_id,
                    paper=first,
                    local=getattr(source, "synthetic", False),
                    skipped="the paper that challenged the claim is retracted",
                )
            )
            continue
        row = record_challenge(run, claim_id, other.paper_id)
        run.triggers[claim_id], run.investigations[claim_id] = other, row


def run_followup(run) -> None:
    """Search for each challenged claim and claim the new papers for this run.

    A claim whose investigation this run retried has had its searches. The claimed
    candidates are added to `run.pending`; the caller fetches and processes them.
    `Stopped` and `BudgetExceeded` pass through.
    """
    source = run.sources.followup
    claims = [
        claim
        for claim in run.claims
        if claim.id in run.triggers and claim.id not in run.retried
    ]
    if source is None or not claims:
        return
    notes = [
        FollowupNote(
            claim_id=claim.id,
            paper=run.triggers[claim.id],
            local=getattr(source, "synthetic", False),
        )
        for claim in claims
    ]
    run.summary.followups += notes
    room = _room(run)
    if not room:
        if not run.gateway.papers_left:
            reason = "the run's paper budget is used up"
        else:
            reason = (
                "this run has no follow-up room left: papers from the queue or "
                "retries took it"
            )
        for note in notes:
            note.skipped = reason
        return

    known = _known(run)
    found: list[list[str]] = []
    for claim, note in zip(claims, notes):
        chosen = _choose(run, claim, note)
        pmids: dict[str, None] = {}
        for query in chosen:
            pmids.update(dict.fromkeys(_search(run, query, note, known)))
        found.append(list(pmids))
        _open_record(run, note)

    taken = _take_turns(found, room)
    _queue(run, taken)
    for note, pmids in zip(notes, taken):
        note.candidates = [f"pmid:{pmid}" for pmid in pmids]
        note.completed = True


# --- retries of unresolved investigations ---


def _closing(run, row: dict, claims: dict[str, Claim]) -> str | None:
    """Why there is nothing left to resolve for this investigation, or None."""
    watched = run.sources.watched
    if watched is not None and row["claim_id"] not in watched:
        return "claim_not_watched"
    if run.store.is_retracted(row["paper_id"]):
        return "paper_retracted"
    if row["kind"] == "fulltext":
        waiting = run.store.has_open_task(
            TaskKind.CANNOT_COMPARE, row["paper_id"], row["claim_id"]
        )
        if waiting:
            return None
        # Acknowledging the task has no effect (spec 8): while nothing has been
        # compared, the retries go on.
        acknowledged = run.store.has_decided_task(
            TaskKind.CANNOT_COMPARE, row["paper_id"], row["claim_id"]
        )
        found = run.store.linked_result(row["claim_id"], row["paper_id"], True)
        compared = found is not None and found[0].outcome != Outcome.CANNOT_COMPARE
        return None if acknowledged and not compared else "paper_compared"
    return None if claims[row["claim_id"]].status in UNRESOLVED else "claim_resolved"


def _covers(row: dict) -> tuple:
    """Investigations with the same key are about the same unresolved thing."""
    paper = row["paper_id"] if row["kind"] == "fulltext" else None
    return row["kind"], row["claim_id"], paper


def _reschedule(
    run,
    row: dict,
    reason: str,
    *,
    state: str,
    next_retry: datetime | None,
    tried: list[str] | None = None,
    used_retry: bool = False,
    also: Callable[[], None] | None = None,
) -> None:
    """Write an investigation's new state, and keep `row` in step with it.

    `also` writes what belongs in the same write.
    """
    tried = row["tried"] if tried is None else tried
    args = {
        "investigation_id": row["id"],
        "tried": tried,
        "state": state,
        "next_retry": next_retry,
        "reason": reason,
        "used_retry": used_retry,
    }

    def write() -> None:
        run.store.reschedule_investigation(
            row["id"], tried, next_retry, state, used_retry=used_retry
        )
        if also is not None:
            also()

    run.gateway.write("reschedule_investigation", args, write)
    row.update(tried=tried, state=state, next_retry=next_retry)
    row["retries"] += used_retry


def resolve(
    run, row: dict, reason: str, also: Callable[[], None] | None = None
) -> None:
    """Close an investigation: there is nothing left to retry."""
    _reschedule(run, row, reason, state="resolved", next_retry=None, also=also)


def update_task(run, row: dict, also: Callable[[], None]) -> None:
    """Write what a retry changed in the task of an investigation that stays live."""
    _reschedule(
        run,
        row,
        "task_updated",
        state=row["state"],
        next_retry=row["next_retry"],
        also=also,
    )


def start_retry(run, row: dict, now: datetime) -> None:
    """Count a retry before anything is asked, and set the time of the next."""
    next_retry = now + RETRY_AFTER if row["retries"] + 1 < MAX_RETRIES else None
    _reschedule(
        run,
        row,
        "retry_started",
        state=row["state"],
        next_retry=next_retry,
        used_retry=True,
    )


def settle(run, *, earlier_only: bool = False) -> None:
    """Close what is resolved, duplicated or out of retries; date what has no date.

    Of several live investigations of the same thing the oldest is kept. With
    `earlier_only`, those this run recorded are left alone.
    """
    claims = {claim.id: claim for claim in run.store.claims()}
    kept: set[tuple] = set()
    for row in run.store.investigations("pending", "open"):
        if earlier_only and row["run_id"] >= run.run_id:
            continue
        closing = _closing(run, row, claims)
        if closing is not None:
            resolve(run, row, closing)
        elif row["retries"] >= MAX_RETRIES:
            _reschedule(run, row, "retries_used", state="exhausted", next_retry=None)
        elif _covers(row) in kept:
            resolve(run, row, "duplicate")
        else:
            kept.add(_covers(row))
            if row["next_retry"] is None:
                later = run.sources.now() + RETRY_AFTER
                _reschedule(
                    run, row, "scheduled", state=row["state"], next_retry=later
                )


def unresolved_investigations(run) -> list[UnresolvedNote]:
    """What is still unresolved, one note for each thing, oldest first.

    It writes nothing, so it also holds for a run that could not settle.
    """
    claims = {claim.id: claim for claim in run.store.claims()}
    found: dict[tuple, dict] = {}
    live = run.store.investigations("pending", "open")
    for row in [*live, *reversed(run.store.investigations("exhausted"))]:
        if _closing(run, row, claims) is None:
            found.setdefault(_covers(row), row)
    notes = []
    for row in sorted(found.values(), key=lambda row: row["id"]):
        fields = {k: v for k, v in row.items() if k not in ("id", "tried")}
        if fields["retries"] >= MAX_RETRIES:
            fields["state"], fields["next_retry"] = "exhausted", None
        notes.append(UnresolvedNote(**fields))
    return notes


def run_retries(run, retry_full_text: Callable) -> None:
    """Retry what is due: the first part of the follow-up step.

    Retried papers and the new papers of retried searches count against the run's
    follow-up papers, and nothing found here starts a follow-up.
    `retry_full_text(run, investigation)` reads one paper again, and says whether
    it did. With a budget already used up, all of it is left to a later run.
    """
    if run.gateway.exhausted:
        return
    settle(run, earlier_only=True)
    now = run.sources.now()
    due: list[dict] = []
    papers: set[int] = set()
    for row in run.store.due_investigations(now):
        if row["run_id"] >= run.run_id:
            continue
        if row["kind"] == "search":
            if run.sources.followup is not None and _can_choose(run, row):
                due.append(row)
        elif _can_read(run) and row["paper_id"] not in papers:
            papers.add(row["paper_id"])  # one reading serves all its claims
            due.append(row)
    due = due[: _room(run)]  # each gets at least one of the run's papers
    searches = [row for row in due if row["kind"] == "search"]
    for row in due:
        if row["kind"] == "fulltext" and _can_read(run) and _room(run):
            run.retried_papers += retry_full_text(run, row)
    if searches:
        _retry_searches(run, searches, now)


def _can_choose(run, row: dict) -> bool:
    """Searches that ran before are repeated; otherwise the model must choose."""
    return bool(row["tried"]) or run.gateway.model_calls_left > 0


def _can_read(run) -> bool:
    """Whether there is a full-text source and model calls enough to use it."""
    enough = run.gateway.model_calls_left >= MIN_MODEL_CALLS_LEFT
    return run.sources.fulltext is not None and enough


def _retry_searches(run, rows: list[dict], now: datetime) -> None:
    """Repeat the searches of these investigations and take the new papers."""
    room = _room(run)
    if not room:
        return
    source = run.sources.followup
    claims = {claim.id: claim for claim in run.claims}
    papers = {paper.id: paper for paper in run.store.papers()}
    known = _known(run)
    notes: list[FollowupNote] = []
    found: list[list[str]] = []
    for row in rows:
        if not _can_choose(run, row):
            continue
        claim = claims[row["claim_id"]]
        start_retry(run, row, now)
        run.retried.add(claim.id)
        note = FollowupNote(
            claim_id=claim.id,
            paper=paper_ref(papers[row["paper_id"]]),
            local=getattr(source, "synthetic", False),
            retry=row["retries"],
        )
        run.summary.followups.append(note)
        chosen = [q for q in build_queries(claim) if q.id in row["tried"]]
        if chosen:
            note.chosen, note.repeated = [q.id for q in chosen], True
        else:
            chosen = _choose(run, claim, note)
        pmids: dict[str, None] = {}
        for query in chosen:
            pmids.update(dict.fromkeys(_search(run, query, note, known)))
        notes.append(note)
        found.append(list(pmids))
        ran = [search.query_id for search in note.searches if search.completed]
        if ran:
            _reschedule(
                run,
                row,
                "searched",
                state="open",
                next_retry=row["next_retry"],
                tried=list(dict.fromkeys([*row["tried"], *ran])),
            )
    taken = _take_turns(found, room)
    _queue(run, taken)
    for note, pmids in zip(notes, taken):
        note.candidates = [f"pmid:{pmid}" for pmid in pmids]
        note.completed = True
        run.retried_papers += len(pmids)


def record_challenge(run, claim_id: str, paper_id: int) -> int:
    """Store that a claim's follow-up is pending, and return the row's ID."""
    next_retry = run.sources.now() + RETRY_AFTER
    return run.gateway.write(
        "record_investigation",
        {"claim_id": claim_id, "paper_id": paper_id, "tried": []},
        lambda: run.store.add_investigation(
            claim_id, paper_id, run.run_id, [], next_retry=next_retry
        ),
    )


def record_unread(run, claim_id: str, paper_id: int) -> None:
    """Store that a paper's full text, which a claim needs, is still to be read."""
    next_retry = run.sources.now() + RETRY_AFTER
    args = {"claim_id": claim_id, "paper_id": paper_id, "tried": [], "kind": "fulltext"}
    run.gateway.write(
        "record_investigation",
        args,
        lambda: run.store.add_investigation(
            claim_id,
            paper_id,
            run.run_id,
            [],
            kind="fulltext",
            next_retry=next_retry,
        ),
    )


def _open_record(run, note: FollowupNote) -> None:
    """Store the searches that ran; with none, the investigation stays pending."""
    tried = [search.query_id for search in note.searches if search.completed]
    if not tried:
        return
    row = run.investigations[note.claim_id]
    run.gateway.write(
        "record_investigation",
        {"claim_id": note.claim_id, "paper_id": note.paper.paper_id, "tried": tried},
        lambda: run.store.open_investigation(row, tried),
    )


def unfinished_followups(run) -> None:
    """Say in the summary which follow-ups the run ended before."""
    summary = run.summary
    summary.unresolved_investigations = unresolved_investigations(run)
    source = run.sources.followup
    summary.followup_check = source is not None
    if source is None:
        return
    for note in summary.followups:
        if not (note.completed or note.skipped):
            note.skipped = "the run ended before its follow-up finished"
    noted = {note.claim_id for note in summary.followups}
    summary.followups += [
        FollowupNote(
            claim_id=claim_id,
            paper=paper,
            local=getattr(source, "synthetic", False),
            skipped="the run ended before its follow-up search",
        )
        for claim_id, paper in run.triggers.items()
        if claim_id not in noted
    ]
