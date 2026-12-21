"""Content search and segment tools respect book and file soft delete.

Audit 2026-12-17, book-A-B9 (and the content-search part of book-B-B6):
the content-search SQL filtered only ``book_content.archived_at``, so text
from a soft-deleted book still surfaced in library-wide search, and
``get_segments`` / ``get_segment`` returned its segments.
"""
import pytest

from book_memex.db.models import Book, BookContent, File
from book_memex.library_db import Library
from book_memex.mcp import tools as T
from book_memex.services.content_search import (
    ACTIVE_CONTENT_SQL, content_search_sql, search_content,
)

SENTINEL = "zebracorn"


@pytest.fixture
def lib_two_books(tmp_path):
    lib = Library.open(tmp_path / "lib")
    s = lib.session
    ids = []
    for uid in ("live", "gone"):
        b = Book(unique_id=uid, title=uid.title())
        s.add(b)
        s.flush()
        f = File(book_id=b.id, path=f"files/{uid}.pdf", format="pdf", file_hash=uid)
        s.add(f)
        s.flush()
        s.add(BookContent(
            file_id=f.id, content=f"the quick {SENTINEL} jumps in {uid}",
            segment_type="page", segment_index=0, anchor={"page": 1},
            extractor_version="v", extraction_status="ok",
        ))
        ids.append(b.id)
    s.commit()
    yield lib, ids[0], ids[1]
    lib.close()


def _uris(hits):
    return sorted(h["book_uri"] for h in hits)


def test_library_search_hides_soft_deleted_book(lib_two_books):
    lib, live, gone = lib_two_books
    s = lib.session
    assert _uris(T.search_content_impl(s, query=SENTINEL)["hits"]) == [
        "book-memex://book/gone", "book-memex://book/live",
    ]

    lib.delete_book(gone)  # soft

    assert _uris(T.search_content_impl(s, query=SENTINEL)["hits"]) == ["book-memex://book/live"]
    assert _uris(T.search_content_impl(s, query=SENTINEL, include_archived=True)["hits"]) == [
        "book-memex://book/gone", "book-memex://book/live",
    ]


def test_book_search_and_segments_hide_soft_deleted_book(lib_two_books):
    lib, live, gone = lib_two_books
    s = lib.session
    live_uri, gone_uri = "book-memex://book/live", "book-memex://book/gone"
    lib.delete_book(gone)

    assert T.search_content_impl(s, book_uri=gone_uri, query=SENTINEL)["hits"] == []
    assert T.get_segments_impl(s, book_uri=gone_uri)["segments"] == []

    # Opt-in still reaches it (the record itself keeps resolving).
    assert len(T.search_content_impl(s, book_uri=gone_uri, query=SENTINEL, include_archived=True)["hits"]) == 1
    segs = T.get_segments_impl(s, book_uri=gone_uri, include_archived=True)["segments"]
    assert len(segs) == 1 and SENTINEL in segs[0]["text"]

    # The live book is unaffected.
    assert len(T.get_segments_impl(s, book_uri=live_uri)["segments"]) == 1


def test_soft_deleted_file_is_hidden(lib_two_books):
    lib, live, gone = lib_two_books
    s = lib.session
    f = s.query(File).filter_by(book_id=gone).one()
    from book_memex.core.soft_delete import archive
    archive(s, f)
    s.commit()

    assert _uris(T.search_content_impl(s, query=SENTINEL)["hits"]) == ["book-memex://book/live"]
    assert T.get_segments_impl(s, book_uri="book-memex://book/gone")["segments"] == []


def test_shared_sql_carries_the_active_predicate():
    for by_book in (True, False):
        assert ACTIVE_CONTENT_SQL in content_search_sql(by_book=by_book)
        assert ACTIVE_CONTENT_SQL not in content_search_sql(by_book=by_book, include_archived=True)


def test_hit_shape(lib_two_books):
    """The 2026-12 shape plus ``uri`` (contract v2): the book URI with the
    passage fragment, which get_record resolves."""
    lib, live, gone = lib_two_books
    (hit,) = search_content(lib.session, SENTINEL, book_id=live)
    assert set(hit) == {
        "content_id", "book_id", "book_uri", "uri", "segment_type", "segment_index",
        "title", "anchor", "fragment", "snippet", "rank",
    }
    assert hit["fragment"] == "page=1"
    assert hit["uri"] == hit["book_uri"] + "#page=1"
    assert f"<mark>{SENTINEL}</mark>" in hit["snippet"]
