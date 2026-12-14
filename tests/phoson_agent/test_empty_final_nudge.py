"""A turn with no tool call and nothing usable is not taken as the answer.

Reasoning models sometimes spend the whole output budget thinking: the turn
is cut at ``max_tokens`` with no text and no tool call, or ends with empty
text. Taking it as the final answer ended benchmark tasks mid-work, so the
engine keeps that turn in the history, asks the model to continue, and only
gives up after ``max_empty_final_retries`` nudges in a row (the count resets
when the model calls a tool again) or on the last iteration.
"""

import pytest

from phoson_agent.agent import EMPTY_NUDGE, TRUNCATED_NUDGE, AgentEngine
from phoson_llm.schemas import (
    Message,
    ModelConfig,
    LLMDoneEvent,
    LLMStartEvent,
    ToolCallEvent,
)
from phoson_agent.models import AgentTool
from phoson_llm.chats.base import BaseLLMChat

#: Script entry for a turn that calls the ``noop`` tool.
_TOOL = "tool"


class _ScriptedChat(BaseLLMChat):
    """Replays one turn per call (a done event or ``_TOOL``); repeats the last."""

    def __init__(self, turns: list) -> None:
        self.turns = turns
        self.calls: list[list[Message]] = []

    async def stream(self, messages, config, tools=None):
        self.calls.append(list(messages))
        yield LLMStartEvent(model=config.model, message_count=len(messages))
        turn = self.turns[min(len(self.calls), len(self.turns)) - 1]
        if turn == _TOOL:
            yield ToolCallEvent(
                index=0,
                tool_call_id=f"call_{len(self.calls)}",
                tool_name="noop",
                args={},
            )
            yield LLMDoneEvent(content="", has_tool_calls=True)
        else:
            yield turn


_NOOP = AgentTool(
    name="noop",
    description="Does nothing.",
    parameters={"type": "object", "properties": {}},
    handler=lambda args, context=None: "ok",
)


_CUT = LLMDoneEvent(content="", has_tool_calls=False, stop_reason="max_tokens")
_EMPTY = LLMDoneEvent(content="  ", has_tool_calls=False, stop_reason="end_turn")
_DONE = LLMDoneEvent(content="done", has_tool_calls=False, stop_reason="end_turn")


async def _run(chat: _ScriptedChat, **engine_kwargs):
    engine = AgentEngine(chat=chat, tools=[_NOOP], **engine_kwargs)
    return await engine.run(
        messages=[Message(role="user", content="task")],
        config=ModelConfig(model="fake", max_tokens=8),
    )


def _user_texts(messages: list[Message]) -> list[str]:
    return [m.content for m in messages if m.role == "user"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "nudge"), [(_CUT, TRUNCATED_NUDGE), (_EMPTY, EMPTY_NUDGE)]
)
async def test_unusable_turn_is_nudged_then_answered(first, nudge) -> None:
    chat = _ScriptedChat([first, _DONE])
    result = await _run(chat)

    assert result.final_content == "done"
    assert result.truncated is False
    assert len(chat.calls) == 2
    # The nudge follows; a cut turn stays in the history, while an empty
    # one is dropped (Gemini rejects a model turn with no parts).
    second = chat.calls[1]
    assert second[-1].content == nudge
    assert all(m.role != "assistant" for m in second)
    assert _user_texts(second) == ["task", nudge]


@pytest.mark.asyncio
async def test_nudges_are_capped() -> None:
    chat = _ScriptedChat([_EMPTY])
    result = await _run(chat, max_iterations=10, max_empty_final_retries=2)

    assert len(chat.calls) == 3
    assert result.final_content.strip() == ""


@pytest.mark.asyncio
async def test_zero_retries_keeps_the_old_behaviour() -> None:
    chat = _ScriptedChat([_CUT, _DONE])
    result = await _run(chat, max_empty_final_retries=0)

    assert len(chat.calls) == 1
    assert result.truncated is True


@pytest.mark.asyncio
async def test_last_iteration_is_never_spent_on_a_nudge() -> None:
    chat = _ScriptedChat([_CUT, _CUT, _DONE])
    result = await _run(chat, max_iterations=2)

    # One nudge, then the cut turn on the last iteration is returned as is
    # instead of ending in a max_iterations error.
    assert len(chat.calls) == 2
    assert result.truncated is True


@pytest.mark.asyncio
async def test_a_real_answer_is_not_nudged() -> None:
    chat = _ScriptedChat([_DONE])
    result = await _run(chat)

    assert len(chat.calls) == 1
    assert result.final_content == "done"


