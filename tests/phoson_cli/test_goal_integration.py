"""``/goal`` through the real SessionController wake loop (no LLM)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from phoson_cli.goals import PACE_SECONDS
from phoson_cli.config import PhosonConfig
from phoson_agent.models import AgentDoneEvent, AgentStartEvent
from phoson_cli.controller import SessionController
from tests.phoson_cli.test_monitor_integration import (
    FakeSink,
    _done_event,
    _poll_until,
    _content_text,
)


def _controller(tmp_path) -> tuple[SessionController, FakeSink]:
    sink = FakeSink()
    config = PhosonConfig(provider="ollama", model="m", sessions_dir=tmp_path)
    with patch(
        "phoson_cli.controller.build_chat",
        return_value=MagicMock(aclose=AsyncMock()),
    ):
        return SessionController(config, sink), sink


@pytest.mark.asyncio
async def test_goal_drives_turns_until_reviewer_approves(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("phoson_cli.goals.PACE_SECONDS", 0.0)
    controller, sink = _controller(tmp_path)
    prompts: list[str] = []
    answers = iter(["step one", "GOAL_COMPLETE: all done", "GOAL_COMPLETE: fixed"])
    reviews = iter(["not yet\nVERDICT: REJECTED", "good\nVERDICT: APPROVED"])

    async def stream(path, config):
        prompts.append(_content_text(path[-1]))
        yield AgentStartEvent(model="m", message_count=1, max_iterations=5)
        yield _done_event(next(answers))

    async def reviewer(prompt: str) -> str:
        return next(reviews)

    controller.engine.stream = stream
    controller.goals.reviewer = reviewer
    controller._wake_poll_seconds = 0.02
    goal = controller.goals.create(
        "make the thing", controller.tree.session_id, str(tmp_path)
    )
    controller.start_monitor_wake_loop()
    try:
        await _poll_until(lambda: goal.status == "achieved", timeout=10)
    finally:
        await controller.shutdown()

    assert goal.turns == 3 and goal.rejections == 1
    assert "make the thing" in prompts[0] and "GOAL_COMPLETE:" in prompts[0]
    assert "step one" not in prompts[0]
    assert "rejected" in prompts[2] and "not yet" in prompts[2]
    # The turns rendered like normal ones, and the status was surfaced.
    assert any("[GOAL]" in text for text, _ in sink.user_messages)
    assert any("achieved" in msg for _, msg in sink.notifications)
    assert not any("waking the agent" in msg for _, msg in sink.notifications)
    assert PACE_SECONDS > 0  # the real default still paces turns


@pytest.mark.asyncio
async def test_goal_pauses_when_turn_is_cancelled(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("phoson_cli.goals.PACE_SECONDS", 0.0)
    controller, _sink = _controller(tmp_path)

    async def stream(path, config):
        yield AgentStartEvent(model="m", message_count=1, max_iterations=5)
        await asyncio.sleep(30)
        yield AgentDoneEvent(result=None)  # never reached

    controller.engine.stream = stream
    controller._wake_poll_seconds = 0.02
    goal = controller.goals.create("g", controller.tree.session_id, str(tmp_path))
    controller.start_monitor_wake_loop()
    try:
        await _poll_until(lambda: controller.is_running, timeout=5)
        controller.cancel_current()
        await _poll_until(lambda: goal.status == "paused", timeout=5)
    finally:
        await controller.shutdown()
    assert "interrupted" in goal.note


@pytest.mark.asyncio
async def test_goal_command_works_through_session_frontend(tmp_path) -> None:
    """The TUI hands the command handler a ``SessionFrontend`` (regression)."""
    from types import SimpleNamespace

    from phoson_cli.commands import CommandHandler, parse_command
    from phoson_cli.session_frontend import SessionFrontend

    controller, _sink = _controller(tmp_path)
    frontend = SessionFrontend.__new__(SessionFrontend)
    frontend._controller = controller
    printed: list[str] = []
    host = SimpleNamespace(
        print_info=printed.append,
        print_error=printed.append,
    )
    handler = CommandHandler(frontend, host=host)  # type: ignore[arg-type]

    assert await handler.handle(parse_command("/goal write the report --turns 3"))
    goal = controller.goals.active(controller.tree.session_id)
    assert goal is not None and goal.max_turns == 3
    assert any("started" in line for line in printed)

    assert await handler.handle(parse_command("/goal status"))
    assert await handler.handle(parse_command("/goal stop"))
    assert goal.status == "stopped"
