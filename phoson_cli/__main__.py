"""Entry point for the Phoson CLI application.

Argument parsing is centralized in :func:`parse_args` — a pure function
over an argv list returning a :class:`CliOptions` dataclass — so every
flag is unit-testable without spawning a process (IMPROVEMENTS.md D5).
Manual parsing is deliberate: typer/click would add a dependency against
the "minimal" philosophy.
"""

import os
import sys
import uuid
import shlex
import shutil
import asyncio
import subprocess
from typing import NoReturn
from pathlib import Path
from dataclasses import dataclass

from phoson_cli import warnings_hook
from phoson_cli.trace import TraceWriter, trace_enabled
from phoson_cli.config import (
    PhosonConfig,
    PhosonConfigError,
    PhosonKeyBindingsError,
    build_chat,
    load_config,
    has_configured_provider,
)
from phoson_cli.models import normalize_provider
from phoson_cli._version import get_current_version
from phoson_cli.terminal import stream_is_tty, cursor_output_capable
from phoson_cli.oneshot_io import (
    write_json,
    user_content,
    error_payload,
    stdin_is_piped,
    success_payload,
    read_piped_context,
    wait_notice_printer,
)

# Heavy front ends, the setup wizard and the updater are imported lazily so
# that ``import phoson_cli.__main__`` — and the ``--help``/``--version`` fast
# paths — never drag in prompt_toolkit/rich. The functions below stay real
# module globals (so tests can monkeypatch them); ``__getattr__`` (PEP 562)
# supplies the lazily-imported classes on first attribute access.


def perform_self_update(*args, **kwargs):
    """Coroutine factory for the self-update flow (updater imported lazily)."""
    from phoson_cli.updater import perform_self_update as _impl

    return _impl(*args, **kwargs)


def run_install_wizard(*args, **kwargs):
    """Coroutine factory for the setup wizard (installer imported lazily)."""
    from phoson_cli.installer import run_install_wizard as _impl

    return _impl(*args, **kwargs)


def setup_cancelled_type():
    """Lazily import the wizard's cancellation exception type."""
    from phoson_cli.installer import SetupCancelled as _impl

    return _impl


def __getattr__(name: str):
    """Lazily resolve the front-end classes (PEP 562)."""
    if name == "PhosonRepl":
        from phoson_cli.repl import PhosonRepl

        return PhosonRepl
    if name == "PhosonApp":
        from phoson_cli.fullscreen.app import PhosonApp

        return PhosonApp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve(name: str):
    """Return a lazily-imported class, honouring monkeypatched globals.

    ``__getattr__`` provides the real class on first access; a test that
    monkeypatches the name onto this module takes precedence. Reading through
    ``getattr`` (rather than importing into a local) is what keeps those
    monkeypatch targets effective inside :func:`_run_cli`.
    """
    return getattr(sys.modules[__name__], name)


_USAGE = """\
phoson-cli [options] [task]

Interactive agent CLI. The default interactive front end is the
full-screen TUI; use --classic for the line-by-line REPL.

One-shot mode (no REPL, no session — for scripts and CI):
  phoson-cli "fix the failing tests"      # positional task
  phoson-cli -p "summarize this repo"     # --print flag
  echo "explain the CI failure" | phoson-cli   # piped stdin
  make 2>&1 | phoson-cli -p "why does this fail?"   # task + piped context
  phoson-cli -p --json "list the TODOs" | jq .content

  Exit codes: 0 done, 1 error (including configuration), 2 usage error,
  124 wall-clock budget exceeded (PHOSON_RUN_BUDGET_SECONDS).

Options:
  -p, --print          Print the final answer and exit (one-shot mode)
  --json               One-shot: print one JSON object (content, cost,
                       usage; or the error) on stdout instead of the answer
  --no-stdin           One-shot: do not read piped stdin as context for the
                       task. Use it when stdin is inherited rather than meant
                       for phoson-cli: shell loops (while read ...; do
                       phoson-cli ...; done < file) or callers whose stdin
                       never closes
  --auto               One-shot: run tools that would ask (programs, code,
                       deletes) instead of refusing them
  --yolo               Never ask for permission: every tool that would ask
                       runs (deny rules still block; bash safe_mode is off)
  --version            Show the version and exit
  --model <id>         Override the model for this run
  --provider <id>      Override the provider for this run
  --theme <name>       Override the theme: system, dark, light, ansi, no-color,
                       a palette (dracula, nord, ...) or a JSON theme (/theme list)
  --max-turns <n>      Override max_iterations for this run
  --session <id>       Resume a saved session by id (prefix match works)
  --resume <id>        Alias for --session
  --name <agent>       Run as a named agent other windows can message
                       (peer_ask / peer_send, /peers, /tell)
  --team <team>        Peer team for --name (default: "default")
  --trace              One-shot only: emit a JSON line per agent event
                       (tool calls, steps, final/error) to stderr
  --classic            Use the classic line-by-line REPL
  --no-fullscreen      Alias for --classic
  --setup              Run the setup wizard
  --self-update        Check for and install CLI updates
  --uninstall          Uninstall phoson-cli
  --install-plugin <source>  Install and enable a community plugin (alias)
  -y, --yes            Skip the confirmations (plugin install/update only)
  plugin <command>     Manage plugins (see `phoson-cli plugin help`):
                       install, uninstall, update, list, info, enable,
                       disable, doctor, config, new, validate
  bg list              List saved sessions with run status (read-only)
  bridge               Serve the JSON-RPC protocol (NDJSON) on stdin/stdout for
                       a GUI client such as Phoson Desktop
  serve [options]      Serve this machine to paired devices (Phoson Desktop
                       in remote mode, the mobile app); see `serve --help`
  remote pair|devices|revoke <id>
                       Pair, list or revoke remote devices
  extras [list|install|remove] <name>
                       Optional features that need extra packages (speech
                       to text, Computer Use, SSH, memory backends, provider
                       SDKs), installed into ~/.phoson/extras
  -h, --help           Show this help and exit
"""


