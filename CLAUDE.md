# City Desk

Answers questions about Indian weather and air quality. Every number comes from the database, with
a date and a source. The LLM (from Milestone 2) may phrase answers but never supplies a number.

## Commands
- Start everything: `docker compose up --build` (API docs at http://localhost:8000/docs)
- Tests: `cd backend && uv run pytest` (needs the `db` service running; uses its own `_test` database)
- Format and lint: `cd backend && uv run ruff format . && uv run ruff check .`
- Load data now: `cd backend && uv run python -m app.ingest`
- Load test: `docker compose --profile load run --rm locust`
- Gateway fault test: `cd backend && uv run python -m scripts.fault_injection`

## Where things are (backend/app)
- `queries.py`: all SQL, always with parameters. No SQL anywhere else except migrations.
- `aqi.py`: the CPCB calculation. Pure functions, no database or network.
- `clock.py`: what "today" and "a completed day" mean.
- `open_meteo.py`, `ingest.py`, `worker.py`: fetching, storing and the daily schedule.
- `gateway.py`: the only way to call an LLM. Rate limit, cache, two providers with failover, trace.
- `workflow.py`: the four fixed LangGraph steps every question takes. No loops.
- `extraction.py`: the strict form the LLM fills in, and its prompt.
- `tools.py`: turns the form into facts by calling `queries.py`. Python resolves the dates.
- `checker.py`: the number checker. Pure functions, no database or network.
- `answers.py`: the template, the fixed sentences and the prompt for phrasing.
- `routes.py`, `schemas.py`: the API and the shape of its responses.

## Rules
- Days are Indian calendar days. Times are stored in UTC. Daily tables hold completed days only.
- Open-Meteo has no Indian AQI. Never use its US or European AQI; calculate it in `aqi.py`.
- AQI answers must keep the "Not an official CPCB reading" label.
- If data is missing, say so. Never fill a gap with a guess.
- Writes are upserts, so running a load twice is always safe.
- Change tables only through a new Alembic migration.
- Tests use expected values worked out by hand, not copied from the code's output.
- Every LLM call goes through `Gateway.complete`. Tests use fake providers, never a real LLM.
- The LLM that phrases an answer is given the facts only, never the user's words. Its sentence is
  shown only if `checker.check` returns no problems, cached or not; otherwise the template answers.
- The LLM names a period (`yesterday`, `last_7_days`); Python works out the dates.
- Change a prompt and you must raise `PROMPT_VERSION` in `extraction.py`, so old cached replies are not reused.
- Never commit `.env` or any API key. This repository is public.
- Prefer plain code that can be explained in a minute over clever abstractions.

## Scope
Build one milestone at a time (see README). One weather API, one CPCB PDF, no autonomous agent
loops, no separate gateway service, no scraping of government sites.
