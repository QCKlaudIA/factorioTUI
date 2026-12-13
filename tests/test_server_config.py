import json
import os

import pytest

from factoriotui import config, ops, rcon, server_config as sc, service, users

ACCOUNT = users.ServiceAccount("factorio", os.getuid(), os.getgid())


@pytest.fixture(autouse=True)
def account(monkeypatch):
    monkeypatch.setattr(users, "get_service_account", lambda n: ACCOUNT)
    monkeypatch.setattr(service, "is_active", lambda s: False)


def test_defaults_then_roundtrip_keeps_unknown_keys(settings):
    assert sc.load_server_settings(settings)["max_players"] == 0
    path = settings.config_dir / "server-settings.json"
    path.write_text(json.dumps({"name": "old", "visibility": {"public": False, "lan": False}, "extra": {"a": 1}}))
    warnings = sc.save_server_settings(settings, {"name": "New", "max_players": "8", "tags": "a, b ,,c"})
    data = json.loads(path.read_text())
    assert data["name"] == "New" and data["max_players"] == 8 and data["tags"] == ["a", "b", "c"]
    assert data["extra"] == {"a": 1} and data["visibility"] == {"public": False, "lan": False}
    assert any("Restart" in w for w in warnings)
    assert oct(path.stat().st_mode & 0o777) == "0o640"


@pytest.mark.parametrize("bad", [
    {"name": ""}, {"name": "x\ny"}, {"max_players": -1}, {"max_players": "abc"}, {"autosave_interval": 0},
    {"autosave_slots": 1000}, {"auto_pause": "yes"}, {"visibility": {"public": True, "x": 1}},
    {"unknown": 1}, {"game_password": "a" * 101}, {"name": 5}, {"max_players": True},
])
def test_invalid_settings_rejected(settings, bad):
    with pytest.raises(sc.ConfigError):
        sc.save_server_settings(settings, bad)
    assert not (settings.config_dir / "server-settings.json").exists()


def test_public_needs_account_and_copies_it(settings):
    vis = {"visibility": {"public": True, "lan": True}}
    with pytest.raises(sc.ConfigError, match="username and token"):
        sc.save_server_settings(settings, vis)
    settings.mod_portal_username, settings.mod_portal_token = "me", "tok"
    warnings = sc.save_server_settings(settings, {**vis, "require_user_verification": False})
    data = json.loads((settings.config_dir / "server-settings.json").read_text())
    assert data["username"] == "me" and data["token"] == "tok"
    assert any("without user verification" in w for w in warnings) and any("password" in w for w in warnings)
    sc.save_server_settings(settings, {"visibility": {"public": False, "lan": True}})
    data = json.loads((settings.config_dir / "server-settings.json").read_text())
    assert "token" not in data and "username" not in data


def test_lists_roundtrip_and_ban_reasons(settings):
    assert sc.load_list(settings, "adminlist") == []
    (settings.config_dir / "server-banlist.json").write_text(json.dumps(
        [{"username": "Troll", "reason": "griefing"}, "plain"]))
    assert sc.load_list(settings, "banlist") == ["plain", "Troll"]
    sc.save_list(settings, "banlist", ["Troll", "plain", "new one"])
    data = json.loads((settings.config_dir / "server-banlist.json").read_text())
    assert {"username": "Troll", "reason": "griefing"} in data and "new one" in data
    sc.save_list(settings, "adminlist", ["bob", "Alice", "bob"])
    assert json.loads((settings.config_dir / "server-adminlist.json").read_text()) == ["Alice", "bob"]
    for bad in ("", "a/b", "x\ny", "a" * 61, "-"[:0]):
        with pytest.raises(sc.ConfigError):
            sc.save_list(settings, "whitelist", [bad])
    with pytest.raises(sc.ConfigError):
        sc.save_list(settings, "evil", [])


def test_lists_apply_live_when_running(settings, monkeypatch):
    sent = []
    monkeypatch.setattr(service, "is_active", lambda s: True)
    monkeypatch.setattr(rcon, "send", lambda s, cmd: sent.append(cmd) or "")
    sc.save_list(settings, "adminlist", ["a", "b"])
    sc.save_list(settings, "adminlist", ["b", "c"])
    assert sent == ["/promote a", "/promote b", "/promote c", "/demote a"]
    sent.clear()
    assert sc.save_list(settings, "whitelist", ["x"]) == ["Applied to the running server."]
    assert sent == ["/whitelist add x"]

    def boom(s, cmd):
        raise rcon.RconError("down")
    monkeypatch.setattr(rcon, "send", boom)
    assert "Could not apply" in sc.save_list(settings, "banlist", ["y"])[0]


def test_stopped_server_note(settings):
    assert "stopped" in sc.save_list(settings, "adminlist", ["a"])[0]
    assert sc.save_list(settings, "adminlist", ["a"]) == []


def test_rcon_password(settings):
    pw = sc.set_rcon_password(settings)
    assert len(pw) == 32 and sc.read_rcon_password(settings) == pw
    assert oct((settings.config_dir / "rconpw").stat().st_mode & 0o777) == "0o600"
    assert sc.set_rcon_password(settings, "abcdefghijkl1") == "abcdefghijkl1"
    for bad in ("short", "has space 12345678", "abc\ndefghijklmnop", "x" * 65):
        with pytest.raises(sc.ConfigError):
            sc.set_rcon_password(settings, bad)


def test_update_tool_settings(settings, user, env, monkeypatch):
    config.save_settings(settings)
    units = []
    monkeypatch.setattr(service, "install_unit", lambda s, u, g: units.append(s.port) or True)
    service.quadlet_path(settings).parent.mkdir(parents=True, exist_ok=True)
    service.quadlet_path(settings).write_text("x")
    notes = ops.update_tool_settings(settings, user, {"port": 40000, "mod_portal_token": "sekret", "keep_backups": 3})
    assert units == [40000] and any("Ports changed" in n for n in notes)
    assert config.load_settings().port == 40000 and config.load_settings().mod_portal_token == "sekret"
    log = config.LOG_FILE.read_text()
    assert "port=40000" in log and "sekret" not in log and "mod_portal_token=***" in log
    with pytest.raises(ValueError):
        ops.update_tool_settings(settings, user, {"port": 70000})
    assert settings.port == 40000                                    # rolled back in memory
    with pytest.raises(ValueError):
        ops.update_tool_settings(settings, user, {"mod_portal_username": "a b"})
    with pytest.raises(ValueError):
        ops.update_tool_settings(settings, user, {"data_dir": "/etc"})
    with pytest.raises(ValueError):
        ops.update_tool_settings(settings, user, {"rcon_port": 40000})       # equals game port


def test_update_tool_settings_sees_other_sessions_changes(settings, user, env):
    config.save_settings(settings)
    other = config.load_settings()
    other.keep_images = 9
    config.save_settings(other)
    ops.update_tool_settings(settings, user, {"keep_backups": 7})
    assert config.load_settings().keep_images == 9 and config.load_settings().keep_backups == 7
