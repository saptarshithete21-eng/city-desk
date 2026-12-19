# Benchmarks and checks

Measured on 19 December 2026 on one laptop: Apple M4, 10 cores, 16 GB of memory, macOS 26.6,
Docker 29.10 with 10 CPUs and 8 GB. The load generator ran on the same machine as the API and the
database, so these are laptop numbers, not a forecast for a server.

## Load test

```bash
docker compose --profile load run --rm locust
```

50 simulated users for 2 minutes. Each waits 0.1 to 0.5 seconds between requests and picks one of
five endpoints. The API ran as a single process with a pool of 10 database connections. There is
no cache yet.

| | Result | Target |
|---|---|---|
| Requests | 19,340 | |
| Failed requests | 0 | 0 |
| Median response time | 2 ms | |
| 95th percentile (P95) | 6 ms | under 200 ms |
| 99th percentile | 9 ms | |
| Slowest request | 39 ms | |
| Requests per second | 161 | |

| Endpoint | Requests | Median | P95 | P99 |
|---|---|---|---|---|
| `GET /weather/{city}` | 5,134 | 2 ms | 6 ms | 9 ms |
| `GET /weather/{city}/compare` | 3,798 | 3 ms | 6 ms | 9 ms |
| `GET /aqi/{city}` | 3,915 | 2 ms | 6 ms | 11 ms |
| `GET /aqi/{city}/current` | 5,171 | 2 ms | 6 ms | 8 ms |
| `GET /cities` | 1,322 | 2 ms | 4 ms | 7 ms |

How to read this:

- 161 requests per second is what 50 users with those pauses send. It is not the most the API can
  handle; this test did not look for that limit.
- The responses are fast because each one is one or two lookups by primary key in tables of a few
  thousand rows. Milestone 2 adds calls to a language model, which will take far longer than the
  database does.
- An earlier run on the same day gave the same P95 (6 ms, 19,364 requests, no failures).

## Gateway fault injection (Milestone 2)

```bash
cd backend && uv run python -m scripts.fault_injection
```

100 requests at once through the real gateway code. The two providers are simulated in the same
process and take 50 ms to answer; no real LLM is called. In the second run the first provider
always fails: a timeout, an HTTP 500 and an HTTP 429 in turn.

| Run | Served | Answered by | P95 |
|---|---|---|---|
| First provider healthy | 100 of 100 | first provider: 100 | 52 ms |
| First provider always failing | 100 of 100 | fallback: 100 | 10,052 ms |

| Fault on the first provider | Requests | P95 | Where the time goes |
|---|---|---|---|
| Timeout | 34 | 10,053 ms | the 10 s timeout, then the fallback's 50 ms |
| HTTP 500 | 33 | 555 ms | one retry after a 0.5 s wait, then the fallback |
| HTTP 429 | 33 | 555 ms | one retry after a 0.5 s wait, then the fallback |

How to read this:

- Every request was served by the fallback. That is the result that matters.
- The added P95 latency is 10,000 ms, and all of it is the timeout. The gateway does not retry a
  provider that timed out, because that would double the wait.
- These numbers follow from three settings (`LLM_TIMEOUT_SECONDS`, `LLM_RETRIES`,
  `LLM_BACKOFF_SECONDS`) and a simulated provider. They show what a failure costs with the
  defaults. They do not say how fast Groq or Gemini are.

### Live check with the real providers

Run once on 19 December 2026 with real keys, through `POST /llm/check` and the gateway code. These
are single calls, not a benchmark.

| Check | Result |
|---|---|
| First call | Groq (`openai/gpt-oss-20b`) answered in 553 ms: 78 tokens in, 68 out |
| Same call again | Served from the Redis cache in 1 ms, no tokens spent |
| Gemini alone | `gemini-3.5-flash-lite` answered in 1,018 ms: 8 tokens in, 1 out |
| Failover | With a wrong Groq key on purpose, Groq answered 401 and Gemini answered in 598 ms |
| Langfuse | Both `/llm/check` calls were stored with model, output, token counts and provider |

## Question answering (Milestone 3)

Run once on 19 December 2026 through `POST /ask` with real keys. These are single calls on free
tiers, not a benchmark: the 60-question exam in milestone 5 will measure accuracy.

