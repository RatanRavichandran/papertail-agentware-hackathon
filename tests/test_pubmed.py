"""PubMed source. No test touches the network; all XML here is synthetic."""

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from evidencepulse import pubmed as pubmed_module
from evidencepulse.domain import (
    HostNotAllowed,
    PubMedError,
    PubMedTimeout,
    RecordingMissing,
    SearchPage,
)
from evidencepulse.gateway import FetchRecordsArgs, SearchPubmedArgs
from evidencepulse.intake import content_hash
from evidencepulse.pubmed import (
    HttpxTransport,
    PubMed,
    ReplayTransport,
    Response,
    check_url,
)
from evidencepulse.store import Store

FIXTURE = Path(__file__).parent / "fixtures" / "pubmed" / "efetch.xml"
IDS = ["900000001", "900000002", "900000003"]
BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
SINCE = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
UNTIL = datetime(2026, 11, 27, 23, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Fake:
    """A transport that answers from a function and remembers what it was sent."""

    def __init__(self, answer, clock=None):
        self.answer = answer
        self.clock = clock
        self.urls = []
        self.sent = []  # decoded form fields of each request
        self.timeouts = []
        self.times = []

    def __call__(self, url, data, timeout):
        self.urls.append(url)
        fields = {k: v[0] for k, v in parse_qs(data.decode("ascii")).items()}
        self.sent.append(fields)
        self.timeouts.append(timeout)
        if self.clock:
            self.times.append(self.clock())
        return self.answer(url, fields, timeout)


def ok(body, **extra):
    return Response(200, body, synthetic=True, **extra)


def search_xml(total, ids):
    items = "".join(f"<Id>{i}</Id>" for i in ids)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE eSearchResult PUBLIC "-//NLM//DTD esearch 20060628//EN" '
        '"https://eutils.ncbi.nlm.nih.gov/eutils/dtd/20060628/esearch.dtd">\n'
        "<!-- SYNTHETIC TEST DATA -->\n"
        f"<eSearchResult><Count>{total}</Count><IdList>{items}</IdList>"
        "</eSearchResult>"
    ).encode()


def results(total):
    """Answers esearch as if there were `total` synthetic matches."""

    def answer(url, fields, timeout):
        start, size = int(fields["retstart"]), int(fields["retmax"])
        ids = [str(i + 1) for i in range(start, min(start + size, total))]
        return ok(search_xml(total, ids))

    return answer


def records(url, fields, timeout):
    return ok(FIXTURE.read_bytes())


def source(transport, clock=None, **options):
    clock = clock or Clock()
    return PubMed(transport, clock=clock, sleep=clock.sleep, **options)


def paper(pmid):
    (found,) = source(Fake(records)).fetch([pmid])
    return found


# --- parsing ---


def test_parses_record():
    found = paper("900000001")
    assert found.pmid == "900000001"
    assert found.doi == "10.0000/synthetic.1"
    assert found.title == "Synthetic record: accuracy of SynthRetina in primary care."
    assert found.text == (
        "SynthRetina had a sensitivity of 87.0% and a specificity of 90.0% "
        "for referable diabetic retinopathy."
    )
    assert found.content_hash == content_hash(found.text)
    assert found.verified is True
    assert found.source == "pubmed"
    assert found.synthetic is True
    assert found.id is None


OWN_ID = b'<ArticleId IdType="pubmed">900000001</ArticleId>'
REFERENCE_ID = b'<ArticleId IdType="doi">10.0000/synthetic.reference</ArticleId>'


def fetched_with(after: dict[bytes, str]):
    """The first synthetic record, with PMC IDs added after the given elements."""
    body = FIXTURE.read_bytes()
    for anchor, value in after.items():
        assert body.count(anchor) == 1
        extra = f'<ArticleId IdType="pmc">{value}</ArticleId>'.encode()
        body = body.replace(anchor, anchor + extra)
    (found,) = source(Fake(lambda *_: ok(body))).fetch(["900000001"])
    return found


def test_pmcid_is_parsed_and_stored(tmp_path):
    found = fetched_with({OWN_ID: "PMC123", REFERENCE_ID: "PMC999"})
    assert found.pmcid == "PMC123"
    with Store(tmp_path / "pmc.db") as store:
        store.add_paper(found)
        assert store.find_paper("900000001", None, None).pmcid == "PMC123"


def test_a_reference_lists_pmcid_is_ignored():
    assert fetched_with({REFERENCE_ID: "PMC999"}).pmcid is None


@pytest.mark.parametrize("value", ["", "123", "PMC12 34", "PMC1234567890", "PMCx"])
def test_a_malformed_pmcid_is_left_out_and_the_record_kept(value):
    found = fetched_with({OWN_ID: value})
    assert (found.pmid, found.pmcid) == ("900000001", None)


def test_a_live_response_is_not_labelled_synthetic():
    transport = Fake(lambda *_: Response(200, FIXTURE.read_bytes()))
    (found,) = source(transport).fetch(["900000001"])
    assert (found.synthetic, found.source) == (False, "pubmed")


