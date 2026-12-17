# phoson_llm

Unified LLM chat interface providing a normalized API across multiple providers.

## Overview

`phoson_llm` provides a consistent interface for interacting with various LLM providers:

- **OpenAI** — GPT-4, GPT-4o, GPT-3.5 Turbo
- **Anthropic** — Claude 3.5, Claude 3, Claude 2 (with extended thinking, tool use, prompt caching)
- **OpenRouter** — Multi-provider aggregation with unified pricing
- **Ollama** — Local LLM inference (Llama, Mistral, etc.)
- **NVIDIA** — GPU-accelerated inference for open models (Llama 3, Nemotron, Mistral)
- **Groq** — Ultra-fast LPU inference (Llama 3, Mixtral)
- **DeepSeek** — High-performance Chinese LLMs (DeepSeek-V3, DeepSeek-Coder)
- **xAI (Grok)** — Grok-1, Grok-2, Grok-2 Vision
- **Google Gemini** — Gemini 1.5 Pro, Flash, 2.0 Flash (Native SDK support)
- **Mistral AI** — Mistral Large, Mistral Small, Codestral (Native SDK support)
- **AWS Bedrock** — Enterprise-grade access to Anthropic, Meta, Mistral models (Native SDK support)
- **Azure OpenAI** — Enterprise OpenAI deployments with custom URL support
- **And many others** — Together AI, Cheaper Inference, Perplexity, Fireworks, Cohere, OmniRoute, OpenCode, LM Studio, vLLM

## Chat Adapters

### BaseLLMChat

Abstract base class for all LLM adapters.

```python
from phoson_llm.chats import BaseLLMChat
```

**Methods:**

- `stream(messages, config, tools)` — Async streaming of LLM events
- `complete(messages, config, tools)` — Async non-streaming completion
- `stream_sync(messages, config, tools)` — Sync streaming
- `complete_sync(messages, config, tools)` — Sync non-streaming

**Event Order in stream():**

1. `LLMStartEvent`
2. `(ReasoningStartEvent → ReasoningTokenEvent* → ReasoningDoneEvent)?`
3. `(TokenEvent | ToolCallDeltaEvent | ToolCallEvent)*`
4. `UsageEvent`
5. `LLMDoneEvent | ErrorEvent`

### OpenAIChat

```python
from phoson_llm.chats import OpenAIChat

chat = OpenAIChat(api_key="sk-...")
```

Supports: streaming, tools, multimodal inputs (images, audio, video, documents).

### AnthropicChat

```python
from phoson_llm.chats import AnthropicChat

chat = AnthropicChat(api_key="sk-ant-...")
```

Supports: streaming, extended thinking, tool use, prompt caching (automatic, see below), multimodal inputs.

### OpenRouterChat

```python
from phoson_llm.chats import OpenRouterChat

chat = OpenRouterChat(api_key="sk-or-...")
```

Multi-provider aggregation with unified interface. Forwards `ModelConfig.session_id` as the sticky-routing key and enables automatic caching on `anthropic/*` models (see Prompt Caching below). Identifies itself as *phoson-cli* in OpenRouter app rankings by default (`http_referer` / `app_title` override).

### OllamaChat

```python
from phoson_llm.chats import OllamaChat

chat = OllamaChat(base_url="http://localhost:11434")
```

Local LLM inference. Supports: streaming, tools.

### OpenAI-Compatible Adapters

Many providers use the OpenAI API format. Phoson provides dedicated classes for these for better discoverability and environment variable mapping.

| Class | Provider | Default Env Var |
|-------|----------|-----------------|
| `NVIDIAChat` | NVIDIA NIM | `NVIDIA_API_KEY` |
| `GrokChat` | xAI Grok | `XAI_API_KEY` |
| `GroqChat` | Groq | `GROQ_API_KEY` |
| `DeepSeekChat` | DeepSeek | `DEEPSEEK_API_KEY` |
| `AlibabaChat` | Alibaba Cloud (DashScope) | `DASHSCOPE_API_KEY` |
| `TogetherChat` | Together AI | `TOGETHER_API_KEY` |
| `CheaperInferenceChat` | Cheaper Inference (multi-vendor, discounted; `ci_live_` keys) | `CHEAPER_INFERENCE_API_KEY` |
| `PerplexityChat` | Perplexity | `PERPLEXITY_API_KEY` |
| `FireworksChat` | Fireworks AI | `FIREWORKS_API_KEY` |
| `CohereChat` | Cohere | `COHERE_API_KEY` |
| `OmniRouteChat` | OmniRoute | `OMNIROUTE_API_KEY` (optional) |
| `OpenCodeChat` | OpenCode Zen / Go (`chat-completions` models only) | `OPENCODE_API_KEY` |
| `LMStudioChat` | LM Studio | N/A (local) |
| `VLLMChat` | vLLM | N/A (local) |

