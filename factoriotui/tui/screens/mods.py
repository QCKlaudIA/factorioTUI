"""Mods screen: installed mods and DLC, upload, portal search/download, updates."""

import logging
from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static

from ... import mods, ops
from ..widgets.dialogs import ConfirmDialog
from ..widgets.file_picker import FilePickerScreen

log = logging.getLogger(__name__)


class PortalSearchScreen(ModalScreen["str | None"]):
    """Search the mod portal; dismisses with the chosen mod name (or None)."""

    DEFAULT_CSS = """
    PortalSearchScreen { align: center middle; }
    PortalSearchScreen > Vertical {
        width: 90%; max-width: 120; height: 85%; border: thick $primary; background: $surface; padding: 1 2;
    }
    PortalSearchScreen DataTable { height: 1fr; margin: 1 0; }
    PortalSearchScreen Horizontal { height: auto; align-horizontal: right; }
    PortalSearchScreen Button { margin-left: 2; }
    PortalSearchScreen #status { height: auto; }
    """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, settings):
        super().__init__()
        self._settings = settings
        self.results: list[mods.PortalResult] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Search the Factorio mod portal (name, title or summary):")
            yield Input(placeholder="e.g. train, rails, belt ...", id="query")
            yield Static("", id="status")
            yield DataTable(id="results", cursor_type="row", zebra_stripes=True)
            with Horizontal():
                yield Button("Cancel", id="cancel")
                yield Button("Download", id="download", variant="success", disabled=True)

    def on_mount(self) -> None:
        self.query_one("#results", DataTable).add_columns("Name", "Title", "Downloads", "Latest", "Summary")
        self.query_one("#query", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)

    @on(Input.Submitted, "#query")
    def _search(self, event: Input.Submitted) -> None:
        self.query_one("#status", Static).update("Searching ... (the first search downloads the mod list)")
        self.run_worker(lambda: self._do_search(event.value), thread=True, exit_on_error=False, exclusive=True)

    def _do_search(self, query: str) -> None:
        try:
            found = mods.portal_search(self._settings, query)
            self.app.call_from_thread(self._show, found, "")
        except mods.ModError as exc:
            self.app.call_from_thread(self._show, [], str(exc))

    def _show(self, found: list[mods.PortalResult], error: str) -> None:
        self.results = found
        table = self.query_one("#results", DataTable)
        table.clear()
        for r in found:
            table.add_row(r.name, r.title, str(r.downloads), r.latest_version, r.summary[:60], key=r.name)
        self.query_one("#download", Button).disabled = not found
        self.query_one("#status", Static).update(error or f"{len(found)} result(s), most downloaded first")
        if found:
            table.focus()

    def _chosen(self) -> str | None:
        table = self.query_one("#results", DataTable)
        if table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value

    @on(DataTable.RowSelected, "#results")
    @on(Button.Pressed, "#download")
    def _download(self) -> None:
        name = self._chosen()
        if name:
            self.dismiss(name)


