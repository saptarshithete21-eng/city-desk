"""Stand-ins for the LLM providers and Redis, shared by the tests. No test calls a real LLM."""

import httpx
from redis.exceptions import ConnectionError as RedisConnectionError

from app.gateway import Gateway, Provider

GROQ = Provider("groq", "https://groq.test/v1", "groq-test-key", "groq-model")
GEMINI = Provider("gemini", "https://gemini.test/v1", "gemini-test-key", "gemini-model")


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
