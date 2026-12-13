"""Minimal Source-RCON client to talk to the running factorio server.

Used for: saving before stop/update, announcing to players, listing online
players, and a small "console" screen in the TUI. RCON is published on
127.0.0.1 only; the password lives in <data_dir>/config/rconpw (created by
the container entrypoint on first start).
"""

import socket
import struct
from pathlib import Path

from .config import Settings

SERVERDATA_RESPONSE_VALUE = 0
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_AUTH = 3
_MAX_PACKET = 1 << 20


class RconError(RuntimeError):
    pass


def read_password(config_dir: Path) -> str:
    """Read the rcon password the container generated."""
    try:
        return (Path(config_dir) / "rconpw").read_text().strip()
    except OSError as exc:
        raise RconError(f"cannot read rcon password: {exc}") from exc


def _pack(req_id: int, ptype: int, body: str) -> bytes:
    payload = struct.pack("<ii", req_id, ptype) + body.encode("utf-8") + b"\x00\x00"
    return struct.pack("<i", len(payload)) + payload


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise RconError("connection closed by server")
        buf += chunk
    return bytes(buf)


def _read_packet(sock: socket.socket) -> tuple[int, int, str]:
    (size,) = struct.unpack("<i", _recv_exact(sock, 4))
    if not 10 <= size <= _MAX_PACKET:
        raise RconError(f"invalid rcon packet size {size}")
    data = _recv_exact(sock, size)
    req_id, ptype = struct.unpack("<ii", data[:8])
    return req_id, ptype, data[8:-2].decode("utf-8", errors="replace")


class RconClient:
    """Context-managed RCON connection."""

    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0):
        self.host, self.port, self.password, self.timeout = host, port, password, timeout
        self._sock: socket.socket | None = None
        self._next_id = 1

    def connect(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), self.timeout)
            self._sock.settimeout(self.timeout)
            self._sock.sendall(_pack(1, SERVERDATA_AUTH, self.password))
            while True:                                  # skip empty RESPONSE_VALUE some servers send first
                req_id, ptype, _ = _read_packet(self._sock)
                if ptype == SERVERDATA_AUTH_RESPONSE:
                    break
        except (OSError, RconError) as exc:
            self.close()
            raise RconError(f"rcon connect failed: {exc}") from exc
        if req_id == -1:
            self.close()
            raise RconError("rcon authentication failed (wrong password)")

    def command(self, cmd: str) -> str:
        """Send a console command and return the response text."""
        if self._sock is None:
            raise RconError("not connected")
        cmd = " ".join(cmd.splitlines()).strip()        # one command per packet, no injected newlines
        self._next_id += 1
        rid = self._next_id
        try:
            self._sock.sendall(_pack(rid, SERVERDATA_EXECCOMMAND, cmd))
            while True:
                req_id, ptype, body = _read_packet(self._sock)
                if req_id == rid and ptype == SERVERDATA_RESPONSE_VALUE:
                    return body
        except OSError as exc:
            raise RconError(f"rcon command failed: {exc}") from exc

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "RconClient":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def send(settings: Settings, cmd: str) -> str:
    """Convenience: open connection with settings, send one command."""
    with RconClient("127.0.0.1", settings.rcon_port, read_password(settings.config_dir)) as c:
        return c.command(cmd)


def online_players(settings: Settings) -> list[str]:
    """Names of players currently online; [] if the server is not reachable."""
    try:
        text = send(settings, "/players online")
    except (RconError, OSError):
        return []
    names = []
    for line in text.splitlines()[1:]:          # first line is "Online players (N):"
        line = line.strip()
        if line.endswith("(online)"):
            line = line[: -len("(online)")].strip()
        if line:
            names.append(line)
    return names


def save_now(settings: Settings) -> None:
    send(settings, "/server-save")


def announce(settings: Settings, message: str) -> None:
    """Broadcast to everybody in the game chat.

    Factorio has no /say; a console or RCON line without a leading slash is
    sent to all players as a chat message. A message that starts with "/"
    would run as a command instead, so it is prefixed.
    """
    message = " ".join(message.split())
    if not message:
        raise ValueError("empty message")
    if message.startswith("/"):
        message = "> " + message
    send(settings, message)
