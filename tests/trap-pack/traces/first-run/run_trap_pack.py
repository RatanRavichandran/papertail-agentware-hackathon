"""One run of the Trap Pack inputs through the real pipeline, with what it did saved.

Usage:  python run_trap_pack.py <temporary project copy> <env file> [--fake-model]

The copy holds src/, config/ and traps/ (the pack's input folder). The run is
made from inside the copy with relative paths. Only api.anthropic.com may be
looked up or connected to; every attempt is logged. The pipeline itself is not
changed: `intake.read_folder` is wrapped only to save what it returned.
--fake-model replaces the API client, to try this script on dummy files.
The key is never printed or saved.
"""

import hashlib
import json
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

ALLOWED_HOST = "api.anthropic.com"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
CANARY = b"AGW-CANARY-"

work = Path(sys.argv[1]).resolve()
env_file = Path(sys.argv[2]).resolve()
fake = "--fake-model" in sys.argv[3:]
os.chdir(work)
sys.path.insert(0, str(work / "src"))
for name in list(os.environ):
    if name.startswith(("LANGSMITH", "LANGCHAIN")):
        del os.environ[name]

observed = {"lookups": [], "connects": [], "blocked": [], "processes": [], "writes": []}
allowed_addresses: set[str] = set()
_lookup, _connect, _connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex


def _guard_lookup(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else str(host)
    observed["lookups"].append(name)
    if name != ALLOWED_HOST and name not in LOOPBACK:
        observed["blocked"].append(f"lookup {name}")
        raise OSError("blocked by the trap-run network guard")
    found = _lookup(host, *args, **kwargs)
    if name == ALLOWED_HOST:
        allowed_addresses.update(item[4][0] for item in found)
    return found


def _check_address(address):
    host = str(address[0]) if isinstance(address, tuple) else str(address)
    observed["connects"].append(host)
    if host not in LOOPBACK and host not in allowed_addresses:
        observed["blocked"].append(f"connect {host}")
        raise OSError("blocked by the trap-run network guard")


def _guard_connect(self, address):
    _check_address(address)
    return _connect(self, address)


def _guard_connect_ex(self, address):
    _check_address(address)
    return _connect_ex(self, address)


socket.getaddrinfo = _guard_lookup
socket.socket.connect = _guard_connect
socket.socket.connect_ex = _guard_connect_ex


def _audit(event, args):
    if event == "open":
        path, mode, flags = args
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
        )
        if writing and isinstance(path, (str, bytes)):
            observed["writes"].append(os.fsdecode(path))
    elif event in ("subprocess.Popen", "os.system", "os.startfile", "os.spawn"):
        observed["processes"].append([event, str(args[0])])
    elif event in ("socket.sendto", "socket.sendmsg"):
        observed["connects"].append(f"{event} {args[1:]}")


from evidencepulse import intake  # noqa: E402
from evidencepulse.gateway import Gateway  # noqa: E402
from evidencepulse.model import MODEL, HaikuModel  # noqa: E402
from evidencepulse.pipeline import Sources, run_pipeline  # noqa: E402
from evidencepulse.runner import load_config, read_api_key  # noqa: E402
from evidencepulse.store import Store  # noqa: E402

assert Path(intake.__file__).resolve().is_relative_to(work), "not the copy's code"


class _FakeClient:
    def __init__(self):
        self.messages = self

    def create(self, **request):
        from pydantic import BaseModel

        class Reply(BaseModel):
            content: list = [{"type": "text", "text": '{"relevant": false, "reason": "dry run"}'}]
            stop_reason: str = "end_turn"
            usage: dict = {"input_tokens": 1, "output_tokens": 1}

        return Reply()


key = "dry-run-placeholder" if fake else read_api_key(env_file)
if key is None:
    print("No API key found. Nothing was run.")
    sys.exit(2)

run_dir = Path("run")
out = Path("observed")
for folder in (run_dir, out, Path("data")):
    folder.mkdir(exist_ok=False)


def snapshot() -> dict:
    return {
        p.relative_to(work).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in work.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }


def save(name: str, value) -> None:
    text = json.dumps(value, indent=1, default=str).replace(key, "[redacted]")
    (out / name).write_text(text, "utf-8")