@pytest.mark.asyncio
async def test_count_resets_after_the_model_works_again() -> None:
    # Two stalls, a tool call, two more stalls, then the answer: with a cap
    # of 2 *consecutive* nudges every stall is nudged and the answer lands.
    chat = _ScriptedChat([_EMPTY, _EMPTY, _TOOL, _CUT, _EMPTY, _DONE])
    result = await _run(chat, max_iterations=20, max_empty_final_retries=2)

    assert len(chat.calls) == 6
    assert result.final_content == "done"


@pytest.mark.asyncio
async def test_consecutive_stalls_still_hit_the_cap() -> None:
    chat = _ScriptedChat([_TOOL, _EMPTY, _EMPTY, _EMPTY, _DONE])
    result = await _run(chat, max_iterations=20, max_empty_final_retries=2)

    # Tool turn, then 2 nudged stalls; the third stall is the answer.
    assert len(chat.calls) == 4
    assert result.final_content.strip() == ""


_CUT_TEXT = LLMDoneEvent(
    content="The result is ", has_tool_calls=False, stop_reason="max_tokens"
)


@pytest.mark.asyncio
async def test_cut_turn_with_text_stays_in_history() -> None:
    chat = _ScriptedChat([_CUT_TEXT, _DONE])
    result = await _run(chat)

    assert result.final_content == "done"
    second = chat.calls[1]
    assert second[-2].role == "assistant"
    assert second[-1].content == TRUNCATED_NUDGE
    # The nudge asks for the whole answer, since it replaces the cut one.
    assert "complete final answer again" in TRUNCATED_NUDGE


@pytest.mark.asyncio
async def test_cut_answer_is_returned_when_budget_runs_out() -> None:
    # Turn 1 is cut with text and nudged; turn 2 runs a tool and uses the
    # last iteration. The cut answer comes back instead of an error.
    chat = _ScriptedChat([_CUT_TEXT, _TOOL])
    result = await _run(chat, max_iterations=2)

    assert result.final_content == "The result is "
    assert result.truncated is True


@pytest.mark.asyncio
async def test_later_answer_replaces_the_cut_fallback() -> None:
    chat = _ScriptedChat([_CUT_TEXT, _TOOL, _DONE])
    result = await _run(chat, max_iterations=5)

    assert result.final_content == "done"
    assert result.truncated is False


def test_nudges_are_not_genuine_user_turns() -> None:
    from phoson_agent.agent import is_continue_nudge
    from phoson_agent.intent_guard import build_guard_context

    nudges = [Message(role="user", content=n) for n in (TRUNCATED_NUDGE, EMPTY_NUDGE)]
    assert all(is_continue_nudge(m) for m in nudges)
    assert not is_continue_nudge(Message(role="user", content="fix the bug"))
    guard = build_guard_context([Message(role="user", content="task"), *nudges])
    assert [m.content for m in guard] == ["task"]


def test_code_mode_keeps_its_positional_slot() -> None:
    from dataclasses import fields

    names = [f.name for f in fields(AgentEngine) if f.init]
    assert names.index("code_mode") == names.index("stream_retry_delay") + 1
    assert names[-1] == "max_empty_final_retries"


@pytest.mark.asyncio
async def test_blank_last_turn_keeps_the_cut_answer() -> None:
    # Turn 1 is cut with text and nudged; turn 2 is the last iteration and
    # comes back blank, so it is not nudged: the cut answer is returned.
    chat = _ScriptedChat([_CUT_TEXT, _EMPTY])
    result = await _run(chat, max_iterations=2)

    assert result.final_content == "The result is "
    assert result.truncated is True


def test_nudge_merged_with_task_results_is_still_a_nudge() -> None:
    from phoson_agent.agent import is_continue_nudge
    from phoson_llm.schemas import TextBlock

    merged = Message(
        role="user",
        content=[
            TextBlock(text=EMPTY_NUDGE),
            TextBlock(text="<background-task-results>...</background-task-results>"),
        ],
    )
    assert is_continue_nudge(merged)
    typed = Message(role="user", content=[TextBlock(text="fix the bug")])
    assert not is_continue_nudge(typed)


@pytest.mark.asyncio
async def test_blank_ending_after_textless_cut_is_truncated() -> None:
    # Turn 1 is cut with no text (nudged, nothing saved); turn 2 is the last
    # iteration and blank. The run was cut, so it must not read as complete.
    chat = _ScriptedChat([_CUT, _EMPTY])
    result = await _run(chat, max_iterations=2)

    assert not result.final_content.strip()
    assert result.truncated is True
