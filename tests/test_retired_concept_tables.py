"""The retired knowledge-graph tables (concepts, book_concepts,
concept_relations) are dropped only by `lib migrate`, only when all three are
empty, and after its snapshot (audit book-B D3; closure 2026-12-18).

Synthetic libraries only.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import text
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.heavy_migrations import (
    HEAVY_STEPS,
    RETIRED_CONCEPT_TABLES,
    RetiredTablesNotEmptyError,
)
from book_memex.db.migrations import run_all_migrations
from book_memex.db.models import Book
from book_memex.library_db import Library

runner = CliRunner()

# The tables as the removed ORM models created them (git show 1e938cd:book_memex/db/models.py).
_OLD_DDL = """
CREATE TABLE concepts (
    id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL UNIQUE, description TEXT,
    concept_type VARCHAR(50), importance_score FLOAT, created_at DATETIME NOT NULL);
CREATE TABLE book_concepts (
    id INTEGER PRIMARY KEY,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    concept_id INTEGER NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    page_references JSON, quote_examples JSON, confidence_score FLOAT,
    CONSTRAINT uix_book_concept UNIQUE (book_id, concept_id));
CREATE TABLE concept_relations (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    relation_type VARCHAR(50) NOT NULL, strength FLOAT,
    evidence_book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
    CONSTRAINT uix_concept_relation UNIQUE (source_id, target_id, relation_type));
