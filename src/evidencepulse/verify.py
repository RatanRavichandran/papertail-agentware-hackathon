"""Quote and number checks: what stops an invented value. When in doubt, reject.

A quote must appear in the source, differing at most in whitespace, without
cutting a word. Numbers are read from the source, so a quote cannot turn 187,
-0.87 or 87.4 into something else by starting or ending inside it. For the same
reason the source decides which metric a number, interval or pair of counts
belongs to. Where that is unclear, it belongs to none.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

from evidencepulse.domain import (
    CUSTOM_THRESHOLD_PREFIX,
    MANUFACTURER_DEFAULT,
    THRESHOLD_NOT_STATED,
    Condition,
    Described,
    Metric,
    Rejection,
    Result,
    Setting,
    Unit,
)

_METRICS = ("sensitivity", "specificity")
_DESCRIPTIVE = (
    "sample_size",
    "population",
    "reference_standard",
    "limitations",
    "study_type",
    "system_version",
    "dataset",
    "validation_method",
)
_NOT_STATED = {
    "condition": Condition.NOT_STATED,
    "setting": Setting.NOT_STATED,
    "threshold": THRESHOLD_NOT_STATED,
    "unit": Unit.NOT_STATED,
}
_NO_QUOTE = "quote is not in the source"


def _squash(text: str) -> str:
    return " ".join(text.split())


def _occurrences(quote: str, source: str) -> list[tuple[int, int]]:
    """Where the quote appears in the source without cutting a word.

    A quote with no letter or digit shows nothing, so it never counts.
    """
    found = []
    start = source.find(quote) if any(c.isalnum() for c in quote) else -1
    while start >= 0:
        end = start + len(quote)
        cuts_start = start > 0 and source[start - 1].isalnum() and quote[0].isalnum()
        cuts_end = end < len(source) and source[end].isalnum() and quote[-1].isalnum()
        if not cuts_start and not cuts_end:
            found.append((start, end))
        start = source.find(quote, start + 1)
    return found


# --- numbers ---

# A leading or repeated separator is kept in the token so that it fails to parse.
_NUMBER = re.compile(
    r"(?:(?<![0-9])[.,·])?[0-9]+(?:[.,·][0-9]+)*(?:\s?(?:%|per ?cent\b))?"
)
_DECIMAL = re.compile(r"[0-9]+(?:[.·][0-9]+)?")
_GROUPED = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+")
_SIGN = re.compile(r"([-‐‑‒–—−+±<>≤≥~≈])\s*$")
_DASHES = "-‐‑‒–—−"
_RANGE = re.compile(rf"\s*(?:[{_DASHES}]|to)\s*")
_LIST = re.compile(r"\s*[,;]\s*")
_TOLERANCE = Decimal("1e-9")  # for float noise in a proposed value
_PAIR_OF_COUNTS = re.compile(r"\s*(?:/|of|out of)\s*(?:the\s+)?")
_CI = r"(?:\bCIs?\b|\bC\.I\.|\bconfidence (?:intervals?|limits?))"
_CI_MARKER = re.compile(_CI, re.IGNORECASE)
_LEVEL_BEFORE_CI = re.compile(
    r"\s*-?\s*(?:(?:two-sided|one-sided|wilson|exact|binomial|bootstrap(?:ped)?"
    r"|clopper-pearson|bayesian|score)\s+)*(?:CIs?\b|C\.I\.|confidence|credible)",
    re.IGNORECASE,
)
_LEVEL_AFTER_CI = re.compile(_CI + r"\s*[\])]?\s*[:=,]?\s*$", re.IGNORECASE)


@dataclass
class _Number:
    start: int
    end: int
    digits: str
    percent: bool
    usable: bool = True  # false for signed values, identifiers and split numbers
    level: bool = False  # the "95%" of "95% CI"
    in_range: bool = False
    bound: bool = False  # one end of an interval
    metric: str | None = None  # the metric it is a value of
    name: tuple[int, int] = (0, 0)  # where the source names that metric

    @property
    def decimal(self) -> Decimal | None:
        if not self.usable or not _DECIMAL.fullmatch(self.digits):
            return None
        return Decimal(self.digits.replace("·", "."))

    @property
    def integer(self) -> int | None:
        if not self.usable or self.percent:
            return None
        if _GROUPED.fullmatch(self.digits):
            return int(self.digits.replace(",", ""))
        return int(self.digits) if self.digits.isdigit() else None


def _numbers(text: str) -> list[_Number]:
    """Every number in the text, judged by what surrounds it."""
    numbers = []
    for match in _NUMBER.finditer(text):
        digits = re.match(r"[.,·0-9]*[0-9]", match.group()).group()
        number = _Number(
            match.start(), match.end(), digits, len(digits) < len(match.group())
        )
        before, after = text[: number.start], text[number.end :]
        if before and (before[-1].isalnum() or before[-1] == "_"):
            number.usable = False
        if not number.percent and re.match(r"_|[^\W\d]|-[^\W\d]", after):
            number.usable = False
        if re.match(r"\s*percentage", after):  # a difference, not a metric
            number.usable = False
        sign = _SIGN.search(before)
        if sign:
            rest = before[: sign.start()].rstrip()
            joins_range = sign[1] in _DASHES and re.search(r"(?:[0-9]|%|cent)$", rest)
            if not joins_range:
                number.usable = False
        if number.percent:
            number.level = bool(_LEVEL_BEFORE_CI.match(after)) or (
                digits in ("90", "95", "99")
                and bool(_LEVEL_AFTER_CI.search(before))
                and not _RANGE.match(after)
            )
        numbers.append(number)
    for first, second in zip(numbers, numbers[1:]):
        between = text[first.end : second.start]
        if between.isspace() and not first.percent:
            first.usable = second.usable = False  # such as "1 087"
        if _RANGE.fullmatch(between):
            first.in_range = second.in_range = True
    return numbers


def _inside(numbers: list[_Number], start: int, end: int) -> list[_Number]:
    return [n for n in numbers if start <= n.start and n.end <= end]


# --- which numbers belong together ---

_METRIC_NAME = re.compile(
    r"(?P<sensitivity>\bsensitivit(?:y|ies)\b(?![- ]analys))"
    r"|(?P<specificity>\bspecificit(?:y|ies)\b(?![- ]analys)"
    r"|\btrue[- ]negative rates?\b)"
    # Other measures: their numbers are neither of the above.
    r"|(?P<other>\b(?:(?:sensitivity|specificity)[- ]analys\w+|AUCs?|AUROC|AUPRC"
    r"|area under|accurac\w+|kappa|PPV|NPV|predictive values?|precision|F1"
    r"|(?:un)?grad[ae]?ab\w*|imageab\w*|prevalence|agreement|odds ratios?"
    r"|(?:false|true)[- ]positive rates?|false[- ]negative rates?|p(?=\s*=))\b|κ)",
    re.IGNORECASE,
)
_NAMES_JOINED = re.compile(r"\s*(?:,\s*and\b|,|and\b|&|/)\s*(?:the\s+)?")
_VALUES_JOINED = re.compile(r"\s*(?:,\s*and\b|,|and\b|&|/|vs\.?|versus\b)?\s*")
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
# Between a name and its value, these start a statement about something else.
_NEW_CLAUSE = re.compile(r";|,\s*(?:and|but|while|whereas)\b")
# "87% specificity" names the number before it, unless a value of its own follows.
_VALUE_FOLLOWS = re.compile(
    r"\s*(?>\([^()]*\)\s*)?(?:(?:of|was|were|is|at)\b\s*|[:=]\s*)*[0-9]"
)
_CI_OPENING = re.compile(
    _CI + r"\s*[\])]?(?:\s*9[059]\s?%)?\s*[:=,]?\s*[\[(]?\s*$", re.IGNORECASE
)
# What may stand between the intervals, or the counts, of a list of values.
_NEXT_IN_LIST = re.compile(
    r"[\s,;()\[\]]*(?:(?:and|&|vs\.?)[\s,;()\[\]]*)?(?:(?:95\s?%\s*)?CI[\s,:]*)?",
    re.IGNORECASE,
)

_Pair = tuple[_Number, _Number]


@dataclass
class _Reading:
    """The source, its numbers and how they group."""

    source: str
    numbers: list[_Number]
    breaks: list[re.Match]
    names: list[re.Match]
    values: list[_Number]  # those that can be a point value
    intervals: list[_Pair]
    counts: list[_Pair]

    def sentence(self, start: int, end: int) -> tuple[int, int]:
        first = max((b.end() for b in self.breaks if b.end() <= start), default=0)
        last = min(
            (b.start() for b in self.breaks if b.start() >= end),
            default=len(self.source),
        )
        return first, last


def _sentence_breaks(source: str) -> list[re.Match]:
    return list(re.finditer(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])", source))


def _read(source: str) -> _Reading:
    numbers = _numbers(source)
    reading = _Reading(
        source,
        numbers,
        _sentence_breaks(source),
        list(_METRIC_NAME.finditer(source)),
        [],
        [],
        [],
    )
    for first, second in zip(numbers, numbers[1:]):
        between = source[first.end : second.start]
        if _PAIR_OF_COUNTS.fullmatch(between) and None not in (
            first.integer,
            second.integer,
        ):
            reading.counts.append((first, second))
        if first.bound or first.level or second.level:
            continue
        if first.decimal is None or second.decimal is None:
            continue
        if not _RANGE.fullmatch(between):
            if not _LIST.fullmatch(between):
                continue
            # A comma list is an interval only where it is written as one.
            start = reading.sentence(first.start, second.end)[0]
            before = source[start : first.start]
            bracketed = (
                re.search(r"[\[(]\s*$", before)
                and re.match(r"\s*[\])\;]", source[second.end :])
                and _CI_MARKER.search(before)
            )
            if not bracketed and not _CI_OPENING.search(before):
                continue
        first.bound = second.bound = True
        reading.intervals.append((first, second))
    reading.values = [
        n
        for n in numbers
        if n.decimal is not None
        and not (n.level or n.in_range or n.bound)
        and (n.percent or (not n.digits.isdigit() and n.decimal <= 1))
    ]
    _assign_metrics(reading)
    return reading


def _assign_metrics(reading: _Reading) -> None:
    """Say which metric each value is of, sentence by sentence."""
    source = reading.source

    def give(number: _Number, name: re.Match) -> None:
        number.metric = None if name.lastgroup == "other" else name.lastgroup
        number.name = name.span()

    taken: set[int] = set()  # values named by the words after them
    leading: list[list[re.Match]] = []  # lists of names that name later values
    names = reading.names
    for name, following in zip(names, names[1:] + [None]):
        before = [v for v in reading.values if v.end <= name.start()]
        if before and re.fullmatch(
            r"\s*(?:diagnostic )?", source[before[-1].end : name.start()]
        ):
            # "at 90% specificity" can only be read one way.
            fixed = re.search(
                r"\b(?:at|At)\s+(?:a\s+)?(?:fixed\s+)?$", source[: before[-1].start]
            )
            listed = following is not None and re.fullmatch(
                r"\s*(?:and\b|&|/)\s*(?:the\s+)?",
                source[name.end() : following.start()],
            )
            if fixed or not (listed or _VALUE_FOLLOWS.match(source, name.end())):
                # An earlier name still waiting for a value could claim it too.
                waiting = leading and (
                    reading.sentence(*leading[-1][-1].span())[1] >= name.end()
                    and not any(
                        leading[-1][-1].end() <= v.start < before[-1].start
                        for v in reading.values
                    )
                )
                taken.add(before[-1].start)
                if fixed or not waiting:
                    give(before[-1], name)
                    continue
        if leading and _NAMES_JOINED.fullmatch(
            source, leading[-1][-1].end(), name.start()
        ):
            leading[-1].append(name)
        else:
            leading.append([name])

    for index, group in enumerate(leading):
        end = reading.sentence(group[0].start(), group[-1].end())[1]
        if index + 1 < len(leading):
            end = min(end, leading[index + 1][0].start())
        values = [
            v
            for v in reading.values
            if group[-1].end() <= v.start < end and v.start not in taken
        ]
        count = len(group)
        # Only as many values as there are names, and only where they follow in
        # the same statement and are not a share "of" something else.
        if (
            len(values) < count
            or _NEW_CLAUSE.search(source, group[-1].end(), values[0].start)
            or any(
                re.match(r"\s*of\b", source[v.end :]) for v in values[:count]
            )
        ):
            continue
        # A list of names takes a list of values, in order.
        joined = [
            bool(
                _VALUES_JOINED.fullmatch(
                    _BRACKETED.sub(" ", source[a.end : b.start])
                )
            )
            for a, b in zip(values, values[1:])
        ]
        if count > 1 and (
            not all(joined[: count - 1]) or any(joined[count - 1 : count])
        ):
            continue
        for value, name in zip(values, group):
            give(value, name)
            if count > 1:
                value.name = (group[0].start(), group[-1].end())


def _listed_with(reading: _Reading, number: _Number) -> list[_Number]:
    """The run of values, written side by side, that holds this one."""
    values = reading.values
    first = last = next(i for i, v in enumerate(values) if v is number)

    def side_by_side(i: int) -> bool:
        between = reading.source[values[i].end : values[i + 1].start]
        return bool(_VALUES_JOINED.fullmatch(between))

    while first > 0 and side_by_side(first - 1):
        first -= 1
    while last + 1 < len(values) and side_by_side(last):
        last += 1
    return values[first : last + 1]


def _just_before(source: str, pair: _Pair, value: _Number) -> bool:
    """Counts written ahead of their value, as in "90/100 (90%)"."""
    return bool(re.fullmatch(r"\s*[\[(=]\s*", source[pair[1].end : value.start]))


def _pair_for(
    reading: _Reading, number: _Number, pairs: list[_Pair]
) -> tuple[_Pair, int] | None:
    """The pair following this value, matched by position in a list of values.

    Returns the pair and where the list of values ends.
    """
    source = reading.source
    run = _listed_with(reading, number)
    start = run[-1].end
    end = reading.sentence(number.start, number.end)[1]
    end = min([end] + [v.start for v in reading.values if v.start >= start])
    end = min(
        [end]
        + [
            n.start()
            for n in reading.names
            if n.start() >= start and not number.name[0] <= n.start() < number.name[1]
        ]
    )
    following = [
        pair
        for pair in pairs
        if start <= pair[0].start
        and pair[1].end <= end
        and not any(_just_before(source, pair, v) for v in reading.values)
    ]
    if not following:
        return None
    chain = following[:1]
    for pair in following[1:]:
        if not _NEXT_IN_LIST.fullmatch(source, chain[-1][1].end, pair[0].start):
            break
        chain.append(pair)
    if len(chain) != len(run):
        return None
    return chain[next(i for i, v in enumerate(run) if v is number)], start


def _same(first: Decimal, second: Decimal) -> bool:
    return abs(first - second) < _TOLERANCE


def _states(number: _Number, value: Decimal) -> bool:
    """Whether a number in the text is this fraction."""
    written = number.decimal
    if written is None:
        return False
    # Without a percent sign only a decimal fraction counts: "87" or "1" may be
    # a number of patients.
    return _same(written / 100 if number.percent else written, value)


def _has_interval(
    reading: _Reading,
    number: _Number,
    quoted: list[_Number],
    low: Decimal,
    high: Decimal,
) -> bool:
    """Whether the quote gives this 95% confidence interval for this value."""
    if any(n.level and n.decimal != 95 for n in quoted):
        return False
    found = _pair_for(reading, number, reading.intervals)
    if found is None:
        return False
    (first, second), values_end = found
    if first not in quoted or second not in quoted:
        return False
    # The text between the value and its interval must call it one.
    if not _CI_MARKER.search(reading.source[values_end : first.start]):
        return False
    a, b = first.decimal, second.decimal
    scale = 100 if first.percent or second.percent or max(a, b) > 1 else 1
    return a <= b and _same(a / scale, low) and _same(b / scale, high)


def _has_counts(
    reading: _Reading,
    number: _Number,
    quoted: list[_Number],
    successes: int,
    total: int,
) -> bool:
    """Whether the quote gives these counts for this value."""
    # Counts ahead of the value are read only for a value and a pair on their own.
    alone = len(_listed_with(reading, number)) == 1
    ahead = [
        pair
        for previous, pair in zip([None] + reading.counts, reading.counts)
        if alone
        and _just_before(reading.source, pair, number)
        and (pair[0].start >= number.name[1] or number.name[0] >= number.end)
        and not (
            previous
            and _NEXT_IN_LIST.fullmatch(reading.source, previous[1].end, pair[0].start)
        )
    ]
    if not ahead:
        found = _pair_for(reading, number, reading.counts)
        ahead = [found[0]] if found else []
    return any(
        first in quoted
        and second in quoted
        and (first.integer, second.integer) == (successes, total)
        for first, second in ahead
    )


def _check_metric(
    name: str, metric: Metric, reading: _Reading
) -> tuple[Metric | None, list[Rejection]]:
    spans = _occurrences(_squash(metric.quote), reading.source)
    if not spans:
        return None, [Rejection(field=name, reason=_NO_QUOTE)]
    value = Decimal(str(metric.value))
    # For each place the quote appears: the numbers wholly inside it, and those
    # of them that give this value for this metric, which the quote also names.
    # A claim must hold at every place.
    places = []
    for start, end in spans:
        quoted = _inside(reading.numbers, start, end)
        stating = [
            n
            for n in quoted
            if n.metric == name
            and start <= n.name[0]
            and n.name[1] <= end
            and _states(n, value)
        ]
        places.append((quoted, stating))
    if not all(stating for _, stating in places):
        reason = f"the quote does not state {metric.value} as the {name}"
        return None, [Rejection(field=name, reason=reason)]

    rejections = []
    dropped = {}

    def drop(parts: tuple[str, str], reason: str) -> None:
        for part in parts:
            if getattr(metric, part) is not None:
                dropped[part] = None
                rejections.append(Rejection(field=f"{name}.{part}", reason=reason))

    low, high = metric.ci_low, metric.ci_high
    if low is not None or high is not None:
        if low is None or high is None or not all(
            any(
                _has_interval(
                    reading, n, quoted, Decimal(str(low)), Decimal(str(high))
                )
                for n in stating
            )
            for quoted, stating in places
        ):
            drop(
                ("ci_low", "ci_high"),
                "the quote does not give both bounds as a 95% confidence interval",
            )
    successes, total = metric.successes, metric.total
    if successes is not None or total is not None:
        if (
            successes is None
            or total is None
            or not 0 <= successes <= total
            or total == 0
            # Counts must give the value, allowing for rounding to a whole percent.
            or abs(Decimal(successes) / total - value) > Decimal("0.005")
            or not all(
                any(
                    _has_counts(reading, n, quoted, successes, total)
                    for n in stating
                )
                for quoted, stating in places
            )
        ):
            drop(
                ("successes", "total"),
                "the quote does not give both counts for this value",
            )
    return metric.model_copy(update=dropped), rejections


# --- category wording ---

_MAKER = r"(?:manufacturer|vendor|developer|factory)(?:'s|s'|s)?"
_KEY = r"(?:thresholds?|cut[- ]?offs?|cut[- ]?points?|operating points?|set[- ]?points?)"
_QUALIFIER = (
    r"(?:(?:default|pre-?set|pre-?defined|pre-?specified|pre-?determined"
    r"|recommended|operating|decision|referral|set)[- ]+)*"
)
_DEFAULT_CORE = (
    rf"(?:\b{_MAKER}[- ]+{_QUALIFIER}{_KEY}"
    rf"|\b{_KEY} (?:(?:that was |which was |as )?(?:recommended|set|defined|provided"
    rf"|specified|pre-?defined|pre-?set|pre-?specified) by the {_MAKER}))\b"
)
_USED = r"(?:used|applied|employed|adopted|retained|maintained|kept|chosen|selected)"
_DEFAULT_USE = (
    r"\b(?:at|using|used|uses|with|applied|applying|employed|employing|adopted"
    rf"|set to|according to|based on) (?:(?:the|a|an|its) )?{_QUALIFIER}{_DEFAULT_CORE}"
    rf"|{_DEFAULT_CORE} (?:was|were|is|are) {_USED}\b"
)
_CUSTOM_USE = rf"\b(?:{_USED}|at|using|set|with|defined)\b"

# Signs of a second operating point beside the manufacturer's.
_OWN_VALUE = r"(?: set at [0-9.]+%?)?"
_SETTING_AS_PLACE = (
    r"\b(?:in|across)\s+(?:(?!(?:sensitiv|specific|other|another|second|alternative))"
    r"[\w-]+\s+){0,4}settings?\b"
)
_SECOND_POINT = (
    rf"\b{_KEY}\b|\bsettings?\b|\bmodes?\b"
    # "at 0.3", but not "at 90% specificity".
    r"|\bat\s+(?:a\s+)?(?:value of\s+)?[<>≥≤=]?\s*"
    r"(?![0-9.]+\s?%\s*(?:sensitivity|specificity))\.?[0-9]"
    r"|\b(?:used|using|applied)\s+[<>≥≤=]?\s*0?\.[0-9]"
)

# A claim is rejected only where a denial governs it: a negative or other-work
# subject, a denial attached to the claim's clause or predicate, or an
# attribution to other studies.
_WORK = (
    r"(?:stud(?:y|ies)|work|research|reports?|publications?|validations?|trials?"
    r"|analys[ei]s|authors|evidence)\b"
)
_OTHER_SUBJECT = (
    r"^\s*(?:(?:very|only)\s+)?(?:others\b|little (?:is|was|has)\b|none\b"
    r"|(?:no|few|neither|other|existing|previous|prior|earlier|many|most|several"
    r"|some|further|future|more|additional)\s+"
    rf"(?:[\w-]+\s+){{0,2}}?{_WORK})"
)
_ATTRIBUTION = (
    r"\b(?:in|by)\s+(?:(?:a|an|the|some|several|many|most)\s+)?"
    r"(?:previous|prior|earlier|other|existing|no|few)\s+"
    rf"(?:[\w-]+\s+){{0,2}}?{_WORK}"
)
_COMPARISON = (
    r"(?:\b(?:comparable|consistent|compared)\s+(?:with|to)\b[^,;]*|\b(?:than|as)\s+)$"
)
# Negation, rarity, omission or hedging. "Not inferior" and "did not differ" are
# findings, not denials.
_NEGATOR = (
    r"(?:not(?!\s+(?:significantly\s+)?(?:differ|inferior|including))|never|cannot|neither"
    r"|nor|rarely|seldom|instead of|rather than|whether|should|could|would|might"
    r"|planned|propos\w+|warrant\w*|unknown|unclear|unavailable|unable|impossible"
    r"|fail(?:s|ed|ure)?|lack\w*|omitted|dropped|absent|remains? to be"
    r"|limited|paucity|scarce|sparse|insufficient|needed|excluded|beyond the scope"
    r"|previously (?:been )?(?:report|use|publish|describ)\w*)\b"
)
# Before the claim, in its own clause.
_DENIED_BEFORE = (
    rf"\b(?:{_NEGATOR}|(?:no|without|few|little|future)\b"
    r"|(?<!\bin )may\b(?!\s+(?:19|20)[0-9]{2}))"
)
_VERB = (
    r"(?:was|were|is|are|be|been|being|has|have|had|did|does|do|can|could|will"
    r"|would|should|may|might|cannot|remains?)"
)
# The first verb after the claim, with whatever is said through it.
_DENIED_VERB = (
    rf"(?:(?:{_VERB}|also|then|therefore|thus|yet|[a-z]+ly)\s+)*?"
    rf"(?:{_NEGATOR}|no longer\b|may (?:be|have)\b)"
)
# A clause that carries on speaking of the claim.
_CONTINUES = rf"\s*(?:but\s+)?(?:which\b|{_VERB}\b|not\b|never\b)"
# Asides that would otherwise split a denial from what it denies.
_ASIDE = (
    r",\s*(?:however|therefore|though|in fact|moreover|given|because|due to"
    r"|owing to|for|to our knowledge)\b[^,;]*,"
)
_NOT_DEFAULT = (
    r"\b(?:non[- ]?(?:default|manufacturer|standard)|modif\w+|adjust\w+|custom\w*|re-?calibrat\w+|optimi[sz]\w+|lowered"
    r"|raised|changed|different|alternative)"
)

_UNIT_NOUNS = {
    Unit.PATIENT: r"(?:patient|participant|subject|individual|person)",
    Unit.EYE: r"eye",
    Unit.IMAGE: r"(?:image|photograph|photo)",
}
_MEASURE = (
    r"(?:analys[ei]s|analy[sz]ed|level|basis|sensitivity|specificity|performance"
    r"|accuracy|results?)"
)


def _unit_claim(unit: Unit) -> str:
    """Wording that says the analysis was per this unit."""
    noun = _UNIT_NOUNS[unit]
    # "image-based" usually describes the method, not the unit of analysis.
    suffix = "(?:level|wise)" if unit is Unit.IMAGE else "(?:level|wise|based)"
    return (
        rf"\bper[- ]{noun}(?:[- ](?:level|based))?[- ](?:diagnostic )?{_MEASURE}\b"
        rf"|\b{noun}[- ]{suffix}[- ](?:diagnostic )?{_MEASURE}\b"
        rf"|\b(?:at|on) (?:the |a |an )?(?:per[- ])?{noun}[- ](?:level|basis)\b"
        r"|\b(?:analys[ei]s|analy[sz]ed|sensitivity|specificity)(?: was| were)?"
        r"(?: performed| conducted| done| carried out| calculated| computed)?"
        rf" (?:per|at the level of(?: the| each)?) (?:individual )?{noun}\b"
        rf"|\bunit of analysis (?:was|is) (?:the |each )?(?:individual )?{noun}\b"
    )


def _unit_mention(unit: Unit) -> str:
    noun = _UNIT_NOUNS[unit]
    return rf"\bper[- ]{noun}\b|\b{noun}[- ](?:level|wise|based (?:analys|sensitiv))"


def _plain(text: str) -> str:
    """Lower case with one spelling of each dot, hyphen and apostrophe."""
    return text.lower().translate(str.maketrans("·‐‑’", ".--'"))


def _predicate_denied(clause: str) -> bool:
    verb = re.search(rf"\b{_VERB}\b", clause)
    return bool(
        re.match(rf"\s*{_NEGATOR}", clause)
        or (verb and re.match(_DENIED_VERB, clause[verb.start() :]))
    )


def _doubted(claim: str, context: str) -> bool:
    """Whether a denial governs any statement of the claim in this sentence."""
    text = context.replace("can't", "cannot").replace("n't", " not")
    # An aside that states the claim stays, so its denial is still seen.
    text = re.sub(_ASIDE, lambda m: m[0] if re.search(claim, m[0]) else " ", text)
    if re.search(_OTHER_SUBJECT, text):
        return True
    for found in re.finditer(_ATTRIBUTION, text):
        if not re.search(_COMPARISON, text[: found.start()]):
            return True
    for found in re.finditer(claim, text):
        before = re.split(
            r"[,;:()]|\b(?:but|whereas|while|although)\b", text[: found.start()]
        )[-1]
        if re.search(_OTHER_SUBJECT, before) or re.search(_DENIED_BEFORE, before):
            return True
        after = re.sub(
            r"\([^()]*\)",
            lambda m: m[0] if re.search(_NEGATOR, m[0]) else " ",
            text[found.end() :],
        )
        clauses = re.split(r"[,;:()]", after)
        # A verb joined on by "and" or "but" speaks of something else.
        own = re.split(rf"\b(?:and|but)\s+(?={_VERB}\b|we\b|there\b)", clauses[0])[0]
        if _predicate_denied(own):
            return True
        for clause in clauses[1:]:
            if not re.match(_CONTINUES, clause):
                break
            if _predicate_denied(clause.strip().removeprefix("but ")):
                return True
    return False


def _second_operating_point(context: str) -> bool:
    """Whether anything beyond the default-threshold phrase names another one."""
    rest = re.sub(rf"(?:{_DEFAULT_CORE}){_OWN_VALUE}", " ", context)
    rest = re.sub(_SETTING_AS_PLACE, " ", rest)
    rest = re.sub(r"\bdefault (?:[\w-]+ )?mode\b", " ", rest)
    return bool(re.search(_SECOND_POINT, rest))


def _custom_value(claimed: str) -> tuple[str, str]:
    """A custom threshold's value, and the pattern that states it as one."""
    value = _plain(claimed.removeprefix(CUSTOM_THRESHOLD_PREFIX).strip())
    end = r"(?!\w|\.[0-9]|,[0-9])" + ("" if value.endswith("%") else r"(?!\s?%)")
    exact = rf"(?<![\w.,+-]){re.escape(value)}{end}"
    link = r"(?:\s*(?:of|at|was|were|is|set|to|used|value|score|>=|[=:>≥,(]))*\s*"
    return value, rf"\b{_KEY}{link}{exact}|{exact}[- ]{_KEY}\b"


