import errno
import json
import os
import zipfile

import pytest

from factoriotui import files


def make_zip(path, members: dict[str, bytes | str]):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def save_zip(path, top="world"):
    return make_zip(path, {f"{top}/level.dat0": b"x", f"{top}/level-init.dat": b"y"})


def mod_zip(path, name="mymod", version="1.2.3", top=None):
    top = top or f"{name}_{version}"
    return make_zip(path, {f"{top}/info.json": json.dumps({"name": name, "version": version}),
                           f"{top}/control.lua": ""})


@pytest.fixture
def outside(env):
    d = env / "outside"
    d.mkdir()
    (d / "secret.zip").write_text("secret")
    return d


# --- path checks ------------------------------------------------------------

def test_resolve_in_home(user, outside):
    assert files.resolve_in_home(user, "a/b.zip") == user.home.resolve() / "a" / "b.zip"
    assert files.resolve_in_home(user, user.home) == user.home.resolve()
    for bad in ("../jay2/x", "../../outside/secret.zip", str(outside / "secret.zip"), "/etc/passwd"):
        with pytest.raises(PermissionError):
            files.resolve_in_home(user, bad)


def test_prefix_sibling_is_not_inside_home(user):
    sibling = user.home.parent / "jay2"
    sibling.mkdir()
    with pytest.raises(PermissionError):
        files.resolve_in_home(user, sibling / "x")


def test_symlink_leaving_home_is_rejected(user, outside):
    (user.home / "link").symlink_to(outside)
    (user.home / "flink").symlink_to(outside / "secret.zip")
    for p in ("link/secret.zip", "flink"):
        with pytest.raises(PermissionError):
            files.resolve_in_home(user, p)
    (user.home / "inner").mkdir()
    (user.home / "ok").symlink_to(user.home / "inner")
    assert files.resolve_in_home(user, "ok") == user.home.resolve() / "inner"


def test_user_can_read_uses_mode_bits(user):
    f = user.home / "a.zip"
    f.write_text("x")
    assert files.user_can_read(user, f)
    f.chmod(0o000)
    assert not files.user_can_read(user, f)
    f.chmod(0o644)
    d = user.home / "d"
    d.mkdir()
    (d / "in.zip").write_text("x")
    d.chmod(0o600)                                          # no x: cannot enter
    assert not files.user_can_read(user, d / "in.zip") and not files.user_can_read(user, d)
    d.chmod(0o755)
    assert files.user_can_read(user, d / "in.zip")
    assert not files.user_can_read(user, user.home / "missing") and not files.user_can_read(user, "/etc/passwd")


def test_group_and_other_bits(user, monkeypatch):
    f = user.home / "g.zip"
    f.write_text("x")
    st = os.stat(f)
    other = files.InvokingUser("eve", user.uid + 5000, user.gid + 5000, user.home)
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid])
    f.chmod(0o640)
    assert files._mode_allows(st.__class__(os.stat(f)), user, 4)
    assert not files._mode_allows(os.stat(f), other, 4)
    f.chmod(0o644)
    assert files._mode_allows(os.stat(f), other, 4)


def test_list_dir(user, outside):
    (user.home / "Zeta").mkdir()
    (user.home / "alpha").mkdir()
    (user.home / "b.zip").write_bytes(b"12")
    (user.home / "A.ZIP").write_bytes(b"1")
    (user.home / "notes.txt").write_text("x")
    (user.home / ".hidden.zip").write_text("x")
    (user.home / "escape").symlink_to(outside)
    (user.home / "broken").symlink_to(user.home / "nowhere")
    names = [e.path.name for e in files.list_dir(user, user.home, (".zip",))]
    assert names == ["alpha", "Zeta", "A.ZIP", "b.zip"]       # dirs first, case-insensitive; escapes hidden
    assert ".hidden.zip" in [e.path.name for e in files.list_dir(user, user.home, (".zip",), show_hidden=True)]
    assert "notes.txt" in [e.path.name for e in files.list_dir(user, user.home)]
    sizes = {e.path.name: e.size for e in files.list_dir(user, user.home)}
    assert sizes["b.zip"] == 2


