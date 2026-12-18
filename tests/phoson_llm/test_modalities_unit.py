"""Model modalities: the capability registry and OpenRouter's input gating."""

import pytest

from phoson_llm import capabilities
from phoson_llm.schemas import (
    Message,
    TextBlock,
    AudioBlock,
    ImageBlock,
    VideoBlock,
    DocumentBlock,
)
from phoson_llm.capabilities import (
    ModelCapabilities,
    lookup,
    set_capabilities,
    parse_openrouter_model,
    parse_openrouter_catalog,
)
from phoson_llm.chats._openai_compatible import _convert_messages


@pytest.fixture(autouse=True)
def _clean_registry():
    capabilities.registry.clear()
    yield
    capabilities.registry.clear()


def _parts(block, **kw):
    msg = Message(role="user", content=[TextBlock("look"), block])
    return _convert_messages([msg], **kw)[0]["content"]


# ─── catalog parsing ─────────────────────────────────────────────────────────


def test_openrouter_entry_lists_modalities() -> None:
    caps = parse_openrouter_model(
        {"architecture": {"input_modalities": ["text", "image", "video", "bogus"]}}
    )
    assert caps == ModelCapabilities(frozenset({"text", "image", "video"}))
    assert caps.ordered() == ["text", "image", "video"]


def test_entry_without_architecture_is_unknown_not_text_only() -> None:
    assert parse_openrouter_model({"id": "x/y"}) is None
    assert parse_openrouter_model({"architecture": {}}) is None
    assert parse_openrouter_model("nope") is None


def test_catalog_keeps_only_described_models() -> None:
    out = parse_openrouter_catalog(
        {
            "data": [
                {"id": "a/vision", "architecture": {"input_modalities": ["image"]}},
                {"id": "b/unknown"},
                {"architecture": {"input_modalities": ["audio"]}},
            ]
        }
    )
    assert set(out) == {"a/vision"}
    assert out["a/vision"].accepts("text")  # text is always implied


def test_pin_beats_catalog_and_catalog_replaces_per_provider() -> None:
    capabilities.registry.update(
        "openrouter", {"m": ModelCapabilities(frozenset({"text"}))}
    )
    assert lookup("openrouter", "m").input == {"text"}
    set_capabilities("openrouter", "m", ["image"])
    assert lookup("openrouter", "m").input == {"text", "image"}
    capabilities.registry.update("openrouter", {})
    assert lookup("openrouter", "m") is not None  # pinned survives
    assert lookup("openrouter", "other") is None


# ─── conversion ──────────────────────────────────────────────────────────────


def test_video_becomes_video_url_for_openrouter(tmp_path) -> None:
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    part = _parts(VideoBlock(source=f"file://{clip}"), video_url=True)[1]
    assert part["type"] == "video_url"
    assert part["video_url"]["url"].startswith("data:video/mp4;base64,")


def test_video_url_passes_through() -> None:
    part = _parts(VideoBlock(source="https://x.test/c.mp4"), video_url=True)[1]
    assert part == {"type": "video_url", "video_url": {"url": "https://x.test/c.mp4"}}


def test_missing_video_file_degrades_to_text() -> None:
    part = _parts(VideoBlock(source="file:///nope/c.mp4"), video_url=True)[1]
    assert part["type"] == "text" and "c.mp4" in part["text"]


def test_other_backends_still_get_the_video_note() -> None:
    part = _parts(VideoBlock(source="https://x.test/c.mp4"))[1]
    assert "Video not directly supported" in part["text"]


@pytest.mark.parametrize(
    ("block", "kind"),
    [
        (ImageBlock(source="https://x.test/a.png"), "image"),
        (AudioBlock(source="data:audio/wav;base64,AAAA"), "audio"),
        (VideoBlock(source="https://x.test/c.mp4"), "video"),
    ],
)
def test_unsupported_modality_becomes_a_visible_note(block, kind) -> None:
    part = _parts(block, accepts=frozenset({"text"}), video_url=True)[1]
    assert part["type"] == "text"
    assert f"does not accept {kind} input" in part["text"]


def test_supported_modality_is_sent_and_unknown_model_sends_everything() -> None:
    img = ImageBlock(source="https://x.test/a.png")
    assert _parts(img, accepts=frozenset({"text", "image"}))[1]["type"] == "image_url"
    assert _parts(img, accepts=None)[1]["type"] == "image_url"


def test_text_documents_are_inlined_even_without_file_support() -> None:
    doc = DocumentBlock(
        source="data:text/plain;base64,aGVsbG8=", media_type="text/plain"
    )
    assert _parts(doc, accepts=frozenset({"text"}))[1]["type"] == "text"
    assert "omitted" not in _parts(doc, accepts=frozenset({"text"}))[1]["text"]


