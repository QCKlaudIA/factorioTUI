"""Settings screen: factorio server settings, tool settings, player lists, TUI access."""

import logging

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import (Button, Footer, Header, Input, Label, OptionList, Select, Static, Switch,
                             TabbedContent, TabPane)
from textual.widgets.option_list import Option

from ... import config, installer, ops, server_config, users
from ..widgets.dialogs import ConfirmDialog, InputDialog

log = logging.getLogger(__name__)

LIST_LABELS = {"adminlist": "Admins", "whitelist": "Whitelist (only these may join, if not empty)", "banlist": "Banned"}


def _row(label: str, widget) -> Horizontal:
    row = Horizontal(Label(label, classes="lbl"), widget, classes="row")
    return row


class SettingsScreen(Screen):
    """Tabs: Server | Container | Players | Access."""

    DEFAULT_CSS = """
    SettingsScreen .row { height: auto; margin-bottom: 1; }
    SettingsScreen .lbl { width: 28; padding-top: 1; }
    SettingsScreen Input { width: 1fr; }
    SettingsScreen Button { margin-right: 2; }
    SettingsScreen OptionList { height: 12; border: round $primary; margin: 1 0; }
    SettingsScreen .hint { color: $text-muted; margin-bottom: 1; height: auto; }
    SettingsScreen #lists-select { width: 50; }
    """

    def compose(self) -> ComposeResult:
        s = self.app.settings
        srv = server_config.load_server_settings(s)
        yield Header()
        with TabbedContent(initial="tab-server"):
            with TabPane("Server", id="tab-server"), VerticalScroll():
                yield Static("Factorio server-settings.json. Applied at the next server start.", classes="hint")
                yield _row("Server name", Input(str(srv["name"]), id="name", max_length=100))
                yield _row("Description", Input(str(srv["description"]).replace("\n", " "), id="description", max_length=1000))
                yield _row("Tags (comma separated)", Input(", ".join(srv["tags"]), id="tags"))
                yield _row("Max players (0 = no limit)", Input(str(srv["max_players"]), id="max_players"))
                yield _row("Game password", Input(str(srv["game_password"]), id="game_password", password=True))
                yield _row("Autosave interval (min)", Input(str(srv["autosave_interval"]), id="autosave_interval"))
                yield _row("Autosave slots", Input(str(srv["autosave_slots"]), id="autosave_slots"))
                yield _row("Kick AFK after (min, 0=off)", Input(str(srv["afk_autokick_interval"]), id="afk_autokick_interval"))
                yield _row("List publicly", Switch(bool(srv["visibility"]["public"]), id="public"))
                yield _row("Visible on LAN", Switch(bool(srv["visibility"]["lan"]), id="lan"))
                yield _row("Verify players online", Switch(bool(srv["require_user_verification"]), id="verify"))
                yield _row("Pause when empty", Switch(bool(srv["auto_pause"]), id="auto_pause"))
                yield Button("Save server settings", id="save-server", variant="success")
            with TabPane("Container", id="tab-container"), VerticalScroll():
                yield Static("Tool settings. Ports apply after a restart; version policy applies at the next update.",
                             classes="hint")
                yield _row("Game port (UDP)", Input(str(s.port), id="port"))
                yield _row("RCON port (local TCP)", Input(str(s.rcon_port), id="rcon_port"))
                yield _row("Release channel", Select([("stable (Steam default)", "stable"), ("experimental", "experimental")],
                                                     value=s.release_channel, allow_blank=False, id="channel"))
                yield _row("Pin version (empty = latest)", Input(s.pinned_version, id="pinned", placeholder="e.g. 2.1.25"))
                yield _row("Base image", Select([("alpine", "alpine"), ("debian", "debian")], value=s.base_image,
                                                allow_blank=False, id="base_image"))
                yield _row("Default map preset", Input(s.map_preset, id="map_preset"))
                yield _row("Backups kept", Input(str(s.keep_backups), id="keep_backups"))
                yield _row("Old versions kept", Input(str(s.keep_images), id="keep_images"))
                yield _row("Daily auto-update", Switch(s.auto_update, id="auto_update"))
                yield _row("factorio.com username", Input(s.mod_portal_username, id="portal_user"))
                # the saved token is never loaded into the form: empty = keep the saved one
                yield _row("factorio.com token", Input("", id="portal_token", password=True,
                                                       placeholder="saved - leave empty to keep" if s.mod_portal_token
                                                       else "not set"))
                with Horizontal():
                    yield Button("Save", id="save-container", variant="success")
                    yield Button("Remove token", id="clear-token", variant="error")
                    yield Button("New RCON password", id="rcon-pw")
            with TabPane("Players", id="tab-players"):
                yield _row("List", Select([(v, k) for k, v in LIST_LABELS.items()], value="adminlist",
                                           allow_blank=False, id="lists-select"))
                yield OptionList(id="names")
                with Horizontal():
                    yield Button("Add", id="list-add", variant="success")
                    yield Button("Remove", id="list-remove", variant="error")
            with TabPane("Access", id="tab-access"):
                yield Static("Host users who may open this tool (group "
                             f"'{config.ACCESS_GROUP}'; sudo/wheel members always may).", classes="hint")
                yield OptionList(id="members")
                with Horizontal():
                    yield Button("Add user", id="user-add", variant="success")
                    yield Button("Remove user", id="user-remove", variant="error")
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_names()
        self._refresh_members()

    # --- server tab ---------------------------------------------------------
    @on(Button.Pressed, "#save-server")
    def _save_server(self) -> None:
        q = self.query_one
        changes = {
            "name": q("#name", Input).value, "description": q("#description", Input).value,
            "tags": q("#tags", Input).value, "max_players": q("#max_players", Input).value,
            "game_password": q("#game_password", Input).value,
            "autosave_interval": q("#autosave_interval", Input).value,
            "autosave_slots": q("#autosave_slots", Input).value,
            "afk_autokick_interval": q("#afk_autokick_interval", Input).value,
            "visibility": {"public": q("#public", Switch).value, "lan": q("#lan", Switch).value},
            "require_user_verification": q("#verify", Switch).value, "auto_pause": q("#auto_pause", Switch).value,
        }
        app = self.app

        def op():
            for w in ops.save_server_settings(app.settings, app.user, changes):
                yield w
        app.run_operation("Save server settings", op, quiet=True)

    # --- container tab --------------------------------------------------------
    @on(Button.Pressed, "#save-container")
    def _save_container(self) -> None:
        q = self.query_one
        try:
            changes = {
                "port": int(q("#port", Input).value), "rcon_port": int(q("#rcon_port", Input).value),
                "base_image": str(q("#base_image", Select).value), "map_preset": q("#map_preset", Input).value.strip(),
                "keep_backups": int(q("#keep_backups", Input).value), "keep_images": int(q("#keep_images", Input).value),
                "mod_portal_username": q("#portal_user", Input).value.strip(),
            }
            token = q("#portal_token", Input).value.strip()
            if token:
                changes["mod_portal_token"] = token
                q("#portal_token", Input).value = ""          # do not keep the secret in the widget
        except ValueError:
            self.notify("Ports and the keep counts must be whole numbers.", severity="error")
            return
        channel, pinned = str(q("#channel", Select).value), q("#pinned", Input).value.strip()
        auto = q("#auto_update", Switch).value
        app = self.app

        def op():
            for note in ops.update_tool_settings(app.settings, app.user, changes):
                yield note
            s = app.settings
            if (channel, pinned) != (s.release_channel, s.pinned_version):
                for w in installer.set_version_policy(s, app.user, channel, pinned):
                    yield f"warning: {w}"
                yield f"Version policy: {channel}{' pinned to ' + pinned if pinned else ''}; run an update to apply."
            if auto != s.auto_update:
                installer.install_auto_update_timer(s, auto)
                yield f"Daily auto-update {'enabled' if auto else 'disabled'}."
            yield "Settings saved."
        app.run_operation("Save settings", op, quiet=True)

    @on(Button.Pressed, "#clear-token")
    def _clear_token(self) -> None:
        app = self.app

        def op():
            ops.update_tool_settings(app.settings, app.user, {"mod_portal_token": ""})
            yield "Token removed. Portal downloads and public listing stop working until you enter a new one."
        app.push_screen(ConfirmDialog("Remove the saved factorio.com token?"),
                        lambda yes: app.run_operation("Remove token", op, quiet=True) if yes else None)

    @on(Button.Pressed, "#rcon-pw")
    def _rcon_pw(self) -> None:
        app = self.app

        def op():
            ops.regenerate_rcon_password(app.settings, app.user)
            yield "New RCON password written; restart the server so it uses it."
        app.push_screen(ConfirmDialog("Generate a new RCON password?\n(needs a server restart)"),
                        lambda yes: app.run_operation("RCON password", op, quiet=True) if yes else None)

    # --- players tab ------------------------------------------------------------
    def _kind(self) -> str:
        return str(self.query_one("#lists-select", Select).value)

    def _refresh_names(self) -> None:
        box = self.query_one("#names", OptionList)
        box.clear_options()
        box.add_options([Option(n, id=n) for n in server_config.load_list(self.app.settings, self._kind())])

    @on(Select.Changed, "#lists-select")
    def _list_changed(self) -> None:
        self._refresh_names()

    def _change_list(self, kind: str, names: list[str], title: str) -> None:
        app = self.app

        def op():
            for note in ops.save_player_list(app.settings, app.user, kind, names):
                yield note
            yield "Saved."
        app.run_operation(title, op, quiet=True)

    @on(Button.Pressed, "#list-add")
    def _list_add(self) -> None:
        kind = self._kind()

        def got(name: str | None) -> None:
            if name:
                self._change_list(kind, [*server_config.load_list(self.app.settings, kind), name.strip()], "Add player")

        def check(v: str) -> str | None:
            try:
                server_config.check_player_name(v)
            except server_config.ConfigError as exc:
                return str(exc)
            return None

        self.app.push_screen(InputDialog(f"Player name to add to {LIST_LABELS[kind].split(' (')[0].lower()}:",
                                         validator=check), got)

    @on(Button.Pressed, "#list-remove")
    def _list_remove(self) -> None:
        box = self.query_one("#names", OptionList)
        if box.highlighted is None:
            self.notify("Select a name first.", severity="warning")
            return
        name = box.get_option_at_index(box.highlighted).id
        kind = self._kind()
        self._change_list(kind, [n for n in server_config.load_list(self.app.settings, kind) if n != name],
                          "Remove player")

    def on_screen_resume(self) -> None:
        self._refresh_names()
        self._refresh_members()

    # --- access tab ---------------------------------------------------------------
    def _refresh_members(self) -> None:
        box = self.query_one("#members", OptionList)
        box.clear_options()
        box.add_options([Option(n, id=n) for n in users.list_tui_users()])

    @on(Button.Pressed, "#user-add")
    def _user_add(self) -> None:
        app = self.app

        def op_for(name: str):
            def op():
                ops.add_tui_user(app.user, name)
                yield f"{name} can use the tool after logging in again."
            return op

        def got(name: str | None) -> None:
            if name:
                app.run_operation("Add user", op_for(name.strip()), quiet=True)

        app.push_screen(InputDialog("Host user name to give access:",
                                    validator=lambda v: None if config._NAME_RE.match(v.strip()) else "not a valid user name"),
                        got)

    @on(Button.Pressed, "#user-remove")
    def _user_remove(self) -> None:
        box = self.query_one("#members", OptionList)
        if box.highlighted is None:
            self.notify("Select a user first.", severity="warning")
            return
        name = box.get_option_at_index(box.highlighted).id
        app = self.app

        def op():
            ops.remove_tui_user(app.user, name)
            yield f"{name} no longer has access."
        app.push_screen(ConfirmDialog(f"Remove {name}'s access to this tool?"),
                        lambda yes: app.run_operation("Remove user", op, quiet=True) if yes else None)
