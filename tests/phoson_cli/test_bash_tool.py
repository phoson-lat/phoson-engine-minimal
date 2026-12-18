"""Tests for the bash tool.

Verify that:
- It is fully async (does not block the event loop on long commands).
- Output is truncated when it exceeds ``MAX_BYTES``.
- Timeouts are honored.
- ``safe_mode=True`` short-circuits without spawning a subprocess when the
  user declines.
"""

import os
import sys
import asyncio
import importlib
from pathlib import Path

import pytest

from phoson_agent.procutil import pid_alive

# Note: ``phoson_cli.tools.bash`` is shadowed in the ``tools`` package by the
# ``AgentTool`` of the same name (re-exported from ``__init__.py``). To reach
# the real module — for monkeypatching internals like ``_confirm_async`` —
# we import it via ``importlib`` and keep a reference.
bash_module = importlib.import_module("phoson_cli.tools.bash")
MAX_BYTES = bash_module.MAX_BYTES
DEFAULT_TIMEOUT_SECONDS = bash_module.DEFAULT_TIMEOUT_SECONDS
_run_bash = bash_module._run_bash


def _process_is_running(pid: int) -> bool:
    status_path = Path(f"/proc/{pid}/stat")
    try:
        if not status_path.exists():
            return False
        return status_path.read_text(encoding="utf-8").split()[2] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


@pytest.mark.asyncio
async def test_bash_runs_simple_command() -> None:
    out = await _run_bash("echo hola")
    assert "hola" in out


@pytest.mark.asyncio
async def test_bash_handler_is_coroutine() -> None:
    """The tool handler must be async (regression).

    Previously ``bash`` was a sync function calling ``input()`` and
    ``subprocess.run`` which blocked the event loop. The handler is now a
    coroutine and the @tool decorator preserves that.
    """
    coro = _run_bash("echo hi", safe_mode=False)
    assert asyncio.iscoroutine(coro)
    out = await coro
    assert "hi" in out


@pytest.mark.asyncio
async def test_bash_event_loop_stays_responsive() -> None:
    """While bash sleeps the event loop must keep ticking."""
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(5):
            await asyncio.sleep(0.05)
            ticks += 1

    sleep_cmd = f'{sys.executable} -c "import time; time.sleep(0.4)"'
    bash_task = asyncio.create_task(_run_bash(sleep_cmd))
    tick_task = asyncio.create_task(ticker())

    await asyncio.gather(bash_task, tick_task)

    # If the loop had been blocked, ticks would stay at 0 (or close to it).
    assert ticks >= 4


@pytest.mark.asyncio
async def test_bash_timeout_returns_message() -> None:
    sleep_cmd = f'{sys.executable} -c "import time; time.sleep(2)"'
    out = await _run_bash(sleep_cmd, timeout=0.2)
    assert "timed out" in out.lower()


@pytest.mark.asyncio
async def test_bash_truncates_long_output() -> None:
    cmd = (
        f"{sys.executable} -c "
        f"\"import sys; sys.stdout.write('A' * {MAX_BYTES + 1024})\""
    )
    out = await _run_bash(cmd)
    assert "[...truncated]" in out
    # The total returned string is the truncated payload + the marker.
    assert len(out.encode()) <= MAX_BYTES + len("\n\n[...truncated]") + 16


class _FakeConfirmation:
    """Recording ConfirmationService double."""

    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def confirm_bash(self, command: str) -> bool:
        self.asked.append(command)
        return self.answer


