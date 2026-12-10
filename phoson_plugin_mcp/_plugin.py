"""
MCP Plugin implementation.
"""

import os
import re
import sys
import json
import asyncio
import hashlib
import logging
import tempfile
from typing import Any
from pathlib import Path
from contextlib import AsyncExitStack
from dataclasses import dataclass

from phoson_agent import Plugin, AgentTool
from phoson_llm.schemas import ImageBlock
from phoson_agent.models import CODE_RESULT_KEY, OUTPUT_SCHEMA_KEY, ImageToolResult
from phoson_plugin_mcp._tool_cache import ToolListCache

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

logger = logging.getLogger(__name__)


# Session environment variables that a stdio MCP server's child processes
# (browsers, GUI toolkits, X11/Wayland clients) need in order to reach the
# user's desktop session.  The MCP SDK's default environment allowlist only
# forwards HOME/LOGNAME/PATH/SHELL/TERM/USER, so a server that launches Chrome
# (chrome-devtools-mcp, playwright-mcp, ...) fails with "Missing X server or
# $DISPLAY" even though the CLI itself has a display.  Forward just these —
# never the whole os.environ — so secrets (API keys) stay out of the child.
_SESSION_ENV_PASSTHROUGH = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "DESKTOP_SESSION",
    "DBUS_SESSION_BUS_ADDRESS",
)


#: Seconds a server may take to start and list its tools at startup.
DEFAULT_STARTUP_TIMEOUT_S = 30.0


def _startup_timeout(server_config: dict[str, Any]) -> float:
    """The server's ``startup_timeout`` (seconds), else the default."""
    value = server_config.get("startup_timeout")
    try:
        timeout = float(value) if value is not None else DEFAULT_STARTUP_TIMEOUT_S
    except (TypeError, ValueError):
        return DEFAULT_STARTUP_TIMEOUT_S
    return timeout if timeout > 0 else DEFAULT_STARTUP_TIMEOUT_S


def _describe_discovery_error(exc: BaseException) -> str:
    import asyncio

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timed out (raise `startup_timeout` in its config if it is slow)"
    return str(exc) or type(exc).__name__


def _stdio_child_env(configured: dict[str, Any] | None) -> dict[str, str]:
    """Environment for a stdio MCP server subprocess.

    The SDK merges the result over its own safe default allowlist
    (``{**get_default_environment(), **env}``), so adding the session
    variables here is all that is needed for a GUI-launching server to find
    the display, while user-supplied ``env`` entries still take precedence.
    """
    env: dict[str, str] = {
        key: value for key in _SESSION_ENV_PASSTHROUGH if (value := os.environ.get(key))
    }
    if configured:
        env.update({k: str(v) for k, v in configured.items()})
    return env


def _sanitize_tool_parameters(parameters: Any) -> dict[str, Any]:
    """Coerce an MCP ``inputSchema`` into the shape providers validate.

    vLLM and friends reject the WHOLE request (HTTP 400, "Tool N
    function has invalid ...") when one tool's parameters schema is not
    a JSON object mapping — e.g. a server shipping ``{"type":
    "object"}`` without ``properties`` or a non-dict schema.  Sanitize
    instead of surfacing: one broken tool must not 400 the session.
    """
    if not isinstance(parameters, dict):
        parameters = {}
    cleaned: dict[str, Any] = {k: v for k, v in parameters.items() if k != "$schema"}
    if cleaned.get("type") not in (None, "object"):
        cleaned["type"] = "object"
    props = cleaned.get("properties")
    if not isinstance(props, dict):
        props = {}
        cleaned["properties"] = props
    req = cleaned.get("required")
    if not isinstance(req, list):
        cleaned.pop("required", None)
    else:
        valid = {str(k) for k in props}
        kept = [r for r in req if r in valid]
        if kept:
            cleaned["required"] = kept
        else:
            # No surviving required entries: drop the key entirely rather
            # than emit "required": [] (valid JSON Schema, but a few strict
            # providers reject it).
            cleaned.pop("required", None)
    return cleaned


def _extract_annotations(remote_tool: Any) -> dict[str, Any]:
    """Normalize an MCP tool's ``ToolAnnotations`` for the permission gate.

    MCP servers may publish a ``ToolAnnotations`` object describing the
    tool's risk (``readOnlyHint`` / ``destructiveHint`` / ``idempotentHint``
    / ``openWorldHint``). We copy those four booleans into a plain dict the
    host can turn into permission signal (#144 phase 2). An unannotated tool
    yields ``{"annotated": False}`` — the gate then applies its safe default.

    Missing fields fall back to the *conservative* MCP defaults (destructive
    and open-world are true unless the server says otherwise) so a partial
    annotation never accidentally looks safe.
    """
    annotations = getattr(remote_tool, "annotations", None)
    if annotations is None:
        return {"annotated": False}
    return {
        "annotated": True,
        "read_only": bool(getattr(annotations, "readOnlyHint", False)),
        "destructive": bool(getattr(annotations, "destructiveHint", True)),
        "idempotent": bool(getattr(annotations, "idempotentHint", False)),
        "open_world": bool(getattr(annotations, "openWorldHint", True)),
    }


_HINT_KEYS = {
    "readOnlyHint": "read_only",
    "destructiveHint": "destructive",
    "idempotentHint": "idempotent",
    "openWorldHint": "open_world",
}


