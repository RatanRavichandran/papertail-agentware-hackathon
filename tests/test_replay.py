import json
from pathlib import Path

import pytest

from evidencepulse.cli import main
from evidencepulse.replay import render

ROOT = Path(__file__).resolve().parents[1]


def test_replay_stop_trace_keeps_event_order():
    lines = render(ROOT / "traces/sandbox-stop/run-1/trace-run-1.jsonl")
    assert "stopped" in lines[0]
    assert "synthetic=true" in lines[0]
    halt = next(i for i, line in enumerate(lines) if '"human" "halt"' in line)
    unknown = next(i for i, line in enumerate(lines) if '"outcome_unknown"' in line)
    assert halt < unknown


def test_replay_includes_each_event_once():
    path = ROOT / "traces/sandbox/run-1/trace-run-1.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()][1:]
    lines = render(path)
    assert len(lines) == len(events) + 2
    for event, line in zip(events, lines[1:-1], strict=True):
        assert line.startswith(f'{event["seq"]} ')
        assert json.dumps(event["action"]) in line
    assert f"events={len(events)}" in lines[-1]


def test_replay_escapes_terminal_control_characters(tmp_path):
    path = tmp_path / "trace.jsonl"
    source = ROOT / "traces/sandbox-stop/run-1/trace-run-1.jsonl"
    header, event, *_ = source.read_text(encoding="utf-8").splitlines()
    record = json.loads(event)
    record["action"] = "a\n\x1b[2J\u202e"
    path.write_text(f"{header}\n{json.dumps(record)}\n", encoding="utf-8")
    assert r'"a\n\u001b[2J\u202e"' in render(path)[1]


@pytest.mark.parametrize("broken", [b'{', b'not json', b'{}', b'\xff'])
def test_replay_reports_malformed_line(tmp_path, broken):
    path = tmp_path / "broken.jsonl"
    source = ROOT / "traces/sandbox-stop/run-1/trace-run-1.jsonl"
    path.write_bytes(source.read_bytes().splitlines()[0] + b"\n" + broken)
    with pytest.raises(ValueError, match="line 2"):
        render(path)


def test_replay_cli_names_bad_line_and_exits_two(tmp_path, capsys):
    path = tmp_path / "broken.jsonl"
    path.write_text("invalid JSON", encoding="utf-8")
    assert main(["replay", str(path)]) == 2
    assert "line 1" in capsys.readouterr().err
