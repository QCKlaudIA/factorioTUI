"""Runs container/entrypoint.sh against a fake factorio binary in a temp dir."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parent.parent / "container" / "entrypoint.sh"

FAKE_FACTORIO = """#!/bin/sh
echo "$@" > "$LAST_ARGS"
echo "$@" >> "$LAST_ARGS.log"
while [ $# -gt 0 ]; do
    if [ "$1" = "--create" ]; then shift; echo zip > "$1"; fi
    shift
done
"""


@pytest.fixture
def box(tmp_path):
    app, data = tmp_path / "app", tmp_path / "data"
    (app / "bin" / "x64").mkdir(parents=True)
    (app / "data").mkdir()
    (app / "config").mkdir()
    data.mkdir()
    for name in ("server-settings", "map-gen-settings", "map-settings"):
        (app / "data" / f"{name}.example.json").write_text(f'{{"{name}": true}}')
    binary = app / "bin" / "x64" / "factorio"
    binary.write_text(FAKE_FACTORIO)
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)

    class Box:
        last_args = tmp_path / "last-args"
        history = tmp_path / "last-args.log"

        def __init__(self):
            self.app, self.data = app, data

        def run(self, **env):
            self.last_args.unlink(missing_ok=True)
            self.history.unlink(missing_ok=True)
            full = {"PATH": os.environ["PATH"], "FACTORIO_APP": str(app), "FACTORIO_DATA": str(data),
                    "LAST_ARGS": str(self.last_args), **env}
            return subprocess.run(["sh", str(ENTRYPOINT)], env=full, capture_output=True, text=True, timeout=30)

        def args(self) -> str:
            return self.last_args.read_text().strip()

    return Box()


def test_fresh_volume_generates_a_map_and_starts_it(box):
    res = box.run()
    assert res.returncode == 0, res.stderr
    assert (box.data / "saves" / "world.zip").exists()
    assert f"--start-server {box.data}/saves/world.zip" in box.args()
    cfg = box.data / "config"
    for name in ("server-settings.json", "map-gen-settings.json", "map-settings.json", "server-adminlist.json",
                 "server-whitelist.json", "server-banlist.json", "rconpw"):
        assert (cfg / name).exists(), name
    assert (cfg / "server-settings.json").read_text() == '{"server-settings": true}'


def test_rcon_password_is_private_random_and_stable(box):
    box.run()
    pw = box.data / "config" / "rconpw"
    assert stat.S_IMODE(pw.stat().st_mode) == 0o600
    first = pw.read_text()
    assert len(first) == 32 and first.isalnum()
    box.run()
    assert pw.read_text() == first                          # never regenerated
    assert f"--rcon-password {first}" in box.args()


def test_newest_save_is_loaded(box):
    saves = box.data / "saves"
    saves.mkdir()
    for name, mtime in (("old", 1000), ("new", 3000), ("mid", 2000)):
        (saves / f"{name}.zip").write_text("z")
        os.utime(saves / f"{name}.zip", (mtime, mtime))
    (saves / "new.tmp.zip").write_text("partial")
    os.utime(saves / "new.tmp.zip", (9000, 9000))           # temp file must be ignored even if newest
    assert box.run().returncode == 0
    assert f"--start-server {saves}/new.zip" in box.args()


def test_save_name_selects_save(box):
    saves = box.data / "saves"
    saves.mkdir()
    (saves / "chosen.zip").write_text("z")
    (saves / "other.zip").write_text("z")
    assert box.run(SAVE_NAME="chosen").returncode == 0
    assert f"--start-server {saves}/chosen.zip" in box.args()


@pytest.mark.parametrize("name", ["missing", "../../etc/passwd", "a/b"])
def test_bad_save_name_fails_without_starting(box, name):
    res = box.run(SAVE_NAME=name)
    assert res.returncode == 1 and not box.last_args.exists()
    assert "entrypoint:" in res.stderr


def test_preset_used_for_new_map_and_validated(box):
    assert box.run(MAP_PRESET="death-world").returncode == 0
    assert box.last_args.exists()
    res = box.run(MAP_PRESET="x;touch pwned")
    assert res.returncode == 1 and "invalid MAP_PRESET" in res.stderr


def test_preset_flag_passed_when_generating(box):
    box.run(MAP_PRESET="death-world")
    create = [line for line in box.history.read_text().splitlines() if "--create" in line]
    assert len(create) == 1 and "--preset death-world" in create[0]
    assert "--map-gen-settings" not in create[0]            # preset replaces the settings file
    box.run()                                               # no preset: use the config files
    assert "--map-gen-settings" not in box.history.read_text()   # (save exists now, nothing generated)


def test_default_generation_uses_config_files(box):
    box.run()
    create = [line for line in box.history.read_text().splitlines() if "--create" in line][0]
    assert "--map-gen-settings" in create and "--map-settings" in create and "--preset" not in create


def test_bad_ports_rejected(box):
    assert box.run(PORT="34197; reboot").returncode == 1 and not box.last_args.exists()


def test_whitelist_only_enforced_when_it_has_entries(box):
    box.run()
    assert "--use-server-whitelist" not in box.args()
    assert "--server-whitelist" not in box.args()          # factorio rejects it without --use-server-whitelist
    (box.data / "config" / "server-whitelist.json").write_text('["bob"]')
    box.run()
    assert "--use-server-whitelist" in box.args() and "--server-whitelist" in box.args()


def test_existing_config_is_never_overwritten(box):
    cfg = box.data / "config"
    cfg.mkdir()
    (cfg / "server-settings.json").write_text('{"mine": 1}')
    box.run()
    assert (cfg / "server-settings.json").read_text() == '{"mine": 1}'


def test_ports_come_from_environment(box):
    box.run(PORT="40000", RCON_PORT="40001")
    assert "--port 40000" in box.args() and "--rcon-port 40001" in box.args()
    box.run()
    assert "--port 34197" in box.args() and "--rcon-port 27015" in box.args()
