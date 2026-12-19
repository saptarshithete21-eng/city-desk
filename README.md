# City Desk

[![CI](https://github.com/saptarshithete21-eng/city-desk/actions/workflows/ci.yml/badge.svg)](https://github.com/saptarshithete21-eng/city-desk/actions/workflows/ci.yml)

Was it hotter this week than last week in Nagpur? Is the air okay for a morning run?

City Desk is an assistant for questions like these about Indian cities. Every number comes from a
database, with its date and source. A language model may phrase an answer, but it never supplies a
number.

**Status: milestone 3 of 6.** You can ask a question in English or Hinglish and get an answer
whose every number is checked against the database. Questions about official documents are not
answered yet; see [Roadmap](#roadmap).

## Run it

You need Docker. No API keys and no configuration: without keys everything starts and the data
endpoints work. Only `POST /ask` and the [LLM gateway](#llm-gateway) need a key, and without one
they say so.

```bash
docker compose up --build
```

Then open <http://localhost:8000/docs>. The first start creates the tables and loads 90 days of
weather and air quality for Nagpur, Mumbai, Pune, Delhi and Bengaluru. Once the images are built,
that takes about 12 seconds. After that the worker refreshes the data every day at 06:00 IST.

## API

| Endpoint | Returns |
|---|---|
| `POST /ask` | An answer to a question, with the facts it was built from |
| `GET /weather/{city}?start=&end=` | Daily weather. Defaults to the last 7 completed days |
| `GET /weather/{city}/compare` | The last 7 completed days against the 7 before |
| `GET /aqi/{city}?start=&end=` | Daily AQI, category and main pollutant |
| `GET /aqi/{city}/current` | AQI for the 24 hours up to now |
| `GET /cities` | The cities available |
| `GET /health` | Database, Redis, the latest day loaded, and whether an LLM key is set |
| `POST /llm/check` | Sends one fixed test prompt through the LLM gateway |

Days with no data are listed in `missing_dates` instead of being skipped silently.

## How it fits together

```mermaid
flowchart LR
    OM[Open-Meteo API] --> W[worker: 06:00 IST daily]
    W -->|upserts| DB[(PostgreSQL)]
    DB --> API[FastAPI]
    API --> U[You]
    API --> G[gateway.py]
    G <-->|cache, rate limit| R[(Redis)]
    G -->|first| P1[Groq]
    G -.->|if Groq fails| P2[Gemini]
    G -.->|trace| LF[Langfuse]
```

## How a question is answered

```bash
curl -X POST http://localhost:8000/ask -H 'content-type: application/json' \
  -d '{"question": "Was it hotter this week than last week in Nagpur?"}'
```

Every question takes the same four steps, joined with [LangGraph](https://github.com/langchain-ai/langgraph)
in [backend/app/workflow.py](backend/app/workflow.py). The order is fixed in code. The language
model is called at most twice, never picks a step and never calls a tool, so nothing can loop.

```mermaid
flowchart LR
    Q[Question] --> P[parse_route]
    P -->|SQL or HYBRID| S[sql_tool]
    P -->|RAG| H[hybrid_rag]
    S -->|HYBRID| H
    S -->|SQL| N[number_checker_synthesize]
    H --> N
    P -.->|form refused| N
    N --> A[Answer]
```

1. **`parse_route`.** The model fills in a strict form: the route, city, metric, period and the
   question rewritten in English. It does not answer. Pydantic refuses a reply that is not
   exactly the form. The model only names a period such as `yesterday` or `last_7_days`; Python
   works out the dates.
2. **`sql_tool`.** Python turns the form into parameterised SQL and returns a small dictionary of
   facts. "This week" means the last 7 completed days, compared with the 7 before.
3. **`hybrid_rag`.** Will search the official CPCB document in milestone 4. Until then it finds
   nothing, so a document question is answered "Not found in official documents".
4. **`number_checker_synthesize`.** The model is given the facts, and only the facts, and writes
   one sentence. The number checker then reads that sentence.

The three routes are `SQL` (a city's measured values), `RAG` (what the official document says)
and `HYBRID` (both, as in "Is the air okay for a morning run in Nagpur?").

### The number checker

[backend/app/checker.py](backend/app/checker.py) is plain Python with no database and no
network. It reads three kinds of thing out of the model's sentence, and each must also be in the
facts from SQL:

- **Numbers.** `28.80` matches 28.8, but `29` does not: rounding counts as inventing. Numbers
  written as words are read too.
- **Dates**, in forms such as `2026-12-18`, `18 December 2026` and `12 to 18 December`.
- **Fact words**: the AQI category, the pollutant, and comparison words such as "hotter". The SQL
  tool decides whether it was hotter or cooler, and the model may not reverse it or open with
  "Yes" or "No".

If the sentence fails, a Python template writes the answer from the same facts. If there are no
facts (unknown city, no data, a form the model got wrong), the answer is a fixed sentence that
says so. The response shows which of the three happened in `written_by`, and what the checker
rejected in `checker_rejected`.

Things worth knowing:

- **The model that writes the sentence never sees your words.** It gets the facts as JSON. An
  instruction hidden in a question can only reach the first step, whose output is the strict form.
- **A stored sentence is checked again every time.** The cache key describes the question, not
  its wording (`answer:v1:temperature:nagpur:2026-12-18:7d:compare`), so the same question in
  English and in Hinglish shares one sentence.
- **Python adds the source and the label.** "Not an official CPCB reading" is appended in code,
  so the model cannot drop it.
- **If the model is down or rate limited for the sentence**, the template answers instead.

Limits:

- The checker proves that every number is in the data. It cannot prove that a number sits beside
  the right label: two correct numbers the wrong way round would pass. The response therefore
  includes the raw `facts`, and milestone 5 will measure how often this happens.
- The word "one" is not read as a number, because it is usually a pronoun.
- Questions about today are answered with the latest completed day, and the answer gives its date.
- AQI is not compared between weeks, and AQI values are never averaged.

The first live run with real models is in
[docs/benchmarks.md](docs/benchmarks.md#question-answering-milestone-3).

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

## LLM gateway

Every call to a language model goes through one function, `Gateway.complete` in
[backend/app/gateway.py](backend/app/gateway.py). One call does these steps in order:

1. **Rate limit.** Each user gets 20 calls a minute, counted in Redis. Over that, the API answers
   `429`.
2. **Cache.** The key describes the question, not its wording (for example
   `aqi:nagpur:2026-12-19:7d`), so a repeated question is answered from Redis without calling a
   model. Answers are kept for one day.
3. **First provider: Groq.** A server error, a network error or a `429` is tried once more after
   half a second.
4. **Fallback: Gemini.** Used when Groq still fails, and at once when Groq times out or rejects
   the request. If both fail, the API answers `502`.
5. **Record.** Provider, model, tokens, cost and time taken go to the log and to
   [Langfuse](https://langfuse.com).

Both providers accept the same OpenAI-style request, so the gateway talks to them with plain HTTP
and needs no provider library.

**Nothing here is required to run.** Without API keys the gateway answers "not configured". If
Redis is down it skips the cache and the rate limit. If Langfuse is down or has no keys it skips
the trace. None of these stops an answer.

To switch it on, copy `.env.example` to `.env`, fill in the keys, and restart with
`docker compose up -d`. `.env` is ignored by Git; never put a key anywhere else. Then:

```bash
curl -X POST http://localhost:8000/llm/check
```

The first call shows the provider that answered. The second shows `"cached": true`.

What happens when the first provider fails is measured in
[docs/benchmarks.md](docs/benchmarks.md#gateway-fault-injection-milestone-2).

## Design choices

- **Safe to re-run.** Every write is an upsert, so loading a day twice updates it instead of
  duplicating it. Each run re-fetches the last 7 days to pick up corrections.
- **Catches up by itself.** The worker checks the clock and the last successful load once a minute.
  If the computer was asleep at 06:00, it loads as soon as it wakes and fills any gap.
- **Completed days only.** Today's figures are partly forecast, so daily tables stop at yesterday.
  Current AQI reports how many of its 24 hours were forecast when they were loaded.
- **One index per table is enough.** Every lookup is "one city, a range of dates", which the
  `(city_id, date)` primary key already serves.
- **Redis is optional at runtime.** The API keeps answering without it, and so does the gateway.

## Tests

```bash
docker compose up -d --wait db
cd backend && uv run pytest
```

Tests run against a real PostgreSQL, in a separate database, with Open-Meteo and the LLM providers
replaced by fakes. No test calls a real model or needs a key. GitHub Actions runs the lint and the
tests on every push.
The load-test result and the other checks that were run are in
[docs/benchmarks.md](docs/benchmarks.md).

## Roadmap

1. **Data layer and API** (done)
2. **LLM gateway: two providers with failover, caching and rate limits** (done)
3. **Question routing, SQL tools and a checker that rejects any number not in the data** (done)
4. Search over an official CPCB document, quoted word for word
5. A 60-question exam, quality scores and continuous integration
6. Web interface with streaming answers and an offline demo

## Data and licence

[Weather data by Open-Meteo.com](https://open-meteo.com/), under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Its free API is for non-commercial use.
AQI values are calculated by City Desk from that data and are not official CPCB readings.