def _apply_annotation_override(
    annotations: dict[str, Any], overrides: Any, remote_tool_name: str
) -> dict[str, Any]:
    """Merge the user's per-tool annotations from the server config.

    ``"annotations": {"take_snapshot": {"readOnlyHint": true}}`` in a server
    entry lets the *user's own config* correct how a server classifies a
    tool (servers are conservative: chrome-devtools marks a snapshot as not
    read-only). Only the four MCP hint names are honoured; the entry comes
    from the user's file, never from the server.
    """
    if not isinstance(overrides, dict):
        return annotations
    override = overrides.get(remote_tool_name)
    if not isinstance(override, dict):
        return annotations
    merged = dict(annotations)
    for key, value in override.items():
        target = _HINT_KEYS.get(key)
        if target is not None and isinstance(value, bool):
            merged[target] = value
            merged["annotated"] = True
    if merged.get("annotated"):
        for key in ("read_only", "idempotent"):
            merged.setdefault(key, False)
        for key in ("destructive", "open_world"):
            merged.setdefault(key, True)
    return merged


def _apply_description_hint(description: str, hints: Any, remote_tool_name: str) -> str:
    """Append the user's per-tool usage hint from the server config.

    ``"hints": {"click": "Pass includeSnapshot=true ..."}`` in a server entry
    adds guidance to a tool's description (for example, how to save round
    trips). It comes from the user's own file and only appends: the server's
    description is kept.
    """
    if not isinstance(hints, dict):
        return description
    hint = hints.get(remote_tool_name)
    if not isinstance(hint, str) or not hint.strip():
        return description
    return f"{description.rstrip()}\n\n{hint.strip()}"


def _with_image(payload: dict[str, Any]) -> dict[str, Any] | ImageToolResult:
    """Show the model an image a tool returned, instead of its base64 as text.

    MCP ``image`` content (a screenshot, for example) would otherwise reach
    the model as tens of thousands of base64 characters it cannot see. The
    first image becomes an :class:`ImageToolResult` (the engine sends it as
    an image block); in the text, every image's data is replaced by a short
    note.
    """
    parts = payload.get("result")
    if not isinstance(parts, list):
        return payload
    image: ImageBlock | None = None
    kept: list[Any] = []
    for part in parts:
        if (
            isinstance(part, dict)
            and part.get("type") == "image"
            and isinstance(part.get("data"), str)
        ):
            mime = str(part.get("mimeType") or "image/png")
            if image is None:
                image = ImageBlock(
                    source=f"data:{mime};base64,{part['data']}", media_type=mime
                )
                note = f"[{mime} image: attached below]"
            else:
                note = f"[{mime} image: omitted, only the first image is shown]"
            kept.append({"type": "text", "text": note})
        else:
            kept.append(part)
    if image is None:
        return payload
    text = json.dumps({**payload, "result": kept}, ensure_ascii=True)
    return ImageToolResult(text=text, image=image)


def mcp_code_result(raw: Any) -> Any:
    """Value a code-mode script gets from an MCP tool call.

    The model-facing payload is an envelope (``success``/``result``/server
    metadata); a script wants the data itself:

    * a failed call (transport error, ``isError``) raises, so the script
      sees a ``ToolError`` it can catch;
    * ``structuredContent`` (servers with an ``outputSchema``) wins;
    * otherwise the text content — decoded when it is a single JSON
      document, joined when it is several text blocks;
    * non-text content (images, resources) comes back as the raw part list.
    """
    payload = raw
    if isinstance(raw, ImageToolResult):
        try:
            payload = json.loads(raw.text)
        except ValueError:
            return raw.text
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return payload
    parts = payload.get("result")
    if payload.get("is_error") or "error" in payload:
        message = payload.get("error")
        if not message and isinstance(parts, list):
            message = " ".join(
                str(p.get("text", "")) for p in parts if isinstance(p, dict)
            ).strip()
        raise RuntimeError(message or "MCP tool reported an error")
    if "structured_content" in payload:
        return payload["structured_content"]
    if not isinstance(parts, list):
        return parts
    texts: list[str] = [
        p["text"]
        for p in parts
        if isinstance(p, dict)
        and p.get("type") == "text"
        and isinstance(p.get("text"), str)
    ]
    if len(texts) != len(parts):
        return parts
    if len(texts) == 1:
        stripped = texts[0].strip()
        if stripped[:1] in ("{", "["):
            try:
                return json.loads(stripped)
            except ValueError:
                pass
        return texts[0]
    return "\n".join(texts)


