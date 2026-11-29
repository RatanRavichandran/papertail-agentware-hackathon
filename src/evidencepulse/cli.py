"""The commands: run-now, schedule, stop, resume and serve, each with --mode.

    python -m evidencepulse.cli run-now --mode sandbox
    python -m evidencepulse.cli schedule --mode sandbox --interval 30
    python -m evidencepulse.cli stop --mode sandbox
    python -m evidencepulse.cli resume --mode sandbox
    python -m evidencepulse.cli serve --mode sandbox --port 8765

run-now and schedule accept --delay N (sandbox only) to slow each mock model
answer. serve starts the dashboard on 127.0.0.1 by default and can supervise
a scheduler with --schedule SECONDS.

Each mode reads config/watchlist.<mode>.toml from the current folder unless
--config names another file. Exit codes: 0 done, 1 the run did not complete,
2 nothing was started (halted, another run active, or a configuration
problem), 130 interrupted with Ctrl+C.
"""

import argparse
import math
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from evidencepulse.domain import Refused, RunState
from evidencepulse.runner import (
    MODES,
    ConfigError,
    Runner,
    RunnerConfig,
    load_config,
    schedule,
)
from evidencepulse.store import Store

DEFAULT_PORT = 8765

Report = Callable[[str], None]


def _say(text: str) -> None:
    print(text, flush=True)


def _resume_hint(runner: Runner) -> str:
    return f"No run will start until `evidencepulse resume --mode {runner.config.mode}`."


def _interrupted(runner: Runner, report: Report) -> int:
    """Ctrl+C during a run works like the stop command."""
    stopped = runner.stop(actor="human")
    report(f"Interrupted: run {stopped} stopped and the system halted. {_resume_hint(runner)}")
    return 130


def run_now(runner: Runner, report: Report = _say) -> int:
    """Start one run, supervise it to the end and report it."""
    try:
        run_id = runner.trigger()
    except Refused as error:
        report(f"No run started: {error}.")
        return 2
    except ConfigError as error:
        report(str(error))
        return 2
    report(
        f"Run {run_id} started in {runner.config.mode} mode "
        f"(worker process {runner.worker_pid}). Press Ctrl+C to stop it."
    )
    try:
        state = runner.wait()
    except KeyboardInterrupt:
        return _interrupted(runner, report)
    report(runner.describe(run_id))
    return 0 if state == RunState.COMPLETED else 1


def run_schedule(
    runner: Runner, interval: float, max_runs: int | None, report: Report = _say
) -> int:
    limit = f", at most {max_runs} runs" if max_runs else ""
    report(
        f"Scheduler started in {runner.config.mode} mode: a run every {interval:g} s"
        f"{limit}. Press Ctrl+C to end it."
    )
    try:
        count = schedule(runner, interval, max_runs=max_runs, report=report)
    except KeyboardInterrupt:
        if runner.worker_pid is not None:
            return _interrupted(runner, report)
        report("Scheduler ended.")
        return 0
    except ConfigError as error:
        report(str(error))
        return 2
    report(f"Scheduler ended after {count} runs.")
    return 0


def stop(runner: Runner, report: Report = _say) -> int:
    stopped = runner.stop(actor="human")
    if stopped is None:
        report(f"System halted. No run was active. {_resume_hint(runner)}")
        return 0
    if runner.worker_confirmed_ended:
        outcome = "stopped and its worker ended."
    else:
        outcome = "stopped, but its worker could not be confirmed ended."
    report(f"System halted. Run {stopped} {outcome} {_resume_hint(runner)}")
    return 0


def resume(runner: Runner, report: Report = _say) -> int:
    runner.resume(actor="human")
    report("Resumed: runs may start again.")
    return 0


def _exit_on_signal(signum: int, _frame) -> None:
    raise SystemExit(128 + signum)


