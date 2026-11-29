"""The OpenAI adapter: the same tasks as Claude Haiku, over the Responses API.

The prompts, the output schemas and the checks on an answer are those of
`evidencepulse.model`. Only the request and the shape of the response differ.
A response is turned into the shape `model` reads, so that one set of checks
applies and a recording replays with `RecordedModel`.

It has been run against a fake transport only, never against the live service.
"""

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openai
from pydantic import BaseModel

from evidencepulse.domain import Claim, Count, ModelError, Usage
from evidencepulse.intake import content_hash
from evidencepulse.model import (
    MAX_DOCUMENT_CHARS,
    RECORDINGS,
    TIMEOUT_SECONDS,
    Prices,
    Rates,
    _message,
    _ModelBase,
    _recording,
    _TASKS,
)

OPENAI_MODEL = "gpt-6-luna"
API_URL = "https://api.openai.com/v1"  # the only address the key is sent to

# Standard processing, US dollars per million tokens. Read on 2026-11-28 from the
# source below and from https://developers.openai.com/api/docs/pricing. Cache
# writes are the 30-minute kind, the default. Prompts over 272K input tokens cost
# twice for input and cache and 1.5 times for output. The 10% regional premium
# does not apply: only the global address is used.
OPENAI_PRICES = {
    OPENAI_MODEL: Prices(
        source="https://developers.openai.com/api/docs/models/gpt-6-luna",
        checked="2026-11-28",
        short=Rates(input=0.10, output=0.50, cache_write=0.125, cache_read=0.01),
        long=Rates(input=0.20, output=0.75, cache_write=0.25, cache_read=0.02),
        long_over=272_000,
        us_only_multiplier=1.0,
    )
}


class _Details(BaseModel):
    cached_tokens: Count | None = None
    cache_write_tokens: Count | None = None


class _Counts(BaseModel):
    """The token counts in a response. Other fields are ignored."""

    input_tokens: Count  # the whole prompt, cached parts included
    output_tokens: Count  # reasoning included
    input_tokens_details: _Details | None = None


def _strict(schema: dict) -> dict:
    """The schema as strict mode takes it: every field required.

    A field that may be left out may be null instead, which the checks on an
    answer read the same way. The given schema is not changed.
    """
    changed = dict(schema)
    if "items" in changed:
        changed["items"] = _strict(changed["items"])
    if "properties" in changed:
        required = changed["required"]
        properties = {}
        for name, inner in changed["properties"].items():
            inner = _strict(inner)
            if name not in required:
                inner = {"anyOf": [inner, {"type": "null"}]}
            properties[name] = inner
        changed["properties"] = properties
        changed["required"] = list(properties)
    return changed


def _usage(response: dict, prices: Prices) -> tuple[dict, Usage]:
    """What a response says it used: the counts as `model` names them, and priced.

    ValueError if the response does not say.
    """
    counts = _Counts.model_validate(response.get("usage"))
    details = counts.input_tokens_details or _Details()
    read = details.cached_tokens or 0
    written = details.cache_write_tokens or 0
    uncached = counts.input_tokens - read - written
    if uncached < 0:
        raise ValueError("more tokens cached than sent")
    rates = prices.long if counts.input_tokens > prices.long_over else prices.short
    cost = (
        uncached * rates.input
        + written * rates.cache_write
        + read * rates.cache_read
        + counts.output_tokens * rates.output
    ) / 1_000_000
    named = {
        "input_tokens": uncached,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": read,
        "output_tokens": counts.output_tokens,
    }
    return named, Usage(
        input_tokens=counts.input_tokens,
        output_tokens=counts.output_tokens,
        cost_usd=cost,
    )


def _items(value: Any) -> list[dict]:
    """The objects in a list. Anything else counts as an unknown object."""
    if not isinstance(value, list):
        return []
    return [item if isinstance(item, dict) else {} for item in value]


def _outcome(response: dict) -> tuple[str | None, list[dict]]:
    """How the response ended and what it holds, as `model` names them.

    Only a completed response with no refusal ends "end_turn". A content filter
    counts as a refusal: both are decisions about this input.
    """
    content: list[dict] = []
    refused = False
    for item in _items(response.get("output")):
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message":
            content.append({"type": "unexpected"})
            continue
        for part in _items(item.get("content")):
            if part.get("type") == "output_text":
                content.append({"type": "text", "text": part.get("text")})
            elif part.get("type") == "refusal":
                refused = True
            else:
                content.append({"type": "unexpected"})
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    status = response.get("status")
    if refused or reason == "content_filter":
        return "refusal", content
    if status == "completed":
        return "end_turn", content
    if status == "incomplete" and reason == "max_output_tokens":
        return "max_tokens", content
    return None, content


