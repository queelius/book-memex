"""Library paths containing URL metacharacters (book-A-M1, audit 2026-12-17).

The SQLAlchemy URL and the read-only SQLite URI used to be built with
f-strings. A ``#`` in the library path started a URI fragment (dropping
``?mode=ro`` so ``execute_sql`` opened, and created, a stray read-write DB),
and a ``?`` made ``Library.open`` write the database into the parent
directory under a truncated name.
"""
import sqlite3
from pathlib import Path

import pytest

from book_memex.db.models import Book
from book_memex.db.session import sqlite_url
from book_memex.library_db import Library
from book_memex.mcp.sql_executor import readonly_uri
from book_memex.mcp.tools import execute_sql_impl

AWKWARD_NAMES = ["Books #1", "lib?x", "a%20b", "50% off", "q?a#b%c"]


@pytest.mark.parametrize("name", AWKWARD_NAMES)
def test_library_open_and_execute_sql_with_awkward_path(tmp_path, name):
    lib_dir = tmp_path / name
    lib = Library.open(lib_dir)
    try:
        lib.session.add(Book(unique_id="u1", title="One"))
        lib.session.commit()

        # The database lives exactly where the library says it does.
        assert lib.db_path == lib_dir / "library.db"
        assert lib.db_path.is_file()

        result = execute_sql_impl(lib.db_path, "SELECT count(*) FROM books")
        assert result.get("error") is None, result
        assert result["rows"] == [[1]]
    finally:
        lib.close()

    # Nothing was created next to the library directory: no stray DB under
    # a truncated name, no empty file from a read-write open.
    assert sorted(p.name for p in tmp_path.iterdir()) == [name]


def test_readonly_uri_is_really_read_only(tmp_path):
    db = tmp_path / "x #1?y%" / "library.db"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()

    ro = sqlite3.connect(readonly_uri(db), uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro.execute("INSERT INTO t VALUES (1)")
    finally:
        ro.close()


def test_readonly_uri_does_not_create_missing_db(tmp_path):
    missing = tmp_path / "no #such" / "library.db"
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(readonly_uri(missing), uri=True).execute("SELECT 1")
    assert not missing.parent.exists()


def test_sqlite_url_keeps_path_verbatim(tmp_path):
    path = tmp_path / "a?b#c%d" / "library.db"
    assert sqlite_url(path).database == str(path)


@pytest.mark.parametrize("name", AWKWARD_NAMES)
def test_sql_selector_view_with_awkward_path(tmp_path, name):
    """The views DSL ``{sql: ...}`` selector opens its own read-only
    connection; it must use the same path-safe URI as execute_sql."""
    from book_memex.views.dsl import ViewEvaluator

    lib_dir = tmp_path / name
    lib = Library.open(lib_dir)
    try:
        lib.session.add(Book(unique_id="u1", title="One"))
        lib.session.commit()

        result = ViewEvaluator(lib.session).evaluate(
            {"select": {"sql": "SELECT id FROM books"}}
        )
        assert [tb.book.title for tb in result] == ["One"]
    finally:
        lib.close()

    # No stray read-write DB under a truncated name next to the library.
    assert sorted(p.name for p in tmp_path.iterdir()) == [name]
