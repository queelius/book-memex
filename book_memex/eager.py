"""Batch-load the relationships a serialized book needs (audit book-B-P1).

``authors``, ``subjects``, ``tags`` and ``marginalia`` are ``lazy='selectin'``
on the model already. ``files``, ``covers``, ``personal``, ``identifiers`` and
``contributors`` are plain lazy loads, so serializing N books issued about 2N
extra queries (``/api/books?limit=50``: 156 statements; ``export json`` on
5,000 books: 10,067). :func:`preload_books` fetches them for a whole list in
a handful of ``SELECT ... WHERE book_id IN (...)`` queries.

Shared by the REST listing, OPDS and the exporters. It only reads.
"""

from __future__ import annotations

from typing import Iterable, List, Sequence

from sqlalchemy.orm import Session, selectinload

from .db.models import Book

__all__ = ["BOOK_LOAD_OPTIONS", "preload_books"]

#: Loader options for every relationship the serializers touch.
BOOK_LOAD_OPTIONS = (
    selectinload(Book.files),
    selectinload(Book.covers),
    selectinload(Book.personal),
    selectinload(Book.identifiers),
    selectinload(Book.contributors),
)

# Books per IN (...) batch: well below SQLite's bound-variable limit.
_CHUNK = 500


def preload_books(session: Session, books: Sequence[Book] | Iterable[Book]) -> List[Book]:
    """Load the lazy relationships of ``books`` in batches; return them as a list.

    The books stay the same objects (same identity map); attributes that are
    already loaded are not refreshed.
    """
    books = list(books)
    ids = [b.id for b in books if b is not None and b.id is not None]
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        session.query(Book).filter(Book.id.in_(chunk)).options(*BOOK_LOAD_OPTIONS).all()
    return books