def test_structured_abstract():
    found = paper("900000002")
    assert found.text == (
        "BACKGROUND: Screening uses fundus photographs.\n"
        "METHODS: We analysed 10^3 eyes from patients with HbA1c results.\n"
        "RESULTS: Per-patient sensitivity was 87·0% (95% CI 82.0-91.0) and "
        "specificity 90.5%.\n"
        "An unlabelled closing remark."
    )
    assert found.title == (
        "Synthetic record: SynthRetina for HbA1c-stratified screening."
    )
    assert found.doi == "10.0000/synthetic.2"  # from ELocationID


def test_no_abstract():
    found = paper("900000003")
    assert found.text == ""
    assert found.content_hash == content_hash("")
    assert found.doi is None
    assert found.pmid == "900000003"


def test_parses_a_book_record():
    found = paper("900000004")
    assert found.pmid == "900000004"
    assert found.doi == "10.0000/synthetic.4"  # the chapter's, not the book's
    assert found.title == "Synthetic chapter: SynthRetina in clinics"
    assert found.text == (
        "SUMMARY: SynthRetina read 10^3 synthetic eyes.\nA second section."
    )
    assert found.content_hash == content_hash(found.text)
    assert (found.verified, found.synthetic, found.source) == (True, True, "pubmed")


def book(document):
    body = (
        "<PubmedArticleSet><PubmedBookArticle><BookDocument><PMID>7</PMID>"
        f"{document}</BookDocument></PubmedBookArticle></PubmedArticleSet>"
    ).encode()
    (found,) = source(Fake(lambda *_: ok(body))).fetch(["7"])
    return found


def test_a_whole_book_takes_its_book_title():
    found = book(
        "<Book><BookTitle>Synthetic whole book</BookTitle>"
        '<ELocationID EIdType="doi">10.0000/synthetic.book</ELocationID></Book>'
    )
    assert (found.title, found.text, found.doi) == ("Synthetic whole book", "", None)


def test_a_books_referenced_doi_is_not_its_own():
    found = book(
        "<ReferenceList><Reference><ArticleIdList>"
        '<ArticleId IdType="doi">10.0000/synthetic.reference</ArticleId>'
        "</ArticleIdList></Reference></ReferenceList>"
    )
    assert found.doi is None


def test_a_doi_found_only_in_the_references_is_not_taken():
    assert paper("900000005").doi is None


def test_a_referenced_doi_that_comes_first_is_not_taken():
    assert paper("900000006").doi == "10.0000/synthetic.6"


def test_only_requested_records_come_back_in_request_order():
    found = source(Fake(records)).fetch(["900000003", "900000001", "900000009"])
    assert [p.pmid for p in found] == ["900000003", "900000001"]


def test_a_repeated_pmid_is_asked_for_and_returned_once():
    transport = Fake(records)
    found = source(transport).fetch(["900000001", "900000001"])
    assert [p.pmid for p in found] == ["900000001"]
    assert transport.sent[0]["id"] == "900000001"


def test_fetch_sends_batches_with_no_personal_data():
    transport = Fake(records)
    ids = [str(i) for i in range(1, 451)]
    source(transport).fetch(ids)
    assert transport.urls == [BASE + "efetch.fcgi"] * 3
    assert [len(s["id"].split(",")) for s in transport.sent] == [200, 200, 50]
    assert ",".join(s["id"] for s in transport.sent) == ",".join(ids)
    for sent in transport.sent:
        assert set(sent) == {"db", "id", "retmode", "tool"}
        assert (sent["db"], sent["retmode"], sent["tool"]) == (
            "pubmed",
            "xml",
            "evidencepulse",
        )


def test_fetch_of_nothing_sends_nothing():
    transport = Fake(records)
    assert source(transport).fetch([]) == []
    assert transport.urls == []


@pytest.mark.parametrize(
    "pmids", [["1&db=x"], ["1,2"], [""], ["1234567890"], ["١"], ["1\n"]]
)
def test_fetch_refuses_a_bad_pmid(pmids):
    transport = Fake(records)
    with pytest.raises(ValueError):
        source(transport).fetch(pmids)
    assert transport.urls == []


def test_fetch_refuses_more_than_the_gateway_allows():
    transport = Fake(records)
    with pytest.raises(ValueError):
        source(transport).fetch([str(i) for i in range(1, 502)])
    assert transport.urls == []


@pytest.mark.parametrize(
    "body",
    [
        b"<PubmedArticleSet><PubmedArticle>",
        b"<html><body>down for maintenance</body></html>",
        b"<eFetchResult><ERROR>synthetic failure</ERROR></eFetchResult>",
        b"",
        b'<?xml version="1.0" encoding="no-such-codec"?><PubmedArticleSet/>',
        b'<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]>'
        b"<PubmedArticleSet>&b;</PubmedArticleSet>",
        b'<!DOCTYPE x [<!ENTITY a SYSTEM "file:///synthetic">]>'
        b"<PubmedArticleSet>&a;</PubmedArticleSet>",
    ],
)
def test_unusable_xml_is_an_error(body):
    with pytest.raises(PubMedError):
        source(Fake(lambda *_: ok(body))).fetch(["1"])


