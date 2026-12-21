"""UI-independent session runtime.

:class:`SessionController` owns everything that is *not* presentation:
the LLM client, agent engine, tools, plugins, session state (tree,
cursor, metrics), attachments, model/provider switching and the full
run lifecycle (stream consumption, partial persistence, reasoning
capture, session saves).

It presents nothing itself — every user-visible effect goes through the
injected :class:`~phoson_cli.ui_protocols.AgentEventSink`. This is what
lets the front end change (classic ``Renderer``/``ClassicSink`` today,
a full-screen UI going forward) without touching this module — a new
front end is a new sink, not a fork.
"""

import uuid
import asyncio
import logging
import contextlib
from typing import Any
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Callable, Coroutine

from phoson_agent import (
    Plugin,
    RunStep,
    AgentEngine,
    AgentDoneEvent,
    AgentErrorEvent,
    AgentMiddleware,
    AgentStartEvent,
    AgentStepDoneEvent,
    AgentToolDoneEvent,
    AgentToolStartEvent,
)
from phoson_agent.agent import is_continue_nudge
from phoson_llm.schemas import (
    Message,
    TextBlock,
    ModelConfig,
    ContentBlock,
    ToolDefinition,
)
from phoson_agent.detach import DETACHER_KEY
from phoson_agent.sessions import (
    STATUS_ACTIVE,
    STATUS_ABORTED,
    STATUS_COMPLETED,
    JsonlStorage,
    ConversationTree,
    orphan_recovery,
)
from phoson_agent.middleware import is_env_context
from phoson_llm.capabilities import gate_messages, describe_omitted
from phoson_agent.plugins.offload import RetentionPolicy
from phoson_agent.plugins.summarizer import safe_cut_index

from .goals import FEEDBACK_OPEN, GoalManager, split_untrusted
from .tasks import (
    TaskManager,
    ToolDetacher,
    TaskDeliveryMiddleware,
    current_background_task,
)
from .theme import (
    ThemeRegistry,
    build_theme_registry,
    resolve_runtime_theme,
    default_theme_registry,
)
from .config import COMPACT_MODES, PhosonConfig, build_chat, save_config
from .models import (
    load_models_file,
    provider_settings,
    normalize_provider,
    apply_modality_declarations,
)
from .runtime import build_engine_runtime
from ._session import SessionState, SessionMetrics
from .plugin_ui import SinkPluginUiService
from .attachments import AttachmentManager, provider_compat_warning
from .tool_render import ToolRenderRegistry, build_tool_render_registry
from .tools.tasks import TASK_TOOLS
from .tool_history import stamp_tool_durations, tool_durations_from_nodes
from .ui_protocols import (
    AgentEventSink,
    ConfirmationService,
    TransactionalSessionViewSink,
)
from .file_mentions import (
    MAX_MENTIONS_PER_MESSAGE,
    format_file_size,
    expand_file_mentions,
)
from .session_utils import (
    build_offload,
    close_plugins,
    vllm_base_url,
    _git_env_block,
    drain_all_wakes,
    notify_turn_end,
    build_summarizer,
    find_wake_plugins,
    has_pending_wakes,
    build_plugin_specs,
    build_system_prompt,
    engine_prompt_tools,
    engine_visible_tools,
    model_request_options,
    build_context_resolver,
)
from .shell_context import ShellContext, format_shell_context
from .tools.compact import compact_context
from .session_titles import SessionTitler
from .command_catalog import build_command_catalog
from .guard_classifier import build_permission_classifier
from .permissions_store import build_permission_middleware

# The monitor plugin ships in the same wheel; the fallback keeps
# source-only dev checkouts (package not installed) importable.
try:
    from phoson_plugin_monitor import render_wake_message
except ImportError:  # pragma: no cover
    render_wake_message = None


def _render_wake_batches(batches: list) -> str:
    """Render ``(plugin, events)`` wake batches into one user-message header.

    Each provider keeps its own message shape: a plugin that exposes a
    duck-typed ``render_wake_message`` method is asked to render its own
    events; otherwise the monitor composer is used as a fallback (its event
    shape). Option B of #217: multiple providers compose into one header.
    """
    parts: list[str] = []
    for plugin, events in batches:
        if not events:
            continue
        rendered = ""
        renderer = getattr(plugin, "render_wake_message", None)
        try:
            if callable(renderer):
                rendered = renderer(events) or ""
            elif render_wake_message is not None:
                rendered = render_wake_message(events) or ""
        except Exception:  # noqa: BLE001 — a broken renderer must not block a turn
            _LOGGER.warning(
                "Could not render wakes for plugin %r",
                getattr(plugin, "name", "?"),
                exc_info=True,
            )
            rendered = ""
        if rendered:
            parts.append(str(rendered))
    return "\n\n".join(parts)


#: Upper bound on messages replayed into the chat pane when resuming a
#: session (#56). The full history is shown for any reasonable session;
#: beyond this, resume stays instant and the truncation is announced.
MAX_RESUME_REPLAY_MESSAGES = 200

_LOGGER = logging.getLogger("phoson_cli.controller")

#: Pause before the startup warm-up (``start_warmup``) so its CPU-bound
#: imports do not compete with rendering the first frame.
_WARMUP_DELAY_S = 0.3


def _compaction_summary_message(summary_text: str) -> Message:
    """The ``user`` message that stands in for a manually compacted history.

    Flagged ``untrusted``: the summary is model-written from assistant text
    and tool output, so the permission guardian must not read it as the
    user's intent (see ``phoson_agent.intent_guard``).
    """
    return Message(
        role="user",
        content=[
            TextBlock(text=f"[Conversation summary]: {summary_text}", untrusted=True)
        ],
    )


def _drop_env_context(messages: list[Message]) -> list[Message]:
    """Strip environmental-context blocks from a message list.

    The engine's ``result.history`` / partial history carry the ``[env: ...]``
    request artifact (one per LLM call, re-injected by the env middleware).
    Those are *not* genuine turns: they would show up in the tree (and thus in
    the rewind picker and ``/tree``) and inflate ``message_count`` (#212).
    We drop them before anything is appended to the tree.
    """
    return [m for m in messages if not is_env_context(m)]


@dataclass
class RunOutcome:
    """Result of a :meth:`SessionController.run_turn`.

    Attributes:
        status: ``"done"``, ``"error"`` or ``"cancelled"``.
        error_code: Error code when status is ``"error"`` (e.g. ``auth``).
        final_content: Final assistant content when status is ``"done"``.
    """

    status: str
    error_code: str | None = None
    final_content: str | None = None


@dataclass
class LoadOutcome:
    """Result of :meth:`SessionController.load_session`."""

    ok: bool
    message: str = ""


@dataclass
class CompactPlan:
    """What a compaction *would* do, before the LLM is consulted (E1).

    Returned by :meth:`SessionController.plan_compaction` so ``/compact``
    can show a preview ("will summarize N of M turns, keeping K") and let
    the user confirm before paying for the summary call.
    """

    ok: bool
    reason: str = ""
    total_messages: int = 0
    summarize_messages: int = 0
    keep_messages: int = 0
    estimated_tokens: int = 0
    profile: str = "balanced"


