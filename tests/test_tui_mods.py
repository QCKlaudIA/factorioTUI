"""Mods screen, driven headlessly."""

import asyncio
import json
import os
import time
import zipfile

import pytest
from textual.widgets import DataTable, Static

from factoriotui import config, installer, mods, rcon, service, users
from factoriotui.tui.app import FactorioTUI
from factoriotui.tui.screens.dashboard import DashboardScreen
from factoriotui.tui.screens.mods import ModsScreen, PortalSearchScreen
from factoriotui.tui.widgets.dialogs import ConfirmDialog, ProgressLogDialog
from factoriotui.tui.widgets.file_picker import FilePickerScreen

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())
VERSIONS = installer.VersionInfo("2.1.25", "2.1.25", "2.1.25", "2.1.27", False, ["2.1.25"])


def mod_zip(path, name, version, deps=()):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{name}_{version}/info.json", json.dumps(
            {"name": name, "version": version, "title": name, "factorio_version": "2.0", "dependencies": list(deps)}))
    return path


@pytest.fixture(autouse=True)
def backend(settings, monkeypatch, env):
    monkeypatch.setattr(installer, "is_installed", lambda s: True)
    monkeypatch.setattr(installer, "version_info", lambda s: VERSIONS)
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "inactive", "dead", "", None))
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: [])
    monkeypatch.setattr(service, "is_active", lambda s: False)
    monkeypatch.setattr(rcon, "online_players", lambda s: [])
    monkeypatch.setattr(users, "get_service_account", lambda name: ACCOUNT)
    monkeypatch.setattr(config, "MOD_CACHE_FILE", env / "cache" / "mods.json")


async def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


def keys(screen):
    table = screen.query_one("#table", DataTable)
    return [table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)]


async def open_mods(app, pilot):
    assert await until(lambda: isinstance(app.screen, DashboardScreen))
    await pilot.press("m")
    assert await until(lambda: isinstance(app.screen, ModsScreen))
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
    assert await until(lambda: isinstance(app.screen, ModsScreen))
    return ok


def test_lists_builtins_and_mods_with_problems(settings, user):
    mod_zip(settings.mods_dir / "a_1.0.0.zip", "a", "1.0.0", ["missing-dep"])

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_mods(app, pilot)
            assert keys(app.screen) == ["base=2.1.25", "space-age=2.1.25", "quality=2.1.25",
                                        "elevated-rails=2.1.25", "a=1.0.0"]
            assert "missing-dep" in str(app.screen.query_one("#problems", Static).content)

    asyncio.run(scenario())


def test_toggle_mod_and_dlc(settings, user):
    mod_zip(settings.mods_dir / "a_1.0.0.zip", "a", "1.0.0")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_mods(app, pilot)
            app.screen.query_one("#table", DataTable).move_cursor(row=4)
            await pilot.click("#toggle")
            assert await finish_dialog(app, pilot)
            assert mods.read_mod_list(settings)["a"] is False
            app.clear_notifications()                                             # a toast may cover the button
            await pilot.pause()
            assert await until(lambda: not any(w.is_running for w in app.workers))   # table refresh after the toggle
            await asyncio.sleep(0.5)                                              # let that refresh repaint the table
            await pilot.pause()
            app.screen.query_one("#table", DataTable).move_cursor(row=2)          # quality (space-age on)
            await pilot.click("#toggle")
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            assert await until(lambda: app.screen.finished)
            assert app.screen.ok is False                                         # space-age needs it
            await pilot.click("#close")
            assert await until(lambda: isinstance(app.screen, ModsScreen))
            app.screen.query_one("#table", DataTable).move_cursor(row=0)          # base cannot be toggled
            await pilot.click("#toggle")
            await pilot.pause()
            assert isinstance(app.screen, ModsScreen)

    asyncio.run(scenario())


def test_upload_and_remove(settings, user):
    mod_zip(user.home / "new.zip", "newmod", "1.0.0")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_mods(app, pilot)
            await pilot.click("#upload")
            assert await until(lambda: isinstance(app.screen, FilePickerScreen))
            await pilot.pause()
            await pilot.press("enter")
            assert await finish_dialog(app, pilot)
            assert (settings.mods_dir / "newmod_1.0.0.zip").exists()
            assert await until(lambda: "newmod=1.0.0" in keys(app.screen))
            app.screen.query_one("#table", DataTable).move_cursor(row=4)
            await pilot.click("#remove")
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.pause()
            await pilot.click("#yes")
            assert await finish_dialog(app, pilot)
            assert not (settings.mods_dir / "newmod_1.0.0.zip").exists()
            assert await until(lambda: len(keys(app.screen)) == 4)

    asyncio.run(scenario())


def test_portal_needs_credentials(settings, user):
    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_mods(app, pilot)
            await pilot.click("#portal")
            await pilot.pause()
            assert isinstance(app.screen, ModsScreen)
            await pilot.click("#updates")
            await pilot.pause()
            assert isinstance(app.screen, ModsScreen)

    asyncio.run(scenario())


def test_portal_search_and_download(settings, user, monkeypatch):
    settings.mod_portal_username, settings.mod_portal_token = "me", "tok"
    monkeypatch.setattr(mods, "portal_search", lambda s, q, page=1, page_size=50: [
        mods.PortalResult("beta", "Beta", "o", "a mod", 7, "1.0.0")] if q == "bet" else [])
    got = []

    def fake_download(s, u, name):
        got.append(name)
        yield f"downloaded {name}"

    monkeypatch.setattr("factoriotui.ops.download_mod", fake_download)

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_mods(app, pilot)
            await pilot.click("#portal")
            assert await until(lambda: isinstance(app.screen, PortalSearchScreen))
            await pilot.pause()
            await pilot.press(*"bet", "enter")
            table = lambda: app.screen.query_one("#results", DataTable)
            assert await until(lambda: table().row_count == 1)
            await pilot.click("#download")
            assert await finish_dialog(app, pilot)
            assert got == ["beta"]

    asyncio.run(scenario())
