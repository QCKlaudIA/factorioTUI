"""Safe file access in the invoking user's home directory.

The app runs as root, so every path that comes from the UI must be checked
to stay inside the user's home (no ../ or symlink tricks into /etc/shadow),
and files we write there must be owned by the user, not root.

Two layers of defence:
  1. paths are resolved and permission-checked *as the user* (mode bits and
     groups; POSIX ACLs are not evaluated),
  2. files are opened with O_NOFOLLOW and the resulting descriptor is checked
     again (/proc/self/fd), so swapping a directory for a symlink between the
     check and the open does not help an attacker.
Writing into the user's home is done relative to a verified directory
descriptor (dir_fd) for the same reason.
"""

import errno
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from .access import InvokingUser

MAX_FILE_SIZE = 4 * 1024**3             # refuse to copy anything bigger than 4 GiB
_DEST_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. -]{0,120}\.zip\Z")
_MOD_NAME_RE = re.compile(r"^[A-Za-z0-9_ -]{1,100}\Z")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+\Z")


@dataclass
class FileEntry:
    path: Path
    is_dir: bool
    size: int
    mtime: float


# --- permission checks as the user -----------------------------------------

def _mode_allows(st: os.stat_result, user: InvokingUser, want: int) -> bool:
    """Would `user` be granted `want` (4=r, 2=w, 1=x, combinable) by the mode bits of st?"""
    if st.st_uid == user.uid:
        bits = (st.st_mode >> 6) & 7
    elif st.st_gid in set(os.getgrouplist(user.name, user.gid)):
        bits = (st.st_mode >> 3) & 7
    else:
        bits = st.st_mode & 7
    return bits & want == want


def _home(user: InvokingUser) -> Path:
    return Path(os.path.realpath(user.home))


def resolve_in_home(user: InvokingUser, path: Path | str) -> Path:
    """Resolve a path (symlinks followed) and make sure it is inside the user's home."""
    p = Path(path)
    if not p.is_absolute():
        p = user.home / p
    resolved = Path(os.path.realpath(p))
    home = _home(user)
    if resolved != home and home not in resolved.parents:
        raise PermissionError("path is outside your home directory")
    return resolved


def _can_traverse(user: InvokingUser, resolved: Path) -> bool:
    """The user needs x on every directory from home down to the parent of `resolved`."""
    home = _home(user)
    chain = [home]
    for part in resolved.relative_to(home).parent.parts:
        chain.append(chain[-1] / part)
    try:
        return all(_mode_allows(os.stat(d), user, 1) for d in chain)
    except OSError:
        return False


def user_can_read(user: InvokingUser, path: Path | str) -> bool:
    """Check read permission *as the user*, not as root."""
    try:
        resolved = resolve_in_home(user, path)
        st = os.stat(resolved)
    except (OSError, PermissionError):
        return False
    want = 5 if stat.S_ISDIR(st.st_mode) else 4
    return _can_traverse(user, resolved) and _mode_allows(st, user, want)


def list_dir(user: InvokingUser, path: Path | str, suffixes: tuple[str, ...] = (),
             show_hidden: bool = False) -> list[FileEntry]:
    """List a directory for the file picker: dirs first, files filtered by suffix."""
    resolved = resolve_in_home(user, path)
    if not resolved.is_dir():
        raise NotADirectoryError(str(resolved))
    if not user_can_read(user, resolved):
        raise PermissionError("you cannot read this directory")
    wanted = tuple(s.lower() for s in suffixes)
    entries: list[FileEntry] = []
    with os.scandir(resolved) as it:
        for e in it:
            if e.name.startswith(".") and not show_hidden:
                continue
            try:
                target = resolve_in_home(user, e.path)         # symlinks leaving the home are hidden
                st = os.stat(target)
            except (OSError, PermissionError):
                continue
            if stat.S_ISDIR(st.st_mode):
                entries.append(FileEntry(target, True, 0, st.st_mtime))
            elif stat.S_ISREG(st.st_mode) and (not wanted or e.name.lower().endswith(wanted)):
                entries.append(FileEntry(target, False, st.st_size, st.st_mtime))
    entries.sort(key=lambda x: (not x.is_dir, x.path.name.casefold()))
    return entries


