"""When the worker decides to load. The loading itself is tested in test_ingest.py."""

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from app import queries, worker
from app.clock import IST
from app.config import get_settings
from app.worker import is_due, load_due_datasets


def ist(day, hour, minute=0):
    """A time in December, given as Indian time and returned in UTC like the real clock."""
    return datetime(2026, 12, day, hour, minute, tzinfo=IST).astimezone(UTC)


@pytest.mark.parametrize(
    ("now", "last_success", "due"),
    [
        (ist(19, 3), None, True),
        (ist(19, 5, 59), ist(18, 6), False),
        (ist(19, 6), ist(18, 6), True),
        (ist(19, 6, 1), ist(19, 6), False),
        (ist(20, 0, 30), ist(19, 6), False),
        (ist(19, 9, 17), ist(18, 6), True),
        (ist(19, 2), ist(17, 6), True),
        (ist(19, 6), ist(19, 5), True),
    ],
    ids=[
        "a fresh database is due at any hour",
        "a minute before six",
        "six o'clock",
        "already loaded at six",
        "past midnight in India but not in UTC",
        "asleep at six, awake at 09:17",
        "missed yesterday's run, awake at night",
        "a load by hand at five does not replace the one at six",
    ],
)
def test_due_when_nothing_has_loaded_since_six(now, last_success, due):
    assert is_due(now, last_success, last_failure=None, run_hour=6) is due


@pytest.mark.parametrize(("minutes", "due"), [(0, False), (29, False), (30, True)])
@pytest.mark.parametrize("last_success", [None, ist(18, 6)])
def test_a_failed_load_waits_30_minutes(minutes, due, last_success):
    failed = ist(19, 6)
    assert is_due(failed + timedelta(minutes=minutes), last_success, failed, run_hour=6) is due


def test_an_old_failure_does_not_matter_after_a_success():
    assert not is_due(ist(19, 8), ist(19, 6, 30), last_failure=ist(19, 6), run_hour=6)


class FakeLoads:
    """Stands in for ingest.load: lists what was loaded, and records successes as it does."""

    def __init__(self, now):
        self.now = now
        self.loaded = []
        self.failing = set()

    async def load(self, pool, client, dataset, now):
        self.loaded.append(dataset)
        if dataset in self.failing:
            return False
        run_id = await queries.start_run(pool, dataset, now.date(), now.date(), now)
        await queries.finish_run(pool, run_id, 0, now)
        return True


@pytest.fixture
def loads(monkeypatch):
    loads = FakeLoads(now=ist(19, 9))
    monkeypatch.setattr(worker, "load", loads.load)
    monkeypatch.setattr(worker, "utc_now", lambda: loads.now)
    return loads


async def test_each_dataset_loads_once_a_day(pool, loads):
    failures = {}
    await load_due_datasets(pool, None, failures)
    assert loads.loaded == ["weather", "air"]

    for now in (ist(19, 9, 1), ist(19, 23), ist(20, 5, 59)):
        loads.now = now
        await load_due_datasets(pool, None, failures)
    assert loads.loaded == ["weather", "air"]

    loads.now = ist(20, 6)
    await load_due_datasets(pool, None, failures)
    assert loads.loaded == ["weather", "air", "weather", "air"]


async def test_only_the_failed_dataset_is_tried_again(pool, loads):
    failures = {}
    loads.failing = {"weather"}
    await load_due_datasets(pool, None, failures)
    assert loads.loaded == ["weather", "air"]

    loads.now = ist(19, 9, 29)
    await load_due_datasets(pool, None, failures)
    assert loads.loaded == ["weather", "air"]

    loads.now = ist(19, 9, 30)
    loads.failing = set()
    await load_due_datasets(pool, None, failures)
    assert loads.loaded == ["weather", "air", "weather"]


async def test_the_worker_checks_every_minute(monkeypatch, migrated_database):
    class Stop(Exception):
        pass

    events = []

    async def check(pool, client, last_failures):
        events.append("check")

    async def sleep(seconds):
        events.append(seconds)
        if len(events) == 4:
            raise Stop

    monkeypatch.setattr(worker, "load_due_datasets", check)
    monkeypatch.setattr(worker, "sleep", sleep)
    with pytest.raises(Stop):
        await worker.main()
    assert events == ["check", 60, "check", 60]


async def test_the_worker_exits_if_the_database_is_unreachable(monkeypatch):
    nothing_listens_here = "postgresql://citydesk@127.0.0.1:1/citydesk"
    monkeypatch.setattr(get_settings(), "database_url", nothing_listens_here)
    with pytest.raises(OSError):
        await worker.main()


async def test_the_worker_exits_if_the_database_goes_away(pool):
    pool.terminate()
    with pytest.raises(asyncpg.InterfaceError):
        await load_due_datasets(pool, None, {})
