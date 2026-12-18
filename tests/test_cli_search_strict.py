"""`query search --strict` exits 2 on an unknown field, and user text with
rich markup is shown as written (closure 2026-12-18, review F1 handoff).
Synthetic data only.
"""
from __future__ import annotations

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.models import Book
from book_memex.library_db import Library

runner = CliRunner()


@pytest.fixture
def search_lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    lib.session.add(Book(unique_id="u1", title="Graph [/] Theory", language="en"))
    lib.session.commit()
    from book_memex.services.text_extraction import reindex_book_metadata

    for b in lib.session.query(Book).all():
        reindex_book_metadata(lib.session, b.id)
    lib.session.commit()
    path = lib.library_path
    lib.close()
    return path


def test_unknown_field_is_text_by_default_and_an_error_with_strict(search_lib):
    r = runner.invoke(app, ["query", "search", "auther:knuth", str(search_lib)])
    assert r.exit_code == 0, r.output
    assert "No results found" in r.stdout

    r = runner.invoke(app, ["query", "search", "auther:knuth", str(search_lib), "--strict"])
    assert r.exit_code == 2
    assert r.stdout == ""
    assert "unknown search field 'auther'" in r.stderr

    r = runner.invoke(app, ["query", "search", "title:graph", str(search_lib), "--strict"])
    assert r.exit_code == 0, r.output


@pytest.mark.parametrize("query", ["[/]", "graph"])
def test_markup_in_queries_and_titles_is_shown_as_written(search_lib, query):
    r = runner.invoke(app, ["query", "search", query, str(search_lib)])
    assert r.exit_code == 0, r.output
    if query == "graph":
        assert "Graph [/] Theory" in r.stdout
    else:
        assert "[/]" in r.stdout
