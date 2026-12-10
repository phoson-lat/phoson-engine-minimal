"""Modal Float dialogs for the full-screen front end (issue #187).

Extracted from ``app.py`` to keep ``PhosonApp`` focused on layout, scroll and
lifecycle.  The dialog bodies are unchanged — this is a move, not a rewrite.

``PhosonApp.run_float_*`` remain thin delegates so the public surface used by
``confirmation.py`` and ``command_host.py`` (``self.app.run_float_*``) is
untouched, and ``keys.py`` can still resolve them by name.
"""

import asyncio
from typing import Any, cast
from collections.abc import Callable, Sequence, Coroutine

from prompt_toolkit.widgets import Frame, TextArea
from prompt_toolkit.layout.layout import FocusableElement
from prompt_toolkit.formatted_text import AnyFormattedText
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.containers import Float, HSplit, Window
from prompt_toolkit.key_binding.key_bindings import KeyBindings

from phoson_agent import Choice, Question, FormField, QuestionsResult

from ..pickers import BasePicker

#: Script lines shown in a permission card before the rest is elided.
CARD_MAX_LINES = 40


def _text(render: Any) -> AnyFormattedText:
    """Our renderers return ``list[tuple[str, str]]``: valid formatted text,
    but prompt-toolkit (>= 3.0.53) types it as the invariant
    ``StyleAndTextTuples``, so the checker needs the hand-off spelled out."""
    return cast(AnyFormattedText, render)


def bash_card_rows(command: str, *, title: str | None = None) -> list[tuple[str, str]]:
    """T-6: the permission card's content fragments (testable unit).

    Title + the command in monospace + the three actions. The Float
    wrapper (:meth:`PhosonApp.run_float_bash_card`) renders exactly
    these rows, so the test suite asserts on this function. A custom
    ``title`` marks a script (``run_code``): it is shown line by line,
    without the shell prompt, up to :data:`CARD_MAX_LINES` lines.
    """
    if title is None:
        body = [("class:prompt.model", f"  $ {command}\n")]
        heading = "Run bash command?"
    else:
        heading = title
        lines = command.splitlines() or [""]
        shown = lines[:CARD_MAX_LINES]
        body = [("class:prompt.model", f"  {line}\n") for line in shown]
        if len(lines) > len(shown):
            body.append(
                ("class:footer", f"  … {len(lines) - len(shown)} more line(s)\n")
            )
    return [
        ("class:title", f"  {heading}\n\n"),
        *body,
        ("\n", ""),
        ("class:footer", "  [y] Yes    [a] Always    [n] No / Esc\n"),
    ]


