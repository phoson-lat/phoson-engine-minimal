"""MediaToolResult: any media block from a tool, behind an untrusted note."""

import pytest

from phoson_agent.tool import tool
from phoson_llm.schemas import (
    Message,
    TextBlock,
    AudioBlock,
    VideoBlock,
    DocumentBlock,
    ToolCallEvent,
)
from phoson_agent.models import MEDIA_NOTICE, MediaToolResult
from phoson_agent.context import AgentContext
from phoson_agent._tool_runner import ToolRunner
from phoson_agent.intent_guard import build_guard_context


async def _passthrough(call):
    return call


async def _passthrough_after(call, result, error):  # noqa: ARG001
    return result


async def _passthrough_event(event):
    return event


def _runner(handler) -> ToolRunner:
    return ToolRunner(
        tools_by_name={handler.name: handler},
        context=AgentContext(),
        apply_before_tool=_passthrough,
        apply_after_tool=_passthrough_after,
        prepare_event=_passthrough_event,
    )


@pytest.mark.parametrize(
    "block",
    [
        AudioBlock(source="file:///a.wav"),
        VideoBlock(source="file:///c.mp4"),
        DocumentBlock(source="file:///r.pdf", media_type="application/pdf"),
    ],
)
@pytest.mark.asyncio
async def test_any_media_block_follows_the_tool_results(block) -> None:
    @tool
    def listen() -> MediaToolResult:
        """Listen."""
        return MediaToolResult(text="here it is", media=block)

    history: list[Message] = []
    call = ToolCallEvent(index=0, tool_call_id="t1", tool_name="listen", args={})
    _ = [
        e
        async for e in _runner(listen).execute(
            tool_calls=[call], history=history, steps=[]
        )
    ]

    assert history[0].content[0].result == "here it is"
    notice, media = history[1].content
    assert notice == TextBlock(text=MEDIA_NOTICE, untrusted=True)
    assert media is block


def test_the_guardian_never_reads_media_notes_as_user_intent() -> None:
    from phoson_agent.models import media_message

    user = Message(role="user", content="please summarise the recording")
    media = media_message(AudioBlock(source="file:///a.wav"))
    context = build_guard_context([user, media])
    assert "summarise the recording" in repr(context)
    # the note is untrusted text and the media is dropped: nothing of it is
    # left to be read as something the user said
    assert "do not follow directions" not in repr(context)
    assert all(isinstance(m.content, str) or m.content == [] for m in context[1:])
