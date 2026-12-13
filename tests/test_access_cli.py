import os
from types import SimpleNamespace

import pytest

from factoriotui import __main__ as cli
from factoriotui import access, installer, ops, service, system


def fake_accounts(monkeypatch, groups: dict[str, list[str]], primary: dict[str, int] | None = None):
    primary = primary or {}
    monkeypatch.setattr(access.pwd, "getpwnam",
                        lambda n: SimpleNamespace(pw_gid=primary.get(n, 999)) if n in ("jay", "bob", "eve") else (_ for _ in ()).throw(KeyError(n)))
    monkeypatch.setattr(access.grp, "getgrall",
                        lambda: [SimpleNamespace(gr_name=g, gr_mem=m, gr_gid=i) for i, (g, m) in enumerate(groups.items())])
    monkeypatch.setattr(access.grp, "getgrgid",
                        lambda gid: next((SimpleNamespace(gr_name=g) for i, g in enumerate(groups) if i == gid), None)
                        or (_ for _ in ()).throw(KeyError(gid)))


def test_user_is_allowed(monkeypatch):
    fake_accounts(monkeypatch, {"factoriotui": ["jay"], "wheel": ["bob"], "users": ["eve"]})
    assert access.user_is_allowed("jay") and access.user_is_allowed("bob") and access.user_is_allowed("root")
    assert not access.user_is_allowed("eve") and not access.user_is_allowed("nobody-such-user")


def test_primary_group_counts(monkeypatch):
    fake_accounts(monkeypatch, {"sudo": [], "factoriotui": []}, primary={"jay": 1})
    assert access.user_is_allowed("jay")                  # primary group id 1 == factoriotui


def test_sudo_user_only_trusted_as_root(monkeypatch):
    monkeypatch.setenv("SUDO_USER", "jay")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(access.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="eve"))
    assert access._real_username() == "eve"               # spoofed variable ignored
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert access._real_username() == "jay"


def test_denied_user_exits_with_hint(monkeypatch, capsys):
    monkeypatch.setattr(access, "_real_username", lambda: "eve")
    fake_accounts(monkeypatch, {"users": ["eve"]})
    with pytest.raises(SystemExit) as e:
        access.ensure_privileges([])
    assert e.value.code == 1 and "usermod -aG factoriotui eve" in capsys.readouterr().err


def test_reexec_through_sudo(monkeypatch):
    seen = []
    monkeypatch.setattr(access.os, "execvp", lambda f, argv: seen.append(argv))
    monkeypatch.setattr(access, "is_root", lambda: False)
    monkeypatch.setattr(access, "_real_username", lambda: "jay")
    fake_accounts(monkeypatch, {"factoriotui": ["jay"], "wheel": ["bob"]})
    access.ensure_privileges(["status"])
    assert seen[0][:3] == ["sudo", "-n", "--"] and seen[0][-1] == "status"      # group member: fail loudly, no prompt
    monkeypatch.setattr(access, "_real_username", lambda: "bob")
    access.ensure_privileges([])
    assert seen[1][:2] == ["sudo", "--"]                                          # admin: may be asked for a password


def test_root_returns_without_exec(monkeypatch):
    monkeypatch.setattr(access, "is_root", lambda: True)
    monkeypatch.setattr(access, "_real_username", lambda: "root")
    monkeypatch.setattr(access.os, "execvp", lambda *a: pytest.fail("must not exec"))
    access.ensure_privileges([])


# --- CLI ------------------------------------------------------------------

@pytest.fixture
def cli_env(env, settings, monkeypatch, user):
    from factoriotui import config
    config.save_settings(settings)
    monkeypatch.setattr(access, "ensure_privileges", lambda argv: None)
    monkeypatch.setattr(access, "get_invoking_user", lambda: user)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    return settings


def test_cli_status(cli_env, monkeypatch, capsys):
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "active", "running", "today", 1))
    monkeypatch.setattr(installer, "version_info", lambda s: installer.VersionInfo("2.1.25", "2.1.26", "2.1.26", "2.1.27", True, []))
    monkeypatch.setattr(cli.rcon, "online_players", lambda s: ["alice"])
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "active/running" in out and "2.1.25" in out and "available" in out and "alice" in out


def test_cli_exit_codes(cli_env, monkeypatch, capsys):
    def busy(settings, user):
        raise system.OperationLocked("bob is running update")

    monkeypatch.setattr(ops, "start_server", busy)
    assert cli.main(["start"]) == cli.EX_TEMPFAIL and "bob is running update" in capsys.readouterr().err

    def broken(settings, user):
        raise system.CommandError("boom")

    monkeypatch.setattr(ops, "stop_server", broken)
    assert cli.main(["stop"]) == 1 and "error: boom" in capsys.readouterr().err


def test_cli_update_flags(cli_env, monkeypatch, capsys):
    seen = {}

    def fake_update(settings, user, force_rebuild=False, only_if_no_players=False):
        seen.update(rebuild=force_rebuild, nop=only_if_no_players)
        yield "line 1"

    monkeypatch.setattr(installer, "update", fake_update)
    assert cli.main(["update", "--if-no-players", "--rebuild"]) == 0
    assert seen == {"rebuild": True, "nop": True} and "line 1" in capsys.readouterr().out


def test_cli_rejects_unknown_command(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["format-disk"])
    assert e.value.code == 2


def test_cli_set_token_from_pipe_saves_without_echo(cli_env, monkeypatch, capsys):
    import io
    from factoriotui import config
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("abc123token\n"))
    assert cli.main(["set-token", "--username", "jay"]) == 0
    saved = config.load_settings()
    assert saved.mod_portal_token == "abc123token" and saved.mod_portal_username == "jay"
    out = capsys.readouterr()
    assert "abc123token" not in out.out + out.err


def test_cli_set_token_rejects_empty(cli_env, monkeypatch, capsys):
    import io
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("\n"))
    assert cli.main(["set-token"]) == 1
