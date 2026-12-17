import asyncio
from typing import ClassVar
from pathlib import Path
from contextlib import contextmanager
from dataclasses import replace
from collections.abc import Iterator

from rich import box
from rich.live import Live
from rich.rule import Rule
from rich.text import Text
from rich.panel import Panel
from rich.table import Table
from rich.console import Console
from rich.spinner import Spinner
from prompt_toolkit.styles import Style
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession

from phoson_cli.theme import load_theme, build_wizard_prompt_style
from phoson_cli.labels import PLUGIN_LABELS, PLUGIN_REQUIRED_EXTRAS, provider_label

from .config import (
    PhosonConfig,
    save_config,
    validate_config,
    canonicalize_enabled_providers,
)
from ._frozen import asset_path
from .model_selector import list_available_models

_PHOS_ART = asset_path("phos-ascii.txt").read_text(encoding="utf-8").rstrip("\n")

#: Total wizard sections, for the "step N/5 · title" header rules.
_WIZARD_STEPS = 5


class SetupCancelled(RuntimeError):
    """The user aborted the setup wizard (Ctrl+C / Ctrl+D).

    Nothing has been saved; the configuration is unchanged.
    """


class SetupWizard:
    """Interactive terminal wizard that guides the user through initial setup.

    Prompts for provider credentials, default models, and runtime options,
    then writes the result to ``~/.phoson/config.toml`` via
    :func:`~phoson_cli.config.save_config`.
    """

    #: Subscription (OAuth) providers offered by the wizard, mapped to their
    #: display label and the description appended to "signs in with your …".
    _SUBSCRIPTION_BLURBS: ClassVar[dict[str, tuple[str, str]]] = {
        "chatgpt": ("ChatGPT", "ChatGPT subscription (Plus/Pro)"),
        "google-code-assist": (
            "Google Code Assist",
            "Google subscription (Gemini Code Assist / Cloud)",
        ),
    }

    #: Per-provider wording of the sign-in step: the flows accepted (first is
    #: the default), the hint shown in the flow prompt and the note printed
    #: before the round-trip. The two providers differ — ChatGPT hands back a
    #: device code, Google Code Assist prints an authorize URL and takes the
    #: pasted code back.
    _SUBSCRIPTION_FLOWS: ClassVar[dict[str, tuple[tuple[str, ...], str, str]]] = {
        "chatgpt": (
            ("browser", "device"),
            "device for headless/SSH",
            "the device code is shown here for headless/SSH",
        ),
        "google-code-assist": (
            ("browser", "headless"),
            "paste for headless/SSH",
            "the authorize URL is printed here for headless/SSH",
        ),
    }

    #: Spelling a user may type for a non-default login flow, folded to the
    #: canonical method each provider's ``login()`` expects.
    _LOGIN_METHOD_ALIASES: ClassVar[dict[str, dict[str, str]]] = {
        "chatgpt": {"headless": "device", "paste": "device", "code": "device"},
        "google-code-assist": {
            "device": "headless",
            "paste": "headless",
            "code": "headless",
        },
    }

    #: Providers offered in the selection step, in display order. The
    #: subscription (OAuth) providers come first: they need no API key, only a
    #: sign-in, which makes them the quickest way to get started.
    _PROVIDER_CHOICES: ClassVar[tuple[str, ...]] = (
        "chatgpt",
        "google-code-assist",
        "openrouter",
        "openai",
        "anthropic",
        "ollama",
        "nvidia",
        "xai",
        "groq",
        "deepseek",
        "alibaba",
        "together",
        "cheaperinference",
        "perplexity",
        "lmstudio",
        "vllm",
        "azure",
        "gemini",
        "mistral",
        "bedrock",
        "fireworks",
        "cohere",
        "omniroute",
        "opencode",
    )

    def __init__(
        self, config: PhosonConfig | None = None, console: Console | None = None
    ):
        """Initialize the wizard.

        Args:
            config: Existing configuration to pre-populate prompts with.
                    Defaults to a fresh :class:`~phoson_cli.config.PhosonConfig`.
            console: Rich console for output. Defaults to a plain Console.
        """
        self.console = console or Console(highlight=False)
        self.config = config or PhosonConfig()
        self.enabled_providers = self._infer_enabled_providers(self.config)
        self._explicit_secret_fields: set[str] = set()
        self.theme = load_theme(getattr(self.config, "theme", None))
        self.session = PromptSession(
            style=Style.from_dict(build_wizard_prompt_style(self.theme))
        )

    async def run(self) -> PhosonConfig:
        """Run the full wizard and return the final configuration.

        Steps through banner, provider selection, credentials, defaults, and
        runtime options. Offers to save when complete.

        Ctrl+C and Ctrl+D abort the wizard cleanly: a friendly notice is
        printed, nothing is saved, and :class:`SetupCancelled` is raised so
        callers (CLI entry point, ``/setup`` host) can react.

        Returns:
            The configured :class:`~phoson_cli.config.PhosonConfig` (saved or
            unsaved, depending on the user's choice).

        Raises:
            SetupCancelled: The user aborted with Ctrl+C or Ctrl+D.
        """
        self._print_banner()
        self._print_intro()
        try:
            await self._pick_enabled_providers()
            updated = replace(self.config)
            updated.enabled_providers = list(self.enabled_providers)
            updated = await self._configure_providers(updated)
            updated = await self._configure_defaults(updated)
            updated = await self._configure_runtime(updated)
            updated = await self._pick_plugins(updated)
            validate_config(updated)
            self._print_summary(updated)
            if await self._confirm("Save this configuration?", default=True):
                with self._spinner("Saving configuration…"):
                    path = save_config(
                        updated, explicit_secret_fields=self._explicit_secret_fields
                    )
                self.console.print(
                    Panel.fit(
                        f"Saved configuration to [bold]{path}[/bold]",
                        border_style=self.theme.ok,
                    )
                )
            else:
                self.console.print(
                    Panel.fit("Configuration not saved.", border_style=self.theme.warn)
                )
            self.config = updated
            return self.config
        except (KeyboardInterrupt, EOFError) as exc:
            # prompt_toolkit raises KeyboardInterrupt on Ctrl+C and EOFError
            # on Ctrl+D; the mutations so far only touched the ``updated``
            # copy, so the wizard's original config is still intact.
            self.console.print()
            self.console.print(
                Panel.fit(
                    "Setup cancelled — nothing was saved. Run "
                    "[bold]phoson-cli --setup[/bold] to try again.",
                    border_style=self.theme.warn,
                )
            )
            raise SetupCancelled("setup aborted by user") from exc

    def _print_banner(self) -> None:
        """Render the ASCII art banner with an animated typewriter tagline."""
        art = Text(_PHOS_ART, style=self.theme.art)
        self.console.print()
        self.console.print(
            Panel(
                art,
                title=Text("phoson setup wizard", style=f"bold {self.theme.accent}"),
                border_style=self.theme.accent_soft,
                box=box.ROUNDED,
                padding=(0, 2),
            )
        )
        self._typewriter(
            "configure providers, credentials, plugins, and secrets",
            style=self.theme.muted,
        )
        self.console.print()
        self.console.print(Rule(style=self.theme.accent_soft))

    def _typewriter(self, text: str, *, style: str, delay: float = 0.012) -> None:
        """Reveal ``text`` character by character (instant off-TTY)."""
        if not text:
            return
        if not self.console.is_terminal:
            self.console.print(Text(text, style=style))
            return
        from time import sleep

        self.console.print(Text(text[0], style=style), end="")
        for char in text[1:]:
            sleep(delay)
            self.console.print(Text(char, style=style), end="")
        self.console.print()

    def _section(self, step: int, title: str, subtitle: str | None = None) -> None:
        """Print a numbered section header rule with an optional hint."""
        label = Text(
            f" step {step}/{_WIZARD_STEPS} · {title} ",
            style=f"bold {self.theme.accent}",
        )
        self.console.print()
        self.console.print(Rule(label, style=self.theme.accent_soft))
        if subtitle:
            self.console.print(Text(subtitle, style=self.theme.muted))
            self.console.print()

    @contextmanager
    def _spinner(self, label: str) -> Iterator[None]:
        """Terminal spinner using the shared braille frames.

        A context manager; off-TTY the label is printed without animation.
        """
        from .animations import SPINNER_FRAMES

        text = Text(label, style=self.theme.muted)
        if not self.console.is_terminal:
            self.console.print(text)
            yield
            return
        spinner = Spinner("dots", text=text, style=self.theme.accent, speed=0.6)
        spinner.frames = list(SPINNER_FRAMES)
        with Live(
            spinner,
            console=self.console,
            refresh_per_second=12.5,
            transient=True,
        ):
            yield

    def _print_intro(self) -> None:
        """Print the introductory welcome panel."""
        welcome = (
            "[bold]Welcome[/bold] — this wizard lets you enable one or more "
            "providers,\n"
            "store API credentials, choose default models for the main agent\n"
            "and sub-agents, and toggle the optional plugins that extend the\n"
            "CLI with background jobs, MCP servers, and more."
        )
        self.console.print(
            Panel(
                welcome,
                border_style=self.theme.muted_deep,
                box=box.ROUNDED,
            )
        )

    async def _pick_enabled_providers(self) -> None:
        """Interactively toggle which providers are enabled.

        Displays a numbered list and lets the user toggle entries by typing
        their numbers. Updates ``self.enabled_providers`` in place.
        """
        providers = list(self._PROVIDER_CHOICES)
        selected = set(self.enabled_providers)

        while True:
            self._section(
                1,
                "Providers",
                "Type numbers to toggle (e.g. 1 3), Enter to continue. "
                "Subscription providers need no API key — you sign in to them.",
            )
            body = Text()
            for idx, provider in enumerate(providers, start=1):
                marker = "[x]" if provider in selected else "[ ]"
                state_style = (
                    self.theme.ok if provider in selected else self.theme.muted
                )
                line = Text(f"  {idx}. ")
                line.append(f"{marker} ", style=state_style)
                line.append(provider_label(provider), style=self.theme.text)
                if provider in self._SUBSCRIPTION_BLURBS:
                    line.append("  · subscription, no API key", style=self.theme.muted)
                body.append(line)
                body.append("\n")
            body.rstrip()
            self.console.print(
                Panel(
                    body,
                    border_style=self.theme.accent_soft,
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )
            self.console.print()
            raw = (await self._prompt_text("providers", default="")).strip()
            if not raw:
                if selected:
                    self.enabled_providers = [p for p in providers if p in selected]
                    return
                self.console.print(
                    Text(
                        "Select at least one provider.", style=f"bold {self.theme.err}"
                    )
                )
                continue
            for token in raw.replace(",", " ").split():
                if token.isdigit() and 1 <= int(token) <= len(providers):
                    provider = providers[int(token) - 1]
                    if provider in selected:
                        selected.remove(provider)
                    else:
                        selected.add(provider)

    async def _configure_providers(self, config: PhosonConfig) -> PhosonConfig:
        """Prompt for API credentials for each enabled provider.

        Args:
            config: Configuration object to mutate with the collected credentials.

        Returns:
            The updated configuration.
        """
        self._section(2, "Provider credentials")

        if "openrouter" in self.enabled_providers:
            config.openrouter_api_key = await self._secret_prompt(
                "OpenRouter API key",
                config.openrouter_api_key,
                field_name="openrouter_api_key",
            )
        if "openai" in self.enabled_providers:
            config.openai_api_key = await self._secret_prompt(
                "OpenAI API key",
                config.openai_api_key,
                field_name="openai_api_key",
            )
        if "anthropic" in self.enabled_providers:
            config.anthropic_api_key = await self._secret_prompt(
                "Anthropic API key",
                config.anthropic_api_key,
                field_name="anthropic_api_key",
            )
        if "ollama" in self.enabled_providers:
            config.ollama_base_url = await self._prompt_text(
                "Ollama base URL",
                config.ollama_base_url or "http://localhost:11434",
            )
        if "nvidia" in self.enabled_providers:
            config.nvidia_api_key = await self._secret_prompt(
                "NVIDIA API key",
                config.nvidia_api_key,
                field_name="nvidia_api_key",
            )
        if "xai" in self.enabled_providers:
            config.xai_api_key = await self._secret_prompt(
                "xAI / Grok API key",
                config.xai_api_key,
                field_name="xai_api_key",
            )
        if "groq" in self.enabled_providers:
            config.groq_api_key = await self._secret_prompt(
                "Groq API key",
                config.groq_api_key,
                field_name="groq_api_key",
            )
        if "deepseek" in self.enabled_providers:
            config.deepseek_api_key = await self._secret_prompt(
                "DeepSeek API key",
                config.deepseek_api_key,
                field_name="deepseek_api_key",
            )
        if "alibaba" in self.enabled_providers:
            config.alibaba_api_key = await self._secret_prompt(
                "Alibaba Cloud (DashScope) API key",
                config.alibaba_api_key,
                field_name="alibaba_api_key",
            )
        if "cheaperinference" in self.enabled_providers:
            config.cheaperinference_api_key = await self._secret_prompt(
                "Cheaper Inference API key (ci_live_...)",
                config.cheaperinference_api_key,
                field_name="cheaperinference_api_key",
            )
        if "together" in self.enabled_providers:
            config.together_api_key = await self._secret_prompt(
                "Together AI API key",
                config.together_api_key,
                field_name="together_api_key",
            )
        if "perplexity" in self.enabled_providers:
            config.perplexity_api_key = await self._secret_prompt(
                "Perplexity API key",
                config.perplexity_api_key,
                field_name="perplexity_api_key",
            )
        if "lmstudio" in self.enabled_providers:
            config.lmstudio_base_url = await self._prompt_text(
                "LM Studio base URL",
                config.lmstudio_base_url or "http://localhost:1234/v1",
            )
        if "vllm" in self.enabled_providers:
            config.vllm_base_url = await self._prompt_text(
                "vLLM base URL",
                config.vllm_base_url or "http://localhost:8000/v1",
            )
            config.vllm_api_key = await self._secret_prompt(
                "vLLM API key (optional, press Enter to skip)",
                config.vllm_api_key,
                field_name="vllm_api_key",
            )
        if "azure" in self.enabled_providers:
            config.azure_openai_endpoint = await self._prompt_text(
                "Azure OpenAI endpoint",
                config.azure_openai_endpoint or "https://<resource>.openai.azure.com",
            )
            config.azure_openai_api_key = await self._secret_prompt(
                "Azure OpenAI API key",
                config.azure_openai_api_key,
                field_name="azure_openai_api_key",
            )
            config.azure_openai_deployment = await self._prompt_text(
                "Azure OpenAI deployment name",
                config.azure_openai_deployment,
            )
        if "gemini" in self.enabled_providers:
            config.gemini_api_key = await self._secret_prompt(
                "Google Gemini API key",
                config.gemini_api_key,
                field_name="gemini_api_key",
            )
        if "mistral" in self.enabled_providers:
            config.mistral_api_key = await self._secret_prompt(
                "Mistral API key",
                config.mistral_api_key,
                field_name="mistral_api_key",
            )
        if "bedrock" in self.enabled_providers:
            self.console.print(
                Text(
                    "  AWS Bedrock uses your environment credentials "
                    "(AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY).",
                    style=self.theme.muted,
                )
            )
        if "fireworks" in self.enabled_providers:
            config.fireworks_api_key = await self._secret_prompt(
                "Fireworks AI API key",
                config.fireworks_api_key,
                field_name="fireworks_api_key",
            )
        if "cohere" in self.enabled_providers:
            config.cohere_api_key = await self._secret_prompt(
                "Cohere API key",
                config.cohere_api_key,
                field_name="cohere_api_key",
            )
        if "omniroute" in self.enabled_providers:
            config.omniroute_base_url = await self._prompt_text(
                "OmniRoute base URL",
                config.omniroute_base_url or "http://localhost:20128/v1",
            )
            config.omniroute_api_key = await self._secret_prompt(
                "OmniRoute API key (optional, press Enter to skip)",
                config.omniroute_api_key,
                field_name="omniroute_api_key",
            )
        if "opencode" in self.enabled_providers:
            config.opencode_api_key = await self._secret_prompt(
                "OpenCode API key (Zen / Go)",
                config.opencode_api_key,
                field_name="opencode_api_key",
            )
        if "chatgpt" in self.enabled_providers:
            await self._configure_subscription_login("chatgpt")
        if "google-code-assist" in self.enabled_providers:
            await self._configure_subscription_login("google-code-assist")
        return config

    async def _configure_chatgpt_login(self) -> None:
        """Back-compat wrapper for the ChatGPT sign-in step."""
        await self._configure_subscription_login("chatgpt")

    async def _configure_subscription_login(self, provider: str) -> None:
        """Offer the sign-in of a subscription (OAuth) provider.

        Neither ``chatgpt`` nor ``google-code-assist`` has an API key: they
        authenticate with an OAuth login stored under ``~/.phoson/``, so nothing
        is written to ``config.toml`` here. The OAuth round-trip only runs on a
        real terminal — piped/scripted runs (and the unit tests driving them)
        must never touch the network.
        """
        label, blurb = self._SUBSCRIPTION_BLURBS[provider]
        self.console.print(
            Text(
                f"  {label} — signs in with your {blurb} — no API key.",
                style=self.theme.muted,
            )
        )
        if not self.console.is_terminal:
            self.console.print(
                Text(
                    "  Skipping the sign-in on a non-interactive terminal; "
                    f"run /auth login {provider} later.",
                    style=self.theme.muted,
                )
            )
            return
        if not await self._confirm(f"Sign in to {label} now?", default=True):
            self.console.print(
                Text(
                    f"  Skipped — run /auth login {provider} when you are ready.",
                    style=self.theme.muted,
                )
            )
            return
        methods, flow_hint, _ = self._SUBSCRIPTION_FLOWS[provider]
        raw = await self._prompt_text(
            f"Login flow ({methods[0]}, {flow_hint})",
            methods[0],
        )
        method = raw.strip().lower() or methods[0]
        method = self._LOGIN_METHOD_ALIASES.get(provider, {}).get(method, method)
        if method not in methods:
            self.console.print(
                Text(
                    f"Unknown login flow {method!r} — using {methods[0]!r}.",
                    style=self.theme.warn,
                )
            )
            method = methods[0]
        await self._subscription_sign_in(provider, method)

    async def _chatgpt_sign_in(self, method: str) -> None:
        """Back-compat wrapper for the ChatGPT sign-in."""
        await self._subscription_sign_in("chatgpt", method)

    async def _subscription_sign_in(self, provider: str, method: str) -> None:
        """Run the provider login, keeping the wizard alive on any failure."""
        label, _ = self._SUBSCRIPTION_BLURBS[provider]
        if provider == "chatgpt":
            from phoson_llm.auth.chatgpt import ChatGPTAuthError as AuthError
            from phoson_llm.auth.chatgpt import login
        else:
            from phoson_llm.auth.code_assist import CodeAssistAuthError as AuthError
            from phoson_llm.auth.code_assist import login

        def notice(message: str) -> None:
            """Print the device code / authorize URL (markup off, line by line)."""
            for line in str(message).splitlines():
                self.console.print(Text(f"  {line}", style=self.theme.muted))

        _, _, flow_notice = self._SUBSCRIPTION_FLOWS[provider]
        self.console.print(
            Text(
                f"  The sign-in happens in your browser ({flow_notice}).",
                style=self.theme.muted,
            )
        )
        try:
            tokens = await login(method, on_prompt=notice, on_url=notice)
        except AuthError as exc:
            style = f"bold {self.theme.err}" if exc.terminal else self.theme.warn
            self.console.print(Text(f"  {label} sign-in failed: {exc}", style=style))
            self.console.print(
                Text(
                    f"  Setup continues without it — run /auth login {provider} later.",
                    style=self.theme.muted,
                )
            )
            return
        except OSError as exc:  # e.g. the loopback port is busy
            self.console.print(
                Text(f"  {label} sign-in failed: {exc}", style=self.theme.warn)
            )
            return
        account = tokens.email or "unknown account"
        plan = getattr(tokens, "plan_type", None) or getattr(tokens, "tier", None)
        self.console.print(
            Text(
                f"  Signed in to {label} as {account} ({plan or 'unknown plan'}).",
                style=self.theme.ok,
            )
        )

    async def _configure_defaults(self, config: PhosonConfig) -> PhosonConfig:
        """Prompt for default provider, main model, and sub-agent model.

        Fetches available models from the provider's API and shows the top 8
        as suggestions.

        Args:
            config: Configuration object to mutate.

        Returns:
            The updated configuration.
        """
        self._section(3, "Default runtime selection")

        default_provider = await self._choose_default_provider(config.provider)
        config.provider = default_provider
        config.mark_provider_explicit()

        with self._spinner("Fetching available models…"):
            models = await list_available_models(config)
        suggested = [option.id for option in models[:8]]

        if suggested:
            table = Table(box=box.SIMPLE_HEAD, border_style=self.theme.accent_soft)
            table.add_column("Suggested models", style=self.theme.text)
            for model in suggested:
                table.add_row(model)
            self.console.print(table)

        config.model = await self._prompt_text(
            "Default model",
            suggested[0] if suggested else config.model,
        )
        config.subagent_model = await self._prompt_text(
            "Default sub-agent model",
            config.subagent_model or config.model,
        )
        return config

    async def _configure_runtime(self, config: PhosonConfig) -> PhosonConfig:
        """Prompt for runtime settings: sessions directory, iteration budget, safe mode.

        Args:
            config: Configuration object to mutate.

        Returns:
            The updated configuration.
        """
        self._section(4, "Runtime options")
        config.sessions_dir = Path(
            await self._prompt_text("Sessions directory", str(config.sessions_dir))
        ).expanduser()
        config.max_iterations = await self._int_prompt(
            "Max iterations",
            config.max_iterations,
            minimum=1,
        )
        config.safe_mode = await self._confirm(
            "Enable safe mode?",
            config.safe_mode,
        )
        config.theme = await self._pick_theme()
        self.theme = load_theme(config.theme)
        self.session.style = Style.from_dict(build_wizard_prompt_style(self.theme))
        return config

    async def _pick_plugins(self, config: PhosonConfig) -> PhosonConfig:
        """Interactively toggle which bundled plugins are enabled.

        Follows the same numbered-toggle pattern as provider selection.
        Specs the wizard doesn't know about (``path:…``, inline tables with
        per-plugin config, community plugins) are preserved untouched, and
        a warning is shown when a selected plugin's optional extra is not
        importable in the current environment.

        Args:
            config: Configuration object to mutate.

        Returns:
            The updated configuration.
        """
        specs = list(PLUGIN_LABELS)
        selected = {
            spec for spec in config.plugins if isinstance(spec, str) and spec in specs
        }
        preserved = [
            spec
            for spec in config.plugins
            if not (isinstance(spec, str) and spec in specs)
        ]

        while True:
            self._section(
                5,
                "Optional plugins",
                "Type numbers to toggle (e.g. 1 3), Enter to continue.",
            )
            body = Text()
            for idx, spec in enumerate(specs, start=1):
                name, description = PLUGIN_LABELS[spec]
                marker = "[x]" if spec in selected else "[ ]"
                state_style = self.theme.ok if spec in selected else self.theme.muted
                line = Text(f"  {idx}. ")
                line.append(f"{marker} ", style=state_style)
                line.append(name, style=self.theme.text)
                line.append(f" — {description}", style=self.theme.muted)
                body.append(line)
                body.append("\n")
            body.rstrip()
            self.console.print(
                Panel(
                    body,
                    border_style=self.theme.accent_soft,
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )
            self.console.print()
            raw = (await self._prompt_text("plugins", default="")).strip()
            if not raw:
                break
            for token in raw.replace(",", " ").split():
                if token.isdigit() and 1 <= int(token) <= len(specs):
                    spec = specs[int(token) - 1]
                    if spec in selected:
                        selected.remove(spec)
                    else:
                        selected.add(spec)
                else:
                    self.console.print(
                        Text(
                            f"Ignoring invalid selection {token!r}.",
                            style=f"bold {self.theme.err}",
                        )
                    )

        config.plugins = preserved + [spec for spec in specs if spec in selected]
        await self._offer_missing_plugin_extras(selected)
        return config

    async def _offer_missing_plugin_extras(self, selected: set[str]) -> None:
        """Offer to install the extras that selected plugins need.

        The packages go to ``~/.phoson/extras`` (``/extras install``), which
        also works from the standalone binary (no ``pip`` there).
        """
        from importlib.util import find_spec

        from .extras import ExtrasError, get_extra, install_extra

        missing: list[str] = []
        for spec in sorted(selected):
            requirement = PLUGIN_REQUIRED_EXTRAS.get(spec)
            if requirement is None:
                continue
            module, extra = requirement
            try:
                found = find_spec(module) is not None
            except (ImportError, ValueError):
                found = False
            if not found and extra not in missing:
                missing.append(extra)
        if not missing:
            return
        names = " ".join(missing)
        self.console.print(
            Text(
                f"Some selected plugins need optional packages: {names}",
                style=self.theme.warn,
            )
        )
        if not await self._confirm("Install them now?", default=True):
            self.console.print(
                Text(
                    f"Install them later with: phoson-cli extras install {names}",
                    style=self.theme.muted,
                )
            )
            return
        for name in missing:
            try:
                status = await asyncio.to_thread(
                    install_extra,
                    name,
                    notify=lambda msg: self.console.print(
                        Text(msg, style=self.theme.muted)
                    ),
                )
            except ExtrasError as exc:
                self.console.print(Text(str(exc), style=self.theme.err))
                continue
            label = get_extra(name).name
            if status.ready:
                self.console.print(Text(f"✓ {label} installed", style=self.theme.ok))
            else:
                self.console.print(
                    Text(f"{label}: {status.detail}", style=self.theme.warn)
                )

    async def _pick_theme(self) -> str:
        """Ask which color theme to save (E4).

        The terminal's detected light/dark (if any) is offered as the
        default; every built-in theme (tiers and palettes) is accepted.
        The full ``/theme`` picker with live preview is available at
        runtime, so this stays a simple text prompt here.
        """
        from phoson_cli.theme import get_theme, default_theme_registry
        from phoson_cli.terminal_theme import detect_terminal_theme

        detected = detect_terminal_theme()
        default = "light" if detected else "dark"
        raw = (await self._prompt_text("Theme", default)).strip().lower()
        theme = get_theme(raw)
        if theme is None:
            self.console.print(
                Text(
                    f"Unknown theme {raw!r} — using {default!r} "
                    f"(valid: {', '.join(default_theme_registry().valid_names())})",
                    style=f"{self.theme.err}",
                )
            )
            theme = get_theme(default)
        assert theme is not None  # default is always a valid tier
        return theme.name

    def _print_summary(self, config: PhosonConfig) -> None:
        """Render a Rich table summarizing all collected configuration values.

        Args:
            config: The configuration to display.
        """
        table = Table(title="Phoson configuration summary", box=box.ROUNDED)
        table.add_column("Setting", style=f"{self.theme.accent} bold")
        table.add_column("Value", style=self.theme.text)
        table.add_row("Enabled providers", ", ".join(self.enabled_providers))
        table.add_row("Default provider", config.provider)
        table.add_row("Model", config.model)
        table.add_row("Sub-agent model", config.subagent_model or "—")
        table.add_row("Theme", config.theme)
        table.add_row("OpenRouter", self._mask_secret(config.openrouter_api_key))
        table.add_row("OpenAI", self._mask_secret(config.openai_api_key))
        table.add_row("Anthropic", self._mask_secret(config.anthropic_api_key))
        table.add_row("Ollama", config.ollama_base_url or "—")
        table.add_row("NVIDIA", self._mask_secret(config.nvidia_api_key))
        table.add_row("xAI / Grok", self._mask_secret(config.xai_api_key))
        table.add_row("Groq", self._mask_secret(config.groq_api_key))
        table.add_row("DeepSeek", self._mask_secret(config.deepseek_api_key))
        table.add_row("Alibaba Cloud", self._mask_secret(config.alibaba_api_key))
        table.add_row("Together AI", self._mask_secret(config.together_api_key))
        table.add_row(
            "Cheaper Inference", self._mask_secret(config.cheaperinference_api_key)
        )
        table.add_row("Perplexity", self._mask_secret(config.perplexity_api_key))
        table.add_row("LM Studio", config.lmstudio_base_url or "—")
        table.add_row("vLLM", config.vllm_base_url or "—")
        table.add_row("Azure endpoint", config.azure_openai_endpoint or "—")
        table.add_row("Azure key", self._mask_secret(config.azure_openai_api_key))
        table.add_row("Gemini", self._mask_secret(config.gemini_api_key))
        table.add_row("Mistral", self._mask_secret(config.mistral_api_key))
        table.add_row(
            "AWS Bedrock",
            "env credentials" if "bedrock" in self.enabled_providers else "—",
        )
        table.add_row("Fireworks", self._mask_secret(config.fireworks_api_key))
        table.add_row("Cohere", self._mask_secret(config.cohere_api_key))
        table.add_row("OmniRoute", config.omniroute_base_url or "—")
        table.add_row("OmniRoute key", self._mask_secret(config.omniroute_api_key))
        table.add_row("OpenCode", self._mask_secret(config.opencode_api_key))
        table.add_row("ChatGPT", self._chatgpt_summary())
        table.add_row("Google Code Assist", self._google_code_assist_summary())
        plugin_names = [
            PLUGIN_LABELS[spec][0]
            if isinstance(spec, str) and spec in PLUGIN_LABELS
            else (spec if isinstance(spec, str) else str(spec))
            for spec in config.plugins
        ]
        table.add_row("Plugins", ", ".join(plugin_names) or "—")
        table.add_row("Sessions dir", str(config.sessions_dir))
        table.add_row("Max iterations", str(config.max_iterations))
        table.add_row("Safe mode", "on" if config.safe_mode else "off")
        self.console.print()
        self.console.print(table)

    def _chatgpt_summary(self) -> str:
        """One summary-table cell for the ChatGPT subscription login.

        Reads ``~/.phoson/auth.json`` only (no network, no token).
        """
        from phoson_llm.auth.chatgpt import auth_status

        return self._subscription_summary(auth_status())

    def _google_code_assist_summary(self) -> str:
        """One summary-table cell for the Google Code Assist login.

        Reads ``~/.phoson/auth-google.json`` only (no network, no token).
        """
        from phoson_llm.auth.code_assist import auth_status

        return self._subscription_summary(auth_status())

    @staticmethod
    def _subscription_summary(status) -> str:
        """Render a subscription login as an email/plan summary cell."""
        if not status.logged_in:
            return "not signed in"
        return f"{status.email or 'signed in'} ({status.plan_type or 'unknown plan'})"

    async def _choose_default_provider(self, current: str) -> str:
        """Prompt the user to select the default provider from enabled ones.

        Accepts a number, a provider name, or Enter to keep ``current``.

        Args:
            current: The currently active provider name.

        Returns:
            The selected provider name.
        """
        while True:
            self.console.print(
                Text(
                    "\nChoose the default provider for the main REPL:",
                    style=self.theme.muted,
                )
            )
            for idx, provider in enumerate(self.enabled_providers, start=1):
                marker = "▶" if provider == current else "•"
                self.console.print(
                    f"  {idx}. {marker} {provider_label(provider)} ({provider})"
                )
            raw = (await self._prompt_text("default provider", current)).strip().lower()
            if not raw:
                if current in self.enabled_providers:
                    return current
                return self.enabled_providers[0]
            if raw.isdigit() and 1 <= int(raw) <= len(self.enabled_providers):
                return self.enabled_providers[int(raw) - 1]
            if raw in self.enabled_providers:
                return raw
            self.console.print(
                Text("Invalid provider selection.", style=f"bold {self.theme.err}")
            )

    async def _prompt_text(self, label: str, default: str | None = None) -> str:
        """Display a labeled text prompt and return the user's input.

        Returns ``default`` when the user submits an empty response.

        Args:
            label: The prompt label shown to the user.
            default: Value returned on empty input.

        Returns:
            The entered text, or ``default`` if nothing was typed.
        """
        suffix = f" [{default}]" if default else ""
        result = await self.session.prompt_async(
            [
                ("class:wizard.label", f"{label}"),
                ("class:wizard.default", suffix),
                ("class:wizard.input", "> "),
            ],
            complete_style=CompleteStyle.COLUMN,
            # ``is_password`` is *stateful* on PromptSession: a previous
            # secret prompt leaves it ``True`` and passing nothing (None)
            # does not reset it, so plain prompts must opt out explicitly.
            is_password=False,
        )
        return result.strip() or (default or "")

    async def _int_prompt(
        self, label: str, default: int, *, minimum: int | None = None
    ) -> int:
        """Prompt for an integer value, retrying until a valid integer is entered.

        Args:
            label: The prompt label shown to the user.
            default: Value used when the user submits an empty response.

        Returns:
            The parsed integer.
        """
        while True:
            value = await self._prompt_text(label, str(default))
            try:
                parsed = int(value)
            except ValueError:
                self.console.print(
                    Text(
                        "Please enter a valid integer.", style=f"bold {self.theme.err}"
                    )
                )
                continue
            if minimum is not None and parsed < minimum:
                self.console.print(
                    Text(
                        f"Please enter an integer of at least {minimum}.",
                        style=f"bold {self.theme.err}",
                    )
                )
                continue
            return parsed

    @property
    def explicit_secret_fields(self) -> frozenset[str]:
        """Secret fields for which setup received explicit non-empty input."""
        return frozenset(self._explicit_secret_fields)

    async def _secret_prompt(
        self,
        label: str,
        default: str | None = None,
        *,
        field_name: str | None = None,
    ) -> str | None:
        """Prompt for a secret value (e.g. API key) with masked input.

        Displays a masked version of the current value as the default hint.
        Returns the existing value unchanged when the user submits nothing.

        Args:
            label: The prompt label shown to the user.
            default: Existing secret value; shown masked, returned on empty input.

        Returns:
            The entered secret, or ``default`` if nothing was typed.
        """
        masked = self._mask_secret(default)
        suffix = f" [{masked}]" if default else ""
        result = await self.session.prompt_async(
            [
                ("class:wizard.label", f"{label}"),
                ("class:wizard.default", suffix),
                ("class:wizard.input", "> "),
            ],
            is_password=True,
        )
        result = result.strip()
        if result and field_name is not None:
            self._explicit_secret_fields.add(field_name)
        return result or default

    async def _confirm(self, label: str, default: bool = True) -> bool:
        """Prompt for a yes/no confirmation.

        Args:
            label: Question text shown to the user.
            default: Value returned when the user submits an empty response.

        Returns:
            ``True`` for affirmative responses, ``False`` otherwise.
        """
        suffix = "Y/n" if default else "y/N"
        result = await self._prompt_text(f"{label} ({suffix})", "")
        value = result.strip().lower()
        if not value:
            return default
        return value in {"y", "yes", "1", "true", "on"}

    def _mask_secret(self, value: str | None) -> str:
        """Return a masked representation of a secret string.

        Shows the first and last 4 characters for secrets longer than 8
        characters; replaces everything else with bullet characters.

        Args:
            value: The secret to mask, or ``None``.

        Returns:
            A masked string, or ``"—"`` when ``value`` is absent.
        """
        if not value:
            return "—"
        if len(value) <= 8:
            return "•" * len(value)
        return f"{value[:4]}{'•' * (len(value) - 8)}{value[-4:]}"

    def _infer_enabled_providers(self, config: PhosonConfig) -> list[str]:
        """Infer which providers are likely enabled from the config.

        A provider is considered enabled when its credential is present *or*
        it is the currently configured active provider (so the wizard always
        shows at least one entry pre-selected).

        Args:
            config: The current configuration to inspect.

        Returns:
            Ordered list of enabled provider names.
        """
        if config.enabled_providers is not None:
            return canonicalize_enabled_providers(
                list(config.enabled_providers),
                active_provider=config.provider,
                allow_transient_active=getattr(config, "_provider_source", "explicit")
                in {"env", "cli"},
            )

        enabled: list[str] = []
        if config.openrouter_api_key or config.provider == "openrouter":
            enabled.append("openrouter")
        if config.openai_api_key or config.provider == "openai":
            enabled.append("openai")
        if config.anthropic_api_key or config.provider == "anthropic":
            enabled.append("anthropic")
        if config.ollama_base_url or config.provider == "ollama":
            enabled.append("ollama")
        if config.nvidia_api_key or config.provider == "nvidia":
            enabled.append("nvidia")
        if config.xai_api_key or config.provider in ("xai", "grok"):
            enabled.append("xai")
        if config.groq_api_key or config.provider == "groq":
            enabled.append("groq")
        if config.deepseek_api_key or config.provider == "deepseek":
            enabled.append("deepseek")
        if config.alibaba_api_key or config.provider == "alibaba":
            enabled.append("alibaba")
        if config.together_api_key or config.provider == "together":
            enabled.append("together")
        if config.cheaperinference_api_key or config.provider == "cheaperinference":
            enabled.append("cheaperinference")
        if config.perplexity_api_key or config.provider == "perplexity":
            enabled.append("perplexity")
        if config.lmstudio_base_url or config.provider == "lmstudio":
            enabled.append("lmstudio")
        if config.vllm_base_url or config.vllm_api_key or config.provider == "vllm":
            enabled.append("vllm")
        if config.azure_openai_api_key or config.provider == "azure":
            enabled.append("azure")
        if config.gemini_api_key or config.provider in ("gemini", "google"):
            enabled.append("gemini")
        if config.mistral_api_key or config.provider == "mistral":
            enabled.append("mistral")
        if config.provider in ("bedrock", "aws"):
            enabled.append("bedrock")
        if config.fireworks_api_key or config.provider == "fireworks":
            enabled.append("fireworks")
        if config.cohere_api_key or config.provider == "cohere":
            enabled.append("cohere")
        if (
            config.omniroute_api_key
            or config.omniroute_base_url
            or config.provider == "omniroute"
        ):
            enabled.append("omniroute")
        if config.opencode_api_key or config.provider == "opencode":
            enabled.append("opencode")
        if config.provider == "chatgpt" or _chatgpt_logged_in():
            enabled.append("chatgpt")
        if config.provider == "google-code-assist" or _google_code_assist_logged_in():
            enabled.append("google-code-assist")
        return enabled or [config.provider]


def _chatgpt_logged_in() -> bool:
    """Whether a ChatGPT subscription login is stored (no network).

    ``chatgpt`` has no ``config.toml`` credential: its only credential is the
    OAuth token file, so the wizard pre-selects it when that file exists.
    """
    from phoson_llm.auth.chatgpt import has_tokens

    return has_tokens()


def _google_code_assist_logged_in() -> bool:
    """Whether a Google Code Assist login is stored (no network).

    Like ``chatgpt`` its only credential is the OAuth token file
    (``~/.phoson/auth-google.json``), so the wizard pre-selects it when that
    file exists. The auth module is imported lazily.
    """
    from phoson_llm.auth.code_assist import has_tokens

    return has_tokens()


async def run_install_wizard(config: PhosonConfig | None = None) -> PhosonConfig:
    """Run the interactive wizard.

    Raises:
        SetupCancelled: The user aborted with Ctrl+C or Ctrl+D; the passed
            (or default) configuration is left untouched.
    """
    wizard = SetupWizard(config=config)
    return await wizard.run()
