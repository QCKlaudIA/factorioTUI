"""Low-level helpers: running commands, audit logging, cross-session locking.

All external commands (podman, systemctl, useradd, journalctl ...) go through
`call()` / `run()` / `stream()` so we have one place for logging, timeouts and
error handling. `call` is the fire-and-forget variant (README: subprocess.call),
`run` captures output, `stream` yields lines for long running commands.

Locking rule: ``operation_lock`` uses flock on a *separate file description*
per call, so it is NOT re-entrant, not even within one process. Only the
top-level operations (installer.*, TUI actions) take it; helper modules like
service.py, saves.py or podman.py must never take it themselves.
"""

import fcntl
import logging
import os
import shutil
import subprocess
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from . import config

log = logging.getLogger(__name__)


class CommandError(RuntimeError):
    """A command returned a non-zero exit code (or could not be started)."""


class OperationLocked(RuntimeError):
    """Another TUI session currently holds the operation lock."""


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


def _env() -> dict[str, str]:
    # stable, parseable output regardless of the admin's locale
    return {**os.environ, "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}


def _tail(text: str, lines: int = 8) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def call(cmd: list[str], timeout: float | None = None) -> int:
    """Run a command, return its exit code (subprocess.call wrapper).

    Output is discarded: anything printed would corrupt the TUI.
    """
    log.debug("call: %s", cmd)
    try:
        return subprocess.call(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=timeout, env=_env())
    except FileNotFoundError:
        return 127
    except subprocess.TimeoutExpired:
        log.warning("timeout after %ss: %s", timeout, cmd)
        return 124


def run(cmd: list[str], check: bool = True, timeout: float | None = None,
        input_text: str | None = None) -> CommandResult:
    """Run a command and capture its output."""
    log.debug("run: %s", cmd)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              input=input_text, env=_env(),
                              stdin=None if input_text is not None else subprocess.DEVNULL)
    except FileNotFoundError as exc:
        raise CommandError(f"{cmd[0]}: command not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"{cmd[0]} timed out after {timeout}s") from exc
    result = CommandResult(proc.returncode, proc.stdout, proc.stderr)
    if check and proc.returncode != 0:
        detail = _tail(proc.stderr or proc.stdout) or "no output"
        raise CommandError(f"{' '.join(cmd[:3])} failed ({proc.returncode}): {detail}")
    return result


def stream(cmd: list[str]) -> Iterator[str]:
    """Yield output lines of a long-running command (podman build, journalctl -f)."""
    log.debug("stream: %s", cmd)
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                errors="replace", env=_env())
    except FileNotFoundError as exc:
        raise CommandError(f"{cmd[0]}: command not found") from exc
    last: deque[str] = deque(maxlen=12)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            last.append(line)
            yield line
        proc.wait()                      # EOF reached: collect the real exit code
    finally:
        # generator closed early (user cancelled) or finished
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.stdout:
            proc.stdout.close()
    if proc.returncode not in (0, None) and proc.returncode > 0:
        raise CommandError(f"{' '.join(cmd[:3])} failed ({proc.returncode}):\n" + "\n".join(list(last)[-6:]))


def command_exists(name: str) -> bool:
    """True if an executable is on PATH."""
    return shutil.which(name) is not None


def audit(user: str, action: str, detail: str = "") -> None:
    """Append a line to the audit log: timestamp, user, action, detail."""
    clean = lambda s: " ".join(str(s).split())  # noqa: E731  (one line per event)
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {clean(user)} {clean(action)} {clean(detail)}".rstrip() + "\n"
    try:
        path = config.LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
        try:
            os.write(fd, line.encode())      # one write() on O_APPEND is atomic for short lines
        finally:
            os.close(fd)
    except OSError as exc:
        log.error("cannot write audit log: %s", exc)


def read_audit_tail(lines: int = 50) -> list[str]:
    """Return the last N audit entries for the dashboard."""
    try:
        with open(config.LOG_FILE, errors="replace") as fh:
            return [ln.rstrip("\n") for ln in deque(fh, maxlen=lines)]
    except OSError:
        return []


def _read_holder(fd: int) -> str:
    try:
        return os.pread(fd, 200, 0).decode(errors="replace").strip() or "another session"
    except OSError:
        return "another session"


@contextmanager
def operation_lock(user: str, action: str) -> Iterator[None]:
    """Exclusive lock so two SSH users can't e.g. update and restart at once."""
    path = config.LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o660)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationLocked(_read_holder(fd)) from None
        os.ftruncate(fd, 0)
        os.pwrite(fd, " ".join(f"{user} is running {action} (pid {os.getpid()})".split()).encode(), 0)
        try:
            yield
        finally:
            os.ftruncate(fd, 0)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def lock_holder() -> str | None:
    """Return description of who holds the lock, or None if free."""
    try:
        fd = os.open(config.LOCK_FILE, os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _read_holder(fd)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)
