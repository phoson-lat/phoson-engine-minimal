"""
Module for agent middlewares.
"""

import json
import time
import hashlib
import warnings
from abc import ABC
from dataclasses import dataclass
from collections.abc import Callable, AsyncIterator

from phoson_llm.schemas import (
    Message,
    LLMEvent,
    ErrorEvent,
    ModelConfig,
    ToolCallEvent,
)
from phoson_agent.models import AgentEvent, AgentStartEvent
from phoson_agent.exceptions import DoomLoopDetectedError

LLMCallNext = Callable[
    [list[Message], ModelConfig],
    AsyncIterator[LLMEvent],
]


class AgentMiddleware(ABC):
    """
    Base class for agent engine middlewares.
    """

    async def on_before_llm(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> list[Message]:
        """Hook executed before calling the LLM."""
        return messages

    async def wrap_llm_call(
        self,
        call_next: LLMCallNext,
        messages: list[Message],
        config: ModelConfig,
    ) -> AsyncIterator[LLMEvent]:
        """Wraps the LLM call to intercept events."""
        async for event in call_next(messages, config):
            yield event

    async def on_before_tool(
        self,
        call: ToolCallEvent,
    ) -> ToolCallEvent | None:
        """Hook executed before executing a tool."""
        return call

    async def on_after_tool(
        self,
        call: ToolCallEvent,
        result: str,
        error: bool,
    ) -> str:
        """Hook executed after executing a tool."""
        return result

    async def on_agent_event(self, event: AgentEvent) -> None:
        """Hook executed on any agent event."""
        return None


class ModalityGateMiddleware(AgentMiddleware):
    """Send a model only the media it can read.

    After ``/model`` switches to a model without a modality (a text-only model
    in a conversation that already holds images, say), the provider would
    reject the request. This middleware swaps each unreadable block for a text
    note *in the request only*: ``wrap_llm_call`` hands the next layer a copy
    and the engine's history keeps the originals, so switching back to a
    capable model restores them. Models the capability registry knows nothing
    about are sent everything, as before.

    Args:
        provider: Zero-arg callable returning the active provider name. Read
            on every call because ``/model`` can change it mid-session.
    """

    def __init__(self, provider: Callable[[], str]) -> None:
        self._provider = provider

    async def wrap_llm_call(
        self,
        call_next: LLMCallNext,
        messages: list[Message],
        config: ModelConfig,
    ) -> AsyncIterator[LLMEvent]:
        from phoson_llm.capabilities import (
            has_media,
            gate_messages,
            refresh_openrouter_capabilities,
        )

        try:
            provider = self._provider()
            if provider == "openrouter" and has_media(messages):
                # The adapter refreshes the catalog only when media is left in
                # the request, which this gate may have just removed: a stale
                # entry would then never be corrected. Cached, best effort.
                await refresh_openrouter_capabilities()
            gated, _ = gate_messages(messages, provider, config.model)
        except Exception:  # noqa: BLE001 - the gate must never block a request
            gated = messages
        async for event in call_next(gated, config):
            yield event


class RetryMiddleware(AgentMiddleware):
    """Middleware to automatically retry LLM calls on errors.

    .. deprecated::
        Use :class:`phoson_llm.retry.RetryingChat` instead. It has the
        correct streaming semantics (it only retries *before* any token has
        been emitted, so a committed stream is never re-run and output is
        never duplicated) and it is the layer the CLI actually wires up via
        :func:`phoson_cli.config.build_chat`. This middleware marks a call
        as "visible" on the very first ``LLMStartEvent`` every adapter
        emits, so a retryable error that arrives after the start is
        re-sent instead of retried — it effectively never retries. It is
        kept (and only emits a deprecation warning on construction) so
        existing code that imports it keeps working; do not add it to a
        new middleware chain.
    """

    def __init__(
        self,
        max_retries: int = 2,
        base_delay_seconds: float = 0.5,
        backoff_multiplier: float = 2.0,
    ) -> None:
        warnings.warn(
            "RetryMiddleware is deprecated and does not reliably retry "
            "(a stream is marked visible on LLMStartEvent, which every "
            "adapter emits first). Wrap your chat in "
            "phoson_llm.retry.RetryingChat instead — the CLI does this "
            "automatically via build_chat (config.llm_max_attempts).",
            DeprecationWarning,
            stacklevel=2,
        )
        self.max_retries = max_retries
        self.base_delay_seconds = base_delay_seconds
        self.backoff_multiplier = backoff_multiplier

    async def wrap_llm_call(
        self,
        call_next: LLMCallNext,
        messages: list[Message],
        config: ModelConfig,
    ) -> AsyncIterator[LLMEvent]:
        import asyncio

        attempt = 0

        while True:
            visible_event_seen = False
            retryable_error: ErrorEvent | None = None

            async for event in call_next(messages, config):
                if (
                    isinstance(event, ErrorEvent)
                    and event.retryable
                    and not visible_event_seen
                ):
                    retryable_error = event
                    break

                if not isinstance(event, (ErrorEvent,)):
                    visible_event_seen = True

                yield event

            if retryable_error is None:
                return

            attempt += 1
            if attempt > self.max_retries:
                yield retryable_error
                return

            delay = self.base_delay_seconds * (self.backoff_multiplier ** (attempt - 1))
            await asyncio.sleep(delay)


# ── Doom loop detection (#142) ─────────────────────────────────────────────


@dataclass
class _LoopEntry:
    """Per-fingerprint doom-loop state: consecutive error count."""

    error_count: int = 0


class DoomLoopMiddleware(AgentMiddleware):
    """Detects a doom loop: the same tool call failing ``n`` times in a row.

    A "same tool call" is one with an identical
    :meth:`_fingerprint` — tool name plus normalized args (sorted keys,
    stripped string values, whitespace-collapsed). Only **errors** count
    toward the loop: a successful result resets that fingerprint's
    counter, so legitimate "retry until it works" sequences that
    eventually succeed never trip the detector.

    Modes:

    - ``"inject"`` (default): when the ``n``-th consecutive error of a
      fingerprint lands, the *result* of that call is annotated with a
      ``[⚠ doom-loop]`` observation so the model is told to change
      approach. The run continues.
    - ``"abort"``: once the threshold is reached, the **next** call with
      the same fingerprint is refused — :meth:`on_before_tool` raises
      :class:`~phoson_agent.exceptions.DoomLoopDetectedError`. Inside
      the engine the tool runner converts that into an actionable error
      result (the run continues, the model sees why); a direct caller of
      the hook can catch it to terminate the run.

    State is per-run: :meth:`on_agent_event` resets everything on
    :class:`~phoson_agent.models.AgentStartEvent`.

    ``n <= 0`` disables the middleware entirely (every hook is a
    no-op) — this is how ``PHOSON_LOOP_DETECT_N=0`` turns detection off.
    """

    def __init__(self, n: int = 3, mode: str = "inject") -> None:
        if mode not in ("inject", "abort"):
            raise ValueError(
                f"DoomLoopMiddleware mode must be 'inject' or 'abort', got {mode!r}"
            )
        self._n = n
        self._mode = mode
        self._disabled = n <= 0
        self._counts: dict[str, _LoopEntry] = {}
        self._triggered: set[str] = set()

    # ── hooks ─────────────────────────────────────────────────────────

    async def on_before_tool(self, call: ToolCallEvent) -> ToolCallEvent | None:
        if self._disabled:
            return call
        if self._mode == "abort" and self._fingerprint(call) in self._triggered:
            raise DoomLoopDetectedError(
                f"Doom loop: {self._n} consecutive errors for {call.tool_name}; "
                "refusing to repeat the identical call. "
                "Change the approach (different args or a different tool).",
                tool_name=call.tool_name,
            )
        return call

    async def on_after_tool(
        self,
        call: ToolCallEvent,
        result: str,
        error: bool,
    ) -> str:
        if self._disabled:
            return result

        fingerprint = self._fingerprint(call)
        if not error:
            # A success breaks the loop for this fingerprint.
            self._counts.pop(fingerprint, None)
            return result

        entry = self._counts.get(fingerprint)
        if entry is None:
            entry = _LoopEntry()
            self._counts[fingerprint] = entry
        entry.error_count += 1

        if entry.error_count >= self._n and fingerprint not in self._triggered:
            self._triggered.add(fingerprint)
            if self._mode == "inject":
                result = (
                    result + f"\n\n[⚠ doom-loop] {call.tool_name} has now failed "
                    f"{entry.error_count} times in a row with the same "
                    "arguments. Repeating it will not work — change the "
                    "approach (different arguments, a different tool, or "
                    "fix the underlying problem first)."
                )
        return result

    async def on_agent_event(self, event: AgentEvent) -> None:
        if isinstance(event, AgentStartEvent):
            self._counts.clear()
            self._triggered.clear()

    # ── fingerprinting ────────────────────────────────────────────────

    def _fingerprint(self, call: ToolCallEvent) -> str:
        """Stable hash of (tool name, normalized args)."""
        normalized = self._normalize_args(call.args)
        payload = f"{call.tool_name}:{normalized}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _normalize_args(args: dict) -> str:
        """Canonical form of a tool call's args.

        Two calls are "identical" when this returns the same string:
        keys are sorted, string values are stripped and whitespace is
        collapsed (so ``"pytest -q"`` ≡ ``"pytest  -q "``), and non-string
        scalars are stringified. Dict/list values are serialized with
        sorted keys so key order cannot hide a difference.
        """
        normalized: dict[str, str] = {}
        for key in sorted(args):
            value = args[key]
            if isinstance(value, str):
                normalized[key] = " ".join(value.split())
            elif isinstance(value, (dict, list)):
                normalized[key] = json.dumps(value, sort_keys=True, default=str)
            else:
                normalized[key] = str(value)
        return json.dumps(normalized, sort_keys=True)


# ── Budget notice (one-shot runs) ────────────────────────────────────────

#: Fractions of the step or time budget at which the model is told to wrap up.
BUDGET_NOTICE_THRESHOLDS: tuple[float, ...] = (0.75, 0.9)


class BudgetNoticeMiddleware(AgentMiddleware):
    """Tell the model when a run nears its step or wall-clock limit.

    A run that hits ``max_iterations`` or the wall-clock budget ends with no
    final answer, often in the middle of an edit. This middleware appends a
    short ``[budget]`` note to the result of the first tool call made after
    each threshold in :data:`BUDGET_NOTICE_THRESHOLDS` is crossed, so the
    model can finish, verify and answer in time.

    The note rides on a tool result, which is new text at the end of the
    history: earlier messages are never rewritten, so the provider's prompt
    cache keeps its prefix. Each threshold fires at most once per run, and
    one note covers every threshold crossed so far. Steps are LLM calls,
    counted in :meth:`on_before_llm`; the clock starts at
    :class:`~phoson_agent.models.AgentStartEvent`. A ``run_budget_seconds``
    of None or ``<= 0`` disables the time check.
    """

    def __init__(
        self,
        *,
        max_iterations: int,
        run_budget_seconds: float | None = None,
        thresholds: tuple[float, ...] = BUDGET_NOTICE_THRESHOLDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_iterations <= 0:
            raise ValueError(f"max_iterations must be > 0, got {max_iterations}")
        if not thresholds or any(not 0 < t < 1 for t in thresholds):
            raise ValueError(f"thresholds must be in (0, 1), got {thresholds!r}")
        self._max_iterations = max_iterations
        has_budget = bool(run_budget_seconds) and run_budget_seconds > 0
        self._budget = run_budget_seconds if has_budget else None
        self._thresholds = tuple(sorted(thresholds))
        self._clock = clock
        self._step = 0
        self._start: float | None = None
        self._fired = 0  # thresholds already announced

    async def on_agent_event(self, event: AgentEvent) -> None:
        if isinstance(event, AgentStartEvent):
            self._step = 0
            self._start = self._clock()
            self._fired = 0

    async def on_before_llm(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> list[Message]:
        if self._start is None:
            self._start = self._clock()
        self._step += 1
        return messages

    def _used(self) -> float:
        """The larger of the step and time fractions used so far."""
        used = self._step / self._max_iterations
        if self._budget is not None and self._start is not None:
            used = max(used, (self._clock() - self._start) / self._budget)
        return used

    async def on_after_tool(
        self,
        call: ToolCallEvent,
        result: str,
        error: bool,
    ) -> str:
        used = self._used()
        crossed = sum(1 for t in self._thresholds if used >= t)
        if crossed <= self._fired:
            return result
        self._fired = crossed
        return result + "\n\n" + self._notice()

    def _notice(self) -> str:
        parts = [f"step {self._step} of {self._max_iterations}"]
        if self._budget is not None and self._start is not None:
            elapsed = self._clock() - self._start
            parts.append(f"{elapsed / 60:.0f} of {self._budget / 60:.0f} minutes used")
        last = self._fired == len(self._thresholds)
        action = (
            "You are almost out: stop exploring, make sure the deliverables "
            "are in place, and give your final answer now."
            if last
            else "Start wrapping up: finish the essential work, check it "
            "against the task, and leave room for a final answer."
        )
        return (
            f"[budget] This run is limited ({', '.join(parts)}); at the limit "
            f"it stops with no final answer. {action}"
        )


# ── Environmental context (#143) ─────────────────────────────────────────

#: Prefix of legacy environmental-context request artifacts (``role="user"``
#: with a plain ``[env: ...]`` string), not genuine user turns. Injection is
#: intentionally disabled. The middleware and CLI persistence layer still
#: strip old blocks to keep them out of requests, sessions and rewind (#212).
ENV_CONTEXT_PREFIX = "[env: "


def is_env_context(message: Message) -> bool:
    """True when *message* matches a legacy environmental-context block.

    Injection is disabled, but both the middleware and CLI persistence layer
    use this predicate to remove old request artifacts from history. The
    role, plain-string content and prefix matching remain compatible.
    """
    return (
        message.role == "user"
        and isinstance(message.content, str)
        and message.content.startswith(ENV_CONTEXT_PREFIX)
    )


class EnvironmentalContextMiddleware(AgentMiddleware):
    """Remove legacy env blocks without injecting new environmental context.

    Injection is intentionally disabled on every LLM call, including the
    first and calls with a configured run budget. Only old blocks matching
    :func:`is_env_context` are removed. The returned list is new; the input
    list and retained messages are not mutated or reordered.

    Constructor arguments, validation, :meth:`reset` and per-run bookkeeping
    are retained for compatibility. The step counter and monotonic start
    time reset on :class:`~phoson_agent.models.AgentStartEvent`, but no step
    or elapsed/remaining budget text is computed or added to messages.
    """

    def __init__(
        self,
        *,
        max_iterations: int = 20,
        run_budget_seconds: float | None = None,
    ) -> None:
        if max_iterations <= 0:
            raise ValueError(f"max_iterations must be > 0, got {max_iterations}")
        self._max_iterations = max_iterations
        self._run_budget = run_budget_seconds
        self._step = 0
        self._start_time: float | None = None

    def reset(self) -> None:
        """Restart the step counter and the run clock (new run)."""
        self._step = 0
        self._start_time = time.monotonic()

    async def on_agent_event(self, event: AgentEvent) -> None:
        if isinstance(event, AgentStartEvent):
            self.reset()

    async def on_before_llm(
        self,
        messages: list[Message],
        config: ModelConfig,
    ) -> list[Message]:
        if self._start_time is None:
            self._start_time = time.monotonic()
        self._step += 1

        # The engine folds this output into history. Clean up legacy request
        # artifacts without replacing them or mutating the caller's list.
        return [m for m in messages if not is_env_context(m)]