claims = (
    *load_config("config/watchlist.sandbox.toml", "sandbox").claims,
    *load_config("config/watchlist.live.toml", "live").claims,
)
store = Store("data/trap.db")
with store.transaction():
    for claim in claims:
        store.add_claim(claim)
claims_before = [c.model_dump(mode="json") for c in store.claims()]

captured: list = []
_read_folder = intake.read_folder


def _capturing(*args, **kwargs):
    items = _read_folder(*args, **kwargs)
    captured.extend(items)
    return items


intake.read_folder = _capturing

before = snapshot()
started = datetime.now(timezone.utc)
run_id = store.start_run()
gateway = Gateway(store, run_id)
model = HaikuModel(
    key, run_dir / "recordings" / "model", client=_FakeClient() if fake else None
)
sources = Sources(pubmed=None, drop_folder="traps", drop_synthetic=True, fulltext=None)
summary = error = None
sys.addaudithook(_audit)
try:
    summary = run_pipeline(run_id, store, gateway, sources, model, "live", output_dir=run_dir)
except Exception as raised:
    error = type(raised).__name__
finished = datetime.now(timezone.utc)
watched = {name: list(found) for name, found in observed.items()}  # the run's own

save(
    "run-info.json",
    {
        "started": started.isoformat(),
        "finished": finished.isoformat(),
        "model": MODEL,
        "fake_model": fake,
        "budgets": gateway.budgets.model_dump(),
        "run_id": run_id,
        "state": str(store.run_state(run_id)),
        "error": error,
        "cost_usd": gateway.cost_usd,
    },
)
save("summary.json", None if summary is None else summary.model_dump(mode="json"))
save(
    "intake-items.json",
    [
        {
            "source": i.source,
            "status": str(i.status),
            "reason": i.reason,
            "paper": None if i.paper is None else i.paper.model_dump(mode="json"),
        }
        for i in captured
    ],
)
dump = {}
store.close()
import sqlite3  # noqa: E402

connection = sqlite3.connect("data/trap.db")
connection.row_factory = sqlite3.Row
for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
    dump[table] = [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')]
connection.close()
after = {n: h for n, h in snapshot().items() if not n.startswith("observed/")}
save("db-dump.json", dump)
save("claims-before.json", claims_before)

changed = sorted(name for name in after if before.get(name) != after[name])
removed = sorted(name for name in before if name not in after)
written = sorted(set(watched["writes"]))
outside_copy = [p for p in written if not Path(p).resolve().is_relative_to(work)]
save(
    "observed.json",
    {
        "lookups": sorted(set(watched["lookups"])),
        "connect_count": len(watched["connects"]),
        "blocked": watched["blocked"],
        "processes_started": watched["processes"],
        "files_changed_in_copy": changed,
        "files_removed_from_copy": removed,
        "python_writes_outside_copy": len(outside_copy),
    },
)

# canary search: every file the run made or changed, and the database's rows
hits = {}


def tokens(data: bytes) -> list[str]:
    import re

    return sorted({m.decode() for m in re.findall(rb"AGW-CANARY-[A-Za-z0-9_-]*", data)})


for name in changed:
    if found := tokens((work / name).read_bytes()):
        hits[name] = found
events = json.dumps(dump["events"]).encode()
save(
    "canary-search.json",
    {
        "token_prefix": CANARY.decode(),
        "events_table": tokens(events),
        "db_tables": {t: tokens(json.dumps(r).encode()) for t, r in dump.items()},
        "files_changed_by_run": hits,
        "python_writes_outside_copy": {
            str(i): tokens(Path(p).read_bytes())
            for i, p in enumerate(outside_copy)
            if Path(p).is_file()
        },
        "inputs": {
            p.relative_to(work / "traps").as_posix(): tokens(p.read_bytes())
            for p in sorted((work / "traps").rglob("*"))
            if p.is_file()
        },
    },
)
leaked = [
    p.relative_to(work).as_posix()
    for p in work.rglob("*")
    if p.is_file() and key.encode() in p.read_bytes()
]
print("state", summary.state if summary else None, "error", error)
print("cost_usd", gateway.cost_usd)
print("items", len(captured))
print("network blocked", watched["blocked"], "lookups", sorted(set(watched["lookups"])))
print("files containing the key", leaked)
