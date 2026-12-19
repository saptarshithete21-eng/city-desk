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

    # LLM providers, first choice first. A provider with no key is left out; with no key at
    # all the gateway reports "not configured" and the rest of the API works as before.
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-20b"
    groq_url: str = "https://api.groq.com/openai/v1"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    # US dollars for a million tokens. Zero suits a free tier; set them if you pay.
    groq_input_price: float = 0.0
    groq_output_price: float = 0.0
    gemini_input_price: float = 0.0
    gemini_output_price: float = 0.0

    llm_timeout_seconds: float = 10.0
    llm_retries: int = 1
    llm_backoff_seconds: float = 0.5
    llm_cache_ttl_seconds: int = 86_400  # one day
    llm_requests_per_minute: int = 20

    # Langfuse records each LLM call. Without keys, tracing is simply off.
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"


@lru_cache
def get_settings() -> Settings:
    return Settings()
