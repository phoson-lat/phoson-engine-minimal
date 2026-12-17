"""OpenCode adapter. Uses the ``OPENCODE_API_KEY`` env var.

OpenCode (https://opencode.ai) serves a curated set of coding models behind
two OpenAI-compatible gateways sharing one key:

- **Zen** (default) — pay-as-you-go, ``https://opencode.ai/zen/v1``.
- **Go** — the flat-fee subscription, ``https://opencode.ai/zen/go/v1``
  (pass it as ``base_url``).

Each model is served through the API its vendor speaks: ``GET /models``
reports it as ``recommended_api``. This adapter speaks Chat Completions, so it
covers the ``chat-completions`` models (DeepSeek, GLM, Kimi, MiniMax, Mistral,
the ``*-free`` ones, …); Claude/Qwen-on-Messages, GPT/Grok-on-Responses and
Gemini models use other wire protocols and are not reachable through it.

Prompt caching: every ``chat-completions`` model caches implicitly upstream
(``capabilities.cache.implicit``), so no ``cache_control`` markers are sent.
Cached reads come back in ``usage.prompt_tokens_details.cached_tokens``, which
the shared streaming loop already reads.

Cost: chat streams carry no billing fields, so each call is priced from the
gateway's own ``GET /models`` catalog (``cost.text``: USD per million tokens,
with cache-read/-write rates). The catalog is keyless, differs between Zen and
Go (so it is kept per base URL), is fetched lazily on the first request and
cached for :data:`CATALOG_TTL_S`; when it cannot be fetched, or the model is
not in it, the cost is reported as unknown rather than guessed. (On Go the
figure is the pay-as-you-go equivalent: the plan itself is flat-fee.)
"""

import math
import time
import asyncio
import logging
from collections.abc import AsyncIterator

import httpx

from phoson_llm.pricing import PriceEntry
from phoson_llm.schemas import Message, LLMEvent, ModelConfig, ToolDefinition
from phoson_llm.chats.openai_compatible import OpenAICompatibleChat

logger = logging.getLogger(__name__)

OPENCODE_BASE_URL = "https://opencode.ai/zen/v1"
OPENCODE_GO_BASE_URL = "https://opencode.ai/zen/go/v1"
ENV_VAR = "OPENCODE_API_KEY"

#: How long a fetched catalog is reused (prices change rarely).
CATALOG_TTL_S = 6 * 3600
#: After a failed fetch, wait this long before trying again.
CATALOG_RETRY_S = 600
#: Deadline for the *whole* refresh (connect, headers and body). Pricing is
#: optional: past it the fetch is abandoned and the cost reads as unknown, so a
#: slow catalog cannot hold up chat (the refresh lock is held meanwhile).
_CATALOG_TIMEOUT_S = 5.0


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        rate = float(value)  # an int beyond float range raises OverflowError
    except OverflowError:
        return None
    return rate if math.isfinite(rate) and rate >= 0 else None


def parse_catalog(payload: object) -> dict[str, PriceEntry]:
    """Map every chat model id (lower-cased) to its per-million price.

    Rows without a usable input/output rate are skipped. A missing cache rate
    stays ``None`` (billed at the input rate, as the provider publishes none).
    """
    prices: dict[str, PriceEntry] = {}
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return prices
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        # Optional pricing metadata must never break chat: tolerate any
        # non-object nesting by treating it as "no price".
        text = _mapping(_mapping(item.get("cost")).get("text"))
        inp, out = _mapping(text.get("input")), _mapping(text.get("output"))
        base_in, base_out = _num(inp.get("price")), _num(out.get("price"))
        if base_in is None or base_out is None:
            continue
        cache = _mapping(inp.get("cache"))
        prices[item["id"].strip().lower()] = PriceEntry(
            input=base_in,
            output=base_out,
            cache_read=_num(cache.get("read")),
            cache_write=_num(cache.get("write")),
        )
    return prices


class _Catalog:
    """Price catalog of one gateway (one per base URL, shared by adapters)."""

    def __init__(self) -> None:
        self.prices: dict[str, PriceEntry] = {}
        self.fetched_at = 0.0
        self.failed_at = 0.0
        self.lock = asyncio.Lock()

    def _expire(self, now: float) -> None:
        """Drop prices past their TTL so a dead catalog reads as unknown."""
        if self.prices and now - self.fetched_at >= CATALOG_TTL_S:
            self.prices = {}

    def fresh(self, now: float) -> bool:
        if self.prices and now - self.fetched_at < CATALOG_TTL_S:
            return True
        return bool(self.failed_at) and now - self.failed_at < CATALOG_RETRY_S

    async def refresh(self, url: str) -> None:
        if self.fresh(time.monotonic()):
            return
        async with self.lock:
            now = time.monotonic()
            if self.fresh(now):
                return
            try:
                async with asyncio.timeout(_CATALOG_TIMEOUT_S):
                    async with httpx.AsyncClient(timeout=_CATALOG_TIMEOUT_S) as client:
                        response = await client.get(url)
                        response.raise_for_status()
                        prices = parse_catalog(response.json())
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                logger.debug("OpenCode price catalog unavailable: %s", exc)
                self.failed_at = now
                self._expire(now)
                return
            if prices:
                self.prices, self.fetched_at, self.failed_at = prices, now, 0.0
            else:
                self.failed_at = now
                self._expire(now)


_CATALOGS: dict[str, _Catalog] = {}


class OpenCodeChat(OpenAICompatibleChat):
    """Adapter for OpenCode Zen / Go (OpenAI-compatible endpoint).

    Args:
        api_key: OpenCode API key. Falls back to ``OPENCODE_API_KEY``.
        base_url: Gateway endpoint. Defaults to Zen; use
            :data:`OPENCODE_GO_BASE_URL` for the Go plan.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url or OPENCODE_BASE_URL,
            api_key=api_key,
            api_key_env=ENV_VAR,
            provider_name="OpenCode",
            cost_calculator=self._catalog_cost,
        )
        self._catalog = _CATALOGS.setdefault(self._base_url, _Catalog())
        self._catalog_url = f"{self._base_url}/models"

    def _catalog_cost(
        self,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> tuple[float, bool]:
        price = self._catalog.prices.get(model.strip().lower())
        if price is None:
            return 0.0, False
        return (
            price.cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
            ),
            True,
        )

    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[LLMEvent]:
        # Pricing never delays or breaks a turn beyond the fetch timeout; a
        # failure just leaves the cost unknown.
        await self._catalog.refresh(self._catalog_url)
        async for event in super().stream(messages, config, tools):
            yield event