def test_audio_data_url_is_unwrapped() -> None:
    ok = _parts(AudioBlock(source="data:audio/wav;base64,QUJD"))[1]
    assert ok["input_audio"]["data"] == "QUJD"


# ─── OpenRouter adapter ──────────────────────────────────────────────────────


async def _sent_content(monkeypatch, model: str, block) -> list[dict]:
    """The content parts OpenRouterChat actually puts on the wire."""
    from phoson_llm.chats import openrouter as module
    from phoson_llm.schemas import ModelConfig

    seen: dict = {}

    async def fake_stream(_client, **kwargs):
        seen["messages"] = module.stream_chat_completions.__globals__[
            "_convert_messages"
        ](
            kwargs["messages"],
            None,
            accepts=kwargs["accepts"],
            video_url=kwargs["video_url"],
        )
        return
        yield  # pragma: no cover - makes this an async generator

    async def no_fetch(*_a, **_k) -> None:
        return None

    monkeypatch.setattr(module, "stream_chat_completions", fake_stream)
    monkeypatch.setattr(module, "refresh_openrouter_capabilities", no_fetch)
    monkeypatch.setattr(module.OpenRouterChat, "_client", object(), raising=False)
    chat = module.OpenRouterChat(api_key="k")
    msg = Message(role="user", content=[TextBlock("hi"), block])
    async for _ in chat.stream([msg], ModelConfig(model=model, max_tokens=8)):
        pass
    return seen["messages"][0]["content"]


@pytest.mark.asyncio
async def test_openrouter_sends_video_to_a_video_model(monkeypatch) -> None:
    set_capabilities("openrouter", "g/video", ["video"])
    parts = await _sent_content(
        monkeypatch, "g/video", VideoBlock(source="https://x.test/c.mp4")
    )
    assert parts[1]["type"] == "video_url"


@pytest.mark.asyncio
async def test_openrouter_notes_what_a_text_model_cannot_read(monkeypatch) -> None:
    set_capabilities("openrouter", "g/text", [])
    parts = await _sent_content(
        monkeypatch, "g/text", ImageBlock(source="https://x.test/a.png")
    )
    assert "does not accept image input" in parts[1]["text"]


@pytest.mark.asyncio
async def test_openrouter_sends_everything_for_an_unlisted_model(monkeypatch) -> None:
    parts = await _sent_content(
        monkeypatch, "g/unlisted", ImageBlock(source="https://x.test/a.png")
    )
    assert parts[1]["type"] == "image_url"


@pytest.mark.asyncio
async def test_openrouter_still_forwards_pdfs_to_text_only_models(monkeypatch) -> None:
    # OpenRouter parses PDFs itself when the model has no native file input.
    set_capabilities("openrouter", "g/text", [])
    parts = await _sent_content(
        monkeypatch,
        "g/text",
        DocumentBlock(source="data:application/pdf;base64,AAAA", filename="r.pdf"),
    )
    assert parts[1]["type"] == "file"


def test_omission_note_never_carries_an_inline_payload() -> None:
    payload = "A" * 50_000
    part = _parts(
        AudioBlock(source=f"data:audio/wav;base64,{payload}"),
        accepts=frozenset({"text"}),
    )[1]
    assert part["text"] == "[audio omitted: this model does not accept audio input]"


def test_omission_note_names_a_bounded_file_without_the_query() -> None:
    part = _parts(
        ImageBlock(source="https://x.test/p/a.png?token=secret#frag"),
        accepts=frozenset({"text"}),
    )[1]
    assert "a.png" in part["text"] and "secret" not in part["text"]
    long = _parts(
        ImageBlock(source="https://x.test/" + "n" * 500 + ".png"),
        accepts=frozenset({"text"}),
    )[1]
    assert len(long["text"]) < 200


@pytest.mark.asyncio
async def test_queued_refreshes_respect_the_failure_backoff(monkeypatch) -> None:
    import asyncio

    import httpx

    calls = 0

    class Client:
        def __init__(self, *a, **k) -> None: ...
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a) -> None: ...
        async def get(self, url):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(capabilities._Fetch, "fetched_at", 0.0)
    monkeypatch.setattr(capabilities._Fetch, "failed_at", 0.0)
    monkeypatch.setattr(capabilities._Fetch, "lock", None)
    await asyncio.gather(
        *(capabilities.refresh_openrouter_capabilities() for _ in range(5))
    )
    assert calls == 1


