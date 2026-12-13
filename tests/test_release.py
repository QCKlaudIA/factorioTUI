import pytest

from factoriotui import release
from factoriotui.release import ReleaseError

API = '{"experimental":{"alpha":"2.1.27","headless":"2.1.27"},"stable":{"alpha":"2.1.25","headless":"2.1.25"}}'
SUMS = ("ab" * 32 + "  factorio-headless_linux_2.1.25.tar.xz\n"
        + "cd" * 32 + "  factorio-headless_linux-arm64_2.1.25.tar.xz\n"
        + "junk line\n")


@pytest.fixture(autouse=True)
def fake_http(monkeypatch):
    release.clear_cache()
    calls = []

    def fake(url, timeout=15.0):
        calls.append(url)
        if url.endswith("latest-releases"):
            return API
        if "sha256sums" in url:
            return SUMS
        raise AssertionError(url)

    monkeypatch.setattr(release, "_http_get", fake)
    monkeypatch.setattr(release, "host_arch", lambda: ("linux64", "linux"))
    yield calls
    release.clear_cache()


def test_fetch_latest_per_channel_and_cached(fake_http):
    assert release.fetch_latest("stable") == "2.1.25"
    assert release.fetch_latest("experimental") == "2.1.27"
    assert len(fake_http) == 1                           # one API call, cached afterwards


def test_unknown_channel():
    with pytest.raises(ValueError):
        release.fetch_latest("beta")


def test_bad_api_answer(monkeypatch):
    release.clear_cache()
    monkeypatch.setattr(release, "_http_get", lambda url, timeout=15.0: '{"stable": {}}')
    with pytest.raises(ReleaseError):
        release.fetch_latest("stable")
    release.clear_cache()
    monkeypatch.setattr(release, "_http_get", lambda url, timeout=15.0: "<html>")
    with pytest.raises(ReleaseError):
        release.fetch_latest("stable")


def test_resolve_channel_has_checksum():
    r = release.resolve("stable")
    assert (r.version, r.channel, r.arch, r.archive_arch) == ("2.1.25", "stable", "linux64", "linux")
    assert r.archive_name == "factorio-headless_linux_2.1.25.tar.xz" and r.sha256 == "ab" * 32


def test_resolve_pinned_skips_latest_api(fake_http):
    r = release.resolve("stable", "2.0.7")
    assert r.version == "2.0.7" and r.channel == "pinned" and r.sha256 == ""
    assert not any(u.endswith("latest-releases") for u in fake_http)


def test_resolve_survives_missing_checksums(monkeypatch):
    def broken(url, timeout=15.0):
        if "sha256" in url:
            raise ReleaseError("down")
        return API
    monkeypatch.setattr(release, "_http_get", broken)
    release.clear_cache()
    assert release.resolve("stable").sha256 == ""


@pytest.mark.parametrize("bad", ["", "2.1", "2.1.x", "2.1.25; rm -rf /", "v2.1.25", "2.1.25\n", "-2.1.25"])
def test_parse_version_rejects(bad):
    with pytest.raises(ValueError):
        release.parse_version(bad)


def test_parse_and_compare():
    assert release.parse_version("2.1.25") == (2, 1, 25)
    assert release.is_newer("2.1.26", "2.1.25") and not release.is_newer("2.1.25", "2.1.25")
    assert release.is_newer("2.1.25", "") and release.is_newer("2.10.0", "2.9.9")
    assert release.is_downgrade("2.0.1", "2.1.0") and not release.is_downgrade("2.0.1", "")


def test_host_arch(monkeypatch):
    monkeypatch.undo()
    import platform
    for machine, expected in (("x86_64", ("linux64", "linux")), ("aarch64", ("linux-arm64", "linux-arm64"))):
        monkeypatch.setattr(platform, "machine", lambda m=machine: m)
        assert release.host_arch() == expected
    monkeypatch.setattr(platform, "machine", lambda: "riscv64")
    with pytest.raises(ReleaseError):
        release.host_arch()
