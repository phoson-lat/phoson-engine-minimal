"""Full-screen prompt_toolkit application shell.

Layout, scrolling and rendering pattern ported from the reference
prototype (a single-window chat TUI built directly on prompt_toolkit,
with Rich rendered into a throwaway console and bridged in as ANSI
formatted text). Unlike the prototype's blocking OpenAI SDK call (run
in a daemon thread), :meth:`~phoson_cli.controller.SessionController.run_turn`
is already a native coroutine, so the agent turn runs as a background
task on the same asyncio loop as the ``Application`` — no thread, no
cross-thread marshaling, and ``Ctrl+C`` cancellation is a plain
``task.cancel()`` on that same loop.
"""

import os
import time
import asyncio
import logging
from typing import Any, cast
from pathlib import Path
from collections import deque
from dataclasses import dataclass
from collections.abc import Callable, Sequence, Coroutine

from prompt_toolkit import Application
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.styles import Style
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import FileHistory
from prompt_toolkit.widgets import Frame, TextArea
from prompt_toolkit.completion import ConditionalCompleter, merge_completers
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.mouse_events import MouseEvent
from prompt_toolkit.layout.layout import Layout, FocusableElement
from prompt_toolkit.formatted_text import HTML, AnyFormattedText
from prompt_toolkit.data_structures import Point
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import D
from prompt_toolkit.layout.containers import (
    Float,
    HSplit,
    Window,
    FloatContainer,
    ConditionalContainer,
)
from prompt_toolkit.layout.processors import (
    Processor,
    Transformation,
    TransformationInput,
)
from prompt_toolkit.key_binding.key_bindings import (
    KeyBindings,
    DynamicKeyBindings,
    ConditionalKeyBindings,
    merge_key_bindings,
)

from phoson_agent import Choice, Question, FormField, QuestionsResult
from phoson_llm.schemas import REASONING_EFFORTS

from .. import warnings_hook
from .keys import (
    KITTY_KEYBOARD_POP,
    KITTY_KEYBOARD_PUSH,
    RESET_MODIFY_OTHER_KEYS,
    ENABLE_MODIFY_OTHER_KEYS,
    build_key_bindings,
    listing_for_config,
)
from .sink import FullScreenSink
from ..theme import (
    Theme,
    pt_color,
    load_theme,
    build_prompt_style,
    resolve_runtime_theme,
    build_picker_style_dict,
)
from .floats import FloatsController

# Re-export for backwards compatibility: ``test_fullscreen_shell_unit`` imports
# the historical name ``_bash_card_rows`` from this module (moved to
# :func:`phoson_cli.fullscreen.floats.bash_card_rows` in #187).
from .floats import bash_card_rows as _bash_card_rows  # noqa: F401
from .render import BlockAnsiCache, BlockFormattedTextCache
from ..banner import banner_frame_key, animations_enabled

# render_banner is no longer imported here (T-1: the banner is not injected
# into the sink). It is used by the /about command in commands.py.
from ..config import (
    PhosonConfig,
    enabled_providers_from_config,
)
from ..pickers import BasePicker
from ..commands import (
    THEME_SUBCOMMANDS,
    Command,
    CommandHandler,
    PluginCommandContext,
)
from .chat_pane import (
    ChatPane,
    ChatScrollbarMargin,
)
from .clipboard import (
    write_clipboard_text,
    paste_image_from_clipboard,
)
from .tasks_dock import TasksDock
from ..hyperlinks import guard_hyperlinks
from ..model_cache import ModelCache
from .command_host import FullScreenCommandHost
from .confirmation import FullScreenConfirmationService
from .header_model import HeaderModel
from .header_model import short_cwd as _short_cwd_impl
from .state_cycles import (
    clear_transcript as _clear_transcript_impl,
)
from .state_cycles import (
    toggle_reasoning as _toggle_reasoning_impl,
)
from .state_cycles import (
    cycle_permission_mode as _cycle_permission_mode_impl,
)
from .state_cycles import (
    cycle_reasoning_effort as _cycle_reasoning_effort_impl,
)
from ..session_cache import SessionListCache
from ..arg_completers import (
    PathCompleter,
    SlashCompleter,
    ModelArgCompleter,
    ResumeArgCompleter,
    StaticArgCompleter,
    SessionsArgCompleter,
)
from .turn_controller import (
    submit as _submit_impl,
)
from .turn_controller import (
    dispatch as _dispatch_impl,
)
from .turn_controller import (
    run_turn as _run_turn_impl,
)
from .turn_controller import (
    run_command as _run_command_impl,
)
from .turn_controller import (
    is_run_in_flight as _is_run_in_flight_impl,
)
from .turn_controller import (
    tick_activity_indicators as _tick_activity_indicators_impl,
)
from ..session_frontend import SessionFrontend
from .escape_controller import (
    handle_escape as _handle_escape_impl,
)
from .escape_controller import (
    is_prefixed_escape as _is_prefixed_escape_impl,
)
from .rewind_controller import RewindController
from ..permissions_store import YOLO_STARTUP_NOTICE
from .palette_controller import PaletteController
from .lifecycle_controller import (
    request_exit as _request_exit_impl,
)
from .lifecycle_controller import (
    handle_ctrl_d as _handle_ctrl_d_impl,
)
from .lifecycle_controller import (
    handle_interrupt as _handle_interrupt_impl,
)

# Text selection (IMPROVEMENTS.md G3, #57): the chat pane sets
# ``mouse_support=True`` so the scroll wheel can be handled by the app
# (see `_on_chat_mouse`) — but enabling mouse tracking is a terminal-level
# switch (xterm DECSET 1000/1002/1003/1006), not something prompt_toolkit
# or this app controls independently: once it is on, the terminal stops
# treating click-drag as native text selection and instead reports every
# mouse event to the app over the same channel as the wheel. There is no
# way to keep the wheel app-driven while leaving plain drag as native
# selection — it is a single on/off switch. Every mouse-aware TUI hits this
# (Claude Code's NO_FLICKER mode, Pi, OpenCode all replace native selection
# with their own drag-to-copy for the same reason).
#
# So the app does the same: a plain click-drag over the chat pane selects
# rendered text in-app and copies it on release (``ChatPane`` "Drag-to-
# select" + ``selection.py`` + ``clipboard.write_clipboard_text``). The
# known traps of that approach are handled on purpose: a click without a
# drag never touches the clipboard, the copy goes through the platform
# tool or OSC 52 (so it also works over SSH/tmux), and mouse tracking is
# only ever switched by prompt_toolkit's own enable/disable pair (see
# ``_report_mouse_drags``), so it cannot stay on after exit.
# ``mouse_selection = false`` turns the in-app selection off.
#
# The terminal's own selection is still one modifier away: holding Shift
# while dragging tells the terminal to ignore the app's mouse tracking for
# that gesture (GNOME Terminal, iTerm2, Alacritty, WezTerm, Ghostty, kitty,
# Windows Terminal; Fn in macOS Terminal — see each terminal's docs).
#
# The footer itself is *contextual* (T-9): at most three hints for the
# current state, so it never truncates at 80 columns. The full cheatsheet
# (scroll, reasoning, paste image, clear, rewind, exit, text selection)
# lives in ``/keys`` and ``docs/cli/mouse-and-links.md`` — not on every
# frame. (The footer hint strings moved to ``header_model.py`` in #187.)

