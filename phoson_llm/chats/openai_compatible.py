"""Generic adapter for any OpenAI-compatible Chat Completions API."""

import os
from typing import TYPE_CHECKING, Any
from collections.abc import AsyncIterator

from phoson_llm.utils import SDK_MAX_RETRIES, sdk_timeout
from phoson_llm.pricing import price_table_calculator
from phoson_llm.schemas import Message, LLMEvent, ModelConfig, ToolDefinition
from phoson_llm.chats.base import BaseLLMChat
from phoson_llm.chats._lazy_client import LazySDKClient
from phoson_llm.chats._openai_compatible import (
    KEYLESS_API_KEY,
    is_keyless,
    omit_keyless_auth,
    stream_chat_completions,
)

if TYPE_CHECKING:
    from phoson_llm.chats._openai_compatible import CostCalculator


class OpenAICompatibleChat(LazySDKClient, BaseLLMChat):
    """Generic adapter for OpenAI-compatible Chat Completions APIs.

    Args:
        base_url: The provider's API base URL.
        api_key: API key. Falls back to ``api_key_env`` env var.
        api_key_env: Env var name for API key (default ``"API_KEY"``).
        max_tokens_key: ``"max_tokens"`` or ``"max_completion_tokens"``.
        default_headers: Optional HTTP headers sent with every request.
        cost_calculator: Optional cost callback. Takes precedence over
            ``pricing_provider``; with neither, the cost is reported as
            unknown.
        pricing_provider: Price-table prefix (``"deepseek"``, ``"xai"``, …):
            prices calls from :data:`phoson_llm.pricing.PRICES` via
            :func:`phoson_llm.pricing.price_table_calculator`.
        extra_kwargs: Extra kwargs for ``chat.completions.create``.
        provider_name: Human-readable name for ``repr()``.
        prompt_caching: Opt-in explicit prompt caching. When True the shared
            loop marks the stable prefix (system + tool definitions) and the
            last message with ``cache_control`` content parts. Only enable it
            for endpoints that document the field (Alibaba Model Studio,
            Cheaper Inference for Claude); other OpenAI-compatible backends
            may reject it.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        api_key_env: str = "API_KEY",
        max_tokens_key: str = "max_tokens",
        default_headers: dict[str, str] | None = None,
        cost_calculator: "CostCalculator | None" = None,
        extra_kwargs: dict[str, Any] | None = None,
        provider_name: str | None = None,
        prompt_caching: bool = False,
        pricing_provider: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._max_tokens_key = max_tokens_key
        if cost_calculator is None and pricing_provider:
            cost_calculator = price_table_calculator(pricing_provider)
        self._cost_calculator = cost_calculator
        self._extra_kwargs = extra_kwargs
        self._provider_name = provider_name or "OpenAICompatible"
        self._prompt_caching = prompt_caching

        resolved_key = api_key or os.environ.get(api_key_env) or ""
        # A caller-supplied Authorization header (models.json) still wins.
        self._keyless = is_keyless(resolved_key, default_headers)
        self._client_kwargs: dict[str, Any] = {
            "api_key": resolved_key or KEYLESS_API_KEY,
            "base_url": base_url,
            "default_headers": default_headers or None,
            "max_retries": SDK_MAX_RETRIES,
        }

    def _build_client(self) -> Any:
        from openai import Timeout, AsyncOpenAI

        return AsyncOpenAI(**self._client_kwargs, timeout=sdk_timeout(Timeout))

    def __repr__(self) -> str:
        return f"{self._provider_name}Chat(base_url={self._base_url!r})"

    def _cache_enabled(self, model: str) -> bool:  # noqa: ARG002
        """Whether explicit prompt-cache markers apply to this request.

        Defaults to the static ``prompt_caching`` flag passed to the
        constructor. Adapters whose cache support depends on the model
        (Alibaba Model Studio, where only some Qwen models document the
        ``cache_control`` field) override this to gate per request.
        """
        return self._prompt_caching

    def _coalesce_tool_results(self, model: str) -> bool:  # noqa: ARG002
        """Whether to fuse consecutive tool results on the cache path.

        Off by default: only Alibaba Model Studio accepts the merged form.
        """
        return False

    def _request_kwargs(self, config: ModelConfig) -> dict[str, Any] | None:
        """Extra ``chat.completions.create`` kwargs for this request.

        Defaults to the static ``extra_kwargs`` from the constructor.
        Adapters override it to add per-request values (e.g. a header
        derived from ``config.session_id``).
        """
        return self._extra_kwargs

    def _with_auth(self, extra: dict[str, Any] | None) -> dict[str, Any] | None:
        """Drop the ``Authorization`` header from a keyless request.

        Applied after :meth:`_request_kwargs`, so adapter overrides cannot
        lose it (they may add their own ``extra_headers``, and an explicit
        ``Authorization`` among them is kept).
        """
        return omit_keyless_auth(extra) if self._keyless else extra

    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[LLMEvent]:
        kwargs: dict[str, Any] = {
            "client": self._client,
            "messages": messages,
            "config": config,
            "tools": tools,
            "max_tokens_key": self._max_tokens_key,
            "extra_kwargs": self._with_auth(self._request_kwargs(config)),
            "cache": self._cache_enabled(config.model),
            "coalesce_tool_results": self._coalesce_tool_results(config.model),
        }
        if self._cost_calculator is not None:
            kwargs["cost_calculator"] = self._cost_calculator

        async for event in stream_chat_completions(**kwargs):
            yield event
