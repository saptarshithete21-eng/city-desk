import asyncpg

# What asyncpg raises when Postgres is stopped, restarting or unreachable.
# OSError includes refused connections, failed name lookups and timeouts.
DATABASE_ERRORS = (
    OSError,
    asyncpg.InterfaceError,
    asyncpg.PostgresConnectionError,
    asyncpg.AdminShutdownError,
    asyncpg.CannotConnectNowError,
)
