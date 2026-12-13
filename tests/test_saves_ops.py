import json
import os
import zipfile

import pytest

from factoriotui import config, ops, podman, saves, service, system, users

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())


def make_world(path, top="world"):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{top}/level.dat0", b"x")
    return path


@pytest.fixture
def srv(settings, monkeypatch):
    """Server state + recorder for unit rewrites."""
    state = {"running": False, "units": []}
    monkeypatch.setattr(users, "get_service_account", lambda name: ACCOUNT)
    monkeypatch.setattr(service, "is_active", lambda s: state["running"])
    monkeypatch.setattr(service, "install_unit", lambda s, u, g: state["units"].append(s.active_save) or True)
    return state


def test_upload_save(settings, user, srv):
    src = make_world(user.home / "my world.zip")
    info = saves.upload_save(settings, user, src)
    assert info.name == "my world" and info.path.read_bytes() == src.read_bytes() and not info.is_autosave
    with pytest.raises(FileExistsError):
        saves.upload_save(settings, user, src)
    assert saves.upload_save(settings, user, src, overwrite=True).name == "my world"


def test_upload_rejects_unusable_names_and_bad_zips(settings, user, srv):
    with pytest.raises(ValueError, match="rename"):
        saves.upload_save(settings, user, make_world(user.home / "my:save.zip"))
    (user.home / "fake.zip").write_text("not a zip")
    with pytest.raises(ValueError):
        saves.upload_save(settings, user, user.home / "fake.zip")
    assert list(settings.saves_dir.iterdir()) == []


def test_upload_make_active_updates_settings_and_unit(settings, user, srv):
    service.quadlet_path(settings).parent.mkdir(parents=True)
    service.quadlet_path(settings).write_text("x")
    saves.upload_save(settings, user, make_world(user.home / "w.zip"), make_active=True)
    assert settings.active_save == "w" and config.load_settings().active_save == "w"
    assert srv["units"] == ["w"]


def test_overwriting_the_played_save_is_refused(settings, user, srv):
    src = make_world(user.home / "w.zip")
    saves.upload_save(settings, user, src, make_active=True)
    srv["running"] = True
    with pytest.raises(ValueError, match="stop the server"):
        saves.upload_save(settings, user, src, overwrite=True)
    srv["running"] = False
    saves.upload_save(settings, user, src, overwrite=True)


def test_set_active_save(settings, user, srv):
    saves.upload_save(settings, user, make_world(user.home / "w.zip"))
    assert saves.set_active_save(settings, "w") is False            # no unit installed yet -> nothing to restart
    assert settings.active_save == "w"
    saves.set_active_save(settings, None)
    assert settings.active_save == ""
    with pytest.raises(FileNotFoundError):
        saves.set_active_save(settings, "nope")
    with pytest.raises(ValueError):
        saves.set_active_save(settings, "../x")


def test_download_save_copies_to_home(settings, user, srv):
    saves.upload_save(settings, user, make_world(user.home / "w.zip"))
    path = saves.download_save(settings, user, "w")
    assert path == user.home / "factorio-saves" / "w.zip" and path.exists() and path.stat().st_uid == user.uid
    assert saves.download_save(settings, user, "w", "backup-dir").parent == user.home / "backup-dir"
    with pytest.raises(FileNotFoundError):
        saves.download_save(settings, user, "../../etc/passwd")


def test_download_while_running_saves_first(settings, user, srv, monkeypatch):
    saves.upload_save(settings, user, make_world(user.home / "w.zip"), make_active=True)
    srv["running"] = True
    target = settings.saves_dir / "w.zip"
    calls = []

    def fake_save(s):
        calls.append("save")
        st = target.stat()
        os.utime(target, (st.st_atime, st.st_mtime + 5))

    monkeypatch.setattr(saves.rcon, "save_now", fake_save)
    monkeypatch.setattr(saves.time, "sleep", lambda s: None)
    saves.download_save(settings, user, "w")
    assert calls == ["save"]


def test_download_continues_if_rcon_is_down(settings, user, srv, monkeypatch):
    saves.upload_save(settings, user, make_world(user.home / "w.zip"), make_active=True)
    srv["running"] = True

    def down(s):
        raise saves.rcon.RconError("down")

    monkeypatch.setattr(saves.rcon, "save_now", down)
    assert saves.download_save(settings, user, "w").exists()


