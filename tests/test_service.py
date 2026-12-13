import pytest

from factoriotui import service, system
from factoriotui.system import CommandError, CommandResult


def fake_systemctl(monkeypatch, rc_cat=0, show=""):
    calls = []

    def fake(cmd, check=True, timeout=None, input_text=None):
        calls.append(cmd)
        if cmd[:2] == ["systemctl", "cat"]:
            return CommandResult(rc_cat, "[Container]", "generator exploded" if rc_cat else "")
        if cmd[:2] == ["systemctl", "show"]:
            return CommandResult(0, show, "")
        return CommandResult(0, "", "")

    monkeypatch.setattr(system, "run", fake)
    return calls


def test_render_unit(settings):
    text = service.render_quadlet(settings, 990, 985)
    for expected in ("ContainerName=factorio", "Image=localhost/factoriotui/factorio:2.1.25", "Pull=never",
                     "User=990:985", f"Volume={settings.data_dir}:/factorio:Z", "PublishPort=34197:34197/udp",
                     "PublishPort=127.0.0.1:27015:27015/tcp", "DropCapability=ALL", "NoNewPrivileges=true",
                     "StopTimeout=60", "WantedBy=multi-user.target"):
        assert expected in text.splitlines(), expected
    assert "SAVE_NAME" not in text and "MAP_PRESET" not in text


def test_render_custom_ports_and_save(settings):
    settings.port, settings.rcon_port, settings.active_save, settings.map_preset = 40000, 40001, "my world", "death-world"
    text = service.render_quadlet(settings, 990, 990)
    assert "PublishPort=40000:34197/udp" in text and "PublishPort=127.0.0.1:40001:27015/tcp" in text
    assert 'Environment="SAVE_NAME=my world"' in text and 'Environment="MAP_PRESET=death-world"' in text


def test_render_refuses_unsafe_input(settings):
    with pytest.raises(ValueError, match="root"):
        service.render_quadlet(settings, 0, 0)
    settings.installed_version = ""
    with pytest.raises(ValueError, match="version"):
        service.render_quadlet(settings, 990, 990)
    settings.installed_version = "2.1.25"
    for bad in ("x\n[Service]\nExecStart=/bin/sh", "x\n", "a b"):
        settings.service_name = bad
        with pytest.raises(ValueError):
            service.render_quadlet(settings, 990, 990)


def test_env_line_escaping():
    assert service._env_line("A", 'x"y\\z') == 'Environment="A=x\\"y\\\\z"'
    with pytest.raises(ValueError):
        service._env_line("A", "x\ny")


def test_install_unit_writes_once_and_reloads(settings, monkeypatch):
    calls = fake_systemctl(monkeypatch)
    assert service.install_unit(settings, 990, 990) is True
    path = service.quadlet_path(settings)
    assert path.read_text() == service.render_quadlet(settings, 990, 990)
    assert ["systemctl", "daemon-reload"] in calls
    assert service.install_unit(settings, 990, 990) is False          # unchanged -> no rewrite
    settings.installed_version = "2.1.26"
    assert service.install_unit(settings, 990, 990) is True
    assert "factorio:2.1.26" in path.read_text()


def test_install_unit_reports_generator_failure(settings, monkeypatch):
    fake_systemctl(monkeypatch, rc_cat=1)
    with pytest.raises(CommandError, match="did not generate"):
        service.install_unit(settings, 990, 990)


def test_status_parsing(settings, monkeypatch):
    fake_systemctl(monkeypatch, show="LoadState=loaded\nActiveState=active\nSubState=running\n"
                                     "ActiveEnterTimestamp=Sun 2026-12-13 00:00:00 CET\nMainPID=4242\n")
    st = service.status(settings)
    assert st.running and st.installed and st.main_pid == 4242 and st.sub_state == "running"


def test_status_not_installed(settings, monkeypatch):
    fake_systemctl(monkeypatch, show="LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n")
    st = service.status(settings)
    assert not st.installed and st.active_state == "not-installed" and st.main_pid is None


def test_remove_unit(settings, monkeypatch):
    calls = fake_systemctl(monkeypatch, show="LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=1\n")
    service.install_unit(settings, 990, 990)
    service.remove_unit(settings)
    assert not service.quadlet_path(settings).exists()
    assert ["systemctl", "stop", "factorio.service"] in calls


