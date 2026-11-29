"""Release checks against local Git objects and synthetic recordings."""

import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.release_check import Finding, scan


def git(repo, *command):
    subprocess.run(
        ["git", "-c", "core.longpaths=true", "-C", str(repo), *command],
        check=True, capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Release check")
    git(tmp_path, "config", "user.email", "release@example.com")
    return tmp_path


def commit(repo):
    git(repo, "add", "--all")
    git(repo, "commit", "-qm", "fixture")


def recording(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "url": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
        "request": "db=pmc&id=123",
        "status": 200,
        "body": base64.b64encode(body).decode("ascii"),
    }), encoding="utf-8")


def test_release_rejects_secret_without_printing_it(repo):
    key = "sk-ant-" + ("x" * 40)
    (repo / "config.txt").write_text(key)
    commit(repo)
    assert scan(repo) == [Finding("config.txt", "secret")]
    script = Path(__file__).resolve().parents[1] / "scripts" / "release_check.py"
    result = subprocess.run(
        [sys.executable, str(script), str(repo)], capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "secret: config.txt" in result.stdout
    assert key not in result.stdout + result.stderr


def test_release_checks_deleted_key_only_when_scanning_history(repo):
    path = repo / "old.txt"
    path.write_text("sk-ant-" + ("x" * 40))
    commit(repo)
    path.unlink()
    commit(repo)
    assert scan(repo, history=False) == []
    assert scan(repo) == [Finding("old.txt", "secret")]


def test_release_finds_address_in_recording_body(repo):
    path = repo / "traces/run-1/recordings/pubmed/response.json"
    recording(path, b"Corresponding author: name@" + b"institution.edu")
    commit(repo)
    assert scan(repo) == [Finding(path.relative_to(repo).as_posix(), "email")]


def test_release_accepts_reserved_example_addresses(repo):
    (repo / "examples.txt").write_text(
        "a@one.invalid a@two.example a@three.test a@example.org a@example.net a@example.com"
    )
    commit(repo)
    assert scan(repo) == []


def test_release_only_exempts_userinfo_at_an_allowlisted_url_host(repo):
    host = "api.crossref.org"
    (repo / "userinfo.txt").write_text("https://person@" + host + "/works")
    (repo / "parameter.txt").write_text("https://" + host + "/?to=person@" + host)
    commit(repo)
    assert scan(repo) == [Finding("parameter.txt", "email")]


def test_release_finds_pubmed_central_full_text(repo):
    path = repo / "recordings/pubmed/response.json"
    recording(path, b"<pmc-articleset><article><body>Text</body></article></pmc-articleset>")
    commit(repo)
    assert scan(repo) == [Finding(path.relative_to(repo).as_posix(), "full_text")]


def test_release_checks_path_even_if_blob_is_reused(repo):
    (repo / ".env.example").write_text("EXAMPLE=")
    commit(repo)
    (repo / ".env").write_text("EXAMPLE=")
    commit(repo)
    (repo / ".env").unlink()
    commit(repo)
    assert scan(repo, history=False) == []
    assert scan(repo) == [Finding(".env", "env_file")]


def test_release_checks_newly_staged_content(repo):
    (repo / "clean.txt").write_text("Clean")
    commit(repo)
    (repo / "staged.txt").write_text("sk-ant-" + ("x" * 40))
    git(repo, "add", "staged.txt")
    assert scan(repo) == [Finding("staged.txt", "secret")]


def test_release_allows_only_the_exact_published_synthetic_pmc_fixture(repo):
    project = Path(__file__).resolve().parents[1]
    fixture = next((project / "sandbox" / "fulltext").glob("62e4*.xml"))
    relative = fixture.relative_to(project)
    same_path = repo / relative
    same_path.parent.mkdir(parents=True)
    same_path.write_bytes(fixture.read_bytes())
    (repo / "unapproved.xml").write_bytes(fixture.read_bytes())
    commit(repo)
    assert scan(repo) == [Finding("unapproved.xml", "full_text")]
    same_path.write_bytes(fixture.read_bytes() + b"\n")
    git(repo, "add", same_path)
    assert Finding(relative.as_posix(), "full_text") in scan(repo)


def test_scrub_deletes_full_text_and_redacts_emails_once(tmp_path):
    from scripts.scrub_recordings import scrub

    traces = tmp_path / "traces"
    folder = traces / "live-final"
    recordings = folder / "run-1" / "recordings" / "pubmed"
    article = recordings / "article.json"
    abstract = recordings / "abstract.json"
    untouched = recordings / "untouched.json"
    article_body = b"<pmc-articleset><article><body>Text</body></article></pmc-articleset>"
    abstract_body = b"Correspondence: name@" + b"institution.edu"
    recording(article, article_body)
    recording(abstract, abstract_body)
    recording(untouched, b"no addresses here")
    original = untouched.read_bytes()
    removal_log = traces / "REMOVED.md"
    removal_log.write_text("# Content removed\n", encoding="utf-8")

    result = scrub(folder)
    assert (result.deleted, result.redacted) == (1, 1)
    assert not article.exists()
    assert untouched.read_bytes() == original
    updated = json.loads(abstract.read_text(encoding="utf-8"))
    assert updated["redacted"]
    assert base64.b64decode(updated["body"]) == b"Correspondence: [email removed]"
    report = removal_log.read_text(encoding="utf-8")
    for path, body in ((article, article_body), (abstract, abstract_body)):
        assert path.relative_to(tmp_path).as_posix() in report
        assert "`db=pmc&id=123` | 200 | " + str(len(body)) in report
        assert hashlib.sha256(body).hexdigest() in report
    result = scrub(folder)
    assert (result.deleted, result.redacted) == (0, 0)
    assert removal_log.read_text(encoding="utf-8") == report
