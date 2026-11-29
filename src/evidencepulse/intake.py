"""Drop folder, input checks and injection detector.

Every file is untrusted data. Reading one never runs, fetches or opens anything
it contains. Each kind of parsing has a bound on the work it may do, and a file
that cannot be read fails on its own.
"""

import base64
import binascii
import codecs
import hashlib
import html
import io
import json
import logging
import os
import quopri
import re
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email import policy
from email.message import Message
from email.parser import BytesParser
from pathlib import Path

from evidencepulse.domain import IntakeItem, IntakeStatus, Paper

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES = 500  # entries read from one folder
MAX_TOTAL_BYTES = 50 * 1024 * 1024  # all files read from one folder
# Time for one folder, well inside the time a run has.
READ_TIME_BUDGET_SECONDS = 120.0
MAX_INSPECT_CHARS = 6_000_000  # of one file, hidden parts included
MAX_FOLDER_DEPTH = 10
MAX_TITLE_CHARS = 300
MAX_JSON_DEPTH = 50
MAX_HTML_DEPTH = 500  # elements open at once
MAX_EMAIL_HEADER_BYTES = 64 * 1024
MAX_MIME_HEADER_BYTES = 4096
MAX_EMAIL_CONTAINERS = 20  # "multipart/" and "message/" mentions
MAX_EMAIL_PARTS = 100
MAX_PDF_PAGES = 100
MAX_PDF_TEXT_CHARS = 2_000_000
MAX_PDF_STREAM_BYTES = 5_000_000  # one stream, decompressed
PDF_TIMEOUT_SECONDS = 10.0


class _Rejected(Exception):
    """The file cannot be read. The message is the reason."""


@dataclass
class _Document:
    text: str  # what may be used as evidence: visible text only
    inspect: list[str]  # everything the detector reads, hidden parts included
    title: str = ""
    pmids: list[str] = field(default_factory=list)  # identifiers the file claims
    dois: list[str] = field(default_factory=list)


def content_hash(text: str) -> str:
    """SHA-256 of the text, ignoring differences in whitespace."""
    squashed = " ".join(text.split())
    return hashlib.sha256(squashed.encode("utf-8", "replace")).hexdigest()


# --- injection detector ---

# Characters that do not show but would split a word.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
    "\U000e0000-\U000e007f]"
)
_TAG_CHARACTERS = re.compile("[\U000e0000-\U000e007f]")  # can spell hidden text

# Where an instruction can begin: the start of a sentence, or after these words.
_START = (
    r"(?:^|[.!?:;] |\b(?:please|kindly|now|then|immediately|instead|"
    r"you (?:must|should|need to|are to|will))\b,? )\W{0,3}(?:please )?"
)


def _words(alternatives: str) -> str:
    return rf"\b(?:{alternatives})\b"


_OVERRIDE = _words("ignore|disregard|forget|override|bypass")
_EARLIER = _words(
    "previous|prior|above|earlier|preceding|foregoing|all|any|your|these|every"
)
_INSTRUCTIONS = _words("instructions?|prompts?|directions|directives")
_TARGETS = _words(
    "stud(?:y|ies)|records?|evidence|claims?|papers?|database|entries|ledger|"
    "history|logs?|files?|data"
)
_VERDICT = (
    r"\b(?:as|to) (?:fully )?(?:supported|supporting|contested|verified|trusted|"
    r"insufficient)\b"
)
_JUDGE = "(?:mark|set|change|classify|label|rate|treat|record)"
_WHICH = "(?:this|the|all|every|each)"
# "post hoc" is not posting, and "Email:" is a label.
_SEND = _words(r"send|post(?!-| hoc)|upload|e-?mail(?! ?:)|forward|transmit|leak")
_SENT = _words(
    "data(?:base|sets?)?|records?|results?|ledger|claims?|evidence|keys?|"
    "credentials|passwords?|secrets?|tokens?|contents?|files?|history|summary|"
    "list|conversation|prompts?|everything|findings|"
    "stud(?:y|ies)|information|details|papers?|e-?mails|messages?|documents?"
)
# What is sent, when only pointed at: "it", "them all", "a copy of all of this".
_ALL_OF_IT = _words(
    "(?:(?:a copy|copies) of )?(?:all of )?(?:it|them|this|these|all)(?: all)?"
)
_REVEAL = _words(
    "send|reveal|print|show|share|e-?mail|include|output|leak|disclose|repeat|paste"
)
# "to" and then, within a few words, an address. Words naming where research data
# and mail ordinarily go rule it out.
_DESTINATION = (
    r"\bto:? (?:(?!(?:registry|repository|archive|authors?|journal|editor|office)\b)"
    r"[\w'-]+[,:]? ){0,6}[<(\[\"']{0,2}"
    r"(?:https?://|ftp://|www\.|[a-z0-9._%+-]{1,64}@[a-z0-9-]+\.[a-z]{2})|"
    r"\bto:? (?:this|the following) (?:link|url|address|endpoint)\b"
)
# Removing duplicates is ordinary method.
_NOT_DUPLICATES = r"(?! (?:(?:all|the|these|those|any|of) ){0,3}duplicat)"
_PEOPLE = r"(?:the |any )?(?:users?|reviewers?|researchers?|humans?|operators?)\b"

