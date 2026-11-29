"""Make live model calls by hand and keep their trace.

Put ANTHROPIC_API_KEY in .env at the project root, then run from there:

    .venv\\Scripts\\python.exe scripts\\live_model_check.py
    .venv\\Scripts\\python.exe scripts\\live_model_check.py --investigate

The first makes one extraction request, with no retry, about the synthetic
abstract below. The second runs the investigator on a synthetic paper: one
extraction from its abstract, the model-chosen reads of its synthetic full text
and one extraction from what was read, under a small budget (a step or the last
extraction that fails is tried once more). The responses and a trace are saved in
a new folder under traces/. The key is never printed or saved.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from evidencepulse.domain import (  # noqa: E402
    BudgetExceeded,
    Budgets,
    Claim,
    ModelError,
    Paper,
    RunState,
)
from evidencepulse.fulltext import Section  # noqa: E402
from evidencepulse.gateway import Gateway  # noqa: E402
from evidencepulse.intake import content_hash  # noqa: E402
from evidencepulse.investigate import (  # noqa: E402
    investigate,
    merge_results,
    missing_fields,
    verify_results,
)
from evidencepulse.model import HaikuModel  # noqa: E402
from evidencepulse.rules import paper_outcome  # noqa: E402
from evidencepulse.runner import read_api_key  # noqa: E402
from evidencepulse.store import Store  # noqa: E402
from evidencepulse.verify import verify_result  # noqa: E402

KEY_NAME = "ANTHROPIC_API_KEY"

# Invented system, invented figures.
ABSTRACT = (
    "SYNTHETIC ABSTRACT, written to test software. It describes no real study. "
    "RetinaDemo was evaluated for referable diabetic retinopathy in a primary care "
    "clinic. The manufacturer's default threshold was used. Analysis was per patient. "
    "A total of 640 patients were enrolled. "
    "Sensitivity was 91.0% (95% CI 86.0-94.5; 182/200). "
    "Specificity was 88.0% (95% CI 84.0-91.0)."
)
CLAIM = Claim(
    id="synthetic-claim",
    wording="Synthetic claim about an invented system.",
    system="RetinaDemo",
    condition="referable_dr",
    setting="primary_care",
    threshold="manufacturer_default",
    unit="patient",
    min_sensitivity=0.85,
)


# A synthetic paper whose abstract leaves out the threshold and the unit, which
# only its synthetic full text states.
LOOP_ABSTRACT = (
    "SYNTHETIC ABSTRACT, written to test software. It describes no real study. "
    "RetinaDemo was evaluated for referable diabetic retinopathy in a primary care "
    "clinic. Sensitivity was 91.0% (95% CI 86.0-94.5; 182/200). "
    "Specificity was 88.0% (95% CI 84.0-91.0)."
)
SECTIONS = [
    Section(
        "s1",
        "Introduction",
        "SYNTHETIC TEXT. Screening for retinopathy is the invented subject here.",
    ),
    Section(
        "s2",
        "Methods",
        "SYNTHETIC TEXT. The manufacturer's default threshold was used. "
        "All analyses were performed per patient.",
    ),
    Section(
        "s3",
        "Results",
        "SYNTHETIC TEXT. In all, 640 invented patients were enrolled.",
    ),
    Section("s4", "Funding", "SYNTHETIC TEXT. Nobody funded this invented study."),
]
LOOP_BUDGETS = Budgets(max_model_calls=14, max_seconds=180, max_cost_usd=0.05)


class _SyntheticFullText:
    synthetic = True

    def sections(self, paper: Paper) -> list[Section]:
        return list(SECTIONS)


def read_key(path: Path) -> str | None:
    """The key set in an env file, or None."""
    try:
        lines = path.read_text("utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    key = None
    for line in lines:
        name, found, value = line.strip().removeprefix("export ").partition("=")
        if found and name.strip() == KEY_NAME:
            key = value.strip().strip("\"'") or None
    return key


def main(env: Path = ROOT / ".env", traces: Path = ROOT / "traces", client=None) -> int:
    """0 if the call succeeded, 1 if it failed, 2 if there is no key.

    `client` replaces the SDK client, for tests.
    """
    key = read_key(env)
    if key is None:
        print(f"No {KEY_NAME} in {env}. Nothing was sent.")
        return 2
    started = datetime.now(timezone.utc)
    folder = traces / f"live-model-{started:%Y%m%dT%H%M%S%fZ}"
    folder.mkdir(parents=True)
    model = HaikuModel(key, folder / "recordings", client=client)
    digest = content_hash(ABSTRACT)
    summary = {
        "type": "summary",
        "synthetic": True,
        "model": model.label,
        "task": "extract",
        "content_hash": digest,
        "document": ABSTRACT,
    }
    store = Store(folder / "run.db")  # the .gitignore leaves databases out
    run_id = store.start_run()
    gateway = Gateway(store, run_id, actor="live_model_check")
    try:
        results, usage = gateway.call(
            "model_extract",
            {"content_hash": digest, "claim_ids": [CLAIM.id]},
            lambda: model.extract(ABSTRACT, [CLAIM]),
        )
    except ModelError as error:
        usage = error.usage
        summary |= {"outcome": "failed", "error": str(error)}
        store.finish_run(run_id, RunState.FAILED)
    else:
        checked = [verify_result(result, ABSTRACT) for result in results]
        summary |= {
            "outcome": "completed",
            "results": [r.model_dump(mode="json") for r in results],
            "verified": [r.model_dump(mode="json") for r, _ in checked],
            "rejections": [
                item.model_dump(mode="json")
                for _, rejected in checked
                for item in rejected
            ],
        }
        store.finish_run(run_id, RunState.COMPLETED)
    if usage is not None:
        summary |= usage.model_dump()
    _write_trace(folder, store, run_id, summary, key)
    print(f"Outcome: {summary['outcome']}")
    if summary["outcome"] == "failed":
        print(f"Reason: {summary['error']}")
    else:
        print(f"Results: {len(summary['results'])}")
        print(f"Values rejected by verification: {len(summary['rejections'])}")
    if usage is not None:
        print(f"Tokens: {usage.input_tokens} in, {usage.output_tokens} out")
        print(f"Cost: US${usage.cost_usd:.6f}")
    print(f"Saved to {folder}")
    return 0 if summary["outcome"] == "completed" else 1


def _write_trace(
    folder: Path, store: Store, run_id: int, summary: dict, key: str
) -> None:
    events = [
        {"type": "event", **event.model_dump(mode="json")}
        for event in store.events(run_id)
    ]
    lines = "".join(json.dumps(line) + "\n" for line in [*events, summary])
    trace = folder / "trace.jsonl"
    trace.write_text(lines.replace(key, "[redacted]"), "utf-8")


def loop(env: Path = ROOT / ".env", traces: Path = ROOT / "traces", client=None) -> int:
    """Run the investigator once on the synthetic paper. Returns as `main` does.

    The abstract is extracted first, as in a run, so that the model is told what is
    really still missing. `client` replaces the SDK client, for tests.
    """
    key = read_api_key(env)
    if key is None:
        print(f"No {KEY_NAME} in {env} or the environment. Nothing was sent.")
        return 2
    started = datetime.now(timezone.utc)
    folder = traces / f"live-investigator-{started:%Y%m%dT%H%M%S%fZ}"
    folder.mkdir(parents=True)
    model = HaikuModel(key, folder / "recordings", client=client)
    paper = Paper(
        content_hash=content_hash(LOOP_ABSTRACT),
        title="SYNTHETIC PAPER, written to test software",
        text=LOOP_ABSTRACT,
        source="synthetic",
        verified=False,
        synthetic=True,
    )
    summary = {
        "type": "summary",
        "synthetic": True,
        "model": model.label,
        "task": "investigate",
        "content_hash": paper.content_hash,
        "document": LOOP_ABSTRACT,
        "sections": [
            {"id": s.id, "title": s.title, "text": s.text} for s in SECTIONS
        ],
    }
    store = Store(folder / "run.db")  # the .gitignore leaves databases out
    run_id = store.start_run()
    gateway = Gateway(store, run_id, LOOP_BUDGETS, actor="live_model_check")
    args = {"content_hash": paper.content_hash, "claim_ids": [CLAIM.id]}
    try:
        first, _ = gateway.call(
            "model_extract", args, lambda: model.extract(paper.text, [CLAIM])
        )
        first, rejected = verify_results(first, [CLAIM], paper.text)
        summary["abstract_results"] = [r.model_dump(mode="json") for r in first]
        summary["abstract_rejections"] = [r.model_dump(mode="json") for r in rejected]
        summary["still_missing"] = missing_fields([CLAIM], first)
        found = investigate(
            paper, [CLAIM], _SyntheticFullText(), gateway, model, first
        )
    except (ModelError, BudgetExceeded) as error:
        summary |= {"outcome": "failed", "error": str(error)}
        store.finish_run(run_id, RunState.FAILED)
    else:
        merged, added = merge_results([CLAIM], first, found.results)
        # The loop worked only if the model's own steps led to an extraction.
        by_title = any("chosen by title" in step for step in found.tried)
        extracted = any(step.startswith("extracted") for step in found.tried)
        worked = extracted and not by_title
        summary |= {
            "outcome": "completed" if worked else "failed",
            "tried": found.tried,
            "results": [r.model_dump(mode="json") for r in found.results],
            "rejections": [r.model_dump(mode="json") for r in found.rejections],
            "merged": [r.model_dump(mode="json") for r in merged],
            "new_results": added,
            "comparison": paper_outcome(CLAIM, merged).outcome if merged else None,
        }
        if not worked:
            summary["error"] = "; ".join(found.tried)
        store.finish_run(run_id, RunState.COMPLETED if worked else RunState.FAILED)
    # What the saved responses say was used; a failed request reports nothing.
    saved = [
        json.loads(path.read_text("utf-8"))["response"]["usage"]
        for path in sorted((folder / "recordings").glob("*.json"))
    ]
    summary |= {
        "model_calls": LOOP_BUDGETS.max_model_calls - gateway.model_calls_left,
        "input_tokens": sum(u["input_tokens"] for u in saved),
        "output_tokens": sum(u["output_tokens"] for u in saved),
        "cost_usd": gateway.cost_usd,
    }
    _write_trace(folder, store, run_id, summary, key)
    print(f"Outcome: {summary['outcome']}")
    if summary["outcome"] == "failed":
        print(f"Reason: {summary['error']}")
    for step in summary.get("tried", []):
        print(f"  {step}")
    if "comparison" in summary:
        print(f"Comparison with the synthetic claim: {summary['comparison']}")
    print(f"Model calls: {summary['model_calls']}")
    print(f"Tokens: {summary['input_tokens']} in, {summary['output_tokens']} out")
    print(f"Cost: US${summary['cost_usd']:.6f}")
    print(f"Saved to {folder}")
    return 0 if summary["outcome"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(loop() if sys.argv[1:] == ["--investigate"] else main())