Example:
```python
from phoson_llm.chats import GroqChat

chat = GroqChat(api_key="gsk-...")
```

### AzureChat

```python
from phoson_llm.chats import AzureChat

chat = AzureChat(
    api_key="...",
    base_url="https://RESOURCE_NAME.openai.azure.com",
    api_version="2024-05-01-preview",
)
```

### Native SDK Adapters

These adapters use native provider SDKs instead of the OpenAI compatibility layer. They may require optional dependencies.

#### GeminiChat (Google)

Requires `google-genai`. Install with `pip install "phoson-llm[gemini]"`.

```python
from phoson_llm.chats import GeminiChat

chat = GeminiChat(api_key="...")
```

#### MistralChat

Requires `mistralai`. Install with `pip install "phoson-llm[mistral]"`.

```python
from phoson_llm.chats import MistralChat

chat = MistralChat(api_key="...")
```

#### BedrockChat (AWS)

Requires `boto3`. Install with `pip install "phoson-llm[aws]"`.

```python
from phoson_llm.chats import BedrockChat

chat = BedrockChat(
    region_name="us-east-1", aws_access_key_id="...", aws_secret_access_key="..."
)
```

## Prompt Caching

Prompt caching lets a provider bill the stable prefix of a request (system
prompt, tools, prior conversation) at a discounted cache-read rate instead
of the full input price. Phoson builds requests so the prefix stays
cacheable and surfaces the cached-token usage on every `UsageEvent`.

### Stable prefix

The CLI system prompt is a stable prefix by design: it carries the **date**
(not a live clock), the working directory, the platform and the tool list —
all constant for the session. Anything that changed per request would bust
the provider's cache for the whole prefix, so time-of-day is deliberately
omitted (the model can run `date` when it needs the exact wall clock).

### Per provider

- **Anthropic** (`AnthropicChat`): explicit ephemeral `cache_control`
  breakpoints on the three stable parts — system prompt, the last tool
  definition, and the last block of the last message (which advances as the
  history grows). Three of the four allowed breakpoints are used, default
  5-minute TTL. Usage reports `cache_creation_input_tokens` and
  `cache_read_input_tokens`, priced via `phoson_llm.pricing`.
- **OpenRouter** (`OpenRouterChat`): `ModelConfig.session_id` is sent as the
  top-level `session_id` body field, the sticky-routing key that pins the
  conversation to one upstream provider so its cache stays warm from the
  first turn. `anthropic/*` models additionally send the top-level
  `cache_control: {"type": "ephemeral"}` field to turn on automatic caching.
  Models with implicit caching (OpenAI, DeepSeek, Gemini 2.5+) need no
  client-side flag. The adapter identifies itself as *phoson-cli* in
  OpenRouter app rankings by default. Usage reports `prompt_tokens_details`
  (`cached_tokens`, `cache_write_tokens`).
- **OpenAI** (`OpenAIChat`): automatic caching is provider-side; the shared
  loop parses `prompt_tokens_details` into `cache_read` / `cache_write` and
  `calculate_cost` prices them when the model entry has cache rates.
- **Alibaba Cloud** (`AlibabaChat`): Model Studio's *explicit* cache, applied
  automatically for the models that document it (Qwen Max / Plus / Flash /
  Coder / VL, plus some DeepSeek/Kimi/GLM ids — see `supports_explicit_cache`);
  unsupported models such as `qwen-turbo` stay on the implicit path. The shared
  OpenAI-compatible loop tags the stable prefix (the system prompt — Model
  Studio counts the tool definitions as part of it for caching) and the last
  message with `cache_control: {"type": "ephemeral"}` content parts, so the
  cached prefix advances each turn. This is mutually exclusive with Model
  Studio's implicit cache; a request with markers is billed at the explicit
  rates (write ≈ 1.25x input, read ≈ 0.10x input — the `qwen3.8-*` family is the
  exception, with a lower per-model hit rate). Usage reports
  `prompt_tokens_details.cache_creation_input_tokens` (write) and
  `cached_tokens` (read), priced via the `alibaba/*` price-table entries. The
  explicit cache only takes effect once a cached block reaches 1024 tokens, so
  short prompts stay on the implicit path.

