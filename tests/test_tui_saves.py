"""Saves screen and file picker, driven headlessly."""

import asyncio
import os
import time
import zipfile

import pytest
from textual.widgets import Button, DataTable, OptionList, Static

from factoriotui import installer, podman, rcon, service, users
from factoriotui.tui.app import FactorioTUI
from factoriotui.tui.screens.dashboard import DashboardScreen
from factoriotui.tui.screens.saves import SavesScreen
from factoriotui.tui.widgets.dialogs import ConfirmDialog, InputDialog, ProgressLogDialog
from factoriotui.tui.widgets.file_picker import FilePickerScreen

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())
VERSIONS = installer.VersionInfo("2.1.25", "2.1.25", "2.1.25", "2.1.27", False, ["2.1.25"])


def make_world(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("world/level.dat0", b"x")
    return path


@pytest.fixture(autouse=True)
def backend(settings, monkeypatch):
    monkeypatch.setattr(installer, "is_installed", lambda s: True)
    monkeypatch.setattr(installer, "version_info", lambda s: VERSIONS)
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "inactive", "dead", "", None))
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: [])
    monkeypatch.setattr(service, "is_active", lambda s: False)
    monkeypatch.setattr(rcon, "online_players", lambda s: [])
    monkeypatch.setattr(users, "get_service_account", lambda name: ACCOUNT)


async def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


def text(widget) -> str:
    return str(widget.content)


def rows(screen):
    table = screen.query_one("#table", DataTable)
    return [table.get_row_at(i) for i in range(table.row_count)]


async def open_saves(app, pilot):
    assert await until(lambda: isinstance(app.screen, DashboardScreen))
    await pilot.press("w")
    assert await until(lambda: isinstance(app.screen, SavesScreen))
    await pilot.pause()


def test_saves_screen_lists_saves(settings, user):
    for name, mtime in (("old", 1000), ("new", 3000), ("_autosave1", 2000)):
        p = make_world(settings.saves_dir / f"{name}.zip")
        os.utime(p, (mtime, mtime))

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            got = rows(app.screen)
            assert [r[0] for r in got] == ["new", "_autosave1", "old"]
            assert [r[3] for r in got] == ["save", "autosave", "save"]
            assert "*" in str(got[0][4]) and got[1][4] == ""
            assert "the newest save is loaded" in text(app.screen.query_one("#hint", Static))
            settings.active_save = "old"
            app.screen.refresh_data()
            assert "fixed: old" in text(app.screen.query_one("#hint", Static))

    asyncio.run(scenario())


def test_buttons_need_a_selection(settings, user):
    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            await pilot.click("#delete")
            await pilot.pause()
            assert isinstance(app.screen, SavesScreen)           # nothing selected: no dialog opened

    asyncio.run(scenario())


def test_upload_flow_through_file_picker(settings, user):
    make_world(user.home / "uploaded.zip")
    (user.home / "readme.txt").write_text("not a save")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            await pilot.click("#upload")
            assert await until(lambda: isinstance(app.screen, FilePickerScreen))
            await pilot.pause()
            options = app.screen.query_one("#entries", OptionList)
            assert options.option_count == 1                    # .txt filtered out
            await pilot.press("enter")
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.pause()
            await pilot.click("#no")                            # not the active save
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            dialog = app.screen
            assert await until(lambda: dialog.finished)
            assert dialog.ok is True
            assert (settings.saves_dir / "uploaded.zip").exists() and settings.active_save == ""
            await pilot.click("#close")
            assert await until(lambda: isinstance(app.screen, SavesScreen))
            assert await until(lambda: [r[0] for r in rows(app.screen)] == ["uploaded"])
            assert app.last_dir == user.home.resolve()

    asyncio.run(scenario())


def test_upload_existing_name_asks_before_replacing(settings, user):
    make_world(settings.saves_dir / "w.zip")
    make_world(user.home / "w.zip")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            await pilot.click("#upload")
            assert await until(lambda: isinstance(app.screen, FilePickerScreen))
            await pilot.pause()
            await pilot.press("enter")
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.pause()
            assert "already exists" in text(app.screen.query("Label").first())
            await pilot.click("#no")                            # decline: nothing happens
            assert await until(lambda: isinstance(app.screen, SavesScreen))

    asyncio.run(scenario())


def test_delete_flow(settings, user):
    make_world(settings.saves_dir / "doomed.zip")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            assert await until(lambda: len(rows(app.screen)) == 1)
            await pilot.click("#delete")
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.pause()
            await pilot.click("#yes")
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            dialog = app.screen
            assert await until(lambda: dialog.finished)
            assert dialog.ok is True
            assert not (settings.saves_dir / "doomed.zip").exists()
            assert len(list(settings.backup_dir.glob("doomed-*.zip"))) == 1

    asyncio.run(scenario())


