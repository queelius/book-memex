"""REST and OPDS search treat an unknown ``field:`` as text (review F1).

``Library.search`` raised ``SearchSyntaxError`` for any ``word:word`` token
that was not a known field, and neither ``/api/search`` nor
``/opds/search`` caught it, so a pasted URL or ``re:frame`` was an HTTP 500.
Both endpoints call ``lib.search(q)``; its lenient default makes the token a
text search. These tests drive the real endpoints (they do not edit them).
"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from book_memex import opds
from book_memex.db.models import Book
from book_memex.library_db import Library
from book_memex.server import app, set_library
from book_memex.services.text_extraction import reindex_book_metadata


@pytest.fixture
def library(tmp_path: Path):
    lib = Library.open(tmp_path / "library")
    for uid, title in [("re", "Re:Frame essays"),
                       ("url", "Notes on http://example.com links"),
                       ("plain", "A plain book")]:
        book = Book(unique_id=uid, title=title)
        lib.session.add(book)
        lib.session.flush()
        reindex_book_metadata(lib.session, book.id)
    lib.session.commit()
    yield lib
    lib.close()


@pytest.mark.parametrize("q, expected", [
    ("re:frame", ["Re:Frame essays"]),
    ("http://example.com", ["Notes on http://example.com links"]),
    ("isbn:123", []),
])
def test_api_search_unknown_field_is_text(library, q, expected):
    set_library(library)
    response = TestClient(app).get("/api/search", params={"q": q})
    assert response.status_code == 200
    assert sorted(b["title"] for b in response.json()) == expected


@pytest.mark.parametrize("q, title", [
    ("re:frame", "Re:Frame essays"),
    ("http://x", None),
])
def test_opds_search_unknown_field_is_text(library, q, title):
    opds.set_library(library)
    response = TestClient(app).get("/opds/search", params={"q": q})
    assert response.status_code == 200
    if title:
        assert title in response.text
    else:
        assert "<entry>" not in response.text
