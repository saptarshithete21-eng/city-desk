from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Annotated

from asyncpg import Pool, Record
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from redis.exceptions import RedisError

from app import queries
from app.aqi import BREAKPOINTS, aqi_ending_at, hours_ending_at
from app.clock import IST, MAX_RANGE_DAYS, last_completed_day, utc_now
from app.errors import DATABASE_ERRORS
from app.schemas import (
    Answer,
    AqiDay,
    AqiResponse,
    City,
    CurrentAqi,
    Health,
    LlmCheck,
    Question,
    WeatherAverages,
    WeatherComparison,
    WeatherPeriod,
    WeatherResponse,
)
from app.workflow import source_for

router = APIRouter()

EARLIEST_DATE = date(2000, 1, 1)


# --- What the routes depend on --------------------------------------------------------------


def get_pool(request: Request) -> Pool:
    return request.app.state.pool


Db = Annotated[Pool, Depends(get_pool)]
Now = Annotated[datetime, Depends(utc_now)]


async def find_city(city: str, db: Db) -> Record:
    found = await queries.get_city(db, city.strip().lower())
    if found is None:
        available = ", ".join(row["slug"] for row in await queries.list_cities(db))
        raise HTTPException(404, f"Unknown city. Available cities: {available}")
    return found


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date

    def missing_from(self, rows: Iterable[Record]) -> list[date]:
        found = {row["date"] for row in rows}
        days = (self.start + timedelta(days=n) for n in range((self.end - self.start).days + 1))
        return [day for day in days if day not in found]


OptionalDate = Annotated[date | None, Query(ge=EARLIEST_DATE)]


def date_range(now: Now, start: OptionalDate = None, end: OptionalDate = None) -> DateRange:
    """Both ends are included. The default is the last 7 completed days."""
    end = end or last_completed_day(now)
    start = start or end - timedelta(days=6)
    if start > end:
        raise HTTPException(422, f"start ({start}) must not be after end ({end})")
    if (end - start).days >= MAX_RANGE_DAYS:
        raise HTTPException(422, f"Ask for at most {MAX_RANGE_DAYS} days at a time")
    return DateRange(start, end)


CityRow = Annotated[Record, Depends(find_city)]
Period = Annotated[DateRange, Depends(date_range)]


# --- Routes ---------------------------------------------------------------------------------


@router.get("/cities")
async def cities(db: Db) -> list[City]:
    return [City(**row) for row in await queries.list_cities(db)]


@router.get("/weather/{city}")
async def weather(city: CityRow, period: Period, db: Db) -> WeatherResponse:
    rows = await queries.weather_between(db, city["id"], period.start, period.end)
    return WeatherResponse(
        city=city["name"],
        start=period.start,
        end=period.end,
        days=[dict(row) for row in rows],
        missing_dates=period.missing_from(rows),
    )


@router.get("/weather/{city}/compare")
async def compare_weather(city: CityRow, now: Now, db: Db) -> WeatherComparison:
    """The last 7 completed days against the 7 days before them."""
    last_day = last_completed_day(now)
    recent, previous = [
        WeatherPeriod(
            start=end - timedelta(days=6),
            end=end,
            **await queries.weather_summary(db, city["id"], end - timedelta(days=6), end),
        )
        for end in (last_day, last_day - timedelta(days=7))
    ]
    return WeatherComparison(
        city=city["name"], recent=recent, previous=previous, change=difference(recent, previous)
    )


def difference(recent: WeatherPeriod, previous: WeatherPeriod) -> WeatherAverages:
    """Subtracts the rounded averages, so the change always agrees with the numbers shown."""
    changes = {}
    for field in WeatherAverages.model_fields:
        new, old = getattr(recent, field), getattr(previous, field)
        changes[field] = None if new is None or old is None else round(new - old, 1)
    return WeatherAverages(**changes)