class SessionController:
    """Owns the session runtime, independent of any UI toolkit.

    Args:
        config: PhosonConfig (provider, model, sessions dir, ...). The
            controller mutates ``config.model`` / ``config.provider`` on
            switch, matching the classic REPL's behavior.
        sink: Presentation target (see ``ui_protocols.AgentEventSink``).
        confirmation: Optional
            ``ui_protocols.ConfirmationService`` for interactive
            yes/no prompts (bash in safe_mode). Injected into the engine
            context as ``bash_confirmation``. Front ends that cannot
            confirm (one-shot) pass nothing and the tool fails closed.
    """

    def __init__(
        self,
        config: PhosonConfig,
        sink: AgentEventSink,
        confirmation: ConfirmationService | None = None,
    ) -> None:
        self.config = config
        self.sink = sink
        self.confirmation = confirmation
        self.storage = JsonlStorage(base_path=config.sessions_dir)
        self._session = SessionState.new()
        # ``(session_id, cwd, block)``: the git ``# Environment`` block,
        # frozen for the session so the system prompt stays a stable
        # prompt-cache prefix (see ``_session_env_block``).
        self._env_block_snapshot: tuple[str, str, str] | None = None
        # Lazy session (#55 follow-up): a fresh controller holds an in-memory
        # session id (monitors/sinks need it), but the session is not treated
        # as *created* until the first message starts a run. Until then the
        # header stays session-free and nothing is persisted. Loaded sessions
        # (and any session that has run) are started.
        self._session_started = False
        # #212: scope this (new) session to the working directory it starts in.
        # Resumed sessions replace this tree in load_session() and carry their
        # own recorded cwd, so they are never re-stamped here.
        self._session.tree.cwd = str(Path.cwd())
        self.attachments = AttachmentManager()
        # Output of commands the user ran in shell mode (``!``), delivered
        # to the model with the next message (see ``shell_context``).
        self._pending_shell: list[ShellContext] = []
        self.current_model = config.model
        # Provider/model the *live* runtime (chat client, tool registry,
        # plugins, middleware chain) was last built for. ``set_model`` uses
        # these to reuse the runtime on a pure model switch instead of tearing
        # every plugin down and reloading it (MCP subprocesses, monitors).
        self._engine_provider = config.provider
        self._engine_model = config.model
        self.current_task: asyncio.Task | None = None
        # Serializes user turns with autonomous monitor-wake turns (I-126)
        # so the single-flight engine is never hit by two concurrent runs.
        self._turn_lock = asyncio.Lock()
        self._turn_in_progress = False
        self._turn_history_initialized = False
        # Durable mid-turn checkpoints: how many messages of the engine's
        # in-flight history are already mirrored into the tree. The stream
        # consumer advances it as each step completes and saves the session
        # right away, so a hard kill (crash, ``taskkill``, power loss) keeps
        # every step that finished instead of losing the whole turn.
        self._synced_history_count = 0
        # Durations of this turn's tool calls (tool_call_id → ms). Results
        # carry none in the message schema, so mirroring stamps them on the
        # node holding the ToolResultBlock for session replays.
        self._tool_durations: dict[str, int] = {}
        self._turn_owner_task: asyncio.Task | None = None
        self._operation_starter: (
            Callable[[Coroutine[Any, Any, Any], str], asyncio.Task | None] | None
        ) = None
        # The autonomous wake loop task; started by the front end entry
        # points once an event loop exists (None until then / when the
        # monitor plugin is disabled).
        self._monitor_wake_task: asyncio.Task | None = None
        # Startup work deferred past the first paint (``start_warmup``).
        self._warmup_task: asyncio.Task | None = None
        # True while the wake providers still need ``ensure_started()``: a
        # controller built off the event loop (e.g. in a worker thread, as
        # the desktop bridge does) cannot schedule it, so it is retried on
        # the first ``start_monitor_wake_loop()``/``run_turn()``.
        self._wake_resume_pending = False
        # Session title: heuristic seed + one-shot LLM upgrade (#55).
        self.titles = SessionTitler(self)
        # Poll interval for the autonomous wake loop; tests shorten it.
        self._wake_poll_seconds = 1.0
        # Per-session plugin command catalog. It is rebuilt with the engine so
        # handlers never retain references to a plugin instance just closed by
        # a provider/model rebuild (I-110).
        self.command_catalog = build_command_catalog(())
        self.tool_render_registry = ToolRenderRegistry({})
        self.theme_registry: ThemeRegistry = (
            config._startup_theme_registry or default_theme_registry()
        )
        self._command_catalog_version = 0
        # Sub-agent model: explicit override or fallback to main model.
        self.subagent_model: str = config.subagent_model or config.model

        # Context window resolver + token estimator for prompt display.
        # One resolver for the context meter *and* the compaction gate, so
        # both see the same window (user override → provider listing →
        # registry → local lookups).
        self._cw_resolver = build_context_resolver(config)
        self._context_window: int = 128_000  # default, resolved on first use
        self._context_tokens: int = 0  # current estimated tokens in context

        # Background tasks (sub-agents with ``background: true``, …). Owned by
        # the controller, so they outlive turns and engine rebuilds.
        self._tasks = TaskManager(max_running=max(4, config.subagent_max_parallel * 2))
        # A finished task must reach the agent even while it sits idle: the
        # first task starts the (otherwise plugin-gated) wake loop.
        self._tasks.add_listener(lambda _task: self.start_monitor_wake_loop())

        # Long-running goals (``/goal``): a wake provider that queues the next
        # turn after each one and has an independent reviewer verify the work.
        self._goals = GoalManager(
            Path(config.sessions_dir).parent / "goals" / "goals.json",
            reviewer=self._run_goal_review,
            cost_fn=lambda: self._session.metrics.total_cost_usd,
            notify=lambda level, text: self.sink.notify(level, text),
            on_change=self._goals_changed,
        )

        # Summarization middleware. The provider/model fields are kept in
        # sync with the active config every time ``_rebuild_engine`` runs;
        # the E1 context-management knobs (mode presets) are applied via
        # ``_apply_context_config``. Shared with the one-shot path
        # (session_utils.build_summarizer) so both construct it identically.
        self.summarizer = build_summarizer(config, self._cw_resolver)
        # Offload middleware (IMPROVEMENTS.md E1): large tool outputs go
        # to disk and the context keeps head/tail + path.
        self.offload = build_offload(config)
        self._apply_context_config()

        # Per-tool permission gate (IMPROVEMENTS.md A1). ``ask``-level
        # calls route through the front end's confirmation service when
        # one exists; without it the middleware fails closed.
        self.permission_middleware = build_permission_middleware(
            on_ask=self._ask_permission,
            on_decision=self._on_permission_decision,
            classifier=build_permission_classifier(self.config, lambda: self.chat),
            classifier_auto_allow=self.config.permission_classifier_auto_allow,
            classifier_timeout_s=self.config.permission_classifier_timeout_s,
            yolo=self.config.yolo,
        )
        # Assembled in _rebuild_engine; retained so sub-agents inherit the
        # gate via context.extra["middlewares"] (#174/F-01).
        self._middlewares: list[AgentMiddleware] = []

        # Build the runtime (chat client, tools, plugins, engine).
        self._rebuild_engine()
        sink.set_session(self._session.tree.session_id)

    def set_operation_starter(
        self,
        starter: Callable[[Coroutine[Any, Any, Any], str], asyncio.Task | None],
    ) -> None:
        """Let a front end include autonomous wake turns in its single flight."""
        self._operation_starter = starter

    # ── Session state ─────────────────────────────────────────────────────

    @property
    def tree(self) -> "ConversationTree":
        """The active conversation tree."""
        return self._session.tree

    @tree.setter
    def tree(self, value: "ConversationTree") -> None:
        self._session.tree = value

    @property
    def current_node_id(self) -> str | None:
        """ID of the most recently active tree node."""
        return self._session.current_node_id

    @current_node_id.setter
    def current_node_id(self, value: str | None) -> None:
        self._session.current_node_id = value

    @property
    def session_metrics(self) -> SessionMetrics:
        """Accumulated metrics for the current session."""
        return self._session.metrics

    @property
    def context_window(self) -> int:
        """Resolved context window for the current model (tokens)."""
        return self._context_window

    @property
    def session_started(self) -> bool:
        """Whether the session has actually begun.

        False for a fresh controller — the in-memory session id exists (the
        sinks and the monitor wake loop need it) but no message has been sent
        yet, so the UI must not show a session and nothing is persisted. It
        flips to True when the first turn starts, and is True immediately for
        a session loaded with ``/resume``.
        """
        return self._session_started

    @property
    def context_tokens(self) -> int:
        """Estimated tokens currently in context."""
        return self._context_tokens

    @property
    def is_running(self) -> bool:
        """True while a user or wake turn owns the single-flight runtime."""
        return self._turn_in_progress or (
            self.current_task is not None and not self.current_task.done()
        )

    # ── Engine (re)construction ───────────────────────────────────────────

    def _build_plugin_specs(self) -> list[str | dict[str, Any] | Plugin]:
        """Community and optional MCP plugin specs for this configuration."""
        return build_plugin_specs(self.config)

    async def _ask_permission(self, tool_name: str, args: dict) -> bool:
        """PermissionMiddleware ask-callback: consult the user (T-6).

        Bash calls get the permission card (command + Yes / Always /
        No); "Always" persists a pattern for that exact command, so the
        same call never asks twice. Other tools keep the generic
        summary prompt.
        """
        background = current_background_task()
        if background is not None:
            # A background task never pops a dialog over what the user is
            # doing: the question waits in the task list (Ctrl+B / /tasks).
            if tool_name == "bash":
                summary = str(args.get("command") or "")
            elif tool_name == "run_code":
                summary = "run_code:\n" + str(args.get("code") or "")
            else:
                summary = self._summarize_args_for_confirm(tool_name, args)
            return await self.tasks.request_approval(background, tool_name, summary)
        if self.confirmation is None:
            return False
        if tool_name == "bash":
            command = str(args.get("command") or "")
            card = getattr(self.confirmation, "confirm_bash_command", None)
            if card is not None:
                return await card(
                    command,
                    on_always=lambda cmd: self.remember_bash_pattern(cmd),
                )
            return await self.confirmation.confirm_bash(command)
        if tool_name == "run_code":
            # The whole script, not a 120-char summary: the user is approving
            # code. "Always" allows run_code from now on — each tool call the
            # script makes is still gated on its own.
            code = str(args.get("code") or "")
            card = getattr(self.confirmation, "confirm_bash_command", None)
            if card is not None:
                return await card(
                    code,
                    on_always=self.remember_run_code_allowed,
                    title="Run Python script (run_code)?",
                )
            return await self.confirmation.confirm_bash(code)
        summary = self._summarize_args_for_confirm(tool_name, args)
        return await self.confirmation.confirm_bash(summary)

    async def remember_bash_pattern(self, command: str) -> None:
        """Persist "always allow this exact command" (T-6 card, [a]).

        The pattern is the *quoted* command: it is matched as a glob, so
        quoting is the simplest exact-match. Session-scoped grants are
        not used — the durable policy is what the header chip and
        /permissions show.
        """
        from .permissions_store import (
            glob_quote,
            add_pattern,
            load_policy,
            save_policy,
        )

        policy = load_policy()
        add_pattern(policy, "bash", glob_quote(command))
        save_policy(policy)
        self.refresh_permission_policy()

    def reload_themes(self) -> ThemeRegistry:
        """Rebuild the theme registry: rescans ``~/.phoson/themes/`` and
        re-reads ``[theme_overrides]`` (plugin themes are kept). Raises
        ``ValueError`` when a plugin theme is invalid, like at startup."""
        loaded_plugins = getattr(self.engine, "_loaded_plugins", [])
        self.theme_registry = build_theme_registry(loaded_plugins)
        return self.theme_registry

    @property
    def yolo(self) -> bool:
        """Whether YOLO mode is on (the live gate never asks)."""
        return bool(self.config.yolo)

    def set_yolo(self, enabled: bool) -> None:
        """Turn YOLO mode on/off for this session, effective immediately.

        Updates the live permission gate (shared with sub-agents and
        background tasks) and bash's ``safe_mode``. ``config.yolo`` is not a
        managed config key, so this is never written to ``config.toml``.
        """
        from .runtime import effective_safe_mode

        self.config.yolo = bool(enabled)
        self.permission_middleware.yolo = self.config.yolo
        engine = getattr(self, "engine", None)
        if engine is not None:
            engine.context.extra["safe_mode"] = effective_safe_mode(self.config)

    async def remember_run_code_allowed(self, _code: str) -> None:
        """Persist "always allow run_code" (permission card, [a]).

        Scripts differ every time, so the grant is the tool level, not an
        exact-code pattern. Tool calls made by scripts keep their own rules.
        """
        from .permissions_store import load_policy, save_policy

        policy = load_policy()
        # Written explicitly (``set_level`` drops "allow" entries): without
        # it run_code would fall back to bash's level or the lang_exec ask.
        policy.levels["run_code"] = "allow"
        save_policy(policy)
        self.refresh_permission_policy()

    def refresh_permission_policy(self) -> None:
        """Re-read ``permissions.json`` into the *live* gate.

        ``/permissions …``, the full-screen auto-mode cycle and an "always
        allow" grant all write the durable file directly; without this the
        middleware would keep enforcing the policy it loaded at startup, so
        the change would only apply after a restart. Tool hints are re-applied
        too, because a freshly loaded policy carries none.
        """
        from .permissions_store import refresh_policy

        refresh_policy(
            self.permission_middleware,
            self.engine.tools,
            plugins=getattr(self.engine, "_loaded_plugins", ()),
        )

    def _on_permission_decision(self, decision) -> None:
        """Permission audit sink: forward each decision to exporters (#227).

        The OTel plugin (when loaded) turns a decision into a
        ``phoson.permission`` span, so every allow/ask/deny is auditable in
        the trace — not just the denials that become a tool step. Plugins are
        looked up lazily on the live engine, so this survives engine rebuilds.
        """
        from .session_utils import record_permission_decision

        engine = getattr(self, "engine", None)
        if engine is None:
            return
        record_permission_decision(getattr(engine, "_loaded_plugins", []), decision)

    @staticmethod
    def _summarize_args_for_confirm(tool_name: str, args: dict) -> str:
        """One-line human summary of a tool call for the confirm prompt."""
        detail = next((str(v) for v in args.values() if isinstance(v, str) and v), "")
        if len(detail) > 120:
            detail = detail[:117] + "..."
        return f"{tool_name} {detail}".strip()

    def _vllm_base_url(self) -> str | None:
        """Effective vLLM base URL for context-window lookups.

        Delegates to the shared :func:`session_utils.vllm_base_url` helper
        so the REPL, one-shot and sub-agent paths all resolve the URL the
        same way (models.json override, then ``config.vllm_base_url``).
        """
        return vllm_base_url(self.config)

    def _rebind_cw_resolver(self) -> None:
        """Refresh the header's context-window resolver endpoints in place.

        ``_cw_resolver`` is built once in ``__init__``; a provider switch (or
        a changed ``models.json`` base-url override) must not leave it querying
        the previous endpoint. Uses the same resolution order as
        :meth:`_vllm_base_url` and the one-shot path.
        """
        self._cw_resolver.rebind_endpoints(
            ollama_base_url=self.config.ollama_base_url or "http://localhost:11434",
            openrouter_api_key=self.config.openrouter_api_key,
            vllm_base_url=self._vllm_base_url() or "http://localhost:8000/v1",
        )

    def _apply_context_config(self) -> None:
        """Project the E1 context-management settings onto the middlewares.

        Called from ``__init__`` and from every path that mutates
        provider/model/MCP state (via ``_rebuild_engine``) or the
        compact mode (``/compact on|off|<mode>``):

        - ``compact_mode`` "off" disables *automatic* compaction only —
          manual ``/compact`` keeps working.
        - threshold / min_keep come straight from the config (``load_config``
          already applied the mode presets to values the user left unset).
        - the offload middleware reflects the ``offload_*`` settings and
          ``offload_tool_outputs`` toggles it in or out of the chain.
        """
        self.summarizer.threshold = self.config.compact_threshold
        self.summarizer.min_keep_messages = self.config.compact_min_keep_messages
        self.summarizer.auto_enabled = self.config.compact_mode != "off"

        self.offload.max_chars = self.config.offload_max_chars
        self.offload.head_chars = self.config.offload_head_chars
        self.offload.tail_chars = self.config.offload_tail_chars
        self.offload.output_dir = self.config.compacted_dir
        # F-51: retention knobs (TTL / quota) are projected onto the
        # middleware's policy so a config change applies to the next
        # automatic cleanup.
        self.offload._retention = RetentionPolicy(
            max_age_days=self.config.offload_ttl_days,
            max_total_mb=float(self.config.offload_max_mb),
        )

    def _rebuild_engine(self) -> None:
        """(Re)build chat client, tool registry, plugins and the engine.

        Called from ``__init__`` and from every command that mutates
        provider/model/MCP state. The summarizer's provider/model fields
        are also refreshed so token estimation and context-window
        resolution stay accurate.

        The previous runtime (chat client + engine plugins) is closed:
        plugins that expose ``aclose`` (e.g. the MCP plugin with its
        pooled sessions) are closed asynchronously on the running loop;
        without a loop the synchronous ``cleanup()`` fallback is used.
        """
        old_chat = getattr(self, "chat", None)
        old_engine = getattr(self, "engine", None)
        old_plugins = (
            list(getattr(old_engine, "_loaded_plugins", [])) if old_engine else []
        )
        self._sync_modality_pins()
        self.chat = build_chat(self.config)
        # Release the old client's connection pool (e.g. Anthropic SDK
        # holds a persistent httpx.AsyncClient). Schedule on the running
        # loop; no-op on the first call from __init__.
        if old_chat is not None and hasattr(old_chat, "aclose"):
            self._spawn(old_chat.aclose(), "chat:aclose")
        # Release the old engine's plugin resources (e.g. MCP pooled
        # sessions / STDIO subprocesses) so switching model/provider does
        # not leak them. Failures are logged, never fatal to the rebuild.
        if old_plugins:
            try:
                asyncio.get_running_loop()
                # Tracked: shutdown waits for it, and the new providers start
                # only after the old ones closed (R7).
                self._pending_plugin_close = self._spawn(
                    close_plugins(old_plugins), "plugins:close"
                )
            except RuntimeError:
                for plugin in old_plugins:
                    try:
                        plugin.cleanup()
                    except Exception:  # noqa: BLE001
                        _LOGGER.warning(
                            "Could not clean up plugin %r during engine rebuild",
                            getattr(plugin, "name", "?"),
                            exc_info=True,
                        )
        self.summarizer.provider = self.config.provider
        self.summarizer.model = self.config.model
        self.summarizer.vllm_base_url = self._vllm_base_url()
        # Provider-derived internals (tiktoken encoding, resolver endpoints)
        # are built once; refresh them here (see #242).
        self.summarizer.rebind_runtime()
        self._rebind_cw_resolver()
        self._apply_context_config()

        # Shared with the one-shot path: tools, middleware chain, effort
        # scheduler, permission tool hints, summarizer tool schemas and the
        # host-independent sub-agent context (see ``runtime.py``).
        #
        # Agent-controlled compaction (#147): ``compact_context`` is exposed
        # to the *main* engine only (``extra_tools`` stays out of
        # ``tools_dict``), so sub-agents never compact the parent's history.
        # It injects ``do_compact`` (bound below) which does the work here.
        runtime = build_engine_runtime(
            self.config,
            chat=self.chat,
            plugins=self._build_plugin_specs(),
            offload=self.offload,
            summarizer=self.summarizer,
            permission=self.permission_middleware,
            main_model=self.current_model,
            subagent_model=self.subagent_model,
            workspace=str(self._session_cwd()),
            extra_tools=[compact_context, *TASK_TOOLS],
            engine_factory=AgentEngine,
        )
        self.engine = runtime.engine
        # Hands finished background tasks to the agent mid-turn. Inserted
        # before the permission gate, which stays the innermost middleware.
        engine_middlewares = getattr(self.engine, "middlewares", None)
        if isinstance(engine_middlewares, list):
            delivery = TaskDeliveryMiddleware(self.tasks)
            try:
                position = engine_middlewares.index(self.permission_middleware)
            except ValueError:
                position = len(engine_middlewares)
            engine_middlewares.insert(position, delivery)
        self.tools = runtime.tools
        self.tools_dict = runtime.tools_dict
        # Retained so sub-agents inherit the gate (#174/F-01).
        self._middlewares = runtime.middlewares
        self._command_catalog_version += 1
        loaded_plugins = getattr(self.engine, "_loaded_plugins", [])
        try:
            self.command_catalog = build_command_catalog(
                loaded_plugins, version=self._command_catalog_version
            )
            self.tool_render_registry = build_tool_render_registry(
                loaded_plugins, [tool.name for tool in self.engine.tools]
            )
            self.theme_registry = build_theme_registry(loaded_plugins)
        except Exception:
            # AgentEngine has already initialized these plugins. Extension
            # validation must not leak a pool/process/task just because a
            # command, theme, or render spec is invalid during bootstrap.
            for plugin in loaded_plugins:
                try:
                    plugin.cleanup()
                except Exception:  # noqa: BLE001
                    _LOGGER.warning(
                        "Could not clean up plugin %r after extension "
                        "validation failure",
                        getattr(plugin, "name", "?"),
                        exc_info=True,
                    )
            raise
        set_tool_render_registry = getattr(self.sink, "set_tool_render_registry", None)
        if set_tool_render_registry is not None:
            set_tool_render_registry(self.tool_render_registry)

        self.plugin_ui = SinkPluginUiService(
            self.sink,
            resolve_runtime_theme(self.config, self.theme_registry),
            confirmation=self.confirmation,
        )
        self.engine.context.extra["plugin_ui"] = self.plugin_ui
        # #147: the ``compact_context`` tool's injected callable. It runs the
        # agent-controlled compaction in this controller (splicing the
        # engine's in-flight history and queueing the tree-rebase event).
        self.engine.context.extra["do_compact"] = self._compact_inflight
        # Background tasks: ``agent``/``agents`` with ``background: true`` and
        # the ``task_*`` tools reach the session's manager through this.
        self.engine.context.extra["task_manager"] = self.tasks
        # Ctrl+B: running detachable calls (bash, sub-agents, web_fetch) can
        # be sent to the background; see ``detach_running_tools``.
        self.engine.context.extra[DETACHER_KEY] = self.detacher
        # Live sub-agent metrics (E2): the tools create a fresh tracker
        # per call and push it to the front end through this callback
        # (bound to ``sink.on_subagent_progress``).
        self.engine.context.extra["on_subagent_progress"] = (
            self.sink.on_subagent_progress
        )
        # Interactive confirmations (safe_mode bash). None → the tool
        # fails closed (one-shot / non-interactive front ends).
        self.engine.context.extra["bash_confirmation"] = self.confirmation

        # Monitor plugin (I-126): inject a *provider* (callable), not a
        # snapshot — new_session()/load_session() swap the tree without
        # rebuilding the engine, so a static value would go stale. The
        # register_monitor tool injects it via @tool(inject=...) and
        # calls it at registration time.
        self.engine.context.extra["session_id_provider"] = lambda: (
            self._session.tree.session_id
        )
        # Media tools ask which model is active *when they run*: /model can
        # change it mid-session, so this too is a provider, not a snapshot.
        self.engine.context.extra["model_provider"] = lambda: (
            self.config.provider,
            self.current_model,
        )
        # Same idea for the working directory: monitors are scoped to the
        # session's cwd (a front end may move a built session elsewhere).
        cwd_provider = self._session_cwd
        self.engine.context.extra["cwd_provider"] = cwd_provider
        self.engine.context.extra["workspace"] = str(cwd_provider())
        wake_plugins = find_wake_plugins(
            list(getattr(self.engine, "_loaded_plugins", []))
        )
        for plugin in wake_plugins:
            set_cwd = getattr(plugin, "set_cwd_provider", None)
            if callable(set_cwd):
                set_cwd(cwd_provider)

        # (Re)start any running providers from disk: engine rebuilds
        # (/model, /provider, /mcp) kill the previous instance's tasks,
        # and a crash leaves them running on disk. Duck-typed so this
        # stays a no-op when no wake plugin is enabled. Option B (#217):
        # every provider (monitors, background jobs, ...) is resumed.
        self._wake_resume_pending = True
        self._resume_wake_providers()

        # Record what the runtime now reflects, so a later pure model switch
        # can be applied in place (see ``set_model``) instead of rebuilding.
        self._engine_provider = self.config.provider
        self._engine_model = self.current_model

    @property
    def tasks(self) -> TaskManager:
        """The session's background-task manager (created on first use)."""
        manager = self.__dict__.get("_tasks")
        if manager is None:
            manager = TaskManager()
            self.__dict__["_tasks"] = manager
        return manager

    @property
    def detacher(self) -> ToolDetacher:
        """Hands running tool calls to :attr:`tasks` on request (Ctrl+B)."""
        detacher = self.__dict__.get("_detacher")
        if detacher is None:
            detacher = ToolDetacher(self.tasks)
            self.__dict__["_detacher"] = detacher
        return detacher

    def detachable_running(self) -> list[Any]:
        """Tool calls running now that :meth:`detach_running_tools` can move."""
        return self.detacher.live_calls()

    def detach_running_tools(self) -> list[Any]:
        """Send every running detachable call to the background.

        Returns the started :class:`~phoson_cli.tasks.BackgroundTask` records
        (empty when nothing detachable is running).
        """
        return self.detacher.detach_all()

    @property
    def goals(self) -> GoalManager:
        """The long-running goals of this controller (``/goal``)."""
        return self._goals

    def _rebase_goal_costs(self) -> None:
        """The session (and its cost total) changed: re-anchor goal spending."""
        goals = self.__dict__.get("_goals")
        if goals is not None:
            goals.rebase_costs(self._session.tree.session_id)

    def _goals_changed(self) -> None:
        """A goal changed: make sure the wake loop runs to drive it."""
        try:
            self.start_monitor_wake_loop()
        except RuntimeError:  # no running loop (sync caller): next turn starts it
            pass

    async def _run_goal_review(self, prompt: str) -> str:
        """Run the independent goal reviewer: a fresh, tool-limited sub-agent.

        It shares nothing with the main conversation except the project on
        disk. Tools are the read/search/run set (no write/patch, no nested
        agents); the permission gate still applies to every call.
        """
        from .tools.subagent import SubagentProgressTracker, _run_one_subagent

        extra = self.engine.context.extra
        available = extra.get("available_tools") or {}
        names = ("read_file", "list_dir", "grep", "glob", "bash", "web_fetch")
        tools = [available[name] for name in names if name in available]
        model = self.subagent_model or self.current_model
        # Track the reviewer's spend: it runs outside the main stream, so
        # nothing else would count it against the goal budget or the session.
        tracker = SubagentProgressTracker()
        index = tracker.register("goal review")
        tracker.start(index)
        try:
            text, _fallback = await _run_one_subagent(
                task=prompt,
                chat=self.chat,
                selected_tools=tools,
                model=model,
                max_iterations=self.config.max_iterations,
                timeout_seconds=3600,
                fallback_model=self.current_model,
                progress=tracker,
                index=index,
                middlewares=extra.get("middlewares"),
                safe_mode=bool(extra.get("safe_mode", False)),
                bash_confirmation=extra.get("bash_confirmation"),
                plugin_ui=extra.get("plugin_ui"),
                workspace=extra.get("workspace"),
                cwd_provider=extra.get("cwd_provider"),
            )
        finally:
            # Counted even when the review fails or is cancelled midway.
            self._session.metrics.total_cost_usd += tracker.tasks[index].cost_usd
        return text

    def _wake_providers(self) -> list[Any]:
        """Loaded wake plugins plus the background-task manager."""
        providers = [*getattr(self.engine, "_loaded_plugins", []), self.tasks]
        goals = self.__dict__.get("_goals")
        return [*providers, goals] if goals is not None else providers

    def _session_cwd(self) -> str:
        """Working directory of the active session (scopes the monitors)."""
        return str(self._session.tree.cwd or Path.cwd())

    async def _session_env_block(self) -> str:
        """The git ``# Environment`` block, resolved once per session + cwd.

        ``git status`` changes as soon as the agent touches a new file, and
        the system prompt leads every request: re-reading it each turn would
        miss the provider's prompt cache for the entire conversation. The
        snapshot is retaken only when the session or its cwd changes (new,
        loaded or moved session); an empty block (no repo, or git failed) is
        not frozen. git runs off the event loop so a slow or
        hung repo cannot stall the token stream (Windows: a cold git spawn
        is hundreds of ms).
        """
        key = (self._session.tree.session_id, self._session_cwd())
        # getattr: controllers built via ``__new__`` (tests) skip __init__.
        snapshot = getattr(self, "_env_block_snapshot", None)
        if snapshot is not None and snapshot[:2] == key:
            return snapshot[2]
        # force: a new snapshot is a fresh read, never the per-directory TTL
        # cache, which may predate this session. Runs once per session (plus
        # once per turn outside a repo, where turns are seconds apart anyway).
        block = await asyncio.to_thread(_git_env_block, Path(key[1]), True)
        # Freeze only a real snapshot. "" is either "not a repo" (stable, so
        # re-reading keeps the prompt identical) or a failed git read, which
        # must not become the session's permanent baseline: retry next turn.
        # An empty read also drops a snapshot left by an earlier key, so the
        # estimator never falls back to another directory's block.
        self._env_block_snapshot = (*key, block) if block else None
        return block

    def _cached_env_block(self, session: SessionState) -> str | None:
        """The frozen block for ``session`` + its cwd, else ``None``.

        ``None`` (before the first turn, or after the session moved to another
        directory) makes the caller read the block live.
        """
        snapshot = getattr(self, "_env_block_snapshot", None)
        key = (session.tree.session_id, str(session.tree.cwd or Path.cwd()))
        if snapshot is not None and snapshot[:2] == key:
            return snapshot[2]
        return None

    def _resume_wake_providers(self) -> None:
        """Schedule ``ensure_started()`` on every wake provider, once.

        Needs a running loop; without one (controller built in a worker
        thread or a sync bootstrap) the flag stays set and the next call
        from the loop does the work.
        """
        if not self._wake_resume_pending:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._wake_resume_pending = False
        for plugin in find_wake_plugins(
            list(getattr(self.engine, "_loaded_plugins", []))
        ):
            ensure = getattr(plugin, "ensure_started", None)
            if ensure is None:
                continue
            self._spawn(
                self._start_after_close(ensure),
                f"wakes:{getattr(plugin, 'name', 'plugin')}:ensure_started",
            )

    def _spawn(self, coro: Any, name: str) -> asyncio.Task | None:
        """Run ``coro`` in the background, tracked so nothing is lost (R7).

        The task is kept until it finishes (a bare ``create_task`` can be
        garbage-collected mid-flight and its errors were never retrieved),
        failures are logged, and :meth:`shutdown` waits for what is left.
        Without a running loop the coroutine is closed and ``None`` returned.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return None
        task = loop.create_task(coro, name=name)
        jobs = self.__dict__.setdefault("_background_jobs", set())
        jobs.add(task)

        def _done(finished: asyncio.Task) -> None:
            jobs.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                _LOGGER.warning(
                    "Background job %s failed", name, exc_info=finished.exception()
                )

        task.add_done_callback(_done)
        return task

    async def _start_after_close(self, ensure: Any) -> None:
        """Start a wake provider once the previous engine's plugins closed.

        Starting the new instance while the old one is still closing let the
        old instance's teardown race the new reapers (jobs ended "orphaned").
        """
        pending = self.__dict__.get("_pending_plugin_close")
        if pending is not None and not pending.done():
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(pending)
        await ensure()

    async def shutdown(self) -> None:
        """Release the chat client and any loaded engine plugins.

        Idempotent. Called by front ends on exit (classic REPL on EOF,
        front end on shutdown) so no HTTP pools or MCP subprocesses
        outlive the session.
        """
        # Stop the autonomous monitor wake loop first: it must not start
        # a wake turn after the front end is gone. Monitors stay
        # registered on disk and the next host resurrects them (I-126).
        if self._monitor_wake_task is not None and not self._monitor_wake_task.done():
            self._monitor_wake_task.cancel()
            try:
                await self._monitor_wake_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._monitor_wake_task = None
        # The warm-up only saves time: cancel it rather than wait for an MCP
        # refresh to finish (it may be talking to a slow server).
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
            try:
                await self._warmup_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._warmup_task = None
        # Background tasks die with the session (sub-agents cannot resume).
        await self.tasks.shutdown()
        # Goals stay on disk; an unfinished review is re-armed on next load.
        goals = self.__dict__.get("_goals")
        if goals is not None:
            await goals.aclose()
        # Let tracked housekeeping (old clients / plugins closing) finish, so
        # quitting right after a rebuild cannot leave MCP servers running.
        pending = list(self.__dict__.get("_background_jobs", ()))
        if pending:
            await asyncio.wait(pending, timeout=10)
        # Let the one-shot LLM title task finish (and persist) before the chat
        # client closes, so no task outlives the session.
        await self.titles.aclose()
        plugins = list(getattr(self.engine, "_loaded_plugins", []))
        if plugins:
            await close_plugins(plugins)
        aclose = getattr(self.chat, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Could not close chat client on shutdown")

    # ── Run lifecycle ─────────────────────────────────────────────────────

    def add_shell_context(
        self, command: str, output: str, *, error: str | None = None
    ) -> None:
        """Queue a user-run shell command for the model's next message."""
        self._pending_shell.append(
            ShellContext(command=command, output=output, error=error)
        )

    @property
    def pending_shell_count(self) -> int:
        """Shell outputs waiting to be sent with the next message."""
        return len(self._pending_shell)

    def _build_user_message(self, user_input: str) -> Message:
        """Flush pending attachments, expand ``@file`` mentions, build the Message.

        The message the model receives is the user's raw text (so the
        ``@mention`` tokens stay visible in context) followed by the blocks
        each mention resolved to — inlined text for code/data files, native
        media blocks for images/audio/video/pdf (same blocks ``/attach``
        builds). Mentions that do not resolve are left as literal text and
        reported to the user, never silently dropped. Queued shell-mode
        outputs follow as one text block per command.
        """
        pending_blocks: list[ContentBlock] = []
        if self.attachments:
            media_blocks = list(self.attachments.flush())
            self.sink.on_attachments(
                [block.source.split("file://", 1)[-1] for block in media_blocks]
            )
            pending_blocks = list(media_blocks)

        mention_blocks: list[ContentBlock] = []
        if user_input:
            if FEEDBACK_OPEN in user_input:
                # Goal wake: reviewer feedback is model-written, so it travels
                # as untrusted text; the objective stays the user's.
                pending_blocks[0:0] = [
                    TextBlock(text=part, untrusted=untrusted)
                    for part, untrusted in split_untrusted(user_input)
                    if part
                ]
            else:
                pending_blocks.insert(0, _text_block(user_input))
            expanded = expand_file_mentions(user_input, cwd=Path.cwd())
            mention_blocks = list(expanded.blocks)
            attached = [
                f"{m.raw[1:]} ({format_file_size(m.path.stat().st_size)})"
                for m in expanded.mentions
                if m.ok
            ]
            if attached:
                self.sink.notify("info", "Attached: " + ", ".join(attached))
            for m in expanded.mentions:
                if not m.ok:
                    self.sink.notify("warn", f"@{m.raw[1:]}: {m.error}")
                elif m.block is not None:
                    warning = provider_compat_warning(
                        m.path.suffix.lower(), self.config.provider, self.current_model
                    )
                    # Only the model-specific verdict: the generic provider
                    # notes are already shown on /attach and would nag here.
                    if warning and "does not accept" in warning:
                        self.sink.notify("warn", f"@{m.raw[1:]}: {warning}")
            if expanded.truncated:
                self.sink.notify(
                    "warn",
                    f"Only the first {MAX_MENTIONS_PER_MESSAGE} @mentions were "
                    "attached.",
                )

        if self._pending_shell:
            mention_blocks.extend(
                _text_block(format_shell_context(entry))
                for entry in self._pending_shell
            )
            self._pending_shell.clear()

        content: str | list[ContentBlock] = (
            pending_blocks + mention_blocks
            if (pending_blocks or mention_blocks)
            else user_input
        )
        return Message(role="user", content=content)

    def _append_user_turn(self, message: Message) -> tuple[str, list[Message]]:
        """Append user message to the tree.

        Returns:
            Tuple of (new_node_id, full conversation path).
        """
        node = self.tree.append(
            parent_id=self.current_node_id,
            message=message,
        )
        self.current_node_id = node.id
        path = self.tree.get_path(self.current_node_id)
        return node.id, path

    def cancel_current(self) -> bool:
        """Cancel the in-flight run, if any. Returns True if one was cancelled."""
        try:
            caller = asyncio.current_task()
        except RuntimeError:
            caller = None
        owner = self._turn_owner_task
        if owner is not None and owner is not caller and not owner.done():
            if not owner.cancelling():
                owner.cancel()
            return True
        stream = self.current_task
        if stream is not None and stream is not caller and not stream.done():
            stream.cancel()
            return True
        return False

    async def _consume_stream(
        self, path: list[Message], config: ModelConfig
    ) -> AgentDoneEvent | AgentErrorEvent:
        """Run the agent stream loop, forwarding events to the sink.

        Returns the terminal event — ``AgentDoneEvent`` on success or
        ``AgentErrorEvent`` when the run failed (auth errors, tool
        failures, max iterations). The engine's contract is that exactly
        one terminal event is emitted; a stream that ends without either
        is a protocol bug and raises ``RuntimeError``.

        Re-raises ``asyncio.CancelledError`` without catching — the caller
        (``run_turn``) handles it so ``base_count`` stays in scope for the
        partial save.
        """
        terminal: AgentDoneEvent | AgentErrorEvent | None = None

        async def consume() -> None:
            nonlocal terminal
            stream = self.engine.stream(path, config)
            try:
                await _drain(stream)
            finally:
                # Close the engine's generator *now*, not whenever GC gets to
                # it: closing runs the engine's own cleanup, which records a
                # "cancelled" result for every in-flight tool call. Without
                # it, a cancel landing mid-checkpoint saved a ``tool_use``
                # with no result and every later turn got a 400 (R1).
                aclose = getattr(stream, "aclose", None)
                try:
                    if aclose is not None:
                        await aclose()
                except Exception:  # noqa: BLE001 - cleanup must not mask the cause
                    _LOGGER.debug("Closing the agent stream failed", exc_info=True)

        async def _drain(stream: Any) -> None:
            nonlocal terminal
            async for event in stream:
                # Creating the task/iterator is not enough: the engine may
                # still be waiting to start with the previous run's history.
                # AgentStartEvent is emitted only after history is initialized.
                if isinstance(event, AgentStartEvent):
                    self._turn_history_initialized = True
                # Live metrics (I-88): fold each completed step into the
                # session totals and refresh the context indicator as the
                # run progresses, not only at the end. The front end's
                # header reads these, so cost and tokens track the run.
                if isinstance(event, AgentStepDoneEvent):
                    self._update_live_metrics(event.step, config)
                if isinstance(event, AgentToolDoneEvent) and event.tool_call_id:
                    self._tool_durations[event.tool_call_id] = event.duration_ms
                self.sink.on_event(event)
                if isinstance(event, (AgentDoneEvent, AgentErrorEvent)):
                    terminal = event
                # Durable mid-turn checkpoints: after the event is rendered,
                # mirror whatever it put in the engine history into the tree
                # and persist it before the next step starts. A hard kill
                # (crash / ``taskkill`` / power loss) then keeps every step
                # that finished instead of losing the whole turn.
                #
                # ``AgentToolStartEvent`` is the moment the engine has already
                # appended the assistant ``tool_use`` message and is about to
                # dispatch a possibly long-running handler: checkpointing here
                # means a kill mid-tool leaves a resumable orphan (#129)
                # instead of silently dropping the model's call.
                # ``terminal is None``: never checkpoint past the terminal event.
                # That event owns the *latched* persistence requirement, so a
                # checkpoint after it would release the latch and downgrade a
                # failing end-of-turn save to a generic operation error.
                if terminal is None and isinstance(
                    event, (AgentToolStartEvent, AgentStepDoneEvent)
                ):
                    if self._mirror_history_into_tree(
                        self.engine.get_partial_history()
                    ):
                        await self._checkpoint()

        self.current_task = asyncio.create_task(consume())
        try:
            await self.current_task
        finally:
            self.current_task = None

        if terminal is None:
            raise RuntimeError(
                "Agent stream ended without a terminal AgentDoneEvent/AgentErrorEvent"
            )
        return terminal

    def _update_live_metrics(self, step: "RunStep", config: ModelConfig) -> None:
        """Fold one completed step into the live session metrics (I-88).

        Called from :meth:`_consume_stream` as each
        :class:`AgentStepDoneEvent` arrives, so the header's cost and
        token indicators track the run in real time. Cost/token totals
        are accumulated here (once, per step) — :meth:`_finalize_run`
        must NOT re-add them, or every step would be counted twice.

        The context indicator is refreshed against the engine's
        in-flight history (the same conservative estimate the auto-
        compact gate uses), not the tree — the tree is only updated at
        the end of the run.
        """
        self.session_metrics.add_run_step(step)
        self._context_tokens = self._estimate_in_flight(config)

    def _estimate_in_flight(self, config: ModelConfig) -> int:
        """Conservative token estimate of the engine's in-flight history.

        Mirrors :meth:`estimate_active_path` but reads the engine's live
        history (which includes the current run's messages before they
        land in the tree) so the header tracks the run as it happens.
        """
        history = self.engine.get_partial_history()
        return self.summarizer.estimate_request(
            history,
            system=config.system,
            tools=self.summarizer.tool_definitions,
        )

    def _mirror_history_into_tree(self, history: list[Message]) -> bool:
        """Append the engine history's unsynced tail to the tree.

        ``_synced_history_count`` records how many messages of the engine's
        in-flight history are already mirrored, which makes this safe to
        call repeatedly *during* a run: each call appends only what is new,
        so the mid-turn checkpoints and the terminal
        :meth:`_finalize_run` / :meth:`_append_partial_history` paths never
        duplicate a message.

        A mid-run compaction is handled first: the compacted history is
        grafted as a fresh branch off the root
        (:meth:`_rebase_after_compaction`) and the counter jumps to its
        length, since the engine's history no longer lines up with the
        tree's old path.

        Returns:
            True when the tree changed (messages appended or rebased).
        """
        if self._rebase_after_compaction(history):
            self._synced_history_count = len(history)
            return True
        if len(history) <= self._synced_history_count:
            return False
        start = self._synced_history_count
        self._synced_history_count = len(history)
        new_messages = _drop_env_context(history[start:])
        if not new_messages:
            return False
        created = self.tree.append_many(self.current_node_id, new_messages)
        stamp_tool_durations(created, self._tool_durations)
        self.current_node_id = created[-1].id
        return True

    def _finalize_run(self, done_event: AgentDoneEvent, base_count: int) -> None:
        """Append new messages to tree and refresh the context indicator.

        Session metrics (cost/tokens/steps) are already accumulated live
        in :meth:`_update_live_metrics` as each step completes (I-88) —
        re-adding ``done_event.result.steps`` here would double-count
        every step, so this only updates the tree and the final context
        indicator (from the now-committed tree path).
        """
        # ``base_count`` is only a floor: during a real run the mid-turn
        # checkpoints have already advanced the counter past it, while
        # direct callers (tests) that bypass ``_execute_turn`` still pass
        # the tree's starting length.
        self._synced_history_count = max(self._synced_history_count, base_count)
        self._mirror_history_into_tree(done_event.result.history)
        self._context_tokens = self.estimate_active_path()

    def _append_partial_history(self, base_count: int) -> None:
        """Mirror the engine's partial history tail into the tree.

        Updates ``current_node_id`` to the last appended node. ``base_count``
        is only a floor: during a real run the running
        ``_synced_history_count`` (advanced by the mid-turn checkpoints)
        already covers it, so nothing is appended twice.
        """
        self._synced_history_count = max(self._synced_history_count, base_count)
        self._mirror_history_into_tree(self.engine.get_partial_history())

    def _rebase_after_compaction(self, history: list[Message]) -> bool:
        """Rebase the tree onto a compacted engine history (I-91).

        When a mid-run auto-compaction (or the emergency 400 rescue)
        spliced the engine's history, the tree's active path no longer
        matches it — appending the tail would duplicate the compacted
        messages. The fix mirrors the manual ``/compact``: graft the
        compacted history as a **new branch off the root** (the old
        branch stays intact, visible via ``/tree``) and move the cursor
        to its last node.

        Returns:
            True when a rebase happened (the caller must not also append
            the history tail).
        """
        compact_events = self.summarizer.pop_compact_events()
        if not compact_events:
            return False
        if not history:
            return False
        created = self.tree.append_many(None, _drop_env_context(history))
        stamp_tool_durations(created, self._tool_durations)
        self.current_node_id = created[-1].id
        self._context_tokens = self.estimate_active_path()
        self.sink.notify(
            "info",
            f"Context auto-compacted ({compact_events[0].original_tokens} → "
            f"{compact_events[0].compacted_tokens} tokens, "
            f"{compact_events[0].messages_removed} messages summarized).",
        )
        return True

    def estimate_active_path(self, session: SessionState | None = None) -> int:
        """Conservative token estimate of the active path (I-91).

        Counts messages + system prompt + tool schemas — the same number
        the auto-compact gate uses, so the header indicator never lags
        behind the gate.
        """
        target = session or self._session
        path = target.tree.get_path(target.current_node_id)
        return self.summarizer.estimate_request(
            path,
            system=build_system_prompt(
                engine_prompt_tools(self.engine),
                # Same frozen block the next request will carry, once the
                # session has made one; before that, a live read is fine.
                env_block=self._cached_env_block(target),
                surface=getattr(self.config, "surface", "cli"),
                openui_catalog=getattr(self.config, "openui_catalog", None),
            ),
            tools=self.summarizer.tool_definitions,
        )

    def refresh_context_estimate(self) -> None:
        """Re-estimate the context size after the cursor moved (rewind/jump)."""
        self._context_tokens = self.estimate_active_path()

    def _persist_run_reasoning(self) -> None:
        """Attach captured reasoning to the last assistant node on the path.

        Stored in ``node.metadata["reasoning"]`` (a generic, backward
        compatible dict) so it survives session resume and can be
        expanded later (Ctrl+T in the classic REPL, a collapsible in
        the TUI).
        """
        reasoning = self.sink.take_reasoning()
        if not reasoning or self.current_node_id is None:
            return
        node = self.tree.nodes.get(self.current_node_id)
        if node is not None and node.message.role == "assistant":
            node.metadata["reasoning"] = reasoning

    def _set_run_status(self, status: str, run_id: str | None = None) -> None:
        """Record the run status on the tree before the next save (#129).

        ``active`` is set at turn start (before anything is awaited, so a
        crash mid-run leaves it on disk); ``completed``/``aborted`` are
        set on the terminal paths. ``run_id`` identifies the run for
        forensics. Best-effort: the value is only meaningful once
        :meth:`_save_session` persists it.
        """
        self.tree.status = status
        if run_id is not None:
            self.tree.last_run_id = run_id

    async def _save_session(self) -> None:
        self.titles.ensure_title()
        # #129: persist the run status with the metrics so ``bg list`` and
        # resume can tell a clean finish from a crash. The tree fields are
        # the source of truth (set by _set_run_status / load_session);
        # legacy metrics dicts carry no status, so save_meta passes None
        # and leaves the tree's value in place.
        meta = {
            **self.session_metrics.to_meta(),
            "status": self.tree.status,
            "last_run_id": self.tree.last_run_id,
        }
        save_with_meta = getattr(self.storage, "save_with_meta", None)
        if save_with_meta is not None:
            # One write instead of write + re-read + write (R5).
            await save_with_meta(self.tree, meta)
            return
        await self.storage.save(self.tree)
        await self.storage.save_meta(self.tree.session_id, meta)

    async def _checkpoint(self) -> None:
        """Persist a durability-critical checkpoint of the in-flight turn.

        The messages being written are already on the tree, so the save is
        protected while it is in flight: a cancellation that lands inside it
        is *deferred* instead of interrupting the write
        (``protect_persistence``), and a failure is reported as a persistence
        failure rather than as a generic operation error — the front end
        tells the two apart by exactly that flag (``_finish_operation`` in
        ``fullscreen/app.py``).

        The requirement is released once the save has landed, so Ctrl+C keeps
        cancelling an ordinary mid-turn turn instead of being swallowed for
        the rest of it. A *failure* deliberately leaves the flag set: the
        turn never reached disk.

        Both callbacks are optional so unit tests and the classic REPL, which
        drive the controller with a minimal sink, keep working.
        """
        protect = getattr(self.sink, "protect_persistence", None)
        if callable(protect):
            protect()
        await self._save_session()
        release = getattr(self.sink, "release_persistence", None)
        if callable(release):
            release()

    async def run_turn(self, user_input: str) -> RunOutcome:
        """Execute one agent turn (run, persist, notify the sink).

        All user-visible effects go through the sink; the tree, metrics
        and session storage are updated in every terminal state:

        - done:      new messages appended, reasoning persisted, saved.
        - error:     partial history + reasoning persisted, saved, and
                     an auth error produces an actionable warning.
        - cancelled: same as error (partial progress saved).

        Serialized against autonomous monitor-wake turns via
        ``_turn_lock`` (the engine is single-flight).
        """
        # A front end that never started the wake loop (or built this
        # controller off the loop) still gets autonomous wakes from here on.
        self.start_monitor_wake_loop()
        async with self._turn_lock:
            owner = asyncio.current_task()
            self._turn_owner_task = owner
            self._turn_in_progress = True
            outcome: RunOutcome = RunOutcome(status="error")
            try:
                # Fold wakes that arrived while the user was composing into
                # this message; autonomous wakes only run while idle.
                wake_batches = await drain_all_wakes(
                    self._wake_providers(),
                    self._session.tree.session_id,
                )
                wake_events = [
                    event for _plugin, events in wake_batches for event in events
                ]
                wake_header = _render_wake_batches(wake_batches)
                if wake_events:
                    self.sink.notify(
                        "info",
                        f"{len(wake_events)} wake(s) delivered with your message.",
                    )
                outcome = await self._execute_turn(
                    user_input, wake_events, "user", wake_header=wake_header
                )
                return outcome
            except asyncio.CancelledError:
                outcome = RunOutcome(status="cancelled")
                return outcome
            finally:
                self._notify_turn_end(outcome)
                self._turn_in_progress = False
                if self._turn_owner_task is owner:
                    self._turn_owner_task = None

    async def _execute_turn(
        self,
        user_input: str,
        wake_events: list[Any] | None = None,
        source: str = "user",
        wake_header: str | None = None,
    ) -> RunOutcome:
        """Run one turn built from ``user_input`` (+ optional wake header).

        ``source`` only names the trigger (``user`` or ``monitor``); the
        sink sees both through the same ``on_user_message`` channel so the
        front ends render autonomous wake turns exactly like typed ones.
        ``wake_header`` is a pre-rendered multi-provider header; when omitted
        the monitor composer is used for ``wake_events`` (back-compat).
        """
        effective_input = user_input
        if wake_events:
            if wake_header is not None:
                header = wake_header
            elif render_wake_message is not None:
                header = render_wake_message(wake_events)
            else:  # pragma: no cover — package always ships in the wheel
                header = "[MONITOR EVENTS] " + "; ".join(
                    f"{e.monitor} ({e.kind})" for e in wake_events
                )
            effective_input = header + "\n\n" + user_input if header else user_input

        # The engine survives /new and session loads. Its partial history
        # belongs to an earlier run until this turn observes AgentStartEvent.
        self._turn_history_initialized = False
        self._tool_durations = {}
        # The session is created the moment the first message starts a run:
        # from here on it is real (shown in the header, persisted on save).
        self._session_started = True
        user_message = self._build_user_message(effective_input)
        _node_id, path = self._append_user_turn(user_message)
        base_count = len(path)
        # Everything up to and including the user turn is on the tree; the
        # engine's history starts from this same path, so the sync counter
        # starts aligned with it.
        self._synced_history_count = base_count

        # Retained reasoning (IMPROVEMENTS.md E1): register the current
        # path's captured reasoning so an auto-compaction mid-run can fold
        # it into the summary (chain of thought, not just conclusions).
        # Cleared when the run ends, whatever the terminal state.
        self.summarizer.set_retained_reasoning(path, self._path_reasoning_map(path))

        # Drop compaction events queued by a *previous* turn or a manual
        # /compact — only compactions that happen during THIS run should
        # trigger the tree rebase in _finalize_run (I-91).
        self.summarizer.pop_compact_events()

        self.sink.on_user_message(effective_input, user_message)

        # Identify and mark the run before the first post-append await. If
        # preparation is cancelled, the shared abort path persists this turn
        # with the same run id and an aborted status.
        run_id = uuid.uuid4().hex
        self._set_run_status(STATUS_ACTIVE, run_id)

        try:
            # First durable checkpoint: the user turn and the ``active``
            # status reach disk before the first LLM call, so a hard kill at
            # any point from here keeps the prompt (and leaves the session
            # orphan-checkable on the next resume — #129).
            await self._checkpoint()
            # Mirror the *visible* tool set (masking-aware, #148) into the
            # summarizer at run start so the in-flight estimate and the
            # auto-compact gate count what the LLM actually receives — the
            # masked tail stays out of both.
            self.summarizer.tool_definitions = [
                ToolDefinition(
                    name=tool.name,
                    description=tool.description,
                    parameters=tool.parameters,
                )
                for tool in engine_visible_tools(self.engine)
            ]
            config = ModelConfig(
                model=self.current_model,
                system=build_system_prompt(
                    engine_prompt_tools(self.engine),
                    env_block=await self._session_env_block(),
                    project=Path(self._session_cwd()),
                    surface=getattr(self.config, "surface", "cli"),
                    openui_catalog=getattr(self.config, "openui_catalog", None),
                ),
                # Stable per-conversation key: OpenRouter uses it for sticky
                # routing so the upstream prompt cache stays warm (G2 / #69).
                session_id=self._session.tree.session_id,
                # Reasoning effort, thinking replay (#134: None = the adapter
                # decides) and output cap, shared with one-shot mode.
                **model_request_options(self.config),
            )

            await self._refresh_context_window()
            self._context_tokens = self.estimate_active_path()

            terminal_event = await self._consume_stream(path, config)
        except asyncio.CancelledError:
            return await self._abort_turn(base_count)
        except Exception as exc:  # noqa: BLE001 - R2: never leave a broken tree
            await self._fail_turn(base_count, exc)
            raise

        if isinstance(terminal_event, AgentErrorEvent):
            self.summarizer.clear_retained_reasoning()
            # The sink already showed the error panel. Persist what exists
            # (the user turn, plus any steps that succeeded before the
            # failure) so the conversation is not lost and can be retried
            # or /undo'd.
            if self._turn_history_initialized:
                self._append_partial_history(base_count)
            self._repair_cursor_orphans()
            self._persist_run_reasoning()
            self._set_run_status(STATUS_ABORTED)
            await self._save_session()
            if terminal_event.code == "auth":
                self.sink.notify(
                    "warn",
                    "Check your credentials — run /setup or set the "
                    "provider API key env var.",
                )
            return RunOutcome(status="error", error_code=terminal_event.code)

        self._finalize_run(terminal_event, base_count)
        self._persist_run_reasoning()
        self.summarizer.clear_retained_reasoning()
        self._set_run_status(STATUS_COMPLETED)
        await self._save_session()
        # #55 follow-up: after a completed turn (and only then), upgrade the
        # heuristic title with a model-generated one in the background. The
        # tree is already saved, so the task's save_meta is safe; the turn
        # end is never blocked by the call.
        self.titles.schedule_llm_title()
        # #167: cue the terminal when a run finishes (TTY-gated; "off" is a
        # no-op). Covers both interactive front ends and monitor-wake turns
        # since they all flow through run_turn.
        from phoson_cli.notify import notify_run_done

        notify_run_done(
            getattr(self.config, "notify_on_completion", "off"),
            "done",
            title="Phoson finished",
        )
        return RunOutcome(
            status="done",
            final_content=terminal_event.result.final_content,
        )

    async def _abort_turn(self, base_count: int) -> RunOutcome:
        """Persist all progress after cancellation at any post-append await."""
        protect = getattr(self.sink, "protect_persistence", None)
        if callable(protect):
            protect()
        self.summarizer.clear_retained_reasoning()
        self.sink.flush_line()
        self.sink.capture_partial_reasoning()
        if self._turn_history_initialized:
            self._append_partial_history(base_count)
        self._repair_cursor_orphans()
        self._persist_run_reasoning()
        self._set_run_status(STATUS_ABORTED)
        await self._save_session()
        self.sink.notify("warn", "Partial progress saved.")
        return RunOutcome(status="cancelled")

    async def _fail_turn(self, base_count: int, exc: BaseException) -> RunOutcome:
        """Keep the session usable after an unexpected error mid-turn (R2).

        A failed checkpoint save (disk full, a Windows file lock), a bug in a
        sink or a plugin used to escape the turn with the tree ending on a
        ``tool_use`` and status ``active``: the next turn then sent an
        unpaired call and got a 400. Like a cancel, this keeps what finished,
        closes any unanswered tool call and saves best-effort — then the
        error is re-raised unchanged, so front ends keep their handling of it
        (the TUI's "could not save" path and protected exit).
        """
        _LOGGER.error("Turn failed: %s", exc, exc_info=exc)
        self.summarizer.clear_retained_reasoning()
        try:
            self.sink.flush_line()
        except Exception:  # noqa: BLE001 - reporting must not fail again
            pass
        if self._turn_history_initialized:
            try:
                self._append_partial_history(base_count)
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Could not keep the partial turn", exc_info=True)
        self._repair_cursor_orphans()
        self._set_run_status(STATUS_ABORTED)
        try:
            await self._save_session()
        except Exception:  # noqa: BLE001 - the original error is what matters
            _LOGGER.warning("Could not save the session after a failure", exc_info=True)
        raise exc

    def _repair_cursor_orphans(self) -> None:
        """Answer any tool call the active path leaves without a result.

        Idempotent (see :func:`orphan_recovery`); moves the cursor to the
        recovery node so the next turn continues from a valid history.
        """
        node_id = self._session.current_node_id
        if node_id is None:
            return
        try:
            path = self._session.tree.get_node_path(node_id)
        except (ValueError, KeyError):
            return
        before = len(path)
        orphan_recovery(path)
        if len(path) == before:
            return
        recovery = path[-1]
        if recovery.id not in self._session.tree.nodes:
            self._session.tree.add_node(recovery)
        self._session.current_node_id = recovery.id

    # ── Autonomous monitor wake (I-126) ──────────────────────────────────

    def start_warmup(self) -> None:
        """Run the startup work deferred past the first paint (once).

        Front ends call this once the event loop runs. After a short pause
        for the first frame it imports the provider SDK and loads the token
        estimator's tables in a worker thread (the first turn would pay for
        both), then refreshes the MCP tool lists the engine was built from
        the cache with. A changed list is announced; it applies from the
        next engine build.
        """
        if self._warmup_task is not None:
            return
        self._warmup_task = asyncio.get_running_loop().create_task(
            self._warmup(), name="startup:warmup"
        )

    async def _warmup(self) -> None:
        await asyncio.sleep(_WARMUP_DELAY_S)
        await asyncio.to_thread(self._prewarm_runtime)
        for plugin in list(getattr(self.engine, "_loaded_plugins", [])):
            refresh = getattr(plugin, "refresh_tool_cache", None)
            if refresh is None:
                continue
            try:
                changed = await refresh()
            except Exception:  # noqa: BLE001 - a refresh only saves time
                _LOGGER.warning("MCP tool cache refresh failed", exc_info=True)
                continue
            if changed:
                self.sink.notify(
                    "info",
                    "MCP tools changed on "
                    + ", ".join(changed)
                    + "; restart (or change any /mcp setting) to load them.",
                )

    def _prewarm_runtime(self) -> None:
        """Pay the first turn's one-time costs now (runs in a worker thread)."""
        from phoson_agent.plugins.summarizer import TokenEstimator

        for prewarm in (
            self.chat.prewarm,
            # Per-run tool weight (default encoding) and the compaction gate.
            TokenEstimator().prewarm,
            TokenEstimator.for_provider(self.config.provider).prewarm,
        ):
            try:
                prewarm()
            except Exception:  # noqa: BLE001 - the first turn will retry
                _LOGGER.debug("Startup prewarm step failed", exc_info=True)

    def start_monitor_wake_loop(self) -> None:
        """Start the autonomous wake loop (no-op when disabled/already up).

        The loop is what *reactivates the agent while idle*: when a
        monitor fires and no run is in flight, the pending wakes trigger
        a turn of their own — no user message required. Front end entry
        points call this once the event loop is running (the controller's
        ``__init__`` runs before the loop in the classic REPL, where
        tasks cannot be created yet); ``run_turn`` also calls it, so a
        front end that forgets still recovers on its first turn. It also
        resumes the providers a loop-less build could not start.
        """
        self._resume_wake_providers()
        # ``__dict__``: partial controllers built without ``__init__`` (tests).
        goals = self.__dict__.get("_goals")
        # Gate on the providers actually loaded, not on the ``enable_*``
        # flags: a wake plugin listed in ``[defaults].plugins`` (the wizard
        # and the desktop app load it that way) has its flag off, and the
        # loop never started — its wakes waited for the next user message.
        if (
            not find_wake_plugins(list(getattr(self.engine, "_loaded_plugins", [])))
            and not self.tasks.tasks()
            and not (goals is not None and goals.has_active())
        ):
            return
        if self._monitor_wake_task is not None and not self._monitor_wake_task.done():
            return
        self._monitor_wake_task = asyncio.create_task(
            self._monitor_wake_loop(),
            name="monitors:wake-loop",
        )

    def _peek_pending_wakes(self, plugin: Plugin) -> list[Any]:
        """Non-destructive peek at pending wakes for the current session."""
        peek = getattr(plugin, "pending_wakes", None)
        if peek is None:
            return []  # plugin build without the non-destructive view
        try:
            return list(peek(self._session.tree.session_id) or [])
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Could not peek monitor wakes", exc_info=True)
            return []

    async def _monitor_wake_loop(self) -> None:
        """Re-activate the agent from pending wakes while it is idle.

        - While a run is in flight (``is_running``) or a user turn holds
          ``_turn_lock``, the loop does nothing: wakes that arrive then
          are drained by the user turn itself (``run_turn``).
        - Otherwise each wake batch becomes an autonomous turn whose user
          message is the ``[MONITOR EVENTS]`` header, so the front ends
          render it like any typed turn.
        - The drain happens *inside* the turn lock: if a user turn ran in
          the meantime it already consumed the wakes and this tick is a
          no-op. The loop is cancelled on shutdown.
        """
        while True:
            try:
                await self._wake_loop_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — a broken tick must never
                # kill the loop: the next tick re-evaluates.
                _LOGGER.warning("Monitor wake loop tick failed", exc_info=True)
            await asyncio.sleep(self._wake_poll_seconds)

    async def _wake_loop_tick(self) -> None:
        """One poll of the autonomous wake loop (see the loop's docstring)."""
        plugins = self._wake_providers()
        # Follow a working-directory change: scoped providers swap their
        # running watchers to the session's current cwd.
        for plugin in find_wake_plugins(plugins):
            reconcile = getattr(plugin, "reconcile_scope", None)
            if reconcile is not None:
                await reconcile()
        if self.is_running:
            return
        if not has_pending_wakes(plugins, self._session.tree.session_id):
            return
        wake_turn = self._run_wake_turn(plugins)
        if self._operation_starter is not None:
            task = self._operation_starter(wake_turn, "wake")
            if task is not None:
                owner = asyncio.current_task()
                result = None
                try:
                    result = await task
                except asyncio.CancelledError:
                    if owner is not None and owner.cancelling():
                        raise
                    # The delegated wake operation was cancelled by the user;
                    # the monitor owner remains alive for the next poll.
                if owner is not None and owner.cancelling():
                    # The child may have converted cancellation into a saved
                    # RunOutcome. Owner cancellation still means shutdown.
                    raise asyncio.CancelledError
                error = getattr(result, "error", None)
                if error is not None:
                    raise error
            return
        task = asyncio.create_task(wake_turn)
        owner = asyncio.current_task()
        try:
            await task
        except asyncio.CancelledError:
            if owner is not None and owner.cancelling():
                raise

    async def _run_wake_turn(self, plugins: list[Plugin]) -> RunOutcome | None:
        """Drain and execute one autonomous wake while holding the turn lock.

        Returns the turn's outcome, or ``None`` when a user turn consumed
        the wakes first (nothing ran). Front ends that wrap wake turns via
        ``set_operation_starter`` use it to close their own turn UI.
        """
        async with self._turn_lock:
            owner = asyncio.current_task()
            self._turn_owner_task = owner
            self._turn_in_progress = True
            outcome: RunOutcome | None = None
            try:
                wake_batches = await drain_all_wakes(
                    plugins, self._session.tree.session_id
                )
                wake_events = [
                    event for _plugin, events in wake_batches for event in events
                ]
                if not wake_events:
                    return None  # a user turn consumed them in the meantime
                # A goal turn already shows its own card: no extra notice.
                goals = self.__dict__.get("_goals")
                if not all(plugin is goals for plugin, _ in wake_batches):
                    self.sink.notify(
                        "info",
                        "Message(s) from other agents — waking the agent."
                        if all(
                            hasattr(plugin, "agent_name") for plugin, _ in wake_batches
                        )
                        else "Background wake(s) received — waking the agent.",
                    )
                wake_header = _render_wake_batches(wake_batches)
                outcome = await self._execute_turn(
                    "", wake_events, source="monitor", wake_header=wake_header
                )
                return outcome
            except asyncio.CancelledError:
                outcome = RunOutcome(status="cancelled")
                raise
            except Exception:
                # A failed turn is an error (back off and retry), not a user
                # interruption: the goal hook must be able to tell them apart.
                outcome = RunOutcome(status="error")
                raise
            finally:
                # Always close the turn for plugins (a no-op drain still
                # resets their per-turn state, e.g. the peers presence).
                self._notify_turn_end(outcome or RunOutcome(status="cancelled"))
                self._turn_in_progress = False
                if self._turn_owner_task is owner:
                    self._turn_owner_task = None

    def _notify_turn_end(self, outcome: RunOutcome) -> None:
        """Tell plugins a turn ended (peers: auto-reply with its answer)."""
        plugins = list(getattr(self.engine, "_loaded_plugins", []))
        for notice in notify_turn_end(plugins, outcome):
            self.sink.notify("info", notice)
        goals = self.__dict__.get("_goals")
        if goals is not None:
            goals.on_turn_end(outcome, self._session.tree.session_id)

    def monitor_status(self) -> str | None:
        """Short status string for active background providers, or ``None``.

        Aggregates every wake provider's optional ``monitor_status()`` hook
        (monitors, background jobs, ...) so the front ends can surface
        "something is running" in a header/prompt without importing the
        packages. In-memory only; safe to call on every paint.
        """
        parts: list[str] = []
        for plugin in find_wake_plugins(self._wake_providers()):
            status_fn = getattr(plugin, "monitor_status", None)
            if status_fn is None:
                continue
            try:
                status = status_fn()
            except Exception:  # noqa: BLE001 — a status probe must never
                # break a paint; degrade to "no indicator".
                _LOGGER.warning("monitor_status() failed", exc_info=True)
                continue
            if status:
                parts.append(status)
        if not parts:
            return None
        return " · ".join(parts)

    # ── Session / model management ────────────────────────────────────────

    def build_system_prompt(self) -> str:
        """System prompt for the next run (built-in + loaded MCP tools)."""
        return build_system_prompt(
            engine_prompt_tools(self.engine),
            project=Path(self._session_cwd()),
            surface=getattr(self.config, "surface", "cli"),
            openui_catalog=getattr(self.config, "openui_catalog", None),
        )

    def _reset_session(self) -> None:
        reset_view = getattr(self.sink, "reset_session_view", None)
        if callable(reset_view):
            reset_view()
        self._session.reset()
        self._rebase_goal_costs()
        self._session.tree.cwd = str(Path.cwd())
        self.attachments.clear()
        self._pending_shell.clear()
        self._context_tokens = 0
        # A fresh session starts untitled: drop the one-shot title state.
        self.titles.reset()
        # Back to "not created yet": the header hides the session until the
        # next message starts a run.
        self._session_started = False
        self.sink.set_session(self._session.tree.session_id)

    def new_session_now(self) -> None:
        """Synchronously reset an idle controller for the public REPL API."""
        if self._turn_lock.locked() or (
            self.current_task is not None and not self.current_task.done()
        ):
            raise RuntimeError("cannot start a new session while a turn is active")
        self._reset_session()

    async def new_session(self) -> None:
        """Start a fresh session after any active turn has settled."""
        async with self._turn_lock:
            self._reset_session()

    # ── Manual compaction (IMPROVEMENTS.md C2 + E1) ────────────────────

    def set_compact_mode(self, mode: str) -> bool:
        """Set the automatic-compaction mode (E1: ``/compact on|off|<mode>``).

        Args:
            mode: ``"on"`` (re-enable with the configured mode), ``"off"``
                (disable automatic compaction; manual /compact still
                works), ``"balanced"`` or ``"aggressive"`` (re-enable with
                that mode, applying its preset).

        Returns:
            True when the mode was applied and persisted; False on an
            unknown value (the message is reported via the sink).
        """
        if mode not in COMPACT_MODES and mode != "on":
            self.sink.notify(
                "error",
                f"Unknown compact mode {mode!r} — use balanced, aggressive, on or off.",
            )
            return False

        if mode == "on":
            # Re-enable with the previously configured mode when it is a
            # real mode; "off" (or anything unset) falls back to balanced.
            current = self.config.compact_mode
            mode = current if current in ("balanced", "aggressive") else "balanced"

        self.config.compact_mode = mode
        self._apply_context_config()
        try:
            save_config(self.config, only_fields={"compact_mode"})
        except OSError as exc:  # pragma: no cover - best-effort persist
            _LOGGER.warning("Could not persist compact_mode: %s", exc)
        self.sink.notify(
            "info",
            f"Auto-compaction {'disabled' if mode == 'off' else f'enabled ({mode})'}."
            " Manual /compact still works.",
        )
        return True

    def _profile_keep(self, profile: str | None) -> int:
        """Messages kept verbatim for a compaction *profile* (E1).

        ``balanced`` keeps the configured tail; ``aggressive`` halves it
        (floor of 1) so the compaction cuts deeper.
        """
        base = max(2, self.config.compact_min_keep_messages)
        if profile == "aggressive":
            return max(1, base // 2)
        return base

    def _path_reasoning_map(self, path: list[Message]) -> dict[int, str]:
        """Captured reasoning per path position (retained reasoning, E1).

        Reasoning is persisted on ``node.metadata["reasoning"]`` by
        :meth:`_persist_run_reasoning`; the tree's Message objects are the
        same instances the engine history uses, so identity matching is
        stable.

        Note: after a compaction the tree can hold two nodes referencing
        the *same* Message object (the old branch's node — with reasoning
        in its metadata — and the new branch's node, which reuses the
        object but has empty metadata). A non-empty reasoning therefore
        wins over an empty one for a given identity, so a re-branch never
        wipes the retained reasoning.
        """
        reasoning_by_msg: dict[int, str] = {}
        for node in self.tree.nodes.values():
            text = node.metadata.get("reasoning", "")
            if text:
                # First non-empty wins; an empty later node must not clobber it.
                reasoning_by_msg.setdefault(id(node.message), text)
        return {
            idx: text
            for idx, msg in enumerate(path)
            if (text := reasoning_by_msg.get(id(msg), ""))
        }

    async def _compact_inflight(self) -> str:
        """Agent-controlled compaction of the *in-flight* run history (#147).

        Backs the ``compact_context`` tool: the agent calls it strategically
        (between tasks, before a large read) instead of waiting for the
        automatic threshold gate. The effect is deliberately **identical** to
        the automatic path and to ``/compact``:

        - it cuts at a tool-pair boundary (:func:`safe_cut_index`, #176), so
          the kept tail never starts on an orphaned ``tool_result``;
        - it generates the *same* structured handoff summary (goal /
          completed / decisions / distilled reasoning / open questions /
          next steps / constraints) via a tool-free ``chat.complete`` round
          trip, with retained reasoning folded in (E1);
        - an **empty** summary aborts (nothing is lost) — same rule as the
          automatic path;
        - it splices the compacted list into the engine's history **in place**
          (``replace_history``), and queues a compaction event. The tree is
          NOT touched here: the run-end ``_rebase_after_compaction`` consumes
          that event and grafts the compacted history as a new branch —
          exactly as a mid-run auto-compaction does — so ``/tree`` stays
          consistent and ``base_count`` bookkeeping is unaffected.

        The automatic threshold gate is left untouched as the safety net for
        when the agent never calls the tool. Returns a short human/model
        report of what was compacted.
        """
        path = self.engine.get_partial_history()
        if not path:
            return "Nothing to compact — the session is empty."

        before = self.summarizer.estimate_tokens(path)
        system_msgs = [m for m in path if m.role == "system"]
        others = [m for m in path if m.role != "system"]
        min_keep = self._profile_keep(None)
        if len(others) <= min_keep:
            return (
                f"Only {len(others)} turn(s) in context — nothing worth compacting yet."
            )

        # Cut at a tool-pair boundary (F-10 / #176): the automatic path and
        # /compact both do this; the agent tool must too.
        cut = safe_cut_index(others, min_keep)
        if cut == 0:
            return "Nothing to compact — the recent tail already holds the context."
        to_summarize = others[:cut]

        from phoson_llm.schemas import LLMDoneEvent

        # Reasoning must be indexed against *to_summarize* (the exact list
        # handed to the prompt builder). Mid-run, most of this path is not in
        # the tree yet, so ``_path_reasoning_map`` (which reads node metadata)
        # only covers the committed prefix — that is fine: the run's own
        # captured reasoning was already registered via
        # ``set_retained_reasoning`` and resolves by identity.
        reasoning = self._path_reasoning_map(to_summarize)
        summary_prompt = self.summarizer.build_summary_prompt(
            to_summarize, reasoning_for=reasoning
        )
        done: LLMDoneEvent = await self.chat.complete(
            [Message(role="user", content=summary_prompt)],
            ModelConfig(model=self.current_model, max_tokens=4096, temperature=0.3),
        )

        summary_text = done.content.strip()
        if not summary_text:
            # F-11 rule: never summarize the middle into nothing.
            return (
                "Compaction skipped — the model returned an empty summary, "
                "so the history was left unchanged."
            )

        compacted = list(system_msgs)
        compacted.append(_compaction_summary_message(summary_text))
        compacted.extend(others[cut:])

        after = self.summarizer.estimate_tokens(compacted)
        messages_removed = len(path) - len(compacted)

        # Splice in place so the in-flight ReAct loop sees the compacted
        # history on its next iteration, and queue the event so the run-end
        # tree rebase consumes it (identical to a mid-run auto-compaction).
        self.engine.replace_history(compacted)
        self.summarizer.record_compaction_event(
            original_tokens=before,
            compacted_tokens=after,
            messages_removed=messages_removed,
            summary_length=len(summary_text),
        )
        self._context_tokens = self.estimate_active_path()

        return (
            f"Compacted {messages_removed} message(s): {before} → {after} "
            f"tokens (structured handoff summary; recent tail kept)."
        )

    def plan_compaction(self, profile: str | None = None) -> "CompactPlan":
        """Compute what a compaction *would* do, without any LLM call.

        Powers the /compact preview (E1: "preview before applying").
        """
        path = self.tree.get_path(self.current_node_id)
        if not path:
            return CompactPlan(ok=False, reason="The session is empty.")

        others = [m for m in path if m.role != "system"]
        min_keep = self._profile_keep(profile)
        if len(others) <= min_keep:
            return CompactPlan(
                ok=False,
                reason=(
                    f"Only {len(others)} turn(s) in context — nothing worth compacting."
                ),
            )

        # Cut at a tool-pair boundary (F-10 / #176) so the preview matches
        # the applied compaction: never leave an orphaned tool_result at
        # the top of the kept tail.
        cut = safe_cut_index(others, min_keep)
        summarize = cut
        estimated = self.summarizer.estimate_tokens(others[:summarize])
        return CompactPlan(
            ok=True,
            total_messages=len(others),
            summarize_messages=summarize,
            keep_messages=len(others) - cut,
            estimated_tokens=estimated,
            profile=profile or "balanced",
        )

    async def compact_context(
        self, profile: str | None = None
    ) -> tuple[int, int, bool]:
        """Manually compact the conversation (IMPROVEMENTS.md C2 + E1).

        Asks the LLM for a **structured handoff summary** of the current
        path, then rewrites the conversation as a **new branch** off the
        root: summary message first, followed by the profile's recent-tail
        messages. The old branch stays intact in the tree (visible via
        ``/tree``), so the compaction is reversible by inspection and the
        session keeps its identity.

        E1 upgrades over C2:
        - the summary is a structured document (Goal/Completed/Decisions/
          Reasoning highlights/Next steps/Constraints) instead of free
          text, so the next segment consumes it reliably;
        - captured reasoning from previous turns (``node.metadata``) is
          folded into the summary — retained reasoning, not just content;
        - ``profile="aggressive"`` keeps a shorter tail.

        Returns:
            ``(before_tokens, after_tokens, ok)`` — token estimates before
            and after (equal when there was nothing to compact) and whether
            the path actually changed.
        """
        path = self.tree.get_path(self.current_node_id)
        if not path:
            self.sink.notify("info", "Nothing to compact yet — the session is empty.")
            return 0, 0, False

        before = self.summarizer.estimate_tokens(path)
        system_msgs = [m for m in path if m.role == "system"]
        others = [m for m in path if m.role != "system"]
        min_keep = self._profile_keep(profile)
        if len(others) <= min_keep:
            self.sink.notify(
                "info",
                f"Only {len(others)} turn(s) in context — nothing worth compacting.",
            )
            return before, before, False

        # One plain LLM round trip for the structured summary. The chat
        # client is used directly (no tools, no engine loop); errors
        # propagate to the caller so /compact can report them without
        # touching the session. Retained reasoning from this path is
        # folded into the prompt (E1).
        from phoson_llm.schemas import LLMDoneEvent

        # Cut at a tool-pair boundary (F-10 / #176): never leave an
        # orphaned tool_result at the top of the kept tail.
        cut = safe_cut_index(others, min_keep)
        history_msgs = others[:cut]
        # Reasoning must be indexed against *history_msgs* (the exact list
        # handed to the prompt builder), not the full path — otherwise a
        # leading system message would shift every index.
        reasoning = self._path_reasoning_map(history_msgs)
        summary_prompt = self.summarizer.build_summary_prompt(
            history_msgs, reasoning_for=reasoning
        )
        done: LLMDoneEvent = await self.chat.complete(
            [Message(role="user", content=summary_prompt)],
            ModelConfig(model=self.current_model, max_tokens=4096, temperature=0.3),
        )

        summary_text = done.content.strip()
        if not summary_text:
            self.sink.notify(
                "warn", "The model returned an empty summary — no changes."
            )
            return before, before, False

        compacted_msgs = list(system_msgs)
        compacted_msgs.append(_compaction_summary_message(summary_text))
        keep_msgs = others[cut:]
        compacted_msgs.extend(keep_msgs)

        after = self.summarizer.estimate_tokens(compacted_msgs)
        # #276: take the cursor from the nodes ``append_many`` created instead of
        # re-deriving "the latest leaf" from ``created_at``. ``max`` returns the
        # *first* maximal element, and ``datetime.now()`` ticks coarse enough on
        # Windows (~15.6 ms) that the new branch can tie with the
        # pre-compaction leaf — the cursor then stays behind and the compaction
        # is silently discarded by the next turn. ``_mirror_history_into_tree``
        # and ``_rebase_after_compaction`` already use the returned ids.
        created = self.tree.append_many(None, compacted_msgs)
        self.current_node_id = created[-1].id

        # Record the event so telemetry sees manual compactions too.
        self.summarizer.record_compaction_event(
            original_tokens=before,
            compacted_tokens=after,
            messages_removed=len(path) - len(compacted_msgs),
            summary_length=len(summary_text),
        )
        # F-35: a manual /compact previously left the tree un-persisted and the
        # header's context figure stale — quitting right after lost the
        # compaction and the header kept showing the pre-compact count. Persist
        # the new branch and refresh the cached estimate (same estimator as
        # before/after) so both are correct.
        self._context_tokens = self.summarizer.estimate_tokens(
            self.tree.get_path(self.current_node_id)
        )
        await self._save_session()
        return before, after, True

    async def _repair_orphaned_run(self, session: SessionState | None = None) -> bool:
        """Detect and repair a run that died mid-tool-call (#129).

        The tree's ``status`` (set by the previous process, or defaulted to
        ``active`` for legacy files without one) tells us whether the last
        run ever finished cleanly. ``completed``/``aborted`` are terminal
        and need no repair; ``active`` (or ``orphaned``) means the run may
        have died between persisting an assistant ``tool_use`` and its
        ``tool_result`` — a history the provider rejects with a 400
        tool-pairing error on the next call.

        When the active path ends on such an orphaned tool call,
        :func:`orphan_recovery` appends an error ``tool_result`` per
        orphaned call (deterministic node id, so the repair is idempotent),
        the cursor moves to the recovery node (the next turn must continue
        from it, not fork off the orphan), and the tree is re-saved so the
        repaired history is what the next run resumes from. The status is
        left ``active``: the session is being resumed *now*, and the next
        :meth:`_execute_turn` will set it to ``active`` again with a fresh
        run id and settle on ``completed``/``aborted`` at its end.

        Must be called after :meth:`find_latest_node_id` has placed the
        cursor on the loaded session's continuation point.

        Returns:
            True when a recovery node was added (the caller may want to
            tell the user), False otherwise.
        """
        target = session or self._session
        tree = target.tree
        # ``aborted`` too: sessions saved by older versions after a cancel
        # landed mid-checkpoint can end on an unanswered call (R1). The
        # repair is a no-op on a valid history.
        if tree.status not in (STATUS_ACTIVE, "orphaned", STATUS_ABORTED):
            return False
        if target.current_node_id is None:
            return False
        path = tree.get_node_path(target.current_node_id)
        if not path:
            return False
        # orphan_recovery mutates the path in place and returns it, so the
        # "did it repair?" signal is the length delta, captured up front.
        before = len(path)
        orphan_recovery(path)
        if len(path) == before:
            return False
        recovery_node = path[-1]
        if recovery_node.id not in tree.nodes:
            tree.add_node(recovery_node)
        target.current_node_id = recovery_node.id
        # Persist the tree (nodes + its own meta fields, which were loaded
        # from the file) — NOT _save_session(): at this point the in-memory
        # SessionMetrics were just reset to zero by load_session, and
        # save_meta would clobber the persisted cost/token/step totals.
        await self.storage.save(tree)
        return True

    async def load_session(self, session_id: str) -> LoadOutcome:
        """Load a session from storage and replay its tail."""
        async with self._turn_lock:
            return await self._load_session_locked(session_id)

    async def _load_session_locked(self, session_id: str) -> LoadOutcome:
        """Load while holding ``_turn_lock`` against user and wake turns."""
        previous_session = self._session
        previous_context_tokens = self._context_tokens
        view_sink: TransactionalSessionViewSink | None = None
        view_snapshot: object | None = None
        view_reset = False

        def rollback() -> None:
            self._session = previous_session
            self._context_tokens = previous_context_tokens
            if view_sink is not None and view_reset:
                try:
                    view_sink.restore_session_view(view_snapshot)
                except Exception:  # noqa: BLE001 - preserve the load error
                    _LOGGER.warning(
                        "Could not restore session view after failed load",
                        exc_info=True,
                    )
            try:
                self.sink.set_session(previous_session.tree.session_id)
            except Exception:  # noqa: BLE001 - preserve the load error
                _LOGGER.warning(
                    "Could not restore displayed session id after failed load",
                    exc_info=True,
                )

        def notify_error(message: str) -> None:
            try:
                self.sink.notify("error", message)
            except Exception:  # noqa: BLE001 - preserve the load outcome
                _LOGGER.warning("Could not display session load error", exc_info=True)

        try:
            loaded_tree = await self.storage.load(session_id)
            candidate = SessionState(tree=loaded_tree, metrics=SessionMetrics())
            candidate.current_node_id = self.find_latest_node_id(loaded_tree)
            recovered = await self._repair_orphaned_run(candidate)

            # Metrics come straight from the loaded tree: its ``session_meta``
            # record was applied by ``apply_tree_meta`` during ``storage.load``
            # (same F-34 legacy back-fill: total_tokens → output when the
            # input/output split is absent). Re-listing every session's meta
            # here only to find this one made resuming O(all session bytes);
            # the tree already holds the authoritative values.
            candidate.metrics.total_cost_usd = loaded_tree.total_cost
            candidate.metrics.total_input_tokens = loaded_tree.total_input_tokens
            candidate.metrics.total_output_tokens = loaded_tree.total_output_tokens
            candidate.metrics.step_count = loaded_tree.step_count
            candidate.metrics.last_model = loaded_tree.last_model or ""

            # Prepare replay and context state before making the switch visible.
            # Any corrupt path or estimator failure therefore leaves the previous
            # session wholly active.
            node_path = candidate.tree.get_node_path(candidate.current_node_id)
            path = [n.message for n in node_path]
            timestamps = [n.created_at for n in node_path]
            context_tokens = self.estimate_active_path(candidate)

            if isinstance(self.sink, TransactionalSessionViewSink):
                view_sink = self.sink
                view_snapshot = view_sink.snapshot_session_view()
                view_reset = True
                view_sink.reset_session_view()
            self._session = candidate
            self._context_tokens = context_tokens
            # A loaded session carries its own stored title (or none): never
            # auto-generate one for it, and drop any pending state from the
            # session we just left. A resumed session counts as created.
            self.titles.reset()
            self._session_started = True
            self.sink.set_session(candidate.tree.session_id)
            self.sink.print_history(
                path,
                tail=(
                    MAX_RESUME_REPLAY_MESSAGES
                    if len(path) > MAX_RESUME_REPLAY_MESSAGES
                    else None
                ),
                timestamps=timestamps,
                tool_durations=tool_durations_from_nodes(node_path),
            )

            # #129: the user should know the history was repaired — the
            # interrupted tool call(s) were answered with a synthetic error
            # result so the run can continue.
            if recovered:
                self.sink.notify(
                    "warn",
                    "⚠ Recovered from an orphaned run — the interrupted "
                    "tool call(s) were answered with an error result.",
                )

            self.attachments.clear()
            self._pending_shell.clear()
            self._rebase_goal_costs()
            return LoadOutcome(ok=True)
        except FileNotFoundError:
            rollback()
            message = f"Session {session_id[:8]} not found."
            notify_error(message)
            return LoadOutcome(ok=False, message=message)
        except Exception as e:  # noqa: BLE001
            rollback()
            _LOGGER.exception("Failed to load session %s", session_id[:8])
            message = f"Failed to load session: {e}"
            notify_error(message)
            return LoadOutcome(ok=False, message=message)

    def _sync_modality_pins(self) -> None:
        """Apply the ``modalities`` the user declared in ``models.json``.

        The registry only knows what OpenRouter's catalog says; this is how a
        user tells it what a local or self-hosted model accepts (a text-only
        Ollama model, a vision-capable vLLM one). Re-applied on every switch, so
        a declaration removed from the file stops applying.
        """
        try:
            data = load_models_file()
        except Exception:  # noqa: BLE001 - a bad file must not break a switch
            return
        apply_modality_declarations(self.config.provider, data)

    def _warn_unreadable_media(self) -> None:
        """Tell the user what the new model cannot read in this conversation."""
        try:
            path = (
                self.tree.get_path(self.current_node_id) if self.current_node_id else []
            )
            _, omitted = gate_messages(path, self.config.provider, self.current_model)
        except Exception:  # noqa: BLE001 - advisory only
            return
        if omitted:
            self.sink.notify(
                "warn",
                f"{self.current_model} cannot read {describe_omitted(omitted)} "
                "already in this conversation; they are sent as text notes. "
                "Switching back to a model that reads them restores them.",
            )

    async def _refresh_context_window(self) -> None:
        """Resolve and cache the context window for ``current_model``.

        Same resolution order as ``run_turn``: a ``models.json`` override
        wins, otherwise the live registry is queried. Also called from
        ``set_model``/``set_provider`` so the header's indicator reflects
        the new model immediately, not just after the next turn.
        """
        self._context_window = await self._cw_resolver.resolve(
            self.config.provider, self.current_model
        )

    async def set_provider(self, provider: str) -> None:
        """Switch to a different provider and rebuild runtime state.

        If ``models.json`` defines a ``default_model`` for the new
        provider, that model is selected; otherwise the current model
        name is kept.

        The plugin/tool/middleware layer is provider-independent and is kept
        (``reuse_engine``): only the provider-specific chat client is rebuilt,
        so switching provider no longer restarts MCP subprocesses/monitors.
        """
        self.config.provider = provider
        settings = provider_settings(load_models_file(), provider)
        default_model = settings.get("default_model")
        await self.set_model(default_model or self.config.model, reuse_engine=True)

    async def set_model(
        self, model: str, provider: str | None = None, *, reuse_engine: bool = False
    ) -> None:
        """Switch to a different model and refresh dependent runtime state.

        When ``provider`` is given and differs from the active one, the
        provider is switched too (I-89): a model id that belongs to another
        provider must leave the runtime — and the persisted config — as a
        consistent ``(provider, model)`` pair.

        ``reuse_engine`` requests the fast path: the tool registry, plugins and
        middleware chain do not depend on the provider or the model name (the
        latter rides on each request's ``ModelConfig``), so they are kept
        instead of being torn down and reloaded — MCP subprocesses and monitors
        keep running. When the provider actually changed, only the
        provider-specific chat client is rebuilt. The flag is ignored (a full
        rebuild happens) for a same-model call, and callers that *do* need a
        rebuild (``/mcp`` toggles, setup wizard) simply omit it.
        """
        # What the runtime reads *now*: set_provider has already moved
        # ``config.provider`` by the time it calls here, and two providers can
        # serve the same model id, so compare the pair, not the model alone.
        previous = (
            getattr(self, "_engine_provider", None),
            getattr(self, "_engine_model", None),
        )
        if provider is not None and normalize_provider(provider) != normalize_provider(
            self.config.provider
        ):
            self.config.provider = provider
        self._sync_modality_pins()
        self.current_model = model
        self.config.model = model
        # Sub-agent model follows the main model unless explicitly overridden.
        self.subagent_model = self.config.subagent_model or model

        same_provider = normalize_provider(self.config.provider) == normalize_provider(
            self._engine_provider
        )
        can_reuse = reuse_engine and (not same_provider or model != self._engine_model)
        if can_reuse:
            # Provider switch: keep the plugin/tool/middleware layer, rebuild
            # only the provider-specific chat client. Pure model switch: reuse
            # everything (the model rides per request, not on the client).
            self._apply_model_to_runtime(rebuild_chat=not same_provider)
        else:
            self._rebuild_engine()
        await self._refresh_context_window()
        if (self.config.provider, model) != previous:
            self._warn_unreadable_media()

    def _apply_model_to_runtime(self, *, rebuild_chat: bool) -> None:
        """Propagate a (provider, model) switch into the live runtime in place.

        The tool registry, the loaded plugins, the middleware chain, the
        command catalog and the theme registry are all independent of the
        provider and of the model *name* — rebuilding them would needlessly
        tear down and reload every plugin (MCP subprocesses, monitors). The
        only provider-specific runtime piece is the chat client; it is rebuilt
        (and the old one closed) when the provider changed. The model name
        only reaches the summarizer's round trip and the sub-agent defaults
        injected in ``context.extra``.

        ``AgentEngine`` resolves ``self.chat`` at the start of every run, so
        rebinding the field is enough — no engine reconstruction is needed.
        """
        if rebuild_chat:
            old_chat = getattr(self, "chat", None)
            self.chat = build_chat(self.config)
            # Release the old client's connection pool (e.g. the Anthropic SDK
            # holds a persistent httpx.AsyncClient). Schedule on the running
            # loop; a no-op when there is none (sync test bootstrap).
            if old_chat is not None and hasattr(old_chat, "aclose"):
                self._spawn(old_chat.aclose(), "chat:aclose")
            self.engine.chat = self.chat
            self.engine.context.extra["chat"] = self.chat

        self.summarizer.provider = self.config.provider
        self.summarizer.model = self.current_model
        self.summarizer.chat = self.chat
        self.summarizer.vllm_base_url = self._vllm_base_url()
        # Refresh provider-derived internals (tiktoken encoding, resolver
        # endpoints) that __post_init__ froze at construction time (#242).
        self.summarizer.rebind_runtime()
        self._rebind_cw_resolver()

        extra = self.engine.context.extra
        extra["main_model"] = self.current_model
        extra["default_model"] = self.subagent_model
        # The runtime now reflects this (provider, model) pair; a later
        # same-model request (e.g. an in-place reload) falls back to a rebuild.
        self._engine_provider = self.config.provider
        self._engine_model = self.current_model

    def label_current_node(self, text: str) -> None:
        """Label the current node with text."""
        if self.current_node_id is None:
            return
        self.tree.label(self.current_node_id, text)

    def undo_last_turn(self) -> tuple[bool, str]:
        """Move the cursor back to just before the last user turn.

        The "undone" messages are not deleted — they remain in the tree
        (visible via /tree) as an abandoned branch; the next user message
        appends a new branch from the restored cursor position. Session
        cost/token metrics are cumulative and are intentionally NOT
        rolled back.

        Returns:
            Tuple of (success, message or new node id).
        """
        if self.current_node_id is None:
            return False, "No active node — nothing to undo."

        node_path = self._node_path()
        last_user_idx = next(
            (
                i
                for i in range(len(node_path) - 1, -1, -1)
                if node_path[i].message.role == "user"
                # Engine nudges are not turns the user sent (undo would
                # stop mid-turn on them).
                and not is_continue_nudge(node_path[i].message)
            ),
            None,
        )
        if last_user_idx is None:
            return False, "No user turn found in the current path."
        if last_user_idx == 0:
            return False, "Nothing to undo — the session starts with this turn."

        self.current_node_id = node_path[last_user_idx - 1].id
        return True, self.current_node_id

    def _node_path(self) -> list:
        """The active path root → cursor as node objects (empty when idle tree)."""
        node_path: list = []
        cursor: str | None = self.current_node_id
        while cursor is not None:
            node = self.tree.nodes[cursor]
            node_path.append(node)
            cursor = node.parent_id
        node_path.reverse()
        return node_path

    def jump_candidates(self) -> list[tuple[str, str]]:
        """Rewind targets: ``(user_node_id, preview)`` pairs, newest first (G1).

        One entry per *genuine user* node on the active path whose parent
        exists — picking one lands the cursor on that node's *parent*,
        i.e. right before the selected turn, so the next user message
        replaces it and everything after (Claude Code's double-Esc UX).
        The first root node is skipped: there is no earlier node to land
        on. The preview is the message's plain text truncated to one line.

        Ordering and filtering (issue #109):
        - **Newest → oldest.** The path is walked in reverse, so the
          candidate list (and the picker's initial cursor) starts at the
          most recent user turn — the most likely rewind target.
        - **Content-aware filter.** Tool results are stored in the tree
          with role ``user`` (``_tool_runner`` appends
          ``Message(role="user", content=[ToolResultBlock(...)])``), so
          a role-only check leaks them in as "(empty message)" rows.
          A node qualifies only if its content is a string or contains
          at least one ``TextBlock`` — tool-result-only (and any other
          block-only) nodes are excluded.
        """

        targets: list[tuple[str, str]] = []
        # Reverse walk → newest first (issue #109).
        for node in reversed(self._node_path()):
            message = node.message
            if message.role != "user" or node.parent_id is None:
                continue
            # Env-context blocks are request artifacts (role "user", str),
            # not genuine turns — never offer them as rewind targets (#212).
            # This also catches env nodes persisted before the leak fix.
            if is_env_context(message):
                continue
            # Engine nudges after a cut or empty turn are not user turns.
            if is_continue_nudge(message):
                continue
            content = message.content
            if isinstance(content, str):
                text = content
            elif content:
                text = " ".join(b.text for b in content if isinstance(b, TextBlock))
                if not text:
                    # No TextBlock in block content: not a genuine user
                    # turn — the tool runner stores results as
                    # Message(role="user", content=[ToolResultBlock]) and
                    # those would render as "(empty message)" rows in the
                    # picker (issue #109).
                    continue
            else:
                text = ""
            # Whitespace-only *string* content is still a genuine (empty)
            # user turn — it keeps its "(empty message)" preview.
            preview = " ".join(text.split()) or "(empty message)"
            if len(preview) > 48:
                preview = preview[:47] + "…"
            targets.append((node.id, preview))
        return targets

    def jump_to_node(self, node_id: str) -> tuple[bool, str]:
        """Move the conversation cursor to ``node_id`` (G1 rewind primitive).

        The generalization of ``undo_last_turn``: set ``current_node_id``
        to any node in the tree and let the next user message branch from
        there. The "undone" messages are *not* deleted — they remain in
        the tree as an abandoned branch (visible via ``/tree``), and
        session cost/token metrics stay cumulative (intentionally NOT
        rolled back, same contract as ``/undo``).

        Returns:
            Tuple of (success, message or new node id).
        """
        if node_id not in self.tree.nodes:
            return False, f"Unknown node {node_id[:8]} — not in this session."
        self.current_node_id = node_id
        return True, node_id

    def jump_to_user_turn(self, user_node_id: str) -> tuple[bool, str]:
        """Rewind to just before a user turn (G1: the rewind picker lands here).

        Validates that the selected node is a user node on the *active*
        path (the picker only offers those — this is a defensive guard
        against a stale selection) and lands the cursor on its parent,
        so the next user message replaces the selected turn and
        everything after it.
        """
        node = self.tree.nodes.get(user_node_id)
        if node is None:
            return False, f"Unknown node {user_node_id[:8]} — not in this session."
        if node.parent_id is None:
            return False, "Nothing to rewind to — the session starts with this turn."
        if node.message.role != "user":
            return False, "Only user turns can be rewound."
        path_ids = {n.id for n in self._node_path()}
        if node.id not in path_ids:
            return False, (
                "That node is not on the active path — "
                "it belongs to an abandoned branch."
            )
        return self.jump_to_node(node.parent_id)

    def find_latest_node_id(self, tree: ConversationTree | None = None) -> str | None:
        """Find the most recent leaf node — the continuation point.

        Only leaves are considered (the next turn appends to a leaf), and
        ties on ``created_at`` are broken deterministically by *insertion
        order* — the last node added wins. A loaded tree re-inserts its
        nodes in their saved order (``_save_sync`` sorts by ``created_at``
        with a stable sort), so the order survives a round-trip. This is
        deliberately not a node-id tie-break: ids are random uuid slices,
        so comparing them picked an arbitrary leaf whenever two were created
        in the same clock tick (#277).
        """
        target = tree or self.tree
        if not target.nodes:
            return None
        leaves = target.get_leaves()
        if not leaves:
            return None
        order = {node_id: index for index, node_id in enumerate(target.nodes)}
        latest = max(leaves, key=lambda nid: (target.nodes[nid].created_at, order[nid]))
        return latest


# ── Helpers ────────────────────────────────────────────────────────────────────


def _text_block(text: str) -> "ContentBlock":
    """Create a TextBlock inline."""

    return TextBlock(text=text)