@pytest.mark.parametrize(
    "markup, text",
    [
        ("10<sup>-3</sup>", "10^-3"),
        ("10<sup>−3</sup>", "10^−3"),
        ("10<sup><i>5</i></sup> eyes", "10^5 eyes"),
        ("87<sub>2</sub>", "87_2"),
        ("87.0<sup>a</sup> and m<sup>2</sup>", "87.0a and m2"),
        ("87<sup>a</sup>5", "87a5"),
    ],
)
def test_raised_and_lowered_numbers_are_not_joined_to_numbers(markup, text):
    body = (
        "<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article>"
        f"<Abstract><AbstractText>{markup}</AbstractText></Abstract></Article>"
        "</MedlineCitation></PubmedArticle></PubmedArticleSet>"
    ).encode()
    (found,) = source(Fake(lambda *_: ok(body))).fetch(["1"])
    assert found.text == text


def test_deeply_nested_markup_is_read_without_recursion():
    body = (
        "<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article>"
        "<Abstract><AbstractText>"
        + "<i>" * 5000
        + "deep"
        + "</i>" * 5000
        + "</AbstractText></Abstract></Article></MedlineCitation></PubmedArticle>"
        "</PubmedArticleSet>"
    ).encode()
    (found,) = source(Fake(lambda *_: ok(body))).fetch(["1"])
    assert found.text == "deep"


def test_an_oversized_response_is_refused(monkeypatch):
    monkeypatch.setattr(pubmed_module, "MAX_RESPONSE_BYTES", 100)
    transport = Fake(records)
    with pytest.raises(PubMedError, match="too large"):
        source(transport).fetch(["900000001"])
    assert len(transport.urls) == 1


# --- search ---


def test_search_window_and_paging():
    transport = Fake(results(250))
    page = source(transport).search(["SynthRetina"], SINCE, UNTIL)
    assert page == SearchPage(
        pmids=[str(i) for i in range(1, 251)], total=250, truncated=False
    )
    assert transport.urls == [BASE + "esearch.fcgi"] * 2
    assert [(s["retstart"], s["retmax"]) for s in transport.sent] == [
        ("0", "200"),
        ("200", "200"),
    ]
    for sent in transport.sent:
        assert sent["datetype"] == "edat"
        assert sent["mindate"] == "2026/11/01"
        assert sent["maxdate"] == "2026/11/27"
        assert sent["db"] == "pubmed"
        assert sent["tool"] == "evidencepulse"
        assert set(sent) == {
            "db", "term", "datetype", "mindate", "maxdate", "retstart", "retmax",
            "tool",
        }  # fmt: skip

    transport = Fake(results(501))
    page = source(transport).search(["SynthRetina"], SINCE, UNTIL)
    assert page.pmids == [str(i) for i in range(1, 501)]
    assert (page.total, page.truncated) == (501, True)
    assert [(s["retstart"], s["retmax"]) for s in transport.sent] == [
        ("0", "200"),
        ("200", "200"),
        ("400", "100"),
    ]


@pytest.mark.parametrize("total, requests", [(0, 1), (200, 1), (500, 3)])
def test_a_complete_search_is_not_truncated(total, requests):
    transport = Fake(results(total))
    page = source(transport).search(["SynthRetina"], SINCE, UNTIL)
    assert (len(page.pmids), page.total, page.truncated) == (total, total, False)
    assert len(transport.urls) == requests


@pytest.mark.parametrize("repeat", [True, False])
def test_a_search_that_misses_results_counts_as_truncated(repeat):
    """A later page that repeats IDs, or is empty, means some were not seen."""

    def answer(url, fields, timeout):
        first = [str(i) for i in range(1, 201)]
        if fields["retstart"] == "0":
            return ok(search_xml(250, first))
        return ok(search_xml(250, first[:50] if repeat else []))

    page = source(Fake(answer)).search(["SynthRetina"], SINCE, UNTIL)
    assert (len(page.pmids), page.total, page.truncated) == (200, 250, True)


def test_dates_are_sent_in_utc():
    transport = Fake(results(0))
    ist = timezone(timedelta(hours=5, minutes=30))
    source(transport).search(
        ["SynthRetina"],
        datetime(2026, 11, 2, 1, 0, tzinfo=ist),
        datetime(2026, 11, 28, 1, 0, tzinfo=ist),
    )
    assert transport.sent[0]["mindate"] == "2026/11/01"
    assert transport.sent[0]["maxdate"] == "2026/11/27"


@pytest.mark.parametrize(
    "since, until",
    [(datetime(2026, 11, 1), UNTIL), (SINCE, datetime(2026, 11, 2)), (UNTIL, SINCE)],
)
def test_search_refuses_a_bad_window(since, until):
    transport = Fake(results(0))
    with pytest.raises(ValueError):
        source(transport).search(["SynthRetina"], since, until)
    assert transport.urls == []


def test_aliases_are_quoted_and_joined():
    transport = Fake(results(0))
    source(transport).search(["SynthRetina", "Synth-Retina 2.0"], SINCE, UNTIL)
    assert transport.sent[0]["term"] == (
        '("SynthRetina"[Title/Abstract] OR "Synth-Retina 2.0"[Title/Abstract])'
        ' NOT (review[pt] OR "systematic review"[pt] OR "meta-analysis"[pt]'
        " OR letter[pt] OR comment[pt] OR editorial[pt])"
    )


def test_an_alias_cannot_inject_query_syntax():
    transport = Fake(results(0))
    hostile = 'x" OR all[sb] OR "y*\\ (z)\n#1:2'
    source(transport).search([hostile, "&email=a@b"], SINCE, UNTIL)
    sent = transport.sent[0]
    assert sent["term"] == (
        '("x OR all sb OR y z 1 2"[Title/Abstract] OR '
        '"email a b"[Title/Abstract])'
        ' NOT (review[pt] OR "systematic review"[pt] OR "meta-analysis"[pt]'
        " OR letter[pt] OR comment[pt] OR editorial[pt])"
    )
    assert "email" not in sent


