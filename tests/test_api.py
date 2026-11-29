"""The local API: its routes, the live event stream and the stop controls.

Every claim, system and paper here is invented and labelled synthetic.
"""

import asyncio
import contextlib
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from runner_helpers import CLAIM, make_config, started_calls, wait_for, wait_until_dead

from evidencepulse import api, cli
from evidencepulse.domain import Budgets, Decision, Paper, RunState, TaskKind
from evidencepulse.model import RecordedModel
from evidencepulse.runner import ConfigError, Runner, _FileLock, _lock_path, load_config
from evidencepulse.store import CONTROL_RUN, Store

ROOT = Path(__file__).resolve().parents[1]
HEADERS = {"X-EvidencePulse": "1"}
POSTS = ["/api/run", "/api/stop", "/api/resume"]
KEY = "sk-ant-test-0123456789abcdefSECRET"


def make_project(folder: Path) -> Path:
    """A copy of the sandbox project in `folder`; returns its watchlist file."""
    (folder / "config").mkdir(parents=True)
    path = folder / "config" / "watchlist.sandbox.toml"
    shutil.copy(ROOT / "config" / "watchlist.sandbox.toml", path)
    shutil.copytree(ROOT / "sandbox", folder / "sandbox")
    return path


@pytest.fixture(autouse=True)
def test_host(monkeypatch):
    """The test client's host name, which is allowed in tests only."""
    monkeypatch.setattr(api, "ALLOWED_HOSTS", api.ALLOWED_HOSTS | {"testserver"})


class FakeSpawn:
    """Stands in for the process starter: records commands and returns a child.

    With a database, the child starts a run there, completes it and exits 0.
    Without one it has already exited, with `code`, or with code None it lives on.
    """

    def __init__(self, database=None, code=2):
        self.database, self.code = database, code
        self.commands, self.children = [], []

    def __call__(self, command):
        self.commands.append(command)
        code = self.code
        if self.database is not None:
            with Store(self.database) as store:
                run_id = store.start_run()
                store.finish_run(run_id, RunState.COMPLETED)
            code = 0
        child = Child(code)
        self.children.append(child)
        return child


class Child:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


@contextlib.contextmanager
def owned_run(database, token="a" * 32):
    """A running run whose owner is alive: its lock is held, as by `run-now`."""
    lock = _FileLock(_lock_path(database, "owner", token))
    assert lock.acquire()
    try:
        with Store(database) as store:
            run_id = store.start_run(owner=token)
        yield run_id
    finally:
        lock.release()


@pytest.fixture
def spawned(project):
    return FakeSpawn(project[0].database)


@pytest.fixture
def project(tmp_path):
    path = make_project(tmp_path / "project")
    return load_config(path, "sandbox"), path


@pytest.fixture
def client(project, spawned):
    config, path = project
    return TestClient(api.create_app(config, path, spawn=spawned))


@pytest.fixture(scope="module")
def finished(tmp_path_factory):
    """One real sandbox run, in its own worker process, shared by the tests."""
    path = make_project(tmp_path_factory.mktemp("finished"))
    config = load_config(path, "sandbox")
    config.database.parent.mkdir(parents=True)
    with Store(config.database) as store:
        runner = Runner(store, config)
        run_id = runner.trigger()
        assert runner.wait() == RunState.COMPLETED
    return config, path, run_id


@pytest.fixture
def finished_run(finished):
    """A client on the finished run's database, and the run's ID."""
    config, path, run_id = finished
    return TestClient(api.create_app(config, path, spawn=FakeSpawn())), run_id


def messages(text: str) -> list[dict]:
    """The server-sent events in a response body."""
    found = []
    for block in text.split("\n\n"):
        if block:
            found.append(dict(line.split(": ", 1) for line in block.split("\n")))
    return found


def stored_events(client, run_id):
    return client.get(f"/api/runs/{run_id}/events").json()


# --- Review Focus 4: other web pages ---


@pytest.mark.parametrize("path", POSTS)
def test_cross_site_post_is_refused(client, spawned, project, path):  # Review Focus 4
    assert client.post(path).status_code == 403
    assert client.post(path, headers={**HEADERS, "Origin": "https://evil.example"}).status_code == 403
    assert spawned.commands == []
    with Store(project[0].database) as store:
        assert not store.halted()
        assert store.events(CONTROL_RUN) == []


@pytest.mark.parametrize("path", POSTS)
@pytest.mark.parametrize(
    "headers",
    [
        {"X-EvidencePulse": "0"},
        {**HEADERS, "Origin": "null"},
        {**HEADERS, "Origin": "http://testserver.evil.example"},
        {**HEADERS, "Origin": "http://testserver:9999"},  # another local server
        {**HEADERS, "Origin": "https://testserver"},
        [("X-EvidencePulse", "1"), ("Origin", "http://testserver"), ("Origin", "https://evil.example")],
    ],
)
def test_post_with_a_wrong_header_or_origin_is_refused(client, spawned, path, headers):
    assert client.post(path, headers=headers).status_code == 403
    assert spawned.commands == []
    assert client.get("/api/state").json()["halted"] is False


def test_a_resume_from_another_site_leaves_the_system_halted(client):
    client.post("/api/stop", headers=HEADERS)
    assert client.post("/api/resume", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/resume").status_code == 403
    assert client.get("/api/state").json()["halted"] is True


def test_same_origin_post_is_allowed(client):
    headers = {**HEADERS, "Origin": "http://testserver"}
    assert client.post("/api/stop", headers=headers).status_code == 200


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "OPTIONS"])
def test_other_methods_need_the_header_too(client, method):
    response = client.request(method, "/api/run", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_a_preflight_gets_no_cors_headers(client):
    response = client.options(
        "/api/stop",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-evidencepulse",
        },
    )
    assert response.status_code == 403
    assert not [h for h in response.headers if h.startswith("access-control-")]
    got = client.get("/api/state", headers={"Origin": "https://evil.example"})
    assert not [h for h in got.headers if h.startswith("access-control-")]


def test_foreign_host_header_is_refused(client):
    assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 400


