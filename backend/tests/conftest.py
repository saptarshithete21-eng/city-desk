"""Shared test setup. Tests use a real Postgres, in a separate database that they empty."""

import asyncio
import os
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from alembic.config import Config

from alembic import command

TEST_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://citydesk:citydesk_local@127.0.0.1:5432/citydesk_test"
)
DB_NAME = urlsplit(TEST_URL).path.lstrip("/")
if not re.fullmatch(r"[a-z_]+_test", DB_NAME):
    raise RuntimeError("Tests empty their database, so its name must end in _test")
# Set before any test creates Settings, so nothing in a test can reach the real database.
os.environ["DATABASE_URL"] = TEST_URL


async def _create_database() -> None:
    connection = await asyncpg.connect(urlunsplit(urlsplit(TEST_URL)._replace(path="/postgres")))
    try:
        if not await connection.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", DB_NAME):
            await connection.execute(f'CREATE DATABASE "{DB_NAME}"')
    finally:
        await connection.close()


@pytest.fixture(scope="session")
def migrated_database() -> str:
    asyncio.run(_create_database())
    command.upgrade(Config(Path(__file__).parent.parent / "alembic.ini"), "head")
    return TEST_URL


@pytest.fixture
async def pool(migrated_database):
    async with asyncpg.create_pool(migrated_database, min_size=1, max_size=5) as pool:
        await pool.execute("TRUNCATE weather_daily, air_hourly, aqi_daily, ingest_run")
        yield pool
