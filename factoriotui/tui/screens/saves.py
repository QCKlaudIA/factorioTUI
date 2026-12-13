"""Saves screen: manage worlds, upload from / download to the user's home."""

import logging
from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Header, Static

from ... import config, ops, saves
from ..util import human_size, human_time
from ..widgets.dialogs import ConfirmDialog, InputDialog
from ..widgets.file_picker import FilePickerScreen

log = logging.getLogger(__name__)


class SavesScreen(Screen):
    """DataTable of saves with actions."""

    DEFAULT_CSS = """
    SavesScreen #hint { height: auto; padding: 0 1; }
    SavesScreen DataTable { height: 1fr; border: round $primary; }
    SavesScreen #buttons { height: auto; padding: 1 0; }
    SavesScreen Button { margin-right: 2; margin-bottom: 1; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="hint")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="buttons"):
            yield Button("Upload", id="upload", variant="success")
            yield Button("Download", id="download")
            yield Button("Set active", id="active", variant="primary")
            yield Button("Use newest", id="newest")
            yield Button("New map", id="newmap")
            yield Button("Backup all", id="backup")
            yield Button("Delete", id="delete", variant="error")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#table", DataTable)
        table.add_columns("Name", "Size", "Modified", "Type", "Active")
        self.refresh_data()
        self.set_interval(5, self.refresh_data)       # autosaves appear while the server runs

    def action_refresh(self) -> None:
        self.refresh_data()

    # --- data ------------------------------------------------------------
    def refresh_data(self) -> None:
        if not self.is_attached:
            return
        settings = self.app.settings
        table = self.query_one("#table", DataTable)
        keep = self._selected()
        table.clear()
        found = saves.list_saves(settings)
        for s in found:
            table.add_row(s.name, human_size(s.size), human_time(s.mtime),
                          "autosave" if s.is_autosave else "save", "[b green]*[/b green]" if s.is_active else "",
                          key=s.name)
        if keep:
            for i, s in enumerate(found):
                if s.name == keep:
                    table.move_cursor(row=i)
        mode = f"fixed: {settings.active_save}" if settings.active_save else "the newest save is loaded"
        self.query_one("#hint", Static).update(
            f"{len(found)} save(s) in {settings.saves_dir}  -  start mode: {mode}")

    def _selected(self) -> str | None:
        table = self.query_one("#table", DataTable)
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value
        except Exception:
            return None

    def _need_selection(self) -> str | None:
        name = self._selected()
        if name is None:
            self.notify("Select a save first.", severity="warning")
        return name

    # --- actions -----------------------------------------------------------
    @on(Button.Pressed, "#upload")
    def _upload(self) -> None:
        app = self.app

        def picked(path: Path | None) -> None:
            if path is None:
                return
            app.last_dir = path.parent
            exists = (app.settings.saves_dir / f"{path.stem}.zip").exists()

            def run(make_active: bool, overwrite: bool) -> None:
                def op():
                    info = ops.upload_save(app.settings, app.user, path, make_active, overwrite)
                    yield f"Uploaded {info.name} ({human_size(info.size)})"
                    if make_active:
                        yield "It is the active save now; restart the server to load it."
                app.run_operation("Upload save", op)

            def ask_active(overwrite: bool) -> None:
                app.push_screen(ConfirmDialog(f"Make '{path.stem}' the active save (loaded on the next start)?"),
                                lambda yes: run(bool(yes), overwrite))

            if exists:
                app.push_screen(ConfirmDialog(f"A save named '{path.stem}' already exists. Replace it?"),
                                lambda yes: ask_active(True) if yes else None)
            else:
                ask_active(False)

        app.push_screen(FilePickerScreen(app.user, app.last_dir, (".zip",), title="Select a save file (.zip)"), picked)

    @on(Button.Pressed, "#download")
    def _download(self) -> None:
        name = self._need_selection()
        if not name:
            return
        app = self.app

        def got(folder: str | None) -> None:
            if folder:
                def op():
                    yield "Copying (the server saves first if this is the running game)..."
                    yield f"Saved to {ops.download_save(app.settings, app.user, name, folder)}"
                app.run_operation("Download save", op)

        app.push_screen(InputDialog(f"Download '{name}' into this folder of your home directory\n(created if missing):",
                                    default="factorio-saves", validator=lambda v: None if v else "enter a folder"), got)

    @on(Button.Pressed, "#active")
    def _set_active(self) -> None:
        name = self._need_selection()
        if name:
            self._apply_active(name)

    @on(Button.Pressed, "#newest")
    def _use_newest(self) -> None:
        self._apply_active(None)

    def _apply_active(self, name: str | None) -> None:
        app = self.app

        def op():
            restart_needed = ops.set_active_save(app.settings, app.user, name)
            yield f"Start mode: {'fixed save ' + name if name else 'newest save'}"
            if restart_needed:
                yield "The unit changed: restart the server to apply it (Dashboard > Restart)."
        app.run_operation("Set active save", op, quiet=True)

    @on(Button.Pressed, "#newmap")
    def _new_map(self) -> None:
        app = self.app

        def named(name: str | None) -> None:
            if not name:
                return
            presets = saves.list_presets()

            def preset_chosen(preset: str | None) -> None:
                if preset is None:
                    return
                app.run_operation("New map", ops.new_map, app.settings, app.user, name, preset or None)

            app.push_screen(InputDialog(
                "Map preset (empty = use your map-gen settings):\n" + ", ".join(presets), default="",
                validator=lambda v: None if v == "" or v in presets else "unknown preset"), preset_chosen)

        def check(value: str) -> str | None:
            if not config.is_valid_save_name(value):
                return "letters, digits, space, _ - . only"
            if (app.settings.saves_dir / f"{value}.zip").exists():
                return "a save with this name exists"
            return None

        app.push_screen(InputDialog("Name of the new map:", validator=check), named)

    @on(Button.Pressed, "#backup")
    def _backup(self) -> None:
        self.app.run_operation("Backup saves", ops.backup_saves, self.app.settings, self.app.user, quiet=True)

    @on(Button.Pressed, "#delete")
    def _delete(self) -> None:
        name = self._need_selection()
        if not name:
            return
        app = self.app

        def op():
            backup = ops.delete_save(app.settings, app.user, name)
            yield f"Deleted {name}; a backup is kept as {backup.name}"

        app.push_screen(ConfirmDialog(f"Delete the save '{name}'?\n(a backup copy is kept)"),
                        lambda yes: app.run_operation("Delete save", op, quiet=True) if yes else None)
