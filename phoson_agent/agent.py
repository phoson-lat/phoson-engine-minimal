"""The main agent engine.

:class:`AgentEngine` is the public entry point. It composes:

  * a :class:`phoson_llm.chats.base.BaseLLMChat` for actually talking
    to a model,
  * a list of :class:`phoson_agent.tool.AgentTool` registered tools,
  * a list of :class:`AgentMiddleware` instances that wrap LLM calls,
    tool calls and event flow,
  * a list of :class:`Plugin` specifications loaded at construction
    time (which may contribute additional tools and middlewares),
  * an :class:`AgentContext` shared with every tool handler.

The actual ReAct loop is implemented in :class:`._loop.AgentLoop`,
tool dispatch in :class:`._tool_runner.ToolRunner`, and helper
sentinels live in :mod:`._internals`. ``AgentEngine`` owns the
public API, the running-flag concurrency guard, the plugin lifecycle,
and the middleware chain construction; everything else is delegated.
"""

import asyncio
import logging
from typing import Any
from dataclasses import field, replace, dataclass
from collections.abc import AsyncIterator

from phoson_agent._loop import AgentLoop
from phoson_llm.schemas import (
    Message,
    TextBlock,
    ModelConfig,
    ToolCallEvent,
    ToolDefinition,
)
from phoson_agent.models import (
    RunStep,
    AgentTool,
    AgentEvent,
    AgentDoneEvent,
    AgentRunResult,
    AgentErrorEvent,
    AgentStartEvent,
    AgentToolDoneEvent,
    AgentToolStartEvent,
)
from phoson_agent.plugin import Plugin
from phoson_agent.context import AgentContext
from phoson_llm.chats.base import BaseLLMChat
from phoson_agent.code_mode import CodeModeConfig
from phoson_agent._internals import (
    IterationCost,
    IterationFinal,
    IterationFailed,
    build_llm_call_chain,
    check_no_running_loop,
)
from phoson_agent.exceptions import (
    PhosonAgentError,
    PhosonAgentRunningError,
    PhosonMaxIterationsError,
    PhosonPluginCleanupError,
)
from phoson_agent.middleware import AgentMiddleware
from phoson_agent._tool_runner import ToolRunner
from phoson_agent.intent_guard import CONTINUE_NUDGE_PREFIX
from phoson_agent.plugin_loader import load_plugin
from phoson_agent.reasoning_effort import EffortScheduler

logger = logging.getLogger(__name__)

# Re-export tool events on the engine module for backwards compatibility
# with the agent's public surface.
__all__ = [
    "AgentEngine",
    "AgentToolStartEvent",
    "AgentToolDoneEvent",
]


def _count_tool_definition_tokens(tool_definitions: list[ToolDefinition]) -> int:
    """Estimate the token weight of a run's tool schemas (#148).

    Uses the same estimator and canonical serialization as the auto-compact
    gate (``TokenEstimator.count_tools``) so the figure consumers read from
    ``AgentStartEvent`` cannot drift from what the CLI's context indicator
    already reports. The import is lazy: the core engine stays importable
    without pulling the summarizer plugin (and its tiktoken encoding
    lookup) at module-import time; the cost is paid once per run, not per
    iteration — the tool set is fixed for the whole run.
    """
    if not tool_definitions:
        return 0
    from phoson_agent.plugins.summarizer import TokenEstimator

    return TokenEstimator().count_tools(tool_definitions)


