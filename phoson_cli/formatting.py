"""Pure renderable formatters (UI-toolkit agnostic).

Formatters that turn *data* into Rich renderables without any
console/spinner/Live state live here so every front end can reuse
them — the classic Renderer prints them to the terminal; a full-screen
front end can print the same objects into a buffered console.

Keep this module dependency-free of console I/O: no ``Console``, no
``print``, no ``Live``, no threads.
"""

import re
import json
import difflib
import logging
import datetime
from typing import TYPE_CHECKING, Any, Final
from dataclasses import field, dataclass

from rich import box
from rich.rule import Rule
from rich.text import Text
from rich.panel import Panel
from rich.style import Style
from rich.console import Group, RenderableType

from phoson_agent import (
    AgentDoneEvent,
    AgentErrorEvent,
    AgentRetryEvent,
    AgentStartEvent,
    AgentToolDoneEvent,
    AgentToolStartEvent,
)

from .theme import Theme

# Re-exported: the registry is built by the UI-free session runtime.
from .tool_render import (  # noqa: F401
    _TOOL_VERBS,
    ToolRenderRegistry,
    build_tool_render_registry,
)
from .shell_context import parse_shell_context

if TYPE_CHECKING:
    from phoson_llm.schemas import Message

#: Raw provider error bodies (often raw JSON) are logged here at debug
#: level so they remain available for troubleshooting without dominating
#: the transcript (I-83). No handler is attached — the process-level
#: logging config decides where it goes.
logger = logging.getLogger("phoson.cli.errors")


def render_reasoning_panel(reasoning: str, theme: Theme) -> Panel:
    """Build the expanded reasoning panel (Ctrl+T post-turn).

    Kept for the classic REPL, which *prints* the full scratchpad. The
    full-screen TUI does not use this box (T-3) — it shows a single
    collapsed line instead; see :func:`render_reasoning_collapsed`.
    """
    return Panel(
        Text(reasoning, style=theme.reasoning),
        title="reasoning",
        title_align="left",
        border_style=theme.muted_deep,
        box=box.ROUNDED,
        padding=(0, 1),
    )


def render_reasoning_collapsed(elapsed_s: float | None, theme: Theme) -> Text:
    """T-3: one muted line for a turn's thinking — the collapsed default.

    A finished turn's reasoning is metadata, not content: instead of a
    large rounded ``Panel`` (see :func:`render_reasoning_panel`, kept for
    the classic REPL) it renders as a single dim line, ``thought 8s``.
    Ctrl+T expands it *in place* (:func:`render_reasoning_expanded`), with
    no box.
    """
    if elapsed_s is None:
        return Text("  ▸ thought", style=theme.muted_deep)
    seconds = max(0, int(round(elapsed_s)))
    return Text(f"  ▸ thought {seconds}s", style=theme.muted_deep)


def render_reasoning_expanded(reasoning: str, theme: Theme) -> Text:
    """T-3: the full reasoning text, shown in place (no panel / no box).

    The in-place expansion of a collapsed ``thought Ns`` line. Indented
    like the collapsed line and rendered in the theme's muted reasoning
    color so it stays visibly secondary to the answer.
    """
    return Text(f"  {reasoning}", style=theme.reasoning)


def render_activity_line(label: str, frame: str, theme: Theme) -> Text:
    """Build the transient in-chat activity indicator for an active turn.

    Unlike a transcript block this is rendered only while a turn is running:
    it gives immediate feedback after Enter, before the provider has emitted
    its first event, and remains animated while thinking, streaming, or
    running a tool.
    """
    return Text.assemble(
        Text(f"{frame} ", style=f"bold {theme.accent}"),
        Text(label, style=theme.muted),
    )


def render_streaming_panel(
    content: str,
    reasoning: str,
    show_reasoning: bool,
    theme: Theme,
    stream_plain: bool = False,
) -> Group:
    """Build the assistant response block: markdown content, no label.

    T-2: there is no per-turn "Phoson" signature — the answer renders as
    bare Markdown (plus a dim reasoning line when shown), matching how a
    human chat transcript reads rather than stamping a product name before
    every reply.

    With ``stream_plain=True`` the content renders as un-parsed text:
    the cheap path used while tokens are still arriving (perf — see the
    comment on the fast path below). Frozen/finalized turns always get
    the full Markdown render.
    """
    renderables: list[RenderableType] = []

    if reasoning and show_reasoning:
        thinking_text = reasoning.strip() or "thinking..."
        renderables.append(Text(thinking_text, style=theme.reasoning))

    if content:
        if stream_plain:
            # Streaming fast path (perf/render-cache): Rich's Markdown
            # parser costs O(content length) per render (~6ms/K chars) and
            # during token streaming it would re-parse ever-growing text
            # on every frame. Plain Text is near-free; the full Markdown
            # render happens once when the turn's text is frozen into the
            # transcript (_freeze_current_text).
            answer_render = Text(content, style=theme.text)
        else:
            try:
                # Lazy import: rich.markdown (and its markdown_it dependency)
                # is only needed for the full Markdown render, not for the
                # plain-text streaming fast path above. Keeping it out of the
                # module import graph lets front ends that never freeze a turn
                # (e.g. a full-screen app import) skip it entirely.
                from .markdown_render import Markdown

                # "none" (Markdown's default) emits no ANSI color at all for
                # plain paragraph text, so inside the full-screen app it falls
                # through to prompt_toolkit's own default foreground (a muted
                # tone, not the terminal's white) — pass the theme color
                # explicitly so the answer always renders in it.
                #
                # hyperlinks=True (IMPROVEMENTS.md G4, #58): Rich's real OSC 8
                # hyperlink escapes (``\x1b]8;;URL\x1b\\``) make links clickable
                # in terminals that support it. prompt_toolkit's ANSI() parser
                # doesn't understand OSC 8 on its own and would tear the
                # sequence apart into literal text — the full-screen render
                # path (fullscreen/render.py) runs
                # ``phoson_cli.hyperlinks.osc8_passthrough`` on the ANSI string
                # before wrapping it in ANSI(), which is what actually carries
                # the sequence through intact. The classic REPL prints
                # straight to a real Console, so it needs no such fix.
                answer_render = Markdown(
                    content,
                    code_theme=theme.code_theme,
                    style=theme.text,
                    hyperlinks=True,
                )
            except Exception:
                answer_render = Text(content, style=theme.text)
        renderables.append(answer_render)
    elif not (reasoning and show_reasoning):
        renderables.append(Text("thinking...", style=theme.muted))

    return Group(*renderables)


def render_start_line(
    event: AgentStartEvent, session_id: str | None, theme: Theme
) -> Text:
    """Session/model line shown at the start of a run (T-2).

    The filled `` assistant `` badge chip is gone — the header already
    carries the model, so this is a plain ``model  session · msgs`` line.
    """
    session = (session_id or "")[:8] or "—"
    return Text.assemble(
        Text(event.model, style=f"bold {theme.accent}"),
        Text(
            f"  session {session}  ·  {event.message_count} msgs",
            style=theme.muted,
        ),
    )


def render_subagent_start_line(event: AgentToolStartEvent, theme: Theme) -> Text:
    """Line shown when an agent/agents tool starts: "spawning subagent(s)"."""
    label = tool_label(event)
    line = Text()
    line.append("  │ ", style=theme.accent_soft)
    line.append("◌ ", style=theme.accent_soft)
    line.append(f"spawning {label}", style=f"bold {theme.accent}")
    return line


