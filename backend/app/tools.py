"""The SQL tools: ordinary Python that turns a checked form into facts from PostgreSQL.

The language model chooses nothing here. `run` reads the form, works out the real dates with
the clock, and calls `queries.py`. What comes back is a small dictionary of facts, and that
dictionary is the only thing an answer may be built from.

When a question cannot be answered, a tool raises `CannotAnswer` with a short reason. The
workflow turns the reason into a fixed sentence; nothing is ever estimated.
"""

from dataclasses import dataclass
from datetime import date, timedelta

from app import queries
from app.clock import MAX_RANGE_DAYS
from app.extraction import Extraction


class CannotAnswer(Exception):
    """`reason` is one of the keys of `answers.FIXED_ANSWERS`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Measure:
    column: str  # in the row that queries.weather_summary returns
    one_day: str  # what to call the value for a single day
    many_days: str  # and for a longer period
    unit: str
    more: str  # the verdict when the recent value is larger
    less: str


WEATHER = {
    "temperature": Measure(
        "avg_temp_max_c", "maximum temperature", "average daily maximum temperature",
        "°C", "hotter", "cooler",
    ),
    "rain": Measure("total_rain_mm", "rain", "total rain", "mm", "wetter", "drier"),
    "humidity": Measure(
        "avg_humidity_pct", "average humidity", "average humidity", "%",
        "more humid", "less humid",
    ),
}  # fmt: skip


async def run(db, form: Extraction, last_day: date) -> dict:
    """Answer the form from the database. `last_day` is the latest completed day."""
    if form.route == "HYBRID":
        # This route means "a city's AQI plus official advice", so its SQL step is always an
        # AQI lookup, whatever the model wrote in these three fields.
        form = form.model_copy(
            update={"metric": "aqi", "intent": "lookup", "period": form.period or "latest"}
        )
    if form.metric is None or form.intent is None:
        raise CannotAnswer("unclear")
    if form.city is None:
        raise CannotAnswer("city_missing")
    city = await queries.get_city(db, form.city.strip().lower())
    if city is None:
        raise CannotAnswer("city_unknown")

    if form.intent == "compare_weeks":
        if form.metric == "aqi":
            raise CannotAnswer("unsupported")
        facts = await compare_weeks(db, city, WEATHER[form.metric], last_day)
    else:
        start, end = resolve_period(form, last_day)
        if form.metric == "aqi":
            facts = await aqi_lookup(db, city, start, end)
        else:
            facts = await weather_lookup(db, city, WEATHER[form.metric], start, end)
    # `slug` and `metric` only build the cache key. They hold no number and no date.
    return facts | {"slug": city["slug"], "metric": form.metric}


def resolve_period(form: Extraction, last_day: date) -> tuple[date, date]:
    """The first and last day asked about. The model names a period; Python counts the days."""
    # Daily tables hold completed days only, so the latest day we have is yesterday.
    if form.period in ("latest", "yesterday"):
        return last_day, last_day
    if form.period == "day_before_yesterday":
        return last_day - timedelta(days=1), last_day - timedelta(days=1)
    if form.period == "last_7_days":
        return last_day - timedelta(days=6), last_day
    if form.period == "last_30_days":
        return last_day - timedelta(days=29), last_day
    if form.period != "custom" or form.start_date is None:
        raise CannotAnswer("unclear")

    start, end = form.start_date, form.end_date or form.start_date
    if start > end or (end - start).days >= MAX_RANGE_DAYS:
        raise CannotAnswer("bad_dates")
    if end > last_day:
        raise CannotAnswer("day_not_complete")
    return start, end


# --- Weather --------------------------------------------------------------------------------


async def weather_period(db, city_id: int, measure: Measure, start: date, end: date) -> dict:
    row = await queries.weather_summary(db, city_id, start, end)
    return {
        "start": start,
        "end": end,
        "days": (end - start).days + 1,
        "days_with_data": row["days_with_data"],
        "value": row[measure.column],
    }


async def weather_lookup(db, city, measure: Measure, start: date, end: date) -> dict:
    period = await weather_period(db, city["id"], measure, start, end)
    if period["value"] is None:
        raise CannotAnswer("no_data")
    return {
        "tool": "weather_lookup",
        "city": city["name"],
        "measure": measure.one_day if start == end else measure.many_days,
        "unit": measure.unit,
        **period,
    }


async def compare_weeks(db, city, measure: Measure, last_day: date) -> dict:
    """The last 7 completed days against the 7 days before them."""
    recent = await weather_period(db, city["id"], measure, last_day - timedelta(days=6), last_day)
    previous = await weather_period(
        db, city["id"], measure, last_day - timedelta(days=13), last_day - timedelta(days=7)
    )
    if recent["value"] is None or previous["value"] is None:
        raise CannotAnswer("no_data")

    # Both values are already rounded to one decimal place, and so is their difference. The
    # verdict is decided here, in Python, from the same rounded numbers the answer shows.
    change = round(recent["value"] - previous["value"], 1)
    if change > 0:
        verdict, direction = measure.more, "higher"
    elif change < 0:
        verdict, direction = measure.less, "lower"
    else:
        verdict, direction = "unchanged", "unchanged"
    return {
        "tool": "compare_weeks",
        "city": city["name"],
        "measure": measure.many_days,
        "unit": measure.unit,
        "recent": recent,
        "previous": previous,
        "difference": abs(change),
        "verdict": verdict,
        "direction": direction,
    }


# --- Air quality ----------------------------------------------------------------------------


async def aqi_lookup(db, city, start: date, end: date) -> dict:
    """One day's AQI, or the highest and lowest day of a period. AQI values are never averaged."""
    rows = await queries.aqi_between(db, city["id"], start, end)
    # A row with no AQI means too few pollutant readings that day. It is not a zero.
    days = [dict(row) for row in rows if row["aqi"] is not None]
    if not days:
        raise CannotAnswer("aqi_not_enough_readings" if rows else "no_data")
    if start == end:
        return {"tool": "aqi_day", "city": city["name"], **days[0]}
    return {
        "tool": "aqi_range",
        "city": city["name"],
        "start": start,
        "end": end,
        "days": (end - start).days + 1,
        "days_with_data": len(days),
        "highest": max(days, key=lambda day: day["aqi"]),
        "lowest": min(days, key=lambda day: day["aqi"]),
    }
