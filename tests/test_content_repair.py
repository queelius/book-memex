"""Content-index repair, the migration 11 fix, the heavy FTS steps and
native snippets on synthetic legacy libraries (audit 2026-12-17,
book-A-B2, B5, B11, B18)."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import text

from book_memex.db.heavy_migrations import HEAVY_STEPS, InsufficientSpaceError
from book_memex.db.migrations import run_all_migrations
from book_memex.db.models import Book, BookContent, File
from book_memex.library_db import Library
from book_memex.services.content_repair import (
    RepairIncompleteError, coverage, finalize_content_repair, pending_files,
    repair_content, warn_if_repair_needed,
)
from book_memex.services.content_search import fts_has_content_column, search_content


def _add_text_book(lib, tmp_path, name, body, *, extra=()):
    src = tmp_path / f"{name}.txt"
    src.write_text(body)
    book = lib.add_book(src, metadata={"title": name.title(), "creators": ["A"]},
                        extract_text=True, extract_cover=False)
    for suffix, extra_body in extra:
        other = tmp_path / f"{name}{suffix}"
        other.write_text(extra_body)
        lib.add_book(other, metadata={"title": name.title(), "creators": ["A"]},
                     extract_text=True, extract_cover=False)
    return book


def _make_legacy(db_path: Path, file_ids, *, drop_segments=True):
    """Put a library into the live library's state: segments in a legacy
    text_chunks table, an empty book_content, file index state unrecorded."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE text_chunks (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, "
        "chunk_index INTEGER NOT NULL, content TEXT NOT NULL, has_embedding BOOLEAN, "
        "start_page INTEGER, end_page INTEGER)"
    )
    for fid in file_ids:
        conn.execute("INSERT INTO text_chunks (file_id, chunk_index, content) "
                     "VALUES (?, 0, 'legacy words')", (fid,))
    if drop_segments:
        conn.execute("DELETE FROM book_content")
    conn.execute("UPDATE files SET content_index_version = NULL, content_index_status = NULL")
    conn.commit()
    conn.close()


@pytest.fixture
def lib(tmp_path):
    library = Library.open(tmp_path / "lib")
    yield library
    library.close()


# --- repair ---------------------------------------------------------------


def test_repair_reindexes_a_legacy_library_and_resumes(lib, tmp_path, caplog):
    one = _add_text_book(lib, tmp_path, "alpha", "alpha bravo charlie")
    two = _add_text_book(lib, tmp_path, "delta", "delta echo foxtrot")
    file_ids = [f.id for b in (one, two) for f in b.files]
    one_id = one.id
    lib.session.commit()
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", file_ids)

    with caplog.at_level(logging.WARNING):
        lib2 = Library.open(path)
    try:
        assert "book-memex lib repair-content" in caplog.text
        assert search_content(lib2.session, '"bravo"') == []
        assert len(pending_files(lib2.session)) == 2

        first = repair_content(lib2.session, path, limit=1)
        assert first.files_indexed == 1
        assert len(pending_files(lib2.session)) == 1   # committed per file

        second = repair_content(lib2.session, path)
        assert second.files_indexed == 1 and second.files_skipped == 1
        assert pending_files(lib2.session) == []
        assert [h["book_id"] for h in search_content(lib2.session, '"bravo"')] == [one_id]

        third = repair_content(lib2.session, path)
        assert third.files_indexed == 0 and third.files_skipped == 2
        assert coverage(lib2.session)["by_status"] == {"ok": 2}
    finally:
        lib2.close()


def test_repair_records_state_for_files_indexed_before_the_column(lib, tmp_path):
    book = _add_text_book(lib, tmp_path, "golf", "golf hotel india")
    file_id = book.files[0].id
    lib.session.commit()
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", [file_id], drop_segments=False)

    lib2 = Library.open(path)
    try:
        before = lib2.session.query(BookContent).count()
        report = repair_content(lib2.session, path)
        assert report.files_recorded == 1 and report.files_indexed == 0
        assert lib2.session.query(BookContent).count() == before
        assert pending_files(lib2.session) == []
    finally:
        lib2.close()


def test_repair_reports_a_missing_file_once(lib, tmp_path):
    book = _add_text_book(lib, tmp_path, "juliet", "juliet kilo")
    (lib.library_path / book.files[0].path).unlink()
    lib.session.query(BookContent).delete()
    lib.session.query(File).update({"content_index_status": None})
    lib.session.commit()
    report = repair_content(lib.session, lib.library_path)
    assert report.problems == [{"file_id": book.files[0].id, "book_id": book.id,
                                "format": "txt", "status": "missing_file"}]
    again = repair_content(lib.session, lib.library_path)
    assert again.files_indexed == 0          # reported, not retried
    forced = repair_content(lib.session, lib.library_path, force=True)
    assert forced.files_indexed == 1


