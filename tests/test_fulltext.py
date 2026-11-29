"""Full-text sections: parsing, choosing, searching and where they come from.

Every article, system and identifier here is invented and labelled synthetic.
"""

from urllib.parse import parse_qs

import pytest

from evidencepulse.domain import PubMedError
from evidencepulse.fulltext import (
    LocalFullText,
    PmcFullText,
    Section,
    parse_sections,
    pick_sections,
    search_sections,
)
from evidencepulse.pubmed import PubMed, Response

from helpers import pubmed_paper

FIXTURE_XML = b"""<?xml version="1.0"?>
<pmc-articleset><article>
 <front><article-meta>
  <article-id pub-id-type="pmid">900000001</article-id>
  <article-id pub-id-type="pmc">7000001</article-id>
 </article-meta></front>
 <body>
  <sec><title>Methods</title><p>SYNTHETIC outer text.</p>
   <sec><title>Analysis</title><p>SYNTHETIC inner text.</p></sec>
  </sec>
  <table-wrap><label>Table 1</label><caption><p>SYNTHETIC accuracy</p></caption>
   <table><thead><tr><th>Measure</th><th>Value</th></tr></thead>
    <tbody><tr><td>Sensitivity</td><td>91.0%</td></tr></tbody></table>
  </table-wrap>
 </body>
 <back><sec><title>Results of others</title><p>Not part of the body.</p></sec></back>
 <sub-article><body><sec><title>Results</title><p>Another document.</p></sec></body></sub-article>
</article></pmc-articleset>"""


def article(body: str) -> bytes:
    return f"<pmc-articleset><article><body>{body}</body></article></pmc-articleset>".encode()


# --- parsing ---


def test_sections_exclude_subsections_and_include_tables():
    found = parse_sections(FIXTURE_XML)
    assert [s.id for s in found] == ["s1", "s2", "s3"]
    assert "inner text" not in found[0].text
    assert "Sensitivity | 91.0%" in found[2].text


def test_titles_keep_their_parents_and_tables_say_so():
    found = parse_sections(FIXTURE_XML)
    assert [s.title for s in found] == ["Methods", "Methods > Analysis", "Table 1"]
    assert found[2].text.splitlines() == [
        "SYNTHETIC accuracy",
        "Measure | Value",
        "Sensitivity | 91.0%",
    ]


def test_no_body_means_no_sections():
    assert parse_sections(b"<pmc-articleset><article><front/></article></pmc-articleset>") == []


def test_blocks_are_separate_lines_and_tables_leave_their_section():
    found = parse_sections(article(
        "<sec><title>Results</title><p>First paragraph.</p><p>Second, 10<sup>3</sup>."
        "<table-wrap><table><tr><td>a</td><td>b</td></tr></table></table-wrap> After.</p>"
        "<list><list-item><p>One</p></list-item><list-item><p>Two</p></list-item></list></sec>"
    ))
    assert found[0].text.splitlines() == [
        "First paragraph.", "Second, 10^3. After.", "One", "Two",
    ]
    assert (found[1].title, found[1].text) == ("Table", "a | b")


def test_text_directly_in_the_body_and_floating_tables_are_read():
    xml = (
        b"<pmc-articleset><article><body><p>SYNTHETIC loose text.</p></body>"
        b"<floats-group><table-wrap><label>Table 2</label><table><tr><td>x</td></tr>"
        b"</table></table-wrap></floats-group></article></pmc-articleset>"
    )
    assert [(s.id, s.title, s.text) for s in parse_sections(xml)] == [
        ("s1", "Text", "SYNTHETIC loose text."),
        ("s2", "Table 2", "x"),
    ]


def test_deeply_nested_sections_do_not_overflow():
    xml = article("<sec>" * 3000 + "<p>deep</p>" + "</sec>" * 3000)
    assert [s.text for s in parse_sections(xml)] == ["deep"]


@pytest.mark.parametrize(
    "xml",
    [
        b"not xml",
        b"<html><body/></html>",
        b'<!DOCTYPE a [<!ENTITY x "y">]><pmc-articleset>&x;</pmc-articleset>',
    ],
)
def test_unusable_xml_is_a_pubmed_error(xml):
    with pytest.raises(PubMedError):
        parse_sections(xml)


def test_an_oversized_full_text_is_refused():
    with pytest.raises(PubMedError, match="too large"):
        parse_sections(article(f"<p>{'word ' * 500_000}</p>"))


# --- choosing and searching ---


def test_pick_sections_takes_relevant_titles_only():
    found = [
        Section("s1", "Introduction", "a"),
        Section("s2", "Materials and METHODS", "b"),
        Section("s3", "Results", "c"),
        Section("s4", "Diagnostic accuracy", "d"),
        Section("s5", "Algorithm performance", "e"),
        Section("s6", "Table 1", "f"),
        Section("s7", "Discussion", "g"),
    ]
    assert [s.id for s in pick_sections(found)] == ["s2", "s3", "s4", "s5", "s6"]