# How often the subagent panel animation frame advances while active.
# Kept at 0.12 s (I-84): 0.2 s made the braille spinner visibly lag
# (2 s/rotation vs 1.2 s). The streaming freeze in
# `tick_activity_frame()` — not the tick rate — is what cuts CPU.
_SUBAGENT_TICK_SECONDS = 0.12

# (Double-Esc rewind window moved to ``escape_controller.py`` in #187.)

# (The AGENTS.md re-check interval moved to ``header_model.py`` in #187.)

# Max height (in lines) the multiline input grows to before it scrolls
# internally (IMPROVEMENTS.md A2).
_INPUT_MAX_LINES = 5


@dataclass
class _AppSessionViewSnapshot:
    rewind_stack: list[str]
    expanded_reasoning: set[str]
    auto_scroll: bool
    scroll_top: int
    ansi_cache: BlockAnsiCache
    ft_cache: BlockFormattedTextCache


@dataclass
class _AppOperation:
    task: asyncio.Task
    kind: str
    result: "_OperationResult"
    persistence_required: bool = False
    exit_when_done: bool = False


@dataclass
class _OperationResult:
    value: Any = None
    error: Exception | None = None
    cancelled: bool = False


class _ComposerPlaceholderProcessor(Processor):
    """Synchronous ``Processor`` that renders an empty-composer placeholder.

    ``TextArea`` has no ``placeholder=`` in this prompt_toolkit version, so
    the idle hint (``Ask anything · @ files · / commands``) is faked the ptk
    way: an input processor appends the hint text on every render while the
    buffer is empty and the cursor is at 0, and stops the moment the user
    types. It is styled via the ``auto-suggestion`` class (a muted tone), so
    it reads as a hint, not content — and, never becoming buffer text, it
    can't be submitted.

    An input *processor* (rather than the auto-suggestion mechanism) is used
    because ptk's ``_async_suggester`` background task only fires on text
    changes and would never populate the initial empty buffer.
    """

    def __init__(self, text: str | Callable[[], str]) -> None:
        self._text = text

    def apply_transformation(
        self, transformation_input: TransformationInput
    ) -> Transformation:
        buffer = transformation_input.buffer_control.buffer
        if (
            buffer.text == ""
            and buffer.document.cursor_position == 0
            and transformation_input.lineno
            == transformation_input.document.line_count - 1
        ):
            text = self._text() if callable(self._text) else self._text
            return Transformation(
                fragments=transformation_input.fragments
                + [("class:auto-suggestion", text)]
            )
        return Transformation(fragments=transformation_input.fragments)


def _detect_color_depth() -> ColorDepth | None:
    """24-bit color when the terminal advertises it, else ptk's default.

    prompt_toolkit only looks at ``TERM`` (and ``PROMPT_TOOLKIT_COLOR_DEPTH``)
    and otherwise renders in 256 colors — even in kitty, Ghostty, WezTerm or
    iTerm2, which announce truecolor through ``COLORTERM``. The themes'
    subtle hex tones (panel backgrounds, the welcome banner's shine) were
    being quantized to the nearest of 256 colors.
    """
    if os.environ.get("PROMPT_TOOLKIT_COLOR_DEPTH"):
        return None  # ptk honors the explicit override itself
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        return ColorDepth.DEPTH_24_BIT
    return None


def _tie_kitty_keyboard_to_alternate_screen(output: Any) -> None:
    """Enable the kitty keyboard protocol only while on the alternate screen.

    The flags are pushed right after prompt_toolkit enters the alternate
    screen and popped right before it leaves — including on a crash exit —
    so the user's shell (main screen) never inherits them and the next
    full-screen program starts from a clean stack.
    """
    enter = getattr(output, "enter_alternate_screen", None)
    quit_ = getattr(output, "quit_alternate_screen", None)
    if enter is None or quit_ is None:
        return

    def enter_with_kitty_keyboard() -> None:
        enter()
        output.write_raw(KITTY_KEYBOARD_PUSH)

    def quit_with_kitty_keyboard() -> None:
        output.write_raw(KITTY_KEYBOARD_POP)
        quit_()

    output.enter_alternate_screen = enter_with_kitty_keyboard
    output.quit_alternate_screen = quit_with_kitty_keyboard


#: xterm button-event tracking (DECSET 1002): report motion while a button
#: is held — what a drag is.
_ENABLE_MOUSE_DRAG = "\x1b[?1002h"
_DISABLE_MOUSE_DRAG = "\x1b[?1002l"


def _report_mouse_drags(output: Any) -> None:
    """Ask for drag reports whenever prompt_toolkit turns mouse tracking on.

    prompt_toolkit requests click tracking (1000) and any-motion tracking
    (1003). Drag-to-select needs motion while a button is held; a terminal
    that implements button-event tracking (1002) but not 1003 would report
    clicks only. 1002 is requested *after* prompt_toolkit's own modes — in
    xterm the three are one setting and the last request wins — so every
    terminal ends on a mode that reports drags (and no longer floods the
    app with hover motion). It is switched off right before prompt_toolkit
    disables its modes, on every exit path prompt_toolkit covers.
    """
    enable = getattr(output, "enable_mouse_support", None)
    disable = getattr(output, "disable_mouse_support", None)
    if enable is None or disable is None:
        return

    def enable_with_drags() -> None:
        enable()
        output.write_raw(_ENABLE_MOUSE_DRAG)

    def disable_with_drags() -> None:
        output.write_raw(_DISABLE_MOUSE_DRAG)
        disable()

    output.enable_mouse_support = enable_with_drags
    output.disable_mouse_support = disable_with_drags


#: Welcome-banner animation tick (s) while a shine/blink may be under way,
#: and the poll interval once the conversation has started.
_WELCOME_TICK = 0.06
_WELCOME_IDLE_POLL = 0.5


# Default persistent input-history file — the *same* file the classic REPL
# writes (see ``PhosonRepl.run``), so the two front ends share one history.
# Overridable per-run via ``PhosonConfig.history_file`` (used by tests).
_DEFAULT_HISTORY_FILE = Path("~/.phoson/history.txt").expanduser()


def _skill_names() -> list[str]:
    """Skill names for the ``/skills <name>`` completer (G5).

    Evaluated per completion pass (``StaticArgCompleter`` accepts a
    callable) so a skill added mid-session completes without a restart.
    Discovery is a handful of ``stat`` calls, and it only runs once the
    user has typed ``/skills ``. Never raises — a broken skills directory
    must not break the composer.
    """
    from ..skills import discover_skills

    try:
        return [skill.name for skill in discover_skills()]
    except Exception:  # noqa: BLE001 - completion is best-effort
        return []


# ``_bash_card_rows`` is now :func:`phoson_cli.fullscreen.floats.bash_card_rows`
# (moved in #187); the import alias keeps the historical name importable.