@pytest.mark.asyncio
async def test_bash_safe_mode_declined(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the confirmation service declines, no subprocess is spawned."""
    spawned = {"count": 0}

    real_create = asyncio.create_subprocess_shell

    async def fake_create(*args: object, **kwargs: object):
        spawned["count"] += 1
        return await real_create(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_create)

    out = await _run_bash(
        "echo nope", safe_mode=True, confirmation=_FakeConfirmation(False)
    )

    assert "Cancelled" in out
    assert spawned["count"] == 0


@pytest.mark.asyncio
async def test_bash_safe_mode_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    conf = _FakeConfirmation(True)
    out = await _run_bash("echo yes", safe_mode=True, confirmation=conf)
    assert "yes" in out
    assert conf.asked == ["echo yes"]


@pytest.mark.asyncio
async def test_bash_safe_mode_without_service_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-shot/scripts inject no confirmation service: refuse, never run,
    never hang."""
    spawned = {"count": 0}

    real_create = asyncio.create_subprocess_shell

    async def fake_create(*args: object, **kwargs: object):
        spawned["count"] += 1
        return await real_create(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_create)

    # No confirmation service provided (one-shot / scripts).
    out = await _run_bash("echo pwned", safe_mode=True)

    assert "Blocked" in out
    assert "safe_mode" in out
    assert spawned["count"] == 0


@pytest.mark.asyncio
async def test_bash_without_safe_mode_never_confirms() -> None:
    conf = _FakeConfirmation(False)  # would decline if asked
    out = await _run_bash("echo free", safe_mode=False, confirmation=conf)
    assert "free" in out
    assert conf.asked == []  # never consulted


@pytest.mark.asyncio
async def test_bash_tool_injects_confirmation_from_context() -> None:
    """The @tool handler picks bash_confirmation/safe_mode from the context
    (dict form, as _context_values accepts)."""
    conf = _FakeConfirmation(True)
    out = await bash_module.bash.handler(
        {"command": "echo injected"},
        context={"safe_mode": True, "bash_confirmation": conf},
    )
    assert "injected" in out
    assert conf.asked == ["echo injected"]


@pytest.mark.asyncio
async def test_bash_tool_without_context_key_fails_closed() -> None:
    """Context without bash_confirmation + safe_mode → refused (one-shot)."""
    out = await bash_module.bash.handler(
        {"command": "echo pwned"},
        context={"safe_mode": True},
    )
    assert "Blocked" in out


@pytest.mark.asyncio
async def test_bash_tool_schema_hides_injected_params() -> None:
    props = bash_module.bash.parameters.get("properties", {})
    assert "command" in props
    assert "safe_mode" not in props
    assert "bash_confirmation" not in props


# ---------------------------------------------------------------------------
# Issue #216: Subprocess isolation, pipe capping, and process group timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bash_stdin_is_devnull() -> None:
    """An interactive command waiting on stdin fails fast or gets EOF."""
    cmd = (
        f"{sys.executable} -c "
        "\"import sys; line = sys.stdin.read(); print('read:', repr(line))\""
    )
    out = await _run_bash(cmd)
    assert "read: ''" in out


@pytest.mark.asyncio
async def test_bash_huge_output_does_not_hang_and_is_capped() -> None:
    """Massive output (e.g. 5MB) is read with stream capping and truncated."""
    cmd = (
        f"{sys.executable} -c "
        "\"import sys; [sys.stdout.write('X' * 65536) for _ in range(80)]\""
    )
    out = await _run_bash(cmd)
    assert "[...truncated]" in out
    max_len = MAX_BYTES + len("\n\n[...truncated]") + 16
    assert len(out.encode("utf-8", errors="replace")) <= max_len


def _orphan_holding_pipes() -> str:
    """A command whose *child* keeps the inherited pipes open for ~30s.

    The point of the test is that killing the shell must also take down the
    descendant that holds stdout, otherwise the cleanup never finishes and the
    tool never reports the timeout. Spelled per platform because the shell
    differs (``cmd.exe`` on Windows, ``/bin/sh`` elsewhere) and ``sh`` does not
    exist on Windows: there the child is spawned with the interpreter itself.
    """
    if os.name == "nt":
        return (
            f'"{sys.executable}" -c "import subprocess, sys, time; '
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            'time.sleep(30)"'
        )
    return "sh -c 'sleep 30 & sleep 30'"


@pytest.mark.asyncio
async def test_bash_timeout_kills_process_group_with_orphaned_children() -> None:
    """Timeout kills the process group even if children keep pipes open."""
    out = await _run_bash(_orphan_holding_pipes(), timeout=0.3)
    assert "timed out" in out.lower()


@pytest.mark.asyncio
async def test_bash_cancellation_kills_and_reaps_process_group(tmp_path) -> None:
    """Cancelling the tool must not leave its harmless child sleeper alive."""
    child_pid_file = tmp_path / "child.pid"
    # ``sys.executable`` is used *inside* the ``-c`` program rather than
    # interpolated into it: writing the path as a literal produced
    # ``'C:\Users\...'``, and Python read ``\U`` as a truncated unicode escape
    # (a Windows-only ``SyntaxError``, so the command never started).
    command = (
        f'"{sys.executable}" -c "import os, pathlib, subprocess, sys; '
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"pathlib.Path(r'{child_pid_file}').write_text("
        "f'{os.getpid()} {p.pid}'); p.wait()\""
    )
    task = asyncio.create_task(_run_bash(command))
    for _ in range(100):
        if child_pid_file.exists():
            break
        await asyncio.sleep(0.01)
    assert child_pid_file.exists(), "child process did not start"
    parent_pid, child_pid = map(int, child_pid_file.read_text().split())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # ``pid_alive`` is the cross-platform probe (Win32 ``OpenProcess`` on
    # Windows, ``os.kill(pid, 0)`` on POSIX): a ``/proc``-based check would be
    # vacuously true here on Windows and this assertion would prove nothing.
    for _ in range(100):
        if not pid_alive(parent_pid) and not pid_alive(child_pid):
            break
        await asyncio.sleep(0.01)
    assert not pid_alive(parent_pid), "cancelled bash parent is still running"
    assert not pid_alive(child_pid), "cancelled bash child is still running"


@pytest.mark.parametrize("method", ["exists", "read_text"])
@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError])
def test_process_liveness_handles_proc_disappearing(
    method, error, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disappear(*args, **kwargs):
        raise error()

    if method == "read_text":
        monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(Path, method, disappear)

    assert _process_is_running(12345) is False


@pytest.mark.asyncio
async def test_cancellation_during_timeout_cleanup_preserves_timeout_and_reaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_finished = asyncio.Event()
    real_cleanup = bash_module._terminate_process_group

    async def paused_cleanup(proc, stream_tasks) -> None:
        cleanup_started.set()
        await cleanup_release.wait()
        await real_cleanup(proc, stream_tasks)
        assert all(task.done() for task in stream_tasks)
        cleanup_finished.set()

    monkeypatch.setattr(bash_module, "_terminate_process_group", paused_cleanup)
    command = f'{sys.executable} -c "import time; time.sleep(30)"'
    task = asyncio.create_task(_run_bash(command, timeout=0.02))
    await asyncio.wait_for(cleanup_started.wait(), timeout=1)

    task.cancel()
    cleanup_release.set()
    result = await asyncio.wait_for(task, timeout=1)

    assert "timed out" in result.lower()
    assert cleanup_finished.is_set()


class _FakeRunBash:
    """Records the timeout handed to ``_run_bash`` (monkeypatched)."""

    def __init__(self) -> None:
        self.timeout: float | None = None
        self.command: str | None = None

    async def __call__(
        self,
        command: str,
        safe_mode: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        confirmation: object | None = None,
    ) -> str:
        self.command = command
        self.timeout = timeout
        return f"ran:{command}"


@pytest.mark.asyncio
async def test_bash_tool_schema_exposes_timeout() -> None:
    """The LLM schema must advertise ``timeout`` as an optional number."""
    props = bash_module.bash.parameters.get("properties", {})
    required = bash_module.bash.parameters.get("required", [])
    assert "timeout" in props
    assert props["timeout"].get("type") == "number"
    assert "timeout" not in required
    desc = props["timeout"].get("description", "")
    assert "timeout in seconds" in desc.lower()
    assert "30" in desc
    assert "no maximum" in desc.lower()


@pytest.mark.asyncio
async def test_bash_tool_omitted_timeout_keeps_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``timeout`` in the args -> the internal 30s default is forwarded."""
    fake = _FakeRunBash()
    monkeypatch.setattr(bash_module, "_run_bash", fake)

    out = await bash_module.bash.handler({"command": "echo hi"})

    assert out == "ran:echo hi"
    assert fake.timeout == DEFAULT_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_bash_tool_explicit_timeout_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRunBash()
    monkeypatch.setattr(bash_module, "_run_bash", fake)

    out = await bash_module.bash.handler({"command": "uv run pytest", "timeout": 120})

    assert out == "ran:uv run pytest"
    assert fake.timeout == 120.0


@pytest.mark.asyncio
async def test_bash_tool_no_upper_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large values are honored as-is: long training/builds are legitimate."""
    fake = _FakeRunBash()
    monkeypatch.setattr(bash_module, "_run_bash", fake)

    out = await bash_module.bash.handler(
        {"command": "python train.py", "timeout": 14400}
    )

    assert fake.timeout == 14400.0
    assert "note" not in out.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-5, 0, "abc", True, None])
