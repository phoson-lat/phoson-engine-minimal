"""Request options shared by the interactive loop and one-shot mode.

One-shot (``-p``, what benchmarks run) used to build its ``ModelConfig``
without the configured reasoning effort or thinking replay, so it ran with
different settings than an interactive session. Both now take them, plus
the ``max_output_tokens`` cap, from :func:`model_request_options`.
"""

from pathlib import Path

import pytest

from phoson_cli.config import PhosonConfig, PhosonConfigError, load_config
from phoson_llm.schemas import ModelConfig
from phoson_cli.session_utils import model_request_options


def _home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".phoson").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "PHOSON_MAX_OUTPUT_TOKENS",
        "PHOSON_REASONING_EFFORT",
        "PHOSON_PRESERVE_THINKING",
    ):
        monkeypatch.delenv(var, raising=False)
    return home


def test_options_carry_effort_thinking_and_cap() -> None:
    config = PhosonConfig(
        reasoning_effort="high", preserve_thinking=True, max_output_tokens=65536
    )
    assert model_request_options(config) == {
        "reasoning_effort": "high",
        "preserve_thinking": True,
        "max_tokens": 65536,
    }


def test_defaults_leave_the_library_defaults() -> None:
    options = model_request_options(PhosonConfig())
    assert options == {"reasoning_effort": None, "preserve_thinking": None}
    # No max_tokens key: ModelConfig keeps its own default.
    assert (
        ModelConfig(model="m", **options).max_tokens
        == ModelConfig(model="m").max_tokens
    )


def test_unknown_effort_is_dropped() -> None:
    options = model_request_options(PhosonConfig(reasoning_effort="turbo"))
    assert options["reasoning_effort"] is None


def test_max_output_tokens_from_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("PHOSON_MAX_OUTPUT_TOKENS", "65536")
    assert load_config().max_output_tokens == 65536


def test_max_output_tokens_from_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = _home(monkeypatch, tmp_path)
    (home / ".phoson" / "config.toml").write_text(
        "[defaults]\nmax_output_tokens = 49152\n", encoding="utf-8"
    )
    assert load_config().max_output_tokens == 49152


def test_negative_max_output_tokens_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("PHOSON_MAX_OUTPUT_TOKENS", "-1")
    with pytest.raises(PhosonConfigError, match="max_output_tokens"):
        load_config()


def test_autonomous_prompt_adds_finish_checklist(tmp_path):
    from phoson_cli.session_utils import build_system_prompt

    base = build_system_prompt(["bash"], project=tmp_path, env_block="")
    auto = build_system_prompt(
        ["bash"], project=tmp_path, env_block="", autonomous=True
    )
    assert "# Working autonomously" not in base
    assert auto.startswith(base)
    assert "# Working autonomously" in auto
    assert "symlinks" in auto


def test_output_cap_is_not_applied_for_chatgpt():
    from types import SimpleNamespace

    from phoson_cli.session_utils import model_request_options

    config = SimpleNamespace(provider="chatgpt", max_output_tokens=65536)
    assert "max_tokens" not in model_request_options(config)
    config.provider = "vllm"
    assert model_request_options(config)["max_tokens"] == 65536
