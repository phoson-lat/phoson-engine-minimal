import asyncio
import logging
from collections.abc import AsyncIterator

import pytest

from phoson_agent import AgentToolDoneEvent, AgentToolStartEvent
from phoson_agent.tool import tool
from phoson_llm.schemas import Message, LLMEvent, ModelConfig, LLMDoneEvent
from phoson_cli.renderer import Renderer
from phoson_llm.chats.base import BaseLLMChat
from phoson_cli.tools.subagent import agent, agents
from phoson_cli.tools.subagent_panel import render_subagent_panel_frame


class _ProbeTool:
    """A real (non-delegation) tool so the sub-agent is not tool-less.

    ``_select_tools`` strips ``agent``/``agents`` (F-24), so a fixture that
    only offered those leaves the sub-agent with no tools. These tests are
    about timeout/fallback/parallelism, not tool selection, so they give the
    sub-agent one trivial tool to keep the engine runnable.
    """

    name = "read_file"
    description = "read a file"
    parameters = {"type": "object", "properties": {"path": {"type": "string"}}}

    async def handler(self, args, context=None):
        return "ok"


class FakeSubagentChat(BaseLLMChat):
    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list | None = None,
    ) -> AsyncIterator[LLMEvent]:
        user_text = messages[-1].content
        assert isinstance(user_text, str)
        yield LLMDoneEvent(content=f"summary:{user_text}", has_tool_calls=False)


class DelayedSubagentChat(BaseLLMChat):
    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list | None = None,
    ) -> AsyncIterator[LLMEvent]:
        user_text = messages[-1].content
        assert isinstance(user_text, str)
        await asyncio.sleep(0.05 if "PROJECT" in user_text else 0.01)
        yield LLMDoneEvent(content=f"summary:{user_text}", has_tool_calls=False)


class SingleStreamChat(BaseLLMChat):
    def __init__(self) -> None:
        self._active = False

    async def stream(
        self,
        messages: list[Message],
        config: ModelConfig,
        tools: list | None = None,
    ) -> AsyncIterator[LLMEvent]:
        if self._active:
            raise RuntimeError("shared chat instance used concurrently")

        self._active = True
        try:
            user_text = messages[-1].content
            assert isinstance(user_text, str)
            await asyncio.sleep(0.01)
            yield LLMDoneEvent(content=f"summary:{user_text}", has_tool_calls=False)
        finally:
            self._active = False


@pytest.mark.asyncio
async def test_agent_tool_awaits_subengine_run() -> None:
    result = await agent.handler(
        {"task": "read PROJECT.md"},
        {
            "chat": FakeSubagentChat(),
            "available_tools": {"read_file": _ProbeTool()},
            "default_model": "fake-demo-model",
            "max_iterations": 2,
            "safe_mode": False,
        },
    )

    assert result == "summary:read PROJECT.md"


@pytest.mark.asyncio
async def test_agents_tool_awaits_each_subengine_run() -> None:
    result = await agents.handler(
        {"tasks": ["read PROJECT.md", "read README.md"]},
        {
            "chat": FakeSubagentChat(),
            "available_tools": {"read_file": _ProbeTool()},
            "default_model": "fake-demo-model",
            "max_iterations": 2,
            "safe_mode": False,
        },
    )

    assert "=== Agent 0: read PROJECT.md ===\nsummary:read PROJECT.md" in result
    assert "=== Agent 1: read README.md ===\nsummary:read README.md" in result


@pytest.mark.asyncio
async def test_agents_tool_runs_subagents_concurrently_and_keeps_output_order() -> None:
    result = await agents.handler(
        {"tasks": ["read PROJECT.md", "read README.md"]},
        {
            "chat": DelayedSubagentChat(),
            "available_tools": {"read_file": _ProbeTool()},
            "default_model": "fake-demo-model",
            "max_iterations": 2,
            "safe_mode": False,
        },
    )

    assert result.index("=== Agent 0: read PROJECT.md ===") < result.index(
        "=== Agent 1: read README.md ==="
    )