@dataclass
class CliOptions:
    """Parsed CLI arguments (IMPROVEMENTS.md D5)."""

    version: bool = False
    self_update: bool = False
    uninstall: bool = False
    setup: bool = False
    classic: bool = False
    print_mode: bool = False
    json_output: bool = False
    no_stdin: bool = False
    #: Piped stdin attached to an explicit one-shot task (``cmd | phoson -p``).
    piped_context: str | None = None
    model: str | None = None
    provider: str | None = None
    theme: str | None = None
    max_turns: int | None = None
    session: str | None = None
    peer_name: str | None = None
    peer_team: str | None = None
    trace: bool = False
    task: str | None = None
    plugin_args: list[str] | None = None
    mcp_args: list[str] | None = None
    bg_args: list[str] | None = None
    extras_args: list[str] | None = None
    bridge: bool = False
    serve_args: list[str] | None = None
    remote_args: list[str] | None = None
    assume_yes: bool = False
    auto: bool = False
    yolo: bool = False


def _fail(message: str) -> NoReturn:
    """Print a usage error and exit 2 (argparse-compatible behavior)."""
    if "--trace" in sys.argv[1:] or trace_enabled():
        TraceWriter().error(message, code="usage_error")
    else:
        print(f"phoson-cli: {message}", file=sys.stderr)
    sys.exit(2)


def _take_value(argv: list[str], i: int, flag: str) -> str:
    """Return the value following ``flag`` at position ``i`` (or fail)."""
    if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
        _fail(f"option {flag} requires a value")
    return argv[i + 1]


