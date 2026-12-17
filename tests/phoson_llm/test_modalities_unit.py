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


def test_accepts_modality_is_only_known_where_the_registry_is_enforced() -> None:
    from phoson_llm.capabilities import accepts_modality

    set_capabilities("openrouter", "g/m", ["image"])
    set_capabilities("gemini", "g/m", [])
    assert accepts_modality("openrouter", "g/m", "image") is True
    assert accepts_modality("openrouter", "g/m", "audio") is False
    assert accepts_modality("openrouter", "g/unlisted", "audio") is None
    assert accepts_modality("gemini", "g/m", "image") is None
    assert accepts_modality("gemini", "g/m", "file") is True
    assert accepts_modality("openrouter", "g/m", "text") is True