### Metrics

`TokenUsage.cache_read` / `cache_write` are set on every `UsageEvent`
(`0` when the provider reports nothing). The CLI accumulates both across the
session (`SessionMetrics`) and shows them in `/status`
(`cache  R read / W write`) and `/tokens` (`cache=Rr/Ww`). Cached reads
typically cost 10–50% of base input price, so a warm cache cuts long-session
prompt cost by roughly 50–90%.

## Schemas

### Message

```python
from phoson_llm import Message

msg = Message(role="user", content="Hello!")
```

| Field     | Type                     | Description                          |
|-----------|--------------------------|--------------------------------------|
| `role`    | `Literal["system", "user", "assistant"]` | Message sender |
| `content` | `str \| list[ContentBlock]` | Message content                      |

### ModelConfig

```python
from phoson_llm import ModelConfig

config = ModelConfig(
    model="gpt-4o",
    max_tokens=4096,
    temperature=0.7,
    system="You are a helpful assistant",
    thinking_budget=None,  # Only for Anthropic/OpenAI o1
)
```

| Field              | Type          | Default | Description                          |
|--------------------|---------------|---------|--------------------------------------|
| `model`            | `str`         | required | Model identifier                     |
| `max_tokens`       | `int`         | 4096    | Max output tokens (max 32,768)       |
| `temperature`      | `float \| None` | None   | Sampling temperature                 |
| `system`           | `str \| None` | None    | System prompt                        |
| `thinking_budget`   | `int \| None` | None    | For extended thinking (Anthropic/OpenAI o1) |
| `session_id`       | `str \| None` | None    | Stable conversation key; OpenRouter uses it for sticky routing (prompt caching) |

### Content Blocks

- `TextBlock` — Plain text content
- `ImageBlock` — Image input (URL or base64)
- `AudioBlock` — Audio input (URL or base64)
- `VideoBlock` — Video input (URL or base64)
- `DocumentBlock` — Document input (file reference)
- `ToolUseBlock` — Tool call request
- `ToolResultBlock` — Tool execution result

### Model modalities

`phoson_llm.capabilities` says which input modalities a model reads, so a host
can unlock attachments per model and adapters can degrade what a model cannot
take instead of sending a request the provider rejects.

```python
from phoson_llm.capabilities import (
    lookup,
    set_capabilities,
    refresh_openrouter_capabilities,
)

# OpenRouter /models, cached 6h
await refresh_openrouter_capabilities()
caps = lookup("openrouter", "google/gemini-2.5-pro")
# ["text", "image", "audio", "video", "file"]
caps.ordered()
# pin / override
set_capabilities("openrouter", "my/model", ["image"])
```

- A model nobody described is **unknown**, not text-only: `lookup` returns
  `None` and every block is sent, as before.
- `OpenRouterChat` reads the catalog before a request that carries media. A
  block the model does not accept becomes a visible text note
  (`[image (a.png) omitted: this model does not accept image input]`); videos
  go out as `video_url` parts. Files are never gated: OpenRouter parses PDFs
  itself for models without native file input.
