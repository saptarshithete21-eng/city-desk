"""Keeps the data fresh: loads each dataset once a day, at 06:00 IST.

Run with: python -m app.worker
"""

import asyncio
import logging
from asyncio import sleep
from datetime import datetime, timedelta

import asyncpg
import httpx

from app import queries
from app.clock import IST, utc_now
from app.config import get_settings
from app.ingest import DATASETS, load

logger = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 60
WAIT_AFTER_FAILURE = timedelta(minutes=30)


def is_due(
    now: datetime, last_success: datetime | None, last_failure: datetime | None, run_hour: int
) -> bool:
    """Whether a dataset has not loaded successfully since the most recent 06:00 IST.

    Comparing times, instead of sleeping until 06:00, means that a run missed while the Mac was
    asleep still happens once it wakes up.
    """
    if last_failure is not None and now - last_failure < WAIT_AFTER_FAILURE:
        return False
    if last_success is None:
        return True
    scheduled = now.astimezone(IST).replace(hour=run_hour, minute=0, second=0, microsecond=0)
    if scheduled > now:
        scheduled -= timedelta(days=1)
    return last_success < scheduled


async def load_due_datasets(
    pool: asyncpg.Pool, client: httpx.AsyncClient, last_failures: dict[str, datetime]
) -> None:
    """Check every dataset once. `last_failures` is remembered from one check to the next."""
    run_hour = get_settings().daily_run_hour_ist
    for dataset in DATASETS:
        now = utc_now()
        last_success = await queries.last_success(pool, dataset)
        if not is_due(now, last_success, last_failures.get(dataset), run_hour):
            continue
        if not await load(pool, client, dataset, now):
            last_failures[dataset] = utc_now()


async def main() -> None:
    logger.info("Worker started")
    last_failures: dict[str, datetime] = {}
    async with (
        asyncpg.create_pool(get_settings().database_url, min_size=1, max_size=2) as pool,
        httpx.AsyncClient() as client,
    ):
        # Nothing is caught here on purpose. An unreachable database ends the process, and
        # Docker starts it again.
        while True:
            await load_due_datasets(pool, client, last_failures)
            await sleep(CHECK_EVERY_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
