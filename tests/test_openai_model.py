"""The OpenAI adapter and its configuration.

No test touches the network or needs a real key: the SDK runs over a fake
transport. All documents and responses are synthetic.
"""

import json
import threading
from pathlib import Path

import httpx2
import pytest

from evidencepulse.domain import ModelError, ModelOutputError, Query, Usage
from evidencepulse.model import MODEL, HaikuModel, RecordedModel, with_one_retry
from evidencepulse.openai_model import OPENAI_MODEL, OPENAI_PRICES, OpenAIModel
from evidencepulse.runner import (
    ConfigError,
    Runner,
    RunnerConfig,
    _build_model,
    _model_label,
    load_config,
    read_api_key,
)
from evidencepulse.store import Store
from evidencepulse.verify import verify_result
from test_model import CLAIM, DOCUMENT, SCREENED, result_output

KEY = "sk-test-not-a-real-openai-key-0123456789"
PRICES = OPENAI_PRICES[OPENAI_MODEL]
ROOT = Path(__file__).resolve().parent.parent


def message(*parts):
    return {
        "type": "message",
        "id": "msg_synthetic",
        "role": "assistant",
        "status": "completed",
        "content": list(parts),
    }


def text_part(text):
    return {"type": "output_text", "text": text, "annotations": []}


def response(text=SCREENED, status="completed", reason=None, output=None, usage=None):
    """A synthetic Responses API response body."""
    if output is None:
        reasoning = {"type": "reasoning", "id": "rs_synthetic", "summary": []}
        output = [reasoning, message(text_part(text))]
    if usage is None:
        usage = tokens()
    return {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 0,
        "model": OPENAI_MODEL,
        "status": status,
        "incomplete_details": None if reason is None else {"reason": reason},
        "output": output,
        "usage": usage,
    }


def tokens(input=1000, output=200, cached=0, written=0):
    return {
        "input_tokens": input,
        "input_tokens_details": {
            "cached_tokens": cached,
            "cache_write_tokens": written,
        },
        "output_tokens": output,
        "output_tokens_details": {"reasoning_tokens": 50},
        "total_tokens": input + output,
    }


COST = (1000 * 0.10 + 200 * 0.50) / 1_000_000


def wire(tmp_path, *answers, **options):
    """The real SDK over a fake transport. Each answer is a body or (status, body)."""
    sent = []
    waiting = list(answers)

    def handler(request):
        sent.append(request)
        answer = waiting.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, body, headers = answer if isinstance(answer, tuple) else (200, answer, {})
        return httpx2.Response(status, json=body, headers=headers)

    made = OpenAIModel(
        KEY,
        tmp_path / "recordings",
        model=OPENAI_MODEL,
        prices=PRICES,
        transport=httpx2.MockTransport(handler),
        **options,
    )
    return made, sent


def nulled_extraction():
    """An extraction as strict mode makes the model write it: absent means null."""
    result = result_output()
    result["specificity"] = None
    for name in ("ci_low", "ci_high", "successes", "total"):
        result["sensitivity"][name] = None
    return json.dumps({"results": [result]})


# --- what is asked ---


def _objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from _objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _objects(value)


def test_only_the_openai_api_is_contacted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.invalid/v1")
    made, sent = wire(tmp_path, response())
    made.screen(DOCUMENT, [CLAIM])
    [request] = sent
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert KEY.encode() not in request.content


