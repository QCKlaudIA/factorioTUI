"""Central configuration: paths, constants and the persisted tool settings.

Everything that is a "magic path" lives here so the rest of the code never
hard-codes locations. Settings that admins may change are stored as JSON in
/etc/factoriotui/config.json (stdlib only, no extra dependency).

Other modules must read paths as ``config.LOG_FILE`` (attribute access, not
``from .config import LOG_FILE``) so tests can redirect them.

Architecture reminder:
    factoriotui (host, runs as root via sudo)  ->  podman (rootful)
        -> our own image localhost/factoriotui/factorio:<version>, built from
           container/Containerfile; the build downloads the headless server
           from factorio.com (stable channel = Steam default) and checks sha256
        -> host dir  /opt/factorio  mounted at  /factorio  in the container
           (config/, mods/, saves/ live there)
        -> container is managed by systemd through a Quadlet unit
           /etc/containers/systemd/factorio.container  ->  factorio.service
"""

import dataclasses
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# --- fixed locations of the tool itself ------------------------------------
APP_NAME = "factoriotui"
APP_INSTALL_DIR = Path("/opt/factorioTUI")            # where install.sh puts this repo
CONFIG_FILE = Path("/etc/factoriotui/config.json")    # persisted Settings
LOG_FILE = Path("/var/log/factoriotui/audit.log")     # who did what, when
APP_LOG_FILE = Path("/var/log/factoriotui/app.log")   # debug log of the tool itself
LOCK_FILE = Path("/run/factoriotui/operation.lock")   # one mutating op at a time
MOD_CACHE_FILE = Path("/var/cache/factoriotui/mods.json")  # mod portal list cache (public data)
ACCESS_GROUP = "factoriotui"                          # group allowed to use the tool
ADMIN_GROUPS = ("sudo", "wheel")                      # also allowed

# --- container / systemd ---------------------------------------------------
DEFAULT_IMAGE_NAME = "localhost/factoriotui/factorio"   # built locally, tag = version
CONTAINER_BUILD_DIR = APP_INSTALL_DIR / "container"    # Containerfile + entrypoint
QUADLET_DIR = Path("/etc/containers/systemd")         # rootful quadlet location
SYSTEMD_DIR = Path("/etc/systemd/system")             # for the auto-update timer
CONTAINER_DATA_MOUNT = "/factorio"                    # mount point inside the image
CONTAINER_GAME_PORT = 34197                           # fixed ports inside the container
CONTAINER_RCON_PORT = 27015

# --- factorio web endpoints ------------------------------------------------
FACTORIO_LATEST_RELEASES_URL = "https://factorio.com/api/latest-releases"
FACTORIO_SHA256SUMS_URL = "https://factorio.com/download/sha256sums/"
FACTORIO_DOWNLOAD_URL = "https://factorio.com/get-download/{version}/headless/{arch}"
FACTORIO_MOD_PORTAL_API = "https://mods.factorio.com/api/mods"
FACTORIO_MOD_PORTAL_BASE = "https://mods.factorio.com"

CHANNELS = ("stable", "experimental")
BASE_IMAGES = ("alpine", "debian")

# DLC "mods" shipped inside the server since 2.0 (toggled in mods/mod-list.json)
BUILTIN_DLC_MODS = ("space-age", "quality", "elevated-rails")

# names that end up in file paths, unit files and command lines
_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+\Z")
_SAVE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. -]{0,99}\Z")


@dataclass
class Settings:
    """Admin-editable settings, persisted to CONFIG_FILE."""

    data_dir: Path = Path("/opt/factorio")          # host dir mounted to /factorio
    service_user: str = "factorio"                  # owns data_dir; container runs as its uid:gid
    service_name: str = "factorio"                  # quadlet -> factorio.service
    image_name: str = DEFAULT_IMAGE_NAME
    base_image: str = "alpine"                      # "alpine" (Containerfile) | "debian" (Containerfile.debian)
    release_channel: str = "stable"                 # "stable" (= Steam default) | "experimental"
    pinned_version: str = ""                        # e.g. "2.1.25"; "" = follow channel
    installed_version: str = ""                     # version of the image the unit runs
    auto_update: bool = False                       # optional timer: build+restart when stable moves
    port: int = 34197                               # UDP game port published on host
    rcon_port: int = 27015                          # TCP, published on 127.0.0.1 only
    active_save: str = ""                           # entrypoint SAVE_NAME; "" = newest save
    map_preset: str = ""                            # used when a new map is generated
    mod_portal_username: str = ""                   # for mod portal downloads (mods.py)
    mod_portal_token: str = ""                      # stored in CONFIG_FILE (0600)
    keep_backups: int = 5                           # backups of saves before updates
    keep_images: int = 2                            # old factorio versions kept for rollback

    @property
    def image_ref(self) -> str:
        return f"{self.image_name}:{self.installed_version}"

    @property
    def unit_name(self) -> str:
        return f"{self.service_name}.service"

    @property
    def saves_dir(self) -> Path:
        return self.data_dir / "saves"

    @property
    def mods_dir(self) -> Path:
        return self.data_dir / "mods"

    @property
    def config_dir(self) -> Path:
        return self.data_dir / "config"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"


