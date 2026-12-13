"""Install / update / uninstall workflows for the factorio server.

These functions orchestrate the lower-level modules (release, podman, users,
service, saves) and are what the TUI buttons and CLI subcommands call. The
mutating ones are generators yielding progress lines, take the operation lock
and write to the audit log.

Update model:
    factorio.com stable version  !=  settings.installed_version
      -> build localhost/factoriotui/factorio:<new>   (server keeps running)
      -> backup saves, stop, rewrite unit with the new tag, start
      -> old image stays for rollback (settings.keep_images)
"""

import dataclasses
import os
import tarfile
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import config, podman, rcon, release, saves, service, system, users
from .access import InvokingUser
from .config import Settings

_QUADLET_GENERATORS = (
    "/usr/lib/systemd/system-generators/podman-system-generator",
    "/usr/libexec/podman/quadlet",
    "/usr/lib/podman/quadlet",
)


@dataclass
class PrereqReport:
    podman_ok: bool
    podman_version: str
    quadlet_ok: bool        # podman >= 4.4 and generator present
    systemd_ok: bool
    arch_ok: bool           # x86_64 or aarch64 (factorio has no other builds)
    network_ok: bool        # factorio.com reachable
    selinux_enforcing: bool
    messages: list[str]

    @property
    def ok(self) -> bool:
        return all((self.podman_ok, self.quadlet_ok, self.systemd_ok, self.arch_ok, self.network_ok))


@dataclass
class VersionInfo:
    installed: str          # settings.installed_version, "" if not installed
    target: str             # pinned version or latest of the channel, "" if unknown
    latest_stable: str      # what Steam players get by default, "" if unknown
    latest_experimental: str
    update_available: bool  # target newer than installed
    local_versions: list[str]  # images built earlier (rollback targets)


def _reload(settings: Settings) -> None:
    """Pick up changes other sessions saved, in place (shared Settings object)."""
    if config.CONFIG_FILE.exists():
        fresh = config.load_settings()
        for f in dataclasses.fields(settings):
            setattr(settings, f.name, getattr(fresh, f.name))


def check_prerequisites() -> PrereqReport:
    """Check that podman/quadlet/systemd are usable before installing."""
    msgs: list[str] = []
    have_podman = system.command_exists("podman")
    podman_ok = have_podman and podman.podman_available()
    version = ""
    if not have_podman:
        msgs.append("podman is not installed (e.g. 'apt install podman' or 'dnf install podman')")
    elif not podman_ok:
        msgs.append("podman is installed but 'podman info' fails; check storage / permissions")
    else:
        try:
            version = podman.podman_version()
        except system.CommandError:
            pass
    quadlet_ok = bool(version) and podman.version_tuple(version) >= (4, 4) \
        and any(Path(p).exists() for p in _QUADLET_GENERATORS)
    if podman_ok and not quadlet_ok:
        msgs.append(f"podman {version or '?'} has no Quadlet support (need >= 4.4 with the systemd generator)")
    systemd_ok = Path("/run/systemd/system").is_dir()
    if not systemd_ok:
        msgs.append("systemd is not running as init on this host")
    try:
        release.host_arch()
        arch_ok = True
    except release.ReleaseError as exc:
        arch_ok = False
        msgs.append(str(exc))
    try:
        release.fetch_latest("stable")
        network_ok = True
    except release.ReleaseError as exc:
        network_ok = False
        msgs.append(f"factorio.com is not reachable: {exc}")
    selinux = False
    if system.command_exists("getenforce"):
        selinux = system.run(["getenforce"], check=False, timeout=10).stdout.strip() == "Enforcing"
        if selinux:
            msgs.append("SELinux is enforcing: the data volume is relabelled automatically (:Z)")
    return PrereqReport(podman_ok, version, quadlet_ok, systemd_ok, arch_ok, network_ok, selinux, msgs)


def is_installed(settings: Settings) -> bool:
    """True if the quadlet unit exists and an image is recorded."""
    return bool(settings.installed_version) and service.quadlet_path(settings).exists()


def version_info(settings: Settings) -> VersionInfo:
    """Everything the dashboard/server screen needs to show versions."""
    stable = experimental = ""
    try:
        stable = release.fetch_latest("stable")
        experimental = release.fetch_latest("experimental")
    except release.ReleaseError:
        pass
    target = settings.pinned_version or (stable if settings.release_channel == "stable" else experimental)
    try:
        local = [i.factorio_version for i in podman.list_versions(settings.image_name)]
    except system.CommandError:
        local = []
    return VersionInfo(installed=settings.installed_version, target=target, latest_stable=stable,
                       latest_experimental=experimental,
                       update_available=bool(target) and release.is_newer(target, settings.installed_version),
                       local_versions=local)


