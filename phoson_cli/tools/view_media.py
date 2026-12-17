"""Media tool: lets the agent actually look at (or listen to) a file.

Unlike ``read_file`` (text-only), this hands the LLM the file itself as a
content block — an image, an audio clip, a video or a PDF — not a text
description of it, so the model can inspect a screenshot, a recording or a
document directly instead of guessing from the filename.

What it can show depends on the active model: when the model's input
modalities are known (OpenRouter's catalog) and it cannot read the file, the
tool says so instead of sending a request the provider would reject.
"""

from pathlib import Path
from collections.abc import Callable

from phoson_agent.tool import tool
from phoson_llm.schemas import (
    AudioBlock,
    ImageBlock,
    VideoBlock,
    DocumentBlock,
)
from phoson_agent.models import MediaBlock, MediaToolResult
from phoson_cli.attachments import (
    AUDIO_EXTS,
    IMAGE_EXTS,
    VIDEO_EXTS,
    DOCUMENT_EXTS,
    MAX_ATTACHMENT_BYTES,
    _suffix_to_mime,
    modality_for_suffix,
)
from phoson_llm.capabilities import lookup, accepts_modality

#: Kept for callers that imported the old ``view_image`` limit.
MAX_IMAGE_BYTES = MAX_ATTACHMENT_BYTES

ModelProvider = Callable[[], tuple[str, str]]


def _block_for(path: Path, suffix: str) -> MediaBlock:
    source = f"file://{path}"
    mime = _suffix_to_mime(suffix)
    if suffix in IMAGE_EXTS:
        return ImageBlock(source=source, media_type=mime)
    if suffix in AUDIO_EXTS:
        return AudioBlock(source=source, format=suffix[1:])
    if suffix in VIDEO_EXTS:
        return VideoBlock(source=source)
    return DocumentBlock(source=source, media_type=mime, filename=path.name)


def _unsupported_by_model(
    model_provider: ModelProvider | None, need: str, name: str
) -> str | None:
    """A refusal when the active model is known not to read ``need``."""
    if model_provider is None:
        return None
    try:
        provider, model = model_provider()
    except Exception:  # noqa: BLE001 - a broken provider must not block the tool
        return None
    if accepts_modality(provider, model, need) is not False:
        return None
    caps = lookup(provider, model)
    have = ", ".join(m for m in caps.ordered() if m != "text") if caps else ""
    return (
        f"The active model ({model}) does not accept {need} input"
        f" (it takes: {have or 'text only'}), so {name} cannot be shown to it. "
        "Describe it with another tool or ask the user to switch model (/model)."
    )


def _view_media(
    path: str, model_provider: ModelProvider | None = None
) -> str | MediaToolResult:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        return f"File not found: {path}"
    if not p.is_file():
        return f"Not a file: {path}"

    suffix = p.suffix.lower()
    need = (
        modality_for_suffix(suffix)
        if suffix in IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS | DOCUMENT_EXTS
        else None
    )
    if need is None:
        supported = sorted(IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS | DOCUMENT_EXTS)
        return (
            f"Unsupported media type '{suffix}'. Supported: {supported}. "
            "For text files use read_file."
        )

    size = p.stat().st_size
    if size > MAX_ATTACHMENT_BYTES:
        return (
            f"File too large ({size / 1_048_576:.1f}MB, "
            f"max {MAX_ATTACHMENT_BYTES / 1_048_576:.0f}MB): {path}"
        )

    refusal = _unsupported_by_model(model_provider, need, p.name)
    if refusal:
        return refusal

    return MediaToolResult(
        text=f"Viewing {need}: {p.name} ({size} bytes)",
        media=_block_for(p, suffix),
    )


@tool(parallel_safe=True, inject=["model_provider"])
def view_media(path: str, *, model_provider: ModelProvider | None = None):
    """View a file's actual contents: an image (screenshot, diagram, photo),
    an audio clip, a video or a PDF. Only what the active model can read works;
    otherwise the result says so. Use read_file for text files."""
    return _view_media(path, model_provider)
