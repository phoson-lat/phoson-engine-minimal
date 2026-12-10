"""Tool-list cache: MCP servers start from their last listing, refreshed later."""

import json
import asyncio
from pathlib import Path

import pytest

from phoson_plugin_mcp._plugin import MCP_AVAILABLE, MCPPlugin
from phoson_plugin_mcp._tool_cache import MAX_AGE_S, ToolListCache, entry_key

SPEC = {"command": "npx", "args": ["-y", "server"], "env": {"TOKEN": "t"}}
TOOLS = [{"name": "read", "inputSchema": {"type": "object"}}]


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ── ToolListCache ────────────────────────────────────────────────────────


def test_round_trip(tmp_path):
    cache = ToolListCache(tmp_path / "c.json")
    cache.store({"s": (SPEC, TOOLS)})
    assert cache.load({"s": SPEC}) == {"s": TOOLS}


def test_missing_file_is_empty(tmp_path):
    assert ToolListCache(tmp_path / "none.json").load({"s": SPEC}) == {}


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"version": 999, "entries": {}}']
)
def test_unusable_file_is_a_miss(tmp_path, content):
    path = tmp_path / "c.json"
    path.write_text(content)
    assert ToolListCache(path).load({"s": SPEC}) == {}


def test_connection_change_invalidates(tmp_path):
    cache = ToolListCache(tmp_path / "c.json")
    cache.store({"s": (SPEC, TOOLS)})
    for changed in (
        {**SPEC, "args": ["-y", "other"]},
        {**SPEC, "env": {"TOKEN": "rotated"}},
        {**SPEC, "url": "https://example.invalid/mcp"},
    ):
        assert cache.load({"s": changed}) == {}


def test_local_settings_do_not_invalidate(tmp_path):
    cache = ToolListCache(tmp_path / "c.json")
    cache.store({"s": (SPEC, TOOLS)})
    local = {
        **SPEC,
        "enabled": True,
        "tools": {"read": False},
        "hints": {"read": "x"},
        "startup_timeout": 5,
    }
    assert cache.load({"s": local}) == {"s": TOOLS}


def test_expired_entries_are_ignored_and_dropped(tmp_path):
    clock = Clock()
    path = tmp_path / "c.json"
    cache = ToolListCache(path, clock=clock)
    cache.store({"old": (SPEC, TOOLS)})
    clock.now += MAX_AGE_S + 1
    assert cache.load({"old": SPEC}) == {}
    cache.store({"new": (SPEC, TOOLS)})
    assert set(json.loads(path.read_text())["entries"]) == {entry_key("new", SPEC)}


def test_clock_going_backwards_is_a_miss(tmp_path):
    clock = Clock()
    cache = ToolListCache(tmp_path / "c.json", clock=clock)
    cache.store({"s": (SPEC, TOOLS)})
    clock.now -= 3600
    assert cache.load({"s": SPEC}) == {}


def test_file_keeps_no_settings(tmp_path):
    path = tmp_path / "c.json"
    ToolListCache(path).store({"s": (SPEC, TOOLS)})
    text = path.read_text()
    assert "TOKEN" not in text and "npx" not in text
    assert set(json.loads(text)["entries"]) == {entry_key("s", SPEC)}


def test_entries_are_per_server_name(tmp_path):
    cache = ToolListCache(tmp_path / "c.json")
    cache.store({"s": (SPEC, TOOLS)})
    assert cache.load({"other": SPEC}) == {}


def test_two_identities_of_one_name_coexist(tmp_path):
    """Alternating projects must not overwrite each other's entry."""
    cache = ToolListCache(tmp_path / "c.json")
    a = {**SPEC, "__phoson_project_root__": "/p/a"}
    b = {**SPEC, "__phoson_project_root__": "/p/b"}
    other = [{"name": "write", "inputSchema": {"type": "object"}}]
    cache.store({"s": (a, TOOLS)})
    cache.store({"s": (b, other)})
    assert cache.load({"s": a}) == {"s": TOOLS}
    assert cache.load({"s": b}) == {"s": other}


