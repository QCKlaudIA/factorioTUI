import socket
import threading

import pytest

from factoriotui import rcon
from factoriotui.rcon import RconClient, RconError


class FakeServer:
    """Speaks just enough Source-RCON for the client."""

    def __init__(self, password="secret", replies=None):
        self.password, self.replies = password, replies or {}
        self.received: list[str] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
            with conn:
                rid, ptype, body = rcon._read_packet(conn)
                assert ptype == rcon.SERVERDATA_AUTH
                ok = body == self.password
                conn.sendall(rcon._pack(rid if ok else -1, rcon.SERVERDATA_AUTH_RESPONSE, ""))
                while ok:
                    rid, ptype, body = rcon._read_packet(conn)
                    self.received.append(body)
                    conn.sendall(rcon._pack(rid, rcon.SERVERDATA_RESPONSE_VALUE, self.replies.get(body, "")))
        except (RconError, OSError):
            pass
        finally:
            self.sock.close()


def test_packet_roundtrip():
    packed = rcon._pack(7, 2, "héllo")
    assert int.from_bytes(packed[:4], "little") == len(packed) - 4
    assert packed.endswith(b"\x00\x00")


def test_command_roundtrip():
    srv = FakeServer(replies={"/time": "1 hour"})
    with RconClient("127.0.0.1", srv.port, "secret") as c:
        assert c.command("/time") == "1 hour"
        assert c.command("/x\n/y") == ""                   # newlines can't smuggle a second command
    assert srv.received == ["/time", "/x /y"]


def test_wrong_password():
    srv = FakeServer()
    with pytest.raises(RconError, match="authentication"):
        RconClient("127.0.0.1", srv.port, "nope").connect()


def test_not_connected_and_refused():
    with pytest.raises(RconError, match="not connected"):
        RconClient("127.0.0.1", 1, "x").command("/x")
    with pytest.raises(RconError, match="connect failed"):
        RconClient("127.0.0.1", 1, "x", timeout=0.5).connect()


def test_read_password(tmp_path):
    (tmp_path / "rconpw").write_text("pw\n")
    assert rcon.read_password(tmp_path) == "pw"
    with pytest.raises(RconError):
        rcon.read_password(tmp_path / "missing")


def test_online_players(settings):
    (settings.config_dir / "rconpw").write_text("secret")
    srv = FakeServer(replies={"/players online": "Online players (2):\n  alice (online)\n  bob (online)"})
    settings.rcon_port = srv.port
    assert rcon.online_players(settings) == ["alice", "bob"]


def test_online_players_when_server_down(settings):
    (settings.config_dir / "rconpw").write_text("secret")
    settings.rcon_port = 1
    assert rcon.online_players(settings) == []


def test_announce_and_save(settings):
    (settings.config_dir / "rconpw").write_text("secret")
    srv = FakeServer()
    settings.rcon_port = srv.port
    rcon.announce(settings, "hello")
    srv.thread.join(2)
    assert srv.received == ["hello"]                 # no slash: factorio sends it to all players as chat


def test_announce_never_runs_a_command(settings):
    (settings.config_dir / "rconpw").write_text("secret")
    srv = FakeServer()
    settings.rcon_port = srv.port
    rcon.announce(settings, "/silent-command game.speed=10")
    srv.thread.join(2)
    assert srv.received == ["> /silent-command game.speed=10"]
