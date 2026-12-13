"""Dashboard: one-glance overview and quick actions."""

import logging
from collections.abc import Callable
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.markup import escape
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Static

from ... import installer, ops, rcon, service, system
from ..widgets.dialogs import ConfirmDialog, InputDialog

log = logging.getLogger(__name__)


class DashboardScreen(Screen):
    """Status panel, players, activity log, start/stop/restart buttons."""

    DEFAULT_CSS = """
    DashboardScreen #top { height: auto; }
    DashboardScreen .box { border: round $primary; padding: 0 1; height: auto; min-height: 6; width: 1fr; }
    DashboardScreen #activity { height: 1fr; min-height: 8; }
    DashboardScreen #buttons { height: auto; padding: 1 0; }
    DashboardScreen Button { margin-right: 2; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def __init__(self) -> None:
        super().__init__()
        self._players: list[str] = []
        self._running = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="top"):
            yield Static("loading...", id="status", classes="box")
            yield Static("", id="players", classes="box")
        yield Static("", id="activity", classes="box")
        with Horizontal(id="buttons"):
            yield Button("Start", id="start", variant="success")
            yield Button("Stop", id="stop", variant="error")
            yield Button("Restart", id="restart", variant="warning")
            yield Button("Announce", id="announce")
            yield Button("Backup saves", id="backup")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#status").border_title = "Server"
        self.query_one("#players").border_title = "Players"
        self.query_one("#activity").border_title = "Recent activity and crashes (all users)"
        self.refresh_data()
        self.set_interval(5, self.refresh_data)

    def action_refresh(self) -> None:
        self.refresh_data()

    # --- data ------------------------------------------------------------
    def refresh_data(self) -> None:
        """Pull fresh status in a worker (systemctl / rcon / network may be slow)."""
        if self.is_attached:
            self._load()

    @work(thread=True, exclusive=True, exit_on_error=False)
    def _load(self) -> None:
        settings = self.app.settings
        data: dict[str, Any] = {}
        try:
            data["status"] = service.status(settings)
            data["versions"] = installer.version_info(settings)
            data["players"] = rcon.online_players(settings) if data["status"].running else []
        except Exception as exc:                      # keep the dashboard alive on any backend error
            log.exception("dashboard refresh failed")
            data["error"] = f"{type(exc).__name__}: {exc}"
        data["activity"] = system.read_audit_tail(15)
        try:
            data["crashes"] = service.crash_events(settings)
        except Exception:                             # the journal is a bonus, never break the dashboard
            log.exception("reading restarts from the journal failed")
            data["crashes"] = []
        self.app.call_from_thread(self._apply, data)

    def _apply(self, data: dict[str, Any]) -> None:
        if not self.is_attached:
            return
        settings = self.app.settings
        if "error" in data:
            self.query_one("#status", Static).update(f"[red]{escape(data['error'])}[/red]")
        else:
            st, vi = data["status"], data["versions"]
            colour = {"active": "green", "failed": "red", "not-installed": "yellow"}.get(st.active_state, "yellow")
            lines = [f"Service   [{colour}]{st.active_state}/{st.sub_state}[/{colour}]"
                     + (f"  since {escape(st.since)}" if st.running and st.since else "")]
            ver = vi.installed or "-"
            target = f"{vi.target or '?'} ({'pinned' if settings.pinned_version else settings.release_channel})"
            lines.append(f"Factorio  {escape(ver)}   target {escape(target)}"
                         + ("   [b yellow]update available[/b yellow]" if vi.update_available else ""))
            lines.append(f"Save      {escape(settings.active_save) if settings.active_save else 'newest save'}")
            lines.append(f"Port      {settings.port}/udp   rcon 127.0.0.1:{settings.rcon_port}")
            self.query_one("#status", Static).update("\n".join(lines))
            self._running = st.running
        self._players = data.get("players", [])
        text = ("\n".join(escape(p) for p in self._players)
                or ("[dim]nobody online[/dim]" if self._running else "[dim]server not running[/dim]"))
        self.query_one("#players", Static).update(f"{len(self._players)} online\n{text}")
        entries = [(ln[:19], f"[red]{escape(ln)}[/red]") for ln in data.get("crashes", [])]
        entries += [(ln[:19], escape(ln)) for ln in data["activity"]]
        entries.sort(key=lambda e: e[0])                       # both logs start with an ISO timestamp
        self.query_one("#activity", Static).update(
            "\n".join(text for _, text in entries[-15:]) or "[dim]nothing logged yet[/dim]")

    # --- actions -----------------------------------------------------------
    def _confirm_if_players(self, what: str, action: Callable[[], None]) -> None:
        if not self._players:
            action()
            return
        msg = f"{len(self._players)} player(s) online ({', '.join(self._players)}).\n{what} anyway?"
        self.app.push_screen(ConfirmDialog(msg), lambda ok: action() if ok else None)

    @on(Button.Pressed, "#start")
    def _start(self) -> None:
        self.app.run_operation("Start server", ops.start_server, self.app.settings, self.app.user, quiet=True)

    @on(Button.Pressed, "#stop")
    def _stop(self) -> None:
        self._confirm_if_players("Stop", lambda: self.app.run_operation(
            "Stop server", ops.stop_server, self.app.settings, self.app.user, quiet=True))

    @on(Button.Pressed, "#restart")
    def _restart(self) -> None:
        self._confirm_if_players("Restart", lambda: self.app.run_operation(
            "Restart server", ops.restart_server, self.app.settings, self.app.user, quiet=True))

    @on(Button.Pressed, "#announce")
    def _announce(self) -> None:
        def got(message: str | None) -> None:
            if message:
                self.app.run_operation("Announce", ops.announce, self.app.settings, self.app.user, message,
                                           quiet=True)
        self.app.push_screen(InputDialog("Message to all players:", validator=lambda v: None if v else "empty"), got)

    @on(Button.Pressed, "#backup")
    def _backup(self) -> None:
        self.app.run_operation("Backup saves", ops.backup_saves, self.app.settings, self.app.user, quiet=True)
