import os
import tarfile

import pytest

from factoriotui import config, installer, podman, release, saves, service, system, users
from factoriotui.release import Release
from factoriotui.system import CommandError

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())


def rel(version):
    return Release(version, "stable", "linux64", "linux", f"f_{version}.tar.xz", "")


class Recorder:
    """Replaces all side-effecting collaborators and records the order of calls."""

    def __init__(self, monkeypatch, settings, running=False, players=(), ready=True, latest="2.1.26"):
        self.calls = []
        self.running, self.players, self.ready = running, list(players), ready
        monkeypatch.setattr(release, "resolve", lambda channel, pinned="": rel(pinned or latest))
        monkeypatch.setattr(podman, "build_image", self.build)
        monkeypatch.setattr(podman, "prune_old_images", lambda *a: self.calls.append("prune") or [])
        monkeypatch.setattr(podman, "image_exists", lambda ref: True)
        monkeypatch.setattr(users, "get_service_account", lambda name: ACCOUNT)
        monkeypatch.setattr(service, "is_active", lambda s: self.running)
        monkeypatch.setattr(service, "stop", lambda s, save_first=True: self.calls.append("stop"))
        monkeypatch.setattr(service, "start", lambda s: self.calls.append("start"))
        monkeypatch.setattr(service, "install_unit", self.install_unit)
        monkeypatch.setattr(service, "wait_ready", lambda s, since, **kw: self.ready)
        monkeypatch.setattr(saves, "backup_all", lambda s: self.calls.append("backup") or [])
        monkeypatch.setattr(installer.rcon, "online_players", lambda s: self.players)
        monkeypatch.setattr(installer.rcon, "announce", lambda s, m: self.calls.append("announce"))
        monkeypatch.setattr(installer.time, "sleep", lambda s: None)
        service.quadlet_path(settings).parent.mkdir(parents=True, exist_ok=True)
        service.quadlet_path(settings).write_text("[Container]")           # "installed"

    def build(self, name, r, base="alpine", force=False):
        self.calls.append(f"build {r.version}" + (" force" if force else ""))
        yield "building"

    def install_unit(self, settings, puid, pgid):
        self.calls.append(f"unit {settings.installed_version}")
        return True


def test_update_happy_path_running_server(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings, running=True)
    out = list(installer.update(settings, user))
    assert r.calls == ["build 2.1.26", "backup", "stop", "unit 2.1.26", "start", "prune"]
    assert settings.installed_version == "2.1.26" and out[-1].endswith("2.1.26")
    assert config.load_settings().installed_version == "2.1.26"            # persisted for other sessions
    assert "update 2.1.25 -> 2.1.26" in system.read_audit_tail(1)[0]


def test_update_does_not_start_a_stopped_server(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings, running=False)
    out = list(installer.update(settings, user))
    assert r.calls == ["build 2.1.26", "backup", "unit 2.1.26"]
    assert "stays stopped" in out[-1]


def test_update_already_current(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings, latest="2.1.25")
    assert list(installer.update(settings, user))[-1].startswith("Already up to date")
    assert r.calls == []
    list(installer.update(settings, user, force_rebuild=True))
    assert r.calls[0] == "build 2.1.25 force"


def test_update_warns_players_and_counts_down(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings, running=True, players=["alice"])
    out = list(installer.update(settings, user, warn_seconds=20))
    assert "announce" in r.calls and r.calls.index("announce") < r.calls.index("stop")
    assert [l for l in out if "restarting in" in l] == [
        "Players online (alice), restarting in 20s", "Players online (alice), restarting in 10s"]


def test_update_if_no_players_defers_restart(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings, running=True, players=["alice"])
    out = list(installer.update(settings, user, only_if_no_players=True))
    assert r.calls == ["build 2.1.26"] and settings.installed_version == "2.1.25"
    assert "switching at the next run" in out[-1]


def test_update_failure_points_to_rollback(settings, user, monkeypatch):
    Recorder(monkeypatch, settings, running=True, ready=False)
    with pytest.raises(CommandError, match="Rollback to return to 2.1.25"):
        list(installer.update(settings, user))


