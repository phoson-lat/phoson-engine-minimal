"""Unit tests for the pure Rich-renderable formatters in phoson_cli.formatting.

Every function here must be a pure ``data -> Rich renderable`` builder
(no console I/O) so both the classic Renderer and the full-screen sink
can reuse them. We render each result into a throwaway ``Console`` and
assert on the plain-text output.
"""

from rich.console import Console

from phoson_cli.theme import DARK
from phoson_agent.models import (
    AgentDoneEvent,
    AgentRunResult,
    AgentErrorEvent,
    AgentStartEvent,
    AgentToolDoneEvent,
    AgentToolStartEvent,
)
from phoson_cli.formatting import (
    format_hhmm,
    render_notice,
    render_history,
    format_timestamp,
    render_done_line,
    render_user_turn,
    render_start_line,
    tool_args_preview,
    render_error_panel,
    render_error_notice,
    render_tool_done_line,
    render_reasoning_panel,
    render_streaming_panel,
    render_tool_start_line,
    _sanitize_error_message,
    render_monitor_wake_turn,
    subagent_tasks_from_args,
    render_subagent_start_line,
)


def _render(renderable) -> str:
    console = Console(highlight=False, width=100)
    with console.capture() as cap:
        console.print(renderable)
    return cap.get()


def test_render_start_line_shows_model_and_session() -> None:
    event = AgentStartEvent(model="gpt-4o", message_count=3, max_iterations=10)
    output = _render(render_start_line(event, "abcd1234", DARK))
    assert "gpt-4o" in output
    assert "abcd1234" in output
    assert "3 msgs" in output


def test_render_streaming_panel_shows_answer_and_thinking() -> None:
    output = _render(render_streaming_panel("hello world", "pondering...", True, DARK))
    assert "hello world" in output
    assert "pondering" in output


def test_render_streaming_panel_hides_reasoning_when_disabled() -> None:
    output = _render(render_streaming_panel("hi", "secret thoughts", False, DARK))
    assert "hi" in output
    assert "secret thoughts" not in output


def test_render_streaming_panel_placeholder_when_empty() -> None:
    output = _render(render_streaming_panel("", "", True, DARK))
    assert "thinking" in output


def test_render_streaming_panel_answer_carries_an_explicit_color() -> None:
    """Regression: Markdown's default style ("none") emits no ANSI color

    at all for plain paragraph text — harmless printed straight to a
    real terminal, but inside the full-screen app that falls through to
    prompt_toolkit's own default foreground (a muted tone, not white).
    The answer must carry an explicit color so it always renders in the
    theme's text color regardless of the surrounding app style.
    """
    console = Console(
        force_terminal=True, color_system="truecolor", width=100, highlight=False
    )
    with console.capture() as cap:
        console.print(render_streaming_panel("hello world", "", False, DARK))
    ansi = cap.get()

    # Isolate the answer's own line (the "Phoson" label above it is styled
    # regardless, so checking the whole block would pass even without the
    # fix) and require *that* line to carry a color escape.
    answer_line = next(line for line in ansi.splitlines() if "hello world" in line)
    assert "\x1b[" in answer_line


def test_render_streaming_panel_links_emit_real_osc8_hyperlinks() -> None:
    """IMPROVEMENTS.md G4 (#58): Markdown links must be real, clickable

    OSC 8 hyperlinks (``\\x1b]8;...;URL\\x1b\\\\``) — a regression to inert
    ``text (url)`` links (the previous ``hyperlinks=False`` fix for a worse
    bug: raw OSC 8 bytes leaking as literal text when printed through
    prompt_toolkit's ``ANSI()``) is exactly what G4 undoes. The safety net
    against that older bug now lives in ``phoson_cli.hyperlinks
    .osc8_passthrough``, applied only on the full-screen render path (see
    ``fullscreen/render.py`` and ``test_hyperlinks_unit.py``) — printing
    straight to a real ``Console``, as this test does, is exactly the
    classic-REPL case and needs no such treatment.
    """
    console = Console(
        force_terminal=True, color_system="truecolor", width=100, highlight=False
    )
    with console.capture() as cap:
        console.print(
            render_streaming_panel(
                "Visit [our site](https://phoson.lat) for more.", "", False, DARK
            )
        )
    ansi = cap.get()

    assert "\x1b]8;" in ansi
    assert "phoson.lat" in ansi


