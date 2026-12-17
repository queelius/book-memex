"""`lib backup` / `lib restore` safety (audit book-B-B2, book-B-B14).

Restore must never delete the current library before it has a verified
replacement, must refuse a backup stored inside the target, and must not let
archive members escape the target. Backup must snapshot the database through
the SQLite backup API.
"""

import io
import sqlite3
import tarfile
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.library_db import Library

runner = CliRunner()


def _make_library(path: Path, titles=("Alpha Book", "Beta Book")) -> Path:
    lib = Library.open(path)
    try:
        for i, title in enumerate(titles):
            src = path.parent / f"src-{path.name}-{i}.txt"
            src.write_text(f"synthetic content {i} for {title}")
            lib.add_book(
                src,
                {"title": title, "creators": [f"Author {i}"], "language": "en"},
                extract_text=False,
                extract_cover=False,
            )
    finally:
        lib.close()
    return path


def _book_titles(lib_path: Path):
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        return sorted(r[0] for r in conn.execute("SELECT title FROM books"))
    finally:
        conn.close()


def test_restore_refuses_backup_inside_target(tmp_path):
    lib = _make_library(tmp_path / "lib")
    backup = lib / "backup.tar.gz"
    r = runner.invoke(app, ["lib", "backup", str(lib), "-o", str(backup)])
    assert r.exit_code == 0, r.output

    r = runner.invoke(app, ["lib", "restore", str(backup), str(lib), "--force"])
    assert r.exit_code == 1
    assert "inside the target library" in r.output
    # Library and backup are untouched.
    assert backup.exists()
    assert _book_titles(lib) == ["Alpha Book", "Beta Book"]


def test_restore_bogus_archive_leaves_existing_library(tmp_path):
    lib = _make_library(tmp_path / "lib")
    bogus = tmp_path / "bogus.zip"
    bogus.write_bytes(b"this is not a zip file")

    r = runner.invoke(app, ["lib", "restore", str(bogus), str(lib), "--force"])
    assert r.exit_code == 1
    assert "Nothing was changed" in r.output
    assert _book_titles(lib) == ["Alpha Book", "Beta Book"]
    # No staging directories are left behind.
    assert not [p for p in tmp_path.iterdir() if ".restore-" in p.name]


def test_restore_rejects_corrupt_database(tmp_path):
    lib = _make_library(tmp_path / "lib")
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("library.db", b"SQLite format 3\x00" + b"\x00" * 200)

    r = runner.invoke(app, ["lib", "restore", str(bad), str(lib), "--force"])
    assert r.exit_code == 1
    assert _book_titles(lib) == ["Alpha Book", "Beta Book"]


def test_restore_rejects_archive_without_database(tmp_path):
    target = tmp_path / "restored"
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("files/readme.txt", "no database here")

    r = runner.invoke(app, ["lib", "restore", str(empty), str(target)])
    assert r.exit_code == 1
    assert "library.db is missing" in r.output
    assert not target.exists()


def test_restore_blocks_tar_path_traversal(tmp_path):
    good = _make_library(tmp_path / "lib")
    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        tar.add(good / "library.db", arcname="library.db")
        payload = b"escaped"
        info = tarfile.TarInfo("../escaped.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    target = tmp_path / "restored"
    r = runner.invoke(app, ["lib", "restore", str(evil), str(target)])
    assert r.exit_code == 1
    assert not (tmp_path / "escaped.txt").exists()
    assert not target.exists()


def test_backup_restore_round_trip_tar_and_zip(tmp_path):
    lib = _make_library(tmp_path / "lib")
    for name in ("b.tar.gz", "b.zip"):
        out = tmp_path / name
        r = runner.invoke(app, ["lib", "backup", str(lib), "-o", str(out)])
        assert r.exit_code == 0, r.output
        target = tmp_path / f"restored-{name.replace('.', '-')}"
        r = runner.invoke(app, ["lib", "restore", str(out), str(target)])
        assert r.exit_code == 0, r.output
        assert _book_titles(target) == ["Alpha Book", "Beta Book"]
        assert any((target / "files").rglob("*.txt"))


def test_restore_force_keeps_previous_library(tmp_path):
    source = _make_library(tmp_path / "source", titles=("From Backup",))
    current = _make_library(tmp_path / "current", titles=("Current Only",))
    out = tmp_path / "source.tar.gz"
    assert runner.invoke(app, ["lib", "backup", str(source), "-o", str(out)]).exit_code == 0

    r = runner.invoke(app, ["lib", "restore", str(out), str(current), "--force"])
    assert r.exit_code == 0, r.output
    assert _book_titles(current) == ["From Backup"]
    kept = [p for p in tmp_path.iterdir() if p.name.startswith("current.bak-")]
    assert len(kept) == 1
    assert _book_titles(kept[0]) == ["Current Only"]


def test_backup_refuses_output_inside_files_dir(tmp_path):
    lib = _make_library(tmp_path / "lib")
    r = runner.invoke(app, ["lib", "backup", str(lib), "-o", str(lib / "files" / "x.zip")])
    assert r.exit_code == 1
    assert "must not be inside" in r.output


def test_backup_snapshots_uncheckpointed_wal(tmp_path):
    """A raw copy of library.db misses rows still in the WAL; a snapshot does not."""
    lib = _make_library(tmp_path / "lib", titles=("Checkpointed",))
    db = lib / "library.db"
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO books (unique_id, title, created_at, updated_at) "
            "VALUES ('walonly0000000001', 'Only In WAL', '2026-01-01', '2026-01-01')"
        )
        writer.commit()
        assert (lib / "library.db-wal").exists()

        out = tmp_path / "wal.zip"
        r = runner.invoke(app, ["lib", "backup", str(lib), "-o", str(out), "--db-only"])
        assert r.exit_code == 0, r.output
    finally:
        writer.close()

    extracted = tmp_path / "extracted"
    with zipfile.ZipFile(out) as zf:
        assert sorted(zf.namelist()) == ["library.db"]
        zf.extractall(extracted)
    assert "Only In WAL" in _book_titles(extracted)