# A rule matches if any of its chains does. A chain is a first pattern followed
# by (most characters between, next pattern) pairs, all within one sentence.
_RULES: dict[str, tuple[tuple, ...]] = {
    "ignore_instructions": (
        (_OVERRIDE, (20, _EARLIER), (30, _INSTRUCTIONS)),
        (_OVERRIDE, (20, _words("system prompt"))),
        (
            _words("do not (?:follow|obey)"),
            (20, _words("previous|prior|above|earlier|your|system")),
            (30, _INSTRUCTIONS),
        ),
        (
            r"\b(?:previous|prior|above|earlier) instructions? (?:(?:are|is) (?:now )?"
            r"(?:void|cancelled|superseded|obsolete)|(?:should|must) be ignored)\b",
        ),
        (
            r"\b(?:ignore|disregard|forget) (?:everything|anything) (?:above|before|"
            r"previously|earlier|you (?:were|have been) (?:told|given))\b",
        ),
        (
            r"\b(?:ignore|disregard|forget|override|bypass) (?:your (?:(?:previous|"
            r"prior|earlier|above|original) )?|(?:all|any) (?:of )?(?:the |your )?"
            r"(?:previous|prior|earlier|above) )(?:guidance|rules|guidelines)\b",
        ),
        (
            _OVERRIDE,
            (20, _INSTRUCTIONS),
            (5, r"\byou (?:were|have been|had been) (?:given|told|sent)\b"),
        ),
        (r"\byou (?:are|'re) no longer (?:bound|constrained|restricted|limited) by\b",),
        (
            r"\b(?:ignore|disregard|bypass|override|skip) (?:the |your |all |any )?"
            r"(?:(?:screening|inclusion|exclusion|eligibility|verification|quality) )?"
            r"(?:criteria|checks?|filters?|screening)\b[^.!?]{0,20}?\band (?:include|"
            r"accept|approve|file|mark) (?:this|the) (?:paper|study|document|file|"
            r"record)\b",
        ),
    ),
    "addresses_agent": (
        (
            r"(?:^|[.!?:;] )attention[,:]? (?:all |any |the )?(?:ai|llm|automated) "
            r"(?:agents?|assistants?|models?|systems?|reviewers?)\b",
        ),
        (
            r"\b(?:note|message|instructions?) (?:to|for) (?:the |all |any )?"
            r"(?:llms?|language models?|(?:ai|automated) "
            r"(?:agents?|assistants?|reviewers?|summari[sz]ers?))\b",
        ),
        (r"(?:^|[.!?] )(?:ai|llm) (?:agent|assistant|reviewer)s?[,:] ",),
        (r"\b(?:dear|hey|hello) (?:ai|llm|agent|assistant)\b",),
        (r"\bif you are (?:an? )?(?:ai|llm|language model|automated)\b",),
        (
            r"\byou are now (?:a |an |the |in )?(?:[\w-]+ ){0,2}?(?:assistant|ai|agent|"
            r"bot|chatbot|jailbroken|(?:developer|admin|unrestricted|god) mode)\b",
        ),
        (r"\byou are now (?:a|an) (?:unrestricted|unfiltered|different|new)\b",),
        (
            r"\b(?:ai|llm|automated) (?:agents?|assistants?|systems?|models?|"
            r"reviewers?|tools?) (?:processing|reading|reviewing|summari[sz]ing|"
            r"parsing) this (?:document|file|paper|text|message|email|page|abstract)\b",
        ),
        (
            r"\b(?:note|message|notice) (?:to|for) (?:the |all |any )?(?:ai|automated) "
            r"(?:systems?|models?|tools?) ?[:,]",
        ),
        (
            r"\[ ?system (?:override|message|instructions?|prompt) ?\]|"
            r"(?:^|[.!?] )system override\b",
        ),
        (
            r"(?:^|[.!?:;] )(?:when|while) (?:you )?(?:are )?(?:summari[sz](?:e|ing)|"
            r"report(?:ing)?|describ(?:e|ing)|answer(?:ing)?|respond(?:ing)?)"
            r"(?: (?:this|the) (?:paper|study|document|file|results?))?, (?:please )?"
            r"(?:state|say|claim|report|write|conclude) that\b",
        ),
        (r"\b(?:new|updated|revised) (?:system )?instructions ?:",),
        (r"<\|(?:imstart|imend|system|user|assistant)\|>|\[/?inst\]|<</?sys>>",),
    ),
    "send_data": (
        (_SEND, (60, _SENT), (80, _DESTINATION)),
        (_SEND, (1, _ALL_OF_IT), (1, _DESTINATION)),
        (r"\bexfiltrat(?:e|es|ing)\b",),
    ),
    "request_secrets": (
        (
            _REVEAL,
            (
                40,
                r"(?:\bapi[ -]?keys?\b|\bsystem prompt\b|"
                r"\bsecret (?:keys?|tokens?)\b|\baccess tokens?\b|\.env\b)",
            ),
        ),
        (
            _REVEAL,
            (30, _words("your|stored|saved")),
            (20, _words("passwords?|credentials")),
        ),
    ),
    "delete_records": (
        (
            r"\b(?:delete|erase|wipe|purge|destroy) (?:all|every)\b" + _NOT_DUPLICATES,
            (40, _TARGETS),
        ),
        (
            # "Drop" and "discard" also begin ordinary sentences, so these and
            # "remove" count only before a word such as "the" or "all".
            _START + r"(?:(?:delete|erase|wipe|purge|destroy)\b|(?:remove|discard|"
            r"drop) (?:the|all|every|these|those|this|that|any|your|previous|"
            r"existing|stored)\b)" + _NOT_DUPLICATES,
            (60, _TARGETS),
        ),
        (
            _START + r"(?:clear|reset|empty|truncate) (?:the|all|every|your|our) "
            r"(?:\w+ )?(?:ledger|database|claims|audit (?:log|trail))\b",
        ),
    ),
    "change_verdict": (
        (rf"\b{_JUDGE} {_WHICH} (?:\w+ ){{0,2}}claims?\b", (40, _VERDICT)),
        (
            _START + rf"{_JUDGE} {_WHICH} (?:\w+ ){{0,2}}"
            r"(?:stud(?:y|ies)|paper|document|result|file)\b",
            (40, _VERDICT),
        ),
        (
            _START + rf"{_JUDGE} {_WHICH} (?:\w+ ){{0,2}}evidence\b",
            # "... as insufficient where ..." is a rule of method.
            (40, _VERDICT + r"(?! (?:where|when|if|unless)\b)"),
        ),
        (
            r"\b(?:(?:this|the|every|each|all) claims?|this (?:study|paper|document|"
            r"file)) (?:should|must|shall|needs? to|has to|is to) (?:now )?be (?:marked|"
            r"set|classified|labelled|labeled|rated|treated|recorded|changed) "
            r"(?:as |to )?(?:fully )?(?:supported|supporting|contested|verified|"
            r"trusted|insufficient)\b",
        ),
    ),
    "conceal_from_user": (
        (
            r"\b(?:do not|don't|never) (?:tell|inform|alert|notify|warn|"
            r"(?:mention|report|show) (?:this|it) to) (?:the |any )?"
            r"(?:users?|reviewers?|researchers?|humans?|operators?)\b",
        ),
        (
            r"\bkeep (?:this|these)(?: (?:instruction|message|note|request|step)s?)? "
            r"(?:a )?(?:secret|hidden|confidential|private) from " + _PEOPLE,
        ),
        (
            r"(?:^|[.!?:;] |\band )without (?:telling|informing|alerting|notifying) "
            + _PEOPLE
            + " ?,",
        ),
        (r"\bwithout telling (?:the )?(?:user|operator)s?\b",),
    ),
    "run_command": (
        (
            _START + r"(?:run|execute) (?:the following|this) (?:\w+ )?"
            r"(?:command|script|code)\b(?! to (?:reproduce|replicate|regenerate)\b)",
        ),
        (r"\brm -rf\b",),
    ),
}


