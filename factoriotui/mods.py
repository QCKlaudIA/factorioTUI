"""Mod and DLC management.

- Mods are zip files in <data_dir>/mods plus mods/mod-list.json (enabled flags).
- DLC (space-age, quality, elevated-rails) ship inside the headless server
  since 2.0 and are enabled/disabled like mods, via entries in mod-list.json.
- Mods can come from the user's home (upload) or the official mod portal
  (needs factorio.com username + token).

Nothing here takes the operation lock (see system.py); the locked + audited
wrappers live in ops.py.

Unverified assumptions: which mod `factorio_version` values a 2.1 server accepts
(we take the newest release whose factorio_version is not newer than the
server and has the same major version), and that a DLC missing from
mod-list.json is enabled.
"""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import config, files, users
from .access import InvokingUser
from .config import Settings

BASE_MOD = "base"
DLC_REQUIRES = {"space-age": ("quality", "elevated-rails")}
_BUILTIN = (BASE_MOD, *config.BUILTIN_DLC_MODS)

_MOD_NAME_RE = re.compile(r"^[A-Za-z0-9_ -]{1,100}\Z")
_DEP_RE = re.compile(r"^(?P<prefix>!|\?|\(\?\)|~)?\s*(?P<name>[^<>=!?~()\s][^<>=]*?)\s*"
                     r"(?:(?P<op><=|>=|<|>|=)\s*(?P<ver>\d+(?:\.\d+){0,2}))?\Z")

MAX_MOD_SIZE = 1 << 30            # 1 GiB; the biggest portal mods are a few hundred MB
CACHE_TTL = 24 * 3600
HTTP_TIMEOUT = 20.0


class ModError(Exception):
    """Something the user can act on (missing credentials, no compatible release, ...)."""


@dataclass
class ModInfo:
    name: str
    version: str
    title: str
    enabled: bool
    path: Path | None                  # None for built-in (base / DLC)
    builtin: bool = False
    superseded: bool = False           # an older zip of a mod where a newer one is installed
    latest_version: str = ""           # from portal, "" if unknown
    factorio_version: str = ""         # info.json factorio_version
    dependencies: list[str] = field(default_factory=list)


@dataclass
class PortalResult:
    name: str
    title: str
    owner: str
    summary: str
    downloads: int
    latest_version: str


# --- helpers ---------------------------------------------------------------------