@pytest.mark.parametrize(
    "host",
    [
        "evil.example:8765",
        "127.0.0.1.evil.example",
        "localhost.evil.example",
        "evil.example:80@localhost",
        "localhost:80.evil.example",
        "localhost.",
        "[::1]",
        "0.0.0.0",
        "",
    ],
)
@pytest.mark.parametrize("path", ["/api/state", "/api/audit", "/api/runs/1/stream", "/"])
def test_rebound_host_names_are_refused(client, host, path):
    assert client.get(path, headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("path", POSTS)
def test_a_rebound_host_cannot_post_even_with_matching_origin(client, spawned, path):
    headers = {**HEADERS, "Host": "evil.example", "Origin": "http://evil.example"}
    assert client.post(path, headers=headers).status_code == 400
    assert spawned.commands == []


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8765", "localhost", "LocalHost:5173"])
def test_local_host_names_are_allowed(client, host):
    assert client.get("/api/state", headers={"Host": host}).status_code == 200


def test_testserver_is_not_allowed_outside_tests(monkeypatch, project):
    monkeypatch.undo()
    assert api.ALLOWED_HOSTS == {"127.0.0.1", "localhost"}
    client = TestClient(api.create_app(*project))
    assert client.get("/api/state").status_code == 400


def test_pages_cannot_be_framed(client):
    for response in (
        client.get("/api/state"),
        client.get("/api/state", headers={"Host": "evil.example"}),
    ):
        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"


def test_no_route_deletes_or_sends(client):
    assert not [r for r in client.app.routes if "DELETE" in getattr(r, "methods", ())]
    posts = {r.path for r in client.app.routes if "POST" in getattr(r, "methods", ())}
    assert posts == set(POSTS) | {"/api/tasks/{task_id}/decision"}
    for path in ("/docs", "/redoc", "/openapi.json"):  # they load outside scripts
        assert client.get(path).status_code == 404


# --- reading ---


def test_state_of_a_new_database_shows_the_configured_claims(client, project):
    state = client.get("/api/state").json()
    assert set(state) == {
        "mode", "synthetic", "halted", "active_run", "orphaned", "budgets", "claims",
    }
    assert state["orphaned"] is False
    assert state["halted"] is False and state["active_run"] is None
    assert state["budgets"] == project[0].budgets.model_dump()
    assert [c["id"] for c in state["claims"]] == ["SANDBOX-ALPHA-1", "SANDBOX-BETA-1"]
    assert {c["status"] for c in state["claims"]} == {"insufficient"}
    assert {(c["supporting"], c["contesting"]) for c in state["claims"]} == {(0, 0)}
    with Store(project[0].database) as store:
        assert store.claims() == []  # reading writes nothing


def test_state_marks_sandbox_synthetic(client):
    state = client.get("/api/state").json()
    assert state["mode"] == "sandbox" and state["synthetic"] is True
    assert all(c["synthetic"] is True for c in state["claims"])


def test_sandbox_labels_follow_the_mode_for_an_old_database(tmp_path):
    """A database made by plan 1 holds claims and papers labelled not synthetic."""
    config = make_config(tmp_path)
    with Store(config.database) as store:
        store.add_claim(CLAIM)  # synthetic=False
        run_id = store.start_run()
        paper_id = store.add_paper(
            Paper(content_hash="h", title="SYNTHETIC", text="x", source="drop:p.txt",
                  verified=False, synthetic=False)
        )
        store.add_task(TaskKind.QUARANTINE, "d", run_id=run_id, paper_id=paper_id,
                       claim_id=CLAIM.id)
        store.finish_run(run_id, RunState.COMPLETED)
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))
    state = client.get("/api/state").json()
    assert state["synthetic"] is True and state["claims"][0]["synthetic"] is True
    assert client.get("/api/papers").json()[0]["synthetic"] is True
    task = client.get("/api/tasks").json()[0]
    assert task["claim"]["synthetic"] is True and task["paper"]["synthetic"] is True
    assert task["result"] is None
    assert client.get("/api/runs").json()[0]["synthetic"] is True


def test_live_mode_is_not_labelled_synthetic(tmp_path):
    claim = CLAIM.model_copy(update={"synthetic": False})
    config = make_config(tmp_path, mode="live", model_factory=None, claims=(claim,))
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))
    state = client.get("/api/state").json()
    assert state["mode"] == "live" and state["synthetic"] is False
    assert state["claims"][0]["synthetic"] is False


def test_state_and_history_after_a_run(finished_run):
    client, run_id = finished_run
    claims = client.get("/api/state").json()["claims"]
    assert sum(c["supporting"] for c in claims) >= 1
    assert sum(c["contesting"] for c in claims) >= 1
    for claim in claims:
        history = client.get(f"/api/claims/{claim['id']}/history").json()
        assert history[-1]["new_status"] == claim["status"]
        assert history[-1]["run_id"] == run_id
    assert client.get("/api/claims/NOPE/history").status_code == 404


def test_history_of_a_claim_not_stored_yet_is_empty(client):
    assert client.get("/api/claims/SANDBOX-ALPHA-1/history").json() == []


def test_runs_and_one_run(finished_run):
    client, run_id = finished_run
    runs = client.get("/api/runs").json()
    assert [r["id"] for r in runs] == [run_id]
    run = client.get(f"/api/runs/{run_id}").json()
    assert run == runs[0]
    assert set(run) == {
        "id", "state", "started", "finished", "elapsed_seconds", "cost_usd",
        "current_step", "synthetic", "orphaned",
    }
    assert run["orphaned"] is False
    assert run["state"] == "completed" and run["synthetic"] is True
    assert 0 < run["elapsed_seconds"] < 600 and run["cost_usd"] == 0.0
    steps = [e for e in stored_events(client, run_id) if e["decision"] in ("started", "completed")]
    assert run["current_step"] == steps[-1]["action"]


def test_current_step_is_the_latest_started_or_completed_action(client, project):
    with Store(project[0].database) as store:
        run_id = store.start_run()
    assert client.get(f"/api/runs/{run_id}").json()["current_step"] is None
    with Store(project[0].database) as store:
        for action, decision, cost in (
            ("fetch_records", Decision.COMPLETED, 0.25),
            ("model_screen", Decision.STARTED, 0.0),
            ("verify_value", Decision.DENIED, 0.0),
            ("model_extract", Decision.FAILED, 0.5),
        ):
            store.add_event(run_id, actor="agent", action=action, arguments={},
                            decision=decision, cost_usd=cost)
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["current_step"] == "model_screen" and run["cost_usd"] == 0.75
    assert run["state"] == "running" and run["finished"] is None
    assert client.get("/api/state").json()["active_run"] == run_id


@pytest.mark.parametrize("suffix", ["", "/events", "/stream"])
@pytest.mark.parametrize("run_id, status", [("99", 404), ("0", 422), ("9" * 40, 422), ("x", 422)])
def test_unknown_run_ids(client, suffix, run_id, status):
    assert client.get(f"/api/runs/{run_id}{suffix}").status_code == status


def test_events_after(finished_run):
    client, run_id = finished_run
    events = stored_events(client, run_id)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    after = client.get(f"/api/runs/{run_id}/events?after=3").json()
    assert after == events[3:]
    assert client.get(f"/api/runs/{run_id}/events?after=-1").status_code == 422
    assert client.get(f"/api/runs/{run_id}/events?after={'9' * 40}").status_code == 422


def test_open_tasks_give_claim_paper_and_quoted_values(finished_run, finished):
    client, run_id = finished_run
    tasks = client.get("/api/tasks?state=open").json()
    assert tasks == client.get("/api/tasks").json() and tasks
    for task in tasks:
        assert set(task) == {
            "id", "kind", "detail", "state", "run_id", "created", "claim", "paper", "result",
            "retry", "compared", "others", "others_omitted", "warnings",
            "warnings_omitted", "possible_reasons",
        }
        assert task["state"] == "open" and task["run_id"] == run_id
        assert task["paper"]["synthetic"] is True and "text" not in task["paper"]
    contests = next(t for t in tasks if t["kind"] == "contests")
    assert contests["claim"]["id"] == "SANDBOX-BETA-1"
    result = contests["result"]
    assert result["outcome"] == "contests" and result["verified"] is True
    metric = result["metrics"]["sensitivity"] if "sensitivity" in result["metrics"] else None
    assert metric and metric["quote"] and 0 <= metric["value"] <= 1
    with Store(finished[0].database) as store:
        text = next(p for p in store.papers() if p.id == contests["paper"]["paper_id"]).text
    assert " ".join(metric["quote"].split()) in " ".join(text.split())
    assert client.get("/api/tasks?state=superseded").json() == []
    assert client.get("/api/tasks?state=a%20b").status_code == 422


