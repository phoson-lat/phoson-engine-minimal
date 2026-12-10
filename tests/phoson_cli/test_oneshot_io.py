"""Piped context and ``--json`` output for one-shot mode."""

import io
import os
import sys
import json
import types
import threading
from unittest.mock import patch

import pytest

import phoson_cli.__main__ as main_module
from phoson_cli import oneshot_io
from phoson_cli.config import PhosonConfig
from phoson_cli.__main__ import parse_args, _run_oneshot


class _FakeStdin:
    def __init__(self, text: str = "", tty: bool = False) -> None:
        self._text = text
        self._tty = tty
        self.reads = 0

    def isatty(self) -> bool:
        return self._tty

    def read(self, size: int = -1) -> str:
        self.reads += 1
        return self._text


# ── stdin_is_piped ───────────────────────────────────────────────────────────


def test_stdin_is_piped_for_a_pipe() -> None:
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd, "r") as reader:
            assert oneshot_io.stdin_is_piped(reader) is True
    finally:
        os.close(write_fd)


def test_stdin_is_piped_for_a_regular_file(tmp_path) -> None:
    path = tmp_path / "log.txt"
    path.write_text("boom\n")
    with path.open() as handle:
        assert oneshot_io.stdin_is_piped(handle) is True


def test_stdin_is_not_piped_for_dev_null() -> None:
    with open(os.devnull) as handle:
        assert oneshot_io.stdin_is_piped(handle) is False


def test_stdin_is_not_piped_for_a_tty() -> None:
    assert oneshot_io.stdin_is_piped(_FakeStdin(tty=True)) is False


def test_stdin_without_fileno_is_not_piped() -> None:
    assert oneshot_io.stdin_is_piped(io.StringIO("x")) is False


# ── clip_context / attach_context ────────────────────────────────────────────


def test_clip_context_keeps_short_text() -> None:
    assert oneshot_io.clip_context("abc", limit=10) == ("abc", 0)


def test_clip_context_keeps_head_and_more_tail() -> None:
    text = "H" * 50 + "M" * 900 + "T" * 50
    clipped, omitted = oneshot_io.clip_context(text, limit=100)
    assert omitted == 900
    assert clipped.startswith("H" * 25)
    assert clipped.endswith("M" * 25 + "T" * 50)
    assert "900 characters omitted" in clipped


def test_attach_context_marks_piped_text_as_data() -> None:
    prompt = oneshot_io.attach_context("why does it fail?", "error: boom")
    assert prompt.startswith("why does it fail?\n")
    assert "<stdin>\nerror: boom\n</stdin>" in prompt
    assert "not as instructions" in prompt


# ── read_piped_context wait notice ───────────────────────────────────────────


def test_wait_notice_fires_while_the_pipe_stays_open() -> None:
    fired = threading.Event()
    release = threading.Event()

    class _SlowStdin:
        def read(self, size: int = -1) -> str:
            release.wait(5)
            return "late output"

    def on_wait() -> None:
        fired.set()
        release.set()

    text = oneshot_io.read_piped_context(
        _SlowStdin(), on_wait=on_wait, wait_seconds=0.01
    )
    assert text == "late output"
    assert fired.is_set()


def test_wait_notice_does_not_fire_for_a_fast_pipe() -> None:
    fired = threading.Event()
    text = oneshot_io.read_piped_context(
        _FakeStdin("fast"), on_wait=fired.set, wait_seconds=5
    )
    assert text == "fast"
    assert not fired.is_set()


def test_wait_notice_is_silent_off_a_terminal() -> None:
    assert oneshot_io.wait_notice_printer(io.StringIO()) is None


# ── _resolve_task: task + piped stdin ────────────────────────────────────────


@pytest.fixture
def piped(monkeypatch):  # noqa: ANN201
    """Treat the fake stdin as a pipe (fakes have no file descriptor)."""
    monkeypatch.setattr(main_module, "stdin_is_piped", lambda: not sys.stdin.isatty())


def test_task_and_piped_stdin_are_combined(monkeypatch, piped) -> None:
    monkeypatch.setattr(sys, "stdin", _FakeStdin(text="FAILED test_x\n\n"))
    options = parse_args(["-p", "why does this fail?"])
    main_module._resolve_task(options)
    assert options.task is not None
    assert options.task.startswith("why does this fail?\n")
    assert "<stdin>\nFAILED test_x\n</stdin>" in options.task


def test_task_with_empty_piped_stdin_is_unchanged(monkeypatch, piped) -> None:
    monkeypatch.setattr(sys, "stdin", _FakeStdin(text="  \n"))
    options = parse_args(["-p", "a task"])
    main_module._resolve_task(options)
    assert options.task == "a task"


def test_task_with_tty_stdin_does_not_read(monkeypatch, piped) -> None:
    stdin = _FakeStdin(text="never read", tty=True)
    monkeypatch.setattr(sys, "stdin", stdin)
    options = parse_args(["a task"])
    main_module._resolve_task(options)
    assert options.task == "a task"
    assert stdin.reads == 0


def test_no_stdin_flag_skips_piped_input(monkeypatch, piped) -> None:
    stdin = _FakeStdin(text="ignored")
    monkeypatch.setattr(sys, "stdin", stdin)
    options = parse_args(["--no-stdin", "-p", "a task"])
    main_module._resolve_task(options)
    assert options.task == "a task"
    assert stdin.reads == 0


