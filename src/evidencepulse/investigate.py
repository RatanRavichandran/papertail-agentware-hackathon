"""Reading full text when an abstract is not comparable with a claim.

    needs_full_text? -> read sections -> injection detector on every one
        -> the model chooses sections (at most 6 read-only tool calls)
        -> extract again -> quote verifier -> merge

The model only chooses what is read. If it cannot give a usable step, code
chooses by section title instead.

Full text is untrusted data. One instruction-like section quarantines the paper
before the model sees any of it. Only the paper in hand is read: no tool takes a
URL or another paper's identifier. Every value goes through the same quote
verifier as an abstract's, and a unit or threshold is checked against every
section, whether the model read it or not.
"""

import json
import re
from collections.abc import Callable, Sequence

from pydantic import BaseModel

from evidencepulse.domain import (
    THRESHOLD_NOT_STATED,
    Claim,
    Condition,
    Described,
    Metric,
    ModelError,
    Outcome,
    Paper,
    PubMedError,
    Refused,
    Rejection,
    Result,
    Setting,
    Step,
    Unit,
)
from evidencepulse.fulltext import (
    FullTextSource,
    Section,
    pick_sections,
    search_sections,
)
from evidencepulse.gateway import Gateway
from evidencepulse.intake import detect_injection, safe_doi
from evidencepulse.model import Model, with_one_retry
from evidencepulse.pubmed import DEFAULT_MAX_SECONDS
from evidencepulse.rules import compare
from evidencepulse.verify import states_other, verify_result

SEPARATOR = "\n\n[...]\n\n"
MAX_EVIDENCE_CHARS = 90_000
MIN_MODEL_CALLS_LEFT = 10  # with fewer, the calls are kept for other papers
_MAX_VALUE = 500  # characters of a rejected value
_MAX_ERROR = 200
MAX_TOOL_CALLS = 6  # for each paper; saying finish is not one
_MAX_SHOWN = 6_000  # characters of one tool result shown to the model
_MAX_TITLE = 200  # characters of a title in the list of sections
# Model calls that choosing leaves for the second extraction and its retry.
_CALLS_KEPT = 2
_NOT_STATED = {
    "condition": Condition.NOT_STATED,
    "setting": Setting.NOT_STATED,
    "threshold": THRESHOLD_NOT_STATED,
    "unit": Unit.NOT_STATED,
}
_METRICS = ("sensitivity", "specificity")
_SPLIT_QUOTE = "the quote joins separate lines or passages of the full text"


class Investigation(BaseModel):
    """What reading one paper's full text did."""

    tried: list[str] = []  # steps taken, for people: never any document text
    results: list[Result] = []  # verified against the text that was read
    rejections: list[Rejection] = []
    quarantine: str = ""  # why the paper must not be used at all
    unavailable: str = ""  # why there was no full text to read
    # The full text was not had, or not extracted from: worth trying again later.
    unread: bool = False


def missing_fields(
    claims: list[Claim], results: list[Result]
) -> dict[str, list[str]]:
    """By system, the names of what its claims need that the results do not give.

    A claim with no result for its system lacks every matched field and every
    metric it sets a minimum for. A result for its system lacks a matched field it
    leaves not stated and a metric the claim sets a minimum for that it does not
    give. A value that is stated and differs from the claim's is not missing. Only
    names are returned, never what a claim hopes to find.
    """
    missing: dict[str, dict[str, None]] = {}
    for claim in claims:
        wanted = [m for m in _METRICS if getattr(claim, f"min_{m}") is not None]
        matching = [r for r in results if compare(claim, r).outcome != Outcome.EXCLUDED]
        names = [] if matching else [*_NOT_STATED, *wanted]
        for result in matching:
            names += [f for f, v in _NOT_STATED.items() if getattr(result, f) == v]
            names += [m for m in wanted if getattr(result, m) is None]
        if names:
            missing.setdefault(claim.system, {}).update(dict.fromkeys(names))
    return {system: list(names) for system, names in missing.items()}


def needs_full_text(claims: list[Claim], results: list[Result]) -> bool:
    """Whether something a claim needs is missing from these verified results."""
    return bool(missing_fields(claims, results))


