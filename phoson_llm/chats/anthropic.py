import os
import json
import base64
from typing import TYPE_CHECKING, Any, cast
from collections.abc import AsyncIterator

from phoson_llm.utils import (
    PDF_MIME,
    SDK_MAX_RETRIES,
    CONTEXT_LENGTH_ERROR_CODE,
    guess_mime,
    sdk_timeout,
    map_error_code,
    document_as_text,
    document_filename,
    is_text_media_type,
    read_document_text,
    document_media_type,
    load_document_bytes,
    load_file_as_base64,
    normalize_stop_reason,
    is_context_length_error,
    missing_attachment_placeholder,
)
from phoson_llm.pricing import calculate_cost
from phoson_llm.schemas import (
    Message,
    LLMEvent,
    TextBlock,
    AudioBlock,
    ErrorEvent,
    ImageBlock,
    JsonObject,
    TokenEvent,
    TokenUsage,
    UsageEvent,
    VideoBlock,
    ModelConfig,
    ContentBlock,
    LLMDoneEvent,
    ToolUseBlock,
    DocumentBlock,
    LLMStartEvent,
    ToolCallEvent,
    ToolDefinition,
    ToolResultBlock,
    ReasoningDoneEvent,
    ToolCallDeltaEvent,
    ReasoningStartEvent,
    ReasoningTokenEvent,
    cap_reasoning,
)
from phoson_llm.chats.base import BaseLLMChat
from phoson_llm.chats._lazy_client import LazySDKClient

if TYPE_CHECKING:
    # The SDK loads on first use (``_lazy_client``): ``import anthropic``
    # costs 0.5-1 s, which used to sit on the CLI's startup path.
    from anthropic.types import TextDelta, ThinkingDelta, InputJSONDelta

# ─── Helpers ─────────────────────────────────────────────────────────────────


# Prompt-caching breakpoint marker (Anthropic explicit caching). At most
# four blocks may carry it per request; the adapter reserves them as
# follows (see ``stream``): the stable system prompt, the tool list
# (when present) and the last cacheable block of the last message —
# which advances the cached prefix as the conversation grows.
_EPHEMERAL: JsonObject = {"type": "ephemeral"}


def _convert_document_block(block: DocumentBlock) -> JsonObject:
    """A ``DocumentBlock`` as an Anthropic ``document`` block.

    Anthropic takes PDFs (base64 or URL) and plain text (``source.type =
    "text"``). Text-like files (md, csv, json, …) are sent as a plain-text
    document titled with the filename; other types (docx, xlsx, …) have no
    Anthropic input and degrade to a visible placeholder.
    """
    mime = document_media_type(block)
    source = block.source
    is_remote = source.startswith(("http://", "https://"))

    if mime == PDF_MIME:
        if is_remote:
            return {"type": "document", "source": {"type": "url", "url": source}}
        data = load_document_bytes(block)
        if data is None:
            return {"type": "text", "text": document_as_text(block)}
        return {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": PDF_MIME,
                "data": base64.b64encode(data).decode("ascii"),
            },
        }

    if is_text_media_type(mime) and not is_remote:
        text = read_document_text(block)
        if text is not None:
            return {
                "type": "document",
                "source": {"type": "text", "media_type": "text/plain", "data": text},
                "title": document_filename(block),
            }

    return {"type": "text", "text": document_as_text(block)}


def _convert_content_block(block: ContentBlock) -> JsonObject:
    """
    Converts a multimodal ContentBlock to the format expected by Anthropic.

    Args:
        block (ContentBlock): The content block to convert.

    Returns:
        dict: Formatted dictionary for the Anthropic API.
    """
    if isinstance(block, TextBlock):
        return {"type": "text", "text": block.text}

    if isinstance(block, ImageBlock):
        source = block.source
        if source.startswith("file://"):
            path = source[7:]
            data = load_file_as_base64(path)
            if data is None:
                return {
                    "type": "text",
                    "text": missing_attachment_placeholder("image", path),
                }
            data = data.split(",", 1)[-1]
            media = block.media_type or guess_mime(path)
            return {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media,
                    "data": data,
                },
            }
        return {
            "type": "image",
            "source": {
                "type": "url",
                "url": source,
            },
        }

    if isinstance(block, DocumentBlock):
        return _convert_document_block(block)

    if isinstance(block, AudioBlock):
        return {
            "type": "text",
            "text": f"[Audio not supported by Anthropic: {block.source}]",
        }

    if isinstance(block, VideoBlock):
        return {
            "type": "text",
            "text": f"[Video not supported by Anthropic: {block.source}]",
        }

    if isinstance(block, (ToolUseBlock, ToolResultBlock)):
        raise TypeError(
            f"ToolUseBlock/ToolResultBlock should not reach _convert_content_block. "
            f"Got: {type(block)}"
        )

    return {"type": "text", "text": f"[Unsupported block: {type(block).__name__}]"}


