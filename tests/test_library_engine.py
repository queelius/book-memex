"""One engine and session registry per Library (audit 2026-12-17, book-A-B13),
plus the per-connection settings in ``db.session`` (busy timeout, savepoint
transactions, synchronous only in WAL mode)."""

import sqlite3

import pytest
from sqlalchemy import text

from book_memex.db import session as db_session
from book_memex.db.models import Book
from book_memex.library_db import Library


def _add_book(lib, unique_id, title):
    book = Book(unique_id=unique_id, title=title)
    lib.session.add(book)
    lib.session.flush()
    return book


def test_closing_one_library_keeps_the_other_working(tmp_path):
    a = Library.open(tmp_path / "a")
    b = Library.open(tmp_path / "b")
    try:
        _add_book(b, "u-b", "Kept")
        a.close()  # used to dispose the shared engine and drop B's session
        b.session.commit()
        assert [x.unique_id for x in b.session.query(Book).all()] == ["u-b"]
    finally:
        b.close()
    conn = sqlite3.connect(tmp_path / "b" / "library.db")
    try:
        assert conn.execute("SELECT unique_id FROM books").fetchall() == [("u-b",)]
    finally:
        conn.close()


def test_two_libraries_do_not_share_rows(tmp_path):
    a = Library.open(tmp_path / "a")
    b = Library.open(tmp_path / "b")
    try:
        _add_book(a, "u-a", "In A")
        a.session.commit()
        assert b.session.query(Book).count() == 0
        assert a.session.query(Book).count() == 1
    finally:
        a.close()
        b.close()


def test_module_helpers_follow_the_current_library(tmp_path):
    a = Library.open(tmp_path / "a")
    b = Library.open(tmp_path / "b")
    try:
        assert db_session.get_scoped_session() is b.session
        b.close()
        with pytest.raises(RuntimeError):
            db_session.get_session()
        # A is still open and usable through its own handle.
        assert a.session.query(Book).count() == 0
    finally:
        a.close()


def test_close_is_idempotent(tmp_path):
    lib = Library.open(tmp_path / "lib")
    lib.close()
    lib.close()


def test_busy_timeout_and_foreign_keys(tmp_path):
    lib = Library.open(tmp_path / "lib")
    try:
        conn = lib.session.connection()
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == db_session.BUSY_TIMEOUT_MS
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
    finally:
        lib.close()


def test_savepoint_first_stays_inside_the_transaction(tmp_path):
    """A SAVEPOINT that opens the session's transaction must not commit on
    RELEASE (pysqlite emits BEGIN only before DML)."""
    lib = Library.open(tmp_path / "lib")
    try:
        lib.session.commit()
        with lib.session.begin_nested():
            lib.session.add(Book(unique_id="sp", title="Savepoint"))
        lib.session.rollback()
        assert lib.session.query(Book).filter_by(unique_id="sp").count() == 0
    finally:
        lib.close()
    conn = sqlite3.connect(tmp_path / "lib" / "library.db")
    try:
        assert conn.execute("SELECT count(*) FROM books").fetchone()[0] == 0
    finally:
        conn.close()


def test_synchronous_normal_only_in_wal_mode(tmp_path):
    db = tmp_path / "x.db"
    conn = sqlite3.connect(db)
    try:
        db_session._on_connect(conn, None)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db_session._on_connect(conn, None)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        conn.close()


def test_read_only_open_creates_no_directories(tmp_path):
    """Opening a library for queries does not create files/ or covers/
    (audit book-A-P9); importing still does."""
    path = tmp_path / "lib"
    lib = Library.open(path)
    try:
        lib.stats()
        assert not (path / "files").exists()
        assert not (path / "covers").exists()
        lib.import_service  # first use of the import path
        assert (path / "files").is_dir()
        assert (path / "covers" / "thumbnails").is_dir()
    finally:
        lib.close()
