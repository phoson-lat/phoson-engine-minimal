import os
import time
import importlib
from pathlib import Path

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


def _module():
    # ``phoson_cli.tools.view_media`` is shadowed by the tool of the same name
    return importlib.import_module("phoson_cli.tools.view_media")


@pytest.fixture(autouse=True)
def _clean_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(_module(), "_MEDIA_CACHE_DIR", tmp_path / "media-cache")
    capabilities.registry.clear()
    yield
    capabilities.registry.clear()


def _bytes_of(block) -> bytes:
    path = block.source.removeprefix("file://")
    return Path(path).read_bytes()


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
    assert _bytes_of(result.media) == b"\x00\x01"
    assert result.media.source.endswith(name)  # the original name survives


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


# ─── snapshot: the checked bytes are the sent bytes ──────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_path_swapped_for_a_symlink_afterwards_sends_the_checked_bytes(
    tmp_path,
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG-original")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"-----BEGIN PRIVATE KEY-----")

    result = _run(shot)

    shot.unlink()  # after the permission check and the tool call...
    shot.symlink_to(secret)  # ...the path now leads to a credential
    assert result.media.source != f"file://{shot}"
    assert _bytes_of(result.media) == b"\x89PNG-original"
    from phoson_llm.utils import load_file_as_base64

    sent = load_file_as_base64(result.media.source.removeprefix("file://"))
    assert sent is not None and "UFJJVkFURSBLRVk" not in sent  # b64 of the secret


@pytest.mark.skipif(os.name == "nt", reason="O_NOFOLLOW is POSIX only")
def test_the_snapshot_refuses_a_symlink_at_open_time(tmp_path) -> None:
    _snapshot = _module()._snapshot

    real = tmp_path / "real.png"
    real.write_bytes(b"x")
    link = tmp_path / "link.png"
    link.symlink_to(real)
    with pytest.raises(OSError):
        _snapshot(link)


def test_snapshots_are_deduplicated_and_private(tmp_path) -> None:
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    a.write_bytes(b"same")
    b.write_bytes(b"same")
    first, second = _run(a), _run(b)
    assert Path(first.media.source[7:]).parent == Path(second.media.source[7:]).parent
    if os.name != "nt":
        folder = Path(first.media.source[7:]).parent
        assert oct(folder.stat().st_mode & 0o777) == "0o700"
        assert oct(Path(first.media.source[7:]).stat().st_mode & 0o777) == "0o600"
        assert oct(folder.parent.stat().st_mode & 0o777) == "0o700"


def test_stale_snapshots_are_pruned(tmp_path) -> None:
    view_media = _module()
    old = tmp_path / "media-cache" / "deadbeef"
    old.mkdir(parents=True)
    (old / "old.png").write_bytes(b"old")
    ancient = time.time() - view_media._MEDIA_CACHE_TTL_S - 60
    os.utime(old, (ancient, ancient))
    keep = tmp_path / "new.png"
    keep.write_bytes(b"new")
    _run(keep)
    assert not old.exists()


def test_the_model_refusal_happens_before_anything_is_copied(tmp_path) -> None:
    capabilities.set_capabilities("openrouter", "g/text", [])
    png = tmp_path / "a.png"
    png.write_bytes(b"x")
    assert isinstance(_run(png, lambda: ("openrouter", "g/text")), str)
    assert not (tmp_path / "media-cache").exists()


# ─── sub-agents judge media against their own model ──────────────────────────


def test_a_child_context_carries_its_own_attempt_model() -> None:
    from phoson_cli.tools.subagent import _subagent_context

    parent = lambda: ("openrouter", "parent/model")  # noqa: E731
    ctx = _subagent_context(
        safe_mode=False,
        bash_confirmation=None,
        plugin_ui=None,
        model_provider=parent,
        model_name="child/fallback",
    )
    assert ctx.extra["model_provider"]() == ("openrouter", "child/fallback")


def test_a_child_without_a_parent_provider_stays_permissive() -> None:
    from phoson_cli.tools.subagent import _subagent_context

    ctx = _subagent_context(
        safe_mode=False, bash_confirmation=None, plugin_ui=None, model_name="m"
    )
    assert "model_provider" not in ctx.extra


def test_the_agent_tools_inject_the_parent_model_provider() -> None:
    from phoson_cli.tools.subagent import _AGENT_INJECT, _AGENTS_INJECT

    assert "model_provider" in _AGENT_INJECT and "model_provider" in _AGENTS_INJECT


# ─── the permission gate judged the path as text; the tool checks what opens ─


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "key.png").write_bytes(b"-----BEGIN PRIVATE KEY-----")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_benign_path_swapped_for_a_link_into_a_credential_store_is_refused(
    tmp_path, fake_home
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    shot = work / "shot.png"
    shot.symlink_to(fake_home / ".ssh" / "key.png")  # swapped in after the check

    result = _run(shot)

    assert isinstance(result, str) and "protected location" in result
    assert not (tmp_path / "media-cache").exists()  # nothing was copied


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_parent_directory_swapped_for_a_link_is_refused_at_open_time(
    tmp_path, fake_home
) -> None:
    link = tmp_path / "pictures"
    link.symlink_to(fake_home / ".ssh")  # a directory component became a link
    snapshot = _module()._snapshot

    with pytest.raises(PermissionError):
        snapshot(link / "key.png", lexical=link / "key.png")


def test_a_path_that_names_the_credential_store_is_left_to_the_permission_gate(
    fake_home,
) -> None:
    # the gate already prompted for this one; the tool must not second-guess it
    result = _run(fake_home / ".ssh" / "key.png")
    assert isinstance(result, MediaToolResult)