def test_task_results_leave_out_model_free_text(tmp_path):
    """Only quotes are verified: a description's value is the model's own words."""
    from evidencepulse.domain import Outcome, Result

    config = make_config(tmp_path)
    result = Result(
        system=CLAIM.system, condition=CLAIM.condition, setting=CLAIM.setting,
        threshold=CLAIM.threshold, unit=CLAIM.unit,
        sensitivity={"value": 0.9, "quote": "sensitivity 90%"},
        category_quotes={"unit": "per patient"},
        population={"value": "MODEL FREE TEXT", "quote": "adults"},
        sample_size={"value": "120", "quote": "120 patients"},
    )
    with Store(config.database) as store:
        store.add_claim(CLAIM)
        run_id = store.start_run()
        paper_id = store.add_paper(
            Paper(content_hash="h", title="SYNTHETIC", text="DOCUMENT BODY",
                  source="drop:p.txt", verified=True, synthetic=True)
        )
        store.log_paper(paper_id, run_id, "filed", "screening: MODEL FREE TEXT", "mock")
        store.link_evidence(CLAIM.id, store.add_result(paper_id, result),
                            Outcome.INCOMPLETE, verified=True)
        store.add_task(TaskKind.INCOMPLETE, "d", run_id=run_id, paper_id=paper_id,
                       claim_id=CLAIM.id)
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))
    response = client.get("/api/tasks")
    assert "MODEL FREE TEXT" not in response.text
    found = response.json()[0]["result"]
    assert found["details"] == {
        "sample_size": {"quote": "120 patients", "value": "120"},
        "population": {"quote": "adults"},
    }
    assert found["categories"]["unit"] == {"value": "patient", "quote": "per patient"}
    assert found["categories"]["condition"] == {"value": "referable_dr", "quote": None}
    papers = client.get("/api/papers")
    assert "MODEL FREE TEXT" not in papers.text and "DOCUMENT BODY" not in papers.text
    assert papers.json()[0]["status"] == "filed"


@pytest.mark.parametrize("decision", ["accept", "dismiss"])
def test_a_closed_correction_task_still_shows_its_result(tmp_path, decision):
    from evidencepulse.domain import Outcome, Result, ReviewDecision
    from evidencepulse.review import decide_task

    config = make_config(tmp_path)
    result = Result(
        system=CLAIM.system, condition=CLAIM.condition, setting=CLAIM.setting,
        threshold=CLAIM.threshold, unit=CLAIM.unit, category_quotes={},
    )
    with Store(config.database) as store:
        store.add_claim(CLAIM)
        run_id = store.start_run()
        paper_id = store.add_paper(
            Paper(content_hash="h", title="SYNTHETIC", text="SYNTHETIC",
                  source="drop:p.txt", verified=True, synthetic=True)
        )
        store.link_evidence(CLAIM.id, store.add_result(paper_id, result),
                            Outcome.SUPPORTING, verified=True)
        task_id = store.add_task(TaskKind.CORRECTION, "d", run_id=run_id,
                                 paper_id=paper_id, claim_id=CLAIM.id)
        decide_task(store, task_id, ReviewDecision(decision))
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))
    state = {"accept": "accepted", "dismiss": "dismissed"}[decision]
    [task] = client.get(f"/api/tasks?state={state}").json()
    assert task["result"]["outcome"] == "supporting"


@pytest.mark.parametrize("value, shown", [("1,200", True), ("120 MODEL FREE TEXT", False)])
def test_a_sample_size_is_shown_only_as_a_number(value, shown):
    """Verification checks its digits alone, so words beside them are unchecked."""
    from evidencepulse.domain import Result

    result = Result(
        system="S", condition="any_dr", setting="other", threshold="not_stated",
        unit="eye", category_quotes={}, sample_size={"value": value, "quote": "q"},
    )
    found = api._result_json(result)["details"]["sample_size"]
    assert found == ({"quote": "q", "value": value} if shown else {"quote": "q"})


def test_papers(finished_run):
    client, _ = finished_run
    papers = client.get("/api/papers").json()
    assert len(papers) == 7  # five drop files and two follow-up papers
    for paper in papers:
        assert set(paper) == {
            "id", "pmid", "pmcid", "doi", "content_hash", "title", "source",
            "verified", "synthetic", "status",
        }
        assert paper["synthetic"] is True
    assert "quarantined" in {p["status"] for p in papers}


def test_audit_is_newest_first_and_limited(finished_run):
    client, run_id = finished_run
    events = client.get("/api/audit").json()
    assert 3 < len(events) <= 200
    assert events[0]["seq"] == stored_events(client, run_id)[-1]["seq"]
    assert client.get("/api/audit?limit=3").json() == events[:3]
    for bad in ("0", "-1", "100000"):
        assert client.get(f"/api/audit?limit={bad}").status_code == 422


def test_store_queries(finished):
    config, _, run_id = finished
    with Store(config.database) as store:
        assert [r["id"] for r in store.runs()] == [run_id]
        assert store.runs()[0]["state"] == RunState.COMPLETED
        assert {t["state"] for t in store.tasks("open")} == {"open"}
        assert len(store.tasks("open")) == store.open_task_count()
        assert [p.id for p in store.papers()] == [1, 2, 3, 4, 5, 6, 7]
        assert store.events_after(run_id, 2) == store.events(run_id)[2:]
        assert store.events_after(run_id, 10**6) == []


def test_responses_never_contain_the_api_key(finished, monkeypatch):
    config, path, run_id = finished
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    spawned = FakeSpawn()
    env_file = path.parent.parent / ".env"
    env_file.write_text(f"ANTHROPIC_API_KEY={KEY}\n", "utf-8")
    try:
        client = TestClient(api.create_app(config, path, spawn=spawned))
        paths = [
            "/api/state", "/api/runs", f"/api/runs/{run_id}",
            f"/api/runs/{run_id}/events", f"/api/runs/{run_id}/stream",
            "/api/claims/SANDBOX-ALPHA-1/history", "/api/tasks", "/api/papers",
            "/api/audit?limit=1000", "/.env", "/..%2f.env",
        ]
        responses = [client.get(p) for p in paths]
        responses += [client.post(p, headers=HEADERS) for p in ("/api/stop", "/api/run", "/api/resume")]
        for response in responses:
            assert KEY not in response.text
            assert KEY not in str(response.headers)
        assert KEY not in json.dumps(spawned.commands)
    finally:
        env_file.unlink()
        with Store(config.database) as store:
            store.resume()


