import hashlib
import io
import json
import os
import zipfile

import pytest

from factoriotui import config, mods, ops, users

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())


def mod_zip(path, name, version, deps=None, factorio="2.0"):
    info = {"name": name, "version": version, "title": name.title(), "factorio_version": factorio}
    if deps is not None:
        info["dependencies"] = deps
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{name}_{version}/info.json", json.dumps(info))
    return path


@pytest.fixture(autouse=True)
def account(monkeypatch, env):
    monkeypatch.setattr(users, "get_service_account", lambda n: ACCOUNT)
    monkeypatch.setattr(config, "MOD_CACHE_FILE", env / "cache" / "mods.json")


def flags(settings):
    return json.loads((settings.mods_dir / "mod-list.json").read_text())


def test_mod_list_roundtrip_keeps_unknown_keys_and_forces_base(settings):
    (settings.mods_dir / "mod-list.json").write_text(json.dumps(
        {"mods": [{"name": "base", "enabled": False}, {"name": "x", "enabled": True, "version": "1.0.0"}]}))
    assert mods.read_mod_list(settings) == {"base": False, "x": True}
    mods.write_mod_list(settings, {"base": False, "x": False, "y": True})
    got = flags(settings)["mods"]
    assert got == [{"name": "base", "enabled": True}, {"name": "x", "enabled": False, "version": "1.0.0"},
                   {"name": "y", "enabled": True}]
    assert mods.read_mod_list(settings.__class__(data_dir=settings.data_dir / "none")) == {"base": True}


def test_list_mods_flags_old_versions_and_builtins(settings):
    mod_zip(settings.mods_dir / "a_1.0.0.zip", "a", "1.0.0")
    mod_zip(settings.mods_dir / "a_1.10.0.zip", "a", "1.10.0")
    (settings.mods_dir / "junk.zip").write_bytes(b"nope")
    got = {(m.name, m.version): m for m in mods.list_mods(settings)}
    assert got[("a", "1.0.0")].superseded and not got[("a", "1.10.0")].superseded
    assert got[("base", "2.1.25")].builtin and got[("space-age", "2.1.25")].enabled
    assert len(got) == 6


def test_parse_dependency():
    p = mods.parse_dependency
    assert p("base >= 2.0.0") == ("", "base", ">=", "2.0.0")
    assert p("? some-mod") == ("?", "some-mod", "", "")
    assert p("(?) other_mod < 1.2") == ("(?)", "other_mod", "<", "1.2")
    assert p("! bad") == ("!", "bad", "", "")
    assert p("~ lazy = 1.0.0") == ("~", "lazy", "=", "1.0.0")
    assert p(">= nonsense") is None


def test_check_dependencies(settings):
    mod_zip(settings.mods_dir / "a_1.0.0.zip", "a", "1.0.0", ["base >= 2.0", "b >= 2.0.0", "! c", "? d"])
    mod_zip(settings.mods_dir / "b_1.5.0.zip", "b", "1.5.0")
    mod_zip(settings.mods_dir / "c_1.0.0.zip", "c", "1.0.0")
    problems = mods.check_dependencies(settings)
    assert any("needs b >= 2.0.0 (have 1.5.0)" in p for p in problems)
    assert any("incompatible with c" in p for p in problems)
    assert not any(" d" in p for p in problems)
    mods.write_mod_list(settings, {"a": True, "b": False, "c": False})
    assert any("needs b, which is missing or disabled" in p for p in mods.check_dependencies(settings))


def test_set_enabled(settings, user):
    mod_zip(settings.mods_dir / "a_1.0.0.zip", "a", "1.0.0")
    assert mods.set_enabled(settings, user, "a", False) == []
    assert mods.read_mod_list(settings)["a"] is False
    with pytest.raises(mods.ModError):
        mods.set_enabled(settings, user, "base", False)
    with pytest.raises(mods.ModError):
        mods.set_enabled(settings, user, "missing", True)
    with pytest.raises(mods.ModError):
        mods.set_enabled(settings, user, "../x", True)


