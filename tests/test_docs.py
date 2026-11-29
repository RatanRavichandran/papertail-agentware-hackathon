import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "AGENT.md", "SAFETY.md", "traces/README.md")
PATH_PREFIXES = ("src/", "tests/", "traces/", "docs/", "config/", "sandbox/", "scripts/", "web/")


@pytest.mark.parametrize("name", DOCS)
def test_document_references_exist(name):
    path = ROOT / name
    content = path.read_text(encoding="utf-8")
    for reference in re.findall(r"!?\[[^\]\n]*\]\(([^)\s]+)\)", content):
        target = reference.split("#", 1)[0]
        if target and "://" not in target and not target.startswith("mailto:"):
            assert (path.parent / target).exists(), reference
    names = {
        node.name
        for file in (ROOT / "tests").rglob("test_*.py")
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8-sig")))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for literal in re.findall(r"`([^`\n]+)`", content):
        if literal.startswith(PATH_PREFIXES) and not any(x in literal for x in ("<", "*", "-N")):
            assert (ROOT / literal).exists(), literal
        if re.fullmatch(r"test_\w+", literal):
            assert literal in names, literal


def test_submission_metadata():
    with (ROOT / ".agentware.toml").open("rb") as stream:
        assert tomllib.load(stream) == {
            "track": "Research & Study",
            "pitch": (
                "An unattended agent that watches PubMed, checks reported sensitivity and "
                "specificity against claims about a named diabetic retinopathy AI system, "
                "and opens review tasks with the quoted evidence."
            ),
        }


def test_readme_quickstart():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert not re.search(r"^#+ Not built yet", readme, re.M)
    for snippet in (
        "git clone -c core.longpaths=true",
        "docker compose up --build",
        "docker compose down -v",
        "ANTHROPIC_API_KEY",
    ):
        assert snippet in readme
    assert "git config core.longpaths true" not in readme
