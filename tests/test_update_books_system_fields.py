"""update_books refuses archived_at and changed_at (closure 2026-12-18).

The lifecycle goes through archive_record / restore_record (contract C18),
which keep the first archive time; changed_at is the C16 change cursor the
archive stamps on every write. Synthetic data only.
"""
from __future__ import annotations

import pytest

from book_memex.db.models import Book
from book_memex.library_db import Library


@pytest.mark.parametrize("field, value, says", [
    ("archived_at", "2026-01-01T00:00:00Z", "archive_record"),
    ("changed_at", "2000-01-01T00:00:00Z", "change cursor"),
])
def test_update_books_refuses_system_fields(tmp_path, field, value, says):
    from book_memex.mcp.tools import update_books_impl

    lib = Library.open(tmp_path / "lib")
    try:
        book = Book(unique_id="u1", title="T")
        lib.session.add(book)
        lib.session.commit()
        out = update_books_impl(lib.session, {book.uri: {field: value, "title": "New"}})
        assert out["updated"] == []
        assert says in out["errors"][book.uri]
        lib.session.expire_all()
        fresh = lib.session.get(Book, book.id)
        assert fresh.archived_at is None and fresh.title == "T"
        # other fields still work
        assert update_books_impl(lib.session, {book.uri: {"title": "New"}})["updated"] == [book.uri]
    finally:
        lib.close()


def test_get_schema_tip_and_archive_record_remain_the_path(tmp_path):
    from book_memex.mcp.tools import archive_record_impl, restore_record_impl

    lib = Library.open(tmp_path / "lib")
    try:
        book = Book(unique_id="u1", title="T")
        lib.session.add(book)
        lib.session.commit()
        first = archive_record_impl(lib.session, uri=book.uri)["archived_at"]
        assert archive_record_impl(lib.session, uri=book.uri)["archived_at"] == first
        assert restore_record_impl(lib.session, uri=book.uri)["archived_at"] is None
    finally:
        lib.close()
