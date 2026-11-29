"""PubMed search and fetch over the NCBI E-utilities.

Requests go only to the E-utilities host, over HTTPS, and carry no personal data
or key. Every response is untrusted: its size is bounded, redirects are checked
before they are followed, and XML is parsed with defusedxml.
"""

import base64
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree.ElementTree import Element

import httpx
from defusedxml.ElementTree import fromstring

from evidencepulse.domain import (
    PMCID_PATTERN,
    HostNotAllowed,
    Paper,
    PubMedError,
    PubMedTimeout,
    RecordingMissing,
    SearchPage,
)
from evidencepulse.intake import MAX_TITLE_CHARS, content_hash

HOST = "eutils.ncbi.nlm.nih.gov"
BASE_URL = f"https://{HOST}/entrez/eutils/"
TOOL = "evidencepulse"  # sent to NCBI; no email address goes with it

# Publication types that no search returns: such records mostly report no result
# of their own. Constants only; nothing from a document or a claim goes in here.
EXCLUDED_TYPES = (
    "review[pt]",
    '"systematic review"[pt]',
    '"meta-analysis"[pt]',
    "letter[pt]",
    "comment[pt]",
    "editorial[pt]",
)
_EXCLUDE = f" NOT ({' OR '.join(EXCLUDED_TYPES)})"

MAX_RESULTS = 500  # of one search, and PMIDs in one fetch
SEARCH_PAGE_SIZE = 200
FETCH_BATCH_SIZE = 200
MAX_RESPONSE_BYTES = 20 * 1024 * 1024

# At most 3 requests a second, with a little to spare.
REQUEST_INTERVAL_SECONDS = 0.34
TIMEOUT_SECONDS = 15.0  # of one attempt, redirects included
BACKOFF_SECONDS = (1.0, 2.0)  # before the second and third attempt
MAX_RETRY_AFTER_SECONDS = 10.0  # the longest wait a server's Retry-After gets
ATTEMPTS = 1 + len(BACKOFF_SECONDS)
MAX_REDIRECTS = 3
# The longest a search or a fetch can take: 3 requests (pages or batches), each
# with a wait for its turn, 3 full attempts and the backoff between them. Waits
# that a Retry-After asks for are longer; `max_seconds` bounds those too.
WORST_CASE_SECONDS = 3 * (
    REQUEST_INTERVAL_SECONDS + ATTEMPTS * TIMEOUT_SECONDS + sum(BACKOFF_SECONDS)
)
DEFAULT_MAX_SECONDS = 150.0

_REDIRECTS = frozenset((301, 302, 303, 307, 308))
_KEEPS_BODY = frozenset((307, 308))
_PMID = re.compile(r"[0-9]{1,9}")
_PMCID = re.compile(PMCID_PATTERN)
_RECORDS = ("PubmedArticle", "PubmedBookArticle")  # in an efetch response
_REFUSED_LOCATION = "refused:"  # recorded in place of a target that is not allowed


@dataclass(frozen=True)
class Response:
    """What a transport returns for one request."""

    status: int
    body: bytes
    location: str | None = None  # of a redirect, as received
    recorded: bool = False  # replayed from a recording
    synthetic: bool = False  # invented data, never real records
    retry_after: float | None = None  # seconds the server asked to wait


# A transport POSTs form data to a URL: (url, data, timeout_seconds) -> Response.
# It must not follow redirects, must return or raise within the timeout, raises
# TimeoutError when time runs out and another OSError if the request fails.
Transport = Callable[[str, bytes, float], Response]


def _check_characters(url: str) -> None:
    # Parsers disagree about spaces, control characters and backslashes.
    if not all("!" <= c <= "~" and c != "\\" for c in url):
        raise HostNotAllowed("the address has characters that are not allowed")


