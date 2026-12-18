"""Which input modalities a model accepts.

The content blocks (``ImageBlock``, ``AudioBlock``, ``VideoBlock``,
``DocumentBlock``) say what a *message* can carry; this module says what a
*model* can read. Hosts use it to unlock attachments per model, and adapters
use it to degrade a block the model cannot read into a visible text note
instead of sending a request the provider will reject.

Sources, most to least specific:

- :func:`parse_openrouter_model` reads ``architecture.input_modalities`` from
  OpenRouter's public ``/models`` catalog, fetched and cached by
  :func:`refresh_openrouter_capabilities`.
- :func:`set_capabilities` lets a host (or the user's config) pin a model.

A model nobody has described is *unknown*, not text-only: :func:`lookup`
returns ``None`` and adapters keep sending every block, as they did before.
"""

import time
import asyncio
import logging
from typing import Final, Literal
from dataclasses import dataclass

logger = logging.getLogger(__name__)

type Modality = Literal["text", "image", "audio", "video", "file"]

#: Every input modality, in display order.
ALL_MODALITIES: Final[tuple[Modality, ...]] = (
    "text",
    "image",
    "audio",
    "video",
    "file",
)

OPENROUTER_MODELS_URL: Final = "https://openrouter.ai/api/v1/models"
_CATALOG_TTL_S: Final = 6 * 3600.0
_CATALOG_RETRY_S: Final = 300.0
_CATALOG_TIMEOUT_S: Final = 8.0


@dataclass(frozen=True)
class ModelCapabilities:
    """The input modalities one model accepts (``text`` is always included)."""

    input: frozenset[str]

    def accepts(self, modality: str) -> bool:
        return modality in self.input

    def ordered(self) -> list[str]:
        return [m for m in ALL_MODALITIES if m in self.input]


def _normalise(values: object) -> frozenset[str]:
    """Known modality names from a provider list; ``text`` is implied."""
    found = {"text"}
    if isinstance(values, (list, tuple)):
        found.update(
            v.strip().lower()
            for v in values
            if isinstance(v, str) and v.strip().lower() in ALL_MODALITIES
        )
    return frozenset(found)


def parse_openrouter_model(item: object) -> ModelCapabilities | None:
    """Capabilities from one OpenRouter ``/models`` entry, or ``None``.

    ``None`` means the entry does not say (no ``architecture`` block), which
    must stay distinct from "text only".
    """
    if not isinstance(item, dict):
        return None
    arch = item.get("architecture")
    if not isinstance(arch, dict) or "input_modalities" not in arch:
        return None
    return ModelCapabilities(_normalise(arch.get("input_modalities")))


def parse_openrouter_catalog(payload: object) -> dict[str, ModelCapabilities]:
    """``{model id: capabilities}`` for every described model in a catalog."""
    items = payload.get("data") if isinstance(payload, dict) else None
    out: dict[str, ModelCapabilities] = {}
    for item in items or []:
        caps = parse_openrouter_model(item)
        model_id = item.get("id") if isinstance(item, dict) else None
        if caps is not None and isinstance(model_id, str) and model_id:
            out[model_id] = caps
    return out


class CapabilityRegistry:
    """``(provider, model)`` → :class:`ModelCapabilities`."""

    def __init__(self) -> None:
        self._known: dict[tuple[str, str], ModelCapabilities] = {}
        self._pinned: dict[tuple[str, str], ModelCapabilities] = {}
        self._declared: dict[tuple[str, str], ModelCapabilities] = {}

    def update(self, provider: str, models: dict[str, ModelCapabilities]) -> None:
        """Replace what a provider's catalog says (pinned entries survive)."""
        self._known = {k: v for k, v in self._known.items() if k[0] != provider}
        self._known.update({(provider, m): c for m, c in models.items()})

    def pin(self, provider: str, model: str, caps: ModelCapabilities) -> None:
        self._pinned[(provider, model)] = caps

    def declare(self, provider: str, models: dict[str, ModelCapabilities]) -> None:
        """Replace what the user's configuration declares for a provider.

        A separate layer from :meth:`pin`: re-declaring drops entries the
        user has since removed from the file, without touching pins set by
        other callers or what the catalog says.
        """
        self._declared = {k: v for k, v in self._declared.items() if k[0] != provider}
        self._declared.update({(provider, m): c for m, c in models.items()})

    def get(self, provider: str, model: str) -> ModelCapabilities | None:
        key = (provider, model)
        return self._pinned.get(key) or self._declared.get(key) or self._known.get(key)

    def clear(self) -> None:
        self._known.clear()
        self._pinned.clear()
        self._declared.clear()


registry = CapabilityRegistry()


def lookup(provider: str, model: str) -> ModelCapabilities | None:
    """What ``model`` accepts on ``provider``; ``None`` when unknown."""
    return registry.get(provider, model)


def declare_capabilities(provider: str, models: dict[str, list[str]]) -> None:
    """Set what the user's configuration says each model of ``provider`` reads.

    Replaces the previous declarations for that provider, so a model whose
    entry was removed from the file stops being pinned.
    """
    registry.declare(
        provider, {m: ModelCapabilities(_normalise(v)) for m, v in models.items()}
    )


def has_media(messages: list) -> bool:
    """Whether any message carries a block that is not plain text or a tool call."""
    from phoson_llm.schemas import TextBlock, ToolUseBlock, ToolResultBlock

    plain = (TextBlock, ToolUseBlock, ToolResultBlock)
    return any(
        not isinstance(b, plain)
        for m in messages
        if not isinstance(m.content, str)
        for b in m.content
    )