@dataclass
class AgentEngine:
    """Main engine for running LLM-based agents.

    Supports tools, middlewares and plugins. Each instance is
    *single-flight*: ``stream()`` and ``run()`` cannot be invoked
    concurrently from the same instance. An ``asyncio.Lock`` guards the
    running flag so simultaneous calls in one event loop fail fast with
    :class:`PhosonAgentRunningError`. For true parallelism, instantiate
    one engine per concurrent run.

    Args:
        chat: The LLM chat adapter to drive.
        tools: Registered tools. Plugin tools are appended at
            construction time.
        middlewares: Middlewares that wrap LLM/tool calls and observe
            events. Plugin middlewares are appended at construction time.
        plugins: Plugin specs (package strings, path strings, dicts or
            already-instantiated :class:`Plugin` objects). Resolved by
            :func:`phoson_agent.plugin_loader.load_plugin`.
        context: Shared :class:`AgentContext` injected into every tool
            handler call.
        phoson_weight: Multiplier applied to ``cost_usd`` to derive the
            ``credits`` field on :class:`RunStep`. Defaults to 1.0.
        max_iterations: Maximum ReAct iterations before the engine
            gives up with ``code="max_iterations"``.
        effort_scheduler: Optional per-iteration reasoning-effort override
            (the "reasoning sandwich", #145).  A callable with signature
            ``(iteration_index: int, last_tool_error: bool) -> str | None``
            (see :func:`phoson_agent.reasoning_effort.build_effort_scheduler`).
            When set, the engine derives ``reasoning_effort`` per iteration
            from the scheduler and passes it to the LLM in a shallow copy of
            ``config``.  When ``None`` (the default) the behaviour is
            unchanged: ``config.reasoning_effort`` is used for every
            iteration, so a user's explicit ``/reasoning-effort`` is always
            respected.
        max_stream_retries: How many times one iteration may be re-requested
            after the provider stream fails with a *retryable* error once
            visible output was already streamed (a connection drop or an
            ``overloaded`` error mid-response). The partial turn is
            discarded and an :class:`AgentRetryEvent` tells front ends to
            drop what they rendered. ``0`` disables it. Failures before any
            output are left to :class:`phoson_llm.retry.RetryingChat`.
        stream_retry_delay: Base delay in seconds before such a retry
            (multiplied by the retry number).
        code_mode: Enables code mode (see :mod:`phoson_agent.code_mode`):
            adds a ``run_code`` tool whose Python scripts call the other
            tools as functions, through the same permission gate, and only
            return what they print. ``None`` (the default) disables it.
        max_empty_final_retries: How many times in a row a run may be nudged
            to go on when a turn ends with no tool call and nothing usable:
            cut at the output-token limit, or with empty text. Reasoning
            models do this when a long thought eats the whole output budget;
            taking that turn as the final answer ends the task mid-work. The
            turn stays in the history (an empty one is dropped: some
            providers reject an assistant turn with no parts), a short user
            message starting with :data:`CONTINUE_NUDGE_PREFIX` asks the
            model to continue, and the nudge counts as an iteration (never
            the last one). A cut answer with text is kept as a fallback: if
            the run then reaches ``max_iterations``, it is returned with
            ``truncated=True`` instead of an error. The count resets once the
            model calls a tool again, so isolated stalls in a long task each
            get their nudges. ``0`` disables it.

    The ``tools`` and ``middlewares`` lists are copied at construction:
    plugin contributions are added to the engine's own lists, never to the
    caller's, so one list can safely seed several engines.
    """

    chat: BaseLLMChat
    tools: list[AgentTool] = field(default_factory=list)
    middlewares: list[AgentMiddleware] = field(default_factory=list)
    plugins: list[str | dict[str, Any] | Plugin] = field(default_factory=list)
    context: AgentContext = field(default_factory=AgentContext)
    phoson_weight: float = 1.0
    max_iterations: int = 12
    tool_budget_tokens: int | None = field(default=None, repr=False)
    effort_scheduler: EffortScheduler | None = field(default=None, repr=False)
    max_stream_retries: int = 1
    stream_retry_delay: float = 1.0
    code_mode: CodeModeConfig | None = field(default=None, repr=False)
    # After ``code_mode`` so positional callers keep their binding.
    max_empty_final_retries: int = 2

    # Internal state
    _history: list[Message] = field(default_factory=list, init=False, repr=False)
    _running: bool = field(default=False, init=False, repr=False)
    _running_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    _loaded_plugins: list[Plugin] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        """Load plugins and initialise the runner and loop."""
        self._setup()

    def _setup(self) -> None:
        """Resolve plugins, build the tool index, ToolRunner and AgentLoop.

        Separated from ``__post_init__`` so the initialisation sequence is
        explicitly named. Subclasses and test fixtures can call it directly
        without relying on dataclass construction mechanics.
        """
        # Own copies: plugins (and the discovery meta-tool) are appended
        # below, and must never leak into a list the caller shares.
        self.tools = list(self.tools)
        self.middlewares = list(self.middlewares)
        self._constructor_tool_names = {t.name for t in self.tools}
        self._loaded_plugins = []
        for plugin_spec in self.plugins:
            # A plugin spec is optional/declarative: a single bad spec (a
            # missing entry point, a stale ``path:`` spec pointing at a file
            # that was deleted, an unimportable module) must degrade to a
            # warning, not brick the whole CLI. This mirrors the in-tree
            # MCP/monitor fallback, which skips a missing plugin rather than
            # crashing. The *other* configured plugins still load.
            try:
                plugin = load_plugin(plugin_spec)
            except Exception as exc:  # noqa: BLE001 - optional plugin, must not brick the CLI
                if isinstance(plugin_spec, Plugin):
                    label = plugin_spec.name
                    hint = ""
                elif isinstance(plugin_spec, str):
                    label = plugin_spec
                    hint = " Remove it from [defaults].plugins to silence this."
                elif isinstance(plugin_spec, dict):
                    label = str(plugin_spec.get("name", "?"))
                    hint = " Remove it from [defaults].plugins to silence this."
                else:
                    label = "plugin"
                    hint = " Remove it from [defaults].plugins to silence this."
                logger.warning(
                    "Skipping plugin %r: failed to load (%s: %s).%s",
                    label,
                    type(exc).__name__,
                    exc,
                    hint,
                )
                continue
            self._loaded_plugins.append(plugin)
            self.tools.extend(plugin.get_tools())
            self.middlewares.extend(plugin.get_middlewares())

        self._tools_by_name: dict[str, AgentTool] = {
            tool.name: tool for tool in self.tools
        }

        self._tool_runner = ToolRunner(
            tools_by_name=self._tools_by_name,
            context=self.context,
            apply_before_tool=self._apply_before_tool,
            apply_after_tool=self._apply_after_tool,
            prepare_event=self._prepare_event,
        )
        self._loop = AgentLoop(
            tool_runner=self._tool_runner,
            prepare_event=self._prepare_event,
            phoson_weight=self.phoson_weight,
            max_stream_retries=self.max_stream_retries,
            stream_retry_delay=self.stream_retry_delay,
        )
        if self.code_mode is not None:
            self._setup_code_mode(self.code_mode)
        self._setup_tool_discovery()

    def _setup_code_mode(self, config: CodeModeConfig) -> None:
        """Register the ``run_code`` tool (code mode).

        It is a core tool (always visible). Its description lists the
        signatures of the other core tools; plugin/MCP tools — masked or
        not — stay reachable from scripts through ``tools.search``.
        """
        from phoson_agent.code_mode import make_run_code_tool

        tool = make_run_code_tool(
            runner=self._tool_runner,
            tools_by_name=self._tools_by_name,
            config=config,
            listed_names=[
                t.name for t in self.tools if t.name in self._constructor_tool_names
            ],
        )
        self.tools.append(tool)
        self._tools_by_name[tool.name] = tool
        self._constructor_tool_names.add(tool.name)

    def _setup_tool_discovery(self) -> None:
        """Build the cache-aware tool catalog (issue #148).

        Core tools (passed at construction) are always visible; plugin
        tools (MCP servers, ...) start masked when the full catalog
        exceeds ``tool_budget_tokens``.  Without a budget — or when the
        catalog fits — behaviour is unchanged.
        """
        from phoson_agent.tool_discovery import ToolCatalog

        core: list[AgentTool] = []
        hidden: list[AgentTool] = []
        seen: set[str] = set()
        for tool in self.tools:
            if tool.name in seen:
                continue
            seen.add(tool.name)
            if tool.name in self._constructor_tool_names:
                core.append(tool)
            else:
                hidden.append(tool)
        self._tool_catalog = ToolCatalog(core, hidden, self.tool_budget_tokens)
        if self._tool_catalog.active:
            discover = self._tool_catalog.discover_tool
            if discover is not None:
                self.tools.insert(0, discover)
                self._tools_by_name[discover.name] = discover

    def visible_tools(self) -> list[AgentTool]:
        """The tools actually sent to the LLM (issue #148).

        With an active catalog this is the discover meta-tool plus the core
        tools and any revealed ones — the masked tail is excluded.  Without
        a catalog it is the full registry.  Callers that must mirror the
        real ``tools`` payload (system prompt, context indicator,
        auto-compact gate) use this instead of ``self.tools``.
        """
        return self._tool_catalog.visible_tools()

    def masked_tool_count(self) -> int:
        """Tools currently hidden behind ``discover`` (0 when inactive)."""
        if self._tool_catalog.active:
            return self._tool_catalog.hidden_count()
        return 0

    def prompt_tools(self) -> list[AgentTool]:
        """Stable tool set for the system prompt (#148 review, option b).

        Excludes revealed tools when the discovery catalog is active so the
        prompt remains a stable, cache-friendly prefix across reveals.
        """
        return self._tool_catalog.prompt_tools()

    # ── Public API ──────────────────────────────────────────────────────

    def get_partial_history(self) -> list[Message]:
        """Return a snapshot of the current history (post-stream or in-flight)."""
        return list(self._history)

    def replace_history(self, compacted: list[Message]) -> None:
        """Splice a compacted history IN PLACE into the in-flight history (#147).

        Replaces the contents of the engine's current history list with
        *compacted* while keeping the *same* list object, so the ReAct loop
        (which holds a reference to it) sees the compacted history on the next
        iteration — the same mechanism the automatic compaction's
        ``messages[:] = compacted`` uses. This is what makes an
        agent-controlled ``compact_context`` tool splice the live history
        safely instead of swapping a foreign list the loop would not see.
        """
        self._history[:] = compacted

    def is_running(self) -> bool:
        """Whether ``stream()`` is currently active on this engine."""
        return self._running

    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> AsyncIterator[AgentEvent]:
        """Execute the agent and stream events as they occur.

        Raises:
            PhosonAgentRunningError: If this engine instance is already running.
        """
        async with self._running_lock:
            if self._running:
                raise PhosonAgentRunningError("AgentEngine is already running.")
            self._running = True

        try:
            async for event in self._stream_impl(messages, config):
                yield event
        finally:
            self._running = False

    async def run(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> AgentRunResult:
        """Execute the agent until completion and return the result.

        Raises:
            PhosonMaxIterationsError: If the agent exhausts its
                ``max_iterations`` budget without producing a final answer.
            PhosonAgentError: For any other agent-level failure surfaced
                as an :class:`AgentErrorEvent` during the stream.
            RuntimeError: Only if the stream ends without ever yielding a
                terminal :class:`AgentDoneEvent` or :class:`AgentErrorEvent`,
                which indicates a programming bug rather than an expected
                error condition.
        """
        async for event in self.stream(messages, config):
            if isinstance(event, AgentDoneEvent):
                return event.result
            if isinstance(event, AgentErrorEvent):
                code = event.code or "unknown"
                if code == "max_iterations":
                    raise PhosonMaxIterationsError(
                        event.message,
                        max_iterations=self.max_iterations,
                    )
                raise PhosonAgentError(f"Agent error ({code}): {event.message}")

        raise RuntimeError("Agent stream finished without AgentDoneEvent.")

    def run_sync(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> AgentRunResult:
        """Execute the agent synchronously.

        Cannot be called from within a running event loop. Use ``run()`` in
        async contexts (Jupyter, FastAPI, etc.).

        Note:
            Runs the full agent stream via ``asyncio.run``, so events are
            consumed in memory before the result is returned — there is no
            incremental delivery. See :meth:`BaseLLMChat.stream_sync` for the
            same limitation at the LLM layer.

        Raises:
            RuntimeError: If called from within a running event loop, or if
                the agent fails to produce a final result.
        """
        check_no_running_loop("run_sync")
        return asyncio.run(self.run(messages, config))

    def cleanup(self) -> None:
        """Clean up all loaded plugins.

        Raises:
            PhosonPluginCleanupError: If one or more plugins fail to cleanup.
                The exception's ``failures`` attribute lists every failure so
                the caller can decide how to react.
        """
        failures: list[tuple[str, BaseException]] = []
        for plugin in self._loaded_plugins:
            try:
                plugin.cleanup()
            except Exception as exc:
                failures.append((plugin.name, exc))

        if failures:
            names = ", ".join(name for name, _ in failures)
            raise PhosonPluginCleanupError(
                f"Cleanup failed for plugins: {names}",
                failures=failures,
            )

    def __enter__(self) -> "AgentEngine":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Suppress :class:`PhosonPluginCleanupError` to honour the contextmanager
        protocol. Use :meth:`cleanup` explicitly if you need to handle failures.
        """
        try:
            self.cleanup()
        except PhosonPluginCleanupError as exc:
            logger.warning("Plugin cleanup failed (suppressed): %s", exc)

    # ── Middleware orchestration ────────────────────────────────────────

    async def _notify_middlewares(self, event: AgentEvent) -> None:
        # ``on_agent_event`` is observation only: a failing observer (metrics,
        # tracing, UI bridge) is logged and skipped, never allowed to abort
        # the run mid-tool and leave the history half-written.
        for middleware in self.middlewares:
            try:
                await middleware.on_agent_event(event)
            except Exception:  # noqa: BLE001 - observers must not kill the run
                logger.exception(
                    "%s.on_agent_event failed on %s (ignored)",
                    type(middleware).__name__,
                    type(event).__name__,
                )

    async def _prepare_event(self, event: AgentEvent) -> AgentEvent:
        await self._notify_middlewares(event)
        return event

    async def _apply_before_llm(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> list[Message]:
        updated = messages
        for middleware in self.middlewares:
            updated = await middleware.on_before_llm(updated, config)
        return updated

    async def _apply_before_tool(
        self,
        call: ToolCallEvent,
    ) -> ToolCallEvent | None:
        current: ToolCallEvent | None = call
        for middleware in self.middlewares:
            if current is None:
                return None
            current = await middleware.on_before_tool(current)
        return current

    async def _apply_after_tool(
        self,
        call: ToolCallEvent,
        result: str,
        error: bool,
    ) -> str:
        updated = result
        for middleware in self.middlewares:
            updated = await middleware.on_after_tool(call, updated, error)
        return updated

    # ── Outer loop ──────────────────────────────────────────────────────

    async def _stream_impl(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> AsyncIterator[AgentEvent]:
        """The outer ReAct loop.

        Iterates up to ``max_iterations`` times, delegating each
        iteration to :meth:`AgentLoop.run_iteration` and translating its
        internal sentinels into the public event stream.
        """
        input_snapshot = list(messages)
        history = list(messages)
        self._history = history
        steps: list[RunStep] = []
        total_cost_usd = 0.0
        total_credits = 0.0

        # Reasoning sandwich (#145): per-iteration effort scheduling.  When no
        # scheduler is installed these stay inert and every iteration reuses
        # the caller's ``config`` untouched — the behaviour is identical to
        # the pre-#145 loop.  ``iteration_index`` drives the planning/exec/
        # verify heuristic; ``last_tool_error`` is set when a tool call in the
        # previous iteration produced an error (see the loop below).
        iteration_index = 0
        last_tool_error = False
        # Consecutive nudges; reset by any turn that runs a tool.
        empty_final_retries = 0
        # Last cut answer with text, returned if the budget runs out later.
        cut_answer: str | None = None
        # A nudged turn was cut, so a blank ending means an unfinished run.
        cut_nudged = False

        # Cache-aware tool masking (#148): when the catalog is over the
        # budget the bound ``definitions()`` goes through the chain —
        # re-resolved on every LLM call so tools revealed via `discover`
        # appear from the next step, while the already-sent prefix stays
        # byte-stable (KV cache).
        if self._tool_catalog.active:
            llm_tools = self._tool_catalog.definitions
        else:
            llm_tools = [
                ToolDefinition(
                    name=tool.name,
                    description=tool.description,
                    parameters=tool.parameters,
                )
                for tool in self.tools
            ]
        llm_call = build_llm_call_chain(self.chat, self.middlewares, llm_tools)
        visible_definitions = llm_tools() if callable(llm_tools) else llm_tools

        yield await self._prepare_event(
            AgentStartEvent(
                model=config.model,
                message_count=len(messages),
                max_iterations=self.max_iterations,
                tool_count=len(visible_definitions),
                tool_definitions_tokens=_count_tool_definition_tokens(
                    visible_definitions
                ),
                tool_masked=(
                    self._tool_catalog.hidden_count()
                    if self._tool_catalog.active
                    else 0
                ),
            )
        )

        for _ in range(self.max_iterations):
            # Reasoning sandwich (#145): derive this iteration's effort from
            # the scheduler (if any) and shallow-copy the config so the
            # per-request effort can vary across iterations without mutating
            # the caller's config.  Inert when no scheduler is installed.
            iteration_config = config
            if self.effort_scheduler is not None:
                effort = self.effort_scheduler(iteration_index, last_tool_error)
                iteration_config = replace(config, reasoning_effort=effort)

            tool_error_this_iteration = False
            try:
                history = await self._apply_before_llm(history, iteration_config)
            except Exception as exc:  # noqa: BLE001 - end the run cleanly
                logger.error("on_before_llm middleware raised: %r", exc)
                yield await self._prepare_event(
                    AgentErrorEvent(
                        message=f"Middleware error before LLM call: "
                        f"{type(exc).__name__}: {exc}",
                        code="middleware_error",
                        retryable=False,
                    )
                )
                return
            self._history = history

            iteration_done = False
            async for event in self._loop.run_iteration(
                history=history,
                config=iteration_config,
                llm_call=llm_call,
                steps=steps,
            ):
                # Track tool failures for the sandwich's verification phase:
                # the iteration *after* a failed tool call is a verification
                # step (the model needs to reason about the failure).
                if isinstance(event, AgentToolDoneEvent):
                    # The model is working again: its next stall gets the
                    # full nudge budget.
                    empty_final_retries = 0
                    if event.error is not None:
                        tool_error_this_iteration = True

                if isinstance(event, IterationCost):
                    total_cost_usd += event.cost_usd
                    total_credits += event.credits
                    continue

                if isinstance(event, IterationFinal):
                    nudge = _continue_nudge(event)
                    # Never on the last iteration: a cut answer beats a
                    # max_iterations error with no answer at all.
                    if (
                        nudge is not None
                        and empty_final_retries < self.max_empty_final_retries
                        and iteration_index + 1 < self.max_iterations
                    ):
                        empty_final_retries += 1
                        logger.info(
                            "Turn ended %s; asking the model to continue (%d/%d)",
                            "at max_tokens" if event.truncated else "empty",
                            empty_final_retries,
                            self.max_empty_final_retries,
                        )
                        if event.truncated:
                            cut_nudged = True
                        if event.truncated and (event.final_content or "").strip():
                            cut_answer = event.final_content
                        _drop_empty_assistant_turn(history)
                        history.append(Message(role="user", content=nudge))
                        continue
                    iteration_done = True
                    final_text = event.final_content
                    truncated = event.truncated
                    if not (final_text or "").strip():
                        # Not nudged (last iteration or retries spent): a
                        # blank turn must not discard the saved cut answer,
                        # nor report a run cut earlier as complete.
                        if cut_answer is not None:
                            final_text = cut_answer
                        truncated = truncated or cut_nudged
                    result = AgentRunResult(
                        final_content=final_text,
                        history=history,
                        input_messages=input_snapshot,
                        steps=steps,
                        total_cost_usd=total_cost_usd,
                        total_credits=total_credits,
                        truncated=truncated,
                    )
                    yield await self._prepare_event(AgentDoneEvent(result=result))
                    return

                if isinstance(event, IterationFailed):
                    iteration_done = True
                    yield await self._prepare_event(event.error_event)
                    return

                yield event

            # Advance the sandwich state for the next iteration.
            iteration_index += 1
            last_tool_error = tool_error_this_iteration

            if iteration_done:
                return

        if cut_answer is not None:
            # A nudged cut answer beats a max_iterations error with none.
            result = AgentRunResult(
                final_content=cut_answer,
                history=history,
                input_messages=input_snapshot,
                steps=steps,
                total_cost_usd=total_cost_usd,
                total_credits=total_credits,
                truncated=True,
            )
            yield await self._prepare_event(AgentDoneEvent(result=result))
            return

        yield await self._prepare_event(
            AgentErrorEvent(
                message=(
                    "Agent reached "
                    f"max_iterations={self.max_iterations} without a final answer."
                ),
                code="max_iterations",
                retryable=False,
            )
        )


#: User message sent when a turn was cut at the output-token limit. The
#: final answer that follows replaces the cut one, so ask for all of it.
TRUNCATED_NUDGE = (
    f"{CONTINUE_NUDGE_PREFIX} Your last response hit the output token limit "
    "before you finished, so it was cut off. Continue the task: keep your "
    "reasoning short and call the tools you need. If the work is done, give "
    "your complete final answer again from the start: it replaces the cut one."
)

#: User message sent when a turn came back with no text and no tool call.
EMPTY_NUDGE = (
    f"{CONTINUE_NUDGE_PREFIX} Your last response was empty (no text, no tool "
    "call). Continue the task: call the tools you need, or give your final "
    "answer if the work is done."
)


def is_continue_nudge(message: Message) -> bool:
    """True for a nudge the engine wrote, not a turn the user sent.

    Background-task delivery can merge results into the nudge, turning it
    into block content; the nudge text then leads the first text block.
    """
    if message.role != "user":
        return False
    content = message.content
    if isinstance(content, str):
        return content.startswith(CONTINUE_NUDGE_PREFIX)
    first_text = next((b.text for b in content if isinstance(b, TextBlock)), "")
    return first_text.startswith(CONTINUE_NUDGE_PREFIX)


def _drop_empty_assistant_turn(history: list[Message]) -> None:
    """Remove a trailing assistant turn with no text and no tool call.

    Gemini rejects a model turn with no parts (``contents.parts must not be
    empty``), and the turn carries nothing the model needs to continue.
    """
    if not history:
        return
    last = history[-1]
    if last.role != "assistant":
        return
    content = last.content
    if isinstance(content, str):
        empty = not content.strip()
    else:
        empty = all(
            isinstance(block, TextBlock) and not block.text.strip() for block in content
        )
    if empty:
        history.pop()


def _continue_nudge(final: IterationFinal) -> str | None:
    """The nudge for a turn that cannot be a final answer, else None."""
    if final.truncated:
        return TRUNCATED_NUDGE
    if not (final.final_content or "").strip():
        return EMPTY_NUDGE
    return None
