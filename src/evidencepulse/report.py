"""The Markdown reading brief and the JSON Lines trace export.

Text that did not come from this code (titles, file names, quotes, reasons,
errors, task details, claim fields) is only ever written inside an inline code
span, on one line, with a fence longer than any backtick run in it. Markdown
does not read headings, links, images, HTML or autolinks inside a code span,
so such text cannot forge any of them.
"""

import contextlib
import json
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from evidencepulse.domain import (
    CandidateNote,
    FollowupNote,
    NoticeNote,
    PaperRef,
    RejectionNote,
    RunSummary,
    SearchNote,
    SourceNote,
    UnresolvedNote,
)
from evidencepulse.store import MAX_RETRIES, Store

MAX_SHOWN = 300  # characters of one untrusted value in the brief
PARTIAL_SUFFIX = ".partial"  # a file being written; renamed when whole
NOT_FINAL_SUFFIX = "-not-final"  # a brief whose run did not end as it says
_PMID = re.compile(r"[0-9]{1,9}")


def _code(value: object) -> str:
    """Untrusted text as one inline code span."""
    text = " ".join(str(value).split())
    text = "".join(c for c in text if c.isprintable())
    if len(text) > MAX_SHOWN:
        text = text[:MAX_SHOWN] + "..."
    if not text:
        return "(empty)"
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text[0] in "` " or text[-1] in "` " else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _labels(paper: PaperRef) -> str:
    labels = []
    if paper.synthetic:
        labels.append("synthetic")
    if paper.source.endswith(":recorded"):
        labels.append("recorded")
    if not paper.verified:
        labels.append("unverified")
    return f" ({', '.join(labels)})" if labels else ""


def _paper(paper: PaperRef | None) -> str:
    if paper is None:
        return "no paper"
    if paper.source.startswith("pubmed") and paper.pmid and _PMID.fullmatch(paper.pmid):
        name = f"PMID {paper.pmid}"
    else:
        name = f"file {_code(paper.source)}"
        if paper.pmid:
            name += f" claiming PMID {_code(paper.pmid)}"
    if paper.title:
        name += f" {_code(paper.title)}"
    return name + _labels(paper)


def _candidate(note: CandidateNote) -> str:
    line = f"- {_code(note.key)}, attempt {note.attempts}"
    return line + (f": {_code(note.error)}" if note.error else "")


def _source(note: SourceNote) -> str:
    return f"- {_code(note.source)}: {_code(note.reason)}"


def _rejection(note: RejectionNote) -> str:
    line = f"- {_paper(note.paper)}: "
    if note.result is not None:
        line += f"result {note.result}, "
    return line + f"{_code(note.field)} = {_code(note.value)}, {_code(note.reason)}"


def _notice(note: NoticeNote, retracted: set[int]) -> str:
    notice = note.notice
    source = notice.source
    if source == "sandbox":
        source = "sandbox (synthetic notice)"
    line = (
        f"- {_paper(note.paper)}: {notice.kind} reported by {source}, "
        f"notice {_code(notice.reference)}"
    )
    if notice.kind == "correction":
        if notice.paper_id in retracted:
            line += ". No correction task: the paper has a retraction notice."
        elif note.known:
            line += ". Already recorded in an earlier run: no new task."
        elif note.applied:
            line += (
                ". Recorded for review: a correction task is open for each claim "
                "the paper touches, or one without a claim. The paper's evidence "
                "still counts."
            )
        else:
            line += (
                ". Correction found but not recorded: the run ended first. A "
                "later run asks again."
            )
    elif note.applied:
        line += ". Applied: the paper's evidence no longer counts."
    else:
        line += ". Retraction found but not applied: the run ended first."
    for change in note.claims:
        line += (
            f"\n  - Claim {_code(change.claim_id)}: {change.status_before} -> "
            f"{change.status_after}; supporting {change.supporting_before} -> "
            f"{change.supporting_after}; contesting {change.contesting_before} -> "
            f"{change.contesting_after}"
        )
    return line


