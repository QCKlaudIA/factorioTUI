"""Thin wrapper around the podman CLI (rootful).

Only this module knows podman command-line syntax. We build our own image
from container/Containerfile; the container itself is started/stopped by
systemd (see service.py).

Images are tagged  localhost/factoriotui/factorio:<factorio-version>
so every installed version is its own image -> instant rollback.
"""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import config, system
from .release import Release, parse_version

LABEL_VERSION = "org.factoriotui.factorio-version"
LABEL_MANAGED = "org.factoriotui.managed"
_ARCHES = {"linux64", "linux-arm64"}
_ARCHIVE_ARCHES = {"linux", "linux-arm64"}


@dataclass
class ImageInfo:
    ref: str               # localhost/factoriotui/factorio:2.1.25
    image_id: str
    created: str
    factorio_version: str  # from label org.factoriotui.factorio-version
    size: int


@dataclass
class ContainerInfo:
    name: str
    state: str             # running, exited, ...
    image_ref: str
    started_at: str


def version_tuple(text: str) -> tuple[int, ...]:
    """'5.3.1' / 'podman version 4.9.3-dev' -> (5, 3, 1); () if unparsable."""
    import re
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


def podman_available() -> bool:
    """True if podman is installed and usable."""
    return system.command_exists("podman") and system.call(["podman", "info"], timeout=60) == 0


def podman_version() -> str:
    """Return podman version string (quadlet needs podman >= 4.4)."""
    return system.run(["podman", "version", "--format", "{{.Client.Version}}"], timeout=30).stdout.strip()


def image_ref(image_name: str, version: str) -> str:
    return f"{image_name}:{version}"


def build_context() -> Path:
    """Directory with Containerfile, entrypoint.sh, config.ini."""
    if config.CONTAINER_BUILD_DIR.is_dir():
        return config.CONTAINER_BUILD_DIR
    return Path(__file__).resolve().parent.parent / "container"      # development checkout


def containerfile_for(base_image: str) -> Path:
    """Pick the Containerfile for settings.base_image."""
    names = {"alpine": "Containerfile", "debian": "Containerfile.debian"}
    if base_image not in names:
        raise ValueError(f"unknown base image {base_image!r}")
    return build_context() / names[base_image]


def image_exists(ref: str) -> bool:
    return system.call(["podman", "image", "exists", ref], timeout=30) == 0


def build_image(image_name: str, release: Release, base_image: str = "alpine",
                force: bool = False) -> Iterator[str]:
    """Build the image for a release, yielding build output for the TUI.

    This is the "download factorio server" step: the RUN in the
    Containerfile fetches the archive from factorio.com and checks its sha256.
    """
    parse_version(release.version)                                  # never pass junk to a build arg
    if release.arch not in _ARCHES or release.archive_arch not in _ARCHIVE_ARCHES:
        raise ValueError("unsupported architecture for build")
    ref = image_ref(image_name, release.version)
    if image_exists(ref) and not force:
        yield f"Image {ref} already exists, skipping build"
        return
    containerfile = containerfile_for(base_image)
    yield f"Building {ref} from {containerfile.name} (downloads factorio {release.version} from factorio.com)"
    cmd = ["podman", "build", "--pull=newer",
           "--build-arg", f"FACTORIO_VERSION={release.version}",
           "--build-arg", f"FACTORIO_ARCH={release.arch}",
           "--build-arg", f"ARCHIVE_ARCH={release.archive_arch}",
           "--label", f"org.factoriotui.channel={release.channel}",
           "--tag", ref, "--file", str(containerfile), str(build_context())]
    try:
        yield from system.stream(cmd)
    except system.CommandError as exc:
        hint = ""
        if base_image == "alpine":
            hint = ("\nIf the last step ('factorio --version') failed, gcompat cannot run this release: "
                    "set base_image to 'debian' in the settings and build again.")
        raise system.CommandError(f"{exc}{hint}") from exc
    yield f"Built {ref}"


def _label(data: dict, key: str) -> str:
    labels = data.get("Labels") or (data.get("Config") or {}).get("Labels") or {}
    return labels.get(key, "")


def image_info(ref: str) -> ImageInfo | None:
    """Inspect a local image; None if it doesn't exist."""
    res = system.run(["podman", "image", "inspect", ref, "--format", "json"], check=False, timeout=30)
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)[0]
    except (ValueError, IndexError):
        return None
    return ImageInfo(ref=ref, image_id=str(data.get("Id", ""))[:12], created=str(data.get("Created", "")),
                     factorio_version=_label(data, LABEL_VERSION), size=int(data.get("Size", 0) or 0))


def list_versions(image_name: str) -> list[ImageInfo]:
    """All locally built factorio versions, newest first (for rollback list)."""
    res = system.run(["podman", "images", "--filter", f"label={LABEL_MANAGED}=true", "--format", "json"],
                     check=False, timeout=60)
    if res.returncode != 0:
        return []
    try:
        rows = json.loads(res.stdout or "[]") or []
    except ValueError:
        return []
    found: dict[str, ImageInfo] = {}
    for row in rows:
        for name in row.get("Names") or []:
            if not name.startswith(image_name + ":"):
                continue
            version = name.split(":", 1)[1]
            try:
                parse_version(version)
            except ValueError:
                continue
            found[version] = ImageInfo(ref=name, image_id=str(row.get("Id", ""))[:12],
                                       created=str(row.get("Created", "")), factorio_version=version,
                                       size=int(row.get("Size", 0) or 0))
    return [found[v] for v in sorted(found, key=parse_version, reverse=True)]


def container_info(name: str) -> ContainerInfo | None:
    """Inspect the server container; None if it doesn't exist."""
    res = system.run(["podman", "container", "inspect", name, "--format", "json"], check=False, timeout=30)
    if res.returncode != 0:
        return None
    try:
        d = json.loads(res.stdout)[0]
    except (ValueError, IndexError):
        return None
    state = d.get("State") or {}
    return ContainerInfo(name=name, state=state.get("Status", "unknown"),
                         image_ref=d.get("ImageName", ""), started_at=state.get("StartedAt", ""))


def run_oneoff(ref: str, data_dir: Path, uid: int, gid: int, args: list[str]) -> Iterator[str]:
    """Run a throw-away container on the data volume (e.g. create a new map)."""
    yield from system.stream(
        ["podman", "run", "--rm", "--user", f"{uid}:{gid}",
         "-v", f"{data_dir}:{config.CONTAINER_DATA_MOUNT}:Z",
         "--entrypoint", "/opt/factorio/bin/x64/factorio", ref,
         "--config", "/opt/factorio/config/config.ini", *args])


def read_file_from_image(ref: str, path: str) -> str:
    """Return a text file from the image (e.g. server-settings.example.json)."""
    return system.run(["podman", "run", "--rm", "--entrypoint", "cat", ref, path], timeout=120).stdout


def logs(name: str, tail: int = 200) -> list[str]:
    """Return recent container log lines."""
    res = system.run(["podman", "logs", "--tail", str(int(tail)), name], check=False, timeout=30)
    return (res.stdout + res.stderr).splitlines()


def prune_old_images(image_name: str, keep: int, in_use: str) -> list[str]:
    """Remove old factorio versions beyond `keep` (total, including the one in use)."""
    others = [i for i in list_versions(image_name) if i.ref != in_use and i.factorio_version != in_use]
    removed: list[str] = []
    for info in others[max(keep - 1, 0):]:
        if system.call(["podman", "rmi", info.ref], timeout=60) == 0:
            removed.append(info.ref)
    system.call(["podman", "image", "prune", "-f"], timeout=60)       # dangling build layers
    return removed