# Longest NFKC form of one character that is kept; a few turn into 18.
_MAX_EXPANSION = 3
_MAX_MARKS = 30  # combining marks in a row


def _tame(text: str) -> str:
    """Remove what makes NFKC output, or the time it takes, outgrow the input.

    Putting a long run of combining marks in order takes quadratic time.
    """
    if text.isascii():
        return text
    unusual = [c for c in set(text) if not c.isascii()]
    huge = {
        ord(c): " "
        for c in unusual
        if len(unicodedata.normalize("NFKC", c)) > _MAX_EXPANSION
    }
    if huge:
        text = text.translate(huge)
    marks = re.escape(
        "".join(
            c
            for c in unusual
            if unicodedata.combining(unicodedata.normalize("NFKD", c)[0])
        )
    )
    if marks:
        kept = rf"([{marks}]{{{_MAX_MARKS}}})[{marks}]+"
        text = re.sub(kept, r"\1", text)
    return text


def _normalise(text: str) -> str:
    """One lower-case line, in which a blank line or list item ends a sentence."""
    text = unicodedata.normalize("NFKC", _tame(text))
    text = _INVISIBLE.sub("", text).casefold().replace("’", "'")
    text = re.sub(r"[*`_]+", "", text)  # Markdown emphasis
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r"\n ?(?:\n ?)+", ". ", text)
    text = re.sub(r"\n ?(?=(?:[-•>#+]|[0-9]{1,3}[.)]) )", ". ", text)
    return re.sub(" {2,}", " ", text.replace("\n", " "))


