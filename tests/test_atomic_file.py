"""utils.atomic_file: a program file is replaced whole or not at all."""

import os

import pytest

from utils.atomic_file import write_text_atomically


def test_replaces_content_without_leftovers(tmp_path):
    target = tmp_path / "settings.json"
    target.write_text("old", encoding="utf-8")
    write_text_atomically(target, "new")
    assert target.read_text(encoding="utf-8") == "new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["settings.json"]


def test_failed_rename_keeps_the_old_file(tmp_path, monkeypatch):
    """Guards: persisted format: a failed rename leaves the previous settings
    readable and removes the temporary file."""
    target = tmp_path / "settings.json"
    target.write_text("old", encoding="utf-8")

    def refuse(_source, _destination):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        write_text_atomically(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["settings.json"]


def test_keeps_permissions_and_symlinks(tmp_path):
    """Guards: persisted format: a launcher kept as a link to a managed file,
    or with its own mode, stays that way."""
    managed = tmp_path / "managed.desktop"
    managed.write_text("old", encoding="utf-8")
    managed.chmod(0o700)
    link = tmp_path / "app.desktop"
    link.symlink_to(managed)
    write_text_atomically(link, "new")
    assert link.is_symlink()
    assert managed.read_text(encoding="utf-8") == "new"
    assert managed.stat().st_mode & 0o777 == 0o700