def test_pick_sections_keeps_every_kind_within_six():
    found = [Section(f"s{n}", f"Methods > part {n}", "m") for n in range(1, 9)]
    found += [Section("s9", "Results", "r"), Section("s10", "Table 1", "t")]
    picked = [s.id for s in pick_sections(found)]
    assert len(picked) == 6 and {"s9", "s10"} <= set(picked)
    assert picked == sorted(picked, key=lambda i: int(i[1:]))  # document order


def test_pick_sections_stays_within_the_character_limit():
    found = [
        Section("s1", "Methods", "m" * 40_000),
        Section("s2", "Results", "r" * 30_000),
        Section("s3", "Table 1", "t" * 100),
    ]
    picked = pick_sections(found)
    assert [s.id for s in picked] == ["s1", "s3"]
    assert sum(len(s.title) + len(s.text) for s in picked) <= 60_000


def test_search_is_plain_text_ignoring_case():
    found = [
        Section("s1", "Methods", "x" * 900 + " Per PATIENT analysis " + "y" * 900),
        Section("s2", "Results", "nothing here"),
        Section("s3", "Table 1", "per patient"),
    ]
    hits = search_sections(found, "per patient")
    assert [i for i, _ in hits] == ["s1", "s3"]
    assert "Per PATIENT" in hits[0][1] and len(hits[0][1]) <= 400
    assert search_sections(found, "per.patient") == []  # no regular expressions
    assert search_sections(found, "  ") == []
    assert [i for i, _ in search_sections(found, "per patient", limit=1)] == ["s1"]


# --- sources ---


def efetch(body: bytes):
    asked = []

    def transport(url, data, timeout):
        asked.append((url, parse_qs(data.decode("ascii"))))
        return Response(200, body, synthetic=True)

    return PubMed(transport, sleep=lambda _: None), asked


def paper(**changes):
    return pubmed_paper("900000001", "SYNTHETIC abstract").model_copy(
        update={"pmcid": "PMC7000001", **changes}
    )


def test_fetch_fulltext_asks_pmc_for_the_digits_only():
    pubmed, asked = efetch(FIXTURE_XML)
    assert pubmed.fetch_fulltext("PMC7000001") == FIXTURE_XML
    [(url, query)] = asked
    assert url == "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    assert query["db"] == ["pmc"] and query["id"] == ["7000001"]


@pytest.mark.parametrize(
    "pmcid", ["7000001", "PMC", "PMC1,2", "PMC1&db=x", "https://x.example", ""]
)
def test_fetch_fulltext_refuses_anything_but_a_pmcid(pmcid):
    pubmed, asked = efetch(FIXTURE_XML)
    with pytest.raises(ValueError):
        pubmed.fetch_fulltext(pmcid)
    assert asked == []


def test_pmc_source_reads_the_papers_own_article():
    pubmed, asked = efetch(FIXTURE_XML)
    assert len(PmcFullText(pubmed).sections(paper())) == 3
    assert len(asked) == 1


def test_pmc_source_asks_nothing_without_a_pmcid():
    pubmed, asked = efetch(FIXTURE_XML)
    assert PmcFullText(pubmed).sections(paper(pmcid=None)) == []
    assert asked == []


@pytest.mark.parametrize("changes", [{"pmid": "900000002"}, {"pmcid": "PMC7000002"}])
def test_pmc_source_refuses_another_article(changes):
    pubmed, _ = efetch(FIXTURE_XML)
    with pytest.raises(PubMedError, match="another article"):
        PmcFullText(pubmed).sections(paper(**changes))


def test_pmc_source_refuses_more_than_one_article():
    one = b"<article><body><p>SYNTHETIC</p></body></article>"
    pubmed, _ = efetch(b"<pmc-articleset>" + one + one + b"</pmc-articleset>")
    with pytest.raises(PubMedError, match="one article"):
        PmcFullText(pubmed).sections(paper())


def test_local_source_reads_the_file_named_by_the_content_hash(tmp_path):
    synthetic = paper()
    (tmp_path / f"{synthetic.content_hash}.xml").write_bytes(FIXTURE_XML)
    source = LocalFullText(tmp_path)
    assert source.synthetic is True
    assert len(source.sections(synthetic)) == 3
    assert source.sections(paper(content_hash="0" * 64)) == []  # no file


def test_local_source_never_serves_a_paper_that_is_not_synthetic(tmp_path):
    real = paper(synthetic=False)
    (tmp_path / f"{real.content_hash}.xml").write_bytes(FIXTURE_XML)
    assert LocalFullText(tmp_path).sections(real) == []


def test_local_source_reads_nothing_outside_its_folder(tmp_path):
    folder = tmp_path / "fulltext"
    folder.mkdir()
    (tmp_path / "outside.xml").write_bytes(FIXTURE_XML)
    assert LocalFullText(folder).sections(paper(content_hash="../outside")) == []