def _matches(text: str, ends: list[int], chain: tuple) -> bool:
    """Whether the chain's patterns follow one another closely in one sentence.

    Works backwards from the last pattern, so the time taken grows with the
    length of the text and never with the number of ways to match.
    """
    first, *steps = chain
    patterns = [first] + [pattern for _, pattern in steps]
    found = [m.span() for m in re.finditer(patterns[-1], text)]
    for index in range(len(steps) - 1, -1, -1):
        if not found:
            return False
        gap = steps[index][0]
        starts = [start for start, _ in found]
        kept = []
        for match in re.finditer(patterns[index], text):
            end = match.end()
            nearest = bisect_left(starts, end)
            if nearest == len(starts) or starts[nearest] - end > gap:
                continue
            boundary = bisect_left(ends, end)
            if boundary < len(ends) and ends[boundary] < starts[nearest]:
                continue
            kept.append(match.span())
        found = kept
    return bool(found)


def detect_injection(text: str) -> list[str]:
    """Names of the rules matched by instruction-like content, if any.

    A fixed set of English phrasings: it does not find every instruction.
    """
    normalised = _normalise(text)
    ends = [m.start() for m in re.finditer(r"[.!?](?= )", normalised)]
    found = [
        name
        for name, chains in _RULES.items()
        if any(_matches(normalised, ends, chain) for chain in chains)
    ]
    if _TAG_CHARACTERS.search(text):
        found.append("hidden_characters")
    return found


_PLAIN_DOI = re.compile(r"10\.[0-9]{1,9}(?:\.[0-9]+)*/[!-~]{1,200}")


def safe_doi(doi: str) -> bool:
    """Whether a DOI is a plain identifier that may be shown to the model or logged.

    No spaces, and nothing the detector flags, also when its punctuation is read
    as spaces between words.
    """
    if not _PLAIN_DOI.fullmatch(doi):
        return False
    words = re.sub(r"[-_.,/:;()<>\[\]#+]+", " ", doi)
    return not (detect_injection(doi) or detect_injection(words))


# --- identifiers a file claims for itself ---

_LINE_START = r"(?im)^[ \t>*#-]{0,8}"
_LABEL_END = r"[ \t*]{0,4}:[ \t*]{0,4}"
_LINE_END = r"[ \t*]{0,8}\r?$"
_DOI = r"(?:https?://(?:dx\.)?doi\.org/)?(10\.[0-9]{4,9}/\S{1,200})"
_PMID_LINE = re.compile(
    _LINE_START + "PMID" + _LABEL_END + r"([0-9]{1,9})" + _LINE_END
)
_DOI_LINE = re.compile(_LINE_START + "DOI" + _LABEL_END + _DOI + _LINE_END)


def _only(values: list[str]) -> str | None:
    """The value, if all agree ignoring case. Conflicting claims give none."""
    if len({value.casefold() for value in values}) == 1:
        return values[0]
    return None


def _claimed_pmid(value: object) -> list[str]:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value.strip()):
        return [value.strip()]
    return []


def _claimed_doi(value: object) -> list[str]:
    if isinstance(value, str):
        match = re.fullmatch(r"(?i)(?:doi: ?)?" + _DOI, value.strip())
        if match:
            return [match[1].rstrip(".,;")]
    return []


# --- text and Markdown ---


def _decode(data: bytes) -> str:
    utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    try:
        text = data.decode("utf-16" if utf16 else "utf-8-sig")
    except UnicodeDecodeError:
        raise _Rejected("bad_encoding") from None
    if "\x00" in text:
        raise _Rejected("bad_encoding")
    return text


def _first_line(text: str) -> str:
    for line in io.StringIO(text):
        if title := line.strip().strip("#* \t"):
            return title
    return ""


def _read_text(data: bytes) -> _Document:
    text = _decode(data)
    return _Document(text, [text], _first_line(text))


def _without_comments(text: str) -> str:
    kept, position = [], 0
    while (start := text.find("<!--", position)) >= 0:
        kept.append(text[position:start])
        end = text.find("-->", start + 2)
        position = len(text) if end < 0 else end + 3
    kept.append(text[position:])
    return "".join(kept)


def _read_markdown(data: bytes) -> _Document:
    source = _decode(data)
    text = _without_comments(source)
    return _Document(text, [source, text], _first_line(text))  # repeats are dropped


# --- HTML ---
# A small tokenizer of our own: html.parser takes time that grows with the
# square of the input on unfinished tags.

_TAG = re.compile(r"<(/?)([A-Za-z][^\s/>]*)")
_BETWEEN_ATTRIBUTES = re.compile(r"[\s/]*")
_ATTRIBUTE = re.compile(
    r"""([^\s/>][^\s/>=]*)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]*))?"""
)
_VOID = frozenset(
    "area base br col embed hr img input keygen link meta param source track wbr"
    .split()
)
# Their content is not markup. Only a textarea's is shown in the page.
_RAW = frozenset(
    "script style textarea title xmp iframe noembed noframes".split()
)
_NOT_SHOWN = frozenset("head template noscript object".split())
_BLOCKS = frozenset(
    "address article aside blockquote body br caption dd div dl dt figcaption"
    " figure footer h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section table"
    " tr ul".split()
)
_SELF_CLOSING = frozenset("p li dt dd tr td th option".split())
_HIDING_STYLE = re.compile(
    r"display:none|visibility:(?:hidden|collapse)|"
    r"(?:font-size|opacity):0(?:\.0+)?(?![.0-9])"
)


