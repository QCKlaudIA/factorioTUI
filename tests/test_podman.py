import json

import pytest

from factoriotui import podman, system
from factoriotui.release import Release
from factoriotui.system import CommandError, CommandResult

REL = Release("2.1.25", "stable", "linux64", "linux", "factorio-headless_linux_2.1.25.tar.xz", "")


def test_version_tuple():
    assert podman.version_tuple("4.9.3") == (4, 9, 3)
    assert podman.version_tuple("podman version 5.3.1-dev") == (5, 3, 1)
    assert podman.version_tuple("4.4") == (4, 4)
    assert podman.version_tuple("") == () and podman.version_tuple("garbage") == ()
    assert podman.version_tuple("4.10.0") > podman.version_tuple("4.4.0")


def test_containerfile_selection():
    assert podman.containerfile_for("alpine").name == "Containerfile"
    assert podman.containerfile_for("debian").name == "Containerfile.debian"
    with pytest.raises(ValueError):
        podman.containerfile_for("arch")
    assert podman.containerfile_for("alpine").exists()          # dev checkout fallback finds container/


def capture_stream(monkeypatch, lines=("step 1", "step 2"), error=None):
    seen = []

    def fake(cmd):
        seen.append(cmd)
        yield from lines
        if error:
            raise error

    monkeypatch.setattr(system, "stream", fake)
    return seen


def test_build_image_command(monkeypatch):
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    seen = capture_stream(monkeypatch)
    out = list(podman.build_image("localhost/factoriotui/factorio", REL, "alpine"))
    cmd = seen[0]
    assert cmd[:3] == ["podman", "build", "--pull=newer"]
    for arg in ("FACTORIO_VERSION=2.1.25", "FACTORIO_ARCH=linux64", "ARCHIVE_ARCH=linux"):
        assert cmd[cmd.index(arg) - 1] == "--build-arg"
    assert cmd[cmd.index("--tag") + 1] == "localhost/factoriotui/factorio:2.1.25"
    assert cmd[cmd.index("--file") + 1].endswith("container/Containerfile")
    assert out[-1] == "Built localhost/factoriotui/factorio:2.1.25" and "step 1" in out


def test_build_skipped_when_image_exists(monkeypatch):
    monkeypatch.setattr(podman, "image_exists", lambda ref: True)
    seen = capture_stream(monkeypatch)
    out = list(podman.build_image("img", REL))
    assert not seen and "already exists" in out[0]
    list(podman.build_image("img", REL, force=True))
    assert seen


def test_build_failure_hints_at_debian(monkeypatch):
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    capture_stream(monkeypatch, error=CommandError("podman build failed (1)"))
    with pytest.raises(CommandError, match="debian"):
        list(podman.build_image("img", REL, "alpine"))
    capture_stream(monkeypatch, error=CommandError("podman build failed (1)"))
    with pytest.raises(CommandError) as e:
        list(podman.build_image("img", REL, "debian"))
    assert "gcompat" not in str(e.value)


def test_build_rejects_bad_input(monkeypatch):
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    bad_version = Release("2.1.25; rm -rf /", "stable", "linux64", "linux", "x", "")
    with pytest.raises(ValueError):
        list(podman.build_image("img", bad_version))
    bad_arch = Release("2.1.25", "stable", "linux64 --privileged", "linux", "x", "")
    with pytest.raises(ValueError):
        list(podman.build_image("img", bad_arch))


def fake_run(monkeypatch, stdout="", rc=0):
    calls = []

    def fake(cmd, check=True, timeout=None, input_text=None):
        calls.append(cmd)
        return CommandResult(rc, stdout, "")

    monkeypatch.setattr(system, "run", fake)
    return calls


def test_list_versions_sorted_and_filtered(monkeypatch):
    rows = [
        {"Id": "aaa", "Names": ["localhost/f/x:2.1.9"], "Created": 1, "Size": 10},
        {"Id": "bbb", "Names": ["localhost/f/x:2.1.25", "localhost/f/x:latest"], "Created": 2, "Size": 20},
        {"Id": "ccc", "Names": ["docker.io/other:2.9.9"], "Created": 3, "Size": 30},
        {"Id": "ddd", "Names": None, "Created": 4},
    ]
    fake_run(monkeypatch, json.dumps(rows))
    got = podman.list_versions("localhost/f/x")
    assert [i.factorio_version for i in got] == ["2.1.25", "2.1.9"]           # numeric, not alphabetic
    assert got[0].ref == "localhost/f/x:2.1.25" and got[0].image_id == "bbb"


def test_list_versions_handles_errors(monkeypatch):
    fake_run(monkeypatch, "", rc=125)
    assert podman.list_versions("x") == []
    fake_run(monkeypatch, "not json")
    assert podman.list_versions("x") == []


def test_image_info(monkeypatch):
    data = [{"Id": "abcdef1234567890", "Created": "2026-12-12", "Size": 123,
             "Labels": {"org.factoriotui.factorio-version": "2.1.25"}}]
    fake_run(monkeypatch, json.dumps(data))
    info = podman.image_info("img:2.1.25")
    assert info.factorio_version == "2.1.25" and info.image_id == "abcdef123456" and info.size == 123
    fake_run(monkeypatch, "", rc=1)
    assert podman.image_info("nope") is None


def test_container_info(monkeypatch):
    data = [{"ImageName": "img:2.1.25", "State": {"Status": "running", "StartedAt": "now"}}]
    fake_run(monkeypatch, json.dumps(data))
    c = podman.container_info("factorio")
    assert c.state == "running" and c.image_ref == "img:2.1.25"
    fake_run(monkeypatch, "", rc=125)
    assert podman.container_info("factorio") is None


def test_prune_keeps_in_use_and_newest(monkeypatch):
    infos = [podman.ImageInfo(f"img:2.1.{n}", "id", "", f"2.1.{n}", 0) for n in (25, 24, 23, 22)]
    monkeypatch.setattr(podman, "list_versions", lambda name: infos)
    calls = []
    monkeypatch.setattr(system, "call", lambda cmd, timeout=None: calls.append(cmd) or 0)
    removed = podman.prune_old_images("img", keep=2, in_use="img:2.1.25")
    assert removed == ["img:2.1.23", "img:2.1.22"]                     # in use + 1 newest other are kept
    assert ["podman", "rmi", "img:2.1.23"] in calls and ["podman", "image", "prune", "-f"] in calls
    calls.clear()
    assert podman.prune_old_images("img", keep=10, in_use="img:2.1.25") == []


def test_run_oneoff_command(monkeypatch, tmp_path):
    seen = capture_stream(monkeypatch)
    list(podman.run_oneoff("img:1", tmp_path, 990, 985, ["--create", "/factorio/saves/w.zip"]))
    cmd = seen[0]
    assert cmd[cmd.index("--user") + 1] == "990:985" and f"{tmp_path}:/factorio:Z" in cmd
    assert cmd[-2:] == ["--create", "/factorio/saves/w.zip"] and "--rm" in cmd
