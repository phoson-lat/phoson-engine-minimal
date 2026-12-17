"""Media tool: lets the agent actually look at (or listen to) a file.

Unlike ``read_file`` (text-only), this hands the LLM the file itself as a
content block — an image, an audio clip, a video or a PDF — not a text
description of it, so the model can inspect a screenshot, a recording or a
document directly instead of guessing from the filename.

What it can show depends on the active model: when the model's input
modalities are known (OpenRouter's catalog) and it cannot read the file, the
tool says so instead of sending a request the provider would reject.
"""

import os
import stat
import time
import hashlib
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
from phoson_agent.intents import is_sensitive_path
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

#: Where validated copies live (private to the user; ``.phoson`` is also on the
#: permission guard's sensitive-path list, so an agent cannot edit it silently).
_MEDIA_CACHE_DIR = Path("~/.phoson/media")
_MEDIA_CACHE_TTL_S = 30 * 24 * 3600.0


def _cache_dir() -> Path:
    return _MEDIA_CACHE_DIR.expanduser()


def _prune(root: Path) -> None:
    """Drop snapshots nobody has touched for 30 days (best effort)."""
    cutoff = time.time() - _MEDIA_CACHE_TTL_S
    try:
        for entry in root.iterdir():
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                for child in entry.iterdir():
                    child.unlink(missing_ok=True)
                entry.rmdir()
    except OSError:
        pass


def _opened_path(fd: int, fallback: Path) -> Path:
    """The real path of an open descriptor (what was opened, not what was asked).

    Linux and macOS can say. Elsewhere (Windows) the resolved path is only a
    best-effort answer, not a binding to the descriptor; failing closed there
    would disable the tool, so the check degrades instead.
    """
    try:
        return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        pass
    try:
        import fcntl

        raw = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024)
        return Path(raw.split(b"\0", 1)[0].decode())
    except (ImportError, OSError, ValueError, AttributeError):
        return fallback.resolve()


def _snapshot(path: Path, lexical: Path | None = None) -> tuple[Path, int]:
    """Read ``path`` once and keep a private copy; return ``(copy, size)``.

    The model's request is built from the block, possibly many turns later,
    so a path that was checked now must not be able to point somewhere else
    then (a symlink to a credential file swapped in after the permission
    check). The file is opened once without following symlinks, validated on
    the *descriptor* (regular file, within the size cap), read with a bound,
    and the block points at a copy only this user can reach. A copy, not a
    ``data:`` URL: sessions keep storing a path instead of megabytes of base64.

    The permission gate judged the path *as text* before this ran. If the file
    actually opened sits in a credential store while the path that was asked
    for (``lexical``) does not look like one, a link was swapped in between
    (or a parent directory became a link): refuse instead of copying it.

    Raises:
        OSError / ValueError: the file vanished, is not a regular file, is a
            symlink now, or is over the cap.
        PermissionError: the opened file is in a protected location the
            requested path did not name.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Not a regular file: {path.name}")
        opened = _opened_path(handle.fileno(), path)
        if is_sensitive_path(opened) and not is_sensitive_path(
            lexical or path, resolve=False
        ):
            raise PermissionError(
                f"{path.name} leads into a protected location (a credential "
                "store). Pass its real path so the permission prompt shows it."
            )
        if info.st_size > MAX_ATTACHMENT_BYTES:
            raise ValueError("too large")
        data = handle.read(MAX_ATTACHMENT_BYTES + 1)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ValueError("too large")

    root = _cache_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _prune(root)
    folder = root / hashlib.sha256(data).hexdigest()[:32]
    folder.mkdir(exist_ok=True, mode=0o700)
    copy = folder / Path(path.name).name  # the original name, nothing else
    if not copy.exists():
        partial = copy.with_name(copy.name + ".part")
        partial.write_bytes(data)
        partial.chmod(0o600)
        os.replace(partial, copy)
    os.utime(folder)  # a medium still in use is not pruned
    return copy, len(data)


def _block_for(path: Path, suffix: str, name: str) -> MediaBlock:
    source = f"file://{path}"
    mime = _suffix_to_mime(suffix)
    if suffix in IMAGE_EXTS:
        return ImageBlock(source=source, media_type=mime)
    if suffix in AUDIO_EXTS:
        return AudioBlock(source=source, format=suffix[1:])
    if suffix in VIDEO_EXTS:
        return VideoBlock(source=source)
    return DocumentBlock(source=source, media_type=mime, filename=name)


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

    asked = Path(os.path.abspath(os.path.expanduser(path)))
    try:
        copy, size = _snapshot(p, asked)
    except PermissionError as exc:
        return str(exc)
    except ValueError as exc:
        if str(exc) == "too large":
            return (
                f"File too large (max {MAX_ATTACHMENT_BYTES / 1_048_576:.0f}MB): {path}"
            )
        return str(exc)
    except OSError as exc:
        return f"Cannot read {path}: {exc.strerror or exc}"

    return MediaToolResult(
        text=f"Viewing {need}: {p.name} ({size} bytes)",
        media=_block_for(copy, suffix, p.name),
    )


@tool(parallel_safe=True, inject=["model_provider"])
def view_media(path: str, *, model_provider: ModelProvider | None = None):
    """View a file's actual contents: an image (screenshot, diagram, photo),
    an audio clip, a video or a PDF. Only what the active model can read works;
    otherwise the result says so. Use read_file for text files."""
    return _view_media(path, model_provider)
