"""Import an arkiv bundle back into book-memex.

Bundles emitted by :mod:`book_memex.exports.arkiv` (or any other tool
following the arkiv spec, within reason) are read, classified by record
kind, and inserted into the DB.

Supported input layouts (all auto-detected):

- directory with ``records.jsonl``, ``schema.yaml``, and ``README.md``
- ``.zip`` file containing those files
- ``.tar.gz`` / ``.tgz`` file containing those files
- bare ``.jsonl`` file of arkiv records (no schema/README needed)
- ``.jsonl.gz`` file of gzipped arkiv records — the shape an HTML SPA
  would emit for round-tripping marginalia back to the primary DB

This is intentionally forgiving: if ``schema.yaml`` or ``README.md`` is
missing but ``records.jsonl`` is present, we still import. The bundle's
"identity as a book-memex arkiv" is a soft claim; the JSONL records
are what we actually need.

Record kinds handled:

- ``kind == "book"``       : insert or skip-duplicate keyed on unique_id
                             (metadata only; no file payload — files are
                             acquired separately via ``add_book``).
- ``kind == "marginalia"`` : insert or skip-duplicate keyed on uuid.
                             Links to any books that matched unique_id.
- ``kind == "reading"``    : insert or skip-duplicate keyed on uuid;
                             attaches to the matching book if present,
                             otherwise skipped (reading sessions are
                             meaningless without a parent book).
- unknown kinds are ignored.

Round-trip fidelity:

- Books: identified by ``unique_id`` (a merged-away id resolves to the
  surviving book). Existing rows keep their local values (tags, personal
  metadata, ...); new authors / subjects / tags / identifiers on the
  record are added. Identifiers are read as a list of ``{scheme, value}``
  (several ISBNs survive) or as the older ``{scheme: value}`` map, and
  checked on ``(book, scheme, value)``: a book with two identifiers of one
  scheme used to make the import crash (audit book-A-B10). Added and
  changed books are written to ``books_fts`` (book-A-B11), and notes that
  remembered a hard-deleted book's URI are re-linked to it (book-A-B15).
- Marginalia: identified by uuid. A ``book_uris`` entry that names no
  local book is kept in ``orphan_book_uris`` instead of being dropped.
- Reading sessions: identified by uuid. Orphaned sessions (parent book
  missing locally) are skipped with a counter entry so the caller knows.

Default vs ``merge`` (memex contract C7, C21; audit book-A-B12). By
default an existing record is left as it is. With ``merge`` the newer
side wins, record by record: when the bundle's ``updated_at`` is later
than the local one, the bundle's non-empty fields replace the local ones
and its time becomes the record's ``updated_at``. Nothing is ever erased:
an empty field in the bundle never clears a local value, book links are
unioned, and a local ``archived_at`` is never cleared (a bundle can
archive a note, not bring one back).

The whole import is one transaction: an error rolls everything back.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from arkiv import iter_jsonl, peek_jsonl

from ..exports.arkiv import MEMBER


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


_KINDS = ("book", "marginalia", "reading")


def _is_book_memex_arkiv_record(rec: Dict[str, Any]) -> bool:
    """Heuristic: does this record look like one of ours?

    A record from book-memex arkiv export has ``kind`` in
    {"book", "marginalia", "reading"} and either a ``uri`` that starts
    with ``book-memex://`` (strict) or a recognisable shape.
    """
    if not isinstance(rec, dict):
        return False
    kind = rec.get("kind")
    if kind not in _KINDS:
        return False
    uri = rec.get("uri", "")
    if isinstance(uri, str) and uri.startswith("book-memex://"):
        return True
    if kind == "book" and rec.get("unique_id"):
        return True
    if kind == "marginalia" and rec.get("uuid"):
        return True
    if kind == "reading" and rec.get("uuid"):
        return True
    return False


def detect(path: str | Path) -> bool:
    """Return True if *path* looks like an arkiv bundle we can read."""
    if not Path(path).exists():
        return False
    rec = peek_jsonl(path, MEMBER)
    return rec is not None and _is_book_memex_arkiv_record(rec)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_timestamp(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    normalized = ts.replace("Z", "+00:00")
    dt: Optional[datetime] = None
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(normalized, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    # [R4] Convert an offset-bearing timestamp to UTC, then store naive (the
    # DB columns are naive UTC). The previous split('+') truncated the offset,
    # shifting every timestamp by its offset and dropping negative offsets.
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _unique_id_from_book_uri(uri: Optional[str]) -> Optional[str]:
    """Extract the unique_id from a ``book-memex://book/<id>`` URI."""
    if not uri:
        return None
    prefix = "book-memex://book/"
    if not uri.startswith(prefix):
        return None
    tail = uri[len(prefix):]
    for sep in ("?", "#"):
        idx = tail.find(sep)
        if idx >= 0:
            tail = tail[:idx]
    return tail or None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def import_arkiv(
    library,
    path: str | Path,
    *,
    merge: bool = False,
) -> Dict[str, int]:
    """Import an arkiv bundle into *library*.

    Parameters
    ----------
    library:
        An open :class:`book_memex.library_db.Library` instance.
    path:
        Bundle path: directory, ``.zip``, ``.tar.gz``/``.tgz``, bare
        ``.jsonl``, or ``.jsonl.gz``.
    merge:
        Apply newer bundle records over existing ones (see the module
        doc). Without it existing records are left untouched.

    Returns
    -------
    dict
        ``{"books_seen": N, "books_added": N, "books_skipped_existing": N,
           "books_updated": N,
           "marginalia_seen": N, "marginalia_added": N, "marginalia_skipped_existing": N,
           "marginalia_updated": N, "marginalia_orphan_targets": N,
           "reading_seen": N, "reading_added": N, "reading_skipped_existing": N,
           "reading_updated": N, "reading_orphaned": N}``

        ``*_skipped_existing`` counts records already present (updated
        or not). ``reading_orphaned`` counts reading-session records whose
        parent book is not present in the local archive (we don't
        synthesise placeholder books for those).
    """
    stats = {
        "books_seen": 0,
        "books_added": 0,
        "books_skipped_existing": 0,
        "books_updated": 0,
        "marginalia_seen": 0,
        "marginalia_added": 0,
        "marginalia_skipped_existing": 0,
        "marginalia_updated": 0,
        "marginalia_orphan_targets": 0,
        "reading_seen": 0,
        "reading_added": 0,
        "reading_skipped_existing": 0,
        "reading_updated": 0,
        "reading_orphaned": 0,
    }

    records = list(iter_jsonl(path, MEMBER))
    session = library.session
    try:
        _import_records(session, records, stats, merge=merge)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return stats


