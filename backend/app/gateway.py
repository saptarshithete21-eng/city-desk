"""The LLM gateway. Every call to a language model goes through `Gateway.complete`.

One call does these steps in order:

1. Rate limit: each user gets a fixed number of calls a minute.
2. Cache: if this question was answered before, return the stored answer.
3. Ask the first provider. A server error or a 429 is tried once more after a short wait.
4. If the first provider still fails, or times out, ask the second one.
5. Store the answer in the cache, write a log line and send a trace to Langfuse.

Redis and Langfuse are helpers, not requirements: if either is down, the call still goes through.
"""

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass

import httpx
from redis.exceptions import RedisError

from app.config import Settings

logger = logging.getLogger("uvicorn.error")

REDIS_ERRORS = (RedisError, OSError)


class GatewayError(Exception):
    """Base class, so a caller can catch every gateway problem at once."""


class NotConfigured(GatewayError):
    """No provider has an API key."""


class RateLimited(GatewayError):
    """This user has used up their calls for the current minute."""


class AllProvidersFailed(GatewayError):
    """Every configured provider failed."""


class ProviderError(Exception):
    """One provider failed once. `retryable` says if asking it again might work."""

    def __init__(self, reason: str, retryable: bool):
        super().__init__(reason)
        self.retryable = retryable


@dataclass(frozen=True)
class Provider:
    """One LLM service that accepts OpenAI-style chat requests."""

    name: str
    base_url: str
    api_key: str
    model: str
    # US dollars for a million tokens. Zero on a free tier.
    input_price: float = 0.0
    output_price: float = 0.0


@dataclass(frozen=True)
class Reply:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int  # how long the caller waited, failed attempts included
    cached: bool = False


def providers_from_settings(settings: Settings) -> list[Provider]:
    """The providers that have a key, first choice first. No keys gives an empty list."""
    candidates = [
        Provider(
            "groq",
            settings.groq_url,
            settings.groq_api_key,
            settings.groq_model,
            settings.groq_input_price,
            settings.groq_output_price,
        ),
        Provider(
            "gemini",
            settings.gemini_url,
            settings.gemini_api_key,
            settings.gemini_model,
            settings.gemini_input_price,
            settings.gemini_output_price,
        ),
    ]
    return [provider for provider in candidates if provider.api_key]


def langfuse_from_settings(settings: Settings):
    """A Langfuse client, or None when its keys are not set."""
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        return None
    from langfuse import Langfuse  # imported here so the app starts quickly without it

    return Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        base_url=settings.langfuse_base_url,
    )


def cost_usd(provider: Provider, input_tokens: int, output_tokens: int) -> float:
    spent = input_tokens * provider.input_price + output_tokens * provider.output_price
    return spent / 1_000_000