async def test_bash_tool_invalid_timeout_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    bad: object,
) -> None:
    """Unusable values (<=0 for bash, non-numeric, bool, None) -> default + note."""
    fake = _FakeRunBash()
    monkeypatch.setattr(bash_module, "_run_bash", fake)

    out = await bash_module.bash.handler({"command": "x", "timeout": bad})

    assert fake.timeout == DEFAULT_TIMEOUT_SECONDS
    assert out.startswith("Note: invalid timeout")
    assert "ran:x" in out


@pytest.mark.asyncio
async def test_bash_tool_numeric_string_timeout_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some providers send numbers as strings: coerce silently, no note."""
    fake = _FakeRunBash()
    monkeypatch.setattr(bash_module, "_run_bash", fake)

    out = await bash_module.bash.handler({"command": "x", "timeout": "45"})

    assert fake.timeout == 45.0
    assert "note" not in out.lower()


@pytest.mark.asyncio
async def test_bash_timeout_override_real_e2e() -> None:
    """The override reaches ``asyncio.wait_for`` end-to-end (wire check)."""
    # 1.2 s of sleep under a 5 s budget: finishes normally.
    cmd = f'{sys.executable} -c "import time; time.sleep(1.2)"'
    out = await bash_module.bash.handler({"command": cmd, "timeout": 5})
    assert "ran" not in out  # real output, not the fake
    assert "timed out" not in out.lower()

    # 2 s of sleep under a 0.5 s budget: killed by the override.
    cmd = f'{sys.executable} -c "import time; time.sleep(2)"'
    out = await bash_module.bash.handler({"command": cmd, "timeout": 0.5})
    assert "timed out" in out.lower()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell and library path")
@pytest.mark.asyncio
async def test_bash_children_do_not_inherit_the_bundle_library_path(
    monkeypatch,
) -> None:
    """A frozen binary must not leak its own libraries into the commands it runs."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/bundle/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/mine")

    out = await _run_bash("echo ${LD_LIBRARY_PATH-unset}")
    assert "/usr/lib/mine" in out
    assert "_internal" not in out