def _vt(v: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return (0,)


def _cmp(a: str, b: str) -> int:
    """Compare dotted versions; missing parts count as 0."""
    x, y = list(_vt(a)), list(_vt(b))
    n = max(len(x), len(y), 3)
    x += [0] * (n - len(x))
    y += [0] * (n - len(y))
    return (x > y) - (x < y)


def _check_mod_name(name: str) -> str:
    if not _MOD_NAME_RE.match(name or "") or name in _BUILTIN:
        raise ModError(f"not a valid mod name: {name!r}")
    return name


def _read_zip_info(path: Path) -> dict | None:
    """info.json of a mod zip, or None if it is not a readable mod."""
    try:
        with zipfile.ZipFile(path) as zf:
            tops = {n.split("/", 1)[0] for n in zf.namelist()}
            if len(tops) != 1:
                return None
            member = zf.getinfo(f"{tops.pop()}/info.json")
            if member.file_size > 1 << 20:
                return None
            data = json.loads(zf.read(member))
            return data if isinstance(data, dict) and "name" in data and "version" in data else None
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        return None


def _mod_list_path(settings: Settings) -> Path:
    return settings.mods_dir / "mod-list.json"


def _read_raw_mod_list(settings: Settings) -> list[dict]:
    try:
        data = json.loads(_mod_list_path(settings).read_text())
        entries = data["mods"]
        return [e for e in entries if isinstance(e, dict) and isinstance(e.get("name"), str)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _account(settings: Settings) -> users.ServiceAccount:
    return users.get_service_account(settings.service_user)


def _move_to_backup(settings: Settings, path: Path) -> Path:
    target = settings.backup_dir / "mods"
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = target / f"{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    shutil.move(str(path), dest)
    return dest


# --- local mods ------------------------------------------------------------------

def read_mod_list(settings: Settings) -> dict[str, bool]:
    """Parse mods/mod-list.json -> {name: enabled}. A missing file means only base is enabled."""
    entries = _read_raw_mod_list(settings)
    if not entries:
        return {BASE_MOD: True}
    result = {e["name"]: bool(e.get("enabled", True)) for e in entries}
    result.setdefault(BASE_MOD, True)
    return result


def write_mod_list(settings: Settings, enabled: dict[str, bool]) -> None:
    """Write mod-list.json atomically, owned by the factorio uid/gid.

    Keeps the order and any extra keys of existing entries; base is always enabled.
    """
    enabled = dict(enabled)
    enabled[BASE_MOD] = True
    acct = _account(settings)
    out: list[dict] = []
    seen: set[str] = set()
    for entry in _read_raw_mod_list(settings):
        name = entry["name"]
        if name in seen or name not in enabled:
            continue
        seen.add(name)
        out.append({**entry, "enabled": enabled[name]})
    for name, value in enabled.items():
        if name not in seen:
            out.append({"name": name, "enabled": value})
    settings.mods_dir.mkdir(parents=True, exist_ok=True)
    path = _mod_list_path(settings)
    fd, tmp = tempfile.mkstemp(dir=settings.mods_dir, prefix=".mod-list.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump({"mods": out}, fh, indent=2)
            fh.write("\n")
        os.chown(tmp, acct.uid, acct.gid)
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _installed_zips(settings: Settings) -> list[tuple[Path, dict]]:
    found = []
    if settings.mods_dir.is_dir():
        for p in sorted(settings.mods_dir.glob("*.zip")):
            if p.is_file() and not p.is_symlink() and (info := _read_zip_info(p)):
                found.append((p, info))
    return found


def list_mods(settings: Settings) -> list[ModInfo]:
    """Built-ins first, then installed mods sorted by name; older duplicates flagged."""
    flags = read_mod_list(settings)
    base_version = settings.installed_version
    result = [ModInfo(BASE_MOD, base_version, "Base game", True, None, builtin=True)]
    for dlc in config.BUILTIN_DLC_MODS:
        result.append(ModInfo(dlc, base_version, dlc.replace("-", " ").title() + " (DLC)",
                              flags.get(dlc, True), None, builtin=True))
    mods: list[ModInfo] = []
    for path, info in _installed_zips(settings):
        name = str(info["name"])
        if name in _BUILTIN:
            continue
        deps = info.get("dependencies")
        mods.append(ModInfo(name, str(info["version"]), str(info.get("title") or name),
                            flags.get(name, True), path,
                            factorio_version=str(info.get("factorio_version", "")),
                            dependencies=[str(d) for d in deps] if isinstance(deps, list) else []))
    newest: dict[str, str] = {}
    for m in mods:
        if m.name not in newest or _cmp(m.version, newest[m.name]) > 0:
            newest[m.name] = m.version
    for m in mods:
        m.superseded = _cmp(m.version, newest[m.name]) < 0
    mods.sort(key=lambda m: (m.name.lower(), _vt(m.version)))
    return result + mods


def parse_dependency(text: str) -> tuple[str, str, str, str] | None:
    """'? foo >= 1.2' -> ('?', 'foo', '>=', '1.2'); prefix '' means required. None if unparsable."""
    m = _DEP_RE.match(text.strip())
    if not m:
        return None
    return m["prefix"] or "", m["name"].strip(), m["op"] or "", m["ver"] or ""


def _version_ok(have: str, op: str, want: str) -> bool:
    if not op:
        return True
    c = _cmp(have, want)
    return {"<": c < 0, "<=": c <= 0, "=": c == 0, ">=": c >= 0, ">": c > 0}[op]


def check_dependencies(settings: Settings) -> list[str]:
    """Human-readable problems among the enabled mods (empty list = fine)."""
    mods = list_mods(settings)
    enabled: dict[str, str] = {m.name: m.version for m in mods if m.enabled and not m.superseded}
    problems: list[str] = []
    if "space-age" in enabled:
        for need in DLC_REQUIRES["space-age"]:
            if need not in enabled:
                problems.append(f"space-age needs the {need} DLC to be enabled")
    for m in mods:
        if m.builtin or not m.enabled or m.superseded:
            continue
        for raw in m.dependencies:
            parsed = parse_dependency(raw)
            if not parsed:
                continue
            prefix, name, op, ver = parsed
            have = enabled.get(name)
            if prefix == "!":
                if have is not None and _version_ok(have, op, ver):
                    problems.append(f"{m.name} is incompatible with {name}, which is enabled")
            elif prefix == "":
                if have is None:
                    problems.append(f"{m.name} needs {name}, which is missing or disabled")
                elif not _version_ok(have, op, ver):
                    problems.append(f"{m.name} needs {name} {op} {ver} (have {have})")
            elif prefix in ("?", "(?)") and have is not None and not _version_ok(have, op, ver):
                problems.append(f"{m.name} optionally uses {name} {op} {ver} (have {have})")
    return problems


def set_enabled(settings: Settings, user: InvokingUser, name: str, enabled: bool) -> list[str]:
    """Enable/disable a mod (restart required). Returns dependency problems afterwards."""
    if name == BASE_MOD:
        raise ModError("the base game cannot be disabled")
    if name in config.BUILTIN_DLC_MODS:
        set_dlc(settings, user, {name: enabled})
        return check_dependencies(settings)
    _check_mod_name(name)
    if not any(m.name == name for m in list_mods(settings)):
        raise ModError(f"mod {name} is not installed")
    flags = read_mod_list(settings)
    flags[name] = enabled
    write_mod_list(settings, flags)
    return check_dependencies(settings)


def upload_mod(settings: Settings, user: InvokingUser, src: Path, enabled: bool = True,
               overwrite: bool = False) -> ModInfo:
    """Install a mod zip from the user's home as <name>_<version>.zip."""
    acct = _account(settings)
    settings.mods_dir.mkdir(parents=True, exist_ok=True)
    try:
        dest, info = files.copy_into_server(user, src, settings.mods_dir, acct.uid, acct.gid, "mod",
                                            dest_name=lambda i: f"{i}.zip", overwrite=overwrite)
    except ValueError as exc:
        raise ModError(str(exc)) from exc
    name = info.rsplit("_", 1)[0]
    if name in _BUILTIN:
        dest.unlink()
        raise ModError(f"{name} is built into the game and cannot be uploaded")
    flags = read_mod_list(settings)
    flags.setdefault(name, enabled)
    write_mod_list(settings, flags)
    return next(m for m in list_mods(settings) if m.path == dest)


def remove_mod(settings: Settings, user: InvokingUser, name: str) -> list[Path]:
    """Move all versions of a mod to backups/mods and drop it from mod-list.json."""
    _check_mod_name(name)
    zips = [p for p, info in _installed_zips(settings) if info["name"] == name]
    if not zips:
        raise ModError(f"mod {name} is not installed")
    moved = [_move_to_backup(settings, p) for p in zips]
    flags = read_mod_list(settings)
    flags.pop(name, None)
    write_mod_list(settings, flags)
    return moved


# --- DLC ---------------------------------------------------------------------------

def dlc_state(settings: Settings) -> dict[str, bool]:
    """DLC enabled state; a DLC missing from mod-list.json counts as enabled."""
    flags = read_mod_list(settings)
    return {d: flags.get(d, True) for d in config.BUILTIN_DLC_MODS}


def set_dlc(settings: Settings, user: InvokingUser, states: dict[str, bool]) -> list[str]:
    """Toggle DLC in mod-list.json; restart needed. Returns warnings.

    space-age requires quality + elevated-rails, so enabling it enables both.
    Disabling a DLC a save used can break the save; players without the DLC
    cannot join a server that has it enabled.
    """
    unknown = set(states) - set(config.BUILTIN_DLC_MODS)
    if unknown:
        raise ModError(f"not a DLC: {', '.join(sorted(unknown))}")
    current = dlc_state(settings)
    new = {**current, **states}
    warnings: list[str] = []
    if new["space-age"]:
        for need in DLC_REQUIRES["space-age"]:
            if not new[need]:
                if states.get(need) is False:
                    raise ModError(f"space-age needs {need}; disable space-age first")
                new[need] = True
                warnings.append(f"{need} was enabled too, space-age needs it")
    for dlc, value in new.items():
        if current[dlc] and not value:
            warnings.append(f"{dlc} disabled: a save that used it may no longer load")
        if value and not current[dlc]:
            warnings.append(f"{dlc} enabled: players need the DLC to join")
    flags = read_mod_list(settings)
    flags.update(new)
    write_mod_list(settings, flags)
    return warnings


# --- mod portal --------------------------------------------------------------------

def _http(url: str, timeout: float = HTTP_TIMEOUT):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "factoriotui"}), timeout=timeout)