def validate_settings(s: Settings) -> list[str]:
    """Return a list of problems (empty = valid).

    These values end up in unit files, paths and command lines, so they are
    checked strictly instead of being escaped.
    """
    problems: list[str] = []
    if not _NAME_RE.match(s.service_user):
        problems.append(f"service_user {s.service_user!r} is not a valid unix user name")
    if not _NAME_RE.match(s.service_name):
        problems.append(f"service_name {s.service_name!r} must match [a-z0-9_-], max 32 chars")
    if not Path(s.data_dir).is_absolute() or str(s.data_dir) in ("/", "/etc", "/usr", "/var", "/home"):
        problems.append(f"data_dir {str(s.data_dir)!r} must be a dedicated absolute directory")
    if s.release_channel not in CHANNELS:
        problems.append(f"release_channel must be one of {CHANNELS}")
    if s.base_image not in BASE_IMAGES:
        problems.append(f"base_image must be one of {BASE_IMAGES}")
    if s.pinned_version and not _VERSION_RE.match(s.pinned_version):
        problems.append("pinned_version must look like 2.1.25")
    if s.installed_version and not _VERSION_RE.match(s.installed_version):
        problems.append("installed_version must look like 2.1.25")
    for name in ("port", "rcon_port"):
        v = getattr(s, name)
        if not isinstance(v, int) or not 1 <= v <= 65535:
            problems.append(f"{name} must be 1-65535")
    if s.port == s.rcon_port:
        problems.append("port and rcon_port must differ")
    if s.active_save and not _SAVE_NAME_RE.match(s.active_save):
        problems.append("active_save contains unsupported characters")
    if not re.match(r"^[a-z0-9./:_-]+\Z", s.image_name):
        problems.append("image_name contains unsupported characters")
    for name in ("mod_portal_username", "mod_portal_token"):
        if not re.match(r"^[A-Za-z0-9_.-]{0,100}\Z", getattr(s, name)):
            problems.append(f"{name} contains unsupported characters")
    if s.keep_backups < 1 or s.keep_images < 1:
        problems.append("keep_backups and keep_images must be >= 1")
    return problems


def is_valid_save_name(name: str) -> bool:
    return bool(_SAVE_NAME_RE.match(name)) and not name.endswith(".zip")


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from JSON, falling back to defaults."""
    path = Path(path) if path else CONFIG_FILE
    defaults = Settings()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return defaults
    except (OSError, ValueError) as exc:
        log.error("cannot read %s (%s); using defaults", path, exc)
        return defaults
    if not isinstance(raw, dict):
        log.error("%s does not contain a JSON object; using defaults", path)
        return defaults

    known = {f.name: f for f in dataclasses.fields(Settings)}
    values: dict = {}
    for key, value in raw.items():
        if key not in known:
            log.warning("ignoring unknown setting %r in %s", key, path)
            continue
        default = getattr(defaults, key)
        if isinstance(default, Path):
            if isinstance(value, str):
                values[key] = Path(value)
            continue
        # bool is a subclass of int: don't let True pass as a port number
        if isinstance(default, bool) != isinstance(value, bool) or not isinstance(value, type(default)):
            log.warning("ignoring setting %r with wrong type in %s", key, path)
            continue
        values[key] = value
    return Settings(**values)


def save_settings(settings: Settings, path: Path | None = None) -> None:
    """Persist settings atomically with restrictive permissions."""
    problems = validate_settings(settings)
    if problems:
        raise ValueError("; ".join(problems))
    path = Path(path) if path else CONFIG_FILE
    data = {k: (str(v) if isinstance(v, Path) else v)
            for k, v in dataclasses.asdict(settings).items()}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)                       # holds the mod portal token
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
