"""World/save management: list, upload, download, select, backup, new map.

Saves live in <data_dir>/saves (mounted as /factorio/saves). Our entrypoint
loads SAVE_NAME, or the newest save when settings.active_save is empty.

Nothing here takes the operation lock (see system.py); the locked + audited
wrappers live in ops.py.
"""

import re
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import config, files, podman, rcon, service, system, users
from .access import InvokingUser
from .config import Settings

_BACKUP_RE = re.compile(r"^(?P<name>.+)-(?P<stamp>\d{8}-\d{6})\.zip$")
PRESETS = ("default", "rich-resources", "marathon", "death-world", "death-world-marathon",
           "rail-world", "ribbon-world", "island")


@dataclass
class SaveInfo:
    name: str          # file stem, e.g. "my_world"
    path: Path
    size: int
    mtime: float
    is_autosave: bool  # _autosaveN.zip
    is_active: bool    # the one the server will load / has loaded


@dataclass
class BackupInfo:
    save_name: str
    path: Path
    size: int
    mtime: float


def list_saves(settings: Settings) -> list[SaveInfo]:
    """All saves, newest first, with active flag."""
    files = []
    for p in settings.saves_dir.glob("*.zip") if settings.saves_dir.is_dir() else []:
        if p.name.endswith(".tmp.zip") or not p.is_file():     # factorio writes temp files while saving
            continue
        st = p.stat()
        files.append((p, st))
    files.sort(key=lambda item: item[1].st_mtime, reverse=True)
    newest = files[0][0].stem if files else ""
    active = settings.active_save or newest
    return [SaveInfo(name=p.stem, path=p, size=st.st_size, mtime=st.st_mtime,
                     is_autosave=p.stem.startswith("_autosave"), is_active=(p.stem == active))
            for p, st in files]


def backup_save(settings: Settings, name: str) -> Path:
    """Copy one save into backup_dir with timestamp."""
    src = settings.saves_dir / f"{name}.zip"
    if not src.is_file() or src.parent != settings.saves_dir:      # also rejects names with "/"
        raise FileNotFoundError(f"no such save: {name}")
    settings.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = settings.backup_dir / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    tmp = dest.with_suffix(".zip.part")
    shutil.copy2(src, tmp)
    tmp.replace(dest)
    prune_backups(settings)
    return dest


def backup_all(settings: Settings) -> list[Path]:
    """Back up all named saves plus the newest autosave (before updates/version changes)."""
    made: list[Path] = []
    seen_autosave = False
    for save in list_saves(settings):                  # newest first
        if save.is_autosave:
            if seen_autosave:
                continue
            seen_autosave = True
        made.append(backup_save(settings, save.name))
    return made


def list_backups(settings: Settings) -> list[BackupInfo]:
    """All backups, newest first."""
    out: list[BackupInfo] = []
    if settings.backup_dir.is_dir():
        for p in settings.backup_dir.glob("*.zip"):
            m = _BACKUP_RE.match(p.name)
            if m:
                st = p.stat()
                out.append(BackupInfo(m["name"], p, st.st_size, st.st_mtime))
    return sorted(out, key=lambda b: b.mtime, reverse=True)


def prune_backups(settings: Settings) -> list[Path]:
    """Keep only settings.keep_backups backups per save name."""
    removed: list[Path] = []
    per_save: dict[str, list[BackupInfo]] = {}
    for b in list_backups(settings):
        per_save.setdefault(b.save_name, []).append(b)
    for items in per_save.values():
        for old in items[settings.keep_backups:]:
            old.path.unlink(missing_ok=True)
            removed.append(old.path)
    return removed


def list_presets() -> list[str]:
    """Map presets offered in the new-map dialog."""
    return list(PRESETS)


def _find(settings: Settings, name: str) -> SaveInfo:
    for save in list_saves(settings):
        if save.name == name:
            return save
    raise FileNotFoundError(f"no such save: {name}")


def _in_use(settings: Settings, save: SaveInfo) -> bool:
    """True if the running server is playing this save right now."""
    return save.is_active and service.is_active(settings)


