"""Worker process, kill switch, recovery and scheduler.

Each run executes in its own worker process, started with the spawn method.
The process that starts a run (the owner: `run-now`, `schedule`) supervises it:

    trigger -> recover orphans -> start_run -> spawn worker -> wait
    wait: worker ends          -> run final (failed if the worker left it running)
          run stopped elsewhere -> end the worker
          worker outlives its time budget plus a grace period -> end it, failed

Kill switch, `stop()`: halt (the run is marked stopped and new runs are blocked,
in one transaction), then the worker is ended, then every call it started but
never finished gets an `outcome_unknown` event (ruling R8). A run owned by
another live process gets those from its owner; if that owner dies first, from
the next `recover()`. The halt waits only
`halt_wait_seconds` for the write lock; if a stuck worker holds it, the worker
is ended first and the halt tried again. Nothing the worker does after the halt
can commit: every gateway write re-reads the run state in its transaction.

On Windows the worker is put in a job object that ends every process in it,
the PDF reader included, when the job is ended or when the owner's handle to
it closes, so a killed owner leaves no orphans. Elsewhere the worker leads its
own process group.

Liveness is told by lock files next to the database, held by the owner and by
the worker for as long as each lives. The operating system lets go of them when
a process dies, however it dies. `recover()` interrupts an active run only if
neither lock is held, so it never takes a live run of another process for an
orphan. It also removes the files that dead processes left in the lock folder.

Use a Runner from one thread. Each process and thread needs its own Store.
"""

import contextlib
import importlib
import json
import math
import multiprocessing
import os
import re
import signal
import socket
import sqlite3
import sys
import threading
import time
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from evidencepulse.domain import Budgets, Claim, Decision, Refused, RunState
from evidencepulse.store import Store

KEY_NAME = "ANTHROPIC_API_KEY"
# The key each model provider of live mode needs.
PROVIDER_KEYS = {"anthropic": KEY_NAME, "openai": "OPENAI_API_KEY"}
MODES = ("sandbox", "live")
DEFAULT_INTERVAL_SECONDS = 3600.0
_POLL_SECONDS = 0.05
_READY_SECONDS = 30.0  # a worker that is not released by then gives up
_FINAL_EXIT_SECONDS = 5.0  # for a worker whose run has ended to exit by itself
_ENDED_STATES = (RunState.COMPLETED, RunState.BUDGET_EXHAUSTED)
# A file in the lock folder, and the token of the run owner it belongs to.
_RUN_FILE = re.compile(
    r"(?:owner|worker)-([0-9a-f]{32})\.lock|stop-([0-9a-f]{32})\.request"
)
# A file of no ended run is removed only at this age: a newer one may be a lock
# that a starting process has made and not yet taken.
_STALE_SECONDS = 3600.0
# Actions that read only this computer, in every mode.
_LOCAL_ACTIONS = frozenset({"read_drop_folder", "read_tool"})


class ConfigError(Exception):
    """The configuration cannot be used. The message says why, for a person."""


@dataclass(frozen=True)
class RunnerConfig:
    """Everything a run needs. It is sent to the worker, so it must pickle.

    mode: "sandbox" (recorded mock model, synthetic drop files, no network) or
        "live" (PubMed and Claude Haiku; needs ANTHROPIC_API_KEY).
    provider, model_name: live mode only. "anthropic" (the default) or "openai"
        (needs OPENAI_API_KEY instead), and a model of that provider whose price
        is known; None is the provider's usual one.
    database, output: separate for each mode. Each run writes its brief, trace
        and (live) recordings in `output/run-<id>/`.
    recordings: the recorded model responses of sandbox mode.
    fulltext: synthetic full-text files of sandbox mode, or None. Live mode reads
        full text from PubMed Central instead.
    notices: the synthetic retraction notices of sandbox mode, or None for no
        check. Live mode asks PubMed and Crossref instead.
    halt_wait_seconds: how long a stop waits for the write lock before it ends
        the worker. stop_wait_seconds: how long it waits for the worker to go.
    grace_seconds: how long a worker may outlive its run's time budget. The
        default covers the gateway's reserve for the last retraction check.
    followup: synthetic search files for the sandbox's follow-up round, or None
        for no follow-up. Live mode searches PubMed.
    mock_delay_seconds: sandbox mode only. The recorded mock model waits this
        long before each answer, so that a run can be watched and stopped. The
        run's events, and so its trace, record it.
    model_factory, model_options: for tests only, "module:function" called
        with this config in the worker to make the model.
    """

    mode: str
    database: Path
    output: Path
    drop_folder: Path | None = None
    recordings: Path | None = None
    fulltext: Path | None = None
    notices: Path | None = None
    followup: Path | None = None
    claims: tuple[Claim, ...] = ()
    budgets: Budgets = field(default_factory=Budgets)
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS
    env_file: Path | None = None
    halt_wait_seconds: float = 0.5
    stop_wait_seconds: float = 1.0
    grace_seconds: float = 60.0
    model_factory: str | None = None
    model_options: dict[str, Any] = field(default_factory=dict)
    mock_delay_seconds: float = 0
    provider: str = "anthropic"
    model_name: str | None = None