def could_complete(claim: Claim, results: list[Result]) -> bool:
    """Whether full text could make a cannot_compare paper comparable.

    True if the paper gives no result for the claim's system, or one whose
    differing fields are all merely not stated. A stated difference is not
    something more reading changes.
    """
    comparisons = [(compare(claim, r), r) for r in results]
    matching = [(c, r) for c, r in comparisons if c.outcome != Outcome.EXCLUDED]
    return not matching or any(
        all(getattr(r, f) == _NOT_STATED[f] for f in c.mismatched_fields)
        for c, r in matching
    )


def evidence_text(paper_text: str, read: list[str]) -> str:
    """The paper's text and the parts read, at most 90,000 characters.

    Too long a text is cut at the end of a line, else of a sentence, else of a
    word, so that no number is ever cut short.
    """
    text = SEPARATOR.join([paper_text, *read])
    if len(text) <= MAX_EVIDENCE_CHARS:
        return text
    head = text[: MAX_EVIDENCE_CHARS + 1]
    end = head.rfind("\n")
    if end <= 0:
        sentences = [m.end() for m in re.finditer(r"[.!?](?=\s)", head)]
        end = sentences[-1] if sentences else max(head.rfind(" "), 0)
    return head[:end].rstrip()


# --- checking what was extracted ---