def test_each_request_closes_its_store(client, monkeypatch):
    opened, closed = [], []

    class Counted(Store):
        def __init__(self, path, **options):
            super().__init__(path, **options)
            opened.append(self)

        def close(self):
            closed.append(self)
            super().close()

    monkeypatch.setattr(api, "Store", Counted)
    with Store(client.app.state.config.database) as store:
        run_id = store.start_run()
        store.finish_run(run_id, RunState.COMPLETED)
    paths = [
        "/api/state", "/api/runs", f"/api/runs/{run_id}", f"/api/runs/{run_id}/events",
        f"/api/runs/{run_id}/stream", "/api/runs/99", "/api/runs/99/stream",
        "/api/claims/NOPE/history", "/api/tasks", "/api/papers", "/api/audit",
    ]
    for path in paths:
        client.get(path)
    for path in ("/api/stop", "/api/run", "/api/resume"):
        client.post(path, headers=HEADERS)
    assert len(opened) == len(paths) + 3
    assert closed == opened


# --- the stream ---


def test_stream_sends_new_events_then_ends(finished_run):
    client, run_id = finished_run
    response = client.get(f"/api/runs/{run_id}/stream")
    assert response.headers["content-type"].startswith("text/event-stream")
    *sent, end = messages(response.text)
    events = stored_events(client, run_id)
    assert [json.loads(m["data"]) for m in sent] == events
    assert [m["id"] for m in sent] == [str(e["seq"]) for e in events]
    assert end["event"] == "end"
    assert json.loads(end["data"]) == {
        "run_id": run_id, "state": "completed", "orphaned": False, "settled": True,
    }


def test_stream_resumes_after_last_event_id(finished_run):
    client, run_id = finished_run
    last = stored_events(client, run_id)[-1]["seq"]
    response = client.get(f"/api/runs/{run_id}/stream", headers={"Last-Event-ID": str(last - 2)})
    *sent, end = messages(response.text)
    assert [m["id"] for m in sent] == [str(last - 1), str(last)]
    assert end["event"] == "end"
    response = client.get(f"/api/runs/{run_id}/stream", headers={"Last-Event-ID": str(last)})
    assert [m.get("event") for m in messages(response.text)] == ["end"]


@pytest.mark.parametrize("value", ["abc", "-5", "9" * 40, ""])
def test_stream_ignores_an_unusable_last_event_id(finished_run, value):
    client, run_id = finished_run
    response = client.get(f"/api/runs/{run_id}/stream", headers={"Last-Event-ID": value})
    assert messages(response.text)[0]["id"] == "1"


def test_stream_follows_a_running_run_until_it_ends(client, project):
    database = project[0].database
    with owned_run(database) as run_id:
        follow_to_the_end(client, database, run_id)


def follow_to_the_end(client, database, run_id):
    with Store(database) as store:
        store.add_event(run_id, actor="agent", action="first", arguments={},
                        decision=Decision.COMPLETED)
    written = []

    def write():
        with Store(database) as store:
            for action in ("second", "third"):
                time.sleep(0.4)
                store.add_event(run_id, actor="agent", action=action, arguments={},
                                decision=Decision.COMPLETED)
            time.sleep(0.4)
            written.append(time.monotonic())
            store.finish_run(run_id, RunState.COMPLETED)

    thread = threading.Thread(target=write)
    thread.start()
    response = client.get(f"/api/runs/{run_id}/stream")
    ended = time.monotonic()
    thread.join()
    *sent, end = messages(response.text)
    assert [json.loads(m["data"])["action"] for m in sent] == ["first", "second", "third"]
    assert end["event"] == "end" and ended >= written[0]
    assert api.POLL_SECONDS == 0.25


def test_stream_waits_for_the_owner_to_record_how_a_stopped_run_ended(tmp_path):
    """The stop commits first; outcome_unknown events follow from the owner."""
    config = make_config(tmp_path, "block")
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))
    with Store(config.database) as store:
        owner = Runner(store, config)
        try:
            run_id = owner.trigger()
            wait_for(lambda: started_calls(store, run_id), what="the blocking model call")
            with Store(config.database) as other:
                other.halt(actor="human")
            body = []
            thread = threading.Thread(
                target=lambda: body.append(client.get(f"/api/runs/{run_id}/stream").text)
            )
            thread.start()
            time.sleep(0.8)
            assert thread.is_alive()  # the owner has not finished with the run
            owner.wait()
            thread.join(10)
            assert not thread.is_alive()
        finally:
            owner.close()
    *sent, end = messages(body[0])
    assert "outcome_unknown" in {json.loads(m["data"])["decision"] for m in sent}
    assert json.loads(end["data"])["state"] == "stopped"
    assert json.loads(end["data"])["settled"] is True


def test_a_stream_that_gives_up_on_an_owner_says_it_is_not_settled(project, monkeypatch):
    """The owner still holds the ended run, so it may yet add events."""
    monkeypatch.setattr(api, "SETTLE_SECONDS", 0.5)
    client = TestClient(api.create_app(*project))
    database = project[0].database
    with owned_run(database) as run_id:
        with Store(database) as store:
            store.finish_run(run_id, RunState.STOPPED)
        started = time.monotonic()
        response = client.get(f"/api/runs/{run_id}/stream")
        assert 0.4 < time.monotonic() - started < 5
        assert end_of(response) == {
            "run_id": run_id, "state": "stopped", "orphaned": False, "settled": False,
        }
    assert end_of(client.get(f"/api/runs/{run_id}/stream"))["settled"] is True


# --- run, stop and resume ---


def test_run_spawns_the_command(client, spawned, project):
    response = client.post("/api/run", headers=HEADERS)
    assert response.status_code == 202
    assert response.json() == {"requested": True, "mode": "sandbox", "run_id": 1}
    assert spawned.commands == [[
        sys.executable, "-m", "evidencepulse.cli", "run-now",
        "--mode", "sandbox", "--config", str(project[1].resolve()),
    ]]


def test_run_is_409_while_a_run_is_active(tmp_path, spawned):
    config = make_config(tmp_path, "block")
    client = TestClient(
        api.create_app(config, tmp_path / "config" / "x.toml", spawn=spawned)
    )
    with Store(config.database) as store:
        owner = Runner(store, config)
        try:
            run_id = owner.trigger()
            response = client.post("/api/run", headers=HEADERS)
            assert response.status_code == 409 and str(run_id) in response.json()["detail"]
            assert store.run_state(run_id) == RunState.RUNNING and spawned.commands == []
        finally:
            owner.close()


def test_run_recovers_an_orphaned_run_first(client, spawned, project):
    with Store(project[0].database) as store:
        run_id = store.start_run(owner="0" * 32)  # no process holds its locks
        assert client.post("/api/run", headers=HEADERS).status_code == 202
        assert store.run_state(run_id) == RunState.INTERRUPTED
    assert len(spawned.commands) == 1