def _threshold_problem(claimed: str, quote: str, context: str) -> str | None:
    doubted = "the passage denies or only discusses the threshold"
    if claimed == MANUFACTURER_DEFAULT:
        if not re.search(_DEFAULT_CORE, quote) or not re.search(_DEFAULT_USE, context):
            return "the quote does not say the manufacturer default was used"
        if _doubted(_DEFAULT_CORE, context):
            return doubted
        if re.search(_NOT_DEFAULT, context) or _second_operating_point(context):
            return "the passage also speaks of a changed or different threshold"
        return None
    value, stated = _custom_value(claimed)
    if not re.search(stated, quote) or not re.search(_CUSTOM_USE, context):
        return f"the quote does not say a threshold of {value} was used"
    if _doubted(stated, context):
        return doubted
    return None


def _other_unit(claimed: Unit, context: str) -> bool:
    return any(
        re.search(_unit_mention(other), context) or re.search(_unit_claim(other), context)
        for other in _UNIT_NOUNS
        if other != claimed
    )


def _unit_problem(claimed: Unit, quote: str, context: str) -> str | None:
    if _other_unit(claimed, context):
        return "the passage also speaks of another unit"
    if not re.search(_unit_claim(claimed), quote):
        return f"the quote does not say the analysis was per {claimed}"
    if _doubted(_unit_claim(claimed), context):
        return "the passage denies or only discusses the unit of analysis"
    return None


