"""Integration tests for /api/books/{id}/search and /api/search/content."""
import tempfile
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from book_memex.library_db import Library
from book_memex.server import app, set_library


@pytest.fixture
def client_with_indexed_book(sample_epub):
    temp_dir = Path(tempfile.mkdtemp())
    lib = Library.open(temp_dir)
    dest = lib.library_path / "a.epub"
    shutil.copy(sample_epub, dest)
    book = lib.add_book(dest, metadata={"title": "A", "creators": ["X"]}, extract_text=True)
    set_library(lib)
    with TestClient(app) as client:
        yield client, book, lib
    lib.close()
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_within_book_search_returns_hits(client_with_indexed_book):
    client, book, _ = client_with_indexed_book
    r = client.get(f"/api/books/{book.id}/search?q=Bayesian")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    assert len(data) >= 1
    top = data[0]
    assert "snippet" in top
    assert "segment_type" in top
    assert "segment_index" in top
    assert "anchor" in top
    assert "fragment" in top
    assert top["fragment"].startswith("epubcfi(") or top["fragment"].startswith("page=")


def test_within_book_search_empty_query_returns_400(client_with_indexed_book):
    client, book, _ = client_with_indexed_book
    r = client.get(f"/api/books/{book.id}/search?q=")
    assert r.status_code == 400


def test_within_book_search_limit(client_with_indexed_book):
    client, book, _ = client_with_indexed_book
    r = client.get(f"/api/books/{book.id}/search?q=a&limit=1")
    assert r.status_code == 200
    assert len(r.json()) <= 1


def test_cross_library_content_search(client_with_indexed_book):
    client, book, _ = client_with_indexed_book
    r = client.get("/api/search/content?q=Bayesian")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    assert len(data) >= 1
    top = data[0]
    assert top["book_id"] == book.id
    assert top["book_uri"].startswith("book-memex://book/")
    assert "fragment" in top


def test_cross_library_search_no_matches_empty(client_with_indexed_book):
    client, _, _ = client_with_indexed_book
    r = client.get("/api/search/content?q=xenomorph_never_present")
    assert r.status_code == 200
    assert r.json() == []


def test_content_search_excludes_archived_book(client_with_indexed_book):
    """A soft-deleted book's segments are not searchable (book-B-B6)."""
    client, book, lib = client_with_indexed_book
    assert client.get("/api/search/content?q=Bayesian").json()
    lib.delete_book(book.id)  # soft delete
    assert client.get("/api/search/content?q=Bayesian").json() == []
    assert client.get(f"/api/books/{book.id}/search?q=Bayesian").json() == []


@pytest.mark.parametrize("limit", [-1, 0, 501])
def test_content_search_limit_is_bounded(client_with_indexed_book, limit):
    """limit=-1 used to mean "no limit" to SQLite (book-B-B24)."""
    client, book, _ = client_with_indexed_book
    assert client.get(f"/api/search/content?q=Bayesian&limit={limit}").status_code == 422
    assert client.get(f"/api/books/{book.id}/search?q=Bayesian&limit={limit}").status_code == 422


def test_make_snippet_escapes_segment_text():
    from book_memex.server import _make_snippet

    text = 'intro <img src=x onerror="alert(1)"> then the zebra & friends'
    snip = _make_snippet(text, '"zebra"')
    assert "<img" not in snip
    assert "&lt;img" in snip
    assert "<mark>zebra</mark>" in snip
    assert "&amp; friends" in snip
    # No-match and no-token paths are escaped too.
    assert "<img" not in _make_snippet(text, '"absent"')
    assert "<img" not in _make_snippet(text, "")
