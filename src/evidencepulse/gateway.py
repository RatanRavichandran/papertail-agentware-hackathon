"""Allowlist, argument schemas, budgets, run state and audit events.

Every tool call and every write of a run goes through `Gateway`. An action is
allowed only if the run is still running, its name is on the allowlist, its
arguments fit its schema and the budgets permit it. A person's writes, outside
any run, go through `human_write`, which has an allowlist of its own. The
decision is logged either way.
"""

import math
import re
import time
from collections.abc import Callable, Mapping
from typing import Annotated, Any, ClassVar, Literal, TypeVar

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from evidencepulse.domain import (
    NOTICE_REFERENCE_PATTERN,
    PMCID_PATTERN,
    BudgetExceeded,
    Budgets,
    CandidateState,
    ClaimStatus,
    Decided,
    Decision,
    NoticeKind,
    Outcome,
    QueryId,
    Refused,
    ReviewDecision,
    RunState,
    SearchPage,
    Stopped,
    TaskKind,
)
from evidencepulse.store import CONTROL_RUN, Store

T = TypeVar("T")

# The most a run may still spend on the retraction check of the papers it filed
# itself, once a budget is used up.
NOTICE_RESERVE_SECONDS = 30.0

# Argument schemas. Strict: nothing is converted from another type. They hold
# identifiers and short strings only, never document text.


def _local_path(value: str) -> str:
    if "://" in value:
        raise ValueError("a local path, not a URL")
    return value


