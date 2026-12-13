"""Modal file/directory picker restricted to the invoking user's home."""

from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.markup import escape
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList
from textual.widgets.option_list import Option

from ... import files
from ...access import InvokingUser
from ..util import human_size

UP = "__up__"


class FilePickerScreen(ModalScreen["Path | None"]):
    """Returns the chosen Path via dismiss(), or None on cancel.

    Listings go through files.list_dir, so the user cannot browse outside
    their home directory or see anything they could not read themselves.
    """

    DEFAULT_CSS = """
    FilePickerScreen { align: center middle; }
    FilePickerScreen > Vertical {
        width: 80%; max-width: 110; height: 80%; border: thick $primary; background: $surface; padding: 1 2;
    }
    FilePickerScreen OptionList { height: 1fr; margin: 1 0; }
    FilePickerScreen Horizontal { height: auto; align-horizontal: right; }
    FilePickerScreen Button { margin-left: 2; }
    FilePickerScreen #error { color: $error; height: auto; }
    """
    BINDINGS = [("escape", "cancel", "Cancel"), ("backspace", "up", "Up")]

    def __init__(self, user: InvokingUser, start: Path | None = None, suffixes: tuple[str, ...] = (),
                 select_dir: bool = False, title: str = "Select a file"):
        super().__init__()
        self._user = user
        self._suffixes = suffixes
        self._select_dir = select_dir
        self._title = title
        self._show_hidden = False
        self._entries: list[files.FileEntry] = []
        try:
            self._cwd = files.resolve_in_home(user, start or user.home)
        except PermissionError:
            self._cwd = files.resolve_in_home(user, user.home)

    @property
    def cwd(self) -> Path:
        return self._cwd

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title, id="title")
            yield Label("", id="path")
            yield OptionList(id="entries")
            yield Label("", id="error")
            with Horizontal():
                yield Button("Show hidden", id="hidden")
                if self._select_dir:
                    yield Button("Select this folder", id="here", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.navigate(self._cwd)
        self.query_one("#entries", OptionList).focus()

    def _home(self) -> Path:
        return files.resolve_in_home(self._user, self._user.home)

    def _display(self, path: Path) -> str:
        home = self._home()
        return "~" if path == home else f"~/{path.relative_to(home)}"

    def navigate(self, path: Path) -> None:
        """Show a directory; stays where it is (with a message) if it cannot be read."""
        error = self.query_one("#error", Label)
        try:
            target = files.resolve_in_home(self._user, path)
            entries = files.list_dir(self._user, target, self._suffixes, self._show_hidden)
        except (PermissionError, OSError) as exc:
            error.update(escape(str(exc)))
            return
        error.update("")
        self._cwd = target
        self._entries = [e for e in entries if e.is_dir] if self._select_dir else entries
        options: list[Option] = []
        if target != self._home():
            options.append(Option("[b]..[/b]  (up)", id=UP))
        for i, e in enumerate(self._entries):
            label = f"[b]{escape(e.path.name)}/[/b]" if e.is_dir else f"{escape(e.path.name)}  [dim]{human_size(e.size)}[/dim]"
            options.append(Option(label, id=str(i)))
        if not self._entries:
            options.append(Option("[dim](nothing here)[/dim]", disabled=True))
        entries_widget = self.query_one("#entries", OptionList)
        entries_widget.clear_options()
        entries_widget.add_options(options)
        entries_widget.highlighted = 1 if len(options) > 1 and options[0].id == UP else 0
        self.query_one("#path", Label).update(f"[b]{escape(self._display(target))}[/b]")

    @on(OptionList.OptionSelected, "#entries")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id == UP:
            self.action_up()
            return
        entry = self._entries[int(event.option.id)]
        if entry.is_dir:
            self.navigate(entry.path)
        elif not self._select_dir:
            self.dismiss(entry.path)

    def action_up(self) -> None:
        if self._cwd != self._home():
            self.navigate(self._cwd.parent)

    @on(Button.Pressed, "#hidden")
    def _toggle_hidden(self, event: Button.Pressed) -> None:
        self._show_hidden = not self._show_hidden
        event.button.label = "Hide hidden" if self._show_hidden else "Show hidden"
        self.navigate(self._cwd)

    @on(Button.Pressed, "#here")
    def _here(self) -> None:
        self.dismiss(self._cwd)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)
