"""The retraction and correction check, and what each kind of notice does.

Code alone decides which papers are asked about: every stored paper whose text
can count in the run's mode, unless it is already retracted. Papers never asked
about come first, then those asked about longest ago. The papers a run filed are
checked as it ends, also once a budget is used up, within the gateway's reserve.
A paper counts as
checked only if every source that applies to it answered. A source that cannot
be reached never means "not retracted": the paper is listed as not checked, or
partly checked, and nothing about it changes.

A retraction is applied in one `apply_notice` write: the paper's log says
retracted, its evidence stops counting, its open tasks are superseded, each
claim it touched gets a retraction task (a paper that touched none gets one
without a claim) and claim statuses are recomputed.

A correction keeps the evidence and changes no status. In one `apply_notice`
write, each claim the paper touches gets a correction task unless one is open (a
paper that touches none gets one without a claim) and the paper's log says
corrected, once for each notice reference. A reference logged there is never
acted on again, so a task a reviewer closed stays closed. The reserve does not
cover corrections: one found when a budget is used up waits for a later run.
"""

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evidencepulse.crossref import (
    RETRACTION_TYPES,
    Crossref,
    CrossrefRejected,
    UnusableDoi,
)
from evidencepulse.domain import (
    NOTICE_REFERENCE_PATTERN,
    ClaimChange,
    CrossrefError,
    Notice,
    NoticeKind,
    NoticeNote,
    Paper,
    PubMedError,
    Refused,
    TaskKind,
    TaskNote,
    UncheckedNote,
)
from evidencepulse.intake import safe_doi
from evidencepulse.ledger import claim_counts, open_task, paper_ref, update_statuses
from evidencepulse.pubmed import DEFAULT_MAX_SECONDS, FETCH_BATCH_SIZE, PubMed

# Of the run's remaining time, the most one check may take: the rest is left for
# applying what it found and for the run's other work.
TIME_SHARE = 0.5
# After this many Crossref outages in a row the remaining papers are not asked.
# A request that Crossref refused for good (most 4xx answers) does not count.
MAX_CROSSREF_FAILURES = 3
# What the sources get of the reserve (gateway.NOTICE_RESERVE_SECONDS); the rest
# is for applying what they found.
NOTICE_SOURCE_SECONDS = 20.0
MAX_FILE_BYTES = 1024 * 1024  # of a sandbox notice file
_CORRECTION_TYPES = frozenset({"correction", "erratum", "corrigendum"})
_PMID = re.compile(r"[0-9]{1,9}")

_ENDED = "the run ended before this paper was checked"
_UNFINISHED = "the run ended before the check finished"
_NOT_APPLIED = "a retraction notice was found but the run ended; it was not applied"
_NO_ANSWER = "at least one source gave no usable answer"


class NoticeSource(Protocol):
    def check(self, papers: list[Paper]) -> tuple[list[Notice], list[int]]:
        """The notices found, and the IDs of the papers not (fully) checked.

        A source that may not get to every paper also keeps `reached`: the IDs
        of the last check's papers that it did ask about.
        """