def test_list_dir_errors(user):
    (user.home / "locked").mkdir()
    (user.home / "locked").chmod(0o000)
    with pytest.raises(PermissionError):
        files.list_dir(user, user.home / "locked")
    (user.home / "file").write_text("x")
    with pytest.raises(NotADirectoryError):
        files.list_dir(user, user.home / "file")
    with pytest.raises(PermissionError):
        files.list_dir(user, "/")


# --- opening -------------------------------------------------------------------

def test_open_user_file(user, outside):
    f = user.home / "ok.zip"
    f.write_bytes(b"data")
    fd = files.open_user_file(user, f)
    assert os.read(fd, 10) == b"data"
    os.close(fd)
    with pytest.raises(ValueError, match="too large"):
        files.open_user_file(user, f, max_size=2)
    f.chmod(0o000)
    with pytest.raises(PermissionError):
        files.open_user_file(user, f)
    (user.home / "evil").symlink_to(outside / "secret.zip")
    with pytest.raises(PermissionError):
        files.open_user_file(user, "evil")


def test_open_rejects_fifo_without_hanging(user):
    os.mkfifo(user.home / "pipe")
    with pytest.raises(ValueError, match="not a regular file"):
        files.open_user_file(user, "pipe")
    with pytest.raises(ValueError):
        files.open_user_file(user, user.home)                # a directory


def test_open_survives_symlink_swap_after_check(user, outside, monkeypatch):
    link = user.home / "swapped.zip"
    link.symlink_to(outside / "secret.zip")
    # pretend the check ran earlier and the path was swapped for a symlink afterwards
    monkeypatch.setattr(files, "resolve_in_home", lambda u, p: link)
    monkeypatch.setattr(files, "_can_traverse", lambda u, p: True)
    with pytest.raises(OSError) as exc:
        files.open_user_file(user, "swapped.zip")
    assert exc.value.errno == errno.ELOOP


# --- zip validation ----------------------------------------------------------------

def test_validate_save_and_mod(tmp_path):
    assert files.validate_factorio_zip(save_zip(tmp_path / "s.zip", "my world"), "save") == "my world"
    assert files.validate_factorio_zip(mod_zip(tmp_path / "m.zip"), "mod") == "mymod_1.2.3"
    with open(mod_zip(tmp_path / "m2.zip", "other-mod", "0.1.0"), "rb") as fh:       # file objects work too
        assert files.validate_factorio_zip(fh, "mod") == "other-mod_0.1.0"


@pytest.mark.parametrize("members, kind, message", [
    ({}, "save", "empty"),
    ({"a/level.dat": b"", "b/level.dat": b""}, "save", "exactly one top-level"),
    ({"world/control.lua": b""}, "save", "level.dat"),
    ({"../evil/level.dat": b""}, "save", "unsafe"),
    ({"/abs/level.dat": b""}, "save", "unsafe"),
    ({"w/../../x/level.dat": b""}, "save", "unsafe"),
    ({"m_1.0.0/control.lua": b""}, "mod", "info.json"),
    ({"m_1.0.0/info.json": "{not json"}, "mod", "info.json"),
    ({"m_1.0.0/info.json": json.dumps({"name": "../x", "version": "1.0.0"})}, "mod", "unsupported"),
    ({"m_1.0.0/info.json": json.dumps({"name": "m", "version": "1.0"})}, "mod", "unsupported"),
    ({"m_1.0.0/info.json": json.dumps({"name": "m"})}, "mod", "info.json"),
])
def test_validate_rejects(tmp_path, members, kind, message):
    p = make_zip(tmp_path / "bad.zip", members)
    with pytest.raises(ValueError, match=message):
        files.validate_factorio_zip(p, kind)


def test_validate_rejects_non_zip_and_bad_kind(tmp_path):
    (tmp_path / "x.zip").write_text("not a zip")
    with pytest.raises(ValueError, match="not a valid zip"):
        files.validate_factorio_zip(tmp_path / "x.zip", "save")
    with pytest.raises(ValueError):
        files.validate_factorio_zip(save_zip(tmp_path / "s.zip"), "other")


# --- copy into the server ------------------------------------------------------------

@pytest.fixture
def dest(env):
    d = env / "server-saves"
    d.mkdir()
    return d


