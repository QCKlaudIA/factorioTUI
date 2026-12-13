"""Host user/group management.

The factorio server runs inside the container as the uid:gid of a dedicated
host system user `factorio` (quadlet `User=`), so files in /opt/factorio are
owned by a real, named account and the game never runs as root.
"""

import grp
import pwd
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import config, system

_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")


@dataclass
class ServiceAccount:
    name: str
    uid: int
    gid: int


def _check_name(name: str) -> None:
    if not _NAME_RE.match(name):
        raise ValueError(f"invalid user name {name!r}")


def service_user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def get_service_account(name: str) -> ServiceAccount:
    """Return uid/gid of the service user (for quadlet User=)."""
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        raise system.CommandError(f"service user {name!r} does not exist (run install first)") from None
    return ServiceAccount(name=name, uid=pw.pw_uid, gid=pw.pw_gid)


def create_service_user(name: str, data_dir: Path | str) -> ServiceAccount:
    """Create the system user that owns server data (idempotent)."""
    _check_name(name)
    if service_user_exists(name):
        return get_service_account(name)
    nologin = shutil.which("nologin") or "/usr/sbin/nologin"
    system.run(["useradd", "--system", "--user-group", "--home-dir", str(data_dir),
                "--no-create-home", "--shell", nologin, name])
    return get_service_account(name)


def access_group_exists() -> bool:
    try:
        grp.getgrnam(config.ACCESS_GROUP)
        return True
    except KeyError:
        return False


def ensure_access_group() -> None:
    """Create the factoriotui group if it is missing."""
    if not access_group_exists():
        system.run(["groupadd", "--system", config.ACCESS_GROUP])


def list_tui_users() -> list[str]:
    """Members of the factoriotui group (shown in settings screen)."""
    try:
        g = grp.getgrnam(config.ACCESS_GROUP)
    except KeyError:
        return []
    members = set(g.gr_mem)
    members.update(p.pw_name for p in pwd.getpwall() if p.pw_gid == g.gr_gid)
    return sorted(members)


def add_tui_user(username: str) -> None:
    """Grant a host user access to the TUI (they must log in again)."""
    _check_name(username)
    if not service_user_exists(username):
        raise system.CommandError(f"user {username!r} does not exist")
    ensure_access_group()
    system.run(["usermod", "-aG", config.ACCESS_GROUP, username])


def remove_tui_user(username: str, acting_user: str = "") -> None:
    """Revoke a host user's access to the TUI."""
    _check_name(username)
    if username == acting_user:
        raise system.CommandError("you cannot remove your own access")
    system.run(["gpasswd", "-d", username, config.ACCESS_GROUP])
