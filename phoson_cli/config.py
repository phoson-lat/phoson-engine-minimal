"""
Configuration management for the Phoson CLI.

Handles loading settings from files and environment variables, and building
the LLM chat clients.
"""

import os
import re
import json
import math
import shutil
import logging
import tomllib
import tempfile
import warnings
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final
from pathlib import Path
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable

from phoson_llm.retry import with_retry
from phoson_llm.chats.base import BaseLLMChat

from .tool_history import DEFAULT_TOOL_DETAIL, is_valid_tool_detail

if TYPE_CHECKING:
    from .theme import Theme, ThemeRegistry

_LOG = logging.getLogger("phoson_cli.retry")

#: Adapter class name → defining submodule. Importing every adapter eagerly
#: pulled the ``openai`` and ``anthropic`` SDKs into *every* CLI process
#: (~1 s of startup); each is now imported only when its provider is built.
_CHAT_CLASS_MODULES: Final[dict[str, str]] = {
    "OpenAIChat": "phoson_llm.chats.openai",
    "AnthropicChat": "phoson_llm.chats.anthropic",
    "OllamaChat": "phoson_llm.chats.ollama",
    "OpenRouterChat": "phoson_llm.chats.openrouter",
    "NVIDIAChat": "phoson_llm.chats.nvidia",
    "GrokChat": "phoson_llm.chats.grok",
    "GroqChat": "phoson_llm.chats.groq",
    "DeepSeekChat": "phoson_llm.chats.deepseek",
    "AlibabaChat": "phoson_llm.chats.alibaba",
    "TogetherChat": "phoson_llm.chats.together",
    "CheaperInferenceChat": "phoson_llm.chats.cheaperinference",
    "PerplexityChat": "phoson_llm.chats.perplexity",
    "LMStudioChat": "phoson_llm.chats.lmstudio",
    "VLLMChat": "phoson_llm.chats.vllm",
    "AzureChat": "phoson_llm.chats.azure",
    "GeminiChat": "phoson_llm.chats.gemini",
    "MistralChat": "phoson_llm.chats.mistral",
    "BedrockChat": "phoson_llm.chats.bedrock",
    "FireworksChat": "phoson_llm.chats.fireworks",
    "CohereChat": "phoson_llm.chats.cohere",
    "OmniRouteChat": "phoson_llm.chats.omniroute",
    "OpenCodeChat": "phoson_llm.chats.opencode",
    "ChatGPTChat": "phoson_llm.chats.chatgpt",
    "CodeAssistChat": "phoson_llm.chats.code_assist",
}


def _chat_class(name: str) -> Callable[..., BaseLLMChat]:
    """Import and return a provider adapter class on first use.

    Annotated as a generic callable (not ``type[BaseLLMChat]``) because each
    adapter declares its own constructor signature — model, keys and base URL
    differ per provider — so binding to the abstract base's ``__init__`` would
    reject every real call.
    """
    from importlib import import_module

    return getattr(import_module(_CHAT_CLASS_MODULES[name]), name)


class PhosonConfigError(Exception):
    """Raised when the Phoson configuration file is malformed or invalid."""


#: Providers that work without any API key (local runtimes / cloud IAM).
#: Single source of truth for the "configured?" checks in the CLI entry
#: point and in :func:`has_configured_provider`.
NO_CREDENTIAL_PROVIDERS: frozenset[str] = frozenset(
    {"ollama", "bedrock", "aws", "vllm", "lmstudio", "omniroute"}
)