def test_every_format_of_a_book_is_indexed_in_a_stable_order(lib, tmp_path):
    """book-A-B18: imports indexed only the primary file."""
    book = _add_text_book(lib, tmp_path, "lima", "lima words",
                          extra=[(".md", "# Mike\n\nmike words")])
    lib.session.expire_all()
    book = lib.session.get(Book, book.id)
    assert sorted(f.format for f in book.files) == ["md", "txt"]
    assert {f.content_index_status for f in book.files} == {"ok"}
    hits = {h["book_id"] for h in search_content(lib.session, '"mike"')}
    assert hits == {book.id}

    from book_memex.services.content_indexer import ordered_files
    order = [f.id for f in ordered_files(book)]
    assert order == sorted(order)  # neither format is ranked: file id order


# --- finalize -------------------------------------------------------------


def test_finalize_refuses_while_files_are_pending(lib, tmp_path):
    book = _add_text_book(lib, tmp_path, "november", "november oscar")
    file_id = book.files[0].id
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", [file_id])
    with pytest.raises(RepairIncompleteError):
        finalize_content_repair(path)
    conn = sqlite3.connect(path / "library.db")
    assert conn.execute("SELECT COUNT(*) FROM text_chunks").fetchone()[0] == 1
    conn.close()


def test_finalize_drops_legacy_chunks_vacuums_and_snapshots(lib, tmp_path):
    book = _add_text_book(lib, tmp_path, "papa", "papa quebec")
    book_id, file_id = book.id, book.files[0].id
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", [file_id])
    lib2 = Library.open(path)
    repair_content(lib2.session, path)
    lib2.close()

    out = finalize_content_repair(path)
    assert out["dropped"] == ["text_chunks"]
    assert out["vacuumed"] is True
    assert Path(out["snapshot"]).is_file()
    conn = sqlite3.connect(path / "library.db")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    conn.close()
    assert "text_chunks" not in names
    # the snapshot still has the legacy table (recoverable)
    snap = sqlite3.connect(out["snapshot"])
    assert snap.execute("SELECT COUNT(*) FROM text_chunks").fetchone()[0] == 1
    snap.close()

    lib3 = Library.open(path)
    try:
        assert warn_if_repair_needed(lib3.session) is None
        assert [h["book_id"] for h in search_content(lib3.session, '"quebec"')] == [book_id]
    finally:
        lib3.close()


def test_finalize_checks_free_space(lib, tmp_path, monkeypatch):
    book = _add_text_book(lib, tmp_path, "romeo", "romeo sierra")
    file_id = book.files[0].id
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", [file_id])
    import shutil
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(1, 1, 1))
    with pytest.raises(InsufficientSpaceError):
        finalize_content_repair(path, require_complete=False)
    conn = sqlite3.connect(path / "library.db")
    assert conn.execute("SELECT COUNT(*) FROM text_chunks").fetchone()[0] == 1
    conn.close()


# --- migration 11 on a library that has not run it -----------------------


