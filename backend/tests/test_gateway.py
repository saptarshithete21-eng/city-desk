"""Gateway tests. The providers, Redis and Langfuse are all fakes: no test calls a real LLM."""

import json

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings
from app.gateway import (
    AllProvidersFailed,
    Gateway,
    NotConfigured,
    Provider,
    RateLimited,
    providers_from_settings,
)
from app.main import app

GROQ = Provider("groq", "https://groq.test/v1", "groq-test-key", "groq-model")
GEMINI = Provider("gemini", "https://gemini.test/v1", "gemini-test-key", "gemini-model")
MESSAGES = [{"role": "user", "content": "Say ready"}]


def answer(text: str, tokens_in: int = 12, tokens_out: int = 3) -> dict:
    """What a provider sends back on success, in OpenAI's format."""
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out},
    }


class FakeProviders:
    """Stands in for both providers. Each host plays its list of outcomes in order.

    An outcome is an HTTP status to fail with, "timeout", "network", or a dict to send as a
    successful answer. A host with no outcomes left answers with its own name.
    """

    def __init__(self, groq=(), gemini=()):
        self.outcomes = {"groq.test": list(groq), "gemini.test": list(gemini)}
        self.requests = {"groq.test": [], "gemini.test": []}

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.requests[host].append(request)
        outcomes = self.outcomes[host]
        outcome = outcomes.pop(0) if outcomes else answer(f"from {host}")
        if outcome == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if outcome == "network":
            raise httpx.ConnectError("refused", request=request)
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"error": "injected fault"})
        return httpx.Response(200, json=outcome)

    def calls(self, host: str) -> int:
        return len(self.requests[host])


class FakeRedis:
    def __init__(self, up: bool = True):
        self.up = up
        self.values = {}
        self.lifetimes = {}  # key -> seconds until Redis would delete it

    def _check(self):
        if not self.up:
            raise RedisConnectionError("refused")

    async def get(self, key):
        self._check()
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self._check()
        self.values[key] = value
        self.lifetimes[key] = ex

    async def incr(self, key):
        self._check()
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key, seconds):
        self._check()
        self.lifetimes[key] = seconds


def make_gateway(fake: FakeProviders, redis=None, providers=(GROQ, GEMINI), **options):
    """A gateway wired to the fakes. `gateway.sleeps` lists the waits it asked for."""
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    gateway = Gateway(
        list(providers),
        redis if redis is not None else FakeRedis(),
        httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)),
        sleep=fake_sleep,
        **options,
    )
    gateway.sleeps = sleeps
    return gateway


# --- The first provider works ---------------------------------------------------------------


async def test_first_provider_answers_and_the_second_is_not_called():
    fake = FakeProviders(groq=[answer("ready", tokens_in=12, tokens_out=3)])
    reply = await make_gateway(fake).complete(MESSAGES, user="u1")

    assert (reply.text, reply.provider, reply.model) == ("ready", "groq", "groq-model")
    assert (reply.input_tokens, reply.output_tokens, reply.cached) == (12, 3, False)
    assert fake.calls("gemini.test") == 0


async def test_request_carries_the_key_model_and_messages():
    fake = FakeProviders()
    await make_gateway(fake).complete(MESSAGES, user="u1")

    request = fake.requests["groq.test"][0]
    assert str(request.url) == "https://groq.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer groq-test-key"
    assert json.loads(request.content) == {
        "model": "groq-model",
        "messages": [{"role": "user", "content": "Say ready"}],
        "temperature": 0,
    }


async def test_cost_is_tokens_times_price_per_million():
    # 1,000 tokens in at $0.10 a million = $0.0001. 500 out at $0.40 a million = $0.0002.
    priced = Provider("groq", "https://groq.test/v1", "k", "m", input_price=0.10, output_price=0.40)
    fake = FakeProviders(groq=[answer("ready", tokens_in=1000, tokens_out=500)])
    reply = await make_gateway(fake, providers=[priced]).complete(MESSAGES, user="u1")
    assert reply.cost_usd == pytest.approx(0.0003)


