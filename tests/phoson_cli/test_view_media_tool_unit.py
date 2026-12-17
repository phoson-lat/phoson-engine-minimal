import pytest

from phoson_llm import capabilities
from phoson_cli.tools import build_tools
from phoson_llm.schemas import (
    AudioBlock,
    ImageBlock,
    VideoBlock,
    DocumentBlock,
)
from phoson_agent.models import MediaToolResult
from phoson_agent.context import AgentContext
from phoson_cli.tools.view_media import MAX_IMAGE_BYTES, view_media


def _run(path, provider=None):
    extra = {"model_provider": provider} if provider else {}
    return view_media.handler({"path": str(path)}, AgentContext(extra=extra))


@pytest.fixture(autouse=True)
def _clean_registry():
    capabilities.registry.clear()
    yield
    capabilities.registry.clear()


def test_view_media_is_registered_and_replaces_view_image() -> None:
    names = [t.name for t in build_tools()]
    assert "view_media" in names
    assert "view_image" not in names


def test_missing_file_returns_text_error() -> None:
    result = view_media.handler({"path": "/nonexistent/shot.png"}, None)
    assert isinstance(result, str)
    assert "not found" in result.lower()


def test_text_files_are_pointed_at_read_file(tmp_path) -> None:
    dummy = tmp_path / "notes.txt"
    dummy.write_text("hello")
    result = view_media.handler({"path": str(dummy)}, None)
    assert isinstance(result, str)
    assert "unsupported" in result.lower() and "read_file" in result


@pytest.mark.parametrize(
    ("name", "block_type", "need"),
    [
        ("shot.png", ImageBlock, "image"),
        ("memo.mp3", AudioBlock, "audio"),
        ("clip.mp4", VideoBlock, "video"),
        ("report.pdf", DocumentBlock, "file"),
    ],
)
def test_each_media_type_becomes_its_block(tmp_path, name, block_type, need) -> None:
    f = tmp_path / name
    f.write_bytes(b"\x00\x01")

    result = view_media.handler({"path": str(f)}, None)

    assert isinstance(result, MediaToolResult)
    assert name in result.text and need in result.text
    assert isinstance(result.media, block_type)
    assert result.media.source == f"file://{f}"


def test_image_keeps_its_media_type_and_documents_their_name(tmp_path) -> None:
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert view_media.handler({"path": str(png)}, None).media.media_type == "image/png"
    doc = view_media.handler({"path": str(pdf)}, None).media
    assert doc.media_type == "application/pdf" and doc.filename == "r.pdf"


def test_over_size_limit_returns_text_error(tmp_path) -> None:
    big = tmp_path / "huge.png"
    big.write_bytes(b"\x00" * (MAX_IMAGE_BYTES + 1))
    result = view_media.handler({"path": str(big)}, None)
    assert isinstance(result, str)
    assert "too large" in result.lower()


def test_refuses_what_the_active_model_cannot_read(tmp_path) -> None:
    capabilities.set_capabilities("openrouter", "g/vision", ["image"])
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    png = tmp_path / "a.png"
    png.write_bytes(b"\x89PNG")
    provider = lambda: ("openrouter", "g/vision")  # noqa: E731

    refused = _run(wav, provider)
    assert isinstance(refused, str)
    assert "does not accept audio" in refused and "image" in refused
    assert isinstance(_run(png, provider), MediaToolResult)


def test_unknown_models_are_not_blocked_and_declared_ones_are(tmp_path) -> None:
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    assert isinstance(_run(wav, lambda: ("openrouter", "g/unlisted")), MediaToolResult)
    capabilities.set_capabilities("ollama", "q/text", [])
    refused = _run(wav, lambda: ("ollama", "q/text"))
    assert isinstance(refused, str) and "does not accept audio" in refused


def test_a_failing_model_provider_does_not_block_the_tool(tmp_path) -> None:
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")

    def boom():
        raise RuntimeError("no session")

    assert isinstance(_run(wav, boom), MediaToolResult)


def test_pdfs_are_never_gated_on_openrouter(tmp_path) -> None:
    capabilities.set_capabilities("openrouter", "g/text", [])
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert isinstance(_run(pdf, lambda: ("openrouter", "g/text")), MediaToolResult)