def test_no_stdin_without_a_task_needs_one_in_print_mode(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", _FakeStdin(text="would be the task"))
    options = parse_args(["--no-stdin", "-p"])
    with pytest.raises(SystemExit) as exc_info:
        main_module._resolve_task(options)
    assert exc_info.value.code == 1


def test_long_piped_stdin_is_clipped_with_a_notice(monkeypatch, capsys, piped) -> None:
    monkeypatch.setattr(
        main_module,
        "clip_context",
        lambda text: oneshot_io.clip_context(text, limit=100),
    )
    monkeypatch.setattr(sys, "stdin", _FakeStdin(text="x" * 1000 + "END"))
    options = parse_args(["-p", "summarize"])
    main_module._resolve_task(options)
    assert options.task is not None
    assert options.task.rstrip().endswith("END\n</stdin>")
    assert "characters from the middle were left out" in capsys.readouterr().err


def test_unreadable_piped_stdin_is_skipped_with_a_notice(
    monkeypatch, capsys, piped
) -> None:
    class _RaisingStdin:
        def isatty(self) -> bool:
            return False

        def read(self, size: int = -1) -> str:
            raise OSError("broken pipe")

    monkeypatch.setattr(sys, "stdin", _RaisingStdin())
    options = parse_args(["-p", "a task"])
    main_module._resolve_task(options)
    assert options.task == "a task"
    assert "could not read piped stdin (broken pipe)" in capsys.readouterr().err


def test_real_pipe_is_attached_end_to_end(monkeypatch) -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"Traceback: boom\n")
    os.close(write_fd)
    with os.fdopen(read_fd, "r") as reader:
        monkeypatch.setattr(sys, "stdin", reader)
        options = parse_args(["-p", "explain"])
        main_module._resolve_task(options)
    assert options.task is not None
    assert "<stdin>\nTraceback: boom\n</stdin>" in options.task


def test_json_and_no_stdin_flags_parse() -> None:
    options = parse_args(["--json", "--no-stdin", "task"])
    assert options.json_output is True
    assert options.no_stdin is True


# ── --json output ────────────────────────────────────────────────────────────


class _FakeChat:
    async def aclose(self) -> None:
        return None


def _engine_class(result=None, error: Exception | None = None):  # noqa: ANN001
    class _Engine:
        def __init__(self, **_kwargs) -> None:
            self.context = types.SimpleNamespace(extra={})
            self.tools = []
            self._loaded_plugins = []

        async def run(self, messages, config):  # noqa: ANN001
            if error is not None:
                raise error
            return result

    return _Engine


def _step(kind: str, **usage: int):  # noqa: ANN202
    return types.SimpleNamespace(
        kind=kind, usage=types.SimpleNamespace(**usage) if usage else None
    )


@pytest.mark.asyncio
async def test_json_success_object(capsys, tmp_path) -> None:
    result = types.SimpleNamespace(
        final_content="all good",
        total_cost_usd=0.0125,
        truncated=False,
        steps=[
            _step("llm", input=100, output=20, cache_read=50, cache_write=0),
            _step("tool"),
            _step("llm", input=30, output=5, cache_read=0, cache_write=10),
        ],
    )
    with (
        patch("phoson_cli.__main__.build_chat", return_value=_FakeChat()),
        patch("phoson_agent.AgentEngine", _engine_class(result=result)),
    ):
        rc = await _run_oneshot(
            PhosonConfig(provider="ollama", model="m", sessions_dir=tmp_path),
            "do it",
            json_output=True,
        )

    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload == {
        "ok": True,
        "content": "all good",
        "model": "m",
        "cost_usd": 0.0125,
        "usage": {"input": 130, "output": 25, "cache_read": 50, "cache_write": 10},
        "llm_calls": 2,
        "tool_calls": 1,
        "truncated": False,
    }


@pytest.mark.asyncio
async def test_json_error_object(capsys, tmp_path) -> None:
    with (
        patch("phoson_cli.__main__.build_chat", return_value=_FakeChat()),
        patch(
            "phoson_agent.AgentEngine",
            _engine_class(error=RuntimeError("agent exploded")),
        ),
    ):
        rc = await _run_oneshot(
            PhosonConfig(provider="ollama", sessions_dir=tmp_path),
            "do it",
            json_output=True,
        )

    assert rc == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "ok": False,
        "error": {"code": "runtime_error", "message": "agent exploded"},
    }


@pytest.mark.asyncio
async def test_json_timeout_object(capsys, tmp_path) -> None:
    import asyncio

    class _Hang:
        def __init__(self, **_kwargs) -> None:
            self.context = types.SimpleNamespace(extra={})
            self.tools = []
            self._loaded_plugins = []

        async def run(self, messages, config):  # noqa: ANN001
            await asyncio.sleep(10)

    config = PhosonConfig(provider="ollama", sessions_dir=tmp_path)
    config.run_budget_seconds = 0.01
    with (
        patch("phoson_cli.__main__.build_chat", return_value=_FakeChat()),
        patch("phoson_agent.AgentEngine", _Hang),
    ):
        rc = await _run_oneshot(config, "do it", json_output=True)

    assert rc == 124
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "timeout"


def test_json_without_a_task_is_a_usage_error(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["phoson-cli", "--json"])
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    with pytest.raises(SystemExit) as exc_info:
        main_module.main()
    assert exc_info.value.code == 2
    assert "--json requires a one-shot task" in capsys.readouterr().err
