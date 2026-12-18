"""Switching models in a conversation that already holds media."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from phoson_cli.config import PhosonConfig
from phoson_cli.models import user_modalities
from phoson_llm.schemas import Message, TextBlock, AudioBlock, ImageBlock
from phoson_cli.controller import SessionController
from phoson_agent.middleware import ModalityGateMiddleware
from phoson_llm.capabilities import registry, set_capabilities


class _Sink:
    def __init__(self) -> None:
        self.notifications: list[tuple[str, str]] = []

    def notify(self, kind: str, message: str) -> None:
        self.notifications.append((kind, message))

    def set_session(self, session_id: str) -> None: ...

    def on_attachments(self, sources: list[str]) -> None: ...

    def on_subagent_progress(self, progress: object | None) -> None: ...


@pytest.fixture(autouse=True)
def _clean_registry():
    registry.clear()
    yield
    registry.clear()


def _controller(tmp_path: Path, provider: str = "ollama", model: str = "q/vision"):
    sink = _Sink()
    config = PhosonConfig(provider=provider, model=model, sessions_dir=tmp_path)
    chat = MagicMock()
    chat.aclose = AsyncMock()  # a provider switch closes the previous client
    with (
        patch("phoson_cli.controller.build_chat", return_value=chat),
        patch("phoson_cli.controller.load_models_file", return_value={}),
    ):
        return SessionController(config, sink), sink  # type: ignore[arg-type]


def _with_media(controller: SessionController) -> None:
    controller._append_user_turn(
        Message(
            role="user",
            content=[
                TextBlock("look"),
                ImageBlock(source="file:///tmp/a.png"),
                AudioBlock(source="file:///tmp/a.wav"),
            ],
        )
    )


def test_the_gate_is_installed_before_the_permission_gate(tmp_path) -> None:
    controller, _ = _controller(tmp_path)
    chain = controller.engine.middlewares
    gates = [m for m in chain if isinstance(m, ModalityGateMiddleware)]
    assert len(gates) == 1
    assert chain[-1] is controller.permission_middleware  # permission stays last
    assert chain.index(gates[0]) < len(chain) - 1
    # read live: /model can change the provider mid-session
    assert gates[0]._provider() == "ollama"
    controller.config.provider = "openrouter"
    assert gates[0]._provider() == "openrouter"


@pytest.mark.asyncio
async def test_switching_to_a_model_that_lost_modalities_warns(tmp_path) -> None:
    controller, sink = _controller(tmp_path)
    _with_media(controller)
    set_capabilities("ollama", "q/text", [])

    await controller.set_model("q/text", reuse_engine=True)

    warns = [m for k, m in sink.notifications if k == "warn"]
    assert len(warns) == 1
    assert "q/text cannot read 1 image, 1 audio" in warns[0]
    assert "restores them" in warns[0]


@pytest.mark.asyncio
async def test_no_warning_for_a_capable_or_unknown_model(tmp_path) -> None:
    controller, sink = _controller(tmp_path)
    _with_media(controller)
    set_capabilities("ollama", "q/other", ["image", "audio"])
    await controller.set_model("q/other", reuse_engine=True)
    await controller.set_model("q/unlisted", reuse_engine=True)
    assert not [m for k, m in sink.notifications if k == "warn"]


@pytest.mark.asyncio
async def test_models_json_modalities_are_pinned_on_switch(tmp_path) -> None:
    controller, sink = _controller(tmp_path)
    _with_media(controller)
    declared = {"models": {"q/text": {"modalities": []}}}
    with patch("phoson_cli.controller.load_models_file", return_value=declared):
        await controller.set_model("q/text", reuse_engine=True)
    assert [m for k, m in sink.notifications if k == "warn"]


def test_user_modalities_reads_only_valid_lists() -> None:
    data = {
        "models": {
            "a": {"modalities": ["image", "audio"]},
            "b": {"modalities": []},
            "c": {"modalities": "image"},
            "d": {"modalities": [1]},
            "e": {"context_window": 10},
        }
    }
    assert user_modalities(data) == {"a": ["image", "audio"], "b": []}
    assert user_modalities({"models": 3}) == {}


@pytest.mark.asyncio
async def test_a_provider_change_with_the_same_model_id_still_warns(tmp_path) -> None:
    controller, sink = _controller(tmp_path, provider="ollama", model="shared/id")
    _with_media(controller)
    set_capabilities("ollama", "shared/id", ["image", "audio"])
    set_capabilities("vllm", "shared/id", [])  # same id, no vision on this one

    await controller.set_model("shared/id", provider="vllm", reuse_engine=True)

    warns = [m for k, m in sink.notifications if k == "warn"]
    assert len(warns) == 1 and "cannot read 1 image, 1 audio" in warns[0]


@pytest.mark.asyncio
async def test_set_provider_covers_the_same_case(tmp_path) -> None:
    controller, sink = _controller(tmp_path, provider="ollama", model="shared/id")
    _with_media(controller)
    set_capabilities("vllm", "shared/id", [])

    await controller.set_provider("vllm")  # moves config.provider, then set_model

    assert [m for k, m in sink.notifications if k == "warn"]


@pytest.mark.asyncio
async def test_no_warning_when_nothing_actually_changed(tmp_path) -> None:
    controller, sink = _controller(tmp_path, provider="ollama", model="q/text")
    _with_media(controller)
    set_capabilities("ollama", "q/text", [])
    await controller.set_model("q/text", reuse_engine=True)  # same pair
    assert not [m for k, m in sink.notifications if k == "warn"]


@pytest.mark.asyncio
async def test_removing_a_declaration_takes_effect_on_the_next_switch(tmp_path) -> None:
    controller, sink = _controller(tmp_path)
    _with_media(controller)
    declared = {"models": {"q/text": {"modalities": []}}}
    with patch("phoson_cli.controller.load_models_file", return_value=declared):
        await controller.set_model("q/text", reuse_engine=True)
    assert registry.get("ollama", "q/text") is not None

    with patch("phoson_cli.controller.load_models_file", return_value={}):
        await controller.set_model("q/other", reuse_engine=True)
        await controller.set_model("q/text", reuse_engine=True)
    assert registry.get("ollama", "q/text") is None  # the old pin is gone


def test_the_shared_runtime_applies_models_json_declarations(tmp_path) -> None:
    """One-shot runs (and their sub-agents) never build a controller."""
    from unittest.mock import patch as _patch

    from phoson_cli.runtime import build_engine_runtime
    from phoson_cli.session_utils import build_offload, build_summarizer
    from phoson_cli.permissions_store import build_permission_middleware

    class _Chat:
        async def aclose(self) -> None: ...

    config = PhosonConfig(provider="ollama", model="q/text", sessions_dir=tmp_path)
    declared = {"models": {"q/text": {"modalities": []}}}
    with _patch("phoson_cli.models.load_models_file", return_value=declared):
        build_engine_runtime(
            config,
            chat=_Chat(),  # type: ignore[arg-type]
            plugins=[],
            offload=build_offload(config),
            summarizer=build_summarizer(config),
            permission=build_permission_middleware(on_ask=None),
            main_model="q/text",
            subagent_model="q/text",
        )
    assert registry.get("ollama", "q/text").input == {"text"}
