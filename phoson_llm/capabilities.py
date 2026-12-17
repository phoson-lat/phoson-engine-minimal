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

    def update(self, provider: str, models: dict[str, ModelCapabilities]) -> None:
        """Replace what a provider's catalog says (pinned entries survive)."""
        self._known = {k: v for k, v in self._known.items() if k[0] != provider}
        self._known.update({(provider, m): c for m, c in models.items()})

    def pin(self, provider: str, model: str, caps: ModelCapabilities) -> None:
        self._pinned[(provider, model)] = caps

    def get(self, provider: str, model: str) -> ModelCapabilities | None:
        key = (provider, model)
        return self._pinned.get(key) or self._known.get(key)

    def clear(self) -> None:
        self._known.clear()
        self._pinned.clear()


registry = CapabilityRegistry()


def lookup(provider: str, model: str) -> ModelCapabilities | None:
    """What ``model`` accepts on ``provider``; ``None`` when unknown."""
    return registry.get(provider, model)


def accepts_modality(provider: str, model: str, modality: str) -> bool | None:
    """Whether ``model`` reads ``modality``: ``True``/``False``, or ``None`` if unknown.

    Only OpenRouter enforces the registry, so every other provider is
    *unknown* here. OpenRouter parses files (PDFs) itself for models without
    native file input, so ``file`` is always accepted.
    """
    if modality in ("text", "file"):
        return True
    if provider != "openrouter":
        return None
    caps = lookup(provider, model)
    return None if caps is None else caps.accepts(modality)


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
