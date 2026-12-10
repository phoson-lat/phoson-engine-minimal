"""Auth headers on the wire for OpenAI-compatible endpoints.

openai>=3 refuses an empty API key; keyless local servers (vLLM, LM Studio,
gateways) must keep working and keep receiving no ``Authorization`` header,
as with openai 2.
"""

import json

import httpx2
import pytest

from phoson_llm.schemas import Message, ModelConfig
from phoson_llm.chats.openai_compatible import OpenAICompatibleChat

_DONE = (
    'data: {"id":"1","object":"chat.completion.chunk","created":0,"model":"m",'
    '"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
    "data: [DONE]\n\n"
)


async def _headers_sent(monkeypatch, **chat_kwargs) -> httpx2.Headers:
    monkeypatch.delenv("API_KEY", raising=False)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200, text=_DONE, headers={"content-type": "text/event-stream"}
        )

    chat = OpenAICompatibleChat(base_url="http://local/v1", **chat_kwargs)
    chat._client = chat._client.with_options(
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    )
    messages = [Message(role="user", content="hi")]
    [ev async for ev in chat.stream(messages, ModelConfig(model="m"))]
    assert len(seen) == 1, "the request never reached the endpoint"
    assert json.loads(seen[0].content)["model"] == "m"
    return seen[0].headers


@pytest.mark.asyncio
async def test_keyless_endpoint_gets_no_authorization_header(monkeypatch) -> None:
    headers = await _headers_sent(monkeypatch)
    assert "authorization" not in headers
    assert "phoson-keyless" not in str(headers.raw)


@pytest.mark.asyncio
async def test_api_key_is_sent_as_bearer(monkeypatch) -> None:
    headers = await _headers_sent(monkeypatch, api_key="sk-test")
    assert headers["authorization"] == "Bearer sk-test"


@pytest.mark.asyncio
async def test_configured_authorization_header_is_kept(monkeypatch) -> None:
    headers = await _headers_sent(
        monkeypatch, default_headers={"Authorization": "Basic abc"}
    )
    assert headers["authorization"] == "Basic abc"


@pytest.mark.asyncio
async def test_adapter_extra_headers_survive_keyless_mode(monkeypatch) -> None:
    headers = await _headers_sent(
        monkeypatch, extra_kwargs={"extra_headers": {"X-Session": "s1"}}
    )
    assert headers["x-session"] == "s1"
    assert "authorization" not in headers
