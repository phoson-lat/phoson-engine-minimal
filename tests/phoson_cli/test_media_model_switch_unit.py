"""Switching models in a conversation that already holds media."""

from pathlib import Path
from unittest.mock import MagicMock, patch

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
    with (
        patch("phoson_cli.controller.build_chat", return_value=MagicMock()),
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
