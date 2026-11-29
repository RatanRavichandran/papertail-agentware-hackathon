"""Check what a push would publish: secrets, addresses, article text, .env files.

    python scripts/release_check.py [REPOSITORY] [--no-history]

Looks at the Git index, HEAD and every commit reachable from local branches and
tags (with --no-history, the index and HEAD only). Recorded response bodies
are decoded first. Prints the path and kind of each finding, never the value.
Exits 0 with no finding, 1 otherwise. It finds known shapes only: it is a net,
not a proof that nothing private is left.
"""

import base64
import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

SECRETS = re.compile(
    rb"sk-ant-[A-Za-z0-9_-]{40,}"
    rb"|\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{40,}"
    rb"|\bgh[pousr]_[A-Za-z0-9]{36,}"
    rb"|\bgithub_pat_[A-Za-z0-9_]{50,}"
    rb"|\bAKIA[0-9A-Z]{16}\b"
    rb"|-----BEGIN [A-Z ]*PRIVATE KEY-----\s+[A-Za-z0-9+/=]{40,}"
)
EMAIL = re.compile(
    rb"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@"
    rb"([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
)
# Domains reserved for examples and tests, so no real person is behind them.
SYNTHETIC = re.compile(
    r"(?:^|\.)(?:invalid|example|test|localhost)$|(?:^|\.)example\.(?:org|net|com)$"
)
# user@host inside a URL, as tests of the network allowlist write it.
URL_HOSTS = frozenset({"api.crossref.org", "eutils.ncbi.nlm.nih.gov"})
URL_USERINFO = re.compile(rb"https?://(?:[A-Za-z0-9._%+-]+:)?$")
PMC_ARTICLESET = re.compile(rb"<pmc-articleset(?=[\s>])", re.I)
ARTICLE_BODY = re.compile(rb"<body(?=[\s>])", re.I)
SYNTHETIC_PMC = {
    "sandbox/fulltext/62e4c64a236d3cfc8474312e249721367db72ae8ff76d9ec946366c5404e426d.xml":
        "a9490a26e3e297b4ece4be6efa1bb9223b0540f7c0dab07b654e5d2f5dcc0996",
}


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    kind: str  # secret, email, full_text or env_file


def _git(repo: Path, *arguments: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments], capture_output=True, check=True
    ).stdout


def _texts(raw: bytes) -> list[bytes]:
    """The file itself and, for a recording, the response body inside it."""
    if b'"body"' not in raw:
        return [raw]
    try:
        entry = json.loads(raw)
        return [raw, base64.b64decode(entry["body"], validate=True)]
    except (ValueError, TypeError, KeyError, RecursionError):
        return [raw]


def is_full_text(raw: bytes) -> bool:
    return PMC_ARTICLESET.search(raw) is not None and ARTICLE_BODY.search(raw) is not None


def _is_env_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return name == ".env" or (name.startswith(".env.") and name != ".env.example")


def check(path: str, raw: bytes) -> set[Finding]:
    """What is wrong with one file's bytes."""
    kinds = set()
    if _is_env_file(path):
        kinds.add("env_file")
    for text in _texts(raw):
        if SECRETS.search(text):
            kinds.add("secret")
        for found in EMAIL.finditer(text):
            domain = found[1].decode().lower()
            before = text[max(0, found.start() - 80) : found.start()]
            in_url = domain in URL_HOSTS and URL_USERINFO.search(before)
            if not (SYNTHETIC.search(domain) or in_url):
                kinds.add("email")
        if is_full_text(text) and (
            text is not raw or "/recordings/" in f"/{path}"
            or path.lower().endswith(".xml")
        ):
            allowed = SYNTHETIC_PMC.get(path)
            if allowed is None or hashlib.sha256(text).hexdigest() != allowed:
                kinds.add("full_text")
    return {Finding(path, kind) for kind in kinds}


def scan(repo: Path, history: bool = True) -> list[Finding]:
    """Findings in staged content and the selected Git history."""
    paths_by_blob: dict[bytes, set[str]] = defaultdict(set)
    index = _git(repo, "ls-files", "--stage", "-z")
    for entry in index.split(b"\0")[:-1]:
        header, name = entry.split(b"\t", 1)
        mode, sha, _ = header.split()
        if mode != b"160000":  # a submodule points to a commit, not a blob
            paths_by_blob[sha].add(name.decode("utf-8", "replace"))

    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True,
    )
    refs = ["HEAD"] if head.returncode == 0 else []
    if history:
        refs.extend(("--branches", "--tags"))
        # Enumerate changes against every parent, including the initial tree.
        # A repeated blob at a new path must be checked under both names.
        listing = _git(
            repo, "log", "--format=", "--raw", "-m", "--root", "--no-abbrev",
            "--no-renames", "--no-show-signature", "--no-color", "-z", *refs, "--",
        )
        entries = iter(listing.split(b"\0")[:-1])
        for header, name in zip(entries, entries, strict=True):
            _, mode, _, sha, _ = header.split()
            if mode not in (b"000000", b"160000"):
                paths_by_blob[sha].add(name.decode("utf-8", "replace"))
    elif refs:
        listing = _git(repo, "ls-tree", "-r", "-z", "HEAD")
        for entry in listing.split(b"\0")[:-1]:
            header, name = entry.split(b"\t", 1)
            _, kind, sha = header.split()
            if kind == b"blob":
                paths_by_blob[sha].add(name.decode("utf-8", "replace"))

    findings: set[Finding] = set()
    batch = ["git", "-C", str(repo), "cat-file", "--batch"]
    with subprocess.Popen(batch, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git:
        for sha, paths in paths_by_blob.items():
            for path in paths:
                if _is_env_file(path):
                    findings.add(Finding(path, "env_file"))
            readable_paths = [path for path in paths if not _is_env_file(path)]
            if not readable_paths:
                continue
            git.stdin.write(sha + b"\n")
            git.stdin.flush()
            _, kind, size = git.stdout.readline().split()
            if kind != b"blob":
                raise ValueError("Expected a Git blob.")
            raw = git.stdout.read(int(size))
            if git.stdout.read(1) != b"\n":
                raise ValueError("Incomplete Git blob.")
            for path in readable_paths:
                findings.update(check(path, raw))
        git.stdin.close()
        if git.wait() != 0:
            raise ValueError("Could not read Git blobs.")
    return sorted(findings)


def main(argv: list[str]) -> int:
    paths = [a for a in argv if a != "--no-history"]
    repo = Path(paths[0]) if paths else Path(__file__).resolve().parent.parent
    findings = scan(repo, history="--no-history" not in argv)
    for finding in findings:
        path = finding.path.encode("utf-8")
        path = EMAIL.sub(b"[email removed]", SECRETS.sub(b"[secret removed]", path))
        display_path = repr(path.decode("utf-8"))[1:-1]
        print(f"{finding.kind}: {display_path}")
    print(f"{len(findings)} finding(s).")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
