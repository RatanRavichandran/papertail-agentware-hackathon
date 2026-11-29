"""Write the sandbox's recorded MOCK model responses.

The answers are hand-written for the synthetic files in sandbox/drop and the
synthetic papers in sandbox/followup. No model was called. Each recording is keyed by the content hash of the text the model is
shown: a file's text as the drop-folder reader sees it (for screening, the first
extraction and each step of the investigator) or, for the second extraction, that
text with the sections the recorded steps read from sandbox/fulltext. So run this
again after changing a fixture (a full-text file is named by the content hash of
its drop file's text). The choice of follow-up searches is keyed by the hash of
the searches the model is offered, so also run it again after changing a claim of
the sandbox watchlist:

    .venv\\Scripts\\python.exe scripts\\make_sandbox_recordings.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from evidencepulse.domain import IntakeStatus, Paper  # noqa: E402
from evidencepulse.followup import LocalSearch, build_queries  # noqa: E402
from evidencepulse.fulltext import LocalFullText  # noqa: E402
from evidencepulse.intake import content_hash, read_folder  # noqa: E402
from evidencepulse.investigate import evidence_text, section_text  # noqa: E402
from evidencepulse.model import query_document  # noqa: E402
from evidencepulse.runner import load_config  # noqa: E402

DROP = ROOT / "sandbox" / "drop"
FULLTEXT = ROOT / "sandbox" / "fulltext"
RECORDINGS = ROOT / "sandbox" / "recordings"
FOLLOWUP = ROOT / "sandbox" / "followup"
WATCHLIST = ROOT / "config" / "watchlist.sandbox.toml"
LABEL = "MOCK recorded response, hand-written for a synthetic sandbox file; no model was called"


def _metric(value, low, high, quote):
    return {"value": value, "ci_low": low, "ci_high": high, "quote": quote}


def _result(system, condition, condition_words, sens, spec):
    return {
        "system": system,
        "condition": condition,
        "setting": "primary_care",
        "threshold": "manufacturer_default",
        "unit": "patient",
        "category_quotes": {
            "condition": f"{condition_words} diabetic retinopathy",
            "setting": "primary care",
            "threshold": "at the manufacturer's default operating point",
            "unit": "per-patient sensitivity",
        },
        "sensitivity": sens,
        "specificity": spec,
        "details": [],
    }


def _with_unit(result: dict, quote: str) -> dict:
    quotes = {**result["category_quotes"], "unit": quote}
    return {**result, "unit": "patient", "category_quotes": quotes}


def _without_unit(result: dict) -> dict:
    quotes = {**result["category_quotes"], "unit": ""}
    return {**result, "unit": "not_stated", "category_quotes": quotes}


# What a faithful model would extract from each synthetic file.
ANSWERS = {
    "alpha_supporting.txt": _result(
        "Synthetica-Alpha", "referable_dr", "referable",
        _metric(0.92, 0.88, 0.95, "sensitivity was 92.0% (95% CI, 88.0%-95.0%)"),
        _metric(0.91, 0.89, 0.93, "specificity was 91.0% (95% CI, 89.0-93.0)"),
    ),
    "beta_contesting.txt": _result(
        "Synthetica-Beta", "referable_dr", "referable",
        _metric(0.70, 0.65, 0.75, "sensitivity was 70.0% (95% CI, 65.0%-75.0%)"),
        _metric(0.90, 0.88, 0.92, "specificity was 90.0% (95% CI, 88.0-92.0)"),
    ),
    "alpha_not_comparable.txt": _result(
        "Synthetica-Alpha", "any_dr", "any",
        _metric(0.92, 0.88, 0.95, "sensitivity was 92.0% (95% CI, 88.0%-95.0%)"),
        _metric(0.91, 0.89, 0.93, "specificity was 91.0% (95% CI, 89.0-93.0)"),
    ),
    # The abstract does not state the unit of analysis.
    "alpha_unit_in_full_text.txt": _without_unit(
        _result(
            "Synthetica-Alpha", "referable_dr", "referable",
            _metric(0.93, 0.90, 0.96, "sensitivity was 93.0% (95% CI, 90.0%-96.0%)"),
            _metric(0.89, 0.87, 0.91, "specificity was 89.0% (95% CI, 87.0-91.0)"),
        )
    ),
}

# What a faithful model would extract once it has the full-text sections too: the
# same figures, now with the unit and the sentence that states it.
UNIT_SENTENCE = "All analyses were performed per patient."
FULL_TEXT_ANSWERS = {
    name: _with_unit(ANSWERS[name], UNIT_SENTENCE)
    for name in ("alpha_unit_in_full_text.txt",)
}

# The claim whose challenge starts the sandbox's follow-up, the searches the
# mock model picks for it, and what it extracts from each paper they find.
FOLLOWUP_CLAIM = "SANDBOX-BETA-1"
CHOICE = ["all", "validation"]


def _eye_clinic(result: dict) -> dict:
    quotes = {**result["category_quotes"], "setting": "in an eye clinic"}
    return {**result, "setting": "eye_clinic", "category_quotes": quotes}


FOLLOWUP_ANSWERS = {
    "999000001": _result(
        "Synthetica-Beta", "referable_dr", "referable",
        _metric(0.91, 0.88, 0.94, "sensitivity was 91.0% (95% CI, 88.0%-94.0%)"),
        _metric(0.88, 0.86, 0.90, "specificity was 88.0% (95% CI, 86.0-90.0)"),
    ),
    "999000002": _eye_clinic(
        _result(
            "Synthetica-Beta", "referable_dr", "referable",
            _metric(0.94, 0.91, 0.97, "sensitivity was 94.0% (95% CI, 91.0%-97.0%)"),
            _metric(0.86, 0.83, 0.89, "specificity was 86.0% (95% CI, 83.0-89.0)"),
        )
    ),
}

# The investigator's steps for each file that has full text: it lists the
# sections, reads Methods and Results, and stops.
STEPS = {
    "alpha_unit_in_full_text.txt": [
        {"tool": "list_sections", "section_id": "", "query": ""},
        {"tool": "read_section", "section_id": "s2", "query": ""},
        {"tool": "read_section", "section_id": "s3", "query": ""},
        {"tool": "finish", "section_id": "", "query": ""},
    ],
}


def _response(answer: dict) -> dict:
    return {
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": json.dumps(answer)}],
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _write(task: str, digest: str, answer: dict, number: int = 1) -> Path:
    path = RECORDINGS / f"{task}-{digest}-{number:03}.json"
    entry = {"label": LABEL, "task": task, "content_hash": digest, "response": _response(answer)}
    path.write_text(json.dumps(entry, indent=1) + "\n", encoding="utf-8", newline="\n")
    return path


def _full_text_digest(paper: Paper, steps: list[dict]) -> str:
    """The key of the second extraction: the hash of the text it is given."""
    read = {s["section_id"] for s in steps if s["tool"] == "read_section"}
    sections = LocalFullText(FULLTEXT).sections(paper)
    chosen = [s for s in sections if s.id in read]
    if len(chosen) != len(read):
        raise SystemExit(f"no usable full-text file {paper.content_hash}.xml")
    return content_hash(evidence_text(paper.text, [section_text(s) for s in chosen]))


def main() -> int:
    RECORDINGS.mkdir(parents=True, exist_ok=True)
    for old in RECORDINGS.glob("*.json"):
        old.unlink()
    for item in read_folder(DROP, synthetic=True):
        if item.status != IntakeStatus.OK:
            print(f"{item.source}: {item.status} ({item.reason}), no recording")
            continue
        digest = item.paper.content_hash
        reason = "MOCK: a synthetic accuracy evaluation of a watched system"
        _write("screen", digest, {"relevant": True, "reason": reason})
        _write("extract", digest, {"results": [ANSWERS[item.source]]})
        print(f"{item.source}: screen and extract recorded")
        if item.source in FULL_TEXT_ANSWERS:
            steps = STEPS[item.source]
            for number, step in enumerate(steps, 1):
                _write("investigate", content_hash(item.paper.text), step, number)
            digest = _full_text_digest(item.paper, steps)
            _write("extract", digest, {"results": [FULL_TEXT_ANSWERS[item.source]]})
            print(f"{item.source}: {len(steps)} steps and full-text extract recorded")
    _follow_up()
    return 0


def _follow_up() -> None:
    claims = load_config(WATCHLIST, "sandbox").claims
    claim = next(c for c in claims if c.id == FOLLOWUP_CLAIM)
    document = query_document(claim, build_queries(claim))
    _write("choose", content_hash(document), {"query_ids": CHOICE})
    print(f"{FOLLOWUP_CLAIM}: choice of follow-up searches recorded")
    for paper in LocalSearch(FOLLOWUP).fetch(list(FOLLOWUP_ANSWERS)):
        reason = "MOCK: a synthetic accuracy evaluation of a watched system"
        screened = {"relevant": True, "reason": reason}
        _write("screen", paper.content_hash, screened)
        answer = {"results": [FOLLOWUP_ANSWERS[paper.pmid]]}
        _write("extract", paper.content_hash, answer)
        print(f"{paper.source}: screen and extract recorded")


if __name__ == "__main__":
    sys.exit(main())
