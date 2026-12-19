"""The template and the fixed sentences. Each expected sentence was written out by hand."""

import json
import re
from datetime import date

import pytest

from app import answers
from app.checker import check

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
    "slug": "nagpur",
    "metric": "temperature",
}
RAIN_DAY = {
    "tool": "weather_lookup",
    "city": "Mumbai",
    "measure": "rain",
    "unit": "mm",
    "start": date(2026, 12, 18),
    "end": date(2026, 12, 18),
    "days": 1,
    "days_with_data": 1,
    "value": 0.0,
    "slug": "mumbai",
    "metric": "rain",
}
HUMID_MONTH = {
    "tool": "weather_lookup",
    "city": "Pune",
    "measure": "average humidity",
    "unit": "%",
    "start": date(2026, 11, 19),
    "end": date(2026, 12, 18),
    "days": 30,
    "days_with_data": 28,
    "value": 49.1,
    "slug": "pune",
    "metric": "humidity",
}
AQI_DAY = {
    "tool": "aqi_day",
    "city": "Nagpur",
    "date": date(2026, 12, 18),
    "aqi": 120,
    "category": "Moderate",
    "main_pollutant": "O3",
    "slug": "nagpur",
    "metric": "aqi",
}
AQI_WEEK = {
    "tool": "aqi_range",
    "city": "Delhi",
    "start": date(2026, 12, 12),
    "end": date(2026, 12, 18),
    "days": 7,
    "days_with_data": 7,
    "highest": {
        "date": date(2026, 12, 13),
        "aqi": 310,
        "category": "Very Poor",
        "main_pollutant": "PM2.5",
    },
    "lowest": {
        "date": date(2026, 12, 15),
        "aqi": 95,
        "category": "Satisfactory",
        "main_pollutant": "O3",
    },
    "slug": "delhi",
    "metric": "aqi",
}
UNCHANGED = COMPARISON | {
    "previous": COMPARISON["previous"] | {"value": 28.8},
    "difference": 0.0,
    "verdict": "unchanged",
    "direction": "unchanged",
}
EVERY_KIND = [COMPARISON, UNCHANGED, RAIN_DAY, HUMID_MONTH, AQI_DAY, AQI_WEEK]


def test_template_for_a_comparison():
    assert answers.template(COMPARISON) == (
        "Nagpur was cooler in the last 7 days. The average daily maximum temperature was "
        "28.8 °C from 12 December 2026 to 18 December 2026, against 31.3 °C from "
        "5 December 2026 to 11 December 2026, a difference of 2.5 °C."
    )


def test_template_when_nothing_changed():
    assert answers.template(UNCHANGED) == (
        "Nagpur was unchanged over the last 7 days. The average daily maximum temperature was "
        "28.8 °C from 12 December 2026 to 18 December 2026, against 28.8 °C from "
        "5 December 2026 to 11 December 2026."
    )


def test_template_for_one_day_of_weather():
    assert answers.template(RAIN_DAY) == "On 18 December 2026, the rain in Mumbai was 0.0 mm."


def test_template_says_when_days_are_missing():
    assert answers.template(HUMID_MONTH) == (
        "In Pune, the average humidity from 19 November 2026 to 18 December 2026 was 49.1%. "
        "Only 28 of 30 days from 19 November 2026 to 18 December 2026 have data."
    )


def test_template_for_one_day_of_aqi():
    assert answers.template(AQI_DAY) == (
        "On 18 December 2026, the AQI in Nagpur was 120 (Moderate, main pollutant O3)."
    )


def test_template_for_a_week_of_aqi():
    assert answers.template(AQI_WEEK) == (
        "In Delhi from 12 December 2026 to 18 December 2026, the highest AQI was "
        "310 (Very Poor, main pollutant PM2.5) on 13 December 2026 and the lowest was "
        "95 (Satisfactory, main pollutant O3) on 15 December 2026."
    )


@pytest.mark.parametrize("facts", EVERY_KIND)
def test_every_template_passes_the_checker(facts):
    assert check(answers.template(facts), facts) == []


# --- What Python adds after the sentence ----------------------------------------------------


def test_aqi_answers_always_carry_the_not_official_label():
    assert answers.notes(AQI_DAY, "SQL", has_passages=False) == " Not an official CPCB reading."
    assert answers.notes(AQI_WEEK, "SQL", has_passages=False) == " Not an official CPCB reading."
    assert answers.notes(COMPARISON, "SQL", has_passages=False) == ""


def test_a_hybrid_answer_says_when_no_official_advice_was_found():
    assert answers.notes(AQI_DAY, "HYBRID", has_passages=False) == (
        " Not an official CPCB reading. Official health advice: Not found in official documents."
    )


# --- Fixed sentences ------------------------------------------------------------------------


@pytest.mark.parametrize("reason", sorted(set(answers.FIXED_ANSWERS) - {"day_not_complete"}))
def test_fixed_sentences_hold_no_number(reason):
    sentence = answers.fixed_answer(reason, ["Nagpur", "Pune"], date(2026, 12, 18))
    assert not re.search(r"\d", sentence)


def test_fixed_sentences_fill_in_the_cities_and_the_latest_day():
    last_day = date(2026, 12, 18)
    assert answers.fixed_answer("city_missing", ["Nagpur", "Pune"], last_day) == (
        "Which city do you mean? I have data for Nagpur, Pune."
    )
    assert "the latest one is 18 December 2026." in answers.fixed_answer(
        "day_not_complete", [], last_day
    )


# --- What the model is sent, and the cache key ----------------------------------------------


def test_the_model_is_sent_the_facts_with_iso_dates():
    system, user = answers.phrase_messages(AQI_DAY)
    assert system["role"] == "system"
    assert json.loads(user["content"]) == {
        "tool": "aqi_day",
        "city": "Nagpur",
        "date": "2026-12-18",
        "aqi": 120,
        "category": "Moderate",
        "main_pollutant": "O3",
    }


@pytest.mark.parametrize(
    ("facts", "key"),
    [
        (COMPARISON, "answer:v1:temperature:nagpur:2026-12-18:7d:compare"),
        (RAIN_DAY, "answer:v1:rain:mumbai:2026-12-18:1d"),
        (HUMID_MONTH, "answer:v1:humidity:pune:2026-12-18:30d"),
        (AQI_DAY, "answer:v1:aqi:nagpur:2026-12-18:1d"),
        (AQI_WEEK, "answer:v1:aqi:delhi:2026-12-18:7d"),
    ],
)
def test_cache_key_describes_the_question_not_its_wording(facts, key):
    assert answers.phrase_cache_key(facts) == key
