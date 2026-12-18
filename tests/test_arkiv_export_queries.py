"""The arkiv exporter batch-loads identifiers and reading sessions' books
(audit book-A-P8): its statement count does not grow with the library.
Synthetic data only.
"""
from __future__ import annotations

from sqlalchemy import event

from book_memex.db.models import Book, Identifier, ReadingSession
from book_memex.library_db import Library


def test_arkiv_export_query_count_does_not_grow_with_the_library(tmp_path):
    from book_memex.exports.arkiv import export_arkiv
    from book_memex.services.reading_session_service import ReadingSessionService

    def statements(n: int) -> int:
        lib = Library.open(tmp_path / f"lib{n}")
        try:
            for i in range(n):
                book = Book(unique_id=f"b{n}-{i}", title=f"Book {i}")
                lib.session.add(book)
                lib.session.flush()
                lib.session.add(Identifier(book_id=book.id, scheme="isbn", value=f"97800000{i:05d}"))
                lib.session.commit()
                ReadingSessionService(lib.session).start(book.id)
            lib.session.expire_all()
            seen = []
            engine = lib.session.get_bind()
            listener = lambda *a, **k: seen.append(a[2])  # noqa: E731
            event.listen(engine, "before_cursor_execute", listener)
            try:
                export_arkiv(lib, tmp_path / f"out{n}")
            finally:
                event.remove(engine, "before_cursor_execute", listener)
            assert lib.session.query(ReadingSession).count() == n
            return len(seen)
        finally:
            lib.close()

    assert statements(3) == statements(12)