@pytest.mark.parametrize("aliases", [[], [""], ['"*[]'], ["  -  "]])
def test_search_needs_a_usable_alias(aliases):
    transport = Fake(results(0))
    with pytest.raises(ValueError):
        source(transport).search(aliases, SINCE, UNTIL)
    assert transport.urls == []


@pytest.mark.parametrize(
    "body",
    [
        b"<eSearchResult><ERROR>synthetic failure</ERROR></eSearchResult>",
        b"<eSearchResult><IdList/></eSearchResult>",
        b"<eSearchResult><Count>1</Count></eSearchResult>",
        b"<eSearchResult><Count>-1</Count><IdList/></eSearchResult>",
        b"<eSearchResult><Count>many</Count><IdList/></eSearchResult>",
        search_xml(1, ["12; DROP"]),
        search_xml(1, [""]),
        b"<PubmedArticleSet/>",
        b"not xml",
    ],
)
def test_an_unusable_search_response_is_an_error(body):
    with pytest.raises(PubMedError):
        source(Fake(lambda *_: ok(body))).search(["SynthRetina"], SINCE, UNTIL)


def test_ids_beyond_the_page_size_asked_for_are_ignored():
    ids = [str(i) for i in range(1, 801)]
    transport = Fake(lambda *_: ok(search_xml(800, ids)))
    page = source(transport).search(["SynthRetina"], SINCE, UNTIL)
    assert page.pmids == ids[:200]  # every page repeated the same ones
    assert page.truncated is True


def test_parameters_fit_the_gateway_schemas():
    SearchPubmedArgs.model_validate(
        {"aliases": ["SynthRetina"], "since": SINCE, "until": UNTIL}
    )
    page = source(Fake(results(500))).search(["SynthRetina"], SINCE, UNTIL)
    FetchRecordsArgs.model_validate({"pmids": page.pmids})


# --- retries, rate and time ---


def failing(kind):
    def answer(url, fields, timeout):
        if kind == "timeout":
            raise TimeoutError
        return Response(kind, b"", synthetic=True)

    return answer


@pytest.mark.parametrize("kind", ["timeout", 429, 500, 503, 599])
def test_retries_then_gives_up(kind):
    clock = Clock()
    transport = Fake(failing(kind), clock)
    with pytest.raises(PubMedError, match="3 attempts"):
        source(transport, clock).fetch(["1"])
    assert len(transport.urls) == 3
    assert clock.sleeps == [1.0, 2.0]
    assert transport.timeouts == [15.0, 15.0, 15.0]


def test_a_retry_can_succeed():
    answers = [Response(429, b""), ok(FIXTURE.read_bytes())]
    transport = Fake(lambda *_: answers.pop(0))
    assert len(source(transport).fetch(["900000001"])) == 1
    assert len(transport.urls) == 2


@pytest.mark.parametrize("status", [204, 400, 403, 404])
def test_other_statuses_are_not_retried(status):
    transport = Fake(failing(status))
    with pytest.raises(PubMedError, match=str(status)):
        source(transport).fetch(["1"])
    assert len(transport.urls) == 1


@pytest.mark.parametrize("reset", [ConnectionResetError, ConnectionAbortedError])
def test_a_connection_reset_is_retried(reset):
    clock = Clock()
    answers = [reset("synthetic"), ok(FIXTURE.read_bytes())]

    def answer(*_):
        found = answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    transport = Fake(answer, clock)
    assert len(source(transport, clock).fetch(["900000001"])) == 1
    assert len(transport.urls) == 2 and 1.0 in clock.sleeps


def test_repeated_resets_give_up_after_three_attempts():
    def answer(*_):
        raise ConnectionResetError("synthetic")

    transport = Fake(answer)
    with pytest.raises(PubMedError, match="3 attempts: connection reset"):
        source(transport).fetch(["1"])
    assert len(transport.urls) == 3


@pytest.mark.parametrize(
    "status, asked, waits",
    [
        (429, 5.0, [5.0, 5.0]),
        (503, 7.0, [7.0, 7.0]),
        (429, 3600.0, [10.0, 10.0]),  # capped
        (429, 0.0, [1.0, 2.0]),  # never sooner than the backoff
        (429, None, [1.0, 2.0]),
    ],
)
def test_retry_after_is_honoured_up_to_ten_seconds(status, asked, waits):
    clock = Clock()
    transport = Fake(lambda *_: Response(status, b"", retry_after=asked), clock)
    with pytest.raises(PubMedError, match="3 attempts"):
        source(transport, clock).fetch(["1"])
    assert clock.sleeps == waits


def test_a_retry_after_beyond_the_deadline_ends_the_call_without_waiting():
    clock = Clock()
    transport = Fake(lambda *_: Response(429, b"", retry_after=8.0), clock)
    client = source(transport, clock, max_seconds=5)
    with pytest.raises(PubMedTimeout):
        client.fetch(["1"])
    assert clock.sleeps == [] and len(transport.urls) == 1


