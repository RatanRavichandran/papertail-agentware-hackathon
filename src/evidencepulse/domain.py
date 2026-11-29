"""Enums, data models and errors. This is their only home."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class Condition(StrEnum):
    REFERABLE_DR = "referable_dr"
    MORE_THAN_MILD_DR = "more_than_mild_dr"
    VISION_THREATENING_DR = "vision_threatening_dr"
    ANY_DR = "any_dr"
    NOT_STATED = "not_stated"  # never matches


class Setting(StrEnum):
    PRIMARY_CARE = "primary_care"
    EYE_CLINIC = "eye_clinic"
    COMMUNITY_SCREENING = "community_screening"
    RETROSPECTIVE_DATASET = "retrospective_dataset"
    OTHER = "other"
    NOT_STATED = "not_stated"  # never matches


class Unit(StrEnum):
    PATIENT = "patient"
    EYE = "eye"
    IMAGE = "image"
    NOT_STATED = "not_stated"  # never matches


# A threshold is MANUFACTURER_DEFAULT, THRESHOLD_NOT_STATED or "custom:<value>".
MANUFACTURER_DEFAULT = "manufacturer_default"
THRESHOLD_NOT_STATED = "not_stated"  # never matches
CUSTOM_THRESHOLD_PREFIX = "custom:"

Threshold = Annotated[
    str,
    StringConstraints(
        pattern=rf"^({MANUFACTURER_DEFAULT}|{THRESHOLD_NOT_STATED}"
        rf"|{CUSTOM_THRESHOLD_PREFIX}.*\S.*)$"
    ),
]


class Outcome(StrEnum):
    SUPPORTING = "supporting"
    CONTESTS = "contests"
    POSSIBLE_CHALLENGE = "possible_challenge"
    AMBIGUOUS = "ambiguous"
    INCOMPLETE = "incomplete"
    CANNOT_COMPARE = "cannot_compare"
    EXCLUDED = "excluded"


class ClaimStatus(StrEnum):
    SUPPORTED = "supported"
    CONTESTED = "contested"
    AWAITING_REVIEW = "awaiting_review"
    INSUFFICIENT = "insufficient"


class TaskKind(StrEnum):
    CONTESTS = "contests"
    POSSIBLE_CHALLENGE = "possible_challenge"
    AMBIGUOUS = "ambiguous"
    INCOMPLETE = "incomplete"
    CANNOT_COMPARE = "cannot_compare"
    QUARANTINE = "quarantine"
    CORRECTION = "correction"
    RETRACTION = "retraction"
    UNVERIFIED_SOURCE = "unverified_source"
    UNREADABLE_FILE = "unreadable_file"  # a drop-folder file that was rejected


class ReviewDecision(StrEnum):
    """What a reviewer does with a task."""

    ACCEPT = "accept"
    DISMISS = "dismiss"


class Decided(NamedTuple):
    """What a reviewer's decision did."""

    status: ClaimStatus | None  # the claim's status afterwards; none without one
    opened_task: int | None = None  # the task that an accepted source opened