def set_active_save(settings: Settings, name: str | None) -> bool:
    """Choose which save the server loads; None = always the newest.

    Rewrites the unit; returns True if it changed (a restart is needed to apply it).
    """
    if name is not None:
        if not config.is_valid_save_name(name):
            raise ValueError(f"invalid save name {name!r}")
        _find(settings, name)
    settings.active_save = name or ""
    config.save_settings(settings)
    if not service.quadlet_path(settings).exists():
        return False
    acct = users.get_service_account(settings.service_user)
    return service.install_unit(settings, acct.uid, acct.gid)


def upload_save(settings: Settings, user: InvokingUser, src: Path, make_active: bool = False,
                overwrite: bool = False) -> SaveInfo:
    """Copy a save from the user's home into the server."""
    name = Path(src).stem
    if not config.is_valid_save_name(name):
        raise ValueError(f"the file name {Path(src).name!r} is not usable as a save name "
                         "(letters, digits, space, _ - . only): rename the file first")
    existing = settings.saves_dir / f"{name}.zip"
    if existing.exists() and overwrite and _in_use(settings, _find(settings, name)):
        raise ValueError(f"{name} is being played right now: stop the server before replacing it")
    acct = users.get_service_account(settings.service_user)
    files.copy_into_server(user, src, settings.saves_dir, acct.uid, acct.gid, "save",
                           dest_name=f"{name}.zip", overwrite=overwrite)
    if make_active:
        set_active_save(settings, name)
    return _find(settings, name)


def download_save(settings: Settings, user: InvokingUser, name: str, dest_dir: Path | str | None = None,
                  wait: float = 15.0) -> Path:
    """Copy a save into the user's home (default ~/factorio-saves/); returns the new path."""
    save = _find(settings, name)
    if _in_use(settings, save):
        before = save.path.stat().st_mtime
        try:
            rcon.save_now(settings)                     # make the copy reflect the current game
            deadline = time.monotonic() + wait
            while save.path.stat().st_mtime <= before and time.monotonic() < deadline:
                time.sleep(0.5)
        except (rcon.RconError, OSError):
            pass
    return files.copy_to_home(user, save.path, dest_dir or user.home / "factorio-saves")


def delete_save(settings: Settings, user: InvokingUser, name: str) -> Path:
    """Delete a save after backing it up; returns the backup path."""
    save = _find(settings, name)
    if _in_use(settings, save):
        raise ValueError(f"{name} is being played right now: stop the server first")
    backup = backup_save(settings, name)
    save.path.unlink()
    if settings.active_save == name:
        set_active_save(settings, None)
    return backup


def create_new_save(settings: Settings, user: InvokingUser, name: str,
                    preset: str | None = None) -> Iterator[str]:
    """Generate a new map with a one-off container; yields output lines."""
    if not config.is_valid_save_name(name):
        raise ValueError(f"invalid save name {name!r} (letters, digits, space, _ - . only)")
    if (settings.saves_dir / f"{name}.zip").exists():
        raise FileExistsError(f"{name} already exists")
    if preset and preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}")
    if not settings.installed_version or not podman.image_exists(settings.image_ref):
        raise system.CommandError("install the server first (no image available)")
    acct = users.get_service_account(settings.service_user)
    args = ["--create", f"{config.CONTAINER_DATA_MOUNT}/saves/{name}.zip"]
    if preset:
        args += ["--preset", preset]
    else:                                            # use the admin's map settings if they exist
        for flag, fname in (("--map-gen-settings", "map-gen-settings.json"), ("--map-settings", "map-settings.json")):
            if (settings.config_dir / fname).exists():
                args += [flag, f"{config.CONTAINER_DATA_MOUNT}/config/{fname}"]
    yield f"Generating map '{name}'" + (f" with preset {preset}" if preset else "")
    yield from podman.run_oneoff(settings.image_ref, settings.data_dir, acct.uid, acct.gid, args)
    if not (settings.saves_dir / f"{name}.zip").exists():
        raise system.CommandError("map generation finished but no save was produced")
    yield f"Created {name}.zip"