_BOOK_FIELDS = ("title", "subtitle", "language", "publisher", "publication_date",
                "description", "series", "series_index")
_NOTE_FIELDS = ("content", "highlighted_text", "page_number", "position",
                "category", "color", "pinned")
_READING_FIELDS = ("start_anchor", "end_anchor", "pages_read")


def _newer(incoming: Optional[datetime], local: Optional[datetime]) -> bool:
    return incoming is not None and (local is None or incoming > local)


def _import_records(session, records, stats: Dict[str, int], *, merge: bool) -> None:
    from sqlalchemy import select

    from ..db.models import Book, Marginalia, ReadingSession
    from .book_lifecycle import relink_orphans
    from .book_merge import resolve_alias
    from .text_extraction import reindex_book_metadata

    uid_to_book: Dict[str, Book] = {}
    touched_books: Dict[int, Book] = {}

    def find_book(uid: Optional[str]) -> Optional[Book]:
        if not uid:
            return None
        if uid not in uid_to_book:
            book = session.execute(
                select(Book).where(Book.unique_id == uid)
            ).scalar_one_or_none() or resolve_alias(session, uid)
            if book is None:
                return None
            uid_to_book[uid] = book
        return uid_to_book[uid]

    # Pass 1: books.
    for rec in records:
        if rec.get("kind") != "book":
            continue
        stats["books_seen"] += 1
        unique_id = rec.get("unique_id")
        if not unique_id:
            continue

        existing = find_book(unique_id)
        if existing is not None:
            stats["books_skipped_existing"] += 1
            incoming = _parse_timestamp(rec.get("updated_at"))
            if merge and _newer(incoming, existing.updated_at):
                for field in _BOOK_FIELDS:
                    value = rec.get(field)
                    if value not in (None, "") and getattr(existing, field) != value:
                        setattr(existing, field, value)
                existing.updated_at = incoming
                stats["books_updated"] += 1
            _merge_book_metadata(session, existing, rec)
            touched_books[existing.id] = existing
            continue

        # Create a bare Book row from metadata only. The arkiv bundle
        # does not carry the file payload; callers acquire files
        # separately via the normal import path and reconcile by
        # unique_id.
        book = Book(
            unique_id=unique_id,
            title=rec.get("title") or "(untitled)",
            subtitle=rec.get("subtitle"),
            language=rec.get("language"),
            publisher=rec.get("publisher"),
            publication_date=rec.get("publication_date"),
            description=rec.get("description"),
            series=rec.get("series"),
            series_index=rec.get("series_index"),
        )
        session.add(book)
        session.flush()  # populate book.id
        _merge_book_metadata(session, book, rec)
        relink_orphans(session, book)
        # The bundle's edit time, so the next --merge compares edits, not
        # the time of this import. Set after the metadata links, in the
        # same flush, so the change-time listener keeps it (changed_at is
        # still the local clock).
        edited = _parse_timestamp(rec.get("updated_at"))
        if edited is not None:
            book.updated_at = edited
        uid_to_book[unique_id] = book
        touched_books[book.id] = book
        stats["books_added"] += 1

    session.flush()
    for book_id in touched_books:
        reindex_book_metadata(session, book_id)

    # Pass 2: marginalia.
    for rec in records:
        if rec.get("kind") != "marginalia":
            continue
        stats["marginalia_seen"] += 1
        uuid = rec.get("uuid")
        if not uuid:
            continue

        linked_books, orphan_uris = [], []
        for uri in rec.get("book_uris") or rec.get("target_uris") or []:
            uid = _unique_id_from_book_uri(uri)
            if not uid:
                continue
            book = find_book(uid)
            if book is None:
                orphan_uris.append(f"book-memex://book/{uid}")
            elif book not in linked_books:
                linked_books.append(book)

        created = _parse_timestamp(rec.get("created_at"))
        updated = _parse_timestamp(rec.get("updated_at"))
        archived = _parse_timestamp(rec.get("archived_at"))

        existing_m = session.execute(
            select(Marginalia).where(Marginalia.uuid == uuid)
        ).scalar_one_or_none()
        if existing_m is not None:
            stats["marginalia_skipped_existing"] += 1
            if merge and _newer(updated or created, existing_m.updated_at or existing_m.created_at):
                for field in _NOTE_FIELDS:
                    if field in rec and rec[field] is not None and rec[field] != "":
                        value = bool(rec[field]) if field == "pinned" else rec[field]
                        setattr(existing_m, field, value)
                for book in linked_books:
                    if book not in existing_m.books:
                        existing_m.books.append(book)
                if archived is not None and existing_m.archived_at is None:
                    existing_m.archived_at = archived
                existing_m.updated_at = updated or created
                stats["marginalia_updated"] += 1
            continue

        m = Marginalia(
            uuid=uuid,
            content=rec.get("content"),
            highlighted_text=rec.get("highlighted_text"),
            page_number=rec.get("page_number"),
            position=rec.get("position"),
            category=rec.get("category"),
            color=rec.get("color"),
            pinned=bool(rec.get("pinned", False)),
            orphan_book_uris=orphan_uris or None,
            archived_at=archived,
        )
        if created is not None:
            m.created_at = created
        if updated is not None:
            m.updated_at = updated
        # Link before the INSERT: a link added after it would be a second
        # write, and that UPDATE would replace the bundle's edit time with
        # the local clock (onupdate).
        m.books.extend(linked_books)
        session.add(m)
        session.flush()
        stats["marginalia_added"] += 1
        stats["marginalia_orphan_targets"] += len(orphan_uris)

    session.flush()

    # Pass 3: reading sessions.
    for rec in records:
        if rec.get("kind") != "reading":
            continue
        stats["reading_seen"] += 1
        uuid = rec.get("uuid")
        if not uuid:
            continue

        start = _parse_timestamp(rec.get("start_time"))
        end = _parse_timestamp(rec.get("end_time"))
        updated = _parse_timestamp(rec.get("updated_at")) or end or start
        existing_rs = session.execute(
            select(ReadingSession).where(ReadingSession.uuid == uuid)
        ).scalar_one_or_none()
        if existing_rs is not None:
            stats["reading_skipped_existing"] += 1
            local = existing_rs.updated_at or existing_rs.end_time or existing_rs.start_time
            if merge and _newer(updated, local):
                if end is not None:
                    existing_rs.end_time = end
                for field in _READING_FIELDS:
                    if rec.get(field) is not None:
                        setattr(existing_rs, field, rec[field])
                existing_rs.updated_at = updated
                stats["reading_updated"] += 1
            continue

        book = find_book(_unique_id_from_book_uri(rec.get("book_uri")))
        if book is None:
            # Reading session with no resolvable parent book: skip.
            stats["reading_orphaned"] += 1
            continue

        rs = ReadingSession(
            uuid=uuid,
            book_id=book.id,
            start_time=start,
            end_time=end,
            start_anchor=rec.get("start_anchor"),
            end_anchor=rec.get("end_anchor"),
            pages_read=rec.get("pages_read"),
            updated_at=updated,
        )
        session.add(rs)
        stats["reading_added"] += 1
    session.flush()