@pytest.mark.asyncio
async def test_agents_tool_uses_isolated_chat_instances_for_parallel_runs() -> None:
    result = await agents.handler(
        {"tasks": ["read PROJECT.md", "read README.md"]},
        {
            "chat": SingleStreamChat(),
            "available_tools": {"read_file": _ProbeTool()},
            "default_model": "fake-demo-model",
            "max_iterations": 2,
            "safe_mode": False,
        },
    )

    assert "Error:" not in result


def test_renderer_shows_subagent_spawn_states() -> None:
    renderer = Renderer()

    with renderer.console.capture() as capture:
        renderer._on_tool_start(
            AgentToolStartEvent(tool_name="agent", args={"task": "x"}, label="subagent")
        )
        renderer._on_tool_done(
            AgentToolDoneEvent(tool_name="agents", duration_ms=12, label="subagents")
        )

    output = capture.get()
    assert "spawning subagent" in output
    assert "spawned subagents" in output


def test_renderer_shows_subagent_panel_on_start() -> None:
    renderer = Renderer()
    renderer._subagent_spinner._enabled = True

    with renderer.console.capture() as capture:
        renderer._on_tool_start(
            AgentToolStartEvent(
                tool_name="agents",
                args={"tasks": ["Read README.md", "Read PROJECT.md"]},
                label="subagents",
            )
        )

    output = capture.get()
    assert "spawning subagents" in output
    assert renderer._subagent_spinner._live is not None
    renderer.stop_subagent_waiting()


def test_subagent_panel_frame_changes_spinner() -> None:
    first = render_subagent_panel_frame(["Read README.md"], 0)
    second = render_subagent_panel_frame(["Read README.md"], 1)

    assert first.columns[1]._cells[0] != second.columns[1]._cells[0]


def test_renderer_shows_subagent_summary_on_done() -> None:
    from phoson_cli.tools.subagent_panel import (
        format_agent_block,
        format_metrics_line,
    )

    renderer = Renderer()
    blocks = [
        format_agent_block(
            index=0,
            task_preview="Read README.md",
            body="done",
            metrics_line=format_metrics_line(
                duration_ms=200,
                input_tokens=124,
                output_tokens=89,
                cost_usd=0.00100,
            ),
        ),
        format_agent_block(
            index=1,
            task_preview="Read PROJECT.md",
            body="done",
            metrics_line=format_metrics_line(
                duration_ms=300,
                input_tokens=234,
                output_tokens=156,
                cost_usd=0.00200,
            ),
        ),
    ]
    result = "\n\n".join(blocks)

    with renderer.console.capture() as capture:
        renderer._on_tool_done(
            AgentToolDoneEvent(
                tool_name="agents",
                duration_ms=500,
                label="subagents",
                result=result,
            )
        )

    output = capture.get()
    assert "2/2 parallel agents completed" in output
    assert "Read README.md" in output
    assert "Read PROJECT.md" in output
    assert "358in / 245out" in output


def test_subagent_debug_logging_is_emitted_when_enabled(monkeypatch, caplog) -> None:
    monkeypatch.setenv("PHOSON_SUBAGENT_DEBUG", "1")
    caplog.set_level(logging.DEBUG, logger="phoson_cli.subagent")

    from phoson_cli.tools.subagent import _log_debug

    _log_debug("debug event", idx=1, task_preview="read README.md")

    assert "debug event" in caplog.text
    assert "idx=1" in caplog.text


def test_agents_tool_schema_uses_array_for_tasks() -> None:
    assert agents.parameters["properties"]["tasks"]["type"] == "array"
    assert agents.parameters["properties"]["tasks"]["items"]["type"] == "string"


def test_tool_decorator_builds_array_schema_for_list_of_strings() -> None:
    @tool
    def example(items: list[str]) -> str:
        return ",".join(items)

    assert example.parameters == {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "string"},
            }
        },
        "required": ["items"],
    }


# ---------------------------------------------------------------------------
# I-127: per-invocation timeout on agent/agents
# ---------------------------------------------------------------------------


