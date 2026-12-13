"""Entry point: `python -m factoriotui` and the /usr/local/bin/factoriotui launcher.

    factoriotui                 start the TUI
    factoriotui status          one-shot status (scripts / cron)
    factoriotui start|stop|restart
    factoriotui install         headless install
    factoriotui update [--if-no-players] [--rebuild]
    factoriotui backup          back up all saves
    factoriotui set-token       save the factorio.com mod portal token (hidden prompt, paste works)
"""

import argparse
import getpass
import logging
import sys
from collections.abc import Callable, Iterator

from . import __version__, access, config, installer, ops, rcon, release, service, system
from .access import InvokingUser
from .config import Settings

EX_TEMPFAIL = 75


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="factoriotui", description="Manage a containerised Factorio server.")
    p.add_argument("--version", action="version", version=f"factoriotui {__version__}")
    sub = p.add_subparsers(dest="command", metavar="command")
    sub.add_parser("status", help="show service and version status")
    sub.add_parser("start", help="start the server")
    sub.add_parser("stop", help="save and stop the server")
    sub.add_parser("restart", help="save, stop and start the server")
    sub.add_parser("install", help="install the server (build image, create unit)")
    up = sub.add_parser("update", help="update to the newest version of the configured channel")
    up.add_argument("--if-no-players", action="store_true", help="skip the restart while players are online")
    up.add_argument("--rebuild", action="store_true", help="rebuild the current version (fresh base image)")
    sub.add_parser("backup", help="back up all saves")
    tk = sub.add_parser("set-token", help="save the factorio.com mod portal token (prompts, input hidden)")
    tk.add_argument("--username", help="also set the factorio.com username")
    return p


def _setup_logging() -> None:
    """Log to a file, never to the terminal (it would corrupt the TUI)."""
    handler: logging.Handler
    try:
        config.APP_LOG_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        handler = logging.FileHandler(config.APP_LOG_FILE)
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def _print_lines(lines: Iterator[str]) -> None:
    for line in lines:
        print(line, flush=True)


def _cmd_status(settings: Settings, user: InvokingUser, args) -> None:
    st = service.status(settings)
    print(f"service   : {st.active_state}/{st.sub_state}" + (f" since {st.since}" if st.since and st.running else ""))
    vi = installer.version_info(settings)
    print(f"installed : {vi.installed or '-'}")
    print(f"target    : {vi.target or 'unknown (factorio.com unreachable)'}"
          f" ({settings.pinned_version and 'pinned' or settings.release_channel})")
    print(f"update    : {'available' if vi.update_available else 'up to date'}")
    if st.running:
        players = rcon.online_players(settings)
        print(f"players   : {', '.join(players) if players else 'none'}")
    holder = system.lock_holder()
    if holder:
        print(f"busy      : {holder}")


def _cmd_start(settings: Settings, user: InvokingUser, args) -> None:
    ops.start_server(settings, user)


def _cmd_stop(settings: Settings, user: InvokingUser, args) -> None:
    ops.stop_server(settings, user)


def _cmd_restart(settings: Settings, user: InvokingUser, args) -> None:
    ops.restart_server(settings, user)


def _cmd_install(settings: Settings, user: InvokingUser, args) -> None:
    _print_lines(installer.install(settings, user))


def _cmd_update(settings: Settings, user: InvokingUser, args) -> None:
    _print_lines(installer.update(settings, user, force_rebuild=args.rebuild,
                                  only_if_no_players=args.if_no_players))


def _cmd_backup(settings: Settings, user: InvokingUser, args) -> None:
    for path in ops.backup_saves(settings, user):
        print(path)


def _cmd_set_token(settings: Settings, user: InvokingUser, args) -> None:
    """Token entry outside the TUI: a plain terminal prompt accepts pasting, input is not echoed."""
    if sys.stdin.isatty():
        token = getpass.getpass("factorio.com token (hidden, paste it here): ").strip()
    else:
        token = sys.stdin.readline().strip()
    if not token:
        raise ValueError("no token entered")
    changes = {"mod_portal_token": token}
    if args.username:
        changes["mod_portal_username"] = args.username.strip()
    ops.update_tool_settings(settings, user, changes)
    print("Token saved.")


COMMANDS: dict[str, Callable] = {
    "status": _cmd_status, "start": _cmd_start, "stop": _cmd_stop, "restart": _cmd_restart,
    "install": _cmd_install, "update": _cmd_update, "backup": _cmd_backup, "set-token": _cmd_set_token,
}


def main(argv: list[str] | None = None) -> int:
    """Parse args, enforce access, then start TUI or run a CLI subcommand."""
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _build_parser().parse_args(argv)
    access.ensure_privileges(argv)                       # exits or re-execs via sudo unless root
    _setup_logging()
    settings = config.load_settings()
    user = access.get_invoking_user()

    if args.command is None:
        from .tui.app import main as tui_main            # imported late: textual is only needed here
        tui_main(settings, user)
        return 0
    try:
        COMMANDS[args.command](settings, user, args)
    except system.OperationLocked as exc:
        print(f"busy: {exc}", file=sys.stderr)
        return EX_TEMPFAIL
    except (system.CommandError, release.ReleaseError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