Pmid = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,9}$")]
Pmcid = Annotated[str, StringConstraints(pattern=f"^{PMCID_PATTERN}$")]
Name = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Key = Annotated[str, StringConstraints(min_length=1, max_length=1000)]
ContentHash = Annotated[str, StringConstraints(pattern=r"^\S{1,128}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
LocalPath = Annotated[Key, AfterValidator(_local_path)]
# A section of the paper in hand, such as s2; "" if the tool takes none.
SectionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{0,20}$")]
RowId = Annotated[int, Field(ge=1)]
# Enums may be given as their string values; any other string is rejected.
_Outcome = Annotated[Outcome, Field(strict=False)]
_ClaimStatus = Annotated[ClaimStatus, Field(strict=False)]
_TaskKind = Annotated[TaskKind, Field(strict=False)]
_CandidateState = Annotated[CandidateState, Field(strict=False)]
_ReviewDecision = Annotated[ReviewDecision, Field(strict=False)]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    # Fields left out of the event when they are not given.
    omit_unset: ClassVar[tuple[str, ...]] = ()


class SearchPubmedArgs(_Args):
    """A discovery search, or a follow-up search, which names its query."""

    omit_unset = ("query_id", "local_files")
    query_id: QueryId | None = None
    local_files: bool | None = None  # synthetic local files stand in for PubMed
    aliases: list[Name] = Field(min_length=1, max_length=20)
    since: AwareDatetime
    until: AwareDatetime

    @model_validator(mode="after")
    def _ordered(self):
        if self.since > self.until:
            raise ValueError("since is after until")
        return self


class FetchRecordsArgs(_Args):
    omit_unset = ("local_files",)
    local_files: bool | None = None
    pmids: list[Pmid] = Field(min_length=1, max_length=500)


class ReadDropFolderArgs(_Args):
    path: LocalPath
    synthetic: bool


class FetchFulltextArgs(_Args):
    """The paper in hand, by its content hash, and the PMCID of its record."""

    content_hash: ContentHash
    pmcid: Pmcid | None = None


class ReadToolArgs(_Args):
    """One of the investigator's tools, on the paper named by its content hash.

    A search query is the model's free text, which can quote a document, so only
    its length is taken here and logged.
    """

    content_hash: ContentHash
    tool: Literal[
        "list_sections", "read_section", "search_text", "get_publication_metadata"
    ]
    section_id: SectionId
    query_chars: Annotated[int, Field(ge=0, le=200)]


class ModelArgs(_Args):
    """For the model actions. The document is named, not sent."""

    content_hash: ContentHash
    claim_ids: list[Name] = Field(min_length=1, max_length=100)


class ChooseQueriesArgs(_Args):
    """The claim and the follow-up searches the model may choose from."""

    claim_id: Name
    query_ids: list[QueryId] = Field(min_length=1, max_length=4)


class RecordInvestigationArgs(_Args):
    """A challenged claim and the searches that ran for it, as query IDs only.

    With none yet, the record says that its follow-up is pending.
    """

    omit_unset = ("kind",)
    kind: Literal["fulltext"] | None = None  # not given: a challenged claim
    claim_id: Name
    paper_id: RowId
    tried: list[QueryId] = Field(max_length=4)


class RescheduleInvestigationArgs(_Args):
    """An investigation's new state and next retry, and why, as fixed words."""

    investigation_id: RowId
    tried: list[QueryId] = Field(max_length=4)
    state: Literal["pending", "open", "resolved", "exhausted"]
    next_retry: AwareDatetime | None
    reason: Literal[
        "scheduled",
        "retry_started",
        "searched",
        "claim_resolved",
        "claim_not_watched",
        "paper_retracted",
        "paper_quarantined",
        "paper_compared",
        "full_text_read",
        "task_updated",
        "not_eligible",
        "duplicate",
        "retries_used",
    ]
    used_retry: bool = False  # one more retry is counted


class FetchNoticesArgs(_Args):
    """The stored papers asked about; the source reads their identifiers."""

    paper_ids: list[RowId] = Field(min_length=1, max_length=100_000)


class ApplyNoticeArgs(_Args):
    paper_id: RowId
    kind: NoticeKind
    reference: Annotated[
        str, StringConstraints(pattern=f"^{NOTICE_REFERENCE_PATTERN}$")
    ]


class RecordRejectionsArgs(_Args):
    """How many drop-folder files are recorded as rejected. Names are not taken."""

    files: Annotated[int, Field(ge=1, le=10_000)]


class FilePaperArgs(_Args):
    candidate_key: Key
    content_hash: ContentHash


class LinkEvidenceArgs(_Args):
    claim_id: Name
    result_id: RowId
    outcome: _Outcome
    verified: bool
    proposed_outcome: _Outcome | None = None


class SetClaimStatusArgs(_Args):
    claim_id: Name
    status: _ClaimStatus
    reason: Text


class CreateTaskArgs(_Args):
    kind: _TaskKind
    detail: Text
    paper_id: RowId | None = None
    claim_id: Name | None = None


class QueueCandidatesArgs(_Args):
    keys: list[Key] = Field(max_length=10_000)


class UpdateCandidateArgs(_Args):
    """Claim the next candidate (state processing), or record how one ended."""

    state: _CandidateState
    key: Key | None = None
    error: Text | None = None

    @model_validator(mode="after")
    def _claim_or_finish(self):
        if self.state == CandidateState.PROCESSING:
            if self.key is not None or self.error is not None:
                raise ValueError("claiming takes the next candidate: state only")
        elif self.key is None:
            raise ValueError("a key is needed")
        return self


class SetWatermarkArgs(_Args):
    system: Name
    time: AwareDatetime


class OutputFileArgs(_Args):
    """For write_brief and export_trace."""

    path: LocalPath


class DecideTaskArgs(_Args):
    """A reviewer's decision on one task; `choice` is for an ambiguous one."""

    task_id: RowId
    decision: _ReviewDecision
    choice: _Outcome | None = None


# The allowlist. There is no action that deletes or sends anything.
READ_ACTIONS: dict[str, type[_Args]] = {
    "search_pubmed": SearchPubmedArgs,
    "fetch_records": FetchRecordsArgs,
    "read_drop_folder": ReadDropFolderArgs,
    "fetch_fulltext": FetchFulltextArgs,
    "model_screen": ModelArgs,
    "model_extract": ModelArgs,
    "model_investigate": ModelArgs,
    "model_choose_queries": ChooseQueriesArgs,
    "read_tool": ReadToolArgs,
    "fetch_notices": FetchNoticesArgs,
}
WRITE_ACTIONS: dict[str, type[_Args]] = {
    "file_paper": FilePaperArgs,
    "apply_notice": ApplyNoticeArgs,
    "record_notice_checks": FetchNoticesArgs,
    "link_evidence": LinkEvidenceArgs,
    "set_claim_status": SetClaimStatusArgs,
    "create_task": CreateTaskArgs,
    "queue_candidates": QueueCandidatesArgs,
    "update_candidate": UpdateCandidateArgs,
    "set_watermark": SetWatermarkArgs,
    "record_investigation": RecordInvestigationArgs,
    "reschedule_investigation": RescheduleInvestigationArgs,
    "record_rejections": RecordRejectionsArgs,
    "write_brief": OutputFileArgs,
    "export_trace": OutputFileArgs,
}
# What a person may do through human_write. A run's Gateway never allows these.
HUMAN_ACTIONS: dict[str, type[_Args]] = {"decide_task": DecideTaskArgs}
# Each start of one counts against the model-call budget.
MODEL_ACTIONS = frozenset(
    {"model_screen", "model_extract", "model_investigate", "model_choose_queries"}
)
# Still allowed once a budget is used up, so that a run can report what it did.
_CLOSING_ACTIONS = frozenset({"write_brief", "export_trace"})

# What goes into an event

_MAX_STORED = 500  # characters of any one stored string
_MAX_NAME = 100
_MAX_REASONS = 10
_SECRETS = re.compile(
    r"sk-[A-Za-z0-9_\-]{8,}"
    r"|bearer\s+\S+"
    r"|(?:api[_-]?key|access[_-]?token|token|secret|password|authorization)"
    r"[\"']?\s*[=:]\s*[\"']?(?:(?:bearer|basic)\s+)?[^\s&\"',;]+",
    re.IGNORECASE,
)


def _clean(text: str, limit: int = _MAX_STORED) -> str:
    """Remove anything that looks like a secret, then cut to the limit."""
    text = _SECRETS.sub("[redacted]", text)
    return text if len(text) <= limit else text[:limit] + "...[cut]"


def _cleaned(value: Any) -> Any:
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, list):
        return [_cleaned(item) for item in value]
    if isinstance(value, dict):
        return {key: _cleaned(item) for key, item in value.items()}
    return value


def _shape(args: Any) -> dict[str, Any]:
    """Describe rejected arguments by field names and types, without values."""
    if not isinstance(args, Mapping):
        return {"rejected_type": type(args).__name__}
    fields = list(args.items())[:20]
    return {
        "rejected_fields": {
            _clean(str(name), _MAX_NAME): type(value).__name__ for name, value in fields
        }
    }


def _check_arguments(
    action: str, args: Any, allowed: Mapping[str, type[_Args]]
) -> tuple[dict[str, Any], str | None]:
    """The arguments as they may be logged, and why the action is not allowed.

    The reason is None if the name is on the allowlist and the arguments fit its
    schema. Rejected arguments are logged without their values.
    """
    checked = None
    problem = None
    schema = allowed.get(action)
    if schema is None:
        problem = "unknown action for this method"
    elif not isinstance(args, Mapping):
        problem = "arguments must be a mapping"
    else:
        try:
            checked = schema.model_validate(dict(args))
        except ValidationError as error:
            # Field and error type only: messages can quote the input.
            found = error.errors(include_input=False, include_url=False)
            problem = "; ".join(
                ".".join(_clean(str(part), _MAX_NAME) for part in item["loc"])
                + ": "
                + item["type"]
                for item in found[:_MAX_REASONS]
            )
    if checked is None:
        return _shape(args), problem
    unset = {name for name in checked.omit_unset if getattr(checked, name) is None}
    return _cleaned(checked.model_dump(mode="json", exclude=unset)), problem


def _refusal_text(refusal: Exception) -> str:
    return f"{type(refusal).__name__}: {refusal}"


def _record(
    store: Store,
    run_id: int,
    actor: str,
    action: str,
    arguments: dict[str, Any],
    decision: Decision,
    result: str = "",
    cost_usd: float = 0.0,
) -> None:
    """Save one audit event, its strings cleaned. `arguments` are already clean."""
    store.add_event(
        run_id,
        actor=actor,
        action=_clean(str(action), _MAX_NAME),
        arguments=arguments,
        decision=decision,
        result=_clean(result),
        cost_usd=cost_usd,
    )


def human_write(
    store: Store,
    action: str,
    args: Mapping[str, Any],
    fn: Callable[[], T],
    actor: str = "human",
) -> T:
    """Run a person's write: `fn`, in a transaction, if the action is allowed.

    The action must be in HUMAN_ACTIONS and the arguments must fit its schema.
    It belongs to no run, so its events go under CONTROL_RUN, and it is allowed
    while the system is halted. The domain rows and the `completed` event commit
    together, or not at all. A refusal, here or by `fn`, is recorded as denied
    and raised; any other error is recorded as failed.
    """
    if store.in_transaction:
        raise RuntimeError(
            "do not use human_write inside store.transaction(): "
            "a rollback there would erase audit events"
        )
    stored, problem = _check_arguments(action, args, HUMAN_ACTIONS)

    def log(decision: Decision, result: str) -> None:
        _record(store, CONTROL_RUN, actor, action, stored, decision, result)

    try:
        if problem is not None:
            raise Refused(problem)
        with store.transaction():
            result = fn()
            log(Decision.COMPLETED, _summary(action, result))
    except Refused as refusal:
        log(Decision.DENIED, _refusal_text(refusal))
        raise
    except BaseException as error:
        log(Decision.FAILED, type(error).__name__)
        raise
    return result


def _summary(action: str, result: Any) -> str:
    """A short description of a result that never includes its contents.

    Only counts and yes/no answers: no document text and no model free text.
    """
    if isinstance(result, SearchPage):
        truncated = str(result.truncated).lower()
        return f"found {len(result.pmids)}, truncated {truncated}"
    if isinstance(result, Decided):
        status = result.status
        said = "None" if status is None else f"claim status {status.value}"
        if result.opened_task is not None:
            said += f"; opened task {result.opened_task}"
        return said
    if (
        action == "model_screen"
        and isinstance(result, tuple)
        and result
        and isinstance(result[0], bool)
    ):
        return f"relevant {str(result[0]).lower()}"
    if action == "fetch_notices" and isinstance(result, tuple) and len(result) == 2:
        found, missed = result
        return f"{len(found)} notices, {len(missed)} papers not fully checked"
    if result is None or isinstance(result, (bool, int, float)):
        return str(result)
    if isinstance(result, str):
        return f"str of {len(result)} characters"
    if isinstance(result, (list, tuple, set, dict)):
        return f"{type(result).__name__} of {len(result)}"
    summary = type(result).__name__
    key = getattr(result, "key", None)
    if isinstance(key, str):
        summary += f" key={key}"
    return _clean(summary)


def _reported_cost(source: Any) -> Any:
    """The cost_usd that a result or an error says it used, or None.

    Looked for on `source.usage` and, for a tuple, on any member.
    """
    holders = [getattr(source, "usage", None)]
    if isinstance(source, tuple):
        holders.extend(source)
    for holder in holders:
        cost = getattr(holder, "cost_usd", None)
        if cost is not None:
            return cost
    return None


def _steady_clock() -> Callable[[], float]:
    """Seconds since the epoch that never jump if the system time is changed."""
    wall, steady = time.time(), time.monotonic()
    return lambda: wall + (time.monotonic() - steady)


class Gateway:
    """The only way a run acts. It enforces the run's budgets.

    Budgets belong to the run: a new Gateway counts what the run's events record
    and measures time from the run's start. Use one at a time: it does not see
    what another does after it is made.

    `Stopped` and `BudgetExceeded` end the run's work: do not treat them as the
    failure of one paper. After `BudgetExceeded` only write_brief and
    export_trace are allowed, and, once `open_notice_reserve` was called, the
    retraction check of the papers this run filed, for at most
    NOTICE_RESERVE_SECONDS. After `Stopped`, nothing is.
    """

    def __init__(
        self,
        store: Store,
        run_id: int,
        budgets: Budgets | None = None,
        *,
        actor: str = "agent",
        clock: Callable[[], float] | None = None,
    ):
        """`clock` gives seconds since the epoch. KeyError if no such run."""
        self._store = store
        self._run_id = run_id
        self._budgets = budgets or Budgets()
        self._actor = actor
        self._clock = clock or _steady_clock()
        self._started = store.run_started(run_id).timestamp()
        self._model_calls = 0
        self._papers = 0
        self._cost = 0.0
        self._exhausted: str | None = None
        self._writing = 0  # depth of nested write()
        self._reserve_end: float | None = None  # by the clock
        self._applying: int | None = None  # paper of a reserved apply_notice
        # Denials and failures waiting until no write transaction is open.
        self._pending: list[dict[str, Any]] = []
        self._restore()

    def _restore(self) -> None:
        """Rebuild the counts and any exhaustion from the run's events."""
        for event in self._store.events(self._run_id):
            self._cost += event.cost_usd
            if event.action in MODEL_ACTIONS and event.decision == Decision.STARTED:
                self._model_calls += 1
            # Saved with the paper itself, so a rolled-back write leaves none.
            if event.action == "file_paper" and event.decision == Decision.COMPLETED:
                self._papers += 1
            if event.decision == Decision.DENIED:
                kind, _, reason = event.result.partition(": ")
                if kind == BudgetExceeded.__name__:
                    self._exhausted = reason

    @property
    def cost_usd(self) -> float:
        return self._cost

    @property
    def budgets(self) -> Budgets:
        return self._budgets

    @property
    def model_calls_left(self) -> int:
        """Model calls of the run's budget still unused; never below 0."""
        return max(0, self._budgets.max_model_calls - self._model_calls)

    @property
    def papers_left(self) -> int:
        """Papers the run may still file; never below 0."""
        return max(0, self._budgets.max_new_papers - self._papers)

    @property
    def seconds_left(self) -> float:
        """Seconds of the run's time budget still unused; never below 0."""
        used = self._clock() - self._started
        return max(0.0, self._budgets.max_seconds - used)

    @property
    def exhausted(self) -> str | None:
        """Which budget is used up, or None."""
        if self._exhausted is None:
            if self._cost > self._budgets.max_cost_usd:
                self._exhausted = f"cost is over US${self._budgets.max_cost_usd:.2f}"
            elif self._clock() - self._started > self._budgets.max_seconds:
                self._exhausted = f"over {self._budgets.max_seconds:g} seconds"
        return self._exhausted

    def open_notice_reserve(self) -> None:
        """Start the reserve for checking this run's own papers for retractions.

        These checks cost no model money. The reserve starts once and cannot be
        extended. It lifts budgets only: a stopped run is still refused.
        """
        if self._reserve_end is None:
            self._reserve_end = self._clock() + NOTICE_RESERVE_SECONDS

    def _reserved(self, action: str, args: dict[str, Any]) -> bool:
        """Whether the reserve allows this action although a budget is used up."""
        if self._applying is not None:  # the writes that make up one retraction
            if action == "set_claim_status":
                return True
            return (
                action == "create_task"
                and args["kind"] == TaskKind.RETRACTION
                and args["paper_id"] == self._applying
            )
        if self._reserve_end is None or self._clock() > self._reserve_end:
            return False
        if action == "fetch_notices":
            return set(args["paper_ids"]) <= self._store.papers_filed(self._run_id)
        if action == "apply_notice" and args["kind"] == "retraction":
            return args["paper_id"] in self._store.papers_filed(self._run_id)
        return False

    def call(self, action: str, args: Mapping[str, Any], fn: Callable[[], T]) -> T:
        """Run a read or a model call. No transaction is held while `fn` runs.

        A `started` event is committed before `fn` runs. If the run stops while
        it runs, the cost is recorded, the result is dropped and Stopped raised.
        """
        self._check_no_outside_transaction()
        try:
            if self._writing:
                # The write lock is held, so a stop would have to wait for fn.
                error = Refused("a call cannot run inside a write")
                self._deny(action, _shape(args), error)
                raise error
            with self._store.transaction():
                stored = self._admit(action, args, READ_ACTIONS)
                self._log(action, stored, Decision.STARTED)
            if action in MODEL_ACTIONS:
                self._model_calls += 1
            try:
                result = fn()
            except Exception as error:
                decision, said = Decision.FAILED, type(error).__name__
                if getattr(error, "outcome_unknown", False):
                    decision = Decision.OUTCOME_UNKNOWN
                    said += (
                        ": no answer was received in time; a remote request may "
                        "or may not have been made"
                    )
                cost = self._charge(action, stored, error)
                self._log(action, stored, decision, said, cost)
                raise
            cost = self._charge(action, stored, result)
            with self._store.transaction():
                summary = _summary(action, result)
                self._log(action, stored, Decision.COMPLETED, summary, cost)
                stopped = self._stopped()
                if stopped:
                    self._deny(action, stored, stopped)
            if stopped:
                raise stopped
            return result
        finally:
            self._flush()

    def write(self, action: str, args: Mapping[str, Any], fn: Callable[[], T]) -> T:
        """Run `fn` in a transaction that first re-reads the run's state.

        The domain rows and the `completed` event commit together, or not at
        all. A write may contain other writes, but no calls.
        """
        self._check_no_outside_transaction()
        papers = self._papers
        stored = None
        applying = self._applying
        self._writing += 1
        try:
            with self._store.transaction():
                stored = self._admit(action, args, WRITE_ACTIONS)
                if action == "apply_notice" and self._reserved(action, stored):
                    self._applying = stored["paper_id"]
                if action == "file_paper":
                    self._papers += 1  # counted now, so nesting cannot pass it
                result = fn()
                self._log(action, stored, Decision.COMPLETED, _summary(action, result))
            return result
        except BaseException as error:
            self._papers = papers  # nothing filed in here was committed
            if stored is not None:
                self._defer(action, stored, Decision.FAILED, type(error).__name__)
            raise
        finally:
            self._applying = applying
            self._writing -= 1
            self._flush()

    def _check_no_outside_transaction(self) -> None:
        if self._store.in_transaction and not self._writing:
            raise RuntimeError(
                "do not use the gateway inside store.transaction(): "
                "a rollback there would erase audit events"
            )

    def _admit(
        self, action: str, args: Any, allowed: Mapping[str, type[_Args]]
    ) -> dict[str, Any]:
        """Return the arguments to log, or record a denial and raise.

        Call inside a transaction, so the run state read here still holds when
        it commits.
        """
        stored, problem = _check_arguments(action, args, allowed)
        refusal = self._stopped()
        if refusal is None and problem is not None:
            refusal = Refused(problem)
        if refusal is None:
            refusal = self._over_budget(action, stored)
        if refusal is not None:
            self._deny(action, stored, refusal)
            raise refusal
        return stored

    def _stopped(self) -> Stopped | None:
        state = self._store.run_state(self._run_id)
        if state == RunState.RUNNING:
            return None
        return Stopped(f"run {self._run_id} is {state}")

    def _over_budget(
        self, action: str, args: dict[str, Any]
    ) -> BudgetExceeded | None:
        if action in _CLOSING_ACTIONS:
            return None
        if self.exhausted is None:
            limits = self._budgets
            if action in MODEL_ACTIONS and self._model_calls >= limits.max_model_calls:
                self._exhausted = f"{limits.max_model_calls} model calls used"
            elif action == "file_paper" and self._papers >= limits.max_new_papers:
                self._exhausted = f"{limits.max_new_papers} new papers filed"
        if self.exhausted is None or self._reserved(action, args):
            return None
        return BudgetExceeded(self.exhausted)

    def _charge(self, action: str, stored: dict[str, Any], source: Any) -> float:
        """Add the cost a result or error reports, and return it."""
        cost = _reported_cost(source)
        if cost is None:
            return 0.0
        if (
            not isinstance(cost, (int, float))
            or not math.isfinite(cost)
            or cost < 0
        ):
            self._exhausted = "a call reported an unusable cost"
            # The cost cannot be stored, so record what it did to the budget.
            self._deny(action, stored, BudgetExceeded(self._exhausted))
            return 0.0
        self._cost += cost
        return float(cost)

    def _deny(self, action: str, stored: dict[str, Any], refusal: Exception) -> None:
        self._defer(action, stored, Decision.DENIED, _refusal_text(refusal))

    def _defer(
        self, action: str, stored: dict[str, Any], decision: Decision, result: str
    ) -> None:
        self._pending.append(
            dict(action=action, arguments=stored, decision=decision, result=result)
        )

    def _flush(self) -> None:
        """Save waiting events, once no write that could roll them back is open."""
        if self._writing or not self._pending:
            return
        with self._store.transaction():
            for event in self._pending:
                self._log(**event)
        self._pending.clear()

    def _log(
        self,
        action: str,
        arguments: dict[str, Any],
        decision: Decision,
        result: str = "",
        cost_usd: float = 0.0,
    ) -> None:
        _record(
            self._store,
            self._run_id,
            self._actor,
            action,
            arguments,
            decision,
            result,
            cost_usd,
        )