def test_update_requires_install(settings, user, monkeypatch):
    Recorder(monkeypatch, settings)
    service.quadlet_path(settings).unlink()
    with pytest.raises(CommandError, match="not installed"):
        list(installer.update(settings, user))


def test_update_is_locked(settings, user, monkeypatch):
    Recorder(monkeypatch, settings)
    with system.operation_lock("bob", "stop"):
        with pytest.raises(system.OperationLocked, match="bob"):
            list(installer.update(settings, user))


def test_rollback_pins_version(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings, running=True)
    out = list(installer.rollback(settings, user, "2.1.20"))
    assert r.calls == ["backup", "stop", "unit 2.1.20", "start"]
    assert settings.installed_version == "2.1.20" and settings.pinned_version == "2.1.20"
    assert "Rolled back" in "\n".join(out)


def test_rollback_missing_image_and_bad_version(settings, user, monkeypatch):
    Recorder(monkeypatch, settings)
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    with pytest.raises(CommandError, match="does not exist"):
        list(installer.rollback(settings, user, "2.1.20"))
    with pytest.raises(ValueError):
        list(installer.rollback(settings, user, "latest"))


def test_version_policy(settings, user):
    warnings = installer.set_version_policy(settings, user, "experimental", "")
    assert warnings and config.load_settings().release_channel == "experimental"
    warnings = installer.set_version_policy(settings, user, "stable", "2.0.1")
    assert any("older" in w for w in warnings) and config.load_settings().pinned_version == "2.0.1"
    with pytest.raises(ValueError):
        installer.set_version_policy(settings, user, "nightly", "")
    with pytest.raises(ValueError):
        installer.set_version_policy(settings, user, "stable", "latest")


def test_install_flow_and_prereq_failure(settings, user, monkeypatch):
    r = Recorder(monkeypatch, settings)
    service.quadlet_path(settings).unlink()
    settings.installed_version = ""
    ok = installer.PrereqReport(True, "5.0.0", True, True, True, True, False, [])
    monkeypatch.setattr(installer, "check_prerequisites", lambda: ok)
    monkeypatch.setattr(users, "create_service_user", lambda name, data: ACCOUNT)
    monkeypatch.setattr(installer, "prepare_data_dir", lambda s, u, g: r.calls.append("dirs"))
    out = list(installer.install(settings, user))
    assert r.calls == ["dirs", "build 2.1.26", "unit 2.1.26"] and settings.installed_version == "2.1.26"
    assert out[-1].startswith("Installed factorio 2.1.26")
    bad = installer.PrereqReport(False, "", False, True, True, True, False, ["podman is not installed"])
    monkeypatch.setattr(installer, "check_prerequisites", lambda: bad)
    with pytest.raises(CommandError, match="prerequisites"):
        list(installer.install(settings, user))


def test_install_rejects_invalid_settings(settings, user, monkeypatch):
    Recorder(monkeypatch, settings)
    settings.port = 0
    with pytest.raises(ValueError, match="invalid settings"):
        list(installer.install(settings, user))


def test_prereq_report_without_podman(monkeypatch):
    monkeypatch.setattr(system, "command_exists", lambda n: False)

    def down(channel):
        raise release.ReleaseError("offline")

    monkeypatch.setattr(release, "fetch_latest", down)
    rep = installer.check_prerequisites()
    assert not rep.ok and not rep.podman_ok and not rep.network_ok
    assert any("podman is not installed" in m for m in rep.messages)
    assert any("not reachable" in m for m in rep.messages)


def test_version_info(settings, monkeypatch):
    monkeypatch.setattr(release, "fetch_latest", lambda ch: {"stable": "2.1.26", "experimental": "2.1.28"}[ch])
    monkeypatch.setattr(podman, "list_versions", lambda n: [podman.ImageInfo("r", "i", "", "2.1.25", 0)])
    vi = installer.version_info(settings)
    assert (vi.target, vi.update_available, vi.local_versions) == ("2.1.26", True, ["2.1.25"])
    settings.release_channel = "experimental"
    assert installer.version_info(settings).target == "2.1.28"
    settings.pinned_version = "2.1.25"
    assert installer.version_info(settings).update_available is False


