"""Opening a library from before the 2026-12 columns adds them cheaply,
keeps every row, applies no heavy step, and the code works on that schema
until `lib migrate` runs (migration rule R5)."""
from __future__ import annotations

import sqlite3
from datetime import datetime

from sqlalchemy import text

from book_memex.db.heavy_migrations import HEAVY_STEPS
from book_memex.db.migrations import run_all_migrations
from book_memex.db.models import Book, ReadingSession, utc_now
from book_memex.library_db import Library
from book_memex.mcp.tools import get_record_impl
from book_memex.services.marginalia_service import MarginaliaService


def _old_schema(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        DROP INDEX IF EXISTS idx_reading_session_updated;
        DROP INDEX IF EXISTS idx_marginalia_updated;
        DROP INDEX IF EXISTS idx_book_updated;
        DROP INDEX IF EXISTS idx_book_changed;
        DROP INDEX IF EXISTS idx_marginalia_changed;
        DROP INDEX IF EXISTS idx_reading_session_changed;
        ALTER TABLE books DROP COLUMN changed_at;
        ALTER TABLE marginalia DROP COLUMN changed_at;
        ALTER TABLE reading_sessions DROP COLUMN changed_at;
        ALTER TABLE reading_sessions DROP COLUMN updated_at;
        ALTER TABLE marginalia DROP COLUMN orphan_book_uris;
        ALTER TABLE files DROP COLUMN content_index_version;
        ALTER TABLE files DROP COLUMN content_index_status;
        DROP TABLE IF EXISTS book_aliases;
        DROP TABLE IF EXISTS heavy_migrations;
        DROP TRIGGER IF EXISTS books_fts_book_ai;
        DROP TRIGGER IF EXISTS books_fts_book_au;
        DROP TRIGGER IF EXISTS books_fts_book_ad;
    """)
    conn.commit()
    conn.close()


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_open_adds_columns_and_keeps_rows(tmp_path):
    lib = Library.open(tmp_path / "lib")
    book = Book(unique_id="old-1", title="Old Book")
    lib.session.add(book)
    lib.session.flush()
    rs = ReadingSession(book_id=book.id, start_time=datetime(2024, 1, 1, 9),
                        end_time=datetime(2024, 1, 1, 10))
    lib.session.add(rs)
    lib.session.commit()
    note = MarginaliaService(lib.session).create(content="kept", book_ids=[book.id])
    rs_uri, note_uri = rs.uri, note.uri
    path = lib.library_path
    lib.close()
    _old_schema(path / "library.db")

    lib = Library.open(path)
    try:
        conn = sqlite3.connect(path / "library.db")
        assert "updated_at" in _columns(conn, "reading_sessions")
        assert "orphan_book_uris" in _columns(conn, "marginalia")
        assert {"content_index_version", "content_index_status"} <= _columns(conn, "files")
        for table in ("books", "marginalia", "reading_sessions"):
            assert "changed_at" in _columns(conn, table)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert {"idx_reading_session_updated", "book_aliases", "idx_book_changed",
                "idx_marginalia_changed", "idx_reading_session_changed"} <= names
        # no heavy step ran on open: no triggers, no backfill
        assert "books_fts_book_au" not in names
        assert conn.execute("SELECT updated_at FROM reading_sessions").fetchone()[0] is None
        assert conn.execute("SELECT changed_at FROM books").fetchone()[0] is None
        conn.close()

        # until `lib migrate` fills changed_at, updated_at stays the cursor
        from book_memex.mcp.tools import get_record_kinds_impl
        kinds = get_record_kinds_impl(lib.session)["kinds"]
        assert {k["updated_column"] for k in kinds} == {"updated_at"}

        # the code works on this schema: get_record falls back, notes list
        record = get_record_impl(lib.session, uri=rs_uri)
        assert record["updated_at"].startswith("2024-01-01")
        assert get_record_impl(lib.session, uri=note_uri)["target_uris"] == [book.uri]
        # a title edit still reaches books_fts without the triggers
        b = lib.session.query(Book).one()
        b.title = "Renamed Old Book"
        from book_memex.services.text_extraction import reindex_book_metadata
        reindex_book_metadata(lib.session, b.id)
        lib.session.commit()
        assert [x.unique_id for x in lib.search("renamed")] == ["old-1"]
    finally:
        lib.close()

    before_migrate = utc_now().strftime("%Y-%m-%d %H:%M:%S.%f")
    results = run_all_migrations(path, snapshot=False)
    assert all(results[s.name] for s in HEAVY_STEPS)
    conn = sqlite3.connect(path / "library.db")
    value = conn.execute("SELECT updated_at FROM reading_sessions").fetchone()[0]
    assert value is not None and value.startswith("2024-01-01 10:00:00")
    # every record row is stamped with the migrate time (a sync re-reads
    # each once), and the edit times are left alone
    for table in ("books", "marginalia", "reading_sessions"):
        stale = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE changed_at IS NULL "
            "OR julianday(changed_at) < julianday(?)", (before_migrate,)).fetchone()[0]
        assert stale == 0, table
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"books_fts_book_ai", "books_fts_book_au", "books_fts_book_ad"} <= names
    conn.close()

    lib = Library.open(path)
    try:
        from book_memex.mcp.tools import get_record_kinds_impl
        kinds = get_record_kinds_impl(lib.session)["kinds"]
        assert {k["updated_column"] for k in kinds} == {"changed_at"}
    finally:
        lib.close()


def test_dry_run_reports_pending_heavy_steps_without_writing(tmp_path):
    lib = Library.open(tmp_path / "lib")
    path = lib.library_path
    lib.close()
    _old_schema(path / "library.db")
    lib = Library.open(path)
    lib.close()
    results = run_all_migrations(path, dry_run=True)
    assert all(results[s.name] for s in HEAVY_STEPS)
    conn = sqlite3.connect(path / "library.db")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    conn.close()
    assert "books_fts_book_au" not in names
    assert not (path / "backups").exists() or not list((path / "backups").iterdir())
