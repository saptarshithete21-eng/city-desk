# City Desk

Was it hotter this week than last week in Nagpur? Is the air okay for a morning run?

City Desk is an assistant for questions like these about Indian cities. Every number comes from a
database, with its date and source. A language model may phrase an answer, but it never supplies a
number.

**Status: milestone 1 of 6.** The data layer and API work. The assistant itself is not built yet;
see [Roadmap](#roadmap).

## Run it

You need Docker. No API keys and no configuration.

```bash
docker compose up --build
```

Then open <http://localhost:8000/docs>. The first start creates the tables and loads 90 days of
weather and air quality for Nagpur, Mumbai, Pune, Delhi and Bengaluru. Once the images are built,
that takes about 12 seconds. After that the worker refreshes the data every day at 06:00 IST.

## API

| Endpoint | Returns |
|---|---|
| `GET /weather/{city}?start=&end=` | Daily weather. Defaults to the last 7 completed days |
| `GET /weather/{city}/compare` | The last 7 completed days against the 7 before |
| `GET /aqi/{city}?start=&end=` | Daily AQI, category and main pollutant |
| `GET /aqi/{city}/current` | AQI for the 24 hours up to now |
| `GET /cities` | The cities available |
| `GET /health` | Database, Redis, and the latest day loaded |

Days with no data are listed in `missing_dates` instead of being skipped silently.

## How it fits together

```mermaid
flowchart LR
    OM[Open-Meteo API] --> W[worker: 06:00 IST daily]
    W -->|upserts| DB[(PostgreSQL)]
    DB --> API[FastAPI]
    R[(Redis, used from milestone 2)] -.-> API
    API --> U[You]
```

## Air quality: what the numbers mean

Open-Meteo provides US and European AQI but not India's, and the scales differ. Quoting a CPCB
health category against a US AQI number would be wrong. City Desk stores hourly pollutant levels
and calculates the Indian AQI itself, using the method published by the Central Pollution Control
Board (CPCB):

- 24-hour averages for PM2.5, PM10, NO2 and SO2, and the worst 8-hour average for O3 and CO.
- A pollutant needs at least 16 hours of data. The AQI needs at least three pollutants, one of
  them PM2.5 or PM10. Otherwise the answer is "insufficient data", not an estimate.
- The worst pollutant sets the AQI.

The breakpoints and these rules were checked on 19 December 2026 against CPCB's own report,
[National Air Quality Index](https://app.cpcbccr.com/ccr_docs/FINAL-REPORT_AQI_.pdf). They match.

**Limits to know about**

- The pollutant levels come from a weather model, not from CPCB's monitoring stations. Expect them
  to differ from the official AQI for the same city, sometimes by a lot. They have not been
  compared with station readings.
- **Ozone decides most days.** In the 90 days loaded on 19 December 2026, ozone set the AQI on 393
  of 450 city-days, including every day in Mumbai, Nagpur and Pune. The calculation follows CPCB's
  method; the model's afternoon ozone levels are simply high.
- CPCB's index also covers ammonia and lead. Open-Meteo has neither for these cities, so they are
  left out.
- Four details are our choice, because the report does not settle them:
  - An 8-hour average needs at least 6 readings, and its 8 hours lie inside the day.
  - Levels beyond "Very Poor" continue the same slope up to a limit of 500.
  - CPCB marks its two highest ozone bands as based on hourly values. City Desk keeps the worst
    8-hour average there too, which gives a lower number than the hourly peak would.
  - Between two breakpoints the index follows a straight line, and a half rounds up.

## Design choices

- **Safe to re-run.** Every write is an upsert, so loading a day twice updates it instead of
  duplicating it. Each run re-fetches the last 7 days to pick up corrections.
- **Catches up by itself.** The worker checks the clock and the last successful load once a minute.
  If the computer was asleep at 06:00, it loads as soon as it wakes and fills any gap.
- **Completed days only.** Today's figures are partly forecast, so daily tables stop at yesterday.
  Current AQI reports how many of its 24 hours were forecast when they were loaded.
- **One index per table is enough.** Every lookup is "one city, a range of dates", which the
  `(city_id, date)` primary key already serves.
- **Redis is optional at runtime.** The API keeps answering without it.

## Tests

```bash
docker compose up -d --wait db
cd backend && uv run pytest
```

Tests run against a real PostgreSQL, in a separate database, with Open-Meteo replaced by a fake.
The load-test result and the other checks that were run are in
[docs/benchmarks.md](docs/benchmarks.md).

## Roadmap

1. **Data layer and API** (done)
2. LLM gateway: two providers with failover, caching and rate limits
3. Question routing, SQL tools and a checker that rejects any number not in the data
4. Search over an official CPCB document, quoted word for word
5. A 60-question exam, quality scores and continuous integration
6. Web interface with streaming answers and an offline demo

## Data and licence

[Weather data by Open-Meteo.com](https://open-meteo.com/), under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Its free API is for non-commercial use.
AQI values are calculated by City Desk from that data and are not official CPCB readings.
