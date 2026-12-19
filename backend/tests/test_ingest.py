"""Loading into a real Postgres, from a fake Open-Meteo.

The clock is fixed at 06:00 on 19 December in India, so the last completed day is the 18th.
History is cut to 10 days (9 to 18 December) and the refresh to 3 (16 to 18 December).
"""

import asyncio
from datetime import UTC, date, datetime, timedelta

import asyncpg
import httpx
import pytest

from app import ingest, open_meteo, queries
from app.config import get_settings
from app.ingest import DATASETS, days_to_load, load

NOW = datetime(2026, 12, 19, 0, 30, tzinfo=UTC)
CITY_COUNT = 5


class FakeOpenMeteo:
    """Answers like Open-Meteo, with the same levels for every city and time unless changed.

    PM2.5 of 75 is halfway through CPCB's 60-90 band, so it scores 150. The other pollutants are
    all at the top of "Good", which scores 50. So every day is 150, Moderate, because of PM2.5.
    """

    def __init__(self):
        self.levels = {
            "weather": {
                "temperature_2m_max": 30.0,
                "temperature_2m_min": 20.0,
                "temperature_2m_mean": 25.0,
                "relative_humidity_2m_mean": 60,
                "precipitation_sum": 1.5,
                "wind_speed_10m_max": 10.0,
            },
            "air": {
                "pm2_5": 75,
                "pm10": 50,
                "nitrogen_dioxide": 40,
                "sulphur_dioxide": 40,
                "ozone": 50,
                "carbon_monoxide": 1000,
            },
        }
        self.changes = {}  # (variable, time) -> a value to send instead of the usual level
        self.failures = {}  # dataset -> an HTTP status to fail with
        self.asked_for = {}  # dataset -> the first and last date of the latest request
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        params = request.url.params
        dataset, section = ("weather", "daily") if "daily" in params else ("air", "hourly")
        self.asked_for[dataset] = (params["start_date"], params["end_date"])
        if dataset in self.failures:
            return httpx.Response(self.failures[dataset], json={"reason": "broken for a test"})

        start, end = (date.fromisoformat(params[key]) for key in ("start_date", "end_date"))
        times = [str(start + timedelta(days=n)) for n in range((end - start).days + 1)]
        if dataset == "air":
            times = [f"{day}T{hour:02}:00" for day in times for hour in range(24)]
        data = {"time": times}
        for name, level in self.levels[dataset].items():
            data[name] = [self.changes.get((name, time), level) for time in times]
        return httpx.Response(200, json=[{section: data} for _ in params["latitude"].split(",")])


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch):
    async def skip(seconds):
        pass

    monkeypatch.setattr(open_meteo, "sleep", skip)


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(get_settings(), "backfill_days", 10)
    monkeypatch.setattr(get_settings(), "refresh_days", 3)
    return FakeOpenMeteo()


async def count(pool, table):
    return await pool.fetchval(f"SELECT count(*) FROM {table}")


async def everything_stored(pool):
    return [
        await pool.fetch("SELECT * FROM weather_daily ORDER BY city_id, date"),
        await pool.fetch("SELECT * FROM air_hourly ORDER BY city_id, ts"),
        await pool.fetch("SELECT * FROM aqi_daily ORDER BY city_id, date"),
    ]


async def nagpur_aqi(pool):
    """Day of December -> (aqi, category, main pollutant)."""
    rows = await pool.fetch(
        "SELECT date, aqi, category, main_pollutant FROM aqi_daily "
        "JOIN city ON city.id = city_id WHERE slug = 'nagpur' ORDER BY date"
    )
    return {row["date"].day: (row["aqi"], row["category"], row["main_pollutant"]) for row in rows}


# --- What gets loaded -----------------------------------------------------------------------


async def test_first_weather_load_fills_the_history(pool, api):
    assert await load(pool, api.client, "weather", NOW)
    assert api.asked_for["weather"] == ("2026-12-09", "2026-12-18")
    assert await count(pool, "weather_daily") == 10 * CITY_COUNT
    row = await pool.fetchrow(
        "SELECT * FROM weather_daily WHERE city_id = 1 AND date = '2026-12-18'"
    )
    assert tuple(row) == (1, date(2026, 12, 18), 30.0, 20.0, 25.0, 60.0, 1.5, 10.0, NOW)
    run = await pool.fetchrow("SELECT * FROM ingest_run")
    assert (run["status"], run["rows_written"], run["started_at"]) == ("success", 50, NOW)
    assert (run["start_date"], run["end_date"]) == (date(2026, 12, 9), date(2026, 12, 18))