# --- Retries and failover -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("groq_outcomes", "groq_calls", "waits"),
    [
        (["timeout"], 1, []),  # already waited the full timeout: no second try
        ([500, 500], 2, [0.5]),  # server error: one more try after 0.5 s
        ([429, 429], 2, [0.5]),  # told to slow down: one more try after 0.5 s
        (["network", "network"], 2, [0.5]),
        ([401], 1, []),  # a wrong key cannot be fixed by asking again
        ([{"choices": []}], 1, []),  # a 200 that holds no answer
    ],
)
async def test_second_provider_answers_when_the_first_fails(groq_outcomes, groq_calls, waits):
    fake = FakeProviders(groq=groq_outcomes, gemini=[answer("ready")])
    gateway = make_gateway(fake)
    reply = await gateway.complete(MESSAGES, user="u1")

    assert (reply.text, reply.provider) == ("ready", "gemini")
    assert fake.calls("groq.test") == groq_calls
    assert fake.calls("gemini.test") == 1
    assert gateway.sleeps == waits


async def test_a_retry_that_works_needs_no_failover():
    fake = FakeProviders(groq=[503, answer("ready")])
    gateway = make_gateway(fake)
    reply = await gateway.complete(MESSAGES, user="u1")

    assert reply.provider == "groq"
    assert (fake.calls("groq.test"), fake.calls("gemini.test")) == (2, 0)
    assert gateway.sleeps == [0.5]


async def test_each_wait_is_twice_the_one_before():
    fake = FakeProviders(groq=[500, 500, 500])
    gateway = make_gateway(fake, retries=2)
    await gateway.complete(MESSAGES, user="u1")
    assert gateway.sleeps == [0.5, 1.0]


async def test_both_providers_failing_raises_one_clear_error():
    fake = FakeProviders(groq=["timeout"], gemini=[500, 500])
    with pytest.raises(AllProvidersFailed) as raised:
        await make_gateway(fake).complete(MESSAGES, user="u1")
    assert str(raised.value) == "groq: timed out; gemini: HTTP 500"


# --- Cache ----------------------------------------------------------------------------------


async def test_second_identical_call_comes_from_the_cache():
    fake = FakeProviders(groq=[answer("ready")])
    redis = FakeRedis()
    gateway = make_gateway(fake, redis)

    first = await gateway.complete(MESSAGES, user="u1", cache_key="aqi:nagpur:2026-12-19:7d")
    second = await gateway.complete(MESSAGES, user="u1", cache_key="aqi:nagpur:2026-12-19:7d")

    assert (first.cached, second.cached) == (False, True)
    assert (second.text, second.provider) == ("ready", "groq")
    assert fake.calls("groq.test") == 1
    # A cache hit calls no provider, so it spends nothing.
    assert (second.input_tokens, second.output_tokens, second.cost_usd) == (0, 0, 0.0)
    # Stored for one day: 24 * 60 * 60 seconds.
    assert redis.lifetimes["llm:cache:aqi:nagpur:2026-12-19:7d"] == 86_400


async def test_same_cache_key_hits_even_when_the_wording_differs():
    fake = FakeProviders()
    gateway = make_gateway(fake)
    reworded = [{"role": "user", "content": "Please say ready"}]

    await gateway.complete(MESSAGES, user="u1", cache_key="check")
    second = await gateway.complete(reworded, user="u1", cache_key="check")

    assert second.cached is True
    assert fake.calls("groq.test") == 1


async def test_without_a_cache_key_different_messages_are_different_questions():
    fake = FakeProviders()
    gateway = make_gateway(fake)
    other = [{"role": "user", "content": "Say steady"}]

    await gateway.complete(MESSAGES, user="u1")
    second = await gateway.complete(other, user="u1")
    third = await gateway.complete(MESSAGES, user="u1")

    assert (second.cached, third.cached) == (False, True)
    assert fake.calls("groq.test") == 2


async def test_redis_being_down_skips_the_cache_and_still_answers():
    fake = FakeProviders()
    gateway = make_gateway(fake, FakeRedis(up=False))

    first = await gateway.complete(MESSAGES, user="u1", cache_key="check")
    second = await gateway.complete(MESSAGES, user="u1", cache_key="check")

    assert (first.text, first.cached, second.cached) == ("from groq.test", False, False)
    assert fake.calls("groq.test") == 2


# --- Rate limit -----------------------------------------------------------------------------


async def test_call_over_the_limit_is_refused_before_any_provider_is_asked():
    fake = FakeProviders()
    redis = FakeRedis()
    gateway = make_gateway(fake, redis, requests_per_minute=2)

    await gateway.complete(MESSAGES, user="u1")
    await gateway.complete(MESSAGES, user="u1")
    with pytest.raises(RateLimited):
        await gateway.complete(MESSAGES, user="u1")

    assert redis.lifetimes["llm:rate:u1"] == 60  # the count is forgotten after a minute
    # Another user has their own count.
    assert (await gateway.complete(MESSAGES, user="u2")).text == "from groq.test"