def _agent_ctx(**overrides) -> dict:
    ctx = {
        "chat": FakeSubagentChat(),
        "available_tools": {"read_file": _ProbeTool()},
        "default_model": "fake-demo-model",
        "max_iterations": 2,
        "safe_mode": False,
        "subagent_timeout_seconds": 300.0,
    }
    ctx.update(overrides)
    return ctx


def test_agent_and_agents_schema_expose_optional_timeout() -> None:
    for t in (agent, agents):
        props = t.parameters["properties"]
        required = t.parameters.get("required", [])
        assert "timeout" in props
        assert props["timeout"]["type"] == "number"
        assert "timeout" not in required
        desc = props["timeout"]["description"]
        assert "300" in desc
        assert "0 disables the timeout" in desc
        # The injected config default must stay hidden from the LLM.
        assert "subagent_timeout_seconds" not in props


class _FakeRunOneSubagent:
    """Records the timeout_seconds handed to _run_one_subagent."""

    def __init__(self) -> None:
        self.timeout_seconds: float | None = None

    async def __call__(self, **kwargs) -> tuple[str, str | None]:
        self.timeout_seconds = kwargs.get("timeout_seconds")
        return f"done:{kwargs.get('task')}", None


@pytest.mark.asyncio
async def test_agent_omitted_timeout_uses_configured_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    subagent_module = importlib.import_module("phoson_cli.tools.subagent")
    fake = _FakeRunOneSubagent()
    monkeypatch.setattr(subagent_module, "_run_one_subagent", fake)

    out = await agent.handler({"task": "t"}, _agent_ctx(subagent_timeout_seconds=120.0))

    assert out == "done:t"
    assert fake.timeout_seconds == 120.0


@pytest.mark.asyncio
async def test_agent_explicit_timeout_overrides_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    subagent_module = importlib.import_module("phoson_cli.tools.subagent")
    fake = _FakeRunOneSubagent()
    monkeypatch.setattr(subagent_module, "_run_one_subagent", fake)

    await agent.handler(
        {"task": "train", "timeout": 14400}, _agent_ctx(subagent_timeout_seconds=120.0)
    )

    assert fake.timeout_seconds == 14400.0


@pytest.mark.asyncio
async def test_agent_zero_timeout_means_no_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    subagent_module = importlib.import_module("phoson_cli.tools.subagent")
    fake = _FakeRunOneSubagent()
    monkeypatch.setattr(subagent_module, "_run_one_subagent", fake)

    out = await agent.handler(
        {"task": "train", "timeout": 0}, _agent_ctx(subagent_timeout_seconds=120.0)
    )

    assert out == "done:train"
    assert fake.timeout_seconds == 0.0


@pytest.mark.asyncio
async def test_agent_invalid_timeout_falls_back_to_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    subagent_module = importlib.import_module("phoson_cli.tools.subagent")
    fake = _FakeRunOneSubagent()
    monkeypatch.setattr(subagent_module, "_run_one_subagent", fake)

    out = await agent.handler(
        {"task": "t", "timeout": -5}, _agent_ctx(subagent_timeout_seconds=120.0)
    )

    assert fake.timeout_seconds == 120.0
    assert out.startswith("Note: invalid timeout")
    assert "done:t" in out


@pytest.mark.asyncio
async def test_agent_real_timeout_kills_slow_run() -> None:
    """The override reaches the real asyncio.wait_for in _run_one_subagent."""

    class SlowChat(BaseLLMChat):
        async def stream(
            self,
            messages: list[Message],
            config: ModelConfig,
            tools: list | None = None,
        ) -> AsyncIterator[LLMEvent]:
            await asyncio.sleep(0.3)
            yield LLMDoneEvent(content="too late", has_tool_calls=False)

    out = await agent.handler(
        {"task": "slow", "timeout": 0.05}, _agent_ctx(chat=SlowChat())
    )
    assert "Sub-agent timed out" in out


@pytest.mark.asyncio
async def test_agents_omitted_timeout_uses_configured_default() -> None:
    """Fast tasks + default (300s) -> all succeed, no note."""
    out = await agents.handler({"tasks": ["read A", "read B"]}, _agent_ctx())
    assert "summary:read A" in out
    assert "summary:read B" in out
    assert "note" not in out.lower()