def test_version_info_offline(settings, monkeypatch):
    def down(ch):
        raise release.ReleaseError("offline")

    monkeypatch.setattr(release, "fetch_latest", down)
    monkeypatch.setattr(podman, "list_versions", lambda n: (_ for _ in ()).throw(CommandError("no podman")))
    vi = installer.version_info(settings)
    assert vi.target == "" and not vi.update_available and vi.local_versions == []


def test_prepare_data_dir(settings):
    installer.prepare_data_dir(settings, os.getuid(), os.getgid())
    assert settings.backup_dir.is_dir() and oct(settings.backup_dir.stat().st_mode & 0o777) == "0o700"
    assert oct(settings.saves_dir.stat().st_mode & 0o777) == "0o750"


def test_uninstall_keeps_or_deletes_data(settings, user, monkeypatch):
    Recorder(monkeypatch, settings)
    monkeypatch.setattr(service, "remove_unit", lambda s: None)
    monkeypatch.setattr(podman, "list_versions", lambda n: [])
    (settings.saves_dir / "world.zip").write_bytes(b"data")
    list(installer.uninstall(settings, user, delete_data=False))
    assert settings.data_dir.exists() and settings.installed_version == ""
    settings.installed_version = "2.1.25"
    out = list(installer.uninstall(settings, user, delete_data=True))
    assert not settings.data_dir.exists()
    archive = next(user.home.glob("factorio-final-backup-*.tar.gz"))
    with tarfile.open(archive) as tar:
        assert "saves/world.zip" in tar.getnames()
    assert any("Deleted" in l for l in out)


def test_uninstall_refuses_dangerous_data_dir(settings, user, monkeypatch):
    Recorder(monkeypatch, settings)
    settings.data_dir = type(settings.data_dir)("/opt")
    with pytest.raises(CommandError, match="refusing"):
        list(installer.uninstall(settings, user, delete_data=True))


def test_auto_update_timer(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(system, "run", lambda cmd, **kw: calls.append(cmd) or system.CommandResult(0, "", ""))
    installer.install_auto_update_timer(settings, True)
    timer = config.SYSTEMD_DIR / "factoriotui-update.timer"
    assert timer.exists() and "update --if-no-players" in (config.SYSTEMD_DIR / "factoriotui-update.service").read_text()
    assert ["systemctl", "enable", "--now", "factoriotui-update.timer"] in calls
    assert config.load_settings().auto_update is True
    installer.install_auto_update_timer(settings, False)
    assert not timer.exists() and config.load_settings().auto_update is False


def test_build_falls_back_to_debian_when_alpine_cannot_run_factorio(settings, monkeypatch):
    bases = []

    def fake_build(name, rel, base="alpine", force=False):
        bases.append(base)
        if base == "alpine":
            raise system.CommandError("podman build failed (127):\n+ factorio --version\n"
                                      "Error relocating /opt/factorio/bin/x64/factorio: x: symbol not found\n"
                                      "while running runtime: exit status 127")
        yield "built on debian"

    monkeypatch.setattr(podman, "build_image", fake_build)
    monkeypatch.setattr(config, "save_settings", lambda s: None)
    settings.base_image = "alpine"
    out = list(installer._build(settings, type("R", (), {"version": "2.1.25"})()))
    assert bases == ["alpine", "debian"] and settings.base_image == "debian"
    assert any("Debian" in line for line in out)


def test_build_does_not_fall_back_on_network_errors(settings, monkeypatch):
    def fake_build(name, rel, base="alpine", force=False):
        raise system.CommandError("setup network: netavark: create bridge")
        yield

    monkeypatch.setattr(podman, "build_image", fake_build)
    settings.base_image = "alpine"
    with pytest.raises(system.CommandError):
        list(installer._build(settings, object()))
    assert settings.base_image == "alpine"
