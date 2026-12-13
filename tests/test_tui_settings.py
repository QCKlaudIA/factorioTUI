"""Settings screen, driven headlessly."""

import asyncio
import json
import os
import time

import pytest
from textual.widgets import Input, OptionList, Select, Switch

from factoriotui import config, installer, rcon, service, users
from factoriotui.tui.app import FactorioTUI
from factoriotui.tui.screens.dashboard import DashboardScreen
from factoriotui.tui.screens.settings import SettingsScreen
from factoriotui.tui.widgets.dialogs import ProgressLogDialog

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())
VERSIONS = installer.VersionInfo("2.1.25", "2.1.25", "2.1.25", "2.1.27", False, ["2.1.25"])


@pytest.fixture(autouse=True)
def backend(settings, monkeypatch):
    config.save_settings(settings)
    monkeypatch.setattr(installer, "is_installed", lambda s: True)
    monkeypatch.setattr(installer, "version_info", lambda s: VERSIONS)
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "inactive", "dead", "", None))
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: [])
    monkeypatch.setattr(service, "is_active", lambda s: False)
    monkeypatch.setattr(rcon, "online_players", lambda s: [])
    monkeypatch.setattr(users, "get_service_account", lambda name: ACCOUNT)
    monkeypatch.setattr(users, "list_tui_users", lambda: ["jay"])


async def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def open_settings(app, pilot):
    assert await until(lambda: isinstance(app.screen, DashboardScreen))
    await pilot.press("c")
    assert await until(lambda: isinstance(app.screen, SettingsScreen))
    await pilot.pause()


async def finish_dialog(app, pilot):
    """Wait for the operation just started. Quiet operations end with a toast and no dialog;
    failures (and long operations) open the log dialog, which is closed here."""
    await pilot.pause()
    assert await until(lambda: not any(w.is_running for w in app.workers))
    await pilot.pause()
    if not isinstance(app.screen, ProgressLogDialog):
        return True
    dialog = app.screen
    assert await until(lambda: dialog.finished)
    ok = dialog.ok
    await pilot.click("#close")
    assert await until(lambda: isinstance(app.screen, SettingsScreen))
    return ok


def test_save_server_settings(settings, user):
    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 50)) as pilot:
            await open_settings(app, pilot)
            screen = app.screen
            screen.query_one("#name", Input).value = "Jay's base"
            screen.query_one("#max_players", Input).value = "6"
            screen.query_one("#lan", Switch).value = False
            screen.query_one("#save-server").press()
            assert await finish_dialog(app, pilot)
            data = json.loads((settings.config_dir / "server-settings.json").read_text())
            assert data["name"] == "Jay's base" and data["max_players"] == 6 and data["visibility"]["lan"] is False

    asyncio.run(scenario())


def test_invalid_server_settings_show_error(settings, user):
    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 50)) as pilot:
            await open_settings(app, pilot)
            app.screen.query_one("#autosave_interval", Input).value = "0"
            app.screen.query_one("#save-server").press()
            assert not await finish_dialog(app, pilot)
            assert not (settings.config_dir / "server-settings.json").exists()

    asyncio.run(scenario())


def test_save_container_settings(settings, user, monkeypatch):
    policy = []
    monkeypatch.setattr(installer, "set_version_policy", lambda s, u, c, p: policy.append((c, p)) or [])
    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 50)) as pilot:
            await open_settings(app, pilot)
            screen = app.screen
            screen.query_one("#port", Input).value = "40000"
            screen.query_one("#portal_user", Input).value = "me"
            screen.query_one("#portal_token", Input).value = "tok123"
            screen.query_one("#pinned", Input).value = "2.1.25"
            screen.query_one("#save-container").press()
            assert await finish_dialog(app, pilot)
            saved = config.load_settings()
            assert saved.port == 40000 and saved.mod_portal_username == "me" and saved.mod_portal_token == "tok123"
            assert policy == [("stable", "2.1.25")]
            # the token is never put into the form, and an empty field keeps the saved one
            assert screen.query_one("#portal_token", Input).value == ""
            screen.query_one("#port", Input).value = "40001"
            screen.query_one("#save-container").press()
            assert await finish_dialog(app, pilot)
            assert config.load_settings().mod_portal_token == "tok123" and config.load_settings().port == 40001
            screen.query_one("#clear-token").press()
            await pilot.pause()
            await pilot.click("#yes")
            assert await finish_dialog(app, pilot)
            assert config.load_settings().mod_portal_token == ""
            screen.query_one("#port", Input).value = "40000"
            screen.query_one("#port", Input).value = "abc"                  # not a number: notification only
            screen.query_one("#save-container").press()
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)
            screen.query_one("#port", Input).value = "70000"                # out of range: dialog reports failure
            screen.query_one("#save-container").press()
            assert not await finish_dialog(app, pilot)

    asyncio.run(scenario())


def test_player_lists(settings, user):
    (settings.config_dir / "server-adminlist.json").write_text('["alice"]')

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 50)) as pilot:
            await open_settings(app, pilot)
            screen = app.screen
            names = screen.query_one("#names", OptionList)
            assert [names.get_option_at_index(i).id for i in range(names.option_count)] == ["alice"]
            screen.query_one("#list-add").press()
            await pilot.pause()
            await pilot.press(*"bob", "enter")
            assert await finish_dialog(app, pilot)
            assert json.loads((settings.config_dir / "server-adminlist.json").read_text()) == ["alice", "bob"]
            screen._refresh_names()
            names.highlighted = 0
            screen.query_one("#list-remove").press()
            assert await finish_dialog(app, pilot)
            assert json.loads((settings.config_dir / "server-adminlist.json").read_text()) == ["bob"]
            screen.query_one("#lists-select", Select).value = "banlist"
            await pilot.pause()
            assert names.option_count == 0

    asyncio.run(scenario())


def test_access_tab_and_rcon_password(settings, user, monkeypatch):
    added = []
    monkeypatch.setattr(users, "add_tui_user", lambda n: added.append(n))
    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 50)) as pilot:
            await open_settings(app, pilot)
            screen = app.screen
            assert screen.query_one("#members", OptionList).option_count == 1
            screen.query_one("#user-add").press()
            await pilot.pause()
            await pilot.press(*"bob", "enter")
            assert await finish_dialog(app, pilot)
            assert added == ["bob"]
            screen.query_one("#rcon-pw").press()
            await pilot.pause()
            await pilot.click("#yes")
            assert await finish_dialog(app, pilot)
            assert len((settings.config_dir / "rconpw").read_text()) == 32
            assert "rcon-password" in config.LOG_FILE.read_text()

    asyncio.run(scenario())