@dataclass
class PhosonConfig:
    """Application configuration."""

    model: str = "qwen/qwen3.6-plus"
    subagent_model: str | None = "google/gemini-3.1-flash-lite-preview"
    reasoning_effort: str | None = None
    show_reasoning: bool = True
    # Tool-call detail level in the transcript: "full" (cards with diffs /
    # output), "headers" (one line per call) or "summary" (each run of
    # consecutive calls folds into "N tools used"). Cycled with /details;
    # persisted as ``tool_detail`` (env PHOSON_TOOL_DETAIL).
    tool_detail: str = DEFAULT_TOOL_DETAIL
    # Reasoning sandwich (#145): per-phase reasoning-effort scheduling.
    # ``reasoning_sandwich`` gates the feature (default ``False`` = off, so
    # behaviour is unchanged unless opted in).  When on, the agent derives the
    # effort per iteration from ``reasoning_effort_profile`` (planning /
    # execution / verification); a user's explicit ``reasoning_effort``
    # override always wins over the profile.  Set via config.toml
    # (``reasoning_sandwich`` / ``reasoning_effort_profile``) or the
    # PHOSON_REASONING_SANDWICH env var.
    reasoning_sandwich: bool = False
    reasoning_effort_profile: dict[str, str] | None = None
    # Whether to re-send captured assistant reasoning to the model on later
    # turns (#134). Tri-state: ``None`` (default) lets the adapter decide —
    # OpenAI-compatible reasoning models emit ``reasoning_content``, Anthropic
    # emits signed ``thinking`` blocks, adapters without a reasoning channel
    # ignore it. ``True`` forces emission where supported; ``False`` never
    # emits. Set via ``preserve_thinking`` in config.toml or the
    # PHOSON_PRESERVE_THINKING env var.
    preserve_thinking: bool | None = None
    provider: str = "openrouter"
    # ``None`` preserves legacy credentials-imply-enabled behavior. Once the
    # setup wizard writes an explicit list, credentials can remain stored while
    # their providers are disabled.
    enabled_providers: list[str] | None = None
    openrouter_api_key: str | None = None
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    ollama_base_url: str | None = None
    nvidia_api_key: str | None = None
    xai_api_key: str | None = None
    groq_api_key: str | None = None
    deepseek_api_key: str | None = None
    alibaba_api_key: str | None = None
    together_api_key: str | None = None
    cheaperinference_api_key: str | None = None
    perplexity_api_key: str | None = None
    azure_openai_endpoint: str | None = None
    azure_openai_api_key: str | None = None
    azure_openai_deployment: str | None = None
    gemini_api_key: str | None = None
    mistral_api_key: str | None = None
    fireworks_api_key: str | None = None
    cohere_api_key: str | None = None
    omniroute_api_key: str | None = None
    omniroute_base_url: str | None = None
    opencode_api_key: str | None = None
    opencode_base_url: str | None = None
    vllm_base_url: str | None = None
    vllm_api_key: str | None = None
    lmstudio_base_url: str | None = None
    sessions_dir: Path = Path("~/.phoson/sessions/").expanduser()
    max_iterations: int = 50
    safe_mode: bool = False
    # YOLO mode: the permission gate never asks — every ``ask`` runs without
    # a prompt (``deny`` rules still block) and bash ``safe_mode`` is
    # skipped. Read from ``yolo`` in config.toml / PHOSON_YOLO or set by
    # ``--yolo``; toggled live with Shift+Tab or ``/yolo``. Deliberately not
    # a managed key of ``save_config``: a live toggle is never written back,
    # only a value the user put in the file persists.
    yolo: bool = False
    theme: str = "system"
    # One-run CLI provenance. Not loaded from or saved to config.toml.
    cli_theme: str | None = field(default=None, repr=False)
    subagent_max_parallel: int = 4
    subagent_timeout_seconds: float = 300.0
    # ── Wall-clock budget for non-interactive runs (#141 / H-7) ──────────
    # One-shot / stdin-piped runs have no Esc to escape a hang, so they get
    # a hard wall-clock cap at the *run* level (not the per-tool timeout,
    # which I-127 deliberately left uncapped for interactive use). Default
    # 600s; ``0`` disables the budget (unlimited) for those who want it.
    # Interactive mode ignores this entirely — Esc remains the escape.
    run_budget_seconds: float = 600.0
    # ── Output-token cap per LLM call ────────────────────────────────────
    # ``max_tokens`` sent with every main-agent request. ``0`` keeps the
    # library default (32768). Reasoning models can spend that whole budget
    # thinking on a hard step; raise it when the model and provider allow
    # (the model's own limit and the context window still apply).
    max_output_tokens: int = 0
    # ── Doom-loop detection (#142) ──────────────────────────────────────
    # The DoomLoopMiddleware counts how many times in a row the *same*
    # tool call (name + normalized args) fails. After ``loop_detect_n``
    # consecutive identical failures it acts: "inject" (default) appends
    # a "[⚠ doom-loop]" observation to the result so the model changes
    # approach; "abort" refuses the next identical call. ``0`` disables
    # detection entirely (the middleware is not built).
    loop_detect_n: int = 3
    loop_detect_mode: str = "inject"
    # ── LLM retry on transient provider errors (#177 / F-12) ─────────────
    # A 429/529 (rate limit / overload) or a dropped connection *before the
    # first token* used to kill the whole turn. The chat built by
    # :func:`build_chat` is wrapped in ``RetryingChat`` which re-attempts
    # transient failures with exponential backoff + jitter, but **only while
    # no token has been emitted** (a committed stream is never re-run, so
    # output is never duplicated). ``llm_max_attempts`` is the total number
    # of tries (3 = initial + 2 retries); ``1`` disables retries entirely.
    # Delay/backoff are fixed (1s, ×2, capped at 30s) — see ``build_chat``.
    llm_max_attempts: int = 3
    # ── Completion notification (#167) ──────────────────────────────────
    # Cue the terminal when a run finishes, so a backgrounded window gets
    # attention: "bell" (BEL), "desktop" (OSC 9/777 desktop notification +
    # BEL fallback), or "off". Default "off" — preserves the historical
    # silent behaviour; a ringing bell on every (often frequent) coding
    # turn would be intrusive, so the user opts in via `/notify bell`
    # (or `desktop`), `notify_on_completion` in config.toml, or the
    # PHOSON_NOTIFY_ON_COMPLETION env var. TTY-gated so piped/script output
    # is never polluted.
    notify_on_completion: str = "off"
    # ── CLI warning notices ─────────────────────────────────────────────
    # Master switch for the I-112 warning channel: internal soft-fail
    # warnings (context-window / model-listing fallbacks, invalid config
    # values) surface as a styled notice. Set to ``False`` to silence them
    # without losing Python's normal warning handling elsewhere. Toggle at
    # runtime with ``/warnings off``; persisted via ``show_warnings`` in
    # config.toml or the PHOSON_SHOW_WARNINGS env var.
    show_warnings: bool = True
    # Full-screen TUI: click-drag over the chat selects text in-app and
    # copies it on release. ``False`` leaves drags alone (the terminal's own
    # Shift+drag selection keeps working either way). ``mouse_selection`` in
    # config.toml or the PHOSON_MOUSE_SELECTION env var.
    mouse_selection: bool = True
    enable_mcp: bool = False
    mcp_config_file: Path = Path("~/.phoson/mcps.json").expanduser()
    tool_budget_tokens: int = 8000
    # Code mode: a ``run_code`` tool whose Python scripts call the other
    # tools as functions (each call still permission-gated) and return only
    # what they print. Off by default. ``code_mode_sandbox`` is "auto"
    # (macOS sandbox-exec / Linux bwrap when available), "required" or
    # "off"; ``code_mode_timeout`` is the default script time limit (time
    # inside tool calls does not count).
    code_mode: bool = False
    code_mode_sandbox: str = "auto"
    code_mode_timeout: float = 120.0
    # Official monitor plugin (I-126): background watchers that wake the
    # agent. Off by default because it runs long-lived tasks; state lives
    # in monitors_data_dir.
    enable_monitors: bool = False
    monitors_data_dir: Path = Path("~/.phoson/monitors/").expanduser()
    # Official background-jobs plugin (#217): one-shot detached commands that
    # wake the agent on completion. Off by default; state lives in
    # bgjobs_data_dir.
    enable_bgjobs: bool = False
    bgjobs_data_dir: Path = Path("~/.phoson/bgjobs/").expanduser()
    # Named peer agents: ``--name <agent>`` (or ``peer_name``) makes this CLI
    # window a named agent on ``peer_team`` that other windows can message
    # (peer_ask / peer_send). Empty name = feature off. State is shared under
    # peers_data_dir; peers_max_hops bounds agent-to-agent forwarding.
    peer_name: str = ""
    peer_team: str = "default"
    # Runtime surface hosting the session: "cli" (default) or "desktop".
    surface: str = "cli"
    # OpenUI component catalog sent by the desktop client (session.new/open);
    # None = use the built-in list. Only read when surface == "desktop".
    openui_catalog: str | None = None
    peers_data_dir: Path = Path("~/.phoson/peers/").expanduser()
    peers_max_hops: int = 4
    # Official SSH plugin (#169): run commands and move files on remote hosts
    # over SSH. Off by default — it can mutate remote infrastructure and the
    # `asyncssh` transport ships as the optional `[ssh]` extra. Host aliases
    # come from ~/.ssh/config plus any explicit plugin `hosts` config.
    # Verification is always strict against ssh_known_hosts.
    enable_ssh: bool = False
    ssh_known_hosts: Path = Path("~/.ssh/known_hosts").expanduser()
    ssh_command_timeout: float = 60.0
    # Official Computer Use plugin (#223): screenshot + mouse/keyboard control
    # of the local desktop. Off by default — it operates the *real* desktop and
    # needs optional capture/input dependencies (the `[computeruse]` extra).
    # `computeruse_backend` is one of "auto", "x11", "wayland", "macos",
    # "windows", "fake".
    enable_computeruse: bool = False
    computeruse_backend: str = "auto"
    # When true, computer-use input tools publish destructive risk hints so the
    # permission gate resolves them to `ask` (fails closed in one-shot mode).
    # Default false: computer use never prompts.
    computeruse_require_confirmation: bool = False
    # Official OTel tracing plugin (issue #140): per-run span tree
    # (run → step → llm_call/tool_call) exported to a local JSON trace
    # file by default. Off by default — tracing must be opt-in because
    # it writes a file on every run; enable via `enable_otel = true` in
    # config.toml, the PHOSON_ENABLE_OTEL env var, or a `[plugins]` spec.
    enable_otel: bool = False
    otel_service_name: str = "phoson"
    otel_file_path: Path = Path(".phoson/trace.json")
    otel_endpoint: str = ""
    # Official Swarm plugin (#232): orchestrate a group of specialized,
    # concurrently-running sub-agents with roles, a shared blackboard and
    # star/mesh/pipeline topologies. Off by default — it spawns multiple LLM
    # runs, so cost control (swarm_max_agents / token caps) is built in.
    enable_swarm: bool = False
    swarm_max_agents: int = 5
    swarm_max_tokens_per_agent: int = 4096
    swarm_max_tokens_total: int = 32768
    swarm_default_topology: str = "star"
    # Official Questions plugin (#<pending>): an AskUserQuestion-style tool that
    # lets the agent ask the user one to four multiple-choice questions in one
    # interaction, with an "Other" free-text fallback. Opt-in because it adds a
    # tool to every turn's schema; harmless (returns "unavailable") in
    # non-interactive hosts.
    enable_questions: bool = False
    questions_title: str = "Questions"
    # LLM permission guardian (#227 phase 3): an opt-in classifier that
    # reviews ``ask``-level tool calls before a human is bothered. Off by
    # default — it costs one extra model call per ambiguous action. The
    # guardian is shown only the user's request and the proposed action,
    # never the assistant's own messages (so it cannot be rationalised).
    # ``..._auto_allow`` lets an ALLOW verdict skip the human prompt for an
    # ``ask`` call; it is off by default so the guardian can only *deny*.
    permission_classifier: bool = False
    permission_classifier_model: str = ""
    permission_classifier_auto_allow: bool = False
    permission_classifier_timeout_s: float = 8.0
    # LLM session titles (#55 follow-up): name a new session with a short
    # model-generated title instead of only the truncated first message. On
    # by default — it is one cheap, tool-free call per session, and the
    # heuristic title is kept as an instant fallback while the user's
    # ``/title`` always wins. ``title_model`` empty falls back to
    # ``subagent_model`` (a cheap flash model) and then to the active model.
    llm_titles: bool = True
    title_model: str = ""
    # Background and rarely on the critical path, so generous: a reasoning
    # active model can take ~20s to answer even a tiny prompt (and the caller
    # must not mistake "slow" for "broken").
    title_timeout_s: float = 30.0
    # Third-party engine/CLI plugin specifications. They use the same
    # string/dict forms accepted by AgentEngine and are loaded in addition to
    # the optional MCP plugin. Config-file entries are data only; direct Plugin
    # instances remain an API-only AgentEngine feature.
    plugins: list[str | dict[str, Any]] = field(default_factory=list)
    # F-38: plugins that were *disabled* (spec removed from ``plugins``).
    # Keeping the spec here means ``plugin list`` can show the disabled state
    # and ``enable`` can restore a plugin it disabled — including ``path:``
    # specs, which have no entry-point name to re-derive from.
    disabled_plugins: list[str | dict[str, Any]] = field(default_factory=list)
    # Input-history file for the front ends. Not a persisted setting (not
    # loaded from / saved to config.toml) — overridable per run, mainly so
    # tests can point it at a temp file instead of the user's real history.
    history_file: Path = Path("~/.phoson/history.txt").expanduser()
    # ── Context management (IMPROVEMENTS.md E1) ─────────────────────────
    # Automatic compaction mode: "balanced" (default), "aggressive"
    # (compacts earlier and keeps a shorter tail) or "off" (never
    # auto-compact; manual /compact still works).
    compact_mode: str = "balanced"
    # Fraction of the context window that triggers automatic compaction.
    # "aggressive" mode tightens this to 0.65; an explicit value wins.
    compact_threshold: float = 0.80
    # How many recent messages survive a compaction untouched.
    compact_min_keep_messages: int = 4
    # Offload large tool outputs to disk (head/tail + path in context).
    offload_tool_outputs: bool = True
    offload_max_chars: int = 24_000
    offload_head_chars: int = 1_500
    offload_tail_chars: int = 500
    # Offload retention (F-51): TTL in days for files under compacted_dir
    # (0 = no age-based cleanup) and total size quota in MB (0 = no
    # quota). The middleware enforces both via RetentionPolicy, deleting
    # the oldest files first, checked every 50 offloads.
    offload_ttl_days: int = 7
    offload_max_mb: int = 500
    # Where offloaded tool outputs live.
    compacted_dir: Path = Path("~/.phoson/compacted/").expanduser()
    # ── Customizable key bindings (IMPROVEMENTS.md E6) ───────────────────
    # User remaps for the full-screen TUI, as ``{action: [sequences]}``
    # (e.g. ``"toggle_reasoning": ["c-x"]``), loaded from the ``[keys]``
    # section of config.toml by :func:`load_key_bindings`. ``None`` =
    # built-in defaults. The file section is user-managed (like
    # permissions.json): save_config never writes it, so a stale value
    # can never override a hand-edited [keys] table.
    key_bindings: dict[str, list[str]] | None = None
    # Immutable load-time provenance. ``replace(config)`` carries these maps
    # into setup copies, while direct constructors have no env-derived values.
    _secret_sources: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}), repr=False, compare=False
    )
    _provider_source: str = field(default="explicit", repr=False, compare=False)
    _persisted_provider: str = field(default="openrouter", repr=False, compare=False)
    _persisted_model: str = field(
        default="qwen/qwen3.6-plus", repr=False, compare=False
    )
    # Startup theme resolution (``__main__._prepare_cli_theme`` and
    # ``theme.resolve_runtime_theme``): the registry/theme picked before a
    # front end exists, and whether a ``--theme`` value is deferred until the
    # plugin themes have loaded. Runtime-only — never persisted.
    _startup_theme: "Theme | None" = field(default=None, repr=False, compare=False)
    _startup_theme_registry: "ThemeRegistry | None" = field(
        default=None, repr=False, compare=False
    )
    _cli_theme_deferred: bool = field(default=False, repr=False, compare=False)

    @property
    def secret_sources(self) -> Mapping[str, str]:
        """Read-only load source (env/file/default) for every secret field."""
        return self._secret_sources

    def mark_provider_explicit(self) -> None:
        """Mark the current provider as a deliberate persistent selection."""
        self._provider_source = "explicit"
        self._persisted_provider = self.provider


def _parse_bool(value: str | None, default: bool) -> bool:
    """Parse string to boolean (env path; warns + falls back on bad input)."""
    if value is None:
        return default
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    warnings.warn(
        f"Ignoring invalid boolean value {value!r}; using default {default}.",
        UserWarning,
        stacklevel=2,
    )
    return default


#: Valid values for ``compact_mode`` (IMPROVEMENTS.md E1). "aggressive"
#: tightens the auto-compact threshold (0.65) and the kept tail (2) so
#: long sessions stay cheap; "off" disables automatic compaction.
COMPACT_MODES: Final[tuple[str, ...]] = ("balanced", "aggressive", "off")

#: (threshold, min_keep_messages) applied when the user picks a mode and
#: has not set the knobs explicitly. An explicit file/env value always
#: wins over the mode preset.
COMPACT_MODE_PRESETS: Final[dict[str, tuple[float, int]]] = {
    "balanced": (0.80, 4),
    "aggressive": (0.65, 2),
    "off": (0.80, 4),
}


def _parse_int(value: str | None, default: int, *, env_var: str = "") -> int:
    """Parse string to integer, warning on malformed input."""
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        source = f" (from {env_var})" if env_var else ""
        warnings.warn(
            f"Ignoring invalid integer value {value!r}{source};"
            f" using default {default}.",
            UserWarning,
            stacklevel=2,
        )
        return default


def _load_file_defaults(config_path: Path) -> dict[str, Any]:
    """Load defaults from the config TOML file.

    Raises:
        PhosonConfigError: If the file exists but contains invalid TOML.
    """
    try:
        if not config_path.exists():
            return {}
        with config_path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise PhosonConfigError(
            f"Malformed configuration file {config_path}: {exc}"
        ) from exc
    except OSError as exc:
        raise PhosonConfigError(
            f"Could not read configuration file {config_path}: {exc}"
        ) from exc
    defaults = raw.get("defaults", {})
    return defaults if isinstance(defaults, dict) else {}


# ── Per-type resolution helpers (env → file → default) ───────────────────────


def _resolve_str(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
    default: str,
) -> str:
    return str(os.environ.get(env_var) or fd.get(file_key) or default)


def _resolve_optional_str(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
    default: str | None,
) -> str | None:
    value = os.environ.get(env_var) or fd.get(file_key) or default
    return str(value) if value else None


def _resolve_bool(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
    default: bool,
) -> bool:
    if env_var in os.environ:
        return _parse_bool(os.environ[env_var], default)
    if file_key in fd:
        return _parse_bool_file(fd[file_key], default, file_key)
    return default


