"""Merge one book into another: one implementation for ``Library.merge_books``
(CLI ``book merge``) and the MCP ``update_books`` ``merge_into`` path.

Before 2026-12 the two paths differed (the MCP one dropped reading status,
dates and personal tags), neither moved reviews or view overrides (audit
2026-12-17, book-A-B4), neither cleaned ``books_fts``, and both hard-deleted
the secondary book so its URI stopped resolving (book-A-B16). Now:

* every child row moves to the target with SQL ``UPDATE`` (so the
  relationship cascade on the deleted source cannot take it along): files
  (a file whose hash the target already has is dropped), covers,
  contributors, concept links, reading sessions, identifiers the target
  lacks, reviews and view overrides;
* authors, subjects and tags are unioned; notes linked to the source are
  linked to the target;
* scalar metadata keeps the target's value and takes the source's where the
  target has none (the longer description wins; the earlier ``created_at``
  wins; keywords are unioned);
* personal metadata is merged (higher rating and progress, the more
  advanced reading status, favorite if either, earliest date added, dates
  the target lacks, personal tags unioned) or moved when the target has
  none;
* the source's ``unique_id`` becomes a :class:`~book_memex.db.models.BookAlias`
  of the target, and aliases that pointed at the source now point at the
  target, so ``get_record`` follows a chain to its end;
* ``books_fts`` loses the source's row and the target's row is refreshed;
  the target's ``updated_at`` is bumped (memex contract C16).

No commit: the caller owns the transaction.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from sqlalchemy import delete, text, update
from sqlalchemy.orm import Session

from book_memex.db.models import (
    Book, BookAlias, Contributor, Cover, File, Identifier,
    PersonalMetadata, ReadingSession, Review, ViewOverride, utc_now, utc_stamp,
)

logger = logging.getLogger(__name__)

_OVERRIDE_FIELDS = ("title", "description", "position")

# Scalar book fields that take the source's value when the target has none.
_FILL_IF_EMPTY = (
    "subtitle", "sort_title", "language", "publisher", "publication_date",
    "series", "edition", "rights", "source", "color",
)
_FILL_IF_NONE = ("series_index", "page_count", "word_count")

# Lower is further along.
_STATUS_PRIORITY = {"read": 0, "reading": 1, "abandoned": 2, "unread": 3}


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


def _merge_scalars(target: Book, source: Book) -> None:
    for field in _FILL_IF_EMPTY:
        if not getattr(target, field) and getattr(source, field):
            setattr(target, field, getattr(source, field))
    for field in _FILL_IF_NONE:
        if getattr(target, field) is None and getattr(source, field) is not None:
            setattr(target, field, getattr(source, field))
    if source.description and (
        not target.description or len(source.description) > len(target.description)
    ):
        target.description = source.description
    if source.keywords:
        merged = list(target.keywords or [])
        merged.extend(k for k in source.keywords if k not in merged)
        target.keywords = merged
    if source.created_at and (not target.created_at or source.created_at < target.created_at):
        target.created_at = source.created_at


def _merge_personal(session: Session, target: Book, source: Book) -> None:
    sp = source.personal
    if sp is None:
        return
    tp = target.personal
    if tp is None:
        session.execute(
            update(PersonalMetadata)
            .where(PersonalMetadata.book_id == source.id)
            .values(book_id=target.id)
        )
        return
    if sp.rating is not None and (tp.rating is None or sp.rating > tp.rating):
        tp.rating = sp.rating
    if _STATUS_PRIORITY.get(sp.reading_status, 3) < _STATUS_PRIORITY.get(tp.reading_status, 3):
        tp.reading_status = sp.reading_status
    if sp.reading_progress and (not tp.reading_progress or sp.reading_progress > tp.reading_progress):
        tp.reading_progress = sp.reading_progress
        if sp.progress_anchor is not None:
            tp.progress_anchor = sp.progress_anchor
    if sp.favorite:
        tp.favorite = True
    if sp.date_added and (not tp.date_added or sp.date_added < tp.date_added):
        tp.date_added = sp.date_added
    if sp.date_started and not tp.date_started:
        tp.date_started = sp.date_started
    if sp.date_finished and not tp.date_finished:
        tp.date_finished = sp.date_finished
    if sp.queue_position is not None and tp.queue_position is None:
        tp.queue_position = sp.queue_position
    if sp.personal_tags:
        tags = list(tp.personal_tags or [])
        tags.extend(t for t in sp.personal_tags if t not in tags)
        tp.personal_tags = tags


def merge_book_into(
    session: Session,
    source: Book,
    target: Book,
    *,
    library_path: Optional[Path] = None,
    delete_duplicate_files: bool = False,
) -> None:
    """Merge *source* into *target* and delete *source* (see module doc).

    ``delete_duplicate_files`` also unlinks, under ``library_path``, the
    source's files whose hash the target already has. Raises ValueError when
    asked to merge a book into itself. No commit.
    """
    if source.id == target.id:
        raise ValueError("cannot merge a book into itself")
    source_id, target_id = source.id, target.id
    logger.debug("Merging book %s into %s", source_id, target_id)

    _merge_scalars(target, source)

    for author in source.authors:
        if author not in target.authors:
            target.authors.append(author)
    for subject in source.subjects:
        if subject not in target.subjects:
            target.subjects.append(subject)
    for tag in source.tags:
        if tag not in target.tags:
            target.tags.append(tag)

    # Files: a file whose content the target already has is dropped.
    target_hashes = {f.file_hash for f in target.files}
    for file in list(source.files):
        if file.file_hash in target_hashes:
            if delete_duplicate_files and library_path is not None:
                path = Path(library_path) / file.path
                if path.exists():
                    path.unlink()
            session.execute(delete(File).where(File.id == file.id))
        else:
            session.execute(update(File).where(File.id == file.id).values(book_id=target_id))
            target_hashes.add(file.file_hash)

    session.execute(
        update(Cover).where(Cover.book_id == source_id).values(book_id=target_id, is_primary=False)
    )
    for model in (Contributor, ReadingSession):
        session.execute(update(model).where(model.book_id == source_id).values(book_id=target_id))
    # A library not yet through `lib migrate` still has the retired
    # book_concepts table (drop_concept_tables); keep any link it holds.
    if session.execute(text(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='book_concepts'"
    )).first():
        session.execute(
            text("UPDATE OR IGNORE book_concepts SET book_id = :t WHERE book_id = :s"),
            {"t": target_id, "s": source_id},
        )

    existing_ids = {(i.scheme, i.value) for i in target.identifiers}
    for ident in list(source.identifiers):
        if (ident.scheme, ident.value) in existing_ids:
            session.execute(delete(Identifier).where(Identifier.id == ident.id))
        else:
            session.execute(update(Identifier).where(Identifier.id == ident.id).values(book_id=target_id))
            existing_ids.add((ident.scheme, ident.value))

    for entry in list(source.marginalia):
        if target not in entry.books:
            entry.books.append(target)

    move_reviews_and_view_overrides(session, source_id, target_id)
    _merge_personal(session, target, source)

    # Aliases: the source id, and every id merged into the source before.
    session.execute(
        update(BookAlias).where(BookAlias.book_id == source_id).values(book_id=target_id)
    )
    session.merge(BookAlias(
        alias_unique_id=source.unique_id, book_id=target_id, merged_at=utc_stamp(),
    ))

    # Expire the source so its stale collections cannot drive a cascade.
    session.flush()
    session.expire(source)
    session.delete(source)
    target.updated_at = utc_now()
    session.flush()

    try:
        session.execute(text("DELETE FROM books_fts WHERE book_id = :bid"), {"bid": source_id})
    except Exception:  # noqa: BLE001 - the FTS table may be absent
        logger.debug("books_fts cleanup skipped", exc_info=True)
    from .text_extraction import reindex_book_metadata
    reindex_book_metadata(session, target_id)


def resolve_alias(session: Session, unique_id: str) -> Optional[Book]:
    """The surviving book for a merged-away ``unique_id``, or None."""
    alias = session.get(BookAlias, unique_id)
    if alias is None:
        return None
    return session.get(Book, alias.book_id)
