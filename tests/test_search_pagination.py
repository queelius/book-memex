"""Metadata and lifecycle filters must run before ranked search pagination."""

from datetime import datetime

import pytest
from sqlalchemy import text

from book_memex.db.models import Book
from book_memex.library_db import Library


@pytest.fixture
def library(tmp_path):
    lib = Library.open(tmp_path / "library")
    yield lib
    lib.close()


def _add_book(library, name, *, language="en", archived=False):
    book = Book(
        unique_id=name, title="common", language=language,
        archived_at=datetime(2024, 1, 1) if archived else None,
    )
    library.session.add(book)
    library.session.flush()
    library.session.execute(text(
        "INSERT INTO books_fts (book_id, title, description, extracted_text) "
        "VALUES (:id, 'common', '', '')"
    ), {"id": book.id})
    return book


def test_metadata_filter_before_fts_limit(library):
    for index in range(5):
        _add_book(library, f"excluded-{index}", language="fr")
    _add_book(library, "selected", language="en")
    library.session.commit()

    assert [b.unique_id for b in library.search("common language:en", limit=1)] == ["selected"]


def test_archived_books_do_not_consume_result_limit(library):
    for index in range(5):
        _add_book(library, f"archived-{index}", archived=True)
    _add_book(library, "visible")
    library.session.commit()

    assert [b.unique_id for b in library.search("common", limit=1)] == ["visible"]


def test_filtered_pages_reach_each_result_once(library):
    for index in range(6):
        _add_book(library, f"excluded-{index}", language="fr")
    for index in range(3):
        _add_book(library, f"selected-{index}", language="en")
    library.session.commit()

    pages = [library.search("common language:en", limit=1, offset=i) for i in range(4)]
    assert [[b.unique_id for b in page] for page in pages] == [
        ["selected-0"], ["selected-1"], ["selected-2"], []
    ]


def test_fallback_search_keeps_lifecycle_filter_and_offset(library, monkeypatch):
    from book_memex import library_db

    _add_book(library, "archived", archived=True)
    _add_book(library, "first")
    _add_book(library, "second")
    library.session.commit()

    def fail_to_parse(query):
        raise ValueError("parser failure")

    monkeypatch.setattr(library_db, "parse_search_query", fail_to_parse)
    assert [b.unique_id for b in library.search("common", limit=1, offset=1)] == ["second"]


def test_invalid_filter_does_not_become_unfiltered_listing(library):
    _add_book(library, "visible")
    library.session.commit()
    assert library.search("rating:invalid") == []
