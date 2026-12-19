"""The SQL tools, against a real PostgreSQL. Expected values are worked out by hand."""

from datetime import UTC, date, datetime, timedelta

import pytest

from app import queries, tools
from app.extraction import Extraction

LAST_DAY = date(2026, 12, 18)  # the latest completed day in every test here
LOADED_AT = datetime(2026, 12, 19, 0, 30, tzinfo=UTC)


def form(**fields) -> Extraction:
    base = {
        "route": "SQL",
        "city": "nagpur",
        "metric": "temperature",
        "intent": "lookup",
        "period": "latest",
        "search_query": "a question",
    }
    return Extraction(**(base | fields))


async def load_weather(pool, days: dict[date, tuple[float, float, float]]) -> None:
    """`days` maps a date to (maximum temperature, rain, humidity) for Nagpur."""
    nagpur = (await queries.get_city(pool, "nagpur"))["id"]
    rows = [
        (nagpur, day, temp, temp - 10, temp - 5, humidity, rain, 12.0, LOADED_AT)
        for day, (temp, rain, humidity) in days.items()
    ]
    await queries.upsert_weather(pool, rows)


async def load_aqi(pool, days: dict[date, tuple | None]) -> None:
    """`days` maps a date to (AQI, category, pollutant), or to None for too few readings."""
    nagpur = (await queries.get_city(pool, "nagpur"))["id"]
    rows = [
        (nagpur, day, *(values or (None, None, None)), LOADED_AT) for day, values in days.items()
    ]
    await queries.upsert_aqi(pool, rows)


def december(*days: int) -> list[date]:
    return [date(2026, 12, day) for day in days]


# --- This week against last week ------------------------------------------------------------


async def two_weeks(pool, recent: list[float], previous: list[float], rain=(0.0, 0.0)) -> None:
    days = {
        day: (temp, rain[0], 50.0)
        for day, temp in zip(december(*range(12, 19)), recent, strict=True)
    }
    days |= {
        day: (temp, rain[1], 60.0)
        for day, temp in zip(december(*range(5, 12)), previous, strict=True)
    }
    # Days just outside both weeks. If they leaked in, every average would be far off.
    days |= {day: (45.0, 99.0, 99.0) for day in december(4, 19)}
    await load_weather(pool, days)


async def test_compare_weeks_hotter(pool):
    # Recent: 28+29+30+31+30+29+28 = 205, and 205 / 7 = 29.29, shown as 29.3.
    # Previous: seven days at 27. Difference: 29.3 - 27.0 = 2.3.
    await two_weeks(pool, [28, 29, 30, 31, 30, 29, 28], [27] * 7)

    facts = await tools.run(pool, form(intent="compare_weeks"), LAST_DAY)

    assert facts == {
        "tool": "compare_weeks",
        "city": "Nagpur",
        "measure": "average daily maximum temperature",
        "unit": "°C",
        "recent": {
            "start": date(2026, 12, 12),
            "end": date(2026, 12, 18),
            "days": 7,
            "days_with_data": 7,
            "value": 29.3,
        },
        "previous": {
            "start": date(2026, 12, 5),
            "end": date(2026, 12, 11),
            "days": 7,
            "days_with_data": 7,
            "value": 27.0,
        },
        "difference": 2.3,
        "verdict": "hotter",
        "direction": "higher",
        "slug": "nagpur",
        "metric": "temperature",
    }


async def test_compare_weeks_cooler_gives_a_positive_difference(pool):
    await two_weeks(pool, [25] * 7, [30] * 7)
    facts = await tools.run(pool, form(intent="compare_weeks"), LAST_DAY)
    assert (facts["difference"], facts["verdict"], facts["direction"]) == (5.0, "cooler", "lower")


async def test_compare_weeks_unchanged(pool):
    await two_weeks(pool, [30] * 7, [30] * 7)
    facts = await tools.run(pool, form(intent="compare_weeks"), LAST_DAY)
    assert (facts["difference"], facts["verdict"]) == (0.0, "unchanged")


async def test_compare_weeks_of_rain_adds_up_the_days(pool):
    # 2.5 mm on each of 7 days is 17.5 mm. The week before had none.
    await two_weeks(pool, [30] * 7, [30] * 7, rain=(2.5, 0.0))
    facts = await tools.run(pool, form(intent="compare_weeks", metric="rain"), LAST_DAY)
    assert (facts["recent"]["value"], facts["previous"]["value"]) == (17.5, 0.0)
    assert (facts["measure"], facts["unit"]) == ("total rain", "mm")
    assert (facts["difference"], facts["verdict"]) == (17.5, "wetter")