def _retraction_check(summary: RunSummary) -> list[str]:
    if not (summary.notice_check or summary.notices):
        return ["No retraction check is set up in this run."]
    lines = [
        f"- Papers checked by every source in this run: {summary.checked}",
        f"- Notices found: {len(summary.notices) or 'none'}",
    ]
    retracted = {
        n.notice.paper_id for n in summary.notices if n.notice.kind == "retraction"
    }
    lines += [_notice(note, retracted) for note in summary.notices]
    if summary.not_checked:
        lines += [
            "",
            "The check was incomplete for the papers below. This does not show "
            "that they are not retracted, and a missing answer changed nothing.",
            "",
        ]
    for note in summary.not_checked:
        how = "partly checked" if note.partly else "not checked"
        lines.append(f"- {_paper(note.paper)}: {how}, {_code(note.reason)}")
    return lines


def _followup(note: FollowupNote) -> list[str]:
    retry = f", retry {note.retry} of {MAX_RETRIES}" if note.retry else ""
    line = f"- Claim {_code(note.claim_id)}{retry}, started by {_paper(note.paper)}."
    if note.local:
        line += " Searched synthetic local files; PubMed was not searched."
    if note.fallback:
        line += (
            " The model gave no usable choice, so the names-only search was chosen."
        )
    elif note.chosen:
        chosen = ", ".join(_code(i) for i in note.chosen)
        how = "repeated" if note.repeated else "chosen by the model"
        line += f" Searches {how}: {chosen}."
    if note.skipped:
        line += f" Not completed: {_code(note.skipped)}."
    lines = [line]
    for search in note.searches:
        item = f"  - Search {_code(search.query_id)}: "
        if search.error:
            item += f"failed: {_code(search.error)}"
        elif not search.completed:
            item += "did not complete before the run ended."
        else:
            item += f"found {search.found}, new {search.new}"
            if search.truncated:
                item += "; truncated, more records matched"
            item += "."
        lines.append(item)
    if note.completed:
        taken = ", ".join(_code(key) for key in note.candidates) or "none"
        lines.append(f"  - New papers taken: {taken}")
    return lines


def _followups(summary: RunSummary) -> list[str]:
    if not (summary.followup_check or summary.followups):
        return ["No follow-up search is set up in this run."]
    return [line for note in summary.followups for line in _followup(note)]


def _unresolved(note: UnresolvedNote) -> str:
    claim = _code(note.claim_id)
    if note.kind == "fulltext":
        line = (
            f"- Claim {claim}: paper {note.paper_id} cannot be compared and its full "
            f"text was not read (recorded in run {note.run_id}); "
        )
    elif note.state == "pending":
        line = (
            f"- Follow-up for claim {claim} has not run (challenged by paper "
            f"{note.paper_id} in run {note.run_id}); "
        )
    else:
        line = (
            f"- Claim {claim}: follow-up searches ran and it is still unresolved "
            f"(challenged by paper {note.paper_id} in run {note.run_id}); "
        )
    used = f"{note.retries} of {MAX_RETRIES} retries used"
    if note.state == "exhausted":
        return line + f"no further retry is scheduled ({used})."
    if note.next_retry is None:
        return line + f"no retry time is set yet ({used})."
    time = note.next_retry.astimezone(timezone.utc)
    return line + f"next retry by a run from {time:%Y-%m-%d %H:%M} UTC ({used})."


def _span(search: SearchNote) -> str:
    return f"{search.since:%Y-%m-%d} to {search.until:%Y-%m-%d}"


def _search(search: SearchNote) -> str:
    line = f"- {_code(search.system)}, {_span(search)}: "
    if search.error:
        return line + f"failed: {_code(search.error)}"
    found = f"found {search.found}, newly queued {search.queued}"
    if search.truncated:
        found += "; truncated, PubMed reported more matches"
    if search.completed:
        return line + found + "." + _unmatched(search)
    line += "did not complete before the run ended"
    # Counts are only worth stating if the search itself came back with some.
    return line + (f" ({found})." if search.found else ".")


def _unmatched(search: SearchNote) -> str:
    """The names PubMed did not find or ignored, for a search that found nothing."""
    parts = [_code(name) for name in search.unmatched]
    if search.unmatched_other:
        plural = "" if search.unmatched_other == 1 else "s"
        parts.append(f"{search.unmatched_other} other phrase{plural}, not shown")
    if not parts:
        return ""
    return f" Reported as not found or ignored by PubMed: {', '.join(parts)}."


def _section(lines: list[str], title: str, items: list[str]) -> None:
    lines += ["", f"## {title}", ""]
    lines += items or ["None."]


