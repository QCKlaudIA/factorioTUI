"""systemd integration via Podman Quadlet.

We write /etc/containers/systemd/<service>.container. On `systemctl
daemon-reload` podman's generator turns it into <service>.service, which
creates, starts and removes the container. This gives us auto-start on boot,
restart on crash and journald logging for free.

Example of the rendered unit (see render_quadlet):

    [Unit]
    Description=Factorio server (managed by factoriotui)
    After=network-online.target
    [Container]
    ContainerName=factorio
    Image=localhost/factoriotui/factorio:2.1.25     # exact version, never "latest"
    Pull=never                                      # local image, built by us
    User=990:990                                    # host `factorio` account
    Volume=/opt/factorio:/factorio:Z
    PublishPort=34197:34197/udp
    PublishPort=127.0.0.1:27015:27015/tcp
    Environment="SAVE_NAME=my_world"
    StopTimeout=60                                  # factorio saves on SIGTERM
    [Service]
    Restart=on-failure
    [Install]
    WantedBy=multi-user.target
"""

import os
import re
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import config, rcon, system
from .config import Settings


@dataclass
class ServiceStatus:
    load_state: str        # loaded, not-found
    active_state: str      # active, inactive, failed, activating, not-installed ...
    sub_state: str         # running, dead ...
    since: str
    main_pid: int | None

    @property
    def installed(self) -> bool:
        return self.load_state != "not-found"

    @property
    def running(self) -> bool:
        return self.active_state == "active"


START_LIMIT_INTERVAL = 300      # seconds
START_LIMIT_BURST = 5           # starts allowed inside that window


def quadlet_path(settings: Settings) -> Path:
    """Path of the .container file for this service."""
    return config.QUADLET_DIR / f"{settings.service_name}.container"


def _env_line(key: str, value: str) -> str:
    if any(c in value for c in "\n\r\0"):
        raise ValueError(f"illegal character in value of {key}")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'Environment="{key}={escaped}"'


