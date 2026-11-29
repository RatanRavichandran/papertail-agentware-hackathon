"""Open-access full text as sections, and where those sections come from.

Full text is untrusted data, like every document. A source only ever returns
sections of the paper it is given. Nothing here decides whether a section may be
used: `investigate` runs the injection detector on every one first.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from xml.etree.ElementTree import Element

from evidencepulse.domain import Paper, PubMedError
from evidencepulse.intake import MAX_FILE_BYTES
from evidencepulse.pubmed import PubMed, _parse, _text

MAX_TEXT_CHARS = 2_000_000  # of all sections of one article, titles included
MAX_TITLE_DEPTH = 6  # headings kept in a subsection's title
MAX_PICKED = 6
MAX_PICKED_CHARS = 60_000
SNIPPET_CHARS = 400

_ROOT = "pmc-articleset"
_OWN_SECTION = frozenset(("sec", "table-wrap"))  # elements that are sections
# Elements whose text starts and ends a line.
_BLOCKS = frozenset(
    "p title list-item def-item caption label fn fig boxed-text disp-quote "
    "disp-formula statement".split()
)
# What pick_sections looks for in titles, as groups that take turns.
_WANTED = (("method",), ("result", "accuracy", "performance"))
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Section:
    id: str  # s1, s2 ... in document order
    title: str  # a subsection's title carries its parents'; a table's says Table
    text: str  # its own text only, one paragraph or table row on each line


# --- parsing ---


def _lines(element: Element, skip: tuple[Element, ...] = ()) -> str:
    """The element's text, a line for each block, without other sections."""
    return _text(
        element,
        breaks=_BLOCKS,
        skip=lambda child: child.tag in _OWN_SECTION or child in skip,
    )


def _table(wrap: Element) -> tuple[str, str]:
    """A table-wrap's title and text: caption, a line for each row, footnotes."""
    label = _text(wrap.find("label"))
    if not label:
        title = "Table"
    elif label.casefold().startswith("table"):
        title = label
    else:
        title = f"Table: {label}"
    lines = []
    caption = wrap.find("caption")
    if caption is not None:
        lines.append(_lines(caption))
    for row in wrap.iter("tr"):
        cells = [_text(cell) for cell in row if cell.tag in ("th", "td")]
        if any(cells):
            lines.append(" | ".join(cells))
    lines += [_lines(foot) for foot in wrap.findall("table-wrap-foot")]
    return title, "\n".join(line for line in lines if line)


def _walk(roots: list[Element]):
    """(title, text) of every section under these elements, in document order.

    A stack, not recursion, so that depth does not matter.
    """
    waiting = [(root, ()) for root in reversed(roots)]
    while waiting:
        element, parents = waiting.pop()
        if element.tag == "table-wrap":
            yield _table(element)
            continue  # nothing inside a table is a section of its own
        titles = parents
        if element.tag == "body":
            yield "Text", _lines(element)
        elif element.tag == "sec":
            heading = element.find("title")
            own = _text(heading)
            if own:
                titles = (*parents, own)[:MAX_TITLE_DEPTH]
            skip = () if heading is None else (heading,)
            yield " > ".join(titles) or "Section", _lines(element, skip)
        waiting += [(child, titles) for child in reversed(element)]


def _sections(article: Element) -> list[Section]:
    """The sections of one article's own body and floating tables.

    Back matter and sub-articles (other documents) are not read. No body, no
    sections.
    """
    body = article.find("body")
    if body is None:
        return []
    roots = [body, *article.findall("floats-group")]
    found: list[Section] = []
    size = 0
    for title, text in _walk(roots):
        if not text:
            continue
        size += len(title) + len(text)
        if size > MAX_TEXT_CHARS:
            raise PubMedError("the full text is too large")
        found.append(Section(f"s{len(found) + 1}", title, text))
    return found