@pytest.mark.asyncio
async def test_agents_explicit_timeout_kills_slow_tasks() -> None:
    """A small per-invocation override applies to every task in the batch.

    ``DelayedSubagentChat`` sleeps 0.05s for tasks containing 'PROJECT'
    (0.01s otherwise) — 0.02s of budget kills both.
    """
    out = await agents.handler(
        {"tasks": ["summarize PROJECT A", "summarize PROJECT B"], "timeout": 0.02},
        _agent_ctx(chat=DelayedSubagentChat()),
    )
    assert out.count("timeout after") == 2
    assert "note" not in out.lower()


@pytest.mark.asyncio
async def test_agents_invalid_timeout_falls_back_with_note() -> None:
    out = await agents.handler({"tasks": ["read A"], "timeout": "abc"}, _agent_ctx())
    assert out.startswith("Note: invalid timeout")
    assert "summary:read A" in out


@pytest.mark.asyncio
async def test_agent_tool_forwards_workspace_to_subagent_context(monkeypatch) -> None:
    """#memory-fix: the memory tools need a resolvable project root.

    Before the fix the sub-engine context carried only safe_mode,
    bash_confirmation and plugin_ui, so a sub-agent ``memory_write``
    failed with "memory tools require a workspace".
    """
    from phoson_cli.tools import subagent as subagent_module

    recorded: list[dict] = []
    original = subagent_module._subagent_context

    def _recording(**kwargs):
        recorded.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(subagent_module, "_subagent_context", _recording)
    result = await agent.handler(
        {"task": "read PROJECT.md"},
        {
            "chat": FakeSubagentChat(),
            "available_tools": {"read_file": _ProbeTool()},
            "default_model": "fake-demo-model",
            "max_iterations": 2,
            "safe_mode": False,
            "workspace": "/parent/ws",
            "cwd_provider": lambda: "/parent/ws",
        },
    )
    assert result == "summary:read PROJECT.md"
    assert recorded, "sub-agent context was never built"
    assert recorded[0]["workspace"] == "/parent/ws"
    assert recorded[0]["cwd_provider"]() == "/parent/ws"


@pytest.mark.asyncio
async def test_agents_tool_forwards_workspace_to_subagent_context(monkeypatch) -> None:
    from phoson_cli.tools import subagent as subagent_module

    recorded: list[dict] = []
    original = subagent_module._subagent_context

    def _recording(**kwargs):
        recorded.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(subagent_module, "_subagent_context", _recording)
    result = await agents.handler(
        {"tasks": ["read PROJECT.md"]},
        {
            "chat": FakeSubagentChat(),
            "available_tools": {"read_file": _ProbeTool()},
            "default_model": "fake-demo-model",
            "max_iterations": 2,
            "safe_mode": False,
            "workspace": "/parent/ws",
            "cwd_provider": lambda: "/parent/ws",
        },
    )
    assert "summary:read PROJECT.md" in result
    assert recorded, "sub-agent context was never built"
    assert recorded[0]["workspace"] == "/parent/ws"


def test_subagent_context_carries_workspace_keys() -> None:
    from phoson_cli.tools.subagent import _subagent_context

    ctx = _subagent_context(
        safe_mode=True,
        bash_confirmation=object(),
        plugin_ui=None,
        workspace="/ws",
        cwd_provider=lambda: "/ws",
    )
    assert ctx.extra["workspace"] == "/ws"
    assert ctx.extra["cwd_provider"]() == "/ws"
    # Absent values are not injected (keeps the one-shot context lean).
    ctx2 = _subagent_context(safe_mode=False, bash_confirmation=None, plugin_ui=None)
    assert "workspace" not in ctx2.extra
    assert "cwd_provider" not in ctx2.extra


def test_agent_tool_schema_hides_workspace_injection() -> None:
    """Injected plumbing must never leak into the model-facing schema."""
    for tool_obj in (agent, agents):
        properties = tool_obj.parameters.get("properties", {})
        assert "workspace" not in properties
        assert "cwd_provider" not in properties