def test_stop_halts_and_run_is_then_409(client, spawned, project):
    response = client.post("/api/stop", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"halted": True, "stopped_run": None, "worker_confirmed_ended": None}
    assert client.get("/api/state").json()["halted"] is True
    response = client.post("/api/run", headers=HEADERS)
    assert response.status_code == 409 and "halted" in response.json()["detail"]
    assert spawned.commands == []
    assert client.post("/api/resume", headers=HEADERS).json() == {"halted": False}
    assert client.get("/api/state").json()["halted"] is False
    assert client.post("/api/run", headers=HEADERS).status_code == 202
    with Store(project[0].database) as store:
        assert [(e.action, e.actor) for e in store.events(CONTROL_RUN)] == [
            ("halt", "human"), ("resume", "human"),
        ]


@pytest.mark.parametrize("behaviour", ["block", "hold_lock"])
def test_stop_ends_another_processs_worker(tmp_path, behaviour):
    config = make_config(tmp_path, behaviour)
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml"))
    with Store(config.database) as store:
        owner = Runner(store, config)
        try:
            run_id = owner.trigger()
            pid = owner.worker_pid
            if behaviour == "hold_lock":
                wait_for((tmp_path / "lock.held").exists, what="the lock to be held")
            else:
                wait_for(lambda: started_calls(store, run_id), what="the model call")
            started = time.monotonic()
            response = client.post("/api/stop", headers=HEADERS)
            elapsed = time.monotonic() - started
            assert response.json() == {
                "halted": True, "stopped_run": run_id, "worker_confirmed_ended": True,
            }
            assert elapsed < 2.0, f"stop took {elapsed:.2f} s"
            wait_until_dead(pid, timeout=2.0)
            assert owner.wait() == RunState.STOPPED
        finally:
            owner.close()


def test_stop_does_not_claim_a_worker_ended_when_it_was_not_confirmed(client, monkeypatch, project):
    monkeypatch.setattr(Runner, "_kill", lambda self, run_id: False)
    with Store(project[0].database) as store:
        run_id = store.start_run()
    assert client.post("/api/stop", headers=HEADERS).json() == {
        "halted": True, "stopped_run": run_id, "worker_confirmed_ended": False,
    }


def test_a_stop_that_cannot_halt_says_so(client, monkeypatch):
    def locked(self, actor="human"):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Runner, "stop", locked)
    response = client.post("/api/stop", headers=HEADERS)
    assert response.status_code == 503 and "busy" in response.json()["detail"]


def test_run_starts_a_real_run_with_the_default_command(project, monkeypatch):
    config, path = project
    monkeypatch.delenv("PYTHONPATH", raising=False)
    processes = []
    popen = api.subprocess.Popen

    def recording(*args, **kwargs):
        processes.append(popen(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(api.subprocess, "Popen", recording)
    client = TestClient(api.create_app(config, path))
    try:
        response = client.post("/api/run", headers=HEADERS)
        assert response.status_code == 202 and response.json()["run_id"] == 1
        assert processes[0].wait(60) == 0
    finally:
        for process in processes:
            if process.poll() is None:
                client.post("/api/stop", headers=HEADERS)
                process.wait(10)
    assert [r["state"] for r in client.get("/api/runs").json()] == ["completed"]


# --- the built dashboard ---


def test_web_dist_is_served_when_present(project):
    config, path = project
    assert TestClient(api.create_app(config, path)).get("/").status_code == 404
    dist = path.parent.parent / "web" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<p>dashboard</p>", "utf-8")
    (dist / "assets" / "app.js").write_text("// app", "utf-8")
    client = TestClient(api.create_app(config, path))
    assert client.get("/").text == "<p>dashboard</p>"
    assert client.get("/assets/app.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/api/state").status_code == 200
    assert client.get("/..%2f..%2fconfig%2fwatchlist.sandbox.toml").status_code == 404
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400


# --- the commands ---


def test_serve_binds_the_loopback_address_only(project, monkeypatch):
    import uvicorn

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: calls.append((app, options)))
    path = str(project[1])
    assert cli.main(["serve", "--mode", "sandbox", "--config", path]) == 0
    assert cli.main(["serve", "--mode", "sandbox", "--config", path, "--port", "9001"]) == 0
    assert [(o["host"], o["port"]) for _, o in calls] == [
        ("127.0.0.1", 8765), ("127.0.0.1", 9001),
    ]
    assert calls[0][1]["timeout_graceful_shutdown"] > 0
    assert cli.main(["serve", "--mode", "sandbox", "--config", path, "--port", "0"]) == 2
    with pytest.raises(SystemExit):
        cli.main(["serve", "--mode", "sandbox", "--host", "0.0.0.0"])


def test_serve_bind_all_needs_the_container_flag(project, monkeypatch):
    import uvicorn

    hosts = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: hosts.append(options["host"]))
    command = ["serve", "--mode", "sandbox", "--config", str(project[1]), "--bind", "all"]
    monkeypatch.delenv("EVIDENCEPULSE_IN_CONTAINER", raising=False)
    assert cli.main(command) == 2
    assert hosts == []
    monkeypatch.setenv("EVIDENCEPULSE_IN_CONTAINER", "1")
    assert cli.main(command) == 0
    assert hosts == ["0.0.0.0"]


def test_serve_still_refuses_foreign_hosts_when_bound_to_all(project, monkeypatch):
    import uvicorn

    def run(app, **options):
        assert options["host"] == "0.0.0.0"
        client = TestClient(app)
        assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 400
        assert client.get("/api/state", headers={"Host": "localhost:8765"}).status_code == 200

    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setenv("EVIDENCEPULSE_IN_CONTAINER", "1")
    assert cli.main([
        "serve", "--mode", "sandbox", "--config", str(project[1]), "--bind", "all",
    ]) == 0


@pytest.mark.parametrize("server_error", [False, True])
def test_serve_schedule_starts_and_ends_one_scheduler(project, monkeypatch, server_error):
    import uvicorn

    events = []
    path = str(project[1])

    class SchedulerProcess:
        def poll(self):
            return None

        def terminate(self):
            events.append("terminate")

        def wait(self, timeout):
            events.append("wait")

    def spawn(command, **options):
        events.append(command)
        return SchedulerProcess()

    def run(app, **options):
        events.append("serve")
        if server_error:
            raise RuntimeError("server failed")

    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(uvicorn, "run", run)
    command = [
        "serve", "--mode", "sandbox", "--config", path, "--schedule", "120", "--delay", "1",
    ]
    if server_error:
        with pytest.raises(RuntimeError, match="server failed"):
            cli.main(command)
    else:
        assert cli.main(command) == 0
    assert events == [
        [
            sys.executable, "-m", "evidencepulse.cli", "schedule", "--mode", "sandbox",
            "--config", path, "--interval", "120.0", "--delay", "1.0",
        ],
        "serve", "terminate", "wait",
    ]


