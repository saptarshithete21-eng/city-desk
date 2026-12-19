"""Number checker tests. Every expected value here was worked out by reading the sentence."""

from datetime import date
from decimal import Decimal

import pytest

from app.checker import DateMention, check, read

# What the SQL tool returns for "Was it hotter this week than last week in Nagpur?"
COMPARISON = {
    "tool": "compare_weeks",
    "city": "Nagpur",
    "measure": "average daily maximum temperature",
    "unit": "°C",
    "recent": {
        "start": date(2026, 12, 12),
        "end": date(2026, 12, 18),
        "days": 7,
        "days_with_data": 7,
        "value": 28.8,
    },
    "previous": {
        "start": date(2026, 12, 5),
        "end": date(2026, 12, 11),
        "days": 7,
        "days_with_data": 7,
        "value": 31.3,
    },
    "difference": 2.5,
    "verdict": "cooler",
    "direction": "lower",
}
AQI_DAY = {
    "tool": "aqi_day",
    "city": "Nagpur",
    "date": date(2026, 12, 18),
    "aqi": 120,
    "category": "Moderate",
    "main_pollutant": "O3",
}
GOOD_ANSWER = (
    "Nagpur was cooler in the last 7 days. The average daily maximum temperature was 28.8 °C "
    "from 12 to 18 December 2026, against 31.3 °C from 5 to 11 December 2026, "
    "a difference of 2.5 °C."
)


# --- Answers that may be shown --------------------------------------------------------------


def test_an_answer_built_only_from_the_facts_passes():
    assert check(GOOD_ANSWER, COMPARISON) == []


@pytest.mark.parametrize(
    "answer",
    [
        "The average was 28.80 °C.",  # the same value written with an extra zero
        "It covers 7 days, from 2026-12-12 to 2026-12-18.",
        "From December 12 to 18, 2026 the average was 28.8 °C.",
        "Between 5 December and 11 December 2026 it was 31.3 °C.",
        "On 18th December it ended; the maximum averaged 28.8°C.",
        "Nagpur was colder: 28.8 °C against 31.3 °C, which is lower by 2.5 °C.",
        "Seven days of data give 28.8 °C.",
    ],
)
def test_other_ways_of_writing_the_same_facts_pass(answer):
    assert check(answer, COMPARISON) == []


def test_pollutant_names_are_not_read_as_numbers():
    answer = "On 18 December 2026 the AQI in Nagpur was 120 (Moderate). Main pollutant: O3."
    assert check(answer, AQI_DAY) == []
    assert check("The AQI was 120 and ozone was the main pollutant.", AQI_DAY) == []


# --- Invented numbers -----------------------------------------------------------------------


def test_an_invented_number_is_rejected():
    answer = GOOD_ANSWER.replace("28.8", "29.4")
    assert check(answer, COMPARISON) == ["number 29.4 is not in the data"]


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("The average was about 29 °C.", "number 29 is not in the data"),  # rounding is inventing
        ("The average was 28.8 °C, or 83.8 °F.", "number 83.8 is not in the data"),
        ("It fell by -2.5 °C.", "number -2.5 is not in the data"),  # the data holds 2.5, not -2.5
        ("It was 28.8 °C, around thirty degrees.", "number 30 is not in the data"),
        ("The average was 2.5 °C higher, twice the usual.", "'higher' is not in the data"),
        ("Over a 24-hour period it was 28.8 °C.", "number 24 is not in the data"),
        ("The AQI was 1,200.", "number 1200 is not in the data"),
    ],
)
def test_numbers_that_are_not_in_the_facts_are_rejected(answer, problem):
    assert problem in check(answer, COMPARISON)


def test_a_date_does_not_lend_its_digits_to_a_number():
    # 18 is in the facts only as a day of the month, and 2026 only as a year.
    assert check("The maximum was 18 °C.", COMPARISON) == ["number 18 is not in the data"]
    assert check("Rain came to 2026 mm.", COMPARISON) == ["number 2026 is not in the data"]


def test_the_decimal_part_of_a_number_is_not_read_as_a_day():
    # "8 to 18 December" must not be cut out of "28.8 to 18 December".
    assert read("It went from 28.8 to 18 December.").numbers == [Decimal("28.8")]