_PHRASE_RULES = {"threshold": _threshold_problem, "unit": _unit_problem}


def _category_problem(field: str, claimed: str, quote: str, source: str) -> str | None:
    spans = _occurrences(quote, source)
    if not spans:
        return _NO_QUOTE
    rule = _PHRASE_RULES.get(field)
    if rule is None:  # condition and setting rest on the model's reading
        return None
    breaks = _sentence_breaks(source)
    for start, end in spans:
        first = max((b.end() for b in breaks if b.end() <= start), default=0)
        last = min((b.start() for b in breaks if b.start() >= end), default=len(source))
        context = _plain(source[first:last])
        problem = rule(claimed, _plain(quote), context)
        if problem:
            return problem
    return None


def _other_threshold(claimed: str, sentence: str) -> bool:
    """Whether a sentence about a threshold names one other than the claimed one."""
    if not re.search(_KEY, sentence):
        return False
    if claimed == MANUFACTURER_DEFAULT:
        changed = re.search(_NOT_DEFAULT, sentence)
        return bool(changed) or _second_operating_point(sentence)
    rest = re.sub(_custom_value(claimed)[1], " ", sentence)
    return bool(re.search(_SECOND_POINT, rest))


def states_other(field: str, claimed: str, text: str) -> bool:
    """Whether the text anywhere speaks of another unit or threshold than this one.

    `field` is "unit" or "threshold". The wording rules are those a quote is held
    to; a denial counts too. Each line is read on its own.
    """
    rule = {"unit": _other_unit, "threshold": _other_threshold}[field]
    for line in text.splitlines():
        line = _squash(line)
        breaks = _sentence_breaks(line)
        starts = [0, *(b.end() for b in breaks)]
        ends = [*(b.start() for b in breaks), len(line)]
        if any(rule(claimed, _plain(line[a:b])) for a, b in zip(starts, ends)):
            return True
    return False


