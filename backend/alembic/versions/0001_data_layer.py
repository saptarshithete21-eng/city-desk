"""Cities, weather, air quality and load history.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TABLES = [
    """
    CREATE TABLE city (
        id        smallint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
        slug      text NOT NULL UNIQUE,
        name      text NOT NULL,
        latitude  double precision NOT NULL,
        longitude double precision NOT NULL
    )
    """,
    # The primary keys below are composite indexes on (city, time). Every lookup filters by
    # one city and a date range, so they already serve it and no second index is needed.
    """
    CREATE TABLE weather_daily (
        city_id           smallint NOT NULL REFERENCES city (id),
        date              date NOT NULL,
        temp_max_c        double precision,
        temp_min_c        double precision,
        temp_mean_c       double precision,
        humidity_mean_pct double precision,
        rain_mm           double precision,
        wind_max_kmh      double precision,
        fetched_at        timestamptz NOT NULL,
        PRIMARY KEY (city_id, date)
    )
    """,
    # Units are as Open-Meteo sends them: micrograms per cubic metre, including CO.
    """
    CREATE TABLE air_hourly (
        city_id    smallint NOT NULL REFERENCES city (id),
        ts         timestamptz NOT NULL,
        pm2_5      double precision,
        pm10       double precision,
        no2        double precision,
        so2        double precision,
        o3         double precision,
        co         double precision,
        fetched_at timestamptz NOT NULL,
        PRIMARY KEY (city_id, ts)
    )
    """,
    # A day without enough data is stored with a NULL aqi, so "we looked and could not
    # calculate it" is different from "we never loaded it".
    """
    CREATE TABLE aqi_daily (
        city_id        smallint NOT NULL REFERENCES city (id),
        date           date NOT NULL,
        aqi            smallint CHECK (aqi BETWEEN 0 AND 500),
        category       text,
        main_pollutant text,
        computed_at    timestamptz NOT NULL,
        PRIMARY KEY (city_id, date),
        CHECK ((aqi IS NULL) = (category IS NULL) AND (aqi IS NULL) = (main_pollutant IS NULL))
    )
    """,
    """
    CREATE TABLE ingest_run (
        id           bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
        dataset      text NOT NULL CHECK (dataset IN ('weather', 'air')),
        status       text NOT NULL CHECK (status IN ('running', 'success', 'failed')),
        start_date   date NOT NULL,
        end_date     date NOT NULL,
        started_at   timestamptz NOT NULL,
        finished_at  timestamptz,
        rows_written integer,
        error        text
    )
    """,
    "CREATE INDEX ingest_run_latest ON ingest_run (dataset, status, started_at DESC)",
]

CITIES = """
    INSERT INTO city (slug, name, latitude, longitude) VALUES
        ('nagpur',    'Nagpur',    21.1458, 79.0882),
        ('mumbai',    'Mumbai',    19.0760, 72.8777),
        ('pune',      'Pune',      18.5204, 73.8567),
        ('delhi',     'Delhi',     28.6139, 77.2090),
        ('bengaluru', 'Bengaluru', 12.9716, 77.5946)
"""


def upgrade() -> None:
    for statement in TABLES:
        op.execute(statement)
    op.execute(CITIES)


def downgrade() -> None:
    for table in ("ingest_run", "aqi_daily", "air_hourly", "weather_daily", "city"):
        op.execute(f"DROP TABLE {table}")
