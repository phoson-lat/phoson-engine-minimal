"""Command handler for the Phoson CLI.

Each slash command lives in its own ``_cmd_*`` method. The
:class:`CommandHandler` builds a dispatch table at construction time
(``{cmd_name: handler}``) so that ``handle()`` is a flat lookup rather
than a 250-line cascade of ``if/elif`` branches. The :data:`COMMAND_SPECS`
list (in :mod:`phoson_cli.command_catalog`) is the single source of truth
for command names, aliases and help strings — both ``/help`` and the
slash-completer in the REPL read from it.

To add a new command:

  1. Write ``_cmd_foo(self, cmd: Command) -> bool``.
  2. Append a :class:`CommandSpec` entry to :data:`COMMAND_SPECS`
     (``phoson_cli/command_catalog.py``).

That's it; the dispatch table picks it up automatically.
"""

import os
import re
import sys
import asyncio
import inspect
import datetime
from typing import TYPE_CHECKING, Any, Final, cast
from pathlib import Path
from collections.abc import Callable, Iterable, Awaitable

from prompt_toolkit.document import Document
from prompt_toolkit.completion import (
    Completer,
    Completion,
    CompleteEvent,
    WordCompleter,
    FuzzyCompleter,
)

from phoson_agent import CliCommandSpec, CliCommandInvocation
from phoson_llm.schemas import REASONING_EFFORTS
from phoson_llm.capabilities import refresh_openrouter_capabilities
from phoson_agent.sessions.storage_jsonl import list_session_metas

from .theme import get_theme, default_theme_registry
from .config import (
    NO_CREDENTIAL_PROVIDERS,
    save_config,
    enabled_providers_from_config,
    canonicalize_enabled_providers,
)
from .models import model_provider_for, normalize_provider
from .updater import perform_self_update
from .installer import run_install_wizard  # noqa: F401 - patched by tests / host
from .attachments import provider_compat_warning
from .command_host import CommandHost, HelpEntries, RendererCommandHost
from .model_picker import pick_model  # noqa: F401 - patched by tests / host
from .theme_picker import (  # noqa: F401 - patched by tests / host
    ThemePickerResult,
    pick_theme,
)
from .ui_protocols import SessionPort
from ._mcp_commands import _MCPSubcommands
from .file_mentions import format_file_size, iter_candidate_paths
from .model_selector import list_available_models, list_models_for_providers
from .command_catalog import (  # noqa: F401 - re-exported
    COMMANDS,
    _CMD_META,
    COMMAND_SPECS,
    _CATEGORY_ORDER,
    HELP_CATEGORIES,
    RUN_SAFE_COMMANDS,
    Command,
    CommandSpec,
    CommandCatalog,
    PluginCommandHandlerFn,
    RegisteredPluginCommand,
    parse_command,
    get_command_help,
    is_run_safe_command,
    build_command_catalog,
    get_grouped_command_help,
)
from .provider_picker import pick_provider  # noqa: F401 - patched by tests / host
from .permissions_store import load_policy

if TYPE_CHECKING:
    from phoson_agent.sessions.models import SessionMeta

    from .repl import PhosonRepl


CommandHandlerFn = Callable[["CommandHandler", "Command"], Awaitable[bool]]


class PluginCommandContext:
    """Minimal host context given to a single plugin slash-command handler."""

    def __init__(
        self,
        *,
        plugin_name: str,
        session: SessionPort,
        host: CommandHost,
    ) -> None:
        self._plugin_name = plugin_name
        self._session = session
        self._host = host

    @property
    def plugin_name(self) -> str:
        return self._plugin_name

    @property
    def cwd(self) -> Path:
        return Path.cwd()

    @property
    def session_id(self) -> str:
        return str(self._session.tree.session_id)

    @property
    def ui(self):
        """Controller-scoped UI service (or an explicit non-interactive port)."""
        return self._session.plugin_ui

    def notify(self, kind: str, message: str) -> None:
        printer = getattr(self._host, f"print_{kind}", None)
        if printer is None:
            self._host.print_error(
                f"Plugin {self.plugin_name}: invalid notice {kind!r}"
            )
            return
        printer(message)

    def prefill_prompt(self, text: str) -> bool:
        """Route a prompt prefill to the active front end.

        The host owns the input widget; a host that cannot place text in an
        editable prompt simply does not implement ``insert_prompt_text`` and
        this returns ``False`` so the plugin can fall back to a notice.
        """
        insert = getattr(self._host, "insert_prompt_text", None)
        if not callable(insert):
            return False
        try:
            insert(text)
        except Exception:  # noqa: BLE001 - a plugin must never break the REPL
            return False
        return True

    def stream_prompt_text(self, text: str) -> bool:
        """Route a live prompt preview to the active front end.

        Hosts that can repaint their prompt mid-command implement
        ``stream_prompt_text``; the rest return ``False`` here and the
        plugin falls back to one final :meth:`prefill_prompt`.
        """
        stream = getattr(self._host, "stream_prompt_text", None)
        if not callable(stream):
            return False
        try:
            stream(text)
        except Exception:  # noqa: BLE001 - a plugin must never break the REPL
            return False
        return True