class OpenAIModel(_ModelBase):
    """An OpenAI model over the Responses API. Every response is saved for replay.

    As with HaikuModel, the SDK's own retries are off, `max_seconds` only
    shortens the time one request may take, and a failed request raises
    ModelError with no usage. The service is asked not to store the response.
    """

    def __init__(
        self,
        api_key: str,
        recordings: str | Path = RECORDINGS,
        *,
        model: str,
        prices: Prices,
        max_seconds: float = TIMEOUT_SECONDS,
        transport: Any = None,
    ):
        """The SDK's network `transport` can be replaced."""
        if not api_key:
            # Without one the SDK would look for credentials of its own.
            raise ValueError("an API key is needed")
        self.label = model
        self._key = api_key
        self._folder = Path(recordings)
        self.max_seconds = max_seconds
        self._prices = prices
        options = {} if transport is None else {"transport": transport}
        self._client = openai.OpenAI(
            api_key=api_key,
            base_url=API_URL,
            max_retries=0,
            http_client=openai.DefaultHttpxClient(
                follow_redirects=False, trust_env=False, **options
            ),
        )
        # The SDK takes these from the environment, and its custom headers would
        # replace the key and the host. None of them is used.
        self._client.organization = None
        self._client.project = None
        self._client._custom_headers = {}

    def _respond(
        self, task: str, text: str, claims: list[Claim], transcript: str = ""
    ) -> tuple[dict, Usage]:
        if len(text) > MAX_DOCUMENT_CHARS:
            raise ModelError(f"the document is over {MAX_DOCUMENT_CHARS} characters")
        if len(transcript) > MAX_DOCUMENT_CHARS:
            raise ModelError(f"the record is over {MAX_DOCUMENT_CHARS} characters")
        if not self.max_seconds > 0:
            raise ModelError("no time is left for a model call")
        wanted = _TASKS[task]
        received = self._send(
            model=self.label,
            instructions=wanted.prompt,
            input=[{"role": "user", "content": _message(text, claims, transcript)}],
            max_output_tokens=wanted.max_tokens,
            reasoning={"effort": wanted.effort},
            text={
                "format": {
                    "type": "json_schema",
                    "name": task,
                    "strict": True,
                    "schema": _strict(wanted.schema),
                }
            },
            store=False,
            service_tier="default",  # the tier the prices are for
            timeout=min(TIMEOUT_SECONDS, self.max_seconds),
        )
        try:
            counts, usage = _usage(received, self._prices)
        except ValueError:
            if received.get("status") == "failed":
                raise ModelError(
                    "the model service reported a failed response", retryable=True
                ) from None
            raise ModelError("the response does not say what it used") from None
        stop, content = _outcome(received)
        response = {"stop_reason": stop, "content": content, "usage": counts}
        try:
            self._save(task, content_hash(text), response, received)
        except OSError as error:
            raise ModelError(
                f"the response could not be saved: {type(error).__name__}",
                usage=usage,
            ) from None
        return response, usage

    def _send(self, **request: Any) -> dict:
        """One request, abandoned if it outlasts its timeout.

        The SDK's timeout limits each network step, not the whole request.
        """
        outcome: list = []
        finished = threading.Event()

        def work():
            try:
                outcome.append(self._client.responses.create(**request))
            except BaseException as error:  # handed to the waiting caller
                outcome.append(error)
            finally:
                finished.set()

        threading.Thread(target=work, daemon=True).start()
        too_long = "the model call took too long"
        if not finished.wait(request["timeout"]):
            raise ModelError(too_long, retryable=True, outcome_unknown=True)
        [answer] = outcome
        # No error is chained: SDK errors hold the request and its headers.
        if isinstance(answer, openai.APITimeoutError):
            raise ModelError(too_long, retryable=True, outcome_unknown=True)
        if isinstance(answer, openai.APIConnectionError):
            raise ModelError("the model could not be reached", retryable=True)
        if isinstance(answer, openai.APIStatusError):
            status = answer.status_code
            raise ModelError(
                f"the model call failed with status {status}",
                retryable=status in (408, 409, 429) or status >= 500,
            )
        if isinstance(answer, (openai.OpenAIError, ValueError)):
            raise ModelError(f"the model call failed: {type(answer).__name__}")
        if isinstance(answer, BaseException):
            raise answer
        if not isinstance(answer, BaseModel):
            raise ModelError("the model service did not return a response")
        # Warnings would quote the output of an oddly shaped response.
        return answer.model_dump(mode="json", warnings=False)

    def _save(self, task: str, digest: str, response: dict, received: dict) -> None:
        """Save a response as the next recording of this call.

        `response` is what a replay reads and `provider_response` what came back.
        No request headers are kept, and the key is removed should it appear. The
        file appears whole or not at all.
        """
        entry = {
            "task": task,
            "content_hash": digest,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "provider": "openai",
            "response": response,
            "provider_response": received,
        }
        saved = json.dumps(entry, indent=1).replace(self._key, "[redacted]")
        self._folder.mkdir(parents=True, exist_ok=True)
        number = 1
        while (path := _recording(self._folder, task, digest, number)).exists():
            number += 1
        partial = path.with_suffix(".partial")
        partial.write_text(saved, "utf-8")
        os.replace(partial, path)