class LiveNotices:
    """PubMed for papers with a PMID, Crossref for papers with a DOI.

    `check` takes at most `max_seconds`, which may be changed between calls, and
    asks in the order given.
    """

    def __init__(
        self,
        pubmed: PubMed,
        crossref: Crossref,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.pubmed = pubmed
        self.crossref = crossref
        self.max_seconds = DEFAULT_MAX_SECONDS
        self.reached: set[int] = set()
        self._clock = clock
        self._skipped: set[int] = set()

    def check(self, papers: list[Paper]) -> tuple[list[Notice], list[int]]:
        deadline = self._clock() + self.max_seconds
        notices: list[Notice] = []
        # A paper without an identifier cannot be asked about at all.
        missed = {p.id for p in papers if not (p.pmid or p.doi)}
        self._skipped = set()
        self._ask_pubmed(papers, deadline, notices, missed)
        self._ask_crossref(papers, deadline, notices, missed)
        self.reached = {p.id for p in papers} - self._skipped
        return notices, [p.id for p in papers if p.id in missed]

    def _ask_pubmed(self, papers, deadline, notices, missed) -> None:
        asked = [p for p in papers if p.pmid]
        missed.update(p.id for p in asked if not _PMID.fullmatch(p.pmid))
        asked = [p for p in asked if _PMID.fullmatch(p.pmid)]
        pmids = list(dict.fromkeys(p.pmid for p in asked))
        for start in range(0, len(pmids), FETCH_BATCH_SIZE):
            batch = pmids[start : start + FETCH_BATCH_SIZE]
            in_batch = [p for p in asked if p.pmid in batch]
            left = deadline - self._clock()
            found = {}
            if left <= 0:
                self._skipped.update(p.id for p in in_batch)
            else:
                self.pubmed.max_seconds = min(DEFAULT_MAX_SECONDS, left)
                try:
                    found = self.pubmed.notices(batch)
                except (PubMedError, ValueError, OSError):
                    pass
            for paper in in_batch:
                if paper.pmid not in found:
                    missed.add(paper.id)
                    continue
                notices += [
                    Notice(kind=kind, source="pubmed", paper_id=paper.id, reference=ref)
                    for kind, ref in found[paper.pmid]
                ]

    def _ask_crossref(self, papers, deadline, notices, missed) -> None:
        failures = 0
        for paper in papers:
            if not paper.doi:
                continue
            left = deadline - self._clock()
            if left <= 0 or failures >= MAX_CROSSREF_FAILURES:
                missed.add(paper.id)
                self._skipped.add(paper.id)
                continue
            self.crossref.max_seconds = left
            try:
                updates = self.crossref.updates(paper.doi)
            except (UnusableDoi, CrossrefRejected):
                missed.add(paper.id)
                continue
            except (CrossrefError, OSError):
                missed.add(paper.id)
                failures += 1
                continue
            failures = 0
            for update, doi in updates:
                update = update.casefold()
                if update in RETRACTION_TYPES:
                    kind = "retraction"
                elif update in _CORRECTION_TYPES:
                    kind = "correction"
                else:
                    continue  # such as an expression of concern: not acted on
                notices.append(
                    Notice(
                        kind=kind,
                        source="crossref",
                        paper_id=paper.id,
                        reference=f"doi:{doi}",
                    )
                )


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    from_run: int = Field(ge=1)
    kind: NoticeKind
    content_hash: str  # of the synthetic paper the notice is about
    reference: str


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    synthetic: Literal[True]
    label: str
    notices: list[_Entry]


class LocalNotices:
    """Synthetic notices from a local file, for the sandbox.

    An entry applies in runs whose ID is at least its `from_run` (ruling R4);
    `run_id` is set before each check. It speaks for synthetic papers only. A
    missing or unusable file means that nothing was checked.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.run_id = 0

    def check(self, papers: list[Paper]) -> tuple[list[Notice], list[int]]:
        try:
            with self.path.open("rb") as file:
                body = file.read(MAX_FILE_BYTES + 1)
            if len(body) > MAX_FILE_BYTES:
                raise ValueError("too large")
            entries = _File.model_validate_json(body).notices
        except (OSError, ValueError, ValidationError, RecursionError):
            return [], [p.id for p in papers]
        notices = [
            Notice(
                kind=e.kind, source="sandbox", paper_id=p.id, reference=e.reference
            )
            for p in papers
            if p.synthetic
            for e in entries
            if e.content_hash == p.content_hash and self.run_id >= e.from_run
        ]
        return notices, [p.id for p in papers if not p.synthetic]


# --- the check inside a run ---


def _due(run, paper: Paper) -> bool:
    """Whether a stored paper's text can count in this mode and may still change."""
    eligible = paper.verified or (run.mode == "sandbox" and paper.synthetic)
    return eligible and not run.store.is_retracted(paper.id)


def _safe(notice: Notice) -> Notice:
    """The notice with a reference that is an identifier and nothing else."""
    reference = notice.reference
    usable = re.fullmatch(NOTICE_REFERENCE_PATTERN, reference) and (
        not reference.startswith("doi:") or safe_doi(reference[4:])
    )
    return notice if usable else notice.model_copy(update={"reference": "unstated"})


def check_notices(run, papers: list[Paper], *, final: bool = False) -> None:
    """Ask the run's notice source about these papers and apply what it finds.

    `run` is the pipeline's run. `final` is the check, as the run ends, of the
    papers it filed: it has the gateway's reserve. `Stopped` and
    `BudgetExceeded` pass through; what was not finished stays listed in
    `run.unchecked`.
    """
    source = run.sources.notices
    if source is None:
        return
    asked_in = run.store.last_notice_checks()
    # Never asked about first, then the longest ago, so none is passed over for ever.
    due = sorted(
        (p for p in papers if _due(run, p)),
        key=lambda p: (asked_in.get(p.id, 0), p.id),
    )
    wanted = {p.id: p for p in due}
    if not wanted:
        return
    if final:
        run.gateway.open_notice_reserve()
    for paper_id in wanted:
        run.unchecked[paper_id] = (_UNFINISHED, False)

    def ask():
        if hasattr(source, "run_id"):
            source.run_id = run.run_id
        if hasattr(source, "max_seconds"):
            share = run.gateway.seconds_left * TIME_SHARE
            seconds = min(DEFAULT_MAX_SECONDS, share)
            if final and run.gateway.exhausted:
                seconds = NOTICE_SOURCE_SECONDS
            elif final:
                seconds = max(NOTICE_SOURCE_SECONDS, seconds)
            source.max_seconds = seconds
        return source.check(list(wanted.values()))

    try:
        notices, missed = run.gateway.call(
            "fetch_notices", {"paper_ids": list(wanted)}, ask
        )
    except (PubMedError, CrossrefError, OSError, ValueError, Refused) as error:
        reason = f"the check failed: {type(error).__name__}"
        run.unchecked.update({paper_id: (reason, False) for paper_id in wanted})
        return
    notes = [
        NoticeNote(paper=paper_ref(wanted[n.paper_id]), notice=_safe(n))
        for n in notices
        if n.paper_id in wanted
    ]
    run.summary.notices += notes
    # Before any write: a run that ends in one still says what was recorded.
    _mark_known(run.store, [n for n in notes if n.notice.kind == "correction"])
    missed = set(missed)
    retracted: dict[int, list[NoticeNote]] = {}
    for note in notes:
        if note.notice.kind == "retraction":
            retracted.setdefault(note.notice.paper_id, []).append(note)
    found = {note.notice.paper_id for note in notes}
    # First say what is known of every paper, so that a run that ends while one
    # retraction is applied still reports the rest correctly.
    for paper_id in wanted:
        if paper_id in retracted:
            run.unchecked[paper_id] = (_NOT_APPLIED, paper_id in missed)
        else:
            _settle(run, paper_id, paper_id in missed, paper_id in found)
    for paper_id, its_notes in retracted.items():
        _apply(run, wanted[paper_id], its_notes)
        _settle(run, paper_id, paper_id in missed, True)
    corrected: dict[int, list[NoticeNote]] = {}
    for note in notes:
        if note.notice.kind == "correction":
            corrected.setdefault(note.notice.paper_id, []).append(note)
    for paper_id, its_notes in corrected.items():
        if paper_id not in retracted:  # a retraction says all a correction would
            _correct(run, wanted[paper_id], its_notes)
    reached = getattr(source, "reached", None)
    asked = [i for i in wanted if reached is None or i in reached]
    # Only order for later runs, so not part of the reserve: a paper that is not
    # noted is simply asked about earlier next time.
    if asked and not run.gateway.exhausted:
        run.gateway.write(
            "record_notice_checks",
            {"paper_ids": asked},
            lambda: run.store.record_notice_checks(asked, run.run_id),
        )


def check_before_follow_up(run, paper_ids: set[int]) -> None:
    """Check these papers of this run before any of them starts a follow-up.

    It has no part of the gateway's reserve. A paper that it did not finish, or
    that no source said anything about, is left to the end check as if this one
    had not run.
    """
    due = paper_ids - run.checked
    try:
        check_notices(run, [p for p in run.store.papers() if p.id in due])
    finally:
        again = set()
        for paper_id in due & run.unchecked.keys():
            reason, partly = run.unchecked[paper_id]
            if not (reason == _NO_ANSWER and partly):  # nothing learned yet
                del run.unchecked[paper_id]
                again.add(paper_id)
        # The end check reports again what was found and not applied.
        run.summary.notices = [
            n
            for n in run.summary.notices
            if n.applied or n.known or n.notice.paper_id not in again
        ]


def _settle(run, paper_id: int, missed: bool, found: bool) -> None:
    if missed:
        run.unchecked[paper_id] = (_NO_ANSWER, found)
    else:
        run.unchecked.pop(paper_id, None)
        run.checked.add(paper_id)


def _apply(run, paper: Paper, notes: list[NoticeNote]) -> None:
    """Apply a paper's retraction in one write, then note it in the summary."""
    store, run_id = run.store, run.run_id
    reference = notes[0].notice.reference
    named = ", ".join(f"{n.notice.source} {n.notice.reference}" for n in notes)
    detail = (
        f"Retraction notice found ({named}). This paper's evidence no longer counts."
    )[:2000]
    tasks: list[TaskNote] = []
    changes: list[ClaimChange] = []

    def write():
        before = {c.id: claim_counts(store, c) for c in store.claims()}
        # A claim with only a task about the paper is touched by it too.
        waiting = {
            t["claim_id"]
            for t in store.tasks("open")
            if t["paper_id"] == paper.id and t["claim_id"]
        }
        linked = sorted(waiting | set(store.deactivate_paper(paper.id)))
        store.log_paper(paper.id, run_id, "retracted", f"retraction notice: {named}")
        for claim_id in linked or [None]:
            open_task(run, tasks, TaskKind.RETRACTION, detail, paper.id, claim_id)
        update_statuses(run, f"run {run_id}: paper {paper.id} retracted")
        for claim in store.claims():
            if claim.id not in linked:
                continue
            old, new = before[claim.id], claim_counts(store, claim)
            changes.append(
                ClaimChange(
                    claim_id=claim.id,
                    system=claim.system,
                    status_before=old[0],
                    status_after=new[0],
                    supporting_before=old[1],
                    supporting_after=new[1],
                    contesting_before=old[2],
                    contesting_after=new[2],
                    papers=[paper_ref(paper)],
                )
            )

    args = {"paper_id": paper.id, "kind": "retraction", "reference": reference}
    run.gateway.write("apply_notice", args, write)
    for note in notes:
        note.applied = True
    notes[0].claims = changes
    ref = paper_ref(paper)
    for task in tasks:
        task.paper = ref
    # The paper's earlier tasks of this run are superseded: not listed for review.
    run.summary.tasks = [
        t for t in run.summary.tasks if t.paper is None or t.paper.paper_id != paper.id
    ] + tasks
    for change in changes:
        run.causes.setdefault(change.claim_id, {})[paper.id] = ref


def _correct(run, paper: Paper, notes: list[NoticeNote]) -> None:
    """Record a paper's new correction notices in one write; keep its evidence."""
    store, run_id = run.store, run.run_id
    new = [note for note in notes if not note.known]
    # Not part of the reserve: nothing stops counting, so a later run can do it.
    if not new or run.gateway.exhausted:
        return
    named = ", ".join(f"{n.notice.source} {n.notice.reference}" for n in new)
    detail = (
        f"Correction notice found ({named}). This paper's evidence still counts: "
        "check what was corrected."
    )[:2000]
    tasks: list[TaskNote] = []

    def write():
        waiting = {
            t["claim_id"]
            for t in store.tasks("open")
            if t["paper_id"] == paper.id and t["claim_id"]
        }
        linked = sorted(waiting | set(store.active_claims(paper.id)))
        for reason in dict.fromkeys(_correction_reason(n) for n in new):
            store.log_paper(paper.id, run_id, "corrected", reason)
        for claim_id in linked or [None]:
            open_task(run, tasks, TaskKind.CORRECTION, detail, paper.id, claim_id)

    args = {
        "paper_id": paper.id,
        "kind": "correction",
        "reference": new[0].notice.reference,
    }
    run.gateway.write("apply_notice", args, write)
    for note in new:
        note.applied = True
    ref = paper_ref(paper)
    for task in tasks:
        task.paper = ref
    run.summary.tasks += tasks


def _mark_known(store, notes: list[NoticeNote]) -> None:
    """Mark the correction notices that an earlier run recorded."""
    for note in notes:
        note.known = any(
            row["status"] == "corrected" and row["reason"] == _correction_reason(note)
            for row in store.paper_log(note.notice.paper_id)
        )


def _correction_reason(note: NoticeNote) -> str:
    """The log entry that marks a correction notice as recorded."""
    return f"correction notice: {note.notice.reference}"


def unfinished_checks(run) -> None:
    """Fill in the summary's account of the check, as the run ends."""
    if run.sources.notices is None:
        return
    summary = run.summary
    summary.notice_check = True
    summary.checked = len(run.checked)
    for paper in run.store.papers():
        if paper.id in run.unchecked:
            reason, partly = run.unchecked[paper.id]
        elif paper.id not in run.checked and _due(run, paper):
            reason, partly = _ENDED, False
        else:
            continue
        summary.not_checked.append(
            UncheckedNote(paper=paper_ref(paper), reason=reason, partly=partly)
        )
