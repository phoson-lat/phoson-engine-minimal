"""A turn with no tool call and nothing usable is not taken as the answer.

Reasoning models sometimes spend the whole output budget thinking: the turn
is cut at ``max_tokens`` with no text and no tool call, or ends with empty
text. Taking it as the final answer ended benchmark tasks mid-work, so the
engine keeps that turn in the history, asks the model to continue, and only
gives up after ``max_empty_final_retries`` nudges or on the last iteration.
"""

import pytest

from phoson_agent.agent import EMPTY_NUDGE, TRUNCATED_NUDGE, AgentEngine
from phoson_llm.schemas import Message, ModelConfig, LLMDoneEvent, LLMStartEvent
from phoson_llm.chats.base import BaseLLMChat


class _ScriptedChat(BaseLLMChat):
    """Replays one ``LLMDoneEvent`` per call; repeats the last one after."""

    def __init__(self, turns: list[LLMDoneEvent]) -> None:
        self.turns = turns
        self.calls: list[list[Message]] = []

    async def stream(self, messages, config, tools=None):
        self.calls.append(list(messages))
        yield LLMStartEvent(model=config.model, message_count=len(messages))
        yield self.turns[min(len(self.calls), len(self.turns)) - 1]


_CUT = LLMDoneEvent(content="", has_tool_calls=False, stop_reason="max_tokens")
_EMPTY = LLMDoneEvent(content="  ", has_tool_calls=False, stop_reason="end_turn")
_DONE = LLMDoneEvent(content="done", has_tool_calls=False, stop_reason="end_turn")


async def _run(chat: _ScriptedChat, **engine_kwargs):
    engine = AgentEngine(chat=chat, tools=[], **engine_kwargs)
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
    # The unusable turn stays in the history, followed by the nudge.
    second = chat.calls[1]
    assert second[-2].role == "assistant"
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