def test_render_history_links_emit_real_osc8_hyperlinks() -> None:
    """Same G4 hyperlink check as render_streaming_panel, for session replay."""
    from phoson_llm.schemas import Message

    messages = [
        Message(
            role="assistant",
            content="Visit [our site](https://phoson.lat) for more.",
        )
    ]
    console = Console(
        force_terminal=True, color_system="truecolor", width=100, highlight=False
    )
    with console.capture() as cap:
        console.print(render_history(messages, DARK))
    ansi = cap.get()

    assert "\x1b]8;" in ansi
    assert "phoson.lat" in ansi
    assert "phoson.lat" in ansi


def test_render_tool_start_line_includes_label_and_args() -> None:
    event = AgentToolStartEvent(tool_name="read_file", args={"path": "/tmp/x.txt"})
    output = _render(render_tool_start_line(event, DARK))
    assert "reading file" in output
    assert "/tmp/x.txt" in output


def test_render_subagent_start_line_says_spawning() -> None:
    event = AgentToolStartEvent(tool_name="agent", args={"task": "do the thing"})
    output = _render(render_subagent_start_line(event, DARK))
    assert "spawning" in output
    assert "subagent" in output


def test_render_tool_done_line_success() -> None:
    event = AgentToolDoneEvent(tool_name="bash", result="ok", duration_ms=42)
    output = _render(render_tool_done_line(event, DARK, args={"command": "echo hi"}))
    assert "✓" in output
    assert "running command" in output
    assert "42ms" in output


def test_render_tool_done_line_error() -> None:
    event = AgentToolDoneEvent(
        tool_name="write_file",
        result="",
        error="Permission denied: /etc/hosts",
        duration_ms=5,
    )
    output = _render(render_tool_done_line(event, DARK))
    assert "✗" in output
    assert "Permission denied" in output


def test_bash_body_strips_osc_and_keeps_sgr_as_style() -> None:
    """F-42 (#186): bash output carrying SGR + a window-title OSC must not
    leak raw control bytes into the card. The SGR becomes a Rich *style*
    (plain text is clean, a color terminal still colors the line), and the
    OSC payload never appears as literal text."""
    result = "ok\n\x1b[31mred line\x1b[0m\n\x1b]0;titled\x07titled line"
    event = AgentToolDoneEvent(tool_name="bash", result=result, duration_ms=1)
    renderable = render_tool_done_line(event, DARK, args={"command": "ls --color"})
    from rich.console import Console as ColorConsole

    plain = _render(renderable)
    # The plain (no-color) render must be free of raw control bytes.
    assert "red line" in plain
    assert "\x1b" not in plain
    # The OSC window-title sequence is stripped, not printed as "0;titled".
    assert "0;titled" not in plain
    assert "titled line" in plain

    # A color terminal still colors the line (the SGR survived as a Rich
    # style and re-emits as an SGR). The point is that the *text* carries the
    # color as styling, not that the raw input bytes pass through — and,
    # crucially, that the OSC payload is gone from the plain render above.
    console = ColorConsole(highlight=False, width=100, color_system="truecolor")
    with console.capture() as cap:
        console.print(renderable)
    color_out = cap.get()
    assert "red line" in color_out
    assert "0;titled" not in color_out


def test_bash_body_truncated_csi_stays_plain() -> None:
    """An *incomplete* escape (a truncated stream) is not a valid ANSI
    sequence: ``Text.from_ansi`` keeps it, but the card must not *explode* —
    the line still renders as text and the surrounding output is intact."""
    event = AgentToolDoneEvent(
        tool_name="bash", result="before\x1b[3\nafter", duration_ms=1
    )
    output = _render(
        render_tool_done_line(event, DARK, args={"command": "cat /dev/pts/1"})
    )
    assert "after" in output
    assert "✓" in output


def test_render_done_line_shows_cost_and_end_time() -> None:
    """#212: the done line reports when the turn ended (the shared
    timestamp format), not the step count (still available via ``/steps``)."""
    import datetime

    ended = datetime.datetime(2026, 9, 7, 14, 32)
    result = AgentRunResult(
        final_content="done",
        history=[],
        input_messages=[],
        steps=[object(), object()],
        total_cost_usd=0.01234,
    )
    line = render_done_line(AgentDoneEvent(result=result), DARK, ended_at=ended)
    output = _render(line)
    assert "0.01234" in output
    assert f"ended {format_timestamp(ended)}" in output
    assert "steps" not in output


