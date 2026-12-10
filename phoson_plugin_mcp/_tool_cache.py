"""On-disk cache of each MCP server's tool list, so startup skips discovery.

Discovering tools means starting every enabled server and asking for its
list. That cost the CLI about a second before its first paint (as long as the
slowest server: a remote HTTP endpoint, an ``npx`` package). The plugin now
starts from the list the last discovery saved and re-discovers in the
background (:meth:`MCPPlugin.refresh_tool_cache`), so a changed list takes
effect from the next engine build.

An entry is bound to a digest of the server's settings that reach the server
(command, args, env, url, headers, ...): editing how a server is reached
invalidates it. Settings that only shape what Phoson exposes (``enabled``,
per-tool toggles, hints, the startup timeout) are left out, since they are
applied to a cached list exactly as to a fresh one. Entries older than
:data:`MAX_AGE_S` are ignored and dropped, which bounds staleness for hosts
that never refresh (one-shot runs).

The file holds tool schemas and digests, never the settings themselves.
Failures to read or write it are logged and otherwise ignored: the cache can
only make startup faster, never break it.
"""

import os
import json
import time
import hashlib
import logging
import tempfile
from typing import Any
from pathlib import Path
from collections.abc import Callable

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
MAX_AGE_S = 24 * 3600

# Server settings Phoson applies after listing: they do not change what the
# server returns, so they do not invalidate its entry.
_LOCAL_KEYS = frozenset({"enabled", "tools", "hints", "startup_timeout"})


def server_digest(spec: dict[str, Any]) -> str:
    """Digest of the settings that determine what a server lists."""
    relevant = {key: value for key, value in spec.items() if key not in _LOCAL_KEYS}
    canonical = json.dumps(relevant, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ToolListCache:
    """Per-server raw tool lists (JSON dicts) in one JSON file."""

    def __init__(
        self,
        path: Path,
        *,
        max_age_s: float = MAX_AGE_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.max_age_s = max_age_s
        self._clock = clock

    def _fresh(self, entry: Any, now: float) -> bool:
        if not isinstance(entry, dict):
            return False
        saved_at = entry.get("saved_at")
        if not isinstance(saved_at, (int, float)):
            return False
        # A clock that went backwards also invalidates the entry.
        return 0 <= now - saved_at <= self.max_age_s

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.debug("Ignoring unreadable MCP tool cache %s", self.path)
            return {}
        if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION:
            return {}
        servers = data.get("servers")
        return servers if isinstance(servers, dict) else {}

    def load(self, servers: dict[str, dict[str, Any]]) -> dict[str, list[dict]]:
        """The cached tool lists still valid for ``servers`` (name -> spec)."""
        stored = self._read()
        now = self._clock()
        found: dict[str, list[dict]] = {}
        for name, spec in servers.items():
            entry = stored.get(name)
            if not isinstance(entry, dict) or not self._fresh(entry, now):
                continue
            if entry.get("digest") != server_digest(spec):
                continue
            tools = entry.get("tools")
            if isinstance(tools, list) and all(isinstance(t, dict) for t in tools):
                found[name] = tools
        return found

    def store(self, updates: dict[str, tuple[dict[str, Any], list[dict]]]) -> None:
        """Save fresh lists (name -> (spec, tools)); drop expired entries."""
        if not updates:
            return
        now = self._clock()
        servers = {
            name: entry
            for name, entry in self._read().items()
            if self._fresh(entry, now)
        }
        for name, (spec, tools) in updates.items():
            servers[name] = {
                "digest": server_digest(spec),
                "saved_at": now,
                "tools": tools,
            }
        payload = json.dumps({"version": FORMAT_VERSION, "servers": servers})
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic replace: a concurrent reader (another phoson-cli) sees
            # the old file or the new one, never a torn write.
            fd, tmp = tempfile.mkstemp(
                dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError:
            logger.debug("Could not write MCP tool cache %s", self.path, exc_info=True)