class Gateway:
    def __init__(
        self,
        providers: list[Provider],
        redis,
        http: httpx.AsyncClient,
        *,
        langfuse=None,
        timeout_seconds: float = 10.0,
        retries: int = 1,
        backoff_seconds: float = 0.5,
        cache_ttl_seconds: int = 86_400,
        requests_per_minute: int = 20,
        sleep=asyncio.sleep,  # tests pass a fake, so they do not really wait
    ):
        self.providers = providers
        self.redis = redis
        self.http = http
        self.langfuse = langfuse
        self.timeout_seconds = timeout_seconds
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self.cache_ttl_seconds = cache_ttl_seconds
        self.requests_per_minute = requests_per_minute
        self.sleep = sleep

    @property
    def configured(self) -> bool:
        return bool(self.providers)

    async def complete(
        self,
        messages: list[dict],
        *,
        user: str,
        cache_key: str | None = None,
        json_mode: bool = False,
    ) -> Reply:
        """Answer `messages` (OpenAI chat format), from the cache if possible.

        `cache_key` should describe the question, not its wording, for example
        "aqi:nagpur:2026-12-19:7d". Without one, the exact messages are the key.
        `json_mode` asks the provider for a JSON object. The caller must still check the
        reply: this makes valid JSON likely, it does not promise the right fields.
        """
        if not self.providers:
            raise NotConfigured("No LLM provider has an API key")
        await self._check_rate_limit(user)

        started = time.perf_counter()
        redis_key = "llm:cache:" + (cache_key or _fingerprint(messages))
        trace = self._trace_start(messages, redis_key)

        stored = await self._cache_get(redis_key)
        if stored is not None:
            # A cache hit calls no provider, so it spends no tokens and no money.
            reply = Reply(
                text=stored["text"],
                provider=stored["provider"],
                model=stored["model"],
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
                latency_ms=_ms_since(started),
                cached=True,
            )
            self._record(trace, reply, failures=[])
            return reply

        failures = []
        for provider in self.providers:
            try:
                text, input_tokens, output_tokens = await self._ask_with_retries(
                    provider, messages, json_mode
                )
            except ProviderError as error:
                failures.append(f"{provider.name}: {error}")
                continue
            reply = Reply(
                text=text,
                provider=provider.name,
                model=provider.model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd(provider, input_tokens, output_tokens),
                latency_ms=_ms_since(started),
            )
            await self._cache_set(redis_key, reply)
            self._record(trace, reply, failures)
            return reply

        error = AllProvidersFailed("; ".join(failures))
        self._trace_error(trace, error)
        raise error

    # --- Providers ------------------------------------------------------------------------

    async def _ask_with_retries(
        self, provider: Provider, messages: list[dict], json_mode: bool
    ) -> tuple[str, int, int]:
        for attempt in range(self.retries + 1):
            try:
                return await self._ask(provider, messages, json_mode)
            except ProviderError as error:
                logger.warning("LLM %s failed (try %d): %s", provider.name, attempt + 1, error)
                if not error.retryable or attempt == self.retries:
                    raise
                # Wait 0.5 s before the second try, 1 s before the third, and so on.
                await self.sleep(self.backoff_seconds * 2**attempt)

    async def _ask(
        self, provider: Provider, messages: list[dict], json_mode: bool = False
    ) -> tuple[str, int, int]:
        """One request to one provider. Returns the text and the tokens in and out."""
        payload = {"model": provider.model, "messages": messages, "temperature": 0}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        try:
            response = await self.http.post(
                f"{provider.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {provider.api_key}"},
                json=payload,
                timeout=self.timeout_seconds,
            )
        except httpx.TimeoutException as error:
            # We already waited the full timeout. Waiting again would double it, so move on.
            raise ProviderError("timed out", retryable=False) from error
        except httpx.TransportError as error:
            raise ProviderError(
                f"network error ({type(error).__name__})", retryable=True
            ) from error

        status = response.status_code
        if status == 429 or status >= 500:
            raise ProviderError(f"HTTP {status}", retryable=True)
        if status != 200:
            # For example a wrong key or an unknown model. Asking again cannot fix that.
            raise ProviderError(f"HTTP {status}", retryable=False)

        try:
            body = response.json()
            text = body["choices"][0]["message"]["content"]
            usage = body.get("usage") or {}
            input_tokens = int(usage.get("prompt_tokens", 0))
            output_tokens = int(usage.get("completion_tokens", 0))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            raise ProviderError("answer was not in the expected shape", retryable=False) from error
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("answer was empty", retryable=False)
        return text, input_tokens, output_tokens

    # --- Redis: rate limit and cache ------------------------------------------------------

    async def _check_rate_limit(self, user: str) -> None:
        """Count this user's calls. The count starts at the first call and lasts 60 seconds."""
        key = f"llm:rate:{user}"
        try:
            count = await self.redis.incr(key)
            if count == 1:
                await self.redis.expire(key, 60)
        except REDIS_ERRORS as error:
            # Without Redis we cannot count, and refusing everyone would be worse.
            logger.warning("Rate limit skipped, Redis unavailable: %r", error)
            return
        if count > self.requests_per_minute:
            raise RateLimited(f"More than {self.requests_per_minute} LLM calls in a minute")

    async def _cache_get(self, key: str) -> dict | None:
        try:
            stored = await self.redis.get(key)
        except REDIS_ERRORS as error:
            logger.warning("Cache read skipped, Redis unavailable: %r", error)
            return None
        return json.loads(stored) if stored else None

    async def _cache_set(self, key: str, reply: Reply) -> None:
        value = json.dumps({"text": reply.text, "provider": reply.provider, "model": reply.model})
        try:
            await self.redis.set(key, value, ex=self.cache_ttl_seconds)
        except REDIS_ERRORS as error:
            logger.warning("Cache write skipped, Redis unavailable: %r", error)

    # --- Log and Langfuse trace -----------------------------------------------------------
    # Langfuse sends in a background thread. Any error from it is logged and then ignored:
    # a tracing problem must never cost the user their answer.

    def _trace_start(self, messages: list[dict], redis_key: str):
        if self.langfuse is None:
            return None
        try:
            return self.langfuse.start_observation(
                name="gateway.complete",
                as_type="generation",
                input=messages,
                metadata={"cache_key": redis_key},
            )
        except Exception as error:
            logger.warning("Langfuse trace skipped: %r", error)
            return None

    def _record(self, trace, reply: Reply, failures: list[str]) -> None:
        logger.info(
            "LLM answer from %s (%s)%s: %d tokens in, %d out, $%.6f, %d ms%s",
            reply.provider,
            reply.model,
            " [cache]" if reply.cached else "",
            reply.input_tokens,
            reply.output_tokens,
            reply.cost_usd,
            reply.latency_ms,
            f", after failures: {failures}" if failures else "",
        )
        if trace is None:
            return
        try:
            trace.update(
                output=reply.text,
                model=reply.model,
                usage_details={"input": reply.input_tokens, "output": reply.output_tokens},
                cost_details={"total": reply.cost_usd},
                metadata={"provider": reply.provider, "cached": reply.cached, "failures": failures},
            )
            trace.end()
        except Exception as error:
            logger.warning("Langfuse trace skipped: %r", error)

    def _trace_error(self, trace, error: Exception) -> None:
        logger.error("LLM call failed on every provider: %s", error)
        if trace is None:
            return
        try:
            trace.update(level="ERROR", status_message=str(error))
            trace.end()
        except Exception as trace_error:
            logger.warning("Langfuse trace skipped: %r", trace_error)


def _fingerprint(messages: list[dict]) -> str:
    """A short, fixed-length key for these exact messages."""
    return hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()


def _ms_since(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)
