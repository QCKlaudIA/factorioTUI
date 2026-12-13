"""Edit factorio's own JSON config files in <data_dir>/config.

server-settings.json (name, description, password, visibility, max players,
autosave interval ...), server-adminlist.json, server-whitelist.json,
server-banlist.json. Our entrypoint copies factorio's example files on first
start; until then we start from built-in defaults.

Changes to server-settings.json take effect on the next server start; the
player lists are also applied live over RCON when the server is running.
Nothing here takes the operation lock (see ops.py for the locked wrappers).
"""

import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any

from . import rcon, service, users
from .config import Settings

# Fields shown in the settings form; everything else is preserved untouched.
EDITABLE_SERVER_SETTINGS = (
    "name", "description", "tags", "max_players", "game_password",
    "visibility", "require_user_verification", "autosave_interval",
    "autosave_slots", "afk_autokick_interval", "auto_pause",
)

DEFAULTS: dict[str, Any] = {
    "name": "Factorio server", "description": "", "tags": [], "max_players": 0, "game_password": "",
    "visibility": {"public": False, "lan": True}, "require_user_verification": True,
    "autosave_interval": 10, "autosave_slots": 5, "afk_autokick_interval": 0, "auto_pause": True,
}

LIST_KINDS = ("adminlist", "whitelist", "banlist")
_PLAYER_RE = re.compile(r"^[A-Za-z0-9_.-][A-Za-z0-9_. -]{0,59}\Z")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")      # newline/tab stay allowed in descriptions


class ConfigError(ValueError):
    """The submitted value is invalid; the message is meant for the user."""


def _path(settings: Settings, filename: str) -> Path:
    return settings.config_dir / filename


def _atomic_write(settings: Settings, filename: str, text: str, mode: int) -> None:
    acct = users.get_service_account(settings.service_user)
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=settings.config_dir, prefix=f".{filename}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chown(tmp, acct.uid, acct.gid)
        os.chmod(tmp, mode)
        os.replace(tmp, _path(settings, filename))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_json(settings: Settings, filename: str, data: Any, mode: int = 0o640) -> None:
    _atomic_write(settings, filename, json.dumps(data, indent=2) + "\n", mode)


# --- server-settings.json ----------------------------------------------------------

def load_server_settings(settings: Settings) -> dict[str, Any]:
    """server-settings.json merged over the defaults (keys we do not edit are kept)."""
    try:
        data = json.loads(_path(settings, "server-settings.json").read_text())
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError):
        data = {}
    merged = {**DEFAULTS, **data}
    vis = merged.get("visibility")
    merged["visibility"] = {"public": False, "lan": True, **(vis if isinstance(vis, dict) else {})}
    return merged