def _to_local(dt: datetime.datetime) -> datetime.datetime:
    """Normalize *dt* to naive local wall-clock time.

    Node ``created_at`` values are stored UTC-aware (see
    :func:`phoson_agent.sessions.models._utc_now`), while the live path passes
    a naive local ``datetime.now()``. Both must render as the user's local
    wall-clock time (#212: "Zona horaria: usar la local del sistema"). An aware
    *dt* is converted to the system's local timezone; a naive *dt* is assumed
    to already be local.
    """
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def format_hhmm(dt: datetime.datetime) -> str:
    """Local wall-clock time as ``HH:MM`` (24-hour).

    Used for the turn-end stamp (#212) and per-message timestamps. An aware
    *dt* (node ``created_at`` is stored UTC) is converted to the system's local
    time first; a naive *dt* is already local.
    """
    return _to_local(dt).strftime("%H:%M")


def format_timestamp(
    dt: datetime.datetime, now: "datetime.datetime | None" = None
) -> str:
    """The one local timestamp format for every stamp in the transcript (#212).

    Contextual, so the common case stays short and an older stamp is never
    ambiguous: ``14:32`` today, ``yesterday 14:32``, ``Sep 6 14:32`` earlier
    this year, ``Sep 6 2025 14:32`` before that. Month names (not numbers)
    avoid the DD-MM vs MM-DD trap. Aware datetimes (node ``created_at`` is
    stored UTC) are converted to local first; *now* is injectable for
    deterministic tests.
    """
    now = _to_local(now) if now is not None else datetime.datetime.now()
    dt = _to_local(dt)
    clock = dt.strftime("%H:%M")
    if dt.date() == now.date():
        return clock
    if dt.date() == now.date() - datetime.timedelta(days=1):
        return f"yesterday {clock}"
    day = f"{dt.strftime('%b')} {dt.day}"
    if dt.year == now.year:
        return f"{day} {clock}"
    return f"{day} {dt.year} {clock}"


def _tokens_per_second(steps: "list[Any]") -> float | None:
    """Output tokens / LLM generation time across the run's LLM steps.

    Tool steps are excluded so slow tools don't drag the rate down. Returns
    ``None`` unless *every* timed LLM step reported output tokens: partial
    usage would otherwise show up as an unmarked, misleading measurement.
    """
    tokens = 0
    ms = 0
    for step in steps:
        if getattr(step, "kind", None) != "llm":
            continue
        dur = getattr(step, "duration_ms", 0) or 0
        if dur <= 0:
            continue
        out = getattr(getattr(step, "usage", None), "output", 0) or 0
        if out <= 0:
            return None
        tokens += out
        ms += dur
    if tokens <= 0 or ms <= 0:
        return None
    return tokens / (ms / 1000)


def _estimated_tokens_per_second(steps: "list[Any]", text: str) -> float | None:
    """Fallback for providers that report no usage: ~4 chars per token.

    Only when the run had a single LLM step, so *text* is known to come from
    it; with several steps the producing step is ambiguous (a continuation
    may have replaced or restored the answer), so no estimate is shown.
    """
    llm = [s for s in steps if getattr(s, "kind", None) == "llm"]
    if len(llm) != 1 or not text:
        return None
    ms = getattr(llm[0], "duration_ms", 0) or 0
    if ms <= 0:
        return None
    return (len(text) / 4) / (ms / 1000)


def render_done_line(
    event: AgentDoneEvent, theme: Theme, *, ended_at: "datetime.datetime | None" = None
) -> Text | None:
    """Run summary line (cost + end time), or None when there's nothing to show.

    The line reports *when the turn ended* (local time) rather than the step
    count (#212): at a glance the user cares about "when did it finish" more
    than "how many LLM calls it took". The step count remains available via
    ``/steps``.

    When the run was cut off at the model's token budget (``result.truncated``,
    F-13) a leading ``⚠ truncated`` badge is added in the warning tone so the
    user knows the answer is incomplete rather than a clean completion.

    ``ended_at`` is the turn's end time; it defaults to "now" (the done line
    renders the moment the turn completes) and is injectable for tests.
    """
    r = event.result
    ended = ended_at if ended_at is not None else datetime.datetime.now()
    parts: list[str] = []
    if r.total_cost_usd > 0:
        parts.append(f"${r.total_cost_usd:.5f}")
    parts.append(f"ended {format_timestamp(ended)}")
    tps = _tokens_per_second(r.steps)
    if tps is not None:
        parts.append(f"{tps:.1f} tok/s")
    else:
        est = _estimated_tokens_per_second(r.steps, r.final_content)
        if est is not None:
            parts.append(f"~{est:.1f} tok/s")
    line = Text()
    if r.truncated:
        line.append("  ⚠ truncated", style=theme.warn)
        if parts:
            line.append(f"  {chr(183)} ", style=theme.muted)
    line.append(f"  {chr(183)} ".join(["", *parts]), style=theme.muted)
    return line


def _sanitize_error_message(message: str, limit: int = 80) -> str:
    """Reduce a raw provider error body to a short, readable fragment.

    Provider bodies are often raw JSON (``{"error": {"message": ...}}``
    or ``{"error": "..."}``); when parseable, the innermost
    human-readable message is extracted. Whitespace is collapsed and the
    result truncated to *limit* characters (I-83).
    """
    text = " ".join(message.split())
    if not text:
        return ""
    try:
        payload = json.loads(message)
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, dict):
        candidates: list[object] = [payload.get("message")]
        error = payload.get("error")
        if isinstance(error, str):
            candidates.append(error)
        elif isinstance(error, dict):
            candidates.append(error.get("message"))
        for value in candidates:
            if isinstance(value, str) and value.strip():
                text = " ".join(value.split())
                break
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


#: Error codes whose (sanitized) message is shown together with the hint.
_MESSAGE_WITH_HINT_CODES: Final = frozenset({"connection_error", "timeout"})


def render_error_notice(event: AgentErrorEvent, theme: Theme) -> Text:
    """Build the single-line error warning shown on ``AgentErrorEvent`` (I-83).

    Compact, overwritable replacement for :func:`render_error_panel` in
    the transcript flow::

        ⚠ server_error · retryable — provider-side failure — retry, or switch model
        ⚠ rate_limit · retryable — wait a moment, or switch model with /model

    The detail is the actionable hint for known codes, or a sanitized
    fragment of the raw message otherwise. The raw provider body (often
    raw JSON) is never displayed — it is logged at debug level for
    troubleshooting.
    """
    logger.debug("raw provider error: %s", event.message)
    line = Text()
    line.append("  ⚠ ", style=theme.warn)
    line.append(event.code or "error", style=f"bold {theme.err}")
    if event.retryable:
        line.append(" · retryable", style=theme.muted)
    hint = error_hint(event.code)
    detail = hint or _sanitize_error_message(event.message)
    if hint and event.code in _MESSAGE_WITH_HINT_CODES:
        # For these the message says *where* it failed (host, port, which
        # call timed out): keep it, then the hint.
        message = _sanitize_error_message(event.message)
        if message:
            detail = f"{message} — {hint}"
    if detail:
        line.append(f" — {detail}", style=theme.warn)
    return line


def render_error_panel(event: AgentErrorEvent, theme: Theme) -> Panel:
    """Build the error panel shown on ``AgentErrorEvent``.

    Known error codes get a trailing "hint" line with the actionable next
    step (IMPROVEMENTS.md C4) — e.g. ``auth`` points at /setup.

    Kept for expandable/debug views; the transcript flow uses the
    single-line :func:`render_error_notice` instead (I-83).
    """
    body = Text()
    body.append(event.message, style="bold")
    if event.code:
        body.append(f"\ncode={event.code}", style=theme.muted)
    if event.retryable:
        body.append("  retryable", style=theme.warn)
    hint = error_hint(event.code)
    if hint:
        body.append(f"\nhint: {hint}", style=theme.warn)
    return Panel(
        body,
        title="error",
        border_style=theme.err,
        padding=(0, 1),
        box=box.SQUARE,
        style=theme.panel_bg,
    )