async def test_compare_weeks_of_humidity(pool):
    await two_weeks(pool, [30] * 7, [30] * 7)  # humidity 50 this week, 60 the week before
    facts = await tools.run(pool, form(intent="compare_weeks", metric="humidity"), LAST_DAY)
    assert (facts["difference"], facts["verdict"], facts["unit"]) == (10.0, "less humid", "%")


async def test_compare_weeks_with_a_missing_week_does_not_answer(pool):
    await load_weather(pool, {day: (30.0, 0.0, 50.0) for day in december(*range(12, 19))})
    with pytest.raises(tools.CannotAnswer) as cannot:
        await tools.run(pool, form(intent="compare_weeks"), LAST_DAY)
    assert cannot.value.reason == "no_data"


async def test_compare_weeks_counts_the_days_it_has(pool):
    # Two days of the recent week are missing. (30 + 32 + 31 + 30 + 32) / 5 = 31.0.
    days = dict(zip(december(12, 13, 15, 16, 18), [30, 32, 31, 30, 32], strict=True))
    await load_weather(pool, {day: (temp, 0.0, 50.0) for day, temp in days.items()})
    await load_weather(pool, {day: (29.0, 0.0, 50.0) for day in december(*range(5, 12))})

    facts = await tools.run(pool, form(intent="compare_weeks"), LAST_DAY)

    assert (facts["recent"]["days"], facts["recent"]["days_with_data"]) == (7, 5)
    assert (facts["recent"]["value"], facts["difference"]) == (31.0, 2.0)


# --- Looking up weather ---------------------------------------------------------------------


async def test_lookup_of_the_latest_day(pool):
    await load_weather(
        pool, {date(2026, 12, 18): (28.5, 1.2, 55.0), date(2026, 12, 17): (40, 9, 9)}
    )
    facts = await tools.run(pool, form(), LAST_DAY)
    assert facts == {
        "tool": "weather_lookup",
        "city": "Nagpur",
        "measure": "maximum temperature",
        "unit": "°C",
        "start": date(2026, 12, 18),
        "end": date(2026, 12, 18),
        "days": 1,
        "days_with_data": 1,
        "value": 28.5,
        "slug": "nagpur",
        "metric": "temperature",
    }


async def test_lookup_of_a_named_period(pool):
    # 10, 11 and 12 December: 1.0 + 2.5 + 0.0 = 3.5 mm.
    rain = dict(zip(december(10, 11, 12), [1.0, 2.5, 0.0], strict=True))
    await load_weather(pool, {day: (30.0, mm, 50.0) for day, mm in rain.items()})
    asked = form(
        metric="rain",
        period="custom",
        start_date=date(2026, 12, 10),
        end_date=date(2026, 12, 12),
    )
    facts = await tools.run(pool, asked, LAST_DAY)
    assert (facts["value"], facts["measure"], facts["days"]) == (3.5, "total rain", 3)


async def test_lookup_with_no_rows_does_not_answer(pool):
    with pytest.raises(tools.CannotAnswer) as cannot:
        await tools.run(pool, form(), LAST_DAY)
    assert cannot.value.reason == "no_data"


async def test_one_citys_data_is_never_used_for_another(pool):
    await load_weather(pool, {date(2026, 12, 18): (28.5, 0.0, 55.0)})  # Nagpur only
    with pytest.raises(tools.CannotAnswer) as cannot:
        await tools.run(pool, form(city="pune"), LAST_DAY)
    assert cannot.value.reason == "no_data"


# --- Air quality ----------------------------------------------------------------------------


async def test_aqi_of_one_day(pool):
    await load_aqi(pool, {date(2026, 12, 18): (120, "Moderate", "O3")})
    facts = await tools.run(pool, form(metric="aqi"), LAST_DAY)
    assert facts == {
        "tool": "aqi_day",
        "city": "Nagpur",
        "date": date(2026, 12, 18),
        "aqi": 120,
        "category": "Moderate",
        "main_pollutant": "O3",
        "slug": "nagpur",
        "metric": "aqi",
    }


async def test_aqi_with_too_few_readings_is_not_a_zero(pool):
    await load_aqi(pool, {date(2026, 12, 18): None})
    with pytest.raises(tools.CannotAnswer) as cannot:
        await tools.run(pool, form(metric="aqi"), LAST_DAY)
    assert cannot.value.reason == "aqi_not_enough_readings"


async def test_aqi_with_no_row_has_no_data(pool):
    with pytest.raises(tools.CannotAnswer) as cannot:
        await tools.run(pool, form(metric="aqi"), LAST_DAY)
    assert cannot.value.reason == "no_data"


