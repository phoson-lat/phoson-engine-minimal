"""SDK clients are built on first use, keeping vendor imports off startup."""

import sys
import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from phoson_llm.chats.openai import OpenAIChat
from phoson_llm.chats.anthropic import AnthropicChat
from phoson_llm.chats.openrouter import OpenRouterChat
from phoson_llm.chats.openai_compatible import OpenAICompatibleChat

ADAPTERS = [
    lambda: OpenAICompatibleChat(base_url="http://localhost:1/v1", api_key="k"),
    lambda: OpenAIChat(api_key="k"),
    lambda: OpenRouterChat(api_key="k"),
    lambda: AnthropicChat(api_key="k"),
]


def test_building_adapters_imports_no_vendor_sdk():
    """A fresh interpreter: constructing every adapter loads neither SDK."""
    code = (
        "import sys\n"
        "from phoson_cli.config import PhosonConfig, build_chat\n"
        "from phoson_llm.chats.openai import OpenAIChat\n"
        "from phoson_llm.chats.anthropic import AnthropicChat\n"
        "from phoson_llm.chats.openrouter import OpenRouterChat\n"
        "build_chat(PhosonConfig(provider='vllm'))\n"
        "OpenAIChat(api_key='k'); OpenRouterChat(api_key='k')\n"
        "AnthropicChat(api_key='k')\n"
        "print(sorted(m for m in ('openai', 'anthropic') if m in sys.modules))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert out.stdout.strip() == "[]"


@pytest.mark.parametrize("make", ADAPTERS)
def test_client_is_built_once_on_first_access(make):
    chat = make()
    assert chat._client_built is False
    client = chat._client
    assert chat._client_built is True
    assert chat._client is client


@pytest.mark.parametrize("make", ADAPTERS)
def test_prewarm_builds_the_client(make):
    chat = make()
    chat.prewarm()
    assert chat._client_built is True


def test_injected_client_wins():
    chat = OpenAICompatibleChat(base_url="http://localhost:1/v1", api_key="k")
    fake = SimpleNamespace()
    chat._client = fake
    assert chat._client is fake


def test_client_keeps_its_configuration():
    chat = OpenAICompatibleChat(
        base_url="http://localhost:1/v1",
        api_key="secret",
        default_headers={"X-Test": "1"},
    )
    client = chat._client
    assert client.api_key == "secret"
    assert str(client.base_url).startswith("http://localhost:1/v1")
    assert client.default_headers["X-Test"] == "1"


def test_anthropic_aclose_does_not_build_a_client():
    chat = AnthropicChat(api_key="k")
    asyncio.run(chat.aclose())
    assert chat._client_built is False


def test_concurrent_first_access_builds_one_client():
    from concurrent.futures import ThreadPoolExecutor

    chat = OpenAIChat(api_key="k")
    with ThreadPoolExecutor(max_workers=8) as pool:
        clients = list(pool.map(lambda _: chat._client, range(16)))
    assert len({id(c) for c in clients}) == 1


def test_retry_wrapper_forwards_prewarm():
    from phoson_llm.retry import RetryingChat

    inner = OpenAIChat(api_key="k")
    RetryingChat(inner).prewarm()
    assert inner._client_built is True
