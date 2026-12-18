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


def test_rest_snippet_escapes_segment_text():
    """REST snippets carry no markup but <mark> (book-B-B24), on top of the
    shared helper, which does not escape."""
    from book_memex.server import _safe_snippet
    from book_memex.services.content_search import make_snippet

    text = 'intro <img src=x onerror="alert(1)"> then the zebra & friends'
    snip = _safe_snippet(make_snippet(text, '"zebra"'))
    assert "<img" not in snip
    assert "&lt;img" in snip
    assert "<mark>zebra</mark>" in snip
    assert "&amp; friends" in snip
    # No-match and no-token paths are escaped too.
    assert "<img" not in _safe_snippet(make_snippet(text, '"absent"'))
    assert "<img" not in _safe_snippet(make_snippet(text, ""))
    # Idempotent if the shared helper ever escapes by itself.
    assert _safe_snippet(snip) == snip
    # A token that is itself "mark" cannot smuggle a tag through.
    hostile = _safe_snippet(make_snippet("a mark here <b>x</b>", '"mark"'))
    assert "<b>" not in hostile and "&lt;b&gt;" in hostile


def test_rest_hits_match_shared_service(client_with_indexed_book):
    """REST content search is the shared service plus snippet escaping: same
    hits, same keys, same order, for both routes (one SQL for REST and MCP)."""
    from book_memex.server import _safe_snippet
    from book_memex.services.content_search import search_content
    from book_memex.core.fts import safe_fts_query

    client, book, lib = client_with_indexed_book
    q = safe_fts_query("Bayesian")
    for url, kwargs in (
        ("/api/search/content?q=Bayesian&limit=7", {"limit": 7}),
        (f"/api/books/{book.id}/search?q=Bayesian&limit=7", {"limit": 7, "book_id": book.id}),
    ):
        rest = client.get(url).json()
        shared = search_content(lib.session, q, **kwargs)
        assert rest, url
        assert [set(h) for h in rest] == [set(h) for h in shared]
        for r, s in zip(rest, shared):
            expected = dict(s, snippet=_safe_snippet(s["snippet"]))
            assert r == expected


def test_rest_search_escapes_hostile_segment(client_with_indexed_book):
    """A segment whose text carries markup comes back escaped over REST."""
    from sqlalchemy import text

    from book_memex.services.content_search import fts_has_content_column

    client, book, lib = client_with_indexed_book
    row = lib.session.execute(text(
        "SELECT bc.id FROM book_content bc JOIN files f ON f.id = bc.file_id "
        "WHERE f.book_id = :b ORDER BY bc.id LIMIT 1"), {"b": book.id}).first()
    hostile = 'zzhostile <script>alert(1)</script> <img src=x onerror="x()">'
    # A new library has the native FTS shape (heavy step
    # book_content_fts_columns runs at creation), whose update trigger
    # re-indexes the segment, so the snippet comes from FTS5 snippet().
    assert fts_has_content_column(lib.session)
    lib.session.execute(text("UPDATE book_content SET content = :c WHERE id = :i"),
                        {"c": hostile, "i": row[0]})
    lib.session.commit()
    hits = client.get("/api/search/content?q=zzhostile").json()
    assert hits
    snip = hits[0]["snippet"]
    assert "<script" not in snip and "<img" not in snip
    assert "&lt;script&gt;" in snip and "<mark>zzhostile</mark>" in snip