def _merge_book_metadata(session, book, rec: Dict[str, Any]) -> None:
    """Merge author / subject / tag / identifier metadata into *book*.

    Only adds; never removes. Existing local enrichments survive.
    """
    from sqlalchemy import select

    from ..db.models import Author, Identifier, Subject, Tag

    # Authors.
    for name in rec.get("authors") or []:
        if not name:
            continue
        author = session.execute(
            select(Author).where(Author.name == name)
        ).scalar_one_or_none()
        if author is None:
            author = Author(name=name)
            session.add(author)
            session.flush()
        if author not in book.authors:
            book.authors.append(author)

    # Subjects.
    for name in rec.get("subjects") or []:
        if not name:
            continue
        subject = session.execute(
            select(Subject).where(Subject.name == name)
        ).scalar_one_or_none()
        if subject is None:
            subject = Subject(name=name)
            session.add(subject)
            session.flush()
        if subject not in book.subjects:
            book.subjects.append(subject)

    # Tags. Tags have full_path semantics; for the import we treat each
    # entry as a leaf name without re-deriving hierarchy (round-trip
    # between two book-memex archives preserves the same model in both).
    for tag_path in rec.get("tags") or []:
        if not tag_path:
            continue
        tag = session.execute(
            select(Tag).where(Tag.path == tag_path)
        ).scalar_one_or_none()
        if tag is None:
            # Split the path and create leaf-only Tag; hierarchy is not
            # reconstructed here because we don't know the parent_id
            # from the bundle. The consequence is flat tags for
            # round-tripped archives; a future pass can rebuild nesting.
            # Both name and path are NOT NULL, so set both (path is the
            # unique full path; name is the leaf label).
            name = tag_path.rsplit("/", 1)[-1]
            tag = Tag(name=name, path=tag_path)
            session.add(tag)
            session.flush()
        if tag not in book.tags:
            book.tags.append(tag)

    # Identifiers: a list of {scheme, value} (several per scheme survive)
    # or the older {scheme: value} map. Added when (book, scheme, value) is
    # new; existing ones are never changed (book-A-B10).
    for scheme, value in _identifier_pairs(rec.get("identifiers")):
        exists = session.execute(
            select(Identifier.id).where(
                Identifier.book_id == book.id,
                Identifier.scheme == scheme,
                Identifier.value == value,
            ).limit(1)
        ).first()
        if exists is None:
            session.add(Identifier(book_id=book.id, scheme=scheme, value=value))
            session.flush()


def _identifier_pairs(raw: Any) -> List[Tuple[str, str]]:
    """``(scheme, value)`` pairs from a list of ``{scheme, value}`` objects or
    a ``{scheme: value}`` map; empty entries are dropped."""
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        items = [(i.get("scheme"), i.get("value")) for i in raw if isinstance(i, dict)]
    else:
        return []
    return [(str(s), str(v)) for s, v in items if s and v not in (None, "")]