def test_accepts_modality_follows_the_registry_for_every_provider() -> None:
    from phoson_llm.capabilities import accepts_modality

    set_capabilities("openrouter", "g/m", ["image"])
    set_capabilities("gemini", "g/m", [])
    assert accepts_modality("openrouter", "g/m", "image") is True
    assert accepts_modality("openrouter", "g/m", "audio") is False
    assert accepts_modality("openrouter", "g/unlisted", "audio") is None
    assert accepts_modality("gemini", "g/m", "image") is False
    assert accepts_modality("gemini", "g/other", "image") is None
    assert accepts_modality("openrouter", "g/m", "text") is True
    # OpenRouter parses files itself; a declared model elsewhere does not
    assert accepts_modality("openrouter", "g/m", "file") is True
    assert accepts_modality("gemini", "g/m", "file") is False


# ─── gate_messages: what a model that lost a modality is sent ────────────────


def _conversation(tmp_path=None):
    from phoson_llm.schemas import Message

    notes = "file:///x/notes.txt"
    if tmp_path is not None:
        (tmp_path / "notes.txt").write_text("hello from the file")
        notes = f"file://{tmp_path / 'notes.txt'}"
    return [
        Message(role="user", content="intro"),
        Message(
            role="user",
            content=[
                TextBlock("what is this?"),
                ImageBlock(source="file:///tmp/p/shot.png?token=s"),
                AudioBlock(source="data:audio/wav;base64," + "A" * 5000),
            ],
        ),
        Message(
            role="user",
            content=[
                DocumentBlock(source=notes, media_type="text/plain"),
                DocumentBlock(source="file:///x/r.pdf", media_type="application/pdf"),
            ],
        ),
    ]


def test_gate_replaces_unreadable_media_without_touching_the_history(
    tmp_path,
) -> None:
    from phoson_llm.capabilities import gate_messages

    set_capabilities("ollama", "q/text", [])
    history = _conversation(tmp_path)
    gated, omitted = gate_messages(history, "ollama", "q/text")

    # the readable text file is *not* lost: its text travels in the request
    assert omitted == {"image": 1, "audio": 1, "file": 1}
    notes = [b.text for b in gated[1].content if isinstance(b, TextBlock)]
    assert "what is this?" in notes
    assert any("image (shot.png) from earlier" in n for n in notes)
    assert not any("token" in n or "AAAA" in n for n in notes)  # no leaks
    assert all(isinstance(b, TextBlock) for b in gated[2].content)
    assert "[File: notes.txt]" in gated[2].content[0].text
    assert "hello from the file" in gated[2].content[0].text
    assert gated[2].content[1].text.startswith("[file (r.pdf)")
    # the originals are intact, and untouched messages are the same objects
    assert isinstance(history[1].content[1], ImageBlock)
    assert isinstance(history[2].content[0], DocumentBlock)
    assert gated[0] is history[0]


def test_gate_does_nothing_for_capable_or_unknown_models() -> None:
    from phoson_llm.capabilities import gate_messages

    set_capabilities("ollama", "q/all", ["image", "audio", "file"])
    history = _conversation()
    for model in ("q/all", "q/unlisted"):
        gated, omitted = gate_messages(history, "ollama", model)
        assert gated is history and omitted == {}


def test_switching_back_restores_the_media() -> None:
    from phoson_llm.capabilities import gate_messages

    set_capabilities("ollama", "q/text", [])
    set_capabilities("ollama", "q/vision", ["image", "audio", "file"])
    history = _conversation()
    assert gate_messages(history, "ollama", "q/text")[1]
    assert gate_messages(history, "ollama", "q/vision")[0] is history


# ─── ModalityGateMiddleware ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_engine_sends_notes_but_keeps_the_media_in_the_history() -> None:
    from phoson_agent.agent import AgentEngine
    from phoson_llm.schemas import (
        TokenEvent,
        TokenUsage,
        UsageEvent,
        ModelConfig,
        LLMDoneEvent,
        LLMStartEvent,
    )
    from phoson_llm.chats.base import BaseLLMChat
    from phoson_agent.middleware import ModalityGateMiddleware

    seen: list[list[Message]] = []

    class Recorder(BaseLLMChat):
        async def stream(self, messages, config, tools=None):
            seen.append(list(messages))
            yield LLMStartEvent(model=config.model, message_count=len(messages))
            yield TokenEvent(content="ok")
            yield UsageEvent(
                model=config.model,
                usage=TokenUsage(input=1, output=1),
                cost_usd=0.0,
                cost_known=False,
            )
            yield LLMDoneEvent(content="ok", has_tool_calls=False)

    set_capabilities("ollama", "q/text", [])

    def make_engine() -> AgentEngine:
        return AgentEngine(
            chat=Recorder(),
            tools=[],
            max_iterations=1,
            middlewares=[ModalityGateMiddleware(lambda: "ollama")],
        )

    history = _conversation()
    result = await make_engine().run(
        messages=history, config=ModelConfig(model="q/text", max_tokens=8)
    )

    sent = seen[0][1].content
    assert all(isinstance(b, TextBlock) for b in sent)  # nothing unreadable left
    assert any(isinstance(b, ImageBlock) for b in result.history[1].content)
    # a capable model in the same conversation gets the originals
    seen.clear()
    set_capabilities("ollama", "q/vision", ["image", "audio", "file"])
    await make_engine().run(
        messages=result.history, config=ModelConfig(model="q/vision", max_tokens=8)
    )
    assert any(isinstance(b, ImageBlock) for b in seen[0][1].content)