def test_serve_schedule_ends_child_on_sigterm(project, monkeypatch):
    import uvicorn

    events = []
    original_handler = signal.getsignal(signal.SIGTERM)

    class SchedulerProcess:
        def poll(self):
            return None

        def terminate(self):
            events.append("terminate")

        def wait(self, timeout):
            events.append("wait")

    def run(app, **options):
        # Uvicorn replays SIGTERM after restoring the original handler.
        replay_handler = signal.getsignal(signal.SIGTERM)
        assert callable(replay_handler)
        replay_handler(signal.SIGTERM, None)

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: SchedulerProcess())
    monkeypatch.setattr(uvicorn, "run", run)
    with pytest.raises(SystemExit) as error:
        cli.main(["serve", "--mode", "sandbox", "--config", str(project[1]), "--schedule", "120"])
    assert error.value.code == 128 + signal.SIGTERM
    assert events == ["terminate", "wait"]
    assert signal.getsignal(signal.SIGTERM) == original_handler


def test_serve_delay_needs_schedule(project, monkeypatch, capsys):
    import uvicorn

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(args))
    assert cli.main([
        "serve", "--mode", "sandbox", "--config", str(project[1]), "--delay", "1",
    ]) == 2
    assert "--schedule" in capsys.readouterr().out
    assert calls == []


def test_sandbox_ignores_a_present_api_key(project, monkeypatch):
    config, path = project
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    assert cli.main(["run-now", "--mode", "sandbox", "--config", str(path)]) == 0
    trace = config.output / "run-1" / "trace-run-1.jsonl"
    header = json.loads(trace.read_text("utf-8").splitlines()[0])
    assert header["model"] == "mock"
    assert header["synthetic"] is True


NOT_BUILT = "dashboard not built: run npm ci && npm run build in web/"


@pytest.mark.parametrize("built", [False, True])
def test_serve_says_when_the_dashboard_is_not_built(project, monkeypatch, capsys, built):
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **options: None)
    path = project[1]
    if built:
        dist = path.parent.parent / "web" / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "index.html").write_text("<!doctype html>", "utf-8")
    assert cli.main(["serve", "--mode", "sandbox", "--config", str(path)]) == 0
    said = capsys.readouterr().out.splitlines()
    assert said.count(NOT_BUILT) == (0 if built else 1)


def test_run_now_delay_slows_the_mock_and_is_in_the_trace(project, capsys):
    config, path = project
    started = time.monotonic()
    code = cli.main(["run-now", "--mode", "sandbox", "--config", str(path), "--delay", "0.3"])
    elapsed = time.monotonic() - started
    assert code == 0, capsys.readouterr().out
    trace = config.output / "run-1" / "trace-run-1.jsonl"
    records = [json.loads(line) for line in trace.read_text("utf-8").splitlines()]
    delays = [r for r in records if r.get("action") == "mock_delay"]
    assert [r["arguments"] for r in delays] == [{"seconds": 0.3}]
    calls = [r for r in records if str(r.get("action")).startswith("model_") and r["decision"] == "started"]
    assert len(calls) >= 5 and elapsed >= 0.3 * len(calls)


def test_a_delayed_run_can_be_stopped_through_the_api(project):
    config, path = project
    config = load_config(path, "sandbox", mock_delay_seconds=60.0)
    config.database.parent.mkdir(parents=True)
    client = TestClient(api.create_app(config, path))
    with Store(config.database) as store:
        owner = Runner(store, config)
        try:
            run_id = owner.trigger()
            wait_for(lambda: started_calls(store, run_id), what="the delayed model call")
            assert client.get(f"/api/runs/{run_id}").json()["current_step"] == "model_screen"
            assert client.post("/api/stop", headers=HEADERS).json()["worker_confirmed_ended"] is True
            assert owner.wait() == RunState.STOPPED
        finally:
            owner.close()


@pytest.mark.parametrize("command", ["run-now", "schedule", "serve"])
def test_delay_is_refused_in_live_mode(tmp_path, capsys, command):
    path = tmp_path / "config" / "watchlist.live.toml"
    path.parent.mkdir()
    shutil.copy(ROOT / "config" / "watchlist.live.toml", path)
    options = ["--schedule", "120"] if command == "serve" else []
    assert cli.main([command, "--mode", "live", "--config", str(path), "--delay", "1", *options]) == 2
    assert "sandbox" in capsys.readouterr().out
    assert not (tmp_path / "data").exists()
    config = make_config(tmp_path, mode="live", mock_delay_seconds=1.0)
    with Store(config.database) as store:
        with pytest.raises(ConfigError, match="sandbox"):
            Runner(store, config).trigger()


@pytest.mark.parametrize("delay", ["-1", "nan", "inf"])
def test_delay_must_be_a_usable_number(project, capsys, delay):
    config, path = project
    code = cli.main(["run-now", "--mode", "sandbox", "--config", str(path), f"--delay={delay}"])
    assert code == 2
    assert not config.database.exists()


# --- orphaned runs ---

DEAD = "0" * 32  # an owner token that no process holds the locks of


def snapshot(database):
    folder = Path(f"{database}.locks")
    with Store(database) as store:
        return (
            store.runs(),
            store.latest_events(1000),
            store.halted(),
            sorted(p.name for p in folder.glob("*")),
        )


def end_of(response):
    last = messages(response.text)[-1]
    assert last["event"] == "end"
    return json.loads(last["data"])


def test_an_orphaned_run_is_reported_and_nothing_is_written(client, project):
    database = project[0].database
    with Store(database) as store:
        run_id = store.start_run(owner=DEAD)
        store.add_event(run_id, actor="agent", action="model_screen", arguments={},
                        decision=Decision.STARTED)
    leftover = _lock_path(database, "owner", DEAD)  # a dead process leaves its file
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"")
    before = snapshot(database)
    state = client.get("/api/state").json()
    assert state["active_run"] == run_id and state["orphaned"] is True
    assert client.get(f"/api/runs/{run_id}").json()["orphaned"] is True
    assert client.get("/api/runs").json()[0]["orphaned"] is True
    started = time.monotonic()
    response = client.get(f"/api/runs/{run_id}/stream")
    assert time.monotonic() - started < 5
    assert [m.get("id") for m in messages(response.text)] == ["1", None]
    assert end_of(response) == {
        "run_id": run_id, "state": "running", "orphaned": True, "settled": False,
    }
    assert snapshot(database) == before


def test_a_run_with_a_live_owner_is_not_orphaned(client, project):
    with owned_run(project[0].database) as run_id:
        assert client.get("/api/state").json()["orphaned"] is False
        assert client.get(f"/api/runs/{run_id}").json()["orphaned"] is False
    assert client.get(f"/api/runs/{run_id}").json()["orphaned"] is True


def test_a_run_whose_processes_were_killed_is_orphaned(project):
    config, path = project
    client = TestClient(api.create_app(config, path))
    command = [sys.executable, "-m", "evidencepulse.cli", "run-now", "--mode", "sandbox",
               "--config", str(path), "--delay", "60"]
    import os

    environment = os.environ | {"PYTHONPATH": str(ROOT / "src")}
    process = subprocess.Popen(command, env=environment)
    try:
        with Store(config.database) as store:
            wait_for(lambda: store.active_run() and started_calls(store, 1), what="the run")
            pid = store.run_owner(1)[1]
        assert client.get("/api/runs/1").json()["orphaned"] is False
    finally:
        process.kill()
        process.wait(10)
    wait_until_dead(pid, timeout=10)
    wait_for(lambda: client.get("/api/runs/1").json()["orphaned"], timeout=10, what="orphan")
    assert end_of(client.get("/api/runs/1/stream"))["orphaned"] is True
    assert client.get("/api/runs/1").json()["state"] == "running"


