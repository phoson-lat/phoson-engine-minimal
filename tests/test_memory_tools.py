from pathlib import Path

import pytest

from phoson_agent.memory_tools import memory_tools


def test_memory_tools_scopes_and_crud(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tools = {item.name: item for item in memory_tools()}
    workspace = str(tmp_path / "workspace")
    Path(workspace).mkdir()

    assert tools["memory_list"].handler({}, {"workspace": workspace}) == {"names": []}
    other_workspace = tmp_path / "other"
    other_workspace.mkdir()
    tools["memory_write"].handler(
        {"name": "note", "content": "other project"},
        {"workspace": str(other_workspace)},
    )
    assert tools["memory_list"].handler({}, {"workspace": workspace}) == {"names": []}
    tools["memory_write"].handler(
        {"name": "note", "content": "remember this"}, {"workspace": workspace}
    )
    assert (
        tools["memory_read"].handler(
            {"name": "note"}, {"workspace": str(other_workspace)}
        )
        == "other project\n"
    )
    assert (
        tools["memory_read"].handler({"name": "note"}, {"workspace": workspace})
        == "remember this\n"
    )
    assert tools["memory_list"].handler({}, {"workspace": workspace}) == {
        "names": ["note"]
    }
    assert (
        tools["memory_read"].handler(
            {"name": "note", "scope": "global"}, {"workspace": workspace}
        )
        == "Memory not found."
    )
    tools["memory_delete"].handler({"name": "note"}, {"workspace": workspace})
    assert tools["memory_list"].handler({}, {"workspace": workspace}) == {"names": []}


def test_memory_rejects_secrets_and_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tools = {item.name: item for item in memory_tools()}
    with pytest.raises(ValueError):
        tools["memory_write"].handler(
            {"name": "x", "content": "api_key=abc"}, {"workspace": str(tmp_path)}
        )
    with pytest.raises(ValueError):
        tools["memory_read"].handler(
            {"name": "../escape"}, {"workspace": str(tmp_path)}
        )


def test_provider_wins_over_stale_workspace_snapshot(tmp_path, monkeypatch):
    """#memory-fix: loaded/moved sessions swap the tree without rebuilding,
    so the workspace snapshot can be stale; the live provider must win."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    tools = {item.name: item for item in memory_tools()}
    stale = tmp_path / "stale"
    stale.mkdir()
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    tools["memory_write"].handler(
        {"name": "note", "content": "from the fresh session"},
        {"workspace": str(stale), "cwd_provider": lambda: str(fresh)},
    )
    # The provider wins: the note landed in the fresh project, not the stale one.
    assert tools["memory_list"].handler(
        {}, {"workspace": str(stale), "cwd_provider": lambda: str(fresh)}
    ) == {"names": ["note"]}
    assert (
        tools["memory_read"].handler(
            {"name": "note"},
            {"workspace": str(stale), "cwd_provider": lambda: str(fresh)},
        )
        == "from the fresh session\n"
    )
    # With no provider the stale snapshot is all there is — and it is empty.
    assert tools["memory_list"].handler({}, {"workspace": str(stale)}) == {"names": []}
    assert (
        tools["memory_read"].handler({"name": "note"}, {"workspace": str(stale)})
        == "Memory not found."
    )


def test_broken_provider_falls_back_to_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    tools = {item.name: item for item in memory_tools()}
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def _boom():
        raise RuntimeError("provider exploded")

    tools["memory_write"].handler(
        {"name": "note", "content": "fallback works"},
        {"workspace": str(workspace), "cwd_provider": _boom},
    )
    assert tools["memory_list"].handler({}, {"workspace": str(workspace)}) == {
        "names": ["note"]
    }


def test_corrupt_memory_reads_as_message_not_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tools = {item.name: item for item in memory_tools()}
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tools["memory_write"].handler(
        {"name": "note", "content": "fine"}, {"workspace": str(workspace)}
    )
    from phoson_cli import memory as memory_api

    path = memory_api.memory_dir("project", project=workspace) / "note.md"
    path.write_bytes(b"\xff\xfe not utf-8")
    result = tools["memory_read"].handler(
        {"name": "note"}, {"workspace": str(workspace)}
    )
    assert "not valid UTF-8" in result


def test_windows_reserved_and_illegal_names_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tools = {item.name: item for item in memory_tools()}
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for bad in ("CON", "aux", "nul.md", "notes:v1", "a*b", "line\nbreak", "com1"):
        with pytest.raises(ValueError):
            tools["memory_write"].handler(
                {"name": bad, "content": "x"}, {"workspace": str(workspace)}
            )
    tools["memory_write"].handler(
        {"name": "normal note", "content": "ok"}, {"workspace": str(workspace)}
    )
    assert tools["memory_list"].handler({}, {"workspace": str(workspace)}) == {
        "names": ["normal note"]
    }
