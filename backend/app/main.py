import logging
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.config import get_settings
from app.errors import DATABASE_ERRORS
from app.gateway import (
    AllProvidersFailed,
    Gateway,
    NotConfigured,
    RateLimited,
    langfuse_from_settings,
    providers_from_settings,
)
from app.routes import router
from app.workflow import build_workflow

logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Open the connections once at start-up and share them between all requests."""
    settings = get_settings()
    redis = Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
    async with (
        redis,
        httpx.AsyncClient() as http,
        asyncpg.create_pool(
            settings.database_url, min_size=2, max_size=settings.db_pool_size, command_timeout=10
        ) as pool,
    ):
        app.state.pool = pool
        app.state.redis = redis
        # With no API keys this still starts: the gateway then answers "not configured".
        app.state.gateway = Gateway(
            providers_from_settings(settings),
            redis,
            http,
            langfuse=langfuse_from_settings(settings),
            timeout_seconds=settings.llm_timeout_seconds,
            retries=settings.llm_retries,
            backoff_seconds=settings.llm_backoff_seconds,
            cache_ttl_seconds=settings.llm_cache_ttl_seconds,
            requests_per_minute=settings.llm_requests_per_minute,
        )
        app.state.workflow = build_workflow(pool, app.state.gateway)
        yield


app = FastAPI(
    title="City Desk API",
    description="Indian weather and air quality, with a date and source for every number.",
    lifespan=lifespan,
)
app.include_router(router)


async def database_unavailable(request: Request, error: Exception) -> JSONResponse:
    logger.error("Database unavailable on %s: %r", request.url.path, error)
    return JSONResponse({"detail": "The database is unavailable. Try again soon."}, status_code=503)


for error_type in DATABASE_ERRORS:
    app.add_exception_handler(error_type, database_unavailable)


# Gateway problems become clear HTTP answers. The details stay in the log.
GATEWAY_ANSWERS = {
    NotConfigured: (503, "No LLM provider is configured. Add an API key to .env; see README."),
    RateLimited: (429, "Too many requests. Try again in a minute."),
    AllProvidersFailed: (502, "The LLM providers are unavailable. Try again soon."),
}


async def gateway_problem(request: Request, error: Exception) -> JSONResponse:
    status_code, detail = GATEWAY_ANSWERS[type(error)]
    return JSONResponse({"detail": detail}, status_code=status_code)


for error_type in GATEWAY_ANSWERS:
    app.add_exception_handler(error_type, gateway_problem)