def _same_name(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _with_value(rejection: Rejection, number: int, result: Result) -> Rejection:
    """The rejection with the result's number and the value that was rejected."""
    name, _, part = rejection.field.partition(".")
    value = getattr(result, name)
    if part:
        value = getattr(value, part)
    elif isinstance(value, (Metric, Described)):
        value = value.value
    update = {"result": number, "value": str(value)[:_MAX_VALUE]}
    return rejection.model_copy(update=update)


def _within(result: Result, passages: list[str]) -> tuple[Result, list[Rejection]]:
    """The result without any value whose quote is not inside one passage."""

    def inside(quote: str) -> bool:
        quote = " ".join(quote.split())
        return any(quote in passage for passage in passages)

    changes: dict = {}
    rejected = []
    quotes = dict(result.category_quotes)
    for name, quote in result.category_quotes.items():
        if not inside(quote):
            del quotes[name]
            changes[name] = _NOT_STATED[name]
            rejected.append(Rejection(field=name, reason=_SPLIT_QUOTE))
    changes["category_quotes"] = quotes
    for name in Result.model_fields:
        value = getattr(result, name)
        if isinstance(value, (Metric, Described)) and not inside(value.quote):
            changes[name] = None
            rejected.append(Rejection(field=name, reason=_SPLIT_QUOTE))
    return result.model_copy(update=changes), rejected


def _unless_contradicted(
    result: Result, paper_text: str, stated_in: list[str]
) -> tuple[Result, list[Rejection]]:
    """Unstate a unit or threshold taken from full text that is not the only one.

    It is taken from the full text if its quote is not in the paper's own text. It
    then stands only if nothing in `stated_in` speaks of another one: otherwise it
    may belong to another analysis than the figures it would be paired with.
    """
    own = " ".join(paper_text.split())
    quotes = dict(result.category_quotes)
    changes: dict = {}
    rejected = []
    for name in ("threshold", "unit"):
        quote = quotes.get(name)
        if quote is None or " ".join(quote.split()) in own:
            continue
        value = getattr(result, name)
        if any(states_other(name, value, text) for text in stated_in):
            del quotes[name]
            changes[name] = _NOT_STATED[name]
            reason = f"the paper also states a different {name}"
            rejected.append(Rejection(field=name, reason=reason))
    changes["category_quotes"] = quotes
    return result.model_copy(update=changes), rejected


def verify_results(
    results: list[Result],
    claims: list[Claim],
    text: str,
    passages: list[str] | None = None,
    check: Callable[[Result], tuple[Result, list[Rejection]]] | None = None,
) -> tuple[list[Result], list[Rejection]]:
    """Match each extracted result to a watched system and check its quotes.

    A result for no watched system is rejected. With `passages`, every quote must
    also lie inside one of them. `check` may then remove more of a result.
    """
    kept: list[Result] = []
    rejections: list[Rejection] = []
    squashed = None if passages is None else [" ".join(p.split()) for p in passages]
    for number, result in enumerate(results, 1):
        claim = next(
            (
                c
                for c in claims
                if any(_same_name(result.system, n) for n in (c.system, *c.aliases))
            ),
            None,
        )
        if claim is None:
            unmatched = Rejection(
                field="system", reason="not a watched system named in the text"
            )
            rejections.append(_with_value(unmatched, number, result))
            continue
        result = result.model_copy(update={"system": claim.system})
        checked, rejected = verify_result(result, text)
        if squashed is not None:
            checked, split = _within(checked, squashed)
            rejected += split
        if check is not None:
            checked, more = check(checked)
            rejected += more
        rejections += [_with_value(r, number, result) for r in rejected]
        kept.append(checked)
    return kept, rejections


# --- putting the two readings together ---


def _completes(new: Result, old: Result, triggering: list[Claim]) -> bool:
    """Whether `new` is the same result as `old` with something missing filled in.

    `old` must be incomplete or not comparable for each claim on its system that
    caused the read. Every category and metric it states must be the same in `new`.
    """
    if new.system != old.system:
        return False
    outcomes = {compare(c, old).outcome for c in triggering if c.system == old.system}
    if not outcomes or not outcomes <= {Outcome.INCOMPLETE, Outcome.CANNOT_COMPARE}:
        return False
    if any(
        getattr(old, field) not in (missing, getattr(new, field))
        for field, missing in _NOT_STATED.items()
    ):
        return False
    for name in _METRICS:
        metric = getattr(old, name)
        if metric is None:
            continue
        found = getattr(new, name)
        stated = metric.model_dump(exclude={"quote"}, exclude_none=True)
        if found is None or any(getattr(found, k) != v for k, v in stated.items()):
            return False
    return True


def merge_results(
    claims: list[Claim], old: list[Result], new: list[Result]
) -> tuple[list[Result], int]:
    """The paper's results after the second reading, and how many are new.

    New results count only for the systems of the claims that caused the read. One
    that completes an earlier result replaces it; otherwise both stay.
    """
    triggering = [c for c in claims if needs_full_text([c], old)]
    systems = {c.system for c in triggering}
    new = [r for r in new if r.system in systems]
    kept = [a for a in old if not any(_completes(b, a, triggering) for b in new)]
    added = sum(b not in old for b in new)
    return kept + [b for b in new if b not in kept], added


# --- the investigation ---


def _error(error: Exception) -> str:
    """An error as it may be stored: only some messages never quote a document."""
    if isinstance(error, (PubMedError, ModelError, Refused)):
        return f"{type(error).__name__}: {error}"[:_MAX_ERROR]
    return type(error).__name__


def _read_sections(
    paper: Paper, source: FullTextSource, gateway: Gateway
) -> list[Section]:
    pubmed = getattr(source, "pubmed", None)

    def read():
        if pubmed is not None:
            pubmed.max_seconds = min(DEFAULT_MAX_SECONDS, gateway.seconds_left)
        return source.sections(paper)

    args = {"content_hash": paper.content_hash, "pmcid": paper.pmcid}
    return gateway.call("fetch_fulltext", args, read)


def _flagged(sections: list[Section]) -> str:
    """Why these sections quarantine their paper, or an empty string."""
    for section in sections:
        # Read twice: running on, and with each line (a paragraph or table row)
        # starting a sentence of its own, so that neither hides an instruction.
        running = f"{section.title}\n\n{section.text}"
        apart = running.replace("\n", "\n\n")
        flags = dict.fromkeys(detect_injection(running) + detect_injection(apart))
        if flags:
            return f"injection: {', '.join(flags)} (full-text section {section.id})"
    return ""


def section_text(section: Section) -> str:
    """A section as it is added to the text the model reads."""
    # The full stop keeps the title out of the first sentence, which the verifier
    # reads on its own.
    return f"{section.title.rstrip('.')}.\n{section.text}"


# --- the tools the model may use ---


def _shown(text: str) -> str:
    """A tool result as the model is shown it."""
    if len(text) <= _MAX_SHOWN:
        return text
    note = "[cut here for this record; extraction gets each section read in full]"
    return f"{text[:_MAX_SHOWN]} {note}"


def _run_tool(step: Step, paper: Paper, sections: list[Section]) -> str:
    """What one read-only tool says about the paper in hand."""
    if step.tool == "list_sections":
        return _shown(
            "\n".join(
                f"{s.id} | {s.title[:_MAX_TITLE]} | {len(s.text)} characters"
                for s in sections
            )
        )
    if step.tool == "read_section":
        for section in sections:
            if section.id == step.section_id:
                return _shown(section_text(section))
        return "no such section"
    if step.tool == "search_text":
        found = search_sections(sections, step.query)
        lines = [f"{section}: {snippet}" for section, snippet in found]
        return _shown("\n".join(lines)) or "no section holds that text"
    # get_publication_metadata: from the stored record. It helps the model find
    # its way and is never part of the text results are extracted from.
    record = {name: getattr(paper, name) for name in ("title", "pmid", "doi", "pmcid")}
    # The title went through the detector at intake; the DOI did not.
    if paper.doi and not safe_doi(paper.doi):
        record["doi"] = "not shown: it is not a plain identifier"
    return _shown(json.dumps(record, ensure_ascii=False))


def _tool_args(step: Step, paper: Paper, known: set[str]) -> dict:
    """The gateway arguments of a step, which are logged: none of the model's text.

    A section ID is passed on only if the paper has that section, else as
    "unknown". Of a search query only the length is.
    """
    section_id = ""
    if step.tool == "read_section":
        section_id = step.section_id if step.section_id in known else "unknown"
    return {
        "content_hash": paper.content_hash,
        "tool": step.tool,
        "section_id": section_id,
        "query_chars": len(step.query) if step.tool == "search_text" else 0,
    }


class _CallsKept(Exception):
    """The model calls that are left are kept for the second extraction."""


def _choose_sections(
    paper: Paper,
    claims: list[Claim],
    sections: list[Section],
    missing: dict[str, list[str]],
    gateway: Gateway,
    model: Model,
    calls: list[str],
) -> list[Section]:
    """The sections the model reads, in document order.

    One model call for each step, until it says finish, has used its tool calls
    or only the model calls kept for extraction are left. `calls` is filled with
    what it did: tool names and known section IDs only. ModelError if it cannot
    give a step.
    """
    # One line of JSON for each entry, so that no document text can pose as one.
    record: list[dict] = [
        {"still_missing": missing, "tool_calls_allowed": MAX_TOOL_CALLS}
    ]
    read: set[str] = set()
    known = {section.id for section in sections}
    args = {"content_hash": paper.content_hash, "claim_ids": [c.id for c in claims]}
    for number in range(1, MAX_TOOL_CALLS + 1):
        transcript = "\n".join(json.dumps(e, ensure_ascii=False) for e in record)

        def attempt():
            model.max_seconds = gateway.seconds_left
            return model.investigate(paper.text, claims, transcript)

        def ask():
            # Asked before each attempt, a retry included. A budget that is used
            # up is not this: the gateway is left to refuse the call.
            left = gateway.model_calls_left
            if gateway.exhausted is None and 0 < left <= _CALLS_KEPT:
                raise _CallsKept
            return gateway.call("model_investigate", args, attempt)

        try:
            step, _ = with_one_retry(ask)
        except _CallsKept:
            calls.append("stopped: kept the last model calls for extraction")
            break
        if step.tool == "finish":
            calls.append("finish")
            break
        used = _tool_args(step, paper, known)
        result = gateway.call(
            "read_tool", used, lambda: _run_tool(step, paper, sections)
        )
        call = step.tool
        if step.tool == "read_section":
            if step.section_id in known:
                read.add(step.section_id)
                call += f" {step.section_id}"
            else:
                call += " (no such section)"
        calls.append(call)
        # The record stays in memory, so it shows the model what it asked for.
        entry = {"call": number, "tool": step.tool}
        if step.tool == "read_section":
            entry["section_id"] = step.section_id[:_MAX_TITLE]
        if step.tool == "search_text":
            entry["query"] = step.query
        entry["result"] = result
        record.append({**entry, "tool_calls_left": MAX_TOOL_CALLS - number})
    else:
        calls.append(f"stopped at the limit of {MAX_TOOL_CALLS} tool calls")
    return [section for section in sections if section.id in read]


# --- the second extraction ---


def _extract_again(
    paper: Paper,
    claims: list[Claim],
    sections: list[Section],
    chosen: list[Section],
    gateway: Gateway,
    model: Model,
    found: Investigation,
) -> Investigation:
    """One extraction from the paper's text and the chosen sections, verified."""
    parts = [section_text(section) for section in chosen]
    text = evidence_text(paper.text, parts)
    if len(text) <= len(paper.text) + len(SEPARATOR):
        found.tried.append("no room for any section beside the paper's text")
        return found
    names = ", ".join(section.id for section in chosen)
    cut = len(text) < len(SEPARATOR.join([paper.text, *parts]))
    found.tried.append(
        f"read sections {names}" + (" (cut at the length limit)" if cut else "")
    )
    args = {"content_hash": paper.content_hash, "claim_ids": [c.id for c in claims]}

    def attempt():
        model.max_seconds = gateway.seconds_left
        return model.extract(text, claims)

    try:
        results, _ = with_one_retry(
            lambda: gateway.call("model_extract", args, attempt)
        )
    except ModelError as error:
        # The abstract's results stand: this extra step never loses the paper.
        found.tried.append(f"extraction failed: {_error(error)}")
        found.unread = True
        return found
    # A quote may cross lines of the paper's own text, which can be hard-wrapped,
    # but only one line of a section: a paragraph or a table row.
    body = text[len(paper.text) + len(SEPARATOR) :]
    passages = [paper.text] + [
        line for part in body.split(SEPARATOR) for line in part.split("\n")
    ]
    # Every section of the paper, read or not, may state another unit or threshold.
    stated_in = [paper.text, *(f"{s.title}\n{s.text}" for s in sections)]
    found.results, found.rejections = verify_results(
        results,
        claims,
        text,
        passages,
        lambda result: _unless_contradicted(result, paper.text, stated_in),
    )
    found.tried.append(f"extracted {len(found.results)} result(s) from that text")
    return found


def investigate(
    paper: Paper,
    claims: list[Claim],
    source: FullTextSource,
    gateway: Gateway,
    model: Model,
    results: Sequence[Result] = (),
) -> Investigation:
    """Read the parts of the paper's full text the model chooses and extract again.

    `results` are the verified results so far; they say what is still missing. A
    source that cannot be read sets `unavailable`; it is not an error. That, a
    reading skipped for lack of model calls and a failed extraction set `unread`. If the
    model gives no usable step, sections are chosen by title. `Stopped` and
    `BudgetExceeded` pass through.
    """
    if gateway.model_calls_left < MIN_MODEL_CALLS_LEFT:
        return Investigation(
            tried=[
                f"full text not read: fewer than {MIN_MODEL_CALLS_LEFT} model calls left"
            ],
            unread=True,
        )
    kind = (
        "synthetic local full-text file"
        if getattr(source, "synthetic", False)
        else "open-access full text"
    )
    try:
        sections = _read_sections(paper, source, gateway)
    except (PubMedError, OSError, ValueError, Refused) as error:
        reason = f"full text not available: {_error(error)}"
        return Investigation(tried=[reason], unavailable=reason, unread=True)
    if not sections:
        reason = "full text not available"
        tried = [f"{reason} ({kind})"]
        return Investigation(tried=tried, unavailable=reason, unread=True)
    found = Investigation(tried=[f"read {kind}: {len(sections)} section(s)"])
    found.quarantine = _flagged(sections)
    if found.quarantine:
        found.tried.append(found.quarantine)
        return found
    missing = missing_fields(claims, list(results))
    calls: list[str] = []
    failure = ""
    try:
        chosen = _choose_sections(
            paper, claims, sections, missing, gateway, model, calls
        )
    except ModelError as error:
        failure = _error(error)
    if calls:
        found.tried.append(f"model's calls: {', '.join(calls)}")
    if failure:
        found.tried.append(
            f"the model could not choose ({failure}); sections chosen by title"
        )
        chosen = pick_sections(sections)
    if not chosen:
        found.tried.append(
            "no section titled as methods, results or a table"
            if failure
            else "no section read, so no second extraction"
        )
        return found
    return _extract_again(paper, claims, sections, chosen, gateway, model, found)
