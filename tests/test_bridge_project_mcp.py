import json
from types import SimpleNamespace

import pytest

from phoson_bridge.server import Bridge


@pytest.fixture
def server(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    config = workspace / ".phoson" / "mcps.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "sample": {
                        "command": "run",
                        "args": ["one"],
                        "env": {"TOKEN": "secret-value"},
                        "url": "https://user:password@example.test/mcp?key=private",
                    }
                }
            }
        )
    )
    trust = tmp_path / "trusted-project-mcps.json"
    monkeypatch.setattr(
        "phoson_plugin_mcp._plugin._project_mcp_trust_path", lambda: trust
    )
    monkeypatch.setattr(
        "phoson_bridge.server.load_config",
        lambda: SimpleNamespace(mcp_config_file=str(tmp_path / "global.json")),
    )
    monkeypatch.setattr(
        "phoson_bridge.server.load_config",
        lambda: SimpleNamespace(mcp_config_file=str(tmp_path / "global.json")),
    )
    instance = object.__new__(Bridge)
    return instance, workspace


@pytest.mark.asyncio
async def test_get_and_approve_project_mcp(server):
    instance, workspace = server
    result = await instance._mcp_project_get({"workspace": str(workspace)})
    entry = result["mcps"][0]
    assert entry["name"] == "sample" and entry["approved"] is False
    rendered = json.dumps(result)
    assert (
        "secret-value" not in rendered
        and "password" not in rendered
        and "private" not in rendered
    )
    assert entry["envKeys"] == ["TOKEN"]
    assert entry["url"] == "https://example.test/mcp?[redacted]"
    assert (
        await instance._mcp_project_approve(
            {"workspace": str(workspace), "name": "sample", "hash": entry["hash"]}
        )
    )["ok"]
    assert (await instance._mcp_project_get({"workspace": str(workspace)}))["mcps"][0][
        "approved"
    ] is True


@pytest.mark.asyncio
async def test_stale_hash_cannot_approve(server, tmp_path):
    instance, workspace = server
    config = workspace / ".phoson" / "mcps.json"
    entry = (await instance._mcp_project_get({"workspace": str(workspace)}))["mcps"][0]
    config.write_text(json.dumps({"mcpServers": {"sample": {"command": "changed"}}}))
    with pytest.raises(ValueError, match="cambió"):
        await instance._mcp_project_approve(
            {"workspace": str(workspace), "name": "sample", "hash": entry["hash"]}
        )


@pytest.mark.asyncio
async def test_revoke_project_mcp(server):
    instance, workspace = server
    entry = (await instance._mcp_project_get({"workspace": str(workspace)}))["mcps"][0]
    params = {"workspace": str(workspace), "name": "sample", "hash": entry["hash"]}
    await instance._mcp_project_approve(params)
    await instance._mcp_project_revoke(params)
    assert (await instance._mcp_project_get({"workspace": str(workspace)}))["mcps"][0][
        "approved"
    ] is False


# ── mcp.project.save / mcp.project.remove (alta y borrado desde la UI) ──────


@pytest.mark.asyncio
async def test_project_save_creates_unapproved_server(server):
    instance, workspace = server
    result = await instance._mcp_project_save(
        {
            "workspace": str(workspace),
            "name": "nuevo",
            "server": {
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "pkg"],
                "enabled": True,
            },
        }
    )
    assert result["ok"] is True
    by_name = {m["name"]: m for m in result["mcps"]}
    assert "nuevo" in by_name and "sample" in by_name  # conserva los existentes
    entry = by_name["nuevo"]
    assert entry["approved"] is False  # nace sin aprobar
    assert entry["command"] == "npx"
    assert entry["args"] == ["-y", "pkg"]
    # Queda escrito en el .phoson/mcps.json del proyecto.
    on_disk = json.loads((workspace / ".phoson" / "mcps.json").read_text())
    assert on_disk["mcpServers"]["nuevo"]["command"] == "npx"


@pytest.mark.asyncio
async def test_project_save_never_returns_secrets(server):
    instance, workspace = server
    result = await instance._mcp_project_save(
        {
            "workspace": str(workspace),
            "name": "con-token",
            "server": {
                "transport": "stdio",
                "command": "run",
                "env": {"TOKEN": "super-secreto"},
            },
        }
    )
    assert "super-secreto" not in json.dumps(result)
    entry = next(m for m in result["mcps"] if m["name"] == "con-token")
    assert entry["envKeys"] == ["TOKEN"]  # solo el nombre, nunca el valor


@pytest.mark.asyncio
async def test_project_save_update_preserves_existing_secrets(server):
    instance, workspace = server
    await instance._mcp_project_save(
        {
            "workspace": str(workspace),
            "name": "svc",
            "server": {"transport": "stdio", "command": "old", "env": {"TOKEN": "abc"}},
        }
    )
    # Edición que no manda env: el valor guardado se conserva (merge_secret_map).
    result = await instance._mcp_project_save(
        {
            "workspace": str(workspace),
            "name": "svc",
            "server": {"transport": "stdio", "command": "new"},
        }
    )
    entry = next(m for m in result["mcps"] if m["name"] == "svc")
    assert entry["command"] == "new"
    assert entry["envKeys"] == ["TOKEN"]
    on_disk = json.loads((workspace / ".phoson" / "mcps.json").read_text())
    assert on_disk["mcpServers"]["svc"]["env"]["TOKEN"] == "abc"


@pytest.mark.asyncio
async def test_project_remove_deletes_server(server):
    instance, workspace = server
    result = await instance._mcp_project_remove(
        {"workspace": str(workspace), "name": "sample"}
    )
    assert result["ok"] is True
    assert all(m["name"] != "sample" for m in result["mcps"])
    on_disk = json.loads((workspace / ".phoson" / "mcps.json").read_text())
    assert "sample" not in on_disk["mcpServers"]


@pytest.mark.asyncio
async def test_project_save_requires_name(server):
    instance, workspace = server
    with pytest.raises(ValueError, match="vacío"):
        await instance._mcp_project_save(
            {"workspace": str(workspace), "name": "  ", "server": {}}
        )
