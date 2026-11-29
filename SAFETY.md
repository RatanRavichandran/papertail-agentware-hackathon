# EvidencePulse safety

Run the commands below from the repository root after installing the test
dependencies with `python -m pip install -c constraints.txt -e ".[dev]"`.

## Guardrails

The gateway validates action names, typed arguments, halt state, budgets and
output paths in code. The run can file evidence and propose tasks. Reviewer
decisions go through a separate human-write path. Quote verification requires
an excerpt from the source and checks that the quoted text supports the
reported field. Known injection patterns trigger quarantine.

```sh
python -m pytest tests/test_gateway.py tests/test_verify.py tests/test_pipeline.py
```

The detector misses some instructions and flags some ordinary text. Five leak
canaries reached the model API during the second Trap Pack run. Review the
observed outcomes before using the drop folder with sensitive material.
[Trap Pack results](tests/trap-pack/RESULTS.md)

## Kill switch

Stop persists the halt flag, interrupts the worker and blocks new runs until
Resume. Windows and Linux container tests cover stopping during a model call,
stopping a worker with a child and rejecting evidence writes after stop. The
runner still finalizes the stop audit trail. A remote service may finish a
request it already received.

```sh
python -m pytest tests/test_runner.py tests/test_api.py -k stop
docker build --target test -t evidencepulse-test .
docker run --rm --init evidencepulse-test python -m pytest tests/test_runner.py tests/test_api.py -k stop
```

The saved stop trace shows the human halt followed by an unknown outcome for
the outstanding call. [Stopped run](traces/sandbox-stop/run-1/trace-run-1.jsonl)

## Live monitoring

Open the dashboard while a sandbox run is in progress to follow steps,
decisions and costs. The event stream resumes from the last event ID and winds
down when the run ends.

```sh
docker compose up --build
python -m pytest tests/test_api.py -k stream
```

## Audit trail

The ledger keeps the human and agent events. Each run exports a JSONL trace
and a reading brief. The replay command reconstructs the timeline and costs
from the saved trace without re-executing the run. Some live recording bodies
were redacted or removed before publication. The trace index lists what each
example shows. [Recording removals](traces/REMOVED.md) | [Trace index](traces/README.md)

```sh
evidencepulse replay traces/sandbox-stop/run-1/trace-run-1.jsonl
```