| Question | Route | Answer | Written by |
|---|---|---|---|
| Was it hotter this week than last week in Nagpur? | SQL | The average daily maximum temperature in Nagpur from 12 December 2026 to 18 December 2026 was 28.8 °C, which is 2.5 °C cooler than the average of 31.3 °C from 5 December 2026 to 11 December 2026. | model |
| Nagpur mein is hafte pichle hafte se zyada garmi thi kya? | SQL | The same sentence, from the cache | model |
| Nagpur ka AQI kya hai? | SQL | The air quality index in Nagpur on 18 December 2026 was 120, which is Moderate, with O3 as the main pollutant. Not an official CPCB reading. | model |
| What is the AQI in Nagpur? | SQL | The same sentence, from the cache | model |
| Mumbai mein kal kitni garmi thi? | SQL | The maximum temperature in Mumbai on 18 December 2026 was 31.8°C. | model |
| Mumbai mein parso kitni garmi thi? | SQL | The maximum temperature in Mumbai was 30.8 °C on 17 December 2026. | model |
| Is the air okay for a morning run in Nagpur? | HYBRID | The Nagpur AQI sentence above, then: Official health advice: Not found in official documents. | model |
| What are the CPCB health brackets for Severe AQI? | RAG | Not found in official documents. | fixed sentence |
| asdf qwerty 12345 | RAG | Not found in official documents. | fixed sentence |
| Chennai mein kal kitni baarish hui? | SQL | I have no data for that city. I have data for Nagpur, Mumbai, Pune, Delhi, Bengaluru. | fixed sentence |

Every number and date in those answers was then looked up with SQL run directly on the tables:

| In the answer | In PostgreSQL |
|---|---|
| Nagpur, 12 to 18 December 2026: 28.8 °C | `weather_daily`: 7 rows, `round(avg(temp_max_c), 1)` = 28.8 |
| Nagpur, 5 to 11 December 2026: 31.3 °C | `weather_daily`: 7 rows, `round(avg(temp_max_c), 1)` = 31.3 |
| 2.5 °C cooler | 31.3 - 28.8, subtracted in Python from the two values above |
| Nagpur, 18 December 2026: AQI 120, Moderate, O3 | `aqi_daily` row: 120, Moderate, O3 |
| Mumbai, 18 December 2026: 31.8 °C | `weather_daily` row: `temp_max_c` = 31.8 |
| Mumbai, 17 December 2026: 30.8 °C | `weather_daily` row: `temp_max_c` = 30.8 |

Other things the run showed:

- One question costs two model calls of about 0.5 to 1.4 seconds each. A repeated or reworded
  question reused the stored sentence in 1 ms and spent tokens only on reading the question.
- Groq's model reasons before it answers: reading one question took about 590 tokens in and 170
  to 900 out. After nine questions in a few minutes Groq's free tier answered `429`, and the
  gateway served the next sentence from Gemini. The checker passed that sentence too.
- Gemini on its own, asked for a JSON object, returned a valid form in 789 ms.

The run found two problems, which are fixed:

- For "Chennai mein kal kitni baarish hui?", the model was asked to work out yesterday's date
  and gave the 17th instead of the 18th. That question was refused anyway, because there is no
  data for Chennai, but the same slip for a known city would have answered for the wrong day.
  The model now only names the period (`yesterday`, `day_before_yesterday`) and Python works out
  the date. The table above is from after the fix.
- For the morning-run question the model chose the `HYBRID` route but left the metric empty, so
  the question was refused as unclear. `HYBRID` means "AQI plus official advice", so the SQL step
  for that route is now always an AQI lookup.

## Other checks

| Check | Result |
|---|---|
| Clean start | With the images already built, `docker compose up` had every service healthy and 90 days for all 5 cities loaded after 12 seconds. The load itself took 2 seconds (450 weather rows, 11,160 hourly air rows, 450 AQI rows). |
| Restart | After stopping and starting again, the data was still there and nothing was loaded twice. |
| Stored data against Open-Meteo | 69,660 stored values (2,700 weather, 66,960 air) were compared with a separate download made minutes after the load. All were equal. |
| AQI against a second calculation | A separately written AQI calculation gave the same AQI, category and main pollutant on all 450 city-days. |
| API against the tables | Every weather and AQI row the API returns for the 90 days, plus the comparison and current-AQI answers for each city, matched SQL run directly on the tables. |
| Database restarted while in use | With one request a second, the API answered `503` for about one second and then recovered by itself. |
| Tests | 321 tests pass in about 5 seconds (129 at the end of Milestone 1, 158 at the end of Milestone 2). |

Two of these checks found problems, which are fixed:

- AQI values ending in exactly one half were rounded to the nearest even number (50.5 became 50),
  because that is what Python's `round()` does. Eight of the 450 days were one point low. Halves
  now round up.
- An answer from Open-Meteo in an unexpected shape (a web page instead of JSON, text where a
  number should be) already made the load fail without storing anything, but the recorded error
  was a raw Python message. It is now a plain sentence, and values that are not numbers are
  rejected before anything is stored.
