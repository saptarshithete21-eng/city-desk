"""Client for Open-Meteo's weather and air-quality APIs. No API key is needed.

Docs: https://open-meteo.com/en/docs and https://open-meteo.com/en/docs/air-quality-api
"""

import logging
import math
import random
from asyncio import sleep
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

# In the column order that queries.upsert_weather and queries.upsert_air expect.
WEATHER_VARIABLES = (
    "temperature_2m_max",
    "temperature_2m_min",
    "temperature_2m_mean",
    "relative_humidity_2m_mean",
    "precipitation_sum",
    "wind_speed_10m_max",
)
AIR_VARIABLES = (
    "pm2_5",
    "pm10",
    "nitrogen_dioxide",
    "sulphur_dioxide",
    "ozone",
    "carbon_monoxide",
)

TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 5
FIRST_WAIT_SECONDS = 2
# RemoteProtocolError means the server hung up before finishing its answer.
CONNECTION_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class OpenMeteoError(Exception):
    """Open-Meteo could not be reached, refused the request, or sent an unusable answer."""


async def fetch_weather(
    client: httpx.AsyncClient, cities: Sequence[Mapping], start: date, end: date
) -> list[tuple]:
    """Daily weather as rows of (city id, day, *WEATHER_VARIABLES). Both dates are included."""
    params = {
        **_coordinates(cities),
        "daily": ",".join(WEATHER_VARIABLES),
        "timezone": "Asia/Kolkata",
        "start_date": str(start),
        "end_date": str(end),
    }
    body = await _get(client, get_settings().weather_url, params)
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    results = _check(body, cities, "daily", WEATHER_VARIABLES, [str(day) for day in days])
    return _rows(cities, days, results, WEATHER_VARIABLES)


async def fetch_air(
    client: httpx.AsyncClient, cities: Sequence[Mapping], start: date, end: date
) -> list[tuple]:
    """Hourly air quality as rows of (city id, UTC hour, *AIR_VARIABLES). Both dates are included.

    Levels are in micrograms per cubic metre. Hours that have not happened yet are a forecast.
    """
    params = {
        **_coordinates(cities),
        "hourly": ",".join(AIR_VARIABLES),
        "timezone": "UTC",
        "start_date": str(start),
        "end_date": str(end),
    }
    body = await _get(client, get_settings().air_url, params)
    midnight = datetime.combine(start, time(), UTC)
    hours = [midnight + timedelta(hours=n) for n in range(24 * ((end - start).days + 1))]
    expected = [f"{hour:%Y-%m-%dT%H:%M}" for hour in hours]
    results = _check(body, cities, "hourly", AIR_VARIABLES, expected)
    return _rows(cities, hours, results, AIR_VARIABLES)


def _coordinates(cities: Sequence[Mapping]) -> dict[str, str]:
    """All cities go into one request. The results come back in the same order."""
    return {
        "latitude": ",".join(str(city["latitude"]) for city in cities),
        "longitude": ",".join(str(city["longitude"]) for city in cities),
    }


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, str]):
    """GET the JSON answer, trying again after problems that usually pass by themselves."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = await client.get(url, params=params, timeout=TIMEOUT_SECONDS)
        except CONNECTION_ERRORS as error:
            problem = repr(error)
        else:
            if response.is_success:
                try:
                    return response.json()
                except ValueError:
                    # A Wi-Fi login page, for example. Asking again would get the same page.
                    raise OpenMeteoError(
                        f"The answer was not JSON: {response.text[:100]!r}"
                    ) from None
            problem = f"HTTP {response.status_code}: {_reason(response)}"
            if response.status_code != 429 and response.status_code < 500:
                raise OpenMeteoError(problem)  # our request is wrong, so repeating it cannot help

        if attempt == MAX_ATTEMPTS:
            raise OpenMeteoError(f"Gave up after {attempt} attempts. The last one: {problem}")
        # About 2, 4, 8, then 16 seconds. The random part keeps clients that failed together
        # from all trying again at the same moment.
        wait = FIRST_WAIT_SECONDS * 2 ** (attempt - 1) * random.uniform(0.5, 1.5)
        logger.warning(
            "Open-Meteo attempt %s of %s failed, trying again in %.1f s: %s",
            attempt, MAX_ATTEMPTS, wait, problem,
        )  # fmt: skip
        await sleep(wait)


def _reason(response: httpx.Response) -> str:
    """Open-Meteo explains errors as JSON, but a proxy in between may answer with anything."""
    try:
        return response.json()["reason"]
    except (ValueError, KeyError, TypeError):
        return response.text[:200]


def _check(
    body, cities: Sequence[Mapping], section: str, variables: Sequence[str], times: list[str]
) -> list[dict]:
    """Each city's data, or an error if anything we asked for is missing.

    The times are compared too, because an empty answer would otherwise count as a good load.
    """
    # One city comes back as a single object instead of a list.
    results = body if isinstance(body, list) else [body]
    if len(results) != len(cities):
        raise OpenMeteoError(f"Asked for {len(cities)} cities but got {len(results)}")

    for result in results:
        data = result.get(section) if isinstance(result, dict) else None
        if not isinstance(data, dict) or data.get("time") != times:
            raise OpenMeteoError(f"The {section} times are not the ones we asked for")
        for name in variables:
            values = data.get(name)
            if not isinstance(values, list):
                raise OpenMeteoError(f"{name} is missing")
            if len(values) != len(times):
                raise OpenMeteoError(f"{name} has {len(values)} values for {len(times)} times")
            if not all(_is_reading(value) for value in values):
                raise OpenMeteoError(f"{name} has a value that is not a number")
    return [result[section] for result in results]


def _is_reading(value) -> bool:
    """A number, or None where Open-Meteo has no data. True and "12.5" are not numbers."""
    if value is None:
        return True
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _rows(
    cities: Sequence[Mapping], times: Sequence, results: list[dict], variables: Sequence[str]
) -> list[tuple]:
    return [
        (city["id"], *row)
        for city, data in zip(cities, results, strict=True)
        for row in zip(times, *(data[name] for name in variables), strict=True)
    ]
