"""OpenRouter adapter.

OpenRouter speaks the OpenAI Chat Completions protocol with a different
base URL and a few optional analytics headers. The streaming loop is
the shared one in :mod:`phoson_llm.chats._openai_compatible`; this
module configures the client and adds the provider-specific bits:

- **App attribution headers** (``HTTP-Referer`` / ``X-OpenRouter-Title``
  / ``X-OpenRouter-Categories``) — by default this adapter identifies
  itself as *phoson-cli*, the same way other agent CLIs (OpenCode,
  Hermes, ...) attribute their usage. Pass ``http_referer`` /
  ``app_title`` to override.
- **Prompt caching** (IMPROVEMENTS.md G2 / #69):
  - ``config.session_id`` is forwarded as ``extra_body["session"]`` —
    OpenRouter uses it as the *sticky routing* key, so repeated requests
    of a conversation land on the same upstream provider and its prompt
    cache stays warm from the first turn. (Sent through ``extra_body``
    rather than as a bare top-level kwarg because the OpenAI SDK's
    ``chat.completions.create()`` only recognizes the fields it declares
    itself — anything else is silently dropped unless routed through
    ``extra_body``.)
  - For ``anthropic/*`` models ``extra_body["cache_control"] =
    {"type": "ephemeral"}`` enables *automatic* caching (OpenRouter
    advances the breakpoint as the conversation grows and translates it
    for Bedrock/Vertex). Models with implicit caching (OpenAI, DeepSeek,
    Gemini 2.5+) need nothing.

Cost accounting (IMPROVEMENTS.md I-88): OpenRouter includes a
``cost`` field on the ``usage`` object of every response (the amount
actually charged to the caller's account). The shared streaming loop
reads it and reports it as an authoritative ``UsageEvent.cost_usd``
(``cost_known=True``), so session metrics and the TUI header show the
real USD cost instead of ``$0.0000``. No local price table is involved
— the provider's number is the truth.
"""

import os
from typing import Any
from collections.abc import AsyncIterator

from phoson_llm.utils import SDK_MAX_RETRIES, sdk_timeout
from phoson_llm.schemas import (
    Message,
    LLMEvent,
    ModelConfig,
    ToolDefinition,
)
from phoson_llm.chats.base import BaseLLMChat
from phoson_llm.capabilities import lookup, refresh_openrouter_capabilities
from phoson_llm.chats._lazy_client import LazySDKClient
from phoson_llm.chats._openai_compatible import stream_chat_completions

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

#: Default app-attribution identity (OpenRouter rankings/analytics).
DEFAULT_HTTP_REFERER = "https://phoson.lat"
DEFAULT_APP_TITLE = "phoson-cli"
DEFAULT_APP_CATEGORIES = "cli-agent"

#: Top-level request field that turns on OpenRouter's automatic prompt
#: caching (Anthropic routes; no-op elsewhere).
_EPHEMERAL_CACHE_CONTROL = {"type": "ephemeral"}


def _has_media(messages: list[Message]) -> bool:
    """Whether any message carries a non-text block worth gating."""
    from phoson_llm.schemas import (
        TextBlock,
        ToolUseBlock,
        ToolResultBlock,
    )

    plain = (TextBlock, ToolUseBlock, ToolResultBlock)
    return any(
        not isinstance(b, plain)
        for m in messages
        if not isinstance(m.content, str)
        for b in m.content
    )


class OpenRouterChat(LazySDKClient, BaseLLMChat):
    """Adapter for the OpenRouter API (multi-provider aggregation)."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        http_referer: str | None = None,
        app_title: str | None = None,
    ) -> None:
        """Initialize the OpenRouter client.

        Args:
            api_key: OpenRouter API key. Defaults to ``OPENROUTER_API_KEY``.
            base_url: OpenRouter API base URL.
            http_referer: ``HTTP-Referer`` header for OpenRouter app
                attribution. Defaults to the phoson-cli identity
                (``https://phoson.lat``); pass a custom URL to
                attribute usage elsewhere.
            app_title: ``X-OpenRouter-Title`` header for OpenRouter
                analytics. Defaults to ``phoson-cli``.
        """
        default_headers: dict[str, str] = {
            "HTTP-Referer": http_referer or DEFAULT_HTTP_REFERER,
            "X-OpenRouter-Title": app_title or DEFAULT_APP_TITLE,
            "X-OpenRouter-Categories": DEFAULT_APP_CATEGORIES,
        }

        self._client_kwargs: dict[str, Any] = {
            "api_key": api_key or os.environ.get("OPENROUTER_API_KEY", ""),
            "base_url": base_url,
            "default_headers": default_headers,
            "max_retries": SDK_MAX_RETRIES,
        }

    def _build_client(self) -> Any:
        from openai import Timeout, AsyncOpenAI

        return AsyncOpenAI(**self._client_kwargs, timeout=sdk_timeout(Timeout))

    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[LLMEvent]:
        """Stream a response from the OpenRouter model."""
        extra_kwargs: dict[str, object] = {}
        # ``chat.completions.create()`` (OpenAI SDK) only recognizes the
        # fields it declares as top-level kwargs; anything else has to go
        # through ``extra_body`` to actually reach the request payload —
        # passing ``session_id``/``cache_control`` as bare top-level keys
        # is silently dropped en route. Built as a typed local (not through
        # ``extra_kwargs`` directly) so both branches below can populate it
        # without re-reading an ``object``-typed value out of ``extra_kwargs``.
        extra_body: dict[str, object] = {}

        # Sticky routing: pin the whole conversation to one upstream
        # provider so its prompt cache stays warm (and so the
        # conversation does not silently switch models mid-session).
        if config.session_id:
            extra_body["session"] = config.session_id

        # Automatic prompt caching for Anthropic routes.
        if config.model.startswith("anthropic/"):
            extra_body["cache_control"] = _EPHEMERAL_CACHE_CONTROL

        # Per-request reasoning opt-out (``think=False``). Utility calls (e.g.
        # the session-title generator) do not want a reasoning model to spend
        # its tiny output budget "thinking" and return no content at all;
        # OpenRouter takes a per-request ``reasoning`` object for this.
        # ``think=None`` (the default) leaves the model's behaviour untouched.
        if config.think is False:
            extra_body["reasoning"] = {"enabled": False}

        if extra_body:
            extra_kwargs["extra_body"] = extra_body

        # Which blocks this model can read comes from OpenRouter's catalog
        # (cached, best effort). Unknown model → send everything, as before.
        if _has_media(messages):
            await refresh_openrouter_capabilities()
        caps = lookup("openrouter", config.model)

        async for event in stream_chat_completions(
            self._client,
            messages=messages,
            config=config,
            tools=tools,
            # OpenRouter still accepts the legacy `max_tokens` field across
            # all providers it routes to, so we keep using it.
            max_tokens_key="max_tokens",
            # No cost_calculator: OpenRouter reports the authoritative
            # cost in usage.cost, which the shared loop reads directly.
            extra_kwargs=extra_kwargs or None,
            # OpenRouter parses files (PDFs) itself for models without native
            # file input, so "file" is never gated here.
            accepts=frozenset(caps.input | {"file"}) if caps else None,
            video_url=True,
        ):
            yield event