class _HighlightedBlock:
    """Render a ``Text`` as a full-width background band.

    Rich's ``Text`` background only paints the glyphs, which leaves a ragged
    highlight on wrapped turns. This wrapper wraps the text to the console
    width and pads every visual line to the right edge with the same
    background, so a user turn reads as a solid chat-bubble band. With an
    empty *style* (terminal-native tiers) it degrades to a no-op wrapper.
    """

    def __init__(self, text: Text, style: str) -> None:
        self._text = text
        self._style = Style.parse(style) if style else None

    def __rich_console__(self, console, options):  # noqa: ANN001, ANN201
        for line in self._text.wrap(console, options.max_width):
            pad = options.max_width - line.cell_len
            if pad > 0:
                line.append(" " * pad, style=self._style)
            yield line


def _user_line(text: str, theme: Theme, at: "datetime.datetime | None" = None) -> Text:
    """Build the user turn: ``›  <message>  ·  <timestamp>``.

    No speaker label (``You`` was removed) — the ``›`` marker and the
    full-width highlight are enough to identify a typed turn. The stamp
    (:func:`format_timestamp`) sits at the end of the message.
    """
    line = Text(style=theme.badge_user)
    line.append("›  ", style=f"bold {theme.accent_soft}".strip())
    line.append(text, style=theme.text)
    if at is not None:
        line.append(f"  ·  {format_timestamp(at)}", style=theme.muted_deep)
    return line


def render_user_turn(
    text: str, theme: Theme, at: "datetime.datetime | None" = None
) -> Group:
    """Render a user message as a full-width highlighted band (T-2).

    The message reads inline — ``›  hello  ·  14:32`` — with no
    speaker label, and the ``badge_user`` highlight fills the whole width of
    every line so the user's own turns stand out from the assistant's plain
    Markdown at a glance.

    Monitor-wake turns (text beginning with the ``[MONITOR EVENTS]`` or
    ``[BACKGROUND JOB EVENTS]`` banner that the monitor/bgjobs plugins
    produce) are delegated to :func:`render_monitor_wake_turn`, which renders
    them as a compact one-line notice. Detection lives here — the one seam
    both front ends share — so sinks keep calling a single function and never
    special-case monitor wakes themselves.
    """
    if text.lstrip().startswith(_TASK_RESULTS_OPEN):
        return render_task_results_turn(text, theme, at=at)
    if text.lstrip().startswith(_PEER_WAKE_HEADER):
        return render_peer_wake_turn(text, theme, at=at)
    if text.lstrip().startswith(_GOAL_HEADER):
        return render_goal_turn(text, theme, at=at)
    if text.lstrip().startswith(_WAKE_HEADERS):
        return render_monitor_wake_turn(text, theme, at=at)
    return Group(_HighlightedBlock(_user_line(text, theme, at), theme.badge_user))


# ── Monitor-wake notice (I-126 presentation) ─────────────────────────────────
#
# The monitor plugin ships *plain* text on purpose: it has no access to the CLI
# theme, and its output doubles as the model's prompt, so colour codes must
# never leak into context. This presentation layer turns that raw text into a
# single compact notice — colour lives only in Rich style spans, and the
# model-visible message is never touched (it is the raw string itself).

_MONITOR_WAKE_HEADER: Final = "[MONITOR EVENTS]"
# Background-jobs wakes carry their own banner (#217) but share the styling.
_BGJOB_WAKE_HEADER: Final = "[BACKGROUND JOB EVENTS]"
_WAKE_HEADERS: Final = (_MONITOR_WAKE_HEADER, _BGJOB_WAKE_HEADER)
# Named-peer messages (phoson_plugin_peers): rendered as message cards.
_PEER_WAKE_HEADER: Final = "[PEER MESSAGES]"
_PEER_MESSAGE_OPEN_RE = re.compile(r"^>>> (request|message|reply) from (\S+)")
_PEER_MESSAGE_CLOSE: Final = "<<<"
_PEER_KIND_LABEL: Final = {
    "request": "asks you",
    "message": "says",
    "reply": "replied",
}
# ``[name] kind=command fired_at=...`` / ``[name] state=completed ...`` — the
# per-event header line, read here only to recover the monitor name(s).
_MONITOR_EVENT_HEADER_RE = re.compile(r"^\[([A-Za-z0-9._-]+)\]\s+\w+=")


def _wake_monitor_names(text: str) -> list[str]:
    """Recover the unique monitor/bgjob names from a wake payload, in order."""
    names: list[str] = []
    for line in text.split("\n"):
        match = _MONITOR_EVENT_HEADER_RE.match(line)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


# ── Background-task results (phoson_cli.tasks) ─────────────────────────────
#
# Finished background tasks reach the model as a ``<background-task-results>``
# block (an autonomous wake turn, or text appended to a tool-result message
# mid-turn). That block is the model's input and stays untouched; here it is
# shown as one compact card per task instead of a user-coloured wall of text.

_TASK_RESULTS_OPEN: Final = "<background-task-results>"
_TASK_RESULTS_CLOSE: Final = "</background-task-results>"
_TASK_HEADER_RE = re.compile(
    r"^## Task (#\d+) \((\w+): (.*)\) — (\w+) after (\d+)s\s*$"
)
_TASK_STATUS_STYLE: Final = {
    "done": ("✓", "ok"),
    "error": ("✗", "err"),
    "cancelled": ("■", "muted"),
}
#: Output lines previewed under each task (the full result is in the context,
#: and in ``/tasks <n>``).
_TASK_PREVIEW_LINES = 3


def _parse_task_results(text: str) -> tuple[list[dict], str]:
    """Split a results block into per-task dicts and any trailing user text."""
    body, _, rest = text.lstrip().partition(_TASK_RESULTS_CLOSE)
    tasks: list[dict] = []
    current: dict | None = None
    for line in body.splitlines():
        header = _TASK_HEADER_RE.match(line)
        if header:
            label, kind, title, status, seconds = header.groups()
            current = {
                "label": label,
                "kind": kind,
                "title": title,
                "status": status,
                "seconds": int(seconds),
                "lines": [],
            }
            tasks.append(current)
        elif current is not None and line.strip():
            current["lines"].append(line.rstrip())
    return tasks, rest.strip()


def _task_preview(lines: list[str]) -> list[str]:
    """The most telling lines of a task's output: exit code + last lines."""
    kept = [line for line in lines if not line.startswith(("[full log:", "[… "))]
    if len(kept) <= _TASK_PREVIEW_LINES:
        return kept
    return [kept[0], "…", *kept[-(_TASK_PREVIEW_LINES - 1) :]]


def render_task_results_turn(
    text: str, theme: Theme, at: "datetime.datetime | None" = None
) -> Group:
    """Render delivered background-task results as compact cards.

    ``⚙ Task #3 finished · bash: set -e … · 2m 4s`` per task, then a few
    dimmed output lines (exit code, the last lines). Results are autonomous
    input, so this must not read like a typed user turn.
    """
    tasks, rest = _parse_task_results(text)
    items: list[RenderableType] = []
    head = Text()
    head.append("⚙ ", style=f"bold {theme.accent}")
    count = len(tasks)
    head.append(
        "Background task result" + ("s" if count != 1 else ""),
        style=f"bold {theme.accent}",
    )
    if at is not None:
        head.append(f" at {format_timestamp(at)}", style=theme.muted_deep)
    items.append(head)
    for task in tasks:
        icon, style_name = _TASK_STATUS_STYLE.get(task["status"], ("·", "muted"))
        color = getattr(theme, style_name, theme.muted)
        line = Text("  ")
        line.append(f"{icon} {task['label']} ", style=f"bold {color}")
        line.append(task["status"], style=color)
        line.append(f"  ·  {task['kind']}: ", style=theme.muted)
        line.append(task["title"], style=theme.text)
        line.append(
            f"  ·  {format_duration_ms(task['seconds'] * 1000)}", style=theme.muted
        )
        items.append(line)
        for preview in _task_preview(task["lines"]):
            items.append(Text(f"      {preview[:160]}", style=theme.muted_deep))
    if rest:
        items.append(_HighlightedBlock(_user_line(rest, theme, at), theme.badge_user))
    return Group(*items)