def _parse_max_turns(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        _fail(f"option --max-turns expects a positive integer, got {value!r}")
    if n <= 0:
        _fail(f"option --max-turns expects a positive integer, got {value!r}")
    return n


def parse_args(argv: list[str]) -> CliOptions:
    """Parse *argv* (without the program name) into :class:`CliOptions`.

    Stdin is deliberately resolved later, after immediate actions have
    dispatched. Unknown flags, missing values and bad numbers exit 2 with
    a message (argparse-compatible behavior).
    """
    options = CliOptions()
    task_parts: list[str] = []

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "plugin":
            plugin_args = argv[i + 1 :]
            if "--yes" in plugin_args or "-y" in plugin_args:
                options.assume_yes = True
                plugin_args = [
                    value for value in plugin_args if value not in {"--yes", "-y"}
                ]
            options.plugin_args = plugin_args
            break
        if arg == "mcp":
            options.mcp_args = argv[i + 1 :]
            break
        if arg == "bg":
            options.bg_args = argv[i + 1 :]
            break
        if arg == "extras":
            options.extras_args = argv[i + 1 :]
            break
        if arg == "bridge":
            options.bridge = True
            break
        if arg == "serve":
            options.serve_args = argv[i + 1 :]
            break
        if arg == "remote":
            options.remote_args = argv[i + 1 :]
            break
        if arg in {"-h", "--help"}:
            print(_USAGE)
            sys.exit(0)
        elif arg == "--version":
            options.version = True
        elif arg == "--self-update":
            options.self_update = True
        elif arg == "--uninstall":
            options.uninstall = True
        elif arg in {"--install", "--setup"}:
            options.setup = True
        elif arg in {"-y", "--yes"}:
            options.assume_yes = True
        elif arg == "--install-plugin":
            options.plugin_args = ["install", _take_value(argv, i, arg)]
            i += 1
        elif arg in {"--classic", "--no-fullscreen"}:
            options.classic = True
        elif arg in {"-p", "--print"}:
            options.print_mode = True
        elif arg == "--json":
            options.json_output = True
        elif arg == "--no-stdin":
            options.no_stdin = True
        elif arg == "--auto":
            options.auto = True
        elif arg == "--yolo":
            options.yolo = True
        elif arg == "--trace":
            options.trace = True
        elif arg in {
            "--model",
            "--provider",
            "--theme",
            "--max-turns",
            "--session",
            "--resume",
            "--name",
            "--team",
        }:
            value = _take_value(argv, i, arg)
            i += 1
            if arg == "--model":
                options.model = value
            elif arg == "--provider":
                options.provider = value
            elif arg == "--theme":
                options.theme = value.strip().lower()
                if not options.theme:
                    _fail("option --theme requires a non-empty value")
            elif arg in {"--name", "--team"}:
                from phoson_plugin_peers.storage import PeerError, normalize_name

                what = "agent name" if arg == "--name" else "team name"
                try:
                    normalized = normalize_name(value, what)
                except PeerError as exc:
                    _fail(f"option {arg}: {exc}")
                if arg == "--name":
                    options.peer_name = normalized
                else:
                    options.peer_team = normalized
            elif arg in {"--session", "--resume"}:
                options.session = value.strip()
                if not options.session:
                    _fail(f"option {arg} requires a non-empty id")
            else:
                options.max_turns = _parse_max_turns(value)
        elif arg.startswith("-") and arg != "-":
            _fail(f"unknown option: {arg}")
        else:
            task_parts.append(arg)
        i += 1

    options.task = " ".join(task_parts) if task_parts else None
    return options


def _resolve_task(options: CliOptions, trace_writer: TraceWriter | None = None) -> None:
    """Resolve piped input only after non-agent actions have returned."""

    def fail(message: str) -> NoReturn:
        if trace_writer is not None:
            trace_writer.error(message, code="input_error")
        elif not options.json_output:
            print(f"Error: {message}", file=sys.stderr)
        if options.json_output:
            write_json(error_payload(message, code="input_error"))
        sys.exit(1)

    if options.task is not None:
        if not options.no_stdin and stdin_is_piped():
            _attach_piped_context(options, trace_writer)
        return
    if options.no_stdin or stream_is_tty(sys.stdin):
        if options.print_mode:
            fail("-p/--print needs a task argument or piped stdin.")
        return
    try:
        reader = getattr(sys.stdin, "read", None)
        if not callable(reader):
            raise AttributeError("stdin has no readable stream")
        raw = reader()
        if not isinstance(raw, str):
            raise TypeError("stdin did not return text")
        task = raw.strip()
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        fail(f"could not read stdin: {exc}")
    if not task:
        if options.print_mode:
            fail("-p/--print received empty stdin.")
        else:
            fail(
                "stdin was empty; provide a task argument or run from an "
                "interactive terminal."
            )
    options.task = task


def _attach_piped_context(
    options: CliOptions, trace_writer: TraceWriter | None
) -> None:
    """Attach piped stdin to the one-shot task as context (``cmd | phoson -p "…"``).

    The task stands on its own, so a stdin that cannot be read is reported
    and skipped rather than failing the run.
    """
    assert options.task is not None

    def notice(message: str) -> None:
        if trace_writer is not None:
            trace_writer.diagnostic(message, source="stdin")
        else:
            print(f"phoson-cli: {message}", file=sys.stderr)

    try:
        context, omitted = read_piped_context(
            on_wait=None if trace_writer is not None else wait_notice_printer()
        )
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        notice(f"could not read piped stdin ({exc}); running the task without it.")
        return
    context = context.rstrip()
    if not context.strip():
        return
    if omitted:
        notice(
            f"piped stdin is long: {omitted} characters from the middle were "
            "left out (the start and the end are kept)."
        )
    options.piped_context = context


def _require_interactive_stdin(action: str) -> None:
    """Reject prompt-driven actions before they can consume redirected stdin."""
    if stream_is_tty(sys.stdin):
        return
    print(
        f"Error: {action} requires an interactive terminal; re-run it from a TTY.",
        file=sys.stderr,
    )
    sys.exit(1)


def _apply_overrides(config: PhosonConfig, options: CliOptions) -> None:
    """Apply the one-off CLI overrides on top of the loaded config (D5).

    Precedence: flag > environment > config.toml > default. The config object is
    mutated in place (it is a dataclass, not persisted back to disk).
    """
    if options.provider:
        config.provider = normalize_provider(options.provider)
        config._provider_source = "cli"
    if options.model:
        config.model = options.model
    if options.theme:
        config.theme = options.theme
        config.cli_theme = options.theme
    if options.max_turns is not None:
        config.max_iterations = options.max_turns
    if options.yolo:
        config.yolo = True
    if options.peer_name:
        config.peer_name = options.peer_name
    if options.peer_team:
        config.peer_team = options.peer_team


def _check_peer_name_free(config: PhosonConfig) -> None:
    """Exit with a clear error when ``--name`` is held by a live window."""
    from phoson_plugin_peers.storage import PeerError, PeerStore

    try:
        store = PeerStore(config.peers_data_dir, config.peer_team or "default")
        current = store.live(config.peer_name)
    except (OSError, PeerError) as exc:
        print(f"Error: cannot use --name {config.peer_name!r}: {exc}", file=sys.stderr)
        sys.exit(1)
    if current is not None and current.pid != os.getpid():
        print(
            f"Error: agent name {config.peer_name!r} is already in use on team "
            f"{store.team!r} (pid {current.pid}, {current.cwd or 'unknown cwd'}). "
            "Pick another --name.",
            file=sys.stderr,
        )
        sys.exit(1)


class _CliThemeError(ValueError):
    pass


async def _resume_session(repl, query: str) -> str | None:
    """Resolve *query* (session-id prefix) and load that session.

    Mirrors ``/resume``: prefix match, ambiguity reported. Returns ``None``
    when a session was loaded, else the friendly error to show. The caller
    prints it once the output guard has handed stderr back — printing here
    would land in the guard's log, and the CLI would exit 1 silently.
    """
    sessions = await repl.storage.list_meta(cwd=str(Path.cwd()))
    matches = [s for s in sessions if str(s.id).startswith(query)]
    if not matches:
        # Sessions are scoped to the directory they started in: point at the
        # right one instead of claiming the session does not exist.
        elsewhere = [
            s
            for s in await repl.storage.list_meta()
            if str(s.id).startswith(query) and getattr(s, "cwd", None)
        ]
        if len(elsewhere) == 1:
            other = elsewhere[0]
            return (
                f"Error: session {str(other.id)[:8]} belongs to {other.cwd}. "
                f"Resume it from there:\n  cd {shlex.quote(other.cwd)} "
                f"&& phoson-cli --session {str(other.id)[:8]}"
            )
        return (
            f"Error: no session matching {query!r} in this directory. "
            "Resume interactively and run /sessions to list them."
        )
    if len(matches) > 1:
        lines = [f"Error: {len(matches)} sessions match {query!r}; be more specific:"]
        for session in matches[:10]:
            title = getattr(session, "title", None) or "(untitled)"
            lines.append(f"  {str(session.id)[:8]}  [{title}]")
        return "\n".join(lines)
    session_id = str(matches[0].id)
    ok = await repl.load_session(session_id)
    if not ok:
        return f"Error: could not load session {session_id[:8]}."
    return None


def _print_resume_hint(repl) -> None:
    """Print the command that resumes this session (interactive exit only).

    Silent when nothing was ever sent (no session was created) — matching the
    lazy-session behaviour — and never shown in one-shot mode, which returns
    before this point.
    """
    if repl is None:
        return
    controller = getattr(repl, "_controller", None)
    if controller is None or not getattr(controller, "session_started", False):
        return
    session_id = (getattr(repl.tree, "session_id", "") or "").strip()
    if not session_id:
        return
    print(f"\nTo resume run: phoson-cli --session {session_id[:8]}")


async def _run_classic(repl, session: str | None) -> str | None:
    """Resume *session* (when given) then run the classic REPL, one event loop.

    Loading and running must share a loop: the controller holds asyncio
    primitives that would otherwise bind to a throwaway loop and fail on the
    real one. Returns the resume error when the requested session could not
    be loaded, else ``None``.
    """
    if session and (error := await _resume_session(repl, session)):
        await repl.shutdown()
        return error
    try:
        await repl.run()
    finally:
        # R2: a crash out of the REPL must still stop MCP servers, plugins
        # and background tasks (shutdown is idempotent).
        shutdown = getattr(repl, "shutdown", None)
        if shutdown is not None:
            await shutdown()
    return None


async def _run_fullscreen(app, session: str | None) -> str | None:
    """Resume *session* (when given) then run the full-screen app, one loop."""
    if session and (error := await _resume_session(app.session, session)):
        await app.session.shutdown()
        return error
    await app.run_async()
    return None


def _prepare_cli_theme(config: PhosonConfig):
    """Classify a CLI theme using built-in and JSON themes only."""
    from phoson_cli.theme import load_theme, default_theme_registry

    registry = default_theme_registry()
    requested = config.cli_theme or ""
    theme = registry.get(requested)
    deferred = theme is None
    if deferred:
        # Keep constructors quiet until the normal runtime plugin load can
        # decide whether the name is plugin-contributed.
        theme = load_theme(None, registry=registry)
    else:
        theme = load_theme(config.theme, registry=registry, cli_value=requested)
    config._startup_theme_registry = registry
    config._startup_theme = theme
    config._cli_theme_deferred = deferred
    return registry


def _validate_runtime_cli_theme(config: PhosonConfig, registry):
    """Validate a deferred CLI theme against one runtime's loaded plugins."""
    from phoson_cli.theme import resolve_runtime_theme

    requested = config.cli_theme
    if requested and registry.get(requested) is None:
        raise _CliThemeError(
            "option --theme expects one of "
            f"{', '.join(registry.valid_names())}, got {requested!r}"
        )
    return resolve_runtime_theme(config, registry)


def _should_use_classic(options: CliOptions) -> bool:
    """Whether the interactive session runs the classic REPL (D2/D5).

    Explicit ``--classic``/``--no-fullscreen`` always wins. Otherwise the
    classic front end is selected as a degraded mode when the terminal
    cannot do full-screen (``TERM`` unset or ``dumb``) — the full-screen
    ``Application`` needs a real TTY with cursor/alternate-screen
    capabilities. Both stdin and stdout must be TTYs; piped stdin is resolved
    as one-shot input before front-end selection, while redirected stdout
    degrades to the line-oriented frontend.
    """
    if options.classic:
        return True
    return not (stream_is_tty(sys.stdin) and cursor_output_capable(sys.stdout))


def _maybe_offer_theme_suggestion(config: PhosonConfig, options: CliOptions) -> None:
    """First-run light/dark theme suggestion (IMPROVEMENTS.md E4).

    Since T-8 the default tier is ``system`` — it inherits the terminal's
    own colors, so there is nothing to suggest or ask. Kept as a no-op
    for the flag/env plumbing; a persisted ``dark``/``light`` choice from
    before T-8 still applies as-is.
    """
    if options.theme is not None:
        return
    from phoson_cli.config import has_persisted_theme

    if has_persisted_theme():
        return
    # T-8: the system tier resolves light/dark in the terminal itself.
    return


_PLUGIN_HELP = """\
phoson-cli plugin <command>

Install and manage community plugins (each in ~/.phoson/plugins/<id>/):
  install <source>     Install from PyPI (name[==ver]), a Git source
                       (github:owner/repo@tag, git:https://...@ref) or a
                       local directory; shows the manifest for review first
  uninstall <id>       Remove the plugin's files, config and lock entry
                       (alias: remove)
  update <id>          Reinstall from the recorded source (re-resolves Git refs)
  list                 Configured plugins with version and description
  info <id>            Manifest, capabilities, source and install location
  enable <id> / disable <id>
  doctor <id>          Load without initializing; check it against its manifest
  config <id>          Show its settings: value, source (config/env/default),
                       type and description from the manifest
  config <id> set <key> <value>
                       Validate against the manifest and save to config.toml
                       (arrays/objects as JSON)
  config <id> unset <key>

Author plugins:
  new <id> [--dir D]   Scaffold a plugin project (manifest, tool, command, tests)
  validate [path] [--load]
                       Check a plugin source tree; --load also imports it

Options:
  -y, --yes            Skip install/update confirmations
"""


def _confirm(prompt: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not stream_is_tty(sys.stdin):
        print("Cancelled. Re-run with --yes to proceed non-interactively.")
        return False
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.")
        return False
    if answer not in {"y", "yes"}:
        print("Cancelled.")
        return False
    return True


def _review_callback(assume_yes: bool):
    def confirm(review) -> bool:
        print()
        for line in review.lines():
            print(line)
        print()
        return _confirm("Install this plugin?", assume_yes=assume_yes)

    return confirm


def _pop_option(args: list[str], name: str) -> tuple[list[str], str | None]:
    """Remove ``name <value>`` from *args*; return the rest and the value."""
    if name not in args:
        return args, None
    index = args.index(name)
    if index + 1 >= len(args):
        _fail(f"{name} requires a value")
    return args[:index] + args[index + 2 :], args[index + 1]


def _run_project_mcp_command(args: list[str]) -> int:
    """Review and manage explicit approval for project-local MCP servers."""
    import json

    from phoson_plugin_mcp import _plugin

    rest, project_arg = _pop_option(args, "--project")
    project = Path(project_arg or ".").expanduser().resolve()
    if not project.is_dir():
        print(f"Project directory does not exist: {project}")
        return 1
    if not rest or rest[0] != "project" or len(rest) < 2:
        print("Usage: mcp project review|approve|revoke [server] [--project PATH]")
        return 1
    action = rest[1]
    config_path = project / ".phoson" / "mcps.json"
    try:
        config = json.loads(config_path.read_text())
        servers = config.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("invalid mcpServers")
    except (OSError, ValueError, AttributeError) as exc:
        print(f"Cannot read project MCP config: {exc}")
        return 1

    def redact(value, secret_next=False):
        if isinstance(value, dict):
            return {
                k: ("[redacted]" if k.lower() in {"env", "environment"} else redact(v))
                for k, v in value.items()
            }
        if isinstance(value, list):
            result, hide = [], False
            for item in value:
                result.append("[redacted]" if hide else redact(item))
                hide = isinstance(item, str) and (
                    item.startswith("--")
                    and any(
                        s in item.lower()
                        for s in ("key", "token", "secret", "password")
                    )
                )
            return result
        if isinstance(value, str) and any(
            s in value.lower() for s in ("--token=", "--api-key=")
        ):
            return "[redacted]"
        return value

    if action == "review":
        print(json.dumps(redact(servers), indent=2))
        return 0
    if len(rest) < 3 or rest[2] not in servers:
        print("Project MCP server not found")
        return 1
    name = rest[2]
    if action == "approve":
        if not stream_is_tty(sys.stdin):
            print("Approval requires an interactive terminal")
            return 1
        print(f"Project MCP server: {name}")
        print(json.dumps(redact(servers[name]), indent=2))
        if input("Approve this server? [y/N] ").strip().lower() not in {"y", "yes"}:
            return 1
        try:
            _plugin.approve_project_mcp(project, name, servers[name])
        except (OSError, ValueError) as exc:
            print(f"Could not approve {name}: {exc}")
            return 1
        print(f"Approved {name}")
        return 0
    if action == "revoke":
        if _plugin.revoke_project_mcp(project, name):
            print(f"Revoked {name}")
        else:
            print(f"No approval found for {name}")
        return 0
    print("Unknown project MCP command")
    return 1


def _run_plugin_command(
    args: list[str], config: PhosonConfig, *, assume_yes: bool = False
) -> int:
    """Run a non-interactive plugin management or authoring command."""
    from phoson_cli.plugin_dev import (
        scaffold_plugin,
        validate_plugin_source,
    )
    from phoson_cli.plugin_manager import (
        plugin_info,
        doctor_plugin,
        enable_plugin,
        update_plugin,
        disable_plugin,
        install_plugin,
        uninstall_plugin,
        set_plugin_config,
        configured_plugins,
        plugin_config_view,
        unset_plugin_config,
    )

    if not args or args[0] in {"help", "-h", "--help"}:
        print(_PLUGIN_HELP, end="")
        return 0 if args else 2
    command, *rest = args
    try:
        if command == "list" and not rest:
            entries = configured_plugins(config)
            if not entries:
                print("No community plugins configured.")
            for entry in entries:
                status = "enabled" if entry.enabled else "disabled"
                manifest = entry.manifest
                version = manifest.version if manifest else ""
                about = manifest.description if manifest else ""
                if entry.manifest_error:
                    about = "invalid manifest (see `plugin info`)"
                line = f"{status:8} {entry.name}"
                if version:
                    line += f" {version}"
                if about:
                    line += f"  — {about}"
                print(line)
            return 0
        if command == "install" and len(rest) == 1:
            source = rest[0]
            print(
                f"Installing plugin from {source!r}. Building and running a plugin "
                "executes its Python code as you."
            )
            if not _confirm("Continue?", assume_yes=assume_yes):
                return 0
            name = install_plugin(source, config, confirm=_review_callback(assume_yes))
            if name is None:
                return 0
            print(f"Installed and enabled plugin: {name}")
            return 0
        if command in {"uninstall", "remove"} and len(rest) == 1:
            result = uninstall_plugin(rest[0], config)
            print(f"Uninstalled plugin: {result.plugin_id}")
            if result.deleted is not None:
                print(f"  deleted {result.deleted}")
            if result.note:
                print(f"  note: {result.note}")
            return 0
        if command == "update" and len(rest) == 1:
            updated = update_plugin(
                rest[0], config, confirm=_review_callback(assume_yes)
            )
            if updated is not None:
                print(f"Updated plugin: {updated}")
            return 0
        if command == "info" and len(rest) == 1:
            for line in plugin_info(rest[0], config).lines():
                print(line)
            return 0
        if command == "enable" and len(rest) == 1:
            enable_plugin(rest[0], config)
            print(f"Enabled plugin: {rest[0]}")
            return 0
        if command == "disable" and len(rest) == 1:
            disable_plugin(rest[0], config)
            print(f"Disabled plugin: {rest[0]}")
            return 0
        if command == "doctor" and len(rest) == 1:
            report = doctor_plugin(rest[0], config)
            plugin = report.plugin
            if report.problems:
                print(f"Plugin {plugin.name} {plugin.version} loaded with problems:")
                for problem in report.problems:
                    print(f"  - {problem}")
                return 1
            print(f"Plugin OK: {plugin.name} {plugin.version}")
            return 0
        if command == "config" and len(rest) == 1:
            view = plugin_config_view(rest[0], config)
            for line in view.lines():
                print(line)
            return 1 if view.problems else 0
        if command == "config" and len(rest) == 4 and rest[1] == "set":
            plugin_id, _, key, raw = rest
            value, field_spec = set_plugin_config(plugin_id, key, raw, config)
            shown = "********" if field_spec.secret else repr(value)
            print(f"Set {plugin_id}.{key} = {shown}")
            if field_spec.secret:
                hint = f" or set ${field_spec.env}" if field_spec.env else ""
                print(
                    "  note: secrets are stored in plain text in config.toml; "
                    f"keep it private{hint}."
                )
            return 0
        if command == "config" and len(rest) == 3 and rest[1] == "unset":
            plugin_id, _, key = rest
            if unset_plugin_config(plugin_id, key, config):
                print(f"Unset {plugin_id}.{key}")
            else:
                print(f"{plugin_id}.{key} was not set in config.toml")
            return 0
        if command == "new" and rest:
            rest, directory = _pop_option(rest, "--dir")
            if len(rest) != 1:
                _fail("usage: phoson-cli plugin new <id> [--dir DIR]")
            root = scaffold_plugin(rest[0], Path(directory or ".").expanduser())
            print(f"Created {root}")
            print("Next: cd into it, `uv sync`, `uv run pytest`, then")
            print(
                "      `phoson-cli plugin validate .` and `phoson-cli plugin install .`"
            )
            return 0
        if command == "validate" and len(rest) <= 2:
            load = "--load" in rest
            paths = [value for value in rest if value != "--load"]
            if len(paths) > 1:
                _fail("usage: phoson-cli plugin validate [path] [--load]")
            report = validate_plugin_source(Path(paths[0] if paths else "."), load=load)
            if report.manifest is not None:
                for line in report.manifest.summary_lines():
                    print(line)
            for warning in report.warnings:
                print(f"warning: {warning}")
            for error in report.errors:
                print(f"error: {error}", file=sys.stderr)
            if report.ok:
                print("Plugin source is valid.")
                return 0
            return 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary (PluginDevError, ...)
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _fail(f"invalid plugin command: {' '.join(args)} (see `phoson-cli plugin help`)")


def self_update() -> None:
    """Upgrade phoson-cli to the latest version (with confirmation)."""
    from rich.text import Text
    from rich.console import Console

    from phoson_cli.updater import print_update_result

    console = Console(highlight=False)
    status = console.status("Installing update…", spinner="dots")

    def notify(level: str, message: str) -> None:
        if level == "info" and message.startswith("Installing update"):
            if console.is_terminal:
                status.update(Text(message, style="cyan"))
                status.start()
                return
        status.stop()
        console.print(Text(message, style="dim" if level == "info" else "yellow"))

    try:
        summary = asyncio.run(perform_self_update(assume_yes=False, notify=notify))
    except KeyboardInterrupt:
        console.print(Text("Update interrupted.", style="yellow"))
        sys.exit(130)
    finally:
        status.stop()
    print_update_result(console, summary)
    if code := getattr(summary, "exit_code", 0):
        sys.exit(code)


def uninstall() -> None:
    """Remove phoson-cli and optionally config."""
    print("Uninstalling phoson-cli...")

    from phoson_cli._frozen import is_frozen

    if is_frozen():
        from phoson_cli.binary_install import uninstall_binary, find_binary_install

        install = find_binary_install()
        if install is None:
            print(
                "This is a standalone binary that was not installed by the "
                f"phoson installer; delete it manually: {sys.executable}"
            )
        else:
            outcome = uninstall_binary(install)
            if outcome.removed_link is not None:
                print(f"Removed {outcome.removed_link}")
            if outcome.removed_root:
                print(f"Removed {install.root}")
            if outcome.pending:
                print(outcome.pending)
    else:
        result = subprocess.run(
            ["uv", "tool", "uninstall", "phoson-engine-minimal"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            print("Package uninstalled.")
        else:
            print(f"Failed to uninstall package: {result.stderr}", file=sys.stderr)

    config_dir = Path.home() / ".phoson"
    if config_dir.exists():
        response = input("Remove ~/.phoson config directory? [y/N] ")
        if response.lower() in {"y", "yes"}:
            shutil.rmtree(config_dir)
            print("Config directory removed.")


def _read_stdin_task() -> str:
    """Read a task from stdin; OSError (e.g. closed/captured stdin) → empty."""
    try:
        return sys.stdin.read().strip()
    except OSError:
        return ""


async def _run_oneshot(
    config: PhosonConfig,
    task: str,
    trace: bool = False,
    auto: bool = False,
    json_output: bool = False,
    context: str | None = None,
) -> int:
    """Run a single agent task and print the final content to stdout.

    No REPL, no session persistence — intended for scripts and CI.
    Returns 0 on success, 1 on error, 124 when the run hits its
    wall-clock budget (``PHOSON_RUN_BUDGET_SECONDS``; #141).

    When ``trace`` is set (``--trace`` / ``PHOSON_TRACE=1``) a structured
    JSON trace of the run's agent events (tool calls, steps, final/error)
    is written to stderr, so the answer on stdout stays byte-clean for
    callers while the run itself becomes observable (#139).

    With ``json_output`` (``--json``) stdout carries exactly one JSON object
    instead of the plain answer — the content, cost and token usage, or the
    error — so scripts need no text parsing. The exit code is unchanged.

    The one-shot engine carries the **same middleware chain** as the
    interactive REPL (#174/F-02): Offload → Summarizer → Permission.
    Without it the permissions policy, safe_mode and auto-compaction would
    silently not apply to one-shot runs. Because one-shot is
    non-interactive there is no confirmation callback, so an ``ask``-level
    tool fails closed (refused) rather than hanging.
    """
    import asyncio

    from phoson_agent import AgentEngine
    from phoson_cli.theme import load_theme, build_theme_registry
    from phoson_cli.runtime import build_engine_runtime
    from phoson_llm.schemas import Message, ModelConfig
    from phoson_cli.plugin_ui import NonInteractivePluginUiService
    from phoson_agent.permissions import WILDCARD_TOOL
    from phoson_cli.session_utils import (
        build_offload,
        close_plugins,
        build_summarizer,
        build_plugin_specs,
        build_system_prompt,
        engine_prompt_tools,
        model_request_options,
    )
    from phoson_cli.guard_classifier import build_permission_classifier
    from phoson_cli.trace_middleware import TraceMiddleware
    from phoson_cli.permissions_store import build_permission_middleware

    tracing = trace or trace_enabled()
    trace_writer = TraceWriter() if tracing else None
    previous_notice_printer = warnings_hook.notice_printer
    warnings_hook.notice_printer = lambda message: (
        trace_writer.diagnostic(message, source="warning")
        if trace_writer is not None
        else print(message, file=sys.stderr)
    )

    chat = None
    engine: AgentEngine | None = None
    trace_middleware: TraceMiddleware | None = None
    terminal: tuple[str, str, str, bool] | None = None
    try:
        if config.cli_theme and config._startup_theme_registry is None:
            _prepare_cli_theme(config)
        chat = build_chat(config)
        # Same runtime as the REPL (see ``runtime.py``). One-shot has no
        # confirmation service, so the permission gate fails closed for
        # ``ask`` tools — including annotated MCP tools that are not
        # read-only.
        permission = build_permission_middleware(
            on_ask=None,
            classifier=build_permission_classifier(config, lambda: chat),
            classifier_auto_allow=config.permission_classifier_auto_allow,
            classifier_timeout_s=config.permission_classifier_timeout_s,
            yolo=config.yolo,
        )
        if auto:
            # ``--auto``: this run only, like the TUI auto mode. Per-tool
            # levels and intent rules in permissions.json still win over it.
            permission.policy.levels[WILDCARD_TOOL] = "allow"
        # #139: optional structured run trace for headless one-shot. Appended
        # last (it only implements on_agent_event, so chain order is inert).
        if tracing:
            trace_middleware = TraceMiddleware(writer=trace_writer)
        runtime = build_engine_runtime(
            config,
            chat=chat,
            plugins=build_plugin_specs(config),
            offload=build_offload(config),
            summarizer=build_summarizer(config),
            permission=permission,
            main_model=config.model,
            subagent_model=config.subagent_model or config.model,
            workspace=str(Path.cwd()),
            extra_middlewares=[trace_middleware] if trace_middleware else [],
            # One-shot ends hard at max_iterations or the wall-clock budget:
            # warn the model in time to finish and answer.
            budget_notice=True,
            engine_factory=AgentEngine,
        )
        engine = runtime.engine
        theme_registry = build_theme_registry(runtime.loaded_plugins)
        try:
            active_theme = (
                _validate_runtime_cli_theme(config, theme_registry)
                if config.cli_theme
                else load_theme(config.theme, registry=theme_registry)
            )
        except _CliThemeError as exc:
            if trace_writer is not None:
                terminal = ("error", str(exc), "usage_error", False)
            elif not json_output:
                print(f"phoson-cli: {exc}", file=sys.stderr)
            if json_output:
                write_json(error_payload(str(exc), code="usage_error"))
            return 2
        # #227 phase 3: forward every permission decision to exporters (the
        # OTel plugin, when enabled) now that the plugins are loaded.
        from phoson_cli.session_utils import record_permission_decision

        permission.on_decision = lambda decision: record_permission_decision(
            getattr(engine, "_loaded_plugins", []), decision
        )
        engine.context.extra["plugin_ui"] = NonInteractivePluginUiService(
            active_theme,
            trace_writer=trace_writer,
        )
        # Note: no ``on_subagent_progress`` callback here — one-shot mode
        # has no live panel to feed (E2), and the final per-task metrics
        # still arrive in the tool output the model receives.

        # Wall-clock budget for the whole run (#141): one-shot has no Esc,
        # so a hung tool cannot be escaped interactively. ``0`` disables
        # the budget (unlimited). The teardown in ``finally`` closes
        # plugins and the chat client on the budget path too.
        run_task = asyncio.ensure_future(
            engine.run(
                [Message(role="user", content=user_content(task, context))],
                ModelConfig(
                    model=config.model,
                    system=build_system_prompt(
                        engine_prompt_tools(engine),
                        project=Path.cwd(),
                        autonomous=True,
                    ),
                    # One-shot keeps no session, but its tool loop still
                    # resends a growing history: a per-run id gives providers
                    # a stable prompt-cache / routing key for that loop.
                    session_id=f"oneshot-{uuid.uuid4().hex}",
                    # Same effort / thinking replay / output cap as the
                    # interactive loop: benchmarks run this path.
                    **model_request_options(config),
                ),
            )
        )
        budget = config.run_budget_seconds
        if budget and budget > 0:
            try:
                result = await asyncio.wait_for(run_task, timeout=budget)
            except TimeoutError:
                # wait_for has already cancelled the task and reaped it;
                # the teardown in ``finally`` still closes plugins + chat.
                message = (
                    f"run exceeded the {budget:g}s wall-clock budget "
                    "(PHOSON_RUN_BUDGET_SECONDS). Set it to 0 to disable "
                    "the budget."
                )
                if trace_writer is not None:
                    terminal = ("error", message, "timeout", False)
                elif not json_output:
                    print(f"Error: {message}", file=sys.stderr)
                if json_output:
                    write_json(error_payload(message, code="timeout"))
                return 124
        else:
            result = await run_task
        if json_output:
            write_json(success_payload(result, model=config.model))
        else:
            # Print an empty string (not ``None``) when there is no content.
            sys.stdout.write((result.final_content or "").rstrip("\n") + "\n")
            sys.stdout.flush()
        if trace_writer is not None:
            terminal = ("done", result.final_content or "", "", False)
        return 0
    except asyncio.CancelledError:
        if trace_writer is not None:
            terminal = ("error", "Run cancelled.", "cancelled", False)
        raise
    except Exception as exc:
        event = trace_middleware.terminal_error if trace_middleware else None
        message = event.message if event is not None else str(exc)
        code = (event.code or "agent_error") if event is not None else "runtime_error"
        if trace_writer is not None:
            terminal = (
                "error",
                message,
                code,
                event.retryable if event is not None else False,
            )
        elif not json_output:
            print(f"Error: {exc}", file=sys.stderr)
        if json_output:
            write_json(error_payload(message, code=code))
        return 1
    finally:
        if engine is not None:
            await close_plugins(list(getattr(engine, "_loaded_plugins", [])))
        aclose = getattr(chat, "aclose", None) if chat is not None else None
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                pass
        if trace_writer is not None and terminal is not None:
            kind, message, code, retryable = terminal
            if kind == "done":
                trace_writer.done(message)
            else:
                trace_writer.error(message, code=code, retryable=retryable)
        warnings_hook.notice_printer = previous_notice_printer


def main() -> None:
    """Run the Phoson CLI: interactive REPL, one-shot task, or setup.

    Installs the I-112 warnings hook for the whole run: internal soft-fail
    warnings (context-window / model-listing fallbacks, invalid config values)
    surface once, as a styled notice — never as a raw Python ``UserWarning``
    with file + line on stderr. ``restore()`` runs in a ``finally`` so even the
    ``sys.exit`` paths unwind it (``SystemExit`` fires ``finally``).
    """
    if sys.argv[1:2] == ["--phoson-code-worker"]:
        # Code mode worker (hidden): the standalone binary runs scripts with
        # its own bundled stdlib when no system Python is available. It owns
        # stdin/stdout as an RPC channel, so nothing else may run first.
        from phoson_agent.code_mode import worker_entry

        sys.exit(worker_entry())
    restore = warnings_hook.install()
    try:
        _run_cli()
    finally:
        restore()


def _run_cli() -> None:
    """The actual CLI body (pre-I-112 ``main``) — see :func:`main` wrapper."""
    if sys.argv[1:] == ["--self-test"]:
        # Hidden build check (release workflow, support): see phoson_cli.self_test.
        from phoson_cli.self_test import run_self_test

        sys.exit(run_self_test())
    options = parse_args(sys.argv[1:])

    if options.version:
        print(f"phoson-cli {get_current_version()}")
        return

    # Optional packages installed with `extras install` (speech to text,
    # Computer Use, provider SDKs…) live outside the CLI's own environment.
    from phoson_cli.extras import activate_extras, run_extras_command

    activate_extras()
    if options.extras_args is not None:
        sys.exit(run_extras_command(options.extras_args))
    if options.serve_args is not None:
        from phoson_bridge.cli import run_serve

        sys.exit(run_serve(options.serve_args))
    if options.remote_args is not None:
        from phoson_bridge.cli import run_remote

        sys.exit(run_remote(options.remote_args))
    if options.bridge:
        # stdout becomes the protocol channel; nothing may print before this.
        from phoson_bridge.__main__ import run as run_bridge

        run_bridge()
        return

    if options.plugin_args is not None:
        try:
            config = load_config()
        except PhosonConfigError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        status = _run_plugin_command(
            options.plugin_args, config, assume_yes=options.assume_yes
        )
        if status:
            sys.exit(status)
        return

    if options.mcp_args is not None:
        sys.exit(_run_project_mcp_command(options.mcp_args))

    if options.bg_args is not None:
        # #129: `bg` is a read-only subcommand (no daemon, no agent run) —
        # it lists local sessions with their run status.
        from phoson_cli.commands import run_bg_command

        sys.exit(run_bg_command(options.bg_args))

    if options.self_update:
        _require_interactive_stdin("--self-update")
        self_update()
        return

    if options.uninstall:
        _require_interactive_stdin("--uninstall")
        uninstall()
        return

    if options.setup:
        _require_interactive_stdin("--setup")
        try:
            config = load_config()
            asyncio.run(run_install_wizard(config))
        except PhosonConfigError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        except (setup_cancelled_type(), KeyboardInterrupt):
            # 130 = 128 + SIGINT, the conventional exit code for ^C.
            sys.exit(130)
        return

    trace_writer = TraceWriter() if options.trace or trace_enabled() else None
    _resolve_task(options, trace_writer)

    if trace_writer is not None and options.task is None:
        trace_writer.error(
            "--trace requires a one-shot task argument or piped stdin.",
            code="usage_error",
        )
        sys.exit(2)
    if options.json_output and options.task is None:
        print(
            "Error: --json requires a one-shot task argument or piped stdin.",
            file=sys.stderr,
        )
        sys.exit(2)

    if options.task is not None:
        warnings_hook.notice_printer = lambda message: (
            trace_writer.diagnostic(message, source="warning")
            if trace_writer is not None
            else print(message, file=sys.stderr)
        )

    try:
        config = load_config()
    except PhosonConfigError as exc:
        if trace_writer is not None:
            trace_writer.error(str(exc), code="config_error")
        elif not (options.json_output and options.task is not None):
            print(f"Error: {exc}", file=sys.stderr)
        if options.json_output and options.task is not None:
            write_json(error_payload(str(exc), code="config_error"))
        sys.exit(1)
    _apply_overrides(config, options)
    if options.peer_name and options.task is None:
        _check_peer_name_free(config)
    # I-112 follow-up: honour the user's warning-notice preference (config,
    # env or a previous `/warnings off`) for the whole run.
    warnings_hook.set_enabled(getattr(config, "show_warnings", True))
    if options.theme:
        _prepare_cli_theme(config)

    # One-shot mode: phoson-cli "task" | -p "task" | piped stdin.
    # Skips the interactive wizard — missing credentials surface as the
    # friendly pre-check error below, which is what scripts need.
    if options.task is not None:
        try:
            build_chat(config)
        except ValueError as exc:
            message = (
                f"{exc}. Set the provider's API key in ~/.phoson/config.toml "
                "or run: phoson-cli --setup"
            )
            if options.json_output:
                write_json(error_payload(message, code="configuration_error"))
            if trace_writer is not None:
                trace_writer.error(message, code="configuration_error")
            elif not options.json_output:
                print(f"Error: {exc}", file=sys.stderr)
                print(
                    "Set the provider's API key in ~/.phoson/config.toml "
                    "or run: phoson-cli --setup",
                    file=sys.stderr,
                )
            sys.exit(1)
        sys.exit(
            asyncio.run(
                _run_oneshot(
                    config,
                    options.task,
                    trace=options.trace,
                    auto=options.auto,
                    json_output=options.json_output,
                    context=options.piped_context,
                )
            )
        )

    config_path = Path.home() / ".phoson" / "config.toml"

    if not config_path.exists() and not has_configured_provider(config):
        print("No API keys configured. Running setup wizard...")
        try:
            asyncio.run(run_install_wizard(config))
            # Reload config after setup and re-apply the CLI overrides on top.
            config = load_config()
        except PhosonConfigError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        except (setup_cancelled_type(), KeyboardInterrupt):
            sys.exit(130)
        _apply_overrides(config, options)
        if options.theme:
            _prepare_cli_theme(config)

    # Fail fast with a friendly message instead of a traceback when the
    # active provider has no usable credential (e.g. stale config.toml).
    try:
        build_chat(config)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        print(
            "Set the provider's API key in ~/.phoson/config.toml "
            "or run: phoson-cli --setup",
            file=sys.stderr,
        )
        sys.exit(1)

    # First-run theme suggestion (E4) — before either front end is built,
    # so a confirmed theme colors the banner on this very startup.
    _maybe_offer_theme_suggestion(config, options)

    if _should_use_classic(options):
        if not options.classic:
            print(
                "Full-screen UI unavailable; using the classic REPL. Both stdin "
                "and stdout must be capable TTYs with TERM set.",
                file=sys.stderr,
            )
        repl = _resolve("PhosonRepl")(config)
        if options.theme and config._cli_theme_deferred:
            try:
                _validate_runtime_cli_theme(config, repl.theme_registry)
            except _CliThemeError as exc:
                asyncio.run(repl.shutdown())
                _fail(str(exc))
        # I-112: point the warnings hook's printer at the themed renderer so
        # notices match the front end's style (live theme; /theme re-points it).
        # getattr keeps fakes without a renderer (tests) on the plain default.
        renderer = getattr(repl, "renderer", None)
        if renderer is not None:
            warnings_hook.notice_printer = renderer.print_warn
        # Backstop: capture stray stderr (stray prints/logging) to a log
        # file + in-memory tail while the front end runs, so it cannot tear
        # the render. stdout is left alone (it is the paint/result channel).
        from phoson_cli.output_guard import OutputGuard

        guard = OutputGuard()
        guard.install()
        try:
            error = asyncio.run(_run_classic(repl, options.session))
        finally:
            guard.restore()
            warnings_hook.reset_notice_printer()
        if error:
            print(error, file=sys.stderr)
            sys.exit(1)
        _print_resume_hint(repl)
        return

    try:
        app = _resolve("PhosonApp")(config)
    except PhosonKeyBindingsError as exc:
        # A [keys] section that survived load-time validation but still
        # collides (e.g. two actions remapped onto one sequence): fail
        # with the same friendly message as every other config error.
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if options.theme and config._cli_theme_deferred:
        try:
            _validate_runtime_cli_theme(config, app.session.theme_registry)
        except _CliThemeError as exc:
            asyncio.run(app.session.shutdown())
            _fail(str(exc))
    # Backstop: capture stray stderr (stray prints/logging) to a log file +
    # in-memory tail while the front end runs, so it cannot tear the render.
    # stdout is left alone (it is the prompt_toolkit paint channel).
    from phoson_cli.output_guard import OutputGuard

    guard = OutputGuard()
    guard.install()
    try:
        error = asyncio.run(_run_fullscreen(app, options.session))
    finally:
        guard.restore()
    if error:
        print(error, file=sys.stderr)
        sys.exit(1)
    _print_resume_hint(getattr(app, "repl", None))


if __name__ == "__main__":
    main()
