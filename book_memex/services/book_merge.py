"""Authored data a book merge must carry from the source book to the target.

Shared by ``Library.merge_books`` and the MCP ``update_books`` ``merge_into``
path, which otherwise move children independently. Reviews and per-view
overrides are authored data; before 2026-12 neither merge path moved them, so
a reviewed book could not be merged at all and view overrides were dropped by
the ``ON DELETE CASCADE`` when the source row was deleted (audit 2026-12-17,
book-A-B4). The rest of the merge (files, identifiers, personal metadata,
aliases) is still per-path; unifying it is planned work (book-A-B16).
"""
from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.orm import Session

from book_memex.db.models import Review, ViewOverride

_OVERRIDE_FIELDS = ("title", "description", "position")


def move_reviews_and_view_overrides(session: Session, source_id: int, target_id: int) -> None:
    """Re-point the source book's reviews and view overrides at the target.

    Reviews move with a SQL UPDATE, like the other 1:N children, so the
    source's in-memory ``reviews`` collection cannot cascade-delete them
    (the caller expires the source before deleting it). A view override
    moves unless the target already has one in the same view (one override
    per view and book); then the target keeps its values and gains any
    field only the source had set, and the source's row is dropped.
    No commit; the caller owns the transaction.
    """
    session.execute(
        update(Review).where(Review.book_id == source_id).values(book_id=target_id)
    )

    source_overrides = (
        session.query(ViewOverride).filter(ViewOverride.book_id == source_id).all()
    )
    for override in source_overrides:
        existing = (
            session.query(ViewOverride)
            .filter(
                ViewOverride.view_id == override.view_id,
                ViewOverride.book_id == target_id,
            )
            .first()
        )
        if existing is None:
            override.book_id = target_id
            continue
        for field in _OVERRIDE_FIELDS:
            if getattr(existing, field) is None and getattr(override, field) is not None:
                setattr(existing, field, getattr(override, field))
        session.delete(override)
    session.flush()