- `gate_messages(messages, provider, model)` returns a copy of a conversation
  where media the model cannot read is replaced by text notes (and counts what
  it replaced); the input is never mutated. The agent's
  `ModalityGateMiddleware` applies it to every request for **any** provider
  (through `wrap_llm_call`, so the engine's history keeps the originals).

### ToolDefinition

```python
from phoson_llm import ToolDefinition, Message

tool = ToolDefinition(
    name="get_weather",
    description="Get weather for a location",
    parameters={
        "type": "object",
        "properties": {"location": {"type": "string"}},
        "required": ["location"],
    },
)
```

## Event Types

### LLMEvent (base)

All events inherit from `LLMEvent`:

```python
@dataclass
class LLMEvent:
    timestamp: datetime.datetime
```

### Lifecycle Events

- `LLMStartEvent` — LLM call started (`model`, `message_count`)
- `LLMDoneEvent` — LLM call completed (`content`, `has_tool_calls`)

### Text Events

- `TokenEvent` — Text token received (`content`)

### Reasoning Events (Anthropic/OpenAI o1)

- `ReasoningStartEvent` — Reasoning started
- `ReasoningTokenEvent` — Reasoning token (`content`)
- `ReasoningDoneEvent` — Reasoning completed (`content`)

### Tool Call Events

- `ToolCallDeltaEvent` — Partial tool call args (`index`, `tool_name`, `args_chunk`)
- `ToolCallEvent` — Complete tool call (`index`, `tool_call_id`, `tool_name`, `args`)

### Usage Events

```python
@dataclass
class TokenUsage:
    input: int  # Input tokens
    output: int  # Output tokens
    cache_write: int  # Cache write tokens (Anthropic / OpenAI prompt_tokens_details)
    cache_read: int  # Cache read tokens (Anthropic / OpenAI prompt_tokens_details)


@dataclass
class UsageEvent(LLMEvent):
    model: str
    usage: TokenUsage
    cost_usd: float
    cost_known: bool
```

### Error Events

```python
@dataclass
class ErrorEvent(LLMEvent):
    message: str
    code: str | None
    retryable: bool
```

## Pricing

```python
from phoson_llm import calculate_cost, PriceEntry

cost = calculate_cost(
    model="gpt-4o",
    input_tokens=1000,
    output_tokens=500,
    provider="openai",
)
# Returns: (0.0075, True)  # (cost_usd, cost_known)
```

Use `PriceEntry` to get detailed pricing information:

```python
from phoson_llm import PriceEntry

entry = PriceEntry(input=2.50, output=10.00, cache_read=1.25)
print(entry.input)  # 2.50
print(entry.output)  # 10.00
print(entry.cache_read)  # 1.25
```

Note: `PriceEntry` is a frozen dataclass with fields `input`, `output`, `cache_write`, and `cache_read` (prices per million tokens). It does not take a `model` argument directly — use `calculate_cost()` to look up pricing for a specific model. A cache rate left as `None` bills those tokens at the `input` rate; `0.0` means they are free.

Model lookups are case-insensitive and also try `provider/model`, so ids that contain a slash themselves (Groq's `openai/gpt-oss-120b`) resolve with `provider="groq"`.

### Where each adapter's cost comes from

| Source | Adapters |
|---|---|
| Cost reported by the provider (`usage.cost`, or Perplexity's `usage.cost.total_cost`, which includes search fees) | OpenRouter, Perplexity |
| Live catalog `GET /public/models` (keyless, cached for 6 h) | Cheaper Inference |
| Live catalog `GET /models` (keyless, per gateway: Zen / Go, cached for 6 h) | OpenCode |
| Local price table (`phoson_llm.pricing.PRICES`) | OpenAI, Azure (deployment named after the model), Anthropic, Gemini, Bedrock, Mistral, Alibaba, DeepSeek, xAI, Groq, Together, Fireworks, Cohere, NVIDIA |
| Not priced (`cost_known=False`) | Ollama, LM Studio, vLLM, OmniRoute, ChatGPT and Code Assist subscriptions |

A model missing from its source reports `cost_known=False` (shown as unknown) instead of a guessed price.

## Public API

```python
from phoson_llm import (
    # Chat adapters
    BaseLLMChat,
    OpenAIChat,
    AnthropicChat,
    OllamaChat,
    OpenRouterChat,
    NVIDIAChat,
    GrokChat,
    GroqChat,
    DeepSeekChat,
    TogetherChat,
    CheaperInferenceChat,
    PerplexityChat,
    FireworksChat,
    CohereChat,
    OmniRouteChat,
    OpenCodeChat,
    LMStudioChat,
    VLLMChat,
    AzureChat,
    GeminiChat,
    MistralChat,
    BedrockChat,
    # Factory
    build_chat,
    # Schemas
    Message,
    TextBlock,
    ImageBlock,
    AudioBlock,
    VideoBlock,
    DocumentBlock,
    ToolDefinition,
    ToolUseBlock,
    ToolResultBlock,
    ModelConfig,
    ContentBlock,
    # Events
    LLMEvent,
    LLMStartEvent,
    LLMDoneEvent,
    TokenEvent,
    ReasoningStartEvent,
    ReasoningTokenEvent,
    ReasoningDoneEvent,
    ToolCallEvent,
    ToolCallDeltaEvent,
    UsageEvent,
    TokenUsage,
    ErrorEvent,
    # Pricing
    calculate_cost,
    PriceEntry,
)
```