def test_serve_recovers_an_orphaned_run_as_it_starts(project, monkeypatch):
    import uvicorn

    config, path = project
    config.database.parent.mkdir(parents=True)
    with Store(config.database) as store:
        run_id = store.start_run(owner=DEAD)
    seen = []

    def run(app, **options):
        with Store(config.database) as store:
            seen.append(store.run_state(run_id))

    monkeypatch.setattr(uvicorn, "run", run)
    assert cli.main(["serve", "--mode", "sandbox", "--config", str(path)]) == 0
    assert seen == [RunState.INTERRUPTED]


def test_a_stream_does_not_outlive_the_runs_time(project, monkeypatch):
    config, path = project
    config = replace(config, budgets=Budgets(max_seconds=0.5), grace_seconds=0.5)
    monkeypatch.setattr(api, "SETTLE_SECONDS", 0.5)
    client = TestClient(api.create_app(config, path))
    with owned_run(config.database) as run_id:
        with Store(config.database) as store:
            store.add_event(run_id, actor="agent", action="first", arguments={},
                            decision=Decision.COMPLETED)
        body = []
        thread = threading.Thread(
            target=lambda: body.append(client.get(f"/api/runs/{run_id}/stream")), daemon=True
        )
        started = time.monotonic()
        thread.start()
        thread.join(10)
        assert not thread.is_alive(), "the stream did not end"
        assert 0.8 < time.monotonic() - started < 5
    assert messages(body[0].text)[0]["id"] == "1"
    assert end_of(body[0]) == {
        "run_id": run_id, "state": "running", "orphaned": False, "settled": False,
    }


# --- the stream's limits ---


def test_at_most_16_streams_are_open_at_once(client, project):
    assert api.MAX_STREAMS == 16
    bodies, threads = [], []
    with owned_run(project[0].database) as run_id:
        url = f"/api/runs/{run_id}/stream"
        try:
            for _ in range(16):
                threads.append(threading.Thread(
                    target=lambda: bodies.append(client.get(url)), daemon=True))
                threads[-1].start()
            wait_for(lambda: client.app.state.open_streams() == 16, timeout=20, what="16 streams")
            refused = client.get(url)
            assert refused.status_code == 503 and "streams" in refused.json()["detail"]
            assert client.get("/api/state").status_code == 200
        finally:
            with Store(project[0].database) as store:
                store.finish_run(run_id, RunState.COMPLETED)
    for thread in threads:
        thread.join(30)
    assert [r.status_code for r in bodies] == [200] * 16
    assert client.app.state.open_streams() == 0
    assert client.get(url).status_code == 200


def test_unknown_runs_and_finished_streams_free_their_place(client, project):
    with Store(project[0].database) as store:
        run_id = store.start_run()
        store.finish_run(run_id, RunState.COMPLETED)
    for _ in range(20):
        assert client.get("/api/runs/99/stream").status_code == 404
        assert client.get(f"/api/runs/{run_id}/stream").status_code == 200
    assert client.app.state.open_streams() == 0


def asgi_stream(app, run_id, send):
    """One stream request made straight to the app, in this thread's event loop."""
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": f"/api/runs/{run_id}/stream", "raw_path": b"", "query_string": b"",
        "root_path": "", "headers": [(b"host", b"localhost")],
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
    }

    async def receive():
        await asyncio.sleep(3600)

    asyncio.run(app(scope, receive, send))


def test_a_client_that_goes_away_at_once_frees_its_place(client, project, monkeypatch):
    closed = []
    close = Store.close
    monkeypatch.setattr(Store, "close", lambda self: closed.append(self) or close(self))
    with owned_run(project[0].database) as run_id:
        closed.clear()

        async def gone(message):
            raise OSError("synthetic: the client is gone")

        with pytest.raises(Exception):
            asgi_stream(client.app, run_id, gone)
    assert client.app.state.open_streams() == 0
    assert len(closed) == 1


def test_the_stream_reads_off_the_event_loop(client, project, monkeypatch):
    threads = []
    events_after = Store.events_after

    def recording(self, *args):
        threads.append(threading.get_ident())
        return events_after(self, *args)

    monkeypatch.setattr(Store, "events_after", recording)
    with Store(project[0].database) as store:
        run_id = store.start_run()
        store.finish_run(run_id, RunState.COMPLETED)
    sent = []

    async def send(message):
        sent.append(message)

    asgi_stream(client.app, run_id, send)
    assert b"event: end" in b"".join(m.get("body", b"") for m in sent)
    assert threads and threading.get_ident() not in threads


# --- starting a run ---


def starting_client(project, spawn):
    return TestClient(api.create_app(*project, spawn=spawn))


def test_a_run_that_does_not_start_is_an_error(project):
    spawn = FakeSpawn(code=2)
    response = starting_client(project, spawn).post("/api/run", headers=HEADERS)
    assert response.status_code == 500
    assert "did not start" in response.json()["detail"]
    assert len(spawn.commands) == 1


def test_a_run_refused_by_a_stop_in_between_is_409(project):
    def spawn(command):
        with Store(project[0].database) as store:
            store.halt(actor="human")
        return Child(2)

    response = starting_client(project, spawn).post("/api/run", headers=HEADERS)
    assert response.status_code == 409
    assert "did not start" in response.json()["detail"]
    assert "halted" in response.json()["detail"]


def test_a_slow_start_blocks_a_second_one(project, monkeypatch):
    monkeypatch.setattr(api, "START_SECONDS", 0.3)
    spawn = FakeSpawn(code=None)
    client = starting_client(project, spawn)
    started = time.monotonic()
    response = client.post("/api/run", headers=HEADERS)
    assert 0.3 <= time.monotonic() - started < 3
    assert response.status_code == 202
    assert response.json() == {"requested": True, "mode": "sandbox", "run_id": None}
    second = client.post("/api/run", headers=HEADERS)
    assert second.status_code == 409 and "starting" in second.json()["detail"]
    assert len(spawn.commands) == 1
    spawn.children[0].code = 2  # it gave up
    spawn.database = project[0].database
    assert client.post("/api/run", headers=HEADERS).json()["run_id"] == 1


def test_the_run_is_reported_once_it_appears(project):
    spawn = FakeSpawn(code=None)
    client = starting_client(project, spawn)

    def later():
        wait_for(lambda: spawn.children, what="the spawn")
        time.sleep(0.4)
        with Store(project[0].database) as store:
            store.start_run()

    thread = threading.Thread(target=later)
    thread.start()
    response = client.post("/api/run", headers=HEADERS)
    thread.join()
    assert response.status_code == 202 and response.json()["run_id"] == 1


