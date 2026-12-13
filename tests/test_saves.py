import os
import stat

import pytest

from factoriotui import saves


def make_save(settings, name, mtime, data=b"zip"):
    p = settings.saves_dir / f"{name}.zip"
    p.write_bytes(data)
    os.utime(p, (mtime, mtime))
    return p


def test_list_saves_sorted_with_active_flag(settings):
    make_save(settings, "old", 1000)
    make_save(settings, "new", 3000)
    make_save(settings, "_autosave1", 2000)
    (settings.saves_dir / "new.tmp.zip").write_bytes(b"partial")          # factorio temp file
    (settings.saves_dir / "notes.txt").write_text("x")
    found = saves.list_saves(settings)
    assert [s.name for s in found] == ["new", "_autosave1", "old"]
    assert [s.is_active for s in found] == [True, False, False]
    assert found[1].is_autosave and not found[0].is_autosave
    settings.active_save = "old"
    assert [s.name for s in saves.list_saves(settings) if s.is_active] == ["old"]


def test_list_saves_empty_or_missing_dir(settings):
    assert saves.list_saves(settings) == []
    settings.saves_dir.rmdir()
    assert saves.list_saves(settings) == []


def test_backup_save_creates_private_copy(settings):
    make_save(settings, "world", 1000, b"data")
    dest = saves.backup_save(settings, "world")
    assert dest.read_bytes() == b"data" and dest.parent == settings.backup_dir
    assert stat.S_IMODE(settings.backup_dir.stat().st_mode) == 0o700
    assert not list(settings.backup_dir.glob("*.part"))


@pytest.mark.parametrize("name", ["../etc/passwd", "missing", "a/b"])
def test_backup_rejects_bad_names(settings, name):
    with pytest.raises(FileNotFoundError):
        saves.backup_save(settings, name)


def test_backup_all_skips_old_autosaves(settings):
    make_save(settings, "world", 1000)
    make_save(settings, "_autosave1", 3000)
    make_save(settings, "_autosave2", 2000)
    made = saves.backup_all(settings)
    names = sorted(p.name.rsplit("-", 2)[0] for p in made)
    assert names == ["_autosave1", "world"]


def test_prune_keeps_newest_per_save(settings):
    settings.keep_backups = 2
    settings.backup_dir.mkdir()
    for i, stamp in enumerate(["20260101-000000", "20260102-000000", "20260103-000000"]):
        p = settings.backup_dir / f"world-{stamp}.zip"
        p.write_bytes(b"x")
        os.utime(p, (1000 + i, 1000 + i))
    other = settings.backup_dir / "other-20260101-000000.zip"
    other.write_bytes(b"x")
    removed = saves.prune_backups(settings)
    assert [p.name for p in removed] == ["world-20260101-000000.zip"]
    assert other.exists() and len(saves.list_backups(settings)) == 3


def test_presets():
    assert "default" in saves.list_presets() and "death-world" in saves.list_presets()