def prepare_data_dir(settings: Settings, puid: int, pgid: int) -> None:
    """Create <data_dir>/{config,mods,saves,backups} with correct owner (re-run safe)."""
    data = Path(settings.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    os.chown(data, puid, pgid)
    os.chmod(data, 0o750)
    for sub in (settings.config_dir, settings.mods_dir, settings.saves_dir):
        sub.mkdir(exist_ok=True)
        os.chown(sub, puid, pgid)
        os.chmod(sub, 0o750)
    settings.backup_dir.mkdir(exist_ok=True)
    os.chmod(settings.backup_dir, 0o700)             # root only: the game process can't touch backups


def _build(settings: Settings, rel, force: bool = False) -> Iterator[str]:
    """Build the image; if Alpine cannot run Factorio (gcompat lacks glibc
    symbols), rebuild on Debian and remember that choice in the settings."""
    try:
        yield from podman.build_image(settings.image_name, rel, settings.base_image, force=force)
    except system.CommandError as exc:
        if settings.base_image != "alpine" or "factorio --version" not in str(exc) \
                or ("Error relocating" not in str(exc) and "exit status 127" not in str(exc)):
            raise
        yield "Factorio does not run on Alpine (gcompat); switching to the Debian base image"
        settings.base_image = "debian"
        yield from podman.build_image(settings.image_name, rel, "debian", force=force)
        config.save_settings(settings)


def install(settings: Settings, user: InvokingUser) -> Iterator[str]:
    """Full first-time install; yields progress lines for the TUI (re-runnable)."""
    with system.operation_lock(user.name, "install"):
        _reload(settings)
        problems = config.validate_settings(settings)
        if problems:
            raise ValueError("invalid settings: " + "; ".join(problems))
        yield "Checking prerequisites"
        report = check_prerequisites()
        yield from report.messages
        if not report.ok:
            raise system.CommandError("prerequisites not met, see messages above")
        yield f"Creating service user '{settings.service_user}'"
        acct = users.create_service_user(settings.service_user, settings.data_dir)
        prepare_data_dir(settings, acct.uid, acct.gid)
        yield "Looking up the factorio version on factorio.com"
        rel = release.resolve(settings.release_channel, settings.pinned_version)
        yield f"Selected factorio {rel.version} ({rel.channel})" + (f", sha256 {rel.sha256[:12]}..." if rel.sha256 else "")
        yield from _build(settings, rel)
        settings.installed_version = rel.version
        config.save_settings(settings)
        yield "Writing systemd unit"
        service.install_unit(settings, acct.uid, acct.gid)
        system.audit(user.name, "install", f"factorio {rel.version} base={settings.base_image}")
        yield f"Installed factorio {rel.version}. Start the server from the dashboard."


def update(settings: Settings, user: InvokingUser, force_rebuild: bool = False,
           only_if_no_players: bool = False, warn_seconds: int = 30) -> Iterator[str]:
    """Move to the target version (stable by default); yields progress."""
    with system.operation_lock(user.name, "update"):
        _reload(settings)
        if not is_installed(settings):
            raise system.CommandError("server is not installed yet")
        acct = users.get_service_account(settings.service_user)
        yield "Looking up the factorio version on factorio.com"
        rel = release.resolve(settings.release_channel, settings.pinned_version)
        old = settings.installed_version
        if rel.version == old and not force_rebuild:
            yield f"Already up to date (factorio {old})"
            return
        if release.is_downgrade(rel.version, old):
            yield f"WARNING: {rel.version} is older than {old}; saves written by {old} may not load"
        yield from _build(settings, rel, force=force_rebuild)

        running = service.is_active(settings)
        if running:
            players = rcon.online_players(settings)
            if players and only_if_no_players:
                yield f"Players online ({', '.join(players)}); image is built, switching at the next run"
                return
            if players:
                try:
                    rcon.announce(settings, f"Server restarts for the update to {rel.version} in {warn_seconds}s")
                except (rcon.RconError, OSError):
                    pass
                remaining = warn_seconds
                while remaining > 0:
                    yield f"Players online ({', '.join(players)}), restarting in {remaining}s"
                    step = min(10, remaining)
                    time.sleep(step)
                    remaining -= step
        yield "Backing up saves"
        for path in saves.backup_all(settings):
            yield f"  {path.name}"
        if running:
            yield "Stopping server"
            service.stop(settings)
        settings.installed_version = rel.version
        config.save_settings(settings)
        service.install_unit(settings, acct.uid, acct.gid)
        system.audit(user.name, "update", f"{old} -> {rel.version}" + (" (rebuild)" if rel.version == old else ""))
        if not running:
            yield f"Updated to factorio {rel.version}; the server was stopped and stays stopped"
            return
        yield "Starting server"
        since = service.now_stamp()
        service.start(settings)
        yield "Waiting for the server to come up"
        if not service.wait_ready(settings, since):
            raise system.CommandError(
                f"factorio {rel.version} did not start cleanly. Check the log; "
                f"use Rollback to return to {old} (saves were backed up to {settings.backup_dir}).")
        removed = podman.prune_old_images(settings.image_name, settings.keep_images, settings.image_ref)
        for ref in removed:
            yield f"Removed old image {ref}"
        yield f"Server is running factorio {rel.version}"


def set_version_policy(settings: Settings, user: InvokingUser, channel: str, pinned: str) -> list[str]:
    """Change channel (stable/experimental) or pin a version; doesn't update yet.

    Returns warnings to show the user.
    """
    if channel not in config.CHANNELS:
        raise ValueError(f"channel must be one of {config.CHANNELS}")
    if pinned:
        release.parse_version(pinned)
    warnings: list[str] = []
    if channel == "experimental" and not pinned:
        warnings.append("Experimental builds need the Steam beta branch on the players' side.")
    if pinned and release.is_downgrade(pinned, settings.installed_version):
        warnings.append(f"{pinned} is older than the installed {settings.installed_version}: saves may not load.")
    with system.operation_lock(user.name, "change version policy"):
        _reload(settings)
        settings.release_channel, settings.pinned_version = channel, pinned
        config.save_settings(settings)
        system.audit(user.name, "version-policy", f"channel={channel} pinned={pinned or '-'}")
    return warnings


def rollback(settings: Settings, user: InvokingUser, version: str) -> Iterator[str]:
    """Switch back to a previously built image version."""
    release.parse_version(version)
    with system.operation_lock(user.name, "rollback"):
        _reload(settings)
        ref = podman.image_ref(settings.image_name, version)
        if not podman.image_exists(ref):
            raise system.CommandError(f"image {ref} does not exist locally; set a pinned version and update to build it")
        acct = users.get_service_account(settings.service_user)
        running = service.is_active(settings)
        old = settings.installed_version
        yield "Backing up saves"
        saves.backup_all(settings)
        if running:
            yield "Stopping server"
            service.stop(settings)
        settings.installed_version = version
        settings.pinned_version = version            # otherwise the next update jumps forward again
        config.save_settings(settings)
        service.install_unit(settings, acct.uid, acct.gid)
        system.audit(user.name, "rollback", f"{old} -> {version}")
        if running:
            yield "Starting server"
            since = service.now_stamp()
            service.start(settings)
            if not service.wait_ready(settings, since):
                raise system.CommandError(f"factorio {version} did not start cleanly; check the log")
        yield f"Rolled back to factorio {version} (pinned; unpin in the version settings to follow updates again)"
        if saves.list_backups(settings):
            yield f"If the newer version already migrated your save, restore it from {settings.backup_dir}"


def uninstall(settings: Settings, user: InvokingUser, delete_data: bool) -> Iterator[str]:
    """Remove the service (and optionally all data)."""
    with system.operation_lock(user.name, "uninstall"):
        _reload(settings)
        data = Path(settings.data_dir)
        if delete_data and len(data.parts) < 3:
            raise system.CommandError(f"refusing to delete {data}")
        yield "Stopping and removing the service"
        service.remove_unit(settings)
        for info in podman.list_versions(settings.image_name):
            if system.call(["podman", "rmi", "-f", info.ref], timeout=120) == 0:
                yield f"Removed image {info.ref}"
        settings.installed_version = ""
        config.save_settings(settings)
        if delete_data and data.exists():
            archive = user.home / f"factorio-final-backup-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
            yield f"Writing final backup of the saves to {archive}"
            with tarfile.open(archive, "w:gz") as tar:
                if settings.saves_dir.exists():
                    tar.add(settings.saves_dir, arcname="saves")
            os.chown(archive, user.uid, user.gid)
            os.chmod(archive, 0o600)
            shutil.rmtree(data)
            yield f"Deleted {data}"
        system.audit(user.name, "uninstall", f"delete_data={delete_data}")
        yield f"Done. The user '{settings.service_user}' was kept."


_TIMER_SERVICE = """[Unit]
Description=Update the factorio server (factoriotui)

[Service]
Type=oneshot
ExecStart={exe} update --if-no-players
"""

_TIMER = """[Unit]
Description=Daily factorio update check (factoriotui)

[Timer]
OnCalendar=*-*-* 04:30:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
"""


def install_auto_update_timer(settings: Settings, enabled: bool) -> None:
    """Optional: daily systemd timer running `factoriotui update --if-no-players`."""
    svc = config.SYSTEMD_DIR / "factoriotui-update.service"
    tmr = config.SYSTEMD_DIR / "factoriotui-update.timer"
    if enabled:
        exe = config.APP_INSTALL_DIR / "bin" / "factoriotui"
        service._atomic_write(svc, _TIMER_SERVICE.format(exe=exe))
        service._atomic_write(tmr, _TIMER)
        service.daemon_reload()
        system.run(["systemctl", "enable", "--now", tmr.name], timeout=60)
    else:
        system.run(["systemctl", "disable", "--now", tmr.name], check=False, timeout=60)
        for p in (svc, tmr):
            p.unlink(missing_ok=True)
        service.daemon_reload()
    settings.auto_update = enabled
    config.save_settings(settings)