async def test_first_air_load_also_stores_forecast_hours(pool, api):
    assert await load(pool, api.client, "air", NOW)
    # From the day before the first Indian day to the end of tomorrow: 13 UTC days.
    assert api.asked_for["air"] == ("2026-12-08", "2026-12-20")
    assert await count(pool, "air_hourly") == 13 * 24 * CITY_COUNT
    last = await pool.fetchrow(
        "SELECT * FROM air_hourly WHERE city_id = 1 ORDER BY ts DESC LIMIT 1"
    )
    # CO is stored as it was sent, in micrograms.
    assert tuple(last) == (1, datetime(2026, 12, 20, 23, tzinfo=UTC), 75, 50, 40, 40, 50, 1000, NOW)
    # There is no AQI for today or tomorrow, because those days are not complete.
    aqi = await nagpur_aqi(pool)
    assert aqi == {day: (150, "Moderate", "PM2.5") for day in range(9, 19)}
    assert await count(pool, "aqi_daily") == 10 * CITY_COUNT
    assert await pool.fetchval("SELECT rows_written FROM ingest_run") == 13 * 24 * 5 + 50


async def test_the_real_settings_load_90_days_then_refresh_7(pool):
    api = FakeOpenMeteo()
    # 11 days of September + 31 + 30 + 18 of December = 90.
    assert await days_to_load(pool, "weather", NOW) == (date(2026, 9, 20), date(2026, 12, 18))
    assert await load(pool, api.client, "weather", NOW)
    assert await days_to_load(pool, "weather", NOW) == (date(2026, 12, 12), date(2026, 12, 18))


async def test_loading_twice_adds_no_rows(pool, api):
    for dataset in DATASETS:
        assert await load(pool, api.client, dataset, NOW)
    first = await everything_stored(pool)
    for dataset in DATASETS:
        assert await load(pool, api.client, dataset, NOW)
    assert await everything_stored(pool) == first
    assert api.asked_for["weather"] == ("2026-12-16", "2026-12-18")


async def test_corrected_values_replace_the_old_ones(pool, api):
    for dataset in DATASETS:
        await load(pool, api.client, dataset, NOW)
    api.changes["temperature_2m_max", "2026-12-17"] = 31.5
    api.levels["air"]["pm2_5"] = 45  # halfway through 30-60, so 75: Satisfactory
    for dataset in DATASETS:
        await load(pool, api.client, dataset, NOW)

    maximums = await pool.fetch(
        "SELECT temp_max_c FROM weather_daily "
        "WHERE city_id = 1 AND date >= '2026-12-16' ORDER BY date"
    )
    assert [row["temp_max_c"] for row in maximums] == [30.0, 31.5, 30.0]
    aqi = await nagpur_aqi(pool)
    assert aqi[15] == (150, "Moderate", "PM2.5")  # before the 3 days that are refreshed
    assert aqi[16] == aqi[17] == aqi[18] == (75, "Satisfactory", "PM2.5")


async def test_a_gap_in_one_city_is_filled(pool, api):
    for dataset in DATASETS:
        await load(pool, api.client, dataset, NOW)
    await pool.execute("DELETE FROM weather_daily WHERE city_id = 3 AND date = '2026-12-12'")
    await pool.execute("DELETE FROM aqi_daily WHERE city_id = 3 AND date = '2026-12-13'")
    for dataset in DATASETS:
        assert await load(pool, api.client, dataset, NOW)
    assert api.asked_for == {
        "weather": ("2026-12-12", "2026-12-18"),
        "air": ("2026-12-12", "2026-12-20"),  # the 13th, less one day for its early hours
    }
    assert await count(pool, "weather_daily") == await count(pool, "aqi_daily") == 50


@pytest.mark.parametrize(
    ("days_later", "asked_for"),
    [
        # Only the 19th is missing, so the 3-day refresh (17th to 19th) starts earlier.
        (1, ("2026-12-17", "2026-12-19")),
        # The 19th to the 23rd are missing, which starts before the refresh (21st to 23rd).
        (5, ("2026-12-19", "2026-12-23")),
    ],
    ids=["the next morning", "after five days off"],
)
async def test_later_loads_start_at_the_refresh_or_the_first_gap(pool, api, days_later, asked_for):
    await load(pool, api.client, "weather", NOW)
    await load(pool, api.client, "weather", NOW + timedelta(days=days_later))
    assert api.asked_for["weather"] == asked_for
    assert await count(pool, "weather_daily") == (10 + days_later) * CITY_COUNT


# --- Daily AQI ------------------------------------------------------------------------------


def hours_of_17_december():
    """That Indian day's 24 readings: 19:00 UTC on the 16th to 18:00 UTC on the 17th."""
    first = datetime(2026, 12, 16, 19)
    return [f"{first + timedelta(hours=n):%Y-%m-%dT%H:%M}" for n in range(24)]


async def test_daily_aqi_follows_the_indian_day(pool, api):
    api.levels["air"] = dict.fromkeys(api.levels["air"], 0) | {"pm2_5": 15}
    for hour in hours_of_17_december():
        api.changes["pm2_5", hour] = 75
    await load(pool, api.client, "air", NOW)
    aqi = await nagpur_aqi(pool)
    # PM2.5 of 15 is halfway through 0-30, so 25. One hour out of place would change all three.
    assert aqi[16] == (25, "Good", "PM2.5")
    assert aqi[17] == (150, "Moderate", "PM2.5")
    assert aqi[18] == (25, "Good", "PM2.5")


