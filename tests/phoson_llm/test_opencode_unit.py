"""OpenCode provider: adapter defaults, factory/config wiring, model listing
(only the models the Chat Completions adapter can serve), catalog pricing and
the setup wizard."""

from types import SimpleNamespace

import pytest

from phoson_llm import build_chat
from phoson_cli.config import PhosonConfig
from phoson_cli.config import build_chat as build_cli_chat
from phoson_cli.labels import provider_label
from phoson_cli.models import KNOWN_PROVIDERS, normalize_provider
from phoson_cli.installer import SetupWizard
from phoson_llm.chats.opencode import (
    OPENCODE_BASE_URL,
    OPENCODE_GO_BASE_URL,
    OpenCodeChat,
)
from phoson_llm.chats.openai_compatible import OpenAICompatibleChat


def test_adapter_defaults() -> None:
    chat = OpenCodeChat(api_key="k")
    assert isinstance(chat, OpenAICompatibleChat)
    assert chat._base_url == OPENCODE_BASE_URL == "https://opencode.ai/zen/v1"
    assert "OpenCode" in repr(chat)


def test_go_base_url_override() -> None:
    chat = OpenCodeChat(api_key="k", base_url=OPENCODE_GO_BASE_URL)
    assert chat._base_url == "https://opencode.ai/zen/go/v1"


def test_factory_and_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_API_KEY", "env-key")
    chat = build_chat("opencode")
    assert isinstance(chat, OpenCodeChat)
    assert chat._client_kwargs["api_key"] == "env-key"


def test_cli_config_builds_the_adapter() -> None:
    config = PhosonConfig(
        provider="opencode",
        opencode_api_key="k",
        opencode_base_url=OPENCODE_GO_BASE_URL,
    )
    chat = build_cli_chat(config)
    inner = getattr(chat, "_inner", chat)  # build_chat wraps in RetryingChat
    assert isinstance(inner, OpenCodeChat)
    assert inner._base_url == OPENCODE_GO_BASE_URL


def test_names_and_labels() -> None:
    assert "opencode" in KNOWN_PROVIDERS
    assert normalize_provider("OpenCode") == "opencode"
    assert provider_label("opencode") == "OpenCode"
    assert "opencode" in SetupWizard._PROVIDER_CHOICES


def test_wizard_infers_opencode_from_key() -> None:
    wizard = SetupWizard(PhosonConfig(provider="openrouter", opencode_api_key="k"))
    assert "opencode" in wizard.enabled_providers


class _Response:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return self._payload


def _fake_client(payload: dict, seen: dict | None = None):
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers):
            if seen is not None:
                seen["url"], seen["headers"] = url, headers
            return _Response(payload)

    return Client()


@pytest.mark.asyncio
async def test_model_listing_keeps_chat_completions_models_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from phoson_cli.model_selector import list_available_models

    def chat(model_id: str, api: str, ctx: int = 200_000, type_: str = "chat") -> dict:
        return {
            "id": model_id,
            "name": model_id.title(),
            "type": type_,
            "api": {api: {}},
            "limit": {"context": ctx},
        }

    payload = {
        "data": [
            chat("kimi-k3", "chat-completions", 1_048_576),
            chat("glm-5.3", "chat-completions"),
            chat("claude-opus-5", "messages"),
            chat("gpt-5.5", "responses"),
            chat("gemini-3.5-flash", "interactions"),
            chat("text-embedding-3-small", "embeddings", type_="embedding"),
        ]
    }
    seen: dict = {}
    monkeypatch.setattr(
        "phoson_cli.model_selector.httpx.AsyncClient",
        lambda timeout: _fake_client(payload, seen),
    )
    config = SimpleNamespace(
        provider="opencode",
        model="glm-5.3",
        opencode_api_key="k",
        opencode_base_url=None,
    )

    models = await list_available_models(config)

    assert seen["url"] == "https://opencode.ai/zen/v1/models"
    assert seen["headers"] is None  # public catalog: the key is never sent
    assert [m.id for m in models][0] == "glm-5.3"  # current model first
    assert sorted(m.id for m in models) == ["glm-5.3", "kimi-k3"]
    assert {m.id: m.context_length for m in models}["kimi-k3"] == 1_048_576
    assert all(m.provider == "opencode" for m in models)


@pytest.mark.asyncio
async def test_listing_uses_input_limit_when_below_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from phoson_cli.model_selector import list_available_models

    payload = {
        "data": [
            {
                "id": "big-pickle",
                "type": "chat",
                "api": {"chat-completions": {}},
                "limit": {"context": 200_000, "input": 160_000},
            }
        ]
    }
    monkeypatch.setattr(
        "phoson_cli.model_selector.httpx.AsyncClient",
        lambda timeout: _fake_client(payload),
    )
    config = SimpleNamespace(
        provider="opencode",
        model="big-pickle",
        opencode_api_key=None,
        opencode_base_url=None,
    )
    (model,) = await list_available_models(config)
    assert model.context_length == 160_000


# ─── Cost (catalog pricing) ──────────────────────────────────────────────────

_CATALOG_PAYLOAD = {
    "data": [
        {
            "id": "kimi-k3",
            "cost": {
                "text": {
                    "input": {"price": 3, "cache": {"read": 0.3, "write": 3}},
                    "output": {"price": 15},
                }
            },
        },
        {
            "id": "glm-5.3",
            "cost": {
                "text": {
                    "input": {"price": 0.56, "cache": {}},
                    "output": {"price": 1.76},
                }
            },
        },
        {
            "id": "free-one",
            "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
        },
        {"id": "no-price"},
    ]
}