class FloatsController:
    """Owns the modal Float lifecycle (pickers, confirmations, forms).

    References the owning ``PhosonApp`` (``app``) to reach the root
    container, the focus target, and the ``Application``.  The app's float
    state (``_active_float`` / ``_float_kb``) and ``_root_container`` stay on
    the app — ``_build_application`` and ``_build_layout`` read them directly
    — so the controller only mutates them through ``app``.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self._lock = asyncio.Lock()
        self._form_error = ""

    @property
    def _root_container(self) -> Any:
        # Lazily resolved (not in ``__init__``): the container is built in
        # ``PhosonApp._build_layout``, which runs *after* this controller is
        # created, so caching it eagerly would capture ``None``.
        return self.app._root_container

    @property
    def _prompt_input(self) -> Any:
        return self.app._prompt_input

    # ── Open / close ───────────────────────────────────────────────────────

    def open_float(
        self, float_: Float, kb: KeyBindings, focus_target: FocusableElement
    ) -> None:
        self._root_container.floats.append(float_)
        self.app._float_kb = kb
        self.app._active_float = float_
        self.app.app.layout.focus(focus_target)
        self.app.app.invalidate()

    def close_float(self, float_: Float) -> None:
        if float_ in self._root_container.floats:
            self._root_container.floats.remove(float_)
        if self.app._active_float is float_:
            self.app._float_kb = None
            self.app._active_float = None
            self.app.app.layout.focus(self._prompt_input)
        self.app.app.invalidate()

    # ── Dialogs ────────────────────────────────────────────────────────────

    async def run_float_picker(self, picker: BasePicker) -> Any:
        async with self._lock:
            return await self._run_float_picker(picker)

    async def _run_float_picker(self, picker: BasePicker) -> Any:
        """Show ``picker`` as a modal Float; return its result once resolved."""
        result_future: asyncio.Future = asyncio.get_running_loop().create_future()

        def on_done(result: object) -> None:
            if not result_future.done():
                result_future.set_result(result)

        picker._on_done = on_done
        picker._invalidate = self.app.app.invalidate

        float_ = picker.as_float()
        self.open_float(float_, picker._kb, picker._window)
        try:
            return await result_future
        finally:
            self.close_float(float_)

    async def run_float_confirm(self, prompt: str) -> bool:
        async with self._lock:
            return await self._run_float_confirm(prompt)

    async def _run_float_confirm(self, prompt: str) -> bool:
        """Show a yes/no Float; return the answer (False on cancel/Ctrl+C).

        Resolving "no" on Ctrl+C (rather than leaving it unhandled) matters
        once this is reused for the bash safe-mode confirmation: cancelling
        the run must not leave the awaiting tool call hanging on a Float
        nobody can answer anymore.
        """
        result_future: asyncio.Future = asyncio.get_running_loop().create_future()

        def resolve(answer: bool) -> None:
            if not result_future.done():
                result_future.set_result(answer)

        kb = KeyBindings()
        kb.add("y")(lambda event: resolve(True))  # noqa: ARG005
        kb.add("Y")(lambda event: resolve(True))  # noqa: ARG005
        kb.add("n")(lambda event: resolve(False))  # noqa: ARG005
        kb.add("N")(lambda event: resolve(False))  # noqa: ARG005
        kb.add("escape")(lambda event: resolve(False))  # noqa: ARG005
        kb.add("c-c")(lambda event: resolve(False))  # noqa: ARG005

        window = Window(
            content=FormattedTextControl(
                lambda: [
                    ("class:title", f"  {prompt}\n\n"),
                    ("class:footer", "  [y] Yes    [n] No / Esc\n"),
                ],
                focusable=True,
            ),
            always_hide_cursor=True,
        )
        float_ = Float(content=Frame(window), left=4, right=4, top=4, bottom=4)

        self.open_float(float_, kb, window)
        try:
            return await result_future
        finally:
            self.close_float(float_)

    async def run_float_bash_card(
        self,
        command: str,
        *,
        on_always: Callable[[str], Coroutine[Any, Any, None]] | None = None,
        title: str | None = None,
    ) -> bool:
        async with self._lock:
            return await self._run_float_bash_card(
                command, on_always=on_always, title=title
            )

    async def _run_float_bash_card(
        self,
        command: str,
        *,
        on_always: Callable[[str], Coroutine[Any, Any, None]] | None = None,
        title: str | None = None,
    ) -> bool:
        """T-6: the permission card — command in monospace, 3 actions.

        ``y`` runs the command once; ``a`` runs it and remembers this
        exact command as always-allowed (persisted by the caller through
        ``on_always``); ``n``/Esc denies. Rendered as a proper card
        (title + command body + action footer) instead of a generic
        yes/no modal string.
        """
        result_future: asyncio.Future = asyncio.get_running_loop().create_future()

        persistence_task: asyncio.Task | None = None
        always_selected = False

        def resolve(answer: bool) -> None:
            if always_selected or result_future.done():
                return
            result_future.set_result(answer)

        def resolve_always() -> None:
            nonlocal always_selected, persistence_task
            if always_selected or result_future.done():
                return
            always_selected = True
            persist = on_always
            if persist is None:
                result_future.set_result(True)
                return

            async def persist_then_approve() -> None:
                try:
                    await persist(command)
                except asyncio.CancelledError:
                    if not result_future.done():
                        result_future.cancel()
                    raise
                except Exception as exc:
                    try:
                        self.app.sink.notify(
                            "error", f"Could not save bash permission: {exc}"
                        )
                    except Exception:  # noqa: BLE001 - denial must still resolve
                        pass
                    if not result_future.done():
                        result_future.set_result(False)
                else:
                    if not result_future.done():
                        result_future.set_result(True)

            persistence_task = asyncio.create_task(persist_then_approve())

        kb = KeyBindings()
        kb.add("y")(lambda event: resolve(True))  # noqa: ARG005
        kb.add("Y")(lambda event: resolve(True))  # noqa: ARG005
        kb.add("a")(lambda event: resolve_always())  # noqa: ARG005
        kb.add("A")(lambda event: resolve_always())  # noqa: ARG005
        kb.add("n")(lambda event: resolve(False))  # noqa: ARG005
        kb.add("N")(lambda event: resolve(False))  # noqa: ARG005
        kb.add("escape")(lambda event: resolve(False))  # noqa: ARG005
        kb.add("c-c")(lambda event: resolve(False))  # noqa: ARG005

        window = Window(
            content=FormattedTextControl(
                _text(lambda: bash_card_rows(command, title=title)),
                focusable=True,
            ),
            always_hide_cursor=True,
        )
        float_ = Float(content=Frame(window), left=4, right=4, top=4, bottom=4)

        self.open_float(float_, kb, window)
        try:
            return await result_future
        finally:
            if persistence_task is not None and not persistence_task.done():
                persistence_task.cancel()
                await asyncio.gather(persistence_task, return_exceptions=True)
            self.close_float(float_)

    async def run_float_select(
        self, title: str, message: str, choices: Sequence[Choice]
    ) -> str | None:
        async with self._lock:
            return await self._run_float_select(title, message, choices)

    async def _run_float_select(
        self, title: str, message: str, choices: Sequence[Choice]
    ) -> str | None:
        """Show a simple keyboard selector for a plugin interaction."""
        if not choices:
            return None
        result_future: asyncio.Future[str | None] = (
            asyncio.get_running_loop().create_future()
        )
        selected = 0
        kb = KeyBindings()

        def resolve(value: str | None) -> None:
            if not result_future.done():
                result_future.set_result(value)

        def move(delta: int) -> None:
            nonlocal selected
            selected = (selected + delta) % len(choices)
            self.app.app.invalidate()

        kb.add("up")(lambda event: move(-1))  # noqa: ARG005
        kb.add("down")(lambda event: move(1))  # noqa: ARG005
        kb.add("c-p")(lambda event: move(-1))  # noqa: ARG005
        kb.add("c-n")(lambda event: move(1))  # noqa: ARG005
        kb.add("enter")(lambda event: resolve(choices[selected].id))  # noqa: ARG005
        kb.add("escape")(lambda event: resolve(None))  # noqa: ARG005
        kb.add("c-c")(lambda event: resolve(None))  # noqa: ARG005

        def content() -> list[tuple[str, str]]:
            lines = [
                ("class:title", f"  {title}\n"),
                ("class:header", f"  {message}\n"),
            ]
            for index, choice in enumerate(choices):
                marker = "▸" if index == selected else " "
                style = "class:row.selected" if index == selected else "class:row"
                detail = f" — {choice.detail}" if choice.detail else ""
                lines.append((style, f"  {marker} {choice.label}{detail}\n"))
            lines.append(
                ("class:footer", "  ↑/↓ navigate  ·  Enter select  ·  Esc cancel\n")
            )
            return lines

        window = Window(
            content=FormattedTextControl(_text(content), focusable=True),
            always_hide_cursor=True,
        )
        float_ = Float(content=Frame(window), left=4, right=4, top=4, bottom=4)
        self.open_float(float_, kb, window)
        try:
            return await result_future
        finally:
            self.close_float(float_)

    async def run_float_form(
        self, title: str, fields: Sequence[FormField]
    ) -> dict[str, str] | None:
        async with self._lock:
            return await self._run_float_form(title, fields)

    def _form_error_content(self) -> list[tuple[str, str]]:
        """Formatted validation line used by the active form modal."""
        return [("class:error", f"  {self._form_error}\n")]

    async def _run_float_form(
        self, title: str, fields: Sequence[FormField]
    ) -> dict[str, str] | None:
        """Collect a small plugin form in a modal, never exposing widgets to plugins."""
        values: dict[str, TextArea] = {}
        widgets = []
        for field in fields:
            area = TextArea(
                text=field.default or "",
                password=field.kind == "password",
                height=1,
                multiline=False,
            )
            values[field.id] = area
            widgets.extend(
                [
                    Window(
                        content=FormattedTextControl(f"  {field.label}\n"), height=1
                    ),
                    area,
                ]
            )
        result_future: asyncio.Future[dict[str, str] | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._form_error = ""
        kb = KeyBindings()

        def resolve() -> None:
            result: dict[str, str] = {}
            errors: list[str] = []
            first_invalid: TextArea | None = None
            for field in fields:
                value = values[field.id].text.strip()
                if field.required and not value:
                    errors.append(f"{field.label} is required")
                    first_invalid = first_invalid or values[field.id]
                if field.kind == "integer" and value:
                    try:
                        int(value)
                    except ValueError:
                        errors.append(f"{field.label} must be an integer")
                        first_invalid = first_invalid or values[field.id]
                result[field.id] = value
            if errors:
                self._form_error = "; ".join(errors)
                if first_invalid is not None:
                    self.app.app.layout.focus(first_invalid)
                self.app.app.invalidate()
                return
            if not result_future.done():
                result_future.set_result(result)

        areas = list(values.values())

        def move_focus(delta: int) -> None:
            if not areas:
                return
            current = self.app.app.layout.current_control
            current_index = next(
                (index for index, area in enumerate(areas) if area.control is current),
                0,
            )
            self.app.app.layout.focus(areas[(current_index + delta) % len(areas)])

        kb.add("enter")(lambda event: resolve())  # noqa: ARG005
        kb.add("tab")(lambda event: move_focus(1))  # noqa: ARG005
        kb.add("s-tab")(lambda event: move_focus(-1))  # noqa: ARG005
        kb.add("escape")(lambda event: result_future.set_result(None))  # noqa: ARG005
        kb.add("c-c")(lambda event: result_future.set_result(None))  # noqa: ARG005
        validation_window = Window(
            content=FormattedTextControl(
                _text(self._form_error_content),
                focusable=not areas,
            ),
            height=1,
        )
        widgets.append(validation_window)
        body = HSplit(widgets)
        float_ = Float(
            content=Frame(body, title=title), left=4, right=4, top=4, bottom=4
        )
        self.open_float(float_, kb, areas[0] if areas else validation_window)
        try:
            return await result_future
        finally:
            self.close_float(float_)

    async def run_float_questions(
        self, title: str, questions: Sequence[Question]
    ) -> QuestionsResult | None:
        async with self._lock:
            return await self._run_float_questions(title, questions)

    async def _run_float_questions(
        self, title: str, questions: Sequence[Question]
    ) -> QuestionsResult | None:
        """Ask a batch of multiple-choice questions in one modal Float.

        One question is shown at a time inside a single Float (a wizard):
        ↑/↓ moves the option cursor, ←/→ (or Tab/Shift+Tab) switches between
        questions, digits ``1``–``4`` pick an option directly (``0`` = Other),
        Space toggles a multi-select option, Enter commits/advances (submitting
        on the last question), ``s`` skips the current question and ``F2``
        submits at any point. A trailing "Other" row opens a free-text field.
        Esc cancels the whole batch.
        """
        if not questions:
            return QuestionsResult(status="submitted")

        result_future: asyncio.Future[QuestionsResult | None] = (
            asyncio.get_running_loop().create_future()
        )
        picks: dict[str, list[str]] = {}
        other: dict[str, str] = {}
        index = 0
        cursor = 0
        cursors = [0] * len(questions)
        mode = {"value": "select"}
        kb = KeyBindings()
        other_area = TextArea(height=1, multiline=False)

        def question() -> Question:
            return questions[index]

        def row_count() -> int:
            return len(question().options) + (1 if question().allow_other else 0)

        def resolve(value: QuestionsResult | None) -> None:
            if not result_future.done():
                result_future.set_result(value)

        def submit() -> None:
            resolve(
                QuestionsResult(
                    status="submitted",
                    selections={qid: tuple(v) for qid, v in picks.items()},
                    other_text=dict(other),
                )
            )

        def advance() -> None:
            nonlocal index, cursor
            cursors[index] = cursor
            index += 1
            if index >= len(questions):
                submit()
                return
            cursor = cursors[index]
            self.app.app.invalidate()

        def commit() -> None:
            q = question()
            if cursor < len(q.options) and not q.multi_select:
                picks[q.id] = [q.options[cursor].id]
            # Multi-select: Space already toggled; Enter just commits/advances.
            advance()

        def skip() -> None:
            q = question()
            picks.pop(q.id, None)
            other.pop(q.id, None)
            advance()

        def move(delta: int) -> None:
            if mode["value"] == "other_text":
                return
            nonlocal cursor
            cursor = (cursor + delta) % row_count()
            self.app.app.invalidate()

        def switch_question(delta: int) -> None:
            nonlocal index, cursor
            if mode["value"] == "other_text":
                if delta < 0:
                    other_area.buffer.cursor_left()
                else:
                    other_area.buffer.cursor_right()
                self.app.app.invalidate()
                return
            target = index + delta
            if not 0 <= target < len(questions):
                return
            cursors[index] = cursor
            index = target
            cursor = cursors[index]
            self.app.app.invalidate()

        def start_other() -> None:
            mode["value"] = "other_text"
            self.app.app.layout.focus(other_area)
            self.app.app.invalidate()

        def back() -> None:
            mode["value"] = "select"
            self.app.app.layout.focus(content_window)
            self.app.app.invalidate()

        def submit_other() -> None:
            text = other_area.text.strip()
            if text:
                other[question().id] = text
            other_area.text = ""
            mode["value"] = "select"
            self.app.app.layout.focus(content_window)
            advance()

        def on_enter() -> None:
            if mode["value"] == "other_text":
                submit_other()
                return
            q = question()
            if q.allow_other and cursor == len(q.options):
                start_other()
                return
            commit()

        def toggle_option(position: int) -> None:
            q = question()
            if position >= len(q.options):
                return
            option = q.options[position]
            bucket = picks.setdefault(q.id, [])
            if option.id in bucket:
                bucket.remove(option.id)
            else:
                bucket.append(option.id)

        def on_space() -> None:
            if mode["value"] == "other_text":
                other_area.buffer.insert_text(" ")
                return
            q = question()
            if q.multi_select and cursor < len(q.options):
                toggle_option(cursor)
                self.app.app.invalidate()

        def on_digit(number: int) -> None:
            if mode["value"] == "other_text":
                other_area.buffer.insert_text(str(number))
                return
            nonlocal cursor
            q = question()
            if number == 0:
                if q.allow_other:
                    cursor = len(q.options)
                    start_other()
                return
            if 1 <= number <= len(q.options):
                cursor = number - 1
                if q.multi_select:
                    toggle_option(number - 1)
                    self.app.app.invalidate()
                else:
                    picks[q.id] = [q.options[number - 1].id]
                    advance()

        def on_escape() -> None:
            if mode["value"] == "other_text":
                back()
            else:
                resolve(None)

        def on_skip() -> None:
            if mode["value"] == "other_text":
                other_area.buffer.insert_text("s")
                return
            skip()

        kb.add("up")(lambda event: move(-1))  # noqa: ARG005
        kb.add("down")(lambda event: move(1))  # noqa: ARG005
        kb.add("c-p")(lambda event: move(-1))  # noqa: ARG005
        kb.add("c-n")(lambda event: move(1))  # noqa: ARG005
        kb.add("left")(lambda event: switch_question(-1))  # noqa: ARG005
        kb.add("right")(lambda event: switch_question(1))  # noqa: ARG005
        kb.add("tab")(lambda event: switch_question(1))  # noqa: ARG005
        kb.add("s-tab")(lambda event: switch_question(-1))  # noqa: ARG005
        kb.add("space")(lambda event: on_space())  # noqa: ARG005
        kb.add("s")(lambda event: on_skip())  # noqa: ARG005
        kb.add("f2")(lambda event: submit())  # noqa: ARG005
        kb.add("enter")(lambda event: on_enter())  # noqa: ARG005
        kb.add("escape")(lambda event: on_escape())  # noqa: ARG005
        kb.add("c-c")(lambda event: resolve(None))  # noqa: ARG005
        for number in range(10):
            kb.add(str(number))(
                lambda event, _n=number: on_digit(_n)  # noqa: ARG005
            )

        def breadcrumb() -> list[tuple[str, str]]:
            parts = []
            for position, item in enumerate(questions):
                answered = item.id in picks or item.id in other
                marker = "▸" if position == index else ("✓" if answered else "·")
                parts.append(f"{marker}{item.header}")
            return [("class:header", "  " + "  ".join(parts) + "\n")]

        def content() -> list[tuple[str, str]]:
            q = question()
            lines: list[tuple[str, str]] = [
                ("class:title", f"  {title}\n"),
                (
                    "class:header",
                    f"  Question {index + 1}/{len(questions)} · {q.header}\n",
                ),
                *breadcrumb(),
                ("", f"  {q.question}\n\n"),
            ]
            selected_ids = picks.get(q.id, [])
            for position, option in enumerate(q.options):
                marker = "▸" if position == cursor else " "
                if q.multi_select:
                    box = "[x]" if option.id in selected_ids else "[ ]"
                else:
                    box = "(•)" if option.id in selected_ids else "( )"
                detail = f" — {option.description}" if option.description else ""
                style = "class:row.selected" if position == cursor else "class:row"
                lines.append((style, f"  {marker} {box} {option.label}{detail}\n"))
            if q.allow_other:
                position = len(q.options)
                marker = "▸" if position == cursor else " "
                existing = other.get(q.id, "")
                suffix = f": {existing}" if existing else ":"
                style = "class:row.selected" if position == cursor else "class:row"
                lines.append((style, f"  {marker} ( ) Other{suffix}\n"))
            if mode["value"] == "other_text":
                lines.append(
                    ("class:footer", "  type answer · Enter confirm · Esc back\n")
                )
            else:
                toggle = "Space toggle · " if q.multi_select else ""
                lines.append(
                    (
                        "class:footer",
                        "  ↑/↓ option · ←/→ question · 1-4 pick · 0 other\n",
                    )
                )
                lines.append(
                    (
                        "class:footer",
                        f"  Enter next · {toggle}s skip · F2 submit · Esc cancel\n",
                    )
                )
            return lines

        content_window = Window(
            content=FormattedTextControl(_text(content), focusable=True),
            always_hide_cursor=True,
        )
        widgets: list[Any] = [content_window]
        if any(q.allow_other for q in questions):
            widgets.append(
                Window(content=FormattedTextControl("  Other: \n"), height=1)
            )
            widgets.append(other_area)
        body = HSplit(widgets)
        float_ = Float(
            content=Frame(body, title=title), left=4, right=4, top=4, bottom=4
        )
        self.open_float(float_, kb, content_window)
        try:
            return await result_future
        finally:
            self.close_float(float_)