def _verify_fd_in_home(fd: int, user: InvokingUser) -> None:
    try:
        real = Path(os.path.realpath(f"/proc/self/fd/{fd}"))
    except OSError as exc:
        raise PermissionError("cannot verify the file location") from exc
    home = _home(user)
    if home not in real.parents:
        raise PermissionError("path is outside your home directory")


def open_user_file(user: InvokingUser, path: Path | str, max_size: int = MAX_FILE_SIZE) -> int:
    """Open a regular file of the user for reading and return the descriptor.

    Raises PermissionError if the user could not read it themselves.
    """
    resolved = resolve_in_home(user, path)
    if not _can_traverse(user, resolved):
        raise PermissionError("you cannot access this path")
    # O_NONBLOCK: a FIFO in the home directory must not hang the whole TUI
    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{resolved.name} is not a regular file")
        if not _mode_allows(st, user, 4):
            raise PermissionError(f"you are not allowed to read {resolved.name}")
        _verify_fd_in_home(fd, user)
        if st.st_size > max_size:
            raise ValueError(f"{resolved.name} is too large ({st.st_size // 1024**2} MiB)")
        return fd
    except BaseException:
        os.close(fd)
        raise


# --- factorio zip validation -------------------------------------------------

def validate_factorio_zip(src: Path | str | IO[bytes], kind: str) -> str:
    """Sanity-check a mod or save zip; return 'name_version' (mod) or the folder name (save)."""
    if kind not in ("mod", "save"):
        raise ValueError(f"unknown kind {kind!r}")
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("not a valid zip file") from exc
    with zf:
        names = zf.namelist()
        if not names:
            raise ValueError("the zip file is empty")
        for n in names:
            if n.startswith("/") or "\\" in n or ".." in n.split("/"):
                raise ValueError(f"unsafe path inside the zip: {n!r}")      # zip-slip, even though we never extract
        tops = {n.split("/", 1)[0] for n in names}
        if len(tops) != 1:
            raise ValueError("a factorio zip must contain exactly one top-level folder")
        top = tops.pop()
        if kind == "save":
            if not any(n.startswith(f"{top}/level.dat") or n == f"{top}/level-init.dat" for n in names):
                raise ValueError("this does not look like a factorio save (no level.dat)")
            return top
        try:
            info_member = zf.getinfo(f"{top}/info.json")
            if info_member.file_size > 1 << 20:
                raise ValueError("info.json is unreasonably large")
            info = json.loads(zf.read(info_member))
            name, version = str(info["name"]), str(info["version"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("not a factorio mod (missing or invalid info.json)") from exc
        if not _MOD_NAME_RE.match(name) or not _VERSION_RE.match(version):
            raise ValueError(f"unsupported mod name or version: {name!r} {version!r}")
        return f"{name}_{version}"


# --- copying -------------------------------------------------------------------

def _check_dest_name(name: str) -> str:
    if not _DEST_NAME_RE.match(name) or ".." in name:
        raise ValueError(f"unsupported file name {name!r} (letters, digits, space, _ - . and .zip only)")
    return name


def copy_into_server(user: InvokingUser, src: Path | str, dest_dir: Path, uid: int, gid: int,
                     kind: str, dest_name: str | Callable[[str], str] | None = None,
                     overwrite: bool = False) -> tuple[Path, str]:
    """Copy a validated zip from the user's home into a server dir (mods/ or saves/).

    `dest_name` is a fixed name, or a function of the validation result
    (e.g. mods use 'name_version.zip'). Returns (destination path, validation result).
    """
    fd = open_user_file(user, src)
    with os.fdopen(fd, "rb") as fh:
        info = validate_factorio_zip(fh, kind)
        name = dest_name(info) if callable(dest_name) else (dest_name or os.path.basename(str(src)))
        dest = Path(dest_dir) / _check_dest_name(name)
        if os.path.lexists(dest) and not overwrite:
            raise FileExistsError(f"{name} already exists")
        fh.seek(0)
        tmp_fd, tmp = tempfile.mkstemp(dir=dest_dir, prefix=".upload-", suffix=".part")
        try:
            with os.fdopen(tmp_fd, "wb") as out:
                shutil.copyfileobj(fh, out, 1 << 20)
            os.chown(tmp, uid, gid)
            os.chmod(tmp, 0o640)
            os.replace(tmp, dest)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return dest, info


def _open_home_dir(user: InvokingUser, dest_dir: Path | str, create: bool) -> tuple[int, Path]:
    """Open a directory inside the home component by component, refusing symlinks.

    Returns (directory fd, display path). Missing directories are created and
    given to the user. The user must have write access to the final directory.
    """
    p = Path(os.path.normpath(Path(dest_dir) if Path(dest_dir).is_absolute() else user.home / dest_dir))
    rel = None
    for base in (user.home, _home(user)):
        try:
            rel = p.relative_to(base)
            break
        except ValueError:
            continue
    if rel is None:
        raise PermissionError("destination is outside your home directory")
    dirfd = os.open(_home(user), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        for part in rel.parts:
            try:
                nfd = os.open(part, flags, dir_fd=dirfd)
            except FileNotFoundError:
                if not create:
                    raise
                if not _mode_allows(os.fstat(dirfd), user, 3):
                    raise PermissionError("you cannot create folders here") from None
                os.mkdir(part, 0o755, dir_fd=dirfd)
                os.chown(part, user.uid, user.gid, dir_fd=dirfd, follow_symlinks=False)
                nfd = os.open(part, flags, dir_fd=dirfd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError("symbolic links are not allowed in the destination path") from None
                raise
            os.close(dirfd)
            dirfd = nfd
        if not _mode_allows(os.fstat(dirfd), user, 3):
            raise PermissionError("you cannot write to this folder")
        if rel.parts:
            _verify_fd_in_home(dirfd, user)
    except BaseException:
        os.close(dirfd)
        raise
    return dirfd, user.home / rel


def _unique_name(dirfd: int, name: str) -> str:
    def taken(n: str) -> bool:
        try:
            os.stat(n, dir_fd=dirfd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    if not taken(name):
        return name
    stem, dot, ext = name.rpartition(".")
    stem, ext = (stem, dot + ext) if dot else (name, "")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = f"{stem}-{stamp}{ext}"
    n = 1
    while taken(candidate):
        n += 1
        candidate = f"{stem}-{stamp}-{n}{ext}"
    return candidate


def _unlink_quiet(name: str, dirfd: int) -> None:
    try:
        os.unlink(name, dir_fd=dirfd)
    except OSError:
        pass


def copy_to_home(user: InvokingUser, src: Path, dest_dir: Path | str, dest_name: str | None = None) -> Path:
    """Copy a server file (save) into the user's home, owned by the user. Never overwrites."""
    name = os.path.basename(dest_name or str(src))
    if name in ("", ".", "..") or "\0" in name:
        raise ValueError("invalid file name")
    dirfd, shown = _open_home_dir(user, dest_dir, create=True)
    try:
        final = _unique_name(dirfd, name)
        out_fd = os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o644, dir_fd=dirfd)
        try:
            os.fchown(out_fd, user.uid, user.gid)
            out = os.fdopen(out_fd, "wb")             # from here on `out` owns the descriptor
        except BaseException:
            os.close(out_fd)
            _unlink_quiet(final, dirfd)
            raise
        try:
            with out, open(src, "rb") as fh:
                shutil.copyfileobj(fh, out, 1 << 20)
        except BaseException:
            _unlink_quiet(final, dirfd)
            raise
    finally:
        os.close(dirfd)
    return shown / final
