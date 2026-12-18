"""Archive, restore and hard-delete a book: one implementation for the
Library API (CLI, REST) and the MCP ``archive_record`` / ``restore_record``
tools.

Soft delete (``archived_at``, convention C1) hides a book from default
queries but keeps its files, notes, sessions and personal metadata, so a
restore is lossless and its URI keeps resolving. A hard delete removes the
row (the cascade takes files, covers, identifiers, sessions and personal
metadata) and writes tombstones (contract C16) for the book, the sessions
it takes with it and the merged-away ids that resolved to it. Notes
survive: each keeps the book's URI in ``orphan_book_uris`` (book-A-B15)
and is re-linked if the book is imported again.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from sqlalchemy import String, cast, text
from sqlalchemy.orm import Session

from ..core.soft_delete import archive as _archive_row
from ..core.soft_delete import restore as _restore_row
from ..core.uri import build_book_uri
from ..db.models import Book, BookAlias, Marginalia, utc_now
from .tombstones import record_tombstones

logger = logging.getLogger(__name__)


def archive_book(session: Session, book: Book) -> None:
    """Soft-delete *book* and commit. Idempotent (keeps the first time);
    a first archive bumps ``updated_at`` (contract C16)."""
    if book.archived_at is None:
        _archive_row(session, book)
        book.updated_at = utc_now()
    session.commit()


def restore_book(session: Session, book: Book) -> None:
    """Clear *book*'s ``archived_at`` and commit (a no-op for a live book);
    a restore bumps ``updated_at`` (contract C16)."""
    if book.archived_at is not None:
        _restore_row(session, book)
        book.updated_at = utc_now()
        session.commit()


def remember_orphans(session: Session, book: Book) -> None:
    """Record *book*'s URI on every note linked to it, before the book row
    (and with it the link rows) is deleted. No commit."""
    uri = book.uri
    for note in list(book.marginalia):
        orphans = list(note.orphan_book_uris or [])
        if uri not in orphans:
            orphans.append(uri)
            note.orphan_book_uris = orphans


def relink_orphans(session: Session, book: Book) -> int:
    """Link *book* to the notes that name its URI in ``orphan_book_uris``
    (a hard-deleted book imported again). Returns how many were re-linked.
    No commit."""
    uri = book.uri
    pattern = f'%"{uri}"%'
    candidates = (
        session.query(Marginalia)
        .filter(Marginalia.orphan_book_uris.isnot(None))
        .filter(cast(Marginalia.orphan_book_uris, String).like(pattern))
        .all()
    )
    count = 0
    for note in candidates:
        orphans = list(note.orphan_book_uris or [])
        if uri not in orphans:
            continue
        orphans.remove(uri)
        note.orphan_book_uris = orphans or None
        if book not in note.books:
            note.books.append(book)
        count += 1
    if count:
        session.flush()
    return count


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

    # Tombstones for the book, for the reading sessions the cascade takes
    # with it, and for merged-away ids that resolved to it, in the same
    # transaction. Marginalia survive, so none for them.
    aliases = session.query(BookAlias).filter(BookAlias.book_id == book_id).all()
    record_tombstones(
        session,
        [(book.uri, "book")]
        + [(rs.uri, "reading") for rs in book.sessions]
        + [(build_book_uri(a.alias_unique_id), "book") for a in aliases],
    )
    remember_orphans(session, book)
    for alias in aliases:
        session.delete(alias)
    session.delete(book)
    session.commit()
    # books_fts is not trigger-maintained: drop the orphaned row so it does
    # not consume LIMIT budget on every search.
    try:
        session.execute(text("DELETE FROM books_fts WHERE book_id = :bid"), {"bid": book_id})
        session.commit()
    except Exception:  # noqa: BLE001 - the FTS table may be absent
        session.rollback()