def test_stop_saves_first(settings, monkeypatch):
    order = []
    monkeypatch.setattr(service, "is_active", lambda s: True)
    monkeypatch.setattr(service.rcon, "announce", lambda s, m: order.append("announce"))
    monkeypatch.setattr(service.rcon, "save_now", lambda s: order.append("save"))
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    monkeypatch.setattr(system, "run", lambda cmd, **kw: order.append(cmd[1]) or CommandResult(0, "", ""))
    service.stop(settings)
    assert order == ["announce", "save", "stop"]


def test_stop_continues_when_rcon_is_down(settings, monkeypatch):
    done = []
    monkeypatch.setattr(service, "is_active", lambda s: True)

    def broken(*a):
        raise service.rcon.RconError("down")

    monkeypatch.setattr(service.rcon, "announce", broken)
    monkeypatch.setattr(system, "run", lambda cmd, **kw: done.append(cmd) or CommandResult(0, "", ""))
    service.stop(settings)
    assert ["systemctl", "stop", "factorio.service"] in done


def test_wait_ready(settings, monkeypatch):
    states = iter(["activating", "active", "active"])
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", next(states), "x", "", 1))
    logs = iter([[], ["... Hosting game at IP ADDR:({0.0.0.0:34197})"]])
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: next(logs))
    assert service.wait_ready(settings, "2026-12-13 00:00:00", timeout=5, poll=0.01) is True


def test_wait_ready_fails_when_unit_failed(settings, monkeypatch):
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "failed", "failed", "", None))
    assert service.wait_ready(settings, "x", timeout=5, poll=0.01) is False


def test_crash_events_report_reason_and_counter(settings, monkeypatch):
    lines = [
        "2026-12-13T02:30:00+0100 h factorio[1]: 0.1 Info Hosting game",
        "2026-12-13T02:30:01+0100 h factorio[1]: Error ServerMultiplayerManager: bad save file",
        "2026-12-13T02:30:01+0100 h systemd[1]: factorio.service: Main process exited, code=exited, status=1/FAILURE",
        "2026-12-13T02:30:01+0100 h systemd[1]: factorio.service: Failed with result 'exit-code'.",
        "2026-12-13T02:30:11+0100 h systemd[1]: factorio.service: Scheduled restart job, restart counter is at 3.",
        "2026-12-13T02:31:00+0100 h systemd[1]: factorio.service: Main process exited, code=killed, status=9/KILL",
        "2026-12-13T02:31:00+0100 h systemd[1]: factorio.service: Failed with result 'oom-kill'.",
    ]
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: lines)
    out = service.crash_events(settings)
    assert len(out) == 2
    assert out[0].startswith("2026-12-13T02:30:01 server crashed: exit status 1/FAILURE, exit-code; automatic restart #3")
    assert "bad save file" in out[0]
    assert "killed (9/KILL), oom-kill" in out[1]


def test_crash_events_empty_journal(settings, monkeypatch):
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: [])
    assert service.crash_events(settings) == []


def test_unit_has_start_limit(settings):
    text = service.render_quadlet(settings, 990, 990)
    unit = text.split("[Container]")[0]
    assert "StartLimitIntervalSec=300" in unit and "StartLimitBurst=5" in unit


def test_start_resets_failed_state_first(settings, monkeypatch):
    seen = []
    monkeypatch.setattr(service.system, "call", lambda cmd, timeout=None: seen.append(cmd) or 0)
    monkeypatch.setattr(service.system, "run",
                        lambda cmd, check=True, timeout=None, input_text=None: seen.append(cmd) or CommandResult(0, "", ""))
    service.start(settings)
    assert seen[0] == ["systemctl", "reset-failed", "factorio.service"]
    assert seen[1] == ["systemctl", "start", "factorio.service"]


def test_crash_events_report_giving_up(settings, monkeypatch):
    lines = [
        "2026-12-13T02:30:01+0100 h systemd[1]: factorio.service: Main process exited, code=exited, status=1/FAILURE",
        "2026-12-13T02:30:01+0100 h systemd[1]: factorio.service: Failed with result 'exit-code'.",
        "2026-12-13T02:31:00+0100 h systemd[1]: factorio.service: Start request repeated too quickly.",
        "2026-12-13T02:31:00+0100 h systemd[1]: factorio.service: Failed with result 'start-limit-hit'.",
    ]
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: lines)
    out = service.crash_events(settings)
    assert len(out) == 2 and "automatic restarts stopped" in out[1]
    assert "exit-code" in out[0]