def _text(value: Any, field: str, limit: int, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{field} must be text")
    if len(value) > limit:
        raise ConfigError(f"{field} is too long (max {limit} characters)")
    if _CONTROL_RE.search(value) or (not multiline and ("\n" in value or "\r" in value)):
        raise ConfigError(f"{field} contains control characters")
    return value


def _int(value: Any, field: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{field} must be a whole number")
    if not isinstance(value, int):
        try:
            value = int(str(value).strip())
        except ValueError:
            raise ConfigError(f"{field} must be a whole number") from None
    if not low <= value <= high:
        raise ConfigError(f"{field} must be between {low} and {high}")
    return value


def _bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{field} must be on or off")
    return value


def validate_server_settings(new: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise the editable fields; unknown keys are rejected."""
    unknown = set(new) - set(EDITABLE_SERVER_SETTINGS)
    if unknown:
        raise ConfigError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    for key, value in new.items():
        if key == "name":
            out[key] = _text(value, "name", 100)
            if not out[key].strip():
                raise ConfigError("name must not be empty")
        elif key == "description":
            out[key] = _text(value, "description", 1000, multiline=True)
        elif key == "game_password":
            out[key] = _text(value, "game_password", 100)
        elif key == "tags":
            raw = value.split(",") if isinstance(value, str) else value
            if not isinstance(raw, list):
                raise ConfigError("tags must be a list")
            out[key] = [_text(str(t).strip(), "tag", 30) for t in raw if str(t).strip()][:20]
        elif key == "max_players":
            out[key] = _int(value, "max_players", 0, 65535)
        elif key == "autosave_interval":
            out[key] = _int(value, "autosave_interval", 1, 1440)
        elif key == "autosave_slots":
            out[key] = _int(value, "autosave_slots", 1, 100)
        elif key == "afk_autokick_interval":
            out[key] = _int(value, "afk_autokick_interval", 0, 1440)
        elif key in ("require_user_verification", "auto_pause"):
            out[key] = _bool(value, key)
        elif key == "visibility":
            if not isinstance(value, dict) or set(value) - {"public", "lan"}:
                raise ConfigError("visibility must have only public and lan")
            out[key] = {"public": _bool(value.get("public", False), "visibility.public"),
                        "lan": _bool(value.get("lan", True), "visibility.lan")}
    return out


def save_server_settings(settings: Settings, changes: dict[str, Any]) -> list[str]:
    """Validate and atomically write server-settings.json; returns warnings.

    Listing on the public server browser needs the factorio.com account, which
    is copied from the tool settings into the file (and removed again when the
    server is no longer public). Takes effect on the next server start.
    """
    clean = validate_server_settings(changes)
    data = load_server_settings(settings)
    data.update(clean)
    warnings: list[str] = []
    if data["visibility"]["public"]:
        if not (settings.mod_portal_username and settings.mod_portal_token):
            raise ConfigError("a public server needs your factorio.com username and token (Container settings)")
        data["username"], data["token"] = settings.mod_portal_username, settings.mod_portal_token
        if not data["require_user_verification"]:
            warnings.append("Public server without user verification: anyone can use any player name.")
        if not data["game_password"]:
            warnings.append("Public server without a game password.")
    else:
        data.pop("username", None)
        data.pop("token", None)
    _atomic_json(settings, "server-settings.json", data, mode=0o640)
    warnings.append("Restart the server to apply these settings.")
    return warnings


# --- player lists ------------------------------------------------------------------------

def _check_list_kind(kind: str) -> str:
    if kind not in LIST_KINDS:
        raise ConfigError(f"unknown list {kind!r}")
    return kind


def load_list(settings: Settings, kind: str) -> list[str]:
    """Admin / whitelist / banlist as sorted player names (ban reasons are dropped here)."""
    _check_list_kind(kind)
    try:
        data = json.loads(_path(settings, f"server-{kind}.json").read_text())
    except (OSError, ValueError):
        return []
    names = set()
    for entry in data if isinstance(data, list) else []:
        name = entry.get("username") if isinstance(entry, dict) else entry
        if isinstance(name, str) and name:
            names.add(name)
    return sorted(names, key=str.lower)


def _read_ban_reasons(settings: Settings) -> dict[str, str]:
    try:
        data = json.loads(_path(settings, "server-banlist.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, list):
        return {}
    return {e["username"]: str(e.get("reason", "")) for e in data
            if isinstance(e, dict) and isinstance(e.get("username"), str)}


def check_player_name(name: str) -> str:
    name = name.strip()
    if not _PLAYER_RE.match(name):
        raise ConfigError(f"not a valid player name: {name!r}")
    return name


def save_list(settings: Settings, kind: str, names: list[str]) -> list[str]:
    """Write a player list and apply the difference live if the server runs. Returns notes."""
    _check_list_kind(kind)
    clean = sorted({check_player_name(n) for n in names}, key=str.lower)
    old = set(load_list(settings, kind))
    if kind == "banlist":
        reasons = _read_ban_reasons(settings)
        payload: list[Any] = [{"username": n, "reason": reasons[n]} if reasons.get(n) else n for n in clean]
    else:
        payload = clean
    _atomic_json(settings, f"server-{kind}.json", payload)
    added, removed = sorted(set(clean) - old), sorted(old - set(clean))
    if not (added or removed):
        return []
    try:
        running = service.is_active(settings)
    except Exception:
        running = False
    if not running:
        return ["The server is stopped; the change applies at the next start."]
    add_cmd, remove_cmd = {"adminlist": ("/promote {}", "/demote {}"),
                           "whitelist": ("/whitelist add {}", "/whitelist remove {}"),
                           "banlist": ("/ban {}", "/unban {}")}[kind]
    failures = []
    for group, template in ((added, add_cmd), (removed, remove_cmd)):
        for name in group:
            try:
                rcon.send(settings, template.format(name))
            except (rcon.RconError, OSError):
                failures.append(name)
    if failures:
        return [f"Could not apply live for: {', '.join(failures)} (the file is updated; restart to apply)"]
    return ["Applied to the running server."]


# --- rcon password --------------------------------------------------------------------------

def read_rcon_password(settings: Settings) -> str:
    return rcon.read_password(settings.config_dir)


def set_rcon_password(settings: Settings, password: str | None = None) -> str:
    """Set (or generate) the rcon password; the container reads it on start, so a restart is needed."""
    if password is None:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
        password = "".join(secrets.choice(alphabet) for _ in range(32))
    if not re.match(r"^[A-Za-z0-9]{12,64}\Z", password):
        raise ConfigError("the rcon password must be 12-64 letters and digits")
    _atomic_write(settings, "rconpw", password, 0o600)
    return password
