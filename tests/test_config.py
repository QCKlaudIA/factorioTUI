import json
import stat
from pathlib import Path

import pytest

from factoriotui import config
from factoriotui.config import Settings, load_settings, save_settings, validate_settings


def test_roundtrip_and_permissions(tmp_path):
    p = tmp_path / "etc" / "config.json"
    s = Settings(port=40000, installed_version="2.1.25", data_dir=Path("/srv/factorio"), auto_update=True)
    save_settings(s, p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600          # may hold the mod portal token
    assert load_settings(p) == s
    assert not list(p.parent.glob(".config-*"))              # no temp files left behind


def test_missing_file_gives_defaults(tmp_path):
    assert load_settings(tmp_path / "nope.json") == Settings()


def test_corrupt_file_gives_defaults(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{not json")
    assert load_settings(p) == Settings()
    p.write_text("[1, 2]")
    assert load_settings(p) == Settings()


def test_unknown_keys_and_wrong_types_ignored(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"bogus": 1, "port": "x", "auto_update": 1, "keep_backups": True,
                            "service_name": "srv", "data_dir": "/srv/f"}))
    s = load_settings(p)
    assert s.port == 34197 and s.auto_update is False and s.keep_backups == 5
    assert s.service_name == "srv" and s.data_dir == Path("/srv/f")


def test_default_path_uses_module_constant(env):
    save_settings(Settings(port=41000))
    assert config.CONFIG_FILE.exists() and load_settings().port == 41000


@pytest.mark.parametrize("change", [
    {"service_name": "Bad Name"}, {"service_name": "x\n[Service]"}, {"service_name": "x\n"}, {"service_user": "root\n"}, {"pinned_version": "2.1.25\n"}, {"service_user": "root; rm"},
    {"data_dir": Path("/")}, {"data_dir": Path("relative/dir")}, {"release_channel": "nightly"},
    {"base_image": "arch"}, {"pinned_version": "2.1"}, {"pinned_version": "2.1.25; rm -rf"},
    {"port": 0}, {"port": 70000}, {"rcon_port": 34197}, {"active_save": "../../etc/passwd"},
    {"image_name": "bad image"}, {"keep_backups": 0},
])
def test_validate_rejects(change):
    assert validate_settings(Settings(**change))


def test_validate_accepts_defaults():
    assert validate_settings(Settings()) == []
    assert validate_settings(Settings(active_save="my world-1", pinned_version="2.1.25")) == []


def test_save_rejects_invalid_and_writes_nothing(tmp_path):
    p = tmp_path / "c.json"
    with pytest.raises(ValueError):
        save_settings(Settings(port=0), p)
    assert not p.exists()


def test_save_name_helper():
    assert config.is_valid_save_name("world 1") and not config.is_valid_save_name("a/b")
    assert not config.is_valid_save_name("w.zip")