class SlashCompleter(Completer):
    """Complete slash commands from native specs or a live session catalog."""

    def __init__(
        self, catalog_provider: Callable[[], CommandCatalog] | None = None
    ) -> None:
        self._catalog_provider = catalog_provider

    def _specs(self) -> tuple[CommandSpec | CliCommandSpec, ...]:
        if self._catalog_provider is None:
            return COMMAND_SPECS
        return self._catalog_provider().specs

    def get_completions(
        self, document: Document, complete_event: object
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/"):
            return

        # Only complete the command word itself (no args)
        if " " in text:
            return

        word = text.lower()
        # One row per command: an alias is offered only when the typed prefix
        # matches it but not the primary name (``/attachm`` → ``/attachments``),
        # so ``/`` no longer lists ``/attach`` and ``/attachments`` twice.
        rows: dict[str, str] = {}
        for spec in self._specs():
            primary, *aliases = spec.names
            if primary.startswith(word):
                rows[primary] = spec.help
                continue
            for alias in aliases:
                if alias.startswith(word):
                    rows[alias] = f"→ {primary} · {spec.help}"
                    break
        for cmd in sorted(rows):
            yield Completion(
                cmd,
                start_position=-len(text),
                display=cmd,
                display_meta=rows[cmd],
            )


class PathCompleter(Completer):
    """Completes ``@path`` file mentions in free text (IMPROVEMENTS.md E3).

    The standard ``@``-mention pattern (Cursor / Claude Code): when the text
    before the cursor ends with ``@`` (at the start of the input or right
    after whitespace) the completer offers repo paths, filtered fuzzy by what
    is typed after the ``@``. Selecting a candidate inserts the *path* — the
    completer does no expansion itself; the controller resolves the mention
    into the file's content when the message is sent (see
    :func:`phoson_cli.file_mentions.expand_file_mentions`).

    Shared by both front ends (classic REPL and full-screen app). Candidate
    paths come from :func:`phoson_cli.file_mentions.iter_candidate_paths`,
    which walks the working tree lazily (once, on the first ``@``) and caps
    depth and entry count so a large repo never blocks the input.

    Args:
        cwd: The directory relative mentions resolve against (and the walk
            root). Defaults to the current working directory.
    """

    def __init__(self, cwd: Path | None = None) -> None:
        self._cwd = (cwd or Path.cwd()).resolve()
        self._candidates: list[str] = []

    def _refresh(self) -> None:
        self._candidates = list(iter_candidate_paths(self._cwd))

    def _query_after_mention(self, text: str) -> str | None:
        """The path query after a trailing ``@``, or ``None`` if no mention.

        The mention is the ``@``-word at the end of the text before the
        cursor: a bare ``@`` or ``@`` followed by path-ish characters
        (letters, digits, ``.``, ``_``, ``-``, ``/``). A preceding word
        char, ``.``, ``-`` or ``@`` (e.g. ``foo@bar.com``, ``v1.@x``) means
        it is not a mention.
        """
        m = re.search(r"(?<![\w.\-@])@([A-Za-z0-9._~/-]*)$", text)
        return m.group(1) if m else None

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        query = self._query_after_mention(document.text_before_cursor)
        if query is None:
            return

        # Walk the tree lazily, once, on the first ``@`` — bounded by the
        # depth/entry caps so it never blocks the input. Cached for the
        # completer's lifetime; the root is fixed so there is nothing new
        # to walk for.
        if not self._candidates:
            self._refresh()

        inner = FuzzyCompleter(WordCompleter(self._candidates, sentence=True))
        sub_document = Document(query, len(query))
        for c in inner.get_completions(sub_document, complete_event):
            display_meta = c.display_meta
            if not c.text.endswith("/"):
                try:
                    display_meta = format_file_size((self._cwd / c.text).stat().st_size)
                except OSError:
                    pass
            yield Completion(
                c.text,
                start_position=c.start_position,
                display=c.display,
                display_meta=display_meta,
                style=c.style,
            )


#: Valid values for /reasoning-effort — single source of truth is
#: ``phoson_llm.schemas.REASONING_EFFORTS`` (matches
#: ``ModelConfig.reasoning_effort``), which OpenAI-compatible backends
#: forward as-is (e.g. o1/o3's ``reasoning_effort`` request parameter).
_REASONING_EFFORTS: Final[frozenset[str]] = frozenset(REASONING_EFFORTS)


# ─── Handler ─────────────────────────────────────────────────────────────────


#: Usage line for ``/auth``, shown for an unknown subcommand.
_AUTH_USAGE: Final[str] = (
    "Usage:  /auth [status|login [provider] [--device|--browser]|logout [provider]]"
)

#: Providers whose credential is an OAuth login rather than an API key, mapped
#: to their human-readable label. Used by ``/auth``, ``/provider`` self-enable
#: and the model picker's "not signed in" guard.
_SUBSCRIPTION_PROVIDER_LABELS: Final[dict[str, str]] = {
    "chatgpt": "ChatGPT",
    "google-code-assist": "Google Code Assist",
}


def _format_auth_expiry(epoch: float | None) -> str:
    """Human-readable access-token expiry: local time plus a relative window."""
    if epoch is None:
        return "unknown"
    when = datetime.datetime.fromtimestamp(epoch).astimezone()
    seconds = (when - datetime.datetime.now(datetime.UTC)).total_seconds()
    if seconds <= 0:
        return f"{when:%Y-%m-%d %H:%M} (expired)"
    minutes = int(seconds // 60)
    if minutes < 60:
        relative = f"in {minutes} min"
    elif minutes < 48 * 60:
        relative = f"in {minutes // 60} h"
    else:
        relative = f"in {minutes // (24 * 60)} d"
    return f"{when:%Y-%m-%d %H:%M} ({relative})"


def _short_account_id(account_id: str | None) -> str:
    """Redacted ChatGPT account id (first 8 characters, never a token)."""
    if not account_id:
        return "—"
    return f"{account_id[:8]}…" if len(account_id) > 8 else account_id


#: ``/theme`` subcommands (a theme cannot take one of these names).
THEME_SUBCOMMANDS: tuple[str, ...] = ("list", "accent", "new", "reload", "export")
_THEME_SUBCOMMANDS = THEME_SUBCOMMANDS


def parse_memory_args(action: str, tail: str) -> tuple[str, str, str]:
    """Split ``/memory`` arguments into ``(action, scope, remainder)``.

    The scope token is consumed only when it cannot be the name itself:
    ``/memory list global`` selects the global scope, but
    ``/memory read global`` reads a memory literally named ``global``
    from the project scope (there is no name left to consume it with).
    """
    action = action.lower()
    first, _, rest = tail.partition(" ")
    if first.lower() in ("global", "project") and (action == "list" or rest.strip()):
        return action, first.lower(), rest
    return action, "project", tail


class CommandHandler:
    """Handles execution of CLI slash commands.

    The dispatch table is built once per instance from :data:`COMMAND_SPECS`.
    """

    def __init__(self, session: SessionPort, host: CommandHost | None = None) -> None:
        """Initialize handler with a session and a presentation host.

        Args:
            session: The session commands act on (see
                :class:`~phoson_cli.ui_protocols.SessionPort`).
            host: Presentation adapter. Defaults to the classic
                Rich/prompt_toolkit host, which needs the session to be a
                :class:`~phoson_cli.repl.PhosonRepl`.
        """
        self.session = session
        self.host = (
            host
            if host is not None
            else RendererCommandHost(cast("PhosonRepl", session))
        )
        self._dispatch: dict[str, CommandHandlerFn] = {}
        self._catalog_version = -1
        self._refresh_dispatch()

    def _catalog(self) -> CommandCatalog:
        catalog = getattr(self.session, "command_catalog", None)
        if isinstance(catalog, CommandCatalog):
            return catalog
        return build_command_catalog(())

    def _refresh_dispatch(self) -> None:
        """Refresh native and plugin dispatch when the engine has rebuilt."""
        catalog = self._catalog()
        if catalog.version == self._catalog_version:
            return
        self._dispatch = {}
        for spec in COMMAND_SPECS:
            method = getattr(self.__class__, spec.method, None)
            if method is None:
                raise RuntimeError(
                    f"CommandHandler is missing method {spec.method!r} "
                    f"for command {spec.primary}"
                )
            for name in spec.names:
                self._dispatch[name] = method
        for name, registered in catalog.plugin_commands.items():
            self._dispatch[name] = self._make_plugin_handler(registered)
        self._catalog_version = catalog.version

    def _make_plugin_handler(
        self, registered: RegisteredPluginCommand
    ) -> CommandHandlerFn:
        async def handle_plugin(_handler: "CommandHandler", cmd: Command) -> bool:
            context = PluginCommandContext(
                plugin_name=registered.plugin_name,
                session=self.session,
                host=self.host,
            )
            try:
                return await registered.handler(
                    CliCommandInvocation(name=cmd.name, args=cmd.args), context
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.host.print_error(
                    f"Plugin {registered.plugin_name!r} command {cmd.name} "
                    f"failed: {exc}"
                )
                return True

        return handle_plugin

    async def handle(self, cmd: Command) -> bool:
        """Execute ``cmd``. Return ``False`` if the REPL should exit."""
        self._refresh_dispatch()
        handler = self._dispatch.get(cmd.name)
        if handler is None:
            import difflib

            names = sorted(self._dispatch)
            close = difflib.get_close_matches(cmd.name, names, n=1, cutoff=0.6)
            hint = f" Did you mean {close[0]}?" if close else " See /help."
            self.host.print_error(f"Unknown command: {cmd.name}.{hint}")
            return True
        return await handler(self, cmd)

    # ── Helpers ─────────────────────────────────────────────────────────

    @property
    def _r(self) -> CommandHost:
        """Shortcut to the presentation host (historically the renderer)."""
        return self.host

    def _available_providers(self) -> list[str]:
        return enabled_providers_from_config(self.session.config)

    def _subscription_signed_in(self, provider: str) -> bool:
        """Whether a stored OAuth login exists for a subscription provider.

        ``chatgpt`` and ``google-code-assist`` have no API key: their credential
        is the login in a local auth file. The auth modules (and ``httpx``) are
        imported lazily so no command pays for them unless asked.
        """
        if provider == "chatgpt":
            from phoson_llm.auth.chatgpt import has_tokens
        elif provider == "google-code-assist":
            from phoson_llm.auth.code_assist import has_tokens
        else:
            return False
        return bool(has_tokens())

    def _enable_subscription_provider(self, provider: str) -> bool:
        """Add a subscription provider to the explicit ``enabled_providers``.

        A stored OAuth login *is* the provider's credential, so a config written
        before the sign-in must not block a provider the user can already use.
        Returns whether the list changed (a config without an explicit list
        already derives the provider from the login).
        """
        enabled = getattr(self.session.config, "enabled_providers", None)
        if enabled is None or provider in enabled:
            return False
        self.session.config.enabled_providers = canonicalize_enabled_providers(
            [*enabled, provider], active_provider=self.session.config.provider
        )
        return True

    def _chatgpt_signed_in(self) -> bool:
        """Whether a ChatGPT subscription login is stored (lazy import)."""
        return self._subscription_signed_in("chatgpt")

    def _enable_chatgpt(self) -> bool:
        """Add ``chatgpt`` to the explicit ``enabled_providers`` list."""
        return self._enable_subscription_provider("chatgpt")

    def _picker_unavailable(self, usage: str) -> bool:
        checker = getattr(self.host, "picker_unavailable", None)
        return bool(checker(usage)) if callable(checker) else False

    async def _pick_and_set_model(
        self,
        *,
        target: str,  # "main" or "subagent"
        explicit: str | None,
    ) -> None:
        """Shared logic for ``/model`` and ``/subagent-model``.

        When ``explicit`` is None opens the picker; when ``"list"`` prints
        the available models; otherwise sets the model directly.
        """
        r = self._r
        current = (
            self.session.current_model
            if target == "main"
            else self.session.subagent_model
        )

        if explicit == "list":
            label = "models" if target == "main" else "sub-agent models"
            listings = None
            if target == "main":
                # I-113: list every configured provider, marking the ones
                # whose live listing failed as unavailable (never a
                # silent single-model fallback).
                listings = await list_models_for_providers(
                    self.session.config, self._available_providers()
                )
            else:
                models = await list_available_models(self.session.config)
                if not models:
                    r.print_info("No models available.")
                    return
                r.print_info(f"Available {label}:")
                for option in models:
                    marker = "*" if option.id == current else " "
                    suffix = f" [{option.provider}]" if option.provider else ""
                    r.print_info(f" {marker} {option.id}{suffix}")
                return
            assert listings is not None
            if not any(lst.options for lst in listings):
                for provider, error in (
                    (lst.provider, lst.error) for lst in listings if not lst.available
                ):
                    r.print_warn(f"{provider} unavailable: {error}")
                r.print_info("No models available.")
                return
            r.print_info(f"Available {label}:")
            for listing in listings:
                if not listing.available:
                    r.print_warn(
                        f"  ⚠ {listing.provider} — unavailable: {listing.error}"
                    )
                    continue
                r.print_info(f"  {listing.provider}:")
                for option in listing.options:
                    is_current = (
                        target == "main"
                        and option.id == current
                        and option.provider == self.session.config.provider
                    )
                    marker = "*" if is_current else " "
                    r.print_info(f"   {marker} {option.id}")
            return

        chosen: str | None = explicit
        option_provider: str | None = None
        if not chosen:
            usage = (
                "/model <id> or /model list"
                if target == "main"
                else "/subagent-model <id> or /subagent-model list"
            )
            if self._picker_unavailable(usage):
                return
            # I-113: one unified view of every configured provider
            # (concurrent live fetch, active provider first). The host's
            # pick_model receives a flat multi-provider list; each option
            # carries its provider so selection below switches the
            # (model, provider) pair via the I-89 path.
            providers = self._available_providers()
            listings = await list_models_for_providers(self.session.config, providers)
            models = [m for lst in listings for m in lst.options]
            unavailable = [
                (lst.provider, lst.error) for lst in listings if not lst.available
            ]
            if not models:
                for provider, error in unavailable:
                    r.print_warn(f"{provider} unavailable: {error}")
                r.print_info("No models available.")
                return
            result = await self.host.pick_model(
                models,
                current,
                unavailable=unavailable,
            )
            if getattr(result, "unavailable", False):
                return
            if result.cancelled or not result.model_id:
                r.print_info("Cancelled.")
                return
            chosen = result.model_id
            option_provider = getattr(result, "provider", None)
            if not option_provider:
                matching_providers = list(
                    dict.fromkeys(m.provider for m in models if m.id == chosen)
                )
                if len(matching_providers) > 1:
                    r.print_error(
                        f"Model {chosen} is served by multiple providers. "
                        "Choose a provider-specific picker row."
                    )
                    return
                option_provider = matching_providers[0] if matching_providers else None
        elif target == "main":
            # I-113 follow-up: an *explicit* ``/model <id>`` (typed, or
            # picked from inline autocomplete) skipped provider
            # resolution entirely — only the interactive-picker branch
            # set option_provider, so a bare vendor/ prefix went through
            # model_provider_for()'s prefix-only heuristic instead.
            #
            # That heuristic is *ambiguous* whenever a router
            # (OpenRouter, ...) re-exports another vendor's catalog id
            # verbatim: "anthropic/claude-opus-5" is real OpenRouter
            # catalog output, not evidence of a directly-configured
            # "anthropic" provider — but with a non-router active
            # provider the heuristic can't tell the two apart and
            # confidently (and wrongly) "resolves" to the vendor name.
            #
            # Local / OpenAI-compatible servers (vLLM, Ollama, LM Studio)
            # also serve *unprefixed* ids ("Qwen3.8-27B-FP8"). Gating the
            # lookup on ``"/" in chosen`` left those on the active
            # provider — switching OpenRouter → vLLM via autocomplete
            # only saved the model string.
            #
            # The only trustworthy signal is asking every configured
            # provider's *live* listing which of them actually serves
            # this exact id — same authority the picker branch already
            # has. Keep the active provider when it serves the id. A
            # unique non-active match can switch safely; multiple matches
            # require the user to choose a provider explicitly.
            #
            # Falls back to the cheap prefix heuristic (below, via
            # model_provider_for) only when no configured provider's
            # live listing contains the id at all.
            listings = await list_models_for_providers(
                self.session.config, self._available_providers()
            )
            matches = [
                listing.provider
                for listing in listings
                for option in listing.options
                if option.id == chosen
            ]
            active = normalize_provider(self.session.config.provider)
            active_match = next(
                (
                    provider
                    for provider in matches
                    if normalize_provider(provider) == active
                ),
                None,
            )
            distinct_matches = list(dict.fromkeys(map(normalize_provider, matches)))
            if active_match is not None:
                option_provider = active_match
            elif len(distinct_matches) == 1:
                option_provider = matches[0]
            elif len(distinct_matches) > 1:
                r.print_error(
                    f"Model {chosen} is served by multiple providers: "
                    f"{', '.join(distinct_matches)}. Use /provider <id> first, "
                    "then retry /model so the billing route is explicit."
                )
                return

        if target == "main":
            # I-89: a model that belongs to another provider must switch the
            # provider too, so the persisted (provider, model) pair stays
            # consistent and the session keeps working after a restart.
            target_provider = model_provider_for(
                chosen, self.session.config.provider, option_provider
            )
            if target_provider and target_provider != normalize_provider(
                self.session.config.provider
            ):
                sub_label = _SUBSCRIPTION_PROVIDER_LABELS.get(target_provider)
                if (
                    target_provider not in self._available_providers()
                    and target_provider not in NO_CREDENTIAL_PROVIDERS
                    and not (
                        sub_label and self._subscription_signed_in(target_provider)
                    )
                ):
                    if sub_label:
                        r.print_error(
                            f"Model {chosen} belongs to provider {target_provider}, "
                            f"which is not signed in. Run /auth login "
                            f"{target_provider} and retry — nothing was saved."
                        )
                    else:
                        r.print_error(
                            f"Model {chosen} belongs to provider {target_provider}, "
                            "which has no credentials configured. Configure it "
                            "(API key / base URL) and retry — nothing was saved."
                        )
                    return
                if sub_label:
                    self._enable_subscription_provider(target_provider)
                await self.session.set_model(
                    chosen, provider=target_provider, reuse_engine=True
                )
                enabled = getattr(self.session.config, "enabled_providers", None)
                if enabled is not None:
                    self.session.config.enabled_providers = (
                        canonicalize_enabled_providers(
                            [*enabled, self.session.config.provider],
                            active_provider=self.session.config.provider,
                        )
                    )
                mark_provider_explicit = getattr(
                    self.session.config, "mark_provider_explicit", None
                )
                if callable(mark_provider_explicit):
                    mark_provider_explicit()
                save_config(
                    self.session.config,
                    only_fields={"model", "provider", "enabled_providers"},
                )
                r.print_info(
                    f"Provider → {self.session.config.provider}  ·  "
                    f"Model → {self.session.current_model}  ·  saved"
                )
            else:
                # Pure model switch within the active provider: reuse the live
                # runtime (chat client/tools/plugins) instead of reloading every
                # plugin — the model is carried per request, not by the client.
                await self.session.set_model(chosen, reuse_engine=True)
                fields = {"model", "enabled_providers"}
                if getattr(self.session.config, "_provider_source", "explicit") in {
                    "env",
                    "cli",
                }:
                    # /model is deliberate even when it keeps the transient
                    # provider. Persist that route too, never its model under
                    # the unrelated provider from the previous launch.
                    self.session.config.enabled_providers = (
                        canonicalize_enabled_providers(
                            [
                                *enabled_providers_from_config(self.session.config),
                                self.session.config.provider,
                            ],
                            active_provider=self.session.config.provider,
                        )
                    )
                    self.session.config.mark_provider_explicit()
                    fields.add("provider")
                save_config(self.session.config, only_fields=fields)
                r.print_info(f"Model → {self.session.current_model}  ·  saved")
        else:
            self.session.subagent_model = chosen
            self.session.config.subagent_model = chosen
            self.session.engine.context.extra["default_model"] = chosen
            self.session.engine.context.extra["main_model"] = (
                self.session.engine.context.extra.get("main_model")
                or self.session.config.model
            )
            save_config(self.session.config, only_fields={"subagent_model"})
            r.print_info(f"Sub-agent model → {chosen}  ·  saved")

    # ── Command implementations ─────────────────────────────────────────

    async def _cmd_exit(self, cmd: Command) -> bool:  # noqa: ARG002
        return False

    async def _cmd_new(self, cmd: Command) -> bool:  # noqa: ARG002
        if getattr(self.session, "is_running", False):
            self._r.print_warn(
                "A turn is running — press Esc (or Ctrl+C) first (F-35)."
            )
            return True
        maybe = self.session.new_session()
        if inspect.isawaitable(maybe):
            await maybe  # type: ignore[misc]
        self._r.print_info(f"New session  {self.session.tree.session_id[:8]}")
        return True

    async def _cmd_model(self, cmd: Command) -> bool:
        await self._pick_and_set_model(target="main", explicit=cmd.args or None)
        return True

    async def _cmd_subagent_model(self, cmd: Command) -> bool:
        await self._pick_and_set_model(target="subagent", explicit=cmd.args or None)
        return True

    async def _cmd_reasoning_effort(self, cmd: Command) -> bool:
        r = self._r
        current = self.session.config.reasoning_effort

        arg = cmd.args.strip().lower()
        if not arg:
            r.print_info(
                f"Reasoning effort: {current or 'off'}"
                "  ·  usage: /reasoning-effort <low|medium|high|xhigh|max|off>"
            )
            return True

        if arg in {"off", "none", "default"}:
            chosen = None
        elif arg in _REASONING_EFFORTS:
            chosen = arg
        else:
            r.print_error(
                f"Unknown reasoning effort: {arg!r}  ·  use "
                f"{', '.join(REASONING_EFFORTS)}, or off"
            )
            return True

        self.session.config.reasoning_effort = chosen
        save_config(self.session.config, only_fields={"reasoning_effort"})
        r.print_info(f"Reasoning effort → {chosen or 'off'}  ·  saved")
        return True

    async def _cmd_provider(self, cmd: Command) -> bool:
        r = self._r
        if not cmd.args and self._picker_unavailable("/provider <id>"):
            return True
        providers = self._available_providers()
        if not providers:
            r.print_info("No providers configured. Run /setup first.")
            return True

        if cmd.args == "list":
            r.print_info("Available providers:")
            for provider in providers:
                marker = "*" if provider == self.session.config.provider else " "
                r.print_info(f" {marker} {provider}")
            return True

        target_provider = normalize_provider(cmd.args) if cmd.args else None
        if not target_provider:
            result = await self.host.pick_provider(
                providers, self.session.config.provider
            )
            if getattr(result, "unavailable", False):
                return True
            if result.cancelled or not result.provider:
                r.print_info("Cancelled.")
                return True
            target_provider = result.provider

        if target_provider not in providers:
            label = _SUBSCRIPTION_PROVIDER_LABELS.get(target_provider)
            if label and self._subscription_signed_in(target_provider):
                self._enable_subscription_provider(target_provider)
                providers = [*providers, target_provider]
                r.print_info(f"{label} is signed in — enabling it in config.toml.")
            elif label:
                r.print_error(
                    f"Provider {target_provider} is not signed in: "
                    f"run /auth login {target_provider}."
                )
                return True
            else:
                r.print_error(f"Provider not configured: {target_provider}")
                return True

        try:
            await self.session.set_provider(target_provider)
        except ValueError as exc:
            r.print_error(str(exc))
            return True

        mark_provider_explicit = getattr(
            self.session.config, "mark_provider_explicit", None
        )
        if callable(mark_provider_explicit):
            mark_provider_explicit()

        if target_provider in _SUBSCRIPTION_PROVIDER_LABELS:
            await self._select_subscription_model(target_provider)
        save_config(
            self.session.config,
            only_fields={"provider", "model", "enabled_providers"},
        )
        r.print_info(
            "Provider → "
            f"{self.session.config.provider}  ·  "
            f"Model → {self.session.current_model}  ·  saved"
        )
        r.print_info("Use /model <name> to pick a model for this provider.")
        return True

    async def _select_subscription_model(self, provider: str) -> None:
        """Keep the current model only when the subscription actually serves it.

        The catalogue is the subscription's own model list, so a model coming
        from the previous provider would be rejected by the backend. The
        picker's own lister is reused, and a failed fetch only warns: the switch
        itself must not fail because the network is down.
        """
        from .model_selector import list_models_for_providers

        label = _SUBSCRIPTION_PROVIDER_LABELS.get(provider, provider)
        slug = str(self.session.current_model or "")
        try:
            listings = await list_models_for_providers(self.session.config, [provider])
        except Exception as exc:  # noqa: BLE001 — listing must never break the switch
            self._r.print_warn(f"Could not list {label} models: {exc}")
            await self._fallback_subscription_model(provider)
            return
        listing = next((lst for lst in listings if lst.provider == provider), None)
        if listing is None or not listing.options:
            reason = getattr(listing, "error", None) or "no models returned"
            self._r.print_warn(f"Could not list {label} models: {reason}")
            await self._fallback_subscription_model(provider)
            return
        slugs = [
            option.id
            for option in listing.options
            if option.id and option.provider != "custom"
        ]
        if not slugs:
            self._r.print_warn(f"{label} listed no models — run /model to retry.")
            return
        if slug and slug in slugs:
            return  # the subscription serves the current model: keep it
        # The picker appends the current model as a ``custom`` entry so the
        # user never loses their selection; it is not something the
        # subscription serves. OpenAI's review-only entries are a poor default
        # for interactive work, so prefer anything else there.
        chosen = slugs[0]
        if provider == "chatgpt":
            general = [
                candidate for candidate in slugs if "review" not in candidate.lower()
            ]
            chosen = (general or slugs)[0]
        self._r.print_info(
            f"{slug or 'The current model'} is not served by the {label} "
            f"subscription — using {chosen}."
        )
        mark_provider_explicit = getattr(
            self.session.config, "mark_provider_explicit", None
        )
        try:
            await self.session.set_model(chosen, provider=provider, reuse_engine=True)
        except ValueError as exc:  # keep the provider switch, explain the model
            self._r.print_warn(f"Could not switch model to {chosen}: {exc}")
            return
        if callable(mark_provider_explicit):
            mark_provider_explicit()

    async def _select_chatgpt_model(self) -> None:
        """Back-compat shim for :meth:`_select_subscription_model`."""
        await self._select_subscription_model("chatgpt")

    async def _fallback_subscription_model(self, provider: str) -> None:
        """Pick a provider-native default when the live catalogue is unreachable.

        The ``/provider`` switch itself must still succeed, but keeping the
        *previous* provider's model would leave a slug the new subscription
        cannot serve (e.g. a ChatGPT id after switching to google-code-assist).
        When the provider ships a static catalogue, fall back to its first entry
        so the ``(provider, model)`` pair stays coherent; otherwise leave the
        model untouched and let the user's next ``/model`` decide.
        """
        if provider != "google-code-assist":
            return
        from phoson_llm.chats.code_assist import DEFAULT_MODELS

        default = DEFAULT_MODELS[0][0]
        if str(self.session.current_model or "") == default:
            return
        try:
            await self.session.set_model(default, provider=provider, reuse_engine=True)
        except ValueError as exc:  # keep the provider switch, explain the model
            self._r.print_warn(f"Could not switch model to {default}: {exc}")
            return
        mark_provider_explicit = getattr(
            self.session.config, "mark_provider_explicit", None
        )
        if callable(mark_provider_explicit):
            mark_provider_explicit()
        label = _SUBSCRIPTION_PROVIDER_LABELS.get(provider, provider)
        self._r.print_info(
            f"{label} catalogue was unavailable — using {default}. "
            "Run /model to change it."
        )

    async def _cmd_tree(self, cmd: Command) -> bool:  # noqa: ARG002
        from ._views import render_tree_rich

        self._r.print_renderable(
            render_tree_rich(
                self.session.tree, self.session.current_node_id, self.session.theme
            )
        )
        return True

    async def _cmd_label(self, cmd: Command) -> bool:
        if not cmd.args:
            self._r.print_info("Usage:  /label <text>")
            return True
        self.session.label_current_node(cmd.args)
        self._r.print_info(f"Labelled  “{cmd.args}”")
        return True

    async def _cmd_title(self, cmd: Command) -> bool:
        r = self._r
        title = cmd.args.strip()
        if not title:
            current = await self._current_session_title()
            shown = f"“{current}”" if current else "(untitled)"
            r.print_info(f"Usage:  /title <text>  —  current: {shown}")
            return True
        if len(title) > 80:
            title = title[:80]
        # Persist on the tree and flush to the session_meta record.
        self.session.tree.title = title
        # Mark it user-set: a background LLM title must not overwrite it (#55).
        self.session.note_user_title()
        await self.session.storage.save(self.session.tree)
        meta = self.session.session_metrics.to_meta()
        meta["title"] = title
        await self.session.storage.save_meta(self.session.tree.session_id, meta)
        r.print_info(f"Titled  “{title}”")
        return True

    async def _current_session_title(self) -> str | None:
        metas = await self.session.storage.list_meta()
        for m in metas:
            if str(m.id) == str(self.session.tree.session_id):
                return m.title
        return None

    async def _cmd_theme(self, cmd: Command) -> bool:
        """Show, pick, set or customize the color theme (E4).

        ``/theme`` opens the picker; ``/theme <name>`` switches;
        ``/theme list`` lists themes and active overrides;
        ``/theme accent <color>|reset`` recolors the accent of every theme;
        ``/theme new <name> [--from <theme>]`` writes a starter JSON theme;
        ``/theme reload`` re-reads JSON themes and ``[theme_overrides]``;
        ``/theme export [file]`` writes the active theme as JSON.
        """
        r = self._r
        current = self.session.theme.name
        theme_registry = getattr(
            self.session, "theme_registry", default_theme_registry()
        )

        raw_args = cmd.args.strip()
        sub, _, rest = raw_args.partition(" ")
        sub = sub.lower()
        rest = rest.strip()
        if sub in _THEME_SUBCOMMANDS:
            handler = getattr(self, f"_theme_{sub}")
            await handler(rest, current)
            return True

        arg = raw_args.lower()
        if not arg:
            if self._picker_unavailable("/theme <name> or /theme list"):
                return True
            # Zero-cost hint for the picker's "detected" marker: only the
            # COLORFGBG env (no tty IO — an OSC 11 probe here would race
            # the app's own input reader for keystrokes).
            from .terminal_theme import parse_colorfgbg

            detected = parse_colorfgbg(os.environ.get("COLORFGBG"))
            result: ThemePickerResult = await self.host.pick_theme(
                current,
                detected_theme=(
                    "light" if detected else ("dark" if detected is False else None)
                ),
            )
            if getattr(result, "unavailable", False):
                return True
            if result.cancelled or not result.theme_name:
                r.print_info("Cancelled.")
                return True
            arg = result.theme_name

        theme = get_theme(arg, registry=theme_registry)
        if theme is None:
            r.print_error(
                f"Unknown theme: {arg!r}  ·  /theme list shows them all "
                "(subcommands: " + ", ".join(_THEME_SUBCOMMANDS) + ")"
            )
            return True

        from .theme import NO_COLOR, env_requests_no_color

        if env_requests_no_color() and theme is not NO_COLOR:
            r.print_error(
                "Cannot enable color while NO_COLOR is set or CLICOLOR=0; "
                "unset that environment setting first."
            )
            return True

        self.session.config.theme = theme.name
        save_config(self.session.config, only_fields={"theme"})
        self.host.apply_theme(theme)
        r.print_info(f"Theme → {theme.name}  ·  saved")
        return True

    # ── /theme subcommands ───────────────────────────────────────────────

    def _reapply_theme(self, name: str) -> bool:
        """Rebuild the registry and re-apply theme ``name`` live.

        Returns False (after printing why) when the rebuild failed.
        """
        reload = getattr(self.session, "reload_themes", None)
        try:
            registry = reload() if reload is not None else default_theme_registry()
        except ValueError as exc:
            self._r.print_error(f"Could not reload themes: {exc}")
            return False
        theme = registry.get(name) or registry.get("system")
        if theme is not None:
            self.host.apply_theme(theme)
        return True

    async def _theme_list(self, rest: str, current: str) -> None:  # noqa: ARG002
        from .theme import load_theme_overrides

        r = self._r
        registry = getattr(self.session, "theme_registry", default_theme_registry())
        r.print_info("Available themes:")
        width = max((len(name) for name in registry.valid_names()), default=0)
        for name, description in registry.rows():
            marker = "*" if name == current else " "
            r.print_info(f" {marker} {name:<{width}}  {description}")
        overrides = load_theme_overrides()
        if overrides:
            pairs = ", ".join(f"{k}={v}" for k, v in sorted(overrides.items()))
            r.print_info(f"Overrides ([theme_overrides] in config.toml): {pairs}")
        r.print_info(
            "Customize: /theme accent <color>  ·  /theme new <name>  ·  "
            "/theme export  ·  /theme reload"
        )

    async def _theme_accent(self, rest: str, current: str) -> None:
        from .theme import load_theme_overrides
        from .config import PhosonConfigError, save_theme_overrides
        from .theme_palettes import ACCENT_FAMILY, to_hex

        r = self._r
        overrides = load_theme_overrides()
        value = rest.strip()
        if not value:
            accent = overrides.get("accent")
            r.print_info(
                f"Accent override: {accent}" if accent else "No accent override."
            )
            r.print_info("Usage: /theme accent <#rrggbb|color name>  ·  reset")
            return
        if value.lower() in ("reset", "off", "none"):
            for key in ("accent", *ACCENT_FAMILY):
                overrides.pop(key, None)
            message = "Accent override removed."
        else:
            try:
                color = to_hex(value)
            except ValueError as exc:
                r.print_error(f"{exc}  ·  use #rrggbb or a color name like magenta")
                return
            overrides["accent"] = color
            message = f"Accent → {color} on every theme"
        try:
            path = save_theme_overrides(overrides)
        except PhosonConfigError as exc:
            r.print_error(str(exc))
            return
        if self._reapply_theme(current):
            r.print_info(f"{message}  ·  saved to [theme_overrides] in {path}")

    async def _theme_new(self, rest: str, current: str) -> None:
        import re

        from . import theme as theme_module

        r = self._r
        parts = rest.split()
        base_name = current
        if "--from" in parts:
            i = parts.index("--from")
            if i + 1 >= len(parts):
                r.print_error("Usage: /theme new <name> [--from <theme>]")
                return
            base_name = parts[i + 1].lower()
            del parts[i : i + 2]
        if len(parts) != 1:
            r.print_error("Usage: /theme new <name> [--from <theme>]")
            return
        name = parts[0].lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name):
            r.print_error(
                "Theme names use lowercase letters, digits, - and _ "
                "(up to 40 characters)."
            )
            return
        if name in theme_module.VALID_NAMES or name in _THEME_SUBCOMMANDS:
            r.print_error(f"{name!r} is reserved; pick another name.")
            return
        registry = getattr(self.session, "theme_registry", default_theme_registry())
        base = registry.get(base_name)
        if base is None or base.name == "no-color":
            r.print_error(f"Cannot start from {base_name!r}; see /theme list.")
            return
        directory = theme_module.JSON_THEMES_DIR
        target = directory / f"{name}.json"
        if target.exists():
            r.print_error(f"{target} already exists; edit it, then /theme reload.")
            return
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target.write_text(
                theme_module.theme_to_json(base, name=name), encoding="utf-8"
            )
        except OSError as exc:
            r.print_error(f"Could not write {target}: {exc}")
            return
        if self._reapply_theme(current):
            r.print_info(f"Created {target} from {base.name!r}.")
            r.print_info(
                f"Edit the tokens, run /theme reload, then /theme {name} to use it."
            )

    async def _theme_reload(self, rest: str, current: str) -> None:  # noqa: ARG002
        if self._reapply_theme(current):
            registry = self.session.theme_registry
            self._r.print_info(
                f"Themes reloaded ({len(registry.valid_names())} available)."
            )

    async def _theme_export(self, rest: str, current: str) -> None:
        from pathlib import Path

        from .theme import theme_to_json

        r = self._r
        target = (
            Path(rest).expanduser()
            if rest
            else Path.cwd() / f"{current}.phoson-theme.json"
        )
        if target.exists():
            r.print_error(f"{target} already exists; choose another file.")
            return
        try:
            target.write_text(
                theme_to_json(self.session.theme, name=current), encoding="utf-8"
            )
        except OSError as exc:
            r.print_error(f"Could not write {target}: {exc}")
            return
        r.print_info(
            f"Exported {current!r} (with your overrides) to {target}. "
            "Copy it into ~/.phoson/themes/ to use or share it."
        )

    async def _cmd_keys(self, cmd: Command) -> bool:  # noqa: ARG002
        """List the effective key bindings (IMPROVEMENTS.md E6).

        The map is TUI-specific (the classic front end has no global
        key map beyond the prompt's own), so in the classic REPL the
        command still shows the *TUI* map plus how to remap keys —
        both front ends share one source of truth.
        """
        r = self._r
        from .fullscreen.keys import listing_for_config

        rows = listing_for_config(self.session.config)
        width = max(len(action) for action, _ in rows)
        r.print_info("Key bindings (full-screen TUI):")
        for action, keys in rows:
            r.print_info(f"  {action:<{width}}  {keys}")
        r.print_info("Text selection: drag over the chat to copy; Shift+drag uses the")
        r.print_info("terminal's own selection. See docs/cli/mouse-and-links.md.")
        r.print_info("Remap from the [keys] section of ~/.phoson/config.toml:")
        r.print_info("  [keys]")
        r.print_info('  toggle_reasoning = "c-x"      # one sequence')
        r.print_info('  line_up = ["s-up", "c-up"]    # list = precedence')
        r.print_info('  submit = ""                   # unbind an action')
        r.print_info(
            "Restart phoson-cli (or start the TUI) to apply; an unparseable "
            "sequence or a key bound to two actions is an error at startup."
        )
        return True

    async def _cmd_undo(self, cmd: Command) -> bool:  # noqa: ARG002
        ok, info = self.session.undo_last_turn()
        if ok:
            self._r.print_info(f"\u21a9 Undid last turn (cursor \u2192 {info[:8]})")
        else:
            self._r.print_info(info)
        return True

    async def _cmd_attach(self, cmd: Command) -> bool:
        r = self._r
        if not cmd.args:
            pending = self.session.attachments.list_pending()
            if not pending:
                r.print_info("No pending attachments. Usage:  /attach <path> [--clear]")
                return True
            r.print_info(f"{len(pending)} attachment(s) pending:")
            for a in pending:
                r.print_info(f"  📎 {a.path}")
            return True

        if cmd.args == "--clear":
            count = len(self.session.attachments)
            self.session.attachments.clear()
            r.print_info(f"Cleared {count} attachment(s).")
            return True

        try:
            self.session.attachments.attach(cmd.args)
        except (FileNotFoundError, ValueError) as exc:
            r.print_error(str(exc))
            return True

        r.print_info(f"Attached  {cmd.args}")
        if self.session.config.provider == "openrouter":
            await refresh_openrouter_capabilities()  # best effort, cached
        warning = provider_compat_warning(
            Path(cmd.args).suffix.lower(),
            self.session.config.provider,
            self.session.config.model,
        )
        if warning:
            r.print_info(f"⚠ {warning}")

        return True

    async def _cmd_help(self, cmd: Command) -> bool:  # noqa: ARG002
        grouped: HelpEntries = get_grouped_command_help(self._catalog().specs)
        self._r.print_help(grouped)
        return True

    async def _cmd_compact(self, cmd: Command) -> bool:
        """Compact the conversation now (IMPROVEMENTS.md C2 + E1).

        Forms:
          ``/compact``                    — preview + confirm, then compact
          ``/compact aggressive``         — preview + confirm, deeper cut
          ``/compact balanced``           — preview + confirm
          ``/compact on|off``             — enable/disable auto-compaction
          ``/compact yes``                — apply the last preview without asking
        """
        r = self._r
        arg = cmd.args.strip()

        # Mode switch: ``on``/``off`` control *automatic* compaction, not a
        # compaction run. ``balanced``/``aggressive`` are reserved for the
        # manual profile below (unambiguous that way).
        if arg in ("on", "off"):
            ok = self.session.set_compact_mode(arg)
            if not ok:
                r.print_error(
                    "Unknown compact mode — use balanced, aggressive, on or off."
                )
            return True

        if arg and arg not in ("aggressive", "balanced", "yes"):
            r.print_error("Usage: /compact [balanced|aggressive|on|off|yes]")
            return True

        profile = arg if arg in ("aggressive", "balanced") else None

        if self.session.is_running:
            r.print_warn("A turn is running — press Esc (or Ctrl+C) first.")
            return True

        plan = self.session.plan_compaction(profile)
        if not plan.ok:
            r.print_info(plan.reason)
            return True

        if arg == "yes":
            confirmed = True  # already previewed; apply directly
        else:
            r.print_info(
                f"Would summarize {plan.summarize_messages} of {plan.total_messages} "
                f"turns (~{plan.estimated_tokens:,} tokens), keeping the last "
                f"{plan.keep_messages}. Profile: {plan.profile}."
            )
            confirmed = await self.host.confirm("Apply this compaction now?")
            if not confirmed:
                r.print_info("Compaction cancelled.")
                return True

        r.print_info("Compacting conversation…")
        try:
            before, after, changed = await self.session.compact_context(profile)
        except Exception as exc:  # noqa: BLE001
            r.print_error(f"Compaction failed: {exc}")
            return True
        if not changed:
            return True
        saved = before - after
        percent = (saved / before * 100) if before else 0.0
        r.print_info(
            f"Compacted: {before:,} → {after:,} tokens"
            f"  ·  −{saved:,} ({percent:.0f}% smaller)"
        )
        return True

    async def _cmd_status(self, cmd: Command) -> bool:  # noqa: ARG002
        """One consolidated runtime view (IMPROVEMENTS.md C2).

        Replaces the four atomized /env /cost /tokens /steps commands,
        which remain as aliases of their original behavior.
        """
        from importlib.metadata import PackageNotFoundError, version

        try:
            pkg_version = version("phoson-engine-minimal")
        except PackageNotFoundError:  # pragma: no cover - not installed
            pkg_version = "dev"

        r = self._r
        m = self.session.session_metrics
        policy = load_policy()
        active_levels = [f"{t}:{lvl}" for t, lvl in sorted(policy.levels.items())]
        permissions = ", ".join(active_levels) if active_levels else "all allow"

        mcp_count = 0
        for plugin in getattr(self.session.engine, "_loaded_plugins", []):
            servers = getattr(plugin, "servers", {})
            if isinstance(servers, dict):
                mcp_count += len(servers)

        window = self.session.context_window
        used = self.session.context_tokens
        pct = f" ({used / window * 100:.0f}%)" if window > 0 else ""

        lines = [
            f"version     {pkg_version}",
            f"provider    {self.session.config.provider}",
            f"model       {self.session.current_model}",
            f"subagent    {self.session.subagent_model}",
            f"effort      {self.session.config.reasoning_effort or 'off'}",
            f"session     {self.session.tree.session_id[:8]}"
            f"  ·  {self.session.tree.node_count()} nodes",
            f"cwd         {Path.cwd()}",
            f"steps       {m.step_count}",
            f"tokens      {m.total_input_tokens:,} in / {m.total_output_tokens:,} out",
            f"cache       {m.total_cache_read_tokens:,} read"
            f" / {m.total_cache_write_tokens:,} write",
            f"context     {used:,}/{window:,}{pct}",
            f"cost        ${m.total_cost_usd:.5f}  ·  credits {m.total_credits:.5f}",
            f"mcp         {mcp_count} server(s)",
            f"permissions {permissions}",
        ]
        r.print_info("\n".join(lines))
        return True

    async def _cmd_about(self, cmd: Command) -> bool:  # noqa: ARG002
        """Show the Phoson wordmark / about info.

        T-1: the ASCII banner is no longer injected into the transcript at
        startup (the header already shows provider/model/session). This is
        the on-demand home for the art, so it stays available without
        occupying the pane on every launch.
        """
        from ._views import render_banner

        self._r.print_renderable(
            render_banner(
                provider=self.session.config.provider,
                model=self.session.current_model,
                session_id=self.session.tree.session_id,
                theme=self.session.theme,
                show_meta=True,
            )
        )
        return True

    async def _cmd_resume(self, cmd: Command) -> bool:
        """Load a session directly by id — prefix match works (C2)."""
        r = self._r
        query = cmd.args.strip()
        if not query:
            r.print_info("Usage:  /resume <session_id>  (see /sessions)")
            return True
        if getattr(self.session, "is_running", False):
            r.print_warn("A turn is running — press Esc (or Ctrl+C) first (F-35).")
            return True

        sessions = await self.session.storage.list_meta(cwd=str(Path.cwd()))
        matches = [s for s in sessions if str(s.id).startswith(query)]
        if not matches:
            r.print_error(f"No session matching {query!r}. Run /sessions to list.")
            return True
        if len(matches) > 1:
            r.print_info(f"{len(matches)} sessions match {query!r}:")
            for s in matches[:10]:
                title = getattr(s, "title", None) or "(untitled)"
                r.print_info(f"  {str(s.id)[:8]}  [{title}]")
            r.print_info("Be more specific.")
            return True

        session_id = str(matches[0].id)
        ok = await self.session.load_session(session_id)
        if ok:
            title = getattr(matches[0], "title", None)
            suffix = f"  ·  [{title}]" if title else ""
            r.print_info(f"Resumed session  {session_id[:8]}{suffix}")
        return True

    async def _cmd_permissions(self, cmd: Command) -> bool:
        """List or change per-tool permission levels (IMPROVEMENTS.md A1).

        ``/permissions``                — list configured levels + patterns
        ``/permissions <tool> <level>`` — set a level in place and persist

        Levels: allow (run freely) · ask (confirm every call) · deny.
        Changes take effect immediately and persist to permissions.json;
        allow-patterns live in ~/.phoson/permissions.json too (edited via
        "[a] always" answers or by hand).
        """
        from phoson_agent.permissions import WILDCARD_TOOL

        from .permissions_store import (
            LEVEL_ALLOW,
            VALID_LEVELS,
            set_level,
            load_policy,
            save_policy,
        )  # noqa: I001

        r = self._r
        policy = load_policy()

        if not cmd.args and getattr(self.session, "yolo", False) is True:
            r.print_info(
                "⚠ YOLO mode is on: nothing asks — only deny rules below "
                "still block (/yolo off to restore prompts)."
            )
        if not cmd.args:
            if not policy.levels and not policy.allow_patterns:
                r.print_info(
                    "No permission rules configured — built-in tools run "
                    "freely; annotated plugin tools (e.g. SSH) still confirm."
                    "\nUsage: /permissions <tool> <allow|ask|deny>"
                    "\nExample: /permissions bash ask"
                )
                return True
            r.print_info("Per-tool permissions:")
            for tool, level in sorted(policy.levels.items()):
                patterns = policy.allow_patterns.get(tool, [])
                suffix = f"  (always allows: {', '.join(patterns)})" if patterns else ""
                if tool == WILDCARD_TOOL:
                    r.print_info(f"  *: {level}  (auto mode — default for every tool)")
                else:
                    r.print_info(f"  {tool}: {level}{suffix}")
            for tool, patterns in sorted(policy.allow_patterns.items()):
                if tool not in policy.levels:
                    r.print_info(f"  {tool}: allow  (patterns: {', '.join(patterns)})")
            r.print_info("Change with: /permissions <tool> <allow|ask|deny>")
            return True

        parts = cmd.args.split()
        if len(parts) != 2 or parts[1] not in VALID_LEVELS:
            r.print_error("Usage: /permissions <tool> <allow|ask|deny>")
            return True
        tool, level = parts
        known = _known_tool_names(self.session)
        if known and tool != WILDCARD_TOOL and tool not in known:
            import difflib

            close = difflib.get_close_matches(tool, sorted(known), n=1)
            hint = f" Did you mean {close[0]!r}?" if close else ""
            r.print_error(
                f"Unknown tool {tool!r}; nothing was changed.{hint} "
                "Use * for every tool."
            )
            return True
        if not set_level(policy, tool, level):
            r.print_error(f"Invalid level: {level!r} — use allow, ask or deny")
            return True
        save_policy(policy)
        # Apply the change to the live gate immediately (it otherwise keeps
        # the policy loaded at startup until a restart).
        refresh = getattr(self.session, "refresh_permission_policy", None)
        if refresh is not None:
            refresh()
        note = ""
        if level == LEVEL_ALLOW:
            note = " (allow is the default — the entry is dropped from the file)"
        r.print_info(f"{tool} → {level} · saved{note}")
        return True

    async def _cmd_details(self, cmd: Command) -> bool:
        """Set the tool-call detail level (T-7): full · headers · summary.

        A bare ``/details`` cycles the levels; ``/details <level>`` jumps
        to one. The full-screen sink re-renders every tool run in place;
        the classic front end (append-only) applies it to new output and
        replays. The level is saved as the next session's default.
        """
        from .tool_history import TOOL_DETAIL_MODES

        r = self._r
        arg = cmd.args.strip().lower()
        if arg and arg not in TOOL_DETAIL_MODES:
            r.print_error(
                f"Unknown detail level: {arg!r}  ·  use {', '.join(TOOL_DETAIL_MODES)}"
            )
            return True
        sink = getattr(self.session, "sink", None)
        setter = getattr(sink, "set_tool_details", None)
        if setter is None:
            r.print_warn("This front end cannot change tool-card details.")
            return True
        mode = setter(arg or None)
        self.session.config.tool_detail = mode
        save_config(self.session.config, only_fields={"tool_detail"})
        r.print_info(f"Tool details → {mode}  ·  saved")
        return True

    async def _cmd_notify(self, cmd: Command) -> bool:
        """Set the run-completion notification mode (#167)."""
        from phoson_cli.notify import NOTIFY_MODES

        r = self._r
        current = self.session.config.notify_on_completion

        arg = cmd.args.strip().lower()
        if not arg:
            r.print_info(
                f"Notify on completion: {current}"
                f"  ·  usage: /notify <{'|'.join(NOTIFY_MODES)}>"
            )
            return True

        if arg not in NOTIFY_MODES:
            r.print_error(
                f"Unknown notification mode: {arg!r}  ·  use {', '.join(NOTIFY_MODES)}"
            )
            return True

        self.session.config.notify_on_completion = arg
        save_config(self.session.config, only_fields={"notify_on_completion"})
        r.print_info(f"Notify on completion → {arg}  ·  saved")
        return True

    async def _cmd_yolo(self, cmd: Command) -> bool:
        """Show or toggle YOLO mode (no permission prompts) for this session.

        ``/yolo on`` lets every tool call that would ask run without a
        prompt, including bash under ``safe_mode``; explicit ``deny`` rules
        still block. It applies at once — sub-agents and background tasks
        share the same gate. Not saved: put ``yolo = true`` under
        ``[defaults]`` in config.toml (or set ``PHOSON_YOLO=1``) to start
        every session in YOLO mode.
        """
        r = self._r
        current = bool(getattr(self.session, "yolo", False))
        arg = cmd.args.strip().lower()

        if arg in ("", "status"):
            r.print_info(
                f"YOLO mode: {'on' if current else 'off'}  ·  usage: /yolo <on|off>"
            )
            return True
        if arg not in ("on", "off"):
            r.print_error(f"Unknown option: {arg!r}  ·  use on or off")
            return True

        new = arg == "on"
        self.session.set_yolo(new)
        if new:
            r.print_info(
                "⚠ YOLO mode → on: tools run without asking for permission "
                "(deny rules still block). This session only — add "
                "`yolo = true` to [defaults] in config.toml to keep it on."
            )
        else:
            r.print_info("YOLO mode → off: permission prompts are back.")
        return True

    async def _cmd_warnings(self, cmd: Command) -> bool:
        """Show or set CLI warning notices (I-112 channel)."""
        from phoson_cli import warnings_hook

        r = self._r
        current = bool(getattr(self.session.config, "show_warnings", True))
        arg = cmd.args.strip().lower()

        if arg in ("", "status"):
            r.print_info(
                f"CLI warning notices: {'on' if current else 'off'}"
                "  ·  usage: /warnings <on|off>"
            )
            return True

        if arg not in ("on", "off"):
            r.print_error(f"Unknown option: {arg!r}  ·  use on or off")
            return True

        new = arg == "on"
        self.session.config.show_warnings = new
        save_config(self.session.config, only_fields={"show_warnings"})
        warnings_hook.set_enabled(new)
        r.print_info(f"CLI warning notices → {'on' if new else 'off'}  ·  saved")
        return True

    async def _cmd_agents_md(self, cmd: Command) -> bool:  # noqa: ARG002
        """List the AGENTS.md/CLAUDE.md files injected into the system prompt."""
        from .agents_md import collect_agents_md_files

        r = self._r
        files = collect_agents_md_files()
        if not files:
            r.print_info(
                "No AGENTS.md/CLAUDE.md files loaded."
                " Create an AGENTS.md in the repo root (or ~/.phoson/AGENTS.md)"
                " to give the agent persistent project instructions."
            )
            return True

        total_chars = sum(len(content) for _, content in files)
        r.print_info(
            f"{len(files)} memory file(s) loaded into the system prompt"
            f" (~{total_chars // 4} tokens, capped at"
            " 2000):"
        )
        for path, content in files:
            lines = content.count("\n") + 1
            marker = "*" if path.parent == Path.cwd() else " "
            r.print_info(f" {marker} {path}  ({lines} lines)")
        r.print_info("(* in the working directory · re-read every turn)")
        return True

    async def _cmd_skills(self, cmd: Command) -> bool:
        """List discovered skills, or show one's full instructions (G5)."""
        from .skills import (
            find_skill,
            discover_skills,
            load_skill_body,
            skill_search_paths,
        )

        r = self._r
        skills = discover_skills()
        target = cmd.args.strip()

        if target:
            found = find_skill(target, skills)
            if found is None:
                r.print_error(
                    f"Unknown skill {target!r}."
                    + (
                        " Available: " + ", ".join(s.name for s in skills)
                        if skills
                        else " No skills are installed."
                    )
                )
                return True
            r.print_info(f"{found.name}  ({found.path})")
            r.print_info(load_skill_body(found))
            return True

        if not skills:
            searched = ", ".join(str(p) for p, _ in skill_search_paths()) or "(none)"
            r.print_info(
                "No skills found. A skill is a directory with a SKILL.md file"
                " (frontmatter: name + description) in .phoson/skills/ (project)"
                " or ~/.phoson/skills/ (global)."
            )
            r.print_info(f"Directories scanned: {searched}")
            return True

        r.print_info(
            f"{len(skills)} skill(s) indexed in the system prompt"
            " · the agent loads one on demand with the `skill` tool:"
        )
        for skill_meta in skills:
            detail = skill_meta.description or "(no description)"
            if len(detail) > 96:
                detail = detail[:95].rstrip() + "…"
            r.print_info(f"  {skill_meta.name}  [{skill_meta.source}]")
            r.print_info(f"      {detail}")
        r.print_info("(/skills <name> shows a skill's full instructions)")
        return True

    async def _cmd_memory(self, cmd: Command) -> bool:
        """Manage persistent Markdown memories."""
        from .memory import read_memory, write_memory, delete_memory, list_memories

        r = self._r
        parts = cmd.args.split(maxsplit=1)
        raw_action = parts[0].lower() if parts else "list"
        tail = parts[1] if len(parts) > 1 else ""
        action, scope, argument = parse_memory_args(raw_action, tail)
        project = Path(self.session.tree.cwd or os.getcwd())

        if action in ("write", "add"):
            write_parts = argument.split(maxsplit=1)
            if len(write_parts) != 2:
                r.print_error("Usage: /memory write [global|project] <name> <content>")
                return True
            try:
                path = write_memory(
                    write_parts[0], write_parts[1], scope, project=project
                )
                r.print_info(f"Memory saved: {path.name}")
            except (OSError, UnicodeError, ValueError) as exc:
                r.print_error(f"Could not save memory: {exc}")
            return True
        if action in ("read", "show"):
            if not argument:
                r.print_error("Usage: /memory read [global|project] <name>")
                return True
            try:
                r.print_info(read_memory(argument, scope, project=project).rstrip())
            except (OSError, UnicodeError, ValueError) as exc:
                r.print_error(f"Could not read memory: {exc}")
            return True
        if action == "list":
            if argument:
                r.print_error("Usage: /memory list [global|project]")
                return True
            memories = list_memories(scope, project=project)
            if not memories:
                r.print_info(f"{scope} memories: (none)")
            else:
                r.print_info(f"{scope.capitalize()} memories:")
                for path in memories:
                    r.print_info(f"  {path.stem}")
            return True
        if action == "delete":
            if not argument:
                r.print_error("Usage: /memory delete [global|project] <name>")
                return True
            try:
                delete_memory(argument, scope, project=project)
                r.print_info(f"Memory deleted: {argument}")
            except (OSError, UnicodeError, ValueError) as exc:
                r.print_error(f"Could not delete memory: {exc}")
            return True
        r.print_error(
            "Usage: /memory [list|read|write|delete] [global|project] [name] [content]"
            " (aliases: add=write, show=read)"
        )
        return True

    async def _cmd_auth(self, cmd: Command) -> bool:
        """Sign in/out of subscription providers.

        Credentials live in a local auth file under ``~/.phoson/`` — never in
        config.toml: ``auth.json`` for ChatGPT, ``auth-google.json`` for Google
        Code Assist. Each provider has its own file so a logout only removes
        *that* provider's login.
        """
        parts = cmd.args.split()
        sub = parts[0].lower() if parts else "status"

        if sub == "status":
            return self._print_auth_status(parts[1:])
        if sub == "login":
            return await self._auth_login(parts[1:])
        if sub == "logout":
            return self._auth_logout(parts[1:])
        self._r.print_info(_AUTH_USAGE)
        return True

    def _auth_target(self, args: list[str]) -> str | None:
        """Resolve the provider argument of ``/auth`` (default ``chatgpt``).

        Prints the usage line and returns ``None`` when the provider is unknown
        or is not a subscription (OAuth) provider.
        """
        raw = next((arg for arg in args if not arg.startswith("-")), "chatgpt")
        provider = normalize_provider(raw)
        if provider not in _SUBSCRIPTION_PROVIDER_LABELS:
            self._r.print_error(f"Unknown auth provider: {raw}")
            self._r.print_info(_AUTH_USAGE)
            return None
        return provider

    def _print_auth_status(self, args: list[str] | None = None) -> bool:
        """Show whether a subscription login exists (email/plan/expiry, no token)."""
        # Lazy: the auth modules (httpx) are only needed for /auth.
        provider = self._auth_target(args or [])
        if provider is None:
            return True

        r = self._r
        if provider == "chatgpt":
            from phoson_llm.auth.chatgpt import auth_status

            label = "ChatGPT"
            plan_word = "plan"
            account_word = "account"
            login_hint = "Run /auth login chatgpt to use your subscription (Plus/Pro)."
        else:
            from phoson_llm.auth.code_assist import auth_status

            label = "Google Code Assist"
            plan_word = "tier"
            account_word = "project"
            login_hint = (
                "Run /auth login google-code-assist to use your subscription "
                "(Gemini Code Assist / Cloud)."
            )

        status = auth_status()
        if not status.logged_in:
            r.print_info(f"Not signed in to {label}.")
            r.print_info(login_hint)
            r.print_info(f"Credentials file: {status.path}")
            return True

        r.print_info(
            f"{label}: {status.email or 'unknown account'}"
            f"  ·  {plan_word}={status.plan_type or 'unknown'}"
            f"  ·  {account_word}={_short_account_id(status.account_id)}"
        )
        r.print_info(
            f"access token expires {_format_auth_expiry(status.expires_at)}"
            f"  ·  refreshable={'yes' if status.refreshable else 'no'}"
        )
        r.print_info(f"Credentials file: {status.path}")
        return True

    async def _auth_login(self, args: list[str]) -> bool:
        """Run ``/auth login [provider] [--device|--headless|--browser]``."""
        r = self._r
        provider = self._auth_target(args)
        if provider is None:
            return True
        label = _SUBSCRIPTION_PROVIDER_LABELS[provider]

        if "--device" in args or "--headless" in args:
            method = "device"
        elif "--browser" in args:
            method = "browser"
        else:
            method = "auto"

        if provider == "chatgpt":
            from phoson_llm.auth.chatgpt import ChatGPTAuthError as AuthError
            from phoson_llm.auth.chatgpt import login

            hint = {
                "device": " with a device code — open the URL below…",
                "browser": " in your browser…",
            }.get(method, " (browser, falling back to a device code)…")
            retry_hint = (
                f"Retry with /auth login {provider} --device on a headless/SSH box."
            )
        else:
            from phoson_llm.auth.code_assist import CodeAssistAuthError as AuthError
            from phoson_llm.auth.code_assist import login

            hint = {
                "device": " with a copy/paste code — open the URL below…",
                "browser": " in your browser…",
            }.get(method, " (browser, falling back to a copy/paste code)…")
            retry_hint = (
                f"Retry with /auth login {provider} --device on a headless/SSH box."
            )

        r.print_info(f"Signing in to {label}{hint}")

        try:
            # Streams the device-code prompt / authorize URL to the user
            # (``r.print_info`` renders plain text — no markup, no token).
            tokens = await login(method, on_prompt=r.print_info, on_url=r.print_info)
        except AuthError as exc:
            if exc.terminal:
                r.print_error(f"{label} sign-in failed, log in again: {exc}")
            else:
                r.print_warn(f"{label} sign-in failed (retryable): {exc}")
                r.print_info(retry_hint)
            return True
        except OSError as exc:  # e.g. the loopback callback port is taken
            r.print_error(f"{label} sign-in failed: {exc}")
            return True

        plan = getattr(tokens, "plan_type", None) or getattr(tokens, "tier", None)
        r.print_info(
            f"Signed in to {label} as {tokens.email or 'unknown account'}"
            f" ({plan or 'unknown plan'})."
        )
        r.print_info(f"Use it with /provider {provider}, then /model to pick a model.")
        return True

    def _auth_logout(self, args: list[str] | None = None) -> bool:
        """Delete the local token file of one subscription provider."""
        r = self._r
        provider = self._auth_target(args or [])
        if provider is None:
            return True
        label = _SUBSCRIPTION_PROVIDER_LABELS[provider]

        if provider == "chatgpt":
            from phoson_llm.auth.chatgpt import ChatGPTAuthError as AuthError
            from phoson_llm.auth.chatgpt import clear_tokens
        else:
            from phoson_llm.auth.code_assist import CodeAssistAuthError as AuthError
            from phoson_llm.auth.code_assist import clear_tokens

        r.print_info(
            f"Removing the local {label} credentials — "
            f"your {label} account is untouched."
        )
        try:
            removed = clear_tokens()
        except AuthError as exc:
            r.print_error(f"Could not remove the {label} credentials: {exc}")
            return True
        if removed:
            r.print_info(f"Signed out of {label} — credentials removed.")
        else:
            r.print_info(f"No {label} credentials were stored; nothing to remove.")
        return True

    async def _cmd_setup(self, cmd: Command) -> bool:  # noqa: ARG002
        await self.host.run_setup()
        return True

    async def _cmd_sessions(self, cmd: Command) -> bool:
        r = self._r
        arg = cmd.args.strip()

        # Inline numbered-list flow (#55): `/sessions` prints a compact
        # recent-sessions table; `/sessions load <n>` loads entry n.
        # The modal Float picker remains available via `/sessions pick`.
        if arg.startswith("load"):
            num_part = arg[len("load") :].strip()
            if not num_part.isdigit():
                r.print_info("Usage:  /sessions load <number>  (see /sessions)")
                return True
            sessions = await self.session.storage.list_meta(cwd=str(Path.cwd()))
            idx = int(num_part) - 1
            if idx < 0 or idx >= len(sessions):
                r.print_error(f"No session #{num_part}. Run /sessions to list.")
                return True
            ok = await self.session.load_session(str(sessions[idx].id))
            if ok:
                r.print_info(f"Loaded session  {str(sessions[idx].id)[:8]}")
            return True

        sessions = await self.session.storage.list_meta(cwd=str(Path.cwd()))
        if not sessions:
            r.print_info("No saved sessions.")
            return True

        if not arg or arg == "list":
            self._print_session_list(r, sessions)
            if not arg:
                r.print_info("Load: /sessions load <#> · picker: /sessions pick")
            return True

        if arg == "pick":
            return await self._pick_session_modal(r, sessions)

        r.print_info("Usage:  /sessions [list] · /sessions load <#> · /sessions pick")
        return True

    def _print_session_list(self, r: Any, sessions: list[Any]) -> None:
        """Print the inline numbered recent-sessions table (#55)."""
        current = self.session.tree.session_id
        r.print_info(f"{len(sessions)} saved session(s) — most recent first:")
        for i, s in enumerate(sessions, start=1):
            marker = "▶" if str(s.id) == str(current) else " "
            updated = s.updated_at.strftime("%m-%d %H:%M")
            cost = f"${s.total_cost:.4f}" if s.total_cost else "—"
            title = getattr(s, "title", None) or "(untitled)"
            r.print_info(
                f" {marker} {i:>2}. [{title}]  {updated}  {s.message_count:>3} msgs"
                f"  {cost:>9}"
            )

    async def _pick_session_modal(self, r: Any, sessions: "list[SessionMeta]") -> bool:
        result = await self.host.pick_session(sessions, self.session.tree.session_id)

        if getattr(result, "unavailable", False):
            return True
        if result.cancelled:
            r.print_info("Cancelled.")
            return True

        if result.deleted_count:
            return True

        if result.delete_ids:
            ids = [
                sid
                for sid in result.delete_ids
                if sid != str(self.session.tree.session_id)
            ]
            if not ids:
                r.print_error(
                    "Cannot delete the current active session. Use /new first."
                )
                return True
            if not await self.host.confirm(
                f"Delete {len(ids)} session(s)? This cannot be undone."
            ):
                r.print_info("Delete cancelled.")
                return True
            for session_id in ids:
                await self.session.storage.delete(session_id)
            r.print_info(
                f"Deleted {len(ids)} session(s). Run /sessions again to refresh."
            )
            return True

        if result.session_id is None:
            r.print_error("No session selected.")
            return True

        if result.delete:
            if result.session_id == self.session.tree.session_id:
                r.print_error(
                    "Cannot delete the current active session. Use /new first."
                )
                return True
            if not await self.host.confirm(
                f"Delete session {result.session_id[:8]}? This cannot be undone."
            ):
                r.print_info("Delete cancelled.")
                return True
            await self.session.storage.delete(result.session_id)
            r.print_info(
                f"Session {result.session_id[:8]} deleted."
                " Run /sessions again to refresh."
            )
            return True

        ok = await self.session.load_session(result.session_id)
        if ok:
            r.print_info(f"Loaded session  {result.session_id[:8]}")
        return True

    async def _cmd_delete(self, cmd: Command) -> bool:
        r = self._r
        if not cmd.args:
            r.print_info("Usage:  /delete <session_id>")
            return True
        query = cmd.args.strip()
        # Same prefix matching as /resume: a short id is what users type,
        # and deleting must never "succeed" for an id that matched nothing.
        sessions = await self.session.storage.list_meta()
        matches = [s for s in sessions if str(s.id).startswith(query)]
        if not matches:
            r.print_error(f"No session matching {query!r}. Run /sessions to list.")
            return True
        if len(matches) > 1:
            r.print_info(f"{len(matches)} sessions match {query!r}:")
            for s in matches[:10]:
                title = getattr(s, "title", None) or "(untitled)"
                r.print_info(f"  {str(s.id)[:8]}  [{title}]")
            r.print_info("Be more specific.")
            return True
        session_id = str(matches[0].id)
        if session_id == self.session.tree.session_id:
            r.print_error("Cannot delete the current active session. Use /new first.")
            return True
        title = getattr(matches[0], "title", None)
        label = f"{session_id[:8]}" + (f" [{title}]" if title else "")
        if not await self.host.confirm(
            f"Delete session {label}? This cannot be undone."
        ):
            r.print_info("Delete cancelled.")
            return True
        try:
            await self.session.storage.delete(session_id)
            r.print_info(f"Session {label} deleted.")
        except ValueError:
            r.print_error(
                "Invalid session ID. Use /sessions to choose a saved session."
            )
        except OSError as exc:
            r.print_error(f"Failed to delete session: {exc}")
        return True

    async def _cmd_env(self, cmd: Command) -> bool:  # noqa: ARG002
        self._r.print_info(
            f"provider={self.session.config.provider} "
            f"model={self.session.current_model} "
            f"subagent_model={self.session.subagent_model} "
            f"reasoning_effort={self.session.config.reasoning_effort or 'off'} "
            f"cwd={self.session.config.sessions_dir}"
        )
        return True

    async def _cmd_cost(self, cmd: Command) -> bool:  # noqa: ARG002
        m = self.session.session_metrics
        self._r.print_info(
            f"cost=${m.total_cost_usd:.5f} credits={m.total_credits:.5f}"
        )
        return True

    async def _cmd_tasks(self, cmd: Command) -> bool:
        """``/tasks [n | cancel n | approve n | deny n]``: background tasks."""
        r = self._r
        manager = self.session.tasks
        words = cmd.args.split()
        usage = "Usage: /tasks [n | cancel n | approve n | deny n]"

        def _task_id(word: str) -> int | None:
            word = word.lstrip("#")
            return int(word) if word.isdigit() else None

        if not words:
            tasks = manager.tasks()
            if not tasks:
                r.print_info("No background tasks.")
                return True
            lines = []
            for task in tasks:
                line = task.summary_line()
                if task.approval is not None:
                    line += (
                        f"\n    needs approval: {task.approval.tool} "
                        f"{task.approval.summary[:80]} "
                        f"(/tasks approve {task.id} · /tasks deny {task.id})"
                    )
                elif task.detail and not task.done:
                    line += f" — {task.detail}"
                lines.append(line)
            r.print_info("\n".join(lines))
            return True

        action = words[0].lower()
        if action in {"cancel", "stop", "approve", "allow", "deny"}:
            target = _task_id(words[1]) if len(words) == 2 else None
            if target is None:
                r.print_error(usage)
                return True
            if action in {"cancel", "stop"}:
                task = await manager.cancel(target)
                if task is None:
                    r.print_error(f"No background task #{target}.")
                else:
                    r.print_info(f"{task.label} is {task.status}.")
                return True
            allow = action in {"approve", "allow"}
            if manager.resolve_approval(target, allow):
                r.print_info(f"#{target}: {'approved' if allow else 'denied'}.")
            else:
                r.print_error(f"Task #{target} is not waiting for an approval.")
            return True

        target = _task_id(action) if len(words) == 1 else None
        if target is None:
            r.print_error(usage)
            return True
        task = manager.get(target)
        if task is None:
            r.print_error(f"No background task #{target}.")
            return True
        body = task.outcome_text(limit=None) if task.done else (task.detail or "")
        r.print_info(f"{task.summary_line()}\n{body}".rstrip())
        return True

    async def _cmd_goal(self, cmd: Command) -> bool:
        """``/goal <objective> [flags] | status|list|pause|resume|stop [id]``."""
        import shlex

        r = self._r
        goals = self.session.goals
        session_id = self.session.tree.session_id
        cwd = str(self.session.tree.cwd or "")
        text = cmd.args.strip()
        verb, _, rest = text.partition(" ")
        verb_l = verb.lower()
        rest = rest.strip()

        def _pick(word: str):
            if word:
                return goals.get(word)
            return goals.active(session_id) or next(
                (g for g in reversed(goals.goals(cwd)) if not g.is_terminal), None
            )

        if verb_l in ("", "status", "list", "ls"):
            shown = goals.goals(cwd)
            if not shown:
                r.print_info(
                    "No goals. Start one: /goal <objective> "
                    "[--hours N --turns N --cost USD --criteria TEXT]"
                )
                return True
            if verb_l in ("", "status") and (goal := _pick(rest)) is not None:
                lines = [goal.summary_line(), f"  objective: {goal.objective}"]
                if goal.criteria:
                    lines.append(f"  criteria: {goal.criteria}")
                lines.append(
                    f"  turns {goal.turns}/{goal.max_turns} · reviews rejected "
                    f"{goal.rejections}/{goal.max_rejections} · checkpoint every "
                    f"{goal.review_every or 'never'} turns"
                )
                for entry in goal.history[-3:]:
                    lines.append(
                        f"  review @turn {entry['turn']}: {entry['verdict']}"
                        + (
                            f" — {entry['feedback'][:100]}"
                            if entry.get("feedback")
                            else ""
                        )
                    )
                r.print_info("\n".join(lines))
                return True
            r.print_info("\n".join(g.summary_line() for g in shown))
            return True

        if verb_l in ("stop", "cancel", "pause", "resume", "continue"):
            goal = _pick(rest)
            if goal is None:
                r.print_error("No goal to act on (see /goal list).")
                return True
            if verb_l in ("stop", "cancel"):
                goals.stop(goal.id)
                r.print_info(f"Goal [{goal.id}] stopped.")
            elif verb_l == "pause":
                goals.pause(goal.id)
                r.print_info(f"Goal [{goal.id}] paused. /goal resume to continue.")
            else:
                try:
                    goals.resume(goal.id, session_id)
                except ValueError as exc:
                    r.print_error(str(exc))
                    return True
                r.print_info(f"Goal [{goal.id}] resumed.")
            return True

        try:
            parts = shlex.split(text)
        except ValueError as exc:
            r.print_error(f"Could not parse the goal: {exc}")
            return True
        opts: dict[str, str] = {}
        words: list[str] = []
        it = iter(parts)
        flags = {
            "--hours": "hours",
            "--turns": "turns",
            "--cost": "cost",
            "--review-every": "review_every",
            "--criteria": "criteria",
        }
        for part in it:
            if part in flags:
                value = next(it, None)
                if value is None:
                    r.print_error(f"{part} needs a value.")
                    return True
                opts[flags[part]] = value
            else:
                words.append(part)
        try:
            goal = goals.create(
                " ".join(words),
                session_id,
                cwd,
                criteria=opts.get("criteria", ""),
                max_turns=int(opts["turns"]) if "turns" in opts else None,
                max_hours=float(opts["hours"]) if "hours" in opts else None,
                max_cost_usd=float(opts["cost"]) if "cost" in opts else None,
                review_every=(
                    int(opts["review_every"]) if "review_every" in opts else None
                ),
            )
        except ValueError as exc:
            r.print_error(str(exc))
            return True
        r.print_info(
            f"Goal [{goal.id}] started: the agent will keep working turn after "
            "turn and an independent reviewer will verify it. "
            "/goal status · pause · stop. Tip: unattended runs stall on "
            "permission prompts — consider /yolo or pre-approved tools."
        )
        return True

    async def _cmd_browser(self, cmd: Command) -> bool:
        """``/browser [setup|status|mode M|allow P|block P|clear|on|off]``."""
        from . import browser

        r = self._r
        config = self.session.config
        path = Path(config.mcp_config_file)
        words = cmd.args.split()
        action = words[0].lower() if words else "status"
        usage = (
            "Usage: /browser [setup | status | mode profile|chrome | "
            "allow <domain> | block <domain> | clear | on | off]"
        )

        async def _apply(message: str) -> None:
            # The server entry changed: (re)start MCP so it takes effect.
            if not config.enable_mcp:
                config.enable_mcp = True
                save_config(config, only_fields={"enable_mcp"})
            await self.session.set_model(self.session.current_model)
            r.print_info(message)

        try:
            settings = browser.current_settings(path)
        except ValueError as exc:
            r.print_error(str(exc))
            return True

        if action == "setup":
            ok, node = browser.node_status()
            if not ok:
                r.print_error(node)
                return True
            found = browser.detect_browser()
            if found is None:
                r.print_error(
                    "No Chrome, Edge, Brave or Chromium found. Install Google "
                    "Chrome (the officially supported browser) and run "
                    "/browser setup again."
                )
                return True
            name, executable = found
            settings = settings or browser.BrowserSettings()
            # Chrome is found by the server itself; others are passed in.
            settings.executable = None if name == "Chrome" else executable
            browser.save_settings(path, settings)
            notes = [
                f"Browser use is set up with {name} ({node}).",
                f"Mode: {settings.mode} — a dedicated profile in "
                f"{browser.profile_dir()} (your own profile is not used).",
                "Reading pages (navigate, snapshot, screenshot) runs freely; "
                "clicks, typing, forms, uploads and scripts ask first.",
                "Google usage statistics are off. Server: chrome-devtools-mcp "
                f"{browser.SERVER_VERSION} (first start downloads it with npx).",
            ]
            if name != "Chrome":
                notes.append(
                    f"{name} works over the same protocol but only Chrome is "
                    "officially supported by the server."
                )
            await _apply("\n".join(notes))
            return True

        if settings is None:
            r.print_info("Browser use is not set up. Run /browser setup.")
            return True

        if action == "status":
            ok, node = browser.node_status()
            enabled = browser.is_enabled(path) and config.enable_mcp
            lines = [
                f"Browser use: {'on' if enabled else 'off'} · mode {settings.mode}",
                "  browser: " + (settings.executable or "Chrome (found by the server)"),
            ]
            if settings.mode == "profile":
                lines.append(f"  profile: {browser.profile_dir()}")
            else:
                lines.append("  your running Chrome (remote debugging must be on)")
            lines.append(f"  allowed: {', '.join(settings.allowed) or 'any site'}")
            lines.append(f"  blocked: {', '.join(settings.blocked) or 'none'}")
            lines.append(f"  {node}")
            r.print_info("\n".join(lines))
            return True

        if action == "mode" and len(words) == 2 and words[1] in browser.MODES:
            settings.mode = words[1]
            browser.save_settings(path, settings, enabled=browser.is_enabled(path))
            if settings.mode == "chrome":
                message = (
                    "Mode: chrome — the agent attaches to the Chrome you have "
                    "open, with your real profile and sessions. Requires Chrome "
                    "144+ and remote debugging enabled in "
                    "chrome://inspect/#remote-debugging. Navigation now asks too."
                )
            else:
                message = (
                    f"Mode: profile — a dedicated profile in {browser.profile_dir()}."
                )
            await _apply(message)
            return True

        if action in {"allow", "block"} and len(words) == 2:
            try:
                pattern = browser.normalize_pattern(words[1])
            except ValueError as exc:
                r.print_error(str(exc))
                return True
            target = settings.allowed if action == "allow" else settings.blocked
            if pattern not in target:
                target.append(pattern)
            browser.save_settings(path, settings, enabled=browser.is_enabled(path))
            extra = (
                " Only allowed sites can be opened (needs Chrome 149+)."
                if action == "allow"
                else ""
            )
            await _apply(f"{action.capitalize()}ed {pattern}.{extra}")
            return True

        if action == "clear":
            settings.allowed.clear()
            settings.blocked.clear()
            browser.save_settings(path, settings, enabled=browser.is_enabled(path))
            await _apply("Cleared the allowed and blocked sites.")
            return True

        if action in {"on", "off"}:
            browser.save_settings(path, settings, enabled=action == "on")
            await _apply(f"Browser use {action}.")
            return True

        r.print_error(usage)
        return True

    async def _cmd_tokens(self, cmd: Command) -> bool:  # noqa: ARG002
        m = self.session.session_metrics
        cache = ""
        if m.total_cache_read_tokens or m.total_cache_write_tokens:
            cache = f" cache={m.total_cache_read_tokens}r/{m.total_cache_write_tokens}w"
        self._r.print_info(
            f"tokens={m.total_input_tokens}in/{m.total_output_tokens}out{cache}"
        )
        return True

    async def _cmd_steps(self, cmd: Command) -> bool:  # noqa: ARG002
        self._r.print_info(f"steps={self.session.session_metrics.step_count}")
        return True

    async def _cmd_extras(self, cmd: Command) -> bool:
        """List, install or remove optional packages (``~/.phoson/extras``)."""
        from .extras import (
            ExtrasError,
            get_extra,
            extras_help,
            all_statuses,
            remove_extra,
            install_extra,
            format_status_table,
        )

        args = cmd.args.split()
        if not args or args == ["list"]:
            self.host.print_info(format_status_table(all_statuses()))
            self.host.print_info("Install one with: /extras install <name>")
            return True
        action, *names = args
        if action not in {"install", "remove", "uninstall"} or not names:
            self.host.print_info(extras_help().rstrip())
            return True
        loop = asyncio.get_running_loop()

        def notify(message: str) -> None:
            # install_extra runs in a worker thread; print on the UI loop.
            loop.call_soon_threadsafe(self.host.print_info, message)

        for name in names:
            try:
                if action == "install":
                    status = await asyncio.to_thread(install_extra, name, notify=notify)
                    if status.ready:
                        self.host.print_info(
                            f"✓ {status.extra.name} installed — ready to use."
                        )
                    else:
                        self.host.print_warn(
                            f"{status.extra.name} installed, but: {status.detail}"
                        )
                elif remove_extra(name):
                    self.host.print_info(
                        f"Removed {get_extra(name).name} "
                        "(restart phoson-cli to unload it)."
                    )
                else:
                    self.host.print_info(f"{get_extra(name).name} is not installed.")
            except ExtrasError as exc:
                self.host.print_error(str(exc))
        return True

    async def _cmd_mcp(self, cmd: Command) -> bool:
        return await _MCPSubcommands(self).dispatch(cmd)

    async def _cmd_update(self, cmd: Command) -> bool:  # noqa: ARG002
        """Check PyPI and install the latest CLI release (asks first)."""

        def notify(level: str, message: str) -> None:
            printer = {
                "info": self.host.print_info,
                "warn": self.host.print_warn,
                "error": self.host.print_error,
            }[level]
            printer(message)

        summary = await perform_self_update(
            assume_yes=False, confirm=self.host.confirm, notify=notify
        )
        notify(getattr(summary, "level", "info"), str(summary))
        return True


# ─── `bg` subcommand (#129) ───────────────────────────────────────────────────
#
# ``phoson-cli bg list`` is a *subcommand* (not a slash command), so it does
# not enter COMMAND_SPECS — the REPL never sees it. It is a pure read over
# the local session files (``~/.phoson/sessions/*.jsonl``): no daemon, no
# network, no writes. "Se me murió, ¿dónde quedó?" → this table.


def _format_bg_cost(cost: float) -> str:
    """Compact cost cell: ``$0.00`` under a cent, two decimals otherwise."""
    if cost < 0.005:
        return "$0.00"
    return f"${cost:,.2f}"


def _format_bg_activity(dt: datetime.datetime) -> str:
    """Last-activity cell: ``YYYY-MM-DD HH:MM`` (UTC, as stored)."""
    return dt.astimezone(datetime.UTC).strftime("%Y-%m-%d %H:%M")


def list_bg_sessions(sessions_dir: Path, cwd: str | None = None) -> str:
    """Render the ``bg list`` table over the local session files (#129).

    Read-only: globs ``*.jsonl`` in *sessions_dir* and reads each file's
    persisted meta record (status, model, steps, tokens, cost) plus the
    file's mtime as "last activity". Rows are sorted most-recently-active
    first. A missing directory or a directory with no sessions renders
    the same friendly empty message instead of an error.

    When *cwd* is given the list is scoped to sessions started in that
    working directory (plus legacy/global ones) — #212.
    """
    metas = list_session_metas(Path(sessions_dir), cwd=cwd)
    if not metas:
        return "No sessions found."

    headers = ("ID", "STATUS", "MODEL", "STEPS", "TOKENS", "COST", "LAST ACTIVITY")
    rows = [
        (
            str(m.id)[:8],
            m.status,
            m.last_model or "-",
            str(m.step_count),
            f"{m.total_tokens:,}",
            _format_bg_cost(m.total_cost),
            _format_bg_activity(m.updated_at),
        )
        for m in metas
    ]
    widths = [
        max(len(headers[col]), *(len(row[col]) for row in rows))
        for col in range(len(headers))
    ]
    lines = [
        "  ".join(
            headers[col].ljust(widths[col]) for col in range(len(headers))
        ).rstrip(),
    ]
    lines.extend(
        "  ".join(row[col].ljust(widths[col]) for col in range(len(headers))).rstrip()
        for row in rows
    )
    return "\n".join(lines)


def run_bg_command(args: list[str]) -> int:
    """Dispatch the ``bg`` subcommand. Returns a process exit code.

    Slices 1+2 ship only ``bg list``; ``show``/``attach``/``stop`` are
    planned for the daemon slices (#129 3-5).

    ``bg list`` is a *diagnostic* ("se me murió, ¿dónde quedó?"), so it
    must stay usable even when the config is broken: it resolves the
    sessions dir from the config when that loads, and otherwise falls
    back to the default ``~/.phoson/sessions``.
    """
    if not args or args[0] == "list":
        from pathlib import Path

        from phoson_cli.config import PhosonConfig, load_config

        try:
            sessions_dir = load_config().sessions_dir
        except Exception:  # noqa: BLE001 — config is best-effort here
            sessions_dir = PhosonConfig().sessions_dir
        print(list_bg_sessions(Path(sessions_dir), cwd=str(Path.cwd())))
        return 0
    print(
        f"phoson-cli: unknown bg command {' '.join(args)!r} — available: list",
        file=sys.stderr,
    )
    return 2


def _known_tool_names(session: object) -> set[str]:
    """Names of the tools the running engine has (empty when unknown)."""
    engine = getattr(session, "engine", None)
    tools = getattr(engine, "tools", None) or []
    return {
        name for tool in tools if isinstance(name := getattr(tool, "name", None), str)
    }