def test_delete_save_backs_up(settings, user, srv):
    saves.upload_save(settings, user, make_world(user.home / "w.zip"), make_active=True)
    backup = saves.delete_save(settings, user, "w")
    assert backup.exists() and not (settings.saves_dir / "w.zip").exists()
    assert settings.active_save == ""                                   # no dangling selection
    srv["running"] = True
    saves.upload_save(settings, user, make_world(user.home / "x.zip"), make_active=True)
    with pytest.raises(ValueError, match="stop the server"):
        saves.delete_save(settings, user, "x")
    with pytest.raises(FileNotFoundError):
        saves.delete_save(settings, user, "missing")


@pytest.fixture
def maker(settings, monkeypatch):
    """Fake one-off container that 'generates' the requested map."""
    calls = []

    def fake_oneoff(ref, data_dir, uid, gid, args):
        calls.append((ref, args))
        yield "factorio: generating"
        if "make-nothing" not in args[1]:
            (settings.saves_dir / os.path.basename(args[1])).write_bytes(b"zip")

    monkeypatch.setattr(podman, "image_exists", lambda ref: True)
    monkeypatch.setattr(podman, "run_oneoff", fake_oneoff)
    monkeypatch.setattr(users, "get_service_account", lambda name: ACCOUNT)
    return calls


def test_create_new_save_with_preset(settings, user, maker):
    out = list(saves.create_new_save(settings, user, "fresh", "death-world"))
    assert out[-1] == "Created fresh.zip" and (settings.saves_dir / "fresh.zip").exists()
    ref, args = maker[0]
    assert ref == "localhost/factoriotui/factorio:2.1.25"
    assert args == ["--create", "/factorio/saves/fresh.zip", "--preset", "death-world"]


def test_create_new_save_uses_existing_config_files(settings, user, maker):
    (settings.config_dir / "map-gen-settings.json").write_text("{}")
    list(saves.create_new_save(settings, user, "fresh"))
    assert maker[0][1] == ["--create", "/factorio/saves/fresh.zip",
                           "--map-gen-settings", "/factorio/config/map-gen-settings.json"]


@pytest.mark.parametrize("name, preset, error", [
    ("bad/name", None, ValueError), ("../x", None, ValueError), ("ok", "no-such-preset", ValueError),
    ("exists", None, FileExistsError), ("make-nothing", None, system.CommandError),
])
def test_create_new_save_errors(settings, user, maker, name, preset, error):
    (settings.saves_dir / "exists.zip").write_bytes(b"x")
    with pytest.raises(error):
        list(saves.create_new_save(settings, user, name, preset))


def test_create_new_save_needs_installed_image(settings, user, maker, monkeypatch):
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    with pytest.raises(system.CommandError, match="install the server"):
        list(saves.create_new_save(settings, user, "fresh"))


# --- locked + audited wrappers ---------------------------------------------------------

def test_ops_audit_and_lock(settings, user, srv):
    ops.upload_save(settings, user, make_world(user.home / "w.zip"))
    assert "upload-save w" in system.read_audit_tail(1)[0]
    with system.operation_lock("bob", "update"):
        with pytest.raises(system.OperationLocked, match="bob"):
            ops.delete_save(settings, user, "w")
    assert (settings.saves_dir / "w.zip").exists()
    assert ops.download_save(settings, user, "w").exists()
    ops.set_active_save(settings, user, "w")
    ops.delete_save(settings, user, "w")
    tail = " ".join(system.read_audit_tail(10))
    assert "download-save" in tail and "active-save" in tail and "delete-save" in tail


def test_new_map_holds_lock_while_running(settings, user, maker):
    gen = ops.new_map(settings, user, "fresh")
    next(gen)
    assert "jay is running create map" in system.lock_holder()
    with pytest.raises(system.OperationLocked):
        with system.operation_lock("bob", "x"):
            pass
    list(gen)
    assert system.lock_holder() is None and "new-map fresh" in system.read_audit_tail(1)[0]
