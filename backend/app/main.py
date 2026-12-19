import logging
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.config import get_settings
from app.errors import DATABASE_ERRORS
from app.routes import router

logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Open the connections once at start-up and share them between all requests."""
    settings = get_settings()
    redis = Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
    async with (
        redis,
        asyncpg.create_pool(
            settings.database_url, min_size=2, max_size=settings.db_pool_size, command_timeout=10
        ) as pool,
    ):
        app.state.pool = pool
        app.state.redis = redis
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