def _pre_migration_11(db_path: Path, file_id: int) -> None:
    """Turn a fresh library into one from before migrations 11 and 12 and
    the heavy steps: text_chunks holds the segments, no book_content."""
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        DROP TABLE IF EXISTS book_content_fts;
        DROP TABLE book_content;
        CREATE TABLE text_chunks (
            id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id),
            chunk_index INTEGER NOT NULL, content TEXT NOT NULL,
            has_embedding BOOLEAN DEFAULT 0, start_page INTEGER, end_page INTEGER);
        CREATE UNIQUE INDEX uix_chunk ON text_chunks (file_id, chunk_index);
        CREATE INDEX idx_chunk_file ON text_chunks (file_id);
        DELETE FROM schema_versions WHERE version >= 11;
        DELETE FROM heavy_migrations;
    """)
    conn.execute("INSERT INTO text_chunks (file_id, chunk_index, content, start_page, end_page) "
                 "VALUES (?, 0, 'uniform victor whiskey', 1, 2)", (file_id,))
    conn.commit()
    conn.close()


def test_open_runs_migration_11_over_the_orm_placeholder(lib, tmp_path):
    """Library.open's create_all makes an empty book_content before the
    migrations; migration 11 used to see it and skip the rename (B2)."""
    src = tmp_path / "x.txt"
    src.write_text("x")
    book = lib.add_book(src, metadata={"title": "X", "creators": ["A"]},
                        extract_text=False, extract_cover=False)
    file_id, book_id = book.files[0].id, book.id
    path = lib.library_path
    lib.close()
    _pre_migration_11(path / "library.db", file_id)

    lib2 = Library.open(path)
    try:
        tables = {r[0] for r in lib2.session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert "text_chunks" not in tables
        row = lib2.session.execute(text(
            "SELECT segment_type, segment_index, content FROM book_content")).one()
        assert tuple(row) == ("chunk-legacy", 0, "uniform victor whiskey")
        # Migration 12 built the old FTS shape; the heavy step is pending.
        assert not fts_has_content_column(lib2.session)
        hits = search_content(lib2.session, '"victor"')
        assert [h["book_id"] for h in hits] == [book_id]
        assert "<mark>victor</mark>" in hits[0]["snippet"]   # Python snippet
    finally:
        lib2.close()

    snapshots = []
    results = run_all_migrations(path, on_snapshot=snapshots.append)
    assert all(results[s.name] for s in HEAVY_STEPS)
    assert len(snapshots) == 1 and Path(snapshots[0]).is_file()
    assert run_all_migrations(path) == {**{k: False for k in results}}

    lib3 = Library.open(path)
    try:
        assert fts_has_content_column(lib3.session)
        hits = search_content(lib3.session, '"victor"')
        assert [h["book_id"] for h in hits] == [book_id]
        assert hits[0]["snippet"] == "uniform <mark>victor</mark> whiskey"  # FTS5 snippet()
    finally:
        lib3.close()


# --- books_fts triggers (book-A-B11) --------------------------------------


def test_books_fts_follows_title_edits_and_deletes(lib):
    book = Book(unique_id="trig", title="Original Title", description="first")
    lib.session.add(book)
    lib.session.commit()
    book_id = book.id
    rows = lambda: lib.session.execute(  # noqa: E731
        text("SELECT title FROM books_fts WHERE book_id = :b"), {"b": book_id}).all()
    assert [r[0] for r in rows()] == ["Original Title"]
    book.title = "Renamed"
    lib.session.commit()
    assert [r[0] for r in rows()] == ["Renamed"]
    assert [b.unique_id for b in lib.search("renamed")] == ["trig"]
    assert lib.search("original") == []
    lib.session.execute(text("DELETE FROM books WHERE id = :b"), {"b": book_id})
    lib.session.commit()
    assert rows() == []


# --- shell entry point (review F3) -----------------------------------------


def test_the_open_warning_names_a_command_that_exists():
    # The warning once recommended `book-memex lib repair-content` before any
    # CLI defined it (review F3). REPAIR_COMMAND names it now that it exists,
    # and the module entry point stays as the same command.
    from typer.main import get_command

    from book_memex.cli import app
    from book_memex.services.content_repair import REPAIR_COMMAND, main

    words = REPAIR_COMMAND.split()
    assert words[:3] == ["book-memex", "lib", "repair-content"]
    lib_group = get_command(app).commands["lib"]
    assert "repair-content" in lib_group.commands
    assert callable(main)


def test_entry_point_status_repair_and_finalize(lib, tmp_path, capsys):
    import json

    from book_memex.services.content_repair import REPAIR_COMMAND, main

    one = _add_text_book(lib, tmp_path, "alpha", "alpha bravo charlie")
    two = _add_text_book(lib, tmp_path, "delta", "delta echo foxtrot")
    file_ids = [f.id for b in (one, two) for f in b.files]
    lib.session.commit()
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", file_ids)

    assert main([str(path), "--status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["pending"] == 2 and status["legacy_chunk_rows"] == 2

    # finalize refuses while files are pending, and says what to run
    assert main([str(path), "--finalize"]) == 1
    assert REPAIR_COMMAND in capsys.readouterr().err

    assert main([str(path), "--limit", "1"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["files_indexed"] == 1 and first["pending"] == 1

    assert main([str(path)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["files_indexed"] == 1 and second["pending"] == 0

    assert main([str(path), "--finalize"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert "text_chunks" in done["dropped"] and done["vacuumed"] is True
    conn = sqlite3.connect(path / "library.db")
    try:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'text_chunks'").fetchone()
    finally:
        conn.close()
    lib2 = Library.open(path)
    try:
        assert search_content(lib2.session, '"bravo"')
        assert warn_if_repair_needed(lib2.session) is None
    finally:
        lib2.close()


def test_entry_point_rejects_a_missing_library(tmp_path, capsys):
    from book_memex.services.content_repair import main

    assert main([str(tmp_path / "nowhere")]) == 1
    assert "no library.db" in capsys.readouterr().err


def test_repair_parallel_workers_matches_single_worker(lib, tmp_path):
    one = _add_text_book(lib, tmp_path, "alpha", "alpha bravo charlie")
    two = _add_text_book(lib, tmp_path, "delta", "delta echo foxtrot")
    three = _add_text_book(lib, tmp_path, "golf", "golf hotel india")
    file_ids = [f.id for b in (one, two, three) for f in b.files]
    lib.session.commit()
    path = lib.library_path
    lib.close()
    _make_legacy(path / "library.db", file_ids)

    lib2 = Library.open(path)
    try:
        report = repair_content(lib2.session, path, workers=2)
        assert report.files_indexed == 3
        assert report.files_skipped == 0
        assert pending_files(lib2.session) == []
        assert len(search_content(lib2.session, '"bravo"')) == 1
        assert len(search_content(lib2.session, '"echo"')) == 1
        assert len(search_content(lib2.session, '"hotel"')) == 1
    finally:
        lib2.close()