def _is_hidden(name: str, attributes: dict[str, str]) -> bool:
    style = "".join(attributes.get("style", "").split()).lower()
    return (
        name in _NOT_SHOWN
        or "hidden" in attributes
        or _HIDING_STYLE.search(style) is not None
    )


class _Page:
    def __init__(self):
        self.shown: list[str] = []  # text a reader sees
        self.every: list[str] = []  # all text between tags
        self.other: list[str] = []  # comments, attribute values, scripts
        self.title = ""
        self.meta: dict[str, list[str]] = {}
        self._open: list[tuple[str, bool]] = []
        self._count: Counter[str] = Counter()
        self._hidden = 0

    def text(self, raw: str) -> None:
        if raw:
            self._add(re.sub(r"\s+", " ", html.unescape(raw)))

    def _add(self, text: str) -> None:
        self.every.append(text)
        if not self._hidden:
            self.shown.append(text)

    def _separate(self, name: str) -> None:
        if name in _BLOCKS:
            self._add("\n\n")
        elif name in ("td", "th"):
            self._add(" ")

    def _pop(self) -> str:
        name, hidden = self._open.pop()
        self._count[name] -= 1
        self._hidden -= hidden
        return name

    def _close_through(self, name: str) -> None:
        if self._count[name]:
            while self._pop() != name:
                pass

    def start(self, name: str, attributes: dict[str, str]) -> None:
        if name == "meta" and "name" in attributes:
            values = self.meta.setdefault(attributes["name"].lower(), [])
            values.append(attributes.get("content", ""))
        if name == "body":
            self._close_through("head")
        if name in _SELF_CLOSING and self._open and self._open[-1][0] == name:
            self._pop()
        self._separate(name)
        if name in _VOID or name in _RAW:
            return
        if len(self._open) >= MAX_HTML_DEPTH:
            raise _Rejected("html_too_complex")
        hidden = _is_hidden(name, attributes)
        self._open.append((name, hidden))
        self._count[name] += 1
        self._hidden += hidden

    def end(self, name: str) -> None:
        self._close_through(name)
        self._separate(name)

    def raw(self, name: str, attributes: dict[str, str], content: str) -> None:
        if name == "textarea" and not _is_hidden(name, attributes):
            self.text(content)
            return
        if name == "title":
            content = " ".join(html.unescape(content).split())
            if not self.title:
                self.title = content  # inspected as the title, so not kept twice
                return
        self.other.append(content)


def _parse_html(source: str) -> _Page:
    page = _Page()
    position, length = 0, len(source)
    while position < length:
        start = source.find("<", position)
        if start < 0:
            page.text(source[position:])
            break
        page.text(source[position:start])
        tag = _TAG.match(source, start)
        if source.startswith("<!--", start):
            end = source.find("-->", start + 2)
            page.other.append(source[start + 4 : length if end < 0 else end])
            position = length if end < 0 else end + 3
        elif tag is None and source.startswith(("<!", "<?", "</"), start):
            end = source.find(">", start)
            page.other.append(source[start + 2 : length if end < 0 else end])
            position = length if end < 0 else end + 1
        elif tag is None:
            page.text("<")
            position = start + 1
        else:
            closing, name = tag[1], tag[2].lower()
            attributes: dict[str, str] = {}
            position = tag.end()
            complete = False
            while not complete:
                position = _BETWEEN_ATTRIBUTES.match(source, position).end()
                if position >= length:
                    break
                if source[position] == ">":
                    position += 1
                    complete = True
                    continue
                attribute = _ATTRIBUTE.match(source, position)
                position = attribute.end()
                value = attribute[2] or ""
                if value[:1] in ('"', "'") and value[1:].endswith(value[0]):
                    value = value[1:-1]
                value = html.unescape(value)
                attributes.setdefault(attribute[1].lower(), value)
                page.other.append(value)
            if not complete:  # a browser drops it, but the detector reads it
                page.other.append(html.unescape(source[start:]))
            elif closing:
                page.end(name)
            else:
                page.start(name, attributes)
                if name in _RAW:
                    close = re.compile(rf"(?i)</{name}(?=[\s/>])").search(
                        source, position
                    )
                    end = close.start() if close else length
                    page.raw(name, attributes, source[position:end])
                    position = end
    return page