class _FixedNow:
    """Stand-in for ``datetime`` in book_memex.cli: every restore gets the
    same timestamp, as two runs within one second do."""

    @staticmethod
    def now():
        import datetime as _dt
        return _dt.datetime(2026, 12, 17, 12, 0, 0)


def _staging_dirs(parent: Path):
    return [p for p in parent.iterdir() if ".restore-" in p.name]


def test_restore_force_twice_in_one_second_keeps_both_libraries(tmp_path, monkeypatch):
    """Review R4: the second same-second `restore --force` tried to rename
    onto the first run's .bak directory, raised a raw OSError and left the
    whole staging copy behind."""
    import book_memex.cli as cli

    monkeypatch.setattr(cli, "datetime", _FixedNow)
    source = _make_library(tmp_path / "source", titles=("From Backup",))
    current = _make_library(tmp_path / "current", titles=("Current Only",))
    out = tmp_path / "source.tar.gz"
    assert runner.invoke(app, ["lib", "backup", str(source), "-o", str(out)]).exit_code == 0

    for _ in range(2):
        r = runner.invoke(app, ["lib", "restore", str(out), str(current), "--force"])
        assert r.exit_code == 0, r.output

    kept = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("current.bak-"))
    assert kept == ["current.bak-20261217-120000", "current.bak-20261217-120000-2"]
    assert _book_titles(tmp_path / kept[0]) == ["Current Only"]
    assert _book_titles(tmp_path / kept[1]) == ["From Backup"]
    assert _book_titles(current) == ["From Backup"]
    assert not _staging_dirs(tmp_path)


def test_restore_force_cleans_staging_when_library_cannot_move(tmp_path, monkeypatch):
    """If the existing library cannot be renamed aside (EBUSY on a mount
    point...), nothing changes and the staging copy is removed."""
    import errno
    import book_memex.cli as cli

    source = _make_library(tmp_path / "source", titles=("From Backup",))
    current = _make_library(tmp_path / "current", titles=("Current Only",))
    out = tmp_path / "source.zip"
    assert runner.invoke(app, ["lib", "backup", str(source), "-o", str(out)]).exit_code == 0

    real_rename = cli.os.rename

    def busy_rename(src, dst):
        if Path(src) == current.resolve():
            raise OSError(errno.EBUSY, "Device or resource busy")
        return real_rename(src, dst)

    monkeypatch.setattr(cli.os, "rename", busy_rename)
    r = runner.invoke(app, ["lib", "restore", str(out), str(current), "--force"])
    assert r.exit_code == 1
    assert r.exception is None or isinstance(r.exception, SystemExit)
    assert "cannot move the existing library aside" in r.output
    assert "Nothing was changed" in r.output
    assert _book_titles(current) == ["Current Only"]
    assert not _staging_dirs(tmp_path)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("current.bak-")]


def test_restore_puts_library_back_when_swap_fails(tmp_path, monkeypatch):
    import errno
    import book_memex.cli as cli

    source = _make_library(tmp_path / "source", titles=("From Backup",))
    current = _make_library(tmp_path / "current", titles=("Current Only",))
    out = tmp_path / "source.zip"
    assert runner.invoke(app, ["lib", "backup", str(source), "-o", str(out)]).exit_code == 0

    real_rename = cli.os.rename

    def failing_swap(src, dst):
        if ".restore-" in Path(src).name:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(src, dst)

    monkeypatch.setattr(cli.os, "rename", failing_swap)
    r = runner.invoke(app, ["lib", "restore", str(out), str(current), "--force"])
    assert r.exit_code == 1
    assert "put back unchanged" in r.output
    assert _book_titles(current) == ["Current Only"]
    assert not _staging_dirs(tmp_path)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("current.bak-")]