def test_render_done_line_always_shows_end_time() -> None:
    # #212: even a zero-step, zero-cost turn reports when it ended (never None).
    import datetime

    ended = datetime.datetime(2026, 9, 7, 9, 5)
    result = AgentRunResult(final_content="", history=[], input_messages=[])
    line = render_done_line(AgentDoneEvent(result=result), DARK, ended_at=ended)
    assert line is not None
    assert f"ended {format_timestamp(ended)}" in _render(line)


def test_format_hhmm_24h() -> None:
    import datetime

    assert format_hhmm(datetime.datetime(2026, 9, 7, 14, 32)) == "14:32"
    assert format_hhmm(datetime.datetime(2026, 9, 7, 9, 5)) == "09:05"


def test_format_timestamp_is_contextual_and_unambiguous() -> None:
    """#212: today → ``HH:MM``; yesterday, this year and older stamps carry
    a month *name* so DD-MM vs MM-DD can never be confused."""
    import datetime

    now = datetime.datetime(2026, 9, 7, 14, 32)
    assert format_timestamp(datetime.datetime(2026, 9, 7, 8, 5), now=now) == "08:05"
    assert (
        format_timestamp(datetime.datetime(2026, 9, 6, 23, 58), now=now)
        == "yesterday 23:58"
    )
    assert (
        format_timestamp(datetime.datetime(2026, 3, 1, 9, 0), now=now) == "Mar 1 09:00"
    )
    assert (
        format_timestamp(datetime.datetime(2025, 12, 31, 18, 0), now=now)
        == "Dec 31 2025 18:00"
    )


def test_format_timestamp_converts_utc_to_local() -> None:
    """#212: node ``created_at`` is stored UTC-aware; the stamp must be the
    user's *local* wall-clock time ("usar la local del sistema"), not UTC.

    Timezone-independent: take the aware-UTC "now", convert to the system's
    local wall clock, and assert the formatter yields exactly that — whatever
    the machine's UTC offset is.
    """
    import datetime

    now_utc = datetime.datetime.now(datetime.UTC)
    expected = now_utc.astimezone().replace(tzinfo=None).strftime("%H:%M")
    assert format_timestamp(now_utc, now=now_utc) == expected
    assert format_hhmm(now_utc) == expected


def test_render_user_turn_shows_timestamp_when_given() -> None:
    """#212: an optional ``at`` stamps the gutter line with the local time."""
    import datetime

    at = datetime.datetime(2026, 9, 7, 14, 32)
    output = _render(render_user_turn("hello", DARK, at=at))
    assert "14:32" in output
    assert "hello" in output


def test_render_user_turn_no_timestamp_untouched() -> None:
    """#212: without ``at`` no time stamp is rendered (back-compat)."""
    output = _render(render_user_turn("hello", DARK))
    assert "·" not in output
    assert "hello" in output


def test_render_history_shows_timestamps() -> None:
    """#212: ``render_history`` with a per-message ``timestamps`` list stamps
    both the user gutter and the assistant line with the local time."""
    import datetime

    from phoson_llm.schemas import Message

    msgs = [
        Message(role="user", content="hi"),
        Message(role="assistant", content="hello there"),
    ]
    ts = [
        datetime.datetime(2026, 9, 7, 10, 1),
        datetime.datetime(2026, 9, 7, 10, 2),
    ]
    output = _render(render_history(msgs, DARK, timestamps=ts))
    assert "10:01" in output
    assert "10:02" in output
    assert "hi" in output
    assert "hello there" in output


def test_render_history_no_timestamps_back_compat() -> None:
    """#212: without ``timestamps`` the replay has no time stamps."""

    from phoson_llm.schemas import Message

    msgs = [
        Message(role="user", content="hi"),
        Message(role="assistant", content="hello there"),
    ]
    output = _render(render_history(msgs, DARK))
    assert "·" not in output
    assert "hi" in output


def test_render_error_panel_shows_message_and_code() -> None:
    event = AgentErrorEvent(message="boom", code="auth", retryable=True)
    output = _render(render_error_panel(event, DARK))
    assert "boom" in output
    assert "auth" in output
    assert "retryable" in output


# ── I-83: single-line error notice ───────────────────────────────────────────