# --- the result ---


def _described_problem(
    field: str, item: Described, source: str, numbers: list[_Number]
) -> str | None:
    spans = _occurrences(_squash(item.quote), source)
    if not spans:
        return _NO_QUOTE
    if field == "sample_size":
        wanted = {n.integer for n in _numbers(_squash(item.value))}
        for start, end in spans:
            quoted = {n.integer for n in _inside(numbers, start, end)}
            if not wanted or None in wanted or not wanted <= quoted:
                return "the quote does not contain the sample size"
    return None


def verify_result(result: Result, source_text: str) -> tuple[Result, list[Rejection]]:
    """Return the result with every unsupported value removed, and why.

    A failing metric or description becomes None and a failing category becomes
    not_stated. An interval or a pair of counts can fail while its value stays.
    The system name is not checked here.
    """
    source = _squash(source_text)
    reading = _read(source)
    rejections: list[Rejection] = []
    changes: dict = {}
    quotes: dict[str, str] = {}

    for field, not_stated in _NOT_STATED.items():
        claimed = getattr(result, field)
        if claimed == not_stated:
            continue
        quote = result.category_quotes.get(field, "")
        problem = _category_problem(field, claimed, _squash(quote), source)
        if problem:
            changes[field] = not_stated
            rejections.append(Rejection(field=field, reason=problem))
        else:
            quotes[field] = quote
    changes["category_quotes"] = quotes  # only verified quotes are passed on

    for name in _METRICS:
        metric = getattr(result, name)
        if metric is not None:
            changes[name], failed = _check_metric(name, metric, reading)
            rejections += failed

    for field in _DESCRIPTIVE:
        item = getattr(result, field)
        if item is None:
            continue
        problem = _described_problem(field, item, source, reading.numbers)
        if problem:
            changes[field] = None
            rejections.append(Rejection(field=field, reason=problem))

    return result.model_copy(update=changes), rejections