def render_monitor_wake_turn(
    text: str, theme: Theme, at: "datetime.datetime | None" = None
) -> Group:
    """Render a monitor/background-job wake as one compact notice line.

    ``⚡ Message from Monitor (cpu-watch) at 14:32`` — a single scannable line
    instead of a bordered card or a wall of payload. Wakes are *autonomous*,
    so they must not read like a typed user turn; the ⚡ marker and the state
    colour make that obvious. The raw wake text is the model's prompt and is
    deliberately not embedded here — nothing is reformatted for the LLM.

    ``at`` is the local receive time; when omitted the ``at …`` clause is
    dropped (direct/unit calls).
    """
    stripped = text.lstrip()
    is_bgjob = stripped.startswith(_BGJOB_WAKE_HEADER)
    source = "Background job" if is_bgjob else "Monitor"
    color = theme.accent if is_bgjob else theme.warn
    names = _wake_monitor_names(text)

    line = Text()
    line.append("⚡ ", style=f"bold {color}".strip())
    line.append(f"Message from {source}", style=f"bold {color}".strip())
    if names:
        line.append(f" ({', '.join(names)})", style=f"bold {color}".strip())
    if at is not None:
        line.append(f" at {format_timestamp(at)}", style=theme.muted_deep)
    return Group(line)


# ── Goal turns (phoson_cli.goals) ────────────────────────────────────────────
#
# ``/goal`` messages open with ``[GOAL] <kind>[ · <detail>]``. They are
# autonomous input, so each kind is a compact card, never a user band.

_GOAL_HEADER: Final = "[GOAL]"
_GOAL_END: Final = "[/GOAL]"
_GOAL_FEEDBACK_OPEN: Final = "<goal-reviewer-feedback>"
_GOAL_FEEDBACK_CLOSE: Final = "</goal-reviewer-feedback>"
_GOAL_HEAD_RE = re.compile(r"^\[GOAL\]\s+([a-z-]+)(?:\s+·\s+(.*))?$")
#: Feedback lines previewed under a review card (the full text is in context).
_GOAL_FEEDBACK_LINES = 6
#: Lead-ins ``goals._continue_prompt`` puts before the objective.
_GOAL_NOTES: Final = (
    "The previous turn failed; retry it. ",
    "The goal was resumed; re-check the current state first. ",
)


def _goal_fields(lines: list[str]) -> dict[str, str]:
    """``Goal:`` / ``Acceptance criteria:`` values from a goal message."""
    fields: dict[str, str] = {}
    for line in lines:
        for key, label in (("goal", "Goal: "), ("criteria", "Acceptance criteria: ")):
            if line.startswith(label):
                fields[key] = line[len(label) :].strip()
    return fields


def _goal_feedback(lines: list[str]) -> list[str]:
    """Reviewer feedback lines (between the feedback tags)."""
    if _GOAL_FEEDBACK_OPEN not in lines:
        return []
    start = lines.index(_GOAL_FEEDBACK_OPEN) + 1
    end = lines.index(_GOAL_FEEDBACK_CLOSE) if _GOAL_FEEDBACK_CLOSE in lines else None
    body = lines[start:end]
    kept = [ln.rstrip() for ln in body if ln.strip() and ln.strip() != "(none)"]
    if len(kept) > _GOAL_FEEDBACK_LINES:
        kept = [*kept[: _GOAL_FEEDBACK_LINES - 1], "…"]
    return kept


def render_goal_turn(
    text: str, theme: Theme, at: "datetime.datetime | None" = None
) -> Group:
    """Render a ``/goal`` message as a compact card.

    - ``start``: ``🎯 Goal started`` + the objective and criteria.
    - ``continue``: one dim line (``🎯 Goal · turn 4 · <objective>``).
    - ``rejected`` / ``checkpoint`` / ``no-verdict``: a coloured reviewer line
      plus the first lines of its feedback.

    The raw text is the model's prompt and is never altered.
    """
    # Whatever follows the closing line is the user's own text (typed while a
    # goal wake was due): show it as a normal turn after the card.
    body, closed, trailing = text.strip().partition(f"\n{_GOAL_END}")
    lines = body.split("\n")
    match = _GOAL_HEAD_RE.match(lines[0].strip())
    kind, detail = (match.group(1), match.group(2) or "") if match else ("", "")
    fields = _goal_fields(lines[1:])
    stamp = f" at {format_timestamp(at)}" if at is not None else ""

    def head(icon: str, label: str, color: str, *, stamped: bool = True) -> Text:
        line = Text()
        line.append(f"{icon} ", style=f"bold {color}".strip())
        line.append(label, style=f"bold {color}".strip())
        if stamp and stamped:
            line.append(stamp, style=theme.muted_deep)
        return line

    items: list[RenderableType] = []
    if kind == "start":
        items.append(head("🎯", "Goal started", theme.accent))
        items.append(Text(f"   {fields.get('goal', '')}", style=theme.text))
        if fields.get("criteria"):
            items.append(Text(f"   criteria: {fields['criteria']}", style=theme.muted))
    elif kind == "continue":
        line = head("🎯", "Goal", theme.accent, stamped=False)
        label = {"retry": "retrying a failed turn", "resumed": "resumed"}.get(
            detail, detail
        )
        line.append(f" · {label}", style=theme.muted)
        # The one-liner's objective is the text before the marker hint.
        body = lines[1] if len(lines) > 1 else ""
        objective = body.split(" — ")[0].strip()
        for prefix in (
            "The previous turn failed; retry it. ",
            "The goal was resumed; re-check the current state first. ",
        ):
            objective = objective.removeprefix(prefix)
        if objective:
            line.append(f" · {objective}", style=theme.muted_deep)
        items.append(line)
    else:
        if kind == "rejected":
            items.append(
                head(
                    "↩",
                    f"Reviewer rejected the completion claim ({detail})",
                    theme.warn,
                )
            )
        elif kind == "checkpoint":
            items.append(
                head("◌", f"Checkpoint review · {detail}: not done yet", theme.warn)
            )
        else:
            items.append(head("◌", "Reviewer gave no verdict", theme.muted))
        for row in _goal_feedback(lines[1:]):
            items.append(Text(f"   {row[:160]}", style=theme.muted))
    if closed and trailing.strip():
        items.append(render_user_turn(trailing.strip(), theme, at=at))
    return Group(*items)


def _parse_peer_messages(text: str) -> list[tuple[str, str, str]]:
    """Recover ``(kind, sender, body)`` triples from a peer wake payload."""
    messages: list[tuple[str, str, str]] = []
    current: tuple[str, str] | None = None
    body: list[str] = []
    for line in text.split("\n"):
        match = _PEER_MESSAGE_OPEN_RE.match(line)
        if current is None and match:
            current = (match.group(1), match.group(2))
            body = []
        elif current is not None and line == _PEER_MESSAGE_CLOSE:
            messages.append((current[0], current[1], "\n".join(body).strip()))
            current = None
        elif current is not None:
            body.append(line)
    return messages


#: Characters of a peer message shown in the recipient's transcript.
_PEER_PREVIEW_CHARS: Final = 60