class PhosonApp:
    """Full-screen front end over :class:`.SessionFrontend`."""

    #: Set once the session exists (the layout is built before that).
    _tasks_dock: "TasksDock | None" = None

    def __init__(self, config: PhosonConfig) -> None:
        self.theme = config._startup_theme or load_theme()
        # Kept for _build_application (runs before self.session exists): the
        # [keys] remap overrides (IMPROVEMENTS.md E6) come from the same
        # config object the session facade later wraps.
        self._config = config

        # Chat pane (scroll + windowed render + bounds cache), #187 slice 2.
        # Owns the pane state (see ChatPane.__init__); ``PhosonApp`` exposes
        # proxy properties so ``app._full_ansi_text`` / ``app._window_top`` /
        # … keep working for the test suite and ``apply_theme`` /
        # ``_reset_transcript``. Created before the layout: it reads
        # ``sink`` / ``_chat_window`` lazily, both of which exist by the time
        # anything renders.
        self._chat_pane = ChatPane(self)
        self._run_task: asyncio.Task | None = None
        self._operation: _AppOperation | None = None
        # Messages typed and submitted while a turn was in flight, sent in
        # order as each turn settles (see `_dequeue_next_turn`). Cleared back
        # into the composer when the turn is cancelled or fails, so a queued
        # message is never silently lost.
        self._pending_turns: deque[str] = deque()
        # Set by `_cancel_operation` before it cancels the authoritative task.
        # Needed because `run_turn` swallows ``CancelledError`` (the stream is
        # cancelled but the turn task still completes "normally"), so
        # ``task.cancelled()`` alone cannot tell a cancel from a clean finish.
        self._cancel_requested = False
        # Double-Esc rewind (IMPROVEMENTS.md G1): monotonic timestamp of the
        # last idle Esc press, and the stack of pre-rewind cursors that
        # ``undo_jump`` (Ctrl+Z) pops to restore the previous point. The
        # double-tap rides on whatever key the ``escape`` action is bound
        # to — remapping ``escape`` moves the single-Esc run cancel and
        # the double-tap together (unbinding it disables both).
        self._last_escape_at = 0.0
        self._rewind_stack: list[str] = []
        # Header AGENTS.md indicator cache (see `_has_agents_md`).
        self._agents_md_cached: bool | None = None
        self._agents_md_checked_at: float = 0.0
        # Header permission-mode chip cache (T-6): the policy file is only
        # re-read at most once per second — the header repaints on every
        # frame and must not stat the disk each time (I-84).
        self._perm_mode_cached: str | None = None
        self._perm_mode_checked_at: float = 0.0
        # Header HTML cache (I-84): rebuilt only when an input changes.
        self._header_cache_key: tuple[str, ...] | None = None
        self._header_cache = HTML("")

        # Float overlay state (pickers, confirmations). While a Float is
        # open, the base key bindings are entirely disabled and only the
        # active Float's own bindings run — see `_build_application`.
        self._active_float: Float | None = None
        self._float_kb: KeyBindings | None = None
        # T-12: the palette opens as a background task, so ``_active_float``
        # is only set when the task runs. This synchronous flag guards the
        # window between two fast Ctrl+P presses so only one palette can
        # be scheduled.
        self._palette_open = False
        # Shell mode (Claude Code's ``!`` gesture): ``!`` on an empty composer
        # switches the next submit to a shell command whose output is shared
        # with the agent; Backspace on the empty composer or Esc leaves it.
        self._shell_mode = False
        # Transient footer message and when it expires (`flash_footer`).
        self._footer_flash: tuple[str, float] | None = None
        # Monotonic time of the last unconfirmed Ctrl+C (0 = not armed).
        self._interrupt_armed_at = 0.0
        # Installed version for the welcome screen, resolved on first paint.
        self._version: str | None = None
        # Monotonic start of the welcome banner's animation clock (None while
        # the welcome is not shown).
        self._banner_started: float | None = None

        # Backs inline /model autocomplete (see .completer.ModelArgCompleter)
        # — refreshed in the background, not fetched synchronously while
        # typing. Needed before `_build_layout` wires up the completer.
        self.model_cache = ModelCache()
        self.session_cache = SessionListCache()

        # Resolved input-history file for the multiline input
        # (IMPROVEMENTS.md A2) — read here so `_build_layout` (which runs
        # before the REPL exists) can wire the shared FileHistory.
        self._history_file = Path(
            getattr(config, "history_file", None) or _DEFAULT_HISTORY_FILE
        )
        self._history_file.parent.mkdir(parents=True, exist_ok=True)

        self._build_layout()
        self.app: Application = self._build_application()
        # Never let a partly repainted OSC 8 link stay open across the rest
        # of the frame (everything turning into one hyperlink).
        guard_hyperlinks(self.app.output)
        if self._chat_pane.selection_enabled:
            _report_mouse_drags(self.app.output)
        self._apply_style()
        # Modal Float dialogs live in their own controller (#187); ``PhosonApp``
        # keeps thin delegates so the public ``run_float_*`` surface is unchanged.
        self._floats = FloatsController(self)

        self.sink = FullScreenSink(
            on_invalidate=self.app.invalidate,
            theme=self.theme,
            show_reasoning=getattr(config, "show_reasoning", True),
            tool_detail=getattr(config, "tool_detail", "full"),
            on_session_snapshot=self._snapshot_session_view,
            on_session_reset=self._reset_session_view,
            on_session_restore=self._restore_session_view,
            on_persistence_required=self._protect_operation_persistence,
            on_persistence_released=self._release_operation_persistence,
        )
        # Controller construction can read models.json. Route any malformed-file
        # warning into the future transcript before the alternate screen starts.
        warnings_hook.set_fullscreen_active(
            True, lambda message: self.sink.notify("warn", message)
        )
        try:
            self.session = SessionFrontend(
                config,
                self.sink,
                FullScreenConfirmationService(self),
                theme=self.theme,
            )
        finally:
            warnings_hook.set_fullscreen_active(False)
        self.session.controller.set_operation_starter(self._start_operation)
        self._commands = CommandHandler(self.session, host=FullScreenCommandHost(self))
        self.apply_theme(resolve_runtime_theme(config, self.session.theme_registry))
        # Header/footer model (#187). Created after ``self.session`` exists (it
        # reads ``repl.session_metrics`` / ``repl.config``); the ptk controls
        # only invoke the header/footer delegates during rendering, i.e. after
        # ``__init__`` completes, so this ordering is safe.
        self._header = HeaderModel(self)
        # Rewind / undo-jump controller (#187); ``PhosonApp`` keeps thin
        # delegates so the ``keys.py`` name lookups and the test suite work.
        self._rewind = RewindController(self)
        # Command palette controller (#187); see palette_controller.py.
        self._palette = PaletteController(self)
        # Background tasks: dock above the composer, notices, Ctrl+B view.
        self._tasks_dock = TasksDock(self)
        # Empty-state welcome screen (identity, recent sessions, key tips).
        self.sink.welcome_provider = self._render_welcome

        # T-1: the banner is no longer injected into the sink. The header
        # already carries provider/model/session; the art is available via
        # /about. The empty-state hint in render_chat is the only thing
        # the user sees before their first message.
        self._banner_block = None

    # ── Layout ───────────────────────────────────────────────────────────

    def _build_layout(self) -> None:
        chat_control = FormattedTextControl(
            text=self._render_chat,
            get_cursor_position=self._get_chat_cursor_position,
            show_cursor=False,
        )
        self._chat_window = Window(
            content=chat_control,
            wrap_lines=False,
            always_hide_cursor=True,
            # T-14 (#171): the pane is *windowed* — the control only ever
            # renders the visible slice (see _render_chat), so ptk's own
            # vertical scroll stays at 0 and the thumb is drawn from the
            # app's logical scroll state via the custom margin below.
            right_margins=[ChatScrollbarMargin(self._scrollbar_state)],
        )
        self._chat_window._mouse_handler = self._on_chat_mouse

        header_window = Window(
            content=FormattedTextControl(self._get_header_text), height=1
        )

        self._prompt_input = TextArea(
            height=D(min=1, max=_INPUT_MAX_LINES),
            # The ``❯`` (or ``!`` in shell mode) is a line prefix, not a
            # BeforeInput prompt: continuation lines — wrapped or Ctrl+J —
            # get a matching blank indent so the text block never runs
            # under the glyph.
            get_line_prefix=self._composer_line_prefix,
            multiline=True,
            # Long lines must wrap (not scroll horizontally off-screen) —
            # the default is True; an earlier port set it to False and
            # pasted/typed code disappeared past the right edge (A2).
            wrap_lines=True,
            # Take exactly the content height (capped at _INPUT_MAX_LINES)
            # and let the chat pane absorb the rest. Without this, HSplit's
            # "fill to max" pass inflates the empty composer to its max
            # height — a 5-line box around a single line (A2).
            dont_extend_height=True,
            # Shared with the classic REPL (same file) so input history
            # survives restarts and is consistent across front ends
            # (IMPROVEMENTS.md A2). Overridable via config (tests).
            history=FileHistory(str(self._history_file)),
            # Slash/@file completions mean nothing to a shell command
            # (``/usr/bin/…`` would pop the command menu), so they are off
            # in shell mode.
            completer=ConditionalCompleter(
                merge_completers(
                    [
                        SlashCompleter(lambda: self.session.controller.command_catalog),
                        ModelArgCompleter(self.model_cache),
                        StaticArgCompleter(
                            ("/reasoning-effort ", "/effort "),
                            [*REASONING_EFFORTS, "off"],
                        ),
                        # /provider <name> — small static set, same inline
                        # autocomplete pattern as /reasoning-effort (#55).
                        StaticArgCompleter(
                            ("/provider ",),
                            lambda: enabled_providers_from_config(self.session.config),
                        ),
                        # /theme <name|subcommand> — includes plugin/JSON themes.
                        StaticArgCompleter(
                            ("/theme ",),
                            lambda: [
                                *self.session.theme_registry.valid_names(),
                                *THEME_SUBCOMMANDS,
                            ],
                        ),
                        # /skills <name> — discovered lazily per completion
                        # pass so a skill added mid-session shows up (G5).
                        StaticArgCompleter(("/skills ",), _skill_names),
                        SessionsArgCompleter(self.session_cache),
                        ResumeArgCompleter(self.session_cache),
                        # @file mentions in free text (E3) — completes repo
                        # paths after a trailing "@"; the controller expands
                        # the picked path into the file's content on send.
                        # Rooted at Path.cwd() (same as the controller
                        # resolves mentions) — the session doesn't exist yet here.
                        PathCompleter(Path.cwd()),
                    ]
                ),
                filter=Condition(lambda: not self._shell_mode),
            ),
            complete_while_typing=True,
            # T-4: the empty composer shows a dim placeholder ("Ask
            # anything · @ files · / commands") instead of a bare shell
            # prompt. prompt_toolkit's TextArea has no placeholder= here,
            # so a synchronous input processor renders it while the buffer
            # is empty (see _ComposerPlaceholderProcessor).
            input_processors=[
                _ComposerPlaceholderProcessor(self._composer_placeholder)
            ],
            style="class:prompt_text",
        )
        # T-4: the composer is an *object*, not a shell prompt. A single
        # rounded Frame (its own border is the only separator) replaces the
        # old two-rule ``─``/``—`` sandwich; the ``❯`` stays *inside* the
        # box as an in-composer cue, not a leading shell glyph. The same
        # Frame the picker Floats use, so the chrome is one visual language.
        self._composer_frame = Frame(body=self._prompt_input)
        # Shell mode recolors the composer border (``frame.shell`` style).
        self._composer_frame.container.style = lambda: (
            "class:frame class:frame.shell" if self._shell_mode else "class:frame"
        )
        # The footer is intentionally keyboard hints only — and contextual
        # (T-9): three hints for the current state, never a truncated
        # cheatsheet. Stable runtime facts live in the compact header,
        # the full key map in /keys.
        footer_window = Window(
            content=FormattedTextControl(self._get_footer_text), height=1
        )

        # Background tasks dock (running / needs approval / just finished),
        # right above the composer. Built before the session exists, hence
        # the late lookups.
        tasks_dock = ConditionalContainer(
            Window(
                content=FormattedTextControl(
                    lambda: self._tasks_dock.text() if self._tasks_dock else ""
                ),
                height=lambda: D.exact(
                    self._tasks_dock.height() if self._tasks_dock else 0
                ),
                style="class:tasks",
            ),
            filter=Condition(
                lambda: self._tasks_dock is not None and self._tasks_dock.visible()
            ),
        )

        main_container = HSplit(
            [
                header_window,
                self._chat_window,
                tasks_dock,
                self._composer_frame,
                footer_window,  # Now contains only keyboard hints
            ]
        )

        self._root_container = FloatContainer(
            content=main_container,
            floats=[
                Float(
                    xcursor=True, ycursor=True, content=CompletionsMenu(max_height=8)
                ),
            ],
        )
        self._layout = Layout(self._root_container, focused_element=self._prompt_input)

    def _build_application(self) -> Application:
        # The base bindings (scroll, submit, exit, clear, reasoning) are
        # gated off entirely while a Float is open — a Float has no
        # independent key-binding stack, so without this a picker's Enter
        # would also trigger the chat's submit handler underneath it.
        # `DynamicKeyBindings` then layers in whichever Float is currently
        # active (`None` when idle, meaning "no extra bindings").
        base_kb = ConditionalKeyBindings(
            build_key_bindings(
                self,
                overrides=getattr(self._config, "key_bindings", None),
            ),
            Condition(lambda: self._active_float is None),
        )
        float_kb = DynamicKeyBindings(lambda: self._float_kb)
        return Application(
            layout=self._layout,
            key_bindings=merge_key_bindings([base_kb, float_kb]),
            full_screen=True,
            mouse_support=True,
            # Keep the OS window title in sync with the session + run state
            # (the session title, with a ``*`` while a turn is in flight).
            before_render=self._sync_terminal_title,
            # I-84: floor on repaint frequency so a burst of invalidations
            # coalesces into one layout/ANSI pass. Deliberately BELOW the
            # activity tick interval (0.12 s) so a spinner tick is never
            # deferred: each tick paints on its own frame and the braille
            # animates at its full 8.3 fps. Key *processing* is unaffected
            # regardless (only painting is deferred), so scroll/keys still
            # paint on the first available frame — navigation stays
            # event-driven and fluid.
            min_redraw_interval=0.035,
            color_depth=_detect_color_depth(),
        )

    def _apply_style(self) -> None:
        self.app.style = Style.from_dict(
            {
                **build_prompt_style(self.theme),
                **build_picker_style_dict(self.theme),
                "header": f"{self.theme.pt_accent} bold",
                "header_dim": self.theme.pt_muted,
                # Context gauge tones (header): filling up, then critical.
                "header_warn": pt_color(self.theme.warn),
                "header_err": f"{self.theme.pt_err} bold",
                "separator": self.theme.pt_muted_deep,
                "footer": self.theme.pt_muted_deep,
                # The active model/provider moved to the footer; give it a
                # touch more contrast than the trailing key hints.
                "footer_model": self.theme.pt_muted,
                "prompt_text": self.theme.prompt_input,
                # The composer's rounded Frame (T-4) and the picker Floats
                # share the ``frame``/``frame.border``/``frame.label``
                # classes, so one visual language covers all input chrome.
                "frame": f"bg:{self.theme.completion_bg}",
                "frame.border": self.theme.pt_accent,
                "frame.label": f"bold {self.theme.pt_accent}",
                # Shell mode (``!``): the composer border and glyph switch
                # to the "ok" tone so the mode change is unmissable.
                "frame.shell frame.border": self.theme.pt_ok,
                "composer.shell": f"bold {self.theme.pt_ok}",
                # T-4: the empty-composer placeholder is a prompt_toolkit
                # auto-suggestion, styled in a muted tone so it reads as a
                # hint, not real content.
                "auto-suggestion": self.theme.pt_muted_deep,
            }
        )

    def apply_theme(self, theme: Theme) -> None:
        """Switch the active theme at runtime (IMPROVEMENTS.md E4).

        Extends the classic :meth:`PhosonRepl.apply_theme` with the
        full-screen shell's own theme consumers: the prompt_toolkit
        style dict (chat pane, header, composer, float frames) and the
        sink (all transcript renderables read ``sink.theme`` at build
        time — existing blocks stay as they were rendered, new ones use
        the new palette). The banner block is re-rendered in place and
        the ANSI cache is dropped so the chat pane repaints cleanly.
        """
        self.theme = theme
        self.session.apply_theme(theme)
        self.sink.set_theme(theme)
        self._apply_style()
        self._block_ansi_cache.clear(0)
        self._block_ft_cache.clear(0)
        self._header_cache_key = None  # rebuild header for the new palette
        self.sink.dirty = True
        self.app.invalidate()

    # ── Scroll / windowed render ─────────────────────────────────────────
    # The chat pane owns its state and rendering logic (``chat_pane.ChatPane``
    # — #187 slice 2). The methods below are thin delegates so ``keys.py``
    # scroll bindings keep working; the properties proxy the pane state so the
    # test suite (``app._full_ansi_text``, ``app._window_top``, …) and
    # ``apply_theme`` / ``_reset_transcript`` are untouched.

    # --- Scroll method delegates ---

    def _get_visible_window_height(self) -> int:
        return self._chat_pane.get_visible_window_height()

    def _get_effective_scroll(self, window: Window | None = None) -> int:
        return self._chat_pane.get_effective_scroll(window)

    def _get_chat_cursor_position(self) -> Point:
        return self._chat_pane.get_chat_cursor_position()

    def scroll_page_up(self) -> None:
        self._chat_pane.scroll_page_up()

    def scroll_page_down(self) -> None:
        self._chat_pane.scroll_page_down()

    def scroll_line_up(self) -> None:
        self._chat_pane.scroll_line_up()

    def scroll_line_down(self) -> None:
        self._chat_pane.scroll_line_down()

    def scroll_home(self) -> None:
        self._chat_pane.scroll_home()

    def scroll_end(self) -> None:
        self._chat_pane.scroll_end()

    def _on_chat_mouse(self, mouse_event: MouseEvent) -> object:
        return self._chat_pane.on_chat_mouse(mouse_event)

    def copy_selection(self, text: str) -> None:
        """Copy text dragged over in the chat pane, then confirm with a notice.

        Runs beside whatever else is going on (a turn, another command): the
        platform copy tool is a subprocess and must not block the event loop.
        """

        async def _copy() -> None:
            def write_raw(sequence: str) -> None:
                self.app.output.write_raw(sequence)
                self.app.output.flush()

            if await write_clipboard_text(text, write_raw):
                noun = "char" if len(text) == 1 else "chars"
                # Under the composer, not in the transcript: a copy is not
                # part of the conversation and must not push the chat.
                self.flash_footer(f"Copied {len(text)} {noun}")
            else:
                self.sink.notify(
                    "warn",
                    "Could not copy the selection: no clipboard tool found and"
                    " it is too large to send through the terminal (OSC 52).",
                )

        self._start_concurrent_operation(_copy(), "clipboard")

    def flash_footer(self, message: str, seconds: float = 2.0) -> None:
        """Show *message* in the footer (the line under the composer) briefly.

        It replaces the key hints for *seconds*, then the footer goes back to
        its contextual hints. A newer message replaces an older one.
        """
        self._footer_flash = (message, time.monotonic() + seconds)
        self.app.invalidate()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.call_later(seconds + 0.05, self.app.invalidate)

    def footer_flash(self) -> str | None:
        """The transient footer message still due, if any."""
        flash = self._footer_flash
        if flash is None:
            return None
        if time.monotonic() >= flash[1]:
            self._footer_flash = None
            return None
        return flash[0]

    # --- Pane state forwarding (tests / external callers) ---

    def __getattr__(self, name: str) -> Any:
        if "_chat_pane" in self.__dict__ and hasattr(self._chat_pane, name):
            return getattr(self._chat_pane, name)
        raise AttributeError(
            f"'{type(self).__name__}' object has no attribute '{name}'"
        )

    def __setattr__(self, name: str, value: Any) -> None:
        if (
            name.startswith(
                (
                    "_chat_",
                    "_full_ansi_",
                    "_frozen_ansi_",
                    "_window",
                    "_total_chat_",
                    "_auto_scroll",
                    "_cache_dirty",
                    "_last_width",
                    "_block_ansi_cache",
                    "_block_ft_cache",
                )
            )
            and "_chat_pane" in self.__dict__
        ):
            setattr(self._chat_pane, name, value)
            return
        super().__setattr__(name, value)

    # ── Rendering ────────────────────────────────────────────────────────

    # Header / footer rendering lives in :class:`phoson_cli.fullscreen.
    # header_model.HeaderModel` (#187); the delegates below keep the ptk
    # control wiring and the test suite working. The render cache state
    # (``_header_cache`` / ``_perm_mode_cached`` / ``_agents_md_cached``)
    # stays on the app so ``cycle_permission_mode`` / ``toggle_reasoning``
    # can reset it directly.

    def _get_header_text(self) -> HTML:
        """Compact runtime header: brand · model (provider) · cwd · usage."""
        return self._header.get_header_text()

    def _permission_mode(self) -> str:
        """Current permission mode for the header chip (T-6)."""
        return self._header.permission_mode()

    def _get_footer_text(self) -> HTML:
        """Contextual footer: at most three hints for the current state."""
        return self._header.get_footer_text()

    def _has_agents_md(self) -> bool:
        """Whether any AGENTS.md/CLAUDE.md memory file applies here."""
        return self._header.has_agents_md()

    def _token_indicator(self) -> str:
        """Short token usage string like '12.4k/128k' for the header."""
        return self._header.token_indicator()

    @staticmethod
    def _short_cwd(cwd: Path) -> str:
        """Compact display path for the fixed-width header."""
        return _short_cwd_impl(cwd)

    # Render / windowing method delegates (bodies in ``ChatPane``, #187
    # slice 2).

    def _compute_chat_bounds(self, text: str, prefix_len: int, width: int) -> list[int]:
        """Per-line char offsets for *text*, built incrementally (T-14 follow-up)."""
        return self._chat_pane.compute_chat_bounds(text, prefix_len, width)

    def _render_chat(self) -> AnyFormattedText:
        """Render the visible chat window (windowed, O(visible))."""
        return self._chat_pane.render_chat()

    def _scrollbar_state(self) -> tuple[int, int]:
        """(total_lines, scroll_top) for :class:`ChatScrollbarMargin`."""
        return self._chat_pane.scrollbar_state()

    # ── Input handling ───────────────────────────────────────────────────

    def submit(self) -> None:
        """Handle Enter on the input line: dispatch a command or an agent turn.

        Body in :mod:`phoson_cli.fullscreen.turn_controller` (#187).
        """
        _submit_impl(self)

    def insert_newline(self) -> None:
        """Ctrl+J: insert a newline in the multiline input (IMPROVEMENTS.md A2).

        ``Ctrl+J`` — a single universal byte — is the newline key that works
        on every terminal. It overrides prompt_toolkit's default
        ``c-j``→Enter remap. Shift/Ctrl/Alt+Enter decode to ``c-j`` too where
        the terminal reports them (``keys.NEWLINE_ENTER_SEQUENCES``).
        """
        self._prompt_input.buffer.newline(copy_margin=False)

    # ── Shell mode (``!``) ───────────────────────────────────────────────

    def enter_shell_mode(self) -> None:
        """``!`` on an empty composer: the next submit runs a shell command."""
        self._shell_mode = True
        self.app.invalidate()

    def exit_shell_mode(self) -> None:
        """Backspace on an empty composer, Esc, or a submit: back to chat."""
        self._shell_mode = False
        self.app.invalidate()

    def _composer_line_prefix(self, lineno: int, wrap_count: int) -> list:
        """``❯``/``!`` on the first visual line, a hanging indent elsewhere."""
        if lineno == 0 and wrap_count == 0:
            if self._shell_mode:
                return [("class:composer.shell", "! ")]
            return [("class:text-area.prompt", "❯ ")]
        return [("", "  ")]

    def _composer_placeholder(self) -> str:
        if self._shell_mode:
            return "shell command  ·  output is shared with the agent  ·  esc exit"
        return "Ask anything  ·  @ files  ·  ! shell  ·  / commands"

    def _is_run_in_flight(self) -> bool:
        """True from the moment Enter is pressed until the turn fully settles.

        Body in :mod:`phoson_cli.fullscreen.turn_controller` (#187).
        """
        return _is_run_in_flight_impl(self)

    def _sync_terminal_title(self, _application: object = None) -> None:
        """Push the session/run-state title to the OS window (OSC 2).

        Registered as the ``before_render`` handler so the title follows the
        session title and the in-flight ``*`` marker for free, without adding
        a repaint path. Deduplication lives on the session facade, so a busy spinner
        that renders many times only writes when the title actually changes.
        """
        refresh = getattr(self.session, "refresh_terminal_title", None)
        if callable(refresh):
            refresh(self._is_run_in_flight())

    def _start_operation(
        self, coro: Coroutine[Any, Any, Any], kind: str
    ) -> asyncio.Task | None:
        """Register one application-managed operation as the authoritative task."""
        if self._is_run_in_flight():
            coro.close()
            return None
        result = _OperationResult()
        wrapped = cast(Coroutine[Any, Any, None], self._execute_operation(coro, result))
        task = self.app.create_background_task(wrapped)
        self._run_task = task
        self._cancel_requested = False
        self._operation = _AppOperation(task=task, kind=kind, result=result)
        task.add_done_callback(self._finish_operation)
        self.app.invalidate()
        return task

    def _start_concurrent_operation(
        self, coro: Coroutine[Any, Any, Any], kind: str
    ) -> asyncio.Task:
        """Run a local UI/config operation alongside an in-flight agent turn.

        Unlike :meth:`_start_operation`, this never becomes the authoritative
        ``_run_task``: it is not what Esc cancels (that stops the *turn*), it
        does not block on the turn, and the turn does not block it. It backs
        everything that stays available mid-run — run-safe slash commands
        (:func:`phoson_cli.commands.is_run_safe_command`), the command palette
        and the clipboard paste. ``kind`` is accepted for symmetry with
        :meth:`_start_operation` and future diagnostics; failures are reported
        in the transcript instead of reaching prompt_toolkit.
        """

        async def _runner() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - UI boundary captures all
                self.sink.notify("error", f"Operation failed: {exc}")
            finally:
                self.app.invalidate()

        return self.app.create_background_task(_runner())

    def _dequeue_next_turn(self) -> None:
        """Send the oldest queued message as the next turn, if any."""
        if not self._pending_turns:
            return
        text = self._pending_turns.popleft()
        self._start_operation(self._dispatch(text), "input")

    def _restore_pending_turns(self, reason: str) -> None:
        """Return queued messages to the composer so nothing is lost.

        Called when the turn was cancelled or failed: the queue will not be
        drained automatically, and dropping it silently would lose the user's
        text. The composer is prepended so any text typed meanwhile survives.
        """
        if not self._pending_turns:
            return
        pending = list(self._pending_turns)
        self._pending_turns.clear()
        joined = "\n\n".join(pending)
        existing = self._prompt_input.text
        self._prompt_input.text = (
            f"{joined}\n\n{existing}" if existing.strip() else joined
        )
        self.sink.notify(
            "info",
            f"{len(pending)} queued message(s) returned to the composer ({reason}).",
        )
        self.app.invalidate()

    async def _execute_operation(
        self, coro: Coroutine[Any, Any, Any], result: _OperationResult
    ) -> _OperationResult:
        """Capture operation failures so prompt_toolkit never receives them."""
        try:
            result.value = await coro
        except asyncio.CancelledError:
            result.cancelled = True
            raise
        except Exception as exc:  # noqa: BLE001 - UI boundary captures all failures
            result.error = exc
        return result

    def _finish_operation(self, task: asyncio.Task) -> None:
        operation = self._operation
        if operation is None or operation.task is not task:
            return
        exit_when_done = operation.exit_when_done
        was_cancelled = (
            self._cancel_requested or task.cancelled() or operation.result.cancelled
        )
        self._cancel_requested = False
        self._operation = None
        self.app.invalidate()
        result = operation.result
        if result.error is not None:
            message = (
                f"Could not save session; the application remains open: {result.error}"
                if operation.persistence_required
                else f"Operation failed: {result.error}"
            )
            self.sink.notify("error", message)
            self._restore_pending_turns("the turn failed")
            return
        if exit_when_done:
            if was_cancelled:
                self.sink.notify(
                    "error",
                    "Session save was cancelled; the application remains open.",
                )
            else:
                self.app.exit()
            return
        if was_cancelled:
            # Esc / Ctrl+C: keep the queued text by handing it back, rather
            # than starting a new turn the user just asked to stop.
            self._restore_pending_turns("the turn was cancelled")
            return
        # The turn settled cleanly: send the next queued message, if any.
        self._dequeue_next_turn()

    def _protect_operation_persistence(self) -> None:
        """Prevent repeated cancellation from interrupting required session saves."""
        if self._operation is not None:
            self._operation.persistence_required = True

    def _release_operation_persistence(self) -> None:
        """Allow cancellation again once a required save has landed.

        Only the barrier's *completion* is released: a ``exit_when_done`` flag
        latched by a cancellation that arrived inside the save window stays,
        so that Ctrl+C still ends the app when the turn settles.
        """
        if self._operation is not None:
            self._operation.persistence_required = False

    def _cancel_operation(self, *, exit_when_done: bool = False) -> str:
        """Cancel the outer app operation, or defer exit through persistence."""
        task = self._run_task
        if task is None or task.done():
            return "idle"
        operation = self._operation
        if operation is not None and operation.task is task:
            if operation.persistence_required:
                operation.exit_when_done |= exit_when_done
                return "protected"
        # Also interrupt the stream consumer immediately when it exists. The
        # outer task remains authoritative and is cancelled below, covering
        # preparation/commands/bash before the controller creates that child.
        self._cancel_requested = True
        self.session.cancel_current()
        task.cancel()
        return "cancelled"

    async def _dispatch(self, text: str) -> None:
        await _dispatch_impl(self, text)

    async def _run_command(self, cmd: Command) -> None:
        await _run_command_impl(self, cmd)

    async def _run_turn(self, text: str) -> None:
        await _run_turn_impl(self, text)

    async def _tick_activity_indicators(self) -> None:
        """Animate the transient in-chat activity and subagent indicators."""
        await _tick_activity_indicators_impl(self)

    # ── T-12: command palette + `!` bash ───────────────────────────────

    def handle_dictate(self) -> None:
        """Ctrl+O: toggle plugin-provided dictation (push-to-talk).

        The dictation itself lives in a plugin (``phoson_plugin_stt``); this
        only finds a loaded plugin exposing the duck-typed ``dictate`` entry
        point and runs it on a background task so the app keeps repainting —
        which is what makes the live preview visible. Unlike a slash command,
        it never consumes the prompt: the transcript is inserted at the cursor
        on top of whatever the user already typed.
        """
        self.app.create_background_task(self._dictate())

    async def _dictate(self) -> None:
        plugins = getattr(self.session.controller.engine, "_loaded_plugins", [])
        plugin = next(
            (p for p in plugins if callable(getattr(p, "dictate", None))), None
        )
        if plugin is None:
            self.sink.notify(
                "warn",
                "No dictation plugin loaded — enable phoson_plugin_stt.",
            )
            return
        context = PluginCommandContext(
            plugin_name=plugin.name, session=self.session, host=self._commands.host
        )
        await plugin.dictate(context)

    def open_command_palette(self) -> None:
        """Ctrl+P: open the command palette over every slash command (T-12).

        Hosted by :class:`~phoson_cli.fullscreen.palette_controller.
        PaletteController` (#187); kept as a delegate for the ``keys.py``
        name lookup and the test suite.
        """
        self._palette.open()

    async def _run_bash_line(self, command: str) -> None:
        """T-12: run a ``!``-prefixed shell command via the command host."""
        from .command_host import FullScreenCommandHost

        await cast(FullScreenCommandHost, self._commands.host).run_bash_line(command)

    # ── Float overlays (pickers, confirmations) ─────────────────────────
    # Modal dialog bodies live in :class:`phoson_cli.fullscreen.floats.
    # FloatsController` (#187); the delegates below keep the public
    # ``run_float_*`` surface and the ``keys.py`` name lookups working.

    async def run_float_picker(self, picker: BasePicker) -> Any:
        """Show ``picker`` as a modal Float; return its result once resolved."""
        return await self._floats.run_float_picker(picker)

    async def run_float_confirm(self, prompt: str) -> bool:
        """Show a yes/no Float; return the answer (False on cancel/Ctrl+C)."""
        return await self._floats.run_float_confirm(prompt)

    async def run_float_bash_card(
        self,
        command: str,
        *,
        on_always: Callable[[str], Coroutine[Any, Any, None]] | None = None,
        title: str | None = None,
    ) -> bool:
        """T-6: the permission card — command in monospace, 3 actions."""
        return await self._floats.run_float_bash_card(
            command, on_always=on_always, title=title
        )

    async def run_float_select(
        self, title: str, message: str, choices: Sequence[Choice]
    ) -> str | None:
        """Show a simple keyboard selector for a plugin interaction."""
        return await self._floats.run_float_select(title, message, choices)

    async def run_float_form(
        self, title: str, fields: Sequence[FormField]
    ) -> dict[str, str] | None:
        """Collect a small plugin form in a modal, never exposing widgets to plugins."""
        return await self._floats.run_float_form(title, fields)

    async def run_float_questions(
        self, title: str, questions: Sequence[Question]
    ) -> QuestionsResult | None:
        """Ask a batch of plugin questions in a single modal Float."""
        return await self._floats.run_float_questions(title, questions)

    def _open_float(
        self, float_: Float, kb: KeyBindings, focus_target: FocusableElement
    ) -> None:
        self._floats.open_float(float_, kb, focus_target)

    def _close_float(self, float_: Float) -> None:
        self._floats.close_float(float_)

    def clear(self) -> None:
        """Ctrl+L: drop the transcript and its ANSI cache."""
        _clear_transcript_impl(self)

    def toggle_reasoning(self) -> None:
        """Ctrl+T: toggle the live thinking block, or expand a past node's."""
        _toggle_reasoning_impl(self)

    def cycle_permission_mode(self) -> None:
        """Shift+Tab (T-6): cycle the visible permission mode ask → auto."""
        _cycle_permission_mode_impl(self)

    def send_to_background(self) -> None:
        """Ctrl+B: move running tool calls to the background, or list tasks."""
        controller = self.session.controller
        started = controller.detach_running_tools() if self._is_run_in_flight() else []
        if started:
            names = ", ".join(
                f"{task.label} {task.short_title(40)}" for task in started
            )
            self.sink.notify(
                "info", f"Sent to the background: {names}. The agent keeps going."
            )
            return
        if not controller.tasks.tasks():
            hint = (
                "Nothing to send to the background: only bash, sub-agents and "
                "web_fetch can run there."
                if self._is_run_in_flight()
                else "No background tasks."
            )
            self.sink.notify("info", hint)
            return
        if self._tasks_dock is not None:
            self.app.create_background_task(self._tasks_dock.open_view())

    def cycle_reasoning_effort(self) -> None:
        """Ctrl+R: cycle reasoning effort off → low → medium → high → xhigh → max."""
        _cycle_reasoning_effort_impl(self)

    def keys_listing(self) -> list[tuple[str, str]]:
        """The effective key map for ``/keys`` (IMPROVEMENTS.md E6).

        Built from the same config object that :meth:`_build_application`
        bound from, so what the command lists is exactly what the TUI
        binds (remaps apply at startup — see ``/keys`` output).
        """
        return listing_for_config(self._config)

    def _is_prefixed_escape(self) -> bool:
        """True when this Esc is the *prefix* of an Alt+<key> sequence.

        Body in :mod:`phoson_cli.fullscreen.escape_controller` (#187).
        """
        return _is_prefixed_escape_impl(self)

    def handle_escape(self) -> None:
        """Escape: cancel the in-flight run; double-tap opens the rewind.

        Body in :mod:`phoson_cli.fullscreen.escape_controller` (#187).
        """
        _handle_escape_impl(self)

    # Rewind / undo-jump (G1) lives in :class:`phoson_cli.fullscreen.
    # rewind_controller.RewindController` (#187); the delegates below keep the
    # ``keys.py`` name lookups and the test suite (``app._rewind_stack`` /
    # ``app._apply_rewind`` / ``app._reset_transcript``) working. The
    # ``_rewind_stack`` state stays on the app.

    async def handle_rewind(self) -> None:
        """Double-Esc (idle): pick an earlier user message and rewind (G1)."""
        await self._rewind.handle_rewind()

    async def _apply_rewind(self, user_node_id: str) -> None:
        """Rewind to just before ``user_node_id`` and redraw the pane."""
        await self._rewind.apply_rewind(user_node_id)

    def undo_jump(self) -> None:
        """Ctrl+Z: undo the last rewind jump (G1) and redraw to that point."""
        self._rewind.undo_jump()

    def _reset_transcript(self) -> None:
        """Drop the transcript and its ANSI cache (see RewindController)."""
        self._rewind.reset_transcript()

    def _reset_session_view(self) -> None:
        """Reset fullscreen-only view state when the active session changes."""
        self._block_ansi_cache = type(self._block_ansi_cache)()
        self._block_ft_cache = type(self._block_ft_cache)()
        self._reset_transcript()
        self._rewind_stack.clear()
        self._auto_scroll = True
        self._chat_scroll_top = 0

    def _snapshot_session_view(self) -> _AppSessionViewSnapshot:
        """Capture app-owned session view state before transactional reset."""
        return _AppSessionViewSnapshot(
            rewind_stack=list(self._rewind_stack),
            expanded_reasoning=set(self.session._expanded_reasoning),
            auto_scroll=self._auto_scroll,
            scroll_top=self._chat_scroll_top,
            ansi_cache=self._block_ansi_cache,
            ft_cache=self._block_ft_cache,
        )

    def _restore_session_view(self, snapshot: object) -> None:
        """Restore app-owned session view state after a failed load."""
        if not isinstance(snapshot, _AppSessionViewSnapshot):
            raise TypeError("invalid fullscreen app session view snapshot")
        self._rewind_stack = snapshot.rewind_stack
        self.session._expanded_reasoning = snapshot.expanded_reasoning
        self._auto_scroll = snapshot.auto_scroll
        self._chat_scroll_top = snapshot.scroll_top
        self._block_ansi_cache = snapshot.ansi_cache
        self._block_ft_cache = snapshot.ft_cache
        self.app.invalidate()

    def handle_interrupt(self) -> None:
        """Ctrl+C: cancel the turn or clear the draft; twice quits.

        Body in :mod:`phoson_cli.fullscreen.lifecycle_controller`.
        """
        _handle_interrupt_impl(self)

    def request_exit(self) -> None:
        """Ctrl+Q (or a confirmed Ctrl+C): interrupt a visible turn, or quit.

        Body in :mod:`phoson_cli.fullscreen.lifecycle_controller` (#187).
        """
        _request_exit_impl(self)

    def handle_ctrl_d(self) -> None:
        """Ctrl+D: delete-forward on a non-empty line, else quit.

        Body in :mod:`phoson_cli.fullscreen.lifecycle_controller` (#187).
        """
        _handle_ctrl_d_impl(self)

    def paste_image(self) -> None:
        """Ctrl+V: paste an image from the clipboard, or fall back to text.

        Works during a turn too: the clipboard read runs concurrently and the
        resulting attachment/placeholder belongs to the *next* message. When
        idle it stays an authoritative operation so Esc can cancel a slow
        clipboard read.
        """
        if self._is_run_in_flight():
            self._start_concurrent_operation(
                paste_image_from_clipboard(self), "clipboard"
            )
        else:
            self._start_operation(paste_image_from_clipboard(self), "clipboard")

    # ── Welcome screen ───────────────────────────────────────────────────

    def _render_welcome(self) -> object:
        """The empty-state welcome renderable (see ``_views.render_welcome``)."""
        from .._views import render_welcome
        from .._version import get_current_version

        if self._version is None:
            self._version = get_current_version()
        banner_time = None
        if animations_enabled(self.theme.name):
            if self._banner_started is None:
                self._banner_started = time.monotonic()
            banner_time = time.monotonic() - self._banner_started
        return render_welcome(
            version=self._version,
            cwd=_short_cwd_impl(Path.cwd()),
            model=f"{self.session.current_model} ({self.session.config.provider})",
            sessions=self.session_cache.sessions,
            theme=self.theme,
            banner_time=banner_time,
        )

    async def _animate_welcome(self) -> None:
        """Drive the welcome banner's shine/blink while the welcome is shown.

        Repaints only when :func:`~phoson_cli.banner.banner_frame_key`
        changes — during a sweep or a blink — and idles otherwise; once the
        conversation starts the banner clock resets and the loop just polls.
        """
        last_key: tuple[object, ...] | None = None
        while True:
            showing = not self.sink.blocks and self.sink.current_turn is None
            if not showing or not animations_enabled(self.theme.name):
                self._banner_started = None
                last_key = None
                await asyncio.sleep(_WELCOME_IDLE_POLL)
                continue
            if self._banner_started is None:
                self._banner_started = time.monotonic()
            key = banner_frame_key(time.monotonic() - self._banner_started)
            if key != last_key:
                last_key = key
                self.sink.dirty = True
                self.app.invalidate()
            await asyncio.sleep(_WELCOME_TICK)

    async def _refresh_sessions_and_welcome(self) -> None:
        """Prefetch the session list, then repaint the welcome screen with it."""
        await self.session_cache.refresh(self.session.storage, cwd=str(Path.cwd()))
        self.sink.dirty = True
        self.app.invalidate()

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def run_async(self) -> None:
        # Fire-and-forget: prefetch the model list for autocomplete without
        # delaying first paint. Plain create_task (not create_background_task)
        # since the Application isn't running yet for it to track this against.
        asyncio.create_task(self.model_cache.refresh(self.session.config))
        asyncio.create_task(self._refresh_sessions_and_welcome())
        welcome_animation = asyncio.create_task(self._animate_welcome())
        # Autonomous monitor wake loop (I-126): the full-screen front end
        # has its own event loop entry point (no PhosonRepl.run), so it
        # starts the loop here. No-op when enable_monitors is off.
        self.session.controller.start_monitor_wake_loop()
        # SDK import, tokenizer tables and the MCP tool-list refresh, moved
        # off the startup path (they run after the first frame).
        self.session.controller.start_warmup()
        # Startup PyPI update check (IMPROVEMENTS.md E5): background, at
        # most one round trip per day, never blocks first paint. The hint
        # lands in the header as soon as the check settles; on_settle
        # invalidates so even a fully idle screen repaints it.
        self.session.start_update_check(on_settle=self.app.invalidate)
        # While the full-screen TUI is up, any library/app logger without
        # configured handlers would hit logging's "last resort" handler
        # and print raw warnings over the rendered UI (seen with sub-agent
        # fallbacks). Silence that path for the duration of the session;
        # libraries still emit records for real handler setups.
        root_logger = logging.getLogger()
        previous_propagate = root_logger.propagate
        null_handler = logging.NullHandler()
        root_logger.addHandler(null_handler)
        root_logger.propagate = False
        # Route warning/logging diagnostics into the transcript instead of
        # writing around prompt_toolkit's alternate-screen renderer.
        warnings_hook.set_fullscreen_active(
            True, lambda message: self.sink.notify("warn", message)
        )
        restore_warning_capture = warnings_hook.capture_warnings()
        if getattr(self.session, "yolo", False) is True:
            self.sink.notify("warn", YOLO_STARTUP_NOTICE)
        # Ask the terminal to tell Shift/Ctrl+Enter apart from Enter so they
        # can insert a newline (see keys.NEWLINE_ENTER_SEQUENCES).
        extended_keys = os.environ.get("PHOSON_EXTENDED_KEYS", "1") != "0"
        if extended_keys:
            self.app.output.write_raw(ENABLE_MODIFY_OTHER_KEYS)
            self.app.output.flush()
            _tie_kitty_keyboard_to_alternate_screen(self.app.output)
        try:
            await self.app.run_async()
        finally:
            welcome_animation.cancel()
            if extended_keys:
                self.app.output.write_raw(RESET_MODIFY_OTHER_KEYS)
                self.app.output.flush()
            try:
                await self.session.shutdown()
            finally:
                restore_warning_capture()
                warnings_hook.set_fullscreen_active(False)
                root_logger.removeHandler(null_handler)
                root_logger.propagate = previous_propagate


__all__ = ["PhosonApp"]
