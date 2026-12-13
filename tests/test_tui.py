"""Headless TUI smoke tests (Textual's pilot): screens render, dialogs and operations work."""

import asyncio
import time

import pytest
from textual.widgets import Button, Input, RichLog, Static

from factoriotui import installer, ops, rcon, service, system
from factoriotui.system import CommandError, OperationLocked
from factoriotui.tui.app import FactorioTUI
from factoriotui.tui.screens.dashboard import DashboardScreen
from factoriotui.tui.screens.saves import SavesScreen
from factoriotui.tui.screens.server import ServerScreen
from factoriotui.tui.widgets.dialogs import ConfirmDialog, InputDialog, ProgressLogDialog

VERSIONS = installer.VersionInfo("2.1.25", "2.1.26", "2.1.26", "2.1.27", True, ["2.1.25", "2.1.24"])


@pytest.fixture
def backend(settings, monkeypatch):
    state = {"players": ["alice"], "installed": True}
    monkeypatch.setattr(installer, "is_installed", lambda s: state["installed"])
    monkeypatch.setattr(installer, "version_info", lambda s: VERSIONS)
    monkeypatch.setattr(installer, "check_prerequisites", lambda: installer.PrereqReport(
        False, "", False, True, True, True, False, ["podman is not installed"]))
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "active", "running", "today", 7))
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: ["2026-12-13 factorio: Hosting game"])
    monkeypatch.setattr(rcon, "online_players", lambda s: list(state["players"]))
    return state


async def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


def run(coro):
    return asyncio.run(coro)


def text(widget) -> str:
    return str(widget.content)


def make_app(settings, user):
    return FactorioTUI(settings, user)


def test_dashboard_shows_status_players_and_activity(settings, user, backend):
    system.audit("bob", "restart")

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            status = app.screen.query_one("#status", Static)
            assert await until(lambda: "active/running" in text(status))
            assert "2.1.25" in text(status) and "update available" in text(status)
            assert await until(lambda: "alice" in text(app.screen.query_one("#players", Static)))
            assert "bob restart" in text(app.screen.query_one("#activity", Static))

    run(scenario())


def test_not_installed_opens_server_screen_with_prereqs(settings, user, backend):
    backend["installed"] = False

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, ServerScreen))
            assert await until(lambda: app.screen.query_one("#prereq", Static).display)
            assert "podman is not installed" in text(app.screen.query_one("#prereq", Static))
            assert not app.screen.query_one("#install", Button).disabled
            assert app.screen.query_one("#update", Button).disabled

    run(scenario())


def test_navigation_keys(settings, user, backend):
    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            await pilot.press("s")
            assert await until(lambda: isinstance(app.screen, ServerScreen))
            assert await until(lambda: "Latest stable" in text(app.screen.query_one("#versions", Static)))
            assert not app.screen.query_one("#update", Button).disabled
            await pilot.press("d")
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            await pilot.press("w")
            assert await until(lambda: isinstance(app.screen, SavesScreen))
            await pilot.press("d")
            assert await until(lambda: isinstance(app.screen, DashboardScreen))

    run(scenario())


def test_run_operation_streams_lines(settings, user, backend):
    def gen():
        yield "line one"
        yield "line two"

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            app.run_operation("Demo", gen)
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            dialog = app.screen
            assert await until(lambda: dialog.finished)
            assert dialog.ok is True
            assert len(dialog.query_one(RichLog).lines) >= 2
            assert not dialog.query_one("#close", Button).disabled
            await pilot.click("#close")
            assert await until(lambda: isinstance(app.screen, DashboardScreen))

    run(scenario())


@pytest.mark.parametrize("error, expected", [
    (CommandError("boom"), "boom"),
    (OperationLocked("bob is running update"), "Busy: bob is running update"),
    (RuntimeError("unexpected"), "RuntimeError: unexpected"),
])
def test_run_operation_reports_failures(settings, user, backend, error, expected):
    def failing():
        raise error

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            app.run_operation("Failing", failing)
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            dialog = app.screen
            assert await until(lambda: dialog.finished)
            assert dialog.ok is False
            rendered = "\n".join(strip.text for strip in dialog.query_one(RichLog).lines)
            assert expected in rendered

    run(scenario())


