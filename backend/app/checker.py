"""The number checker: plain Python that decides whether an answer may be shown.

A language model writes the final sentence, so the sentence cannot be trusted as it is. This
file reads three kinds of thing out of the answer:

1. numbers      "28.8", "7", "twenty"
2. dates        "18 December 2026", "2026-12-18", "12 to 18 December"
3. fact words   AQI categories, pollutant names, comparison words, weekdays, "yesterday"

Each one must also be found in an allowed source. Today the only source is the SQL tool's
output (`facts`). Milestone 4 adds a second one: text quoted word for word from the CPCB
document (`quotes`), so that a quoted range such as "401-500" is not rejected.

`check` returns the list of problems. An empty list means the answer may be shown.

The checker proves that every number is in the data. It cannot prove that a number sits next to
the right label: two correct numbers the wrong way round would pass. A wrongly rejected answer
only costs a fallback to the template, so every rule here leans towards rejecting.

Pure functions: no database and no network.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from app.aqi import CATEGORIES

# --- 1. Numbers -----------------------------------------------------------------------------

# A minus sign counts only at the start of a number: in "12-18" the dash joins two numbers.
NUMBER = re.compile(r"(?:(?<![\w)])-)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")

# Numbers written as words. "one" is left out because it is far more often a pronoun ("the
# hotter one"); the prompt asks for digits, and this is a known limit.
NUMBER_WORDS = {
    "zero": 0, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
    "ninety": 90, "hundred": 100, "thousand": 1000, "lakh": 100_000, "million": 1_000_000,
    "half": 0.5, "twice": 2, "double": 2, "triple": 3, "dozen": 12, "couple": 2,
}  # fmt: skip
NUMBER_WORD = re.compile(r"\b(" + "|".join(NUMBER_WORDS) + r")\b", re.IGNORECASE)


def take_numbers(text: str) -> list[Decimal]:
    digits = [Decimal(found.group().replace(",", "")) for found in NUMBER.finditer(text)]
    words = [Decimal(str(NUMBER_WORDS[word.lower()])) for word in NUMBER_WORD.findall(text)]
    return digits + words


# --- 2. Dates -------------------------------------------------------------------------------


class DateMention(NamedTuple):
    """A date as it was written. A part the text left out is None: "18 December" has no year."""

    day: int | None
    month: int | None
    year: int | None

    def fits(self, real: date) -> bool:
        written = zip(self, (real.day, real.month, real.year), strict=True)
        return all(part is None or part == actual for part, actual in written)


MONTH_STARTS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
MONTH = (
    r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b\.?"
)
# Not straight after a digit or a dot, so the "8" in "28.8" is never read as a day.
DAY = r"(?<![\d.])(\d{1,2})(?:st|nd|rd|th)?"
YEAR = r"(?:,?\s+(\d{4})\b)?"
TO = r"\s*(?:-|to|and|until|through)\s*"

# Tried in this order. Each match is blanked out of the text before the next pattern runs, so
# no digit is read twice. The function turns a match into (day, month name, year) triples.
DATE_PATTERNS = [
    # 2026-12-18
    (r"(?<![\d-])(\d{4})-(\d{2})-(\d{2})(?![\d-])", 0, lambda m: [(m[3], m[2], m[1])]),
    # 12 to 18 December 2026
    (rf"{DAY}{TO}{DAY}\s+{MONTH}{YEAR}", re.I, lambda m: [(m[1], m[3], m[4]), (m[2], m[3], m[4])]),
    # December 12 to 18, 2026
    (
        rf"\b{MONTH}\s+{DAY}{TO}{DAY}\b{YEAR}",
        re.I,
        lambda m: [(m[2], m[1], m[4]), (m[3], m[1], m[4])],
    ),
    # 18 December 2026, 18th of December
    (rf"{DAY}(?:\s+of)?\s+{MONTH}{YEAR}", re.I, lambda m: [(m[1], m[2], m[3])]),
    # December 18, 2026
    (rf"\b{MONTH}\s+{DAY}\b{YEAR}", re.I, lambda m: [(m[2], m[1], m[3])]),
    # December 2026
    (rf"\b{MONTH},?\s+(\d{{4}})\b", re.I, lambda m: [(None, m[1], m[2])]),
    # December on its own. Capital letter only, because "may" is also an ordinary word.
    (rf"\b{MONTH}", 0, lambda m: [(None, m[1], None)]),
]
DATE_PATTERNS = [(re.compile(pattern, flags), parts) for pattern, flags, parts in DATE_PATTERNS]


def _month_number(name: str) -> int:
    return int(name) if name.isdigit() else MONTH_STARTS.index(name[:3].lower()) + 1


def take_dates(text: str) -> tuple[list[tuple[DateMention, str]], str]:
    """The dates written in `text`, each with its wording, and the text with them blanked out."""
    found = []
    for pattern, parts in DATE_PATTERNS:
        for match in pattern.finditer(text):
            for day, month, year in parts(match):
                mention = DateMention(
                    int(day) if day else None, _month_number(month), int(year) if year else None
                )
                found.append((mention, match.group().strip()))
        text = pattern.sub(lambda match: " " * len(match.group()), text)
    return found, text


# --- 3. Fact words --------------------------------------------------------------------------
# Words that state a fact without a digit. Each maps to one standard spelling, so "warmer" in
# an answer is accepted when the facts say "hotter". Longer phrases come first, so "Very Poor"
# is not also counted as "Poor".

FACT_WORDS = {category.lower(): category for category in CATEGORIES} | {
    # Pollutants. Their names hold digits, which must not be read as numbers.
    r"pm\s?2\.5": "PM2.5", r"pm\s?10": "PM10", "no2": "NO2", "so2": "SO2", "o3": "O3",
    "ozone": "O3", "nitrogen dioxide": "NO2", "sulphur dioxide": "SO2", "sulfur dioxide": "SO2",
    "carbon monoxide": "CO",
    # Comparisons. The SQL tool decides the verdict; the model must not reverse it.
    "more humid": "more humid", "less humid": "less humid",
    "hotter": "hotter", "warmer": "hotter", "cooler": "cooler", "colder": "cooler",
    "wetter": "wetter", "rainier": "wetter", "drier": "drier",
    "higher": "higher", "increased": "higher", "lower": "lower", "decreased": "lower",
    # Relative days and weekdays are never in the facts, so they are always rejected:
    # the answer must give the date itself.
    "today": "today", "yesterday": "yesterday", "tomorrow": "tomorrow",
    "monday": "Monday", "tuesday": "Tuesday", "wednesday": "Wednesday", "thursday": "Thursday",
    "friday": "Friday", "saturday": "Saturday", "sunday": "Sunday",
}  # fmt: skip
FACT_WORD_PATTERNS = [
    (re.compile(rf"(?<![\w.]){pattern}(?!\w)", re.IGNORECASE), standard)
    for pattern, standard in sorted(FACT_WORDS.items(), key=lambda item: -len(item[0]))
]
# "CO" must be in capitals: "co" is also the start of ordinary words such as "co-operate".
FACT_WORD_PATTERNS.append((re.compile(r"(?<![\w.])CO(?![\w-])"), "CO"))

# The model is never shown the question, so it cannot know whether the answer is yes or no.
OPENS_WITH_YES_OR_NO = re.compile(r"\W*(yes|no)\b", re.IGNORECASE)


def take_fact_words(text: str) -> tuple[list[str], str]:
    found = []
    for pattern, standard in FACT_WORD_PATTERNS:
        found += [standard] * len(pattern.findall(text))
        text = pattern.sub(lambda match: " " * len(match.group()), text)
    return found, text


# --- Reading a text and checking an answer --------------------------------------------------


@dataclass
class Reading:
    """Everything checkable that one text says."""

    numbers: list[Decimal] = field(default_factory=list)
    dates: list[tuple[DateMention, str]] = field(default_factory=list)
    words: list[str] = field(default_factory=list)


def read(text: str) -> Reading:
    for dash in "\u2013\u2014\u2212":  # en dash, em dash and the minus sign
        text = text.replace(dash, "-")
    words, text = take_fact_words(text)
    dates, text = take_dates(text)
    return Reading(take_numbers(text), dates, words)


@dataclass
class Allowed:
    """What an answer is allowed to say."""

    numbers: set[Decimal] = field(default_factory=set)
    dates: set[date] = field(default_factory=set)  # real dates, from the SQL tool
    mentions: set[DateMention] = field(default_factory=set)  # dates as written in a text
    words: set[str] = field(default_factory=set)

    def add_text(self, text: str) -> None:
        reading = read(text)
        self.numbers.update(reading.numbers)
        self.mentions.update(mention for mention, _ in reading.dates)
        self.words.update(reading.words)

    def add_value(self, value) -> None:
        """Walk the SQL tool's output. Dictionary keys are names, not data, so they are skipped."""
        if isinstance(value, dict):
            for item in value.values():
                self.add_value(item)
        elif isinstance(value, list | tuple):
            for item in value:
                self.add_value(item)
        elif isinstance(value, bool) or value is None:
            return
        elif isinstance(value, int | float):
            self.numbers.add(Decimal(str(value)))
        elif isinstance(value, date):
            self.dates.add(value)
        elif isinstance(value, str):
            self.add_text(value)

    def has_date(self, mention: DateMention) -> bool:
        return mention in self.mentions or any(mention.fits(real) for real in self.dates)


def check(answer: str, facts, quotes: Iterable[str] = ()) -> list[str]:
    """Why `answer` must not be shown. An empty list means it may be.

    `facts` is the SQL tool's output. `quotes` are passages quoted word for word from an
    official document (none until Milestone 4).
    """
    allowed = Allowed()
    allowed.add_value(facts)
    for quote in quotes:
        allowed.add_text(quote)

    said = read(answer)
    problems = [f"number {n} is not in the data" for n in said.numbers if n not in allowed.numbers]
    problems += [
        f"date '{wording}' is not in the data"
        for mention, wording in said.dates
        if not allowed.has_date(mention)
    ]
    problems += [f"'{word}' is not in the data" for word in said.words if word not in allowed.words]
    if OPENS_WITH_YES_OR_NO.match(answer):
        problems.append("the answer opens with Yes or No")
    return problems
