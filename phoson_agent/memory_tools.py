"""Memory tools backed by the CLI's shared, atomic Markdown memory API."""

from typing import Any
from pathlib import Path
from collections.abc import Callable

from phoson_cli import memory as memory_api
from phoson_agent.tool import tool

#: Resolution order for the project scope root. ``cwd_provider`` is a
#: zero-argument callable (the controller injects one bound to the *active*
#: session) and wins over the ``workspace`` snapshot: sessions can be
#: loaded, created or moved without rebuilding the engine, so a snapshot
#: left behind by the previous session would silently scope memories to
#: the wrong project.
_RESOLVE_ORDER = ("cwd_provider", "workspace")


def _resolve_workspace(
    workspace: str | None, provider: Callable[[], Any] | None
) -> str | None:
    if provider is not None and callable(provider):
        try:
            value = provider()
        except Exception:  # noqa: BLE001 - a broken provider falls back
            value = None
        if value is not None and str(value).strip():
            return str(value)
    return workspace


def memory_tools() -> list[Any]:
    """Create memory tools; project operations require a resolvable workspace."""

    def project(workspace: str | None, provider: Callable[[], Any] | None) -> Path:
        resolved = _resolve_workspace(workspace, provider)
        if resolved is None or not str(resolved).strip():
            raise ValueError("memory tools require a workspace")
        return Path(resolved)

    def project_or_none(
        scope: str,
        workspace: str | None,
        provider: Callable[[], Any] | None,
    ) -> Path | None:
        return project(workspace, provider) if scope == "project" else None

    @tool(parallel_safe=True, inject=[*_RESOLVE_ORDER])
    def memory_list(
        scope: str = "project",
        workspace: str | None = None,
        cwd_provider: Callable[[], Any] | None = None,
    ) -> dict[str, list[str]]:
        """List saved memory names in global or current project scope."""
        return {
            "names": [
                p.stem
                for p in memory_api.list_memories(
                    scope, project=project_or_none(scope, workspace, cwd_provider)
                )
            ]
        }

    @tool(parallel_safe=True, inject=[*_RESOLVE_ORDER])
    def memory_read(
        name: str,
        scope: str = "project",
        workspace: str | None = None,
        cwd_provider: Callable[[], Any] | None = None,
    ) -> str:
        """Read a memory by name from global or current project scope."""
        try:
            return memory_api.read_memory(
                name,
                scope,
                project=project_or_none(scope, workspace, cwd_provider),
            )
        except FileNotFoundError:
            return "Memory not found."
        except UnicodeError:
            return (
                f"Memory '{name}' is not valid UTF-8 and cannot be read. "
                "Fix or delete it with /memory."
            )

    @tool(inject=[*_RESOLVE_ORDER])
    def memory_write(
        name: str,
        content: str,
        scope: str = "project",
        workspace: str | None = None,
        cwd_provider: Callable[[], Any] | None = None,
    ) -> str:
        """Save non-secret durable information to memory. Never store credentials."""
        memory_api.write_memory(
            name,
            content,
            scope,
            project=project_or_none(scope, workspace, cwd_provider),
        )
        return f"Saved memory '{name}' ({scope})."

    @tool(inject=[*_RESOLVE_ORDER])
    def memory_delete(
        name: str,
        scope: str = "project",
        workspace: str | None = None,
        cwd_provider: Callable[[], Any] | None = None,
    ) -> str:
        """Delete a memory by name from global or current project scope."""
        try:
            memory_api.delete_memory(
                name,
                scope,
                project=project_or_none(scope, workspace, cwd_provider),
            )
            return f"Deleted memory '{name}'."
        except FileNotFoundError:
            return "Memory not found."

    return [memory_list, memory_read, memory_write, memory_delete]