@router.get("/aqi/{city}")
async def aqi(city: CityRow, period: Period, db: Db) -> AqiResponse:
    rows = await queries.aqi_between(db, city["id"], period.start, period.end)
    return AqiResponse(
        city=city["name"],
        start=period.start,
        end=period.end,
        days=[
            AqiDay(status="insufficient_data" if row["aqi"] is None else "ok", **row)
            for row in rows
        ],
        missing_dates=period.missing_from(rows),
    )


@router.get("/aqi/{city}/current")
async def current_aqi(city: CityRow, now: Now, db: Db) -> CurrentAqi:
    """AQI for the 24 hours up to now."""
    hours = hours_ending_at(now)
    rows = await queries.air_between(db, city["id"], hours[0], hours[-1])
    result = aqi_ending_at(now, {row["ts"]: row for row in rows})
    return CurrentAqi(
        city=city["name"],
        status="ok" if result else "insufficient_data",
        aqi=result.aqi if result else None,
        category=result.category if result else None,
        main_pollutant=result.main_pollutant if result else None,
        window_start=hours[0].astimezone(IST),
        window_end=hours[-1].astimezone(IST),
        hours_with_data=sum(any(row[p] is not None for p in BREAKPOINTS) for row in rows),
        forecast_hours=sum(row["ts"] > row["fetched_at"] for row in rows),
    )


@router.get("/health")
async def health(request: Request, response: Response, now: Now, db: Db) -> Health:
    """503 only when the database is down: without Redis or fresh data we can still answer."""
    try:
        await request.app.state.redis.ping()
        redis = "ok"
    except (RedisError, OSError):
        redis = "down"

    llm = "configured" if request.app.state.gateway.configured else "not_configured"

    try:
        latest = await queries.latest_days(db)
    except DATABASE_ERRORS:
        response.status_code = 503
        return Health(
            status="down",
            database="down",
            redis=redis,
            llm=llm,
            weather_latest=None,
            aqi_latest=None,
        )

    # Yesterday's data arrives at 06:00, so before then the day before is still up to date.
    oldest_acceptable = last_completed_day(now) - timedelta(days=1)
    fresh = all(day is not None and day >= oldest_acceptable for day in latest)
    return Health(
        status="ok" if fresh and redis == "ok" else "degraded",
        database="ok",
        redis=redis,
        llm=llm,
        weather_latest=latest["weather"],
        aqi_latest=latest["aqi"],
    )


# The prompt is fixed, so this endpoint cannot be used as a free chatbot.
CHECK_MESSAGES = [{"role": "user", "content": "Reply with exactly one word: ready"}]


@router.post("/llm/check")
async def llm_check(request: Request) -> LlmCheck:
    """Send one fixed prompt through the gateway. Call it twice to see the cache answer."""
    user = request.client.host if request.client else "unknown"
    reply = await request.app.state.gateway.complete(CHECK_MESSAGES, user=user, cache_key="check")
    return LlmCheck(
        reply=reply.text,
        provider=reply.provider,
        model=reply.model,
        cached=reply.cached,
        input_tokens=reply.input_tokens,
        output_tokens=reply.output_tokens,
        cost_usd=reply.cost_usd,
        latency_ms=reply.latency_ms,
    )


@router.post("/ask")
async def ask(body: Question, request: Request, now: Now) -> Answer:
    """Answer a question in English or Hinglish. Every number in the answer is in `facts`."""
    user = request.client.host if request.client else "unknown"
    state = await request.app.state.workflow.ainvoke(
        {"question": body.question, "user": user, "now": now}
    )
    return Answer(
        question=body.question,
        status="abstained" if state.get("reason") else "answered",
        reason=state.get("reason"),
        answer=state["answer"],
        written_by=state["written_by"],
        form=state.get("form"),
        facts=state.get("facts"),
        source=source_for(state.get("facts")),
        checker_rejected=state.get("rejected", []),
        steps=state["steps"],
        llm_calls=state["llm_calls"],
    )