def _live_model(provider: str, name: str | None) -> str:
    """The name of the model live mode asks. Only one with a known price.

    ConfigError otherwise: the cost budget could not be kept.
    """
    if provider == "anthropic":
        from evidencepulse.model import MODEL

        usual, priced = MODEL, (MODEL,)
    elif provider == "openai":
        from evidencepulse.openai_model import OPENAI_MODEL, OPENAI_PRICES

        usual, priced = OPENAI_MODEL, tuple(OPENAI_PRICES)
    else:
        raise ConfigError(
            f"The model provider must be one of {', '.join(PROVIDER_KEYS)}."
        )
    if name is None:
        return usual
    if name not in priced:
        raise ConfigError(
            f"No price is known for that {provider} model. "
            f"Use one of: {', '.join(priced)}."
        )
    return name


def load_config(path: str | Path, mode: str, **changes: Any) -> RunnerConfig:
    """Read a watchlist file. Relative paths are from the folder above its folder.

    `changes` replace fields after reading, for example the database in a test.
    ConfigError if the file is missing, malformed or for the other mode.
    """
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text("utf-8"))
    except OSError as error:
        raise ConfigError(f"Cannot read {path}: {error.strerror or type(error).__name__}.") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path} is not valid TOML: {error}") from None
    found = data.get("mode")
    if found != mode:
        raise ConfigError(f"{path} is a {found!r} configuration, not {mode!r}.")
    root = path.resolve().parent.parent
    paths = data.get("paths", {})

    def place(name: str, required: bool = True) -> Path | None:
        value = paths.get(name)
        if value is None:
            if required:
                raise ConfigError(f"{path} needs paths.{name}.")
            return None
        given = Path(value)
        return given if given.is_absolute() else root / given

    try:
        claims = tuple(Claim(**item) for item in data.get("claims", []))
        budgets = Budgets(**data.get("budgets", {}))
    except (ValidationError, TypeError) as error:
        raise ConfigError(f"{path} has an invalid claim or budget: {error}") from None
    if not claims:
        raise ConfigError(f"{path} lists no claims.")
    if len({c.id for c in claims}) != len(claims):
        raise ConfigError(f"{path} uses a claim ID twice.")
    if mode == "sandbox":
        claims = tuple(c.model_copy(update={"synthetic": True}) for c in claims)
    if mode == "live" and "recordings" in paths:
        raise ConfigError(f"{path}: live mode records into each run's own folder.")
    if mode == "live" and "fulltext" in paths:
        raise ConfigError(f"{path}: live mode reads full text from PubMed Central only.")
    if mode == "live" and "notices" in paths:
        raise ConfigError(f"{path}: live mode asks PubMed and Crossref for notices only.")
    if mode == "live" and "followup" in paths:
        raise ConfigError(f"{path}: live mode follows up with PubMed only.")
    model = data.get("model", {})
    if "model" in data:
        if mode == "sandbox":
            raise ConfigError(f"{path}: sandbox mode uses the mock model; remove [model].")
        if not (
            isinstance(model, dict)
            and "provider" in model
            and set(model) <= {"provider", "name"}
            and all(isinstance(value, str) for value in model.values())
        ):
            raise ConfigError(
                f"{path}: [model] takes provider and, if wanted, name, both as text."
            )
        try:
            _live_model(model["provider"], model.get("name"))
        except ConfigError as error:
            raise ConfigError(f"{path} [model]: {error}") from None
    config = RunnerConfig(
        mode=mode,
        provider=model.get("provider", "anthropic"),
        model_name=model.get("name"),
        database=place("database"),
        output=place("output"),
        drop_folder=place("drop_folder", required=False),
        recordings=place("recordings", required=mode == "sandbox"),
        fulltext=place("fulltext", required=False),
        notices=place("notices", required=False),
        followup=place("followup", required=False),
        claims=claims,
        budgets=budgets,
        interval_seconds=float(data.get("schedule", {}).get("interval_seconds", DEFAULT_INTERVAL_SECONDS)),
        env_file=root / ".env",
    )
    return replace(config, **changes)


