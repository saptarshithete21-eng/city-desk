"""The form the model fills in. Anything that is not exactly the form must be refused."""

import json
from datetime import date

import pytest

from app import extraction

TODAY = date(2026, 12, 19)
FORM = {
    "route": "SQL",
    "city": "nagpur",
    "metric": "temperature",
    "intent": "compare_weeks",
    "period": "last_7_days",
    "start_date": None,
    "end_date": None,
    "search_query": "Was it hotter this week than last week in Nagpur?",
}


def test_a_complete_form_is_accepted():
    form = extraction.parse(json.dumps(FORM))
    assert (form.route, form.city, form.metric, form.intent) == (
        "SQL",
        "nagpur",
        "temperature",
        "compare_weeks",
    )


def test_dates_arrive_as_real_dates():
    text = json.dumps(FORM | {"period": "custom", "start_date": "2026-12-12"})
    assert extraction.parse(text).start_date == date(2026, 12, 12)


def test_a_document_question_needs_only_a_route_and_a_search_query():
    form = extraction.parse('{"route": "RAG", "search_query": "CPCB bands for Severe AQI"}')
    assert (form.city, form.metric, form.intent, form.period) == (None, None, None, None)


@pytest.mark.parametrize(
    "reply",
    [
        "It was hotter this week: 31 degrees.",  # prose, not JSON
        "```json\n" + json.dumps(FORM) + "\n```",  # JSON wrapped in a code block
        json.dumps([FORM]),  # a list, not an object
        json.dumps(FORM | {"route": "WEATHER"}),  # a route that does not exist
        json.dumps(FORM | {"metric": "wind"}),  # a metric we do not answer
        json.dumps(FORM | {"answer": "Yes, by 2 degrees"}),  # a key that is not in the form
        json.dumps(FORM | {"city": 42}),  # the wrong type
        json.dumps(FORM | {"start_date": "12/12/2026"}),  # not an ISO date
        json.dumps(FORM | {"start_date": "2026-02-30"}),  # a day that does not exist
        json.dumps(FORM | {"search_query": ""}),
        json.dumps({key: value for key, value in FORM.items() if key != "route"}),
        "",
    ],
)
def test_anything_else_is_refused(reply):
    with pytest.raises(ValueError):
        extraction.parse(reply)


def test_the_prompt_tells_the_model_the_date_and_the_cities():
    system, user = extraction.messages("Nagpur ka AQI?", TODAY, ["nagpur", "pune"])
    assert "Today is Saturday 2026-12-19 in India" in system["content"]
    assert "The latest completed day is 2026-12-18" in system["content"]
    assert "Cities with data: nagpur, pune." in system["content"]
    assert user == {"role": "user", "content": "Nagpur ka AQI?"}


def test_cache_key_ignores_case_and_spacing_but_not_the_day():
    key = extraction.cache_key("Nagpur ka AQI?", TODAY)
    assert key == extraction.cache_key("  nagpur   KA aqi? ", TODAY)
    assert key != extraction.cache_key("Nagpur ka AQI?", date(2026, 12, 20))
    assert key != extraction.cache_key("Pune ka AQI?", TODAY)
    assert key.startswith("extract:v1:2026-12-19:")