def _thinking_block(msg: Message, preserve_thinking: bool | None) -> JsonObject | None:
    """Reconstruct the Anthropic ``thinking`` block for a historical assistant
    message, or ``None`` when it cannot/should not be sent (#134).

    Anthropic requires the signed ``thinking`` block to be returned verbatim
    on every subsequent turn when extended thinking is enabled; dropping it
    mid-conversation is a 400. The block is only emitted when the message
    carries both the reasoning text *and* its opaque ``signature`` — the
    signature is mandatory for the API to accept the block, so when it is
    absent we degrade (send the text without the block) rather than fail.
    ``preserve_thinking=False`` suppresses it entirely.
    """
    if msg.role != "assistant" or not msg.reasoning:
        return None
    if preserve_thinking is False:
        return None
    if not msg.reasoning_signature:
        return None
    return {
        "type": "thinking",
        "thinking": cap_reasoning(msg.reasoning),
        "signature": msg.reasoning_signature,
    }


def _convert_messages(
    messages: list[Message],
    cache_last: bool = False,
    preserve_thinking: bool | None = None,
) -> list[JsonObject]:
    """
    Converts Phoson's internal format to the format expected by Anthropic.

    Args:
        messages (list[Message]): List of Phoson messages.
        cache_last: When True, the last cacheable block of the last
            message is tagged with an ephemeral prompt-caching
            breakpoint, so the cached prefix extends across turns as the
            conversation grows. ``tool_use`` blocks are skipped — the API
            does not accept a ``cache_control`` marker on them.
        preserve_thinking: Whether to re-send captured assistant reasoning as
            a signed ``thinking`` block (#134). ``None`` (default) = emit for
            assistant turns that carry a reasoning signature; ``False`` =
            never emit. See :func:`_thinking_block` for the exact rule.

    Returns:
        list[dict]: List of formatted messages for the Anthropic API.
    """
    result = []

    for msg_index, msg in enumerate(messages):
        if msg.role == "system":
            continue

        if isinstance(msg.content, str):
            if cache_last and msg_index == len(messages) - 1:
                result.append(
                    {
                        "role": msg.role,
                        "content": [
                            {
                                "type": "text",
                                "text": msg.content,
                                "cache_control": _EPHEMERAL,
                            },
                        ],
                    }
                )
            else:
                result.append({"role": msg.role, "content": msg.content})
            continue

        is_last = msg_index == len(messages) - 1
        blocks = []
        tool_uses = []
        tool_results = []
        multimodal_blocks = []

        for block in msg.content:
            if isinstance(block, TextBlock):
                blocks.append({"type": "text", "text": block.text})
            elif isinstance(block, ToolUseBlock):
                tool_uses.append(block)
            elif isinstance(block, ToolResultBlock):
                tool_results.append(block)
            else:
                multimodal_blocks.append(block)

        # The thinking block must lead the assistant turn (Anthropic orders
        # thinking before any other block), so it is inserted at the front
        # once the message's own blocks have been collected.
        thinking = _thinking_block(msg, preserve_thinking)
        if thinking is not None:
            blocks.insert(0, thinking)

        for b in tool_uses:
            blocks.append(
                {
                    "type": "tool_use",
                    "id": b.tool_call_id,
                    "name": b.tool_name,
                    "input": b.args,
                }
            )

        for b in tool_results:
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": b.tool_call_id,
                    "content": b.result,
                    "is_error": b.error,
                }
            )

        for b in multimodal_blocks:
            blocks.append(_convert_content_block(b))

        if cache_last and is_last:
            # Anchor the cache on the last block of the last message,
            # except ``tool_use``: the API rejects a ``cache_control``
            # marker on assistant tool-use blocks (it is accepted on
            # text, image, document and tool_result blocks). In a ReAct
            # loop the last message is usually a user turn carrying
            # tool results, so anchoring there keeps the entire history
            # — tool calls and results included — inside the cached
            # prefix for the next turn.
            for b in reversed(blocks):
                if b.get("type") != "tool_use" and "cache_control" not in b:
                    b["cache_control"] = _EPHEMERAL
                    break

        if blocks:
            result.append({"role": msg.role, "content": blocks})

    return result