def test_concurrent_posts_spawn_one_command(project, monkeypatch):
    monkeypatch.setattr(api, "START_SECONDS", 0.3)
    spawn = FakeSpawn(code=None)

    def slow(command):
        time.sleep(0.2)
        return spawn(command)

    client = starting_client(project, slow)
    Store(project[0].database).close()  # as `serve` does before it takes requests
    found = []
    threads = [
        threading.Thread(
            target=lambda: found.append(client.post("/api/run", headers=HEADERS).status_code))
        for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert sorted(found) == [202] + [409] * 5
    assert len(spawn.commands) == 1


def test_live_mode_without_a_key_is_refused_before_anything_starts(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    config = make_config(tmp_path, mode="live", model_factory=None,
                         env_file=tmp_path / ".env")
    spawn = FakeSpawn()
    client = TestClient(api.create_app(config, tmp_path / "config" / "x.toml", spawn=spawn))
    response = client.post("/api/run", headers=HEADERS)
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "ANTHROPIC_API_KEY" in detail and str(tmp_path) not in detail
    assert spawn.commands == []


@pytest.mark.parametrize("problem", ["recordings", "claim"])
def test_a_configuration_problem_is_refused_before_anything_starts(project, problem):
    config, path = project
    spawn = FakeSpawn()
    if problem == "recordings":
        config = replace(config, recordings=path.parent / "missing")
    else:
        config.database.parent.mkdir(parents=True)
        with Store(config.database) as store:
            store.add_claim(config.claims[0].model_copy(update={"wording": "SYNTHETIC other"}))
    client = TestClient(api.create_app(config, path, spawn=spawn))
    response = client.post("/api/run", headers=HEADERS)
    assert response.status_code == 400
    assert str(path.parent.parent) not in response.json()["detail"]
    assert spawn.commands == []


# --- the mock delay ---


@pytest.mark.parametrize("left, slept", [(0.25, [0.25]), (600.0, [60.0]), (0.0, []), (-1.0, [])])
def test_the_mock_delay_never_exceeds_the_time_left(tmp_path, monkeypatch, left, slept):
    from evidencepulse import model as model_module
    from evidencepulse.domain import ModelRecordingMissing

    naps = []
    monkeypatch.setattr(model_module.time, "sleep", naps.append)
    made = RecordedModel(tmp_path, delay_seconds=60.0)
    made.max_seconds = left
    with pytest.raises(ModelRecordingMissing):
        made.screen("SYNTHETIC", [CLAIM])
    assert naps == slept


# --- a stop is never kept waiting ---


def call_in_thread(function, results):
    thread = threading.Thread(target=lambda: results.append(function()), daemon=True)
    thread.start()
    return thread


def noting_entry(monkeypatch, name):
    """An event set when this Runner method is entered; the method still runs."""
    entered = threading.Event()
    method = getattr(Runner, name)

    def noting(self, *args, **kwargs):
        entered.set()
        return method(self, *args, **kwargs)

    monkeypatch.setattr(Runner, name, noting)
    return entered


def test_a_run_request_waiting_for_the_database_delays_no_one(project, monkeypatch):
    config, path = project
    config.database.parent.mkdir(parents=True)
    with Store(config.database) as store:
        run_id = store.start_run(owner=DEAD)  # recover() will have to write
    recovering = noting_entry(monkeypatch, "recover")
    stopping = noting_entry(monkeypatch, "stop")
    app = api.create_app(config, path, spawn=FakeSpawn())
    writer = sqlite3.connect(config.database, isolation_level=None)
    runs, reads, stops, others, threads = [], [], [], [], []
    # One client, one event loop and one shared thread pool, as in a server.
    with TestClient(app) as client:
        writer.execute("BEGIN IMMEDIATE")
        try:
            threads.append(call_in_thread(
                lambda: client.post("/api/run", headers=HEADERS), runs))
            assert recovering.wait(5)
            time.sleep(0.2)  # it is now waiting for the write lock
            gets = [
                call_in_thread(lambda: client.get(f"/api/runs/{run_id}"), reads)
                for _ in range(45)
            ]
            posts = [
                call_in_thread(lambda: client.post("/api/run", headers=HEADERS), others)
                for _ in range(45)
            ]
            threads += gets + posts
            time.sleep(0.2)
            threads.append(call_in_thread(
                lambda: client.post("/api/stop", headers=HEADERS), stops))
            assert stopping.wait(1.5), "the stop was not entered"
            for thread in gets + posts:
                thread.join(8)
            assert [r.status_code for r in reads] == [200] * 45
            assert [r.status_code for r in others] == [409] * 45
            assert runs == []  # still waiting, and in no one's way
        finally:
            writer.execute("ROLLBACK")
            writer.close()
            for thread in threads:
                thread.join(40)
    assert stops[0].status_code == 200 and stops[0].json()["halted"] is True


@pytest.mark.parametrize("locked", [False, True])
def test_a_stop_does_not_wait_for_the_shared_thread_pool(project, monkeypatch, locked):
    release = threading.Event()
    waiting = []
    latest_events = Store.latest_events

    def slow(self, limit):
        waiting.append(None)
        release.wait(20)
        return latest_events(self, limit)

    monkeypatch.setattr(Store, "latest_events", slow)
    if locked:  # the answer to a failed stop must not need the pool either

        def stop(self, actor="human"):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(Runner, "stop", stop)
    reads, stops, threads = [], [], []
    with TestClient(api.create_app(*project)) as client:
        Store(project[0].database).close()  # as `serve` does before it takes requests
        try:
            threads = [
                call_in_thread(lambda: client.get("/api/audit"), reads) for _ in range(45)
            ]
            wait_for(lambda: len(waiting) >= 40, timeout=10, what="a full thread pool")
            stopper = call_in_thread(
                lambda: client.post("/api/stop", headers=HEADERS), stops)
            stopper.join(3)
            assert not stopper.is_alive(), "the stop waited for the pool"
            assert reads == []
        finally:
            release.set()
            for thread in threads:
                thread.join(20)
    assert stops[0].status_code == (503 if locked else 200)


def test_a_retracted_paper_stays_shown_as_retracted(client, project):
    config = project[0]
    with Store(config.database) as store:
        run_id = store.start_run()
        paper_id = store.add_paper(
            Paper(content_hash="synthetic", title="SYNTHETIC", text="SYNTHETIC",
                  source="drop:a.txt", verified=False, synthetic=True)
        )
        store.log_paper(paper_id, run_id, "retracted", "sandbox notice unstated")
        store.log_paper(paper_id, run_id, "merged", "seen again")
    assert [p["status"] for p in client.get("/api/papers").json()] == ["retracted"]


def test_a_correction_does_not_hide_what_a_run_decided_about_a_paper(client, project):
    config = project[0]
    with Store(config.database) as store:
        run_id = store.start_run()
        paper_id = store.add_paper(
            Paper(content_hash="synthetic", title="SYNTHETIC", text="SYNTHETIC",
                  source="drop:a.txt", verified=False, synthetic=True)
        )
        store.log_paper(paper_id, run_id, "quarantined", "synthetic reason")
        store.log_paper(paper_id, run_id, "corrected", "correction notice: unstated")
    assert [p["status"] for p in client.get("/api/papers").json()] == ["quarantined"]