# --- Invented dates -------------------------------------------------------------------------


def test_an_invented_date_is_rejected():
    answer = GOOD_ANSWER.replace("12 to 18 December", "12 to 19 December")
    assert check(answer, COMPARISON) == ["date '12 to 19 December 2026' is not in the data"]


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("On 2026-12-17 it was 28.8 °C.", "date '2026-12-17' is not in the data"),
        ("On 18 November 2026 it was 28.8 °C.", "date '18 November 2026' is not in the data"),
        ("On 18 December 2025 it was 28.8 °C.", "date '18 December 2025' is not in the data"),
        ("On December 15, 2026 it was 28.8 °C.", "date 'December 15, 2026' is not in the data"),
        ("In January it was 28.8 °C.", "date 'January' is not in the data"),
        ("On Friday it was 28.8 °C.", "'Friday' is not in the data"),
        ("Yesterday it was 28.8 °C.", "'yesterday' is not in the data"),
    ],
)
def test_dates_that_are_not_in_the_facts_are_rejected(answer, problem):
    assert check(answer, COMPARISON) == [problem]


def test_a_date_can_leave_out_the_year_but_not_get_it_wrong():
    assert check("On 18 December the AQI was 120.", AQI_DAY) == []
    assert check("In December 2026 the AQI was 120.", AQI_DAY) == []
    assert check("In December 2027 the AQI was 120.", AQI_DAY) != []


def test_reading_a_date_range_gives_both_ends():
    mentions = [mention for mention, _ in read("from 12–18 December 2026").dates]
    assert mentions == [DateMention(12, 12, 2026), DateMention(18, 12, 2026)]


# --- Fact words -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("Nagpur was hotter: 28.8 °C against 31.3 °C.", "'hotter' is not in the data"),
        ("Nagpur was warmer: 28.8 °C against 31.3 °C.", "'hotter' is not in the data"),
        ("Yes, it was 28.8 °C against 31.3 °C.", "the answer opens with Yes or No"),
        ("No. It was 28.8 °C against 31.3 °C.", "the answer opens with Yes or No"),
    ],
)
def test_the_verdict_cannot_be_reversed(answer, problem):
    assert check(answer, COMPARISON) == [problem]


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("The AQI was 120 (Poor).", "'Poor' is not in the data"),
        ("The AQI was 120 (Very Poor).", "'Very Poor' is not in the data"),
        ("The AQI was 120 and PM2.5 was the main pollutant.", "'PM2.5' is not in the data"),
        ("The AQI was 120, mainly from carbon monoxide.", "'CO' is not in the data"),
    ],
)
def test_the_category_and_pollutant_must_match(answer, problem):
    assert check(answer, AQI_DAY) == [problem]


def test_very_poor_does_not_also_allow_poor():
    facts = AQI_DAY | {"aqi": 320, "category": "Very Poor"}
    assert check("The AQI was 320 (Very Poor).", facts) == []
    assert check("The AQI was 320 (Poor).", facts) == ["'Poor' is not in the data"]


# --- The second source: quoted text (Milestone 4) -------------------------------------------


def test_numbers_inside_a_quoted_passage_are_allowed():
    quote = "Severe (401-500): May cause respiratory impact even on healthy people."
    answer = 'The AQI was 120 (Moderate). CPCB says: "Severe (401-500)".'
    assert check(answer, AQI_DAY) == [
        "number 401 is not in the data",
        "number 500 is not in the data",
        "'Severe' is not in the data",
    ]
    assert check(answer, AQI_DAY, quotes=[quote]) == []


def test_a_quote_does_not_allow_other_numbers():
    quote = "Severe (401-500): May cause respiratory impact even on healthy people."
    assert check("The AQI was 450.", AQI_DAY, quotes=[quote]) == ["number 450 is not in the data"]


# --- Nothing to go on -----------------------------------------------------------------------


def test_with_no_facts_any_number_is_rejected():
    assert check("The AQI was 120.", None) == ["number 120 is not in the data"]
    assert check("I could not find that.", None) == []