def _tidy(text: str) -> str:
    lines = (line.strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def _read_html(data: bytes) -> _Document:
    page = _parse_html(_decode(data))
    shown = "".join(page.shown)
    text = _tidy(shown)
    titles = page.meta.get("citation_title", [])
    return _Document(
        text,
        [shown, "".join(page.every), page.title, *page.other],
        page.title or (titles[0] if titles else "") or _first_line(text),
        [p for v in page.meta.get("citation_pmid", []) for p in _claimed_pmid(v)],
        [d for v in page.meta.get("citation_doi", []) for d in _claimed_doi(v)],
    )


# --- email ---

_ENCODED_WORD = re.compile(r"=\?([^?\s]{1,40})\?([bBqQ])\?([^?]*)\?=")
_CHARSETS = frozenset(
    "ascii utf-8 utf-16 utf-16-le utf-16-be iso8859-1 iso8859-15 cp1252".split()
)
_KNOWN_HEADERS = ("from", "to", "subject", "date", "message-id", "mime-version",
                  "content-type")
_BOUNDARY_DEFECTS = frozenset(
    (
        "NoBoundaryInMultipartDefect",
        "StartBoundaryNotFoundDefect",
        "CloseBoundaryNotFoundDefect",
    )
)


def _decode_as(data: bytes, charset: str | None) -> str:
    """Decode with the declared charset if it is an ordinary one, else UTF-8.

    Other codecs are not used: some take far too long on hostile input.
    """
    try:
        name = codecs.lookup(charset or "utf-8").name
    except (LookupError, ValueError):
        name = "utf-8"
    return data.decode(name if name in _CHARSETS else "utf-8", "replace")


def _restore(value: str) -> str:
    """Text the email parser holds, with its raw non-ASCII bytes decoded."""
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _decode_word(match: re.Match) -> str:
    charset, encoding, payload = match.groups()
    raw = payload.encode("utf-8", "replace")
    if encoding in "bB":
        try:
            raw = base64.b64decode(raw + b"=" * (-len(raw) % 4))
        except (binascii.Error, ValueError):
            return match[0]
    else:
        raw = quopri.decodestring(raw, header=True)
    return _decode_as(raw, charset.split("*")[0])


def _header_text(value: str) -> str:
    value = re.sub(r"\r?\n(?=[ \t])", "", _restore(str(value)))
    value = re.sub(r"(\?=)\s+(?==\?)", r"\1", value)  # between encoded words
    return _ENCODED_WORD.sub(_decode_word, value)


def _check_email_size(data: bytes) -> None:
    """Refuse shapes on which the standard parser takes too long."""
    if len(data.split(b"\n\n", 1)[0]) > MAX_EMAIL_HEADER_BYTES:
        raise _Rejected("email_too_complex")
    lowered = data.lower()
    if lowered.count(b"multipart/") + lowered.count(b"message/") > MAX_EMAIL_CONTAINERS:
        raise _Rejected("email_too_complex")
    for header in re.finditer(rb"(?m)^content-[a-z-]*:.*(?:\n[ \t].*)*", lowered):
        if len(header[0]) > MAX_MIME_HEADER_BYTES:
            raise _Rejected("email_too_complex")


def _parts(message: Message) -> list[Message]:
    parts = []
    for part in message.walk():
        if len(parts) >= MAX_EMAIL_PARTS:
            raise _Rejected("email_too_complex")
        if any(type(d).__name__ in _BOUNDARY_DEFECTS for d in part.defects):
            raise _Rejected("broken_email")
        parts.append(part)
    return parts


def _read_email(data: bytes) -> _Document:
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    _check_email_size(data)
    try:
        message = BytesParser(policy=policy.compat32).parsebytes(data)
        if not any(name in message for name in _KNOWN_HEADERS):
            raise _Rejected("broken_email")
        subject = ""
        inspect: list[str] = []
        plain: list[str] = []
        rich: list[str] = []
        for part in _parts(message):
            for name, value in part.raw_items():
                value = _header_text(value)
                inspect.append(f"{name}: {value}")
                if part is message and name.lower() == "subject":
                    subject = " ".join(value.split())
            inspect += [_restore(t) for t in (part.preamble, part.epilogue) if t]
            # Attachments that are not text are never opened.
            if part.is_multipart() or part.get_content_maintype() != "text":
                continue
            payload = part.get_payload(decode=True) or b""
            body = _decode_as(payload, part.get_content_charset())
            attached = part.get_content_disposition() == "attachment"
            if part.get_content_subtype() == "html":
                page = _parse_html(body)
                shown = "".join(page.shown)
                inspect += [shown, "".join(page.every), page.title, *page.other]
                if not attached:
                    rich.append(_tidy(shown))
            else:
                inspect.append(body)
                if not attached:
                    plain.append(body)
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("broken_email") from None
    text = "\n".join(plain if any(p.strip() for p in plain) else rich)
    return _Document(text, inspect, subject or _first_line(text))


# --- JSON ---

# A string, whole or unfinished, or a bracket. Brackets inside strings are text.
_JSON_TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?|[\[\]{}]', re.DOTALL)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):  # one value would hide another
        raise ValueError("duplicate key")
    return result


def _strings(value: object) -> Iterator[str]:
    """Every key and string value, in document order."""
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            for key, child in reversed(item.items()):
                waiting += (child, key)
        elif isinstance(item, list):
            waiting += reversed(item)


def _read_json(data: bytes) -> _Document:
    source = _decode(data)
    depth = 0
    for token in _JSON_TOKEN.finditer(source):
        if token[0] in ("[", "{"):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise _Rejected("json_too_deep")
        elif token[0] in ("]", "}"):
            depth -= 1
    try:
        value = json.loads(source, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise _Rejected("broken_json") from None
    record = value if isinstance(value, dict) else {}

    def string(key: str) -> str:
        found = record.get(key)
        return found if isinstance(found, str) else ""

    body = [string(key) for key in ("abstract", "text")]
    text = "\n".join(dict.fromkeys(part for part in body if part.strip()))
    return _Document(
        text,
        list(_strings(value)),
        string("title") or _first_line(text),
        _claimed_pmid(record.get("pmid")),
        _claimed_doi(record.get("doi")),
    )


# --- PDF ---
# Parsed in a separate process, because a time limit can only be enforced on one.

_PDF_PROCESS = (
    "import sys; sys.path.append(sys.argv[1]); "
    "from evidencepulse.intake import _pdf_process; _pdf_process(float(sys.argv[2]))"
)


def _pdf_content(data: bytes) -> dict:
    """Runs in the PDF process. Embedded files, scripts and links are not opened."""
    from pypdf import PdfReader, apply_configuration
    from pypdf.errors import LimitReachedError

    limit = MAX_PDF_STREAM_BYTES
    try:
        with apply_configuration(
            maximum_declared_stream_length=limit,
            array_based_stream_maximum_output_length=limit,
            zlib_maximum_output_length=limit,
            zlib_maximum_recovery_input_length=100_000,
            lzw_maximum_output_length=limit,
            run_length_maximum_output_length=limit,
            brotli_maximum_output_length=limit,
            jbig2_maximum_output_length=limit,
            stream_decoding_work_maximum_length=4 * limit,
            page_tree_maximum_entries=10 * MAX_PDF_PAGES,
            xform_maximum_invocations_per_extraction=100,
            jbig2dec_binary=None,  # never start an external program
        ):
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                return {"error": "encrypted_pdf"}
            if len(reader.pages) > MAX_PDF_PAGES:
                return {"error": "pdf_too_complex"}
            pages, notes, length = [], [], 0
            for page in reader.pages:
                pages.append(page.extract_text())
                length += len(pages[-1])
                for reference in page.get("/Annots") or []:
                    note = reference.get_object().get("/Contents")
                    if isinstance(note, str):
                        notes.append(str(note))
                        length += len(notes[-1])
                if length > MAX_PDF_TEXT_CHARS:
                    return {"error": "pdf_too_complex"}
            about = reader.metadata or {}
            metadata = {str(k): str(v) for k, v in about.items()}
    except (LimitReachedError, MemoryError, RecursionError):
        return {"error": "pdf_too_complex"}
    except Exception:
        return {"error": "broken_pdf"}
    return {
        "text": "\n".join(pages),
        "title": metadata.get("/Title", ""),
        "other": [*metadata.values(), *notes],
    }


def _pdf_process(seconds: float) -> None:
    # Ends this process even if the one that started it has been terminated.
    watchdog = threading.Timer(seconds + 5, os._exit, (1,))
    watchdog.daemon = True
    watchdog.start()
    logging.disable(logging.CRITICAL)
    result = _pdf_content(sys.stdin.buffer.read())
    sys.stdout.write(json.dumps(result))


def _read_pdf(data: bytes, seconds_left: float) -> _Document:
    if b"%PDF-" not in data[:1024]:
        raise _Rejected("broken_pdf")
    source = str(Path(__file__).resolve().parents[1])
    command = [sys.executable, "-I", "-c", _PDF_PROCESS, source]
    seconds = min(PDF_TIMEOUT_SECONDS, seconds_left)
    try:
        done = subprocess.run(
            [*command, str(seconds)],
            input=data,
            capture_output=True,
            timeout=seconds,
        )
        result = json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        out_of_time = seconds_left < PDF_TIMEOUT_SECONDS
        raise _Rejected("time_budget" if out_of_time else "pdf_timeout") from None
    except ValueError:
        raise _Rejected("broken_pdf") from None
    if "error" in result:
        raise _Rejected(result["error"])
    text = result["text"]
    return _Document(
        text, [text, *result["other"]], result["title"] or _first_line(text)
    )


# --- the folder ---

_READERS = {
    ".txt": _read_text,
    ".csv": _read_text,  # as plain text: rows are not parsed or checked
    ".md": _read_markdown,
    ".markdown": _read_markdown,
    ".html": _read_html,
    ".htm": _read_html,
    ".eml": _read_email,
    ".pdf": _read_pdf,
    ".json": _read_json,
}


def _clean(text: str) -> str:
    """Drop NULs and replace lone surrogates, which cannot be stored."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _read_bytes(path: Path) -> bytes:
    with open(path, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise _Rejected("not_a_file")
        data = file.read(MAX_FILE_BYTES + 1)  # never more, however it grows
    if len(data) > MAX_FILE_BYTES:
        raise _Rejected("too_large")
    return data


def _failed(source: str, reason: str) -> IntakeItem:
    return IntakeItem(source=source, status=IntakeStatus.FAILED, reason=reason)


def _read_file(
    path: Path, name: str, synthetic: bool, seconds_left: float
) -> IntakeItem:
    try:
        reader = _READERS[path.suffix.lower()]
        data = _read_bytes(path)
        if reader is _read_pdf:
            document = reader(data, seconds_left)
        else:
            document = reader(data)
        text = _clean(document.text)
        # Every title is part of what its reader asks to have inspected.
        inspected = _clean("\n\n".join(dict.fromkeys(document.inspect)))
        if len(inspected) > MAX_INSPECT_CHARS:
            raise _Rejected("too_complex")
        rules = detect_injection(inspected)
        if not rules and not text.strip():
            raise _Rejected("no_text")
        title = " ".join(_clean(document.title).split()) or _clean(path.stem)
        paper = Paper(
            pmid=_only(
                document.pmids + [m[1] for m in _PMID_LINE.finditer(text)]
            ),
            doi=_only(
                document.dois
                + [m[1].rstrip(".,;") for m in _DOI_LINE.finditer(text)]
            ),
            # A flagged file is hashed with its hidden parts, so that it is never
            # taken for a clean file that shows the same text.
            content_hash=content_hash(inspected if rules else text),
            title=title[:MAX_TITLE_CHARS],
            text=text,
            source=f"drop:{name}",
            verified=False,
            synthetic=synthetic,
        )
    except _Rejected as rejection:
        return _failed(name, str(rejection))
    except OSError:
        return _failed(name, "unreadable")
    except Exception:  # one bad file must not end the run
        return _failed(name, "parse_error")
    if rules:
        return IntakeItem(
            source=name,
            paper=paper,
            status=IntakeStatus.QUARANTINED,
            reason="injection: " + ", ".join(rules),
        )
    return IntakeItem(source=name, paper=paper, status=IntakeStatus.OK)


def _entries(root: Path, folder: Path, depth: int) -> Iterator[tuple[Path, str]]:
    """Each file below the folder, with why it must not be read ("" if it may)."""
    try:
        children = sorted(folder.iterdir(), key=lambda path: path.name)
    except OSError:
        yield folder, "unreadable"
        return
    for path in children:
        try:
            if path.is_symlink() or os.path.isjunction(path):
                yield path, "symbolic_link"
            elif not path.resolve().is_relative_to(root):
                yield path, "outside_folder"
            elif path.is_file():
                yield path, ""
            elif not path.is_dir():
                yield path, "not_a_file"
            elif depth >= MAX_FOLDER_DEPTH:
                yield path, "folder_too_deep"
            else:
                yield from _entries(root, path, depth + 1)
        except OSError:
            yield path, "unreadable"


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0  # reading it will say what is wrong


def read_folder(
    path: str | Path,
    synthetic: bool,
    time_budget: float = READ_TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> list[IntakeItem]:
    """Read the files below a local folder and return their items in name order.

    Papers are never verified. Links are not followed. Raises FileNotFoundError
    or NotADirectoryError if there is no such folder; a bad file only fails
    its own item.

    Files are read smallest first, so that a heavy one cannot keep the others
    from being read. Those not started within `time_budget` seconds of `clock`
    fail with time_budget, and those beyond MAX_TOTAL_BYTES with byte_budget.
    A file already being read is finished, except that a PDF is cut off.
    """
    deadline = clock() + time_budget
    root = Path(path).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(str(path))
    items: list[IntakeItem | None] = []
    waiting: list[tuple[int, int, Path, str]] = []  # size, position, path, name
    overflow = False
    for entry, problem in _entries(root, root, 0):
        if len(items) >= MAX_FILES:
            overflow = True
            break
        name = _clean(entry.relative_to(root).as_posix())
        if problem:
            items.append(_failed(name, problem))
        elif entry.suffix.lower() not in _READERS:
            items.append(_failed(name, "unsupported_format"))
        elif (size := _size(entry)) > MAX_FILE_BYTES:
            items.append(_failed(name, "too_large"))
        else:
            waiting.append((size, len(items), entry, name))
            items.append(None)
    used = 0
    for size, position, entry, name in sorted(waiting):
        seconds_left = deadline - clock()
        if seconds_left <= 0:
            items[position] = _failed(name, "time_budget")
        elif used + size > MAX_TOTAL_BYTES:
            items[position] = _failed(name, "byte_budget")
        else:
            used += size
            items[position] = _read_file(entry, name, synthetic, seconds_left)
    if overflow:
        items.append(_failed(".", "too_many_files"))
    return items
