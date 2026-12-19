"""Fault injection: what does a failing first provider cost the user?

Sends 100 requests through the real gateway code, with simulated providers that take 50 ms to
answer. The first run has a healthy first provider. The second run has a first provider that
always fails: a timeout, an HTTP 500 and an HTTP 429 in turn. Prints how many requests were
served, by whom, and how long they took.

No real LLM is called and no key is needed.

Run:  cd backend && uv run python -m scripts.fault_injection
"""

import asyncio
import logging
import math

import httpx

from app.gateway import Gateway, GatewayError, Provider
from tests.test_gateway import FakeRedis, answer

REQUESTS = 100
ANSWER_SECONDS = 0.05  # how long a healthy simulated provider takes
TIMEOUT_SECONDS = 10.0  # the gateway's default
FAULTS = ["timeout", 500, 429]

GROQ = Provider("groq", "https://groq.test/v1", "test-key", "groq-model")
GEMINI = Provider("gemini", "https://gemini.test/v1", "test-key", "gemini-model")


def providers(first_provider_fails: bool) -> httpx.MockTransport:
    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "groq.test" and first_provider_fails:
            # The fault depends on the user, so a retry meets the same fault again.
            fault = FAULTS[int(request.headers["x-user"]) % len(FAULTS)]
            if fault == "timeout":
                await asyncio.sleep(TIMEOUT_SECONDS)
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(fault, json={"error": "injected fault"})
        await asyncio.sleep(ANSWER_SECONDS)
        return httpx.Response(200, json=answer("ready"))

    return httpx.MockTransport(handle)


def p95(values: list[float]) -> float:
    """The value that 95% of the requests were at or below."""
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


async def run(first_provider_fails: bool) -> list[tuple[int, str, int]]:
    """Returns (request number, provider that answered, milliseconds) for each request."""
    results = []

    async def one_request(number: int) -> None:
        # Each request gets its own client, only so the fake provider can tell them apart.
        async with httpx.AsyncClient(
            transport=providers(first_provider_fails), headers={"x-user": str(number)}
        ) as http:
            gateway = Gateway([GROQ, GEMINI], FakeRedis(), http, timeout_seconds=TIMEOUT_SECONDS)
            try:
                reply = await gateway.complete(
                    [{"role": "user", "content": "Say ready"}], user=str(number)
                )
            except GatewayError:
                return  # not served
            results.append((number, reply.provider, reply.latency_ms))

    await asyncio.gather(*(one_request(number) for number in range(REQUESTS)))
    return results


def report(title: str, results: list[tuple[int, str, int]]) -> float:
    times = [ms for _, _, ms in results]
    by_provider = {name: sum(1 for _, p, _ in results if p == name) for name in ("groq", "gemini")}
    print(f"{title}: served {len(results)}/{REQUESTS}, {by_provider}, P95 {p95(times)} ms")
    return p95(times)


async def main() -> None:
    logging.getLogger("uvicorn.error").setLevel(logging.CRITICAL)  # hide the expected warnings

    healthy = report("Healthy first provider", await run(first_provider_fails=False))
    results = await run(first_provider_fails=True)
    faulty = report("Failing first provider", results)
    for position, fault in enumerate(FAULTS):
        times = [ms for number, _, ms in results if number % len(FAULTS) == position]
        print(f"  {fault}: {len(times)} requests, P95 {p95(times)} ms")
    print(f"Added P95 latency: {faulty - healthy} ms")


if __name__ == "__main__":
    asyncio.run(main())