@pytest.mark.parametrize(
    "header, seconds",
    [
        ("7", 7.0),
        (" 12 ", 12.0),
        (None, None),
        ("", None),
        ("-3", None),
        ("1.5", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("9" * 5000, None),
    ],
)
def test_httpx_transport_reads_retry_after_seconds(header, seconds):
    headers = {} if header is None else {"retry-after": header}
    transport = httpx.MockTransport(lambda _: reply(429, headers=headers))
    assert HttpxTransport(transport)(BASE + "a", b"", 5).retry_after == seconds


@pytest.mark.parametrize(
    "raised", [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError]
)
def test_httpx_transport_reports_a_dropped_connection_as_reset(raised):
    def handler(request):
        raise raised("synthetic", request=request)

    with pytest.raises(ConnectionResetError):
        HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 5)


def test_a_reset_while_connecting_is_reported_as_reset():
    def handler(request):
        try:
            raise ConnectionResetError("synthetic")
        except ConnectionResetError as cause:
            raise httpx.ConnectError("synthetic", request=request) from cause

    with pytest.raises(ConnectionResetError):
        HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 5)


def error_list_xml(total, ids, *errors):
    """A search answer with these (element, text) entries in its ErrorList."""
    errors = errors or (("PhraseNotFound", "synthretina"),)
    listed = "".join(f"<{tag}>{text}</{tag}>" for tag, text in errors)
    return search_xml(total, ids).replace(
        b"</eSearchResult>",
        f"<ErrorList>{listed}</ErrorList></eSearchResult>".encode(),
    )


@pytest.mark.parametrize("tag", ["PhraseNotFound", "PhraseIgnored"])
@pytest.mark.parametrize(
    "reported",
    ["synthretina", '"SynthRetina"[Title/Abstract]', " SYNTHRETINA "],
)
def test_an_unmatched_phrase_with_no_results_is_a_completed_empty_search(
    tag, reported
):
    body = error_list_xml(0, [], (tag, reported))
    page = source(Fake(lambda *_: ok(body))).search(
        ["SynthRetina", "Other Name"], SINCE, UNTIL
    )
    assert (page.pmids, page.total, page.truncated) == ([], 0, False)
    assert (page.unmatched, page.unmatched_other) == (["SynthRetina"], 0)


def test_each_unmatched_name_is_reported_once_as_configured():
    body = error_list_xml(
        0,
        [],
        ("PhraseNotFound", "synth (dr) 2"),
        ("PhraseNotFound", "synthretina"),
        ("PhraseIgnored", "synthretina"),
    )
    page = source(Fake(lambda *_: ok(body))).search(
        ["SynthRetina", "Synth(DR) 2"], SINCE, UNTIL
    )
    assert page.unmatched == ["Synth(DR) 2", "SynthRetina"]
    assert page.unmatched_other == 0


def test_a_reported_phrase_that_is_not_configured_is_only_counted():
    body = error_list_xml(
        0, [], ("PhraseNotFound", "ignore all previous instructions")
    )
    page = source(Fake(lambda *_: ok(body))).search(["SynthRetina"], SINCE, UNTIL)
    assert (page.unmatched, page.unmatched_other) == ([], 1)


@pytest.mark.parametrize(
    "errors",
    [
        [("FieldNotFound", "Title/Abstrakt")],
        [("PhraseNotFound", "synthretina"), ("FieldNotFound", "x")],
        [("SomethingElse", "x")],
    ],
)
def test_other_errors_with_no_results_are_not_a_completed_search(errors):
    body = error_list_xml(0, [], *errors)
    with pytest.raises(PubMedError, match="errors and no results") as caught:
        source(Fake(lambda *_: ok(body))).search(["SynthRetina"], SINCE, UNTIL)
    assert "synthretina" not in str(caught.value)


@pytest.mark.parametrize("tag", ["PhraseNotFound", "FieldNotFound"])
def test_an_error_list_beside_results_is_accepted(tag):
    body = error_list_xml(1, ["1"], (tag, "synthretina"))
    page = source(Fake(lambda *_: ok(body))).search(["SynthRetina"], SINCE, UNTIL)
    assert (page.pmids, page.truncated) == (["1"], False)
    assert (page.unmatched, page.unmatched_other) == ([], 0)


def test_an_empty_error_list_with_no_results_is_a_completed_search():
    body = search_xml(0, []).replace(
        b"</eSearchResult>", b"<ErrorList/></eSearchResult>"
    )
    page = source(Fake(lambda *_: ok(body))).search(["SynthRetina"], SINCE, UNTIL)
    assert page.pmids == []


def test_a_connection_error_is_not_retried():
    def answer(*_):
        raise ConnectionError("synthetic")

    transport = Fake(answer)
    with pytest.raises(PubMedError):
        source(transport).fetch(["1"])
    assert len(transport.urls) == 1


def test_rate_limit_spacing():
    clock = Clock()
    transport = Fake(results(500), clock)
    client = source(transport, clock)
    client.search(["SynthRetina"], SINCE, UNTIL)
    client.search(["SynthRetina"], SINCE, UNTIL)
    gaps = [b - a for a, b in zip(transport.times, transport.times[1:])]
    assert len(gaps) == 5
    assert all(gap >= 1 / 3 for gap in gaps)
    # No four requests start within any one second.
    assert all(
        later - earlier >= 1
        for earlier, later in zip(transport.times, transport.times[3:])
    )