def test_dlc(settings, user):
    assert mods.dlc_state(settings) == dict.fromkeys(config.BUILTIN_DLC_MODS, True)
    w = mods.set_dlc(settings, user, {"space-age": False, "quality": False})
    assert any("space-age disabled" in x for x in w)
    assert mods.dlc_state(settings)["quality"] is False
    w = mods.set_dlc(settings, user, {"space-age": True})
    assert any("quality was enabled too" in x for x in w) and mods.dlc_state(settings)["quality"] is True
    with pytest.raises(mods.ModError):
        mods.set_dlc(settings, user, {"quality": False})        # space-age is on and needs it
    with pytest.raises(mods.ModError):
        mods.set_dlc(settings, user, {"nope": True})


def test_upload_and_remove(settings, user):
    src = mod_zip(user.home / "whatever.zip", "cool", "1.2.3")
    info = mods.upload_mod(settings, user, src)
    assert info.name == "cool" and info.path == settings.mods_dir / "cool_1.2.3.zip" and info.enabled
    assert mods.read_mod_list(settings)["cool"] is True
    with pytest.raises(FileExistsError):
        mods.upload_mod(settings, user, src)
    (user.home / "bad.zip").write_bytes(b"x")
    with pytest.raises(mods.ModError):
        mods.upload_mod(settings, user, user.home / "bad.zip")
    with pytest.raises(mods.ModError):
        mods.upload_mod(settings, user, mod_zip(user.home / "q.zip", "quality", "1.0.0"))
    moved = mods.remove_mod(settings, user, "cool")
    assert len(moved) == 1 and moved[0].exists() and not info.path.exists()
    assert "cool" not in mods.read_mod_list(settings)
    with pytest.raises(mods.ModError):
        mods.remove_mod(settings, user, "cool")


def rel(version, fv="2.0", deps=(), sha=""):
    return {"version": version, "download_url": f"/download/m/{version}", "sha1": sha,
            "info_json": {"factorio_version": fv, "dependencies": list(deps)}}


def test_pick_release():
    d = {"releases": [rel("1.0.0", "1.1"), rel("2.0.0", "2.0"), rel("2.1.0", "2.0"), rel("3.0.0", "2.2")]}
    assert mods.pick_release(d, "2.1.25")["version"] == "2.1.0"
    with pytest.raises(mods.ModError):
        mods.pick_release({"releases": [rel("1.0.0", "1.1")]}, "2.1.25")


def test_portal_search_and_cache(settings, monkeypatch):
    calls = []

    def fake(url):
        calls.append(url)
        return {"results": [
            {"name": "alpha", "title": "Alpha Rails", "owner": "o", "summary": "trains", "downloads_count": 5,
             "latest_release": {"version": "1.0.0"}},
            {"name": "beta", "title": "Beta", "owner": "o", "summary": "rails too", "downloads_count": 50,
             "latest_release": {"version": "2.0.0"}},
            {"name": "../evil", "title": "x"},
        ]}

    monkeypatch.setattr(mods, "_get_json", fake)
    got = mods.portal_search(settings, "rails")
    assert [r.name for r in got] == ["beta", "alpha"]
    assert mods.portal_search(settings, "alpha trains")[0].latest_version == "1.0.0"
    assert len(calls) == 1 and "version=2.1" in calls[0]
    assert mods.portal_search(settings, "zzz") == []


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_portal_download_with_dependencies(settings, user, monkeypatch, tmp_path):
    settings.mod_portal_username, settings.mod_portal_token = "me", "s3cret"
    blobs = {}
    for name in ("main", "lib"):
        p = mod_zip(tmp_path / f"{name}.zip", name, "1.0.0")
        blobs[name] = p.read_bytes()
    details = {
        "main": {"name": "main", "releases": [rel("1.0.0", deps=["base >= 2.0", "lib >= 1.0.0", "? opt", "! no"],
                                                  sha=hashlib.sha1(blobs["main"]).hexdigest())]},
        "lib": {"name": "lib", "releases": [rel("1.0.0", sha=hashlib.sha1(blobs["lib"]).hexdigest())]},
    }
    urls = []

    def fake_http(url, timeout=0):
        urls.append(url)
        name = "main" if "/m/" in url and len(urls) == 1 else "lib"
        return FakeResp(blobs[name])

    monkeypatch.setattr(mods, "portal_mod_details", lambda n: details[n])
    monkeypatch.setattr(mods, "_http", fake_http)
    lines = list(mods.portal_download(settings, user, "main"))
    assert (settings.mods_dir / "main_1.0.0.zip").exists() and (settings.mods_dir / "lib_1.0.0.zip").exists()
    assert any("requires lib" in l for l in lines)
    assert all("s3cret" not in l for l in lines)
    assert urls[0].startswith("https://mods.factorio.com/download/m/1.0.0?username=me&token=s3cret")
    assert mods.read_mod_list(settings) == {"base": True, "main": True, "lib": True}
    assert list(mods.portal_download(settings, user, "main"))[1].endswith("is already up to date")


