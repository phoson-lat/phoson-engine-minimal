"""
Attachment manager for the CLI.

Handles multimodal files (images, audio, video, documents) attached by the
user before sending a message, converting them into appropriate ContentBlocks.
"""

from pathlib import Path
from dataclasses import field, dataclass
from collections.abc import Sequence

from phoson_llm.utils import guess_mime
from phoson_llm.schemas import (
    AudioBlock,
    ImageBlock,
    VideoBlock,
    DocumentBlock,
)
from phoson_llm.capabilities import lookup

# ─── Supported File Extensions ──────────────────────────────────────────────

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".avi", ".mkv"}
#: Binary documents, sent as a native file where the provider accepts it.
DOCUMENT_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".pptx", ".rtf", ".odt"}
#: Text-like documents; inlined as text on providers without a file input.
TEXT_DOCUMENT_EXTS = {
    ".txt",
    ".md",
    ".csv",
    ".tsv",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".html",
    ".htm",
    ".log",
}

#: Maximum accepted attachment size. Matches the limit enforced by the
#: ``view_image`` tool (:data:`phoson_cli.tools.view_image.MAX_IMAGE_BYTES`).
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

_OFFICE_NOTE = (
    "Office files reach the model as a real file on Bedrock and on "
    "OpenAI-compatible providers that accept them; Anthropic and Gemini "
    "see a text placeholder."
)

#: File types whose real content does not reach every provider as-is.
#: Maps extension → short per-provider note shown as a warning on attach.
_PROVIDER_COMPAT_NOTES: dict[str, str] = {
    ".pdf": "PDFs reach the model as a real document on most providers; "
    "Ollama and Mistral see a text placeholder.",
    ".svg": "SVG support varies by provider.",
    **{ext: _OFFICE_NOTE for ext in DOCUMENT_EXTS - {".pdf"}},
}
_VIDEO_NOTE = (
    "Video reaches the model as media only on OpenRouter models that accept "
    "it; elsewhere it becomes a text placeholder."
)


def modality_for_suffix(suffix: str) -> str | None:
    """The input modality a file extension needs (``None`` for plain text)."""
    if suffix in IMAGE_EXTS:
        return "image"
    if suffix in AUDIO_EXTS:
        return "audio"
    if suffix in VIDEO_EXTS:
        return "video"
    if suffix in DOCUMENT_EXTS:
        return "file"
    return None


def provider_compat_warning(
    suffix: str,
    active_provider: str | None = None,
    model: str | None = None,
) -> str | None:
    """Return a human-readable warning for a known-degraded file type.

    When the model's modalities are known (OpenRouter's catalog), the answer
    is about *that model*: a warning if it cannot read the file, none if it
    can. Otherwise the generic per-provider note applies.

    Args:
        suffix: Lowercase file extension (with leading dot).
        active_provider: Currently configured provider, if known.
        model: Active model id, if known.

    Returns:
        A warning message, or ``None`` when the type is broadly safe.
    """
    need = modality_for_suffix(suffix)
    # Only OpenRouter enforces the registry (other adapters ignore it), and it
    # parses files itself, so "file" never depends on the model.
    if need and need != "file" and active_provider == "openrouter" and model:
        caps = lookup(active_provider, model)
        if caps is not None:
            if caps.accepts(need):
                return None
            have = ", ".join(m for m in caps.ordered() if m != "text") or "text only"
            return (
                f"{model} does not accept {need} input (it takes: {have}); the "
                f"file will be replaced by a text note."
            )
    note = _PROVIDER_COMPAT_NOTES.get(suffix)
    if suffix in VIDEO_EXTS:
        note = _VIDEO_NOTE
    if note is None:
        return None
    if active_provider:
        return f"{note} (active provider: {active_provider})"
    return note


@dataclass
class Attachment:
    """A file attached to the pending message."""

    path: Path
    block: ImageBlock | AudioBlock | VideoBlock | DocumentBlock

    def __str__(self) -> str:
        return f"📎 {self.path.name}"


@dataclass
class AttachmentManager:
    """
    Collection of files to be attached to the next message.

    Used by the REPL to manage multimodal inputs.
    """

    _pending: list[Attachment] = field(default_factory=list)

    def attach(self, path: str) -> None:
        """
        Attach a file, detecting its type by extension.

        Args:
            path: String path to the file.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If the file extension is not supported.
        """
        p = Path(path).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"File not found: {path}")

        size = p.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"File too large: {p.name} is {size / 1_048_576:.1f}MB "
                f"(max {MAX_ATTACHMENT_BYTES / 1_048_576:.0f}MB)."
            )

        suffix = p.suffix.lower()
        block: ImageBlock | AudioBlock | VideoBlock | DocumentBlock

        if suffix in IMAGE_EXTS:
            block = ImageBlock(
                source=f"file://{p}",
                media_type=_suffix_to_mime(suffix),
            )
        elif suffix in AUDIO_EXTS:
            block = AudioBlock(
                source=f"file://{p}",
                format=suffix[1:],  # remove dot
            )
        elif suffix in VIDEO_EXTS:
            block = VideoBlock(source=f"file://{p}")
        elif suffix in DOCUMENT_EXTS or suffix in TEXT_DOCUMENT_EXTS:
            block = DocumentBlock(
                source=f"file://{p}",
                media_type=_suffix_to_mime(suffix),
                filename=p.name,
            )
        else:
            raise ValueError(
                f"Unsupported file type '{suffix}'. "
                f"Supported: images {sorted(IMAGE_EXTS)}, "
                f"audio {sorted(AUDIO_EXTS)}, video {sorted(VIDEO_EXTS)}, "
                f"documents {sorted(DOCUMENT_EXTS | TEXT_DOCUMENT_EXTS)}"
            )

        self._pending.append(Attachment(path=p, block=block))

    def flush(
        self,
    ) -> Sequence[ImageBlock | AudioBlock | VideoBlock | DocumentBlock]:
        """Return pending blocks and clear the manager."""
        blocks = [a.block for a in self._pending]
        self._pending.clear()
        return blocks

    def clear(self) -> None:
        """Clear all pending attachments without sending."""
        self._pending.clear()

    def list_pending(self) -> list[Attachment]:
        """Return the current list of pending attachments."""
        return list(self._pending)

    def __len__(self) -> int:
        return len(self._pending)

    def __bool__(self) -> bool:
        return bool(self._pending)


def _suffix_to_mime(suffix: str) -> str:
    """Map file extension to MIME type (shared table in :mod:`phoson_llm.utils`)."""
    return guess_mime(f"file{suffix}")