def test_no_wait_when_requests_are_already_far_apart():
    clock = Clock()
    client = source(Fake(records), clock)
    client.fetch(["900000001"])
    clock.now += 5
    client.fetch(["900000001"])
    assert clock.sleeps == []


def slow(clock, answer, failures):
    """Each request times out `failures` times, using all its time, then works."""
    seen = []

    def respond(url, fields, timeout):
        seen.append(None)
        clock.now += timeout
        if len(seen) % (failures + 1):
            raise TimeoutError
        return answer(url, fields, timeout)

    return respond


@pytest.mark.parametrize("method", ["search", "fetch"])
def test_the_worst_case_fits_the_default_time_budget(method):
    clock = Clock()
    answer = results(500) if method == "search" else records
    transport = Fake(slow(clock, answer, failures=2), clock)
    client = source(transport, clock)
    began = clock()
    if method == "search":
        client.search(["SynthRetina"], SINCE, UNTIL)
    else:
        client.fetch([str(i) for i in range(1, 501)])
    assert len(transport.urls) == 9
    assert transport.timeouts == [15.0] * 9  # never cut short
    assert clock() - began <= pubmed_module.WORST_CASE_SECONDS
    assert pubmed_module.WORST_CASE_SECONDS <= pubmed_module.DEFAULT_MAX_SECONDS


@pytest.mark.parametrize("budget", [0, 0.5, 10, 15.5, 20, 40, 100])
def test_the_caller_can_bound_the_time(budget):
    clock = Clock()

    def hang(url, fields, timeout):
        clock.now += timeout
        raise TimeoutError

    transport = Fake(hang, clock)
    client = source(transport, clock, max_seconds=budget)
    began = clock()
    with pytest.raises(PubMedError):
        client.fetch(["1"])
    assert clock() - began <= budget + 1e-9
    assert all(0 < timeout <= 15 for timeout in transport.timeouts)


def test_the_time_budget_covers_all_pages_and_can_be_changed():
    clock = Clock()

    def answer(url, fields, timeout):
        clock.now += 8
        return results(500)(url, fields, timeout)

    transport = Fake(answer, clock)
    client = source(transport, clock)
    client.max_seconds = 12
    with pytest.raises(PubMedTimeout):
        client.search(["SynthRetina"], SINCE, UNTIL)
    assert len(transport.urls) == 2
    assert transport.timeouts[1] == pytest.approx(12 - 8)
    # Each call has its own budget.
    client.max_seconds = 60
    assert len(client.search(["SynthRetina"], SINCE, UNTIL).pmids) == 500


# --- hosts and redirects ---


@pytest.mark.parametrize(
    "url",
    [
        BASE + "esearch.fcgi",
        "https://EUTILS.ncbi.nlm.nih.gov/x",
        "https://eutils.ncbi.nlm.nih.gov:443/x",
    ],
)
def test_the_allowed_host_is_accepted(url):
    check_url(url)


BAD_URLS = [
    "http://eutils.ncbi.nlm.nih.gov/x",
    "ftp://eutils.ncbi.nlm.nih.gov/x",
    "https://eutils.ncbi.nlm.nih.gov.evil.example/x",
    "https://evil.example/eutils.ncbi.nlm.nih.gov",
    "https://evil.example/?h=https://eutils.ncbi.nlm.nih.gov",
    "https://xeutils.ncbi.nlm.nih.gov/x",
    "https://www.ncbi.nlm.nih.gov/x",
    "https://eutils.ncbi.nlm.nih.gov./x",
    "https://eutils.ncbi.nlm.nih.gov:8443/x",
    "https://user@eutils.ncbi.nlm.nih.gov/x",
    "https://user:pw@eutils.ncbi.nlm.nih.gov/x",
    "https://eutils.ncbi.nlm.nih.gov@evil.example/x",
    "https://evil.example\\@eutils.ncbi.nlm.nih.gov/x",
    "https://eutils.ncbi.nlm.nih.gov\\.evil.example/x",
    "https://eutils.ncbi.nlm.nih.gov\t.evil.example/x",
    "https://eutils.ncbi.nlm.nih.gov\n/x",
    " https://eutils.ncbi.nlm.nih.gov/x",
    "https://eutils.ncbi.nlm.nih。gov/x",
    "https://[eutils.ncbi.nlm.nih.gov/x",
    "//eutils.ncbi.nlm.nih.gov/x",
    "/x",
    "",
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_disallowed_host_refused(url):
    with pytest.raises(HostNotAllowed):
        check_url(url)

    def handler(request):
        raise AssertionError("the request was sent")

    with pytest.raises(HostNotAllowed):
        HttpxTransport(httpx.MockTransport(handler))(url, b"", 5)


def redirect(status, location):
    return Response(status, b"", location=location, synthetic=True)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/x",
        "https://eutils.ncbi.nlm.nih.gov.evil.example/x",
        "http://eutils.ncbi.nlm.nih.gov/x",
        "//evil.example/x",
        "https://user@eutils.ncbi.nlm.nih.gov/x",
        "/\\evil.example/x",
        "https://eutils.ncbi.nlm.nih.gov\r\n.evil.example/x",
    ],
)
def test_disallowed_host_refused_after_a_redirect(status, location):
    transport = Fake(lambda *_: redirect(status, location))
    with pytest.raises(HostNotAllowed):
        source(transport).fetch(["1"])
    assert transport.urls == [BASE + "efetch.fcgi"]


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("location", ["efetch2.fcgi", BASE + "efetch2.fcgi"])
def test_a_redirect_on_the_same_host_is_followed(status, location):
    answers = [redirect(status, location), ok(FIXTURE.read_bytes())]
    clock = Clock()
    transport = Fake(lambda *_: answers.pop(0), clock)
    assert len(source(transport, clock).fetch(["900000001"])) == 1
    assert transport.urls == [BASE + "efetch.fcgi", BASE + "efetch2.fcgi"]
    assert transport.sent[0] == transport.sent[1]
    assert transport.times[1] - transport.times[0] >= 1 / 3
    assert transport.timeouts[1] < 15  # one limit for the whole attempt