def render_quadlet(settings: Settings, puid: int, pgid: int) -> str:
    """Return the .container file text for the current settings."""
    problems = config.validate_settings(settings)
    if problems:
        raise ValueError("; ".join(problems))
    if not settings.installed_version:
        raise ValueError("no factorio version installed yet (build an image first)")
    if puid <= 0 or pgid <= 0:
        raise ValueError("refusing to run the game as root (uid/gid must be > 0)")

    env: list[str] = []
    if settings.active_save:
        env.append(_env_line("SAVE_NAME", settings.active_save))
    if settings.map_preset:
        env.append(_env_line("MAP_PRESET", settings.map_preset))

    lines = [
        "# Managed by factoriotui - manual changes will be overwritten.",
        "[Unit]",
        "Description=Factorio server (managed by factoriotui)",
        "After=network-online.target",
        "Wants=network-online.target",
        # give up after 5 crashes in 5 minutes instead of restarting forever
        f"StartLimitIntervalSec={START_LIMIT_INTERVAL}",
        f"StartLimitBurst={START_LIMIT_BURST}",
        "",
        "[Container]",
        f"ContainerName={settings.service_name}",
        f"Image={settings.image_ref}",
        "Pull=never",
        f"User={puid}:{pgid}",
        # :Z relabels for SELinux hosts (Fedora/RHEL), harmless elsewhere
        f"Volume={settings.data_dir}:{config.CONTAINER_DATA_MOUNT}:Z",
        f"PublishPort={settings.port}:{config.CONTAINER_GAME_PORT}/udp",
        # RCON only on loopback: the TUI talks to it, nobody else can
        f"PublishPort=127.0.0.1:{settings.rcon_port}:{config.CONTAINER_RCON_PORT}/tcp",
        "NoNewPrivileges=true",
        "DropCapability=ALL",
        "StopTimeout=60",
        *env,
        "",
        "[Service]",
        "Restart=on-failure",
        "RestartSec=10",
        "TimeoutStartSec=300",
        "TimeoutStopSec=90",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def install_unit(settings: Settings, puid: int, pgid: int) -> bool:
    """Write the quadlet and reload systemd.

    Returns True if the unit content changed (caller may offer a restart).
    """
    text = render_quadlet(settings, puid, pgid)
    path = quadlet_path(settings)
    try:
        changed = path.read_text() != text
    except OSError:
        changed = True
    if changed:
        _atomic_write(path, text)
    daemon_reload()
    res = system.run(["systemctl", "cat", settings.unit_name], check=False, timeout=30)
    if res.returncode != 0:
        dry = system.run(["/usr/libexec/podman/quadlet", "-dryrun"], check=False, timeout=30)
        raise system.CommandError(
            f"systemd did not generate {settings.unit_name} from {path}:\n"
            f"{(dry.stderr or dry.stdout or res.stderr).strip()[-600:]}")
    return changed


def remove_unit(settings: Settings) -> None:
    """Stop the service and delete the quadlet (keeps the data dir!)."""
    if status(settings).installed:
        system.run(["systemctl", "stop", settings.unit_name], check=False, timeout=120)
    try:
        quadlet_path(settings).unlink()
    except FileNotFoundError:
        pass
    daemon_reload()


def apply_settings(settings: Settings, puid: int, pgid: int, restart_now: bool) -> bool:
    """Re-render the unit after a settings change, optionally restart."""
    changed = install_unit(settings, puid, pgid)
    if changed and restart_now and is_active(settings):
        restart(settings)
    return changed


def daemon_reload() -> None:
    system.run(["systemctl", "daemon-reload"], timeout=60)


def start(settings: Settings) -> None:
    """Start the service (first start can take a while: map generation)."""
    # clears a "start limit hit" state left by a crash loop, otherwise start is refused
    system.call(["systemctl", "reset-failed", settings.unit_name], timeout=30)
    res = system.run(["systemctl", "start", settings.unit_name], check=False, timeout=330)
    if res.returncode != 0:
        tail = "\n".join(journal(settings, lines=15))
        raise system.CommandError(f"starting {settings.unit_name} failed: {res.stderr.strip()}\n{tail}")


def stop(settings: Settings, save_first: bool = True) -> None:
    """Stop the server, saving the map first if possible."""
    if save_first and is_active(settings):
        try:
            rcon.announce(settings, "Server is stopping.")
            rcon.save_now(settings)
            time.sleep(2)
        except (rcon.RconError, OSError):
            pass          # SIGTERM makes factorio save as well; this is belt and braces
    system.run(["systemctl", "stop", settings.unit_name], timeout=150)


def restart(settings: Settings) -> None:
    """Stop (with save) and start again; not `systemctl restart`, so we get the save."""
    stop(settings, save_first=True)
    start(settings)


def status(settings: Settings) -> ServiceStatus:
    """Return current service status for the dashboard."""
    res = system.run(["systemctl", "show", settings.unit_name, "-p",
                      "LoadState,ActiveState,SubState,ActiveEnterTimestamp,MainPID"],
                     check=False, timeout=30)
    props = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    load = props.get("LoadState", "not-found")
    if res.returncode != 0 or load == "not-found":
        return ServiceStatus("not-found", "not-installed", "dead", "", None)
    pid = int(props.get("MainPID", "0") or 0)
    return ServiceStatus(load, props.get("ActiveState", "unknown"), props.get("SubState", ""),
                         props.get("ActiveEnterTimestamp", ""), pid or None)


def is_active(settings: Settings) -> bool:
    return system.call(["systemctl", "is-active", "--quiet", settings.unit_name], timeout=30) == 0


def journal(settings: Settings, lines: int = 200, since: str | None = None) -> list[str]:
    """Return the last journal lines of the service (optionally only after `since`)."""
    cmd = ["journalctl", "-u", settings.unit_name, "-n", str(int(lines)), "--no-pager", "-o", "short-iso"]
    if since:
        cmd += ["--since", since]
    return system.run(cmd, check=False, timeout=30).stdout.splitlines()


_EXIT_RE = re.compile(r"Main process exited, code=(\w+), status=(\S+)")
_RESULT_RE = re.compile(r"Failed with result '([^']+)'")
_RESTART_RE = re.compile(r"restart counter is at (\d+)")
_ERROR_WORDS = ("error", "fatal", "failed", "cannot", "can't", "denied", "not found", "no such", "unable")


def crash_events(settings: Settings, limit: int = 8, scan: int = 800) -> list[str]:
    """Automatic restarts / crashes of the service, newest last, with the reason.

    Read from the journal: systemd logs "Main process exited, code=..., status=..."
    for every crash, followed by "Failed with result ..." and the restart counter.
    The reason's detail is the last error-looking line the container printed
    before it died. Each entry starts with a timestamp (YYYY-MM-DDTHH:MM:SS) so
    the dashboard can merge it with the audit log.
    """
    events: list[dict] = []
    recent: list[str] = []
    for line in journal(settings, scan):
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        ts, tag, msg = parts[0], parts[2], parts[3]
        if tag.startswith("systemd["):
            m = _EXIT_RE.search(msg)
            if "Start request repeated too quickly" in msg:
                events.append({"ts": ts[:19], "gave_up": True})
            elif m:
                detail = next((ln for ln in reversed(recent) if any(w in ln.lower() for w in _ERROR_WORDS)),
                              recent[-1] if recent else "")
                events.append({"ts": ts[:19], "code": m.group(1), "status": m.group(2), "detail": detail})
                recent = []
            elif events:
                r, n = _RESULT_RE.search(msg), _RESTART_RE.search(msg)
                if r and r.group(1) != "start-limit-hit" and not events[-1].get("gave_up"):
                    events[-1]["result"] = r.group(1)
                if n:
                    events[-1]["n"] = n.group(1)
        else:
            recent = (recent + [msg.strip()])[-30:]
    out = []
    for e in events[-limit:]:
        if e.get("gave_up"):
            out.append(f"{e['ts']} too many crashes ({START_LIMIT_BURST} in {START_LIMIT_INTERVAL // 60} min): "
                       "automatic restarts stopped. Fix the cause, then press Start")
            continue
        how = (f"exit status {e['status']}" if e["code"] == "exited" else f"{e['code']} ({e['status']})")
        text = f"{e['ts']} server crashed: {how}"
        if e.get("result"):
            text += f", {e['result']}"
        if e.get("n"):
            text += f"; automatic restart #{e['n']}"
        if e["detail"]:
            text += f" - {' '.join(e['detail'].split())[:110]}"
        out.append(text)
    return out


def now_stamp() -> str:
    """Timestamp usable for journal(since=...) / wait_ready(since=...)."""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def journal_follow(settings: Settings, lines: int = 50) -> Iterator[str]:
    """Stream the journal (blocks; close the generator to stop)."""
    yield from system.stream(["journalctl", "-u", settings.unit_name, "-n", str(int(lines)),
                              "-f", "--no-pager", "-o", "short-iso"])


READY_MARKERS = ("changing state from(CreatingGame) to(InGame)", "Hosting game at")


def wait_ready(settings: Settings, since: str, timeout: float = 180.0, poll: float = 3.0) -> bool:
    """Poll until factorio reports it hosts a game (True) or the unit failed/timed out.

    `since` (from now_stamp(), taken before start) keeps lines of a previous
    run from counting as "ready".
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = status(settings)
        if st.active_state == "failed":
            return False
        if st.running and any(m in ln for ln in journal(settings, 400, since) for m in READY_MARKERS):
            return True
        time.sleep(poll)
    return False