async def test_aqi_of_a_week_gives_the_highest_and_lowest_day(pool):
    await load_aqi(
        pool,
        {
            date(2026, 12, 12): (149, "Moderate", "O3"),
            date(2026, 12, 13): (310, "Very Poor", "PM2.5"),
            date(2026, 12, 14): None,  # too few readings: skipped, not counted as 0
            date(2026, 12, 15): (95, "Satisfactory", "O3"),
            date(2026, 12, 11): (480, "Severe", "PM10"),  # the day before the period
        },
    )
    facts = await tools.run(pool, form(metric="aqi", period="last_7_days"), LAST_DAY)

    assert (facts["start"], facts["end"]) == (date(2026, 12, 12), date(2026, 12, 18))
    assert (facts["days"], facts["days_with_data"]) == (7, 3)
    assert facts["highest"] == {
        "date": date(2026, 12, 13),
        "aqi": 310,
        "category": "Very Poor",
        "main_pollutant": "PM2.5",
    }
    assert facts["lowest"]["aqi"] == 95
    assert facts["lowest"]["date"] == date(2026, 12, 15)


# --- Which days a form means ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"period": "latest"}, (date(2026, 12, 18), date(2026, 12, 18))),
        # Today is the 19th: yesterday is the 18th and the day before is the 17th.
        ({"period": "yesterday"}, (date(2026, 12, 18), date(2026, 12, 18))),
        ({"period": "day_before_yesterday"}, (date(2026, 12, 17), date(2026, 12, 17))),
        ({"period": "last_7_days"}, (date(2026, 12, 12), date(2026, 12, 18))),
        ({"period": "last_30_days"}, (date(2026, 11, 19), date(2026, 12, 18))),
        (
            {"period": "custom", "start_date": date(2026, 12, 1), "end_date": date(2026, 12, 3)},
            (date(2026, 12, 1), date(2026, 12, 3)),
        ),
        # One date means that single day.
        ({"period": "custom", "start_date": date(2026, 12, 1)}, (date(2026, 12, 1),) * 2),
    ],
)
def test_resolve_period(fields, expected):
    assert tools.resolve_period(form(**fields), LAST_DAY) == expected


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"period": None}, "unclear"),
        ({"period": "custom"}, "unclear"),  # "custom" with no dates
        (
            {"period": "custom", "start_date": date(2026, 12, 9), "end_date": date(2026, 12, 2)},
            "bad_dates",
        ),
        (
            {"period": "custom", "start_date": date(2024, 1, 1), "end_date": date(2026, 12, 1)},
            "bad_dates",  # longer than a year
        ),
        ({"period": "custom", "start_date": date(2026, 12, 19)}, "day_not_complete"),  # today
        ({"period": "custom", "start_date": LAST_DAY + timedelta(days=30)}, "day_not_complete"),
    ],
)
def test_periods_that_cannot_be_looked_up(fields, reason):
    with pytest.raises(tools.CannotAnswer) as cannot:
        tools.resolve_period(form(**fields), LAST_DAY)
    assert cannot.value.reason == reason


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"city": None}, "city_missing"),
        ({"city": "atlantis"}, "city_unknown"),
        ({"city": "nagpur' OR '1'='1"}, "city_unknown"),
        ({"metric": None}, "unclear"),
        ({"intent": None}, "unclear"),
        ({"metric": "aqi", "intent": "compare_weeks"}, "unsupported"),
    ],
)
async def test_forms_that_cannot_be_run(pool, fields, reason):
    with pytest.raises(tools.CannotAnswer) as cannot:
        await tools.run(pool, form(**fields), LAST_DAY)
    assert cannot.value.reason == reason


async def test_a_hybrid_form_always_means_the_latest_aqi(pool):
    # Seen in the live check: the model chose HYBRID for "Is the air okay for a morning run?"
    # but left the metric empty.
    await load_aqi(pool, {date(2026, 12, 18): (120, "Moderate", "O3")})
    asked = form(route="HYBRID", metric=None, intent=None, period=None)
    facts = await tools.run(pool, asked, LAST_DAY)
    assert (facts["tool"], facts["aqi"], facts["date"]) == ("aqi_day", 120, date(2026, 12, 18))


async def test_city_name_ignores_case_and_spaces(pool):
    await load_aqi(pool, {date(2026, 12, 18): (120, "Moderate", "O3")})
    facts = await tools.run(pool, form(city=" Nagpur ", metric="aqi"), LAST_DAY)
    assert facts["city"] == "Nagpur"