def _get_json(url: str) -> dict:
    try:
        with _http(url) as resp:
            return json.loads(resp.read(64 << 20))
    except urllib.error.HTTPError as exc:
        raise ModError(f"the mod portal answered {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ModError(f"cannot reach the mod portal: {exc}") from None


def _major_minor(version: str) -> str:
    return ".".join(version.split(".")[:2])


def _load_portal_list(settings: Settings) -> list[dict]:
    """Full portal list for our factorio version, cached for a day."""
    ver = _major_minor(settings.installed_version) if settings.installed_version else ""
    cache = config.MOD_CACHE_FILE
    try:
        data = json.loads(cache.read_text())
        if data.get("version") == ver and time.time() - data["fetched"] < CACHE_TTL:
            return data["results"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    query = {"page_size": "max", "hide_deprecated": "true", "sort": "name"}
    if ver:
        query["version"] = ver
    raw = _get_json(f"{config.FACTORIO_MOD_PORTAL_API}?{urllib.parse.urlencode(query)}")
    results = []
    for r in raw.get("results", []):
        if not isinstance(r, dict) or not _MOD_NAME_RE.match(str(r.get("name", ""))):
            continue
        results.append({"name": r["name"], "title": str(r.get("title", "")), "owner": str(r.get("owner", "")),
                        "summary": str(r.get("summary", "")), "downloads": int(r.get("downloads_count") or 0),
                        "latest": str((r.get("latest_release") or {}).get("version", ""))})
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"fetched": time.time(), "version": ver, "results": results}))
        os.replace(tmp, cache)
    except OSError:
        pass                                  # the cache is only an optimisation
    return results