def render_brief(summary: RunSummary) -> str:
    lines = [f"# EvidencePulse reading brief, run {summary.run_id}", ""]
    if summary.mode == "sandbox":
        lines.append(
            "**Sandbox run.** Every claim, paper and model answer here is synthetic, "
            "mock or recorded test data. None of it is a real finding."
        )
    elif summary.synthetic:
        lines.append(
            "**Contains synthetic, mock or recorded data**, labelled where it "
            "appears. Live mode does not count it as evidence."
        )
    if summary.partial:
        lines += [
            "",
            f"**Partial brief.** The run ended early ({_code(summary.end_reason)}). "
            "Work it did not reach is listed under Searches (systems not searched "
            "or searches not completed), Follow-up investigation (follow-ups not "
            "finished), Still queued (queued papers) and Not read (searches and "
            "drop-folder files not read or not queued).",
        ]
    model = f"Model: {_code(summary.model)}"
    if summary.model == "mock":
        model += " (mock or recorded responses, not a live model)"
    lines += [
        "",
        f"- Mode: {summary.mode}",
        f"- {model}",
        f"- Run state: {summary.state}",
        f"- Model calls: {summary.model_calls}; cost US${summary.cost_usd:.4f}",
    ]

    lines += ["", "## What changed", ""]
    if not summary.claim_changes:
        lines.append("No claim changed.")
    for change in summary.claim_changes:
        lines += [
            f"### Claim {_code(change.claim_id)} ({_code(change.system)})",
            "",
            f"- Status: {change.status_before} -> {change.status_after}",
            f"- Supporting evidence: {change.supporting_before} -> "
            f"{change.supporting_after}",
            f"- Contesting evidence: {change.contesting_before} -> "
            f"{change.contesting_after}",
        ]
        lines += [f"- Caused by: {_paper(p)}" for p in change.papers] or [
            "- Caused by: no paper of this run"
        ]
        lines.append("")

    _section(lines, "Follow-up investigation", _followups(summary))
    _section(lines, "Retraction check", _retraction_check(summary))
    _section(
        lines,
        "Needs review",
        [
            f"- {task.kind}"
            + (f", claim {_code(task.claim_id)}" if task.claim_id else "")
            + f", {_paper(task.paper)}: {_code(task.detail)}"
            for task in summary.tasks
        ],
    )
    followed = {key for note in summary.followups for key in note.candidates}
    _section(
        lines,
        "Papers filed",
        [
            f"- {_paper(note.paper)}: {note.status}"
            + (f", {_code(note.reason)}" if note.reason else "")
            + (f", screening: {_code(note.screen_reason)}" if note.screen_reason else "")
            + (", found by a follow-up search" if note.candidate in followed else "")
            + "".join(
                f"; {_code(claim)} {outcome}" for claim, outcome in note.outcomes.items()
            )
            for note in summary.papers
        ],
    )
    _section(
        lines,
        "Full text",
        [
            f"- {_paper(note.paper)}"
            + (f", retry {note.retry} of {MAX_RETRIES}" if note.retry else "")
            + f": {note.found} new result(s). Tried: "
            + ", ".join(_code(step) for step in note.tried)
            for note in summary.investigations
        ],
    )
    _section(
        lines,
        "Values rejected by verification",
        [_rejection(r) for r in summary.rejections],
    )
    _section(lines, "Failed", [_candidate(n) for n in summary.failed])
    _section(lines, "Abandoned after three attempts", [_candidate(n) for n in summary.abandoned])
    _section(lines, "Still queued", [_candidate(n) for n in summary.still_queued])

    searches = [_search(s) for s in summary.searches]
    searches += [
        f"- {_code(system)}: not searched; the run ended before it."
        for system in summary.not_searched
    ]
    _section(lines, "Searches", searches or ["PubMed was not searched in this run."])

    not_read = [_source(n) for n in summary.not_read]
    not_read += [
        f"- Search for {_code(system)} was not run before the run ended."
        for system in summary.not_searched
    ]
    for search in summary.searches:
        span = _span(search)
        if search.truncated:
            not_read.append(
                f"- Search for {_code(search.system)}, {span}, was truncated at "
                f"{search.found} results; its watermark did not move."
            )
        if search.error:
            not_read.append(
                f"- Search for {_code(search.system)}, {span}, failed: "
                f"{_code(search.error)}"
            )
        elif not search.completed:
            not_read.append(
                f"- Search for {_code(search.system)}, {span}, did not complete "
                "before the run ended; its watermark did not move."
            )
    if summary.drop_folder_error:
        not_read.append(f"- The drop folder was not read: {_code(summary.drop_folder_error)}")
    if summary.drop_not_read:
        not_read.append("- The drop folder was not read before the run ended.")
    not_read += [
        f"- Drop-folder file {_code(path)} was read, but the run ended before it "
        "could be queued."
        for path in summary.not_queued
    ]
    _section(lines, "Not read", not_read)
    _section(lines, "Unreadable drop-folder files", [_source(n) for n in summary.unreadable])

    unresolved = [
        f"- Claim {_code(claim_id)} is {status}."
        for claim_id, status in summary.unresolved_claims.items()
    ]
    unresolved += [_unresolved(note) for note in summary.unresolved_investigations]
    unresolved.append(f"- Open review tasks in total: {summary.open_tasks}")
    _section(lines, "Unresolved", unresolved)
    return "\n".join(lines) + "\n"


