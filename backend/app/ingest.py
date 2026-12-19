"""Loads weather and air quality from Open-Meteo into Postgres.

To run one load now: python -m app.ingest
"""

import asyncio
import logging
import sys
from collections.abc import Sequence
from datetime import date, datetime, timedelta

import asyncpg
import httpx

from app import open_meteo, queries
from app.aqi import aqi_ending_at, hours_ending_at
from app.clock import end_of_day, last_completed_day, utc_now
from app.config import get_settings

logger = logging.getLogger(__name__)

DATASETS = ("weather", "air")


async def load(pool: asyncpg.Pool, client: httpx.AsyncClient, dataset: str, now: datetime) -> bool:
    """Load one dataset and record how it went. Returns False if it failed.

    A failed load is not raised, so the other dataset still gets its turn. If the database is
    what failed, then recording that fails as well, and that error does reach the caller.
    """
    start, end = await days_to_load(pool, dataset, now)
    run_id = await queries.start_run(pool, dataset, start, end, now)
    try:
        if dataset == "weather":
            await _load_weather(pool, client, run_id, start, end, now)
        else:
            await _load_air(pool, client, run_id, start, end, now)
    except Exception as error:
        logger.exception("Loading %s for %s to %s failed", dataset, start, end)
        await queries.fail_run(pool, run_id, f"{type(error).__name__}: {error}", utc_now())
        return False
    logger.info("Loaded %s for %s to %s", dataset, start, end)
    return True


async def days_to_load(db, dataset: str, now: datetime) -> tuple[date, date]:
    """From the first missing day, or the last `refresh_days` days if that starts earlier.

    This one rule covers the first load, later corrections, and days missed while the Mac was off.
    """
    settings = get_settings()
    end = last_completed_day(now)
    backfill_start = end - timedelta(days=settings.backfill_days - 1)
    refresh_start = end - timedelta(days=settings.refresh_days - 1)
    if dataset == "weather":
        first_missing = await queries.first_missing_weather_day(db, backfill_start, end)
    else:
        first_missing = await queries.first_missing_aqi_day(db, backfill_start, end)
    return min(refresh_start, first_missing or refresh_start), end


async def _load_weather(
    pool: asyncpg.Pool,
    client: httpx.AsyncClient,
    run_id: int,
    start: date,
    end: date,
    now: datetime,
) -> None:
    cities = await queries.list_cities(pool)
    rows = await open_meteo.fetch_weather(client, cities, start, end)

    async with pool.acquire() as db, db.transaction():
        await queries.lock_dataset(db, "weather")
        await queries.upsert_weather(db, [(*row, now) for row in rows])
        await queries.finish_run(db, run_id, len(rows), utc_now())


async def _load_air(
    pool: asyncpg.Pool,
    client: httpx.AsyncClient,
    run_id: int,
    start: date,
    end: date,
    now: datetime,
) -> None:
    cities = await queries.list_cities(pool)
    # Open-Meteo is asked in UTC days. The first reading of an Indian day is at 19:00 UTC the
    # day before. We go on to the end of tomorrow because this load runs at 06:00, and "current
    # AQI" must still have hours to use in the evening.
    day_before = start - timedelta(days=1)
    tomorrow = end + timedelta(days=2)
    rows = await open_meteo.fetch_air(client, cities, day_before, tomorrow)

    async with pool.acquire() as db, db.transaction():
        await queries.lock_dataset(db, "air")
        await queries.upsert_air(db, [(*row, now) for row in rows])
        aqi_rows = await _daily_aqi(db, cities, start, end, now)
        await queries.upsert_aqi(db, aqi_rows)
        await queries.finish_run(db, run_id, len(rows) + len(aqi_rows), utc_now())


async def _daily_aqi(
    db, cities: Sequence[asyncpg.Record], start: date, end: date, now: datetime
) -> list[tuple]:
    """One AQI row per city and day, worked out from the hourly levels stored in the database.

    A day without enough data still gets a row, of NULLs, to tell it from a day never loaded.
    """
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    first_hour = hours_ending_at(end_of_day(start))[0]
    rows = []
    for city in cities:
        stored = await queries.air_between(db, city["id"], first_hour, end_of_day(end))
        readings = {reading["ts"]: reading for reading in stored}
        for day in days:
            result = aqi_ending_at(end_of_day(day), readings)
            if result is None:
                rows.append((city["id"], day, None, None, None, now))
            else:
                rows.append(
                    (city["id"], day, result.aqi, result.category, result.main_pollutant, now)
                )
    return rows


async def main() -> int:
    async with (
        asyncpg.create_pool(get_settings().database_url, min_size=1, max_size=2) as pool,
        httpx.AsyncClient() as client,
    ):
        succeeded = [await load(pool, client, dataset, utc_now()) for dataset in DATASETS]
    return 0 if all(succeeded) else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(asyncio.run(main()))
