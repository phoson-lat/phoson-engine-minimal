"""BudgetNoticeMiddleware: warn the model before a run hits its limits."""

import pytest

from phoson_agent import BudgetNoticeMiddleware
from phoson_llm.schemas import Message, ModelConfig, ToolCallEvent
from phoson_agent.models import AgentStartEvent

CALL = ToolCallEvent(tool_call_id="c1", tool_name="bash", args={"command": "ls"})
CFG = ModelConfig(model="m")


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def _start(mw: BudgetNoticeMiddleware) -> None:
    await mw.on_agent_event(AgentStartEvent())


async def _step(mw: BudgetNoticeMiddleware) -> str:
    """One LLM call then one tool result; returns the (maybe noted) result."""
    await mw.on_before_llm([Message(role="user", content="x")], CFG)
    return await mw.on_after_tool(CALL, "ok", False)


@pytest.mark.asyncio
async def test_notes_each_step_threshold_once():
    mw = BudgetNoticeMiddleware(max_iterations=20)
    await _start(mw)
    results = [await _step(mw) for _ in range(20)]
    noted = [i + 1 for i, r in enumerate(results) if "[budget]" in r]
    # 75% of 20 = step 15, 90% = step 18.
    assert noted == [15, 18]
    assert "Start wrapping up" in results[14]
    assert "give your final answer now" in results[17]
    assert results[14].startswith("ok\n\n[budget] ")


@pytest.mark.asyncio
async def test_time_budget_triggers_notice():
    clock = _Clock()
    mw = BudgetNoticeMiddleware(max_iterations=200, run_budget_seconds=600, clock=clock)
    await _start(mw)
    assert "[budget]" not in await _step(mw)
    clock.now = 460  # 77% of the time, 1% of the steps
    noted = await _step(mw)
    assert "[budget]" in noted and "8 of 10 minutes used" in noted


@pytest.mark.asyncio
async def test_jump_past_both_thresholds_gives_one_final_notice():
    clock = _Clock()
    mw = BudgetNoticeMiddleware(max_iterations=200, run_budget_seconds=100, clock=clock)
    await _start(mw)
    clock.now = 95
    first = await _step(mw)
    assert first.count("[budget]") == 1 and "final answer now" in first
    assert "[budget]" not in await _step(mw)


@pytest.mark.asyncio
async def test_zero_budget_disables_time_check():
    clock = _Clock()
    mw = BudgetNoticeMiddleware(max_iterations=200, run_budget_seconds=0, clock=clock)
    await _start(mw)
    clock.now = 10_000
    assert "[budget]" not in await _step(mw)


@pytest.mark.asyncio
async def test_new_run_resets_state():
    mw = BudgetNoticeMiddleware(max_iterations=4)
    await _start(mw)
    assert ["[budget]" in await _step(mw) for _ in range(4)] == [
        False,
        False,
        True,
        True,
    ]
    await _start(mw)
    assert "[budget]" not in await _step(mw)


@pytest.mark.asyncio
async def test_messages_pass_through_untouched():
    mw = BudgetNoticeMiddleware(max_iterations=10)
    msgs = [Message(role="user", content="x")]
    assert await mw.on_before_llm(msgs, CFG) is msgs


@pytest.mark.parametrize(
    "kwargs",
    [{"max_iterations": 0}, {"max_iterations": 5, "thresholds": (1.2,)}],
)
def test_rejects_bad_arguments(kwargs):
    with pytest.raises(ValueError):
        BudgetNoticeMiddleware(**kwargs)


def test_subagents_do_not_inherit_the_budget_notice():
    from phoson_cli.tools.subagent import _child_middlewares

    notice = BudgetNoticeMiddleware(max_iterations=10)
    other = object()
    assert _child_middlewares([other, notice]) == [other]
    assert _child_middlewares(None) == []