@pytest.mark.asyncio
async def test_a_failing_provider_callable_never_blocks_the_request() -> None:
    from phoson_llm.schemas import ModelConfig
    from phoson_agent.middleware import ModalityGateMiddleware

    def boom() -> str:
        raise RuntimeError("no config")

    history = _conversation()
    got: list = []

    async def nxt(messages, config):
        got.append(messages)
        return
        yield  # pragma: no cover

    gate = ModalityGateMiddleware(boom)
    async for _ in gate.wrap_llm_call(
        nxt, history, ModelConfig(model="m", max_tokens=1)
    ):
        pass
    assert got[0] is history


# ─── review fixes: declarations, stale catalog, documents ────────────────────


def test_a_removed_declaration_stops_applying_and_other_layers_survive() -> None:
    from phoson_llm.capabilities import declare_capabilities

    capabilities.registry.update(
        "ollama", {"q/cat": ModelCapabilities(frozenset({"text", "image"}))}
    )
    set_capabilities("ollama", "q/pin", ["audio"])
    declare_capabilities("ollama", {"q/text": [], "q/cat": []})
    assert lookup("ollama", "q/cat").input == {"text"}  # declaration beats catalog

    declare_capabilities("ollama", {"q/text": []})  # q/cat's line was deleted
    assert lookup("ollama", "q/cat").input == {"text", "image"}  # catalog is back
    assert lookup("ollama", "q/pin").input == {"text", "audio"}  # others' pins kept
    declare_capabilities("ollama", {})
    assert lookup("ollama", "q/text") is None


def test_text_documents_a_model_rejects_become_request_only_text(tmp_path) -> None:
    from phoson_llm.capabilities import gate_messages

    local = tmp_path / "a.md"
    local.write_text("# title")
    history = [
        Message(
            role="user",
            content=[
                DocumentBlock(source=f"file://{local}", media_type="text/markdown"),
                DocumentBlock(source="https://x.test/b.txt", media_type="text/plain"),
            ],
        )
    ]
    set_capabilities("bedrock", "b/text", [])
    gated, omitted = gate_messages(history, "bedrock", "b/text")
    local_text, remote = gated[0].content
    assert "# title" in local_text.text
    assert "omitted" in remote.text  # a remote file cannot be inlined
    assert omitted == {"file": 1}
    assert isinstance(history[0].content[0], DocumentBlock)  # history untouched
    # a model that reads files keeps the native block
    set_capabilities("bedrock", "b/files", ["file"])
    assert gate_messages(history, "bedrock", "b/files")[0] is history


@pytest.mark.asyncio
async def test_openrouter_refreshes_its_catalog_before_the_gate_removes_media(
    monkeypatch,
) -> None:
    from phoson_llm import capabilities as caps_module
    from phoson_agent import middleware as module
    from phoson_llm.schemas import ModelConfig

    calls: list[str] = []

    async def fake_refresh(*_a, **_k) -> None:
        calls.append("refresh")

    monkeypatch.setattr(caps_module, "refresh_openrouter_capabilities", fake_refresh)

    async def nxt(messages, config):
        return
        yield  # pragma: no cover

    async def drive(provider: str, messages) -> None:
        gate = module.ModalityGateMiddleware(lambda: provider)
        config = ModelConfig(model="m", max_tokens=1)
        async for _ in gate.wrap_llm_call(nxt, messages, config):
            pass

    with_media = _conversation()
    plain = [Message(role="user", content="hi")]
    await drive("openrouter", with_media)
    assert calls == ["refresh"]
    await drive("openrouter", plain)  # no media: nothing to correct
    await drive("ollama", with_media)  # only OpenRouter has a catalog
    assert calls == ["refresh"]
