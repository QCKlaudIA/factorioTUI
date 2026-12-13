"""Textual application root.

Textual works well over SSH (pure terminal, mouse + keyboard). Each SSH user
gets their own process; shared state is on disk (settings, lock, audit log),
so screens poll periodically to reflect changes made by other users.

Screen map:
    Dashboard (default)  - status, version, players, recent activity, start/stop
    Server               - install / update / version policy / rollback / uninstall, live log
    Saves                - list, upload from / download to your home, active save, new map, backups
    Mods, Settings       - next phase
"""

import dataclasses
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App
from textual.binding import Binding
from textual.screen import ModalScreen

from .. import config, installer, system
from ..access import InvokingUser
from ..config import Settings
from .screens.dashboard import DashboardScreen
from .screens.mods import ModsScreen
from .screens.saves import SavesScreen
from .screens.settings import SettingsScreen
from .screens.server import ServerScreen
from .widgets.dialogs import ProgressLogDialog

log = logging.getLogger(__name__)


class FactorioTUI(App):
    """Main app. Holds the shared Settings and InvokingUser for all screens."""

    TITLE = "factoriotui"
    SCREENS = {"dashboard": DashboardScreen, "server": ServerScreen, "saves": SavesScreen, "mods": ModsScreen, "settings": SettingsScreen}
    BINDINGS = [
        ("d", "show('dashboard')", "Dashboard"),
        ("s", "show('server')", "Server"),
        ("w", "show('saves')", "Saves"),
        ("m", "show('mods')", "Mods"),
        ("c", "show('settings')", "Settings"),
        ("q", "quit", "Quit"),
        # Arrow keys move focus between buttons/fields. Widgets that use the
        # arrows themselves (tables, lists, inputs, tabs, dropdowns) handle
        # them first, so only keys nobody else wants reach these.
        Binding("down", "focus_next", show=False),
        Binding("right", "focus_next", show=False),
        Binding("up", "focus_previous", show=False),
        Binding("left", "focus_previous", show=False),
    ]

    def __init__(self, settings: Settings, user: InvokingUser):
        super().__init__()
        self.settings = settings
        self.user = user
        self.sub_title = f"{user.name}"
        self._config_mtime = self._mtime()
        self.last_dir: Path | None = None         # remembered by the file picker

    # --- lifecycle -------------------------------------------------------
    def on_mount(self) -> None:
        first = "dashboard" if installer.is_installed(self.settings) else "server"
        self.push_screen(first)
        if first == "server":
            self.notify("Not installed yet - press Install to build the server image.", timeout=8)
        self.set_interval(5, self.refresh_shared_state)

    # --- navigation ------------------------------------------------------
    def action_show(self, name: str) -> None:
        if isinstance(self.screen, ModalScreen):         # don't navigate away from a dialog
            return
        if self.screen.__class__ is self.SCREENS[name]:
            return
        self.switch_screen(name)

    def action_soon(self, what: str) -> None:
        self.notify(f"{what} screen is not implemented yet.", severity="warning")

    # --- shared state ----------------------------------------------------
    @staticmethod
    def _mtime() -> float:
        try:
            return config.CONFIG_FILE.stat().st_mtime
        except OSError:
            return 0.0

    def refresh_shared_state(self) -> None:
        """Reload settings other sessions changed, show who is busy."""
        mtime = self._mtime()
        if mtime != self._config_mtime:
            self._config_mtime = mtime
            fresh = config.load_settings()
            for f in dataclasses.fields(self.settings):
                setattr(self.settings, f.name, getattr(fresh, f.name))
            self._refresh_screen()
        holder = system.lock_holder()
        self.sub_title = f"{self.user.name}  |  busy: {holder}" if holder else self.user.name

    def _refresh_screen(self) -> None:
        """Ask the topmost normal screen (not a dialog) to reload its data."""
        for screen in reversed(self.screen_stack):
            if not isinstance(screen, ModalScreen):
                refresh = getattr(screen, "refresh_data", None)
                if callable(refresh):
                    refresh()
                return

    # --- long running operations ------------------------------------------
    def run_operation(self, title: str, func: Callable[..., Any], *args: Any, quiet: bool = False) -> None:
        """Run a blocking function or generator in a worker with a live log dialog.

        All long tasks (build, update ...) go through here so the UI stays
        responsive. Generators yield progress lines.

        quiet=True is for simple actions (start, announce, save settings ...):
        no dialog while it runs or when it succeeds, only a notification with
        the last message. If it fails, the dialog opens with the error.
        """
        dialog = None if quiet else ProgressLogDialog(title)
        if dialog is not None:
            self.push_screen(dialog)

        def work() -> None:
            if dialog is not None:
                dialog.ready.wait(5)
            ok, message = True, ""
            lines: list[str] = []
            try:
                result = func(*args)
                if result is not None and hasattr(result, "__next__"):
                    for line in result:
                        lines.append(str(line))
                        if dialog is not None:
                            self.call_from_thread(dialog.write_line, str(line))
            except system.OperationLocked as exc:
                ok, message = False, f"Busy: {exc}"
            except Exception as exc:                      # shown to the user, details in the app log
                log.exception("operation %r failed", title)
                ok, message = False, f"{type(exc).__name__}: {exc}"
            if dialog is not None:
                self.call_from_thread(dialog.finish, ok, message)
                self.call_from_thread(self._operation_done, title, ok)
            else:
                self.call_from_thread(self._quiet_done, title, ok, lines, message)

        self.run_worker(work, thread=True, exit_on_error=False, name=title)

    def _quiet_done(self, title: str, ok: bool, lines: list[str], message: str) -> None:
        if not ok:
            self.push_screen(ProgressLogDialog(title, lines, (False, message)))
            self._operation_done(title, False)
            return
        self._config_mtime = self._mtime()
        self._refresh_screen()
        if lines:                                          # notes the user should read, e.g. "restart to apply"
            self.notify("\n".join(lines[-4:]), title=title, timeout=10)
        else:
            self.notify(f"{title}: done")

    def _operation_done(self, title: str, ok: bool) -> None:
        self._config_mtime = self._mtime()
        self._refresh_screen()
        self.notify(f"{title}: {'done' if ok else 'failed'}", severity="information" if ok else "error")


def main(settings: Settings, user: InvokingUser) -> None:
    """Start the TUI."""
    FactorioTUI(settings, user).run()