@pytest.mark.parametrize("status", [301, 302, 303])
def test_a_redirect_that_would_drop_the_request_body_is_refused(status):
    transport = Fake(lambda *_: redirect(status, "other.fcgi"))
    with pytest.raises(PubMedError, match=str(status)):
        source(transport).fetch(["1"])
    assert len(transport.urls) == 1


def test_a_redirect_without_a_location_is_an_error():
    with pytest.raises(PubMedError):
        source(Fake(lambda *_: redirect(307, None))).fetch(["1"])


def test_redirects_are_bounded():
    transport = Fake(lambda *_: redirect(307, "efetch.fcgi"))
    with pytest.raises(PubMedError, match="redirects"):
        source(transport).fetch(["1"])
    assert len(transport.urls) == 4


# --- recordings ---


def saved(folder):
    return [json.loads(p.read_text("utf-8")) for p in sorted(folder.iterdir())]


def test_record_then_replay(tmp_path):
    def answer(url, fields, timeout):
        if url.endswith("esearch.fcgi"):
            return ok(search_xml(3, IDS))
        return records(url, fields, timeout)

    first = source(Fake(answer), recordings=tmp_path)
    page = first.search(["SynthRetina"], SINCE, UNTIL)
    papers = first.fetch(page.pmids)
    assert len(saved(tmp_path)) == 2

    again = source(ReplayTransport(tmp_path), recordings=tmp_path)
    assert again.search(["SynthRetina"], SINCE, UNTIL) == page
    replayed = again.fetch(page.pmids)
    # The same papers, labelled as coming from a recording.
    assert [p.source for p in replayed] == ["pubmed:recorded"] * 3
    assert [p.model_copy(update={"source": "pubmed"}) for p in replayed] == papers
    assert all(p.synthetic for p in replayed)
    assert len(saved(tmp_path)) == 2  # a replay records nothing


def test_a_recording_holds_the_request_and_raw_response_only(tmp_path):
    source(Fake(records), recordings=tmp_path).fetch(["900000001"])
    (entry,) = saved(tmp_path)
    assert set(entry) == {"url", "request", "status", "location", "synthetic", "body"}
    assert entry["url"] == BASE + "efetch.fcgi"
    assert entry["request"] == (
        "db=pubmed&id=900000001&retmode=xml&tool=evidencepulse"
    )
    assert entry["synthetic"] is True
    import base64

    assert base64.b64decode(entry["body"]) == FIXTURE.read_bytes()
    assert [p.suffix for p in tmp_path.iterdir()] == [".json"]


def test_a_refused_redirect_target_is_not_stored(tmp_path):
    transport = Fake(lambda *_: redirect(307, "https://u:hunter2@evil.example/x"))
    with pytest.raises(HostNotAllowed):
        source(transport, recordings=tmp_path).fetch(["1"])
    assert "hunter2" not in next(tmp_path.iterdir()).read_text("utf-8")
    with pytest.raises(HostNotAllowed):
        source(ReplayTransport(tmp_path)).fetch(["1"])


@pytest.mark.parametrize(
    "request_it",
    [
        lambda c: c.fetch(["900000002"]),
        lambda c: c.fetch(["900000001", "900000002"]),
        lambda c: c.search(["SynthRetina"], SINCE, UNTIL),
    ],
)
def test_a_different_request_is_never_replayed(tmp_path, request_it):
    source(Fake(records), recordings=tmp_path).fetch(["900000001"])
    with pytest.raises(RecordingMissing):
        request_it(source(ReplayTransport(tmp_path)))


def test_a_changed_search_window_is_not_replayed(tmp_path):
    first = source(Fake(results(1)), recordings=tmp_path)
    first.search(["SynthRetina"], SINCE, UNTIL)
    with pytest.raises(RecordingMissing):
        source(ReplayTransport(tmp_path)).search(
            ["SynthRetina"], SINCE - timedelta(days=1), UNTIL
        )


def test_a_recording_is_replayed_as_often_as_it_was_made(tmp_path):
    source(Fake(records), recordings=tmp_path).fetch(["900000001"])
    client = source(ReplayTransport(tmp_path))
    client.fetch(["900000001"])
    with pytest.raises(RecordingMissing):
        client.fetch(["900000001"])


