"""Server screen: install, update, version policy, rollback, uninstall, live log."""

import logging
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.markup import escape
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, RichLog, Static

from ... import config, installer, release, rcon, service
from ..widgets.dialogs import ConfirmDialog, InputDialog

log = logging.getLogger(__name__)


class ServerScreen(Screen):
    """Install/update the containerised server and watch its log."""

    DEFAULT_CSS = """
    ServerScreen #versions { border: round $primary; padding: 0 1; height: auto; }
    ServerScreen #prereq { border: round $warning; padding: 0 1; height: auto; display: none; }
    ServerScreen #buttons { height: auto; padding: 1 0; }
    ServerScreen Button { margin-right: 2; }
    ServerScreen #journal { border: round $panel; height: 1fr; min-height: 8; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def __init__(self) -> None:
        super().__init__()
        self._local_versions: list[str] = []
        self._players: list[str] = []
        self._journal_text = ""

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("loading...", id="versions")
        yield Static("", id="prereq")
        with Horizontal(id="buttons"):
            yield Button("Install", id="install", variant="success")
            yield Button("Update", id="update", variant="primary")
            yield Button("Rebuild", id="rebuild")
            yield Button("Version policy", id="policy")
            yield Button("Rollback", id="rollback")
            yield Button("Auto-update", id="autoupdate")
            yield Button("Uninstall", id="uninstall", variant="error")
        yield RichLog(id="journal", wrap=True, markup=False, highlight=False, max_lines=2000)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#versions").border_title = "Versions"
        self.query_one("#prereq").border_title = "Prerequisites"
        self.query_one("#journal").border_title = "Server log (journald)"
        self.refresh_data()
        self.set_interval(5, self.refresh_data)

    def action_refresh(self) -> None:
        self.refresh_data()

    # --- data ------------------------------------------------------------
    def refresh_data(self) -> None:
        if self.is_attached:
            self._load()

    @work(thread=True, exclusive=True, exit_on_error=False)
    def _load(self) -> None:
        settings = self.app.settings
        data: dict[str, Any] = {"installed": installer.is_installed(settings)}
        try:
            data["versions"] = installer.version_info(settings)
            data["status"] = service.status(settings)
            data["players"] = rcon.online_players(settings) if data["status"].running else []
            data["journal"] = service.journal(settings, 80) if data["status"].installed else []
            if not data["installed"]:
                data["prereq"] = installer.check_prerequisites()
        except Exception as exc:
            log.exception("server screen refresh failed")
            data["error"] = f"{type(exc).__name__}: {exc}"
        self.app.call_from_thread(self._apply, data)

    def _apply(self, data: dict[str, Any]) -> None:
        if not self.is_attached:
            return
        settings = self.app.settings
        installed = data["installed"]
        for button, enabled in (("install", not installed), ("update", installed), ("rebuild", installed),
                                ("rollback", installed), ("uninstall", installed), ("autoupdate", installed)):
            self.query_one(f"#{button}", Button).disabled = not enabled
        self.query_one("#autoupdate", Button).label = f"Auto-update: {'on' if settings.auto_update else 'off'}"
        if "error" in data:
            self.query_one("#versions", Static).update(f"[red]{escape(data['error'])}[/red]")
            return
        vi = data["versions"]
        self._local_versions = vi.local_versions
        self._players = data["players"]
        policy = f"pinned {settings.pinned_version}" if settings.pinned_version else f"channel {settings.release_channel}"
        lines = [
            f"Installed          {escape(vi.installed or '-')}",
            f"Target             {escape(vi.target or 'unknown (factorio.com unreachable)')}   ({escape(policy)})"
            + ("   [b yellow]update available[/b yellow]" if vi.update_available else ""),
            f"Latest stable      {escape(vi.latest_stable or '?')}   (what Steam players get by default)",
            f"Latest experimental {escape(vi.latest_experimental or '?')}",
            f"Local images       {escape(', '.join(vi.local_versions) or '-')}   base: {settings.base_image}",
        ]
        self.query_one("#versions", Static).update("\n".join(lines))
        prereq = self.query_one("#prereq", Static)
        report = data.get("prereq")
        if report is not None and report.messages:
            prereq.update("\n".join(("[red]x[/red] " if not report.ok else "[yellow]![/yellow] ") + escape(m)
                                    for m in report.messages))
            prereq.display = True
        else:
            prereq.display = False
        text = "\n".join(data["journal"])
        if text != self._journal_text:                   # avoid flicker: only rewrite when changed
            self._journal_text = text
            log_widget = self.query_one("#journal", RichLog)
            log_widget.clear()
            for line in data["journal"]:
                log_widget.write(line)

    # --- actions -----------------------------------------------------------
    def _confirm_if_players(self, what: str, action) -> None:
        if not self._players:
            action()
            return
        msg = f"{len(self._players)} player(s) online ({', '.join(self._players)}).\n{what} anyway?"
        self.app.push_screen(ConfirmDialog(msg), lambda ok: action() if ok else None)

    @on(Button.Pressed, "#install")
    def _install(self) -> None:
        self.app.run_operation("Install", installer.install, self.app.settings, self.app.user)

    @on(Button.Pressed, "#update")
    def _update(self) -> None:
        self._confirm_if_players("Update (restarts the server)", lambda: self.app.run_operation(
            "Update", installer.update, self.app.settings, self.app.user))

    @on(Button.Pressed, "#rebuild")
    def _rebuild(self) -> None:
        self._confirm_if_players("Rebuild (restarts the server)", lambda: self.app.run_operation(
            "Rebuild image", installer.update, self.app.settings, self.app.user, True))

    @on(Button.Pressed, "#policy")
    def _policy(self) -> None:
        settings = self.app.settings

        def check(value: str) -> str | None:
            if value in ("", "stable", "experimental"):
                return None
            try:
                release.parse_version(value)
            except ValueError:
                return "enter 'stable', 'experimental' or a version like 2.1.25"
            return None

        def got(value: str | None) -> None:
            if value is None:
                return
            channel = value if value in config.CHANNELS else "stable"
            pinned = "" if value in ("", "stable", "experimental") else value

            def apply():
                yield from installer.set_version_policy(settings, self.app.user, channel, pinned)
                yield "Saved. Press Update to switch to the new target version."

            self.app.run_operation("Version policy", apply, quiet=True)

        self.app.push_screen(InputDialog(
            "Follow 'stable' (= Steam default), 'experimental', or pin a version (e.g. 2.1.25):",
            default=settings.pinned_version or settings.release_channel, validator=check), got)

    @on(Button.Pressed, "#rollback")
    def _rollback(self) -> None:
        options = [v for v in self._local_versions if v != self.app.settings.installed_version]
        if not options:
            self.notify("No older image is available locally.", severity="warning")
            return

        def got(value: str | None) -> None:
            if value:
                self._confirm_if_players(f"Roll back to {value}", lambda: self.app.run_operation(
                    "Rollback", installer.rollback, self.app.settings, self.app.user, value))

        self.app.push_screen(InputDialog(
            f"Roll back to which version? Available: {', '.join(options)}", default=options[0],
            validator=lambda v: None if v in options else "not one of the available versions"), got)

    @on(Button.Pressed, "#autoupdate")
    def _autoupdate(self) -> None:
        enable = not self.app.settings.auto_update

        def apply():
            yield f"{'Enabling' if enable else 'Disabling'} the daily update timer"
            installer.install_auto_update_timer(self.app.settings, enable)
            yield "Done (runs daily, skips the restart while players are online)" if enable else "Done"

        self.app.run_operation("Auto-update", apply, quiet=True)

    @on(Button.Pressed, "#uninstall")
    def _uninstall(self) -> None:
        settings = self.app.settings

        def second(delete_data: bool | None) -> None:
            if delete_data is None:
                return
            self.app.run_operation("Uninstall", installer.uninstall, settings, self.app.user, delete_data)

        def first(ok: bool) -> None:
            if ok:
                self.app.push_screen(ConfirmDialog(
                    "Also DELETE ALL DATA (saves, mods, config)?\n"
                    "A tar.gz of the saves is written to your home directory first.\n"
                    "Yes = delete data, No = keep data."), second)

        self.app.push_screen(ConfirmDialog(
            "Remove the server service and all its images?", require_text=settings.service_name), first)