def serve(
    config: RunnerConfig,
    path: Path,
    port: int,
    report: Report = _say,
    *,
    bind: str = "loopback",
    interval: float | None = None,
    delay: float | None = None,
) -> int:
    """Serve the local API until Ctrl+C. Runs it starts are separate processes."""
    import uvicorn

    from evidencepulse.api import create_app, web_dist

    if not 1 <= port <= 65535:
        report("The port must be from 1 to 65535.")
        return 2
    if bind == "all" and os.environ.get("EVIDENCEPULSE_IN_CONTAINER") != "1":
        report("--bind all requires EVIDENCEPULSE_IN_CONTAINER=1.")
        return 2
    host = "0.0.0.0" if bind == "all" else "127.0.0.1"
    app = create_app(config, path)
    try:  # a run whose processes all died is marked interrupted
        with Store(config.database) as store:
            for run_id in Runner(store, config).recover():
                report(f"Run {run_id} had no live process and is marked interrupted.")
    except (OSError, sqlite3.Error) as error:
        report(f"Could not look for an interrupted run: {type(error).__name__}.")
    report(f"Serving {config.mode} mode on http://127.0.0.1:{port}. Press Ctrl+C to end.")
    if interval is None:
        report("A run in progress carries on (use stop to end it).")
    if not web_dist(path).is_dir():
        report("dashboard not built: run npm ci && npm run build in web/")
    scheduler = None
    if interval is not None:
        command = [
            sys.executable, "-m", "evidencepulse.cli", "schedule", "--mode", config.mode,
            "--config", str(path), "--interval", str(interval),
        ]
        if delay is not None:
            command.extend(["--delay", str(delay)])
        # The server's console interrupts only the server. Its finally block
        # ends the scheduler, whose worker is tied to its lifetime by Runner.
        if sys.platform == "win32":
            group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            group = {"start_new_session": True}
        try:
            scheduler = subprocess.Popen(command, stdin=subprocess.DEVNULL, **group)
        except OSError as error:
            report(f"Could not start the scheduler: {type(error).__name__}.")
            return 2
    # Uvicorn replays this signal after restoring its previous handler. Turn
    # the default process exit into an exception so cleanup can run first.
    handle_sigterm = (
        scheduler is not None
        and threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    )
    if handle_sigterm:
        signal.signal(signal.SIGTERM, _exit_on_signal)
    try:
        uvicorn.run(app, host=host, port=port, timeout_graceful_shutdown=1)
    finally:
        try:
            if scheduler is not None:
                if scheduler.poll() is None:
                    scheduler.terminate()
                try:
                    scheduler.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    scheduler.kill()
                    scheduler.wait()
        finally:
            if handle_sigterm:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evidencepulse",
        description="Unattended evidence watch: run, schedule, stop, resume and serve.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    replay = commands.add_parser("replay", help="reconstruct a run from a saved trace")
    replay.add_argument("trace", type=Path)
    for name, text in (
        ("run-now", "start one run now and wait for it"),
        ("schedule", "start a run at a fixed interval until Ctrl+C"),
        ("stop", "halt: stop the active run and block new runs"),
        ("resume", "allow runs to start again after a stop"),
        ("serve", "serve the local API and dashboard, optionally with the scheduler"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--mode", choices=MODES, required=True)
        command.add_argument("--config", type=Path, help="watchlist file to use")
        if name in {"run-now", "schedule", "serve"}:
            command.add_argument(
                "--delay", type=float,
                help="sandbox only: seconds the mock model waits before each answer",
            )
        if name == "serve":
            command.add_argument("--port", type=int, default=DEFAULT_PORT)
            command.add_argument("--bind", choices=("loopback", "all"), default="loopback")
            command.add_argument("--schedule", type=float, metavar="SECONDS")
        if name == "schedule":
            command.add_argument("--interval", type=float, help="seconds between runs")
            command.add_argument("--max-runs", type=int, help="end after this many runs")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "replay":
        from evidencepulse.replay import render

        try:
            lines = render(args.trace)
        except (OSError, ValueError) as error:
            print(str(error), file=sys.stderr)
            return 2
        for line in lines:
            _say(line)
        return 0
    path = args.config or Path("config") / f"watchlist.{args.mode}.toml"
    try:
        config = load_config(path, args.mode)
    except ConfigError as error:
        _say(str(error))
        return 2
    delay = getattr(args, "delay", None)
    if delay is not None:
        if args.mode != "sandbox" and (delay != 0 or args.command != "run-now"):
            _say("--delay is for sandbox mode only. Nothing was started.")
            return 2
        if not math.isfinite(delay) or delay < 0:
            _say("The delay must be a finite number of 0 or more seconds. Nothing was started.")
            return 2
    if args.command == "serve":
        if delay is not None and args.schedule is None:
            _say("--delay needs --schedule when using serve. Nothing was started.")
            return 2
        if args.schedule is not None and (not math.isfinite(args.schedule) or args.schedule <= 0):
            _say("The schedule interval must be finite and more than 0 seconds.")
            return 2
        return serve(config, path, args.port, bind=args.bind, interval=args.schedule, delay=delay)
    if delay:
        config = replace(config, mock_delay_seconds=delay)
    if args.command == "schedule":
        interval = args.interval if args.interval is not None else config.interval_seconds
        if not math.isfinite(interval) or interval <= 0:
            _say("The interval must be finite and more than 0 seconds.")
            return 2
    config.database.parent.mkdir(parents=True, exist_ok=True)
    with Store(config.database) as store:
        runner = Runner(store, config)
        if args.command == "run-now":
            return run_now(runner)
        if args.command == "schedule":
            return run_schedule(runner, interval, args.max_runs)
        if args.command == "stop":
            return stop(runner)
        return resume(runner)


if __name__ == "__main__":
    sys.exit(main())
