"""The words of an answer: the template, the fixed sentences and the prompt for the model.

Three things can write the sentence a user reads:

- the language model, when its sentence passes the number checker;
- `template`, plain Python that puts the facts into a fixed sentence, when it does not;
- `FIXED_ANSWERS`, when there are no facts to put anywhere.

The source line and the "Not an official CPCB reading" label are added by Python in `notes`,
so the model can never drop them.
"""

import json
from datetime import date

from app.extraction import PROMPT_VERSION

NOT_FOUND = "Not found in official documents."
NOT_OFFICIAL = "Not an official CPCB reading."

# Why no answer could be given. The only figure in any of them is the latest completed day,
# which comes from the clock.
FIXED_ANSWERS = {
    "extraction_invalid": "I could not understand that question well enough to answer it safely.",
    "unclear": (
        "I could not tell which measurement or which dates you mean. Ask about temperature, "
        "rain, humidity or AQI in one city, for a day or a period."
    ),
    "city_missing": "Which city do you mean? I have data for {cities}.",
    "city_unknown": "I have no data for that city. I have data for {cities}.",
    "unsupported": (
        "I cannot compare AQI between weeks yet. Ask for the AQI of a day or a period instead."
    ),
    "bad_dates": "Those dates do not form a period I can look up.",
    "day_not_complete": (
        "I only hold completed days, and the latest one is {last_day}. "
        "Ask about that day or an earlier one."
    ),
    "no_data": "I have no data for that city and period, so I cannot answer.",
    "aqi_not_enough_readings": (
        "There were too few pollutant readings in that period to calculate an AQI, "
        "so I cannot give one."
    ),
    "not_in_documents": NOT_FOUND,
    "checker_failed": "I could not produce an answer that passed the number check.",
}


def long_date(day: date) -> str:
    return f"{day.day} {day:%B %Y}"  # 18 December 2026


def fixed_answer(reason: str, cities: list[str], last_day: date) -> str:
    return FIXED_ANSWERS[reason].format(cities=", ".join(cities), last_day=long_date(last_day))


# --- The template ---------------------------------------------------------------------------


def template(facts: dict) -> str:
    """The safe answer: every number and date is copied straight from `facts`."""
    return TEMPLATES[facts["tool"]](facts)


def _span(period: dict) -> str:
    return f"from {long_date(period['start'])} to {long_date(period['end'])}"


def _coverage(period: dict) -> str:
    """Says so when some days of the period have no data. Empty when all of them do."""
    if period["days_with_data"] == period["days"]:
        return ""
    return f" Only {period['days_with_data']} of {period['days']} days {_span(period)} have data."


def _amount(value: float, unit: str) -> str:
    return f"{value}%" if unit == "%" else f"{value} {unit}"


def _compare_weeks(f: dict) -> str:
    recent, previous, unit = f["recent"], f["previous"], f["unit"]
    if f["verdict"] == "unchanged":
        opening = f"{f['city']} was unchanged over the last {recent['days']} days."
        ending = "."
    else:
        opening = f"{f['city']} was {f['verdict']} in the last {recent['days']} days."
        ending = f", a difference of {_amount(f['difference'], unit)}."
    return (
        f"{opening} The {f['measure']} was {_amount(recent['value'], unit)} {_span(recent)}, "
        f"against {_amount(previous['value'], unit)} {_span(previous)}{ending}"
        f"{_coverage(recent)}{_coverage(previous)}"
    )


def _weather_lookup(f: dict) -> str:
    amount = _amount(f["value"], f["unit"])
    if f["start"] == f["end"]:
        return f"On {long_date(f['start'])}, the {f['measure']} in {f['city']} was {amount}."
    return f"In {f['city']}, the {f['measure']} {_span(f)} was {amount}.{_coverage(f)}"


def _aqi(day: dict) -> str:
    return f"{day['aqi']} ({day['category']}, main pollutant {day['main_pollutant']})"


def _aqi_day(f: dict) -> str:
    return f"On {long_date(f['date'])}, the AQI in {f['city']} was {_aqi(f)}."


def _aqi_range(f: dict) -> str:
    highest, lowest = f["highest"], f["lowest"]
    return (
        f"In {f['city']} {_span(f)}, the highest AQI was {_aqi(highest)} on "
        f"{long_date(highest['date'])} and the lowest was {_aqi(lowest)} on "
        f"{long_date(lowest['date'])}.{_coverage(f)}"
    )


TEMPLATES = {
    "compare_weeks": _compare_weeks,
    "weather_lookup": _weather_lookup,
    "aqi_day": _aqi_day,
    "aqi_range": _aqi_range,
}


def notes(facts: dict, route: str, has_passages: bool) -> str:
    """What Python always adds after the sentence, whoever wrote the sentence."""
    added = ""
    if facts["tool"].startswith("aqi"):
        added += f" {NOT_OFFICIAL}"
    if route == "HYBRID" and not has_passages:
        added += f" Official health advice: {NOT_FOUND}"
    return added


# --- Asking the model to phrase the facts ---------------------------------------------------

PHRASE_PROMPT = """\
You write one short answer for City Desk from the facts given as JSON.

Rules:
- Use only the numbers and dates in the facts, exactly as they are. Do not round, convert,
  add, subtract or estimate. Write numbers as digits.
- Write each date in full, like 18 December 2026. No weekdays, no "today" or "yesterday".
- If the facts hold a "verdict", use that word. Do not begin with Yes or No.
- "days_with_data" lower than "days" means some days are missing: say so.
- Add nothing else: no advice, no causes, no source, no opinion.
- One or two plain English sentences. No lists and no formatting.
"""


def phrase_messages(facts: dict) -> list[dict]:
    """The model sees the facts and nothing else. The user's own words are never sent here."""
    shown = {key: value for key, value in facts.items() if key not in ("slug", "metric")}
    return [
        {"role": "system", "content": PHRASE_PROMPT},
        {"role": "user", "content": json.dumps(shown, default=str, ensure_ascii=False)},
    ]


def phrase_cache_key(facts: dict) -> str:
    """Describes the question, not its wording, like the spec's "aqi:nagpur:2026-12-19:7d".

    Two people who ask the same thing in different words, or in different languages, share
    one stored sentence. The checker still reads that sentence every time it is used.
    """
    if facts["tool"] == "compare_weeks":
        end, days, kind = facts["recent"]["end"], facts["recent"]["days"], ":compare"
    elif facts["tool"] == "aqi_day":
        end, days, kind = facts["date"], 1, ""
    else:
        end, days, kind = facts["end"], facts["days"], ""
    return (
        f"answer:{PROMPT_VERSION}:{facts['metric']}:{facts['slug']}:{end.isoformat()}:{days}d{kind}"
    )