def test_render_error_notice_is_a_single_line_with_hint() -> None:
    event = AgentErrorEvent(
        message='{"error": {"message": "upstream exploded"}}',
        code="server_error",
        retryable=True,
    )
    output = _render(render_error_notice(event, DARK))
    assert output.count("\n") == 1  # one line + trailing newline
    assert "⚠" in output
    assert "server_error" in output
    assert "retryable" in output
    # Known code → the actionable hint, not the raw body.
    assert "retry, or switch model" in output
    assert "upstream exploded" not in output


def test_render_error_notice_falls_back_to_sanitized_message() -> None:
    event = AgentErrorEvent(
        message='{"error": {"message": "No user query found in messages"}}',
        code="bad_request",
        retryable=False,
    )
    output = _render(render_error_notice(event, DARK))
    assert output.count("\n") == 1
    assert "bad_request" in output
    assert "retryable" not in output
    assert "No user query found in messages" in output


def test_render_error_notice_without_code_uses_error_label() -> None:
    event = AgentErrorEvent(message="boom", code=None, retryable=False)
    output = _render(render_error_notice(event, DARK))
    assert "error" in output
    assert "boom" in output
    assert "retryable" not in output


def test_render_error_notice_truncates_long_messages() -> None:
    event = AgentErrorEvent(message="x" * 500, code=None, retryable=False)
    output = _render(render_error_notice(event, DARK))
    assert output.count("\n") == 1
    assert "…" in output
    assert len(output) < 120


def test_render_error_notice_keeps_non_json_messages() -> None:
    event = AgentErrorEvent(
        message="Connection refused: 127.0.0.1:8000",
        code="connection_error",
        retryable=True,
    )
    output = _render(render_error_notice(event, DARK))
    assert "Connection refused: 127.0.0.1:8000" in output


def test_sanitize_error_message_extracts_inner_json_message() -> None:
    raw = '{"error": {"message": "   upstream   exploded  ", "type": "x"}}'
    assert _sanitize_error_message(raw) == "upstream exploded"


def test_sanitize_error_message_handles_string_error_field() -> None:
    assert _sanitize_error_message('{"error": "plain failure"}') == "plain failure"


def test_sanitize_error_message_truncates_with_ellipsis() -> None:
    out = _sanitize_error_message("y" * 200, limit=80)
    assert len(out) == 80
    assert out.endswith("…")


def test_sanitize_error_message_empty_and_non_json() -> None:
    assert _sanitize_error_message("   ") == ""
    assert _sanitize_error_message("not json at all") == "not json at all"


def test_render_user_turn_shows_text() -> None:
    output = _render(render_user_turn("hello there", DARK))
    assert "hello there" in output


def test_render_user_turn_is_full_width_highlighted_band() -> None:
    """The user turn has no speaker label, stamps the dated time at the end,
    and the highlight fills the whole width of the line."""
    import datetime

    from rich.console import Console

    at = datetime.datetime(2026, 9, 17, 14, 32)
    console = Console(highlight=False, width=40)
    with console.capture() as cap:
        console.print(render_user_turn("hello there", DARK, at=at))
    output = cap.get()
    lines = output.splitlines()
    assert "You" not in output
    assert lines[0].startswith("›  hello there")
    assert lines[0].rstrip().endswith(format_timestamp(at))
    # Full-width highlight band: the line is padded to the console width.
    assert len(lines[0]) == 40


def test_render_monitor_wake_is_one_notice_line() -> None:
    """The wake renders as one compact notice naming the monitor and the
    dated time; the raw payload is the *prompt* and is not re-embedded here."""
    import datetime

    from rich.text import Text

    from phoson_plugin_monitor import render_wake_message
    from phoson_plugin_monitor.storage import WakeEvent

    event = WakeEvent.create(
        "loop_free_sweep",
        "command",
        "sess",
        {"command": "grep -E 'RUN|END' log", "returncode": 0},
    )
    original = render_wake_message([event])

    at = datetime.datetime(2026, 9, 17, 14, 32)
    line = render_monitor_wake_turn(original, DARK, at=at).renderables[0]
    assert isinstance(line, Text)
    assert line.plain == (
        f"⚡ Message from Monitor (loop_free_sweep) at {format_timestamp(at)}"
    )
    # The prompt payload is not leaked into the rendered notice.
    assert "returncode" not in line.plain