def test_download_flow(settings, user):
    make_world(settings.saves_dir / "w.zip")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            assert await until(lambda: len(rows(app.screen)) == 1)
            await pilot.click("#download")
            assert await until(lambda: isinstance(app.screen, InputDialog))
            await pilot.pause()
            await pilot.press("enter")                          # accept the default folder
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            dialog = app.screen
            assert await until(lambda: dialog.finished)
            assert dialog.ok is True
            assert (user.home / "factorio-saves" / "w.zip").exists()

    asyncio.run(scenario())


def test_set_active_and_use_newest(settings, user):
    make_world(settings.saves_dir / "w.zip")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            assert await until(lambda: len(rows(app.screen)) == 1)
            await pilot.click("#active")
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            assert await until(lambda: app.screen.finished)
            assert settings.active_save == "w"
            await pilot.click("#close")
            assert await until(lambda: isinstance(app.screen, SavesScreen))
            await pilot.click("#newest")
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            assert await until(lambda: app.screen.finished)
            assert settings.active_save == ""

    asyncio.run(scenario())


def test_new_map_flow(settings, user, monkeypatch):
    seen = []

    def fake_oneoff(ref, data_dir, uid, gid, args):
        seen.append(args)
        (settings.saves_dir / os.path.basename(args[1])).write_bytes(b"zip")
        yield "generated"

    monkeypatch.setattr(podman, "image_exists", lambda ref: True)
    monkeypatch.setattr(podman, "run_oneoff", fake_oneoff)

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_saves(app, pilot)
            await pilot.click("#newmap")
            assert await until(lambda: isinstance(app.screen, InputDialog))
            await pilot.pause()
            await pilot.press(*"bad/name", "enter")
            assert isinstance(app.screen, InputDialog) and "letters" in text(app.screen.query_one("#error"))
            for _ in range(8):
                await pilot.press("backspace")
            await pilot.press(*"fresh", "enter")
            assert await until(lambda: isinstance(app.screen, InputDialog) and "preset" in text(app.screen.query("Label").first()))
            await pilot.pause()
            await pilot.press(*"death-world", "enter")
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            assert await until(lambda: app.screen.finished)
            assert seen == [["--create", "/factorio/saves/fresh.zip", "--preset", "death-world"]]

    asyncio.run(scenario())


# --- the picker on its own ---------------------------------------------------------

def test_picker_navigation_and_boundaries(settings, user):
    (user.home / "sub" / "deeper").mkdir(parents=True)
    make_world(user.home / "sub" / "in-sub.zip")
    make_world(user.home / ".hidden.zip")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            result = []
            app.push_screen(FilePickerScreen(user, suffixes=(".zip",)), result.append)
            assert await until(lambda: isinstance(app.screen, FilePickerScreen))
            await pilot.pause()
            picker = app.screen
            options = picker.query_one("#entries", OptionList)
            assert options.option_count == 1                    # only "sub": no ".." at home, hidden file hidden
            await pilot.press("enter")                          # into sub
            await pilot.pause()
            assert picker.cwd == user.home.resolve() / "sub" and options.option_count == 3   # .., deeper, in-sub.zip
            await pilot.press("backspace")                      # up again
            await pilot.pause()
            assert picker.cwd == user.home.resolve()
            await pilot.press("backspace")                      # cannot leave the home directory
            await pilot.pause()
            assert picker.cwd == user.home.resolve()
            picker.navigate(user.home.parent)                   # programmatic escape attempt
            await pilot.pause()
            assert picker.cwd == user.home.resolve() and "outside" in text(picker.query_one("#error"))
            await pilot.click("#hidden")
            await pilot.pause()
            assert options.option_count == 2
            await pilot.press("escape")
            assert await until(lambda: result == [None])

    asyncio.run(scenario())


def test_picker_select_dir_mode(settings, user):
    (user.home / "target").mkdir()
    make_world(user.home / "file.zip")

    async def scenario():
        app = FactorioTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            result = []
            app.push_screen(FilePickerScreen(user, select_dir=True), result.append)
            assert await until(lambda: isinstance(app.screen, FilePickerScreen))
            await pilot.pause()
            assert app.screen.query_one("#entries", OptionList).option_count == 1     # files hidden
            await pilot.press("enter")
            await pilot.pause()
            await pilot.click("#here")
            assert await until(lambda: result == [user.home.resolve() / "target"])

    asyncio.run(scenario())
