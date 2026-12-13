"""Access control and privilege handling.

Model:
- Every SSH user runs their own `factoriotui` process.
- /usr/local/bin/factoriotui is a launcher; ensure_privileges() checks group
  membership and re-executes the app through sudo (a sudoers drop-in written
  by install.sh lets %factoriotui run exactly that launcher as root without a
  password; sudo/wheel admins use their normal sudo rights).
- Inside the app we always know the *real* user via SUDO_USER, which is used
  for the audit log and for browsing / writing files in that user's home.
"""

import grp
import os
import pwd
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config


@dataclass(frozen=True)
class InvokingUser:
    """The human behind this TUI session (not root)."""

    name: str
    uid: int
    gid: int
    home: Path


def _groups_of(username: str) -> set[str]:
    """All group names of a user (supplementary + primary)."""
    try:
        primary = pwd.getpwnam(username).pw_gid
    except KeyError:
        return set()
    names = {g.gr_name for g in grp.getgrall() if username in g.gr_mem}
    try:
        names.add(grp.getgrgid(primary).gr_name)
    except KeyError:
        pass
    return names


def user_is_allowed(username: str) -> bool:
    """True if the user is in ACCESS_GROUP or one of ADMIN_GROUPS."""
    if username == "root":
        return True
    return bool(_groups_of(username) & {config.ACCESS_GROUP, *config.ADMIN_GROUPS})


def is_root() -> bool:
    return os.geteuid() == 0


def _real_username() -> str:
    """Name of the human running us.

    SUDO_USER is only trusted when we really are root (sudo sets it; an
    unprivileged user could fake the variable but then we ignore it).
    """
    if is_root() and os.environ.get("SUDO_USER"):
        return os.environ["SUDO_USER"]
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        raise PermissionError(f"uid {os.getuid()} has no passwd entry") from None


def get_invoking_user() -> InvokingUser:
    """Resolve who started the TUI, even when running as root via sudo."""
    name = _real_username()
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        raise PermissionError(f"unknown user {name!r}") from None
    return InvokingUser(name=name, uid=pw.pw_uid, gid=pw.pw_gid, home=Path(pw.pw_dir))


def _entrypoint() -> list[str]:
    launcher = config.APP_INSTALL_DIR / "bin" / "factoriotui"
    if launcher.exists():
        return [str(launcher)]
    return [sys.executable, "-m", "factoriotui"]       # development checkout


def ensure_privileges(argv: list[str]) -> None:
    """Gatekeeper called first thing in main().

    Exits with a friendly message if the user is not allowed, or re-execs
    via sudo if we are not root yet. Returns only when running as root.
    """
    name = _real_username()
    if not user_is_allowed(name):
        print(f"factoriotui: user '{name}' is not allowed.\n"
              f"Ask an admin to add you to the '{config.ACCESS_GROUP}' group "
              f"(usermod -aG {config.ACCESS_GROUP} {name}) and log in again.",
              file=sys.stderr)
        sys.exit(1)
    if is_root():
        return
    cmd = ["sudo"]
    # group members have a NOPASSWD rule: fail loudly instead of prompting if it is missing
    if config.ACCESS_GROUP in _groups_of(name):
        cmd.append("-n")
    cmd += ["--", *_entrypoint(), *argv]
    try:
        os.execvp("sudo", cmd)
    except OSError as exc:
        print(f"factoriotui: cannot run sudo: {exc}", file=sys.stderr)
        sys.exit(1)
