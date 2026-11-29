"""Crossref's update records: which notices update a DOI.

Requests are GETs to the Crossref REST API, over HTTPS, and carry no email
address or key. Redirects are not followed. Every response is untrusted.

Field names (message.total-results, message.items[].DOI and
items[].update-to[].DOI and .type) were checked against a response recorded on
2026-11-28: tests/fixtures/crossref/.
"""

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlsplit

from evidencepulse.domain import CrossrefError, PubMedError
from evidencepulse.pubmed import (
    ATTEMPTS,
    BACKOFF_SECONDS,
    DEFAULT_MAX_SECONDS,
    MAX_RESPONSE_BYTES,
    REQUEST_INTERVAL_SECONDS,
    TIMEOUT_SECONDS,
    HttpxTransport,
    Response,
    Transport,
    _record,
)

HOST = "api.crossref.org"
BASE_URL = f"https://{HOST}/works"
ROWS = 100  # updates of one DOI asked for at once; there is no second page
# Update types that withdraw the work. Every other type leaves it standing.
RETRACTION_TYPES = frozenset({"retraction", "withdrawal", "removal"})
# No comma: Crossref reads one as the start of another filter.
_DOI = re.compile(r"10\.[0-9]{1,9}(?:\.[0-9]+)*/[^\s,]{1,200}")


class UnusableDoi(CrossrefError):
    """This DOI cannot be asked about; Crossref itself is not at fault."""


class CrossrefRejected(CrossrefError):
    """Crossref refused this request, and would refuse it again."""


def check_url(url: str) -> None:
    """Raise CrossrefError unless this is an HTTPS address on the Crossref host."""
    # Parsers disagree about spaces, control characters and backslashes.
    if not all("!" <= c <= "~" and c != "\\" for c in url):
        raise CrossrefError("the address has characters that are not allowed")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise CrossrefError("the address cannot be read") from None
    if parts.scheme != "https" or parts.netloc.lower() not in (HOST, f"{HOST}:443"):
        raise CrossrefError(f"only https://{HOST} is allowed")


class CrossrefTransport(HttpxTransport):
    """The real transport: bounded GETs to Crossref, without cookies or proxies."""

    method = "GET"
    headers: dict[str, str] = {}  # only the user agent and the encoding go with it
    check = staticmethod(check_url)


def _fold(doi: str) -> bytes:
    """A DOI as it is compared: only the ASCII letters ignore case."""
    return doi.encode("utf-8", "surrogatepass").lower()


def _read(body: bytes, doi: str) -> list[tuple[str, str]]:
    """The (type, notice DOI) of every listed update of this DOI.

    Anything unexpected is an error: an answer that cannot be read must never
    look like an answer without updates.
    """
    try:
        answer = json.loads(body)
        if answer["status"] != "ok":
            raise ValueError("not ok")
        total = answer["message"]["total-results"]
        items = answer["message"]["items"]
        if type(total) is not int or type(items) is not list:
            raise ValueError("wrong types")
        found: dict[tuple[str, str], None] = {}
        for item in items:
            notice, entries = item["DOI"], item["update-to"]
            if type(notice) is not str or type(entries) is not list:
                raise ValueError("wrong types")
            for entry in entries:
                target = entry["DOI"]
                if type(target) is not str:
                    raise ValueError("wrong types")
                if _fold(target) == _fold(doi):
                    kind = entry["type"]
                    if type(kind) is not str:
                        raise ValueError("wrong types")
                    found[(kind, notice)] = None
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise CrossrefError(f"unreadable answer: {type(error).__name__}") from None
    if total > 0 and not found:
        raise CrossrefError("the answer reports updates but lists none for this DOI")
    retracted = any(kind.casefold() in RETRACTION_TYPES for kind, _ in found)
    if total > len(items) and not retracted:
        raise CrossrefError("too many updates to read them all")
    return list(found)


class Crossref:
    """Asks Crossref for the updates of a DOI. Use one at a time per process.

    Each call to `updates` takes at most `max_seconds`, which may be changed
    between calls. Every failure to get or read an answer is CrossrefError; a
    recording that cannot be saved is OSError.
    """

    def __init__(
        self,
        transport: Transport,
        recordings: str | Path | None = None,
        *,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """Raw responses are saved under `recordings`; use a folder for each run."""
        self._transport = transport
        self._recordings = None if recordings is None else Path(recordings)
        self.max_seconds = max_seconds
        self._clock = clock
        self._sleep = sleep
        self._last_request: float | None = None

    def updates(self, doi: str) -> list[tuple[str, str]]:
        """(update type, notice DOI) for each notice that updates this DOI."""
        if not _DOI.fullmatch(doi):
            raise UnusableDoi("not a DOI that can be asked about")
        try:
            encoded = quote(doi, safe="")
        except UnicodeError:
            raise UnusableDoi("not a DOI that can be asked about") from None
        url = f"{BASE_URL}?filter=updates:{encoded}&rows={ROWS}"
        return _read(self._request(url), doi)

    def _request(self, url: str) -> bytes:
        """GET one address, trying again after a failure, a 429 or a 5xx."""
        deadline = self._clock() + self.max_seconds
        problem = ""
        for backoff in (0.0, *BACKOFF_SECONDS):
            self._pause(backoff, deadline)
            if self._last_request is not None:
                turn = self._last_request + REQUEST_INTERVAL_SECONDS
                self._pause(turn - self._clock(), deadline)
            now = self._clock()
            if now >= deadline:
                raise CrossrefError("no time is left for a request")
            check_url(url)
            self._last_request = now
            try:
                response: Response = self._transport(
                    url, b"", min(TIMEOUT_SECONDS, deadline - now)
                )
            except PubMedError as error:  # the transport's own refusals
                raise CrossrefError(str(error)) from None
            except OSError as error:  # TimeoutError included
                problem = type(error).__name__
                continue
            if len(response.body) > MAX_RESPONSE_BYTES:
                raise CrossrefError("the response is too large")
            if self._recordings is not None and not response.recorded:
                _record(self._recordings, url, b"", response)
            if response.status == 200:
                return response.body
            problem = f"status {response.status}"
            if response.status != 429 and not 500 <= response.status <= 599:
                refused = 400 <= response.status <= 499 and response.status != 408
                error = CrossrefRejected if refused else CrossrefError
                raise error(f"the request failed: {problem}")
        raise CrossrefError(f"gave up after {ATTEMPTS} attempts: {problem}")

    def _pause(self, seconds: float, deadline: float) -> None:
        """Wait, unless that would use up the time allowed."""
        if seconds <= 0:
            return
        if seconds >= deadline - self._clock():
            raise CrossrefError("the time allowed is used up")
        self._sleep(seconds)
