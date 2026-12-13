"""Small locked + audited operations shared by the TUI and the CLI.

Each function takes the operation lock (so two SSH sessions can't e.g. stop and
update at the same moment) and writes an audit line. Raises
system.OperationLocked when another session is busy.
"""

import dataclasses
from pathlib import Path
from typing import Any

from collections.abc import Iterator

from . import config, installer, mods, rcon, saves, server_config, service, system, users
from .access import InvokingUser
from .config import Settings


def start_server(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "start"):
        service.start(settings)
        system.audit(user.name, "start")


def stop_server(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "stop"):
        service.stop(settings, save_first=True)
        system.audit(user.name, "stop")


def restart_server(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "restart"):
        service.restart(settings)
        system.audit(user.name, "restart")


def announce(settings: Settings, user: InvokingUser, message: str) -> None:
    message = " ".join(message.split())[:200]
    if not message:
        raise ValueError("empty message")
    rcon.announce(settings, f"[{user.name}] {message}")
    system.audit(user.name, "announce", message)


def backup_saves(settings: Settings, user: InvokingUser) -> list[Path]:
    with system.operation_lock(user.name, "backup"):
        made = saves.backup_all(settings)
        system.audit(user.name, "backup", f"{len(made)} saves")
        return made


# --- saves ---------------------------------------------------------------------

def upload_save(settings: Settings, user: InvokingUser, src: Path, make_active: bool = False,
                overwrite: bool = False) -> saves.SaveInfo:
    with system.operation_lock(user.name, "upload save"):
        info = saves.upload_save(settings, user, src, make_active, overwrite)
        system.audit(user.name, "upload-save", f"{info.name} active={make_active}")
        return info


def download_save(settings: Settings, user: InvokingUser, name: str, dest_dir: Path | str | None = None) -> Path:
    with system.operation_lock(user.name, "download save"):
        path = saves.download_save(settings, user, name, dest_dir)
        system.audit(user.name, "download-save", f"{name} -> {path}")
        return path


def set_active_save(settings: Settings, user: InvokingUser, name: str | None) -> bool:
    """Returns True when the server must be restarted to apply the change."""
    with system.operation_lock(user.name, "set active save"):
        changed = saves.set_active_save(settings, name)
        system.audit(user.name, "active-save", name or "(newest)")
        return changed


def delete_save(settings: Settings, user: InvokingUser, name: str) -> Path:
    with system.operation_lock(user.name, "delete save"):
        backup = saves.delete_save(settings, user, name)
        system.audit(user.name, "delete-save", f"{name} (backup {backup.name})")
        return backup


def new_map(settings: Settings, user: InvokingUser, name: str, preset: str | None = None) -> Iterator[str]:
    with system.operation_lock(user.name, "create map"):
        yield from saves.create_new_save(settings, user, name, preset)
        system.audit(user.name, "new-map", f"{name} preset={preset or '-'}")


# --- mods and DLC ----------------------------------------------------------------

def set_mod_enabled(settings: Settings, user: InvokingUser, name: str, enabled: bool) -> list[str]:
    """Returns dependency problems after the change; the server needs a restart to apply it."""
    with system.operation_lock(user.name, "toggle mod"):
        problems = mods.set_enabled(settings, user, name, enabled)
        system.audit(user.name, "mod-enable" if enabled else "mod-disable", name)
        return problems


def upload_mod(settings: Settings, user: InvokingUser, src: Path, overwrite: bool = False) -> mods.ModInfo:
    with system.operation_lock(user.name, "upload mod"):
        info = mods.upload_mod(settings, user, src, overwrite=overwrite)
        system.audit(user.name, "upload-mod", f"{info.name} {info.version}")
        return info


def remove_mod(settings: Settings, user: InvokingUser, name: str) -> list[Path]:
    with system.operation_lock(user.name, "remove mod"):
        moved = mods.remove_mod(settings, user, name)
        system.audit(user.name, "remove-mod", name)
        return moved


def set_dlc(settings: Settings, user: InvokingUser, states: dict[str, bool]) -> list[str]:
    with system.operation_lock(user.name, "toggle dlc"):
        warnings = mods.set_dlc(settings, user, states)
        system.audit(user.name, "dlc", ",".join(f"{k}={v}" for k, v in sorted(states.items())))
        return warnings


def download_mod(settings: Settings, user: InvokingUser, name: str) -> Iterator[str]:
    with system.operation_lock(user.name, "download mod"):
        yield from mods.portal_download(settings, user, name)
        system.audit(user.name, "portal-download", name)


def update_mods(settings: Settings, user: InvokingUser) -> Iterator[str]:
    with system.operation_lock(user.name, "update mods"):
        yield from mods.update_all(settings, user)
        system.audit(user.name, "update-mods")


# --- settings --------------------------------------------------------------------

TOOL_SETTINGS = ("port", "rcon_port", "base_image", "map_preset", "keep_backups", "keep_images",
                 "mod_portal_username", "mod_portal_token")
_SECRET = {"mod_portal_token"}


def update_tool_settings(settings: Settings, user: InvokingUser, changes: dict[str, Any]) -> list[str]:
    """Change tool settings (ports, base image, portal account ...). Returns notes for the user.

    Re-reads the saved settings first so another session's changes are not overwritten.
    """
    unknown = set(changes) - set(TOOL_SETTINGS)
    if unknown:
        raise ValueError(f"cannot change: {', '.join(sorted(unknown))}")
    with system.operation_lock(user.name, "change settings"):
        installer._reload(settings)
        before = dataclasses.replace(settings)
        for key, value in changes.items():
            setattr(settings, key, value)
        try:
            config.save_settings(settings)
        except ValueError:
            for key in changes:
                setattr(settings, key, getattr(before, key))
            raise
        changed = [k for k in changes if getattr(before, k) != getattr(settings, k)]
        notes: list[str] = []
        if {"port", "rcon_port"} & set(changed) and service.quadlet_path(settings).exists():
            acct = users.get_service_account(settings.service_user)
            service.install_unit(settings, acct.uid, acct.gid)
            notes.append("Ports changed: restart the server to apply them (and open the new UDP port in your firewall).")
        if "base_image" in changed:
            notes.append("The base image changes with the next update (use 'rebuild' on the Server screen).")
        system.audit(user.name, "settings", ",".join(f"{k}=***" if k in _SECRET else f"{k}={getattr(settings, k)}"
                                                     for k in changed) or "no changes")
        return notes


def save_server_settings(settings: Settings, user: InvokingUser, changes: dict[str, Any]) -> list[str]:
    with system.operation_lock(user.name, "server settings"):
        installer._reload(settings)
        warnings = server_config.save_server_settings(settings, changes)
        system.audit(user.name, "server-settings", ",".join(sorted(changes)))
        return warnings


def save_player_list(settings: Settings, user: InvokingUser, kind: str, names: list[str]) -> list[str]:
    with system.operation_lock(user.name, "player list"):
        notes = server_config.save_list(settings, kind, names)
        system.audit(user.name, f"{kind}", ",".join(names))
        return notes


def regenerate_rcon_password(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "rcon password"):
        server_config.set_rcon_password(settings)
        system.audit(user.name, "rcon-password", "regenerated")


def add_tui_user(user: InvokingUser, username: str) -> None:
    with system.operation_lock(user.name, "add tui user"):
        users.add_tui_user(username)
        system.audit(user.name, "tui-access-add", username)


def remove_tui_user(user: InvokingUser, username: str) -> None:
    with system.operation_lock(user.name, "remove tui user"):
        users.remove_tui_user(username, acting_user=user.name)
        system.audit(user.name, "tui-access-remove", username)
