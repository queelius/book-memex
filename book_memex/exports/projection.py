"""Soft-delete projection rules shared by the exporters (audit book-B-B6).

Archived (soft-deleted) books must not leak through notes and reading
sessions that point at them. The rules differ by surface:

* **Publication** (html-app, ``export html``): a note whose every linked book
  is archived is dropped; references to archived books are stripped from the
  rest. Collection-level notes (no linked book at all) are kept: they were
  never attached to a book, so there is nothing archived to hide.
* **Interchange** (arkiv): the note is user-authored text and is always kept,
  with references to archived books stripped. Dropping it would lose authored
  data on an arkiv round trip.

In both cases the emitted ``scope`` is recomputed from the links that remain,
so it never hints at a hidden book.
"""

from __future__ import annotations

from typing import List, Optional

__all__ = [
    "active_books_of",
    "scope_for",
    "published_note_books",
    "session_is_active",
]


def active_books_of(note) -> List:
    """The note's linked books that are not archived, in link order."""
    return [b for b in (note.books or []) if b.archived_at is None]


def scope_for(note, books: List) -> str:
    """Marginalia scope derived from ``books`` instead of all of ``note.books``.

    Mirrors :attr:`book_memex.db.models.Marginalia.scope`.
    """
    has_location = note.page_number is not None or note.position is not None
    if not books:
        return "collection_note"
    if len(books) == 1:
        return "highlight" if has_location else "book_note"
    return "cross_book_note"


def published_note_books(note) -> Optional[List]:
    """Active linked books for a publication surface, or ``None`` to drop.

    ``None`` means the note was attached to books and all of them are archived.
    A collection-level note (no links) returns ``[]`` and is kept.
    """
    linked = list(note.books or [])
    active = [b for b in linked if b.archived_at is None]
    if linked and not active:
        return None
    return active


def session_is_active(reading_session) -> bool:
    """A reading session is exportable unless its book is archived."""
    book = reading_session.book
    return book is None or book.archived_at is None