class CandidateState(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    ABANDONED = "abandoned"


class RunState(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    BUDGET_EXHAUSTED = "budget_exhausted"
    INTERRUPTED = "interrupted"


class Decision(StrEnum):
    """What an audit event records about an action."""

    STARTED = "started"  # a call was allowed and its function is about to run
    COMPLETED = "completed"
    FAILED = "failed"
    DENIED = "denied"
    OUTCOME_UNKNOWN = "outcome_unknown"  # a call that never reported back


class Refused(Exception):
    """The action, its arguments or the request to start a run is not allowed."""


class Stopped(Exception):
    """The run is no longer running, so nothing more may happen in it."""


class BudgetExceeded(Exception):
    """A run budget is used up."""


class PubMedError(Exception):
    """PubMed could not be searched or read."""


class CrossrefError(Exception):
    """Crossref could not be asked or its answer could not be read."""


class HostNotAllowed(PubMedError):
    """A request or redirect points somewhere that is not allowed."""


class PubMedTimeout(PubMedError):
    """The time allowed for a search or fetch is used up."""


class RecordingMissing(PubMedError):
    """A replay has no usable recording of a request."""


# A metric, or a bound or minimum for one: a fraction, never a percentage.
Fraction = Annotated[float, Field(ge=0, le=1)]
Count = Annotated[int, Field(ge=0)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Usage(_Model):
    """What one model call used. A replayed call costs nothing."""

    input_tokens: Count  # the whole prompt, cached parts included
    output_tokens: Count
    cost_usd: float = Field(ge=0, allow_inf_nan=False)


class Step(_Model):
    """The model's next call while it reads one paper's full text.

    No field takes a URL or another paper's identifier.
    """

    tool: Literal[
        "list_sections",
        "read_section",
        "search_text",
        "get_publication_metadata",
        "finish",
    ]
    section_id: str = ""
    query: str = Field(default="", max_length=200)


class ModelError(Exception):
    """A model call gave no answer that can be used.

    `usage` is what the attempt used, or None if that is not known. `retryable`
    says whether another attempt could succeed. `outcome_unknown` says that the
    call was given up on without an answer, so it is not known what became of the
    request. The message never repeats document text or model output.
    """

    def __init__(
        self,
        message: str,
        *,
        usage: Usage | None = None,
        retryable: bool = False,
        outcome_unknown: bool = False,
    ):
        super().__init__(message)
        self.usage = usage
        self.retryable = retryable
        self.outcome_unknown = outcome_unknown


class ModelOutputError(ModelError):
    """The model answered, but not in the required form."""

    def __init__(self, message: str, *, usage: Usage, retryable: bool = True):
        super().__init__(message, usage=usage, retryable=retryable)


class ModelRecordingMissing(ModelError):
    """A replay has no usable recording of a call."""


class Claim(_Model):
    id: str
    wording: str
    system: str
    aliases: list[str] = Field(default_factory=list)
    condition: Condition
    setting: Setting
    threshold: Threshold
    unit: Unit
    min_sensitivity: Fraction | None = None
    min_specificity: Fraction | None = None
    status: ClaimStatus = ClaimStatus.INSUFFICIENT
    synthetic: bool = False  # an invented claim, as every sandbox claim is

    @model_validator(mode="after")
    def _has_a_minimum(self):
        if self.min_sensitivity is None and self.min_specificity is None:
            raise ValueError("a claim needs a minimum sensitivity or specificity")
        return self


# A PubMed Central ID.
PMCID_PATTERN = r"PMC[0-9]{1,9}"


class Paper(_Model):
    id: int | None = None  # assigned by the store
    pmid: str | None = None
    pmcid: Annotated[str, StringConstraints(pattern=f"^{PMCID_PATTERN}$")] | None = None
    doi: str | None = None
    content_hash: str
    title: str
    text: str
    source: str
    verified: bool
    synthetic: bool


class Metric(_Model):
    value: Fraction
    ci_low: Fraction | None = None
    ci_high: Fraction | None = None
    successes: Count | None = None
    total: Count | None = None
    quote: str


class Described(_Model):
    value: str
    quote: str


class Result(_Model):
    system: str
    condition: Condition
    setting: Setting
    threshold: Threshold
    unit: Unit
    sensitivity: Metric | None = None
    specificity: Metric | None = None
    # Quoted passage for each category, keyed by field name.
    category_quotes: dict[str, str]
    sample_size: Described | None = None
    population: Described | None = None
    reference_standard: Described | None = None
    limitations: Described | None = None
    study_type: Described | None = None
    system_version: Described | None = None
    dataset: Described | None = None
    validation_method: Described | None = None


# --- reviewer support (spec section 8): by code alone; no status depends on it ---

_REGISTRY_NUMBER = re.compile(r"(?<![A-Za-z0-9])NCT[0-9]{8}(?![0-9])")
# The descriptions that may explain why two results disagree.
_COMPARED = (
    "population",
    "dataset",
    "validation_method",
    "system_version",
    "reference_standard",
    "study_type",
)


def _recorded(result: Result, name: str) -> str:
    """A description's value without case or extra spaces; empty if not stated."""
    item = getattr(result, name)
    return "" if item is None else " ".join(item.value.casefold().split())


def registry_numbers(text: str) -> frozenset[str]:
    """The trial registry numbers (NCT and eight digits) a text names."""
    return frozenset(_REGISTRY_NUMBER.findall(text))


def dataset_name(result: Result) -> str:
    """A result's dataset name as it is compared; empty if not stated."""
    return _recorded(result, "dataset")


def shared_study(a: Result, b: Result, text_a: str, text_b: str) -> str | None:
    """Why two results may come from the same study or data, or None.

    The same trial registry number in both texts, or the same dataset name. The
    answer holds registry numbers and fixed words only: a dataset name is the
    model's wording. None does not show that the two are independent.
    """
    return shared_reason(
        (registry_numbers(text_a), dataset_name(a)),
        (registry_numbers(text_b), dataset_name(b)),
    )


def shared_reason(
    a: tuple[frozenset[str], str], b: tuple[frozenset[str], str]
) -> str | None:
    """shared_study from each side's registry numbers and dataset name, so that a
    caller with many pairs reads each text once.
    """
    reasons = []
    numbers = sorted(a[0] & b[0])
    if numbers:
        reasons.append(f"both texts name trial registry number {', '.join(numbers)}")
    if a[1] and a[1] == b[1]:
        reasons.append("both results record the same dataset name")
    if not reasons:
        return None
    return f"Possibly the same study or data: {'; '.join(reasons)}."


def differences(a: Result, b: Result) -> list[str]:
    """The names of the descriptions that both results state, differently.

    Values are compared as recorded, ignoring case and spacing, so the same thing
    in other words counts. A field that one result does not state is not listed.
    """
    pairs = ((name, _recorded(a, name), _recorded(b, name)) for name in _COMPARED)
    return [name for name, one, two in pairs if one and two and one != two]


# The order in which review tasks are listed, most urgent first.
_TASK_ORDER = (
    TaskKind.RETRACTION,
    TaskKind.CONTESTS,
    TaskKind.POSSIBLE_CHALLENGE,
    TaskKind.AMBIGUOUS,
    TaskKind.UNVERIFIED_SOURCE,
    TaskKind.QUARANTINE,
    TaskKind.CORRECTION,
    TaskKind.UNREADABLE_FILE,
    TaskKind.INCOMPLETE,
    TaskKind.CANNOT_COMPARE,
)


def order_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stored tasks grouped by claim, in the order a reviewer should see them.

    A claim's group comes where its most urgent task puts it (equals: by claim
    ID, the tasks without a claim last), and is ordered by kind, then age.
    """

    def rank(task: dict[str, Any]) -> int:
        return _TASK_ORDER.index(TaskKind(task["kind"]))

    first: dict[str | None, int] = {}
    for task in tasks:
        claim = task["claim_id"]
        first[claim] = min(rank(task), first.get(claim, len(_TASK_ORDER)))

    def place(task: dict[str, Any]) -> tuple:
        claim = task["claim_id"]
        return first[claim], claim is None, claim or "", rank(task), task["id"]

    return sorted(tasks, key=place)


class Rejection(_Model):
    """A proposed value that failed verification, and why."""

    field: str  # a Result field, or a part of a metric such as "sensitivity.total"
    reason: str
    # Set by the pipeline, not by verification: which extracted result (counted
    # from 1) and the value that was rejected (model text: untrusted).
    result: int | None = None
    value: str = ""


class Comparison(_Model):
    """How a result, or all of a paper's results, compare with one claim."""

    outcome: Outcome
    # The fields that kept it from being compared, for cannot_compare only.
    mismatched_fields: tuple[str, ...] = ()


class Evidence(_Model):
    """What a claim's status depends on in one evidence link."""

    outcome: Outcome
    verified: bool  # false until an unverified source is accepted
    active: bool  # false once it stops counting


class EvidenceChange(_Model):
    """New values for an evidence link. None leaves a value as it is."""

    outcome: Outcome | None = None
    verified: bool | None = None
    active: bool | None = None


class IntakeStatus(StrEnum):
    OK = "ok"
    QUARANTINED = "quarantined"  # flagged as instruction-like; never evidence
    FAILED = "failed"


class IntakeItem(_Model):
    """What reading one drop-folder entry produced."""

    source: str  # path within the folder, with forward slashes
    paper: Paper | None = None  # none when failed
    status: IntakeStatus
    reason: str = ""  # empty when ok


class SearchPage(_Model):
    """The PMIDs one search found."""

    pmids: list[str]
    total: Count  # matches PubMed reported
    truncated: bool  # true if some matches are not in `pmids`
    # For a search that found nothing: the configured names PubMed said it did not
    # find or ignored, and how many other phrases it listed that way.
    unmatched: list[str] = []
    unmatched_other: Count = 0


class Candidate(_Model):
    key: str
    source: str
    ref: str
    state: CandidateState = CandidateState.QUEUED
    attempts: int = 0
    last_error: str | None = None
    run_id: int | None = None  # the run that last claimed it


class HistoryEntry(_Model):
    claim_id: str
    old_status: ClaimStatus
    new_status: ClaimStatus
    reason: str
    run_id: int
    time: datetime


class PaperRef(_Model):
    """Which paper, and how far its data can be trusted."""

    paper_id: int | None = None
    pmid: str | None = None
    source: str  # pubmed, pubmed:recorded or drop:<path>
    title: str = ""
    verified: bool
    synthetic: bool


class PaperNote(_Model):
    """What a run did with one paper it filed."""

    candidate: str
    paper: PaperRef
    # filed, excluded, quarantined, replaced (verified text replaced unverified
    # text) or merged (the paper was already filed; nothing was added).
    status: str
    reason: str = ""
    # Why screening let the paper through: model text, so untrusted. Empty if the
    # model did not screen it or screened it out (then it is part of `reason`).
    screen_reason: str = ""
    outcomes: dict[str, Outcome] = Field(default_factory=dict)  # by claim ID


class TaskNote(_Model):
    kind: TaskKind
    detail: str
    claim_id: str | None = None
    paper: PaperRef | None = None


class ClaimChange(_Model):
    """A claim whose status or evidence counts changed in a run."""

    claim_id: str
    system: str
    status_before: ClaimStatus
    status_after: ClaimStatus
    supporting_before: int
    supporting_after: int
    contesting_before: int
    contesting_after: int
    papers: list[PaperRef] = Field(default_factory=list)  # that caused the change


class CandidateNote(_Model):
    key: str
    source: str
    ref: str
    state: CandidateState
    attempts: int
    error: str | None = None


class SearchNote(_Model):
    system: str
    since: datetime
    until: datetime
    found: int = 0
    queued: int = 0  # of those, how many were new
    truncated: bool = False
    error: str | None = None
    # True once the search ran and its IDs (and watermark) were written. False
    # with no error: the run ended during the search.
    completed: bool = False
    unmatched: list[str] = []  # as SearchPage.unmatched
    unmatched_other: int = 0


class SourceNote(_Model):
    """A drop-folder entry that gave no paper."""

    source: str
    reason: str


class RejectionNote(_Model):
    paper: PaperRef
    field: str
    reason: str
    result: int | None = None  # which extracted result, counted from 1
    value: str = ""  # the rejected value as the model gave it: untrusted


# The follow-up searches code can build for a claim (spec 7a).
QueryId = Literal["all", "condition", "setting", "validation"]


class Query(_Model):
    """One follow-up search, built from a claim's fields and constants only."""

    id: QueryId
    label: str
    aliases: list[str]  # the claim's system and its other names
    groups: list[str]  # each is terms joined by " OR "; every group must match


class FollowupSearch(_Model):
    query_id: QueryId
    found: int = 0
    new: int = 0  # of those, never queued nor filed from a verified source
    truncated: bool = False
    error: str | None = None
    completed: bool = False  # false with no error: the run ended during it


class InvestigationNote(_Model):
    """What a run did to read one paper's full text."""

    paper: PaperRef
    tried: list[str] = Field(default_factory=list)
    # Verified results, kept, that the abstract's did not already hold.
    found: int = 0
    retry: int = 0  # which retry this reading was; 0: as the paper was filed


# What a notice may name: a PMID, a DOI without spaces, or nothing.
NOTICE_REFERENCE_PATTERN = (
    r"(?:pmid:[0-9]{1,9}|unstated"
    r"|doi:10\.[0-9]{4,9}/[A-Za-z0-9._;()/:<>\[\]#+\-]{1,200})"
)
NoticeKind = Literal["retraction", "correction"]


class Notice(_Model):
    """A retraction or correction that a source reports for a stored paper."""

    kind: NoticeKind
    source: Literal["pubmed", "crossref", "sandbox"]
    paper_id: int
    reference: str  # the notice: see NOTICE_REFERENCE_PATTERN


class NoticeNote(_Model):
    """A notice a run found, and what the run did with it."""

    paper: PaperRef
    notice: Notice
    # Retraction: the paper's evidence was stopped from counting. Correction:
    # this run recorded it for review.
    applied: bool = False
    known: bool = False  # a correction an earlier run had recorded
    # Each claim the paper touched, before and after it was applied. Given with
    # the first applied retraction notice of a paper only.
    claims: list[ClaimChange] = Field(default_factory=list)


class FollowupNote(_Model):
    """The follow-up a challenged claim got in a run."""

    claim_id: str
    paper: PaperRef  # whose result started it
    local: bool = False  # synthetic local files were searched, not PubMed
    chosen: list[QueryId] = Field(default_factory=list)  # the searches to run
    fallback: bool = False  # the model gave no usable choice
    searches: list[FollowupSearch] = Field(default_factory=list)
    candidates: list[str] = Field(default_factory=list)  # keys of new papers taken
    completed: bool = False  # searched, and its new papers taken for processing
    skipped: str = ""  # why it was not run, or not finished
    retry: int = 0  # which retry of the investigation this was; 0: the first round
    repeated: bool = False  # `chosen` are the searches that ran before


class UnresolvedNote(_Model):
    """An investigation that is still unresolved as a run ends (spec 7a)."""

    claim_id: str
    paper_id: int  # whose result challenged the claim, or that cannot be compared
    run_id: int  # that recorded it
    # search: the claim is challenged. fulltext: the paper is cannot_compare
    # because its full text was not read.
    kind: Literal["search", "fulltext"]
    state: Literal["pending", "open", "exhausted"]
    retries: int  # used
    next_retry: datetime | None = None  # from then a run may retry it


class UncheckedNote(_Model):
    """A paper the retraction check did not finish: it may be retracted."""

    paper: PaperRef
    reason: str
    partly: bool = False  # a notice was found, but not every source answered


class RunSummary(_Model):
    """What one run did, for the reading brief."""

    run_id: int
    mode: str  # sandbox or live
    model: str  # the model's label, such as mock or claude-haiku-5-5
    state: RunState
    partial: bool = False  # the run ended before its work was done
    end_reason: str | None = None
    searches: list[SearchNote] = Field(default_factory=list)
    # What discovery did not reach before the run ended:
    not_searched: list[str] = Field(default_factory=list)  # systems never searched
    drop_not_read: bool = False  # there is a drop folder and it was not read
    not_queued: list[str] = Field(default_factory=list)  # drop files read, not queued
    drop_folder_error: str | None = None
    not_read: list[SourceNote] = Field(default_factory=list)  # time or byte budget
    unreadable: list[SourceNote] = Field(default_factory=list)
    papers: list[PaperNote] = Field(default_factory=list)
    tasks: list[TaskNote] = Field(default_factory=list)
    claim_changes: list[ClaimChange] = Field(default_factory=list)
    rejections: list[RejectionNote] = Field(default_factory=list)
    investigations: list[InvestigationNote] = Field(default_factory=list)
    followup_check: bool = False  # the run had a follow-up search source
    followups: list[FollowupNote] = Field(default_factory=list)
    # Of this run and earlier ones, as the run ends.
    unresolved_investigations: list[UnresolvedNote] = Field(default_factory=list)
    notice_check: bool = False  # the run had a retraction and correction source
    checked: int = 0  # papers every source answered for
    notices: list[NoticeNote] = Field(default_factory=list)
    not_checked: list[UncheckedNote] = Field(default_factory=list)
    failed: list[CandidateNote] = Field(default_factory=list)
    abandoned: list[CandidateNote] = Field(default_factory=list)
    still_queued: list[CandidateNote] = Field(default_factory=list)
    unresolved_claims: dict[str, ClaimStatus] = Field(default_factory=dict)
    open_tasks: int = 0  # in the whole store, after the run
    model_calls: int = 0
    cost_usd: float = 0.0
    brief_path: str | None = None
    trace_path: str | None = None

    @property
    def synthetic(self) -> bool:
        """Whether anything in the run is synthetic, mock or recorded."""
        return (
            self.mode == "sandbox"
            or self.model == "mock"
            or any(n.paper.synthetic for n in self.papers)
            or any(n.paper.source.endswith(":recorded") for n in self.papers)
        )


class Budgets(_Model):
    """Limits for one run."""

    max_new_papers: Count = 25
    max_model_calls: Count = 100
    max_seconds: float = Field(default=600, ge=0)
    max_cost_usd: float = Field(default=0.50, ge=0)


class Event(_Model):
    """One audit record. Events are never changed or removed."""

    run_id: int
    seq: int  # 1, 2, 3 ... within the run
    time: datetime
    actor: str
    action: str
    arguments: dict[str, Any]
    decision: Decision
    result: str = ""  # a short summary, never the result itself
    cost_usd: float = 0.0