def test_announce_flow(settings, user, backend, monkeypatch):
    sent = []
    monkeypatch.setattr(ops, "announce", lambda s, u, m: sent.append((u.name, m)))

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            await pilot.click("#announce")
            assert await until(lambda: isinstance(app.screen, InputDialog))
            await pilot.press(*"hello")
            await pilot.press("enter")
            assert await until(lambda: sent)
            assert sent == [("jay", "hello")]

    run(scenario())


def test_input_dialog_validation(settings, user, backend):
    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            result = []
            app.push_screen(InputDialog("v?", validator=lambda v: None if v == "ok" else "must be ok"), result.append)
            assert await until(lambda: isinstance(app.screen, InputDialog))
            await pilot.press("x", "enter")
            assert isinstance(app.screen, InputDialog) and result == []          # rejected, stays open
            assert "must be ok" in text(app.screen.query_one("#error"))
            await pilot.press("backspace", "o", "k", "enter")
            assert await until(lambda: result == ["ok"])

    run(scenario())


def test_stop_asks_for_confirmation_when_players_online(settings, user, backend, monkeypatch):
    stopped = []
    monkeypatch.setattr(ops, "stop_server", lambda s, u: stopped.append(1))

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            assert await until(lambda: app.screen._players == ["alice"])
            await pilot.click("#stop")
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.click("#no")
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            assert stopped == []
            await pilot.click("#stop")
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.click("#yes")
            assert await until(lambda: stopped)

    run(scenario())


def test_confirm_dialog_requires_typed_text(settings, user, backend):
    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            result = []
            app.push_screen(ConfirmDialog("really?", require_text="factorio"), result.append)
            assert await until(lambda: isinstance(app.screen, ConfirmDialog))
            await pilot.pause()                          # let the dialog finish composing
            assert app.screen.query_one("#yes", Button).disabled
            app.screen.query_one("#confirm-text", Input).focus()
            await pilot.press(*"factori")
            assert app.screen.query_one("#yes", Button).disabled
            await pilot.press("o")
            assert not app.screen.query_one("#yes", Button).disabled
            await pilot.click("#yes")
            assert await until(lambda: result == [True])

    run(scenario())


def test_settings_changed_by_another_session_are_picked_up(settings, user, backend):
    from factoriotui import config

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            other = config.load_settings()
            other.installed_version, other.port = "2.1.26", 40000
            config.save_settings(other)
            app.refresh_shared_state()
            assert settings.installed_version == "2.1.26" and settings.port == 40000

    run(scenario())


def test_arrow_keys_move_focus_between_buttons(settings, user, backend):
    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            await pilot.pause()
            start = app.focused
            await pilot.press("down")
            after_down = app.focused
            await pilot.press("up")
            assert after_down is not start
            assert app.focused is start
            await pilot.press("right")
            assert app.focused is not start

    run(scenario())


def test_quiet_operation_succeeds_without_a_dialog(settings, user, backend):
    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            done = []
            app.run_operation("Ping", lambda: done.append(1), quiet=True)
            assert await until(lambda: done and not any(w.is_running for w in app.workers))
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert any("Ping" in str(n.message) for n in app._notifications)

    run(scenario())


def test_quiet_operation_failure_opens_the_dialog(settings, user, backend):
    def failing():
        raise CommandError("boom")

    async def scenario():
        app = make_app(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            assert await until(lambda: isinstance(app.screen, DashboardScreen))
            app.run_operation("Broken", failing, quiet=True)
            assert await until(lambda: isinstance(app.screen, ProgressLogDialog))
            dialog = app.screen
            assert await until(lambda: dialog.finished)
            assert dialog.ok is False
            rendered = "\n".join(strip.text for strip in dialog.query_one(RichLog).lines)
            assert "boom" in rendered

    run(scenario())