async def test_the_first_day_includes_its_early_hours_from_the_utc_day_before(pool, api):
    api.levels["air"] = dict.fromkeys(api.levels["air"], 0) | {"pm2_5": 15}
    for hour in range(19, 24):  # 00:30 to 04:30 on the 9th in India
        api.changes["pm2_5", f"2026-12-08T{hour}:00"] = 75
    await load(pool, api.client, "air", NOW)
    # (5 x 75 + 19 x 15) / 24 = 27.5, and 27.5 / 30 x 50 = 45.8. Without those hours: 25.
    assert (await nagpur_aqi(pool))[9] == (46, "Good", "PM2.5")


async def test_a_day_with_too_little_data_is_stored_as_null(pool, api):
    for hour in hours_of_17_december()[:9]:  # leaves 15 hours, and CPCB needs 16
        api.changes["pm2_5", hour] = None
        api.changes["pm10", hour] = None
    assert await load(pool, api.client, "air", NOW)
    aqi = await nagpur_aqi(pool)
    assert aqi[16] == aqi[18] == (150, "Moderate", "PM2.5")
    assert aqi[17] == (None, None, None)
    # It counts as loaded, so the next load is an ordinary 3-day refresh.
    assert await days_to_load(pool, "air", NOW) == (date(2026, 12, 16), date(2026, 12, 18))


# --- Failures -------------------------------------------------------------------------------


async def test_running_out_of_retries_leaves_the_old_data_alone(pool, api, caplog):
    for dataset in DATASETS:
        await load(pool, api.client, dataset, NOW)
    before = await everything_stored(pool)
    api.failures = {"weather": 503, "air": 503}
    later = NOW + timedelta(days=1)
    for dataset in DATASETS:
        assert await load(pool, api.client, dataset, later) is False

    assert await everything_stored(pool) == before
    runs = await pool.fetch("SELECT dataset, error FROM ingest_run WHERE status = 'failed'")
    assert {run["dataset"] for run in runs} == {"weather", "air"}
    for run in runs:
        assert run["error"].startswith("OpenMeteoError: Gave up after 5 attempts")
        assert await queries.last_success(pool, run["dataset"]) == NOW
    assert "Loading weather for 2026-12-17 to 2026-12-19 failed" in caplog.text


async def test_a_failure_while_writing_undoes_the_whole_load(pool, api, monkeypatch):
    async def disk_full(db, rows):
        raise RuntimeError("disk full")

    monkeypatch.setattr(queries, "upsert_aqi", disk_full)  # runs after the hours are written
    assert await load(pool, api.client, "air", NOW) is False
    assert await count(pool, "air_hourly") == 0
    run = await pool.fetchrow("SELECT status, error, rows_written FROM ingest_run")
    assert tuple(run) == ("failed", "RuntimeError: disk full", None)


async def test_a_malformed_answer_is_not_stored(pool, api):
    def one_city_short(request):
        return httpx.Response(200, json=api.handle(request).json()[:-1])

    client = httpx.AsyncClient(transport=httpx.MockTransport(one_city_short))
    assert await load(pool, client, "weather", NOW) is False
    assert await count(pool, "weather_daily") == 0
    error = await pool.fetchval("SELECT error FROM ingest_run WHERE status = 'failed'")
    assert error == "OpenMeteoError: Asked for 5 cities but got 4"


@pytest.mark.parametrize(
    ("broken", "weather_rows", "aqi_rows"), [("weather", 0, 50), ("air", 50, 0)]
)
async def test_one_dataset_failing_does_not_stop_the_other(
    pool, api, monkeypatch, broken, weather_rows, aqi_rows
):
    monkeypatch.setattr(httpx, "AsyncClient", lambda: api.client)
    api.failures[broken] = 400
    assert await ingest.main() == 1
    assert await count(pool, "weather_daily") == weather_rows
    assert await count(pool, "aqi_daily") == aqi_rows
    runs = await pool.fetch("SELECT dataset, status, error FROM ingest_run ORDER BY id")
    failed = ("failed", "OpenMeteoError: HTTP 400: broken for a test")
    assert {run["dataset"]: (run["status"], run["error"]) for run in runs} == {
        dataset: failed if dataset == broken else ("success", None) for dataset in DATASETS
    }


async def test_the_command_succeeds_when_both_datasets_load(pool, api, monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", lambda: api.client)
    assert await ingest.main() == 0


async def test_a_lost_database_is_not_hidden(pool, api):
    def lose_the_database(request):
        pool.terminate()
        return api.handle(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(lose_the_database))
    with pytest.raises(asyncpg.InterfaceError):
        await load(pool, client, "weather", NOW)


async def test_a_second_load_waits_for_the_first(pool, api):
    async with pool.acquire() as first, first.transaction():
        await queries.lock_dataset(first, "weather")
        second = asyncio.create_task(load(pool, api.client, "weather", NOW))
        for _ in range(500):
            if await pool.fetchval(
                "SELECT count(*) FROM pg_locks JOIN pg_database ON pg_database.oid = database "
                "WHERE datname = current_database() AND locktype = 'advisory' AND NOT granted"
            ):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("The second load did not wait for the lock")
        assert await count(pool, "weather_daily") == 0
    assert await second
    assert await count(pool, "weather_daily") == 50