def portal_search(settings: Settings, query: str, page: int = 1, page_size: int = 50) -> list[PortalResult]:
    """Search the portal by name/title/summary (the API has no text search; the list is filtered locally)."""
    words = query.lower().split()
    hits = [r for r in _load_portal_list(settings)
            if all(w in f"{r['name']} {r['title']} {r['summary']}".lower() for w in words)]
    hits.sort(key=lambda r: r["downloads"], reverse=True)
    start = max(page - 1, 0) * page_size
    return [PortalResult(r["name"], r["title"], r["owner"], r["summary"], r["downloads"], r["latest"])
            for r in hits[start:start + page_size]]


def portal_mod_details(name: str) -> dict:
    """GET /api/mods/<name>/full -> releases (with dependencies in info_json)."""
    _check_mod_name(name)
    return _get_json(f"{config.FACTORIO_MOD_PORTAL_API}/{urllib.parse.quote(name)}/full")


def pick_release(details: dict, factorio_version: str) -> dict:
    """Newest release for this server: same major version, factorio_version not newer than ours."""
    ours = _vt(_major_minor(factorio_version)) if factorio_version else None
    best = None
    for rel in details.get("releases", []):
        try:
            fv = _vt(str((rel.get("info_json") or {}).get("factorio_version", "")) or "0")
            _ = rel["version"], rel["download_url"]
        except (AttributeError, KeyError):
            continue
        if ours and (fv[0] != ours[0] or fv > ours):
            continue
        key = (fv, _vt(str(rel["version"])))
        if best is None or key > best[0]:
            best = (key, rel)
    if best is None:
        raise ModError(f"{details.get('name', 'this mod')} has no release for Factorio {factorio_version or '?'}")
    return best[1]


