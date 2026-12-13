"""Factorio release information straight from factorio.com.

Steam's default branch ("public", no beta selected) is the *stable* release.
Experimental releases are an opt-in Steam beta. So channel "stable" here
gives the same version a normal Steam player has after auto-update.
The game requires client and server versions to match exactly.

API used:
    https://factorio.com/api/latest-releases
      -> {"stable": {"headless": "2.1.25", ...}, "experimental": {...}}
    https://factorio.com/download/sha256sums/
      -> "<sha256>  factorio-headless_linux_2.1.25.tar.xz" per line
"""

import json
import platform
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import config

CHANNELS = config.CHANNELS
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\Z")
_SUM_RE = re.compile(r"^([0-9a-f]{64})\s+(\S+)\s*\Z")
_CACHE_TTL = 600.0
_cache: dict[str, tuple[float, Any]] = {}


class ReleaseError(RuntimeError):
    """factorio.com could not be reached or returned something unexpected."""


@dataclass
class Release:
    version: str        # "2.1.25"
    channel: str        # "stable" | "experimental" | "pinned"
    arch: str           # "linux64" | "linux-arm64" (download URL part)
    archive_arch: str   # "linux" | "linux-arm64" (part of the archive file name)
    archive_name: str   # factorio-headless_linux_2.1.25.tar.xz
    sha256: str         # "" if not (yet) listed


def _http_get(url: str, timeout: float = 15.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "factoriotui"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ReleaseError(f"cannot reach {url}: {exc}") from exc


def _cached(key: str, fetch: Callable[[], Any]) -> Any:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        return hit[1]
    value = fetch()
    _cache[key] = (time.monotonic(), value)
    return value


def clear_cache() -> None:
    _cache.clear()


def parse_version(v: str) -> tuple[int, int, int]:
    """'2.1.25' -> (2, 1, 25); raises ValueError on anything else.

    Strict on purpose: the value ends up in build arguments and file names.
    """
    m = _VERSION_RE.match(v or "")
    if not m:
        raise ValueError(f"not a factorio version: {v!r}")
    return int(m[1]), int(m[2]), int(m[3])


def host_arch() -> tuple[str, str]:
    """Return (download_arch, archive_arch) for this machine."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "linux64", "linux"
    if machine in ("aarch64", "arm64"):
        return "linux-arm64", "linux-arm64"
    raise ReleaseError(f"unsupported CPU architecture {machine!r} (factorio has x86_64 and arm64 builds)")


def fetch_latest(channel: str = "stable") -> str:
    """Latest headless version for a channel."""
    if channel not in CHANNELS:
        raise ValueError(f"unknown channel {channel!r}")

    def fetch() -> dict:
        try:
            return json.loads(_http_get(config.FACTORIO_LATEST_RELEASES_URL))
        except ValueError as exc:
            raise ReleaseError("latest-releases returned invalid JSON") from exc

    data = _cached("latest", fetch)
    try:
        version = data[channel]["headless"]
        parse_version(version)
    except (KeyError, TypeError, ValueError) as exc:
        raise ReleaseError(f"no headless version for channel {channel!r} in API answer") from exc
    return version


def fetch_checksums() -> dict[str, str]:
    """Map archive file name -> sha256 from the official list."""
    def fetch() -> dict[str, str]:
        sums: dict[str, str] = {}
        for line in _http_get(config.FACTORIO_SHA256SUMS_URL, timeout=30).splitlines():
            m = _SUM_RE.match(line.strip())
            if m:
                sums[m[2]] = m[1]
        return sums

    return _cached("sums", fetch)


def resolve(channel: str = "stable", pinned: str = "") -> Release:
    """Decide which version to run: pinned version wins, else channel latest."""
    if pinned:
        parse_version(pinned)
    version = pinned or fetch_latest(channel)
    arch, archive_arch = host_arch()
    name = f"factorio-headless_{archive_arch}_{version}.tar.xz"
    try:
        sha = fetch_checksums().get(name, "")
    except ReleaseError:
        sha = ""        # the build verifies again; this is only for display
    return Release(version=version, channel="pinned" if pinned else channel,
                   arch=arch, archive_arch=archive_arch, archive_name=name, sha256=sha)


def is_newer(candidate: str, current: str) -> bool:
    """True if candidate is a higher version than current ('' = nothing installed)."""
    if not current:
        return bool(candidate)
    return parse_version(candidate) > parse_version(current)


def is_downgrade(target: str, current: str) -> bool:
    """Saves made by newer versions can't be loaded by older ones -> warn."""
    return bool(current) and parse_version(target) < parse_version(current)