def _peer_preview(body: str, limit: int = _PEER_PREVIEW_CHARS) -> str:
    """First ``limit`` chars of a message on one line, with ``…`` if cut."""
    flat = " ".join(body.split())
    if len(flat) <= limit:
        return flat
    cut = flat[:limit].rstrip()
    space = cut.rfind(" ")
    if space >= limit // 2:  # prefer cutting on a word boundary
        cut = cut[:space]
    return cut.rstrip(" ,.;:") + "…"


def render_peer_wake_turn(
    text: str, theme: Theme, at: "datetime.datetime | None" = None
) -> Group:
    """Render incoming peer messages as one compact line per message.

    ``📨 @frontend-agent asks you · 14:32: Pásame la doc de la…`` — who
    wrote and a short preview. The full text (and its routing instructions)
    is the model's prompt and stays out of the transcript.
    """
    items: list[RenderableType] = []
    for kind, sender, body in _parse_peer_messages(text):
        line = Text()
        line.append("📨 ", style=f"bold {theme.accent}".strip())
        line.append(f"@{sender}", style=f"bold {theme.accent}".strip())
        line.append(f" {_PEER_KIND_LABEL.get(kind, kind)}", style=theme.muted)
        if at is not None:
            line.append(f" · {format_timestamp(at)}", style=theme.muted_deep)
        preview = _peer_preview(body)
        if preview:
            line.append(": ", style=theme.muted)
            line.append(preview)
        line.no_wrap = True
        line.overflow = "ellipsis"
        items.append(line)
    if not items:  # unparseable payload: fall back to the compact notice
        return render_monitor_wake_turn(text, theme, at=at)
    return Group(*items)


#: Goal status notices (``phoson_cli.goals``) open ``<glyph> Goal <id> …``.
_GOAL_NOTICE_COLORS: Final = {"✓": "ok", "◌": "accent", "⏸": "warn", "■": "warn"}


def _render_goal_notice(message: str, theme: Theme) -> Text | None:
    """Styled goal status line, or ``None`` when ``message`` is not one."""
    glyph = message[:1]
    color_name = _GOAL_NOTICE_COLORS.get(glyph)
    if color_name is None or not message[1:].startswith(" Goal "):
        return None
    color = getattr(theme, color_name)
    head, sep, tail = message[2:].partition(" · ")
    line = Text("  ")
    line.append(f"{glyph} ", style=f"bold {color}".strip())
    line.append(head, style=f"bold {color}".strip())
    if sep:
        line.append(f" · {tail}", style=theme.muted)
    return line


def render_notice(kind: str, message: str, theme: Theme) -> Text:
    """Render an info/warn/error status line (see ``AgentEventSink.notify``)."""
    goal_line = _render_goal_notice(message, theme)
    if goal_line is not None:
        return goal_line
    if kind == "warn":
        return Text(f"  ⚠ {message}", style=theme.warn)
    if kind == "error":
        return Text(f"  ✗ {message}", style=theme.err)
    return Text(f"  {message}", style=theme.muted)


def retry_notice_text(event: AgentRetryEvent) -> str:
    """One-line notice for a turn the engine discarded and is retrying."""
    reason = " ".join(event.reason.split())
    if len(reason) > 80:
        reason = reason[:79] + "…"
    detail = f": {reason}" if reason else ""
    return (
        f"Response interrupted{detail} — partial output discarded, retrying "
        f"({event.attempt}/{event.max_attempts})…"
    )


def tool_args_preview(tool_name: str, args: dict) -> str:
    """Return a compact one-line preview of tool args."""
    if not args:
        return ""
    if len(args) == 1:
        val = next(iter(args.values()))
        s = str(val)
        if len(s) > 72:
            s = s[:69] + "…"
        return f"`{s}`"
    parts = []
    total = 0
    for k, v in args.items():
        s = f"{k}={json.dumps(v)}"
        total += len(s)
        if total > 80:
            parts.append("…")
            break
        parts.append(s)
    return "  ".join(parts)


def tool_label(event: AgentToolStartEvent | AgentToolDoneEvent) -> str:
    """Human-readable label for a tool call (explicit label, or a fallback)."""
    if event.label:
        return event.label
    if event.tool_name == "agent":
        return "subagent"
    if event.tool_name == "agents":
        return "subagents"
    return event.tool_name


# ─── Rich tool cards (IMPROVEMENTS.md C1) ────────────────────────────────────

#: Max rendered diff lines before truncation with an explicit notice.
_DIFF_MAX_LINES: Final[int] = 20
#: Max lines of bash output echoed in the done card.
_BASH_PREVIEW_LINES: Final[int] = 6
_INDENT: Final[str] = "      "

#: Tools whose done card renders a specialized, collapsible body (T-7).
#: A card for one of these shows the ``/details`` hint; a plain tool
#: (read_file, view_image, ...) has no body to collapse.
_BODY_TOOLS: Final[frozenset[str]] = frozenset(
    {"patch_file", "write_file", "bash", "run_code"}
)


def tool_verb(tool_name: str, registry: ToolRenderRegistry | None = None) -> str:
    """Human action phrase for a tool, consulting an optional session registry."""
    spec = registry.get(tool_name) if registry is not None else None
    return (
        spec.verb
        if spec is not None
        else _TOOL_VERBS.get(tool_name, tool_name.replace("_", " "))
    )


#: Per-family glyphs (T-7): one `⚙` for everything read as one action.
#: Families: read/inspect · write/edit · shell · web · skill.
_TOOL_ICONS: Final[dict[str, str]] = {
    "read_file": "📖",
    "list_dir": "📂",
    "grep": "🔍",
    "glob": "🗂",
    "view_image": "🖼",
    "view_media": "🖼",
    "write_file": "✍",
    "patch_file": "🪄",
    "bash": "⌘",
    "run_code": "λ",
    "web_search": "🔎",
    "web_fetch": "🔗",
    "skill": "📜",
}


def tool_icon(tool_name: str, registry: ToolRenderRegistry | None = None) -> str:
    """Tool headline glyph, defaulting to the built-in gear."""
    spec = registry.get(tool_name) if registry is not None else None
    if spec is not None:
        return spec.icon
    return _TOOL_ICONS.get(tool_name, "⚙")