def test_parse_catalog_prices_models() -> None:
    from phoson_llm.chats.opencode import parse_catalog

    prices = parse_catalog(_CATALOG_PAYLOAD)
    assert set(prices) == {"kimi-k3", "glm-5.3", "free-one"}
    assert prices["kimi-k3"].cache_read == 0.3
    assert prices["glm-5.3"].cache_read is None  # billed at the input rate


def test_cost_from_catalog_and_unknown_model() -> None:
    from phoson_llm.chats.opencode import parse_catalog

    chat = OpenCodeChat(api_key="k")
    chat._catalog.prices = parse_catalog(_CATALOG_PAYLOAD)
    cost, known = chat._catalog_cost(
        model="kimi-k3",
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_read_tokens=1_000_000,
        cache_write_tokens=0,
    )
    assert known and cost == pytest.approx(3 + 1.5 + 0.3)
    assert chat._catalog_cost(model="free-one", input_tokens=5, output_tokens=5) == (
        0.0,
        True,
    )
    assert chat._catalog_cost(model="nope", input_tokens=5, output_tokens=5) == (
        0.0,
        False,
    )


def test_catalogs_are_per_gateway() -> None:
    zen = OpenCodeChat(api_key="k")
    go = OpenCodeChat(api_key="k", base_url=OPENCODE_GO_BASE_URL)
    assert zen._catalog is not go._catalog
    assert zen._catalog is OpenCodeChat(api_key="k")._catalog
    assert go._catalog_url == "https://opencode.ai/zen/go/v1/models"


@pytest.mark.asyncio
async def test_catalog_fetch_is_keyless_and_failure_leaves_cost_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from phoson_llm.chats import opencode

    calls: list[dict] = []

    class Client:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kw):
            calls.append({"url": url, **kw})
            raise opencode.httpx.ConnectError("down")

    monkeypatch.setattr(opencode.httpx, "AsyncClient", Client)
    catalog = opencode._Catalog()
    await catalog.refresh("https://x/models")
    await catalog.refresh("https://x/models")  # inside the retry window: no refetch
    assert len(calls) == 1 and "headers" not in calls[0]
    assert catalog.prices == {}


def test_parse_catalog_skips_malformed_rows() -> None:
    from phoson_llm.chats.opencode import parse_catalog

    payload = {
        "data": [
            {"id": "a", "cost": 3},
            {"id": "b", "cost": {"text": 1}},
            {"id": "c", "cost": {"text": {"input": 3, "output": {"price": 1}}}},
            {
                "id": "d",
                "cost": {
                    "text": {
                        "input": {"price": 1, "cache": "x"},
                        "output": {"price": 2},
                    }
                },
            },
            "junk",
        ]
    }
    assert set(parse_catalog(payload)) == {"d"}


@pytest.mark.asyncio
async def test_expired_prices_become_unknown_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from phoson_llm.chats import opencode

    class Client:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kw):
            raise opencode.httpx.ConnectError("down")

    monkeypatch.setattr(opencode.httpx, "AsyncClient", Client)
    catalog = opencode._Catalog()
    catalog.prices = opencode.parse_catalog(_CATALOG_PAYLOAD)
    catalog.fetched_at = opencode.time.monotonic() - opencode.CATALOG_TTL_S - 1
    await catalog.refresh("https://x/models")
    assert catalog.prices == {}


@pytest.mark.asyncio
async def test_listing_honours_models_json_base_url_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from phoson_cli.model_selector import list_available_models

    seen: dict = {}
    monkeypatch.setattr(
        "phoson_cli.model_selector.httpx.AsyncClient",
        lambda timeout: _fake_client({"data": []}, seen),
    )
    monkeypatch.setattr(
        "phoson_cli.model_selector._models_provider_base_url",
        lambda config, provider: OPENCODE_GO_BASE_URL,
    )
    config = SimpleNamespace(
        provider="opencode",
        model="m",
        opencode_api_key="k",
        opencode_base_url="https://other/v1",
    )
    await list_available_models(config)
    assert seen["url"] == "https://opencode.ai/zen/go/v1/models"


def test_parse_catalog_rejects_unrepresentable_rates() -> None:
    from phoson_llm.chats.opencode import parse_catalog

    def row(model_id: str, price: object) -> dict:
        return {
            "id": model_id,
            "cost": {"text": {"input": {"price": price}, "output": {"price": 1}}},
        }

    payload = {
        "data": [
            row("huge", 10**400),
            row("inf", float("inf")),
            row("nan", float("nan")),
            row("neg", -1),
            row("ok", 2),
        ]
    }
    assert set(parse_catalog(payload)) == {"ok"}


@pytest.mark.asyncio
async def test_slow_catalog_is_abandoned_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from phoson_llm.chats import opencode

    class Client:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kw):
            await asyncio.sleep(10)  # a body that never finishes in time

    monkeypatch.setattr(opencode.httpx, "AsyncClient", Client)
    monkeypatch.setattr(opencode, "_CATALOG_TIMEOUT_S", 0.05)
    catalog = opencode._Catalog()
    await catalog.refresh("https://x/models")  # returns instead of hanging
    assert catalog.prices == {} and catalog.failed_at > 0