def test_portal_download_failures(settings, user, monkeypatch, tmp_path):
    details = {"name": "m", "releases": [rel("1.0.0", sha="0" * 40)]}
    monkeypatch.setattr(mods, "portal_mod_details", lambda n: details)
    with pytest.raises(mods.ModError, match="username and token"):
        list(mods.portal_download(settings, user, "m"))
    settings.mod_portal_username, settings.mod_portal_token = "me", "s3cret"
    blob = mod_zip(tmp_path / "m.zip", "m", "1.0.0").read_bytes()
    monkeypatch.setattr(mods, "_http", lambda url, timeout=0: FakeResp(blob))
    with pytest.raises(mods.ModError, match="checksum"):
        list(mods.portal_download(settings, user, "m"))
    details["releases"][0]["sha1"] = hashlib.sha1(blob).hexdigest()
    details["releases"][0]["version"] = "1.0.1"                   # content is 1.0.0
    with pytest.raises(mods.ModError, match="expected m_1.0.1"):
        list(mods.portal_download(settings, user, "m"))
    details["releases"][0]["version"] = "1.0.0"
    details["releases"][0]["download_url"] = "https://evil.example/x"
    with pytest.raises(mods.ModError, match="unexpected download"):
        list(mods.portal_download(settings, user, "m"))
    assert not list(settings.mods_dir.glob(".download-*")) and not list(settings.mods_dir.glob("m_*"))


def test_updates(settings, user, monkeypatch, tmp_path):
    settings.mod_portal_username, settings.mod_portal_token = "me", "t"
    mod_zip(settings.mods_dir / "m_1.0.0.zip", "m", "1.0.0")
    mod_zip(settings.mods_dir / "local_1.0.0.zip", "local", "1.0.0")
    new = mod_zip(tmp_path / "n.zip", "m", "1.1.0").read_bytes()
    details = {"m": {"name": "m", "releases": [rel("1.0.0"), rel("1.1.0", sha=hashlib.sha1(new).hexdigest())]}}

    def fake_details(n):
        if n not in details:
            raise mods.ModError("404")
        return details[n]

    monkeypatch.setattr(mods, "portal_mod_details", fake_details)
    monkeypatch.setattr(mods, "_http", lambda url, timeout=0: FakeResp(new))
    assert [(m.name, m.latest_version) for m in mods.check_updates(settings)] == [("m", "1.1.0")]
    lines = list(mods.update_all(settings, user))
    assert lines[-1] == "Updated 1 mod(s)"
    assert (settings.mods_dir / "m_1.1.0.zip").exists() and not (settings.mods_dir / "m_1.0.0.zip").exists()
    assert len(list((settings.backup_dir / "mods").glob("m_1.0.0-*.zip"))) == 1
    assert list(mods.update_all(settings, user)) == ["All mods are up to date"]


def test_ops_wrappers_audit(settings, user, env):
    src = mod_zip(user.home / "x.zip", "xmod", "1.0.0")
    ops.upload_mod(settings, user, src)
    ops.set_mod_enabled(settings, user, "xmod", False)
    ops.set_dlc(settings, user, {"space-age": False})
    ops.remove_mod(settings, user, "xmod")
    log = config.LOG_FILE.read_text()
    for word in ("upload-mod", "mod-disable", "dlc", "remove-mod"):
        assert word in log