# --- Not configured -------------------------------------------------------------------------


async def test_no_providers_raises_not_configured():
    gateway = make_gateway(FakeProviders(), providers=[])
    assert gateway.configured is False
    with pytest.raises(NotConfigured):
        await gateway.complete(MESSAGES, user="u1")


@pytest.mark.parametrize(
    ("groq_key", "gemini_key", "expected"),
    [
        ("", "", []),
        ("g", "", ["groq"]),
        ("", "m", ["gemini"]),
        ("g", "m", ["groq", "gemini"]),  # Groq is asked first
    ],
)
def test_only_providers_with_a_key_are_used(groq_key, gemini_key, expected):
    settings = Settings(groq_api_key=groq_key, gemini_api_key=gemini_key)
    assert [provider.name for provider in providers_from_settings(settings)] == expected


# --- Langfuse -------------------------------------------------------------------------------


class FakeTrace:
    def __init__(self):
        self.fields = {}
        self.ended = False

    def update(self, **fields):
        self.fields.update(fields)

    def end(self):
        self.ended = True


class FakeLangfuse:
    def __init__(self, broken: bool = False):
        self.broken = broken
        self.traces = []

    def start_observation(self, **fields):
        if self.broken:
            raise RuntimeError("Langfuse is unreachable")
        trace = FakeTrace()
        trace.fields.update(fields)
        self.traces.append(trace)
        return trace


async def test_each_call_is_traced_with_tokens_and_the_provider_that_answered():
    fake = FakeProviders(groq=[500, 500], gemini=[answer("ready", tokens_in=12, tokens_out=3)])
    langfuse = FakeLangfuse()
    await make_gateway(fake, langfuse=langfuse).complete(MESSAGES, user="u1")

    (trace,) = langfuse.traces
    assert trace.ended
    assert trace.fields["input"] == MESSAGES
    assert trace.fields["output"] == "ready"
    assert trace.fields["model"] == "gemini-model"
    assert trace.fields["usage_details"] == {"input": 12, "output": 3}
    assert trace.fields["metadata"] == {
        "provider": "gemini",
        "cached": False,
        "failures": ["groq: HTTP 500"],
    }


async def test_a_failed_call_is_traced_as_an_error():
    fake = FakeProviders(groq=[401], gemini=[401])
    langfuse = FakeLangfuse()
    with pytest.raises(AllProvidersFailed):
        await make_gateway(fake, langfuse=langfuse).complete(MESSAGES, user="u1")

    (trace,) = langfuse.traces
    assert trace.ended
    assert trace.fields["level"] == "ERROR"
    assert trace.fields["status_message"] == "groq: HTTP 401; gemini: HTTP 401"


async def test_langfuse_being_down_does_not_stop_the_answer():
    gateway = make_gateway(FakeProviders(), langfuse=FakeLangfuse(broken=True))
    assert (await gateway.complete(MESSAGES, user="u1")).text == "from groq.test"


# --- Through the API ------------------------------------------------------------------------


@pytest.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def test_check_endpoint_answers_then_serves_the_cache(client):
    fake = FakeProviders(groq=[answer("ready", tokens_in=12, tokens_out=3)])
    app.state.gateway = make_gateway(fake)

    first = (await client.post("/llm/check")).json()
    second = (await client.post("/llm/check")).json()

    assert (first["reply"], first["provider"], first["cached"]) == ("ready", "groq", False)
    assert (first["input_tokens"], first["output_tokens"]) == (12, 3)
    assert (second["reply"], second["cached"]) == ("ready", True)
    assert fake.calls("groq.test") == 1


async def test_check_endpoint_without_keys_says_not_configured(client):
    app.state.gateway = make_gateway(FakeProviders(), providers=[])
    response = await client.post("/llm/check")
    assert response.status_code == 503
    assert "No LLM provider is configured" in response.json()["detail"]


async def test_check_endpoint_over_the_limit_gives_429(client):
    app.state.gateway = make_gateway(FakeProviders(), requests_per_minute=1)
    assert (await client.post("/llm/check")).status_code == 200
    assert (await client.post("/llm/check")).status_code == 429


async def test_check_endpoint_with_every_provider_down_gives_502_without_details(client):
    app.state.gateway = make_gateway(FakeProviders(groq=[401], gemini=[401]))
    response = await client.post("/llm/check")
    assert response.status_code == 502
    assert "401" not in response.text  # internal details stay in the log