def test_unwritable_location_is_silent(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert ToolListCache(blocker / "c.json").store({"s": (SPEC, TOOLS)}) is False
    assert ToolListCache(tmp_path / "ok.json").store({"s": (SPEC, TOOLS)}) is True


# ── MCPPlugin with the cache ─────────────────────────────────────────────


def _remote(*names: str):
    from mcp.types import Tool

    return [
        Tool(name=n, description=f"{n} tool", inputSchema={"type": "object"})
        for n in names
    ]


def _plugin(cache_file: Path, servers: dict, listings: dict, calls: list):
    plugin = MCPPlugin()
    plugin.configure({"tool_cache_file": str(cache_file)})
    plugin.config_file = Path("/nonexistent/phoson-mcp.json")
    plugin.servers = servers

    async def fake_list(server_name, server_config):
        calls.append(server_name)
        listing = listings[server_name]
        if isinstance(listing, BaseException):
            raise listing
        return listing

    plugin._list_server_tools = fake_list
    return plugin


@pytest.mark.skipif(not MCP_AVAILABLE, reason="mcp package not installed")
class TestPluginCache:
    def test_second_start_skips_discovery(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        servers = {"a": {"command": "x"}, "b": {"command": "y"}}
        listings = {"a": _remote("one", "two"), "b": _remote("three")}
        calls: list[str] = []

        first = _plugin(cache_file, servers, listings, calls)
        first._load_tools_from_servers()
        assert sorted(calls) == ["a", "b"]

        calls.clear()
        second = _plugin(cache_file, servers, listings, calls)
        second._load_tools_from_servers()
        assert calls == []
        assert [t.name for t in second.get_tools()] == [
            t.name for t in first.get_tools()
        ]
        assert [t.name for t in second.get_tools()] == [
            "mcp_a_one",
            "mcp_a_two",
            "mcp_b_three",
        ]

    def test_cached_tools_keep_config_order_with_a_miss(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        listings = {"a": _remote("one"), "b": _remote("two")}
        calls: list[str] = []
        _plugin(
            cache_file, {"b": {"command": "y"}}, listings, calls
        )._load_tools_from_servers()

        calls.clear()
        plugin = _plugin(
            cache_file, {"a": {"command": "x"}, "b": {"command": "y"}}, listings, calls
        )
        plugin._load_tools_from_servers()
        assert calls == ["a"]
        assert [t.name for t in plugin.get_tools()] == ["mcp_a_one", "mcp_b_two"]

    def test_per_tool_toggle_applies_to_cached_tools(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        listings = {"a": _remote("one", "two")}
        calls: list[str] = []
        _plugin(
            cache_file, {"a": {"command": "x"}}, listings, calls
        )._load_tools_from_servers()

        plugin = _plugin(
            cache_file,
            {"a": {"command": "x", "tools": {"two": False}}},
            listings,
            calls,
        )
        plugin._load_tools_from_servers()
        assert [t.name for t in plugin.get_tools()] == ["mcp_a_one"]

    def test_failed_discovery_is_not_cached(self, tmp_path, capsys):
        cache_file = tmp_path / "cache.json"
        listings = {"a": RuntimeError("down")}
        calls: list[str] = []
        _plugin(
            cache_file, {"a": {"command": "x"}}, listings, calls
        )._load_tools_from_servers()
        assert "Failed to discover tools" in capsys.readouterr().err

        calls.clear()
        _plugin(
            cache_file, {"a": {"command": "x"}}, listings, calls
        )._load_tools_from_servers()
        assert calls == ["a"]

    def test_without_cache_file_nothing_is_written(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        plugin = MCPPlugin()
        plugin.config_file = Path("/nonexistent/phoson-mcp.json")
        plugin.servers = {"a": {"command": "x"}}
        calls: list[str] = []

        async def fake_list(server_name, server_config):
            calls.append(server_name)
            return _remote("one")

        plugin._list_server_tools = fake_list
        plugin._load_tools_from_servers()
        assert calls == ["a"]
        assert list(tmp_path.iterdir()) == []
        assert asyncio.run(plugin.refresh_tool_cache()) == []

    def test_refresh_reports_changed_servers_and_updates_the_cache(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        servers = {"a": {"command": "x"}, "b": {"command": "y"}}
        listings = {"a": _remote("one"), "b": _remote("two")}
        calls: list[str] = []
        _plugin(cache_file, servers, listings, calls)._load_tools_from_servers()

        plugin = _plugin(cache_file, servers, listings, calls)
        plugin._load_tools_from_servers()
        listings["a"] = _remote("one", "new")
        calls.clear()

        assert asyncio.run(plugin.refresh_tool_cache()) == ["a"]
        assert sorted(calls) == ["a", "b"]
        # The running plugin keeps the tools it was built with...
        assert [t.name for t in plugin.get_tools()] == ["mcp_a_one", "mcp_b_two"]
        # ...and the next build starts from the refreshed list.
        calls.clear()
        nxt = _plugin(cache_file, servers, listings, calls)
        nxt._load_tools_from_servers()
        assert calls == []
        assert [t.name for t in nxt.get_tools()] == [
            "mcp_a_one",
            "mcp_a_new",
            "mcp_b_two",
        ]
        # A refresh runs once per build.
        assert asyncio.run(plugin.refresh_tool_cache()) == []

    def test_refresh_skips_servers_discovered_live(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        listings = {"a": _remote("one")}
        calls: list[str] = []
        plugin = _plugin(cache_file, {"a": {"command": "x"}}, listings, calls)
        plugin._load_tools_from_servers()
        calls.clear()
        assert asyncio.run(plugin.refresh_tool_cache()) == []
        assert calls == []

    def test_refresh_failure_keeps_the_old_entry(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        listings: dict = {"a": _remote("one")}
        calls: list[str] = []
        _plugin(
            cache_file, {"a": {"command": "x"}}, listings, calls
        )._load_tools_from_servers()

        plugin = _plugin(cache_file, {"a": {"command": "x"}}, listings, calls)
        plugin._load_tools_from_servers()
        listings["a"] = RuntimeError("down")
        assert asyncio.run(plugin.refresh_tool_cache()) == []
        assert ToolListCache(cache_file).load({"a": {"command": "x"}})

    def test_unconvertible_cached_tool_falls_back_to_discovery(self, tmp_path):
        """A cached tool that cannot be converted costs one live discovery."""
        cache_file = tmp_path / "cache.json"
        listings = {"a": _remote("one"), "b": _remote("two")}
        calls: list[str] = []
        _plugin(
            cache_file, {"a": {"command": "x"}, "b": {"command": "y"}}, listings, calls
        )._load_tools_from_servers()

        plugin = _plugin(
            cache_file, {"a": {"command": "x"}, "b": {"command": "y"}}, listings, calls
        )
        real = plugin._agent_tools_from_remote_tools
        converted: list[str] = []

        def flaky(server_name, remote):
            converted.append(server_name)
            if server_name == "a" and converted.count("a") == 1:
                raise TypeError("unhashable schema")
            return real(server_name, remote)

        plugin._agent_tools_from_remote_tools = flaky
        calls.clear()
        plugin._load_tools_from_servers()
        assert calls == ["a"]
        assert [t.name for t in plugin.get_tools()] == ["mcp_a_one", "mcp_b_two"]

    def test_refresh_does_not_announce_lists_it_could_not_save(
        self, tmp_path, monkeypatch
    ):
        cache_file = tmp_path / "cache.json"
        servers = {"a": {"command": "x"}}
        listings = {"a": _remote("one")}
        calls: list[str] = []
        _plugin(cache_file, servers, listings, calls)._load_tools_from_servers()

        plugin = _plugin(cache_file, servers, listings, calls)
        plugin._load_tools_from_servers()
        listings["a"] = _remote("one", "new")
        monkeypatch.setattr(ToolListCache, "store", lambda self, updates: False)
        assert asyncio.run(plugin.refresh_tool_cache()) == []

    def test_project_servers_are_cached_per_project(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        servers = {"local": {"command": "python", "args": ["server.py"]}}
        calls: list[str] = []

        def start(root: str, names: tuple[str, ...]):
            plugin = _plugin(cache_file, servers, {"local": _remote(*names)}, calls)
            plugin._project_roots = {"local": Path(root)}
            plugin._load_tools_from_servers()
            return [t.name for t in plugin.get_tools()]

        assert start("/p/a", ("from_a",)) == ["mcp_local_from_a"]
        assert start("/p/b", ("from_b",)) == ["mcp_local_from_b"]
        calls.clear()
        assert start("/p/a", ("changed",)) == ["mcp_local_from_a"]  # cached
        assert start("/p/b", ("changed",)) == ["mcp_local_from_b"]
        assert calls == []

    def test_initialize_records_the_root_of_project_servers(
        self, tmp_path, monkeypatch
    ):
        from phoson_plugin_mcp._plugin import approve_project_mcp

        project = tmp_path / "project"
        (project / ".phoson").mkdir(parents=True)
        spec = {"command": "python", "args": ["server.py"]}
        (project / ".phoson" / "mcps.json").write_text(
            json.dumps({"mcpServers": {"local": spec}})
        )
        approve_project_mcp(project, "local", spec)
        monkeypatch.chdir(project)

        calls: list[str] = []
        plugin = _plugin(tmp_path / "cache.json", {}, {"local": _remote("t")}, calls)
        plugin.initialize()
        assert calls == ["local"]
        assert plugin._project_roots == {"local": project.resolve()}
