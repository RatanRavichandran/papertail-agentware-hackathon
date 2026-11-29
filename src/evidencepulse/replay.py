"""Reconstruct an audit timeline from one exported JSONL trace."""

import json
from decimal import Decimal
from pathlib import Path


def render(path: Path) -> list[str]:
    """Return one portable display line per record, followed by totals."""
    lines: list[str] = []
    cost = Decimal(0)
    with path.open("rb") as stream:
        for number, raw in enumerate(stream, 1):
            try:
                record = json.loads(raw.decode("utf-8"), parse_float=Decimal)
                if not isinstance(record, dict):
                    raise ValueError
                if number == 1:
                    if record["record"] != "run":
                        raise ValueError
                    run_id = record["run_id"]
                    mode, model, state = (
                        json.dumps(record[key]) for key in ("mode", "model", "state")
                    )
                    synthetic = json.dumps(record["synthetic"])
                    lines.append(f"Run {json.dumps(run_id)} mode={mode} model={model} "
                                 f"state={state} synthetic={synthetic}")
                else:
                    if record["record"] != "event" or record["run_id"] != run_id:
                        raise ValueError
                    event_cost = record["cost_usd"]
                    if type(event_cost) not in (int, Decimal) or not Decimal(event_cost).is_finite():
                        raise ValueError
                    sequence, time, actor, action, decision = (
                        json.dumps(record[key])
                        for key in ("seq", "time", "actor", "action", "decision")
                    )
                    cost += event_cost
                    lines.append(f"{sequence} {time} {actor} {action} {decision} "
                                 f"cost_usd={event_cost}")
            except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
                raise ValueError(f"Invalid or truncated trace at line {number}.") from None
    if not lines:
        raise ValueError("Invalid or truncated trace at line 1.")
    lines.append(f"Total events={len(lines) - 1} cost_usd={cost:f}")
    return lines
