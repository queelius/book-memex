"""`query sql` runs through the shared bounded runner, arkiv.kit.sql
(contract C12; Wave 1 leftover book-B-B12): CTEs and read PRAGMAs work,
assignments do not, --timeout bounds the wall clock, and json/csv reach
stdout verbatim. Synthetic data only.
"""

import json

import pytest
from typer.testing import CliRunner

from book_memex.cli import app as cli_app
from book_memex.db.models import Book
from book_memex.library_db import Library

runner = CliRunner()


@pytest.fixture
def small_lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    for i in range(8):  # 5 English books, 3 German
        lib.session.add(Book(unique_id=f"q{i}", title=f"T{i}", language="de" if i % 3 == 0 else "en"))
    lib.session.commit()
    path = lib.library_path
    lib.close()
    return path


def test_query_sql_accepts_cte_and_pragma(small_lib):
    r = runner.invoke(cli_app, ["query", "sql",
                                "WITH en AS (SELECT id FROM books WHERE language = 'en') "
                                "SELECT COUNT(*) AS n FROM en", str(small_lib), "--format", "json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout[: r.stdout.rindex("]") + 1]) == [{"n": 5}]
    r = runner.invoke(cli_app, ["query", "sql", "PRAGMA table_info(books)", str(small_lib),
                                "--format", "json"])
    assert r.exit_code == 0, r.output
    assert '"name": "unique_id"' in r.stdout
    r = runner.invoke(cli_app, ["query", "sql", "PRAGMA user_version = 7", str(small_lib)])
    assert r.exit_code == 1


def test_query_sql_csv_is_not_wrapped_or_marked_up(small_lib):
    long = "x" * 300
    r = runner.invoke(cli_app, ["query", "sql",
                                f"SELECT '{long}' AS a, '[bold]b[/bold]' AS b", str(small_lib),
                                "--format", "csv"])
    assert r.exit_code == 0, r.output
    lines = r.stdout.splitlines()
    assert lines[0] == "a,b"
    assert lines[1] == f"{long},[bold]b[/bold]"


def test_query_sql_timeout(small_lib):
    r = runner.invoke(cli_app, ["query", "sql",
                                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
                                "SELECT i FROM n", str(small_lib), "--timeout", "0.3",
                                "--limit", "100000000", "--format", "csv"])
    # Rows found before the deadline are printed, with a warning on stderr;
    # or, if none were, a clean error.
    if r.exit_code == 0:
        assert "--timeout" in r.stderr
    else:
        assert "deadline" in r.output