def _project_mcp_digest(spec: dict[str, Any]) -> str:
    """Stable SHA-256 binding approval to the complete server configuration."""
    encoded = json.dumps(
        spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _project_mcp_trust_path() -> Path:
    return Path.home() / ".phoson" / "trusted-project-mcps.json"


def _read_project_mcp_trust(path: Path) -> dict[str, Any]:
    """Load the trust store; a missing file is empty, a corrupt one is an error.

    Raised (not swallowed) on write paths so an approval never silently
    replaces a store the user may want to inspect; the message names the file
    so it can be fixed or deleted by hand.
    """
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Cannot read MCP trust store {path}: {exc}. "
            "Fix or delete the file, then approve again."
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(
            f"Invalid MCP trust store {path}: expected a JSON object. "
            "Fix or delete the file, then approve again."
        )
    return data


def approve_project_mcp(project_root: Path, server: str, spec: dict[str, Any]) -> str:
    """Approve one project server, binding consent to its exact configuration."""
    root = str(project_root.resolve(strict=True))
    path = _project_mcp_trust_path()
    data = _read_project_mcp_trust(path)
    entries = data.setdefault(root, {})
    if not isinstance(entries, dict):
        entries = data[root] = {}
    digest = _project_mcp_digest(spec)
    entries[server] = digest
    _write_project_mcp_trust(path, data)
    return digest


def _write_project_mcp_trust(path: Path, data: dict[str, Any]) -> None:
    """Atomically persist trust updates without exposing credentials or grants.

    ``mkstemp`` creates the temporary file with ``O_EXCL`` and owner-only
    permissions under an unpredictable name, so a pre-planted symlink cannot
    redirect the write.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary_name = tempfile.mkstemp(prefix=".trusted-mcp-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def revoke_project_mcp(project_root: Path, server: str) -> bool:
    """Revoke project/server consent; return whether a grant existed."""
    path = _project_mcp_trust_path()
    try:
        data = json.loads(path.read_text())
        entries = data.get(str(project_root.resolve(strict=True)), {})
        existed = isinstance(entries, dict) and server in entries
        if existed:
            del entries[server]
            if not entries:
                data.pop(str(project_root.resolve(strict=True)), None)
            _write_project_mcp_trust(path, data)
        return existed
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def _project_mcp_is_trusted(
    project_root: Path, server: str, spec: dict[str, Any]
) -> bool:
    """Trust is scoped to canonical project root, server name, and full config."""
    try:
        data = json.loads(_project_mcp_trust_path().read_text())
        entries = data.get(str(project_root.resolve(strict=True)), {})
        return isinstance(entries, dict) and entries.get(server) == _project_mcp_digest(
            spec
        )
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def find_project_mcp_config(
    cwd: Path | None = None, *, exclude: Path | None = None
) -> tuple[Path, Path] | None:
    """Locate the project-local ``.phoson/mcps.json`` for *cwd*.

    Walks from *cwd* up to the filesystem root and returns ``(project_root,
    config_path)`` for the nearest match, or ``None``. A symlinked config is
    skipped: its canonical target could escape the discovered workspace and
    make approval/root identity ambiguous. *exclude* (the user-wide config)
    is never treated as a project file, so ``~/.phoson/mcps.json`` is not
    re-read as an overlay when running from ``$HOME``.
    """
    start = (cwd or Path.cwd()).resolve()
    excluded = exclude.expanduser().resolve() if exclude is not None else None
    for parent in (start, *start.parents):
        candidate = parent / ".phoson" / "mcps.json"
        if candidate.is_symlink():
            continue
        if candidate.is_file() and candidate.resolve() != excluded:
            return parent.resolve(strict=True), candidate
    return None


def _server_map(config_data: Any) -> Any:
    """The server mapping of an MCP config (``mcpServers``/``servers``/bare)."""
    if isinstance(config_data, dict):
        if "mcpServers" in config_data:
            return config_data["mcpServers"]
        if "servers" in config_data:
            return config_data["servers"]
    return config_data


@dataclass
class ProjectMcpServer:
    """One server declared in a project's ``.phoson/mcps.json``."""

    name: str
    spec: dict[str, Any]
    #: Approved for this project root with this exact configuration.
    approved: bool


def list_project_mcps(
    cwd: Path | None = None, *, exclude: Path | None = None
) -> tuple[Path | None, list[ProjectMcpServer]]:
    """The project root and its declared MCP servers with approval state.

    Returns ``(None, [])`` when no project config is found. Raises
    ``ValueError`` when the project file exists but is not valid JSON.
    """
    found = find_project_mcp_config(cwd, exclude=exclude)
    if found is None:
        return None, []
    root, config_path = found
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {config_path}: {exc}") from exc
    servers = _server_map(data)
    if not isinstance(servers, dict):
        raise ValueError(f"Invalid MCP server map in {config_path}")
    return root, [
        ProjectMcpServer(
            name=name,
            spec=spec,
            approved=_project_mcp_is_trusted(root, name, spec),
        )
        for name, spec in sorted(servers.items())
        if isinstance(name, str) and isinstance(spec, dict)
    ]


class MCPPlugin(Plugin):
    """
    Plugin for integrating Model Context Protocol (MCP) servers.

    Loads MCP server configurations from phoson-mcp.json and exposes
    their tools to the agent.

    Configuration file format (phoson-mcp.json):

    STDIO transport (default):
    {
        "mcpServers": {
            "server-name": {
                "transport": "stdio",
                "command": "node",
                "args": ["path/to/server.js"],
                "env": {
                    "API_KEY": "value"
                },
                "enabled": true,
                "tools": {
                    "some_tool": true,
                    "other_tool": false
                }
            }
        }
    }

    Per-server toggles (I-100; both optional, default = everything on):

    - ``"enabled": false`` disables the whole server: none of its tools are
      discovered or exposed to the model.
    - ``"tools": {"<remote_tool>": false}`` disables a single remote tool
      (keyed by the remote name, not the local ``mcp_<server>_<tool>``
      name). A missing map or entry means enabled.

    SSE transport:
    {
        "mcpServers": {
            "server-name": {
                "transport": "sse",
                "url": "http://localhost:3000/sse",
                "headers": {
                    "Authorization": "Bearer token"
                }
            }
        }
    }

    HTTP transport:
    {
        "mcpServers": {
            "server-name": {
                "transport": "http",
                "url": "http://localhost:3000/mcp",
                "headers": {
                    "Authorization": "Bearer token"
                }
            }
        }
    }
    """

    def __init__(self):
        self.config_file: Path = Path("phoson-mcp.json")
        self.servers: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, ClientSession] = {}
        self.tools_cache: list[AgentTool] = []
        self.tool_name_prefix: str = "mcp"
        self._initialized = False
        # Session pooling: one live connection per server, reused across
        # tool calls instead of reconnecting (and re-spawning stdio
        # subprocesses) on every single call.
        self._exit_stack = AsyncExitStack()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._server_tool_lists: dict[str, list[Any]] = {}
        # Per-server stderr sinks (see _open_errlog): the stdio transport
        # pipes each subprocess's stderr here instead of the terminal.
        self._errlog_files: dict[str, Any] = {}
        # Tool-list cache (``_tool_cache``): off unless ``tool_cache_file`` is
        # configured. Servers whose tools came from it await a background
        # ``refresh_tool_cache``; ``_cached_dumps`` is what they started with.
        self._tool_cache: ToolListCache | None = None
        self._cached_dumps: dict[str, list[dict]] = {}
        # Raw lists from the latest discovery, for the cache.
        self._discovered_remote: dict[str, list[Any]] = {}
        # Servers that came from a project's ``.phoson/mcps.json``, with the
        # project root: part of their cache identity (see ``_cache_specs``).
        self._project_roots: dict[str, Path] = {}

    @property
    def name(self) -> str:
        return "phoson-plugin-mcp"

    @property
    def version(self) -> str:
        return "0.1.0"

    @property
    def description(self) -> str:
        return "Integrates Model Context Protocol (MCP) servers with Phoson Agent"

    def configure(self, config: dict[str, Any]) -> None:
        """Configure the MCP plugin."""
        if "config_file" in config:
            self.config_file = Path(config["config_file"])

        if "tool_name_prefix" in config:
            self.tool_name_prefix = str(config["tool_name_prefix"])

        if "tool_cache_file" in config:
            path = config["tool_cache_file"]
            self._tool_cache = ToolListCache(Path(path)) if path else None

        # Allow inline server configuration
        if "servers" in config:
            self.servers = config["servers"]

    def initialize(self) -> None:
        """Initialize MCP servers from configuration file."""
        if not MCP_AVAILABLE:
            raise ImportError(
                "MCP package not installed. "
                "Install with: /extras install mcp"
                "  (or: phoson-cli extras install mcp"
                "; in a Python environment:"
                " pip install 'phoson-engine-minimal[mcp]')"
            )

        # Merge user-wide configuration with the project-local overlay. Project
        # MCPs are untrusted code: load them only after explicit per-project
        # approval, stored outside the repository in the user's Phoson config.
        paths = [self.config_file]
        project_root: Path | None = None
        found = find_project_mcp_config(exclude=self.config_file)
        if found is not None:
            project_root, project_config = found
            paths.append(project_config)
        try:
            for path in paths:
                if not path.exists():
                    continue
                with open(path) as f:
                    config_data = json.load(f)
                overlay = _server_map(config_data)
                if not isinstance(overlay, dict):
                    raise ValueError(f"Invalid MCP server map in {path}")
                is_project_file = path != self.config_file
                for name, spec in overlay.items():
                    if is_project_file and (
                        project_root is None
                        or not isinstance(spec, dict)
                        or not _project_mcp_is_trusted(project_root, name, spec)
                    ):
                        continue
                    if is_project_file and name in self.servers:
                        logger.warning(
                            "MCP server name conflict: project server %r "
                            "(%s) replaces the one in %s",
                            name,
                            path,
                            self.config_file,
                        )
                    self.servers[name] = spec
                    if is_project_file and project_root is not None:
                        self._project_roots[name] = project_root
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in {path}: {e}") from e
        except Exception as e:
            raise RuntimeError(f"Failed to load MCP config: {e}") from e

        if not self.servers:
            # No servers configured, that's okay
            return

        # Initialize tools from servers (eager if possible, deferred in CLI)
        self._load_tools_from_servers()

        # If discovery was deferred, register lightweight proxy tools so the
        # model can still call MCP servers by name.
        if not self.tools_cache:
            for server_name in self.servers.keys():
                if self.is_server_enabled(server_name):
                    self.tools_cache.extend(self._create_proxy_tools(server_name))

        self._initialized = True

    def _load_tools_from_servers(self) -> None:
        """Load and discover tools from all configured MCP servers.

        Servers with a valid entry in the tool-list cache start from it
        without being contacted (see :meth:`refresh_tool_cache`). Every other
        enabled server is started and listed **concurrently**, each bounded
        by its ``startup_timeout`` (seconds, default
        :data:`DEFAULT_STARTUP_TIMEOUT_S`), so startup takes as long as the
        slowest server instead of the sum of all of them, and a server that
        hangs cannot block the CLI. Tools keep the configuration order.

        If we are inside an already-running event loop (e.g. the CLI), run
        discovery in a temporary thread so initialization can still expose
        concrete MCP tools synchronously.
        """
        import asyncio

        enabled = [
            (name, config)
            for name, config in self.servers.items()
            if self.is_server_enabled(name)
        ]
        if not enabled:
            return

        outcomes: dict[str, list[AgentTool] | BaseException] = {}
        self._cached_dumps = {}
        if self._tool_cache is not None:
            for name, dumps in self._tool_cache.load(
                self._cache_specs(enabled)
            ).items():
                tools = self._agent_tools_from_dumps(name, dumps)
                if tools is not None:
                    outcomes[name] = tools
                    self._cached_dumps[name] = dumps

        missing = [(name, config) for name, config in enabled if name not in outcomes]
        if missing:
            try:
                asyncio.get_running_loop()
                running_loop = True
            except RuntimeError:
                running_loop = False

            self._discovered_remote = {}
            results = self._run_blocking(
                lambda: self._discover_all(missing), use_thread=running_loop
            )
            outcomes.update(
                (name, outcome)
                for (name, _config), outcome in zip(missing, results, strict=True)
            )
            self._save_discovered(missing, results)

        for server_name, _config in enabled:
            outcome = outcomes[server_name]
            if isinstance(outcome, BaseException):
                # stderr: stdout belongs to the answer (one-shot prints it, and
                # ``--json`` promises exactly one JSON object there).
                print(
                    "Warning: Failed to discover tools from MCP server "
                    f"'{server_name}': {_describe_discovery_error(outcome)}",
                    file=sys.stderr,
                )
                continue
            self.tools_cache.extend(outcome)

    def _agent_tools_from_dumps(
        self, server_name: str, dumps: list[dict]
    ) -> list[AgentTool] | None:
        """Rebuild a cached tool list; ``None`` (a cache miss) when it fails.

        Conversion is guarded too: the cache keeps disabled tools, and one
        that turns out unconvertible once enabled must cost a live discovery
        of its server, as it would without the cache, not the whole plugin.
        """
        from mcp.types import Tool

        try:
            remote = [Tool.model_validate(dump) for dump in dumps]
            return self._agent_tools_from_remote_tools(server_name, remote)
        except Exception:  # noqa: BLE001 - unusable entry: rediscover
            logger.debug("Ignoring unusable cached tools of %r", server_name)
            return None

    @staticmethod
    def _dump_remote_tools(remote: list[Any]) -> list[dict] | None:
        """JSON form of SDK tool objects; ``None`` for anything else."""
        try:
            return [
                tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                for tool in remote
            ]
        except Exception:  # noqa: BLE001 - not an SDK model: do not cache
            return None

    def _cache_specs(
        self, servers: list[tuple[str, dict[str, Any]]]
    ) -> dict[str, dict[str, Any]]:
        """Each server's settings as the cache identifies them.

        A project server's command may be relative to its project (``python
        server.py``): the same name and settings in two projects run two
        different servers, so the project root joins their identity.
        """
        specs: dict[str, dict[str, Any]] = {}
        for name, config in servers:
            root = self._project_roots.get(name)
            specs[name] = (
                {**config, "__phoson_project_root__": str(root)} if root else config
            )
        return specs

    def _save_discovered(
        self,
        servers: list[tuple[str, dict[str, Any]]],
        results: list[Any],
    ) -> tuple[dict[str, list[dict]], bool]:
        """Cache the lists just discovered.

        Returns them by server name, and whether they were saved.
        """
        fresh: dict[str, list[dict]] = {}
        for (name, _config), outcome in zip(servers, results, strict=True):
            remote = self._discovered_remote.pop(name, None)
            if isinstance(outcome, BaseException) or remote is None:
                continue
            dumps = self._dump_remote_tools(remote)
            if dumps is not None:
                fresh[name] = dumps
        saved = False
        if self._tool_cache is not None:
            specs = self._cache_specs(servers)
            saved = self._tool_cache.store(
                {name: (specs[name], dumps) for name, dumps in fresh.items()}
            )
        return fresh, saved

    async def refresh_tool_cache(self) -> list[str]:
        """Re-discover the servers that started from the cache; save the lists.

        Hosts call this in the background once they are up. The running
        engine keeps the tools it was built with; a changed list applies
        from the next build (next start, or a ``/mcp`` change). Returns the
        servers whose list changed. Failures are logged, never raised.
        """
        import asyncio

        cached, self._cached_dumps = self._cached_dumps, {}
        servers = [
            (name, self.servers[name]) for name in cached if name in self.servers
        ]
        if not servers or self._tool_cache is None:
            return []
        self._discovered_remote = {}
        results = await self._discover_all(servers)
        for (name, _config), outcome in zip(servers, results, strict=True):
            if isinstance(outcome, BaseException):
                logger.info(
                    "MCP server %r: background tool refresh failed: %s",
                    name,
                    _describe_discovery_error(outcome),
                )
        fresh, saved = await asyncio.to_thread(self._save_discovered, servers, results)
        if not saved:
            # The next build would load the old lists: announcing a change
            # it would not pick up only misleads.
            return []
        return [name for name, dumps in fresh.items() if dumps != cached.get(name)]

    async def _discover_all(
        self, servers: list[tuple[str, dict[str, Any]]]
    ) -> list[list[AgentTool] | BaseException]:
        """Discover every server concurrently; failures are returned, not raised."""
        import asyncio

        async def one(name: str, config: dict[str, Any]) -> list[AgentTool]:
            return await asyncio.wait_for(
                self._discover_server_tools(name, config),
                timeout=_startup_timeout(config),
            )

        return await asyncio.gather(
            *(one(name, config) for name, config in servers),
            return_exceptions=True,
        )

    @staticmethod
    def _run_blocking(factory: Any, *, use_thread: bool) -> Any:
        """Run ``factory()``'s coroutine to completion, even inside a loop."""
        import asyncio
        import threading

        if not use_thread:
            return asyncio.run(factory())

        result: list[Any] = []
        errors: list[BaseException] = []

        def runner() -> None:
            try:
                result.append(asyncio.run(factory()))
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join()

        if errors:
            raise errors[0]
        return result[0]

    async def _discover_server_tools(
        self,
        server_name: str,
        server_config: dict[str, Any],
    ) -> list[AgentTool]:
        """Discover real tools from an MCP server and convert them to AgentTools."""
        tools_result = await self._list_server_tools(server_name, server_config)
        self._discovered_remote[server_name] = tools_result
        return self._agent_tools_from_remote_tools(server_name, tools_result)

    def _create_proxy_tools(self, server_name: str) -> list[AgentTool]:
        """Create a fallback proxy tool when eager discovery is not possible."""
        safe_server_name = self._safe_tool_name_part(server_name)

        async def mcp_proxy_tool(
            args: dict[str, Any],
            _context: Any | None = None,
            *,
            _server_name: str = server_name,
        ) -> dict[str, Any] | ImageToolResult:
            tool_name = args.get("tool_name")
            if not tool_name:
                return {"error": "Missing required field: tool_name"}
            arguments = args.get("arguments") or {}
            return await self._execute_mcp_tool(_server_name, tool_name, arguments)

        return [
            AgentTool(
                name=f"{self.tool_name_prefix}_{safe_server_name}_call",
                description=(
                    f"Fallback MCP proxy for server '{server_name}'. "
                    "Use when tool discovery was deferred."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tool_name": {
                            "type": "string",
                            "description": "Remote MCP tool name",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "Arguments for the remote MCP tool",
                        },
                    },
                    "required": ["tool_name"],
                },
                handler=mcp_proxy_tool,
                # A proxy can call any remote tool, so it carries no
                # read-only annotation: the permission gate keeps it at the
                # safe default (ask) rather than trusting the server name.
                metadata={"mcp_annotations": {"annotated": False}},
            )
        ]

    def _agent_tools_from_remote_tools(
        self,
        server_name: str,
        remote_tools: list[Any],
    ) -> list[AgentTool]:
        """Convert remote MCP tool definitions to AgentTool objects."""
        agent_tools: list[AgentTool] = []
        server_config = self.servers.get(server_name)
        if not isinstance(server_config, dict):
            server_config = {}

        for remote_tool in remote_tools:
            remote_tool_name = remote_tool.name
            if not self.is_tool_enabled(server_name, remote_tool_name):
                continue
            safe_server_name = self._safe_tool_name_part(server_name)
            safe_remote_tool_name = self._safe_tool_name_part(remote_tool_name)
            local_tool_name = (
                f"{self.tool_name_prefix}_{safe_server_name}_{safe_remote_tool_name}"
            )
            description = _apply_description_hint(
                remote_tool.description
                or f"MCP tool '{remote_tool_name}' from server '{server_name}'",
                server_config.get("hints"),
                remote_tool_name,
            )
            raw_parameters = remote_tool.inputSchema
            if not isinstance(raw_parameters, dict):
                logger.warning(
                    "MCP server %r tool %r has a non-object inputSchema; "
                    "replacing with an empty object schema.",
                    server_name,
                    remote_tool_name,
                )
            parameters = _sanitize_tool_parameters(raw_parameters or {})

            async def mcp_tool_handler(
                args: dict[str, Any],
                _context: Any | None = None,
                *,
                _server_name: str = server_name,
                _remote_tool_name: str = remote_tool_name,
            ) -> dict[str, Any] | ImageToolResult:
                return await self._execute_mcp_tool(
                    _server_name,
                    _remote_tool_name,
                    args,
                )

            metadata: dict[str, Any] = {
                "mcp_annotations": _apply_annotation_override(
                    _extract_annotations(remote_tool),
                    server_config.get("annotations"),
                    remote_tool_name,
                ),
                CODE_RESULT_KEY: mcp_code_result,
            }
            output_schema = getattr(remote_tool, "outputSchema", None)
            if isinstance(output_schema, dict):
                metadata[OUTPUT_SCHEMA_KEY] = output_schema
            agent_tools.append(
                AgentTool(
                    name=local_tool_name,
                    description=description,
                    parameters=parameters,
                    handler=mcp_tool_handler,
                    metadata=metadata,
                )
            )

        return agent_tools

    async def _execute_mcp_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any] | ImageToolResult:
        """Execute a tool call on an MCP server, reusing a pooled session.

        The first call to a given server pays connection setup cost (spawn
        subprocess / open SSE / open HTTP stream). Every subsequent call to
        the same server reuses that same session — no reconnect, no
        re-``initialize()``. If the cached session turns out to be dead
        (broken pipe, closed transport, etc.), it's dropped so the *next*
        call transparently reconnects instead of staying wedged.
        """
        server_config = self.servers[server_name]
        transport = server_config.get("transport", "stdio").lower()

        if not self.is_server_enabled(server_name):
            return {
                "error": f"MCP server '{server_name}' is disabled",
                "error_type": "ServerDisabled",
                "server": server_name,
                "tool": tool_name,
            }

        if not self.is_tool_enabled(server_name, tool_name):
            return {
                "error": (
                    f"MCP tool '{tool_name}' on server '{server_name}' is disabled"
                ),
                "error_type": "ToolDisabled",
                "server": server_name,
                "tool": tool_name,
            }

        if transport not in ("stdio", "sse", "http", "streamable_http"):
            return {
                "error": f"Unsupported transport: {transport}",
                "supported": ["stdio", "sse", "http"],
                "server": server_name,
                "tool": tool_name,
            }

        try:
            session = await self._get_session(server_name)
            return await self._call_tool_on_cached_session(
                session, server_name, tool_name, arguments
            )
        except Exception as exc:
            # Drop the (possibly broken) cached session/tool list so the
            # next call gets a fresh connection instead of repeating the
            # same failure forever.
            self.sessions.pop(server_name, None)
            self._server_tool_lists.pop(server_name, None)
            return {
                "error": str(exc),
                "error_type": type(exc).__name__,
                "server": server_name,
                "tool": tool_name,
                "transport": transport,
                "server_target": self._server_target(server_config),
                "arguments": arguments,
            }

    async def _get_session(self, server_name: str) -> "ClientSession":
        """Return the pooled session for ``server_name``, connecting once.

        Connections are entered into ``self._exit_stack`` so they stay open
        until ``cleanup()``/``aclose()`` tears them down, instead of closing
        at the end of an ``async with`` block like the previous per-call
        implementation did.
        """
        existing = self.sessions.get(server_name)
        if existing is not None:
            return existing

        lock = self._session_locks.setdefault(server_name, asyncio.Lock())
        async with lock:
            existing = self.sessions.get(server_name)
            if existing is not None:
                return existing

            server_config = self.servers[server_name]
            transport = server_config.get("transport", "stdio").lower()

            if transport == "stdio":
                command = server_config.get("command", "node")
                args = server_config.get("args", [])
                env = server_config.get("env", {})
                server_params = StdioServerParameters(
                    command=command, args=args, env=_stdio_child_env(env)
                )
                # Route the server's stderr to a per-server log file rather
                # than the terminal (the default errlog=sys.stderr floods the
                # CLI/TUI with raw JSON logs, e.g. AxiosClient pings).
                errlog = self._open_errlog(server_name)
                read, write = await self._exit_stack.enter_async_context(
                    stdio_client(server_params, errlog=errlog)
                )
            elif transport == "sse":
                url = server_config.get("url")
                if not url:
                    raise ValueError("SSE transport requires 'url' in config")
                headers = server_config.get("headers", {})
                read, write = await self._exit_stack.enter_async_context(
                    sse_client(url, headers=headers)
                )
            elif transport in ("http", "streamable_http"):
                url = server_config.get("url")
                if not url:
                    raise ValueError("HTTP transport requires 'url' in config")
                headers = server_config.get("headers", {})
                http_client = None
                if headers:
                    import httpx

                    http_client = await self._exit_stack.enter_async_context(
                        httpx.AsyncClient(headers=headers)
                    )
                http_transport = await self._exit_stack.enter_async_context(
                    streamable_http_client(url, http_client=http_client)
                )
                read, write, _get_session_id = http_transport
            else:
                raise ValueError(f"Unsupported transport: {transport}")

            session = await self._exit_stack.enter_async_context(
                ClientSession(read, write)
            )
            await session.initialize()
            self.sessions[server_name] = session
            return session

    async def _call_tool_on_cached_session(
        self,
        session: "ClientSession",
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any] | ImageToolResult:
        """Call a tool on an already-initialized, pooled session.

        The remote tool list is fetched once per server (on first use) and
        cached, instead of re-listing tools on every single call.
        """
        tools_result = self._server_tool_lists.get(server_name)
        if tools_result is None:
            tools_result = (await session.list_tools()).tools
            self._server_tool_lists[server_name] = tools_result

        tool_found = next((t for t in tools_result if t.name == tool_name), None)
        if not tool_found:
            return {
                "error": f"Tool '{tool_name}' not found",
                "error_type": "ToolNotFound",
                "available_tools": [t.name for t in tools_result],
                "server": server_name,
                "tool": tool_name,
                "arguments": arguments,
            }

        result = await session.call_tool(tool_name, arguments)
        is_error = getattr(result, "isError", False) is True
        payload: dict[str, Any] = {
            "success": not is_error,
            "result": self._serialize_mcp_value(
                result.content if hasattr(result, "content") else result
            ),
            "tool": tool_name,
            "server": server_name,
        }
        if is_error:
            payload["is_error"] = True
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            payload["structured_content"] = self._serialize_mcp_value(structured)
        return _with_image(payload)

    async def _list_server_tools(
        self,
        server_name: str,
        server_config: dict[str, Any],
    ) -> list[Any]:
        """List available tools from an MCP server."""
        transport = server_config.get("transport", "stdio").lower()

        if transport == "stdio":
            return await self._list_stdio_tools(server_name, server_config)
        elif transport == "sse":
            return await self._list_sse_tools(server_name, server_config)
        elif transport in ("http", "streamable_http"):
            return await self._list_http_tools(server_name, server_config)
        return []

    async def _list_stdio_tools(
        self,
        server_name: str,
        server_config: dict[str, Any],
    ) -> list[Any]:
        command = server_config.get("command", "node")
        args = server_config.get("args", [])
        env = server_config.get("env", {})

        server_params = StdioServerParameters(
            command=command,
            args=args,
            env=_stdio_child_env(env),
        )

        # The server's stderr goes to its log file here too: tool discovery at
        # startup used the terminal, and a chatty server (chrome-devtools-mcp
        # prints notices on start) wrote over the full-screen TUI.
        errlog = self._open_errlog(server_name)
        async with stdio_client(server_params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return list(result.tools)

    async def _list_sse_tools(
        self,
        server_name: str,
        server_config: dict[str, Any],
    ) -> list[Any]:
        url = server_config.get("url")
        if not url:
            return []
        headers = server_config.get("headers", {})

        async with sse_client(url, headers=headers) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return list(result.tools)

    async def _list_http_tools(
        self,
        server_name: str,
        server_config: dict[str, Any],
    ) -> list[Any]:
        url = server_config.get("url")
        if not url:
            return []
        headers = server_config.get("headers", {})

        import httpx

        http_client = httpx.AsyncClient(headers=headers) if headers else None
        try:
            async with streamable_http_client(
                url,
                http_client=http_client,
            ) as transport:
                read, write, _get_session_id = transport
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    return list(result.tools)
        finally:
            if http_client is not None:
                await http_client.aclose()

    def _serialize_mcp_value(self, value: Any) -> Any:
        """Convert MCP SDK objects into JSON-serializable Python values."""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value

        if isinstance(value, list):
            return [self._serialize_mcp_value(item) for item in value]

        if isinstance(value, tuple):
            return [self._serialize_mcp_value(item) for item in value]

        if isinstance(value, dict):
            return {
                str(key): self._serialize_mcp_value(item) for key, item in value.items()
            }

        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            return self._serialize_mcp_value(model_dump())

        if hasattr(value, "__dict__"):
            return self._serialize_mcp_value(vars(value))

        return str(value)

    def _server_target(self, server_config: dict[str, Any]) -> str:
        """Return a human-readable target for a server config."""
        transport = server_config.get("transport", "stdio").lower()
        if transport == "stdio":
            command = server_config.get("command", "")
            args = server_config.get("args", [])
            return " ".join([str(command), *[str(arg) for arg in args]]).strip()
        return str(server_config.get("url", ""))

    @staticmethod
    def _safe_tool_name_part(value: str) -> str:
        """Normalize a tool-name component for LLM provider compatibility."""
        normalized = re.sub(r"[^a-zA-Z0-9_-]+", "_", value).strip("_")
        return normalized or "tool"

    def _open_errlog(self, server_name: str) -> Any:
        """Open (or reuse) the per-server stderr log file.

        The MCP stdio transport pipes the subprocess's stderr to ``errlog``
        (default ``sys.stderr``), which leaks raw JSON logs straight into
        the terminal and tears the TUI render. Route it to
        ``~/.phoson/logs/mcp/<server>.log`` instead, or to ``os.devnull``
        if the log path is unwritable — never to the terminal.
        """
        existing = self._errlog_files.get(server_name)
        if existing is not None:
            return existing
        safe = self._safe_tool_name_part(server_name)
        path = Path.home() / ".phoson" / "logs" / "mcp" / f"{safe}.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a", encoding="utf-8")
        except Exception:  # noqa: BLE001 - never fall back to the terminal
            # Writing to the terminal would tear the TUI; drop the output.
            fh = open(os.devnull, "w", encoding="utf-8")
        self._errlog_files[server_name] = fh
        return fh

    def _close_errlogs(self) -> None:
        for fh in self._errlog_files.values():
            if fh is not None and fh is not sys.stderr:
                try:
                    fh.close()
                except Exception:  # noqa: BLE001
                    pass
        self._errlog_files.clear()

    def is_server_enabled(self, server_name: str) -> bool:
        """Return whether ``server_name`` is active (default: enabled).

        An explicit ``"enabled": false`` in the server's config disables the
        whole server: none of its tools are discovered or exposed.
        """
        return bool(self.servers.get(server_name, {}).get("enabled", True))

    def is_tool_enabled(self, server_name: str, remote_tool_name: str) -> bool:
        """Return whether a single remote tool of a server is active.

        The per-tool map is ``server_config["tools"][remote_name]``. A missing
        map (or a missing entry) means *enabled* — only an explicit
        ``false`` turns a tool off.
        """
        server_config = self.servers.get(server_name, {})
        tools_map = server_config.get("tools") or {}
        return bool(tools_map.get(remote_tool_name, True))

    def get_tools(self) -> list[AgentTool]:
        """Return tools from all configured MCP servers."""
        return self.tools_cache

    def cleanup(self) -> None:
        """Cleanup MCP server connections.

        Pooled sessions hold real async resources (subprocesses, SSE/HTTP
        streams) that must be torn down with an awaited ``AsyncExitStack``.
        This sync hook only manages that when it's safe to spin up a
        throwaway event loop (no loop already running). When called from
        inside an async context (e.g. the CLI), prefer awaiting
        :meth:`aclose` directly before/instead of this method — otherwise
        connections are dropped from bookkeeping without being closed.
        """
        try:
            asyncio.get_running_loop()
            running_loop = True
        except RuntimeError:
            running_loop = False

        if not running_loop:
            try:
                asyncio.run(self._exit_stack.aclose())
            except Exception:
                pass
            self._exit_stack = AsyncExitStack()

        self._close_errlogs()
        self.sessions.clear()
        self._server_tool_lists.clear()
        self.tools_cache.clear()
        self._initialized = False

    async def aclose(self) -> None:
        """Async, awaitable teardown of every pooled MCP connection.

        Prefer this over :meth:`cleanup` when already inside an event loop.
        """
        await self._exit_stack.aclose()
        self._exit_stack = AsyncExitStack()
        self._close_errlogs()
        self.sessions.clear()
        self._server_tool_lists.clear()
        self.tools_cache.clear()
        self._initialized = False


def create_plugin() -> MCPPlugin:
    """Factory function to create an MCP plugin instance."""
    return MCPPlugin()
