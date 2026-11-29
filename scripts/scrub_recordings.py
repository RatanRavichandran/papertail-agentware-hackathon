"""Remove full-text responses and redact addresses from a live trace folder."""

import argparse
import base64
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .release_check import EMAIL, SECRETS, is_full_text
else:
    from release_check import EMAIL, SECRETS, is_full_text

EMAIL_REMOVED = b"[email removed]"
TABLE_HEADER = (
    "\n## Live run recording scrubs\n\n"
    "| File | Action | Request | Status | Original bytes | Original SHA-256 |\n"
    "|---|---|---|---|---|---|\n"
)


@dataclass(frozen=True)
class Removed:
    deleted: int = 0
    redacted: int = 0


def _replace(path: Path, data: bytes) -> None:
    partial = path.with_suffix(path.suffix + ".scrub-partial")
    partial.write_bytes(data)
    os.replace(partial, path)


def _safe_cell(value: str) -> str:
    raw = value.encode("utf-8")
    clean = EMAIL.sub(EMAIL_REMOVED, SECRETS.sub(b"[secret removed]", raw))
    return clean.decode("utf-8").replace("|", "&#124;").replace("`", "&#96;").replace(
        "\r", " "
    ).replace("\n", " ")


def scrub(folder: Path) -> Removed:
    """Scrub recordings under folder and log the original body digests."""
    folder = folder.resolve(strict=True)
    trace_root = next(
        (path for path in (folder, *folder.parents) if path.name == "traces"),
        folder.parent,
    )
    removal_log = trace_root / "REMOVED.md"
    edits: dict[Path, bytes | None] = {}
    rows: list[str] = []
    for path in sorted(folder.rglob("*.json")):
        if "recordings" not in path.relative_to(trace_root).parts[:-1]:
            continue
        entry = json.loads(path.read_bytes())
        if "body" in entry:
            body = base64.b64decode(entry["body"], validate=True)
        elif "response" in entry:
            body = json.dumps(entry["response"], ensure_ascii=True).encode("ascii")
        else:
            continue
        if is_full_text(body):
            edits[path] = None
            action = "Removed full text"
        else:
            sanitized, count = EMAIL.subn(EMAIL_REMOVED, body)
            if not count:
                continue
            if "body" in entry:
                entry["body"] = base64.b64encode(sanitized).decode("ascii")
            else:
                entry["response"] = json.loads(sanitized)
            entry["redacted"] = "email addresses removed"
            edits[path] = (json.dumps(entry, indent=1) + "\n").encode("utf-8")
            action = f"Redacted {count} address(es)"

        file = _safe_cell(path.relative_to(trace_root.parent).as_posix())
        request = _safe_cell(entry.get("request") or entry.get("url") or entry.get("task", ""))
        status = _safe_cell(str(entry.get("status", "—")))
        digest = hashlib.sha256(body).hexdigest()
        rows.append(f"| `{file}` | {action} | `{request}` | {status} | {len(body)} | `{digest}` |")

    if not edits:
        return Removed()

    # Record provenance first. If applying an edit fails, running again writes
    # only any missing rows and retries the remaining files.
    existing = removal_log.read_bytes() if removal_log.exists() else b"# Content removed\n"
    previous = existing.decode("utf-8").splitlines()
    new_rows = [row for row in rows if row not in previous]
    if new_rows:
        report = existing.rstrip(b"\r\n") + b"\n"
        if "## Live run recording scrubs" not in previous:
            report += TABLE_HEADER.encode("utf-8")
        report += ("\n".join(new_rows) + "\n").encode("utf-8")
        _replace(removal_log, report)

    deleted = 0
    for path, data in edits.items():
        if data is None:
            path.unlink()
            deleted += 1
        else:
            _replace(path, data)
    return Removed(deleted, len(edits) - deleted)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    removed = scrub(args.folder)
    print(f"Removed {removed.deleted} full-text recording(s). Redacted {removed.redacted} recording(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