def test_copy_into_server(user, dest):
    src = save_zip(user.home / "my save.zip")
    path, info = files.copy_into_server(user, src, dest, os.getuid(), os.getgid(), "save", dest_name="my save.zip")
    assert path == dest / "my save.zip" and info == "world" and path.read_bytes() == src.read_bytes()
    assert oct(path.stat().st_mode & 0o777) == "0o640"
    assert [p.name for p in dest.iterdir()] == ["my save.zip"]            # no temp files left


def test_copy_into_server_overwrite_rules(user, dest):
    src = save_zip(user.home / "w.zip")
    args = (user, src, dest, os.getuid(), os.getgid(), "save")
    files.copy_into_server(*args, dest_name="w.zip")
    with pytest.raises(FileExistsError):
        files.copy_into_server(*args, dest_name="w.zip")
    files.copy_into_server(*args, dest_name="w.zip", overwrite=True)


def test_copy_into_server_name_from_validation(user, dest):
    src = mod_zip(user.home / "download (1).zip", "cool-mod", "2.0.1")
    path, info = files.copy_into_server(user, src, dest, os.getuid(), os.getgid(), "mod",
                                        dest_name=lambda i: f"{i}.zip")
    assert path.name == "cool-mod_2.0.1.zip" and info == "cool-mod_2.0.1"


def test_copy_into_server_rejects_bad_input(user, dest, outside):
    uid, gid = os.getuid(), os.getgid()
    (user.home / "junk.zip").write_text("not a zip")
    with pytest.raises(ValueError):
        files.copy_into_server(user, user.home / "junk.zip", dest, uid, gid, "save", dest_name="junk.zip")
    good = save_zip(user.home / "ok.zip")
    for name in ("../x.zip", "a/b.zip", "x.txt", ".hidden.zip", "w..zip"):
        with pytest.raises(ValueError):
            files.copy_into_server(user, good, dest, uid, gid, "save", dest_name=name)
    with pytest.raises(PermissionError):
        files.copy_into_server(user, outside / "secret.zip", dest, uid, gid, "save", dest_name="s.zip")
    assert list(dest.iterdir()) == []


# --- copy to the user's home ------------------------------------------------------------

def test_copy_to_home_creates_dirs_and_never_overwrites(user, dest):
    src = dest / "world.zip"
    save_zip(src)
    first = files.copy_to_home(user, src, user.home / "factorio-saves")
    assert first == user.home / "factorio-saves" / "world.zip" and first.read_bytes() == src.read_bytes()
    assert first.stat().st_uid == user.uid and oct(first.stat().st_mode & 0o777) == "0o644"
    second = files.copy_to_home(user, src, "factorio-saves")              # relative dest, name taken
    assert second != first and second.name.startswith("world-") and second.name.endswith(".zip")
    assert len(list((user.home / "factorio-saves").iterdir())) == 2


def test_copy_to_home_nested_new_dirs(user, dest):
    src = dest / "w.zip"
    save_zip(src)
    out = files.copy_to_home(user, src, "a/b/c", dest_name="renamed.zip")
    assert out == user.home / "a" / "b" / "c" / "renamed.zip" and out.exists()
    assert (user.home / "a" / "b").stat().st_uid == user.uid


def test_copy_to_home_refuses_escapes(user, dest, outside):
    src = dest / "w.zip"
    save_zip(src)
    (user.home / "link").symlink_to(outside)
    for bad in ("link", "link/sub", "../outside", str(outside), "/etc"):
        with pytest.raises(PermissionError):
            files.copy_to_home(user, src, bad)
    assert [p.name for p in outside.iterdir()] == ["secret.zip"]


def test_copy_to_home_sanitizes_name_and_checks_write_permission(user, dest):
    src = dest / "w.zip"
    save_zip(src)
    out = files.copy_to_home(user, src, "x", dest_name="../../evil.zip")
    assert out == user.home / "x" / "evil.zip"
    (user.home / "ro").mkdir()
    (user.home / "ro").chmod(0o500)                                     # user cannot write there
    with pytest.raises(PermissionError):
        files.copy_to_home(user, src, "ro")
    with pytest.raises(ValueError):
        files.copy_to_home(user, src, "x", dest_name="..")