class ModsScreen(Screen):
    """Installed mods + DLC with actions."""

    DEFAULT_CSS = """
    ModsScreen #hint { height: auto; padding: 0 1; }
    ModsScreen #problems { height: auto; padding: 0 1; color: $warning; }
    ModsScreen DataTable { height: 1fr; border: round $primary; }
    ModsScreen #buttons { height: auto; padding: 1 0; }
    ModsScreen Button { margin-right: 2; margin-bottom: 1; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="hint")
        yield Static("", id="problems")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="buttons"):
            yield Button("Enable/Disable", id="toggle", variant="primary")
            yield Button("Upload", id="upload", variant="success")
            yield Button("From portal", id="portal", variant="success")
            yield Button("Update all", id="updates")
            yield Button("Remove", id="remove", variant="error")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#table", DataTable).add_columns("Name", "Version", "Title", "Kind", "Enabled")
        self.refresh_data()

    def action_refresh(self) -> None:
        self.refresh_data()

    def refresh_data(self) -> None:
        if not self.is_attached:
            return
        settings = self.app.settings
        table = self.query_one("#table", DataTable)
        keep = self._selected()
        table.clear()
        listed = mods.list_mods(settings)
        for i, m in enumerate(listed):
            kind = "base" if m.name == mods.BASE_MOD else "DLC" if m.builtin else "old version" if m.superseded else "mod"
            on_off = "[b green]yes[/b green]" if m.enabled and not m.superseded else "[dim]no[/dim]"
            table.add_row(m.name, m.version, m.title, kind, on_off, key=f"{m.name}={m.version}")
            if keep == f"{m.name}={m.version}":
                table.move_cursor(row=i)
        have_creds = bool(settings.mod_portal_username and settings.mod_portal_token)
        self.query_one("#hint", Static).update(
            f"{sum(1 for m in listed if not m.builtin)} mod zip(s) in {settings.mods_dir}  -  "
            "changes apply after a server restart"
            + ("" if have_creds else "  -  portal downloads need your factorio.com username/token (Settings)"))
        problems = mods.check_dependencies(settings)
        self.query_one("#problems", Static).update("\n".join(f"! {p}" for p in problems[:6]))

    def _selected(self) -> str | None:
        table = self.query_one("#table", DataTable)
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value
        except Exception:
            return None

    def _selected_mod(self) -> mods.ModInfo | None:
        key = self._selected()
        if key is None:
            self.notify("Select a mod first.", severity="warning")
            return None
        name, _, version = key.rpartition("=")
        return next((m for m in mods.list_mods(self.app.settings) if m.name == name and m.version == version), None)

    # --- actions -----------------------------------------------------------
    @on(Button.Pressed, "#toggle")
    def _toggle(self) -> None:
        m = self._selected_mod()
        if not m:
            return
        app = self.app
        if m.name == mods.BASE_MOD or m.superseded:
            self.notify("The base game and old versions cannot be toggled.", severity="warning")
            return

        def op():
            problems = ops.set_mod_enabled(app.settings, app.user, m.name, not m.enabled)
            yield f"{m.name} is now {'disabled' if m.enabled else 'enabled'}; restart the server to apply it."
            for p in problems:
                yield f"warning: {p}"
        app.run_operation("Toggle mod", op, quiet=True)

    @on(Button.Pressed, "#upload")
    def _upload(self) -> None:
        app = self.app

        def picked(path: Path | None) -> None:
            if path is None:
                return
            app.last_dir = path.parent

            def op(overwrite: bool = False):
                info = ops.upload_mod(app.settings, app.user, path, overwrite)
                yield f"Installed {info.name} {info.version} (enabled); restart the server to apply it."
                for p in mods.check_dependencies(app.settings):
                    yield f"warning: {p}"
            app.run_operation("Upload mod", op)

        app.push_screen(FilePickerScreen(app.user, app.last_dir, (".zip",), title="Select a mod file (.zip)"), picked)

    @on(Button.Pressed, "#portal")
    def _portal(self) -> None:
        app = self.app
        if not (app.settings.mod_portal_username and app.settings.mod_portal_token):
            self.notify("Enter your factorio.com username and token in Settings first.", severity="warning")
            return

        def chosen(name: str | None) -> None:
            if name:
                app.run_operation(f"Download {name}", ops.download_mod, app.settings, app.user, name)

        app.push_screen(PortalSearchScreen(app.settings), chosen)

    @on(Button.Pressed, "#updates")
    def _updates(self) -> None:
        app = self.app
        if not (app.settings.mod_portal_username and app.settings.mod_portal_token):
            self.notify("Enter your factorio.com username and token in Settings first.", severity="warning")
            return
        app.run_operation("Update mods", ops.update_mods, app.settings, app.user)

    @on(Button.Pressed, "#remove")
    def _remove(self) -> None:
        m = self._selected_mod()
        if not m:
            return
        if m.builtin:
            self.notify("The base game and DLC cannot be removed (use Enable/Disable).", severity="warning")
            return
        app = self.app

        def op():
            ops.remove_mod(app.settings, app.user, m.name)
            yield f"Removed {m.name}; the files are kept in {app.settings.backup_dir / 'mods'}"

        app.push_screen(ConfirmDialog(f"Remove the mod '{m.name}' (all versions)?\n(the files are kept in the backup folder)"),
                        lambda yes: app.run_operation("Remove mod", op, quiet=True) if yes else None)