def check_url(url: str) -> None:
    """Raise HostNotAllowed unless this is an HTTPS address on the E-utilities host.

    The whole authority must be the host, with at most the standard port, so
    user names, other ports and longer look-alike names are all refused.
    """
    _check_characters(url)
    try:
        parts = urlsplit(url)
    except ValueError:
        raise HostNotAllowed("the address cannot be read") from None
    if parts.scheme != "https" or parts.netloc.lower() not in (HOST, f"{HOST}:443"):
        raise HostNotAllowed(f"only https://{HOST} is allowed")


def _target(url: str, location: str) -> str:
    """Where a redirect leads, if that is allowed."""
    _check_characters(location)
    try:
        target = urljoin(url, location)
    except ValueError:
        raise HostNotAllowed("the redirect cannot be read") from None
    check_url(target)
    return target


class _TimedOut(Exception):
    """An attempt ran out of time, so it may be tried again."""


class _Reset(Exception):
    """The connection was dropped, so the attempt may be made again."""


_RESET_ERRORS = (ConnectionResetError, ConnectionAbortedError)
# esearch errors that only say a phrase matched nothing.
_UNMATCHED = frozenset(("PhraseNotFound", "PhraseIgnored"))


def _was_reset(error: httpx.HTTPError) -> bool:
    """Whether a connection that existed, or was being made, was dropped."""
    if isinstance(error, (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
        return True
    cause: BaseException | None = error
    for _ in range(10):  # a bound, should the chain loop
        cause = cause and (cause.__cause__ or cause.__context__)
        if isinstance(cause, _RESET_ERRORS):
            return True
    return False


def _seconds(header: str | None) -> float | None:
    """A Retry-After given in seconds. The date form is not read."""
    if header is None or not re.fullmatch(r"\s*[0-9]{1,9}\s*", header):
        return None
    return float(header)


# --- transports ---


class HttpxTransport:
    """The real transport. It keeps no cookies and reads no proxy or netrc setup."""

    method = "POST"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    check = staticmethod(check_url)  # raises unless the address is allowed

    def __init__(self, transport: httpx.BaseTransport | None = None):
        """`transport` replaces the network underneath httpx, for tests."""
        self._transport = transport

    def __call__(self, url: str, data: bytes, timeout: float) -> Response:
        """The timeout is a limit on the whole request.

        httpx's own timeouts apply to each step and not to name lookup, so the
        request runs in a thread that is abandoned when the time is up.
        """
        self.check(url)
        outcome: list = []
        finished, abandoned = threading.Event(), threading.Event()

        def work():
            try:
                outcome.append(self._send(url, data, timeout, abandoned))
            except BaseException as error:  # handed to the waiting caller
                outcome.append(error)
            finally:
                finished.set()

        threading.Thread(target=work, daemon=True).start()
        if not finished.wait(timeout):
            abandoned.set()
            raise TimeoutError("the request took too long")
        if isinstance(outcome[0], BaseException):
            raise outcome[0]
        return outcome[0]

    def _send(
        self, url: str, data: bytes, timeout: float, abandoned: threading.Event
    ) -> Response:
        headers = {
            **self.headers,
            "Accept-Encoding": "identity",  # so that the size limit is on real bytes
            "User-Agent": TOOL,
        }
        try:
            with httpx.Client(
                transport=self._transport,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream(
                    self.method, url, content=data or None, headers=headers
                ) as response:
                    encoding = response.headers.get("content-encoding", "identity")
                    if encoding.lower() != "identity":
                        raise PubMedError("unexpected content encoding")
                    declared = response.headers.get("content-length", "")
                    if declared.isdecimal() and int(declared) > MAX_RESPONSE_BYTES:
                        raise PubMedError("the response is too large")
                    body = bytearray()
                    for chunk in response.iter_raw():
                        body += chunk
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise PubMedError("the response is too large")
                        if abandoned.is_set():
                            raise TimeoutError("the request took too long")
                    return Response(
                        response.status_code,
                        bytes(body),
                        location=response.headers.get("location"),
                        retry_after=_seconds(response.headers.get("retry-after")),
                    )
        except httpx.TimeoutException:
            raise TimeoutError("the request timed out") from None
        except httpx.HTTPError as error:
            kind = ConnectionResetError if _was_reset(error) else ConnectionError
            raise kind(type(error).__name__) from None


def _key(url: str, data: bytes) -> str:
    """Names the recordings of exactly this request."""
    return hashlib.sha256(url.encode("ascii") + b"\n" + data).hexdigest()


def _record(folder: Path, url: str, data: bytes, response: Response) -> None:
    """Save a raw response beside the request that got it.

    Nothing else is kept: no headers, so no cookies. The file appears whole or
    not at all, because the process may be ended at any moment.
    """
    location = response.location
    if location is not None:
        try:
            _target(url, location)
        except HostNotAllowed:
            location = _REFUSED_LOCATION
    entry = {
        "url": url,
        "request": data.decode("ascii"),
        "status": response.status,
        "location": location,
        "synthetic": response.synthetic,
        "body": base64.b64encode(response.body).decode("ascii"),
    }
    folder.mkdir(parents=True, exist_ok=True)
    key = _key(url, data)
    number = 1
    while (path := folder / f"{key}-{number:03}.json").exists():
        number += 1
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(entry, indent=1), "utf-8")
    os.replace(partial, path)


class ReplayTransport:
    """Answers from recordings only; it has no way to reach the network.

    The nth time a request is made it gets the nth response recorded for exactly
    that URL and form data. Anything else raises RecordingMissing.
    """

    def __init__(self, directory: str | Path):
        self._folder = Path(directory)
        self._asked: dict[str, int] = {}

    def __call__(self, url: str, data: bytes, timeout: float) -> Response:
        key = _key(url, data)
        number = self._asked.get(key, 0) + 1
        path = self._folder / f"{key}-{number:03}.json"
        try:
            entry = json.loads(path.read_text("utf-8"))
            if (entry["url"], entry["request"]) != (url, data.decode("ascii")):
                raise ValueError("another request")
            status, location = entry["status"], entry["location"]
            synthetic = entry["synthetic"]
            if (
                type(status) is not int
                or type(synthetic) is not bool
                or not isinstance(location, (str, type(None)))
            ):
                raise ValueError("wrong types")
            body = base64.b64decode(entry["body"], validate=True)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise RecordingMissing(
                f"no usable recording {number} of this request"
            ) from None
        self._asked[key] = number
        return Response(status, body, location, recorded=True, synthetic=synthetic)


# --- XML ---


def _parse(body: bytes, root: str) -> Element:
    try:
        tree = fromstring(body)  # refuses entity declarations
    except Exception as error:  # defusedxml, expat and codec errors alike
        raise PubMedError(f"unreadable XML: {type(error).__name__}") from None
    if tree.tag != root:
        raise PubMedError(f"expected {root} in the response")
    return tree


_BREAK = "\x00"  # between blocks; XML cannot contain it


def _text(
    element: Element | None,
    breaks: frozenset[str] = frozenset(),
    skip: Callable[[Element], bool] | None = None,
) -> str:
    """All the text inside an element, inline markup included, on one line.

    A superscript or subscript number after a number is marked, so that 10 to the
    power 3 cannot be read as 103. Each element named in `breaks` goes on lines of
    its own. Elements that `skip` picks are left out, but not the text after them.
    """
    if element is None:
        return ""
    parts: list[str] = []
    last = ""  # the last character so far
    mark = ""  # to put before the next text, if that is a number
    waiting: list[Element | str] = [element]  # a stack, so depth does not matter
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            text = item
        else:
            text = item.text or ""
            for child in reversed(item):
                tail = child.tail or ""
                if skip is not None and skip(child):
                    waiting.append(tail)
                elif child.tag in breaks:
                    waiting += (tail, _BREAK, child, _BREAK)
                else:
                    waiting += (tail, child)
            if item.tag in ("sup", "sub") and last.isdigit():
                mark = "^" if item.tag == "sup" else "_"
        if text:
            if mark and (text[0].isdigit() or text[0] in "+-−"):
                text = mark + text
            mark = ""
            parts.append(text)
            last = text[-1]
    lines = (" ".join(line.split()) for line in "".join(parts).split(_BREAK))
    return "\n".join(line for line in lines if line)


def _abstract(sections: list[Element]) -> str:
    """Every section of the abstract on its own line, with its label."""
    lines = []
    for section in sections:
        text = _text(section)
        label = " ".join(section.get("Label", "").split())
        if text and label and label.upper() != "UNLABELLED":
            text = f"{label}: {text}"
        if text:
            lines.append(text)
    return "\n".join(lines)


def _first(elements: list[Element]) -> str | None:
    """The first of these elements' texts that is not empty."""
    return next((text for e in elements if (text := _text(e))), None)


def _paper(record: Element, response: Response) -> Paper:
    """A paper from a PubmedArticle or a PubmedBookArticle.

    Identifiers are found by direct paths only: reference lists carry those of
    other papers.
    """
    if record.tag == "PubmedBookArticle":
        pmid = record.find("BookDocument/PMID")
        # A chapter has a title of its own; a whole book only the book's.
        title = _first(
            record.findall("BookDocument/ArticleTitle")
            + record.findall("BookDocument/Book/BookTitle")
        )
        sections = record.findall("BookDocument/Abstract/AbstractText")
        # Not Book/ELocationID: all the chapters of a book would share that DOI.
        dois = record.findall(
            "BookDocument/ArticleIdList/ArticleId[@IdType='doi']"
        ) + record.findall("PubmedBookData/ArticleIdList/ArticleId[@IdType='doi']")
    else:
        pmid = record.find("MedlineCitation/PMID")
        title = _first(record.findall("MedlineCitation/Article/ArticleTitle"))
        sections = record.findall("MedlineCitation/Article/Abstract/AbstractText")
        elocations = record.findall(
            "MedlineCitation/Article/ELocationID[@EIdType='doi']"
        )
        dois = record.findall("PubmedData/ArticleIdList/ArticleId[@IdType='doi']")
        dois += [e for e in elocations if e.get("ValidYN") != "N"]
    text = _abstract(sections)  # empty if there is no abstract
    pmcids = record.findall("PubmedData/ArticleIdList/ArticleId[@IdType='pmc']")
    return Paper(
        pmid=_text(pmid),
        # One that is not well formed is left out; the record is still used.
        pmcid=next((t for e in pmcids if _PMCID.fullmatch(t := _text(e))), None),
        doi=_first(dois),
        content_hash=content_hash(text),
        title=(title or "")[:MAX_TITLE_CHARS],
        text=text,
        source="pubmed:recorded" if response.recorded else "pubmed",
        verified=True,
        synthetic=response.synthetic,
    )


def _record_pmid(record: Element) -> str:
    book = record.tag == "PubmedBookArticle"
    return _text(record.find("BookDocument/PMID" if book else "MedlineCitation/PMID"))


# CommentsCorrections entries that name a notice about the record itself.
_NOTICE_TYPES = {"RetractionIn": "retraction", "ErratumIn": "correction"}


def _notices(record: Element) -> list[tuple[str, str]]:
    """The (kind, reference) notices a journal record carries about itself."""
    found: dict[tuple[str, str], None] = {}
    for entry in record.findall(
        "MedlineCitation/CommentsCorrectionsList/CommentsCorrections"
    ):
        kind = _NOTICE_TYPES.get(entry.get("RefType", ""))
        if kind is not None:
            pmid = _text(entry.find("PMID"))
            reference = f"pmid:{pmid}" if _PMID.fullmatch(pmid) else "unstated"
            found[(kind, reference)] = None
    types = record.findall("MedlineCitation/Article/PublicationTypeList/PublicationType")
    if any(_text(t) == "Retracted Publication" for t in types):
        if all(kind != "retraction" for kind, _ in found):
            found[("retraction", "unstated")] = None
    return list(found)


# --- the source ---


def _phrase(text: str) -> str:
    """Text as it is searched for: letters, digits, spaces, a little punctuation."""
    kept = "".join(c if c.isalnum() or c in "-.'+/" else " " for c in text)
    return " ".join(kept.split())


def _unmatched(aliases: list[str], reported: list[str]) -> tuple[list[str], int]:
    """Which aliases PubMed's unmatched phrases name, and how many name none.

    The response's own text is never passed on: only the caller's aliases are.
    """

    def folded(text: str) -> str:
        return _phrase(re.sub(r"\[[^\[\]]*\]", " ", text)).casefold()

    names = {folded(alias): alias for alias in reversed(aliases)}
    names.pop("", None)
    found = dict.fromkeys(folded(text) for text in reported)
    return (
        [names[key] for key in found if key in names],
        sum(key not in names for key in found),
    )


def _term(aliases: list[str]) -> str:
    """Each alias as a quoted phrase in titles and abstracts, joined by OR.

    Only letters, digits, spaces and a little punctuation are kept, so an alias
    cannot close its quotes or add a field tag, wildcard or operator.
    """
    phrases = []
    for alias in aliases:
        phrase = _phrase(alias)
        if any(c.isalnum() for c in phrase):
            phrases.append(f'"{phrase}"[Title/Abstract]')
    if not phrases:
        raise ValueError("no alias has anything to search for")
    return " OR ".join(dict.fromkeys(phrases))


def _query(aliases: list[str], groups: Sequence[str]) -> str:
    """The aliases' term, ANDed with each group's, without EXCLUDED_TYPES.

    A group is terms joined by " OR "; each passes through the same filter.
    The parentheses around everything before NOT make it apply to the whole query.
    """
    wanted = _term(aliases)
    if groups:
        parts = [wanted, *(_term(group.split(" OR ")) for group in groups)]
        wanted = " AND ".join(f"({part})" for part in parts)
    return f"({wanted}){_EXCLUDE}"


def _day(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y/%m/%d")


class PubMed:
    """Searches and fetches PubMed records. Use one at a time per process.

    Each call to `search`, `fetch` or `fetch_fulltext` takes at most
    `max_seconds`, which may be changed between calls, for instance to the time a
    run has left. When it is used up the call raises PubMedTimeout (or PubMedError if its last attempt
    was the one cut short). Failures to get or read a response are PubMedError;
    bad arguments are ValueError, and a recording that cannot be saved OSError.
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

    def search(
        self,
        aliases: list[str],
        since: datetime,
        until: datetime,
        groups: Sequence[str] = (),
    ) -> SearchPage:
        """PMIDs naming any alias, added to PubMed between the two UTC dates.

        Each of `groups` must match too, and records of EXCLUDED_TYPES are left
        out (see _query).
        Both days are included. At most 500 are returned; `truncated` says that
        some matches are missing, so the search must not count as complete.

        A search with no results whose only errors are phrases not found or
        ignored is an empty result, and `unmatched` says which aliases those
        were. Any other error with no results is PubMedError.
        """
        if since.utcoffset() is None or until.utcoffset() is None:
            raise ValueError("the dates need a time zone")
        if since > until:
            raise ValueError("since is after until")
        query = {
            "db": "pubmed",
            "term": _query(aliases, groups),
            "datetype": "edat",  # when the record entered PubMed
            "mindate": _day(since),
            "maxdate": _day(until),
        }
        deadline = self._clock() + self.max_seconds
        pmids: dict[str, None] = {}  # ordered, without repeats
        total = start = 0
        errors: list[tuple[str, str]] = []  # (kind, phrase), untrusted
        while True:
            size = min(SEARCH_PAGE_SIZE, MAX_RESULTS - start)
            page = {**query, "retstart": start, "retmax": size}
            response = self._request("esearch.fcgi", page, deadline)
            count, found, listed = self._read_page(response.body)
            errors += listed
            total = max(total, count)
            pmids.update(dict.fromkeys(found[:size]))
            start += size
            if not found or start >= min(total, MAX_RESULTS):
                break
        # "Nothing found" with errors beside it does not say there is nothing.
        # A phrase that matched nothing does say so: the search is then complete.
        unmatched, other = [], 0
        if errors and not pmids:
            if any(kind not in _UNMATCHED for kind, _ in errors):
                raise PubMedError("PubMed reported errors and no results")
            unmatched, other = _unmatched(aliases, [text for _, text in errors])
        return SearchPage(
            pmids=list(pmids),
            total=total,
            truncated=len(pmids) < total,
            unmatched=unmatched,
            unmatched_other=other,
        )

    def fetch(self, pmids: list[str]) -> list[Paper]:
        """The records for these PMIDs, in the order asked, as verified papers.

        Journal articles and books are read. A PMID that PubMed returns no record
        for is left out, and records that were not asked for are ignored. A record
        without an abstract has empty text.
        """
        wanted = list(dict.fromkeys(pmids))
        if len(wanted) > MAX_RESULTS:
            raise ValueError(f"at most {MAX_RESULTS} PMIDs at a time")
        if not all(_PMID.fullmatch(pmid) for pmid in wanted):
            raise ValueError("a PMID is 1 to 9 digits")
        deadline = self._clock() + self.max_seconds
        papers: dict[str, Paper] = {}
        for start in range(0, len(wanted), FETCH_BATCH_SIZE):
            batch = wanted[start : start + FETCH_BATCH_SIZE]
            query = {"db": "pubmed", "id": ",".join(batch), "retmode": "xml"}
            response = self._request("efetch.fcgi", query, deadline)
            tree = _parse(response.body, "PubmedArticleSet")
            for record in tree:
                if record.tag in _RECORDS:
                    paper = _paper(record, response)
                    if paper.pmid in batch:
                        papers.setdefault(paper.pmid, paper)
        return [papers[pmid] for pmid in wanted if pmid in papers]

    def notices(self, pmids: list[str]) -> dict[str, list[tuple[str, str]]]:
        """The retraction and correction notices of these records.

        Each is (kind, reference). A PMID that PubMed returns no record for has
        no entry: nothing is known about it, which is not the same as no notice.
        """
        wanted = list(dict.fromkeys(pmids))
        if len(wanted) > MAX_RESULTS:
            raise ValueError(f"at most {MAX_RESULTS} PMIDs at a time")
        if not all(_PMID.fullmatch(pmid) for pmid in wanted):
            raise ValueError("a PMID is 1 to 9 digits")
        deadline = self._clock() + self.max_seconds
        found: dict[str, list[tuple[str, str]]] = {}
        for start in range(0, len(wanted), FETCH_BATCH_SIZE):
            batch = wanted[start : start + FETCH_BATCH_SIZE]
            query = {"db": "pubmed", "id": ",".join(batch), "retmode": "xml"}
            response = self._request("efetch.fcgi", query, deadline)
            for record in _parse(response.body, "PubmedArticleSet"):
                if record.tag in _RECORDS and (pmid := _record_pmid(record)) in batch:
                    found.setdefault(pmid, _notices(record))
        return found

    def fetch_fulltext(self, pmcid: str) -> bytes:
        """PubMed Central's XML for one article, as received: untrusted.

        An article that is not open access comes back without a body.
        """
        if not _PMCID.fullmatch(pmcid):
            raise ValueError("a PMCID is PMC and 1 to 9 digits")
        query = {"db": "pmc", "id": pmcid.removeprefix("PMC"), "retmode": "xml"}
        deadline = self._clock() + self.max_seconds
        return self._request("efetch.fcgi", query, deadline).body

    def _read_page(
        self, body: bytes
    ) -> tuple[int, list[str], list[tuple[str, str]]]:
        """The count, the IDs, and the (kind, phrase) of each listed error."""
        tree = _parse(body, "eSearchResult")
        count = _text(tree.find("Count"))
        ids = tree.find("IdList")
        if tree.find("ERROR") is not None or ids is None:
            raise PubMedError("PubMed reported a search error")
        if not re.fullmatch(r"[0-9]{1,12}", count):
            raise PubMedError("the search result has no usable count")
        found = [_text(item) for item in ids.findall("Id")]
        if not all(_PMID.fullmatch(pmid) for pmid in found):
            raise PubMedError("the search result has an unusable ID")
        errors = tree.find("ErrorList")
        listed = [] if errors is None else [(e.tag, _text(e)) for e in errors]
        return int(count), found, listed

    def _request(self, endpoint: str, query: dict, deadline: float) -> Response:
        """POST one request, trying again after a timeout, a reset connection, a
        429 or a 5xx. The wait before another attempt is the backoff, or what a
        429 or 5xx asks for in Retry-After if longer, up to 10 seconds."""
        url = BASE_URL + endpoint
        data = urlencode({**query, "tool": TOOL}).encode("ascii")
        problem = ""
        asked = 0.0  # seconds the last response asked to wait
        for backoff in (0.0, *BACKOFF_SECONDS):
            if backoff:
                self._pause(max(backoff, asked), deadline)
            asked = 0.0
            try:
                response = self._attempt(url, data, deadline)
            except _TimedOut:
                problem = "timed out"
                continue
            except _Reset:
                problem = "connection reset"
                continue
            if response.status == 200:
                return response
            problem = f"status {response.status}"
            if response.status != 429 and not 500 <= response.status <= 599:
                raise PubMedError(f"{endpoint} failed: {problem}")
            asked = min(response.retry_after or 0.0, MAX_RETRY_AFTER_SECONDS)
        raise PubMedError(
            f"{endpoint} gave up after {ATTEMPTS} attempts: {problem}"
        )

    def _attempt(self, url: str, data: bytes, deadline: float) -> Response:
        """One attempt, following allowed redirects, under one time limit."""
        end = None
        for _ in range(1 + MAX_REDIRECTS):
            check_url(url)
            if self._last_request is not None:
                turn = self._last_request + REQUEST_INTERVAL_SECONDS
                self._pause(turn - self._clock(), deadline)
            now = self._clock()
            if now >= deadline:
                raise PubMedTimeout("no time is left for another request")
            if end is None:
                end = min(now + TIMEOUT_SECONDS, deadline)
            if now >= end:
                raise _TimedOut
            self._last_request = now
            # Only the transport's errors are PubMed's: one from saving the
            # recording below must reach the caller as it is.
            try:
                response = self._transport(url, data, end - now)
            except TimeoutError:
                raise _TimedOut from None
            except _RESET_ERRORS:
                raise _Reset from None
            except OSError as error:
                raise PubMedError(f"the request failed: {error}") from None
            if len(response.body) > MAX_RESPONSE_BYTES:
                raise PubMedError("the response is too large")
            if self._recordings is not None and not response.recorded:
                _record(self._recordings, url, data, response)
            if response.status not in _REDIRECTS:
                return response
            if response.location is None:
                raise PubMedError("a redirect without a location")
            url = _target(url, response.location)
            if response.status not in _KEEPS_BODY:
                # Following it would turn the POST into a request without its data.
                raise PubMedError(f"unexpected redirect, status {response.status}")
        raise PubMedError("too many redirects")

    def _pause(self, seconds: float, deadline: float) -> None:
        """Wait, unless that would use up the time allowed."""
        if seconds <= 0:
            return
        if seconds >= deadline - self._clock():
            raise PubMedTimeout("the time allowed is used up")
        self._sleep(seconds)