def test_render_user_turn_delegates_monitor_wake_to_dedicated_renderer() -> None:
    """``render_user_turn`` is the detection seam: a wake header routes to the
    compact notice renderer, while ordinary input stays a highlighted band."""
    from rich.text import Text

    from phoson_plugin_monitor import render_wake_message
    from phoson_plugin_monitor.storage import WakeEvent

    event = WakeEvent.create("watcher", "file", "sess", {"note": "hello"})
    original = render_wake_message([event])

    wake_line = render_user_turn(original, DARK).renderables[0]
    assert isinstance(wake_line, Text)
    assert wake_line.plain.startswith("⚡ Message from Monitor (watcher)")
    # Ordinary input: highlighted band, no wake notice.
    plain_out = _render(render_user_turn("hello there", DARK))
    assert "hello there" in plain_out
    assert "Message from" not in plain_out


def test_render_user_turn_routes_background_job_wake_to_notice() -> None:
    """A *pure* background-job wake also routes to the notice renderer — its
    banner differs from ``[MONITOR EVENTS]`` but shares the design."""
    from rich.text import Text

    wake = (
        "[BACKGROUND JOB EVENTS] A background job finished.\n"
        "\n"
        "[build] state=completed exit=0\n"
        "  command: make\n"
    )
    line = render_user_turn(wake, DARK).renderables[0]
    assert isinstance(line, Text)
    assert line.plain == "⚡ Message from Background job (build)"


def test_render_notice_variants() -> None:
    assert "⚠" in _render(render_notice("warn", "careful", DARK))
    assert "✗" in _render(render_notice("error", "boom", DARK))
    info = _render(render_notice("info", "fyi", DARK))
    assert "fyi" in info


def test_render_reasoning_panel_shows_text() -> None:
    output = _render(render_reasoning_panel("because X and Y", DARK))
    assert "because X and Y" in output
    assert "reasoning" in output


def test_tool_args_preview_single_and_multiple() -> None:
    assert tool_args_preview("read_file", {}) == ""
    assert "x.txt" in tool_args_preview("read_file", {"path": "x.txt"})
    preview = tool_args_preview("bash", {"cmd": "ls", "cwd": "/tmp"})
    assert "cmd=" in preview and "cwd=" in preview


def test_subagent_tasks_from_args_single_and_multi() -> None:
    assert subagent_tasks_from_args("agent", {"task": "do X"}) == ["do X"]
    assert subagent_tasks_from_args("agents", {"tasks": ["a", "b"]}) == ["a", "b"]
    assert subagent_tasks_from_args("agent", {}) == []


def test_render_done_line_shows_tokens_per_second() -> None:
    import datetime
    from types import SimpleNamespace as NS

    steps = [
        NS(kind="llm", duration_ms=1000, usage=NS(output=50)),
        NS(kind="tool", duration_ms=9000, usage=None),
        NS(kind="llm", duration_ms=1000, usage=NS(output=70)),
    ]
    result = AgentRunResult(
        final_content="x", history=[], input_messages=[], steps=steps
    )
    line = render_done_line(
        AgentDoneEvent(result=result),
        DARK,
        ended_at=datetime.datetime(2026, 9, 7, 14, 32),
    )
    assert "60.0 tok/s" in _render(line)


def test_render_done_line_estimates_tokens_per_second_without_usage() -> None:
    import datetime
    from types import SimpleNamespace as NS

    result = AgentRunResult(
        final_content="x" * 400,
        history=[],
        input_messages=[],
        steps=[NS(kind="llm", duration_ms=2000, usage=NS(output=0))],
    )
    line = render_done_line(
        AgentDoneEvent(result=result),
        DARK,
        ended_at=datetime.datetime(2026, 9, 7, 14, 32),
    )
    assert "~50.0 tok/s" in _render(line)


def test_render_done_line_partial_usage_is_not_a_measured_rate() -> None:
    from types import SimpleNamespace as NS

    steps = [
        NS(kind="llm", duration_ms=1000, usage=NS(output=50)),
        NS(kind="llm", duration_ms=2000, usage=NS(output=0)),
    ]
    result = AgentRunResult(
        final_content="x" * 400, history=[], input_messages=[], steps=steps
    )
    output = _render(render_done_line(AgentDoneEvent(result=result), DARK))
    assert "tok/s" not in output
