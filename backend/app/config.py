from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Settings come from environment variables; the defaults suit a local run."""

    database_url: str = "postgresql://citydesk:citydesk_local@127.0.0.1:5432/citydesk"
    redis_url: str = "redis://127.0.0.1:6379/0"
    db_pool_size: int = 10

    weather_url: str = "https://api.open-meteo.com/v1/forecast"
    air_url: str = "https://air-quality-api.open-meteo.com/v1/air-quality"

    backfill_days: int = 90
    refresh_days: int = 7
    daily_run_hour_ist: int = 6


@lru_cache
def get_settings() -> Settings:
    return Settings()
