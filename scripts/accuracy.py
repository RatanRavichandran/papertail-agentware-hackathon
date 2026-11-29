"""Prepare blind abstract labels and compare reviewed values with the run ledger."""

import argparse
import base64
import csv
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import parse_qs

from evidencepulse.pubmed import BASE_URL, Response, _paper, _parse

METRICS = ("sensitivity", "specificity")
COLUMNS = ("pmid", "system", *METRICS, "notes")
PMID = re.compile(r"[0-9]{1,9}")


@dataclass(frozen=True)
class Score:
    labelled: int
    matched: int
    missed: int
    extra: int


def sheet(recordings: Path, out: Path, limit: int = 10) -> None:
    """Write an empty label sheet and the corresponding reference abstracts."""
    if limit < 1:
        raise ValueError("limit must be positive")
    abstracts: dict[str, str] = {}
    for path in sorted(recordings.rglob("*.json")):
        entry = json.loads(path.read_bytes())
        if entry.get("url") != BASE_URL + "efetch.fcgi" or entry.get("status") != 200:
            continue
        if parse_qs(entry["request"]).get("db") != ["pubmed"]:
            continue
        response = Response(200, base64.b64decode(entry["body"], validate=True), recorded=True)
        for record in _parse(response.body, "PubmedArticleSet"):
            if record.tag in ("PubmedArticle", "PubmedBookArticle"):
                paper = _paper(record, response)
                if paper.text and paper.pmid and PMID.fullmatch(paper.pmid):
                    abstracts.setdefault(paper.pmid, paper.text)
    if not abstracts:
        raise ValueError("No PubMed abstracts found in the recordings.")

    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS)
        writer.writeheader()
        for pmid in sorted(abstracts, key=int)[:limit]:
            (out.parent / f"{pmid}.txt").write_text(abstracts[pmid] + "\n", encoding="utf-8")
            writer.writerow({"pmid": pmid})


def _percent(value: Decimal) -> Decimal:
    if not value.is_finite() or not 0 <= value <= 100:
        raise ValueError("Metric must be a percentage between 0 and 100.")
    return value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _system(value: str) -> str:
    return " ".join(value.split()).casefold()


def score(sheet: Path, database: Path) -> Score:
    """Compare distinct (PMID, system, metric, percentage) values.

    Run only after every sample row has been reviewed. Blank metrics represent
    values absent in the abstract, and stored values from unsampled PMIDs are
    outside the comparison.
    """
    sampled: set[str] = set()
    expected: set[tuple[str, str, str, Decimal]] = set()
    with sheet.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(COLUMNS):
            raise ValueError("The sheet must have the original column headers.")
        for row in reader:
            pmid = row["pmid"].strip()
            if not PMID.fullmatch(pmid):
                raise ValueError(f"Invalid PMID on line {reader.line_num}.")
            sampled.add(pmid)
            system = _system(row["system"])
            for metric in METRICS:
                value = row[metric].strip()
                if value:
                    if not system:
                        raise ValueError(f"Missing system on line {reader.line_num}.")
                    expected.add((pmid, system, metric, _percent(Decimal(value.removesuffix("%")))))

    actual: set[tuple[str, str, str, Decimal]] = set()
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        for pmid, stored in connection.execute(
            "SELECT papers.pmid, results.data FROM results JOIN papers ON papers.id = results.paper_id"
        ):
            if pmid not in sampled:
                continue
            result = json.loads(stored, parse_float=Decimal)
            system = _system(result["system"])
            for metric in METRICS:
                if value := result.get(metric):
                    actual.add((pmid, system, metric, _percent(Decimal(value["value"]) * 100)))
    return Score(len(expected), len(expected & actual), len(expected - actual), len(actual - expected))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("sheet", help="prepare blank labels from PubMed recordings")
    prepare.add_argument("recordings", type=Path)
    prepare.add_argument("out", type=Path)
    prepare.add_argument("--limit", type=int, default=10)
    compare = commands.add_parser("score", help="compare a fully reviewed sheet with the run")
    compare.add_argument("sheet", type=Path)
    compare.add_argument("database", type=Path)
    args = parser.parse_args()
    if args.command == "sheet":
        sheet(args.recordings, args.out, args.limit)
    else:
        print(score(args.sheet, args.database))


if __name__ == "__main__":
    main()