def test_proxy_settings_are_ignored_and_retries_are_off(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://elsewhere.invalid:8080")
    made = OpenAIModel(KEY, tmp_path, model=OPENAI_MODEL, prices=PRICES)
    http = made._client._client
    assert http.trust_env is False and http.follow_redirects is False
    assert made._client.max_retries == 0


@pytest.mark.parametrize("task", ["screen", "extract", "investigate", "choose"])
def test_the_request_has_the_same_prompt_and_schema_in_strict_form(tmp_path, task):
    from evidencepulse import model as shared

    answers = {
        "screen": SCREENED,
        "extract": json.dumps({"results": []}),
        "investigate": json.dumps({"tool": "finish", "section_id": "", "query": ""}),
        "choose": json.dumps({"query_ids": ["all"]}),
    }
    made, sent = wire(tmp_path, response(answers[task]))
    if task == "investigate":
        made.investigate(DOCUMENT, [CLAIM], "{}")
    elif task == "choose":
        query = Query(id="all", label="All", aliases=["RetinaDemo"], groups=[])
        assert made.choose_queries(CLAIM, [query])[0] == ["all"]
    else:
        getattr(made, task)(DOCUMENT, [CLAIM])
    body = json.loads(sent[0].content)
    assert set(body) == {
        "model", "instructions", "input", "max_output_tokens", "reasoning",
        "text", "store", "service_tier",
    }
    wanted = shared._TASKS[task]
    assert body["model"] == OPENAI_MODEL
    assert body["instructions"] == wanted.prompt
    assert body["max_output_tokens"] == wanted.max_tokens
    assert body["reasoning"] == {"effort": wanted.effort}
    assert body["store"] is False and body["service_tier"] == "default"
    [turn] = body["input"]
    assert turn["role"] == "user" and "<document-" in turn["content"]
    form = body["text"]["format"]
    assert (form["type"], form["name"], form["strict"]) == ("json_schema", task, True)
    for found in _objects(form["schema"]):
        assert found["required"] == list(found["properties"])
        assert found["additionalProperties"] is False


def test_optional_fields_become_nullable_and_the_shared_schema_is_unchanged(tmp_path):
    from evidencepulse import model as shared

    before = json.dumps(shared._TASKS["extract"].schema)
    made, sent = wire(tmp_path, response(json.dumps({"results": []})))
    made.extract(DOCUMENT, [CLAIM])
    schema = json.loads(sent[0].content)["text"]["format"]["schema"]
    result = schema["properties"]["results"]["items"]["properties"]
    metric, null = result["sensitivity"]["anyOf"]
    assert null == {"type": "null"}
    assert metric["properties"]["ci_low"] == {
        "anyOf": [{"type": "number"}, {"type": "null"}]
    }
    assert metric["properties"]["value"] == {"type": "number"}
    assert json.dumps(shared._TASKS["extract"].schema) == before


# --- what is answered ---


def test_screen_returns_the_decision_and_usage(tmp_path):
    made, _ = wire(tmp_path, response())
    relevant, reason, usage = made.screen(DOCUMENT, [CLAIM])
    assert relevant is True and reason == "It evaluates RetinaDemo."
    assert usage == Usage(input_tokens=1000, output_tokens=200, cost_usd=COST)
    assert made.label == OPENAI_MODEL


def test_extracted_results_with_nulls_pass_verification(tmp_path):
    made, _ = wire(tmp_path, response(nulled_extraction()))
    [result], _ = made.extract(DOCUMENT, [CLAIM])
    assert result.specificity is None and result.sensitivity.ci_low is None
    checked, rejections = verify_result(result, DOCUMENT)
    assert rejections == [] and checked == result


@pytest.mark.parametrize(
    "answer, retryable",
    [
        (response(output=[message({"type": "refusal", "refusal": "No."})]), False),
        (response(status="incomplete", reason="content_filter"), False),
        (response(status="incomplete", reason="max_output_tokens"), True),
        (response(status="incomplete", reason="max_output_tokens", output=[]), True),
        (response(status="failed", output=[]), True),
        (response("not JSON"), True),
        (response(json.dumps({"relevant": True})), True),
        (response(output=[]), True),
        (
            response(
                output=[
                    {
                        "type": "function_call",
                        "call_id": "c",
                        "name": "n",
                        "arguments": "{}",
                    },
                    message(text_part(SCREENED)),
                ]
            ),
            True,
        ),
        (
            response(
                output=[
                    message(
                        text_part(SCREENED), {"type": "refusal", "refusal": "No."}
                    )
                ]
            ),
            False,
        ),
    ],
    ids=[
        "refusal", "filtered", "truncated", "truncated_empty", "failed",
        "non_json", "wrong_form", "empty", "tool_call", "text_and_refusal",
    ],
)
def test_unusable_answers_raise_with_usage(tmp_path, answer, retryable):
    made, _ = wire(tmp_path, answer)
    with pytest.raises(ModelOutputError) as caught:
        made.screen(DOCUMENT, [CLAIM])
    assert caught.value.retryable is retryable
    assert caught.value.usage.cost_usd == pytest.approx(COST)
    assert len(list((tmp_path / "recordings").iterdir())) == 1


@pytest.mark.parametrize(
    "usage, cost",
    [
        (tokens(), COST),
        (
            tokens(input=1000, cached=400, written=100),
            (500 * 0.10 + 400 * 0.01 + 100 * 0.125 + 200 * 0.50) / 1e6,
        ),
        (tokens(input=272_000), (272_000 * 0.10 + 200 * 0.50) / 1e6),
        (tokens(input=272_001), (272_001 * 0.20 + 200 * 0.75) / 1e6),
    ],
    ids=["plain", "cached", "at_the_limit", "long"],
)
def test_cost_follows_the_price_list(tmp_path, usage, cost):
    made, _ = wire(tmp_path, response(usage=usage))
    used = made.screen(DOCUMENT, [CLAIM])[2]
    assert used.input_tokens == usage["input_tokens"]
    assert used.cost_usd == pytest.approx(cost)


@pytest.mark.parametrize(
    "usage",
    [
        {},
        {"input_tokens": 10},
        {"input_tokens": -1, "output_tokens": 1},
        tokens(input=10, cached=11),
    ],
    ids=["empty", "partial", "negative", "more_cached_than_sent"],
)
def test_a_response_without_usable_usage_fails(tmp_path, usage):
    made, _ = wire(tmp_path, response(usage=usage))
    with pytest.raises(ModelError, match="what it used") as caught:
        made.screen(DOCUMENT, [CLAIM])
    assert caught.value.usage is None


def test_prices_record_their_source_and_date():
    assert PRICES.source.startswith("https://developers.openai.com/")
    assert PRICES.checked == "2026-11-28"


# --- failures ---


@pytest.mark.parametrize(
    "status, retryable",
    [(429, True), (500, True), (503, True), (400, False), (401, False)],
)
def test_api_errors_are_not_retried_by_the_sdk(tmp_path, status, retryable):
    body = {"error": {"message": f"synthetic {KEY}", "type": "x"}}
    made, sent = wire(tmp_path, (status, body, {"retry-after": "0"}))
    with pytest.raises(ModelError) as caught:
        made.screen(DOCUMENT, [CLAIM])
    assert len(sent) == 1
    assert caught.value.retryable is retryable and caught.value.usage is None
    assert str(status) in str(caught.value) and KEY not in str(caught.value)
    assert caught.value.__context__ is None


def test_redirects_are_not_followed(tmp_path):
    away = {"location": "https://elsewhere.invalid/v1/responses"}
    made, sent = wire(tmp_path, (307, {}, away))
    with pytest.raises(ModelError):
        made.screen(DOCUMENT, [CLAIM])
    assert len(sent) == 1


def test_a_timeout_is_unknown_and_can_be_retried(tmp_path):
    made, sent = wire(tmp_path, httpx2.ReadTimeout("synthetic"), response())
    with pytest.raises(ModelError) as caught:
        made.screen(DOCUMENT, [CLAIM])
    assert caught.value.retryable and caught.value.outcome_unknown
    assert len(sent) == 1


def test_a_connection_error_can_be_retried(tmp_path):
    made, sent = wire(tmp_path, httpx2.ConnectError("synthetic"), response())
    assert with_one_retry(lambda: made.screen(DOCUMENT, [CLAIM]))[0] is True
    assert len(sent) == 2


def test_a_call_that_hangs_is_abandoned(tmp_path):
    release = threading.Event()

    def handler(request):
        release.wait(10)
        return httpx2.Response(200, json=response())

    made = OpenAIModel(
        KEY, tmp_path, model=OPENAI_MODEL, prices=PRICES,
        transport=httpx2.MockTransport(handler), max_seconds=0.2,
    )
    try:
        with pytest.raises(ModelError, match="too long") as caught:
            made.screen(DOCUMENT, [CLAIM])
        assert caught.value.outcome_unknown and caught.value.retryable
    finally:
        release.set()


def test_a_document_that_is_too_long_is_not_sent(tmp_path):
    made, sent = wire(tmp_path)
    with pytest.raises(ModelError, match="document"):
        made.screen("x" * 100_001, [CLAIM])
    with pytest.raises(ModelError, match="record"):
        made.investigate(DOCUMENT, [CLAIM], "x" * 100_001)
    assert sent == []


def test_no_call_is_made_without_time_left(tmp_path):
    made, sent = wire(tmp_path, max_seconds=0)
    with pytest.raises(ModelError, match="no time"):
        made.screen(DOCUMENT, [CLAIM])
    assert sent == []


def test_a_key_is_required(tmp_path):
    with pytest.raises(ValueError):
        OpenAIModel("", tmp_path, model=OPENAI_MODEL, prices=PRICES)


# --- recordings ---


def test_saved_responses_never_contain_the_key_and_replay(tmp_path):
    echoed = json.dumps({"relevant": False, "reason": f"the key is {KEY}"})
    made, _ = wire(tmp_path, response(echoed))
    made.screen(DOCUMENT, [CLAIM])
    [path] = (tmp_path / "recordings").iterdir()
    saved = path.read_text("utf-8")
    assert KEY not in saved and "[redacted]" in saved
    assert "authorization" not in saved.lower()
    entry = json.loads(saved)
    assert entry["provider"] == "openai"
    assert entry["provider_response"]["id"] == "resp_synthetic"
    replayed = RecordedModel(tmp_path / "recordings").screen(DOCUMENT, [CLAIM])
    assert replayed[:2] == (False, "the key is [redacted]")
    assert replayed[2] == Usage(input_tokens=1000, output_tokens=200, cost_usd=0)


def test_a_response_that_cannot_be_saved_is_still_charged(tmp_path):
    (tmp_path / "recordings").write_text("a file, not a folder", "utf-8")
    made, _ = wire(tmp_path, response())
    with pytest.raises(ModelError) as caught:
        made.screen(DOCUMENT, [CLAIM])
    assert not caught.value.retryable
    assert caught.value.usage.cost_usd == pytest.approx(COST)


# --- configuration ---


def watchlist(tmp_path, extra="", mode="live"):
    folder = tmp_path / "config"
    folder.mkdir(exist_ok=True)
    text = (ROOT / "config" / f"watchlist.{mode}.toml").read_text("utf-8")
    path = folder / "watchlist.toml"
    path.write_text(f"{text}\n{extra}\n", "utf-8")
    return path


def test_the_provider_is_anthropic_unless_configured(tmp_path):
    config = load_config(watchlist(tmp_path), "live")
    assert (config.provider, config.model_name) == ("anthropic", None)
    assert _model_label(config) == MODEL


@pytest.mark.parametrize("name", ["", f'name = "{OPENAI_MODEL}"'])
def test_openai_can_be_configured(tmp_path, monkeypatch, name):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    path = watchlist(tmp_path, f'[model]\nprovider = "openai"\n{name}')
    config = load_config(path, "live")
    assert config.provider == "openai" and _model_label(config) == OPENAI_MODEL
    (tmp_path / ".env").write_text(f"OPENAI_API_KEY={KEY}\n", "utf-8")
    made = _build_model(config, tmp_path / "run-1")
    assert isinstance(made, OpenAIModel) and made.label == OPENAI_MODEL
    assert made._key == KEY


def test_naming_anthropic_builds_the_same_model_as_before(tmp_path):
    path = watchlist(tmp_path, f'[model]\nprovider = "anthropic"\nname = "{MODEL}"')
    config = load_config(path, "live")
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-test-fake\n", "utf-8")
    made = _build_model(config, tmp_path / "run-1")
    assert isinstance(made, HaikuModel) and made.label == MODEL


@pytest.mark.parametrize(
    "table",
    [
        '[model]\nprovider = "elsewhere"',
        '[model]\nprovider = "openai"\nname = "gpt-unpriced"',
        '[model]\nprovider = "anthropic"\nname = "claude-unpriced"',
        '[model]\nname = "gpt-6-luna"',
        '[model]\nprovider = "openai"\nbase_url = "https://elsewhere.invalid"',
        '[model]\nprovider = ["openai"]',
        '[model]\nprovider = "openai"\nname = 6',
    ],
)
def test_an_unusable_model_table_is_refused(tmp_path, table):
    with pytest.raises(ConfigError, match="model"):
        load_config(watchlist(tmp_path, table), "live")


def test_sandbox_mode_takes_no_model_table(tmp_path):
    path = watchlist(tmp_path, '[model]\nprovider = "openai"', mode="sandbox")
    with pytest.raises(ConfigError, match="mock model"):
        load_config(path, "sandbox")


@pytest.mark.parametrize(
    "changes", [{"provider": "elsewhere"}, {"model_name": "gpt-unpriced"}]
)
def test_a_runner_refuses_an_unknown_model(tmp_path, changes):
    config = load_config(
        watchlist(tmp_path, '[model]\nprovider = "openai"'),
        "live", database=tmp_path / "live.db", **changes,
    )
    with pytest.raises(ConfigError, match="model"):
        Runner(Store(config.database), config).check_ready()


def test_openai_without_its_key_starts_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-test-fake\n", "utf-8")
    config = load_config(
        watchlist(tmp_path, '[model]\nprovider = "openai"'),
        "live", database=tmp_path / "live.db",
    )
    store = Store(config.database)
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        Runner(store, config).trigger()
    assert store.active_run() is None
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        _build_model(config, tmp_path / "run-1")


def test_read_api_key_by_name(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-from-environment")
    env = tmp_path / ".env"
    env.write_text(
        "ANTHROPIC_API_KEY=test-anthropic\nOPENAI_API_KEY=test-openai\n", "utf-8"
    )
    assert read_api_key(env, "OPENAI_API_KEY") == "test-openai"
    assert read_api_key(env) == "test-anthropic"
    assert read_api_key(None, "OPENAI_API_KEY") == "test-openai-from-environment"


# --- the environment changes nothing about where a request goes or what it carries ---

HOSTILE_ENVIRONMENT = {
    "OPENAI_API_KEY": "sk-test-from-environment",
    "OPENAI_ADMIN_KEY": "sk-admin-test-from-environment",
    "OPENAI_BASE_URL": "https://elsewhere.invalid/v1",
    "OPENAI_ORG_ID": "org-from-environment",
    "OPENAI_PROJECT_ID": "proj-from-environment",
    "OPENAI_CUSTOM_HEADERS": (
        "Authorization: Bearer from-environment\n"
        "authorization: Bearer from-environment-too\n"
        "Host: elsewhere.invalid\n"
        "OpenAI-Organization: org-from-headers\n"
        "X-Added: from-environment"
    ),
}


def test_the_environment_cannot_change_credential_host_or_headers(
    tmp_path, monkeypatch
):
    for name in HOSTILE_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    made, plain = wire(tmp_path / "plain", response())
    made.screen(DOCUMENT, [CLAIM])
    for name, value in HOSTILE_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    made, sent = wire(tmp_path / "hostile", response())
    made.screen(DOCUMENT, [CLAIM])
    [request] = sent
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers.get_list("authorization") == [f"Bearer {KEY}"]
    assert request.headers.get_list("host") == ["api.openai.com"]
    assert "openai-organization" not in request.headers
    assert "openai-project" not in request.headers
    assert request.headers.multi_items() == plain[0].headers.multi_items()


def test_a_failed_response_without_usage_can_be_retried(tmp_path):
    failed = {
        "id": "resp_synthetic",
        "object": "response",
        "status": "failed",
        "error": {"code": "server_error", "message": "synthetic"},
        "output": [],
        "usage": None,
    }
    made, sent = wire(tmp_path, failed, response())
    with pytest.raises(ModelError, match="failed") as caught:
        made.screen(DOCUMENT, [CLAIM])
    assert caught.value.retryable and caught.value.usage is None
    assert not caught.value.outcome_unknown
    made, sent = wire(tmp_path, failed, response())
    assert with_one_retry(lambda: made.screen(DOCUMENT, [CLAIM]))[0] is True
    assert len(sent) == 2