def _convert_tools(
    tools: list[ToolDefinition], cache_last: bool = False
) -> list[JsonObject]:
    """Converts ToolDefinition to Anthropic's tools format.

    When ``cache_last`` is set, the final tool definition is tagged with
    an ephemeral prompt-caching breakpoint: the tool list is part of the
    stable prefix, so caching through it saves the whole list on every
    subsequent request of the session.
    """
    converted = [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": t.parameters,
        }
        for t in tools
    ]
    if cache_last and converted:
        converted[-1]["cache_control"] = _EPHEMERAL
    return converted


def _extract_system(messages: list[Message]) -> str | None:
    """Extracts the first system message from the list."""
    for msg in messages:
        if msg.role == "system":
            return msg.content if isinstance(msg.content, str) else None
    return None


def _extract_thinking_signature(final_msg: object) -> str | None:
    """Read the opaque signature from the final message's ``thinking`` block.

    Anthropic exposes the per-thinking-block signature only on the completed
    message — the streaming deltas carry the text but not the signature — so
    this is the single place where it can be captured (#134). ``None`` when
    the turn produced no thinking block; the block is then simply not re-sent
    on the next turn (degradation, not an error).
    """
    content = getattr(final_msg, "content", None) or []
    for block in content:
        if getattr(block, "type", None) == "thinking":
            return getattr(block, "signature", None)
    return None


# ─── Adapter ─────────────────────────────────────────────────────────────────