def tool_detail(tool_name: str, args: dict[str, Any]) -> str:
    """One-line detail of *what* is being acted on (path / command / query).

    Falls back to :func:`tool_args_preview` for tools without a dedicated
    detail extractor.
    """
    if tool_name == "bash":
        cmd = str(args.get("command") or "")
        one_line = " ".join(cmd.split())
        return one_line[:72] + ("…" if len(one_line) > 72 else "")
    if tool_name == "run_code":
        # First meaningful line of the script (comments often say what it does).
        code = str(args.get("code") or "")
        first = next((ln.strip() for ln in code.splitlines() if ln.strip()), "")
        return first[:72] + ("…" if len(first) > 72 else "")
    if tool_name in {"grep", "glob"}:
        # The pattern is the useful detail (like bash's command), not the
        # search root — "searching files · def build_" beats "· .".
        pattern = args.get("pattern")
        if isinstance(pattern, str) and pattern:
            return pattern[:72] + ("…" if len(pattern) > 72 else "")
    for key in ("path", "query", "url", "pattern", "name"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return tool_args_preview(tool_name, args)


def unified_diff(
    old_content: str, new_content: str, path: str, context_lines: int = 3
) -> list[str]:
    """Unified diff lines between two file versions (no trailing newlines).

    Returns ``[]`` when the contents are identical.
    """
    diff = difflib.unified_diff(
        old_content.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=path,
        tofile=path,
        n=context_lines,
    )
    return [line.rstrip("\n") for line in diff]


def _card_header(
    tool_name: str,
    args: dict[str, Any],
    theme: Theme,
    registry: ToolRenderRegistry | None = None,
    *,
    expandable: bool = False,
    status: tuple[str, str] | None = None,
    duration_ms: int = 0,
) -> Text:
    """The ``│ [✓] ⚙ <verb> · <detail> [· 12ms]`` headline of a tool card.

    File paths double as OSC 8 ``file://`` links (T-7): Rich emits the
    real hyperlink escape (``link <uri>`` in its style grammar), which
    the full-screen bridge carries through via ``osc8_passthrough`` and
    classic terminals receive natively. ``expandable`` marks cards whose
    done body was collapsed (``/details`` re-renders them). A finished
    card carries its outcome inline — *status* (glyph, style) leads and
    the duration trails — so it costs one line, not two.
    """
    header = Text()
    header.append("  │ ", style=theme.accent_soft)
    if status is not None:
        glyph, glyph_style = status
        header.append(f"{glyph} ", style=glyph_style)
    header.append(f"{tool_icon(tool_name, registry)} ", style=theme.accent_soft)
    header.append(tool_verb(tool_name, registry), style=f"bold {theme.accent}")
    detail = tool_detail(tool_name, args)
    if detail:
        header.append("  ·  ", style=theme.muted)
        detail_style = theme.muted
        if tool_name in {"read_file", "write_file", "patch_file"} and isinstance(
            args.get("path"), str
        ):
            from .hyperlinks import file_uri  # local: formatting stays import-light

            detail_style = f"{theme.muted} link {file_uri(args['path'])}"
        header.append(detail, style=detail_style)
    # 0 = unknown: replayed calls recorded before durations were persisted.
    if duration_ms:
        header.append(f"  ·  {format_duration_ms(duration_ms)}", style=theme.muted)
    if expandable:
        header.append("  ·  /details", style=theme.muted_deep)
    return header


def format_duration_ms(duration_ms: int) -> str:
    """``850ms`` under a second, ``1.2s`` under a minute, ``2m05s`` after."""
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    seconds = duration_ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(round(seconds), 60)
    return f"{minutes}m{secs:02d}s"


def render_tool_start_line(
    event: AgentToolStartEvent,
    theme: Theme,
    registry: ToolRenderRegistry | None = None,
) -> Text:
    """Compact "running tool" line for a regular (non-subagent) tool call."""
    return _card_header(event.tool_name, event.args, theme, registry)


def render_tool_done_line(
    event: AgentToolDoneEvent,
    theme: Theme,
    args: dict[str, Any] | None = None,
    registry: ToolRenderRegistry | None = None,
    *,
    collapsed: bool = False,
) -> RenderableType:
    """Result card for a finished regular (non-subagent) tool call.

    ``args`` should be the call's arguments as captured from the matching
    :class:`AgentToolStartEvent` (done events don't carry them); front ends
    remember them keyed by ``tool_call_id``. Without them the card still
    renders — just without path/command detail or specialized bodies.

    Specialized bodies: colored unified diff for ``patch_file`` (built
    purely from the ``old_content``/``new_content`` args), a created/updated
    summary for ``write_file``, first stdout lines for ``bash``.

    ``collapsed`` (T-7) suppresses those bodies — header + ✓/✗ · duration
    only — the way a transcript card reads once the work is done; the
    front end re-renders the same call uncollapsed on ``/details``.
    """
    call_args: dict[str, Any] = args or {}
    has_body = event.tool_name in _BODY_TOOLS and not event.error
    subagent = not event.error and event.tool_name in {"agent", "agents"}
    status = None if subagent else ("✗", theme.err) if event.error else ("✓", theme.ok)
    parts: list[RenderableType] = [
        _card_header(
            event.tool_name,
            call_args,
            theme,
            registry,
            expandable=has_body and not collapsed,
            status=status,
            duration_ms=0 if subagent else event.duration_ms,
        )
    ]

    # Subagent tools without parseable metrics keep their dedicated
    # "✓ spawned" outcome line instead of a generic check.
    if subagent:
        label = tool_label(event)
        spawned = Text("  │ ", style=theme.accent_soft)
        spawned.append("✓ ", style=theme.ok)
        spawned.append(f"spawned {label}", style=theme.ok)
        spawned.append(f"  ·  {event.duration_ms}ms", style=theme.muted)
        return Group(*parts, spawned)

    if event.error:
        lines = event.error.splitlines() or [""]
        failure = Text("  │   ", style=theme.accent_soft)
        failure.append(lines[0][:72], style=theme.err)
        parts.append(failure)
    elif not collapsed:
        parts.extend(_outcome_body(event.tool_name, call_args, event.result, theme))

    return Group(*parts)


#: A finished tool call as the transcript remembers it: the done event plus
#: the args captured from its start event (done events don't carry them).
ToolCallRecord = tuple[AgentToolDoneEvent, dict[str, Any]]

#: Distinct tool names listed on a summary line before eliding the rest.
_SUMMARY_MAX_NAMES: Final[int] = 4


def render_tool_group_summary(
    calls: "list[ToolCallRecord]",
    theme: Theme,
    registry: ToolRenderRegistry | None = None,  # noqa: ARG001 - API symmetry
) -> Text:
    """One line standing for a whole run of consecutive tool calls.

    ``│ ⚙ 7 tools used · read_file ×4, grep ×2, bash · 1 error · 3.2s``.
    Errors are always counted so a failure never hides inside the fold;
    the total duration is omitted when no call has a known one.
    """
    from .tools.subagent_panel import _format_duration  # local: import cycle

    counts: dict[str, int] = {}
    for event, _args in calls:
        counts[event.tool_name] = counts.get(event.tool_name, 0) + 1
    names = [
        f"{name} ×{count}" if count > 1 else name
        for name, count in list(counts.items())[:_SUMMARY_MAX_NAMES]
    ]
    if len(counts) > _SUMMARY_MAX_NAMES:
        names.append("…")
    errors = sum(1 for event, _args in calls if event.error)
    total_ms = sum(event.duration_ms for event, _args in calls)

    line = Text("  │ ", style=theme.accent_soft)
    line.append("⚙ ", style=theme.accent_soft)
    noun = "tool" if len(calls) == 1 else "tools"
    line.append(f"{len(calls)} {noun} used", style=f"bold {theme.accent}")
    line.append("  ·  ", style=theme.muted)
    line.append(", ".join(names), style=theme.muted)
    if errors:
        line.append("  ·  ", style=theme.muted)
        line.append(f"✗ {errors} {'error' if errors == 1 else 'errors'}", theme.err)
    if total_ms:
        line.append("  ·  ", style=theme.muted)
        line.append(_format_duration(total_ms), style=theme.muted)
    line.append("  ·  /details", style=theme.muted_deep)
    return line


def render_tool_group(
    calls: "list[ToolCallRecord]",
    theme: Theme,
    mode: str,
    registry: ToolRenderRegistry | None = None,
) -> list[RenderableType]:
    """Render a finished run of tool calls at a ``/details`` level.

    ``summary`` folds the run into one line; ``headers`` keeps one
    collapsed card per call; ``full`` restores every card's body.
    """
    if not calls:
        return []
    if mode == "summary":
        return [render_tool_group_summary(calls, theme, registry)]
    return [
        render_tool_done_line(
            event, theme, args=args, registry=registry, collapsed=mode != "full"
        )
        for event, args in calls
    ]


def _outcome_body(
    tool_name: str, args: dict[str, Any], result: str, theme: Theme
) -> list[RenderableType]:
    """Specialized outcome lines for the done card (empty for plain tools)."""
    if tool_name == "patch_file":
        return _diff_body(args, theme)
    if tool_name == "write_file":
        return _write_summary_body(args, result, theme)
    if tool_name in ("bash", "run_code"):
        return _bash_output_body(result, theme)
    return []


def _diff_body(args: dict[str, Any], theme: Theme) -> list[RenderableType]:
    """Colored unified-diff body for a finished patch_file call.

    T-7: ``+``/``-`` lines carry a subtle full-line background
    (``diff_add_bg``/``diff_del_bg``) in addition to the prefix color —
    the genre's diff look. Tiers without a background token (ansi,
    system, no-color) fall back to prefix color only.
    """
    path = str(args.get("path") or "(file)")
    old_content = args.get("old_content")
    new_content = args.get("new_content")
    if not isinstance(old_content, str) or not isinstance(new_content, str):
        return []

    lines = unified_diff(old_content, new_content, path)
    rendered: list[RenderableType] = []
    diff_line: str
    for i, diff_line in enumerate(lines):
        if i >= _DIFF_MAX_LINES:
            hidden = len(lines) - i
            rendered.append(
                Text(f"{_INDENT}… +{hidden} more diff lines", style=theme.muted)
            )
            break
        bg = ""
        if diff_line.startswith("+"):
            bg = theme.diff_add_bg
        elif diff_line.startswith("-"):
            bg = theme.diff_del_bg
        if diff_line.startswith("-"):
            color = theme.err if bg else theme.muted
        elif diff_line.startswith("+"):
            color = theme.ok if bg else theme.muted
        elif diff_line.startswith("@@"):
            color = theme.accent_soft
        else:
            color = theme.muted
        rendered.append(
            Text(f"{_INDENT}{diff_line}", style=color + (f" {bg}" if bg else ""))
        )
    return rendered


def _write_summary_body(
    args: dict[str, Any], result: str, theme: Theme
) -> list[RenderableType]:
    """``created src/x.py · 42 lines · 1.8 KB`` summary for write_file.

    T-7: the tool result itself now says *Created* or *Updated*
    (tools/files.py checks existence before writing) — the card mirrors
    it instead of always claiming ``created`` on an overwrite.
    """
    path = str(args.get("path") or "")
    content = args.get("content")
    if not isinstance(content, str):
        return []
    lines = content.count("\n") + (0 if content.endswith("\n") else 1)
    size = len(content.encode("utf-8"))
    size_text = f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"
    verb = "updated" if result.lstrip().lower().startswith("updated") else "created"
    summary = Text(_INDENT)
    summary.append(f"{verb} ", style=theme.ok)
    summary.append(path, style=f"bold {theme.text}")
    summary.append(f"  ·  {lines} lines  ·  {size_text}", style=theme.muted)
    return [summary]


#: Full OSC (operating-system command) sequences in raw command output —
#: window titles (``\\x1b]0;title\\x07``), XTerm colors, etc. Bash stdout is
#: the one place such bytes reach the transcript: ``Text.from_ansi`` only
#: understands SGR, so an OSC would be kept as literal text and rendered
#: through ``prompt_toolkit``'s ``ANSI()`` as visible garbage (F-42).
#: Terminated by BEL (``\\x07``) or ST (``\\x1b\\\\``); the payload must not
#: cross a newline or the next ESC.
_OSC_RE = re.compile(r"\x1b\][^\x1b\x07\n]*(?:\x07|\x1b\\)")


def _bash_output_body(result: str, theme: Theme) -> list[RenderableType]:
    """First stdout/stderr lines for a finished bash call (timeouts included).

    Bash output is terminal output: commands like ``ls --color``, ``git``,
    or scripts that set the window title emit raw SGR and OSC escapes. The
    card's ``Text`` must not carry the OSC ones — ``prompt_toolkit``'s
    ``ANSI()`` parser would render ``\\x1b]0;title\\x07`` as literal text and
    leave stray control bytes in the frozen transcript (F-42). The OSC
    sequences are stripped and the remainder is parsed with
    ``Text.from_ansi``, which keeps real colors as Rich styles; anything it
    does not understand (e.g. a truncated CSI from a torn stream) stays
    literal, which is safe.
    """
    stripped = result.strip()
    if not stripped:
        return []
    # Split on newlines only: ``splitlines`` would also split on the bare
    # ``\r`` a progress bar uses to redraw its line (handled below).
    out_lines = stripped.split("\n")
    shown = out_lines[:_BASH_PREVIEW_LINES]
    rendered: list[RenderableType] = []
    for line in shown:
        # A carriage return rewinds the line (progress bars): the terminal
        # would show only what was written last, so keep just that part.
        line = line.rstrip("\r").rsplit("\r", 1)[-1]
        clean = _OSC_RE.sub("", line[:100])
        line_text = Text.from_ansi(clean, style=theme.text)
        rendered.append(Text(_INDENT, style=theme.text) + line_text)
    if len(out_lines) > _BASH_PREVIEW_LINES:
        rendered.append(
            Text(
                f"{_INDENT}… +{len(out_lines) - _BASH_PREVIEW_LINES} more lines",
                style=theme.muted,
            )
        )
    return rendered


@dataclass
class ReplayToolGroup:
    """A run of consecutive tool calls in a replayed history (one "tramo").

    :func:`history_blocks` yields these unrendered so a front end that can
    re-render the transcript (the full-screen ``/details``) keeps the calls;
    :func:`render_history` renders them in place at a fixed level.
    """

    calls: "list[ToolCallRecord]" = field(default_factory=list)


def history_blocks(
    messages: "list[Message]",
    theme: Theme,
    tail: int | None = None,
    timestamps: "list[datetime.datetime | None] | None" = None,
    tool_durations: "dict[str, int] | None" = None,
) -> "list[RenderableType | ReplayToolGroup]":
    """Replay a list of Message objects as transcript blocks.

    ``timestamps`` (#212) is an optional per-message parallel list of local
    datetimes (``None`` entries = no stamp). When given, each user message is
    stamped with its time and each assistant turn ends with ``· ended HH:MM``
    (its last message's time), matching the live done line. It must align
    with *messages* **before** any tail trim.

    Tool calls are paired with their results by ``tool_call_id`` and
    grouped into :class:`ReplayToolGroup` runs: assistant text or a user
    turn closes the current run, so each group is exactly what the live
    transcript showed between two pieces of text. ``tool_durations`` maps
    ``tool_call_id`` to the persisted duration (absent = unknown).
    """
    from phoson_llm.schemas import TextBlock, ToolUseBlock, ToolResultBlock

    items: list[RenderableType | ReplayToolGroup] = []
    durations = tool_durations or {}

    if tail is not None and len(messages) > tail:
        above = len(messages) - tail
        items.append(Rule(f"{above} messages above", style=theme.muted_deep))
        messages = messages[-tail:]
        if timestamps is not None:
            timestamps = timestamps[-tail:]

    items.append(Text(" session history ", style=theme.muted))

    results: dict[str, ToolResultBlock] = {
        block.tool_call_id: block
        for msg in messages
        if not isinstance(getattr(msg, "content", ""), str)
        for block in msg.content
        if isinstance(block, ToolResultBlock)
    }
    group: ReplayToolGroup | None = None

    # Index of the last assistant message of the turn being replayed: its
    # time closes the turn as ``· ended HH:MM``, mirroring the live done line
    # (one stamp per turn instead of one before every message).
    turn_end: int | None = None

    def _close_turn() -> None:
        nonlocal turn_end
        if turn_end is not None and timestamps is not None:
            ts = timestamps[turn_end] if turn_end < len(timestamps) else None
            if ts is not None:
                items.append(
                    Text(
                        f"  {chr(183)} ended {format_timestamp(ts)}", style=theme.muted
                    )
                )
        turn_end = None

    def _markdown(text: str) -> RenderableType:
        # Lazy import: only assistant turns need the Markdown renderer, so
        # keep rich.markdown (and markdown_it) out of the module import
        # graph for front ends that never render a conversation history.
        from .markdown_render import Markdown

        # T-2: bare Markdown, no " assistant " badge or Rule separator
        # (matches render_streaming_panel, which no longer labels).
        # hyperlinks=True: see render_streaming_panel above (IMPROVEMENTS.md
        # G4, #58) — the full-screen render path carries OSC 8 through.
        return Markdown(
            text, code_theme=theme.code_theme, style=theme.text, hyperlinks=True
        )

    def _done_event(use: ToolUseBlock) -> AgentToolDoneEvent:
        result = results.get(use.tool_call_id)
        text = result.result if result is not None else ""
        failed = result is not None and result.error
        return AgentToolDoneEvent(
            tool_call_id=use.tool_call_id,
            tool_name=use.tool_name,
            result="" if failed else text,
            error=(text or "error") if failed else None,
            duration_ms=durations.get(use.tool_call_id, 0),
        )

    for idx, msg in enumerate(messages):
        role = getattr(msg, "role", "?")
        content = getattr(msg, "content", "")

        if role == "system":
            continue

        if role == "user":
            if not isinstance(content, str) and all(
                isinstance(b, ToolResultBlock) for b in content
            ):
                continue
            group = None  # a user turn closes the tool run
            _close_turn()
            # Same speaker header + body as the live turn (render_user_turn),
            # so history replay reuses the live primitives — including the
            # monitor-wake card when the replay hits an injected wake turn.
            at = (
                timestamps[idx]
                if timestamps is not None and idx < len(timestamps)
                else None
            )
            if isinstance(content, str):
                items.append(render_user_turn(content, theme, at=at))
            else:
                text_parts: list[str] = []
                shell_group: ReplayToolGroup | None = None
                for block in content:
                    if not isinstance(block, TextBlock):
                        continue
                    shell = parse_shell_context(block.text)
                    if shell is None:
                        text_parts.append(block.text)
                        continue
                    # Shell-mode (``!``) output that rode along with this
                    # message: replay it as the bash card the user saw, run
                    # just before they sent the message.
                    if shell_group is None:
                        shell_group = ReplayToolGroup()
                        items.append(shell_group)
                    shell_group.calls.append(
                        (
                            AgentToolDoneEvent(
                                tool_name="bash",
                                result=shell.output,
                                error=shell.error,
                            ),
                            {"command": shell.command},
                        )
                    )
                if text_parts:
                    items.append(render_user_turn("\n".join(text_parts), theme, at=at))

        elif role == "assistant":
            if isinstance(content, str):
                text = content.strip()
                tool_uses: list[ToolUseBlock] = []
            else:
                text = "\n".join(
                    b.text for b in content if isinstance(b, TextBlock)
                ).strip()
                tool_uses = [b for b in content if isinstance(b, ToolUseBlock)]
            turn_end = idx
            if text:
                group = None
                items.append(_markdown(text))
            for use in tool_uses:
                if group is None:
                    group = ReplayToolGroup()
                    items.append(group)
                group.calls.append((_done_event(use), dict(use.args)))

    _close_turn()
    items.append(Rule(style=theme.muted_deep))
    return items


def render_history(
    messages: "list[Message]",
    theme: Theme,
    tail: int | None = None,
    timestamps: "list[datetime.datetime | None] | None" = None,
    tool_durations: "dict[str, int] | None" = None,
    tool_detail: str = "full",
    registry: ToolRenderRegistry | None = None,
) -> Group:
    """Re-render a conversation replay as one renderable.

    Same content as :func:`history_blocks`, with every tool run rendered at
    the ``tool_detail`` level (``full`` / ``headers`` / ``summary``) — the
    form for append-only front ends that cannot re-render it later.
    """
    rendered: list[RenderableType] = []
    for item in history_blocks(
        messages, theme, tail=tail, timestamps=timestamps, tool_durations=tool_durations
    ):
        if isinstance(item, ReplayToolGroup):
            rendered.extend(render_tool_group(item.calls, theme, tool_detail, registry))
        else:
            rendered.append(item)
    return Group(*rendered)


def subagent_tasks_from_args(tool_name: str, args: dict) -> list[str]:
    """Extract the pending task description(s) from an agent/agents tool call."""
    if tool_name == "agent":
        task = args.get("task")
        return [task] if isinstance(task, str) and task else []
    tasks = args.get("tasks")
    if isinstance(tasks, list):
        return [task for task in tasks if isinstance(task, str) and task]
    return []


# ─── Error hints (IMPROVEMENTS.md C4) ────────────────────────────────────────

#: Actionable next step per known AgentErrorEvent code. Rendered as a
#: trailing line inside the error panel so common failures point at a fix
#: instead of a dead end.
_ERROR_HINTS: Final[dict[str, str]] = {
    "auth": "run /setup or set the provider API key env var",
    "permission": "check API key scopes and account access",
    "rate_limit": "wait a moment, or switch model with /model",
    "overloaded": "provider is busy — retry shortly or switch model",
    "server_error": "provider-side failure — retry, or switch model",
    "not_found": "model id may be wrong — pick one with /model",
    "max_iterations": (
        "raise max_iterations in ~/.phoson/config.toml "
        "(or PHOSON_MAX_ITERATIONS), then continue"
    ),
    "context_length_exceeded": (
        "the conversation no longer fits: run /compact, or /new for a fresh session"
    ),
    "connection_error": "check the network or the provider base URL, then retry",
    "timeout": (
        "the provider did not answer in time — retry, or raise "
        "PHOSON_LLM_READ_TIMEOUT for slow reasoning models"
    ),
}


def error_hint(code: str | None) -> str | None:
    """Actionable hint for a known error code (None when unknown)."""
    if not code:
        return None
    return _ERROR_HINTS.get(code)


def abbr_tokens(n: int) -> str:
    """Abbreviate a token count with SI-style suffixes: ``42``, ``1.2K``,
    ``3.4M``, ``1.5B`` (trailing zeros dropped).

    The canonical token-abbreviation used by both the context-usage header
    (:func:`format_token_indicator`) and the sub-agent metrics table — one
    definition so the two can never drift. The unit is chosen from the
    *rounded* value so a count like 999999 shows as ``1M`` (round(999.999, 1)
    == 1000 overflows K) rather than ``1000K``.
    """
    if n < 1000:
        return str(n)
    for suffix, threshold in (("K", 1e3), ("M", 1e6), ("B", 1e9)):
        value = n / threshold
        if round(value, 1) >= 1000:  # overflows this unit; try the bigger one
            continue
        return f"{value:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{n / 1e9:.1f}".rstrip("0").rstrip(".") + "B"  # >= ~1e12


def format_token_indicator(used: int, window: int) -> str:
    """Short context-usage string like ``12.4K/128K`` (``?`` when unknown).

    Shared by the classic REPL's prompt line and the full-screen header —
    the two front ends must show the same number for the same state.
    """
    if window <= 0:
        return "?"
    return f"{abbr_tokens(used)}/{abbr_tokens(window)}"


__all__ = [
    "render_reasoning_panel",
    "render_reasoning_collapsed",
    "render_reasoning_expanded",
    "render_activity_line",
    "render_streaming_panel",
    "render_start_line",
    "render_subagent_start_line",
    "render_tool_start_line",
    "render_tool_done_line",
    "render_done_line",
    "render_error_panel",
    "render_error_notice",
    "render_user_turn",
    "render_monitor_wake_turn",
    "render_notice",
    "render_history",
    "tool_args_preview",
    "tool_label",
    "subagent_tasks_from_args",
    "tool_verb",
    "tool_icon",
    "tool_detail",
    "unified_diff",
    "error_hint",
    "format_token_indicator",
    "abbr_tokens",
    "format_hhmm",
    "format_timestamp",
]
