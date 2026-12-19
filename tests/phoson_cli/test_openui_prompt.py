"""OpenUI guidance in the desktop system prompt (catalog sent by the client)."""

from phoson_cli.session_utils import (
    OPENUI_CATALOG_MAX_CHARS,
    build_system_prompt,
    openui_prompt_block,
    normalize_openui_catalog,
)

CATALOG = "- `Stat(label: string, value: string | number)` — KPI tile."


def test_desktop_prompt_uses_the_client_catalog() -> None:
    prompt = build_system_prompt([], surface="desktop", openui_catalog=CATALOG)
    assert "# Visual responses (Phoson Desktop)" in prompt
    assert CATALOG in prompt
    # The built-in list is replaced, not appended: no stale components.
    assert "`Progress(label, percent, detail)`" not in prompt


def test_desktop_prompt_falls_back_without_a_catalog() -> None:
    prompt = build_system_prompt([], surface="desktop")
    assert "# Visual responses (Phoson Desktop)" in prompt
    assert "`Table(columns, rows)`" in prompt


def test_cli_prompt_never_mentions_openui() -> None:
    prompt = build_system_prompt([], surface="cli", openui_catalog=CATALOG)
    assert "Visual responses" not in prompt
    assert CATALOG not in prompt


def test_catalog_is_validated() -> None:
    assert normalize_openui_catalog(f"  {CATALOG}\n") == CATALOG
    assert normalize_openui_catalog(None) is None
    assert normalize_openui_catalog(123) is None
    assert normalize_openui_catalog("   ") is None
    assert normalize_openui_catalog("x" * (OPENUI_CATALOG_MAX_CHARS + 1)) is None


def test_invalid_catalog_falls_back_to_builtin_list() -> None:
    block = openui_prompt_block("x" * (OPENUI_CATALOG_MAX_CHARS + 1))
    assert "`KeyValue(items)`" in block