def _partial(path: Path) -> Path:
    return path.with_name(path.name + PARTIAL_SUFFIX)


def _write_whole(path: Path, write: Callable[[TextIO], None]) -> Path:
    """Write a file whole or not at all: to a temporary file, then renamed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = _partial(path)
    try:
        with partial.open("w", encoding="utf-8", newline="\n") as file:
            write(file)
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(OSError):
            partial.unlink()
        raise
    return path


def write_brief(summary: RunSummary, path: str | Path) -> Path:
    """Write the reading brief as Markdown, whole or not at all."""
    text = render_brief(summary)
    return _write_whole(Path(path), lambda file: file.write(text))


def not_final_path(path: str | Path) -> Path:
    """Where a brief goes once it is known not to describe how its run ended."""
    path = Path(path)
    return path.with_name(f"{path.stem}{NOT_FINAL_SUFFIX}{path.suffix}")


def retract_brief(path: str | Path, state: str) -> Path | None:
    """Relabel a brief written before its run ended in another state.

    The brief is moved to `<name>-not-final.md` under a NOT FINAL banner and its
    run state line is corrected, so no file named as the run's brief claims an
    ending the run did not have. A leftover temporary file is removed. Returns
    the new path, or None if there was no brief.
    """
    path = Path(path)
    with contextlib.suppress(OSError):
        _partial(path).unlink()
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    banner = (
        f"**NOT FINAL.** This brief was written before the run ended, and the run "
        f"then ended {state}. The ledger and the trace say what happened; papers "
        "filed before the end stay filed.\n\n"
    )
    text = re.sub(r"(?m)^- Run state: .*$", f"- Run state: {state}", text, count=1)
    target = _write_whole(not_final_path(path), lambda file: file.write(banner + text))
    path.unlink()
    return target


def export_trace(
    run_id: int,
    path: str | Path,
    store: Store,
    summary: RunSummary | None = None,
    labels: dict | None = None,
) -> Path:
    """Write the run's audit events as JSON Lines, after one header line.

    The header says the mode, the model and whether the data is synthetic and
    the trace partial, when a summary is given. Without one, `labels` (such as
    mode, model and synthetic) are added to the header as given.
    """
    header: dict = {
        "record": "run",
        "run_id": run_id,
        "exported": datetime.now(timezone.utc).isoformat(),
    }
    if summary is not None:
        header |= {
            "mode": summary.mode,
            "model": summary.model,
            "state": str(summary.state),
            "partial": summary.partial,
            "end_reason": summary.end_reason,
            "synthetic": summary.synthetic,
            "papers": [
                {
                    "paper_id": n.paper.paper_id,
                    "source": n.paper.source,
                    "status": n.status,
                    "verified": n.paper.verified,
                    "synthetic": n.paper.synthetic,
                }
                for n in summary.papers
            ],
        }
    else:
        header |= dict(labels or {})
        header["state"] = str(store.run_state(run_id))
    events = store.events(run_id)

    def write(file: TextIO) -> None:
        file.write(json.dumps(header) + "\n")
        for event in events:
            file.write(json.dumps({"record": "event", **event.model_dump(mode="json")}) + "\n")

    return _write_whole(Path(path), write)
