"""Reusable dialogs: confirmation, text input, progress log."""

import threading
from collections.abc import Callable

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RichLog

_DIALOG_CSS = """
{cls} { align: center middle; }
{cls} > Vertical {
    width: 70%; max-width: 100; height: auto; max-height: 90%;
    border: thick $primary; background: $surface; padding: 1 2;
}
{cls} Horizontal { height: auto; margin-top: 1; align-horizontal: right; }
{cls} Button { margin-left: 2; }
{cls} .error { color: $error; }
"""


class ConfirmDialog(ModalScreen[bool]):
    """Yes/No dialog; optional 'type X to confirm' for dangerous actions."""

    DEFAULT_CSS = _DIALOG_CSS.replace("{cls}", "ConfirmDialog")
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, message: str, require_text: str | None = None):
        super().__init__()
        self._message = message
        self._require = require_text

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._message)
            if self._require:
                yield Label(f"Type [b]{self._require}[/b] to confirm:")
                yield Input(id="confirm-text")
            with Horizontal():
                yield Button("Cancel", id="no")
                yield Button("Yes", id="yes", variant="error", disabled=bool(self._require))

    @on(Input.Changed, "#confirm-text")
    def _typed(self, event: Input.Changed) -> None:
        self.query_one("#yes", Button).disabled = event.value != self._require

    @on(Button.Pressed, "#yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_cancel(self) -> None:
        self.dismiss(False)


class InputDialog(ModalScreen["str | None"]):
    """Single text input (announce message, version, username...)."""

    DEFAULT_CSS = _DIALOG_CSS.replace("{cls}", "InputDialog")
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str, default: str = "",
                 validator: Callable[[str], str | None] | None = None):
        super().__init__()
        self._prompt, self._default, self._validator = prompt, default, validator

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._prompt)
            yield Input(value=self._default, id="value")
            yield Label("", id="error", classes="error")
            with Horizontal():
                yield Button("Cancel", id="cancel")
                yield Button("OK", id="ok", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#value", Input).focus()

    @on(Input.Submitted, "#value")
    @on(Button.Pressed, "#ok")
    def _submit(self) -> None:
        value = self.query_one("#value", Input).value.strip()
        if self._validator:
            problem = self._validator(value)
            if problem:
                self.query_one("#error", Label).update(problem)
                return
        self.dismiss(value)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ProgressLogDialog(ModalScreen[None]):
    """Shows streamed output of a running operation (build, update...)."""

    DEFAULT_CSS = _DIALOG_CSS.replace("{cls}", "ProgressLogDialog") + """
ProgressLogDialog > Vertical { width: 90%; height: 80%; max-width: 160; }
ProgressLogDialog RichLog { height: 1fr; border: round $panel; }
"""

    def __init__(self, title: str, lines: list[str] | None = None, result: tuple[bool, str] | None = None):
        super().__init__()
        self._title = title
        self._preload = (list(lines or []), result)       # an operation that already finished (quiet mode)
        self.finished = False
        self.ok: bool | None = None
        self.ready = threading.Event()        # set once mounted: workers wait for it before writing

    def on_mount(self) -> None:
        lines, result = self._preload
        for line in lines:
            self.write_line(line)
        if result is not None:
            self.finish(*result)
        self.ready.set()

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"[b]{self._title}[/b]  (running...)", id="title")
            yield RichLog(id="log", wrap=True, markup=False, highlight=False, max_lines=5000)
            with Horizontal():
                yield Button("Close", id="close", disabled=True)

    def write_line(self, line: str) -> None:
        """Called through app.call_from_thread from the worker."""
        self.query_one("#log", RichLog).write(line)

    def finish(self, ok: bool, message: str = "") -> None:
        self.finished, self.ok = True, ok
        colour = "green" if ok else "red"
        self.query_one("#title", Label).update(
            f"[b]{self._title}[/b]  [{colour}]{'done' if ok else 'failed'}[/{colour}]")
        if message:
            self.query_one("#log", RichLog).write(message)
        button = self.query_one("#close", Button)
        button.disabled = False
        button.focus()

    @on(Button.Pressed, "#close")
    def _close(self) -> None:
        self.dismiss(None)
