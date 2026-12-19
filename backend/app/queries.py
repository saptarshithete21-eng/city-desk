"""Every SQL statement in City Desk lives here.

Values are always passed as parameters ($1, $2, ...) and never pasted into the SQL text, so
user input cannot change what a query does. `db` is an asyncpg connection or pool.
"""

from collections.abc import Iterable
from datetime import date, datetime

from asyncpg import Record

# --- Cities ---------------------------------------------------------------------------------


async def list_cities(db) -> list[Record]:
    return await db.fetch("SELECT id, slug, name, latitude, longitude FROM city ORDER BY id")


async def get_city(db, slug: str) -> Record | None:
    return await db.fetchrow("SELECT id, slug, name FROM city WHERE slug = $1", slug)


# --- Reading weather and air quality --------------------------------------------------------


async def weather_between(db, city_id: int, start: date, end: date) -> list[Record]:
    return await db.fetch(
        """
        SELECT date, temp_max_c, temp_min_c, temp_mean_c, humidity_mean_pct, rain_mm, wind_max_kmh
        FROM weather_daily
        WHERE city_id = $1 AND date BETWEEN $2 AND $3
        ORDER BY date
        """,
        city_id, start, end,
    )  # fmt: skip


async def weather_summary(db, city_id: int, start: date, end: date) -> Record:
    """Averages over a period. Always one row; the averages are NULL when there is no data."""
    return await db.fetchrow(
        """
        SELECT count(temp_mean_c)                                AS days_with_data,
               round(avg(temp_max_c)::numeric, 1)::float8        AS avg_temp_max_c,
               round(avg(temp_min_c)::numeric, 1)::float8        AS avg_temp_min_c,
               round(avg(temp_mean_c)::numeric, 1)::float8       AS avg_temp_mean_c,
               round(avg(humidity_mean_pct)::numeric, 1)::float8 AS avg_humidity_pct,
               round(sum(rain_mm)::numeric, 1)::float8           AS total_rain_mm
        FROM weather_daily
        WHERE city_id = $1 AND date BETWEEN $2 AND $3
        """,
        city_id, start, end,
    )  # fmt: skip


async def aqi_between(db, city_id: int, start: date, end: date) -> list[Record]:
    return await db.fetch(
        """
        SELECT date, aqi, category, main_pollutant
        FROM aqi_daily
        WHERE city_id = $1 AND date BETWEEN $2 AND $3
        ORDER BY date
        """,
        city_id, start, end,
    )  # fmt: skip


async def air_between(db, city_id: int, start: datetime, end: datetime) -> list[Record]:
    """Hourly pollutant levels, both ends included. `ts` comes back in UTC."""
    return await db.fetch(
        """
        SELECT ts, pm2_5, pm10, no2, so2, o3, co, fetched_at
        FROM air_hourly
        WHERE city_id = $1 AND ts BETWEEN $2 AND $3
        ORDER BY ts
        """,
        city_id, start, end,
    )  # fmt: skip


async def latest_days(db) -> Record:
    return await db.fetchrow(
        """
        SELECT (SELECT max(date) FROM weather_daily) AS weather,
               (SELECT max(date) FROM aqi_daily)     AS aqi
        """
    )


# --- Loading data ---------------------------------------------------------------------------
# Every write is an upsert: loading the same day twice updates the row instead of adding one.


async def upsert_weather(db, rows: Iterable[tuple]) -> None:
    """Rows: city_id, date, max, min, mean, humidity, rain, wind, fetched_at."""
    await db.executemany(
        """
        INSERT INTO weather_daily (city_id, date, temp_max_c, temp_min_c, temp_mean_c,
                                   humidity_mean_pct, rain_mm, wind_max_kmh, fetched_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        ON CONFLICT (city_id, date) DO UPDATE SET
            temp_max_c = EXCLUDED.temp_max_c,
            temp_min_c = EXCLUDED.temp_min_c,
            temp_mean_c = EXCLUDED.temp_mean_c,
            humidity_mean_pct = EXCLUDED.humidity_mean_pct,
            rain_mm = EXCLUDED.rain_mm,
            wind_max_kmh = EXCLUDED.wind_max_kmh,
            fetched_at = EXCLUDED.fetched_at
        """,
        rows,
    )