"""


def _tables(db: Path) -> set:
    conn = sqlite3.connect(db)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def _legacy_library(path: Path) -> Path:
    """A library whose concept tables still exist and whose drop step is
    pending, as on a library created before December 2026."""
    lib = Library.open(path)
    lib.session.add(Book(unique_id="b1", title="One"))
    lib.session.commit()
    lib.close()
    conn = sqlite3.connect(path / "library.db")
    conn.executescript(_OLD_DDL)
    conn.execute("DELETE FROM heavy_migrations WHERE name = 'drop_concept_tables'")
    conn.commit()
    conn.close()
    return path


def test_a_new_library_has_no_concept_tables(tmp_path):
    lib = Library.open(tmp_path / "lib")
    lib.close()
    assert not set(RETIRED_CONCEPT_TABLES) & _tables(tmp_path / "lib" / "library.db")
    conn = sqlite3.connect(tmp_path / "lib" / "library.db")
    done = {r[0] for r in conn.execute("SELECT name FROM heavy_migrations")}
    conn.close()
    assert "drop_concept_tables" in done


def test_opening_never_drops_them(tmp_path):
    path = _legacy_library(tmp_path / "lib")
    lib = Library.open(path)
    lib.close()
    assert set(RETIRED_CONCEPT_TABLES) <= _tables(path / "library.db")


def test_lib_migrate_snapshots_then_drops_empty_tables(tmp_path):
    path = _legacy_library(tmp_path / "lib")
    r = runner.invoke(app, ["lib", "migrate", str(path)])
    assert r.exit_code == 0, r.output
    assert "drop_concept_tables" in r.output
    assert not set(RETIRED_CONCEPT_TABLES) & _tables(path / "library.db")
    # the snapshot taken before the step still has them
    (snap,) = (path / "backups").glob("library.pre-migrate-*.db")
    assert set(RETIRED_CONCEPT_TABLES) <= _tables(snap)
    r = runner.invoke(app, ["lib", "migrate", "--check", str(path)])
    assert "drop_concept_tables" not in r.output


@pytest.mark.parametrize("table, row", [
    ("concepts", "INSERT INTO concepts (id, name, created_at) VALUES (1, 'x', '2026-01-01')"),
    ("concept_relations",
     "INSERT INTO concept_relations (source_id, target_id, relation_type) VALUES (7, 8, 'supports')"),
])
def test_a_row_in_any_of_them_keeps_all_three(tmp_path, table, row):
    path = _legacy_library(tmp_path / "lib")
    conn = sqlite3.connect(path / "library.db")
    conn.execute(row)  # foreign keys are off on this raw connection
    conn.commit()
    conn.close()

    with pytest.raises(RetiredTablesNotEmptyError, match=f"{table}: 1"):
        run_all_migrations(path, snapshot=False)
    assert set(RETIRED_CONCEPT_TABLES) <= _tables(path / "library.db")
    conn = sqlite3.connect(path / "library.db")
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    done = {r[0] for r in conn.execute("SELECT name FROM heavy_migrations")}
    conn.close()
    # the other steps are applied; this one stays pending for the next run
    assert {s.name for s in HEAVY_STEPS} - done == {"drop_concept_tables"}

    r = runner.invoke(app, ["lib", "migrate", "--no-backup", str(path)])
    assert r.exit_code == 1
    assert "nothing was dropped" in r.output
    assert "lib migrate <library>" in r.output


def test_books_still_merge_and_delete_before_the_drop(tmp_path):
    """Until `lib migrate` runs, the old tables (with their foreign keys) are
    still there; merging and deleting books must keep working without the
    removed models, and a link row follows a merged book."""
    path = _legacy_library(tmp_path / "lib")
    lib = Library.open(path)
    try:
        other = Book(unique_id="b2", title="Two")
        lib.session.add(other)
        lib.session.commit()
        lib.session.execute(
            text("INSERT INTO concepts (id, name, created_at) VALUES (1, 'c', '2026-01-01')")
        )
        lib.session.execute(
            text("INSERT INTO book_concepts (book_id, concept_id) VALUES (:b, 1)"),
            {"b": other.id},
        )
        lib.session.commit()
        survivor = lib.session.query(Book).filter_by(unique_id="b1").one()
        lib.merge_books(survivor.id, [other.id])
        conn = sqlite3.connect(path / "library.db")
        assert conn.execute("SELECT book_id FROM book_concepts").fetchall() == [(survivor.id,)]
        conn.close()
        lib.delete_book(survivor.id, hard=True)
        conn = sqlite3.connect(path / "library.db")
        # the database's ON DELETE CASCADE removed the link with the book
        assert conn.execute("SELECT COUNT(*) FROM book_concepts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 0
        conn.close()
    finally:
        lib.close()


def test_migrate_refusal_prints_its_message_without_a_traceback(tmp_path):
    """An expected refusal (non-empty retired tables) is one message; only
    an unexpected error gets the logged traceback."""
    path = _legacy_library(tmp_path / "lib")
    conn = sqlite3.connect(path / "library.db")
    conn.execute("INSERT INTO concepts (id, name, created_at) VALUES (1, 'x', '2026-01-01')")
    conn.commit()
    conn.close()
    r = runner.invoke(app, ["lib", "migrate", "--no-backup", str(path)])
    assert r.exit_code == 1
    assert "Error during migration: the retired concept tables hold rows" in r.output
    assert "Traceback" not in r.output and "Migration failed" not in r.output


@pytest.mark.parametrize("make", ["foreign", "missing"])
def test_migrate_refuses_a_path_that_is_not_a_library(tmp_path, make):
    """`lib migrate` on somebody else's SQLite file wrote schema_versions,
    tags and book_tags into it before failing on the missing books table."""
    lib_dir = tmp_path / "lib"
    if make == "foreign":
        lib_dir.mkdir()
        conn = sqlite3.connect(lib_dir / "library.db")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.commit()
        conn.close()
        before = (lib_dir / "library.db").read_bytes()
    r = runner.invoke(app, ["lib", "migrate", "--no-backup", str(lib_dir)])
    assert r.exit_code == 1
    if make == "foreign":
        assert "not a book-memex library" in r.output
        assert (lib_dir / "library.db").read_bytes() == before
        assert _tables(lib_dir / "library.db") == {"notes"}
    else:
        assert "`book-memex lib init <path>`" in r.output
        assert not lib_dir.exists()
