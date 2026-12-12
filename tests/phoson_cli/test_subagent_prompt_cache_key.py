"""Sub-agents send a per-run ``session_id`` (the providers' prompt-cache key).

Without one, ChatGPT gets no ``prompt_cache_key`` / ``session-id`` and a
sub-agent's tool loop cannot stay on a warm cache. Each run gets its own key:
parallel sub-agents must not share one.
"""

import pytest

from phoson_llm.schemas import ModelConfig, LLMDoneEvent
from phoson_llm.chats.base import BaseLLMChat
from phoson_cli.tools.subagent import agent, agents


class _RecordingChat(BaseLLMChat):
    """Records every ``ModelConfig.session_id`` streamed through it.

    The engine streams to a ``copy.copy`` of this chat (``_clone_chat``),
    which shares the mutable list, so the original sees every call.
    """

    def __init__(self) -> None:
        self.session_ids: list[str | None] = []

    async def stream(self, messages, config: ModelConfig, tools=None):
        self.session_ids.append(config.session_id)
        yield LLMDoneEvent(content="done", has_tool_calls=False)


class _ProbeTool:
    name = "read_file"
    description = "read a file"
    parameters = {"type": "object", "properties": {"path": {"type": "string"}}}

    async def handler(self, args, context=None):
        return "ok"


def _ctx(chat: _RecordingChat) -> dict:
    return {
        "chat": chat,
        "available_tools": {"read_file": _ProbeTool()},
        "default_model": "m",
        "max_iterations": 2,
        "safe_mode": False,
        "subagent_timeout_seconds": 30.0,
    }


@pytest.mark.asyncio
async def test_agent_sends_a_session_id(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    chat = _RecordingChat()

    await agent.handler({"task": "do it"}, _ctx(chat))

    assert chat.session_ids
    assert all(sid and sid.startswith("subagent-") for sid in chat.session_ids)


@pytest.mark.asyncio
async def test_each_agent_run_gets_its_own_session_id(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    chat = _RecordingChat()

    await agent.handler({"task": "one"}, _ctx(chat))
    await agent.handler({"task": "two"}, _ctx(chat))

    assert len(set(chat.session_ids)) == 2


@pytest.mark.asyncio
async def test_parallel_agents_get_distinct_session_ids(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    chat = _RecordingChat()

    await agents.handler({"tasks": ["a", "b", "c"]}, _ctx(chat))

    assert len(chat.session_ids) == 3
    assert all(sid and sid.startswith("subagent-") for sid in chat.session_ids)
    assert len(set(chat.session_ids)) == 3
