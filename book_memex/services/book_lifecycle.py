"""Archive, restore and hard-delete a book: one implementation for the
Library API (CLI, REST) and the MCP ``archive_record`` / ``restore_record``
tools.

Soft delete (``archived_at``, convention C1) hides a book from default
queries but keeps its files, notes, sessions and personal metadata, so a
restore is lossless and its URI keeps resolving. A hard delete removes the
row (the cascade takes files, covers, identifiers, sessions and personal
metadata; notes survive, unlinked) and writes tombstones (contract C16)
for the book and the sessions it takes with it.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.soft_delete import archive as _archive_row
from ..core.soft_delete import restore as _restore_row
from ..db.models import Book
from .tombstones import record_tombstones

logger = logging.getLogger(__name__)


def archive_book(session: Session, book: Book) -> None:
    """Soft-delete *book* and commit. Idempotent (keeps the first time)."""
    _archive_row(session, book)
    session.commit()


def restore_book(session: Session, book: Book) -> None:
    """Clear *book*'s ``archived_at`` and commit (a no-op for a live book)."""
    if book.archived_at is not None:
        _restore_row(session, book)
        session.commit()


def hard_delete_book(
    session: Session,
    book: Book,
    *,
    library_path: Optional[Path] = None,
    delete_files: bool = False,
) -> None:
    """Delete *book*'s row (and, with *delete_files*, its files and covers
    under *library_path*), write tombstones, and commit."""
    book_id = book.id
    if delete_files and library_path is not None:
        for file in book.files:
            file_path = Path(library_path) / file.path
            if file_path.exists():
                file_path.unlink()
                logger.debug("Deleted file: %s", file_path)
        for cover in book.covers:
            cover_path = Path(library_path) / cover.path
            if cover_path.exists():
                cover_path.unlink()

    # Tombstones for the book and for the reading sessions the cascade takes
    # with it, in the same transaction. Marginalia survive, so none for them.
    record_tombstones(
        session,
        [(book.uri, "book")] + [(rs.uri, "reading") for rs in book.sessions],
    )
    session.delete(book)
    session.commit()
    # books_fts is not trigger-maintained: drop the orphaned row so it does
    # not consume LIMIT budget on every search.
    try:
        session.execute(text("DELETE FROM books_fts WHERE book_id = :bid"), {"bid": book_id})
        session.commit()
    except Exception:  # noqa: BLE001 - the FTS table may be absent
        session.rollback()