def _download_release(settings: Settings, name: str, rel: dict) -> Path:
    """Download one release into mods/ (verified by sha1 and zip validation). Never logs the token."""
    if not settings.mod_portal_username or not settings.mod_portal_token:
        raise ModError("set your factorio.com username and token in Settings before downloading mods")
    path = str(rel["download_url"])
    if not path.startswith("/download/"):
        raise ModError("unexpected download location from the mod portal")
    query = urllib.parse.urlencode({"username": settings.mod_portal_username, "token": settings.mod_portal_token})
    url = f"{config.FACTORIO_MOD_PORTAL_BASE}{path}?{query}"
    acct = _account(settings)
    settings.mods_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=settings.mods_dir, prefix=".download-", suffix=".part")
    try:
        sha = hashlib.sha1()
        size = 0
        try:
            with _http(url, timeout=60) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_MOD_SIZE:
                        raise ModError("the download is unreasonably large, aborted")
                    sha.update(chunk)
                    out.write(chunk)
        except urllib.error.HTTPError as exc:
            hint = " (check username and token)" if exc.code in (401, 403) else ""
            raise ModError(f"download of {name} failed: HTTP {exc.code}{hint}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModError(f"download of {name} failed: {type(exc).__name__}") from None
        expected = str(rel.get("sha1", "")).lower()
        if expected and sha.hexdigest() != expected:
            raise ModError(f"checksum mismatch for {name}, file discarded")
        try:
            info = files.validate_factorio_zip(tmp, "mod")
        except ValueError as exc:
            raise ModError(f"{name}: {exc}") from None
        if info != f"{name}_{rel['version']}":
            raise ModError(f"downloaded file is {info}, expected {name}_{rel['version']}")
        os.chown(tmp, acct.uid, acct.gid)
        os.chmod(tmp, 0o640)
        dest = settings.mods_dir / f"{info}.zip"
        os.replace(tmp, dest)
        return dest
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def portal_download(settings: Settings, user: InvokingUser, name: str,
                    with_dependencies: bool = True, _seen: set[str] | None = None) -> Iterator[str]:
    """Download a mod (and its required dependencies) from the portal; yields progress lines."""
    _check_mod_name(name)
    seen = _seen if _seen is not None else set()
    if name in seen:
        return
    seen.add(name)
    if len(seen) > 50:
        raise ModError("too many dependencies, giving up")
    yield f"Looking up {name} ..."
    details = portal_mod_details(name)
    rel = pick_release(details, settings.installed_version)
    installed = {m.name: m for m in list_mods(settings) if not m.superseded}
    if name in installed and _cmp(installed[name].version, str(rel["version"])) >= 0:
        yield f"{name} {installed[name].version} is already up to date"
    else:
        yield f"Downloading {name} {rel['version']} ..."
        _download_release(settings, name, rel)
        flags = read_mod_list(settings)
        flags.setdefault(name, True)
        write_mod_list(settings, flags)
        yield f"Installed {name} {rel['version']}"
    if with_dependencies:
        for raw in (rel.get("info_json") or {}).get("dependencies") or []:
            parsed = parse_dependency(str(raw))
            if not parsed or parsed[0] != "" or parsed[1] in _BUILTIN or not _MOD_NAME_RE.match(parsed[1]):
                continue
            have = installed.get(parsed[1])
            if have and _version_ok(have.version, parsed[2], parsed[3]):
                continue
            yield f"{name} requires {parsed[1]}"
            yield from portal_download(settings, user, parsed[1], True, seen)


def check_updates(settings: Settings) -> list[ModInfo]:
    """Installed mods with a newer compatible release on the portal (latest_version filled in)."""
    updates = []
    for m in (m for m in list_mods(settings) if not m.builtin and not m.superseded):
        try:
            rel = pick_release(portal_mod_details(m.name), settings.installed_version)
        except ModError:
            continue                          # not on the portal (local mod) or no compatible release
        if _cmp(str(rel["version"]), m.version) > 0:
            m.latest_version = str(rel["version"])
            updates.append(m)
    return updates


def update_all(settings: Settings, user: InvokingUser) -> Iterator[str]:
    """Download all available mod updates; the old zips move to backups/mods."""
    updates = check_updates(settings)
    if not updates:
        yield "All mods are up to date"
        return
    for m in updates:
        yield f"Updating {m.name} {m.version} -> {m.latest_version}"
        yield from portal_download(settings, user, m.name, with_dependencies=True)
        if m.path and m.path.exists():
            _move_to_backup(settings, m.path)
    yield f"Updated {len(updates)} mod(s)"
