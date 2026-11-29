import base64
import csv
import json
import sqlite3

from scripts.accuracy import Score, score, sheet


FIELDS = ("pmid", "system", "sensitivity", "specificity", "notes")


def record(folder, filename, records, *, database="pubmed"):
    articles = "".join(
        f"<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>"
        f'<Abstract><AbstractText Label="RESULTS">{text}</AbstractText>'
        "</Abstract></Article></MedlineCitation></PubmedArticle>"
        for pmid, text in records
    )
    body = f"<PubmedArticleSet>{articles}</PubmedArticleSet>".encode()
    (folder / filename).write_text(json.dumps({
        "url": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
        "request": f"db={database}&retmode=xml",
        "status": 200,
        "body": base64.b64encode(body).decode(),
    }), encoding="utf-8")


def test_sheet_uses_only_pubmed_abstracts_in_numeric_order(tmp_path):
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    record(recordings, "01.json", [("100", "Third"), ("20", "Second"), ("7", "First")])
    record(recordings, "02.json", [("20", "Second")])
    record(recordings, "03.json", [("1", "PMC data")], database="pmc")
    (recordings / "model.json").write_text('{"output": "model canary"}', encoding="utf-8")

    out = tmp_path / "labels" / "labels.csv"
    sheet(recordings, out, limit=2)

    with out.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        assert tuple(reader.fieldnames) == FIELDS
        assert list(reader) == [
            dict.fromkeys(FIELDS, "") | {"pmid": "7"},
            dict.fromkeys(FIELDS, "") | {"pmid": "20"},
        ]
    assert (out.parent / "7.txt").read_text(encoding="utf-8") == "RESULTS: First\n"
    assert (out.parent / "20.txt").read_text(encoding="utf-8") == "RESULTS: Second\n"
    assert not (out.parent / "100.txt").exists()


def test_score_counts_each_metric_and_only_sampled_pmids(tmp_path):
    labelled = tmp_path / "labels.csv"
    labelled.write_text(
        "pmid,system,sensitivity,specificity,notes\n"
        "7,Synthetica-DR,91.24%,89.0,\n"
        "20,,,,No result in the abstract\n",
        encoding="utf-8",
    )
    database = tmp_path / "run.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            "CREATE TABLE papers (id INTEGER, pmid TEXT);"
            "CREATE TABLE results (paper_id INTEGER, data TEXT);"
            "INSERT INTO papers VALUES (1, '7'), (2, '20'), (3, '100');"
        )
        for paper_id, system, sensitivity in [
            (1, "synthetica-dr", 0.9121),
            (1, "Another synthetic system", 0.89),
            (2, "Synthetica-DR", 0.75),
            (3, "Synthetica-DR", 0.81),
        ]:
            connection.execute(
                "INSERT INTO results VALUES (?, ?)",
                (paper_id, json.dumps({"system": system, "sensitivity": {"value": sensitivity}})),
            )

    assert score(labelled, database) == Score(labelled=2, matched=1, missed=1, extra=2)