def parse_sections(xml: bytes) -> list[Section]:
    """The sections of the first article in a PMC response.

    PubMedError if the XML cannot be read or the text is too large.
    """
    article = _parse(xml, _ROOT).find("article")
    return [] if article is None else _sections(article)


# --- choosing and searching ---


def pick_sections(sections: list[Section]) -> list[Section]:
    """Methods, results and tables: at most 6 sections and 60,000 characters.

    The three kinds take turns, so that many method subsections cannot crowd out
    the results and tables. A section that does not fit is left out whole. The
    chosen ones come back in document order.
    """
    groups: list[list[int]] = [[] for _ in range(len(_WANTED) + 1)]
    for index, section in enumerate(sections):
        title = section.title.casefold()
        if title.startswith("table"):
            groups[-1].append(index)
            continue
        for group, words in zip(groups, _WANTED):
            if any(word in title for word in words):
                group.append(index)
                break
    chosen: list[int] = []
    size = 0
    for turn in range(max(map(len, groups))):
        for group in groups:
            if turn >= len(group) or len(chosen) == MAX_PICKED:
                continue
            section = sections[group[turn]]
            length = len(section.title) + len(section.text)
            if size + length <= MAX_PICKED_CHARS:
                chosen.append(group[turn])
                size += length
    return [sections[index] for index in sorted(chosen)]


def search_sections(
    sections: list[Section], query: str, limit: int = 5
) -> list[tuple[str, str]]:
    """(section id, snippet) for sections whose text holds the query.

    Plain text, ignoring case: nothing in the query is a pattern.
    """
    wanted = query.strip().lower()
    found: list[tuple[str, str]] = []
    if not wanted:
        return found
    for section in sections:
        if len(found) >= limit:
            break
        at = section.text.lower().find(wanted)
        if at >= 0:
            start = max(0, at - SNIPPET_CHARS // 3)
            found.append((section.id, section.text[start : start + SNIPPET_CHARS]))
    return found


# --- sources ---


class FullTextSource(Protocol):
    def sections(self, paper: Paper) -> list[Section]:
        """The sections of this paper's full text, or [] if there is none.

        May raise PubMedError, OSError or ValueError.
        """
        ...


def _check_article(article: Element, paper: Paper) -> None:
    """Refuse an article that says it is not the one asked for."""
    expected = {"pmid": paper.pmid, "pmc": paper.pmcid, "pmcid": paper.pmcid}
    for item in article.findall("front/article-meta/article-id"):
        kind = item.get("pub-id-type")
        want = expected.get(kind)
        if want and _text(item).removeprefix("PMC") != want.removeprefix("PMC"):
            raise PubMedError("PubMed Central returned another article")


class PmcFullText:
    """The paper's own article from PubMed Central, by the PMCID of its record."""

    synthetic = False

    def __init__(self, pubmed: PubMed):
        self.pubmed = pubmed

    def sections(self, paper: Paper) -> list[Section]:
        if not paper.pmcid:
            return []
        articles = _parse(self.pubmed.fetch_fulltext(paper.pmcid), _ROOT).findall(
            "article"
        )
        if not articles:
            return []
        if len(articles) > 1:
            raise PubMedError("PubMed Central returned more than one article")
        _check_article(articles[0], paper)
        return _sections(articles[0])


class LocalFullText:
    """Synthetic full text from a folder of files named `<content hash>.xml`.

    For the sandbox. It serves synthetic papers only, so that an invented file
    can never be read as part of a real paper.
    """

    synthetic = True

    def __init__(self, directory: str | Path):
        self._folder = Path(directory)

    def sections(self, paper: Paper) -> list[Section]:
        if not paper.synthetic or not _HASH.fullmatch(paper.content_hash):
            return []
        try:
            with (self._folder / f"{paper.content_hash}.xml").open("rb") as file:
                data = file.read(MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return []
        if len(data) > MAX_FILE_BYTES:
            raise PubMedError("the full-text file is too large")
        return parse_sections(data)