def _key_in_file(path: Path, wanted: str) -> str | None:
    try:
        lines = path.read_text("utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    key = None
    for line in lines:
        name, found, value = line.strip().removeprefix("export ").partition("=")
        if found and name.strip() == wanted:
            key = value.strip().strip("\"'") or None
    return key


def read_api_key(env_file: Path | None, name: str = KEY_NAME) -> str | None:
    """The key `name` from the env file, else from the environment, or None.

    The value is never printed or logged.
    """
    if env_file is not None:
        key = _key_in_file(Path(env_file), name)
        if key:
            return key
    return os.environ.get(name, "").strip() or None


def run_folder(config: RunnerConfig, run_id: int) -> Path:
    """Where a run's brief, trace and recordings go."""
    return config.output / f"run-{run_id}"


def _model_label(config: RunnerConfig) -> str:
    if config.mode == "sandbox" or config.model_factory:
        return "mock"
    return _live_model(config.provider, config.model_name)


# --- processes: liveness, lock files, job objects ---

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
    )
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in ("read_ops", "write_ops", "other_ops", "read", "written", "other")
        ]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _SYNCHRONIZE = 0x00100000
    _QUERY_LIMITED = 0x1000
    _SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001
    _WAIT_TIMEOUT = 0x102
    _ACCESS_DENIED = 5
    _EXTENDED_LIMIT_INFORMATION = 9
    _KILL_ON_JOB_CLOSE = 0x2000

    def process_alive(pid: int) -> bool:
        """Whether a process with this ID is running."""
        handle = _kernel32.OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ACCESS_DENIED
        try:
            return _kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
        finally:
            _kernel32.CloseHandle(handle)

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    class _Job:
        """A job object: the worker and every process it starts end together."""

        def __init__(self):
            self._handle = _kernel32.CreateJobObjectW(None, None)
            if not self._handle:
                return
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
            if not _kernel32.SetInformationJobObject(
                self._handle,
                _EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                self.close()

        def add(self, pid: int) -> bool:
            """Put a process in the job. False if that was not possible."""
            if not self._handle:
                return False
            process = _kernel32.OpenProcess(_SET_QUOTA_AND_TERMINATE, False, pid)
            if not process:
                return False
            try:
                return bool(_kernel32.AssignProcessToJobObject(self._handle, process))
            finally:
                _kernel32.CloseHandle(process)

        def terminate(self, pid: int) -> None:
            if self._handle:
                _kernel32.TerminateJobObject(self._handle, 1)

        def close(self) -> None:
            """Closing the last handle ends whatever is still in the job."""
            if self._handle:
                _kernel32.CloseHandle(self._handle)
                self._handle = None

else:
    import fcntl

    def process_alive(pid: int) -> bool:
        """Whether a process with this ID can still run."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        if sys.platform == "linux":
            try:
                stat = Path(f"/proc/{pid}/stat").read_bytes()
            except OSError:
                return True  # the process may be alive even if procfs is unavailable
            # The command name can contain spaces and parentheses.
            state = stat.rpartition(b")")[2].split()[:1]
            return state not in ([b"Z"], [b"X"])
        return True

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

    class _Job:
        """The worker leads its own process group; ending it ends the group."""

        def add(self, pid: int) -> bool:
            return True

        def terminate(self, pid: int) -> None:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)

        def close(self) -> None:
            pass


def _lock_path(database: Path, role: str, token: str) -> Path:
    return Path(f"{database}.locks") / f"{role}-{token}.lock"


class _FileLock:
    """An exclusive lock on a file, let go by the system when the holder dies."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        if _try_lock(fd):
            self._fd = fd
            return True
        os.close(fd)
        return False

    def release(self) -> None:
        if self._fd is None:
            return
        with contextlib.suppress(OSError):
            _unlock(self._fd)
        os.close(self._fd)
        self._fd = None
        with contextlib.suppress(OSError):
            self.path.unlink()


# A look takes the lock for an instant. One thread of a process looks at a time,
# so that none takes another's look for a live process. Held for the look only.
_LOOKING = threading.Lock()


def _held(path: Path) -> bool:
    """Whether some live process holds this lock file."""
    with _LOOKING:
        return _look(path)


def _look(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # cannot tell: never take a live run for an orphan
    try:
        if _try_lock(fd):
            _unlock(fd)
            return False
        return True
    finally:
        os.close(fd)


def _kill_pid(pid: int) -> None:
    if os.name != "nt":
        # The worker starts a separate session before doing work. End its
        # children too, even when Stop was requested by another process.
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            pass  # the worker may still be starting, before setsid()
        except OSError:
            return
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows


# --- the worker ---


def _watch_parent() -> None:
    """End this process as soon as the process that started it is gone."""
    parent = multiprocessing.parent_process()
    if parent is None:
        return

    def watch():
        parent.join()
        if os.name != "nt":
            # On Windows the owner's Job Object already ends the process tree.
            # On POSIX the worker must end its own group when its owner dies.
            _kill_pid(os.getpid())
        os._exit(70)

    threading.Thread(target=watch, daemon=True).start()


def _no_network() -> None:
    """Sandbox mode: refuse every network connection in this process."""

    def refuse(*args, **kwargs):
        raise OSError("sandbox mode makes no network requests")

    socket.socket.connect = refuse
    socket.socket.connect_ex = refuse
    socket.create_connection = refuse
    socket.getaddrinfo = refuse


def _build_model(config: RunnerConfig, folder: Path):
    if config.model_factory:
        module, _, name = config.model_factory.partition(":")
        return getattr(importlib.import_module(module), name)(config)
    if config.mode == "sandbox":
        from evidencepulse.model import RecordedModel

        return RecordedModel(config.recordings, delay_seconds=config.mock_delay_seconds)
    name = _live_model(config.provider, config.model_name)
    wanted = PROVIDER_KEYS[config.provider]
    key = read_api_key(config.env_file, wanted)
    if key is None:
        raise ConfigError(f"no {wanted}")
    recordings = folder / "recordings" / "model"
    if config.provider == "openai":
        from evidencepulse.openai_model import OPENAI_PRICES, OpenAIModel

        return OpenAIModel(
            key, recordings=recordings, model=name, prices=OPENAI_PRICES[name]
        )
    from evidencepulse.model import HaikuModel

    return HaikuModel(key, recordings=recordings)


def _work(config: RunnerConfig, run_id: int) -> None:
    from evidencepulse.followup import LocalSearch
    from evidencepulse.fulltext import LocalFullText, PmcFullText
    from evidencepulse.gateway import Gateway
    from evidencepulse.notices import LiveNotices, LocalNotices
    from evidencepulse.pipeline import Sources, run_pipeline

    store = Store(config.database)
    gateway = Gateway(store, run_id, config.budgets)
    folder = run_folder(config, run_id)
    model = _build_model(config, folder)
    if config.mock_delay_seconds:
        with store.transaction():
            if store.run_state(run_id) == RunState.RUNNING:  # nothing after a stop
                store.add_event(
                    run_id, actor="runner", action="mock_delay",
                    arguments={"seconds": config.mock_delay_seconds},
                    decision=Decision.COMPLETED,
                    result="the mock model waits this long before each answer",
                )
    pubmed = fulltext = notices = followup = None
    if config.mode == "sandbox" and config.followup is not None:
        followup = LocalSearch(config.followup)
    if config.mode == "sandbox" and config.fulltext is not None:
        fulltext = LocalFullText(config.fulltext)
    if config.mode == "sandbox" and config.notices is not None:
        notices = LocalNotices(config.notices)
    if config.mode == "live":
        from evidencepulse.crossref import Crossref, CrossrefTransport
        from evidencepulse.pubmed import HttpxTransport, PubMed

        pubmed = PubMed(HttpxTransport(), recordings=folder / "recordings" / "pubmed")
        fulltext = PmcFullText(pubmed)
        crossref = Crossref(
            CrossrefTransport(), recordings=folder / "recordings" / "crossref"
        )
        notices = LiveNotices(pubmed, crossref)
        followup = pubmed
    sources = Sources(
        pubmed=pubmed,
        drop_folder=config.drop_folder,
        drop_synthetic=config.mode == "sandbox",
        fulltext=fulltext,
        notices=notices,
        followup=followup,
        watched=frozenset(c.id for c in config.claims),
    )
    run_pipeline(run_id, store, gateway, sources, model, config.mode, output_dir=folder)


def _worker_main(config: RunnerConfig, run_id: int, token: str, ready) -> None:
    """The worker process. Its owner releases it once it is contained."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C is the owner's to handle
    if hasattr(os, "setsid"):
        os.setsid()
    _watch_parent()
    lock = _FileLock(_lock_path(config.database, "worker", token))
    if not lock.acquire() or not ready.wait(_READY_SECONDS):
        os._exit(4)
    if config.mode == "sandbox":
        _no_network()
    try:
        _work(config, run_id)
    except BaseException as error:
        # Only the type: messages and tracebacks can quote document text.
        sys.stderr.write(f"evidencepulse: worker for run {run_id} failed: {type(error).__name__}\n")
        sys.stderr.flush()
        os._exit(1)


# --- the owner ---


def _mark_unfinished(store: Store, run_id: int, mode: str) -> int:
    """Log outcome_unknown for every call that started and never reported back.

    Call inside store.transaction(), once the worker is gone. Returns how many.
    """
    waiting: dict[str, list] = {}
    for event in store.events(run_id):
        key = json.dumps([event.action, event.arguments], sort_keys=True)
        if event.decision == Decision.STARTED:
            waiting.setdefault(key, []).append(event)
        elif event.decision in (
            Decision.COMPLETED, Decision.FAILED, Decision.OUTCOME_UNKNOWN
        ) and waiting.get(key):
            waiting[key].pop(0)
    marked = 0
    for events in waiting.values():
        for event in events:
            # Sandbox mode refuses every network connection (see _no_network).
            if mode == "sandbox" or event.action in _LOCAL_ACTIONS:
                unknown = "its outcome is unknown; the call makes no network request"
            else:
                unknown = "a remote request may or may not have been made"
            store.add_event(
                run_id,
                actor="runner",
                action=event.action,
                arguments=event.arguments,
                decision=Decision.OUTCOME_UNKNOWN,
                result=(
                    f"the call started at event {event.seq} never reported back; its "
                    f"worker was ended, so {unknown}"
                ),
            )
            marked += 1
    return marked


def _stop_request_path(database: Path, token: str) -> Path:
    return Path(f"{database}.locks") / f"stop-{token}.request"


def _read_stop_request(path: Path) -> str | None:
    """The actor who asked to stop a run by ending its worker, or None."""
    try:
        actor = path.read_text("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return actor[:100] or "human"


def _remove_worker_lock(database: Path, token: str) -> None:
    """Delete a dead worker's lock file. The lock itself died with the worker."""
    path = _lock_path(database, "worker", token)
    if not _held(path):
        with contextlib.suppress(OSError):
            path.unlink()


@dataclass
class _Worker:
    run_id: int
    token: str
    process: Any  # multiprocessing.Process
    job: Any  # _Job
    lock: _FileLock  # the owner's lock
    started: float  # monotonic
    ready: Any  # keep the spawn Event alive until the child can open its semaphore


class Runner:
    """Starts, supervises, stops and recovers runs for one database."""

    def __init__(self, store: Store, config: RunnerConfig):
        if config.mode not in MODES:
            raise ConfigError(f"mode must be one of {MODES}")
        self._store = store
        self._config = config
        self._worker: _Worker | None = None
        self._confirmed_ended: bool | None = None

    @property
    def config(self) -> RunnerConfig:
        return self._config

    @property
    def worker_pid(self) -> int | None:
        """The process ID of the worker this runner supervises, if any."""
        return None if self._worker is None else self._worker.process.pid

    @property
    def worker_confirmed_ended(self) -> bool | None:
        """Whether the last stop() saw that the stopped run's worker is gone.

        None if that stop had no run's worker to end.
        """
        return self._confirmed_ended

    # starting

    def trigger(self) -> int:
        """Start a run in a new worker process and return its ID at once.

        Refused while halted or while another run is active, in this process or
        any other. ConfigError if the mode cannot run (live mode with no key).
        """
        if self._worker is not None:
            raise Refused(f"this runner is already supervising run {self._worker.run_id}")
        self._check_ready()
        self.recover()
        self._sync_claims()
        token = uuid.uuid4().hex
        lock = _FileLock(_lock_path(self._config.database, "owner", token))
        if not lock.acquire():
            raise RuntimeError("a new owner lock could not be taken")
        try:
            run_id = self._store.start_run(owner=token)
        except BaseException:
            lock.release()
            raise
        try:
            self._worker = self._spawn(run_id, token, lock)
        except BaseException as error:
            self._store.finish_run(run_id, RunState.FAILED)
            self._store.add_event(
                run_id, actor="runner", action="start_worker", arguments={},
                decision=Decision.FAILED, result=type(error).__name__,
            )
            lock.release()
            raise
        return run_id

    def check_ready(self) -> None:
        """Raise ConfigError if a run could not start with this configuration.

        Writes nothing to the database, so a caller can ask before it starts the
        process that will do the run.
        """
        self._check_ready()
        self._new_claims()

    def _check_ready(self) -> None:
        config = self._config
        delay = config.mock_delay_seconds
        if not (math.isfinite(delay) and delay >= 0):
            raise ConfigError("The mock delay must be 0 or more seconds.")
        if delay and config.mode != "sandbox":
            raise ConfigError("The mock delay is for sandbox mode only.")
        if config.model_factory:
            return
        if config.mode == "live":
            _live_model(config.provider, config.model_name)
            wanted = PROVIDER_KEYS[config.provider]
            if read_api_key(config.env_file, wanted) is None:
                raise ConfigError(
                    f"Live mode needs {wanted}, in {config.env_file} or in the "
                    "environment. Nothing was started."
                )
        if config.mode == "sandbox" and not (config.recordings and config.recordings.is_dir()):
            raise ConfigError(
                f"Sandbox mode needs its recorded model responses in {config.recordings}."
            )
        if config.mode == "live" and config.drop_folder is not None:
            config.drop_folder.mkdir(parents=True, exist_ok=True)

    def _sync_claims(self) -> None:
        """Add the configured claims that the store does not have yet."""
        new = self._new_claims()
        with self._store.transaction():
            for claim in new:
                self._store.add_claim(claim)

    def _new_claims(self) -> list[Claim]:
        """The configured claims that are not stored.

        A stored claim must match in everything but its status and its synthetic
        label, which claims stored by an earlier version lack.
        """
        ignored = {"status", "synthetic"}
        stored = {claim.id: claim for claim in self._store.claims()}
        new = []
        for claim in self._config.claims:
            have = stored.get(claim.id)
            if have is None:
                new.append(claim)
            elif have.model_dump(exclude=ignored) != claim.model_dump(exclude=ignored):
                raise ConfigError(
                    f"Claim {claim.id} in the configuration differs from the one "
                    f"stored in {self._config.database}. Give it a new ID or use a "
                    "new database; stored claims are never rewritten."
                )
        return new

    def _spawn(self, run_id: int, token: str, lock: _FileLock) -> _Worker:
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        process = context.Process(
            target=_worker_main,
            args=(self._config, run_id, token, ready),
            name=f"evidencepulse-run-{run_id}",
            daemon=True,
        )
        job = _Job()
        process.start()
        worker = _Worker(run_id, token, process, job, lock, time.monotonic(), ready)
        try:
            contained = job.add(process.pid)
            self._store.set_worker_pid(run_id, process.pid)
            # A stop may have landed before the PID was there to end. One that
            # lands after this check finds the PID.
            release = self._store.run_state(run_id) == RunState.RUNNING
            self._store.add_event(
                run_id,
                actor="runner",
                action="start_worker",
                arguments={"pid": process.pid, "mode": self._config.mode, "contained": contained},
                decision=Decision.COMPLETED,
                result="" if release else "not released: the run had already ended",
            )
            if release:
                worker.ready.set()
            else:
                self._terminate(worker)
        except BaseException:
            self._terminate(worker)
            job.close()
            raise
        return worker

    # supervising

    def wait(self, timeout: float | None = None) -> RunState:
        """Supervise the run until its worker ends, and return the run's state.

        With `timeout`, returns RunState.RUNNING if the worker is still at work
        then. A worker whose run was stopped elsewhere is ended; one that
        outlives the run's time budget by grace_seconds is ended and its run
        failed.
        """
        worker = self._worker
        if worker is None:
            raise RuntimeError("no run to wait for")
        config = self._config
        hang_at = worker.started + config.budgets.max_seconds + config.grace_seconds
        give_up = None if timeout is None else time.monotonic() + timeout
        hung = False
        ended_at = None
        while worker.process.is_alive():
            state = self._store.run_state(worker.run_id)
            now = time.monotonic()
            if state == RunState.STOPPED:
                self._terminate(worker)
                break
            if state != RunState.RUNNING:
                # Finished: give it a moment to exit by itself.
                ended_at = ended_at or now
                if now - ended_at > _FINAL_EXIT_SECONDS:
                    self._terminate(worker)
                    break
            elif now > hang_at:
                self._terminate(worker)
                hung = True
                break
            if give_up is not None and now >= give_up:
                return RunState.RUNNING
            worker.process.join(_POLL_SECONDS)
        return self._finish(worker, hung)

    def _terminate(self, worker: _Worker) -> bool:
        """End the worker and everything it started, and wait for it to go.

        Returns whether the worker is gone.
        """
        worker.job.terminate(worker.process.pid)
        worker.process.join(self._config.stop_wait_seconds)
        if worker.process.is_alive():
            worker.process.kill()
            worker.process.join(self._config.stop_wait_seconds)
        return not worker.process.is_alive()

    def _finish(self, worker: _Worker, hung: bool = False) -> RunState:
        """Leave the run of an ended worker in a final state, and clean up."""
        store, run_id = self._store, worker.run_id
        request = _stop_request_path(self._config.database, worker.token)
        try:
            actor = _read_stop_request(request)
            if actor is not None and store.run_state(run_id) == RunState.RUNNING:
                # Another process ended this worker in order to stop the run, and
                # has not halted yet: the stop is that person's, so record it so.
                store.halt(actor=actor)
            with store.transaction():
                if store.run_state(run_id) == RunState.RUNNING:
                    store.finish_run(run_id, RunState.FAILED)
                    pid = worker.process.pid
                    if hung:
                        store.add_event(
                            run_id, actor="runner", action="worker_hung",
                            arguments={"pid": pid},
                            decision=Decision.FAILED,
                            result="the worker outlived the run's time budget and was ended",
                        )
                    else:
                        store.add_event(
                            run_id, actor="runner", action="worker_exit",
                            arguments={"pid": pid, "exit_code": worker.process.exitcode},
                            decision=Decision.FAILED,
                            result="the worker ended before it finished the run",
                        )
                _mark_unfinished(store, run_id, self._config.mode)
            state = store.run_state(run_id)
            self._export(run_id, state)
        finally:
            worker.job.close()
            worker.lock.release()
            _remove_worker_lock(self._config.database, worker.token)
            with contextlib.suppress(OSError):
                request.unlink()
            self._worker = None
        return state

    def _export(self, run_id: int, state: RunState) -> None:
        """Make a run's files agree with how it ended, once its worker is gone.

        Temporary files are removed. A brief of a run that did not end completed
        or budget_exhausted was written before the end, so it is relabelled not
        final. A run that ended without writing its own trace gets one.
        """
        from evidencepulse.report import PARTIAL_SUFFIX, export_trace, retract_brief

        folder = run_folder(self._config, run_id)
        trace = folder / f"trace-run-{run_id}.jsonl"
        try:
            for partial in folder.glob(f"*{PARTIAL_SUFFIX}"):
                partial.unlink()
            if state not in _ENDED_STATES:
                retract_brief(folder / f"brief-run-{run_id}.md", state)
        except OSError as error:
            self._store.add_event(
                run_id, actor="runner", action="retract_brief", arguments={"path": str(folder)},
                decision=Decision.FAILED, result=type(error).__name__,
            )
        if state in _ENDED_STATES and trace.exists():
            return
        label = _model_label(self._config)
        labels = {
            "mode": self._config.mode,
            "model": label,
            "synthetic": self._config.mode == "sandbox" or label == "mock",
            "partial": True,
            "end_reason": f"the run ended {state}",
        }
        try:
            export_trace(run_id, trace, self._store, labels=labels)
        except OSError as error:
            self._store.add_event(
                run_id, actor="runner", action="export_trace", arguments={"path": str(trace)},
                decision=Decision.FAILED, result=type(error).__name__,
            )

    # the kill switch

    def stop(self, actor: str = "human") -> int | None:
        """Halt, then end the run's worker. Returns the ID of the run stopped.

        Works on a run of this runner or of another process. The halt lasts,
        also across restarts, until resume(). `worker_confirmed_ended` then says
        whether the worker was seen to be gone.
        """
        store = self._store
        self._confirmed_ended = None
        try:
            stopped = store.halt(wait=self._config.halt_wait_seconds, actor=actor)
        except sqlite3.OperationalError:
            # A writer holds the lock, most likely a stuck worker: end it first.
            # Its owner may notice the dead worker before the halt below, so it
            # is told first that this is a stop, not a crash.
            active = store.active_run()
            if active is not None:
                self._request_stop(active, actor)
                self._kill(active)
            if active is not None and store.halted() and store.run_state(active) == RunState.STOPPED:
                stopped = active  # the owner halted it on this request
            else:
                stopped = store.halt(actor=actor)
                if stopped is None and active is not None and store.run_state(active) == RunState.STOPPED:
                    stopped = active
            if active is not None:
                self._withdraw_stop_request(active)
        target = stopped
        if target is None and self._worker is not None:
            target = self._worker.run_id
        if target is not None:
            self._confirmed_ended = self._kill(target)
            self._settle(target)
        return stopped

    def _request_stop(self, run_id: int, actor: str) -> None:
        """Tell the owner of another process that its worker is ended by a stop.

        Best effort: if the request cannot be written, the stop goes ahead. The
        owner may then see its worker die before the halt and call the run failed.
        """
        if self._worker is not None and self._worker.run_id == run_id:
            return
        owner = self._store.run_owner(run_id)
        if owner is not None:
            path = _stop_request_path(self._config.database, owner[0])
            with contextlib.suppress(OSError):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(actor, "utf-8")

    def _withdraw_stop_request(self, run_id: int) -> None:
        owner = self._store.run_owner(run_id)
        if owner is not None:
            with contextlib.suppress(OSError):
                _stop_request_path(self._config.database, owner[0]).unlink()

    def _kill(self, run_id: int) -> bool:
        """End the worker of a run, wherever it was started.

        Returns whether it was confirmed gone, waiting at most stop_wait_seconds.
        False also if there is no process to check.
        """
        if self._worker is not None and self._worker.run_id == run_id:
            return self._terminate(self._worker)
        database = self._config.database
        deadline = time.monotonic() + self._config.stop_wait_seconds
        killed = False
        while True:
            # Read again each time: a run just started may not have its PID yet.
            owner = self._store.run_owner(run_id)
            if owner is None:
                return False
            token, pid = owner
            working = _held(_lock_path(database, "worker", token))
            owned = _held(_lock_path(database, "owner", token))
            if pid is None:
                if not (working or owned):
                    return False  # its owner died before saying which process
            elif not working and not process_alive(pid):
                return True
            elif not killed and (working or owned):
                # A worker still starting has no lock yet. While its owner lives,
                # the owner keeps hold of the process, so the ID is still its own.
                _kill_pid(pid)
                killed = True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_SECONDS)

    def _settle(self, run_id: int) -> None:
        """Mark unfinished calls and export the trace, once the worker is gone.

        A run owned by another live process is left to that process.
        """
        if self._worker is not None and self._worker.run_id == run_id:
            self._finish(self._worker)
            return
        if self._owned_elsewhere(run_id):
            return
        self._close_books(run_id)

    def _close_books(self, run_id: int) -> None:
        """Log the unfinished calls of an ended run and put its files in order."""
        with self._store.transaction():
            _mark_unfinished(self._store, run_id, self._config.mode)
        self._export(run_id, self._store.run_state(run_id))

    def resume(self, actor: str = "human") -> None:
        """Allow runs to start again."""
        self._store.resume(actor=actor)

    def settled(self, run_id: int) -> bool:
        """Whether a run has ended and no live process is still recording it.

        Until then its owner may add events, such as outcome_unknown after a stop.
        """
        if self._store.run_state(run_id) == RunState.RUNNING:
            return False
        return not self._owned_elsewhere(run_id)

    def orphaned(self, run_id: int) -> bool:
        """Whether a run is still marked running with no live process behind it.

        Only looks: recover() is what marks such a run interrupted.
        """
        if self._store.run_state(run_id) != RunState.RUNNING:
            return False
        if self._worker is not None and self._worker.run_id == run_id:
            return False
        if self._owned_elsewhere(run_id):
            return False
        # Read again: an owner ends its run before it lets go of its lock.
        return self._store.run_state(run_id) == RunState.RUNNING

    # recovery

    def _owned_elsewhere(self, run_id: int) -> bool:
        owner = self._store.run_owner(run_id)
        if owner is None:
            return False
        token = owner[0]
        return any(
            _held(_lock_path(self._config.database, role, token)) for role in ("owner", "worker")
        )

    def recover(self) -> list[int]:
        """Mark the active run interrupted if no live process owns it.

        Its unfinished calls get outcome_unknown, and its unprocessed papers go
        back to the queue at the next start. The files of dead processes are then
        removed, once anything they left unlogged about an ended run is logged.
        Returns the IDs marked interrupted.
        """
        marked = self._interrupt_orphan()
        self._clear_leftovers()
        return marked

    def _interrupt_orphan(self) -> list[int]:
        store = self._store
        active = store.active_run()
        if active is None:
            return []
        if self._worker is not None and self._worker.run_id == active:
            return []
        if self._owned_elsewhere(active):
            return []
        with store.transaction():
            if store.run_state(active) != RunState.RUNNING:
                return []
            store.finish_run(active, RunState.INTERRUPTED)
            store.add_event(
                active, actor="runner", action="recover", arguments={"run": active},
                decision=Decision.COMPLETED,
                result="no live process owned the run; marked interrupted",
            )
            _mark_unfinished(store, active, self._config.mode)
        self._export(active, RunState.INTERRUPTED)
        return [active]

    def _clear_leftovers(self) -> None:
        """Remove the lock and stop-request files that no live process holds.

        A process removes its own when its run ends, so one left behind means it
        died. A run that has ended may then still lack its outcome_unknown events
        and have files that say otherwise: those are put right first. A token is
        never used twice, so no one will take a lock of an ended run again.
        """
        found: dict[str, list[Path]] = {}
        for path in Path(f"{self._config.database}.locks").glob("*"):
            match = _RUN_FILE.fullmatch(path.name)
            if match:
                found.setdefault(match[1] or match[2], []).append(path)
        if not found:
            return
        ended = self._store.ended_run_owners()
        for token, paths in found.items():
            if any(
                _held(_lock_path(self._config.database, role, token))
                for role in ("owner", "worker")
            ):
                continue
            run_id = ended.get(token)
            if run_id is not None:
                self._close_books(run_id)
            else:
                try:
                    newest = max(path.stat().st_mtime for path in paths)
                except OSError:
                    continue
                if time.time() - newest < _STALE_SECONDS:
                    continue
            for path in paths:
                with contextlib.suppress(OSError):
                    path.unlink()

    # reporting and cleanup

    def describe(self, run_id: int) -> str:
        """One line about a run, for the commands."""
        from evidencepulse.gateway import MODEL_ACTIONS

        events = self._store.events(run_id)
        calls = sum(
            e.action in MODEL_ACTIONS and e.decision == Decision.STARTED
            for e in events
        )
        papers = sum(e.action == "file_paper" and e.decision == Decision.COMPLETED for e in events)
        unknown = sum(e.decision == Decision.OUTCOME_UNKNOWN for e in events)
        cost = sum(e.cost_usd for e in events)
        line = (
            f"Run {run_id} {self._store.run_state(run_id)}: {papers} papers filed, "
            f"{calls} model calls, cost US${cost:.4f}"
        )
        if unknown:
            line += f", {unknown} calls with outcome unknown"
        folder = run_folder(self._config, run_id)
        for name in (f"brief-run-{run_id}.md", f"trace-run-{run_id}.jsonl"):
            if (folder / name).exists():
                line += f"; {name.split('-')[0]}: {folder / name}"
        return line + "."

    def close(self) -> None:
        """End any worker still running, as a failed run. For cleanup."""
        if self._worker is not None:
            self._terminate(self._worker)
            self._finish(self._worker)


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def schedule(
    runner: Runner,
    interval: float,
    *,
    max_runs: int | None = None,
    max_ticks: int | None = None,
    report: Callable[[str], None] = print,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Try a run every `interval` seconds, one at a time. Returns runs started.

    A tick while halted or while another run is active starts nothing. A run
    that fails, crashes or hangs is reported and the schedule goes on. Ends
    after `max_runs` runs or `max_ticks` ticks, if given.
    """
    runs = ticks = 0
    next_tick = clock()
    while (max_runs is None or runs < max_runs) and (max_ticks is None or ticks < max_ticks):
        delay = next_tick - clock()
        if delay > 0:
            sleep(delay)
        next_tick += interval
        ticks += 1
        try:
            run_id = runner.trigger()
        except Refused as error:
            report(f"{_stamp()} scheduled run skipped: {error}")
            continue
        except (OSError, RuntimeError, sqlite3.Error) as error:
            report(f"{_stamp()} scheduled run could not start: {type(error).__name__}")
            continue
        runs += 1
        report(f"{_stamp()} run {run_id} started (worker process {runner.worker_pid})")
        runner.wait()
        report(f"{_stamp()} {runner.describe(run_id)}")
        if clock() > next_tick:  # the run took longer than the interval
            next_tick = clock()
    return runs