async def upsert_air(db, rows: Iterable[tuple]) -> None:
    """Rows: city_id, ts, pm2_5, pm10, no2, so2, o3, co, fetched_at."""
    await db.executemany(
        """
        INSERT INTO air_hourly (city_id, ts, pm2_5, pm10, no2, so2, o3, co, fetched_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        ON CONFLICT (city_id, ts) DO UPDATE SET
            pm2_5 = EXCLUDED.pm2_5,
            pm10 = EXCLUDED.pm10,
            no2 = EXCLUDED.no2,
            so2 = EXCLUDED.so2,
            o3 = EXCLUDED.o3,
            co = EXCLUDED.co,
            fetched_at = EXCLUDED.fetched_at
        """,
        rows,
    )


async def upsert_aqi(db, rows: Iterable[tuple]) -> None:
    """Rows: city_id, date, aqi, category, main_pollutant, computed_at."""
    await db.executemany(
        """
        INSERT INTO aqi_daily (city_id, date, aqi, category, main_pollutant, computed_at)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (city_id, date) DO UPDATE SET
            aqi = EXCLUDED.aqi,
            category = EXCLUDED.category,
            main_pollutant = EXCLUDED.main_pollutant,
            computed_at = EXCLUDED.computed_at
        """,
        rows,
    )


async def first_missing_weather_day(db, start: date, end: date) -> date | None:
    """The earliest day in the range that any city has no weather row for."""
    return await db.fetchval(
        """
        SELECT min(day)::date
        FROM city
        CROSS JOIN generate_series($1::date, $2::date, interval '1 day') AS day
        LEFT JOIN weather_daily w ON w.city_id = city.id AND w.date = day::date
        WHERE w.city_id IS NULL
        """,
        start, end,
    )  # fmt: skip


async def first_missing_aqi_day(db, start: date, end: date) -> date | None:
    """The earliest day in the range that any city has no AQI row for."""
    return await db.fetchval(
        """
        SELECT min(day)::date
        FROM city
        CROSS JOIN generate_series($1::date, $2::date, interval '1 day') AS day
        LEFT JOIN aqi_daily a ON a.city_id = city.id AND a.date = day::date
        WHERE a.city_id IS NULL
        """,
        start, end,
    )  # fmt: skip


async def lock_dataset(db, dataset: str) -> None:
    """Make a second load of the same dataset wait. Released when the transaction ends."""
    await db.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"ingest:{dataset}")


# --- Load history ---------------------------------------------------------------------------


async def start_run(db, dataset: str, start: date, end: date, now: datetime) -> int:
    return await db.fetchval(
        """
        INSERT INTO ingest_run (dataset, status, start_date, end_date, started_at)
        VALUES ($1, 'running', $2, $3, $4)
        RETURNING id
        """,
        dataset, start, end, now,
    )  # fmt: skip


async def finish_run(db, run_id: int, rows_written: int, now: datetime) -> None:
    await db.execute(
        """
        UPDATE ingest_run SET status = 'success', rows_written = $2, finished_at = $3
        WHERE id = $1
        """,
        run_id, rows_written, now,
    )  # fmt: skip


async def fail_run(db, run_id: int, error: str, now: datetime) -> None:
    await db.execute(
        "UPDATE ingest_run SET status = 'failed', error = $2, finished_at = $3 WHERE id = $1",
        run_id, error, now,
    )  # fmt: skip


async def last_success(db, dataset: str) -> datetime | None:
    """When the most recent successful load of this dataset started."""
    return await db.fetchval(
        "SELECT max(started_at) FROM ingest_run WHERE dataset = $1 AND status = 'success'",
        dataset,
    )