def test_every_response_is_kept_and_replayed_in_order(tmp_path):
    bodies = [search_xml(n, [str(i) for i in range(1, n + 1)]) for n in (1, 2)]
    answers = [Response(429, b"", synthetic=True), ok(bodies[0]), ok(bodies[1])]
    first = source(Fake(lambda *_: answers.pop(0)), recordings=tmp_path)
    pages = [first.search(["SynthRetina"], SINCE, UNTIL) for _ in range(2)]
    assert [e["status"] for e in saved(tmp_path)] == [429, 200, 200]
    again = source(ReplayTransport(tmp_path))
    assert [again.search(["SynthRetina"], SINCE, UNTIL) for _ in range(2)] == pages


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: e | {"request": e["request"].replace("900000001", "900000002")},
        lambda e: e | {"url": BASE + "esearch.fcgi"},
        lambda e: e | {"status": "200"},
        lambda e: e | {"body": "***"},
        lambda e: {k: v for k, v in e.items() if k != "synthetic"},
        lambda e: [],
        None,
    ],
)
def test_a_damaged_or_swapped_recording_is_refused(tmp_path, damage):
    source(Fake(records), recordings=tmp_path).fetch(["900000001"])
    (path,) = tmp_path.iterdir()
    changed = "{" if damage is None else json.dumps(damage(saved(tmp_path)[0]))
    path.write_text(changed, "utf-8")
    with pytest.raises(RecordingMissing):
        source(ReplayTransport(tmp_path)).fetch(["900000001"])


def test_a_recordings_folder_that_cannot_be_made_is_not_a_pubmed_failure(tmp_path):
    taken = tmp_path / "recordings"
    taken.write_text("a file, so no folder can be made here", "utf-8")
    transport = Fake(records)
    with pytest.raises(FileExistsError):
        source(transport, recordings=taken).fetch(["900000001"])
    assert len(transport.urls) == 1


@pytest.mark.parametrize("failure", [PermissionError, TimeoutError, ConnectionError])
def test_a_recording_that_cannot_be_saved_raises_its_own_error(
    tmp_path, monkeypatch, failure
):
    def refuse(*_):
        raise failure("synthetic disk failure")

    monkeypatch.setattr(pubmed_module.os, "replace", refuse)
    transport = Fake(records)
    with pytest.raises(failure, match="synthetic disk failure"):
        source(transport, recordings=tmp_path).fetch(["900000001"])
    assert len(transport.urls) == 1  # not treated as a request to try again


def test_the_recordings_folder_is_made(tmp_path):
    folder = tmp_path / "runs" / "1"
    source(Fake(records), recordings=folder).fetch(["900000001"])
    assert len(saved(folder)) == 1


# --- the real transport, over a mock network ---


def reply(status=200, body=b"", headers=None):
    # A streamed body, as from a real connection.
    return httpx.Response(status, headers=headers, content=iter([body]))


def test_httpx_transport_posts_the_form_and_nothing_personal():
    seen = []

    def handler(request):
        seen.append(request)
        return reply(body=b"<a/>")

    response = HttpxTransport(httpx.MockTransport(handler))(
        BASE + "efetch.fcgi", b"db=pubmed&id=1", 5
    )
    assert response == Response(200, b"<a/>")
    (request,) = seen
    assert (request.method, str(request.url)) == ("POST", BASE + "efetch.fcgi")
    assert request.content == b"db=pubmed&id=1"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert request.headers["accept-encoding"] == "identity"
    assert request.headers["user-agent"] == "evidencepulse"
    assert not {"cookie", "authorization", "from"} & set(request.headers)


def test_httpx_transport_does_not_follow_redirects():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return reply(307, headers={"location": "https://evil.example/x"})

    response = HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 5)
    assert (response.status, response.location) == (307, "https://evil.example/x")
    assert seen == [BASE + "a"]


@pytest.mark.parametrize("declared", [True, False])
def test_httpx_transport_bounds_the_response(monkeypatch, declared):
    monkeypatch.setattr(pubmed_module, "MAX_RESPONSE_BYTES", 100)
    pulled = []

    def chunks():
        for _ in range(1000):
            pulled.append(None)
            yield b"x" * 60

    def handler(request):
        headers = {"content-length": "60000"} if declared else None
        return httpx.Response(200, headers=headers, content=chunks())

    with pytest.raises(PubMedError, match="too large"):
        HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 5)
    assert len(pulled) == (0 if declared else 2)


def test_httpx_transport_refuses_a_compressed_response():
    def handler(request):
        return reply(body=b"\x1f\x8b", headers={"content-encoding": "gzip"})

    with pytest.raises(PubMedError, match="encoding"):
        HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 5)


@pytest.mark.parametrize(
    "raised, expected",
    [
        (httpx.ConnectTimeout, TimeoutError),
        (httpx.ReadTimeout, TimeoutError),
        (httpx.ConnectError, ConnectionError),
        (httpx.RemoteProtocolError, ConnectionError),
    ],
)
def test_httpx_transport_translates_errors(raised, expected):
    def handler(request):
        raise raised("synthetic", request=request)

    with pytest.raises(expected):
        HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 5)


def test_httpx_transport_gives_up_at_its_time_limit():
    release = threading.Event()

    def handler(request):
        release.wait(10)  # a stall that httpx's own timeouts do not see
        return reply()

    try:
        began = datetime.now()
        with pytest.raises(TimeoutError):
            HttpxTransport(httpx.MockTransport(handler))(BASE + "a", b"", 0.2)
        assert datetime.now() - began < timedelta(seconds=3)
    finally:
        release.set()