def _parse_bool_file(value: Any, default: bool, file_key: str) -> bool:
    """Parse a ``[defaults]`` boolean (F-36): ``bool("false")`` must be False.

    Real booleans pass through; strings are case-insensitive
    true/false/1/0/yes/no/on/off. Anything else is a config typo, so it
    raises :class:`PhosonConfigError` (named, with the key) rather than
    silently treating a truthy string as enabled.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return value == 1
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    raise PhosonConfigError(
        f"[defaults].{file_key} must be a boolean (true/false, 1/0, yes/no), "
        f"got {value!r}"
    )


def _resolve_optional_bool(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
) -> bool | None:
    """Resolve a tri-state boolean: ``True`` / ``False`` / ``None`` (#134).

    Unlike :func:`_resolve_bool`, which always falls back to a concrete
    default, this returns ``None`` when neither the environment nor the
    config file sets the value — letting the adapter decide (e.g. whether to
    re-send captured reasoning). A malformed value still raises, so a typo
    never silently flips a tri-state setting.
    """
    if env_var in os.environ:
        return _parse_bool(os.environ[env_var], default=False)
    if file_key in fd:
        return _parse_bool_file(fd[file_key], default=False, file_key=file_key)
    return None


def _resolve_effort_profile(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
) -> dict[str, str] | None:
    """Resolve the per-phase reasoning-effort profile (#145).

    Returns a ``{phase: effort}`` mapping, or ``None`` when neither the
    environment nor the config file sets the value (the caller then uses the
    default profile).  The config file value is a TOML table::

        [reasoning_effort_profile]
        planning = "high"
        execution = "low"
        verification = "high"

    The environment variable is a JSON object of the same shape (so it can be
    expressed on a single shell line).  Only the three known phases are
    kept; unknown keys are dropped rather than raising, so a partially filled
    profile degrades to "no effort for that phase" instead of breaking startup.
    """
    raw: Any = None
    if env_var in os.environ:
        try:
            raw = json.loads(os.environ[env_var])
        except json.JSONDecodeError as exc:
            raise PhosonConfigError(
                f"{env_var} must be a valid JSON object: {exc.msg}"
            ) from exc
    elif file_key in fd:
        raw = fd[file_key]

    if raw is None:
        return None
    if not isinstance(raw, dict):
        source = env_var if env_var in os.environ else f"[defaults].{file_key}"
        raise PhosonConfigError(f"{source} must be an object of phase-to-effort values")

    from phoson_llm.schemas import REASONING_EFFORTS  # noqa: PLC0415
    from phoson_agent.reasoning_effort import _PHASES  # noqa: PLC0415

    invalid_phases = set(raw) - set(_PHASES)
    if invalid_phases:
        source = env_var if env_var in os.environ else f"[defaults].{file_key}"
        phase_names = ", ".join(sorted(map(str, invalid_phases)))
        raise PhosonConfigError(f"{source} has unknown phases: {phase_names}")
    for phase, effort in raw.items():
        if not isinstance(effort, str) or effort not in REASONING_EFFORTS:
            source = env_var if env_var in os.environ else f"[defaults].{file_key}"
            raise PhosonConfigError(
                f"{source}.{phase} must be one of {', '.join(REASONING_EFFORTS)}"
            )

    return {str(phase): effort for phase, effort in raw.items()}


#: Providers whose service no longer exists, with the reason shown to users
#: who still have one configured.
RETIRED_PROVIDERS: Final[dict[str, str]] = {
    "github": "GitHub Models was retired by GitHub on 2026-07-30.",
}

_PROVIDER_ALIASES: Final[dict[str, str]] = {
    "aws": "bedrock",
    "dashscope": "alibaba",
    "cheaper-inference": "cheaperinference",
    "cheaper_inference": "cheaperinference",
    "google": "gemini",
    "grok": "xai",
    "codex": "chatgpt",
    "openai-codex": "chatgpt",
    "openai_codex": "chatgpt",
    "code-assist": "google-code-assist",
    "code_assist": "google-code-assist",
    "codeassist": "google-code-assist",
    "gemini-code-assist": "google-code-assist",
    "gca": "google-code-assist",
}
_CANONICAL_PROVIDERS: Final[frozenset[str]] = frozenset(
    {
        "alibaba",
        "anthropic",
        "azure",
        "bedrock",
        "chatgpt",
        "cohere",
        "deepseek",
        "fireworks",
        "gemini",
        # Retired (see RETIRED_PROVIDERS): still accepted so an existing
        # config loads and build_chat can explain, instead of failing startup.
        "github",
        "google-code-assist",
        "groq",
        "lmstudio",
        "mistral",
        "nvidia",
        "ollama",
        "omniroute",
        "opencode",
        "openai",
        "openrouter",
        "perplexity",
        "together",
        "cheaperinference",
        "vllm",
        "xai",
    }
)


def _canonical_provider(value: str, *, source: str) -> str:
    name = value.strip().lower()
    canonical = _PROVIDER_ALIASES.get(name, name)
    if not name or canonical not in _CANONICAL_PROVIDERS:
        raise PhosonConfigError(f"{source} contains unknown provider {value!r}")
    return canonical


def _provider_name(value: str) -> str:
    """Fold a provider alias to its canonical name (unknown names pass through).

    Unlike :func:`_canonical_provider` this never raises, so callers that merely
    branch on the provider id (adapter building, credential checks) keep their
    existing error behaviour. Keep :data:`_PROVIDER_ALIASES` in sync with
    ``phoson_cli.models.PROVIDER_ALIASES`` (``test_models_file`` guards both).
    """
    name = value.strip().lower()
    return _PROVIDER_ALIASES.get(name, name)


def canonicalize_enabled_providers(
    providers: list[str],
    *,
    active_provider: str,
    allow_transient_active: bool = False,
) -> list[str]:
    """Validate explicit provider state and normalize aliases."""
    canonical = list(
        dict.fromkeys(
            _canonical_provider(provider, source="enabled_providers")
            for provider in providers
        )
    )
    if not canonical:
        raise PhosonConfigError("enabled_providers must contain at least one provider")
    active = _canonical_provider(active_provider, source="active provider")
    if not allow_transient_active and active not in canonical:
        raise PhosonConfigError(
            f"active provider {active_provider!r} is not enabled in enabled_providers"
        )
    return canonical


def _resolve_enabled_providers(
    fd: dict[str, Any], *, active_provider: str, provider_source: str
) -> list[str] | None:
    """Load and canonicalize persisted provider enablement."""
    if "enabled_providers" not in fd:
        return None
    raw = fd["enabled_providers"]
    if isinstance(raw, str):
        values = [part.strip().lower() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        values = [item.strip().lower() for item in raw if item.strip()]
    else:
        raise PhosonConfigError(
            "[defaults].enabled_providers must be a comma-separated string "
            "or an array of provider names"
        )
    return canonicalize_enabled_providers(
        values,
        active_provider=active_provider,
        allow_transient_active=provider_source == "env",
    )


def _resolve_int(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
    default: int,
) -> int:
    if env_var in os.environ:
        return _parse_int(os.environ[env_var], default, env_var=env_var)
    value = fd.get(file_key, default)
    if isinstance(value, bool):
        raise PhosonConfigError(
            f"[defaults].{file_key} must be an integer, got {value!r}"
        )
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise PhosonConfigError(
            f"[defaults].{file_key} must be an integer, got {value!r}"
        )
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise PhosonConfigError(f"[defaults].{file_key} must be an integer, got {value!r}")


def _validate_plugin_specs(value: Any, key: str) -> list[str | dict[str, Any]]:
    """Validate a list of plugin specs read from a ``[defaults]`` key.

    Plugin configuration intentionally has no environment-variable override:
    TOML is needed for structured per-plugin configuration, and accepting a
    free-form serialized list from an environment variable would be ambiguous
    and hard to audit.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise PhosonConfigError(f"[defaults].{key} must be an array of plugin specs")

    specs: list[str | dict[str, Any]] = []
    for index, spec in enumerate(value):
        if isinstance(spec, str):
            if not spec.strip():
                raise PhosonConfigError(
                    f"[defaults].{key}[{index}] must not be an empty string"
                )
            specs.append(spec)
            continue
        if not isinstance(spec, dict):
            raise PhosonConfigError(
                f"[defaults].{key}[{index}] must be a string or inline table"
            )
        name = spec.get("name")
        if not isinstance(name, str) or not name.strip():
            raise PhosonConfigError(
                f"[defaults].{key}[{index}] inline table requires a string 'name'"
            )
        plugin_config = spec.get("config", {})
        if not isinstance(plugin_config, dict):
            raise PhosonConfigError(
                f"[defaults].{key}[{index}].config must be an inline table"
            )
        if set(spec) - {"name", "config"}:
            raise PhosonConfigError(
                f"[defaults].{key}[{index}] supports only 'name' and 'config'"
            )
        specs.append({"name": name, "config": plugin_config})
    return specs


def _resolve_plugins(fd: dict[str, Any]) -> list[str | dict[str, Any]]:
    return _validate_plugin_specs(fd.get("plugins", []), "plugins")


def _resolve_float(
    env_var: str,
    file_key: str,
    fd: dict[str, Any],
    default: float,
) -> float:
    if env_var in os.environ:
        try:
            return float(os.environ[env_var])
        except ValueError:
            warnings.warn(
                f"Ignoring invalid float value {os.environ[env_var]!r} "
                f"(from {env_var}); using default {default}.",
                UserWarning,
                stacklevel=2,
            )
            return default
    value = fd.get(file_key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PhosonConfigError(
            f"[defaults].{file_key} must be a number, got {value!r}"
        )
    return float(value)


def has_persisted_theme(config_path: Path | None = None) -> bool:
    """True when the user explicitly set a theme (IMPROVEMENTS.md E4).

    Checks the ``PHOSON_THEME`` env var and the ``theme`` key in the
    config file's ``[defaults]`` section. The built-in default (``dark``)
    does not count — first-run users get no config.toml at all, which is
    exactly when the light/dark suggestion should fire.
    """
    if os.environ.get("PHOSON_THEME", "").strip():
        return True
    path = config_path or Path("~/.phoson/config.toml").expanduser()
    try:
        fd = _load_file_defaults(path)
    except PhosonConfigError:
        return False
    return bool(str(fd.get("theme", "")).strip())


# ── Key bindings (IMPROVEMENTS.md E6) ────────────────────────────────────────


class PhosonKeyBindingsError(PhosonConfigError):
    """Raised when the ``[keys]`` config section cannot be used.

    The message is user-facing (``main()`` prints it and exits cleanly) —
    unlike a generic TOML syntax error, an unparseable *sequence* or an
    unknown *action* is almost always a typo the user should fix, not a
    signal to start with the built-in defaults and never complain.
    """


#: Actions the full-screen TUI exposes to remapping. The single source of
#: truth for the built-in key map lives in
#: :data:`phoson_cli.fullscreen.keys.DEFAULT_KEY_BINDINGS` (the values are
#: prompt_toolkit key sequences, e.g. ``"c-t"``); this tuple is the *names*
#: users may address from ``[keys]`` in config.toml.
KNOWN_KEY_ACTIONS: Final[tuple[str, ...]] = (
    "submit",
    "newline",
    "page_up",
    "page_down",
    "line_up",
    "line_down",
    "scroll_home",
    "scroll_end",
    "clear",
    "toggle_reasoning",
    "cycle_reasoning_effort",
    "ctrl_d",
    "paste_image",
    "escape",
    "undo_jump",
    "toggle_permission_mode",
    "command_palette",
    "dictate",
    "background",
    "exit",
    "interrupt",
)


def _parse_key_sequence(value: Any, *, action: str) -> list[str]:
    """Parse one ``[keys]`` value into prompt_toolkit key sequences.

    Accepts either a single sequence (``toggle_reasoning = "c-x"``) or a
    list of them (``line_up = ["s-up", "c-up"]`` — same precedence order
    as the built-in defaults). A *sequence* may itself be a chord of
    several keys, space-separated (``"c-x c-e"``). ``""`` means
    "unbound" (the action is disabled).

    Raises:
        PhosonKeyBindingsError: On the wrong type, an empty list, or a
            sequence that prompt_toolkit cannot parse (e.g. ``"ctrl+shift"``).
    """
    if isinstance(value, str):
        raw_values: list[Any] = [value]
    elif isinstance(value, list):
        raw_values = list(value)
    else:
        raise PhosonKeyBindingsError(
            f"Invalid key binding for action {action!r}: expected a string"
            f' (e.g. "c-x") or a list of them, got {type(value).__name__}.'
        )
    if not raw_values:
        raise PhosonKeyBindingsError(
            f"Invalid key binding for action {action!r}:"
            ' an empty list unbinds nothing — use "" instead.'
        )

    from prompt_toolkit.key_binding.key_bindings import _parse_key

    sequences: list[str] = []
    for raw in raw_values:
        if not isinstance(raw, str):
            raise PhosonKeyBindingsError(
                f"Invalid key binding for action {action!r}:"
                f" sequence entries must be strings, got {type(raw).__name__}."
            )
        sequence = raw.strip()
        if not sequence:
            continue  # "" = deliberately unbound
        for part in sequence.split():
            try:
                _parse_key(part)
            except (ValueError, TypeError) as exc:
                raise PhosonKeyBindingsError(
                    f"Invalid key sequence {sequence!r} for action {action!r}: {exc}"
                ) from exc
        sequences.append(" ".join(sequence.split()))
    return sequences


def load_key_bindings(config_path: Path | None = None) -> dict[str, list[str]]:
    """Load the ``[keys]`` section of config.toml (IMPROVEMENTS.md E6).

    Returns ``{action: [sequences...]}`` — the same shape
    :func:`~phoson_cli.fullscreen.keys.build_key_bindings` consumes.

    Returns an empty dict when the section is absent (built-in defaults
    apply). Raises :class:`PhosonKeyBindingsError` when the section is
    present but unusable: an unknown action, a wrong value type, or a
    sequence prompt_toolkit cannot parse. (A *malformed TOML file* raises
    :class:`PhosonConfigError` from :func:`load_config` before this is
    even called.)
    """
    path = config_path or Path("~/.phoson/config.toml").expanduser()
    try:
        if not path.exists():
            return {}
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise PhosonConfigError(f"Malformed configuration file {path}: {exc}") from exc
    except OSError as exc:
        raise PhosonConfigError(
            f"Could not read configuration file {path}: {exc}"
        ) from exc

    keys_section = raw.get("keys")
    if keys_section is None:
        return {}
    if not isinstance(keys_section, dict):
        raise PhosonKeyBindingsError(
            f"Malformed configuration file {path}:"
            " [keys] must be a table of action = key-sequence pairs."
        )

    resolved: dict[str, list[str]] = {}
    for action, value in keys_section.items():
        if action not in KNOWN_KEY_ACTIONS:
            raise PhosonKeyBindingsError(
                f"Unknown key action {action!r} in [keys]"
                f" ({path}). Valid actions: {', '.join(KNOWN_KEY_ACTIONS)}."
            )
        resolved[action] = _parse_key_sequence(value, action=action)
    return resolved


def load_config() -> PhosonConfig:
    """Load configuration from files and environment variables.

    Resolution order for each setting: environment variable →
    ``~/.phoson/config.toml`` ``[defaults]`` section → built-in default.
    """
    d = PhosonConfig()
    fd = _load_file_defaults(Path("~/.phoson/config.toml").expanduser())
    persisted_provider = str(fd.get("provider") or d.provider).lower()
    provider = _resolve_str(
        "PHOSON_PROVIDER", "provider", fd, persisted_provider
    ).lower()
    provider_source = (
        "env"
        if os.environ.get("PHOSON_PROVIDER")
        else "file"
        if fd.get("provider")
        else "default"
    )
    enabled_providers = _resolve_enabled_providers(
        fd,
        active_provider=persisted_provider,
        provider_source="file" if "provider" in fd else "default",
    )
    # [keys] section (IMPROVEMENTS.md E6): user remaps for the full-screen
    # TUI. An empty table = built-in defaults; a malformed one raises
    # PhosonKeyBindingsError with a user-facing message (main() prints it).
    key_bindings = load_key_bindings()

    cfg = PhosonConfig(
        model=_resolve_str("PHOSON_MODEL", "model", fd, d.model),
        subagent_model=_resolve_optional_str(
            "PHOSON_SUBAGENT_MODEL", "subagent_model", fd, d.subagent_model
        ),
        reasoning_effort=_resolve_optional_str(
            "PHOSON_REASONING_EFFORT", "reasoning_effort", fd, d.reasoning_effort
        ),
        show_reasoning=_resolve_bool(
            "PHOSON_SHOW_REASONING", "show_reasoning", fd, d.show_reasoning
        ),
        tool_detail=_resolve_str(
            "PHOSON_TOOL_DETAIL", "tool_detail", fd, d.tool_detail
        ).lower(),
        reasoning_sandwich=_resolve_bool(
            "PHOSON_REASONING_SANDWICH", "reasoning_sandwich", fd, d.reasoning_sandwich
        ),
        reasoning_effort_profile=_resolve_effort_profile(
            "PHOSON_REASONING_EFFORT_PROFILE", "reasoning_effort_profile", fd
        ),
        preserve_thinking=_resolve_optional_bool(
            "PHOSON_PRESERVE_THINKING", "preserve_thinking", fd
        ),
        provider=provider,
        enabled_providers=enabled_providers,
        openrouter_api_key=_resolve_optional_str(
            "OPENROUTER_API_KEY", "openrouter_api_key", fd, d.openrouter_api_key
        ),
        openai_api_key=_resolve_optional_str(
            "OPENAI_API_KEY", "openai_api_key", fd, d.openai_api_key
        ),
        anthropic_api_key=_resolve_optional_str(
            "ANTHROPIC_API_KEY", "anthropic_api_key", fd, d.anthropic_api_key
        ),
        ollama_base_url=_resolve_optional_str(
            "OLLAMA_BASE_URL", "ollama_base_url", fd, d.ollama_base_url
        ),
        nvidia_api_key=_resolve_optional_str(
            "NVIDIA_API_KEY", "nvidia_api_key", fd, d.nvidia_api_key
        ),
        xai_api_key=_resolve_optional_str(
            "XAI_API_KEY", "xai_api_key", fd, d.xai_api_key
        ),
        groq_api_key=_resolve_optional_str(
            "GROQ_API_KEY", "groq_api_key", fd, d.groq_api_key
        ),
        deepseek_api_key=_resolve_optional_str(
            "DEEPSEEK_API_KEY", "deepseek_api_key", fd, d.deepseek_api_key
        ),
        alibaba_api_key=_resolve_optional_str(
            "DASHSCOPE_API_KEY", "alibaba_api_key", fd, d.alibaba_api_key
        ),
        together_api_key=_resolve_optional_str(
            "TOGETHER_API_KEY", "together_api_key", fd, d.together_api_key
        ),
        cheaperinference_api_key=_resolve_optional_str(
            "CHEAPER_INFERENCE_API_KEY",
            "cheaperinference_api_key",
            fd,
            d.cheaperinference_api_key,
        ),
        perplexity_api_key=_resolve_optional_str(
            "PERPLEXITY_API_KEY", "perplexity_api_key", fd, d.perplexity_api_key
        ),
        azure_openai_endpoint=_resolve_optional_str(
            "AZURE_OPENAI_ENDPOINT",
            "azure_openai_endpoint",
            fd,
            d.azure_openai_endpoint,
        ),
        azure_openai_api_key=_resolve_optional_str(
            "AZURE_OPENAI_API_KEY",
            "azure_openai_api_key",
            fd,
            d.azure_openai_api_key,
        ),
        azure_openai_deployment=_resolve_optional_str(
            "AZURE_OPENAI_DEPLOYMENT",
            "azure_openai_deployment",
            fd,
            d.azure_openai_deployment,
        ),
        gemini_api_key=_resolve_optional_str(
            "GEMINI_API_KEY", "gemini_api_key", fd, d.gemini_api_key
        ),
        mistral_api_key=_resolve_optional_str(
            "MISTRAL_API_KEY", "mistral_api_key", fd, d.mistral_api_key
        ),
        fireworks_api_key=_resolve_optional_str(
            "FIREWORKS_API_KEY", "fireworks_api_key", fd, d.fireworks_api_key
        ),
        cohere_api_key=_resolve_optional_str(
            "COHERE_API_KEY", "cohere_api_key", fd, d.cohere_api_key
        ),
        omniroute_api_key=_resolve_optional_str(
            "OMNIROUTE_API_KEY", "omniroute_api_key", fd, d.omniroute_api_key
        ),
        omniroute_base_url=_resolve_optional_str(
            "OMNIROUTE_BASE_URL", "omniroute_base_url", fd, d.omniroute_base_url
        ),
        opencode_api_key=_resolve_optional_str(
            "OPENCODE_API_KEY", "opencode_api_key", fd, d.opencode_api_key
        ),
        opencode_base_url=_resolve_optional_str(
            "OPENCODE_BASE_URL", "opencode_base_url", fd, d.opencode_base_url
        ),
        vllm_base_url=_resolve_optional_str(
            "VLLM_BASE_URL", "vllm_base_url", fd, d.vllm_base_url
        ),
        vllm_api_key=_resolve_optional_str(
            "VLLM_API_KEY", "vllm_api_key", fd, d.vllm_api_key
        ),
        lmstudio_base_url=_resolve_optional_str(
            "LMSTUDIO_BASE_URL", "lmstudio_base_url", fd, d.lmstudio_base_url
        ),
        sessions_dir=Path(
            _resolve_str("PHOSON_SESSIONS_DIR", "sessions_dir", fd, str(d.sessions_dir))
        ).expanduser(),
        max_iterations=_resolve_int(
            "PHOSON_MAX_ITERATIONS", "max_iterations", fd, d.max_iterations
        ),
        safe_mode=_resolve_bool("PHOSON_SAFE_MODE", "safe_mode", fd, d.safe_mode),
        yolo=_resolve_bool("PHOSON_YOLO", "yolo", fd, d.yolo),
        theme=_resolve_str("PHOSON_THEME", "theme", fd, d.theme),
        subagent_max_parallel=_resolve_int(
            "PHOSON_SUBAGENT_MAX_PARALLEL",
            "subagent_max_parallel",
            fd,
            d.subagent_max_parallel,
        ),
        subagent_timeout_seconds=_resolve_float(
            "PHOSON_SUBAGENT_TIMEOUT",
            "subagent_timeout_seconds",
            fd,
            d.subagent_timeout_seconds,
        ),
        run_budget_seconds=_resolve_float(
            "PHOSON_RUN_BUDGET_SECONDS",
            "run_budget_seconds",
            fd,
            d.run_budget_seconds,
        ),
        max_output_tokens=_resolve_int(
            "PHOSON_MAX_OUTPUT_TOKENS",
            "max_output_tokens",
            fd,
            d.max_output_tokens,
        ),
        loop_detect_n=_resolve_int(
            "PHOSON_LOOP_DETECT_N", "loop_detect_n", fd, d.loop_detect_n
        ),
        loop_detect_mode=_resolve_str(
            "PHOSON_LOOP_DETECT_MODE", "loop_detect_mode", fd, d.loop_detect_mode
        ).lower(),
        llm_max_attempts=_resolve_int(
            "PHOSON_LLM_MAX_ATTEMPTS",
            "llm_max_attempts",
            fd,
            d.llm_max_attempts,
        ),
        notify_on_completion=_resolve_str(
            "PHOSON_NOTIFY_ON_COMPLETION",
            "notify_on_completion",
            fd,
            d.notify_on_completion,
        ).lower(),
        show_warnings=_resolve_bool(
            "PHOSON_SHOW_WARNINGS", "show_warnings", fd, d.show_warnings
        ),
        mouse_selection=_resolve_bool(
            "PHOSON_MOUSE_SELECTION", "mouse_selection", fd, d.mouse_selection
        ),
        enable_mcp=_resolve_bool("PHOSON_ENABLE_MCP", "enable_mcp", fd, d.enable_mcp),
        mcp_config_file=Path(
            _resolve_str(
                "PHOSON_MCP_CONFIG", "mcp_config_file", fd, str(d.mcp_config_file)
            )
        ).expanduser(),
        tool_budget_tokens=_resolve_int(
            "PHOSON_TOOL_BUDGET", "tool_budget_tokens", fd, d.tool_budget_tokens
        ),
        code_mode=_resolve_bool("PHOSON_CODE_MODE", "code_mode", fd, d.code_mode),
        code_mode_sandbox=_resolve_str(
            "PHOSON_CODE_MODE_SANDBOX", "code_mode_sandbox", fd, d.code_mode_sandbox
        ).lower(),
        code_mode_timeout=_resolve_float(
            "PHOSON_CODE_MODE_TIMEOUT", "code_mode_timeout", fd, d.code_mode_timeout
        ),
        enable_monitors=_resolve_bool(
            "PHOSON_ENABLE_MONITORS", "enable_monitors", fd, d.enable_monitors
        ),
        monitors_data_dir=Path(
            _resolve_str(
                "PHOSON_MONITORS_DIR",
                "monitors_data_dir",
                fd,
                str(d.monitors_data_dir),
            )
        ).expanduser(),
        enable_bgjobs=_resolve_bool(
            "PHOSON_ENABLE_BGJOBS", "enable_bgjobs", fd, d.enable_bgjobs
        ),
        bgjobs_data_dir=Path(
            _resolve_str(
                "PHOSON_BGJOBS_DIR",
                "bgjobs_data_dir",
                fd,
                str(d.bgjobs_data_dir),
            )
        ).expanduser(),
        peer_name=_resolve_str("PHOSON_PEER_NAME", "peer_name", fd, d.peer_name),
        peer_team=_resolve_str("PHOSON_PEER_TEAM", "peer_team", fd, d.peer_team),
        peers_data_dir=Path(
            _resolve_str(
                "PHOSON_PEERS_DIR", "peers_data_dir", fd, str(d.peers_data_dir)
            )
        ).expanduser(),
        peers_max_hops=_resolve_int(
            "PHOSON_PEERS_MAX_HOPS", "peers_max_hops", fd, d.peers_max_hops
        ),
        enable_ssh=_resolve_bool("PHOSON_ENABLE_SSH", "enable_ssh", fd, d.enable_ssh),
        ssh_known_hosts=Path(
            _resolve_str(
                "PHOSON_SSH_KNOWN_HOSTS",
                "ssh_known_hosts",
                fd,
                str(d.ssh_known_hosts),
            )
        ).expanduser(),
        ssh_command_timeout=_resolve_float(
            "PHOSON_SSH_COMMAND_TIMEOUT",
            "ssh_command_timeout",
            fd,
            d.ssh_command_timeout,
        ),
        enable_computeruse=_resolve_bool(
            "PHOSON_ENABLE_COMPUTERUSE",
            "enable_computeruse",
            fd,
            d.enable_computeruse,
        ),
        computeruse_backend=_resolve_str(
            "PHOSON_COMPUTERUSE_BACKEND",
            "computeruse_backend",
            fd,
            d.computeruse_backend,
        ),
        computeruse_require_confirmation=_resolve_bool(
            "PHOSON_COMPUTERUSE_REQUIRE_CONFIRMATION",
            "computeruse_require_confirmation",
            fd,
            d.computeruse_require_confirmation,
        ),
        enable_otel=_resolve_bool(
            "PHOSON_ENABLE_OTEL", "enable_otel", fd, d.enable_otel
        ),
        otel_service_name=_resolve_str(
            "PHOSON_SERVICE_NAME", "otel_service_name", fd, d.otel_service_name
        ),
        enable_swarm=_resolve_bool(
            "PHOSON_ENABLE_SWARM", "enable_swarm", fd, d.enable_swarm
        ),
        swarm_max_agents=_resolve_int(
            "PHOSON_SWARM_MAX_AGENTS", "swarm_max_agents", fd, d.swarm_max_agents
        ),
        swarm_max_tokens_per_agent=_resolve_int(
            "PHOSON_SWARM_MAX_TOKENS_PER_AGENT",
            "swarm_max_tokens_per_agent",
            fd,
            d.swarm_max_tokens_per_agent,
        ),
        swarm_max_tokens_total=_resolve_int(
            "PHOSON_SWARM_MAX_TOKENS_TOTAL",
            "swarm_max_tokens_total",
            fd,
            d.swarm_max_tokens_total,
        ),
        swarm_default_topology=_resolve_str(
            "PHOSON_SWARM_TOPOLOGY",
            "swarm_default_topology",
            fd,
            d.swarm_default_topology,
        ),
        enable_questions=_resolve_bool(
            "PHOSON_ENABLE_QUESTIONS", "enable_questions", fd, d.enable_questions
        ),
        questions_title=_resolve_str(
            "PHOSON_QUESTIONS_TITLE", "questions_title", fd, d.questions_title
        ),
        otel_file_path=Path(
            _resolve_str(
                "PHOSON_OTEL_TRACE_FILE",
                "otel_file_path",
                fd,
                str(d.otel_file_path),
            )
        ).expanduser(),
        otel_endpoint=_resolve_str(
            "PHOSON_OTEL_ENDPOINT", "otel_endpoint", fd, d.otel_endpoint
        ),
        permission_classifier=_resolve_bool(
            "PHOSON_PERMISSION_CLASSIFIER",
            "permission_classifier",
            fd,
            d.permission_classifier,
        ),
        permission_classifier_model=_resolve_str(
            "PHOSON_PERMISSION_CLASSIFIER_MODEL",
            "permission_classifier_model",
            fd,
            d.permission_classifier_model,
        ),
        permission_classifier_auto_allow=_resolve_bool(
            "PHOSON_PERMISSION_CLASSIFIER_AUTO_ALLOW",
            "permission_classifier_auto_allow",
            fd,
            d.permission_classifier_auto_allow,
        ),
        permission_classifier_timeout_s=_resolve_float(
            "PHOSON_PERMISSION_CLASSIFIER_TIMEOUT",
            "permission_classifier_timeout_s",
            fd,
            d.permission_classifier_timeout_s,
        ),
        llm_titles=_resolve_bool("PHOSON_LLM_TITLES", "llm_titles", fd, d.llm_titles),
        title_model=_resolve_str(
            "PHOSON_TITLE_MODEL", "title_model", fd, d.title_model
        ),
        title_timeout_s=_resolve_float(
            "PHOSON_TITLE_TIMEOUT", "title_timeout_s", fd, d.title_timeout_s
        ),
        plugins=_resolve_plugins(fd),
        disabled_plugins=_validate_plugin_specs(
            fd.get("disabled_plugins", []), "disabled_plugins"
        ),
        compact_mode=_resolve_str(
            "PHOSON_COMPACT_MODE", "compact_mode", fd, d.compact_mode
        ).lower(),
        compact_threshold=_resolve_float(
            "PHOSON_COMPACT_THRESHOLD", "compact_threshold", fd, d.compact_threshold
        ),
        compact_min_keep_messages=_resolve_int(
            "PHOSON_COMPACT_MIN_KEEP",
            "compact_min_keep_messages",
            fd,
            d.compact_min_keep_messages,
        ),
        offload_tool_outputs=_resolve_bool(
            "PHOSON_OFFLOAD_TOOL_OUTPUTS",
            "offload_tool_outputs",
            fd,
            d.offload_tool_outputs,
        ),
        offload_max_chars=_resolve_int(
            "PHOSON_OFFLOAD_MAX_CHARS", "offload_max_chars", fd, d.offload_max_chars
        ),
        offload_head_chars=_resolve_int(
            "PHOSON_OFFLOAD_HEAD_CHARS",
            "offload_head_chars",
            fd,
            d.offload_head_chars,
        ),
        offload_tail_chars=_resolve_int(
            "PHOSON_OFFLOAD_TAIL_CHARS",
            "offload_tail_chars",
            fd,
            d.offload_tail_chars,
        ),
        offload_ttl_days=_resolve_int(
            "PHOSON_OFFLOAD_TTL_DAYS",
            "offload_ttl_days",
            fd,
            d.offload_ttl_days,
        ),
        offload_max_mb=_resolve_int(
            "PHOSON_OFFLOAD_MAX_MB", "offload_max_mb", fd, d.offload_max_mb
        ),
        compacted_dir=Path(
            _resolve_str(
                "PHOSON_COMPACTED_DIR", "compacted_dir", fd, str(d.compacted_dir)
            )
        ).expanduser(),
        key_bindings=key_bindings or None,
    )
    if cfg.compact_mode not in COMPACT_MODES:
        warnings.warn(
            f"Ignoring invalid compact_mode {cfg.compact_mode!r}; "
            "using default 'balanced'.",
            UserWarning,
            stacklevel=2,
        )
        cfg.compact_mode = "balanced"

    if not is_valid_tool_detail(cfg.tool_detail):
        warnings.warn(
            f"Ignoring invalid tool_detail {cfg.tool_detail!r}; "
            f"using default {DEFAULT_TOOL_DETAIL!r}.",
            UserWarning,
            stacklevel=2,
        )
        cfg.tool_detail = DEFAULT_TOOL_DETAIL

    # #167: a typo'd notify_on_completion falls back to the default (off)
    # rather than an unknown mode.
    from phoson_cli.notify import is_valid_mode

    if not is_valid_mode(cfg.notify_on_completion):
        warnings.warn(
            f"Ignoring invalid notify_on_completion "
            f"{cfg.notify_on_completion!r}; using default 'off'.",
            UserWarning,
            stacklevel=2,
        )
        cfg.notify_on_completion = "off"

    # Mode presets fill in the knobs the user has NOT set explicitly, so
    # an explicit threshold/min-keep always wins over the mode (E1).
    preset_threshold, preset_keep = COMPACT_MODE_PRESETS[cfg.compact_mode]
    if "PHOSON_COMPACT_THRESHOLD" not in os.environ and "compact_threshold" not in fd:
        cfg.compact_threshold = preset_threshold
    if (
        "PHOSON_COMPACT_MIN_KEEP" not in os.environ
        and "compact_min_keep_messages" not in fd
    ):
        cfg.compact_min_keep_messages = preset_keep

    validate_config(cfg)
    cfg._secret_sources = MappingProxyType(
        {
            field_name: (
                "env"
                if os.environ.get(env_var)
                else "file"
                if fd.get(field_name)
                else "default"
            )
            for field_name, env_var in _SECRET_ENV_BY_KEY.items()
        }
    )
    cfg._provider_source = provider_source
    cfg._persisted_provider = persisted_provider
    cfg._persisted_model = str(fd.get("model", d.model))
    try:
        cfg.sessions_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PhosonConfigError(
            f"Could not create sessions directory {cfg.sessions_dir}: {exc}"
        ) from exc
    return cfg


def validate_config(config: PhosonConfig) -> None:
    """Validate runtime bounds shared by environment, TOML, and setup paths."""
    positive_ints = (
        "max_iterations",
        "subagent_max_parallel",
        "llm_max_attempts",
        "swarm_max_agents",
        "swarm_max_tokens_per_agent",
        "swarm_max_tokens_total",
        "peers_max_hops",
        "compact_min_keep_messages",
        "offload_max_chars",
    )
    for field_name in positive_ints:
        value = getattr(config, field_name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise PhosonConfigError(f"{field_name} must be an integer, got {value!r}")
        if value <= 0:
            raise PhosonConfigError(
                f"{field_name} must be greater than 0, got {value!r}"
            )

    positive_floats = (
        "subagent_timeout_seconds",
        "ssh_command_timeout",
        "permission_classifier_timeout_s",
        "title_timeout_s",
    )
    for field_name in positive_floats:
        value = getattr(config, field_name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PhosonConfigError(f"{field_name} must be a number, got {value!r}")
        if not math.isfinite(value) or value <= 0:
            raise PhosonConfigError(
                f"{field_name} must be greater than 0, got {value!r}"
            )

    if isinstance(config.compact_threshold, bool) or not isinstance(
        config.compact_threshold, (int, float)
    ):
        raise PhosonConfigError(
            f"compact_threshold must be a number, got {config.compact_threshold!r}"
        )
    if not math.isfinite(config.compact_threshold) or not (
        0 < config.compact_threshold <= 1
    ):
        raise PhosonConfigError(
            "compact_threshold must be greater than 0 and at most 1, "
            f"got {config.compact_threshold!r}"
        )
    if isinstance(config.run_budget_seconds, bool) or not isinstance(
        config.run_budget_seconds, (int, float)
    ):
        raise PhosonConfigError(
            f"run_budget_seconds must be a number, got {config.run_budget_seconds!r}"
        )
    if not math.isfinite(config.run_budget_seconds) or config.run_budget_seconds < 0:
        raise PhosonConfigError(
            "run_budget_seconds must be 0 (disabled) or greater, "
            f"got {config.run_budget_seconds!r}"
        )
    if config.max_output_tokens < 0:
        raise PhosonConfigError(
            "max_output_tokens must be 0 (library default) or greater, "
            f"got {config.max_output_tokens!r}"
        )
    if config.code_mode_sandbox not in ("auto", "required", "off"):
        raise PhosonConfigError(
            "code_mode_sandbox must be 'auto', 'required' or 'off', "
            f"got {config.code_mode_sandbox!r}"
        )
    if (
        isinstance(config.code_mode_timeout, bool)
        or not isinstance(config.code_mode_timeout, (int, float))
        or not math.isfinite(config.code_mode_timeout)
        or config.code_mode_timeout <= 0
    ):
        raise PhosonConfigError(
            "code_mode_timeout must be a number greater than 0, "
            f"got {config.code_mode_timeout!r}"
        )
    for field_name in (
        "loop_detect_n",
        "tool_budget_tokens",
        "offload_head_chars",
        "offload_tail_chars",
        "offload_ttl_days",
        "offload_max_mb",
    ):
        value = getattr(config, field_name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise PhosonConfigError(f"{field_name} must be an integer, got {value!r}")
        if value < 0:
            raise PhosonConfigError(f"{field_name} must be 0 or greater, got {value!r}")
    if config.offload_head_chars + config.offload_tail_chars > config.offload_max_chars:
        raise PhosonConfigError(
            "offload_head_chars + offload_tail_chars must not exceed offload_max_chars"
        )


#: Secret-bearing keys and the env var each one is *sourced from*. ``save_config``
#: refuses to persist a value loaded from one of these env vars, so
#: a bare ``save_config(load_config())`` can't write an env-only key into the
#: config file (F-36).
_SECRET_ENV_BY_KEY: Final[dict[str, str]] = {
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "openai_api_key": "OPENAI_API_KEY",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "nvidia_api_key": "NVIDIA_API_KEY",
    "xai_api_key": "XAI_API_KEY",
    "groq_api_key": "GROQ_API_KEY",
    "deepseek_api_key": "DEEPSEEK_API_KEY",
    "alibaba_api_key": "DASHSCOPE_API_KEY",
    "together_api_key": "TOGETHER_API_KEY",
    "cheaperinference_api_key": "CHEAPER_INFERENCE_API_KEY",
    "perplexity_api_key": "PERPLEXITY_API_KEY",
    "azure_openai_api_key": "AZURE_OPENAI_API_KEY",
    "gemini_api_key": "GEMINI_API_KEY",
    "mistral_api_key": "MISTRAL_API_KEY",
    "fireworks_api_key": "FIREWORKS_API_KEY",
    "cohere_api_key": "COHERE_API_KEY",
    "omniroute_api_key": "OMNIROUTE_API_KEY",
    "opencode_api_key": "OPENCODE_API_KEY",
    "vllm_api_key": "VLLM_API_KEY",
}


def save_config(
    config: PhosonConfig,
    *,
    only_fields: frozenset[str] | set[str] | None = None,
    explicit_secret_fields: frozenset[str] | set[str] = frozenset(),
) -> Path:
    """Persist configuration defaults to ~/.phoson/config.toml.

    The existing content is updated structurally: only the managed keys of the
    ``[defaults]`` section are touched (replaced at their original position,
    appended when missing, removed when now ``None``). Every other line is
    preserved byte-for-byte. The completed content is written to a restrictive
    same-directory temporary file and atomically replaces ``config.toml``.

    Args:
        only_fields: When given, restrict this save to just these field
            names (e.g. ``{"model"}``). Every other managed key is left
            exactly as it already is in the file — this is what ``/model``,
            ``/provider``, and the ``/mcp`` commands use so that a narrow
            action never re-persists unrelated settings (including any
            value currently coming from an environment variable rather
            than the file). Ignored — treated as a full save — when the
            file does not exist yet, so the very first save always writes
            a complete ``[defaults]`` section.
        explicit_secret_fields: Secret fields whose current values were entered
            explicitly by the user. Those values may be persisted even while
            the corresponding environment variable is present. All other
            environment-derived secret values remain excluded.

    Before writing, the previous file (if any) is copied to
    ``config.toml.bak`` so a previous configuration is never truly lost,
    even if an unexpected value slips into this save.
    """
    if isinstance(config, PhosonConfig):
        validate_config(config)

    config_dir = Path("~/.phoson").expanduser()
    config_path = config_dir / "config.toml"

    explicit_model = only_fields is not None and "model" in only_fields
    if only_fields is not None and not config_path.exists():
        only_fields = None  # first save ever: always write a full section

    def _toml_value(value: Any) -> str:
        """Render the restricted TOML values managed by this CLI.

        ``plugins`` needs an array of strings/inline tables. Keep this encoder
        deliberately small and fail before writing for values TOML cannot
        represent, rather than silently persisting Python ``repr`` output.
        """
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, str):
            escapes = {
                "\b": "\\b",
                "\t": "\\t",
                "\n": "\\n",
                "\f": "\\f",
                "\r": "\\r",
                '"': '\\"',
                "\\": "\\\\",
            }
            encoded: list[str] = []
            for char in value:
                if char in escapes:
                    encoded.append(escapes[char])
                elif ord(char) < 0x20 or ord(char) == 0x7F:
                    encoded.append(f"\\u{ord(char):04X}")
                else:
                    encoded.append(char)
            return f'"{"".join(encoded)}"'
        if isinstance(value, list):
            return "[" + ", ".join(_toml_value(item) for item in value) + "]"
        if isinstance(value, dict):
            rendered_items: list[str] = []
            for item_key, item_value in value.items():
                if not isinstance(item_key, str):
                    raise PhosonConfigError("TOML inline-table keys must be strings")
                rendered_key = (
                    item_key
                    if re.fullmatch(r"[A-Za-z0-9_-]+", item_key)
                    else _toml_value(item_key)
                )
                rendered_items.append(f"{rendered_key} = {_toml_value(item_value)}")
            return "{ " + ", ".join(rendered_items) + " }"
        raise PhosonConfigError(
            f"Cannot persist TOML value of type {type(value).__name__}"
        )

    def _line(key: str, value: Any) -> str | None:
        return None if value is None else f"{key} = {_toml_value(value)}"

    provider_source = getattr(config, "_provider_source", "explicit")
    provider_to_persist = (
        config.provider
        if provider_source == "explicit"
        else getattr(config, "_persisted_provider", config.provider)
    )
    enabled_providers = enabled_providers_from_config(config, for_persistence=True)

    # Validate and read the existing file before constructing a replacement.
    file_defaults = _load_file_defaults(config_path)
    # Loaded configs carry runtime CLI/env overrides. An unrelated save must
    # keep the durable provider/model pair, including on the first narrow save
    # (which expands to a full section). Setup and /provider mark the pair
    # explicit; /model explicitly requests the model field. A model-only save
    # is safe only on the durable provider: callers selecting a transient route
    # must first mark that route explicit and persist the provider with it.
    model_to_persist = getattr(config, "model", None)
    if provider_source != "explicit" and (
        not explicit_model or config.provider != provider_to_persist
    ):
        model_to_persist = file_defaults.get(
            "model", getattr(config, "_persisted_model", model_to_persist)
        )

    managed: dict[str, str | None] = {}
    for key, value in [
        ("provider", provider_to_persist),
        ("enabled_providers", ",".join(enabled_providers)),
        ("model", model_to_persist),
        ("subagent_model", getattr(config, "subagent_model", None)),
        ("reasoning_effort", getattr(config, "reasoning_effort", None)),
        ("show_reasoning", getattr(config, "show_reasoning", True)),
        ("tool_detail", getattr(config, "tool_detail", None)),
        ("preserve_thinking", getattr(config, "preserve_thinking", None)),
        ("reasoning_sandwich", getattr(config, "reasoning_sandwich", None)),
        ("reasoning_effort_profile", getattr(config, "reasoning_effort_profile", None)),
        ("openrouter_api_key", getattr(config, "openrouter_api_key", None)),
        ("openai_api_key", getattr(config, "openai_api_key", None)),
        ("anthropic_api_key", getattr(config, "anthropic_api_key", None)),
        ("ollama_base_url", getattr(config, "ollama_base_url", None)),
        ("nvidia_api_key", getattr(config, "nvidia_api_key", None)),
        ("xai_api_key", getattr(config, "xai_api_key", None)),
        ("groq_api_key", getattr(config, "groq_api_key", None)),
        ("deepseek_api_key", getattr(config, "deepseek_api_key", None)),
        ("alibaba_api_key", getattr(config, "alibaba_api_key", None)),
        ("together_api_key", getattr(config, "together_api_key", None)),
        (
            "cheaperinference_api_key",
            getattr(config, "cheaperinference_api_key", None),
        ),
        ("perplexity_api_key", getattr(config, "perplexity_api_key", None)),
        ("azure_openai_endpoint", getattr(config, "azure_openai_endpoint", None)),
        ("azure_openai_api_key", getattr(config, "azure_openai_api_key", None)),
        ("azure_openai_deployment", getattr(config, "azure_openai_deployment", None)),
        ("gemini_api_key", getattr(config, "gemini_api_key", None)),
        ("mistral_api_key", getattr(config, "mistral_api_key", None)),
        ("fireworks_api_key", getattr(config, "fireworks_api_key", None)),
        ("cohere_api_key", getattr(config, "cohere_api_key", None)),
        ("omniroute_api_key", getattr(config, "omniroute_api_key", None)),
        ("omniroute_base_url", getattr(config, "omniroute_base_url", None)),
        ("opencode_api_key", getattr(config, "opencode_api_key", None)),
        ("opencode_base_url", getattr(config, "opencode_base_url", None)),
        ("vllm_base_url", getattr(config, "vllm_base_url", None)),
        ("vllm_api_key", getattr(config, "vllm_api_key", None)),
        ("lmstudio_base_url", getattr(config, "lmstudio_base_url", None)),
        ("sessions_dir", str(getattr(config, "sessions_dir", ""))),
        ("max_iterations", getattr(config, "max_iterations", None)),
        ("safe_mode", getattr(config, "safe_mode", None)),
        ("theme", getattr(config, "theme", None)),
        ("subagent_max_parallel", getattr(config, "subagent_max_parallel", None)),
        ("subagent_timeout_seconds", getattr(config, "subagent_timeout_seconds", None)),
        ("run_budget_seconds", getattr(config, "run_budget_seconds", None)),
        ("loop_detect_n", getattr(config, "loop_detect_n", None)),
        ("loop_detect_mode", getattr(config, "loop_detect_mode", None)),
        ("llm_max_attempts", getattr(config, "llm_max_attempts", None)),
        ("notify_on_completion", getattr(config, "notify_on_completion", None)),
        ("show_warnings", getattr(config, "show_warnings", None)),
        ("llm_titles", getattr(config, "llm_titles", None)),
        ("title_model", getattr(config, "title_model", None)),
        ("title_timeout_s", getattr(config, "title_timeout_s", None)),
        ("enable_mcp", getattr(config, "enable_mcp", None)),
        ("mcp_config_file", str(getattr(config, "mcp_config_file", ""))),
        ("enable_monitors", getattr(config, "enable_monitors", None)),
        ("monitors_data_dir", str(getattr(config, "monitors_data_dir", ""))),
        ("enable_bgjobs", getattr(config, "enable_bgjobs", None)),
        ("bgjobs_data_dir", str(getattr(config, "bgjobs_data_dir", ""))),
        ("enable_computeruse", getattr(config, "enable_computeruse", None)),
        ("computeruse_backend", getattr(config, "computeruse_backend", None)),
        (
            "computeruse_require_confirmation",
            getattr(config, "computeruse_require_confirmation", None),
        ),
        ("enable_swarm", getattr(config, "enable_swarm", None)),
        ("swarm_max_agents", getattr(config, "swarm_max_agents", None)),
        (
            "swarm_max_tokens_per_agent",
            getattr(config, "swarm_max_tokens_per_agent", None),
        ),
        ("swarm_max_tokens_total", getattr(config, "swarm_max_tokens_total", None)),
        (
            "swarm_default_topology",
            getattr(config, "swarm_default_topology", None),
        ),
        ("enable_questions", getattr(config, "enable_questions", None)),
        ("questions_title", getattr(config, "questions_title", None)),
        ("plugins", getattr(config, "plugins", None)),
        ("disabled_plugins", getattr(config, "disabled_plugins", None)),
        ("compact_mode", getattr(config, "compact_mode", None)),
        ("compact_threshold", getattr(config, "compact_threshold", None)),
        (
            "compact_min_keep_messages",
            getattr(config, "compact_min_keep_messages", None),
        ),
        ("offload_tool_outputs", getattr(config, "offload_tool_outputs", None)),
        ("offload_max_chars", getattr(config, "offload_max_chars", None)),
        ("offload_head_chars", getattr(config, "offload_head_chars", None)),
        ("offload_tail_chars", getattr(config, "offload_tail_chars", None)),
        ("offload_ttl_days", getattr(config, "offload_ttl_days", None)),
        ("offload_max_mb", getattr(config, "offload_max_mb", None)),
        ("compacted_dir", str(getattr(config, "compacted_dir", ""))),
    ]:
        if only_fields is not None and key not in only_fields:
            continue  # not part of this narrow save — leave the file's line alone
        if key in _SECRET_ENV_BY_KEY:
            # Load-time provenance, not the mutable process environment, decides
            # whether an ordinary save may persist this value. Legacy/direct
            # config objects have no provenance, so retain their env safeguard.
            source = getattr(config, "secret_sources", {}).get(key)
            legacy_env_value = source is None and os.environ.get(
                _SECRET_ENV_BY_KEY[key]
            )
            if (
                source == "env" or legacy_env_value
            ) and key not in explicit_secret_fields:
                continue
        managed[key] = _line(key, value)

    def _is_complete_value(line: str) -> bool:
        # Managed values are single-line scalars; a managed key whose line
        # has unbalanced brackets/quotes is a multi-line value we must not
        # break (leave it as-is).
        return (
            line.count("[") == line.count("]")
            and line.count("{") == line.count("}")
            and line.count('"') % 2 == 0
        )

    try:
        lines = (
            config_path.read_text(encoding="utf-8").splitlines()
            if config_path.exists()
            else []
        )
    except OSError as exc:
        raise PhosonConfigError(
            f"Could not read configuration file {config_path}: {exc}"
        ) from exc

    out: list[str] = []
    in_defaults = False
    touched: set[str] = set()
    defaults_end = None  # index in `out` after the last [defaults] line
    section_open = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_defaults = stripped == "[defaults]"
            out.append(line)
            if in_defaults:
                section_open = True
                defaults_end = len(out)
            continue
        if in_defaults and stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in managed and "=" in stripped:
                if _is_complete_value(stripped):
                    replacement = managed[key]
                    if replacement is not None:
                        out.append(replacement)
                    # else: the managed key was cleared -> drop the line
                # else: multi-line value — preserved byte-for-byte
                touched.add(key)
                continue
        out.append(line)
        if in_defaults and stripped and not stripped.startswith("#"):
            defaults_end = len(out)

    if not section_open:
        # No [defaults] section in the file: start one at the top.
        block = ["[defaults]"]
        out = block + out
        defaults_end = 1

    missing = [
        line for key, line in managed.items() if line is not None and key not in touched
    ]
    if missing:
        out[defaults_end:defaults_end] = missing

    content = "\n".join(out) + "\n"
    try:
        content.encode("utf-8")
        parsed = tomllib.loads(content)
    except (tomllib.TOMLDecodeError, UnicodeError) as exc:
        raise PhosonConfigError(f"Invalid generated configuration: {exc}") from exc
    if not isinstance(parsed.get("defaults"), dict):
        raise PhosonConfigError(
            "Invalid generated configuration: [defaults] must be a table"
        )
    generated_defaults = parsed["defaults"]
    if only_fields is None and (
        "provider" not in generated_defaults
        or "enabled_providers" not in generated_defaults
    ):
        raise PhosonConfigError(
            "Invalid generated configuration: provider and enabled_providers "
            "must be persisted together"
        )
    if "provider" in generated_defaults and "enabled_providers" in generated_defaults:
        try:
            _resolve_enabled_providers(
                generated_defaults,
                active_provider=str(generated_defaults["provider"]),
                provider_source="file",
            )
        except PhosonConfigError as exc:
            raise PhosonConfigError(f"Invalid generated configuration: {exc}") from exc

    _write_config_file(config_path, content)
    return config_path


def _write_config_file(config_path: Path, content: str) -> None:
    """Atomically replace ``config_path`` with ``content``.

    Creates the directory (0700 on POSIX), copies the previous file to
    ``config.toml.bak`` first, writes a 0600 temporary file in the same
    directory and ``os.replace``-s it over the target. Shared by
    :func:`save_config` and :func:`save_theme_overrides`.
    """
    config_dir = config_path.parent
    temp_fd = -1
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PhosonConfigError(
            f"Could not create configuration directory {config_dir}: {exc}"
        ) from exc
    if os.name == "posix":
        try:
            os.chmod(config_dir, 0o700)
        except OSError as exc:
            raise PhosonConfigError(
                f"Could not set secure permissions on {config_dir}: {exc}"
            ) from exc

    if config_path.exists():
        backup_path = config_path.with_name(f"{config_path.name}.bak")
        try:
            shutil.copy2(config_path, backup_path)
            os.chmod(backup_path, 0o600)
        except OSError as exc:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise PhosonConfigError(
                f"Could not create secure configuration backup {backup_path}: {exc}"
            ) from exc

    temp_path: Path | None = None
    try:
        try:
            temp_fd, temp_name = tempfile.mkstemp(
                prefix=f".{config_path.name}.", dir=config_dir, text=True
            )
            temp_path = Path(temp_name)
        except OSError as exc:
            raise PhosonConfigError(
                f"Could not create temporary configuration file in {config_dir}: {exc}"
            ) from exc

        try:
            os.chmod(temp_path, 0o600)
        except OSError as exc:
            raise PhosonConfigError(
                f"Could not set secure permissions on configuration file: {exc}"
            ) from exc

        try:
            stream = os.fdopen(temp_fd, "w", encoding="utf-8", newline="\n")
            temp_fd = -1
            with stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise PhosonConfigError(
                f"Could not write configuration file {config_path}: {exc}"
            ) from exc

        try:
            os.replace(temp_path, config_path)
            temp_path = None
        except OSError as exc:
            raise PhosonConfigError(
                f"Could not replace configuration file {config_path}: {exc}"
            ) from exc

        # The restrictive temporary-file mode is retained by replacement.
        # Durably commit the directory entry where supported, but never report
        # a failure after os.replace has already committed the new config.
        if os.name == "posix":
            directory_fd = -1
            try:
                directory_fd = os.open(config_dir, os.O_RDONLY)
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                if directory_fd >= 0:
                    try:
                        os.close(directory_fd)
                    except OSError:
                        pass
    finally:
        if temp_fd >= 0:
            try:
                os.close(temp_fd)
            except OSError:
                pass
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _toml_string(value: str) -> str:
    """A TOML basic string (JSON string escaping is a valid subset)."""
    return json.dumps(value, ensure_ascii=False)


def save_theme_overrides(
    overrides: dict[str, str], config_path: Path | None = None
) -> Path:
    """Persist ``overrides`` as the ``[theme_overrides]`` table of config.toml.

    Only that table is rewritten (replaced in place, appended when
    missing, removed when ``overrides`` is empty); every other line of the
    file is preserved byte-for-byte. Values are written as TOML strings.

    Raises:
        PhosonConfigError: when the file cannot be read/written or the
            result would not parse.
    """
    path = config_path or Path("~/.phoson/config.toml").expanduser()
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except OSError as exc:
        raise PhosonConfigError(
            f"Could not read configuration file {path}: {exc}"
        ) from exc

    out: list[str] = []
    in_table = False
    insert_at: int | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_table = stripped == "[theme_overrides]"
            if in_table:
                insert_at = len(out)
                continue
        if in_table:
            continue  # dropped: the table is regenerated below
        out.append(line)

    block = [
        f"{key} = {_toml_string(value)}" for key, value in sorted(overrides.items())
    ]
    if block:
        section = ["[theme_overrides]", *block]
        if insert_at is None:
            if out and out[-1].strip():
                out.append("")
            out.extend(section)
        else:
            out[insert_at:insert_at] = [*section, ""]
    while out and not out[-1].strip():
        out.pop()

    content = "\n".join(out) + "\n"
    try:
        parsed = tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        raise PhosonConfigError(f"Invalid generated configuration: {exc}") from exc
    if parsed.get("theme_overrides", {}) != dict(overrides):
        raise PhosonConfigError(
            "Invalid generated configuration: [theme_overrides] did not round-trip"
        )
    _write_config_file(path, content)
    return path


def _chatgpt_logged_in() -> bool:
    """Whether a ChatGPT subscription login is stored.

    ``chatgpt`` has no config.toml credential at all — it authenticates with
    the OAuth tokens in ``~/.phoson/auth.json`` — so the auth module (and
    ``httpx``) is imported only when this check actually runs.
    """
    from phoson_llm.auth.chatgpt import has_tokens

    return bool(has_tokens())


def _google_code_assist_logged_in() -> bool:
    """Whether a Google Code Assist subscription login is stored.

    Like ``chatgpt`` this provider has no API key: it authenticates with the
    OAuth tokens in ``~/.phoson/auth-google.json``. The auth module is
    imported lazily so CLI startup never pays for ``httpx``.
    """
    from phoson_llm.auth.code_assist import has_tokens

    return bool(has_tokens())


def _credential_providers(config: PhosonConfig) -> list[str]:
    """Return the providers that have a usable credential in ``config``.

    Alias names are included alongside their primary (e.g. ``xai`` also
    enables ``grok``, ``gemini`` also enables ``google``).
    """
    providers: list[str] = []
    if getattr(config, "openrouter_api_key", None):
        providers.append("openrouter")
    if getattr(config, "openai_api_key", None):
        providers.append("openai")
    if getattr(config, "anthropic_api_key", None):
        providers.append("anthropic")
    if getattr(config, "ollama_base_url", None):
        providers.append("ollama")
    if getattr(config, "nvidia_api_key", None):
        providers.append("nvidia")
    if getattr(config, "xai_api_key", None):
        providers.append("xai")
        providers.append("grok")
    if getattr(config, "groq_api_key", None):
        providers.append("groq")
    if getattr(config, "deepseek_api_key", None):
        providers.append("deepseek")
    if getattr(config, "alibaba_api_key", None):
        providers.append("alibaba")
    if getattr(config, "together_api_key", None):
        providers.append("together")
    if getattr(config, "cheaperinference_api_key", None):
        providers.append("cheaperinference")
    if getattr(config, "perplexity_api_key", None):
        providers.append("perplexity")
    if getattr(config, "azure_openai_api_key", None):
        providers.append("azure")
    if getattr(config, "gemini_api_key", None):
        providers.append("gemini")
        providers.append("google")
    if getattr(config, "mistral_api_key", None):
        providers.append("mistral")
    if getattr(config, "fireworks_api_key", None):
        providers.append("fireworks")
    if getattr(config, "cohere_api_key", None):
        providers.append("cohere")
    if getattr(config, "omniroute_api_key", None) or getattr(
        config, "omniroute_base_url", None
    ):
        providers.append("omniroute")
    if getattr(config, "opencode_api_key", None):
        providers.append("opencode")
    if getattr(config, "vllm_base_url", None) or getattr(config, "vllm_api_key", None):
        providers.append("vllm")
    if getattr(config, "lmstudio_base_url", None):
        providers.append("lmstudio")
    if _chatgpt_logged_in():
        providers.append("chatgpt")
    if _google_code_assist_logged_in():
        providers.append("google-code-assist")
    return providers


def enabled_providers_from_config(
    config: PhosonConfig, *, for_persistence: bool = False
) -> list[str]:
    """Return the list of usable providers derived from ``config``.

    A provider is considered enabled when its credential (API key or base URL)
    is present. The active ``config.provider`` is always included so the REPL
    never ends up with an empty list.
    """
    explicit = getattr(config, "enabled_providers", None)
    provider_source = getattr(config, "_provider_source", "explicit")
    active_provider = (
        getattr(config, "_persisted_provider", config.provider)
        if for_persistence and provider_source != "explicit"
        else config.provider
    )
    if explicit is not None:
        return canonicalize_enabled_providers(
            list(explicit),
            active_provider=active_provider,
            allow_transient_active=not for_persistence
            and provider_source in {"env", "cli"},
        )
    providers = _credential_providers(config)
    if active_provider not in providers:
        providers.append(active_provider)
    return providers


def has_configured_provider(config: PhosonConfig) -> bool:
    """Return whether ``config`` has at least one usable provider.

    True when the active provider needs no credential (see
    :data:`NO_CREDENTIAL_PROVIDERS`) or when any credential is present.
    ``chatgpt`` has no API key — it counts as configured only while a
    subscription login is stored in ``~/.phoson/auth.json``.
    """
    if _provider_name(config.provider) in NO_CREDENTIAL_PROVIDERS:
        return True
    if _provider_name(config.provider) == "chatgpt":
        return _chatgpt_logged_in()
    if _provider_name(config.provider) == "google-code-assist":
        return _google_code_assist_logged_in()
    return bool(_credential_providers(config))


def _models_provider_base_url(config: PhosonConfig, provider: str) -> str | None:
    """``base_url`` override for ``provider`` from models.json, if any."""
    from .models import load_models_file, provider_settings

    return provider_settings(load_models_file(), provider).get("base_url")


def build_chat(config: PhosonConfig) -> BaseLLMChat:
    """Build the appropriate LLM chat client based on configuration.

    The adapter is wrapped in :class:`~phoson_llm.retry.RetryingChat` so a
    transient provider failure (429/529 rate limit or overload, a dropped
    connection) that happens **before the first token** is re-attempted
    with exponential backoff + jitter instead of killing the turn. The
    wrapper is streaming-aware: once a token/reasoning/tool-call event has
    been emitted the stream is committed and never re-run, so output is
    never duplicated. Retry count comes from ``config.llm_max_attempts``
    (``1`` disables retries). Backoff is fixed at 1s, ×2, capped at 30s.
    """
    adapter = _build_chat_adapter(config)
    max_attempts = max(1, int(getattr(config, "llm_max_attempts", 3)))
    if max_attempts <= 1:
        return adapter
    return with_retry(
        adapter,
        max_attempts=max_attempts,
        initial_delay=1.0,
        max_delay=30.0,
        multiplier=2.0,
        jitter=0.25,
        on_retry=lambda attempt, error: _LOG.info(
            "LLM call failed before the first token (%s); retry %d/%d after backoff",
            error.code or "error",
            attempt,
            max_attempts - 1,
        ),
    )


def _build_chat_adapter(config: PhosonConfig) -> BaseLLMChat:
    """Build the raw LLM chat adapter (no retry wrapper) for a provider."""
    provider = _provider_name(config.provider)
    base_url = _models_provider_base_url(config, provider)
    if provider == "openrouter":
        if not config.openrouter_api_key:
            raise ValueError("OPENROUTER_API_KEY is required for provider=openrouter")
        if base_url:
            return _chat_class("OpenRouterChat")(
                api_key=config.openrouter_api_key, base_url=base_url
            )
        return _chat_class("OpenRouterChat")(api_key=config.openrouter_api_key)
    if provider == "openai":
        if not config.openai_api_key:
            raise ValueError("OPENAI_API_KEY is required for provider=openai")
        return _chat_class("OpenAIChat")(
            api_key=config.openai_api_key, base_url=base_url
        )
    if provider == "anthropic":
        if not config.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required for provider=anthropic")
        return _chat_class("AnthropicChat")(
            api_key=config.anthropic_api_key, base_url=base_url
        )
    if provider == "ollama":
        return _chat_class("OllamaChat")(
            base_url=base_url or config.ollama_base_url or "http://localhost:11434"
        )
    if provider in RETIRED_PROVIDERS:
        raise ValueError(
            f"{RETIRED_PROVIDERS[provider]} Choose another provider with "
            "`phoson-cli --setup` or /provider."
        )
    if provider == "nvidia":
        return _chat_class("NVIDIAChat")(
            api_key=config.nvidia_api_key, base_url=base_url
        )
    if provider in ("xai", "grok"):
        return _chat_class("GrokChat")(api_key=config.xai_api_key, base_url=base_url)
    if provider == "groq":
        return _chat_class("GroqChat")(api_key=config.groq_api_key, base_url=base_url)
    if provider == "deepseek":
        return _chat_class("DeepSeekChat")(
            api_key=config.deepseek_api_key, base_url=base_url
        )
    if provider == "alibaba":
        return _chat_class("AlibabaChat")(
            api_key=config.alibaba_api_key, base_url=base_url
        )
    if provider == "together":
        return _chat_class("TogetherChat")(
            api_key=config.together_api_key, base_url=base_url
        )
    if provider == "cheaperinference":
        return _chat_class("CheaperInferenceChat")(
            api_key=config.cheaperinference_api_key, base_url=base_url
        )
    if provider == "perplexity":
        return _chat_class("PerplexityChat")(
            api_key=config.perplexity_api_key, base_url=base_url
        )
    if provider == "azure":
        return _chat_class("AzureChat")(
            azure_endpoint=config.azure_openai_endpoint,
            api_key=config.azure_openai_api_key,
            deployment=config.azure_openai_deployment,
        )
    if provider in ("gemini", "google"):
        return _chat_class("GeminiChat")(api_key=config.gemini_api_key)
    if provider == "mistral":
        return _chat_class("MistralChat")(api_key=config.mistral_api_key)
    if provider in ("bedrock", "aws"):
        return _chat_class("BedrockChat")()
    if provider == "fireworks":
        return _chat_class("FireworksChat")(
            api_key=config.fireworks_api_key, base_url=base_url
        )
    if provider == "cohere":
        return _chat_class("CohereChat")(
            api_key=config.cohere_api_key, base_url=base_url
        )
    if provider == "omniroute":
        return _chat_class("OmniRouteChat")(
            api_key=config.omniroute_api_key,
            base_url=base_url or config.omniroute_base_url,
        )
    if provider == "opencode":
        return _chat_class("OpenCodeChat")(
            api_key=config.opencode_api_key,
            base_url=base_url or config.opencode_base_url,
        )
    if provider == "vllm":
        return _chat_class("VLLMChat")(
            base_url=base_url or config.vllm_base_url or "http://localhost:8000/v1",
            api_key=config.vllm_api_key,
        )
    if provider == "lmstudio":
        return _chat_class("LMStudioChat")(
            base_url=base_url or config.lmstudio_base_url or "http://localhost:1234/v1"
        )
    if provider == "chatgpt":
        # No API key: credentials come from the stored OAuth login
        # (``~/.phoson/auth.json``), the base URL only overrides the backend.
        return _chat_class("ChatGPTChat")(base_url=base_url)
    if provider == "google-code-assist":
        # No API key: credentials come from the stored OAuth login
        # (``~/.phoson/auth-google.json``); the base URL only overrides the
        # Code Assist backend.
        return _chat_class("CodeAssistChat")(base_url=base_url)
    raise ValueError(f"Unsupported provider: {config.provider}")