def accepts_modality(provider: str, model: str, modality: str) -> bool | None:
    """Whether ``model`` reads ``modality``: ``True``/``False``, or ``None`` if unknown.

    The registry is enforced for every provider (see :func:`gate_messages`),
    but it only knows models something described: OpenRouter's catalog or a
    pin. OpenRouter parses files (PDFs) itself for models without native file
    input, so ``file`` is always accepted there.
    """
    if modality == "text":
        return True
    if modality == "file" and provider == "openrouter":
        return True
    caps = lookup(provider, model)
    return None if caps is None else caps.accepts(modality)


def display_name(source: str) -> str | None:
    """A short file name for a note; never an inline ``data:`` payload."""
    if source.startswith("data:"):
        return None
    name = source.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return name[:80] or None


def omission_note(kind: str, source: str = "") -> str:
    """The visible text that stands in for media a model cannot read."""
    name = display_name(source) if source else None
    what = f"{kind} ({name})" if name else kind
    return (
        f"[{what} from earlier in the conversation omitted: this model does "
        f"not accept {kind} input.]"
    )


def _kind_of(block: object) -> str | None:
    from phoson_llm.schemas import AudioBlock, ImageBlock, VideoBlock, DocumentBlock

    if isinstance(block, ImageBlock):
        return "image"
    if isinstance(block, AudioBlock):
        return "audio"
    if isinstance(block, VideoBlock):
        return "video"
    if isinstance(block, DocumentBlock):
        return "file"
    return None


def _readable_text(block: object) -> str | None:
    """A local text document as request-only text, or ``None`` if it cannot be.

    Adapters send some text documents as native file parts (Bedrock, remote
    URLs on OpenAI-compatible backends), so a model that rejects files must get
    the text itself, not a file part. Remote and binary documents stay
    ``None`` and become omission notes.
    """
    from phoson_llm.utils import (
        document_as_text,
        is_text_media_type,
        document_media_type,
    )

    source = str(getattr(block, "source", ""))
    if source.startswith(("http://", "https://")):
        return None
    if not is_text_media_type(document_media_type(block)):
        return None
    text = document_as_text(block)
    return None if text.startswith("[document attached") else text


def gate_messages(messages: list, provider: str, model: str) -> tuple[list, dict]:
    """Replace media ``model`` cannot read with text notes, without mutating.

    Returns ``(messages, omitted)``: the same list when nothing changes,
    otherwise a copy where only the affected messages are new objects, and
    ``omitted`` counts the replaced blocks by kind. The stored history is
    never rewritten, so switching back to a capable model restores the
    originals. Models the registry knows nothing about are left alone.
    """
    from dataclasses import replace

    from phoson_llm.schemas import TextBlock

    omitted: dict[str, int] = {}
    out: list = []
    for message in messages:
        content = message.content
        if isinstance(content, str):
            out.append(message)
            continue
        blocks: list = []
        changed = False
        for block in content:
            kind = _kind_of(block)
            if kind is None or accepts_modality(provider, model, kind) is not False:
                blocks.append(block)
                continue
            changed = True
            inline = _readable_text(block) if kind == "file" else None
            if inline is not None:
                # Nothing is lost: the file's text travels in the request.
                blocks.append(TextBlock(inline))
                continue
            blocks.append(TextBlock(omission_note(kind, getattr(block, "source", ""))))
            omitted[kind] = omitted.get(kind, 0) + 1
        out.append(replace(message, content=blocks) if changed else message)
    return (out if omitted else messages), omitted


def describe_omitted(omitted: dict) -> str:
    """``"3 image(s), 1 audio"`` for a :func:`gate_messages` count."""
    return ", ".join(f"{n} {kind}" for kind, n in omitted.items())


def set_capabilities(provider: str, model: str, input: list[str]) -> None:
    """Pin a model's input modalities (user config, tests, private gateways)."""
    registry.pin(provider, model, ModelCapabilities(_normalise(input)))


class _Fetch:
    fetched_at = 0.0
    failed_at = 0.0
    lock: asyncio.Lock | None = None


async def refresh_openrouter_capabilities(
    url: str = OPENROUTER_MODELS_URL, *, force: bool = False
) -> None:
    """Load OpenRouter's catalog into the registry (best effort, cached).

    Never raises: a missing catalog leaves models *unknown*, and adapters then
    send every block as they did before.
    """
    now = time.monotonic()
    if not force and (
        (_Fetch.fetched_at and now - _Fetch.fetched_at < _CATALOG_TTL_S)
        or (_Fetch.failed_at and now - _Fetch.failed_at < _CATALOG_RETRY_S)
    ):
        return
    if _Fetch.lock is None:
        _Fetch.lock = asyncio.Lock()
    async with _Fetch.lock:
        now = time.monotonic()
        if not force and (
            (_Fetch.fetched_at and now - _Fetch.fetched_at < _CATALOG_TTL_S)
            or (_Fetch.failed_at and now - _Fetch.failed_at < _CATALOG_RETRY_S)
        ):
            return
        try:
            import httpx

            async with asyncio.timeout(_CATALOG_TIMEOUT_S):
                async with httpx.AsyncClient(timeout=_CATALOG_TIMEOUT_S) as client:
                    response = await client.get(url)
                    response.raise_for_status()
                    caps = parse_openrouter_catalog(response.json())
        except Exception as exc:  # noqa: BLE001 - catalog is advisory only
            logger.debug("OpenRouter capability catalog unavailable: %s", exc)
            _Fetch.failed_at = now
            return
        if caps:
            registry.update("openrouter", caps)
            _Fetch.fetched_at, _Fetch.failed_at = now, 0.0
        else:
            _Fetch.failed_at = now
