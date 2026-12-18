"""Generation speed (`tok/s`) published by the bridge sink.

Same math as the CLI's done line: output tokens over the time of the LLM steps
(slow tools do not drag the rate down).

1. With usage reported by every LLM step: a real figure, unmarked.
2. With a step that reports no tokens: nothing (partial usage would mislead).
3. No usage and a single LLM step: an estimate marked `estimated=True`.
4. No usage and several steps: nothing (the producing step is ambiguous).
5. Tool steps do not count, and a turn without LLM steps publishes no figure.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from phoson_bridge.sink import _turn_speed


@dataclass
class _Step:
    kind: str
    duration_ms: int
    output: int | None = None

    @property
    def usage(self) -> SimpleNamespace | None:
        return SimpleNamespace(output=self.output) if self.output is not None else None


def _result(steps: list[_Step], final_content: str = "") -> SimpleNamespace:
    return SimpleNamespace(steps=steps, final_content=final_content)


def test_real_rate_over_llm_steps() -> None:
    speed = _turn_speed(
        _result([_Step("llm", 1000, 60), _Step("tool", 9000), _Step("llm", 1000, 40)])
    )
    assert speed["estimated"] is False
    assert abs(speed["tokensPerSecond"] - 50.0) < 1e-6


def test_partial_usage_is_not_reported() -> None:
    speed = _turn_speed(_result([_Step("llm", 1000, 60), _Step("llm", 1000, None)]))
    assert speed["tokensPerSecond"] is None


def test_single_step_estimate_is_marked() -> None:
    speed = _turn_speed(_result([_Step("llm", 1000, None)], final_content="x" * 400))
    assert speed["estimated"] is True
    assert abs(speed["tokensPerSecond"] - 100.0) < 1e-6


def test_multi_step_without_usage_is_not_estimated() -> None:
    speed = _turn_speed(
        _result(
            [_Step("llm", 1000, None), _Step("llm", 1000, None)], final_content="x" * 400
        )
    )
    assert speed["tokensPerSecond"] is None


def test_turn_without_llm_steps() -> None:
    assert _turn_speed(_result([_Step("tool", 500)]))["tokensPerSecond"] is None