class AnthropicChat(LazySDKClient, BaseLLMChat):
    """Adapter for Anthropic Claude API.

    Supports: streaming, extended thinking, tool use, prompt caching, multimodal inputs.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        """Initialize the Anthropic client.

        Args:
            api_key: Anthropic API key. Defaults to ANTHROPIC_API_KEY env var.
            base_url: Optional override for the API base URL (proxies, etc.).
        """
        self._client_kwargs: dict[str, Any] = {
            "api_key": api_key or os.environ.get("ANTHROPIC_API_KEY"),
            "base_url": base_url,
            "max_retries": SDK_MAX_RETRIES,
        }

    def _build_client(self) -> Any:
        import anthropic

        return anthropic.AsyncAnthropic(
            **self._client_kwargs, timeout=sdk_timeout(anthropic.Timeout)
        )

    async def aclose(self) -> None:
        """Release the underlying HTTP connection pool (if one was built)."""
        if self._client_built:
            await self._client.close()

    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[LLMEvent]:
        """Stream a response from the Anthropic model.

        Args:
            messages: List of conversation messages.
            config: Model configuration (model, max_tokens, temperature, etc.).
            tools: Optional list of tool definitions.

        Yields:
            LLMEvent objects representing the model's response stream.
        """
        import anthropic

        # Prompt caching (IMPROVEMENTS.md G2 / #69): the request is built
        # so the entire stable prefix — system prompt, tool list, and
        # everything up to the end of the conversation history — is
        # covered by ephemeral cache breakpoints. Three of the four
        # allowed breakpoints are used; the last-message one advances as
        # the conversation grows, so each turn re-reads the whole prior
        # history from cache instead of re-billing it as fresh input.
        # The system prompt must stay a stable prefix (date, not live
        # clock — see phoson_cli.session_utils).
        kwargs: dict = {
            "model": config.model,
            "max_tokens": config.max_tokens,
            "messages": _convert_messages(
                messages, cache_last=True, preserve_thinking=config.preserve_thinking
            ),
        }

        system = config.system or _extract_system(messages)
        if system:
            kwargs["system"] = [
                {"type": "text", "text": system, "cache_control": _EPHEMERAL},
            ]

        if config.temperature is not None:
            kwargs["temperature"] = config.temperature

        if tools:
            kwargs["tools"] = _convert_tools(tools, cache_last=True)

        if config.thinking_budget:
            kwargs["thinking"] = {
                "type": "enabled",
                "budget_tokens": config.thinking_budget,
            }
            kwargs.pop("temperature", None)

        text_acc = ""
        reasoning_acc = ""
        tool_args_acc: dict[int, str] = {}
        tool_names: dict[int, str] = {}
        tool_ids: dict[int, str] = {}
        has_tool_calls = False
        # F-13: Anthropic carries the stop reason on the final message
        # (``stop_reason``), not on deltas — captured after the stream closes.
        stop_reason: str | None = None

        yield LLMStartEvent(
            model=config.model,
            message_count=len(messages),
        )

        try:
            async with self._client.messages.stream(**kwargs) as s:
                async for event in s:
                    # We dispatch on event.type (the discriminator field of
                    # the RawMessageStreamEvent union) and cast the relevant
                    # payloads. This keeps the code resilient to SDK
                    # additions of new event variants.
                    etype = event.type

                    if etype == "content_block_delta":
                        # Narrow to RawContentBlockDeltaEvent payload shape.
                        delta = event.delta  # type: ignore[union-attr]
                        idx = event.index  # type: ignore[union-attr]
                        # ``Delta`` in the SDK is a union of several payload
                        # classes; ``getattr`` keeps the dispatch open without
                        # requiring a static `.type` on every member.
                        dtype = getattr(delta, "type", None)

                        if dtype == "text_delta":
                            text_delta = cast("TextDelta", delta)
                            text_acc += text_delta.text
                            yield TokenEvent(content=text_delta.text)

                        elif dtype == "thinking_delta":
                            thinking_delta = cast("ThinkingDelta", delta)
                            if not reasoning_acc:
                                yield ReasoningStartEvent()
                            reasoning_acc += thinking_delta.thinking
                            yield ReasoningTokenEvent(content=thinking_delta.thinking)

                        elif dtype == "input_json_delta":
                            json_delta = cast("InputJSONDelta", delta)
                            tool_args_acc[idx] = (
                                tool_args_acc.get(idx, "") + json_delta.partial_json
                            )
                            yield ToolCallDeltaEvent(
                                index=idx,
                                tool_name=tool_names.get(idx, ""),
                                args_chunk=json_delta.partial_json,
                            )

                    elif etype == "content_block_start":
                        # Narrow to RawContentBlockStartEvent payload shape.
                        block = event.content_block  # type: ignore[union-attr]
                        idx = event.index  # type: ignore[union-attr]

                        if block.type == "tool_use":
                            has_tool_calls = True
                            tool_names[idx] = block.name
                            tool_ids[idx] = block.id
                            tool_args_acc[idx] = ""

                    elif etype == "content_block_stop":
                        idx = event.index  # type: ignore[union-attr]

                        if idx in tool_args_acc and tool_names.get(idx):
                            raw = tool_args_acc[idx]
                            try:
                                args: JsonObject = json.loads(raw) if raw else {}
                            except json.JSONDecodeError:
                                import warnings

                                warnings.warn(
                                    "Could not parse tool args JSON from Anthropic"
                                    f" stream (tool={tool_names.get(idx)!r});"
                                    " stored as _raw.",
                                    UserWarning,
                                    stacklevel=2,
                                )
                                args = {"_raw": raw}

                            yield ToolCallEvent(
                                index=idx,
                                tool_call_id=tool_ids[idx],
                                tool_name=tool_names[idx],
                                args=args,
                            )

                final_msg = await s.get_final_message()
                stop_reason = getattr(final_msg, "stop_reason", None)

                # The reasoning text is known as soon as the thinking block
                # stops, but its *signature* is only present on the completed
                # message, so the ReasoningDoneEvent is deferred to here
                # (#134). The agent loop folds both into the assistant message
                # so the signed thinking block can be re-sent next turn.
                if reasoning_acc:
                    yield ReasoningDoneEvent(
                        content=reasoning_acc,
                        signature=_extract_thinking_signature(final_msg),
                    )

                u = final_msg.usage

                usage = TokenUsage(
                    input=u.input_tokens,
                    output=u.output_tokens,
                    cache_write=getattr(u, "cache_creation_input_tokens", 0) or 0,
                    cache_read=getattr(u, "cache_read_input_tokens", 0) or 0,
                )
                cost_usd, cost_known = calculate_cost(
                    model=config.model,
                    input_tokens=usage.input,
                    output_tokens=usage.output,
                    cache_write_tokens=usage.cache_write,
                    cache_read_tokens=usage.cache_read,
                    provider="anthropic",
                )
                yield UsageEvent(
                    model=config.model,
                    usage=usage,
                    cost_usd=cost_usd,
                    cost_known=cost_known,
                )

        except anthropic.APIStatusError as e:
            code = map_error_code(e.status_code)
            if is_context_length_error(e.status_code, str(e.message)):
                code = CONTEXT_LENGTH_ERROR_CODE
            yield ErrorEvent(
                message=str(e.message),
                code=code,
                retryable=code in ("rate_limit", "overloaded"),
            )
            return

        except anthropic.APIConnectionError as e:
            yield ErrorEvent(
                message=str(e),
                code="connection_error",
                retryable=True,
            )
            return

        yield LLMDoneEvent(
            content=text_acc,
            has_tool_calls=has_tool_calls,
            stop_reason=normalize_stop_reason(stop_reason, provider="anthropic"),
        )
