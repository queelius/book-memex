"""`lib migrate`, `lib repair-content` and `lib journal-mode` after the merge
of track A (database layer) and track B (CLI).

Track B's `lib migrate` snapshots before registered migrations; track A's
`run_all_migrations` snapshots before heavy steps. Together they must take
one snapshot, and `--no-backup` must skip both. The repair and journal-mode
commands wrap track A's functions. Synthetic data only.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex import open_guard
from book_memex.cli import app
from book_memex.db import heavy_migrations
from book_memex.library_db import Library

runner = CliRunner()


def _library_with_text_book(path: Path, tmp_path: Path, words: str = "alpha bravo") -> Path:
    lib = Library.open(path)
    try:
        src = tmp_path / "a.txt"
        src.write_text(words)
        lib.add_book(src, metadata={"title": "A", "creators": ["X"]},
                     extract_text=True, extract_cover=False)
    finally:
        lib.close()
    return path


def _make_pending(lib: Path, *, registered: bool, heavy: bool) -> None:
    conn = sqlite3.connect(lib / "library.db")
    try:
        if registered:
            # The function is idempotent; dropping its record makes it pending.
            conn.execute("DELETE FROM schema_versions WHERE migration_name = 'add_uri_columns'")
        if heavy:
            conn.execute("DELETE FROM heavy_migrations WHERE name = 'backfill_changed_at'")
        conn.commit()
    finally:
        conn.close()


def _snapshots(lib: Path):
    return sorted((lib / "backups").glob("library.pre-migrate-*.db")) if (lib / "backups").exists() else []


def _heavy_applied(lib: Path) -> set:
    conn = sqlite3.connect(lib / "library.db")
    try:
        return {n for (n,) in conn.execute("SELECT name FROM heavy_migrations")}
    finally:
        conn.close()


@pytest.mark.parametrize("registered,heavy", [(True, True), (True, False), (False, True)])
def test_lib_migrate_takes_one_snapshot(tmp_path, registered, heavy):
    lib = _library_with_text_book(tmp_path / "lib", tmp_path)
    _make_pending(lib, registered=registered, heavy=heavy)

    r = runner.invoke(app, ["lib", "migrate", str(lib)])
    assert r.exit_code == 0, r.output
    assert len(_snapshots(lib)) == 1
    assert r.output.count("Snapshot of library.db saved to") == 1
    assert open_guard.pending_migrations(lib) == []
    assert "backfill_changed_at" in _heavy_applied(lib)

    # Nothing pending: no second snapshot.
    r = runner.invoke(app, ["lib", "migrate", str(lib)])
    assert r.exit_code == 0, r.output
    assert len(_snapshots(lib)) == 1


def test_lib_migrate_no_backup_skips_the_heavy_snapshot_too(tmp_path):
    lib = _library_with_text_book(tmp_path / "lib", tmp_path)
    _make_pending(lib, registered=True, heavy=True)
    r = runner.invoke(app, ["lib", "migrate", str(lib), "--no-backup"])
    assert r.exit_code == 0, r.output
    assert not (lib / "backups").exists()
    assert "backfill_changed_at" in _heavy_applied(lib)


def test_heavy_snapshot_is_the_open_guard_snapshot(tmp_path):
    """One snapshot implementation: the heavy path also clears stale
    partials and raises the open guard's InsufficientSpaceError."""
    assert heavy_migrations.InsufficientSpaceError is open_guard.InsufficientSpaceError
    lib = _library_with_text_book(tmp_path / "lib", tmp_path)
    backups = lib / "backups"
    backups.mkdir()
    stale = backups / "library.pre-migrate-20261201T000000Z.db.partial"
    stale.write_bytes(b"x")
    snap = heavy_migrations.snapshot_before_heavy(lib)
    assert snap.is_file() and not stale.exists()


def _legacy(lib: Path) -> None:
    """Segments in the legacy text_chunks table, book_content empty."""
    conn = sqlite3.connect(lib / "library.db")
    try:
        file_ids = [r[0] for r in conn.execute("SELECT id FROM files")]
        conn.execute(
            "CREATE TABLE text_chunks (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, "
            "chunk_index INTEGER NOT NULL, content TEXT NOT NULL, has_embedding BOOLEAN, "
            "start_page INTEGER, end_page INTEGER)")
        for fid in file_ids:
            conn.execute("INSERT INTO text_chunks (file_id, chunk_index, content) "
                         "VALUES (?, 0, 'legacy words')", (fid,))
        conn.execute("DELETE FROM book_content")
        conn.execute("UPDATE files SET content_index_version = NULL, content_index_status = NULL")
        conn.commit()
    finally:
        conn.close()


def test_lib_repair_content_status_repair_finalize(tmp_path):
    lib = _library_with_text_book(tmp_path / "lib", tmp_path, "charlie delta echo")
    _legacy(lib)

    r = runner.invoke(app, ["lib", "repair-content", str(lib), "--status"])
    assert r.exit_code == 0, r.output
    status = json.loads(r.stdout)
    assert status["pending"] == 1 and status["legacy_chunk_rows"] == 1

    r = runner.invoke(app, ["lib", "repair-content", str(lib), "--finalize"])
    assert r.exit_code == 1
    assert "lib repair-content" in r.stderr  # says what to run first

    r = runner.invoke(app, ["lib", "repair-content", str(lib)])
    assert r.exit_code == 0, r.output
    report = json.loads(r.stdout)
    assert report["files_indexed"] == 1 and report["pending"] == 0

    r = runner.invoke(app, ["lib", "repair-content", str(lib), "--finalize"])
    assert r.exit_code == 0, r.output
    done = json.loads(r.stdout)
    assert "text_chunks" in done["dropped"] and done["vacuumed"] is True

    lib2 = Library.open(lib)
    try:
        from book_memex.services.content_search import search_content

        assert search_content(lib2.session, '"delta"')
    finally:
        lib2.close()


def test_lib_repair_content_refuses_a_non_library(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    for extra in ([], ["--status"], ["--finalize"]):
        r = runner.invoke(app, ["lib", "repair-content", str(plain), *extra])
        assert r.exit_code == 1, extra
        assert "not a book-memex library" in r.output
    assert list(plain.iterdir()) == []


def test_lib_repair_content_rejects_status_with_finalize(tmp_path):
    lib = _library_with_text_book(tmp_path / "lib", tmp_path)
    r = runner.invoke(app, ["lib", "repair-content", str(lib), "--status", "--finalize"])
    assert r.exit_code == 1
    assert "cannot be combined" in r.stderr


def test_lib_journal_mode_switches_and_back(tmp_path):
    lib = _library_with_text_book(tmp_path / "lib", tmp_path)
    r = runner.invoke(app, ["lib", "journal-mode", "wal", str(lib)])
    assert r.exit_code == 0, r.output
    assert "journal_mode=wal" in r.output
    r = runner.invoke(app, ["lib", "journal-mode", "delete", str(lib)])
    assert r.exit_code == 0, r.output
    assert "journal_mode=delete" in r.output
    r = runner.invoke(app, ["lib", "journal-mode", "truncate", str(lib)])
    assert r.exit_code == 1
